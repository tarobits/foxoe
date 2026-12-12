# Raspberry Pi release verification

Use a disposable installation or a recoverable test device. Record the release
tag/commit, Pi model, OS architecture, Python version, Chromium version, Stream
Deck model and each result. Automated desktop checks do not establish these results.

- Fresh install as the ordinary kiosk user after separate administrator setup;
  verify the default artifact path works without Node/npm and starts at boot.
- Verify USB detection, images and text on every key, key actions, brightness,
  disconnect/reconnect and service restart without root access.
- Check the 1024×600 touch layout, widget editing, app navigation and Home.
- Pair Chromium from the stable runtime extension directory with Developer mode
  enabled. Update while an application is open; verify the same tab survives,
  the extension reconnects and controls work without restarting Chromium.
- Measure preparation time separately from the interval between service stop and
  healthy startup. Verify the dashboard stays available throughout preparation.
- On the test installation, exercise missing/corrupt assets, dependency failure,
  failed health checks and interruption during activation. Confirm previous
  code/data/credentials/extension return, the journal survives failed recovery,
  and a later valid update succeeds.
- Verify explicit local builds, read-only `--check`, both message languages,
  returning from beta to stable without downgrade, and bounded successful-history
  cleanup that preserves failed recovery evidence.

Record unperformed checks as unverified. Do not simulate destructive failures
against a production installation or live data.
