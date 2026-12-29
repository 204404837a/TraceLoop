"""One local controller per data directory, with an atomic last-run receipt."""
from __future__ import annotations

import json
import os
import sys
import tempfile
from pathlib import Path
from typing import BinaryIO


class Journal:
    def __init__(self, path: Path):
        self.path = path
        self.lock: BinaryIO | None = None

    def open(self) -> dict | None:
        # The OS releases this lock even if the workbench is abruptly killed.
        self.lock = self.path.with_suffix(".lock").open("a+b")
        try:
            if sys.platform == "win32":
                import msvcrt
                self.lock.seek(0)
                msvcrt.locking(self.lock.fileno(), msvcrt.LK_NBLCK, 1)
            else:
                import fcntl
                fcntl.flock(self.lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except OSError:
            self.close()
            raise
        if not self.path.exists():
            return None
        if self.path.stat().st_size > 1024 * 1024:
            raise ValueError("oversized startup record")
        record = json.loads(self.path.read_text(encoding="utf-8"))
        if not isinstance(record, dict) or not isinstance(record.get("run"), dict):
            raise ValueError("invalid startup record")
        return record

    def save(self, record: dict) -> None:
        if self.lock is None:
            raise OSError("startup journal not locked")
        with tempfile.NamedTemporaryFile(mode="w", encoding="utf-8", dir=self.path.parent,
                                         delete=False) as pending:
            try:
                json.dump(record, pending, ensure_ascii=False, allow_nan=False)
                pending.flush()
                os.fsync(pending.fileno())
            except BaseException:
                pending.close()
                Path(pending.name).unlink(missing_ok=True)
                raise
        try:
            os.replace(pending.name, self.path)
        finally:
            Path(pending.name).unlink(missing_ok=True)

    def close(self) -> None:
        if self.lock is not None:
            self.lock.close()
            self.lock = None
