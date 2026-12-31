"""Durable evidence for the latest scheduled remote backup (no credentials)."""

import datetime as dt
import hashlib
import json
import os
from pathlib import Path
import re
import tempfile


class BackupStatusError(RuntimeError):
    """Backup evidence cannot be safely recorded."""


class RemoteBackupStatus:
    """Write a private, atomic ledger in the persistent backup volume.

    A new attempt replaces old success *before* any backup work. Success records
    the immutable local file uploaded with rclone --checksum; it is not a live
    check of the remote object. The standalone operator probe reads this format.
    """

    def __init__(self, backup_directory: Path, destination: str):
        self.directory = Path(backup_directory).absolute()
        self.path = self.directory / "remote-backup-status.json"
        destination = destination.strip().rstrip("/")
        if not destination:
            raise ValueError("Remote backup destination is required")
        self.destination_sha256 = hashlib.sha256(destination.encode("utf-8")).hexdigest()
        # Independent of the ledger: a failed replacement can leave an old,
        # valid success on disk. HealthMonitor republishes this observed fault
        # outside the backup volume until a complete write succeeds.
        self._write_healthy = True

    @property
    def write_healthy(self) -> bool:
        return self._write_healthy

    def _check_directory(self):
        if self.directory.is_symlink() or self.directory.resolve() != self.directory:
            raise BackupStatusError("Unsafe backup status directory")
        self.directory.mkdir(parents=True, exist_ok=True)
        if self.path.is_symlink():
            raise BackupStatusError("Unsafe backup status file")

    def _write(self, attempt: dt.datetime, state: str, **details):
        try:
            self._write_atomic(attempt, state, **details)
        except (BackupStatusError, OSError):
            self._write_healthy = False
            raise
        else:
            self._write_healthy = True

    def _write_atomic(self, attempt: dt.datetime, state: str, **details):
        self._check_directory()
        record = {
            "version": 1,
            "state": state,
            "attempt_started_at": attempt.isoformat(),
            "updated_at": dt.datetime.now(dt.timezone.utc).isoformat(),
            "destination_sha256": self.destination_sha256,
            **details,
        }
        temporary = None
        try:
            # Unlike .*.tmp, this name is not removed by daily backup cleanup.
            with tempfile.NamedTemporaryFile(
                mode="w", encoding="utf-8", dir=self.directory,
                prefix="remote-backup-status-", suffix=".tmp", delete=False,
            ) as stream:
                temporary = Path(stream.name)
                os.chmod(temporary, 0o600)
                json.dump(record, stream, ensure_ascii=True)
                stream.flush()
                os.fsync(stream.fileno())
            temporary.replace(self.path)
            if os.name == "posix":
                # Persist the directory entry as well as the file contents.
                descriptor = os.open(self.directory, os.O_RDONLY | os.O_DIRECTORY)
                try:
                    os.fsync(descriptor)
                finally:
                    os.close(descriptor)
        finally:
            if temporary is not None:
                temporary.unlink(missing_ok=True)

    def begin(self) -> dt.datetime:
        attempt = dt.datetime.now(dt.timezone.utc)
        self._write(attempt, "running")
        return attempt

    def fail(self, attempt: dt.datetime, kind: str):
        if kind not in {"local_backup", "remote_upload"}:
            raise ValueError("Unknown backup failure kind")
        self._write(attempt, "failed", failure_kind=kind)

    def fingerprint(self, backup_path: Path) -> dict:
        """Fingerprint only a regular daily backup directly in this volume."""
        self._check_directory()
        path = Path(backup_path).absolute()
        if (path.parent != self.directory or path.is_symlink() or not path.is_file()
                or not re.fullmatch(r"clients-[A-Za-z0-9_+-]{1,100}\.sqlite3", path.name)):
            raise BackupStatusError("Unsafe backup evidence source")
        before = path.stat()
        with path.open("rb") as stream:
            checksum = hashlib.file_digest(stream, "sha256").hexdigest()
        after = path.stat()
        if (before.st_size <= 0 or before.st_size != after.st_size
                or before.st_mtime_ns != after.st_mtime_ns
                or before.st_ino != after.st_ino or path.is_symlink()):
            raise BackupStatusError("Backup changed while recording evidence")
        return {"name": path.name, "size_bytes": after.st_size,
                "mtime_ns": after.st_mtime_ns, "sha256": checksum}

    def succeed(self, attempt: dt.datetime, evidence: dict):
        if self.fingerprint(self.directory / evidence["name"]) != evidence:
            raise BackupStatusError("Backup changed during remote upload")
        self._write(attempt, "success", backup=evidence)
