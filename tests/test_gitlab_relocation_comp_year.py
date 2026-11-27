"""GitLab relocation (usecases/gitlab_relocation): unit 11's "no change to compensation" NO is for "temporary locations for
183 days or less", with no calendar-year limit, so it never holds for a stay that may run on across 31 December (row
statute-latent-tour-gitlab-relocation-U11-days, FL01 of the fidelity step on the U11-mail fix, manage-agents
reviews/spare/statute-corpus/fidelity-check/sweep/tour-gitlab-relocation/u11/fix-fidelity/FIDELITY.md; decision
reviews/dri-decisions-20261126-decide1829.md item 2).

Unit 11: "Working in a new location for more than 183 days will qualify as a long term relocation and your compensation and
employment agreement will be updated ... Any time spent in temporary locations for 183 days or less (short term
relocation) will not result in any change to compensation or employment agreements." Unlike unit 15 ("in a single calendar
year") it counts no year. The cases state a stay that crosses 31 December as two stays, one in each year (the brief), and
the translation counts the days of one year (R1, D9), so a 213-day stay split at 31 December gave a definite comp NO for
each year's part. The fix (translation R20): comp's NO also requires, for every stay in the place, that the stay lies
strictly inside the year (its first day after 1 January and its last day before 31 December) or that the case states it
does not run on across 31 December (fact "xyr" false). A stay that touches 1 January or 31 December with xyr stated true
or not stated gives no comp answer on the NO side (refused). The YES side (more than 183 days in the year) is unchanged:
days carried over only add days.

Each answer is derived by the use case's own runner (run.run_sub: the staged prover). On fidfix-tour-gitlab-relocation-
u11-1126 @ d44ade6c54 (the U11-mail fix) and on after-release f3ab467177 the named test fails by BEHAVIOUR (comp: a
definite no); the M22 test fails there because the planted error does not exist yet.
"""
from pathlib import Path

import pytest

from tests.usecase_scope import usecase_scope

UC = Path(__file__).resolve().parents[1] / "usecases" / "gitlab_relocation"

FORMS = {"comp": ("yn", "comp", "es"), "ltr": ("yn", "ltr", "es")}
# One 213-day stay in Spain, 1 September 2027 - 31 March 2028, stated (as the brief does) as two stays, one in each year.
PART_2027 = ("2027", [("2027-09-01", "2027-12-31")])      # 122 days
PART_2028 = ("2028", [("2028-01-01", "2028-03-31")])      # 91 days (2028 is a leap year)


@pytest.fixture(scope="module")
def uc():
    with usecase_scope(UC):
        import encode as E
        import run as R
        import translation as T
        yield E, R, T


def spain(uc, part, xyr=None):
    """The team member, the year, Spain (not named by the text, not on any list), no change of permanent location, mail
    stated not to go there, and the year's stated stays there; xyr: the stated "the stay runs on across 31 December" fact
    per stay (True / False), or None: not stated (the frozen encoder never entered it)."""
    E, _, _ = uc
    year, stays = part
    s = E.Sub().year(year)
    s.item("es", "place").fact("chg", "es", False).fact("mail", "es", False)
    for i, (a, b) in enumerate(stays):
        s.stay(f"s{i + 1}", "es", a, b)
        if xyr is not None:
            s.fact("xyr", f"s{i + 1}", xyr)
    return s


def ask(uc, spec, mutant=None):
    _, R, _ = uc
    sub = {"spec": spec, "questions": [{"qid": k, "form": f} for k, f in FORMS.items()]}
    return {k: v["answer"] for k, v in R.run_sub(sub, mutant)[0].items()}


def test_comp_of_stay_over_183_days_split_at_31_december_not_no(uc):
    """The row's named test (decide1829 item 2's condition): a 213-day temporary stay in Spain split at 31 December, with no
    change of permanent location and mail not delivered there. 'Will the stay change the compensation?' asked of either
    year's part is never NO (refused); the frozen rule said no (122 and 91 days are each <= 183)."""
    for part in (PART_2027, PART_2028):
        assert ask(uc, spain(uc, part))["comp"] == "OPEN", part[0]


def test_comp_stay_stated_to_run_on_refused(uc):
    """The case states the stay runs on across 31 December (xyr true): no comp NO either."""
    for part in (PART_2027, PART_2028):
        assert ask(uc, spain(uc, part, xyr=True))["comp"] == "OPEN", part[0]


def test_comp_boundary_stay_stated_not_to_run_on_still_no(uc):
    """Guard: a stay from 1 January that the case states did not begin in the previous year (xyr false), 183 days, gives
    the frozen answer: no change."""
    part = ("2028", [("2028-01-01", "2028-07-01")])           # 183 days, as R012
    assert ask(uc, spain(uc, part, xyr=False))["comp"] == "no"


def test_comp_interior_stay_still_no(uc):
    """Guard: a stay strictly inside the year (2 January - 30 December not touched) needs no xyr fact: 32 days, no."""
    part = ("2027", [("2027-03-01", "2027-04-01")])
    assert ask(uc, spain(uc, part))["comp"] == "no"


def test_comp_over_183_days_in_the_year_still_yes(uc):
    """Guard: the YES side is unchanged: 184 days to 31 December answer comp yes whatever xyr says (carrying a stay over
    only adds days)."""
    part = ("2027", [("2027-07-01", "2027-12-31")])           # 184 days, as R014
    for xyr in (True, False, None):
        assert ask(uc, spain(uc, part, xyr=xyr))["comp"] == "yes", xyr


def test_ltr_unchanged_by_this_fix(uc):
    """Guard: R7's long-term relocation reading is not touched by R20 (units 15 and 19 count 'in a single calendar year' /
    'in one calendar year'): the 2027 part is still not a long-term relocation."""
    assert ask(uc, spain(uc, PART_2027))["ltr"] == "no"


def test_m22_frozen_year_rule_killed(uc):
    """M22 (the frozen R9: comp's NO counts one year's part of the stay) answers the named test NO again."""
    _, _, T = uc
    assert "M22" in T.MUTANTS
    for part in (PART_2027, PART_2028):
        assert ask(uc, spain(uc, part), "M22")["comp"] == "no", part[0]
