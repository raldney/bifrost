"""Durable memory: facts by content, JSONL mirror and merge across machines."""

import pytest

from bifrost import core, memory
from bifrost.core import BifrostError


@pytest.fixture
def con(tmp_path):
    return core.open_db(tmp_path / "a.db")


def test_same_fact_is_stored_only_once(con):
    a = memory.remember(con, "Usar  Python 3.14", tag="decisao")
    b = memory.remember(con, "usar python 3.14")
    assert a == b and len(memory.facts(con)) == 1


def test_empty_fact_is_refused(con):
    with pytest.raises(BifrostError, match="empty"):
        memory.remember(con, "   ")


def test_forget_tombstone_travels_by_file(con, tmp_path):
    mid = memory.remember(con, "fato", now=1.0)
    file_path = tmp_path / "m.jsonl"
    memory.export_jsonl(con, file_path)
    other = core.open_db(tmp_path / "b.db")
    memory.import_jsonl(other, file_path)
    assert [f["id"] for f in memory.facts(other)] == [mid]
    memory.forget(con, mid, now=2.0)
    memory.export_jsonl(con, file_path)
    memory.import_jsonl(other, file_path)
    assert memory.facts(other) == []


def test_most_recent_edit_wins_in_merge(con, tmp_path):
    mid = memory.remember(con, "fato", tag="velha", now=1.0)
    file_path = tmp_path / "m.jsonl"
    memory.export_jsonl(con, file_path)
    other = core.open_db(tmp_path / "b.db")
    memory.remember(other, "fato", tag="nova", now=5.0)
    assert memory.import_jsonl(other, file_path) == 0  # the file is older: nothing changes
    assert memory.facts(other)[0]["tag"] == "nova" and memory.facts(other)[0]["id"] == mid


def test_invalid_line_says_where(con, tmp_path):
    file_path = tmp_path / "m.jsonl"
    file_path.write_text('{"id": "x"}\n')
    with pytest.raises(BifrostError, match=r"m\.jsonl:1"):
        memory.import_jsonl(con, file_path)


def test_prime_brings_facts_by_tag_and_creates_file(con, tmp_path):
    memory.remember(con, "sem Co-Authored-By", tag="git")
    text = memory.prime(con, tmp_path)
    assert "## git" in text and "sem Co-Authored-By" in text and "## Queue" in text
    assert (tmp_path / memory.FILE).exists()
