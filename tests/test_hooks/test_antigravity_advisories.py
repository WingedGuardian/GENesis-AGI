"""Conversation isolation and advisory handoff, including interrupted writes."""

import json
import os
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

import pytest

from tests.conftest import private_module


@pytest.fixture
def channel(tmp_path, monkeypatch):
    monkeypatch.setenv("HOME", str(tmp_path))
    module = private_module("advisories", Path(__file__).resolve().parents[2]
                            / "scripts/hooks/antigravity_advisories.py")
    brain = tmp_path / ".gemini/antigravity-cli/brain"
    (brain / "one").mkdir(parents=True)
    (brain / "two").mkdir()
    return module, {"conversationId": "one", "artifactDirectoryPath": str(brain / "one")}


def test_parallel_append_and_failed_delivery(channel):
    sink, event = channel
    with ThreadPoolExecutor(4) as workers:
        list(workers.map(lambda i: sink.append(event, str(i)), range(30)))
    with pytest.raises(BrokenPipeError), sink.drain(event) as notes:
        assert sorted(map(int, notes)) == list(range(30))
        raise BrokenPipeError
    with sink.drain(event) as notes:
        assert sorted(map(int, notes)) == list(range(30))
    with sink.drain(event) as notes:
        assert notes == []


def test_invalid_records_do_not_poison_later_deliveries(channel):
    sink, event = channel
    for note in ("first", "  ", "bad\0record", "last"):
        sink.append(event, note)
    with sink.drain(event) as notes:
        assert notes == ["first", sink._LOST, sink._LOST, "last"]
    with sink.drain(event) as notes:
        assert notes == []


def test_bad_tail_and_unknown_dedup(channel):
    sink, event = channel
    sink.append(event, "advice", unknown="fixturé")
    path = Path(event["artifactDirectoryPath"]) / sink.QUEUE
    with path.open("ab") as f:
        f.write(b'{"partial":')
    sink.append(event, "next")
    with sink.drain(event) as notes:
        assert "advice" in notes and "next" in notes and len(notes) == 3
    sink.append(event, "advice", unknown="fixturé")
    with sink.drain(event) as notes:
        assert not notes


@pytest.mark.parametrize("case", ["path", "file", "directory", "hardlink", "nonregular"])
def test_never_follow_foreign_artifacts(channel, case):
    sink, event = channel
    folder = Path(event["artifactDirectoryPath"])
    peer = folder.with_name("two")
    target = peer / sink.QUEUE
    before = json.dumps("private") + "\n"
    target.write_text(before)
    if case == "path":
        event["artifactDirectoryPath"] = str(peer)
    elif case == "directory":
        folder.rmdir()
        folder.symlink_to(peer)
    elif case == "file":
        (folder / sink.QUEUE).symlink_to(target)
    elif case == "hardlink":
        os.link(target, folder / sink.QUEUE)
    else:
        os.mkfifo(folder / sink.QUEUE)
    sink.append(event, "never")
    with sink.drain(event) as notes:
        assert "private" not in str(notes)
    assert target.read_text() == before
