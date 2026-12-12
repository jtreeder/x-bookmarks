"""Operational plumbing: locks, job bookkeeping, dead-man's-switch pings."""

from __future__ import annotations

import fcntl
import json
import logging
import os
import sqlite3
import sys
import time
from collections.abc import Iterator
from contextlib import contextmanager
from pathlib import Path

import httpx

from .db import tx, utcnow

log = logging.getLogger("xbm")


def setup_logging(level: str | None = None) -> None:
    # journald adds timestamps; keep lines compact and grep-able.
    logging.basicConfig(
        level=(level or os.environ.get("XBM_LOG_LEVEL", "INFO")).upper(),
        format="%(levelname)s %(name)s: %(message)s",
        stream=sys.stdout,
    )
    for noisy in ("httpx", "httpx2", "httpcore", "anthropic", "urllib3", "huggingface_hub"):
        logging.getLogger(noisy).setLevel(logging.WARNING)


class LockBusy(RuntimeError):
    pass


@contextmanager
def file_lock(lock_dir: Path, name: str, *, wait_s: float = 0) -> Iterator[None]:
    """Process-level mutex. flock is released by the kernel if the process
    dies, so a crash can never leave a stale lock behind."""
    lock_dir.mkdir(parents=True, exist_ok=True)
    fd = os.open(lock_dir / f"{name}.lock", os.O_CREAT | os.O_RDWR, 0o640)
    deadline = time.monotonic() + wait_s
    try:
        while True:
            try:
                fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
                break
            except BlockingIOError:
                if time.monotonic() >= deadline:
                    raise LockBusy(name) from None
                time.sleep(0.5)
        yield
    finally:
        os.close(fd)


def ping(url: str, suffix: str = "", body: str | None = None) -> None:
    """Best-effort healthchecks.io ping. Never raises: monitoring must not be
    the thing that breaks the job."""
    if not url:
        return
    try:
        httpx.post(url.rstrip("/") + suffix, content=(body or "")[-10000:], timeout=10)
    except Exception as e:  # noqa: BLE001
        log.warning("healthcheck ping failed: %s", e)


@contextmanager
def job(conn: sqlite3.Connection, name: str, hc_url: str = "") -> Iterator[dict]:
    """Records the run in job_runs and pings start/success/fail."""
    detail: dict = {}
    with tx(conn):
        run_id = conn.execute(
            "INSERT INTO job_runs(job, started_at) VALUES(?, ?)", (name, utcnow())
        ).lastrowid
        # keep the table bounded
        conn.execute(
            "DELETE FROM job_runs WHERE job = ? AND id < (SELECT MIN(id) FROM "
            "(SELECT id FROM job_runs WHERE job = ? ORDER BY id DESC LIMIT 500))",
            (name, name),
        )
    ping(hc_url, "/start")
    try:
        yield detail
    except BaseException as e:
        detail["error"] = f"{type(e).__name__}: {e}"
        with tx(conn):
            conn.execute(
                "UPDATE job_runs SET finished_at = ?, ok = 0, detail = ? WHERE id = ?",
                (utcnow(), json.dumps(detail, default=str), run_id),
            )
        ping(hc_url, "/fail", json.dumps(detail, default=str))
        raise
    else:
        with tx(conn):
            conn.execute(
                "UPDATE job_runs SET finished_at = ?, ok = 1, detail = ? WHERE id = ?",
                (utcnow(), json.dumps(detail, default=str), run_id),
            )
        ping(hc_url, "", json.dumps(detail, default=str))
