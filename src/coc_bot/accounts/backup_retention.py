"""Limit each bot profile to its five newest verified account snapshots."""
from datetime import datetime
import hashlib
import json
import logging
import os
from pathlib import Path
import re
import stat


KEEP = 5
STAMP = '%Y%m%dT%H%M%S%fZ'
_NAME = re.compile(r'[0-9]{8}T[0-9]{12}Z')
_log = logging.getLogger(__name__)


def backup_directory(root):
    """Never let a redirected data or backup folder point outside this profile."""
    base = Path(root).resolve() / 'data' / 'account_backups'
    for path in (base.parent, base):
        if path.is_symlink() or path.resolve() != path:
            raise ValueError('Refusing a redirected account backup directory')
    return base


def _timestamped(path):
    if not _NAME.fullmatch(path.name):
        return False
    try:
        datetime.strptime(path.name, STAMP)
    except ValueError:
        return False
    return True


def _digest(path):
    with path.open('rb') as source:
        digest = hashlib.sha256()
        for chunk in iter(lambda: source.read(1024 * 1024), b''):
            digest.update(chunk)
        return digest.hexdigest()


def _verified_files(snapshot):
    """Use enumerated paths for removal, never paths supplied by a manifest."""
    files = {}
    folders = []
    pending = [snapshot]
    while pending:
        directory = pending.pop()
        if (directory.is_symlink() or directory.resolve() != directory
                or directory.is_mount() or not directory.is_dir()):
            return None
        folders.append(directory)
        children = list(directory.iterdir())
        if not children:
            return None
        for child in children:
            info = child.lstat()
            if stat.S_ISDIR(info.st_mode):
                pending.append(child)
            elif stat.S_ISREG(info.st_mode) and info.st_nlink == 1:
                files[str(child.relative_to(snapshot))] = child
            else:
                return None
    manifest = files.pop('manifest.json', None)
    if not manifest:
        return None
    try:
        recorded = json.loads(manifest.read_text(encoding='utf-8'))
    except ValueError:
        return None
    if not files or not isinstance(recorded, dict) or recorded.keys() != files.keys():
        return None
    if any(_digest(path) != recorded[name] for name, path in files.items()):
        return None
    return [*files.values(), manifest, *reversed(folders)]


def _recovery_active(data):
    def mapping(value):
        if not isinstance(value, dict):
            raise ValueError('Unreadable recovery state')
        return value

    def state(name):
        path = data / name
        return mapping(json.loads(path.read_text(encoding='utf-8'))) if path.exists() else {}

    layout = state('layouts/state.json')
    draft = mapping(layout.get('draft') or {})
    survey = mapping(layout.get('last_survey') or {})
    setup = state('builder_base/setup.json')
    return (layout.get('pending') or survey.get('payment')
            or draft.get('placement') or draft.get('payment')
            or (setup and setup.get('phase') != 'complete'))


def prune_account_backups(root, *, dry_run=False, just_saved=None):
    """Run after a successful backup. Ignore incomplete or modified snapshots."""
    base = backup_directory(root)
    if not base.is_dir():
        return 0
    snapshots = sorted((p for p in base.iterdir() if _timestamped(p)), reverse=True)
    if len(snapshots) <= KEEP or _recovery_active(base.parent):
        return 0
    # Never expire the snapshot this caller just created on a clock rollback.
    if just_saved is not None and snapshots[0] != just_saved:
        return 0
    if any(not _verified_files(p) for p in snapshots[:KEEP]):
        _log.warning('Keeping older backups because recent backups could not be verified')
        return 0
    removed = 0
    for snapshot in reversed(snapshots[KEEP:]):
        paths = _verified_files(snapshot)
        if not paths:
            _log.warning('Preserving incomplete or modified account backup %s', snapshot.name)
            continue
        if not dry_run:
            for path in paths:
                if path.resolve() != path or path.is_symlink():
                    raise ValueError('Account backup changed during cleanup')
                if path.is_dir():
                    path.rmdir()
                else:
                    path.unlink()
        removed += 1
    return removed
