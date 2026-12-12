"""User-owned Git releases; privileged prerequisites are prepared separately.

Builds never modify the active release. A durable activation journal allows the
next invocation to recover an interrupted switch, including the old data format.
"""
import argparse
from contextlib import contextmanager
import fcntl
import hashlib
import json
import os
from pathlib import Path
import platform
import re
import shutil
import signal
import socket
import errno
import subprocess
import sys
import tarfile
import tempfile
import time
import tomllib
from typing import Literal, overload
import urllib.error
import urllib.request
import uuid

if __package__:
    from . import assets, retention
    from .i18n import tr, configure
else:
    sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
    from deploy import assets, retention
    from deploy.i18n import tr, configure


REPOSITORY = 'https://github.com/tarobits/foxoe.git'
NODE_VERSION = '22.23.4'
UNIT = 'foxoe.service'


class DeploymentError(Exception):
    """A deployment precondition or lifecycle failure suitable for a translated CLI error."""
    pass


class NoRelease(DeploymentError):
    """No published release is eligible for the selected channel."""
    pass


def semver(tag):
    """Parse a v-prefixed release tag into a sortable SemVer precedence tuple.

    Build metadata does not affect precedence. Numeric prerelease identifiers
    compare numerically and may not contain leading zeroes.
    """
    match = re.fullmatch(r'v(0|[1-9][0-9]*)\.(0|[1-9][0-9]*)\.(0|[1-9][0-9]*)'
                        r'(?:-([0-9A-Za-z-]+(?:\.[0-9A-Za-z-]+)*))?'
                        r'(?:\+([0-9A-Za-z-]+(?:\.[0-9A-Za-z-]+)*))?', tag) if isinstance(tag, str) else None
    if not match:
        raise DeploymentError(tr('releaseTagsMustUseSemanticVersionsSuchAsV1'))
    identifiers = match[4].split('.') if match[4] else []
    if any(part.isdigit() and len(part) > 1 and part.startswith('0') for part in identifiers):
        raise DeploymentError(tr('numericPrereleaseIdentifiersCannotContainLeadingZeroes'))
    # Numeric prerelease identifiers sort before text; a final release sorts
    # above every prerelease of that version. Build metadata has no precedence.
    return (*map(int, match.group(1, 2, 3)), 0 if identifiers else 1,
            tuple((0, int(part)) if part.isdigit() else (1, part) for part in identifiers))


def published_release(repository, version=None, channel='stable'):
    """Select the highest eligible published GitHub release, or an exact requested tag.

    Drafts, malformed versions and stable-channel prereleases are excluded.
    Pagination is bounded; there is no fallback to a development branch.
    """
    match = re.fullmatch(r'https://github\.com/([A-Za-z0-9_-]+)/([A-Za-z0-9_.-]+?)(?:\.git)?', repository)
    if not match:
        raise DeploymentError(tr('useAnHTTPSGithubComRepositoryURLWithoutCredentials'))
    if version:
        semver(version)
    if channel not in ('stable', 'beta'):
        raise DeploymentError(tr('unknownReleaseChannel'))
    candidates = []
    for page in range(1, 101):
        endpoint = '/tags/' + version if version else f'?per_page=100&page={page}'
        request = urllib.request.Request(f'https://api.github.com/repos/{match[1]}/{match[2]}/releases{endpoint}',
            headers={'Accept': 'application/vnd.github+json', 'User-Agent': 'FoxOE-installer',
                     'X-GitHub-Api-Version': '2022-11-28'})
        try:
            with urllib.request.urlopen(request, timeout=30) as response:
                result = json.load(response)
        except urllib.error.HTTPError as error:
            if error.code == 404:
                raise DeploymentError(tr('noPublishedGitHubReleaseFoundPublishAReleaseBefore')) from None
            raise DeploymentError(tr('gitHubReleaseLookupFailedHTTPInstallationWasNotChanged', p0=error.code)) from None
        releases = [result] if version else result
        if not isinstance(releases, list):
            raise DeploymentError(tr('invalidGitHubReleaseResponse'))
        for release in releases:
            if not isinstance(release, dict):
                raise DeploymentError(tr('invalidGitHubReleaseResponse'))
            if version and release.get('tag_name') != version:
                raise DeploymentError(tr('gitHubReturnedADifferentVersionThanRequested'))
            try:
                order = semver(release.get('tag_name'))
            except DeploymentError:
                if version:
                    raise
                continue
            if release.get('draft') is not False or not release.get('published_at'):
                continue
            if not isinstance(release.get('prerelease'), bool):
                continue
            if channel == 'stable' and (release['prerelease'] or order[3] == 0):
                continue
            candidates.append(release)
        if version or len(releases) < 100:
            break
    else:
        raise DeploymentError(tr('tooManyReleasePagesSelectAVersionExplicitlyWith'))
    if not candidates:
        raise NoRelease(tr('noPublishedReleaseIsAvailableForTheChannel', p0=channel))
    return max(candidates, key=lambda item: semver(item['tag_name']))


def newer_release(current, candidate):
    """Compare release precedence, raising DeploymentError for an explicit downgrade."""
    installed, available = semver(current), semver(candidate)
    if available < installed:
        raise DeploymentError(tr('refusingDowngradeFromTo', p0=current, p1=candidate))
    return available > installed


def validate_release(release, tag):
    """Require the checkout's package versions and dated changelog to match its tag."""
    version = tag[1:]
    python = tomllib.loads((release / 'pyproject.toml').read_text())
    javascript = json.loads((release / 'package.json').read_text())
    # npm uses SemVer; Python uses PEP 440. A prerelease may use its base Python
    # version, or conventional a/b/rc notation, while npm/tag identify it exactly.
    order = semver(tag)
    base = '.'.join(map(str, order[:3]))
    python_versions = {version.split('+')[0], base}
    conventional = re.fullmatch(r'\d+\.\d+\.\d+-(alpha|beta|rc)\.(\d+)(?:\+.*)?', version)
    if conventional:
        python_versions.add(base + {'alpha': 'a', 'beta': 'b', 'rc': 'rc'}[conventional[1]] + conventional[2])
    if python.get('project', {}).get('version') not in python_versions or javascript.get('version') != version:
        raise DeploymentError(tr('releaseTagAndPythonJavaScriptPackageVersionsDoNot'))
    changelog = (release / 'CHANGELOG.md').read_text()
    if not re.search(r'^## \[' + re.escape(version) + r'\] - \d{4}-\d{2}-\d{2}\s*$', changelog, re.MULTILINE):
        raise DeploymentError(tr('releaseIsMissingItsDatedCHANGELOGMdEntry'))


@overload
def run(*args, cwd=None, env=None, capture: Literal[True]) -> str:
    """Run a checked subprocess; capture=True returns stripped text, otherwise None."""
    ...

@overload
def run(*args, cwd=None, env=None, capture: Literal[False] = False) -> None:
    """Run a checked subprocess; capture=True returns stripped text, otherwise None."""
    ...

@overload
def run(*args, cwd=None, env=None, capture: bool) -> str | None:
    """Run a checked subprocess; capture=True returns stripped text, otherwise None."""
    ...

def run(*args, cwd=None, env=None, capture: bool = False) -> str | None:
    """Run a checked subprocess; capture=True returns stripped text, otherwise None."""
    result = subprocess.run([str(arg) for arg in args], cwd=cwd, env=env,
                            check=True, text=True, stdout=subprocess.PIPE if capture else None)
    return result.stdout.strip() if capture else None


def atomic_json(path, value):
    """Flush a JSON replacement to disk before atomically renaming it into place."""
    temporary = path.with_name(path.name + '.tmp')
    with open(temporary, 'w', encoding='utf-8') as output:
        json.dump(value, output)
        output.flush()
        os.fsync(output.fileno())
    os.replace(temporary, path)


@contextmanager
def locked(root):
    """Hold the installation's nonblocking process lock and always release it on exit."""
    root.mkdir(parents=True, exist_ok=True, mode=0o700)
    with open(root / 'deploy.lock', 'a') as lock:
        try:
            fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            raise DeploymentError(tr('anotherFoxOEInstallOrUpdateIsRunning')) from None
        try:
            yield
        finally:
            fcntl.flock(lock, fcntl.LOCK_UN)


@overload
def systemctl(*args, capture: Literal[True]) -> str:
    """Run a command against the invoking user's service manager, optionally capturing text."""
    ...

@overload
def systemctl(*args, capture: Literal[False] = False) -> None:
    """Run a command against the invoking user's service manager, optionally capturing text."""
    ...

@overload
def systemctl(*args, capture: bool) -> str | None:
    """Run a command against the invoking user's service manager, optionally capturing text."""
    ...

def systemctl(*args, capture: bool = False) -> str | None:
    """Run a command against the invoking user's service manager, optionally capturing text."""
    return run('systemctl', '--user', *args, capture=capture)


def checked_path(value):
    """Resolve a CLI path spelling that can safely appear in the generated service unit."""
    path = Path(value).expanduser().absolute()
    # Keep generated systemd commands unambiguous, including specifier expansion.
    if not re.fullmatch(r'[A-Za-z0-9/_. -]+', str(path)):
        raise DeploymentError(tr('installationPathsMayContainLettersDigitsSpacesAndOnly'))
    return path


def service_text(root):
    """Render the per-user service with separate persistent data and append-only logs."""
    return f'''# Managed by FoxOE installer. Keep custom settings in foxoe.service.d/.
[Unit]
Description=Fox Operating Environment
After=network-online.target
Wants=network-online.target

[Service]
Type=simple
WorkingDirectory={root}/current
ExecStart="{root}/current/.venv/bin/python" -m foxoe --data-dir "{root}/data"
EnvironmentFile=-{root}/service.env
StandardOutput=append:{root}/logs/service.log
StandardError=inherit
Restart=on-failure
RestartSec=3
TimeoutStopSec=30
UMask=0077
NoNewPrivileges=true

[Install]
WantedBy=default.target
'''


def prerequisites():
    """Require Git and an available user service manager without installing dependencies."""
    for command in ('git', 'systemctl'):
        if not shutil.which(command):
            raise DeploymentError(tr('missingPrerequisiteAskAnAdministratorToRunSetupSystem', p0=command))
    try:
        systemctl('show-environment', capture=True)
    except subprocess.CalledProcessError:
        raise DeploymentError(tr('theUserServiceManagerIsUnavailableLogInDirectly')) from None


def check_install_port():
    """Fail before downloading/building; never stop an unidentified listener."""
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as probe:
        probe.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
        try:
            probe.bind(('127.0.0.1', 8765))
        except OSError as error:
            if error.errno == errno.EADDRINUSE:
                raise DeploymentError(tr('port1270018765IsAlreadyIn')) from None
            raise


def build_environment(root):
    """Use a supported Node, or install a checksum-verified official user copy."""
    env = os.environ.copy()
    node_dir = root / 'tools' / f'node-{NODE_VERSION}'
    env['PATH'] = str(node_dir / 'bin') + os.pathsep + env.get('PATH', '')
    try:
        version = run('node', '--version', env=env, capture=True).lstrip('v').split('.')
        if tuple(map(int, version)) >= (22, 18, 0):
            run('npm', '--version', env=env, capture=True)
            return env
    except (OSError, ValueError, subprocess.CalledProcessError):
        pass
    architecture = {'aarch64': 'arm64', 'arm64': 'arm64', 'armv7l': 'armv7l',
                    'x86_64': 'x64'}.get(platform.machine())
    if not architecture:
        raise DeploymentError(tr('installNodeJs2218AndNpmForThis'))
    name = f'node-v{NODE_VERSION}-linux-{architecture}.tar.xz'
    base = f'https://nodejs.org/dist/v{NODE_VERSION}/'
    node_dir.parent.mkdir(parents=True, exist_ok=True)
    with tempfile.TemporaryDirectory(dir=node_dir.parent) as work:
        work = Path(work)
        with urllib.request.urlopen(base + 'SHASUMS256.txt', timeout=60) as response:
            checksums = dict(line.split()[::-1] for line in response.read().decode().splitlines())
        archive = work / name
        with urllib.request.urlopen(base + name, timeout=60) as response, open(archive, 'wb') as output:
            shutil.copyfileobj(response, output)
        with open(archive, 'rb') as source:
            digest = hashlib.file_digest(source, 'sha256').hexdigest()
        if checksums.get(name) != digest:
            raise DeploymentError(tr('nodeDownloadChecksumMismatchNothingInstalled'))
        with tarfile.open(archive) as bundle:
            # Python 3.11 security backports provide data_filter. Never fall back
            # to unrestricted extraction on older/unpatched runtimes.
            if not hasattr(tarfile, 'data_filter'):
                raise DeploymentError(tr('updatePython311SecurityPackagesBeforeInstallingNode'))
            bundle.extractall(work, filter='data')
        extracted = work / name.removesuffix('.tar.xz')
        if node_dir.exists():
            raise DeploymentError(tr('brokenManagedNodeInstallationRepairItBeforeRetrying', p0=node_dir))
        extracted.rename(node_dir)
    return env


def prepare_release(root, repository, tag, env, selected=None):
    """Stage an exact tag, isolated Python environment and verified runtime assets.

    A supplied build environment explicitly selects local frontend compilation.
    Otherwise published assets must match the fetched revision and source; failures
    remove only the newly created release directory before activation begins.
    """
    releases = root / 'releases'
    releases.mkdir(exist_ok=True)
    release = releases / uuid.uuid4().hex
    try:
        # No checkout is reset or pulled in place. The selected remote is trusted
        # application code; dependency/build scripts run as the invoking user.
        semver(tag)
        run('git', 'init', '--quiet', release)
        run('git', 'remote', 'add', 'origin', repository, cwd=release)
        # Fetch the explicit tag ref; a branch named v1.0.0 cannot shadow it.
        run('git', 'fetch', '--depth', '1', 'origin', 'refs/tags/' + tag, cwd=release)
        run('git', 'checkout', '--detach', 'FETCH_HEAD', cwd=release)
        commit = run('git', 'rev-parse', 'HEAD', cwd=release, capture=True)
        for name in ('pyproject.toml', 'package-lock.json', 'foxoe/server.py', 'deploy/manage.py'):
            if not (release / name).is_file():
                raise DeploymentError(tr('repositoryIsEmptyOrMissingRequiredFile', p0=name))
        validate_release(release, tag)
        run(sys.executable, '-m', 'venv', release / '.venv')
        constraints = ['-c', 'requirements.lock'] if (release / 'requirements.lock').is_file() else []
        run(release / '.venv/bin/python', '-m', 'pip', 'install', *constraints, '-e', '.[device]', cwd=release)
        if env is not None:
            run('npm', 'ci', '--include=dev', '--no-audit', '--no-fund', cwd=release, env=env)
            run('npm', 'run', 'build', cwd=release, env=env)
        else:
            try:
                with tempfile.TemporaryDirectory(dir=root) as temporary:
                    temporary = Path(temporary)
                    archive = temporary / assets.ASSET
                    assets.download(selected, archive)
                    staged = temporary / 'assets'
                    assets.unpack(archive, staged, commit, tag[1:])
                    assets.validate_source(staged, release)
                    for directory in ('dist', 'extension', 'foxoe/assets/icons'):
                        target = release / directory
                        if target.is_symlink():
                            raise assets.AssetError('invalid')
                        if target.exists():
                            shutil.rmtree(target)
                        shutil.copytree(staged / directory, target)
            except assets.AssetError as error:
                raise DeploymentError(tr('releaseAssetsAreMissingOrInvalidRetryAfterThe')) from error
        if not (release / 'dist/index.html').is_file():
            raise DeploymentError(tr('buildDidNotProduceTheDashboard'))
        return release, {'repository': repository, 'version': tag, 'commit': commit}
    except BaseException:
        if release.exists():
            shutil.rmtree(release)
        raise


def switch(root, target):
    """Atomically replace the current-release symlink with a prepared target."""
    temporary = root / 'current.next'
    temporary.unlink(missing_ok=True)
    temporary.symlink_to(target)
    os.replace(temporary, root / 'current')


def replace_extension(root, source):
    """Keep Chromium's canonical directory stable across releases and rollback."""
    target = root / 'extension'
    if target.exists() and (target.is_symlink() or not (target / '.foxoe-managed').is_file()):
        raise DeploymentError(tr('theExtensionDirectoryIsNotManagedByFoxOENo'))
    staged = Path(tempfile.mkdtemp(prefix='extension-stage-', dir=root))
    retired = root / ('extension-retired-' + uuid.uuid4().hex)
    try:
        if source is not None:
            shutil.copytree(source, staged, dirs_exist_ok=True)
            (staged / '.foxoe-managed').touch()
        if target.exists():
            target.rename(retired)
        if source is not None:
            staged.rename(target)
    except BaseException:
        if retired.exists() and not target.exists():
            retired.rename(target)
        raise
    finally:
        if staged.exists():
            shutil.rmtree(staged)
    if retired.exists():
        shutil.rmtree(retired)


def extension_ready(root):
    """Record the fingerprint installed in Chromium's stable extension directory."""
    build_path = root / 'extension/build.json'
    build = json.loads(build_path.read_text()).get('build') if build_path.is_file() else None
    atomic_json(root / 'extension-ready.json', {'build': build})


def healthy(root, timeout=30):
    """Require both systemd's live process and this release's health identity."""
    deadline = time.monotonic() + timeout
    opener = urllib.request.build_opener(urllib.request.ProxyHandler({}))
    expected = str((root / 'current').resolve())
    last_problem = tr('healthNoProcess')
    while time.monotonic() < deadline:
        try:
            pid = systemctl('show', UNIT, '--property=MainPID', '--value', capture=True)
            last_problem = tr('healthNoProcess')
            if int(pid) > 0:
                with opener.open('http://127.0.0.1:8765/api/health', timeout=2) as response:
                    status = json.load(response)
                if not isinstance(status, dict):
                    last_problem = tr('healthInvalid')
                elif status.get('pid') == int(pid) and status.get('release') == expected:
                    with opener.open('http://127.0.0.1:8765/', timeout=2) as response:
                        if response.status == 200:
                            return
                else:
                    last_problem = tr('healthOther')
        except urllib.error.HTTPError as error:
            last_problem = tr('healthHTTP', status=error.code)
        except (OSError, ValueError, subprocess.CalledProcessError) as error:
            # Response bodies/exception text may contain unrelated applications'
            # data. Report only the failure category and the private log path.
            last_problem = tr('healthFailed', kind=type(error).__name__)
        time.sleep(.5)
    raise DeploymentError(tr('foxOEDidNotBecomeHealthyWithinSecondsServiceOutput', p0=format(timeout, 'g'), p1=last_problem, p2=root))


def recover(root):
    """Restore a journaled activation's previous data, extension and release.

    Stop the service before restoring and retain failed data for diagnosis. The
    pending journal is removed only after the previous deployment is healthy and
    its installation metadata has been restored.
    """
    journal_path = root / 'pending.json'
    if not journal_path.exists():
        return
    journal = json.loads(journal_path.read_text())
    systemctl('stop', UNIT)
    backup = Path(journal['backup'])
    # Keep the backup and failed data for manual inspection; never restore into
    # an existing database directory where WAL files could survive.
    if journal['had_data']:
        restored = Path(tempfile.mkdtemp(prefix='restore-', dir=root))
        shutil.copytree(backup / 'data', restored, dirs_exist_ok=True)
    else:
        restored = None
    data = root / 'data'
    if data.exists():
        data.rename(root / ('failed-data-' + uuid.uuid4().hex))
    if restored:
        restored.rename(data)
    if journal.get('manage_extension'):
        replace_extension(root, backup / 'extension' if journal.get('had_extension') else None)
        extension_ready(root)
    if journal['previous']:
        switch(root, journal['previous'])
        systemctl('start', UNIT)
        healthy(root)
    else:
        (root / 'current').unlink(missing_ok=True)
    if journal['config'] is not None:
        atomic_json(root / 'installation.json', journal['config'])
    else:
        (root / 'installation.json').unlink(missing_ok=True)
    journal_path.unlink()


def activate(root, release, config):
    """Snapshot stopped state, journal the activation and switch to a prepared release.

    Health and installation metadata must succeed before removing pending.json,
    which is the commit point. Earlier failures invoke recovery; retention-record
    failure after that point does not roll back a healthy deployment.
    """
    previous = (root / 'current').resolve() if (root / 'current').is_symlink() else None
    config_path = root / 'installation.json'
    old_config = json.loads(config_path.read_text()) if config_path.exists() else None
    manage_extension = (release / 'extension').is_dir()
    had_extension = (root / 'extension').exists()
    if manage_extension and (root / 'extension').is_symlink():
        raise DeploymentError(tr('theExtensionDirectoryMustNotBeASymlink'))
    if manage_extension and had_extension and not (root / 'extension/.foxoe-managed').is_file():
        raise DeploymentError(tr('theExtensionDirectoryIsNotManagedByFoxOENo'))
    backup = root / 'backups' / uuid.uuid4().hex
    backup.mkdir(parents=True)
    atomic_json(backup / 'activation.json', {'previous': str(previous) if previous else None, 'release': str(release)})
    # Fresh installs have no previous service to stop. Updates must still fail
    # closed if stopping the running service fails, before touching its data.
    if previous:
        systemctl('stop', UNIT)
    try:
        had_data = (root / 'data').exists()
        if had_data:
            shutil.copytree(root / 'data', backup / 'data')
        if manage_extension and had_extension:
            shutil.copytree(root / 'extension', backup / 'extension')
        atomic_json(root / 'pending.json', {'previous': str(previous) if previous else None,
                    'backup': str(backup), 'had_data': had_data, 'config': old_config,
                    'manage_extension': manage_extension, 'had_extension': had_extension})
    except BaseException:
        if previous:
            systemctl('start', UNIT)
        raise
    try:
        switch(root, release)
        if manage_extension:
            replace_extension(root, release / 'extension')
        systemctl('start', UNIT)
        healthy(root)
        atomic_json(config_path, config)
        if manage_extension:
            extension_ready(root)
        (root / 'pending.json').unlink()
    except BaseException:
        recover(root)
        raise
    try:
        retention.record(root, backup, previous, release, atomic_json)
    except OSError:
        print(tr('couldNotRecordRetentionMetadataThisDeploymentIsRetained'), file=sys.stderr)


def check_plan(args, root, unit):
    """Read-only discovery: deliberately before locks, recovery and directory creation."""
    if args.recover or args.sync_extension:
        raise DeploymentError(tr('checkCannotBeCombinedWithRecoveryOrExtensionSynchronization'))
    if (root / 'pending.json').exists():
        raise DeploymentError(tr('interruptedActivationNeedsRecoveryCheckDidNotChangeIt'))
    installed = (root / 'installation.json').is_file()
    if args.action == 'install' and (installed or unit.exists() or (root / 'data').exists()):
        raise DeploymentError(tr('anInstallationOrUnmanagedDataAlreadyExists'))
    if args.action == 'update' and (not installed or not unit.exists() or not (root / 'current').is_symlink()):
        raise DeploymentError(tr('noCompleteManagedInstallationFound'))
    prerequisites()
    if not installed:
        check_install_port()
    config = json.loads((root / 'installation.json').read_text()) if installed else {'repository': args.repository}
    channel = args.channel or config.get('channel', 'stable')
    keep = args.keep_generations if args.keep_generations is not None else config.get('keep_generations', 5)
    if type(keep) is not int or keep < 1:
        raise DeploymentError(tr('keepAtLeastOneDeploymentGeneration'))
    try:
        selected = published_release(config['repository'], args.version, channel)
    except NoRelease:
        if not installed or args.version:
            raise
        print(tr('checkKeepsInstalledVersion', version=config['version'], channel=channel, keep=keep))
        return
    if installed and args.version:
        newer_release(config['version'], selected['tag_name'])
    if installed and semver(selected['tag_name']) <= semver(config['version']):
        print(tr('checkKeepsInstalledVersion', version=config['version'], channel=channel, keep=keep))
        return
    if not args.build_frontend:
        try:
            assets.asset_metadata(selected)
        except assets.AssetError as error:
            raise DeploymentError(tr('releaseAssetsAreMissingOrInvalidRetryAfterThe')) from error
    print(tr('releaseChannelDirectory', p0=selected['tag_name'], p1=channel, p2=root))
    print(tr('frontendLocal') if args.build_frontend else tr('frontendDownload'))
    print(tr('preparationRunsBeforeShutdownActivationSnapshotsDataSwitchesReleases'))


def main(argv=None):
    """Discover or check an installation, then serialize preparation, activation and retention."""
    configure(sys.argv[1:] if argv is None else argv)
    parser = argparse.ArgumentParser(description=tr('description'))
    parser.add_argument('--language', choices=('en', 'de'), help=tr('language'))
    parser.add_argument('action', choices=('install', 'update'))
    parser.add_argument('--directory', default=str(Path.home() / '.local/share/foxoe'))
    parser.add_argument('--repository', default=REPOSITORY, help=tr('installSourceUpdatesUseTheSavedRepository'))
    parser.add_argument('--version', help=tr('publishedTagEGV100DefaultIs'))
    parser.add_argument('--channel', choices=('stable', 'beta'), help=tr('rememberedUpdateChannelDefaultsToStableOnInstall'))
    parser.add_argument('--skip-system-deps', action='store_true', help=tr('compatibilityOptionSystemSetupIsAlwaysSeparateNow'))
    parser.add_argument('--recover', action='store_true', help=tr('restoreAnInterruptedActivationWithoutFetchingAnUpdate'))
    parser.add_argument('--build-frontend', action='store_true', help=tr('buildLocallyInsteadOfDownloadingReleaseAssets'))
    parser.add_argument('--check', action='store_true', help=tr('showTheReleaseAndPrerequisitesWithoutChangingAnything'))
    parser.add_argument('--keep-generations', type=int, help=tr('successfulDeploymentGenerationsToRetainDefault5Remembered'))
    parser.add_argument('--sync-extension', action='store_true', help=tr('prepareTheStableExtensionDirectoryForAnExistingInstallation'))
    args = parser.parse_args(argv)
    if sys.version_info < (3, 11) or platform.system() != 'Linux':
        parser.error(tr('useRaspberryPiOSDebianLinuxWithPython3'))
    if os.geteuid() == 0:
        parser.error(tr('runAsTheKioskUserWithoutSudoAdministratorsUse'))
    if args.action == 'update' and args.repository != REPOSITORY:
        parser.error(tr('updatesUseTheSavedRepositorySourceChangesMustBe'))
    root = checked_path(args.directory).resolve()
    checked_path(root)
    unit = Path.home() / '.config/systemd/user' / UNIT
    if args.keep_generations is not None and args.keep_generations < 1:
        parser.error(tr('keepAtLeastOneDeploymentGeneration'))
    if args.check:
        check_plan(args, root, unit)
        return
    os.umask(0o077)
    with locked(root):
        if (root / 'pending.json').exists():
            print(tr('recoveringTheInterruptedActivation'), flush=True)
            recover(root)
            if not (root / 'installation.json').exists() and unit.exists() and unit.read_text() == service_text(root):
                unit.unlink()
                systemctl('daemon-reload')
        if args.recover:
            print(tr('recoveryCompleteNoUpdateFetched'))
            return
        installed = (root / 'installation.json').exists()
        if not installed and ((root / 'current').exists() or (root / 'current').is_symlink() or (root / 'data').exists()):
            raise DeploymentError(tr('unmanagedDataOrReleaseAlreadyExistsInThisDirectory'))
        if args.action == 'install' and (installed or unit.exists()):
            raise DeploymentError(tr('foxOEIsAlreadyInstalledOrFoxoeServiceExistsUse'))
        if args.action == 'update' and not installed:
            raise DeploymentError(tr('noManagedInstallationFoundRunInstallShFirst'))
        if args.action == 'update' and (not (root / 'current').is_symlink() or not unit.exists()):
            raise DeploymentError(tr('managedReleaseOrServiceIsMissingRepairTheInstallation'))
        if args.sync_extension:
            if not installed:
                raise DeploymentError(tr('installFoxOEBeforePreparingItsExtensionDirectory'))
            release = (root / 'current').resolve()
            if not (release / 'extension/build.json').is_file():
                raise DeploymentError(tr('thisReleaseDoesNotSupportAutomaticExtensionUpdates'))
            replace_extension(root, release / 'extension')
            extension_ready(root)
            print(tr('extensionDirectoryReadyExtension', p0=root))
            return
        if not installed:
            check_install_port()
        config = json.loads((root / 'installation.json').read_text()) if installed else {'repository': args.repository}
        keep = args.keep_generations if args.keep_generations is not None else config.get('keep_generations', 5)
        if type(keep) is not int or keep < 1:
            raise DeploymentError(tr('keepAtLeastOneDeploymentGeneration'))
        channel = args.channel or config.get('channel', 'stable')
        try:
            selected = published_release(config['repository'], args.version, channel)
        except NoRelease:
            if not installed or args.version:
                raise
            atomic_json(root / 'installation.json', {**config, 'channel': channel, 'keep_generations': keep})
            print(tr('noReleaseAvailableForKeepingChannelSaved', p0=channel, p1=config['version']))
            return
        if installed and not args.version and semver(selected['tag_name']) < semver(config['version']):
            atomic_json(root / 'installation.json', {**config, 'channel': channel, 'keep_generations': keep})
            print(tr('channelSavedKeepingUntilANewerEligibleReleaseIs', p0=channel, p1=config['version']))
            return
        if installed and not newer_release(config['version'], selected['tag_name']):
            if channel != config.get('channel', 'stable') or keep != config.get('keep_generations'):
                atomic_json(root / 'installation.json', {**config, 'channel': channel, 'keep_generations': keep})
            print(tr('foxOEIsAlreadyInstalledUpdateChannel', p0=config['version'], p1=channel))
            return
        print(tr('preparingFoxOE', p0=selected['tag_name']), flush=True)
        prerequisites()
        env = build_environment(root) if args.build_frontend else None
        # Pass metadata separately only on the download path; local build remains
        # compatible with release scripts that predate packaged assets.
        if env is None:
            release, config = prepare_release(root, config['repository'], selected['tag_name'], env, selected)
        else:
            release, config = prepare_release(root, config['repository'], selected['tag_name'], env)
        config.update(channel=channel, keep_generations=keep)
        created_unit = False
        try:
            if not installed:
                logs = root / 'logs'
                logs.mkdir(exist_ok=True, mode=0o700)
                (logs / 'service.log').touch(mode=0o600, exist_ok=True)
                unit.parent.mkdir(parents=True, exist_ok=True)
                with open(unit, 'x') as output:
                    created_unit = True
                    output.write(service_text(root))
                systemctl('daemon-reload')
            activate(root, release, config)
            systemctl('enable', UNIT)
            try:
                retention.prune(root, keep)
            except OSError:
                print(tr('retentionCleanupFailedRetryingAfterTheNextSuccessfulUpdate'), file=sys.stderr)
        except BaseException:
            if created_unit and not (root / 'pending.json').exists() and not (root / 'installation.json').exists():
                unit.unlink(missing_ok=True)
                systemctl('daemon-reload')
            raise
    print(tr('foxOEReadyAtHttp1270018765', p0=config['version'], p1=config['commit'][:12]))
    print(tr('changelogCurrentCHANGELOGMd', p0=root))
    print(tr('extensionDirectoryExtension', p0=root))


def cancel_deployment(*_):
    """Convert SIGTERM into the normal interruption cleanup and recovery path."""
    raise KeyboardInterrupt()


if __name__ == '__main__':
    # A normal cancellation uses the same rollback/cleanup path as other failures.
    signal.signal(signal.SIGTERM, cancel_deployment)
    try:
        main()
    except (DeploymentError, OSError, ValueError, subprocess.CalledProcessError, KeyboardInterrupt) as error:
        print(tr('foxOEDeploymentFailed', p0=error or tr('interrupted')), file=sys.stderr)
        sys.exit(1)
