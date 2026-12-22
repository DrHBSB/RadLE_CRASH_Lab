"""Archive only the confirmed stopped Helium writer, after backup verification."""
import hashlib
from pathlib import Path

BACKUP_NAME = 'helium_recovery_backup_20261223_0000_IST'
ARCHIVE_NAME = 'writer.lock.stale-20261223-0000-IST-pid3435'
LOCK_SHA256 = 'd80d4a47ee832a474d99bf56f67ad56818261dbeb4090d9305c6208a32d19b45'
BACKUP_SHA256 = {
    'raw/results.csv': 'e8eb82ec35e8ba79b85a523cfe21e926bdbaad8e64862a6c26f80f4d1e720191',
    'raw/results.csv.concurrent/checkpoint.json': 'b2be55ff96535506ec291eecc3df57bf736756d2f4145c426100cda757f0eb67',
    'raw/results.csv.concurrent/queue/events.jsonl': '32f32278209fb4667b0d1ef49fc27f243dcf5a0aab475a237ddf96065bea3b94',
}


def digest(path):
    with path.open('rb') as stream:
        return hashlib.file_digest(stream, 'sha256').hexdigest()


def archive_stale_helium_locks(run_root):
    """One-time recovery for the owner-confirmed dead writer; no inference."""
    run_root = Path(run_root)
    if run_root.name != 'gemini_helium_xhigh_direct_20261222':
        raise RuntimeError('Recovery was authorized for the original Helium run only')
    folder = run_root / 'raw/results.csv.concurrent'
    locks = [folder / 'writer.lock', folder / 'queue/writer.lock']
    if not any(lock.exists() for lock in locks):
        print('Helium recovery: both writer locks absent.')
        return
    for relative, expected in BACKUP_SHA256.items():
        original = run_root / relative
        backup = run_root / BACKUP_NAME / original.name
        if digest(original) != expected or digest(backup) != expected:
            raise RuntimeError(f'Helium recovery refused: evidence or backup changed ({original.name})')
    for lock in locks:
        archive = lock.with_name(ARCHIVE_NAME)
        if lock.exists() == archive.exists():
            raise RuntimeError('Helium recovery refused: missing or conflicting lock archive')
        if digest(lock if lock.exists() else archive) != LOCK_SHA256:
            raise RuntimeError('Helium recovery refused: unexpected writer lock')
    for lock in locks:
        if lock.exists():
            archive = lock.with_name(ARCHIVE_NAME)
            if archive.exists() or digest(lock) != LOCK_SHA256:
                raise RuntimeError('Helium recovery refused: writer lock changed')
            lock.rename(archive)
    if any(lock.exists() for lock in locks):
        raise RuntimeError('Helium recovery refused: a writer lock remains')
    print('Helium recovery: backups verified and both stale writer locks archived.')
