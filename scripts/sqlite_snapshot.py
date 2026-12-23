"""Take or restore a verified SiftPane SQLite snapshot into a new file.

No application imports, environment loading, workers or provider calls.
"""

import argparse
import os
import sqlite3
import time
from contextlib import closing
from pathlib import Path


def snapshot(source: Path, destination: Path) -> dict[str, int]:
    """Use SQLite online backup so committed WAL entries are included."""
    source = source.resolve(strict=True)
    destination = destination.absolute()
    for suffix in ("-wal", "-shm", "-journal"):
        if Path(str(destination) + suffix).exists():
            raise FileExistsError("Destination has SQLite sidecars. Use a fresh name.")

    deadline = time.monotonic() + 300

    def progress(status, remaining, total):
        if time.monotonic() >= deadline:
            raise TimeoutError("Backup timed out. Retry when database activity is lower.")

    with closing(sqlite3.connect(source.as_uri() + "?mode=ro", uri=True)) as reader:
        # Fail before creating output if this isn't an application database.
        reader.execute("SELECT workspace_id,event_id FROM events LIMIT 0")
        fd = os.open(destination, os.O_CREAT | os.O_EXCL | os.O_WRONLY, 0o600)
        os.close(fd)
        try:
            with closing(sqlite3.connect(destination)) as target:
                reader.backup(target, pages=256, progress=progress)
                # Make the snapshot self-contained even when the source uses WAL.
                target.execute("PRAGMA journal_mode=DELETE").fetchone()
                if target.execute("PRAGMA integrity_check").fetchall() != [("ok",)]:
                    raise ValueError("SQLite integrity check failed")
                if target.execute("PRAGMA foreign_key_check").fetchone() is not None:
                    raise ValueError("Foreign key check failed")
                return {
                    table: target.execute(f"SELECT COUNT(*) FROM {table}").fetchone()[0]
                    for table in ("workspaces", "events", "event_audit_log", "action_executions")
                }
        except BaseException:
            destination.unlink(missing_ok=True)
            raise


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("source", type=Path)
    parser.add_argument("destination", type=Path, help="New file in a private directory")
    args = parser.parse_args()
    try:
        counts = snapshot(args.source, args.destination)
    except (OSError, sqlite3.Error, ValueError) as exc:
        parser.error(str(exc))
    print("Verified SQLite snapshot", counts)


if __name__ == "__main__":
    main()
