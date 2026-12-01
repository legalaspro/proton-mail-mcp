"""Journal framing failures use scratch files only."""

import errno
import json
import os

import pytest

from proton_mail_mcp.action_log import ActionLog, replay_records
from proton_mail_mcp.mail import MailError

pytestmark = pytest.mark.real_fsync


def read(log):
    with log.transaction(readonly=True) as transaction:
        return transaction.records()


@pytest.mark.parametrize("tail", [b'{"action":', b'{"action":"undo_action"}', b'"\xf0\x9f'])
def test_unterminated_tail_preserves_records_and_next_append(tmp_path, tail):
    log = ActionLog(tmp_path / "synthetic.jsonl")
    prefix = b'{"action":"first"}\n' + tail
    log.path.write_bytes(prefix)
    assert read(log) == [{"action": "first"}]
    assert log.path.read_bytes() == prefix  # Lookup cannot repair or rewrite.
    with log.transaction() as transaction:
        transaction.append({"action": "next"})
        transaction.append({"action": "last"})
    assert log.path.read_bytes().startswith(prefix)
    assert read(log) == [{"action": name} for name in ("first", "next", "last")]


@pytest.mark.parametrize(
    "bad", [b'{"action":\n', b'"\xff"\n', b"[]\n", b"\n", b'{"action":\0bad-seal\n']
)
@pytest.mark.parametrize("suffix", [b"", b'{"action":"later"}\n', b'{"torn":'])
def test_complete_corruption_refuses_read_and_append(tmp_path, bad, suffix):
    log = ActionLog(tmp_path / "synthetic.jsonl")
    content = b'{"action":"first"}\n' + bad + suffix
    log.path.write_bytes(content)
    with pytest.raises(MailError, match="invalid"):
        read(log)
    with pytest.raises(MailError, match="invalid"), log.transaction() as transaction:
        transaction.append({"action": "next"})
    assert log.path.read_bytes() == content


@pytest.mark.parametrize(
    "bad",
    [
        b'{"action":\n',
        b"[]\n",
        b'{"action":"execute_progress","action_log_id":"missing"}\n',
    ],
)
@pytest.mark.parametrize("previous_read", [False, True])
def test_invalid_read_cannot_leave_append_cache(tmp_path, bad, previous_read):
    log = ActionLog(tmp_path / "synthetic.jsonl")
    prefix = b'{"action":"first"}\n'
    log.path.write_bytes(prefix)
    content = prefix + bad + b'{"torn":'
    with log.transaction() as transaction:
        if previous_read:
            assert transaction.records() == [{"action": "first"}]
        log.path.write_bytes(content)
        with pytest.raises(MailError, match="invalid"):
            transaction.records()
        with pytest.raises(MailError, match="invalid"):
            transaction.append({"action": "never_written"})
    assert log.path.read_bytes() == content


@pytest.mark.parametrize("failure", ["short", "no_newline", "zero", "enospc", "fsync"])
def test_failed_append_stops_transaction(tmp_path, monkeypatch, failure):
    log = ActionLog(tmp_path / "synthetic.jsonl")
    first, failed, later = ({"action": name} for name in ("first", "failed", "later"))
    write, fsync = os.write, os.fsync
    writes = []
    with log.transaction() as transaction:
        transaction.append(first)

        def fail_write(descriptor, payload):
            writes.append(payload)
            if failure == "enospc":
                raise OSError(errno.ENOSPC, "synthetic disk full")
            if failure == "zero":
                return 0
            if failure in {"short", "no_newline"}:
                length = len(payload) // 2 if failure == "short" else len(payload) - 1
                return write(descriptor, payload[:length])
            return write(descriptor, payload)

        def fail_sync(descriptor):
            if failure == "fsync":
                raise OSError(errno.EIO, "synthetic sync failure")
            return fsync(descriptor)

        with monkeypatch.context() as patch:
            patch.setattr(os, "write", fail_write)
            patch.setattr(os, "fsync", fail_sync)
            with pytest.raises((MailError, OSError)):
                transaction.append(failed)
            with pytest.raises(MailError):
                transaction.append(later)
        assert writes == [(json.dumps(failed, separators=(",", ":")) + "\n").encode()]
    prefix = log.path.read_bytes()
    # A full frame surviving fsync failure is still evidence; partial JSON is not.
    expected = [first, failed] if failure == "fsync" else [first]
    assert read(log) == expected
    with log.transaction() as transaction:
        transaction.append(later)
    assert read(log) == [*expected, later]
    assert log.path.read_bytes().startswith(prefix)


def test_torn_tail_seal_can_itself_be_interrupted(tmp_path, monkeypatch):
    log = ActionLog(tmp_path / "synthetic.jsonl")
    prefix = b'{"action":"first"}\n{"torn":'
    log.path.write_bytes(prefix)
    write = os.write
    with log.transaction() as transaction, monkeypatch.context() as patch:
        patch.setattr(os, "write", lambda fd, data: write(fd, data[: len(data) // 2]))
        with pytest.raises(MailError):
            transaction.append({"action": "never_written"})
    interrupted_seal = log.path.read_bytes()
    assert interrupted_seal.startswith(prefix) and not interrupted_seal.endswith(b"\n")
    assert read(log) == [{"action": "first"}]
    with log.transaction() as transaction:
        transaction.append({"action": "next"})
    assert log.path.read_bytes().startswith(interrupted_seal)
    assert read(log) == [{"action": "first"}, {"action": "next"}]


@pytest.mark.parametrize("interruption", [KeyboardInterrupt, SystemExit])
def test_interrupted_write_stops_transaction(tmp_path, monkeypatch, interruption):
    log = ActionLog(tmp_path / "synthetic.jsonl")
    first, failed, later = ({"action": name} for name in ("first", "failed", "later"))
    write = os.write
    error = interruption("synthetic interruption")

    def interrupt_write(descriptor, payload):
        write(descriptor, payload[: len(payload) // 2])
        raise error

    with log.transaction() as transaction:
        transaction.append(first)
        with monkeypatch.context() as patch:
            patch.setattr(os, "write", interrupt_write)
            with pytest.raises(interruption) as caught:
                transaction.append(failed)
        assert caught.value is error
        prefix = log.path.read_bytes()
        with pytest.raises(MailError, match="unavailable"):
            transaction.append(later)
        assert log.path.read_bytes() == prefix
    assert read(log) == [first]
    with log.transaction() as transaction:
        transaction.append(later)
    assert read(log) == [first, later]
    assert log.path.read_bytes().startswith(prefix)


def test_sealed_tail_corruption_is_not_ignored(tmp_path):
    log = ActionLog(tmp_path / "synthetic.jsonl")
    log.path.write_bytes(b'{"action":"first"}\n{"torn":')
    with log.transaction() as transaction:
        transaction.append({"action": "next"})
    log.path.write_bytes(log.path.read_bytes().replace(b'"torn"', b'"oops"'))
    with pytest.raises(MailError, match="invalid"):
        read(log)


def test_readonly_fifo_is_rejected_without_blocking(tmp_path, monkeypatch):
    log = ActionLog(tmp_path / "synthetic.fifo")
    os.mkfifo(log.path)
    open_file = os.open

    def nonblocking_open(path, flags, mode):
        assert flags & os.O_NONBLOCK  # Fail promptly even if the guard regresses.
        return open_file(path, flags, mode)

    monkeypatch.setattr(os, "open", nonblocking_open)
    with pytest.raises(MailError, match="private regular file"):
        read(log)


@pytest.mark.parametrize("action", ["mark_read", "mark_unread", "move_to_folder"])
@pytest.mark.parametrize(
    "field,changed",
    [
        ("fingerprint", ["<different@example.test>", "date", 10]),
        ("seen_before", True),
        ("destination_before", [{"uid": "9", "uidvalidity": "2"}]),
        ("destination_uidvalidity", "3"),
    ],
)
def test_execution_progress_cannot_replace_undo_identity(action, field, changed):
    entry = {
        "fingerprint": ["<journal@example.test>", "date", 10],
        "seen_before": False,
        "destination_before": [],
        "destination_uidvalidity": "2",
        "status": "not_attempted",
    }
    original = {
        "action": action,
        "log_id": "synthetic-id",
        "status": "in_progress",
        "messages": [entry],
    }
    progress = {
        "action": "execute_progress",
        "action_log_id": "synthetic-id",
        "index": 0,
        "message": {**entry, "status": "done"},
    }
    assert replay_records([original, progress])[0]["messages"][0]["status"] == "done"
    progress["message"][field] = changed
    with pytest.raises(MailError, match="invalid execution identity"):
        replay_records([original, progress])


@pytest.mark.parametrize(
    "bad_record",
    [
        {"action": "move_to_trash", "status": "in_progress", "messages": []},
        {"action": "move_to_trash", "log_id": None, "status": "in_progress", "messages": []},
        {"action": "move_to_trash", "log_id": "", "status": "in_progress", "messages": []},
        {"action": "move_to_trash", "log_id": 123, "status": "in_progress", "messages": []},
    ],
)
def test_action_record_without_valid_log_id_is_refused(tmp_path, bad_record):
    with pytest.raises(MailError, match="invalid"):
        replay_records([bad_record])

    # Full-parse path refuses even when followed by a progress row without action_log_id.
    full_log = ActionLog(tmp_path / "full.jsonl")
    progress = {"action": "execute_progress", "index": 0, "message": {}}
    full_log.path.write_bytes(
        (json.dumps(bad_record) + "\n" + json.dumps(progress) + "\n").encode("ascii")
    )
    with pytest.raises(MailError, match="invalid"):
        read(full_log)

    # Incremental cached path refuses too, and leaves the previously cached state intact.
    cached_log = ActionLog(tmp_path / "cached.jsonl")
    valid = {"action": "move_to_trash", "log_id": "a" * 32, "status": "completed", "messages": []}
    cached_log.path.write_bytes((json.dumps(valid) + "\n").encode("ascii"))
    assert read(cached_log) == [valid]
    with cached_log.path.open("ab") as handle:
        handle.write((json.dumps(bad_record) + "\n").encode("ascii"))
    with pytest.raises(MailError, match="invalid"):
        read(cached_log)
    with pytest.raises(MailError, match="invalid"):
        read(cached_log)


def test_cache_detects_same_length_inplace_prefix_changes(tmp_path):
    log = ActionLog(tmp_path / "inplace.jsonl")
    first = {"action": "audit", "marker": "AAAA"}
    second = {"action": "audit", "marker": "BBBB"}
    original = (json.dumps(first) + "\n" + json.dumps(second) + "\n").encode("ascii")
    log.path.write_bytes(original)
    assert read(log) == [first, second]

    # Same-length valid-JSON rewrite in the cached prefix must invalidate the cache.
    rewritten = original.replace(b"AAAA", b"ZZZZ")
    assert len(rewritten) == len(original)
    log.path.write_bytes(rewritten)
    assert [row["marker"] for row in read(log)] == ["ZZZZ", "BBBB"]

    # Same-length corruption in the cached prefix must be detected and refused.
    corrupted = rewritten.replace(b'{"action"', b"{!broken!", 1)
    assert len(corrupted) == len(rewritten)
    log.path.write_bytes(corrupted)
    with pytest.raises(MailError, match="invalid"):
        read(log)


def test_cache_handles_truncate_rewrite_and_completed_tail(tmp_path):
    log = ActionLog(tmp_path / "truncate.jsonl")
    first = {"action": "audit", "seq": 1}
    second = {"action": "audit", "seq": 2}
    log.path.write_bytes((json.dumps(first) + "\n" + json.dumps(second) + "\n").encode("ascii"))
    assert read(log) == [first, second]

    # Truncate and rewrite with a shorter log.
    replacement = {"action": "audit", "seq": 9}
    log.path.write_bytes((json.dumps(replacement) + "\n").encode("ascii"))
    assert read(log) == [replacement]

    # Unterminated tail ignored until completed by a later write.
    tail_prefix = b'{"action":"audit","seq":10'
    with log.path.open("ab") as handle:
        handle.write(tail_prefix)
    assert read(log) == [replacement]
    with log.path.open("ab") as handle:
        handle.write(b"}\n")
    assert read(log) == [replacement, {"action": "audit", "seq": 10}]


def test_cached_reads_isolate_nested_mutable_structures(tmp_path):
    log = ActionLog(tmp_path / "isolated.jsonl")
    run_id = "r" * 32
    action = {
        "action": "move_to_folder",
        "log_id": "1" * 32,
        "run_id": run_id,
        "chunk_index": 0,
        "approved_total": 1,
        "status": "completed",
        "partial": False,
        "params": {"folder": "Archive"},
        "client": {"name": "tester", "nested": ["v1"]},
        "messages": [
            {
                "status": "done",
                "folders_before": ["INBOX"],
                "fingerprint": ["<m@example.test>", "date", 12],
            }
        ],
    }
    run_start = {
        "action": "run_start",
        "run_id": run_id,
        "timestamp": "2026-11-30T00:00:00+00:00",
        "approved_total": 1,
        "token_digest": "t" * 64,
        "client": {"name": "tester"},
    }
    log.path.write_bytes((json.dumps(run_start) + "\n" + json.dumps(action) + "\n").encode("ascii"))

    with log.transaction(readonly=True) as tx:
        first_read = tx.records(include_runs=True)
    first_read[0]["params"]["folder"] = "TAMPERED"
    first_read[0]["client"]["nested"].append("tampered")
    first_read[0]["messages"][0]["folders_before"].append("Trash")
    first_read[0]["messages"][0]["fingerprint"][0] = "tampered"
    first_read[1]["client"]["name"] = "TAMPERED"

    # Exact cache hit must not see caller mutations.
    with log.transaction(readonly=True) as tx:
        second_read = tx.records(include_runs=True)
    assert second_read[0]["params"]["folder"] == "Archive"
    assert second_read[0]["client"]["nested"] == ["v1"]
    assert second_read[0]["messages"][0]["folders_before"] == ["INBOX"]
    assert second_read[0]["messages"][0]["fingerprint"][0] == "<m@example.test>"
    assert second_read[1]["client"]["name"] == "tester"

    # Mutating a run record returned by a cache hit must not leak into a later cache hit.
    second_read[0]["params"]["folder"] = "TAMPERED_AGAIN"
    second_read[1]["client"]["name"] = "TAMPERED_ON_HIT"
    with log.transaction(readonly=True) as tx:
        repeat_hit = tx.records(include_runs=True)
    assert repeat_hit[0]["params"]["folder"] == "Archive"
    assert repeat_hit[1]["client"]["name"] == "tester"

    # Force an incremental cache read via append after cache-hit mutations.
    repeat_hit[1]["client"]["name"] = "TAMPERED_BEFORE_APPEND"
    with log.path.open("ab") as handle:
        handle.write((json.dumps({"action": "audit", "seq": 2}) + "\n").encode("ascii"))
    with log.transaction(readonly=True) as tx:
        third_read = tx.records(include_runs=True)
    assert third_read[0]["params"]["folder"] == "Archive"
    assert third_read[0]["messages"][0]["folders_before"] == ["INBOX"]
    assert third_read[2]["client"]["name"] == "tester"


@pytest.mark.parametrize("bad_row", ["x", 1, None, [1, 2]])
@pytest.mark.parametrize("action", ["move_to_trash", "undo_action"])
def test_non_object_message_rows_are_refused_on_full_and_cached_reads(tmp_path, action, bad_row):
    bad_record = {
        "action": action,
        "log_id": "b" * 32,
        "status": "completed",
        "messages": [bad_row],
    }
    with pytest.raises(MailError, match="invalid"):
        replay_records([bad_record])

    # Full-parse path refuses.
    full_log = ActionLog(tmp_path / "full-bad-msg.jsonl")
    full_log.path.write_bytes((json.dumps(bad_record) + "\n").encode("ascii"))
    with pytest.raises(MailError, match="invalid"):
        read(full_log)

    # Incremental cached path refuses too, and keeps refusing on repeat reads.
    cached_log = ActionLog(tmp_path / "cached-bad-msg.jsonl")
    valid = {"action": "move_to_trash", "log_id": "a" * 32, "status": "completed", "messages": []}
    cached_log.path.write_bytes((json.dumps(valid) + "\n").encode("ascii"))
    assert read(cached_log) == [valid]
    with cached_log.path.open("ab") as handle:
        handle.write((json.dumps(bad_record) + "\n").encode("ascii"))
    with pytest.raises(MailError, match="invalid"):
        read(cached_log)
    with pytest.raises(MailError, match="invalid"):
        read(cached_log)
