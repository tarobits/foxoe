# Development and verification

Use Python 3.11+ and Node.js 22.18+. Install the same Python constraints used by
deployment and build all portable artwork before running the full test suite:

```sh
python3 -m venv .venv
.venv/bin/python -m pip install -c requirements.lock -e '.[device,test]'
npm ci
npm run check:python
npm run build
npm test
.venv/bin/python -m pytest -q
npx playwright install chromium
npm run test:e2e
```

Linux browser runners additionally need `npx playwright install --with-deps chromium`.
Python uses Pyright's `standard` mode, shared with Pylance through `pyproject.toml`.
Select the project's `.venv` interpreter in the editor; install the `device` and
`test` extras so optional driver imports and test dependencies can be resolved.
The Python check covers application code, deployment helpers, scripts and tests.
The build runs Vue/TypeScript checks and generates dashboard, extension and device
artwork together. Change Python constraints deliberately, resolving and testing
the minimum and current supported Python versions rather than freezing an
unrelated developer environment. Keep OS libraries in `setup-system.sh` separate
from the per-user Python environment.

The Python suite covers application behavior, deployment failures, cancellation,
recovery, retention, release selection, untrusted archives and packaging of actual
build outputs. Systemd-specific validation runs on Linux. JavaScript tests cover
the browser protocol, extension update decisions and dashboard helpers.

Playwright starts isolated services with disposable data and a fresh Chromium
profile. It verifies configuration persistence, cancel/save behavior, optimistic
conflicts, widget validation, administrator authentication and a real extension's
pairing, selected kiosk tab, server reconnection and automatic update reload.
Developer mode is enabled in the disposable profile, as in the documented
unpacked-extension installation. Ports 8765 and 8767 must be free; the fixture
checks the service PID and refuses to reuse another running instance. Hardware is
disabled and synthetic credentials remain in temporary test data. Failures retain
traces under ignored `test-results/`; these traces are not release assets.

`Checks` runs on pull requests, pushes to `main` and manual dispatch. Python runs
on 3.11 and 3.14; a separate browser job runs the JavaScript and Chromium checks.
`Release frontend` repeats the checks on the published tag before packaging and
uploading assets. A passing hosted run does not replace physical
[Pi, USB and kiosk verification](HARDWARE_VERIFICATION.md).

## Release artifacts

From a clean, tagged checkout with versions and changelog already prepared:

```sh
npm ci
npm run build
python3 -m scripts.package_frontend --tag vX.Y.Z
```

The output is `dist/release/foxoe-frontend.zip`. The command refuses dirty source,
a mismatched tag/version, `.env*` files and `VITE_*` environment variables. It
checks the packaged extension against source and every required device icon
against the icon catalog, then verifies a full extraction before accepting the
archive. Rebuild before repackaging; existing archives are never overwritten.
Frontend assets are public and must contain no deployment secrets.

The GitHub workflow is triggered after publication, so there is a brief period
when the release exists without its asset. Installation reports this and leaves
the running version alone. `--build-frontend` is an explicit alternative for
older releases without archives or for deliberate source builds.

An already-installed older updater continues to use its old behavior until it
installs this release. To use new deployment flags for that transition, invoke
the reviewed new source checkout's `update.sh --directory PATH` against the same
managed runtime. No system service conversion or data migration is required.
