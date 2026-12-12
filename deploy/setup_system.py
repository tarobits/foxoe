"""One-time administrator setup; never build or run the application as root."""
import argparse
import os
from pathlib import Path
import platform
import pwd
import re
import subprocess
import sys

if __package__:
    from .i18n import tr, configure
else:
    sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
    from deploy.i18n import tr, configure


PACKAGES = ('git', 'ca-certificates', 'openssl', 'python3-venv', 'python3-dev',
            'build-essential', 'libhidapi-libusb0', 'fonts-dejavu-core',
            'libjpeg-dev', 'zlib1g-dev')


def run(*args):
    """Run a privileged prerequisite command and stop setup on a nonzero exit."""
    subprocess.run([str(arg) for arg in args], check=True)


def main(argv=None):
    """Validate the platform and existing non-root kiosk account before system changes."""
    configure(sys.argv[1:] if argv is None else argv)
    parser = argparse.ArgumentParser(description=tr('setupDescription'))
    parser.add_argument('--language', choices=('en', 'de'), help=tr('language'))
    parser.add_argument('--user', required=True, help=tr('existingNonRootAccountThatWillRunTheKiosk'))
    args = parser.parse_args(argv)
    if platform.system() != 'Linux':
        parser.error(tr('systemSetupRequiresRaspberryPiOSDebianLinux'))
    if os.geteuid() != 0:
        parser.error(tr('runThisSetupAsRootOrFromAnAdministrator'))
    if not re.fullmatch(r'[A-Za-z_][A-Za-z0-9_.-]*\$?', args.user):
        parser.error(tr('invalidKioskAccountName'))
    try:
        account = pwd.getpwnam(args.user)
    except KeyError:
        parser.error(tr('theKioskAccountMustAlreadyExistNoAccountWas'))
    if account.pw_uid == 0:
        parser.error(tr('theKioskAccountMustNotBeRoot'))
    rule = Path(__file__).resolve().parent / '60-foxoe-streamdeck.rules'
    if not rule.is_file():
        parser.error(tr('theStreamDeckUdevRulesAreMissingFromThis'))

    # All account/source validation precedes privileged mutations. Application
    # dependencies, Git releases, credentials and home directories stay user-owned.
    run('apt-get', 'update')
    run('apt-get', 'install', '-y', *PACKAGES)
    run('groupadd', '-f', 'plugdev')
    run('usermod', '-aG', 'plugdev', account.pw_name)
    run('install', '-m', '0644', rule, '/etc/udev/rules.d/60-foxoe-streamdeck.rules')
    run('udevadm', 'control', '--reload-rules')
    run('loginctl', 'enable-linger', account.pw_name)
    print(tr('systemSetupCompleteForNoSudoAccessWasGranted', p0=account.pw_name))
    print(tr('rebootOnceAndReconnectTheStreamDeckThenLog'))


if __name__ == '__main__':
    try:
        main()
    except (OSError, subprocess.CalledProcessError, KeyboardInterrupt) as error:
        print(tr('foxOESystemSetupFailedCorrectTheProblemAndRerun', p0=error or tr('interrupted')), file=sys.stderr)
        sys.exit(1)
