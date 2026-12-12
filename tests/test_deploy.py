"""Exercise deployment failure boundaries without root, downloads or systemd."""
import importlib.util
from email.message import Message
import json
import os
from pathlib import Path
import subprocess
import io
import errno
import shutil
import sys
import urllib.error

import pytest

spec = importlib.util.spec_from_file_location('foxoe_deploy', Path(__file__).parents[1] / 'deploy/manage.py')
assert spec is not None and spec.loader is not None
deploy = importlib.util.module_from_spec(spec)
spec.loader.exec_module(deploy)


@pytest.mark.parametrize('name', ['update.sh', 'install.sh', 'setup-system.sh'])
def test_shell_entry_points_are_directly_executable_from_another_directory(tmp_path, name):
    """Run help and invalid arguments outside the checkout without creating installation state."""
    script = Path(__file__).parents[1] / name
    assert script.stat().st_mode & 0o111 == 0o111, f'{name} must retain its executable bit in release checkouts'
    # Help and invalid arguments must exit before platform checks or deployment
    # mutations, and the wrappers must locate Python relative to their own path.
    for args, expected in [(['--help'], 0), (['--not-a-foxoe-option'], 2)]:
        result = subprocess.run([str(script), *args], cwd=tmp_path, capture_output=True, text=True, timeout=10)
        assert result.returncode == expected, result.stderr
        assert 'usage:' in (result.stdout + result.stderr).lower()
    assert not list(tmp_path.iterdir())


@pytest.fixture
def installation(tmp_path, monkeypatch):
    """Build a disposable managed runtime with recorded service calls and successful health probes."""
    root = tmp_path / 'install'
    old = root / 'releases/old'
    new = root / 'releases/new'
    old.mkdir(parents=True)
    new.mkdir()
    (root / 'data').mkdir()
    (root / 'data/config').write_text('previous data')
    (root / 'data/bridge-token').write_text('test placeholder, not a credential')
    deploy.switch(root, old)
    config = {'repository': deploy.REPOSITORY, 'version': 'v1.0.0', 'commit': 'old'}
    deploy.atomic_json(root / 'installation.json', config)
    calls = []
    monkeypatch.setattr(deploy, 'systemctl', lambda *args, **kw: calls.append(args))
    monkeypatch.setattr(deploy, 'healthy', lambda *args: None)
    return root, old, new, config, calls


def test_success_preserves_data_and_credentials_and_records_revision(installation):
    """Commit a prepared release while retaining persistent data and the previous code."""
    root, old, new, config, calls = installation
    deploy.activate(root, new, {**config, 'commit': 'new'})
    assert (root / 'current').resolve() == new
    assert (root / 'data/config').read_text() == 'previous data'
    assert (root / 'data/bridge-token').read_text() == 'test placeholder, not a credential'
    assert json.loads((root / 'installation.json').read_text())['commit'] == 'new'
    assert not (root / 'pending.json').exists()
    assert calls == [('stop', deploy.UNIT), ('start', deploy.UNIT)]
    assert old.is_dir()


@pytest.mark.parametrize('failure', [RuntimeError('bad service'), KeyboardInterrupt()])
def test_failed_activation_restores_data_release_and_allows_next_update(installation, monkeypatch, failure):
    """Roll back failed or cancelled activation without carrying new-format WAL files forward."""
    root, old, new, config, calls = installation
    def probe(*args):
        """Simulate a migration that changes data before the candidate health check fails."""
        if (root / 'current').resolve() == new:
            (root / 'data/config').write_text('new incompatible format')
            (root / 'data/foxoe.sqlite-wal').write_text('must not survive rollback')
            raise failure
    monkeypatch.setattr(deploy, 'healthy', probe)
    with pytest.raises(type(failure)):
        deploy.activate(root, new, {**config, 'commit': 'new'})
    assert (root / 'current').resolve() == old
    assert (root / 'data/config').read_text() == 'previous data'
    assert not (root / 'data/foxoe.sqlite-wal').exists()
    assert json.loads((root / 'installation.json').read_text()) == config
    assert not (root / 'pending.json').exists()
    assert list(root.glob('failed-data-*'))
    monkeypatch.setattr(deploy, 'healthy', lambda *_: None)
    deploy.activate(root, new, {**config, 'commit': 'new'})
    assert (root / 'current').resolve() == new


def test_backup_failure_keeps_old_release_and_restarts_it(installation, monkeypatch):
    """Restart the previous service when snapshot creation fails before activation."""
    root, old, new, config, calls = installation
    monkeypatch.setattr(deploy.shutil, 'copytree', lambda *a, **kw: (_ for _ in ()).throw(OSError('disk full')))
    with pytest.raises(OSError, match='disk full'):
        deploy.activate(root, new, config)
    assert (root / 'current').resolve() == old
    assert (root / 'data/config').read_text() == 'previous data'
    assert calls[-1] == ('start', deploy.UNIT)


def test_interrupted_rollback_retains_journal_for_retry(installation, monkeypatch):
    """Keep a failed recovery detectable and complete it successfully on a later attempt."""
    root, old, new, config, _ = installation
    monkeypatch.setattr(deploy, 'healthy', lambda *_: (_ for _ in ()).throw(OSError('still unavailable')))
    with pytest.raises(OSError):
        deploy.activate(root, new, {**config, 'commit': 'new'})
    assert (root / 'pending.json').exists()
    monkeypatch.setattr(deploy, 'healthy', lambda *_: None)
    deploy.recover(root)
    assert (root / 'current').resolve() == old
    assert (root / 'data/config').read_text() == 'previous data'
    assert not (root / 'pending.json').exists()


def test_failed_first_start_retains_generated_data_but_removes_current(tmp_path, monkeypatch):
    """Preserve diagnostic data from an unsuccessful fresh install without marking it active."""
    release = tmp_path / 'releases/new'
    release.mkdir(parents=True)
    monkeypatch.setattr(deploy, 'systemctl', lambda *a: None)
    def fail(*args):
        """Create partial startup data before reporting the candidate unhealthy."""
        (tmp_path / 'data').mkdir()
        (tmp_path / 'data/config').write_text('partially created')
        raise RuntimeError('startup failed')
    monkeypatch.setattr(deploy, 'healthy', fail)
    with pytest.raises(RuntimeError):
        deploy.activate(tmp_path, release, {})
    assert not (tmp_path / 'current').is_symlink()
    assert not (tmp_path / 'installation.json').exists()
    assert not (tmp_path / 'data').exists()
    assert list(tmp_path.glob('failed-data-*'))


def test_lock_rejects_concurrent_deployment_and_releases_after_exception(tmp_path):
    """Exclude another updater and release the lock when the owning operation raises."""
    with pytest.raises(RuntimeError):
        with deploy.locked(tmp_path):
            with pytest.raises(deploy.DeploymentError, match='Another'):
                with deploy.locked(tmp_path):
                    pytest.fail('Concurrent deployment entered')
            raise RuntimeError('cancelled')
    with deploy.locked(tmp_path):
        pass


@pytest.mark.parametrize('fail_on', ['fetch', 'ci', 'build'])
def test_build_failures_never_touch_running_release(installation, monkeypatch, fail_on):
    """Clean failed staging directories without switching code or managing the active service."""
    root, old, _, _, calls = installation
    def command(*args, **kwargs):
        """Create synthetic fetched files and fail the selected preparation command."""
        if fail_on in args:
            raise subprocess.CalledProcessError(1, 'test command')
        if args[:2] == ('git', 'init'):
            target = Path(args[-1])
            for filename in ('pyproject.toml', 'package-lock.json', 'foxoe/server.py', 'deploy/manage.py'):
                file = target / filename
                file.parent.mkdir(parents=True, exist_ok=True)
                file.touch()
        return 'abc'
    monkeypatch.setattr(deploy, 'run', command)
    monkeypatch.setattr(deploy, 'validate_release', lambda *_: None)
    before = set((root / 'releases').iterdir())
    with pytest.raises(subprocess.CalledProcessError):
        deploy.prepare_release(root, deploy.REPOSITORY, 'v1.0.0', {})
    assert set((root / 'releases').iterdir()) == before
    assert (root / 'current').resolve() == old
    assert not calls


def test_service_paths_follow_systemd_directive_syntax_and_reject_injection(tmp_path):
    """Preserve spaces in service paths while rejecting directive and expansion injection."""
    root = deploy.checked_path(str(tmp_path / 'with spaces'))
    unit = deploy.service_text(root)
    # These directives consume a single literal path, unlike ExecStart's
    # tokenized command line. Quotes become part of the path in systemd 252.
    assert f'WorkingDirectory={root}/current\n' in unit
    assert f'EnvironmentFile=-{root}/service.env\n' in unit
    assert f'--data-dir "{root}/data"' in unit
    for suffix in ('bad\nExecStart=evil', 'bad%h', 'bad${HOME}', 'bad"'):
        with pytest.raises(deploy.DeploymentError):
            deploy.checked_path(str(tmp_path / suffix))


def test_first_activation_does_not_stop_a_service_that_has_never_started(tmp_path, monkeypatch):
    """Avoid a stop command when activating a fresh installation with no previous release."""
    candidate = tmp_path / 'releases/new'
    candidate.mkdir(parents=True)
    calls = []
    def systemctl(*args, **kwargs):
        """Record service requests and fail an unexpected stop of the nonexistent service."""
        calls.append(args)
        if args == ('stop', deploy.UNIT):
            raise subprocess.CalledProcessError(5, 'systemctl')
    monkeypatch.setattr(deploy, 'systemctl', systemctl)
    monkeypatch.setattr(deploy, 'healthy', lambda *_: None)
    deploy.activate(tmp_path, candidate, {'version': 'v1.0.0'})
    assert (tmp_path / 'current').resolve() == candidate
    assert calls == [('start', deploy.UNIT)]


def test_existing_service_stop_failure_aborts_before_data_or_release_changes(installation, monkeypatch):
    """Require a successful service stop before snapshotting or switching an existing install."""
    root, old, new, config, _ = installation
    def fail(*args, **kwargs):
        """Simulate the service manager refusing to stop the running application."""
        raise subprocess.CalledProcessError(5, 'systemctl')
    monkeypatch.setattr(deploy, 'systemctl', fail)
    with pytest.raises(subprocess.CalledProcessError):
        deploy.activate(root, new, config)
    assert (root / 'current').resolve() == old
    assert (root / 'data/config').read_text() == 'previous data'
    assert not (root / 'pending.json').exists()


@pytest.mark.skipif(not shutil.which('systemd-analyze'), reason='Requires the real Linux systemd unit parser')
def test_generated_service_is_accepted_by_systemd(tmp_path):
    """Validate path quoting with the real Linux parser and prove the old template fails."""
    root = tmp_path / 'runtime with spaces'
    executable = root / 'current/.venv/bin/python'
    executable.parent.mkdir(parents=True)
    executable.symlink_to(sys.executable)
    (root / 'logs').mkdir()
    unit = tmp_path / 'foxoe.service'
    valid = deploy.service_text(root)
    unit.write_text(valid)
    result = subprocess.run(['systemd-analyze', 'verify', str(unit)], text=True, capture_output=True)
    assert result.returncode == 0, result.stderr
    # Prove the real parser distinguishes the original invalid template.
    unit.write_text(valid.replace(f'WorkingDirectory={root}/current', f'WorkingDirectory="{root}/current"'))
    invalid = subprocess.run(['systemd-analyze', 'verify', str(unit)], text=True, capture_output=True)
    assert invalid.returncode != 0


def test_health_rejects_another_process_on_the_same_port(tmp_path, monkeypatch):
    """Reject HTTP success when the response PID differs from the intended service."""
    class Response:
        """Model a successful HTTP response from an unrelated process."""
        status = 200
        def __enter__(self):
            """Return the synthetic response without opening a socket."""
            return self
        def __exit__(self, *_):
            """Satisfy response cleanup without owning network resources."""
            pass
        def read(self):
            """Encode a plausible health body with a deliberately incorrect process identity."""
            return json.dumps({'pid': 999, 'release': str(tmp_path / 'current')}).encode()
    class Client:
        """Return only the unrelated-process response for health probes."""
        def open(self, *a, **kw):
            """Provide the fake HTTP response while preventing external traffic."""
            return Response()
    ticks = iter([0, 0, 2])
    monkeypatch.setattr(deploy.time, 'monotonic', lambda: next(ticks))
    monkeypatch.setattr(deploy.time, 'sleep', lambda *_: None)
    monkeypatch.setattr(deploy, 'systemctl', lambda *a, **kw: '123')
    monkeypatch.setattr(deploy.urllib.request, 'build_opener', lambda *_: Client())
    with pytest.raises(deploy.DeploymentError, match='different process or release'):
        deploy.healthy(tmp_path, timeout=1)


def test_install_rejects_existing_unit_without_overwriting(tmp_path, monkeypatch):
    """Refuse to adopt or overwrite an unrelated service unit."""
    monkeypatch.setattr(deploy.Path, 'home', lambda: tmp_path)
    monkeypatch.setattr(deploy.platform, 'system', lambda: 'Linux')
    monkeypatch.setattr(deploy.os, 'geteuid', lambda: 1000)
    unit = tmp_path / '.config/systemd/user/foxoe.service'
    unit.parent.mkdir(parents=True)
    unit.write_text('unmanaged unit')
    with pytest.raises(deploy.DeploymentError, match='already installed'):
        deploy.main(['install', '--directory', str(tmp_path / 'foxoe')])
    assert unit.read_text() == 'unmanaged unit'


def release(tag, **kwargs):
    """Build synthetic GitHub release metadata with explicit override fields."""
    return {'tag_name': tag, 'draft': False, 'prerelease': '-' in tag,
            'published_at': '2026-01-01T00:00:00Z', **kwargs}


def mock_github(monkeypatch, pages):
    """Serve ordered JSON release pages and record requested URLs without network access."""
    requests = []
    def fetch(request, **kwargs):
        """Return the next fake page and retain the request URL for pagination assertions."""
        requests.append(request.full_url)
        return io.BytesIO(json.dumps(pages[len(requests) - 1]).encode())
    monkeypatch.setattr(deploy.urllib.request, 'urlopen', fetch)
    return requests


def test_channels_use_semantic_order_ignore_drafts_and_do_not_depend_on_release_dates(monkeypatch):
    """Select by SemVer and publication eligibility rather than API ordering or timestamps."""
    entries = [release('v1.10.0'), release('v1.9.0'), release('v2.0.0-beta.2'),
               release('v2.0.0-beta.10'), release('v99.0.0', draft=True),
               release('v88.0.0', published_at=None), release('not-semver'),
               release('v77.0.0', prerelease=False, draft=0),
               release('v3.0.0-beta.1', prerelease=False)]
    # A prerelease tag is never stable, even if GitHub's checkbox was missed.
    mock_github(monkeypatch, [entries, entries])
    assert deploy.published_release(deploy.REPOSITORY)['tag_name'] == 'v1.10.0'
    assert deploy.published_release(deploy.REPOSITORY, channel='beta')['tag_name'] == 'v3.0.0-beta.1'


def test_beta_promotes_to_final_and_paginates(monkeypatch):
    """Find a final release on a later page and prefer it over an earlier prerelease."""
    requests = mock_github(monkeypatch, [[release('v1.0.0-beta.10')] * 100, [release('v1.0.0')]])
    assert deploy.published_release(deploy.REPOSITORY, channel='beta')['tag_name'] == 'v1.0.0'
    assert requests[-1].endswith('page=2')


def test_preview_naming_continues_beta_updates_after_pre9(monkeypatch):
    """Preserve the chosen dotted preview ordering across legacy pre9 and final releases."""
    entries = [release('v0.1.0-pre9'), release('v0.1.0-preview.10'),
               release('v0.1.0-pre10'), release('v0.1.0-preview.11', draft=True)]
    mock_github(monkeypatch, [entries])
    assert deploy.published_release(deploy.REPOSITORY, channel='beta')['tag_name'] == 'v0.1.0-preview.10'
    assert deploy.newer_release('v0.1.0-pre9', 'v0.1.0-preview.10')
    assert deploy.newer_release('v0.1.0-preview.10', 'v0.1.0-preview.11')
    assert deploy.newer_release('v0.1.0-preview.11', 'v0.1.0')
    with pytest.raises(deploy.DeploymentError, match='downgrade'):
        deploy.newer_release('v0.1.0-pre9', 'v0.1.0-pre10')


@pytest.mark.parametrize('tag', ['1.0.0', 'v01.0.0', 'v1.0', 'v1.0.0-beta.01', 'v1.0.0-', 'v1.0.0;evil', None])
def test_invalid_semver_tags_rejected(tag):
    """Reject malformed tags, leading-zero identifiers and non-string values."""
    with pytest.raises(deploy.DeploymentError):
        deploy.semver(tag)


def test_semver_numeric_identifiers_metadata_and_final_order():
    """Check SemVer precedence and downgrade rejection independently of build metadata."""
    ordered = ['v1.0.0-alpha', 'v1.0.0-alpha.1', 'v1.0.0-alpha.beta', 'v1.0.0-beta',
               'v1.0.0-beta.2', 'v1.0.0-beta.11', 'v1.0.0-rc.1', 'v1.0.0', 'v1.0.1']
    assert sorted(reversed(ordered), key=deploy.semver) == ordered
    assert deploy.semver('v1.0.0+build.2') == deploy.semver('v1.0.0+build.99')
    assert not deploy.newer_release('v1.0.0', 'v1.0.0')
    with pytest.raises(deploy.DeploymentError, match='downgrade'):
        deploy.newer_release('v1.0.0', 'v1.0.0-rc.1')


def test_requested_prerelease_requires_beta_and_exact_published_tag(monkeypatch):
    """Enforce channel eligibility and reject a different tag returned by the release API."""
    mock_github(monkeypatch, [release('v1.1.0-beta.1'), release('v1.1.0-beta.1'), release('v9.0.0')])
    with pytest.raises(deploy.DeploymentError, match='stable channel'):
        deploy.published_release(deploy.REPOSITORY, 'v1.1.0-beta.1')
    assert deploy.published_release(deploy.REPOSITORY, 'v1.1.0-beta.1', 'beta')['tag_name'] == 'v1.1.0-beta.1'
    with pytest.raises(deploy.DeploymentError, match='different version'):
        deploy.published_release(deploy.REPOSITORY, 'v1.0.0')


@pytest.mark.parametrize('status', [403, 404, 429, 500])
def test_github_errors_fail_before_deployment(monkeypatch, status):
    """Translate release-lookup HTTP failures without beginning installation changes."""
    def fail(*a, **kw):
        """Raise the parameterized GitHub HTTP error from the fake lookup."""
        raise urllib.error.HTTPError('https://api.github.com', status, 'failure', Message(), None)
    monkeypatch.setattr(deploy.urllib.request, 'urlopen', fail)
    with pytest.raises(deploy.DeploymentError):
        deploy.published_release(deploy.REPOSITORY)


@pytest.mark.parametrize('url', ['http://github.com/tarobits/foxoe', 'https://token@github.com/tarobits/foxoe',
                               'https://github.com.attacker.test/tarobits/foxoe', 'file:///tmp/repo'])
def test_repository_url_rejects_credentials_and_other_hosts(url):
    """Restrict release lookup to credential-free HTTPS GitHub repository URLs."""
    with pytest.raises(deploy.DeploymentError):
        deploy.published_release(url)


@pytest.mark.parametrize('tag,python_version', [('v1.0.0', '1.0.0'), ('v1.1.0-beta.1', '1.1.0b1')])
def test_release_versions_and_changelog_are_checked_before_build(tmp_path, tag, python_version):
    """Require matching package versions and a dated changelog entry before preparation."""
    (tmp_path / 'pyproject.toml').write_text(f'[project]\nversion = "{python_version}"\n')
    (tmp_path / 'package.json').write_text(json.dumps({'version': tag[1:]}))
    (tmp_path / 'CHANGELOG.md').write_text(f'## [{tag[1:]}] - 2026-01-01\n\n### Added\n\n- A feature.\n')
    deploy.validate_release(tmp_path, tag)
    (tmp_path / 'CHANGELOG.md').write_text('## [Unreleased]\n')
    with pytest.raises(deploy.DeploymentError, match='changelog|CHANGELOG'):
        deploy.validate_release(tmp_path, tag)
    (tmp_path / 'package.json').write_text(json.dumps({'version': '0.0.0'}))
    with pytest.raises(deploy.DeploymentError, match='versions'):
        deploy.validate_release(tmp_path, tag)


def test_channel_persists_when_already_current_or_returning_to_older_stable(installation, monkeypatch):
    """Remember channel and retention preferences without automatically downgrading code."""
    root, _, _, config, _ = installation
    unit = root / '.config/systemd/user/foxoe.service'
    unit.parent.mkdir(parents=True)
    unit.write_text('managed unit')
    monkeypatch.setattr(deploy.Path, 'home', lambda: root)
    monkeypatch.setattr(deploy.platform, 'system', lambda: 'Linux')
    monkeypatch.setattr(deploy.os, 'geteuid', lambda: 1000)
    seen = []
    def select(repository, version, channel):
        """Record the requested channel while returning a deterministic eligible release."""
        seen.append(channel)
        return release('v1.0.0')
    monkeypatch.setattr(deploy, 'published_release', select)
    deploy.main(['update', '--directory', str(root), '--channel', 'beta', '--keep-generations', '3'])
    assert json.loads((root / 'installation.json').read_text())['channel'] == 'beta'
    assert json.loads((root / 'installation.json').read_text())['keep_generations'] == 3
    deploy.main(['update', '--directory', str(root)])
    assert seen[-1] == 'beta'
    deploy.atomic_json(root / 'installation.json', {**config, 'version': 'v1.1.0-beta.1', 'channel': 'beta'})
    deploy.main(['update', '--directory', str(root), '--channel', 'stable', '--keep-generations', '2'])
    saved = json.loads((root / 'installation.json').read_text())
    assert saved['keep_generations'] == 2
    assert saved['channel'] == 'stable'
    assert saved['version'] == 'v1.1.0-beta.1'
    deploy.main(['update', '--directory', str(root)])
    assert json.loads((root / 'installation.json').read_text()) == saved
    monkeypatch.setattr(deploy, 'published_release', lambda *a: (_ for _ in ()).throw(deploy.NoRelease()))
    deploy.main(['update', '--directory', str(root), '--channel', 'stable'])
    assert json.loads((root / 'installation.json').read_text()) == saved


def test_node_checksum_failure_does_not_install_or_extract(tmp_path, monkeypatch):
    """Reject a corrupt managed Node archive before installation or extraction."""
    monkeypatch.setattr(deploy, 'run', lambda *a, **kw: (_ for _ in ()).throw(FileNotFoundError()))
    monkeypatch.setattr(deploy.platform, 'machine', lambda: 'armv7l')
    name = f'node-v{deploy.NODE_VERSION}-linux-armv7l.tar.xz'
    def fetch(url, **kw):
        """Supply a checksum list that deliberately disagrees with the archive payload."""
        return io.BytesIO((('0' * 64 + '  ' + name + '\n').encode()) if url.endswith('.txt') else b'corrupt archive')
    monkeypatch.setattr(deploy.urllib.request, 'urlopen', fetch)
    with pytest.raises(deploy.DeploymentError, match='checksum'):
        deploy.build_environment(tmp_path)
    assert not (tmp_path / 'tools' / f'node-{deploy.NODE_VERSION}').exists()


def test_fresh_install_failure_cleans_unit_and_can_be_retried(tmp_path, monkeypatch):
    """Remove an installer-owned failed unit, preserve logs and allow installation retry."""
    root = tmp_path / 'runtime'
    monkeypatch.setattr(deploy.Path, 'home', lambda: tmp_path)
    monkeypatch.setattr(deploy.platform, 'system', lambda: 'Linux')
    monkeypatch.setattr(deploy.os, 'geteuid', lambda: 1000)
    monkeypatch.setattr(deploy, 'published_release', lambda *a: release('v1.0.0'))
    monkeypatch.setattr(deploy, 'prerequisites', lambda *_: None)
    monkeypatch.setattr(deploy, 'build_environment', lambda *_: {})
    monkeypatch.setattr(deploy, 'check_install_port', lambda: None)
    calls = []
    monkeypatch.setattr(deploy, 'systemctl', lambda *a, **kw: calls.append(a))
    def prepare(*args):
        """Return an isolated candidate without downloading or installing dependencies."""
        candidate = root / 'releases/candidate'
        candidate.mkdir(parents=True, exist_ok=True)
        return candidate, {'repository': deploy.REPOSITORY, 'version': 'v1.0.0', 'commit': 'test'}
    monkeypatch.setattr(deploy, 'prepare_release', prepare)
    monkeypatch.setattr(deploy, 'healthy', lambda *_: (_ for _ in ()).throw(deploy.DeploymentError('failed health')))
    command = ['install', '--directory', str(root), '--channel', 'beta']
    with pytest.raises(deploy.DeploymentError, match='health'):
        deploy.main(command)
    unit = tmp_path / '.config/systemd/user/foxoe.service'
    assert not unit.exists()
    assert not (root / 'pending.json').exists()
    assert not (root / 'installation.json').exists()
    assert (root / 'logs/service.log').is_file()
    assert (root / 'logs/service.log').stat().st_mode & 0o777 == 0o600
    monkeypatch.setattr(deploy, 'healthy', lambda *_: None)
    deploy.main(command)
    assert unit.exists()
    assert json.loads((root / 'installation.json').read_text())['channel'] == 'beta'
    assert ('enable', deploy.UNIT) in calls


def test_installer_does_not_adopt_unmanaged_data(tmp_path, monkeypatch):
    """Preserve an existing unowned data directory and refuse installation."""
    monkeypatch.setattr(deploy.platform, 'system', lambda: 'Linux')
    monkeypatch.setattr(deploy.os, 'geteuid', lambda: 1000)
    (tmp_path / 'data').mkdir()
    marker = tmp_path / 'data/important'
    marker.write_text('existing application data')
    with pytest.raises(deploy.DeploymentError, match='Unmanaged'):
        deploy.main(['install', '--directory', str(tmp_path)])
    assert marker.read_text() == 'existing application data'


def test_user_prerequisites_never_request_elevation(monkeypatch):
    """Limit user-mode prerequisite discovery to the existing user service manager."""
    monkeypatch.setattr(deploy.shutil, 'which', lambda name: '/usr/bin/' + name)
    calls = []
    monkeypatch.setattr(deploy, 'run', lambda *args, **kwargs: calls.append(args))
    deploy.prerequisites()
    assert calls == [('systemctl', '--user', 'show-environment')]


def test_missing_user_prerequisite_stops_without_privileged_fallback(monkeypatch):
    """Report missing tools without installing packages or escalating privileges."""
    monkeypatch.setattr(deploy.shutil, 'which', lambda name: None)
    monkeypatch.setattr(deploy, 'run', lambda *a, **kw: pytest.fail('Unexpected command execution'))
    with pytest.raises(deploy.DeploymentError, match='administrator'):
        deploy.prerequisites()


def test_unavailable_user_bus_has_actionable_error_and_allows_retry(monkeypatch):
    """Fail cleanly on a missing user bus and succeed once the bus is available."""
    monkeypatch.setattr(deploy.shutil, 'which', lambda name: '/usr/bin/' + name)
    monkeypatch.setattr(deploy, 'systemctl', lambda *a, **kw: (_ for _ in ()).throw(subprocess.CalledProcessError(1, 'systemctl')))
    with pytest.raises(deploy.DeploymentError, match='Log in directly'):
        deploy.prerequisites()
    monkeypatch.setattr(deploy, 'systemctl', lambda *a, **kw: '')
    deploy.prerequisites()


@pytest.mark.parametrize('error_code', [None, errno.EADDRINUSE, errno.EACCES])
def test_port_probe_closes_socket_and_does_not_mask_other_errors(monkeypatch, error_code):
    """Close the port probe on every outcome and distinguish occupancy from other OS errors."""
    class Socket:
        """Track socket cleanup while simulating bind outcomes without reserving a real port."""
        closed = False
        def __enter__(self):
            """Return the fake probe for the production context-manager path."""
            return self
        def __exit__(self, *_):
            """Record cleanup even when binding raises."""
            self.closed = True
        def setsockopt(self, *args):
            """Accept the production socket option without modifying the operating system."""
            pass
        def bind(self, address):
            """Check the loopback target and inject the selected bind error."""
            assert address == ('127.0.0.1', 8765)
            if error_code:
                raise OSError(error_code, 'test error')
    probe = Socket()
    monkeypatch.setattr(deploy.socket, 'socket', lambda *args: probe)
    if error_code == errno.EADDRINUSE:
        with pytest.raises(deploy.DeploymentError, match='already in use'):
            deploy.check_install_port()
    elif error_code:
        with pytest.raises(OSError):
            deploy.check_install_port()
    else:
        deploy.check_install_port()
    assert probe.closed


def test_busy_port_blocks_fresh_install_before_release_lookup_or_service_changes(tmp_path, monkeypatch):
    """Refuse an occupied installation port before fetching releases or touching services."""
    monkeypatch.setattr(deploy.Path, 'home', lambda: tmp_path)
    monkeypatch.setattr(deploy.platform, 'system', lambda: 'Linux')
    monkeypatch.setattr(deploy.os, 'geteuid', lambda: 1000)
    monkeypatch.setattr(deploy, 'check_install_port', lambda: (_ for _ in ()).throw(deploy.DeploymentError('already in use')))
    monkeypatch.setattr(deploy, 'published_release', lambda *a: pytest.fail('Unexpected network lookup'))
    monkeypatch.setattr(deploy, 'systemctl', lambda *a, **kw: pytest.fail('Must not stop another application'))
    with pytest.raises(deploy.DeploymentError, match='already in use'):
        deploy.main(['install', '--directory', str(tmp_path / 'runtime')])
    assert not (tmp_path / 'runtime/current').exists()
    assert not (tmp_path / '.config/systemd/user/foxoe.service').exists()


def test_health_invalid_response_reports_diagnostics_without_echoing_content(tmp_path, monkeypatch):
    """Report invalid health shape with local diagnostics while hiding unrelated response data."""
    class Client:
        """Serve private unrelated data instead of a valid health object."""
        def open(self, *args, **kwargs):
            """Return the malformed health body from an in-memory stream."""
            return io.BytesIO(b'["private unrelated response"]')
    ticks = iter([0, 0, 2])
    monkeypatch.setattr(deploy.time, 'monotonic', lambda: next(ticks))
    monkeypatch.setattr(deploy.time, 'sleep', lambda *_: None)
    monkeypatch.setattr(deploy, 'systemctl', lambda *args, **kwargs: '123')
    monkeypatch.setattr(deploy.urllib.request, 'build_opener', lambda *_: Client())
    with pytest.raises(deploy.DeploymentError, match='invalid response') as raised:
        deploy.healthy(tmp_path, timeout=1)
    assert 'private unrelated response' not in str(raised.value)
    assert 'within 1 seconds' in str(raised.value)
    assert 'logs/service.log' in str(raised.value)


def test_extension_activation_and_failed_update_restore_stable_directory(installation, monkeypatch):
    """Keep Chromium's stable extension directory consistent across rollback and commit."""
    from foxoe.extension_update import ready_build
    root, old, new, config, _ = installation
    for release, build in ((old, 'a' * 64), (new, 'b' * 64)):
        (release / 'extension').mkdir()
        (release / 'extension/build.json').write_text(json.dumps({'build': build}))
        (release / 'extension/background.js').write_text(build)
    deploy.replace_extension(root, old / 'extension')
    deploy.extension_ready(root)
    def fail(_):
        """Reject candidate health and confirm pending builds are never advertised."""
        assert ready_build(new) is None, 'Never advertise an activation before it commits'
        if (root / 'current').resolve() == new:
            raise OSError('unhealthy')
    monkeypatch.setattr(deploy, 'healthy', fail)
    with pytest.raises(OSError):
        deploy.activate(root, new, config)
    assert (root / 'extension/background.js').read_text() == 'a' * 64
    assert ready_build(old) == 'a' * 64
    monkeypatch.setattr(deploy, 'healthy', lambda *_: None)
    deploy.activate(root, new, config)
    assert not (root / 'extension').is_symlink()
    assert (root / 'extension/background.js').read_text() == 'b' * 64
    assert ready_build(new) == 'b' * 64


def test_extension_copy_failure_and_unmanaged_directory_are_preserved(tmp_path, monkeypatch):
    """Retain existing extension contents after staging failure or an ownership rejection."""
    source = tmp_path / 'source'
    source.mkdir()
    (source / 'background.js').write_text('new')
    target = tmp_path / 'extension'
    target.mkdir()
    (target / 'custom').write_text('keep')
    with pytest.raises(deploy.DeploymentError):
        deploy.replace_extension(tmp_path, source)
    assert (target / 'custom').read_text() == 'keep'
    (target / '.foxoe-managed').touch()
    monkeypatch.setattr(deploy.shutil, 'copytree', lambda *a, **kw: (_ for _ in ()).throw(OSError('disk full')))
    with pytest.raises(OSError):
        deploy.replace_extension(tmp_path, source)
    assert (target / 'custom').read_text() == 'keep'
    assert not list(tmp_path.glob('extension-stage-*'))


def test_sync_extension_migration_needs_supported_release_and_never_fetches(installation, tmp_path, monkeypatch):
    """Prepare supported extension files without changing releases or interrupting the service."""
    root, old, _, config, calls = installation
    monkeypatch.setattr(deploy.Path, 'home', lambda: tmp_path)
    monkeypatch.setattr(deploy.platform, 'system', lambda: 'Linux')
    monkeypatch.setattr(deploy.os, 'geteuid', lambda: 1000)
    monkeypatch.setattr(deploy, 'published_release', lambda *a: pytest.fail('Migration must not fetch a release'))
    unit = tmp_path / '.config/systemd/user/foxoe.service'
    unit.parent.mkdir(parents=True)
    unit.write_text(deploy.service_text(root))
    args = ['update', '--directory', str(root), '--sync-extension']
    with pytest.raises(deploy.DeploymentError, match='does not support'):
        deploy.main(args)
    assert not (root / 'extension').exists()
    (old / 'extension').mkdir()
    (old / 'extension/build.json').write_text(json.dumps({'build': 'a' * 64}))
    deploy.main(args)
    assert (root / 'extension/.foxoe-managed').is_file()
    assert json.loads((root / 'extension-ready.json').read_text()) == {'build': 'a' * 64}
    assert json.loads((root / 'installation.json').read_text()) == config
    assert (root / 'current').resolve() == old
    assert not calls, 'Preparing extension files must not interrupt the running service'
