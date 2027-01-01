"""Read-only SQLite access and sidecar-free evidence capture."""
from __future__ import annotations

from contextlib import contextmanager
import hashlib
from pathlib import Path
import sqlite3
import tempfile
import time


class SnapshotUnavailable(sqlite3.OperationalError):
    """A consistent SQLite snapshot could not be acquired."""


@contextmanager
def read_only(path):
    """Open an existing database with a read transaction and no create permission.

    SQLite may use WAL shared memory. Use a staged snapshot as the input when
    source files and SQLite sidecars must remain byte-for-byte untouched.
    """
    conn = sqlite3.connect(Path(path).resolve().as_uri() + '?mode=ro', uri=True, timeout=5.0)
    conn.row_factory = sqlite3.Row
    try:
        conn.execute('PRAGMA query_only=ON')
        conn.execute('BEGIN')
        yield conn
    finally:
        conn.close()


def _file_version(path):
    try:
        st = path.stat()
    except FileNotFoundError:
        return None
    return st.st_dev, st.st_ino, st.st_size, st.st_mtime_ns, st.st_ctime_ns


def _digest(path, copy_to=None):
    digest = hashlib.sha256()
    with path.open('rb') as source:
        if copy_to is None:
            for chunk in iter(lambda: source.read(1024 * 1024), b''):
                digest.update(chunk)
        else:
            with copy_to.open('wb') as target:
                for chunk in iter(lambda: source.read(1024 * 1024), b''):
                    digest.update(chunk)
                    target.write(chunk)
    return digest.digest()


@contextmanager
def stable_snapshot(path):
    """Stage a quiescent byte image, including committed WAL frames.

    Opening even a read-only SQLite handle on the source can update or create
    its shared-memory file. Capture the main database and WAL as ordinary file
    reads, verify their identities and bytes stayed stable over the capture,
    and let SQLite recover the isolated copy with its own shared memory.
    Refuse a moving source or a live rollback-journal transaction rather than
    treating a potentially incomplete image as evidence.
    """
    source = Path(path).resolve()
    if not source.is_file():
        raise FileNotFoundError(source)
    source_wal = source.with_name(source.name + '-wal')
    source_journal = source.with_name(source.name + '-journal')
    inputs = source, source_wal, source_journal
    scratch = Path(tempfile.gettempdir()).resolve()
    if scratch.is_relative_to(source.parent):
        raise SnapshotUnavailable('temporary directory overlaps SQLite source directory')
    with tempfile.TemporaryDirectory(prefix='jackal-sqlite-', dir=scratch) as directory:
        stage = Path(directory) / 'snapshot.sqlite'
        stage_wal = stage.with_name(stage.name + '-wal')
        for attempt in range(3):
            stage_wal.unlink(missing_ok=True)
            before = tuple(_file_version(p) for p in inputs)
            main, wal, journal = before
            try:
                if main is not None and (journal is None or journal[2] == 0):
                    copied = (_digest(source, stage), _digest(source_wal, stage_wal) if wal else None)
                    if before == tuple(_file_version(p) for p in inputs):
                        observed = (_digest(source), _digest(source_wal) if wal else None)
                        if copied == observed and before == tuple(_file_version(p) for p in inputs):
                            with read_only(stage) as conn:
                                integrity = conn.execute('PRAGMA quick_check').fetchone()
                                if integrity is None or integrity[0] != 'ok':
                                    raise SnapshotUnavailable('staged SQLite snapshot failed quick_check')
                            break
            except FileNotFoundError:
                # A checkpoint may unlink or replace the WAL while capturing it.
                pass
            if attempt < 2:
                time.sleep(0.025 * (attempt + 1))
        else:
            raise SnapshotUnavailable('SQLite source changed during capture or has a rollback journal')
        yield stage
