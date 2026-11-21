"""Regenerate, check and merge every generated inventory, manifest and lock of the repository.

    uv run python tools/regen_generated.py --list              # the inventory: files, writers, checkers
    uv run python tools/regen_generated.py --write [--skip N]  # regenerate everything, in dependency order
    uv run python tools/regen_generated.py --check [--skip N]  # exit 1 if any generated file is stale
    uv run python tools/regen_generated.py --resolve           # finish a `git merge --no-commit` (below)
    python3 tools/regen_generated.py --merge-driver %O %A %B %P   # git's merge driver `ve-generated`
    python3 tools/regen_generated.py --install-driver              # configure that driver in this repository
    uv run python tools/regen_generated.py --check --at-merge     # the entries refreshed on every merge (below)

`GENERATED` is the one list of these files. Each entry names the files it owns (git attribute patterns),
the command that rewrites them and the one that checks them, both owned by the file's own generator (this
script only runs them, in order), and how a merge combines two sides of the file before regeneration:

* `regenerate`: the file is derived from the tree; a merge takes either side and the writer rebuilds it;
* `union`: a hand-kept list of lines whose union is the merge (the Lean import roots); the build that
  follows (`lake build`) catches a wrong union;
* `json`: a hand-curated JSON ledger (the assurance manifest, trust tables, checker pins, layer ledgers);
  a structural three-way merge (`merge_json`) keeps both sides' additions and removals and fails on a
  value both sides changed differently, which is left to a person or the sync agent;
* `derived`: a file of hashes of sources (a use case's results, the lexicon report): two branches that change
  different parts of one source each regenerate the same hash differently, which no keyed merge can settle. The
  driver keeps a one-sided change and stops on a two-sided one (a merge that runs no writer must not keep a stale
  copy); `--resolve` takes ours and runs the writer on the merged tree;
* `keyed-lines`: a recorded JSON-lines file with a derived block (tests/data/route-cases.jsonl, `merge_keyed_lines`):
  the recorded lines merge three-way by key and stop on a key both sides changed differently; the derived block is
  merged as a `derived` file (the driver stops on a two-sided change, `--resolve` takes ours and the writer
  rewrites it).

`on_conflict` marks an entry whose writer and check take minutes (a use case's harness): `--write`, `--check` and
`--names` run it only when named with `--only`, and `--resolve` only when both sides of the merge changed one of
its files (or `--only` names it); a failed writer then fails the resolve (exit 1), never skipped. Its `masked`
files that both sides changed are accepted from the writers only when, their hash fields masked, they equal the
three-way merge of the two sides (`_check_masked`); otherwise `--resolve` restores the conflicted merge and exits 2.

`.gitattributes` is generated from the same list (`merge=ve-generated` for every owned pattern). With the
driver installed, `git merge` resolves those files by their strategy and never stops on them. Without it,
`--resolve` does the same from the index stages of each conflicted path.

A clean merge is not a fresh tree: the driver keeps one side's copy of a `regenerate` file, so a file derived from
sources both sides changed (a test list, an inventory of tests) is stale until its writer runs, and no conflict
says so. `at_merge` marks the entries whose writer reads only the merged tree (no Lean build, no service, seconds):
the merge train runs `--check --at-merge` on every merge candidate and, when one is stale, `--write --at-merge`,
and gates the refreshed tree (R12). `--names` prints the selected entries' names, one per line, for that caller.

Some writers and checks start the Lean service (`service` on their entry), which refuses a build that is not in
`lean/checkers.lock`. Before the first of them, and again after the run changed a Lean file, `--write` and
`--resolve` make sure ve_service is built from the tree (Lake decides) and pinned: if not, they run the
`lake-build` and `checker-pins` entries' own steps first, and at the end remove the pins this bootstrap added that
are not the final build. `--check` writes nothing: with a service that cannot start it prints the cause once, fails
the entry that fixes it, and reports the entries that start the service as not checked.

`--resolve` (merge-train, docs/merge-tooling.md): run after `git merge --no-commit`. If any conflicted path is
not a generated file it changes nothing and exits 2 (an agent sync is needed). Otherwise it resolves the
conflicted generated files, runs every writer and then every check, stages the generated files and exits 0,
so the caller only runs `git commit --no-edit`; a failed writer or check exits 1.

Each entry `--check`, `--write` or `--resolve` runs appends one JSON line to a timing log, `ve-regen-log.jsonl` in
the git common directory (beside the run cache, shared by the checkout's worktrees): `{t, mode, phase, entry,
seconds, rc, head, worktree}`, `phase` being `write`, `check` or `bootstrap` (the build and pins `_Service` runs
before a service user). It measures where regeneration time goes, for the efficiency passes; no check, gate or
train reads it. `VE_REGEN_LOG=off` turns it off and a path puts it there; a log that cannot be written is skipped
silently, so it never changes the exit code or the output.
"""
from __future__ import annotations

import argparse
from collections import Counter
from dataclasses import dataclass
import fnmatch
import json
import os
from pathlib import Path
import shutil
import subprocess
import sys
import tempfile
import time

ROOT = Path(__file__).resolve().parents[1]
PY = sys.executable
DRIVER = "ve-generated"
ATTRIBUTES = ROOT / ".gitattributes"


@dataclass(frozen=True)
class Generated:
    name: str
    paths: tuple[str, ...]            # git attribute patterns, from the repository root
    write: tuple | None               # argv, or a function name of this module; None: merged, never rewritten
    check: tuple | None               # argv, or a function name; None: checked by rewriting and comparing
    merge: str = "regenerate"         # regenerate | union | json | derived | keyed-lines
    cwd: str = "."
    note: str = ""
    # The automatic run of the check, without a mock: a test node `tests/<file>.py::<function>` or a gate stage
    # `gate:<stage>`. Required for every entry owning a file under `ve/`, which the product reads at run time:
    # a check that only runs by hand lets its two owners drift (tests/test_regen_generated.py).
    fresh: str = ""
    # Which of its commands start the Lean service (ve/backends/lean_service.py): "write" (the writer, and so the
    # check), "check" (only the check) or "" (none). Before such a command the run builds and pins ve_service
    # (`_Service`); every entry whose commands import the service client carries it (tests/test_regen_generated.py).
    service: str = ""
    advisory: bool = False            # --check warns on drift; the merge train still writes it
    # "train": a function of the compiled tree that branches stop committing (docs/infra/gen-inv-design/DESIGN.md
    # section 4): its readers go through `inventory_path` (tools/lean_statements.py); `train_only()` lists them.
    writer: str = ""
    # Refreshed on every merge candidate (`--at-merge`, module docstring): the writer reads only the merged tree,
    # starts no Lean build or service and takes seconds (tests/test_regen_generated.py).
    at_merge: bool = False
    # Run only when its files conflict or `--only` names it (module docstring): its writer and check take minutes.
    on_conflict: bool = False
    # (path, hash keys) of each file `--resolve` accepts from the writers, when both sides changed it, only if it
    # equals the three-way merge of the two sides with those keys masked at any depth (`_check_masked`).
    masked: tuple = ()


# The hash fields of a use case's files (DRI decision 20261120-genconflict-hashcheck item 1). spans.json has none:
# its source_sha256 is the pinned text's, while its statuses change with the use case's sources.
USECASE_HASHES = (("results.json", ("certificate_sha256",)), ("coverage.json", ("document_sha256",)),
                  ("spans.json", ()))


def _usecase(name: str, hashes=USECASE_HASHES) -> Generated:
    """A use case whose harness `run.py` writes `results.json` (`--check` compares) and whose `build_document.py`
    then writes `coverage.json` and `spans.json` from it (`--check` compares): one line of GENERATED per use case."""
    here = f"usecases/{name}"
    files = tuple(f"{here}/{file}" for file, _ in hashes)
    return Generated(f"usecase-{name}", files,
                     ((PY, f"{here}/run.py"), (PY, f"{here}/build_document.py")),
                     ((PY, f"{here}/run.py", "--check"), (PY, f"{here}/build_document.py", "--check")),
                     merge="derived", service="write", on_conflict=True,
                     masked=tuple((f"{here}/{file}", keys) for file, keys in hashes),
                     note="hashes of the use case's environment and document; minutes: run when its files conflict")


# In dependency order: generated Lean before the build; the build before the statement dumps, the checker pins
# and the Lean-rendered tables; the declaration list before the audit manifests generated from it (AR-1); every
# generated Lean file before the frozen inventory that hashes it; the collection last. An entry that starts the
# Lean service (`service`) may come before the build: the run builds and pins ve_service first (`_Service`).
GENERATED = (
    Generated("gitattributes", (".gitattributes",), ("write_attributes",), ("check_attributes",),
              note="the merge attributes of every pattern below"),
    # Before the wire contract entry, whose WC08 clause reads it (ap-1bf).
    Generated("acts-fault-catalogue", ("conformance/wire-contract/acts@0-catalogue.json",),
              ((PY, "-m", "conformance.wire_contract_faults", "--unit", "acts@0"),),
              ((PY, "-m", "conformance.wire_contract_faults", "--check", "--unit", "acts@0"),),
              note="the index of conformance/wire_contract_faults_acts.py's faults", service="write"),
    Generated("purposes-fault-catalogue", ("conformance/wire-contract/purposes@0-catalogue.json",),
              ((PY, "-m", "conformance.wire_contract_faults", "--unit", "purposes@0"),),
              ((PY, "-m", "conformance.wire_contract_faults", "--check", "--unit", "purposes@0"),),
              note="the index of the refused examples of ve/wire_contract/examples/purposes@0", service="write"),
    Generated("wire-contract",
              ("lean/VE/WireContract/Limits.lean", "lean/VE/WireContract/Names.lean",
               "lean/VE/WireContract/Tables/*.lean", "ve/wire_contract/contracts.lock",
               "conformance/wire-contract/contracts/contracts.lock", "docs/spec/*-wire-table.md",
               "rust/ve-kernel/src/contract_tables.rs", "rust/ve-kernel/tests/corpus_tables/mod.rs",
               "rust/ve-kernel/tests/keys_table/mod.rs"),
              # Written without live validation: the examples go through the service, which is built and
              # pinned only later; the check (after every write) validates them live.
              ((PY, "-m", "tools.wire_contract", "--write", "--generated-only"),
               (PY, "-m", "tools.wire_contract", "--write", "--generated-only", "--directory",
                "conformance/wire-contract/contracts")),
              ((PY, "-m", "tools.wire_contract", "--check"),
               (PY, "-m", "tools.wire_contract", "--check", "--directory", "conformance/wire-contract/contracts")),
              note="a changed contract needs a higher `revision` in its source (WC10)",
              fresh="gate:Wire contract check", service="check"),
    Generated("english-grammar", ("lean/VE/EnglishGrammar/Fixed/*.lean", "ve/english_grammar/LOCK.json",
                                  "ve/english_grammar/source_words.json"),
              ((PY, "tools/english_grammar_gen.py", "--write"),), ((PY, "tools/english_grammar_gen.py", "--check"),),
              note="refuses when a hashed Lean file changed without a new --actions-version (a person decides)",
              fresh="tests/test_english_grammar_gen.py::test_the_repository_is_in_sync"),
    Generated("english-lexicon-fixtures", ("lean/VE/EnglishGrammar/LexiconFixtures.lean",),
              ((PY, "-m", "conformance.english_lean_lexicon", "--lean-fixtures"),), None, service="write"),
    Generated("question-fixtures", ("lean/VE/Question/Fixtures.lean",),
              ((PY, "tools/question_fixtures.py", "--write"),), ((PY, "tools/question_fixtures.py", "--check"),),
              service="write"),
    Generated("calc-units-fixtures", ("lean/VE/Calc/UnitsExamples.lean",),
              ((PY, "tools/calc_units_fixtures.py", "--write"),), ((PY, "tools/calc_units_fixtures.py", "--check"),),
              fresh="tests/test_calc_units.py::test_the_lean_guards_are_the_fixture_table"),
    Generated("presupposition-table", ("lean/VE/Presupposition/Table.lean",),
              ((PY, "tools/presupposition_table.py", "--write"),), ((PY, "tools/presupposition_table.py", "--check"),),
              fresh="tests/test_presupposition_table.py::test_the_lean_table_is_the_e1_table"),
    Generated("english-run-copy", ("lean/VE/Service/EnglishRun.lean",),
              ((PY, "VE/Service/english_copy.py"),), ((PY, "VE/Service/english_copy.py", "--check"),), cwd="lean"),
    Generated("route-cases", ("lean/VE/Route/examples/route-cases.json",),
              ((PY, "lean/VE/Route/examples/generate.py"),), None, service="write"),
    Generated("lean-roots", ("lean/VE.lean", "lean/ResponseShape.lean"), None, None, merge="union",
              note="import lists; `lake build` checks the union"),
    Generated("lake-build", (), (("lake", "build"),), (("lake", "build"),), cwd="lean",
              note="no file of its own: the build every later entry reads"),
    Generated("numbers-phrases", ("ve/numbers_phrases.json",),
              ((PY, "tools/numbers_phrases.py", "--write"),),
              ((PY, "tools/numbers_phrases.py", "--check"),),
              note="the comparison phrase rows come from VE.Numbers.Phrases",
              fresh="tests/test_numbers_phrases.py::test_the_committed_table_is_the_lean_generators_output"),
    Generated("defaults-words", ("ve/defaults_words.json",),
              ((PY, "tools/defaults_words.py", "--write"),),
              ((PY, "tools/defaults_words.py", "--check"),),
              note="the words of DE10 to DE13 come from VE.Defaults.Wire.zoneHeads, zoneLineWords and zoneJoins",
              fresh="tests/test_defaults_zone.py::test_review_f3_the_committed_words_are_the_lean_generators_output"),
    Generated("profile-table", ("ve/profile_table.json",),
              ((PY, "tools/profile_table.py", "--write"),),
              ((PY, "tools/profile_table.py", "--check"),),
              note="the profile rows come from VE.Compose.profileTable",
              fresh="tests/test_profile_table.py::test_the_committed_table_is_the_lean_generators_output"),
    Generated("webapp-commands-env", ("usecases/webapp-commands/environment.json",),
              ((PY, "tools/webapp_commands_env.py", "--write"),),
              ((PY, "tools/webapp_commands_env.py", "--check"),),
              note="E_web and its lexicon come from VE.Commands.Examples.E_web (commands-imperatives CI-8, (iv))",
              fresh="tests/test_webapp_commands_env.py::test_the_committed_environment_is_the_lean_generators_output"),
    Generated("lean-mode-deps", ("tools/lean-mode-deps.json",),
              ((PY, "tools/lean_mode_deps.py", "--write"),),
              ((PY, "tools/lean_mode_deps.py", "--check"),),
              note="mode roots from the compiled runMode dispatch pins"),
    Generated("lean-statements", ("lean/statements.txt", "lean/predicates.txt", "lean/declarations.txt"),
              ((PY, "tools/lean_statements.py"),), ((PY, "tools/lean_statements.py", "--check"),), writer="train"),
    Generated("lean-audit-manifests", ("lean/VE/Audit.lean", "lean/ResponseShapeAudit.lean", "lean/axioms.txt"),
              ((PY, "lean/audit.py", "--write"),), ((PY, "lean/audit.py", "--check"),),
              note="generated from lean/declarations.txt, then the axiom audit record", writer="train"),
    Generated("frozen-inventory", ("lean/VE/Route/frozen-sources.sha256",),
              ((PY, "VE/Route/frozen.py", "--write"),), ((PY, "VE/Route/frozen.py"),), cwd="lean"),
    Generated("trust-tables", ("tools/trust-classes.json", "docs/trust-baseline.json"), None,
              ((PY, "tools/trust_map.py", "--check"),), merge="json",
              note="ledgers: growth over the base needs `trust_map.py --allow --reason ... --signed ...` "
                   "(the DRI's signature); `--write` is the merge train's, on main"),
    Generated("kernel-closure", ("docs/kernel/closure-baseline.json",),
              ((PY, "tools/kernel_closure.py", "--out", "docs/kernel/closure-baseline.json"),),
              # One measurement, two checks: the section-6 limits (--check) and the bytes --out writes now (--fresh),
              # since a stale per-path row can leave both totals equal (kb-regen-closure-check).
              ((PY, "tools/kernel_closure.py", "--check", "docs/kernel/closure-baseline.json",
                "--fresh", "docs/kernel/closure-baseline.json"),),
              note="the kernel measure (docs/spec/kernel-boundary.md section 6): a rise of kernel_lines needs a "
                   "signed line in docs/kernel/ALLOWANCES.md (the write refuses a total above its `signed total:`); "
                   "verdict writers outside the kernel never rise (the write refuses a rise over the file it replaces); "
                   "the check also fails on any byte the write would change",
              fresh="gate:Kernel check"),
    Generated("checker-pins", ("lean/checkers.lock",), ("pin_checkers",), ("check_pins",), merge="json",
              note="both sides' pins, plus the merged ve_service build and Rust release binary", writer="train"),
    Generated("response-schemas", ("ve/backends/lean_service_schema/*.json",),
              ((PY, "tools/response_schemas.py", "--write"),), ((PY, "tools/response_schemas.py", "--check"),),
              fresh="tests/test_response_schemas.py::test_every_schema_file_is_the_lean_rendering"),
    Generated("binding-census", ("docs/test-architecture/binding-census.json", "docs/test-architecture/binding-census.md"),
              ((PY, "tools/binding_census.py", "--write"),), ((PY, "tools/binding_census.py", "--check"),),
              note="from the response schemas and the recorded answers and probes (--record re-records those)",
              at_merge=True),
    Generated("codemap", ("docs/codemap/**",),
              ((PY, "tools/code_map.py", "--write"),), ((PY, "tools/code_map.py", "--check"),),
              note="regenerated on merge; branch staleness is advisory", advisory=True),
    Generated("english-codes", ("ve/english_grammar/codes.json",),
              ((PY, "tools/english_codes.py", "--write"),), ((PY, "tools/english_codes.py", "--check"),),
              fresh="tests/test_english_e2_responses.py::test_the_code_table_is_the_english_grammar_export",
              service="write"),
    Generated("question-codes", ("ve/question/codes.json",),
              ((PY, "tools/question_codes.py", "--write"),), ((PY, "tools/question_codes.py", "--check"),),
              fresh="tests/test_question_reading.py::test_the_contract_files_are_the_services", service="write"),
    Generated("question-lock", ("ve/question/LOCK.json",),
              ((PY, "tools/question_lock.py", "--write"),), ((PY, "tools/question_lock.py"),),
              note="hashes lean/VE/Question/*.lean (after question-fixtures) with question-codes' version",
              fresh="tests/test_question_reading.py::test_the_contract_files_are_the_services"),
    Generated("english-s3-comparison", ("conformance/english-lean/s3-fixture-comparison.json",),
              ((PY, "-m", "conformance.english_lean_s3_compare", "--report-only"),), None,
              note="its records carry Lean's actions_version, so a raised version rewrites it (arch-20261105-2)",
              service="write"),
    Generated("assurance-manifest", ("ve/assurance-manifest.json",), ("write_assurance_layout",),
              ("check_assurance_layout", "check_assurance_pins"), merge="json",
              note="decoder pins are reviewed by hand; a merge keeps each side's pins; the writer only restores "
                   "the file's layout",
              fresh="tests/test_assurance_manifest.py::test_decoder_files_are_pinned_whole"),
    Generated("assurance-doc", ("docs/spec/assurance-manifest.md",),
              ((PY, "tools/assurance_manifest.py", "--write"),), ((PY, "tools/assurance_manifest.py", "--check"),),
              writer="train"),
    Generated("layer-ledgers", ("tools/layer-exceptions.json", "tools/lean-layer-exceptions.json"), None,
              ((PY, "tools/check_lean_imports.py"),), merge="json"),
    Generated("import-contract", (".importlinter",), ((PY, "tools/check_python_layers.py", "--write"),),
              ((PY, "tools/check_python_layers.py"),)),
    Generated("uv-lock", ("uv.lock",), (("uv", "lock"),), (("uv", "lock", "--check"),)),
    Generated("heavy-tests", ("tests/heavy.json",),
              ((PY, "tools/heavy_tests.py", "--write"),),
              ((PY, "tools/heavy_tests.py", "--check"),)),
    Generated("platform-divergences", ("tests/platform-divergences.json",), None, None, merge="json",
              note="saved from both runners' gate records by `tools/platform_contract.py divergences --write "
                   "--records ...`; its shape is checked by platform-contract's check"),
    Generated("platform-contract", ("tests/platform-contract.json",),
              ((PY, "tools/platform_contract.py", "contract", "--write"),),
              ((PY, "tools/platform_contract.py", "contract", "--check"),),
              note="after platform-divergences, which it reads", at_merge=True),
    Generated("history-map", ("tests/history-map.json",), None, None, merge="json",
              note="saved from the coverage map by `tools/history_tests.py --save-map [--map ...]`; its shape is "
                   "checked by history-tests' check"),
    Generated("history-tests", ("tests/history-dependent.json",),
              ((PY, "tools/history_tests.py", "--write"),),
              ((PY, "tools/history_tests.py", "--check"),),
              note="after history-map, which it reads with the test sources", at_merge=True),
    # Files that carry hashes of a use-case environment: two branches that edit different legends of one
    # environment conflict on the same derived value (genconflict-1120), settled only by regeneration.
    Generated("english-lexicon-report", ("conformance/english-lean/lexicon-report.json",),
              ((PY, "-m", "conformance.english_lean_lexicon"),), None, merge="derived", service="write",
              note="lexicon_id of every corpus environment",
              fresh="tests/test_english_lean_lexicon.py::test_every_corpus_environment_has_a_valid_selected_lexicon"),
    Generated("recorded-route-cases", ("tests/data/route-cases.jsonl",),
              ((PY, "docs/en-e3-norm/en-2b/route_fixtures.py", "--write"),),
              ((PY, "docs/en-e3-norm/en-2b/route_fixtures.py", "--check"),), merge="keyed-lines", service="write",
              note="recorded route cases merge by (mode, id); the english.statement block is "
                   "tests/test_english_statement_blocks.py's route_fixtures(), which loads the use cases' "
                   "environments (the service selects their lexicons)",
              fresh="tests/test_english_statement_blocks.py::test_the_route_fixtures_are_recorded"),
    _usecase("safety-framework"),
    # Last: it hashes the English entry-point callers among the tests and the use cases' English documents and
    # environments (webapp-commands-env's among them), so it follows every writer of a sealed file. A writer
    # that writes by default and checks with `--check` (no write flag) slipped past the registry's completeness
    # test until srccov-rl-anthropic-rsp-1121 F1 (tests/test_regen_generated.py `_write_mode_scripts`).
    Generated("english-lean-seal", ("conformance/english-lean/corpus-seal.json",),
              ((PY, "-m", "conformance.english_lean_seal"),), ((PY, "-m", "conformance.english_lean_seal", "--check"),),
              note="SHA-256 of every English corpus source and the corpus reports' stream digests; seconds, tree only",
              fresh="tests/test_english_lean_seal.py::test_the_committed_seal_is_current", at_merge=True),
)
# The pin file, `inventory_path`'s name for it.
PIN_FILE = next(entry for entry in GENERATED if entry.name == "checker-pins").paths[0]


# Generated files that are deleted, each with the change that deleted it: `--resolve` settles a conflict on one
# (a branch that still edited it) by taking the deletion.
RETIRED = {
    "tools/gate-collection.json": "AR-3: the gate takes the expected collection from the merge base",
}


# Scripts with a writing mode whose output this script does not regenerate, each with the reason. Every script
# of the repository with such a mode is either a writer above or listed here (tests/test_regen_generated.py).
NOT_REGENERATED = {
    "tools/ask_fixtures.py": "Q2 use-case fixtures: replayed and reviewed with their source documents",
    "tools/question_answering_report.py": "Q2 batch report from saved measurement and comparison evidence",
    "tools/question_answering_agreement.py": "Q2.6 evidence: the agreement of ask with the existing route, run on corpora and saved",
    "tools/words_ab.py": "Q2.4 evidence: the A/B of Lean's wording against the pre-Q2.4 producers, run on corpora and saved",
    "docs/spec/question-answering-q2/mutants.py": "Q2 seeded-bug evidence: each mutant is run and restored, then its result is saved",
    "docs/act-phrases/ap-parse-index/seed_bugs.py": "ap-parse-index seeded-bug evidence: each plant is run and restored "
                                                    "(the checker pin with it), then mutants.json is saved",
    "tools/difffuzz.py": "reviewed ledger: --update-baseline adds findings a person triages",
    "tools/fidmech/__main__.py": "frozen data: `boundaries --write` proposes footnote pairs into a use case's "
        "fidmech/boundaries.json beside hand decisions a person makes with reasons; `boundaries --check` and "
        "tests/test_fidmech_segment.py check it",
    "tools/stage2_parity.py": "report: docs/spec/stage2-parity.md, a migration record",
    "tools/lean_service_soak.py": "measurement report of the machine it runs on",
    "tools/lean_decided_share.py": "measurement report",
    "tools/lean_output_diff.py": "comparison report of two builds",
    "tools/select_tests_evidence.py": "recorded evidence of the test selector (replay and mutants)",
    "tools/coverage_dashboard.py": "report: the ROADMAP.md coverage table",
    "tools/architecture_numbers.py": "the map's numbers, measured on a committed head whose hash they record: "
                                     "rerun after the merge commit",
    "tools/lean_first_oracle.py": "batch 0 oracle, recorded once",
    "tools/semantic_inventory.py": "reads <home>/code/ve-webapp and <home>/code/ve-bench: not derived from this tree",
    "tools/relay_mutation_gate.py": "--record re-records gate fixtures from a test run; the gate reads answers live",
    "tests/probe_matrix.py": "frozen Stage 0 baseline with a pinned runtime hash",
    "conformance/wire_contract_golden.py": "unit conformance artifact, rewritten with its unit (--check in its tests)",
    "conformance/wire_contract_faults.py": "unit conformance artifact, rewritten with its unit (--check in its tests)",
    "conformance/wire_contract_delta.py": "unit conformance artifact, rewritten with its unit (--check in its tests)",
    "conformance/wire_contract_gate.py": "unit conformance artifact and recorded test inputs; needs the Lean gate run",
    "conformance/senses_usecases.py": "sn-b8 batch evidence (7.2 coverage table), measured once per batch and saved",
    "conformance/soft_norms_wire_report.py": "unit conformance report",
    "conformance/english_lean_e2_report.py": "batch report",
    "conformance/english_lean_e2_6_report.py": "batch report",
    "conformance/english_lean_e2_ab.py": "batch report",
    "conformance/english_lean_e2_readability_report.py": "batch report",
    "docs/lean-first/*/*.py": "batch evidence pinned at a commit",
    "docs/presupposition/ps-e1/e1_stub.py": "PS-E1 prereg table: frozen before the model calls, checked by tests/test_ps_e1.py",
    "docs/presupposition/ps-e1/e1_score.py": "PS-E1 results from saved raw answers, checked by tests/test_ps_e1.py",
    "docs/test-speed-b2/shadow.py": "fixed-merge shadow evidence, recorded once and checked at the batch gate",
    "docs/test-architecture/select/replay.py": "17-merge selection replay, recorded once at a pinned commit and "
                                               "checked at the batch gate",
    "docs/test-speed-b3/estimate.py": "fixed fix-round estimate, recorded once and checked at the batch gate",
    "docs/test-architecture/cutoff/tables.py": "tarch-cutoff report tables from saved evidence, checked at the batch gate",
    "docs/test-architecture/manifest-ops/measure.py": "54-merge selection replay, recorded once at a pinned commit and "
                                                      "checked at the batch gate",
    "docs/merge-tooling/*.py": "this tooling's evidence, recorded once (git merge-tree --write-tree is no writer)",
    "docs/premise-scale/*.py": "batch measurements and seeded faults, recorded once in docs/premise-scale/evidence",
    "docs/events-time-causation/et-e1/run.py": "et-e1: model-proxy answers scored once into results.json (evidence)",
    "docs/defeasible/df-1bb/evidence/select_route_cases.py": "df-1bb: appends recorded route cases once (append-only)",
    "conformance/soft_norms.py": "--write-rust-fixtures: the Rust tests' fixture, rewritten with the soft-norms unit",
    "usecases/*/*.py": "use-case results, rerun by their harness (a use case of `_usecase`'s shape is an entry)",
    # Scripts with a `--check` mode beside a file write and no write flag (srccov-rl-anthropic-rsp-1121 F1 widened
    # the registry test to them): none writes a file derived from this tree alone.
    "tools/gate.py": "writes gate-result.json and its run records in the checkout: evidence of one run, not committed",
    "tools/hooks/precommit.py": "writes the staged blobs into a temporary snapshot it checks; no committed file",
    "tools/mutation_check.py": "edits clean sources and restores them; its summary goes to the --output path given",
    "tools/ownership_trace.py": "kb-10d per-answer trace of a harness run, saved as evidence (minutes, Lean service)",
    "tools/fetch_pinned_sources.py": "writes the publisher's text outside the tree (home directory) at its sha256 pin",
    "usecases/safetyfw_accounting.py": "--report saves the accounting of a case, which reads the publisher's pinned text "
                                       "outside the tree (tools/fetch_pinned_sources.py); --check checks the sidecar",
    "usecases/safetyfw_shadow.py": "kb-10b shadow evidence: Python against Lean's soft-selected, saved once",
    "usecases/kb9_facts_shadow.py": "kb-9 shadow evidence: premise checks against Lean's facts flag, saved once",
    "docs/arch/AR-16a/rename_seed_paths.py": "AR-16a, run once: renamed file names in older seeded-fault scripts",
    "docs/arch/AR-2/checks.py": "AR-2 batch evidence: the tool checks at the batch head, saved once",
    "docs/arch/AR-4/report.py": "AR-4 batch evidence collected at a clean HEAD; --render reads only the saved evidence",
    "docs/arch/arch-decoder-measure/measure.py": "measurement against a pinned main commit, saved as MEASURE.json",
    "docs/infra/eff-20261027-1/probe.py": "eff-20261027-1 timing probe of a Lean tree: measurement evidence",
    "docs/infra/vm-stop-recovery-pacing/pin_files.py": "pins files of the manage-agents checkout, outside this tree",
    "docs/kernel/kb-2a-b/build_rsp_mixed.py": "kb-2a-b acceptance document cut from the pinned RSP text outside the tree",
    "docs/math-evidence-me-1c/evidence/ties/seed_tie.py": "seeded-bug evidence: plants a tie, saves the check output, "
                                                          "restores the file",
    "docs/test-speed-b5/measure.py": "test-speed B5 replay of a nightly coverage map, recorded once as evidence",
    "usecases/measure_keyed_paths.py":"the keyed harnesses' checker paths, measured once (minutes, with the Lean "
                                       "service) into docs/usecases/keyed-answers.json, the evidence its test reads",
}
# The flags that make a script write a committed file.
WRITE_FLAGS = ("--write", "--update-baseline", "--lean-fixtures", "--record")


def _owns(entry: Generated, path: str) -> bool:
    return any(fnmatch.fnmatchcase(path, pattern) and pattern.count("/") == path.count("/") for pattern in entry.paths)


def owner(path: str) -> Generated | None:
    """The entry that owns `path` (repository-relative), or None."""
    return next((entry for entry in GENERATED if _owns(entry, path)), None)


def on_demand(entries, only, conflicted=()) -> list[Generated]:
    """`entries` without each `on_conflict` entry that `only` does not name and that owns no path of `conflicted`."""
    return [entry for entry in entries if not entry.on_conflict or entry.name in (only or ())
            or any(_owns(entry, path) for path in conflicted)]


def train_only() -> tuple[str, ...]:
    """The train-only files: every path of an entry with `writer="train"`, the one list of them (each a literal
    path, never a pattern: `inventory_path` keeps one copy of each)."""
    return tuple(path for entry in GENERATED if entry.writer == "train" for path in entry.paths)


def owned_files(entry: Generated, root: Path = ROOT) -> list[Path]:
    return sorted({path for pattern in entry.paths for path in root.glob(pattern) if path.is_file()})


# .gitattributes


ATTRIBUTES_HEAD = ("# Generated by tools/regen_generated.py --write (the GENERATED list); do not edit.\n"
                   "# Generated files merge by their strategy, then tools/regen_generated.py rebuilds them\n"
                   "# (docs/merge-tooling.md). Install the driver once: python3 tools/regen_generated.py --install-driver\n")


def attributes_text() -> str:
    lines = [f"{pattern} merge={DRIVER}\n" for entry in GENERATED for pattern in entry.paths]
    return ATTRIBUTES_HEAD + "".join(lines)


def write_attributes() -> int:
    ATTRIBUTES.write_text(attributes_text())
    return 0


def check_attributes() -> int:
    if not ATTRIBUTES.is_file() or ATTRIBUTES.read_text() != attributes_text():
        print(".gitattributes differs from the GENERATED list; run tools/regen_generated.py --write",
              file=sys.stderr)
        return 1
    return 0


# Checker pins


def _lean_statements():
    """tools/lean_statements.py, whose `inventory_path` every reader of a train-only file goes through."""
    sys.path.insert(0, str(Path(__file__).resolve().parent))
    import lean_statements
    return lean_statements


def _lock() -> dict:
    return json.loads(_lean_statements().inventory_path(PIN_FILE, ROOT).read_text())


def _write_lock(lock: dict) -> None:
    _lean_statements().write_inventory(
        PIN_FILE, json.dumps({key: sorted(set(values)) for key, values in lock.items()}, indent=2) + "\n", ROOT)


def _service_digest() -> str | None:
    """The SHA-256 of the built ve_service, None when it is not built."""
    sys.path.insert(0, str(ROOT))
    from ve.backends.lean_service import DEFAULT_EXECUTABLE, executable_sha256
    return executable_sha256(DEFAULT_EXECUTABLE) if DEFAULT_EXECUTABLE.is_file() else None


def _rust_digest(build: bool) -> str | None:
    sys.path.insert(0, str(ROOT / "tools"))
    import rust_build
    if build:
        done = subprocess.run([PY, "tools/rust_build.py"], cwd=ROOT)
        if done.returncode:
            return None
    return rust_build.digest(rust_build.RELEASE_BINARY) if rust_build.RELEASE_BINARY.is_file() else None


def pin_checkers() -> int:
    """Pin the built `ve_service` and (unless VE_REGEN_NO_RUST is set) the rebuilt Rust release binary."""
    lock, digest = _lock(), _service_digest()
    if digest is None:
        print("checker-pins: ve_service is not built (lake build)", file=sys.stderr)
        return 1
    lock.setdefault("ve_service", []).append(digest)
    if not os.environ.get("VE_REGEN_NO_RUST"):
        digest = _rust_digest(build=True)
        if digest is None:
            print("checker-pins: the Rust release build failed", file=sys.stderr)
            return 1
        lock.setdefault("rust_jsonl", []).append(digest)
    _write_lock(lock)
    return 0


def check_pins() -> int:
    lock, problems, digest = _lock(), [], _service_digest()
    if digest is None:
        problems.append("ve_service is not built (lake build)")
    elif digest not in lock.get("ve_service", ()):
        problems.append("the built ve_service is not pinned")
    if not os.environ.get("VE_REGEN_NO_RUST"):
        digest = _rust_digest(build=False)
        if digest is None or digest not in lock.get("rust_jsonl", ()):
            problems.append("the Rust release binary is missing or not pinned (python3 tools/rust_build.py)")
    for problem in problems:
        print(f"checker-pins: {problem}", file=sys.stderr)
    return 1 if problems else 0


# The assurance manifest's decoder pins, checked by their tests.
ASSURANCE_PIN_TESTS = ("tests/test_assurance_manifest.py::test_decoder_files_are_pinned_whole",
                       "tests/test_assurance_manifest.py::test_trusted_decoder_line_ranges_are_pinned")


# The assurance manifest's one layout: its merge, its writer and the selector's manifest seeds write
# it, and its check refuses any other (a hand re-pin with json.dumps' default ensure_ascii wrote E‴ as E\u2034
# on two syncs, lf-18 and rd9-docroute, and failed the train's Mac leg).
ASSURANCE_MANIFEST = "ve/assurance-manifest.json"


def manifest_text(manifest: dict) -> str:
    """The assurance manifest's file text: indent 2, non-ASCII text as itself."""
    return json.dumps(manifest, indent=2, ensure_ascii=False) + "\n"


def write_assurance_layout() -> int:
    """Rewrite the assurance manifest in its layout; its values (the hand-reviewed pins) are unchanged."""
    path = ROOT / ASSURANCE_MANIFEST
    path.write_text(manifest_text(json.loads(path.read_text(encoding="utf-8"))), encoding="utf-8")
    return 0


def check_assurance_layout() -> int:
    text = (ROOT / ASSURANCE_MANIFEST).read_text(encoding="utf-8")
    if text != manifest_text(json.loads(text)):
        print(f"{ASSURANCE_MANIFEST} is not in its layout (indent 2, no \\u escapes); run "
              "tools/regen_generated.py --write --only assurance-manifest", file=sys.stderr)
        return 1
    return 0


def check_assurance_pins() -> int:
    sys.path.insert(0, str(ROOT / "tools"))
    import nested_pytest
    return subprocess.run(nested_pytest.command(["-q", "-p", "no:cacheprovider", *ASSURANCE_PIN_TESTS]),
                          cwd=ROOT, env=nested_pytest.environment(os.environ)).returncode


# Merging


class Conflict(Exception):
    """Both sides changed one JSON value differently."""


_MISSING = object()


def _key_field(*lists) -> str | None:
    """A field that names every element of every list uniquely (records such as operations or files)."""
    for field in ("id", "file", "name", "path"):
        if all(all(isinstance(item, dict) and isinstance(item.get(field), str) for item in items)
               and len({item[field] for item in items}) == len(items) for items in lists):
            return field
    return None


def _text(value) -> str:
    if value is _MISSING:
        return "<missing>"
    return json.dumps(value, sort_keys=True, ensure_ascii=False)


def merge_json(base, ours, theirs, path="$", trust_files=False):
    """Three-way merge of JSON values: a side's change wins over the base; objects merge per key; lists of
    records merge per record key; other lists keep both sides' additions and drop either side's removals;
    a value both sides changed differently raises Conflict."""
    # Trust-file counts are independent changes to a measured ledger. Apply both deltas even when
    # they happen to have the same value; a deletion versus a change still reaches Conflict below.
    if (trust_files and type(ours) is int and type(theirs) is int
            and (base is _MISSING or type(base) is int)):
        return ours + theirs - (0 if base is _MISSING else base)
    if ours is _MISSING or theirs is _MISSING:
        if ours is theirs:
            return ours
    elif _text(ours) == _text(theirs) and not (trust_files and isinstance(ours, dict)):
        return ours
    if base is not _MISSING and ours is not _MISSING and _text(base) == _text(ours):
        return theirs
    if base is not _MISSING and theirs is not _MISSING and _text(base) == _text(theirs):
        return ours
    if base is _MISSING and ours is _MISSING:
        return theirs
    if base is _MISSING and theirs is _MISSING:
        return ours
    if isinstance(ours, dict) and isinstance(theirs, dict) and isinstance(base, (dict, type(_MISSING))):
        base = base if isinstance(base, dict) else {}
        merged = {}
        for key in [*ours, *(k for k in theirs if k not in ours), *(k for k in base if k not in ours and k not in theirs)]:
            value = merge_json(base.get(key, _MISSING), ours.get(key, _MISSING), theirs.get(key, _MISSING),
                               f"{path}.{key}", trust_files and (path != "$" or key == "files"))
            if value is not _MISSING:
                merged[key] = value
        if list(ours) == sorted(ours) and list(theirs) == sorted(theirs):  # a sorted map stays sorted
            merged = dict(sorted(merged.items()))
        return merged
    if isinstance(ours, list) and isinstance(theirs, list) and isinstance(base, (list, type(_MISSING))):
        base = base if isinstance(base, list) else []
        field = _key_field(base, ours, theirs)
        if field is not None:
            merged = merge_json({b[field]: b for b in base}, {o[field]: o for o in ours},
                                {t[field]: t for t in theirs}, path, trust_files)
            return list(merged.values())  # in key order when both sides were (the map merge keeps it)
        before = {_text(item) for item in base}
        removed = (before - {_text(item) for item in ours}) | (before - {_text(item) for item in theirs})
        merged, keys = [], set()
        for item in [*ours, *theirs]:
            key = _text(item)
            if key not in removed and key not in keys:
                merged.append(item)
                keys.add(key)
        if all(type(item) is str for item in merged) and ours == sorted(ours) and theirs == sorted(theirs):
            merged.sort()
        return merged
    raise Conflict(f"{path}: both sides changed it ({_text(ours)[:80]} / {_text(theirs)[:80]})")


def _json_format(text: str) -> tuple:
    """(indent, ensure_ascii) that reproduce `text` from its value, else the indent of its second line and
    whether it escapes non-ASCII text."""
    value = json.loads(text)
    for indent in (2, 1, None, 4):
        for ascii_ in (False, True):
            if json.dumps(value, indent=indent, ensure_ascii=ascii_) + "\n" == text:
                return indent, ascii_
    lines = text.splitlines()
    second = lines[1] if len(lines) > 1 else ""
    return (len(second) - len(second.lstrip(" ")) or None), "\\u" in text


# Values derived from the rest of a JSON ledger: both sides of a merge change them, so the merge ignores them
# and recomputes them from the merged ledger. {path: ((keys to the value, its function), ...)}.
def _decoder_total(manifest: dict) -> int:
    # Importing assurance_manifest loads ve.assurance, which reads the still-conflicted manifest
    # during --resolve. Keep this arithmetic pure until every merged file has been written.
    return sum(end - start + 1 for entry in manifest["lean_decoders"]["files"]
               for start, end in entry["ranges"])


def _trust_totals(baseline: dict) -> dict:
    sys.path.insert(0, str(ROOT / "tools"))
    from trust_map import totals
    return totals(baseline["files"])


def _trust_budget(baseline: dict) -> dict:
    sys.path.insert(0, str(ROOT / "tools"))
    from trust_map import budget
    return budget(_trust_totals(baseline))


def _check_concurrent_trust_allowances(base: dict, ours: dict, theirs: dict) -> None:
    """A pending allowance may be folded into file counts on at most one side.

    `trust_map.py --write` removes each signed entry after measuring the tree. If both
    branches consume the same base entry, adding their file deltas counts that growth
    twice. No per-file merge can distinguish that shared growth from independent work.
    """
    if not all(isinstance(side, dict) for side in (base, ours, theirs)):
        return
    counts = [Counter(_text(entry) for entry in side.get("signed", []))
              for side in (base, ours, theirs)]
    for entry, n in counts[0].items():
        if counts[1][entry] < n and counts[2][entry] < n:
            raise Conflict(f"$.signed: both sides consumed base allowance {entry[:80]}")


DERIVED = {
    "ve/assurance-manifest.json": ((("lean_decoders", "total_lines"), _decoder_total),),
    "docs/trust-baseline.json": ((("totals",), _trust_totals), (("budget",), _trust_budget)),
}


# The key a ledger's derived values are computed from. AR-4's budget file has no per-file counts: its budget is
# the merge train's measurement (`trust_map.py --write`), merged as a value, not derived from the file.
DERIVED_FROM = {"docs/trust-baseline.json": "files"}


def _derived(path: str, value, new=None):
    """Set the derived value of `value` (a ledger) to `new`, or, with `new` None, to its recomputation."""
    source = DERIVED_FROM.get(path)
    if path not in DERIVED or not isinstance(value, dict) or (source is not None and source not in value):
        return value
    for keys, compute in DERIVED[path]:
        node = value
        for key in keys[:-1]:
            node = node.get(key) if isinstance(node, dict) else None
        if isinstance(node, dict) and keys[-1] in node:
            node[keys[-1]] = compute(value) if new is None else new
    return value


# The derived block of a `keyed-lines` file: lines whose first element is one of these modes.
DERIVED_LINES = {"tests/data/route-cases.jsonl": ("english.statement",)}


def _line_key(line: str) -> tuple[object, tuple]:
    """(the line's mode, its group): the group is (mode, case id), or the whole line for a line without an id."""
    try:
        value = json.loads(line)
    except ValueError:
        raise Conflict(f"not a JSON line: {line[:80]}") from None
    mode = value[0] if isinstance(value, list) and value else None
    case = value[1] if isinstance(value, list) and len(value) > 1 else None
    if isinstance(mode, str) and isinstance(case, dict) and isinstance(case.get("id"), str):
        return mode, (mode, case["id"])
    return mode, ("", line)


def merge_keyed_lines(base: str, ours: str, theirs: str, derived: tuple = (), resolving: bool = False) -> str:
    """Three-way merge of a recorded JSON-lines file. The lines whose first element is in `derived` are the
    writer's block, after every recorded line, merged as a `derived` file: a one-sided change is taken; a
    two-sided one raises Conflict unless `resolving` (then ours, which the writer rewrites next). The recorded
    lines merge by group (`_line_key`, the lines sharing a key, in order): a group one side changed takes that
    side, both sides' equal change is taken, and a group both sides changed differently raises Conflict. Ours'
    lines keep their places, a group changed by theirs replaces ours' first line of it, and theirs' new groups
    follow, in theirs' order."""
    def split(text: str) -> tuple[list[str], list[str], dict]:
        recorded, block, groups = [], [], {}
        for line in text.splitlines():
            if not line.strip():
                continue
            mode, key = _line_key(line)
            if mode in derived:
                block.append(line)
            else:
                recorded.append(line)
                groups.setdefault(key, []).append(line)
        return recorded, block, groups

    _, base_block, before = split(base)
    lines, block, mine = split(ours)
    other_lines, other_block, other = split(theirs)
    if block != other_block and base_block != other_block:
        if base_block == block:
            block = other_block
        elif not resolving:
            raise Conflict(f"the {'/'.join(derived)} block: both sides changed it (its writer settles it)")
    merged = {}
    for key in dict.fromkeys([*mine, *other, *before]):
        b, o, t = before.get(key, []), mine.get(key, []), other.get(key, [])
        if o == t or b == t:
            merged[key] = o
        elif b == o:
            merged[key] = t
        else:
            raise Conflict(f"recorded case {key[0]}/{key[1][:60]}: both sides changed it differently")
    out, placed = [], set()
    for line in lines:
        key = _line_key(line)[1]
        if merged[key] == mine[key]:
            out.append(line)
        elif key not in placed:
            out.extend(merged[key])
            placed.add(key)
    for key in dict.fromkeys(_line_key(line)[1] for line in other_lines):
        if key not in mine:
            out.extend(merged[key])
    return "".join(f"{line}\n" for line in out + block)


def _merge_file(base: str, ours: str, theirs: str, *options: str) -> tuple[str, bool]:
    """git merge-file's (merged text, clean) of the three texts."""
    with tempfile.TemporaryDirectory(prefix="ve-merge-") as directory:
        files = []
        for name, text in (("ours", ours), ("base", base), ("theirs", theirs)):
            file = Path(directory) / name
            file.write_text(text)
            files.append(str(file))
        done = subprocess.run(["git", "merge-file", *options, "-p", *files], capture_output=True, text=True)
        return done.stdout, done.returncode == 0


def merge_text(path: str, base: str, ours: str, theirs: str, resolving: bool = False) -> tuple[str, bool]:
    """(merged text, clean) of a generated file by its entry's strategy. `resolving`: `--resolve`'s merge, whose
    writers run next (a `derived` file takes ours); otherwise git's driver, after which no writer runs."""
    entry = owner(path)
    if entry is None or entry.merge == "regenerate":
        return ours, True
    if entry.merge == "union":
        return _merge_file(base, ours, theirs, "--union")
    if entry.merge == "derived":
        if ours == theirs or base == theirs:
            return ours, True
        if base == ours:
            return theirs, True
        # Both sides changed it differently: only its writer on the merged tree knows the answer.
        return (ours, True) if resolving else _merge_file(base, ours, theirs)
    if entry.merge == "keyed-lines":
        try:
            return merge_keyed_lines(base, ours, theirs, DERIVED_LINES.get(path, ()), resolving), True
        except Conflict as exc:
            print(f"{path}: {exc}", file=sys.stderr)
            return ours if resolving else _merge_file(base, ours, theirs)[0], False
    sides = [_derived(path, json.loads(text), 0) if text.strip() else _MISSING for text in (base, ours, theirs)]
    try:
        if path == "docs/trust-baseline.json":
            _check_concurrent_trust_allowances(*sides)
        merged = _derived(path, merge_json(*sides, trust_files=path == "docs/trust-baseline.json"))
    except Conflict as exc:
        print(f"{path}: {exc}", file=sys.stderr)
        return ours, False
    if path == ASSURANCE_MANIFEST:  # its own layout, whatever layout a side was left in
        return manifest_text(merged), True
    indent, ascii_ = _json_format(ours)
    return json.dumps(merged, indent=indent, ensure_ascii=ascii_) + "\n", True


def merge_driver(base: str, ours: str, theirs: str, path: str) -> int:
    """git's `ve-generated` driver: write the merge of %O and %B into %A; exit 1 on a conflict."""
    read = lambda name: Path(name).read_text() if Path(name).is_file() else ""  # noqa: E731
    text, clean = merge_text(path, read(base), read(ours), read(theirs))
    Path(ours).write_text(text)
    return 0 if clean else 1


def install_driver() -> int:
    for key, value in ((f"merge.{DRIVER}.name", "VE generated files: merge by strategy, then regenerate"),
                       (f"merge.{DRIVER}.driver", "python3 tools/regen_generated.py --merge-driver %O %A %B %P")):
        subprocess.run(["git", "config", key, value], cwd=ROOT, check=True)
    print(f"installed merge driver {DRIVER}")
    return 0


# Running writers and checks


class RegenLog:
    """The timing log of one run (module docstring): `record` appends one line per entry run. Every failure to
    find or write the log is swallowed: the log never changes the run."""

    NAME = "ve-regen-log.jsonl"

    def __init__(self, mode: str) -> None:
        self.mode, self.root, self.path, self.head = mode, ROOT, None, None
        try:
            self.path = self._path()
            if self.path is not None:
                done = subprocess.run(["git", "rev-parse", "HEAD"], cwd=self.root, capture_output=True, text=True)
                self.head = done.stdout.strip() if done.returncode == 0 else None
        except Exception:  # noqa: BLE001 - the log never changes the run
            self.path = None

    def _path(self) -> Path | None:
        setting = os.environ.get("VE_REGEN_LOG")
        if setting == "off":
            return None
        if setting:
            return Path(setting)
        tools = Path(__file__).resolve().parent
        for folder in (str(tools.parent), str(tools)):  # cache_store and its HANG_TIMEOUT (tests/subprocesses.py)
            if folder not in sys.path:
                sys.path.append(folder)
        import cache_store
        common = cache_store.git_common_directory(self.root)
        return None if common is None else common / self.NAME

    def record(self, phase: str, entry: str, seconds: float, rc: int) -> None:
        if self.path is None:
            return
        line = {"t": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime()), "mode": self.mode, "phase": phase,
                "entry": entry, "seconds": round(seconds, 3), "rc": rc, "head": self.head,
                "worktree": str(self.root)}
        try:
            with self.path.open("a") as log:
                log.write(json.dumps(line) + "\n")
        except Exception:  # noqa: BLE001 - the log never changes the run
            pass


def _timed(log: RegenLog | None, phase: str, entry: Generated, run) -> int:
    """`run()`'s exit code; with a log, its time recorded under `entry` and `phase`."""
    start = time.monotonic()
    code = run()
    if log is not None:
        log.record(phase, entry.name, time.monotonic() - start, code)
    return code


def _run(entry: Generated, steps, root: Path = ROOT, environment: dict | None = None) -> int:
    """Run `steps` in order, with `environment` added to this process's for their duration."""
    saved = {name: os.environ.get(name) for name in environment or ()}
    os.environ.update(environment or {})
    try:
        for step in steps:
            if isinstance(step, str):  # a function of this module
                code = globals()[step]()
            else:
                code = subprocess.run(list(step), cwd=root / entry.cwd).returncode
            if code:
                return code
        return 0
    finally:
        for name, value in saved.items():
            if value is None:
                os.environ.pop(name, None)
            else:
                os.environ[name] = value


def _check_by_rewriting(entry: Generated, root: Path = ROOT) -> int:
    """Rewrite the entry's files, compare them with the committed ones, and put the committed ones back."""
    before = {path: path.read_bytes() for path in owned_files(entry, root)}
    try:
        code = _run(entry, entry.write, root)
        after = {path: path.read_bytes() for path in owned_files(entry, root)}
    finally:
        for path in set(owned_files(entry, root)) - set(before):
            path.unlink()
        for path, data in before.items():
            path.write_bytes(data)
    if code:
        return code
    stale = sorted(str(path.relative_to(root)) for path in before.keys() | after.keys()
                   if before.get(path) != after.get(path))
    for path in stale:
        print(f"{entry.name}: {path} is stale", file=sys.stderr)
    return 1 if stale else 0


# The Lean service before the entries that start it


SERVICE_TARGET = "ve_service"                   # the Lake target ve/backends/lean_service.py runs
BUILD, PINS = "lake-build", "checker-pins"      # the entries whose steps build it and pin it
FIX = "uv run python tools/regen_generated.py --write --only lake-build --only checker-pins (or --write)"


def entry_named(name: str) -> Generated:
    return next(entry for entry in GENERATED if entry.name == name)


GATE_PY = ("uv", "run", "--frozen", "--no-sync", "python")   # the release gate's interpreter


def gate_commands(stage: str) -> list[list[str]]:
    """The commands the release gate runs at `stage` (tools/gate.py): the check of every entry whose `fresh` is
    `gate:<stage>`, each as the entry writes it with the gate's interpreter for `PY`. One owner for the command,
    so the stage an entry names runs that entry's whole check, never a part of it (kb-regen-closure-check F2:
    the gate ran `kernel_closure.py --check` alone while the entry's `fresh` claimed its `--fresh` half too)."""
    commands = []
    for entry in GENERATED:
        if entry.fresh != f"gate:{stage}":
            continue
        if entry.cwd != "." or not entry.check or not all(
                isinstance(argv, tuple) and argv[:1] == (PY,) for argv in entry.check):
            raise ValueError(f"{entry.name}: a gate stage runs only `PY` commands from the repository root")
        commands.extend([*GATE_PY, *argv[1:]] for argv in entry.check)
    if not commands:
        raise ValueError(f"no entry names the gate stage {stage!r} (`fresh`)")
    return commands


def _service_current() -> bool:
    """Whether Lake has nothing to rebuild for ve_service: the build entry's own command with `--no-build`, which
    exits 3 when the target is missing or out of date. True when Lake cannot be run here: then the pin alone
    decides, as the service client does."""
    build = entry_named(BUILD)
    try:
        return subprocess.run([*build.write[0], "--no-build", SERVICE_TARGET], cwd=ROOT / build.cwd,
                              stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL).returncode == 0
    except OSError:
        return True


def _lean_files(entry: Generated) -> dict[Path, bytes]:
    """The entry's files under lean/ that a build may read (all but the pins)."""
    return {path: path.read_bytes() for path in owned_files(entry)
            if path.relative_to(ROOT).parts[0] == "lean" and path != ROOT / PIN_FILE}


class _Service:
    """ve_service across one run. A command that starts it needs it built from the tree as it is then (Lake
    decides) and pinned in lean/checkers.lock. `ready` makes it so by running the build entry's and the pin
    entry's own steps; Lake is asked again only after the run changed a Lean file. `prune` removes, at the end,
    the pins `ready` added that are not the final build, so the lock ends as an in-order run leaves it."""

    def __init__(self, log: RegenLog | None = None) -> None:
        self.current: bool | None = None    # Lake's answer; None: not asked since the tree changed
        self.added: set[str] = set()         # the ve_service pins `ready` added
        self.log = log

    def problem(self) -> tuple[str, str] | None:
        """(the entry that fixes it, why the service cannot start), or None when it can."""
        if self.current is None:
            self.current = _service_current()
        digest = _service_digest()
        if digest is None:
            return BUILD, "ve_service is not built"
        if not self.current:
            return BUILD, (f"the built ve_service {digest} is not current for the Lean sources "
                           f"(lake build --no-build {SERVICE_TARGET})")
        if digest not in _lock().get("ve_service", ()):
            return PINS, f"the built ve_service {digest} is not pinned in lean/checkers.lock"
        return None

    def ready(self) -> str | None:
        """Build and pin the service unless it can start; the name of a failed entry, or None."""
        problem = self.problem()
        if problem is None:
            return None
        print(f"== bootstrap: {problem[1]}; running {BUILD} and {PINS} first", flush=True)
        before = set(_lock().get("ve_service", ()))
        for name in (BUILD, PINS):
            entry = entry_named(name)
            # The Rust pin stays the pin entry's own, in its place in the run.
            if _timed(self.log, "bootstrap", entry, lambda: _run(
                    entry, entry.write, environment={"VE_REGEN_NO_RUST": "1"} if name == PINS else None)):
                return name
        self.added |= set(_lock().get("ve_service", ())) - before
        self.current = None
        problem = self.problem()
        if problem is not None:
            print(f"regen_generated: after {BUILD} and {PINS}: {problem[1]}", file=sys.stderr)
            return problem[0]
        return None

    def ran(self, entry: Generated, changed: bool) -> None:
        """`entry` ran its writer; `changed`: it changed a Lean file. Its own build makes ve_service current
        (its step builds the default targets, ve_service among them)."""
        if entry.name == BUILD:
            self.current = True
        elif changed:
            self.current = None

    def prune(self) -> None:
        stale = self.added - {_service_digest()}
        if stale:
            lock = _lock()
            lock["ve_service"] = [pin for pin in lock.get("ve_service", ()) if pin not in stale]
            _write_lock(lock)
            print(f"== unpinned the bootstrap's ve_service builds that are not the final build: {', '.join(sorted(stale))}",
                  flush=True)


def selected(only, skip, at_merge: bool = False) -> list[Generated]:
    names = {entry.name for entry in GENERATED}
    unknown = (set(only or ()) | set(skip or ())) - names
    if unknown:
        raise SystemExit(f"unknown entries: {sorted(unknown)} (see --list)")
    return [entry for entry in GENERATED if (not only or entry.name in only) and entry.name not in (skip or ())
            and (entry.at_merge or not at_merge)]


def write(entries, log: RegenLog | None = None) -> list[str]:
    failed, service = [], _Service(log)
    try:
        for entry in entries:
            if entry.write is None:
                continue
            if entry.service == "write":
                cause = service.ready()
                if cause is not None:
                    failed.append(cause)
                    break
            print(f"== write {entry.name}", flush=True)
            lean = _lean_files(entry)
            if _timed(log, "write", entry, lambda: _run(entry, entry.write)):
                failed.append(entry.name)
                break  # later entries read this one's output
            service.ran(entry, _lean_files(entry) != lean)
    finally:
        service.prune()
    return failed


def check(entries, log: RegenLog | None = None) -> tuple[list[str], list[str]]:
    """(the failed entries, the entries not checked because the service cannot start). Writes no tracked file."""
    failed, unchecked, problem = [], [], None
    service = _Service()
    for entry in entries:
        print(f"== check {entry.name}", flush=True)
        if entry.service and service.current is None:  # asked once, before the first entry that starts it
            problem = service.problem()
            if problem is not None:
                print(f"regen_generated: {problem[1]}: the entries that start it are not checked; fix: {FIX}",
                      file=sys.stderr, flush=True)
                failed.append(problem[0])
        if entry.service and problem is not None:
            print(f"{entry.name}: not checked: needs the pinned service", flush=True)
            unchecked.append(entry.name)
            continue
        if entry.check is not None:
            code = _timed(log, "check", entry, lambda: _run(entry, entry.check))
        elif entry.write is not None:
            code = _timed(log, "check", entry, lambda: _check_by_rewriting(entry))
        else:
            continue
        if code:
            if entry.advisory:
                print(f"WARN: {entry.name} is stale (regenerated on merge)", flush=True)
            else:
                failed.append(entry.name)
    return list(dict.fromkeys(failed)), unchecked


# Finishing a merge


def _git(root: Path, *args) -> str:
    return subprocess.run(["git", *args], cwd=root, capture_output=True, text=True, check=True).stdout


def _stage(root: Path, path: str, number: int) -> str:
    done = subprocess.run(["git", "show", f":{number}:{path}"], cwd=root, capture_output=True, text=True)
    return done.stdout if done.returncode == 0 else ""


EMPTY_TREE = "4b825dc642cb6eb9a060e54bf8d69288fbee4904"


def changed_on_both_sides(root: Path, patterns) -> set[str]:
    """The paths matching `patterns` that the merge in progress's two sides each changed, differently: the files
    whose merge stops without the driver, still known after an earlier `--resolve --only ...` staged them."""
    if not patterns:
        return set()
    base = subprocess.run(["git", "merge-base", "HEAD", "MERGE_HEAD"], cwd=root, capture_output=True,
                          text=True).stdout.split()
    specs = [f":(glob){pattern}" for pattern in patterns]
    diff = lambda a, b: set(_git(root, "diff", "--name-only", "--no-renames", a, b, "--", *specs).split())  # noqa: E731
    start = base[0] if base else EMPTY_TREE
    return diff(start, "HEAD") & diff(start, "MERGE_HEAD") & diff("HEAD", "MERGE_HEAD")


_HASH = "<hash>"


def _mask(value, keys):
    """`value` with the value of each key in `keys`, at any depth, replaced by one placeholder."""
    if isinstance(value, dict):
        return {key: _HASH if key in keys else _mask(item, keys) for key, item in value.items()}
    if isinstance(value, list):
        return [_mask(item, keys) for item in value]
    return value


def _first_difference(a, b, path: str = "$") -> str | None:
    """The first key path at which two JSON values differ (object key order aside), or None."""
    if isinstance(a, dict) and isinstance(b, dict):
        keys = [*a, *(key for key in b if key not in a)]
        found = (_first_difference(a.get(key, _MISSING), b.get(key, _MISSING), f"{path}.{key}") for key in keys)
    elif isinstance(a, list) and isinstance(b, list):
        at = lambda items, i: items[i] if i < len(items) else _MISSING  # noqa: E731
        found = (_first_difference(at(a, i), at(b, i), f"{path}[{i}]") for i in range(max(len(a), len(b))))
    else:
        return None if _text(a) == _text(b) else path
    return next((difference for difference in found if difference is not None), None)


def _masked_json(text: str, keys):
    return _mask(json.loads(text), keys) if text.strip() else _MISSING


def _masked_merges(root: Path, entries, unmerged) -> dict:
    """{path: the three-way merge of its masked base, ours and theirs} for each `masked` file of `entries` that both
    sides changed: the index stages of a conflicted path, else the commits (an earlier `--resolve --only ...`
    staged it). Raises Conflict, or ValueError on a side that is not JSON."""
    masked = {path: keys for entry in entries for path, keys in entry.masked}
    conflicted = set(unmerged) | changed_on_both_sides(root, list(masked))
    merges = {}
    for path, keys in masked.items():
        if path not in conflicted:
            continue
        if path in unmerged:
            texts = [_stage(root, path, number) for number in (1, 2, 3)]
        else:
            bases = subprocess.run(["git", "merge-base", "HEAD", "MERGE_HEAD"], cwd=root, capture_output=True,
                                   text=True).stdout.split()
            texts = [_show(root, revision, path) if revision else ""
                     for revision in (bases[0] if bases else None, "HEAD", "MERGE_HEAD")]
        try:
            merges[path] = merge_json(*(_masked_json(text, keys) for text in texts))
        except Conflict as exc:
            raise Conflict(f"{path}: {exc}") from None
        except ValueError as exc:
            raise ValueError(f"{path}: a side is not JSON ({exc})") from None
    return merges


def _check_masked(root: Path, entries, merges: dict) -> str | None:
    """None when every file of `merges`, as the writers left it with its hash keys masked, equals its merge; else
    the file and the first differing key path."""
    keys = {path: hashes for entry in entries for path, hashes in entry.masked}
    for path, merged in merges.items():
        file = root / path
        try:
            regenerated = _masked_json(file.read_text() if file.is_file() else "", keys[path])
        except ValueError:
            return f"{path}: not JSON"
        difference = _first_difference(regenerated, merged)
        if difference is not None:
            return f"{path} at {difference}"
    return None


def _show(root: Path, revision: str, path: str) -> str:
    done = subprocess.run(["git", "show", f"{revision}:{path}"], cwd=root, capture_output=True, text=True)
    return done.stdout if done.returncode == 0 else ""


def _snapshot(root: Path, paths) -> tuple:
    """The index and the work-tree bytes of `paths` and of every generated file, for `_restore`."""
    index = root / _git(root, "rev-parse", "--git-path", "index").strip()
    names = {*paths, *(str(file.relative_to(root)) for entry in GENERATED for file in owned_files(entry, root))}
    return index, index.read_bytes(), {name: (root / name).read_bytes() if (root / name).is_file() else None
                                       for name in names}


def _restore(root: Path, snapshot: tuple) -> None:
    """Put back the index and work-tree files `_snapshot` saved, removing generated files written since."""
    index, data, files = snapshot
    for entry in GENERATED:
        for file in owned_files(entry, root):
            if str(file.relative_to(root)) not in files:
                file.unlink()
    for name, content in files.items():
        if content is None:
            (root / name).unlink(missing_ok=True)
        else:
            (root / name).parent.mkdir(parents=True, exist_ok=True)
            (root / name).write_bytes(content)
    index.write_bytes(data)


def resolve(entries, root: Path = ROOT, log: RegenLog | None = None, only=None) -> int:
    """Finish the merge in progress in `root` (see the module docstring); `entries` are the writers and checks
    to run after the conflicted generated files are merged, an `on_conflict` one only when `only` names it or
    both sides changed one of its files."""
    if subprocess.run(["git", "rev-parse", "-q", "--verify", "MERGE_HEAD"], cwd=root,
                      capture_output=True).returncode:
        print("regen_generated --resolve: no merge in progress (run git merge --no-commit first)", file=sys.stderr)
        return 2
    unmerged = sorted(set(_git(root, "diff", "--name-only", "--diff-filter=U").split()))
    retired = [path for path in unmerged if path in RETIRED]
    unmerged = [path for path in unmerged if path not in RETIRED]
    others = [path for path in unmerged if owner(path) is None]
    if others:
        print("regen_generated --resolve: conflicts outside the generated files (agent sync needed):",
              *others, sep="\n  ", file=sys.stderr)
        return 2
    slow = [pattern for entry in entries if entry.on_conflict and entry.name not in (only or ()) for pattern in entry.paths]
    entries = on_demand(entries, only, set(unmerged) | changed_on_both_sides(root, slow))
    merged = {}
    for path in unmerged:
        text, clean = merge_text(path, _stage(root, path, 1), _stage(root, path, 2), _stage(root, path, 3),
                                 resolving=True)
        if not clean:
            print(f"regen_generated --resolve: {path} needs a person or the sync agent", file=sys.stderr)
            return 2
        merged[path] = text
    try:  # a value of a masked file both sides changed differently: no writer can settle it
        merges = _masked_merges(root, entries, unmerged)
    except (Conflict, ValueError) as exc:
        print(f"regen_generated --resolve: {exc}: needs a person or the sync agent", file=sys.stderr)
        return 2
    saved = _snapshot(root, [*unmerged, *retired]) if merges else None
    for path, text in merged.items():  # nothing is written unless every conflicted file merged
        (root / path).write_text(text)
        print(f"resolved {path} ({owner(path).merge})")
    for path in retired:
        _git(root, "rm", "-q", "-f", "--", path)
        print(f"resolved {path} (deleted: {RETIRED[path]})")
    failed, unchecked = write(entries, log), []
    declined = None if failed or not merges else _check_masked(root, entries, merges)
    if declined is not None:
        _restore(root, saved)
        print(f"regen_generated --resolve: {declined}: the regenerated file differs from the three-way merge of "
              "its two sides outside its hash fields; the conflicted merge is restored (agent sync needed)",
              file=sys.stderr)
        return 2
    for path in merges if not failed else ():
        print(f"checked {path}: the three-way merge of its two sides outside its hash fields")
    if not failed:
        failed, unchecked = check(entries, log)
    if failed or unchecked:
        print(f"regen_generated --resolve: failed: {', '.join(failed + unchecked)}", file=sys.stderr)
        return 1
    tracked = set(_git(root, "ls-files").split())
    # Only patterns that name a file (git refuses a pathspec that matches nothing).
    patterns = [f":(glob){pattern}" for entry in GENERATED for pattern in entry.paths
                if any(root.glob(pattern)) or any(fnmatch.fnmatchcase(name, pattern) for name in tracked)]
    _git(root, "add", "-A", "--", *unmerged, *patterns)
    remaining = _git(root, "diff", "--name-only", "--diff-filter=U").split()
    if remaining:
        print("regen_generated --resolve: still unmerged:", *remaining, file=sys.stderr)
        return 1
    print("regen_generated --resolve: generated files merged, regenerated and checked; commit with "
          "git commit --no-edit")
    return 0


def listing() -> str:
    rows = []
    for entry in GENERATED:
        show = lambda steps: "; ".join(  # noqa: E731
            f"{step}() in this script" if isinstance(step, str) else
            " ".join("python" if part == PY else part for part in step) for step in steps) if steps else "-"
        rows.append(f"{entry.name} [{entry.merge}] {', '.join(entry.paths) or '(no files)'}\n"
                    f"    write: {show(entry.write)}{'  (cwd ' + entry.cwd + ')' if entry.cwd != '.' else ''}\n"
                    f"    check: {show(entry.check) if entry.check else 'rewrite and compare' if entry.write else '-'}"
                    + (f"\n    fresh: {entry.fresh}" if entry.fresh else "")
                    + (f"\n    service: its {'writer (and so its check)' if entry.service == 'write' else 'check'} "
                       "starts the Lean service" if entry.service else "")
                    + ("\n    check: advisory on branches" if entry.advisory else "")
                    + ("\n    writer: the merge train (read through inventory_path)" if entry.writer == "train" else "")
                    + ("\n    at merge: refreshed on every merge candidate (--at-merge)" if entry.at_merge else "")
                    + ("\n    on conflict: run only when its files conflict or --only names it" if entry.on_conflict else "")
                    + (f"\n    note: {entry.note}" if entry.note else ""))
    return "\n".join(rows)


def main(argv=None) -> int:
    parser = argparse.ArgumentParser(description=__doc__.split("\n")[0])
    action = parser.add_mutually_exclusive_group(required=True)
    action.add_argument("--list", action="store_true")
    action.add_argument("--write", action="store_true")
    action.add_argument("--check", action="store_true")
    action.add_argument("--resolve", action="store_true")
    action.add_argument("--merge-driver", nargs=4, metavar=("BASE", "OURS", "THEIRS", "PATH"))
    action.add_argument("--install-driver", action="store_true")
    action.add_argument("--owner", metavar="PATH", help="print the entry that owns PATH")
    action.add_argument("--names", action="store_true", help="print the selected entries' names, one per line")
    parser.add_argument("--only", action="append", metavar="NAME")
    parser.add_argument("--skip", action="append", metavar="NAME")
    parser.add_argument("--at-merge", action="store_true",
                        help="select only the entries refreshed on every merge candidate (`at_merge`)")
    args = parser.parse_args(argv)
    if args.list:
        print(listing())
        return 0
    if args.owner:
        entry = owner(args.owner)
        print(entry.name if entry else "-")
        return 0 if entry else 1
    if args.merge_driver:
        return merge_driver(*args.merge_driver)
    if args.install_driver:
        return install_driver()
    entries = selected(args.only, args.skip, args.at_merge)
    if not args.resolve:  # --resolve adds the on_conflict entries whose files conflict
        entries = on_demand(entries, args.only)
    if args.names:
        print("\n".join(entry.name for entry in entries))
        return 0
    log = RegenLog("resolve" if args.resolve else "write" if args.write else "check")
    if args.resolve:
        return resolve(entries, log=log, only=args.only)
    failed, unchecked = (write(entries, log), []) if args.write else check(entries, log)
    if failed or unchecked:
        print(f"regen_generated: failed: {', '.join(failed)}"
              + (f"; not checked (needs the pinned service): {', '.join(unchecked)}" if unchecked else ""),
              file=sys.stderr)
        return 1
    print(f"regen_generated: {'wrote' if args.write else 'checked'} {len(entries)} entries")
    return 0


if __name__ == "__main__":
    sys.exit(main())
