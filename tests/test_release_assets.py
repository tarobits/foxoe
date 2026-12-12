"""Exercise untrusted downloads and archives before touching an active release."""
import hashlib
import io
import json
from pathlib import Path
import stat
import zipfile

import pytest
from deploy import assets
from test_deploy import deploy, installation


def bundle(path, change=None):
    """Create a minimal internally consistent archive, optionally mutating it for an attack."""
    files = {name: b'asset' for name in (
        'dist/index.html', 'dist/LICENSE', 'dist/THIRD_PARTY_NOTICES.txt',
        'dist/heroicons.svg', 'extension/manifest.json', 'extension/background.js',
        'extension/icons/foxoe-16.png', 'extension/icons/foxoe-32.png',
        'extension/icons/foxoe-48.png', 'extension/icons/foxoe-128.png',
        'foxoe/assets/icons/foxoe.png', 'foxoe/assets/icons/home.png')}
    digest = hashlib.sha256()
    for name in sorted(files):
        if name.startswith('extension/'):
            digest.update((name.removeprefix('extension/') + '\0').encode())
            digest.update(files[name])
    fingerprint = digest.hexdigest()
    files.update({
        'extension/build.json': json.dumps({'build': fingerprint}).encode(),
        'extension/build.js': f'export const BUILD = "{fingerprint}";\n'.encode(),
        'extension/build-content.js': f'globalThis.__foxoeBuild = "{fingerprint}";\n'.encode(),
    })
    manifest = {'schema': 1, 'commit': 'abc', 'version': '1.0.0',
                'files': {k: hashlib.sha256(v).hexdigest() for k, v in files.items()}}
    if change:
        change(files, manifest)
    with zipfile.ZipFile(path, 'w') as archive:
        archive.writestr(assets.MANIFEST, json.dumps(manifest))
        for name, data in files.items():
            archive.writestr(name, data)
    return path


def test_valid_bundle_contains_extension_and_device_artwork(tmp_path):
    """Require a verified archive to restore both extension metadata and device icons."""
    archive = bundle(tmp_path / 'assets.zip')
    assets.unpack(archive, tmp_path / 'output', 'abc', '1.0.0')
    assert (tmp_path / 'output/foxoe/assets/icons/home.png').read_bytes() == b'asset'
    assert (tmp_path / 'output/extension/build.json').is_file()


@pytest.mark.parametrize('release', [None, {}, {'assets': None}, {'assets': [None]},
                                    {'assets': [{'name': assets.ASSET, 'digest': 1}]},
                                    {'assets': [{'name': assets.ASSET, 'browser_download_url': 'https://github.com:bad/a'}]}])
def test_invalid_asset_metadata_fails_with_a_controlled_error(release):
    """Convert malformed published-asset metadata into the expected validation error."""
    with pytest.raises(assets.AssetError):
        assets.asset_metadata(release)


def test_download_does_not_remove_an_existing_destination(tmp_path, monkeypatch):
    """Ensure exclusive download creation never deletes a file owned by another operation."""
    destination = tmp_path / 'existing'
    destination.write_bytes(b'keep')
    monkeypatch.setattr(assets, 'asset_metadata', lambda _: {'browser_download_url': 'https://github.com/asset'})
    class Opener:
        """Supply a fake network body while exercising real destination-file ownership."""
        def open(self, *args, **kwargs):
            """Return replacement bytes that must never overwrite the existing destination."""
            return io.BytesIO(b'new')
    monkeypatch.setattr(assets.urllib.request, 'build_opener', lambda *args: Opener())
    with pytest.raises(FileExistsError):
        assets.download({}, destination)
    assert destination.read_bytes() == b'keep'


@pytest.mark.parametrize('attack', ['traversal', 'absolute', 'backslash', 'duplicate', 'symlink',
                                   'corrupt', 'commit', 'version', 'missing', 'hash', 'fingerprint', 'budget'])
def test_invalid_bundle_never_creates_destination_and_next_valid_bundle_works(tmp_path, monkeypatch, attack):
    """Reject hostile paths, metadata and archive entries before any extraction, then retry."""
    def change(files, manifest):
        """Inject the selected manifest or payload inconsistency into an otherwise valid bundle."""
        if attack in ('traversal', 'absolute', 'backslash'):
            name = {'traversal': 'dist/../../escape', 'absolute': '/escape', 'backslash': 'dist/..\\escape'}[attack]
            files[name] = b'bad'
            manifest['files'][name] = hashlib.sha256(b'bad').hexdigest()
        if attack in ('commit', 'version'):
            manifest[attack] = 'wrong'
        if attack == 'missing':
            del files['foxoe/assets/icons/home.png']
            del manifest['files']['foxoe/assets/icons/home.png']
        if attack == 'hash':
            files['dist/index.html'] = b'tampered'
        if attack == 'fingerprint':
            files['extension/background.js'] = b'tampered'
            manifest['files']['extension/background.js'] = hashlib.sha256(b'tampered').hexdigest()
    archive = bundle(tmp_path / 'assets.zip', change)
    if attack == 'corrupt':
        archive.write_bytes(b'not a zip')
    if attack in ('duplicate', 'symlink'):
        with zipfile.ZipFile(archive, 'a') as output:
            entry = zipfile.ZipInfo('dist/index.html' if attack == 'duplicate' else 'dist/link')
            entry.external_attr = (stat.S_IFLNK | 0o777) << 16 if attack == 'symlink' else 0
            output.writestr(entry, b'bad')
    with monkeypatch.context() as patch:
        if attack == 'budget':
            patch.setattr(assets, 'MAX_UNPACKED', 1)
        with pytest.raises(assets.AssetError):
            assets.unpack(archive, tmp_path / 'output', 'abc', '1.0.0')
    assert not (tmp_path / 'output').exists()
    assert not (tmp_path / 'escape').exists()
    assets.unpack(bundle(archive), tmp_path / 'output', 'abc', '1.0.0')


@pytest.mark.parametrize('failure', ['digest', 'short', 'large', 'network'])
def test_download_failures_remove_partial_files(tmp_path, monkeypatch, failure):
    """Delete only the newly created partial download on integrity or network failures."""
    payload = b'valid'
    release = {'assets': [{'name': assets.ASSET, 'size': len(payload),
                           'digest': 'sha256:' + hashlib.sha256(payload).hexdigest(),
                           'browser_download_url': 'https://github.com/tarobits/foxoe/releases/download/v1.0.0/' + assets.ASSET}]}
    class Opener:
        """Simulate corrupt, truncated, oversized or unavailable asset responses."""
        def open(self, *args, **kwargs):
            """Return the selected bad body or fail before providing a response."""
            if failure == 'network':
                raise OSError('offline')
            return io.BytesIO({'digest': b'wrong', 'short': b'v', 'large': payload * 2}[failure])
    monkeypatch.setattr(assets.urllib.request, 'build_opener', lambda *args: Opener())
    with pytest.raises((assets.AssetError, OSError)):
        assets.download(release, tmp_path / 'download')
    assert not (tmp_path / 'download').exists()


def test_prebuilt_prepare_never_executes_node_and_rejects_assets_before_activation(installation, monkeypatch):
    """Stage verified assets without local compilation and leave the active release untouched."""
    root, old, _, _, calls = installation
    def command(*args, **kwargs):
        """Model fetched source files and fail immediately if preparation attempts a Node build."""
        assert args[0] not in ('node', 'npm')
        if args[:2] == ('git', 'init'):
            target = Path(args[-1])
            for name in ('pyproject.toml', 'package-lock.json', 'foxoe/server.py', 'deploy/manage.py'):
                path = target / name
                path.parent.mkdir(parents=True, exist_ok=True)
                path.touch()
            (target / 'foxoe/icon_catalog.json').write_text('{"home": "HomeIcon"}')
            (target / 'extension').mkdir()
            for name in ('background.js', 'manifest.json'):
                (target / 'extension' / name).write_bytes(b'asset')
        return 'abc'
    monkeypatch.setattr(deploy, 'run', command)
    monkeypatch.setattr(deploy, 'validate_release', lambda *args: None)
    monkeypatch.setattr(assets, 'download', lambda selected, path: bundle(path))
    prepared, _ = deploy.prepare_release(root, deploy.REPOSITORY, 'v1.0.0', None, {})
    assert (prepared / 'extension/build.json').is_file()
    assert (root / 'current').resolve() == old
    assert not calls
    monkeypatch.setattr(assets, 'download', lambda selected, path: bundle(path, lambda f, m: m.update(commit='wrong')))
    before = set((root / 'releases').iterdir())
    with pytest.raises(deploy.DeploymentError):
        deploy.prepare_release(root, deploy.REPOSITORY, 'v1.0.0', None, {})
    assert set((root / 'releases').iterdir()) == before
    assert not calls


def test_check_does_not_create_root_or_recover_or_download(tmp_path, monkeypatch):
    """Require check mode to report pending recovery without mutating installation state."""
    monkeypatch.setattr(deploy.platform, 'system', lambda: 'Linux')
    monkeypatch.setattr(deploy.os, 'geteuid', lambda: 1000)
    monkeypatch.setattr(deploy.Path, 'home', lambda: tmp_path)
    monkeypatch.setattr(deploy, 'prerequisites', lambda: None)
    monkeypatch.setattr(deploy, 'check_install_port', lambda: None)
    monkeypatch.setattr(deploy, 'published_release', lambda *args: {'tag_name': 'v1.0.0'})
    monkeypatch.setattr(assets, 'asset_metadata', lambda *args: {})
    monkeypatch.setattr(assets, 'download', lambda *args: pytest.fail('No download'))
    root = tmp_path / 'runtime'
    deploy.main(['install', '--directory', str(root), '--check'])
    assert not root.exists()
    root.mkdir()
    (root / 'pending.json').write_text('{}')
    with pytest.raises(deploy.DeploymentError):
        deploy.main(['update', '--directory', str(root), '--check'])
    assert (root / 'pending.json').read_text() == '{}'


@pytest.mark.parametrize('selected', ['v0.9.0', 'v1.0.0', None])
def test_check_current_or_waiting_channel_needs_no_archive_and_saves_nothing(installation, monkeypatch, selected, capsys):
    """Keep no-op and waiting-channel checks independent of asset availability and writes."""
    root, old, _, _, calls = installation
    unit = root / '.config/systemd/user/foxoe.service'
    unit.parent.mkdir(parents=True)
    unit.write_text('managed unit')
    monkeypatch.setattr(deploy.Path, 'home', lambda: root)
    monkeypatch.setattr(deploy.platform, 'system', lambda: 'Linux')
    monkeypatch.setattr(deploy.os, 'geteuid', lambda: 1000)
    monkeypatch.setattr(deploy, 'prerequisites', lambda: None)
    def select(*args):
        """Return the selected synthetic release or report an empty channel."""
        if selected is None:
            raise deploy.NoRelease()
        return {'tag_name': selected}
    monkeypatch.setattr(deploy, 'published_release', select)
    monkeypatch.setattr(assets, 'asset_metadata', lambda _: pytest.fail('No archive needed'))
    before = (root / 'installation.json').read_bytes()
    deploy.main(['update', '--directory', str(root), '--channel', 'stable', '--keep-generations', '3', '--check'])
    assert 'Would keep v1.0.0' in capsys.readouterr().out
    assert (root / 'installation.json').read_bytes() == before
    assert (root / 'current').resolve() == old
    assert not calls


@pytest.mark.parametrize('failure', ['missing_icon', 'extra_icon', 'extension_source', 'missing_extension_icon'])
def test_source_validation_rejects_complete_but_mismatched_artifacts(tmp_path, failure):
    """Bind extracted artwork and extension bytes to the exact source inventory."""
    staged = tmp_path / 'staged'
    assets.unpack(bundle(tmp_path / 'bundle.zip'), staged, 'abc', '1.0.0')
    source = tmp_path / 'source'
    (source / 'foxoe').mkdir(parents=True)
    (source / 'foxoe/icon_catalog.json').write_text('{"home": "HomeIcon"}')
    (source / 'extension').mkdir()
    for name in ('background.js', 'manifest.json'):
        (source / 'extension' / name).write_bytes(b'asset')
    assets.validate_source(staged, source)
    if failure == 'missing_icon':
        (source / 'foxoe/icon_catalog.json').write_text('{"home": "HomeIcon", "required": "X"}')
    elif failure == 'extra_icon':
        (staged / 'foxoe/assets/icons/unexpected.png').touch()
    elif failure == 'extension_source':
        (staged / 'extension/background.js').write_text('different source')
    else:
        (staged / 'extension/icons/foxoe-16.png').unlink()
    with pytest.raises(assets.AssetError):
        assets.validate_source(staged, source)
