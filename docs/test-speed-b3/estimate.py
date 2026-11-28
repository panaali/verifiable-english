"""A retrospective ESTIMATE of B3's saving on fix rounds (not the activation evidence, which only shadow rows
written beside live full gates can give: tools/since_pass.py).

For 14 fixed pairs of consecutive fix-round commits (P, H) from the loop records, at most 5 first-parent steps
apart, it compares the selection for P..H (the rule, as if P had passed) with today's for merge-base..H, both by
tools/select_tests.py over B2's saved v7 coverage map with `assume_fresh` (the map treated as recorded at the
base, as docs/test-speed-b2/shadow.py does; an estimate, not a safe selection). Test time is the map's recorded
seconds per unit. Whether P's gate passed is not known: this measures the selection sizes only.

    uv run python docs/test-speed-b3/estimate.py --write    # evidence/estimate.json
    uv run python docs/test-speed-b3/estimate.py --check    # its totals and medians from its saved rows
"""
from __future__ import annotations

import argparse
import hashlib
import json
from pathlib import Path
import statistics
import subprocess
import sys

ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT / "tools"))
import select_tests  # noqa: E402
import test_map  # noqa: E402

MAP = ROOT / "docs/test-speed-b2/evidence/coverage-map.json.gz"
OUTPUT = Path(__file__).resolve().parent / "evidence/estimate.json"
# (loop, P = the commit the round before rechecked, H = the commit this round rechecked), from
# manage-agents/gate-records.jsonl on 2026-10-14: the 14 newest pairs with P an ancestor of H, 1 to 5 steps apart.
PAIRS = (
    ("lf-14b", "67bdc2bf5211a7120697f7e473b248747dae4c0a", "06a0cabc3df7e2bee7b73f64cc54ae55e22a4f82"),
    ("qa-q2b", "2d6eac72cd9227ff3b40a9aff7b2a6e615acc243", "53287fec7a6ce3fdd3a8c0d553d7e00998a301e2"),
    ("runner-portability", "fdcc61acc1484cfe597b56eb1c571f11405a6820", "de7f07daa3717ecc52d7b4d9666f36c0130fb8cc"),
    ("runner-portability", "de7f07daa3717ecc52d7b4d9666f36c0130fb8cc", "ede39f762c4110c8e9f68a60e1060ec74c41f45b"),
    ("rd-9b", "52215b09b2f13ffdb1652a51dc4a6aaf1dab0462", "78e0c37c54cb3e43e677f5898aeaec9904382069"),
    ("rd-9b", "78e0c37c54cb3e43e677f5898aeaec9904382069", "6d925eaa49b2665ad2e0f198a8262f61dfff81bd"),
    ("lf-16e", "fde2ef113869f5ad48edb550db7222fe47b75955", "a244f08379c7d6938353db62e5753ccbd06d5a6d"),
    ("lf-14d", "be0145f2a7884d82029ef959675d088881340cd2", "e598595ca032ed119f2776065e9408204c7e0db0"),
    ("qa-q2c", "5381b6a45bb8154a9f7c05963d034094a0b5ae57", "9c544e5a9427789c5cde00639af84b61c24526f4"),
    ("rd-9-c140740", "3c6d654fcd1f60f76dff6074051305699a13ba4b", "3b1c6bfc15978dbea5eb742be18beb00fdc906a9"),
    ("lf-16e-c141121", "a94d330cfc2c89c8d024fb31d80d095791bcf0af", "5d3fc69db3e2b1eca67c97dbd4bbac760e95727d"),
    ("rd-9-c141336", "ceaab1c488ae941923bfd54cafc21e3dcbb0dd34", "c93fd3e3590ade5d72c1269ea3731f05af1cfef6"),
    ("ts-B2", "c6dd1507cdbe075e7808e2ca7ad7917c5aac8d2e", "ac3b22bdcac63e5ab66f837460d0d447466e6a74"),
    ("arch-AR-4-c142031", "66415282ad13f3cb3b83daf6d69ecf1cde74a40e", "43909cfb6a467a1d657539183b402c15a19a3a00"),
)


def git(*args: str) -> str:
    return subprocess.run(("git", *args), cwd=ROOT, text=True, capture_output=True, check=True).stdout.strip()


def todays_base(head: str) -> str:
    """The merge base today's command used at `head`: with main as it was when the branch merged (the first
    parent of the main commit that merged it), or with main now when it has not merged."""
    merged = git("rev-list", "--first-parent", "--ancestry-path", "--reverse", f"{head}..main").splitlines()
    main = f"{merged[0]}^1" if merged else "main"
    return git("merge-base", head, main)


def seconds(selected: list[str], status: dict) -> float:
    return round(sum(status.get(unit, {}).get("seconds", 0.0) for unit in selected), 1)


def plan(base: str, head: str, coverage: dict) -> dict:
    paths = git("diff", "--no-renames", "--name-only", f"{base}...{head}").splitlines()
    changes = select_tests.read_changes(paths, base=base, after=head)
    found = select_tests.select(changes=changes, base=coverage["commit"], coverage=coverage, assume_fresh=True)
    return {"paths": len(paths), "selected": sorted(found["selected"]), "full": found["full"],
            "full_reasons": found["full_reasons"]}


def write() -> dict:
    coverage = test_map.load(MAP)
    status = coverage["status"]
    total = round(sum(row.get("seconds", 0.0) for row in status.values()), 1)
    rows = []
    for loop, anchor, head in PAIRS:
        base = todays_base(head)
        rule, today = plan(anchor, head, coverage), plan(base, head, coverage)
        rows.append({"loop": loop, "pass": anchor, "head": head, "merge_base": base,
                     "steps": int(git("rev-list", "--count", "--first-parent", f"{anchor}..{head}")),
                     "rule": {**rule, "seconds": seconds(rule["selected"], status)},
                     "today": {**today, "seconds": seconds(today["selected"], status)}})
        print(f"{loop}: rule {len(rule['selected'])} units {rows[-1]['rule']['seconds']} s; today "
              f"{len(today['selected'])} units {rows[-1]['today']['seconds']} s", flush=True)
    return {"schema": 1, "method": "retrospective estimate: fixed fix-round pairs, B2 v7 map, assume_fresh",
            "map_sha256": hashlib.sha256(MAP.read_bytes()).hexdigest(), "map_commit": coverage["commit"],
            "suite_seconds": total, "rows": rows, "summary": summary(rows, total)}


def summary(rows: list[dict], total: float) -> dict:
    rule = [row["rule"]["seconds"] / total for row in rows]
    today = [row["today"]["seconds"] / total for row in rows]
    return {"pairs": len(rows), "rule_median_share": round(statistics.median(rule), 3),
            "today_median_share": round(statistics.median(today), 3),
            "rule_mean_share": round(statistics.mean(rule), 3), "today_mean_share": round(statistics.mean(today), 3),
            # Units the rule selects that today's selection does not: P..H can change code that merge-base..H
            # leaves as main has it (a round that undoes an earlier round's edit). Adding them is safe.
            "rule_units_outside_today": sum(len(set(row["rule"]["selected"]) - set(row["today"]["selected"]))
                                            for row in rows)}


def check() -> int:
    saved = json.loads(OUTPUT.read_text())
    if [(row["loop"], row["pass"], row["head"]) for row in saved["rows"]] != list(PAIRS):
        print("the saved rows are not the fixed pairs", file=sys.stderr)
        return 1
    if hashlib.sha256(MAP.read_bytes()).hexdigest() != saved["map_sha256"]:
        print("the saved map digest differs", file=sys.stderr)
        return 1
    status = test_map.load(MAP)["status"]
    for row in saved["rows"]:
        for side in ("rule", "today"):
            if seconds(row[side]["selected"], status) != row[side]["seconds"]:
                print(f"{row['loop']}: {side} seconds differ from the map's", file=sys.stderr)
                return 1
    if summary(saved["rows"], saved["suite_seconds"]) != saved["summary"]:
        print("the saved summary differs from its rows", file=sys.stderr)
        return 1
    print(json.dumps(saved["summary"]))
    return 0


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    action = parser.add_mutually_exclusive_group(required=True)
    action.add_argument("--write", action="store_true")
    action.add_argument("--check", action="store_true")
    if parser.parse_args().write:
        OUTPUT.write_text(json.dumps(write(), indent=1) + "\n")
    return check()


if __name__ == "__main__":
    raise SystemExit(main())
