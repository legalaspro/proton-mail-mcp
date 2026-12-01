#!/usr/bin/env python3
"""Offline benchmark for proton-mail-mcp server hot paths.

Uses only the standard library, the local package, and the repository's offline
test fakes. Never touches live mail, Proton Mail Bridge, credentials, or the
network.
"""

from __future__ import annotations

import argparse
import asyncio
import json
import os
import platform
import statistics
import subprocess
import sys
import tempfile
import time
from pathlib import Path
from typing import Any, Callable

# Keep the logical path (without resolving symlinks) so copied/symlinked bench roots
# pair their own src/ and tests/ trees cleanly.
REPO_ROOT = Path(os.path.abspath(__file__)).parent.parent


def _median_ms(fn: Callable[[], Any], runs: int, *, warmup: int = 1) -> dict[str, Any]:
    for _ in range(warmup):
        fn()
    samples: list[float] = []
    for _ in range(runs):
        start = time.perf_counter()
        fn()
        samples.append((time.perf_counter() - start) * 1000.0)
    return {"median_ms": round(statistics.median(samples), 3), "runs": runs}


def _subprocess_ms(code: str, runs: int, env: dict[str, str]) -> dict[str, Any]:
    cmd = [sys.executable, "-c", code]
    # Warm filesystem page cache once before timing.
    subprocess.run(cmd, check=True, env=env, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
    samples: list[float] = []
    for _ in range(runs):
        start = time.perf_counter()
        subprocess.run(
            cmd, check=True, env=env, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL
        )
        samples.append((time.perf_counter() - start) * 1000.0)
    return {"median_ms": round(statistics.median(samples), 3), "runs": runs}


def _subprocess_inner_ms(code: str, runs: int, env: dict[str, str]) -> dict[str, Any]:
    """Run code in fresh subprocesses; each run prints one float duration in milliseconds."""
    cmd = [sys.executable, "-c", code]
    subprocess.run(cmd, check=True, env=env, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
    samples: list[float] = []
    for _ in range(runs):
        proc = subprocess.run(cmd, check=True, env=env, capture_output=True, text=True)
        samples.append(float(proc.stdout.strip().splitlines()[-1]))
    return {"median_ms": round(statistics.median(samples), 3), "runs": runs}


def _build_mailbox(message_fn: Callable[..., Any], count: int = 500) -> dict[str, dict[str, Any]]:
    inbox: dict[str, Any] = {}
    all_mail: dict[str, Any] = {}
    for index in range(1, count + 1):
        mid = f"<msg-{index}@example.test>"
        ref = f"<msg-{index - 1}@example.test>" if index % 10 != 1 else None
        subject = f"Quarterly Invoice {index}" if index % 5 == 0 else f"Weekly Update {index}"
        day = 1 + (index % 25)
        date = f"Wed, {day:02d} Oct 2026 10:00:00 +0000"
        item = message_fn(mid, references=ref, reply=ref, subject=subject, date=date)
        inbox[str(index)] = item
        all_mail[str(index)] = item
    return {
        "INBOX": inbox,
        "All Mail": all_mail,
        "Archive": {},
        "Trash": {},
        "Sent": {},
        "Drafts": {},
        "Spam": {},
        "Folders/Reviewed": {},
    }


def _bench_metadata_parse(runs: int) -> dict[str, Any]:
    from proton_mail_mcp.mail import MailClient, _Deadline

    rows: list[bytes] = []
    uids: list[str] = []
    for idx in range(1, 501):
        uids.append(str(idx))
        rows.append(
            f'{idx} (UID {idx} RFC822.SIZE 4096 INTERNALDATE "14-Oct-2026 10:00:00 +0000" '
            f'ENVELOPE ("Wed, 14 Oct 2026 10:00:00 +0000" "Quarterly Invoice {idx}" '
            f'(("Sender" NIL "sender" "example.test")) '
            f'(("Sender" NIL "sender" "example.test")) '
            f'(("Sender" NIL "sender" "example.test")) '
            f'(("Reader" NIL "reader" "example.test")) '
            f'NIL NIL NIL "<msg-{idx}@example.test>"))'.encode("ascii")
        )
    payload = rows

    class _StaticImap:
        def uid(self, _cmd: str, _uids: str, _fields: str) -> tuple[str, list[bytes]]:
            return "OK", payload

    conn = _StaticImap()
    deadline = _Deadline(30.0, 10.0)
    return _median_ms(
        lambda: MailClient._metadata(
            conn,
            uids,
            deadline=deadline,
            headers=False,
            bodystructure=False,
            internaldate=True,
            envelope=True,
            size=True,
        ),
        runs,
    )


def _bench_action_log(tmpdir: Path, runs: int) -> tuple[dict[str, Any], dict[str, Any]]:
    from proton_mail_mcp.action_log import ActionLog, new_record

    log_path = tmpdir / "bench-actions.jsonl"
    log = ActionLog(log_path)
    base = new_record("move_to_trash", {"folder": "Trash"})
    base["status"] = "in_progress"
    base["messages"] = [
        {
            "message_id": f"<log-msg-{i}@example.test>",
            "folder": "INBOX",
            "source_folder": "INBOX",
            "destination_folder": "Trash",
            "uid_before": str(i + 1),
            "uidvalidity_before": "100",
        }
        for i in range(200)
    ]
    with log.transaction() as tx:
        tx.append(base)
        for i in range(200):
            entry = dict(base["messages"][i], uid_after=str(500 + i), status="done")
            tx.append(
                {
                    "action": "execute_progress",
                    "action_log_id": base["log_id"],
                    "index": i,
                    "message": entry,
                }
            )
        tx.append(
            {
                "action": "execute_result",
                "action_log_id": base["log_id"],
                "partial": False,
                "status": "completed",
            }
        )

    def read_once() -> None:
        with log.transaction() as tx:
            recs = tx.records(include_runs=True)
            assert recs

    unchanged = _median_ms(read_once, runs)

    # Measure incremental replay immediately after appending one record (excluding fsync).
    samples: list[float] = []
    for seq in range(runs + 1):
        with log.transaction() as tx:
            tx.append({"action": "audit", "seq": seq})
        start = time.perf_counter()
        with log.transaction() as tx:
            recs = tx.records(include_runs=True)
            assert recs
        elapsed = (time.perf_counter() - start) * 1000.0
        if seq > 0:
            samples.append(elapsed)
    append_then_read = {"median_ms": round(statistics.median(samples), 3), "runs": runs}
    return unchanged, append_then_read


def run_benchmarks(repeat: int) -> dict[str, Any]:
    src_dir = str(REPO_ROOT / "src")
    tests_dir = str(REPO_ROOT / "tests")
    for path in (tests_dir, src_dir):
        while path in sys.path:
            sys.path.remove(path)
    sys.path.insert(0, tests_dir)
    sys.path.insert(0, src_dir)

    metrics: dict[str, dict[str, Any]] = {}

    with tempfile.TemporaryDirectory(prefix="pmm-bench-") as td:
        tmp = Path(td)
        sub_env = {
            "PATH": os.environ.get("PATH", "/usr/bin:/bin"),
            "HOME": str(tmp / "home"),
            "TMPDIR": os.environ.get("TMPDIR", str(tmp)),
            "XDG_STATE_HOME": str(tmp / "xdg-state"),
            "LOCALAPPDATA": str(tmp / "local-app-data"),
            "PYTHONPATH": src_dir,
        }
        (tmp / "home").mkdir(exist_ok=True)
        os.environ["XDG_STATE_HOME"] = sub_env["XDG_STATE_HOME"]
        os.environ["LOCALAPPDATA"] = sub_env["LOCALAPPDATA"]

        metrics["import_ms"] = _subprocess_ms(
            "import proton_mail_mcp.server",
            repeat,
            sub_env,
        )

        startup_code = (
            "import asyncio, tempfile\n"
            "from pathlib import Path\n"
            "from proton_mail_mcp.config import Settings\n"
            "from proton_mail_mcp.server import create_mcp\n"
            "class _StubMail:\n"
            "    pass\n"
            "with tempfile.TemporaryDirectory() as d:\n"
            "    s = Settings(token='x'*32, bridge_user='reader@example.test', "
            "action_log_path=str(Path(d)/'a.jsonl'), identity_index_dir=str(Path(d)/'idx'))\n"
            "    mcp = create_mcp(s, mail_client=_StubMail())\n"
            "    asyncio.run(mcp.list_tools())\n"
        )
        metrics["server_startup_ms"] = _subprocess_ms(startup_code, repeat, sub_env)

        cold_create_code = (
            "import tempfile, time\n"
            "from pathlib import Path\n"
            "from proton_mail_mcp.config import Settings\n"
            "from proton_mail_mcp.server import create_mcp\n"
            "class _StubMail:\n"
            "    pass\n"
            "with tempfile.TemporaryDirectory() as d:\n"
            "    s = Settings(token='x'*32, bridge_user='reader@example.test', "
            "action_log_path=str(Path(d)/'a.jsonl'), identity_index_dir=str(Path(d)/'idx'))\n"
            "    t0 = time.perf_counter()\n"
            "    create_mcp(s, mail_client=_StubMail())\n"
            "    print((time.perf_counter() - t0) * 1000.0)\n"
        )
        metrics["create_mcp_ms"] = _subprocess_inner_ms(cold_create_code, repeat, sub_env)

        from test_mail import FakeImap, message
        from test_mail import client as make_client

        from proton_mail_mcp.config import Settings
        from proton_mail_mcp.server import create_mcp

        settings = Settings(
            token="x" * 32,
            bridge_user="reader@example.test",
            action_log_path=str(tmp / "actions.jsonl"),
            identity_index_dir=str(tmp / "identity-index"),
        )
        folders = _build_mailbox(message, count=500)
        fake = FakeImap(folders, uidnext=True)
        mc = make_client(settings, fake)

        mcp = create_mcp(settings, mail_client=mc)
        loop = asyncio.new_event_loop()
        try:
            metrics["tools_list_ms"] = _median_ms(
                lambda: loop.run_until_complete(mcp.list_tools()),
                max(repeat, 15),
            )
        finally:
            loop.close()

        metrics["search_ms"] = _median_ms(
            lambda: mc.search_mail(folder="INBOX", subject="Invoice", limit=20),
            repeat,
        )

        metrics["list_ms"] = _median_ms(
            lambda: mc.search_mail(folder="INBOX", limit=50),
            repeat,
        )

        # Exercises search_mail on All Mail after rebuild_search_index; note this path still
        # issues IMAP SEARCH/FETCH calls against FakeImap alongside the warmed index.
        mc.rebuild_search_index("All Mail")
        mc.rebuild_search_index("INBOX")
        metrics["search_indexed_ms"] = _median_ms(
            lambda: mc.search_mail(folder="All Mail", subject="Invoice", limit=20),
            repeat,
        )

        metrics["read_thread_ms"] = _median_ms(
            lambda: mc.read_thread(message_id="<msg-5@example.test>"),
            repeat,
        )

        metrics["preview_action_ms"] = _median_ms(
            lambda: mc.preview_action(
                "move_to_folder",
                query={"folder": "INBOX", "subject": "Invoice"},
                params={"folder": "Folders/Reviewed"},
            ),
            repeat,
        )

        metrics["metadata_parse_ms"] = _bench_metadata_parse(repeat)
        replay_unchanged, replay_after_append = _bench_action_log(tmp, repeat)
        metrics["action_log_replay_ms"] = replay_unchanged
        metrics["action_log_append_then_read_ms"] = replay_after_append

    return {
        "metrics": metrics,
        "python": platform.python_version(),
        "offline": True,
    }


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Benchmark proton-mail-mcp hot paths offline.")
    parser.add_argument("--json", dest="json_path", type=Path, help="Write JSON report to path.")
    parser.add_argument("--repeat", type=int, default=7, help="Measured repetitions per metric.")
    args = parser.parse_args(argv)
    if args.repeat < 1:
        parser.error("--repeat must be >= 1")

    report = run_benchmarks(args.repeat)
    text = json.dumps(report, indent=2) + "\n"
    if args.json_path is not None:
        args.json_path.parent.mkdir(parents=True, exist_ok=True)
        args.json_path.write_text(text, encoding="utf-8")
    else:
        sys.stdout.write(text)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
