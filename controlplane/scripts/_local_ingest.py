"""Throwaway local ingest API on SQLite for checkpoint scripts. Never touches a configured database."""

from __future__ import annotations

import hashlib
import os
import shutil
import socket
import sqlite3
import subprocess
import sys
import tempfile
import time
from pathlib import Path
from typing import Dict, Optional

import httpx

ROOT = Path(__file__).resolve().parents[2]


class LocalIngest:
    """Owns a throwaway ingest subprocess and its temp directory.

    Both are released on normal exit and when startup or seeding fails. Python does not call
    ``__exit__`` when ``__enter__`` raises, so ``__enter__`` cleans up after itself.
    """

    def __init__(
        self, api_key: str, project_id: str, env: Optional[Dict[str, str]] = None, owner_email: Optional[str] = None
    ) -> None:
        self.api_key = api_key
        self.project_id = project_id
        self.owner_email = owner_email
        self._extra_env = env or {}
        # Created in __enter__ so that constructing without entering leaves nothing on disk.
        self._dir: Optional[Path] = None
        self._db: Optional[Path] = None
        self._proc: Optional[subprocess.Popen] = None
        with socket.socket() as sock:
            sock.bind(("127.0.0.1", 0))
            self.port = sock.getsockname()[1]
        self.endpoint = f"http://127.0.0.1:{self.port}"

    def __enter__(self) -> "LocalIngest":
        self._dir = Path(tempfile.mkdtemp(prefix="local_ingest_"))
        self._db = self._dir / "ingest.db"
        try:
            self._start()
            self._seed()
        except BaseException:
            self._cleanup()
            raise
        return self

    def __exit__(self, *exc: object) -> None:
        self._cleanup()

    def _start(self) -> None:
        env = {
            **os.environ,
            "AGENTREPLAY_INGEST_DATABASE_URL": f"sqlite+aiosqlite:///{self._db}",
            "AGENTREPLAY_INGEST_ENVIRONMENT": "development",
            "AGENTREPLAY_INGEST_CLASSIFIER_BACKEND": "none",
            "AGENTREPLAY_INGEST_LLM_RATE_LIMIT_PER_HOUR": "1000",
            **self._extra_env,
        }
        self._proc = subprocess.Popen(
            [sys.executable, "-m", "uvicorn", "app.main:app", "--port", str(self.port), "--log-level", "warning"],
            cwd=ROOT / "ingest",
            env=env,
        )
        deadline = time.time() + 30
        while time.time() < deadline:
            if self._proc.poll() is not None:
                raise RuntimeError(f"local ingest exited during startup (code {self._proc.returncode})")
            try:
                if httpx.get(f"{self.endpoint}/docs", timeout=1).status_code == 200:
                    return
            except httpx.RequestError:
                pass
            time.sleep(0.3)
        raise RuntimeError("local ingest did not start")

    def _seed(self) -> None:
        con = sqlite3.connect(self._db)
        try:
            con.execute(
                "INSERT INTO projects (id, name, api_key_hash, owner_email) VALUES (?, ?, ?, ?)",
                (self.project_id, "local-check", hashlib.sha256(self.api_key.encode()).hexdigest(), self.owner_email),
            )
            con.commit()
        finally:
            con.close()

    def _cleanup(self) -> None:
        """Stop the subprocess, then delete the temp directory. Safe to call more than once."""
        proc, self._proc = self._proc, None
        if proc is not None and proc.poll() is None:
            proc.terminate()
            try:
                proc.wait(timeout=10)
            except subprocess.TimeoutExpired:
                proc.kill()
                proc.wait()
        directory, self._dir = self._dir, None
        if directory is not None:
            shutil.rmtree(directory, ignore_errors=True)
