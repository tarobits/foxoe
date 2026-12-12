"""Verify ownership-aware generation cleanup and recovery after partial deletion."""
import json
from pathlib import Path
import uuid

import pytest
from deploy import retention
from test_deploy import deploy


def generations(root, count):
    """Build a chain of completed temporary deployments and point current at the newest."""
    (root / 'releases').mkdir()
    records = []
    previous = None
    for index in range(count):
        release = root / 'releases' / uuid.uuid4().hex
        release.mkdir()
        (release / 'code').write_text(str(index))
        backup = root / 'backups' / uuid.uuid4().hex
        backup.mkdir(parents=True)
        (backup / 'data').mkdir()
        retention.record(root, backup, previous, release, deploy.atomic_json)
        records.append((release, backup))
        previous = release
    deploy.switch(root, previous)
    return records


def test_retention_preserves_active_and_recovery_targets(tmp_path):
    """Prune expired records while protecting active releases, failed work and symlink targets."""
    records = generations(tmp_path, 9)
    failed = tmp_path / 'backups' / uuid.uuid4().hex
    failed.mkdir()
    (failed / 'activation.json').write_text(json.dumps({'previous': str(records[0][0])}))
    outside = tmp_path / 'outside'
    outside.mkdir()
    (outside / 'keep').touch()
    (tmp_path / 'backups' / uuid.uuid4().hex).symlink_to(outside)
    retention.prune(tmp_path, 5)
    assert all(backup.exists() for _, backup in records[-5:])
    assert not any(backup.exists() for _, backup in records[:-5])
    assert records[0][0].exists(), 'failed activation recovery source must survive'
    assert records[-1][0].exists()
    assert (outside / 'keep').exists()
    assert failed.exists()


def test_pending_activation_disables_pruning(tmp_path):
    """Keep every recorded generation while an activation journal is present."""
    records = generations(tmp_path, 3)
    (tmp_path / 'pending.json').write_text('{}')
    retention.prune(tmp_path, 1)
    assert all(backup.exists() and release.exists() for release, backup in records)


def test_partial_cleanup_retries_without_losing_record(tmp_path, monkeypatch):
    """Retain ownership metadata after deletion fails so a later cleanup can finish."""
    records = generations(tmp_path, 3)
    original = retention.shutil.rmtree
    def fail(path):
        """Inject a data-directory removal failure after other cleanup work may have succeeded."""
        if Path(path).name == 'data':
            raise OSError('disk failure')
        original(path)
    with monkeypatch.context() as patch:
        patch.setattr(retention.shutil, 'rmtree', fail)
        with pytest.raises(OSError):
            retention.prune(tmp_path, 1)
    assert (records[0][1] / 'generation.json').exists()
    retention.prune(tmp_path, 1)
    assert not records[0][1].exists()
    assert records[-1][0].exists()


@pytest.mark.parametrize('content', ['[]', 'null', '{"schema": 1}', 'broken'])
def test_malformed_records_are_preserved_without_blocking_valid_cleanup(tmp_path, content):
    """Leave unknown records intact while still removing clearly owned expired generations."""
    records = generations(tmp_path, 4)
    unknown = tmp_path / 'backups' / uuid.uuid4().hex
    unknown.mkdir()
    (unknown / 'generation.json').write_text(content)
    failed = tmp_path / 'backups' / uuid.uuid4().hex
    failed.mkdir()
    (failed / 'activation.json').write_text(content)
    retention.prune(tmp_path, 1)
    assert unknown.exists() and failed.exists()
    assert records[-1][0].exists()
    assert not records[0][1].exists()
