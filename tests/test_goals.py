"""Goals (ADR-0029, docs/agent.md#goals): from the order to tested programs, over the log, the loop, the gate and the pages."""

from __future__ import annotations

from itertools import pairwise
from pathlib import Path

from rosetta.goals.log import of
from tests.helpers_goals import GOAL, SECRET, WAY, Rig, Script, agree, new, said


def test_a_goal_ends_in_programs_that_passed_every_agreed_test(tmp_path: Path) -> None:
    rig = Rig(tmp_path, Script(*WAY))
    assert rig.play(new) == ["proposes"]
    assert not rig.stand.started(), "nothing runs before the yes"
    assert SECRET in said(rig.order("result")), "the user sees the held-back test before the yes"
    assert rig.play(agree) == ["passed"]
    page = rig.order("result")
    assert said(page).index("Not tested") < said(page).index("Tested") and page["orders"] == []
    assert [file["name"] for file in page["task"]["files"]] == ["COUNT", "RUN"] and "NF {" in page["task"]["files"][0]["text"]
    sent = rig.model.sent
    assert all(later.startswith(earlier[:-1]) for earlier, later in pairwise(sent)), "every request repeats the one before"
    assert SECRET not in "".join(sent) and "blank lines" not in "".join(sent), "nothing of the held-back test is ever sent"
    assert "The held-back test failed" in sent[-1] and "A=2" in sent[-1], "but that it failed, and what a shown test gave"
    assert rig.model.heard == [f"{GOAL}"] or GOAL in rig.model.heard[0]
    works = [body["work"] for body in of(rig.rows(), "job")]
    assert len(works) == len(set(works)) == len(rig.stand.started()) and not list(rig.stand.folder.iterdir()), "each work once, nothing left"
