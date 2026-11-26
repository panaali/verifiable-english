# Fresh encoder field for the U11 calendar-year fix (row statute-latent-tour-gitlab-relocation-U11-days)

The fix (translation R20: unit 11's "no change to compensation" NO also requires every stay in the place to lie strictly
inside the year or to be stated not to run on across 31 December) reads the new stay fact "xyr" on the comp sub-cases
(cases.py need "comp": R012-2, R014-2, R015-2), which no earlier encoder entered. The field comes from one fresh Opus 5.5
encoder seat (claude-opus-5-5, the picker's pick: claude-worker-account-2), run in manage-agents tools-local/xfam-enc/sandbox.sh
(network only api.anthropic.com:443; the sandbox refuses a stage holding any sealed answer file or questions.jsonl, by name or
by content). The stage held only: prompt.txt (this directory), questions-enc.jsonl (539ee4c5..., the frozen encoder file) and
units.jsonl (b12c5f4f..., the 34 units). The seat saw no sealed directory, no questions.jsonl, no cases.py, no run or grade
file and no answer: the replay is not void.

| pass | account | prompt | output | when (UTC) | transcript sha256 |
|---|---|---|---|---|---|
| one (USED) | claude-worker-account-2 | prompt.txt | enc.jsonl (7294db30...) | 2026-11-26 21:12:43-21:13:17 | 8bbc711e1db33027... |

Result: 56 (case, stay) lines: xyr true 2 (R011's two halves, "dates that meet across 31 December"), false 30 (stays that
neither start on 1 January nor end on 31 December), null 24 (a stay from 1 January or to 31 December with no stay stated in
the adjoining year). All quotes are verbatim in their case facts (checked by the writer). Used: R012 Spain null and R014
Spain null (no fact entered), R015 Spain false. 0.04M CW MEASURED (delegate-cw.py on the transcript).

Workdir: ~/xfam-enc-runs/u11days-enc-20261126T204716Z (stage ~/xfam-enc-runs/u11days-stage-20261126T204716Z).
