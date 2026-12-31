"""Publication/backup barrier and explicit recovery epoch. No network or app imports."""
from contextlib import contextmanager, closing
import hashlib
import json
import os
from pathlib import Path
import re
import sqlite3
import tempfile
import threading
import uuid

TABLE = '_publication_backup_v1'
CONTROL = 'control.json'
_locks = {}
_guard = threading.Lock()
_local = threading.local()


def plain(path):
    path = Path(path).absolute()
    if path.resolve() != path or path.is_symlink():
        raise ValueError('Redirected publication path.')
    return path


def digest(value):
    return hashlib.sha256(json.dumps(value, sort_keys=True, ensure_ascii=False).encode()).hexdigest()


def atomic(path, value):
    path = plain(path)
    path.parent.mkdir(parents=True, exist_ok=True)
    fd, temp = tempfile.mkstemp(prefix='.publication-', dir=path.parent)
    try:
        with os.fdopen(fd, 'w', encoding='utf-8') as stream:
            json.dump(value, stream, sort_keys=True, ensure_ascii=False)
            stream.flush()
            os.fsync(stream.fileno())
        os.replace(temp, path)
        if os.name != 'nt':
            directory = os.open(path.parent, os.O_RDONLY | os.O_DIRECTORY)
            try:
                os.fsync(directory)
            finally:
                os.close(directory)
    finally:
        if os.path.exists(temp):
            os.unlink(temp)


@contextmanager
def barrier(journal):
    journal = plain(journal)
    journal.parent.mkdir(parents=True, exist_ok=True)
    key = str(journal)
    with _guard:
        mutex = _locks.setdefault(key, threading.RLock())
    with mutex:
        held = getattr(_local, 'held', set())
        if key in held:
            yield
            return
        lock_path = plain(journal.parent / ('.' + journal.name + '.lock'))
        with lock_path.open('a+b') as stream:
            if stream.seek(0, 2) == 0:
                stream.write(b'0'); stream.flush()
            stream.seek(0)
            if os.name == 'nt':
                import msvcrt
                msvcrt.locking(stream.fileno(), msvcrt.LK_NBLCK, 1)
                release = lambda: msvcrt.locking(stream.fileno(), msvcrt.LK_UNLCK, 1)
            else:
                import fcntl
                fcntl.flock(stream, fcntl.LOCK_EX | fcntl.LOCK_NB)
                release = lambda: fcntl.flock(stream, fcntl.LOCK_UN)
            _local.held = held | {key}
            try:
                yield
            finally:
                _local.held = held
                stream.seek(0); release()


def receipts(journal):
    journal = plain(journal)
    values = {}
    for path in journal.glob('*.json'):
        if path.name == CONTROL:
            continue
        plain(path)
        if not re.fullmatch(r'[a-f0-9]{64}', path.stem):
            raise ValueError('Unrecognized publication receipt.')
        value = json.loads(path.read_text(encoding='utf-8'))
        if (not isinstance(value, dict) or value.get('status') not in ('applying', 'applied')
                or not re.fullmatch(r'[a-f0-9]{64}', str(value.get('fingerprint', '')))):
            raise ValueError('Invalid publication receipt; recovery required.')
        values[path.stem] = value
    return values


def read_control(journal):
    value = json.loads(plain(Path(journal) / CONTROL).read_text(encoding='utf-8'))
    if (value.get('schema') != 1 or value.get('status') not in ('ready', 'blocked')
            or not re.fullmatch(r'[a-f0-9]{32}', str(value.get('epoch', '')))
            or not isinstance(value.get('receipts'), dict)
            or any(not re.fullmatch(r'[a-f0-9]{64}', k) or not re.fullmatch(r'[a-f0-9]{64}', str(v))
                   for k, v in value['receipts'].items())):
        raise ValueError('Invalid publication recovery state.')
    return value


def require_ready(journal):
    try:
        state = read_control(journal)
        actual = receipts(journal)
    except (OSError, ValueError, TypeError, AttributeError):
        raise ValueError('Publication history is missing or corrupt; apply is blocked.') from None
    if state['status'] != 'ready' or state['receipts'] != {k: v['fingerprint'] for k, v in actual.items()}:
        raise ValueError('Publication history is incomplete; apply is blocked.')
    return state


def initialize(journal, *, acknowledge_complete_history=False):
    """Explicit installation/adoption, never invoked by apply or app startup."""
    if not acknowledge_complete_history:
        raise ValueError('Explicit complete-history acknowledgement is required.')
    with barrier(journal):
        path = plain(Path(journal) / CONTROL)
        if path.exists():
            raise ValueError('Recovery state exists; initialization cannot reset it.')
        actual = receipts(journal)
        state = {'schema': 1, 'status': 'ready', 'epoch': uuid.uuid4().hex,
                 'receipts': {k: v['fingerprint'] for k, v in actual.items()}}
        atomic(path, state)
        return state


def claim(journal, identifier, fingerprint):
    state = require_ready(journal)
    if identifier in state['receipts']:
        raise ValueError('Publication already has a claim.')
    state['receipts'][identifier] = fingerprint
    # Claim first. A crash before the receipt makes missing evidence a hard block.
    atomic(Path(journal) / CONTROL, state)


def snapshot(journal):
    actual = receipts(journal)
    try:
        state = require_ready(journal)
    except (ValueError, OSError):
        state = None
    return {'schema': 1, 'control': state, 'receipts': actual}


def embed(database, bundle):
    with closing(sqlite3.connect(database)) as db, db:
        db.execute(f'CREATE TABLE IF NOT EXISTS {TABLE} (id INTEGER PRIMARY KEY CHECK(id=1), payload TEXT NOT NULL, sha256 TEXT NOT NULL)')
        db.execute(f'INSERT OR REPLACE INTO {TABLE} VALUES (1, ?, ?)',
                   (json.dumps(bundle, sort_keys=True, ensure_ascii=False), digest(bundle)))


def extract(database):
    with closing(sqlite3.connect(Path(database).resolve().as_uri() + '?mode=ro', uri=True)) as db:
        if not db.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name=?", (TABLE,)).fetchone():
            return None  # Legacy database restores data, but cannot enable apply.
        rows = db.execute(f'SELECT payload, sha256 FROM {TABLE}').fetchall()
    if len(rows) != 1:
        raise ValueError('Invalid publication backup bundle.')
    value = json.loads(rows[0][0])
    if digest(value) != rows[0][1] or value.get('schema') != 1 or not isinstance(value.get('receipts'), dict):
        raise ValueError('Publication backup failed verification.')
    return value


def block(journal):
    try:
        state = read_control(journal)
    except (OSError, ValueError, TypeError, AttributeError):
        state = {'schema': 1, 'epoch': uuid.uuid4().hex, 'receipts': {}}
    state['status'] = 'blocked'
    atomic(Path(journal) / CONTROL, state)


def restore(journal, bundle):
    """Called under the same barrier, after DB restore. Failure leaves blocked."""
    if not bundle or not bundle.get('control') or bundle['control'].get('status') != 'ready':
        return False
    expected = bundle['control'].get('receipts')
    restored = bundle['receipts']
    if expected != {k: v.get('fingerprint') for k, v in restored.items()}:
        raise ValueError('Incomplete publication backup.')
    actual = receipts(journal)
    for key, value in restored.items():
        if (not re.fullmatch(r'[a-f0-9]{64}', key) or value.get('status') not in ('applying', 'applied')
                or not re.fullmatch(r'[a-f0-9]{64}', str(value.get('fingerprint', '')))):
            raise ValueError('Invalid restored receipt.')
        if key in actual and actual[key]['fingerprint'] != value['fingerprint']:
            raise ValueError('Conflicting publication histories; manual recovery required.')
        # Never discard a newer tombstone or downgrade a confirmed commit.
        if key not in actual or actual[key]['status'] != 'applied':
            atomic(Path(journal) / (key + '.json'), value)
    merged = receipts(journal)
    state = {'schema': 1, 'status': 'ready', 'epoch': uuid.uuid4().hex,
             'restored_from_epoch': bundle['control']['epoch'],
             'receipts': {k: v['fingerprint'] for k, v in merged.items()}}
    atomic(Path(journal) / CONTROL, state)
    require_ready(journal)
    return True


if __name__ == '__main__':
    import argparse
    parser = argparse.ArgumentParser(description='Explicit publication recovery control')
    parser.add_argument('command', choices=['status', 'initialize'])
    parser.add_argument('journal', type=Path)
    parser.add_argument('--acknowledge-complete-history', action='store_true')
    args = parser.parse_args()
    result = (initialize(args.journal, acknowledge_complete_history=args.acknowledge_complete_history)
              if args.command == 'initialize' else require_ready(args.journal))
    print(json.dumps({'status': result['status'], 'epoch': result['epoch'], 'receipt_count': len(result['receipts'])}))
