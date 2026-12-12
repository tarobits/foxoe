"""Only completed, explicitly recorded deployment generations are eligible."""
import json
import re
import shutil
import time
from pathlib import Path


def record(root, backup, previous, release, atomic_json):
    """Mark a completed generation with its installation identity and referenced releases."""
    atomic_json(backup / 'generation.json', {
        'schema': 1, 'root': str(root.resolve()), 'completed_ns': time.time_ns(),
        'previous': str(previous) if previous else None, 'release': str(release),
    })


def prune(root, keep):
    """Remove expired, explicitly owned generations while preserving recovery references.

    Pending activation blocks cleanup. Active releases, retained generations,
    failed work and unknown legacy records are never inferred to be disposable.
    A completion marker remains until its payload cleanup succeeds, enabling retry.
    """
    if type(keep) is not int or keep < 1:
        raise ValueError('invalid retention')
    # A failed/interrupted activation can reference any retained generation.
    if (root / 'pending.json').exists():
        return
    active = (root / 'current').resolve()
    entries = []
    protected = {active}
    backups = root / 'backups'
    if not backups.is_dir() or backups.is_symlink() or (root / 'releases').is_symlink():
        return
    for backup in backups.iterdir():
        if backup.is_symlink() or not backup.is_dir() or not re.fullmatch('[a-f0-9]{32}', backup.name):
            continue
        marker = backup / 'generation.json'
        if marker.is_symlink():
            continue
        if not marker.exists():
            try:
                activation = json.loads((backup / 'activation.json').read_text())
                if not isinstance(activation, dict):
                    continue
                protected.update(Path(activation[key]) for key in ('previous', 'release') if activation.get(key))
            except (OSError, ValueError, TypeError):
                # Unknown legacy snapshots cannot establish ownership of a release.
                pass
            continue
        try:
            data = json.loads(marker.read_text())
            if not isinstance(data, dict) or data.get('schema') != 1 or data.get('root') != str(root.resolve()):
                continue
            if type(data['completed_ns']) is not int:
                continue
            paths = [Path(data[key]) for key in ('previous', 'release') if data.get(key)]
            if not paths or any(path.parent != root / 'releases' or path.is_symlink()
                                or not re.fullmatch('[a-f0-9]{32}', path.name) for path in paths):
                continue
            entries.append((data['completed_ns'], backup, paths))
        except (OSError, ValueError, TypeError, KeyError):
            continue
    entries.sort(key=lambda item: (item[0], item[1].name), reverse=True)
    for _, _, paths in entries[:keep]:
        protected.update(paths)
    # Failed releases and legacy snapshots have no completion record and are
    # never inferred to be disposable. Only paths named by expired records go.
    for _, backup, paths in entries[keep:]:
        for path in paths:
            if path not in protected and path.exists():
                shutil.rmtree(path)
        # Keep the record until all payload removal succeeds so retries work.
        for child in backup.iterdir():
            if child.name != 'generation.json':
                if child.is_symlink() or not child.is_dir():
                    child.unlink()
                else:
                    shutil.rmtree(child)
        (backup / 'generation.json').unlink()
        backup.rmdir()
