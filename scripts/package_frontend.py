"""Package the tagged dashboard, extension and device artwork as one release unit."""
import argparse
import hashlib
import json
import os
from pathlib import Path
import stat
import subprocess
import tempfile
import zipfile

from deploy.assets import ASSET, MANIFEST, allowed, unpack, validate_source


def package(root, output, tag):
    """Build a new archive from a clean tagged checkout and verify it by extraction.

    The package includes the dashboard, extension and device icons as one release
    unit. Version, revision, path and source checks must all pass; failed final
    verification removes the newly created archive.
    """
    def git(*args):
        """Read Git metadata from the candidate source checkout, failing on command errors."""
        return subprocess.check_output(['git', *args], cwd=root, text=True).strip()
    commit = git('rev-parse', 'HEAD')
    version = json.loads((root / 'package.json').read_text())['version']
    if tag != 'v' + version or git('rev-parse', '--verify', f'refs/tags/{tag}^{{commit}}') != commit:
        raise ValueError('Release tag, commit and package version must match')
    if git('status', '--porcelain', '--untracked-files=all'):
        raise ValueError('Package from a clean tagged checkout')
    if list(root.glob('.env*')) or any(key.startswith('VITE_') for key in os.environ):
        raise ValueError('Release builds must not receive deployment environment settings')
    files = {}
    for directory in ('dist', 'extension', 'foxoe/assets/icons'):
        base = root / directory
        if base.is_symlink() or not base.is_dir():
            raise ValueError('Build all assets before packaging')
        for path in sorted(base.rglob('*')):
            if path.is_symlink():
                raise ValueError('Symlinks are not allowed in release assets')
            if path.is_dir():
                continue
            if path.name == '.DS_Store':
                continue
            name = path.relative_to(root).as_posix()
            if not path.is_file() or not allowed(name):
                raise ValueError('Unexpected release asset')
            files[name] = path.read_bytes()
    manifest = {'schema': 1, 'version': version, 'commit': commit,
                'files': {name: hashlib.sha256(data).hexdigest() for name, data in files.items()}}
    output.mkdir(parents=True, exist_ok=True)
    archive = output / ASSET
    with zipfile.ZipFile(archive, 'x', compression=zipfile.ZIP_DEFLATED) as bundle:
        for name, data in {MANIFEST: json.dumps(manifest, sort_keys=True).encode(), **files}.items():
            entry = zipfile.ZipInfo(name)
            entry.create_system = 3
            entry.external_attr = (stat.S_IFREG | 0o644) << 16
            entry.compress_type = zipfile.ZIP_DEFLATED
            bundle.writestr(entry, data)
    try:
        with tempfile.TemporaryDirectory() as temporary:
            unpack(archive, Path(temporary) / 'assets', commit, version)
            validate_source(Path(temporary) / 'assets', root)
    except BaseException:
        archive.unlink()
        raise
    return archive


if __name__ == '__main__':
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--tag', required=True)
    parser.add_argument('--output', type=Path, default=Path('dist/release'))
    args = parser.parse_args()
    print(package(Path.cwd(), args.output, args.tag))
