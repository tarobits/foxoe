"""Package actual build outputs in an isolated tagged repository, then verify them."""
import json
from pathlib import Path
import shutil
import subprocess

import pytest
from deploy.assets import unpack
from scripts.package_frontend import package


def test_real_build_round_trip_and_dirty_checkout_rejection(tmp_path):
    """Round-trip actual generated assets and reject packaging an edited source checkout."""
    source = Path(__file__).parents[1]
    root = tmp_path / 'source'
    root.mkdir()
    for directory in ('dist', 'extension', 'foxoe/assets/icons'):
        assert (source / directory).is_dir(), 'Run npm run build before packaging tests'
        # Finder metadata is local workspace state, not a generated build asset.
        shutil.copytree(source / directory, root / directory, ignore=shutil.ignore_patterns('release', '.DS_Store'))
    (root / 'package.json').write_text(json.dumps({'version': '1.0.0'}))
    shutil.copyfile(source / 'foxoe/icon_catalog.json', root / 'foxoe/icon_catalog.json')
    def git(*args):
        """Run Git only inside the disposable release fixture."""
        return subprocess.check_output(['git', *args], cwd=root, text=True).strip()
    git('init', '-q')
    git('config', 'user.name', 'Release test')
    git('config', 'user.email', 'test@example.invalid')
    git('add', '.')
    git('commit', '-qm', 'test: isolated asset fixture')
    git('tag', 'v1.0.0')
    archive = package(root, tmp_path / 'output', 'v1.0.0')
    unpack(archive, tmp_path / 'extracted', git('rev-parse', 'HEAD'), '1.0.0')
    for directory in ('dist', 'extension', 'foxoe/assets/icons'):
        for file in (root / directory).rglob('*'):
            if file.is_file():
                assert (tmp_path / 'extracted' / file.relative_to(root)).read_bytes() == file.read_bytes()
    (root / 'extension/background.js').write_text('unexpected edit')
    with pytest.raises(ValueError, match='clean'):
        package(root, tmp_path / 'rejected', 'v1.0.0')
    assert not (tmp_path / 'rejected').exists()
