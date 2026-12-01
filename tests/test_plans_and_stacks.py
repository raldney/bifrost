"""A plan approved before the code, a phase stacked on an approved one, a person as the reviewer,
a question to the owner, where the queue is held and the batch merge with bisection."""

import json

import pytest

from bifrost import cli, core, requests
from bifrost.core import BifrostError
from tests.conftest import phase

T0 = 1_000_000.0


def run(repo, db, capsys, *args):
    """Runs the CLI; returns (exit code, the JSON it printed or None)."""
    capsys.readouterr()
    code = cli.main(["--repo", str(repo), "--db", str(db), *args])
    out = capsys.readouterr().out
    return code, json.loads(out) if code == 0 and out.strip() else None


def started(con, repo, agent, phase_id, **kw):
    data = core.start_phase(con, repo, agent, phase_id, now=kw.pop("now", T0), **kw)
    return repo / data["worktree"].split("/projeto/")[-1], data


# ── a question to the owner ──────────────────────────────────────────────────────────────────


def test_a_phase_waiting_for_the_owner_is_not_stalled(con, repo, tmp_path, capsys):
    import time

    phase(con, "a")
    now = time.time()
    core.start_phase(con, repo, "g1", "a", now=now)
    later = now + 3 * 60 * 60
    con.execute("UPDATE phases SET lease_until=?", (later + 60,))
    assert core.status(con, later, repo=repo)["phases"][0]["stalled"] is True
    asked = requests.ask_owner(con, "g1", "a", "posso trocar a lib?", later)
    (row,) = core.status(con, later, repo=repo)["phases"]
    assert (row["stalled"], row["needs_answer"]) == (False, True)
    db = tmp_path / "estado" / "state.db"
    code, _ = run(repo, db, capsys, "requests", "answer", str(asked["request"]))
    assert code == 1  # a question needs the answer text
    code, out = run(
        repo, db, capsys, "requests", "answer", str(asked["request"]), "--answer", "pode"
    )
    assert code == 0 and out["status"] == "answered"
    (mine,) = requests.listing(con, agent="g1")
    assert (mine["question"], mine["answer"]) == ("posso trocar a lib?", "pode")
    (row,) = core.status(con, later, repo=repo)["phases"]
    assert "needs_answer" not in row and row["stalled"] is True


def test_only_the_holder_asks_and_the_question_cannot_be_empty(con, repo):
    phase(con, "a")
    started(con, repo, "g1", "a")
    with pytest.raises(BifrostError) as e:
        requests.ask_owner(con, "g2", "a", "?")
    assert e.value.code == "PHASE_RESERVED_BY_OTHER_AGENT"
    with pytest.raises(BifrostError) as e:
        requests.ask_owner(con, "g1", "a", " ")
    assert e.value.code == "REQUEST_DATA_REQUIRED"
