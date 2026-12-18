# SPDX-FileCopyrightText: Copyright (c) 2026 NVIDIA CORPORATION & AFFILIATES. All rights reserved.
# SPDX-License-Identifier: Apache-2.0
import errno
import json
import os
from pathlib import Path
import subprocess
import sys
import tempfile
from types import SimpleNamespace

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
import runtime_cleanup as rc


@pytest.fixture
def owned(tmp_path, monkeypatch):
    monkeypatch.setattr(rc, 'RUNTIME_ROOT', tmp_path / 'benchmark')
    registry = tmp_path / 'runtime-owner.json'
    work = rc.create_runtime(registry, 'test-run')
    monkeypatch.setattr(rc, 'assert_unused', lambda *_, **__: None)
    monkeypatch.setattr(rc.time, 'sleep', lambda _: None)
    return work, registry, rc.private_json(registry, os.getuid())


def clean(registry):
    return rc.cleanup(registry, os.getuid(), 'test-run', ['docker'], elevate=False)


def test_cleanup_preserves_external_data_and_is_idempotent(owned, tmp_path):
    work, registry, _ = owned
    other_run = rc.create_runtime(tmp_path / 'other-owner.json', 'other-run')
    (other_run / 'keep').touch()
    external = tmp_path / 'dataset'
    external.mkdir()
    (external / 'video.mp4').write_text('preserve')
    (work / 'dataset-link').symlink_to(external, target_is_directory=True)
    (work / 'clip_storage').mkdir()
    (work / 'clip_storage/clip.mp4').write_text('temporary')
    assert clean(registry)['status'] == 'clean'
    assert not work.exists()
    assert (other_run / 'keep').is_file()
    assert (external / 'video.mp4').read_text() == 'preserve'
    assert clean(registry)['status'] == 'clean'


def test_registered_legacy_directory_is_skipped_without_inspection(tmp_path, monkeypatch, capsys):
    registry = tmp_path / 'runtime-owner.json'
    with tempfile.TemporaryDirectory(prefix='alerts-perf-', dir='/tmp') as directory:
        legacy = Path(directory)
        (legacy / 'keep').write_text('preserve legacy data')
        st = legacy.stat()
        record = dict(version=1, uid=os.getuid(), run_id='test-run', path=str(legacy),
                      device=st.st_dev, inode=st.st_ino, token='private-marker')
        rc.save(registry, record)
        rc.save(legacy / rc.MARKER, record)
        def forbidden(*args, **kwargs):
            pytest.fail('Legacy skip must not inspect Docker or remove runtime contents')
        monkeypatch.setattr(rc, 'assert_unused', forbidden)
        monkeypatch.setattr(rc, 'remove', forbidden)
        receipt = clean(registry)
        assert receipt['status'] == 'skipped'
        assert receipt['reason'] == 'legacy_runtime_path'
        assert 'WARNING' in capsys.readouterr().err
        assert (legacy / 'keep').read_text() == 'preserve legacy data'
        assert rc.private_json(registry, os.getuid()) == record
        assert rc.private_json(legacy / rc.MARKER, os.getuid()) == record
        assert 'private-marker' not in json.dumps(receipt)
        # The lower-level removal path also refuses legacy directories.
        with pytest.raises(rc.LegacyRuntimeSkipped):
            rc.validate(registry, os.getuid(), 'test-run')


@pytest.mark.parametrize('path', ['/tmp/unrelated', '/var/tmp/alerts-perf-foreign',
                                 '/tmp/benchmark/../alerts-perf-traversal'])
def test_out_of_scope_registrations_are_not_treated_as_legacy(tmp_path, path):
    registry = tmp_path / 'runtime-owner.json'
    rc.save(registry, dict(version=1, uid=os.getuid(), run_id='test-run', path=path))
    assert clean(registry)['status'] == 'failed'


def test_legacy_skip_does_not_bypass_registration_ownership(tmp_path):
    registry = tmp_path / 'runtime-owner.json'
    rc.save(registry, dict(version=1, uid=os.getuid(), run_id='another-run', path='/tmp/alerts-perf-legacy'))
    assert clean(registry)['status'] == 'failed'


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


@pytest.mark.parametrize(('source', 'kind', 'writable', 'blocked'), [
    ('/', 'bind', False, False),
    ('/', 'bind', True, True),
    ('/', 'bind', None, True),
    ('/', 'volume', False, True),
    ('{runtime}', 'bind', False, True),
    ('{runtime}/child', 'bind', False, True),
    ('{parent}', 'bind', False, True),
])
def test_container_mount_scope(tmp_path, monkeypatch, source, kind, writable, blocked):
    runtime = tmp_path / 'runtime'
    source = source.format(runtime=runtime, parent=tmp_path)

    def docker(argv, **kwargs):
        text = 'container-id' if 'ps' in argv else json.dumps([
            {'Mounts': [{'Source': source, 'Type': kind, 'RW': writable}]},
        ])
        return SimpleNamespace(stdout=text)
    monkeypatch.setattr(rc.subprocess, 'run', docker)
    if blocked:
        with pytest.raises(RuntimeError, match='container still references'):
            rc.assert_unused(runtime, ['docker'])
    else:
        rc.assert_unused(runtime, ['docker'])


@pytest.mark.parametrize('symlink', [False, True])
def test_runtime_root_rejects_untrusted_directory(tmp_path, monkeypatch, symlink):
    root = tmp_path / 'benchmark'
    monkeypatch.setattr(rc, 'RUNTIME_ROOT', root)
    if symlink:
        root.symlink_to(tmp_path, target_is_directory=True)
    else:
        root.mkdir()
        root.chmod(0o777)
    with pytest.raises(RuntimeError, match='Unsafe benchmark runtime root'):
        rc.create_runtime(tmp_path / 'runtime-owner.json', 'test-run')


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
        assert receipt['permission_failure']['file']['uid'] == os.getuid()
        assert (work / rc.MARKER).is_file()
    finally:
        blocked.chmod(0o700)
    assert clean(registry)['status'] == 'clean'


def test_cli_skips_legacy_directory_without_original_checkout(tmp_path):
    with tempfile.TemporaryDirectory(prefix='alerts-perf-', dir='/tmp') as legacy:
        work = Path(legacy)
        st = work.lstat()
        registry = tmp_path / 'runtime-owner.json'
        record = dict(version=1, uid=os.getuid(), run_id='test-run', path=legacy,
                      device=st.st_dev, inode=st.st_ino, token='legacy')
        rc.save(work / rc.MARKER, record)
        rc.save(registry, record)
        (work / 'clip_storage').mkdir()
        helper = tmp_path / 'pinned-cleanup.py'
        helper.write_bytes(Path(rc.__file__).read_bytes())
        argv = [sys.executable, str(helper), '--registry', str(registry), '--uid', str(os.getuid()),
                '--run-id', 'test-run', '--docker-prefix', json.dumps(['/must-not-be-called/docker'])]
        for extra in ([], [], ['--remove-only']):
            result = subprocess.run([*argv, *extra], capture_output=True, text=True, timeout=10)
            assert result.returncode == 0, result.stderr
            assert json.loads(result.stdout)['status'] == 'skipped'
            assert 'WARNING' in result.stderr
            assert (work / 'clip_storage').is_dir()
            assert (work / rc.MARKER).is_file()


def test_transient_privileged_failure_then_success_preserves_attempts(owned, monkeypatch):
    work, registry, _ = owned
    original = rc.remove
    monkeypatch.setattr(rc.os, 'geteuid', lambda: 1234)
    monkeypatch.setattr(rc, 'remove', lambda *a, **k: (_ for _ in ()).throw(PermissionError(13, 'denied', str(work))))
    calls = []
    def elevated(argv, **kwargs):
        calls.append(argv)
        if len(calls) == 1:
            return SimpleNamespace(returncode=1, stdout='', stderr='temporary filesystem failure')
        original(registry, os.getuid(), 'test-run', ['docker'])
        return SimpleNamespace(returncode=0)
    monkeypatch.setattr(rc.subprocess, 'run', elevated)
    receipt = rc.cleanup(registry, os.getuid(), 'test-run', ['docker'])
    assert receipt['status'] == 'clean' and 'error' not in receipt
    assert [a['status'] for a in receipt['attempts']] == ['failed', 'clean']
    assert receipt['attempts'][0]['stderr'] == 'temporary filesystem failure'
    assert not work.exists()


def test_permanent_sudo_denial_is_not_retried_and_secrets_are_redacted(owned, monkeypatch):
    work, registry, _ = owned
    monkeypatch.setattr(rc.os, 'geteuid', lambda: 1234)
    monkeypatch.setattr(rc, 'remove', lambda *a, **k: (_ for _ in ()).throw(PermissionError(13, 'denied', str(work))))
    monkeypatch.setenv('PERF_API_TOKEN', 'must-not-appear')
    monkeypatch.setattr(rc.subprocess, 'run', lambda *a, **k: SimpleNamespace(
        returncode=1, stdout='', stderr='sudo: a password is required; must-not-appear password=hunter2'))
    receipt = rc.cleanup(registry, os.getuid(), 'test-run', ['docker'])
    assert receipt['status'] == 'failed' and len(receipt['attempts']) == 1
    encoded = registry.with_name('runtime-cleanup-status.json').read_text()
    assert 'must-not-appear' not in encoded and 'hunter2' not in encoded
    assert 'password is required' in receipt['attempts'][0]['stderr']
    assert work.exists()


def test_retry_count_and_backoff_are_bounded(owned, monkeypatch):
    work, registry, _ = owned
    calls, delays = [], []
    def busy(*a, **k):
        calls.append(1)
        raise OSError(errno.EBUSY, 'Device or resource busy', str(work))
    monkeypatch.setattr(rc, 'remove', busy)
    monkeypatch.setattr(rc.time, 'sleep', delays.append)
    receipt = clean(registry)
    assert receipt['status'] == 'failed'
    assert len(calls) == len(receipt['attempts']) == 3
    assert delays == [2, 5]
    assert all(a['failure']['errno'] == errno.EBUSY for a in receipt['attempts'])
    assert (work / rc.MARKER).exists()


def test_retry_revalidates_identity_and_never_removes_changed_tree(owned, monkeypatch):
    work, registry, record = owned
    (work / 'keep').touch()
    def busy(*a, **k):
        raise OSError(errno.EBUSY, 'busy', str(work))
    def change_identity(_):
        rc.save(registry, dict(record, inode=record['inode'] + 1))
    monkeypatch.setattr(rc, 'remove', busy)
    monkeypatch.setattr(rc.time, 'sleep', change_identity)
    receipt = clean(registry)
    assert len(receipt['attempts']) == 2
    assert 'identity changed' in receipt['error']
    assert (work / 'keep').exists()


def test_shared_budget_stops_retries_before_backoff(owned, monkeypatch):
    work, registry, _ = owned
    monkeypatch.setattr(rc, 'CLEANUP_SECONDS', 1)
    monkeypatch.setattr(rc, 'remove', lambda *a, **k: (_ for _ in ()).throw(OSError(errno.EBUSY, 'busy')))
    receipt = clean(registry)
    assert len(receipt['attempts']) == 1
    assert work.exists()


def test_rmtree_reports_actual_certificate_and_parent(owned):
    if os.geteuid() == 0:
        pytest.skip('Requires non-root filesystem permission enforcement')
    work, registry, _ = owned
    parent = work / 'certs'
    parent.mkdir()
    cert = parent / 'self_signed_certificate.pem'
    cert.write_text('never read by diagnostics')
    parent.chmod(0o500)
    try:
        receipt = clean(registry)
        detail = receipt['permission_failure']
        assert detail['path'] == str(cert)
        assert detail['file']['path'] == str(cert)
        assert detail['parent']['path'] == str(parent)
        assert detail['parent']['mode'] == '0o500'
        assert 'never read by diagnostics' not in json.dumps(receipt)
    finally:
        parent.chmod(0o700)


def test_structured_privileged_safety_failure_is_not_retried(owned, monkeypatch):
    work, registry, _ = owned
    monkeypatch.setattr(rc.os, 'geteuid', lambda: 1234)
    monkeypatch.setattr(rc, 'remove', lambda *a, **k: (_ for _ in ()).throw(PermissionError(13, 'denied', str(work))))
    payload = dict(version=1, retryable=False, failure=dict(error_type='RuntimeError', error='Runtime contains a host mount; refusing removal'))
    monkeypatch.setattr(rc.subprocess, 'run', lambda *a, **k: SimpleNamespace(returncode=1, stdout=json.dumps(payload), stderr=''))
    receipt = rc.cleanup(registry, os.getuid(), 'test-run', ['docker'])
    assert len(receipt['attempts']) == 1 and work.exists()
    assert 'host mount' in receipt['attempts'][0]['privileged_failure']['error']


def test_remove_only_outputs_structured_error_without_traceback(owned, monkeypatch, capsys):
    work, registry, _ = owned
    monkeypatch.setattr(sys, 'argv', ['cleanup', '--registry', str(registry), '--uid', str(os.getuid()),
                                    '--run-id', 'wrong-run', '--docker-prefix', '["docker"]', '--remove-only'])
    assert rc.main() == 1
    captured = capsys.readouterr()
    result = json.loads(captured.out)
    assert result['retryable'] is False
    assert result['failure']['error_type'] == 'RuntimeError'
    assert captured.err == '' and work.exists()


def test_container_reference_guard_is_not_retried(owned, monkeypatch):
    work, registry, _ = owned
    calls = []
    def in_use(*a, **k):
        calls.append(1)
        raise RuntimeError('A container still references this runtime; refusing removal')
    monkeypatch.setattr(rc, 'assert_unused', in_use)
    receipt = clean(registry)
    assert len(calls) == len(receipt['attempts']) == 1
    assert work.exists()


def test_privileged_timeout_uses_remaining_budget_and_retains_stderr(owned, monkeypatch):
    work, registry, _ = owned
    monkeypatch.setattr(rc, 'CLEANUP_SECONDS', 1)
    monkeypatch.setattr(rc.os, 'geteuid', lambda: 1234)
    monkeypatch.setattr(rc, 'remove', lambda *a, **k: (_ for _ in ()).throw(PermissionError(13, 'denied', str(work))))
    def timeout(*a, **kwargs):
        assert 0 < kwargs['timeout'] <= 1
        raise subprocess.TimeoutExpired('cleanup', kwargs['timeout'], stderr=b'filesystem wait')
    monkeypatch.setattr(rc.subprocess, 'run', timeout)
    receipt = rc.cleanup(registry, os.getuid(), 'test-run', ['docker'])
    assert len(receipt['attempts']) == 1
    assert receipt['attempts'][0]['failure']['error_type'] == 'TimeoutExpired'
    assert receipt['attempts'][0]['stderr'] == 'filesystem wait'
    assert work.exists()
