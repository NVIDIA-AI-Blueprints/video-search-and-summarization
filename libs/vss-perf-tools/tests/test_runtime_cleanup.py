# SPDX-License-Identifier: Apache-2.0
import json
import os
from pathlib import Path
import shutil
import subprocess
import sys
import tempfile
from types import SimpleNamespace

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
import runtime_cleanup as rc


@pytest.fixture
def owned(tmp_path, monkeypatch):
    work = Path(tempfile.mkdtemp(prefix='alerts-perf-'))
    registry = tmp_path / 'runtime-owner.json'
    record = rc.register(work, registry, 'test-run')
    monkeypatch.setattr(rc, 'assert_unused', lambda *_, **__: None)
    yield work, registry, record
    if work.is_dir() and not work.is_symlink():
        shutil.rmtree(work)
    elif os.path.lexists(work):
        work.unlink()


def clean(registry):
    return rc.cleanup(registry, os.getuid(), 'test-run', ['docker'], elevate=False)


def test_cleanup_preserves_external_data_and_is_idempotent(owned, tmp_path):
    work, registry, _ = owned
    external = tmp_path / 'dataset'
    external.mkdir()
    (external / 'video.mp4').write_text('preserve')
    (work / 'dataset-link').symlink_to(external, target_is_directory=True)
    (work / 'clip_storage').mkdir()
    (work / 'clip_storage/clip.mp4').write_text('temporary')
    assert clean(registry)['status'] == 'clean'
    assert not work.exists()
    assert (external / 'video.mp4').read_text() == 'preserve'
    assert clean(registry)['status'] == 'clean'


@pytest.mark.parametrize('kind', ['marker', 'identity', 'symlink', 'permissions', 'wrong_run'])
def test_invalid_registration_is_never_deleted(owned, tmp_path, kind):
    work, registry, record = owned
    (work / 'keep').write_text('preserve')
    if kind == 'marker':
        (work / rc.MARKER).write_text('{}')
    elif kind == 'identity':
        record['inode'] += 1
        rc.save(registry, record)
    elif kind == 'symlink':
        original = work.with_name(work.name + '-original')
        work.rename(original)
        work.symlink_to(original, target_is_directory=True)
    elif kind == 'permissions':
        registry.chmod(0o666)
    else:
        record['run_id'] = 'another-run'
        rc.save(registry, record)
    try:
        assert clean(registry)['status'] == 'failed'
        assert (work / 'keep').read_text() == 'preserve'
    finally:
        if kind == 'symlink':
            work.unlink()
            original.rename(work)


def test_permission_failure_keeps_marker_for_recovery(owned, monkeypatch):
    work, registry, _ = owned
    blocked = work / 'clip_storage'
    blocked.mkdir()
    original = rc.shutil.rmtree
    def deny(path, *args, **kwargs):
        if Path(path) == blocked:
            raise PermissionError(13, 'denied', str(blocked))
        return original(path, *args, **kwargs)
    deny.avoids_symlink_attacks = original.avoids_symlink_attacks
    with monkeypatch.context() as patch:
        patch.setattr(rc.shutil, 'rmtree', deny)
        receipt = clean(registry)
        assert receipt['status'] == 'failed'
        assert 'permission_failure' in receipt
        assert rc.validate(registry, os.getuid(), 'test-run') == work
    assert clean(registry)['status'] == 'clean'


def test_privileged_retry_is_scoped_and_verified(owned, monkeypatch):
    work, registry, _ = owned
    attempts = []
    original_remove = rc.remove
    def remove(*args, **kwargs):
        attempts.append('ordinary')
        raise PermissionError(13, 'denied', str(work))
    def elevated(argv, **kwargs):
        assert argv[:2] == ['sudo', '-n']
        assert argv[argv.index('--registry') + 1] == str(registry)
        assert kwargs['timeout'] == 90
        original_remove(registry, os.getuid(), 'test-run', ['docker'])
        return SimpleNamespace(returncode=0)
    monkeypatch.setattr(rc, 'remove', remove)
    monkeypatch.setattr(rc.os, 'geteuid', lambda: 1234)
    monkeypatch.setattr(rc.subprocess, 'run', elevated)
    receipt = rc.cleanup(registry, os.getuid(), 'test-run', ['docker'])
    assert receipt['status'] == 'clean' and receipt['elevated']
    assert len(attempts) == 1


@pytest.mark.parametrize('failure', ['denied', 'timeout'])
def test_failed_privileged_retry_retains_ownership(owned, monkeypatch, failure):
    work, registry, _ = owned
    monkeypatch.setattr(rc, 'remove', lambda *_, **__: (_ for _ in ()).throw(PermissionError()))
    monkeypatch.setattr(rc.os, 'geteuid', lambda: 1234)
    def fail(*args, **kwargs):
        if failure == 'timeout':
            raise subprocess.TimeoutExpired('cleanup', 90)
        return SimpleNamespace(returncode=1)
    monkeypatch.setattr(rc.subprocess, 'run', fail)
    assert rc.cleanup(registry, os.getuid(), 'test-run', ['docker'])['status'] == 'failed'
    assert rc.validate(registry, os.getuid(), 'test-run') == work


def test_container_mount_blocks_removal(tmp_path, monkeypatch):
    def docker(argv, **kwargs):
        text = 'container-id' if 'ps' in argv else json.dumps([{'Mounts': [{'Source': str(tmp_path)}]}])
        return SimpleNamespace(stdout=text)
    monkeypatch.setattr(rc.subprocess, 'run', docker)
    with pytest.raises(RuntimeError, match='container still references'):
        rc.assert_unused(tmp_path, ['docker'])


def test_host_mount_blocks_removal(tmp_path, monkeypatch):
    monkeypatch.setattr(rc.subprocess, 'run', lambda *_, **__: SimpleNamespace(stdout=''))
    monkeypatch.setattr(rc.Path, 'read_text', lambda *_: f'1 2 3 / {tmp_path}/nested rw - tmpfs none rw')
    with pytest.raises(RuntimeError, match='host mount'):
        rc.assert_unused(tmp_path, ['docker'])


def test_real_permission_failure_can_be_recovered(owned):
    if os.geteuid() == 0:
        pytest.skip('Requires non-root filesystem permission enforcement')
    work, registry, _ = owned
    blocked = work / 'clip_storage'
    blocked.mkdir()
    (blocked / 'clip').write_text('temporary')
    blocked.chmod(0)
    try:
        receipt = clean(registry)
        assert receipt['status'] == 'failed'
        assert receipt['permission_failure']['uid'] == os.getuid()
        assert (work / rc.MARKER).is_file()
    finally:
        blocked.chmod(0o700)
    assert clean(registry)['status'] == 'clean'


def test_cli_cleanup_and_retry_without_original_checkout(owned, tmp_path):
    work, registry, _ = owned
    (work / 'clip_storage').mkdir()
    helper = tmp_path / 'pinned-cleanup.py'
    helper.write_bytes(Path(rc.__file__).read_bytes())
    docker = tmp_path / 'docker'
    docker.write_text('#!/bin/sh\nexit 0\n')
    docker.chmod(0o700)
    argv = [sys.executable, str(helper), '--registry', str(registry), '--uid', str(os.getuid()),
            '--run-id', 'test-run', '--docker-prefix', json.dumps([str(docker)])]
    for _ in range(2):
        result = subprocess.run(argv, capture_output=True, text=True, timeout=10)
        assert result.returncode == 0, result.stderr
        assert json.loads(result.stdout)['status'] == 'clean'
    assert not work.exists()
