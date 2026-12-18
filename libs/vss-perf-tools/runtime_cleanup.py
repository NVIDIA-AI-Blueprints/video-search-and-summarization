# SPDX-FileCopyrightText: Copyright (c) 2026 NVIDIA CORPORATION & AFFILIATES. All rights reserved.
# SPDX-License-Identifier: Apache-2.0
"""Owned benchmark runtime cleanup. Standard library only; never prune Docker data."""
import argparse
import contextlib
from datetime import datetime, timezone
import errno
import json
import os
from pathlib import Path
import re
import shutil
import signal
import stat
import subprocess
import sys
import tempfile
import time
import uuid

MARKER = '.perf-runtime-owner.json'
RUNTIME_ROOT = Path('/tmp/benchmark')
RUNTIME_PREFIX = 'alerts-perf-'
RETRY_DELAYS = (2, 5)
CLEANUP_SECONDS = 180


class _RemovalFailure(Exception):
    """Carry the original path through rmtree without its OSError rewrapping."""
    def __init__(self, error):
        self.error = error


class LegacyRuntimeSkipped(RuntimeError):
    """A registered legacy path is retained for separate maintenance."""
    def __init__(self, path):
        self.path = path
        super().__init__('Legacy runtime cleanup skipped; directory left untouched; manual maintenance required')


def safe_error_text(value, env=None):
    """Bound diagnostics; never copy credentials, arbitrary tracebacks or file contents."""
    text = str(value or '')
    for key, secret in (env if env is not None else os.environ).items():
        if re.search(r'token|secret|password|api.?key|credential', key, re.I) and secret:
            text = text.replace(str(secret), '[REDACTED]')
    text = re.sub(r'(?i)(?:https?://)[^\s/@]+:[^\s/@]+@', 'https://[REDACTED]@', text)
    text = re.sub(r'(?i)(bearer\s+)\S+', r'\1[REDACTED]', text)
    text = re.sub(r'(?i)((?:[\w-]*(?:token|secret|password|api[_-]?key|credential)[\w-]*)[\s\"\x27]*[:=]\s*)[^\s,;]+',
                  r'\1[REDACTED]', text)
    text = re.sub(r'-----BEGIN [^-]*(?:PRIVATE KEY|CERTIFICATE)-----.*', '[REDACTED PEM]', text, flags=re.S)
    return text[:2048]


def error_details(error, runtime=None, env=None):
    details = dict(error_type=type(error).__name__)
    if isinstance(error, OSError):
        details.update(errno=error.errno, error=safe_error_text(error.strerror or type(error).__name__, env))
        filename = error.filename
        # rmtree's callback below provides an absolute path. Do not guess the
        # location of a relative name from older helpers or mock implementations.
        if filename:
            details['path'] = safe_error_text(filename, env)
        if runtime is not None and filename and os.path.isabs(filename):
            path = Path(os.path.abspath(filename))
            if path == runtime or runtime in path.parents:
                for label, target in (('file', path), ('parent', path.parent)):
                    try:
                        st = target.lstat()
                        details[label] = dict(path=safe_error_text(target, env), uid=st.st_uid,
                                              gid=st.st_gid, mode=oct(stat.S_IMODE(st.st_mode)))
                    except OSError:
                        pass
    elif isinstance(error, subprocess.CalledProcessError):
        # Docker inspect stdout/stderr may contain environment secrets.
        details.update(error='Docker ownership inspection failed', returncode=error.returncode)
    elif isinstance(error, (TimeoutError, subprocess.TimeoutExpired)):
        details['error'] = 'Runtime cleanup time budget exhausted'
    else:
        details['error'] = safe_error_text(error, env)
    return details


def retryable(error):
    return (isinstance(error, OSError) and error.errno in {
        errno.EACCES, errno.EPERM, errno.EBUSY, errno.ENOTEMPTY, errno.EIO,
        errno.ETIMEDOUT, errno.ESTALE,
    }) or isinstance(error, subprocess.TimeoutExpired)


@contextlib.contextmanager
def deadline(seconds):
    def expired(_signal, _frame):
        raise TimeoutError('Runtime cleanup time budget exhausted')
    previous = signal.signal(signal.SIGALRM, expired)
    timer = signal.setitimer(signal.ITIMER_REAL, seconds)
    try:
        yield
    finally:
        signal.setitimer(signal.ITIMER_REAL, *timer)
        signal.signal(signal.SIGALRM, previous)


def save(path, value):
    path = Path(path)
    path.parent.mkdir(parents=True, exist_ok=True)
    fd, temporary = tempfile.mkstemp(dir=path.parent)
    try:
        with os.fdopen(fd, 'w') as stream:
            json.dump(value, stream)
            stream.flush()
            os.fsync(stream.fileno())
        os.replace(temporary, path)
    finally:
        if os.path.exists(temporary):
            os.unlink(temporary)


def validate_runtime_root(uid):
    st = RUNTIME_ROOT.lstat()
    mode = stat.S_IMODE(st.st_mode)
    private = st.st_uid == uid and mode == 0o700
    shared = st.st_uid == 0 and mode == 0o1777
    if not stat.S_ISDIR(st.st_mode) or not (private or shared):
        raise RuntimeError('Unsafe benchmark runtime root ownership or permissions')


def private_directory(path, uid):
    path.mkdir(mode=0o700, exist_ok=True)
    st = path.lstat()
    if not stat.S_ISDIR(st.st_mode) or st.st_uid != uid or stat.S_IMODE(st.st_mode) != 0o700:
        raise RuntimeError('Runtime parent must be a private directory owned by the benchmark user')


def create_runtime(registry, run_id, service=None):
    uid = os.getuid()
    RUNTIME_ROOT.mkdir(mode=0o700, exist_ok=True)
    validate_runtime_root(uid)
    if service is None:
        # Compatibility for previously integrated callers/registrations.
        work = Path(tempfile.mkdtemp(prefix=RUNTIME_PREFIX, dir=RUNTIME_ROOT))
    else:
        if not re.fullmatch(r'[a-z0-9][a-z0-9-]{0,63}', service) or not re.fullmatch(r'[A-Za-z0-9][A-Za-z0-9_-]{0,127}', run_id):
            raise RuntimeError('Invalid runtime service or execution identity')
        if os.path.lexists(registry):
            raise RuntimeError('Runtime registration already exists; refusing overwrite')
        user_root = RUNTIME_ROOT / str(uid)
        private_directory(user_root, uid)
        service_root = user_root / service
        private_directory(service_root, uid)
        work = service_root / run_id
        work.mkdir(mode=0o700)  # Never adopt an existing execution directory.
    st = work.lstat()
    record = dict(version=2 if service else 1, uid=uid, run_id=run_id, path=str(work),
                  device=st.st_dev, inode=st.st_ino, token=uuid.uuid4().hex)
    if service:
        record.update(service=service, created_at=datetime.now(timezone.utc).isoformat())
    try:
        save(work / MARKER, record)
        save(registry, record)
    except OSError:
        (work / MARKER).unlink(missing_ok=True)
        work.rmdir()
        raise
    return work


def private_json(path, uid):
    fd = os.open(path, os.O_RDONLY | os.O_NOFOLLOW)
    with os.fdopen(fd) as stream:
        st = os.fstat(stream.fileno())
        if not stat.S_ISREG(st.st_mode) or st.st_uid != uid or st.st_mode & 0o077:
            raise RuntimeError('Invalid cleanup record ownership or permissions')
        return json.load(stream)


def validate(registry, uid, run_id):
    record = private_json(registry, uid)
    if record.get('version') not in (1, 2) or record.get('uid') != uid or record.get('run_id') != run_id:
        raise RuntimeError('Cleanup record does not match the owning run')
    path = Path(record['path'])
    # Classify only after validating the private owning-run registration. Do not
    # inspect, adopt or delete legacy directory contents, even if still present.
    if record['version'] == 1 and path.parent == Path('/tmp') and path.name.startswith(RUNTIME_PREFIX):
        raise LegacyRuntimeSkipped(path)
    if record['version'] == 2:
        service = record.get('service', '')
        if (not re.fullmatch(r'[a-z0-9][a-z0-9-]{0,63}', service) or
                not re.fullmatch(r'[A-Za-z0-9][A-Za-z0-9_-]{0,127}', run_id) or
                path != RUNTIME_ROOT / str(uid) / service / run_id):
            raise RuntimeError('Runtime path does not match registration identity')
        if os.path.lexists(RUNTIME_ROOT):
            validate_runtime_root(uid)
            for parent in (RUNTIME_ROOT / str(uid), path.parent):
                st = parent.lstat()
                if not stat.S_ISDIR(st.st_mode) or st.st_uid != uid or stat.S_IMODE(st.st_mode) != 0o700:
                    raise RuntimeError('Runtime parent identity or permissions changed')
    elif path.parent != RUNTIME_ROOT or not path.name.startswith(RUNTIME_PREFIX):
        raise RuntimeError('Cleanup path is outside the permitted runtime directory')
    elif os.path.lexists(RUNTIME_ROOT):
        validate_runtime_root(uid)
    if not os.path.lexists(path):
        return path
    st = path.lstat()
    if not stat.S_ISDIR(st.st_mode) or st.st_uid != uid or (st.st_dev, st.st_ino) != (record['device'], record['inode']):
        raise RuntimeError('Runtime directory identity changed; refusing removal')
    if private_json(path / MARKER, uid) != record:
        raise RuntimeError('Runtime ownership marker does not match registration')
    return path


def related(first, second):
    return first == second or first in second.parents or second in first.parents


def assert_unused(path, docker_prefix, env=None):
    # Inspect stopped containers too: their bind mounts still have an owner.
    result = subprocess.run([*docker_prefix, 'ps', '-aq'], env=env, check=True,
                            text=True, capture_output=True, timeout=30)
    ids = result.stdout.split()
    for start in range(0, len(ids), 50):
        result = subprocess.run([*docker_prefix, 'inspect', *ids[start:start + 50]],
                                env=env, check=True, text=True, capture_output=True, timeout=30)
        for container in json.loads(result.stdout):
            for mount in container.get('Mounts', []):
                source = mount.get('Source')
                if not source:
                    continue
                # Monitoring commonly observes the entire host. A read-only
                # root bind is separate from a bind of the runtime itself.
                if source == '/' and mount.get('Type') == 'bind' and mount.get('RW') is False:
                    continue
                if related(path, Path(source).resolve()):
                    raise RuntimeError('A container still references this runtime; refusing removal')
    for line in Path('/proc/self/mountinfo').read_text().splitlines():
        mount = line.split()[4]
        for escaped, literal in [('\\040', ' '), ('\\011', '\t'), ('\\134', '\\')]:
            mount = mount.replace(escaped, literal)
        point = Path(mount)
        if point == path or path in point.parents:
            raise RuntimeError('Runtime contains a host mount; refusing removal')


def remove(registry, uid, run_id, docker_prefix, env=None):
    path = validate(registry, uid, run_id)
    if path.exists():
        assert_unused(path, docker_prefix, env)
        validate(registry, uid, run_id)
        if not shutil.rmtree.avoids_symlink_attacks:
            raise RuntimeError('Platform lacks safe symlink-resistant directory removal')
        # Keep the ownership marker until every container-created child is gone,
        # so a permission error remains recoverable by the privileged retry.
        for child in path.iterdir():
            if child.name == MARKER:
                continue
            if child.is_symlink() or not child.is_dir():
                child.unlink()
            else:
                def deletion_error(_function, filename, exc_info):
                    error = exc_info[1]
                    if isinstance(error, OSError):
                        error.filename = os.path.abspath(filename)
                    raise _RemovalFailure(error)
                try:
                    shutil.rmtree(child, onerror=deletion_error)
                except _RemovalFailure as failure:
                    raise failure.error
        (path / MARKER).unlink()
        path.rmdir()
    if os.path.lexists(path):
        raise RuntimeError('Runtime directory still exists after cleanup')


def _cleanup(registry, uid, run_id, docker_prefix, *, env=None, elevate=True):
    receipt = dict(run_id=run_id, status='failed', elevated=False, attempts=[])
    stop_at = time.monotonic() + CLEANUP_SECONDS
    for number in range(1, len(RETRY_DELAYS) + 2):
        started = time.monotonic()
        attempt = dict(number=number, started_at=datetime.now(timezone.utc).isoformat(),
                       elevated=False, status='failed', operation='validate_runtime')
        receipt['attempts'].append(attempt)
        can_retry = False
        path = None
        try:
            path = validate(registry, uid, run_id)
            receipt['path'] = str(path)
            attempt['operation'] = 'remove_runtime'
            try:
                remove(registry, uid, run_id, docker_prefix, env)
            except PermissionError as error:
                attempt['permission_failure'] = error_details(error, path, env)
                receipt['permission_failure'] = attempt['permission_failure']
                if not elevate or os.geteuid() == 0:
                    raise
                receipt['elevated'] = attempt['elevated'] = True
                attempt['operation'] = 'privileged_remove_runtime'
                # Retry only the registered tree; validate ownership and mounts again as root.
                remaining = stop_at - time.monotonic()
                if remaining <= 0:
                    raise TimeoutError('Runtime cleanup time budget exhausted')
                completed = subprocess.run(['sudo', '-n', sys.executable, str(Path(__file__).resolve()),
                                            '--registry', str(registry), '--uid', str(uid), '--run-id', run_id,
                                            '--docker-prefix', json.dumps(docker_prefix), '--remove-only'],
                                           env=env, capture_output=True, text=True, timeout=min(90, remaining))
                attempt['returncode'] = completed.returncode
                if completed.returncode:
                    stderr = safe_error_text(getattr(completed, 'stderr', ''), env)
                    attempt['stderr'] = stderr
                    # --remove-only emits structured metadata, never a traceback.
                    try:
                        detail = json.loads(getattr(completed, 'stdout', '') or '{}')
                    except (ValueError, TypeError):
                        detail = {}
                    if detail.get('version') == 1 and isinstance(detail.get('failure'), dict):
                        attempt['privileged_failure'] = detail['failure']
                        can_retry = detail.get('retryable') is True
                    else:
                        # An unclassified sudo/interpreter failure gets bounded retries.
                        can_retry = not re.search(
                            r'password is required|not allowed|not in the sudoers|authentication failure|'
                            r'no tty present|terminal is required|command not found|can.t open file|permission denied',
                            stderr, re.I)
                    # Redact even structured output in case an older helper prints unsafe values.
                    attempt = safe_error_value(attempt, env)
                    receipt['attempts'][-1] = attempt
                    raise RuntimeError('Privileged runtime cleanup failed; ownership record retained')
                if os.path.lexists(path):
                    raise RuntimeError('Runtime survived privileged cleanup')
            attempt['status'] = receipt['status'] = 'clean'
            receipt.pop('error', None)
        except LegacyRuntimeSkipped as error:
            receipt.update(status='skipped', reason='legacy_runtime_path', path=str(error.path),
                           warning=str(error))
            attempt['status'] = 'skipped'
            print('[PERF] WARNING: ' + str(error) + ': ' + str(error.path), file=sys.stderr)
        except Exception as error:
            attempt['failure'] = error_details(error, path, env)
            if isinstance(error, subprocess.TimeoutExpired):
                stderr = error.stderr or ''
                if isinstance(stderr, bytes):
                    stderr = stderr.decode(errors='replace')
                attempt['stderr'] = safe_error_text(stderr, env)
            receipt['error'] = attempt['failure']['error']
            can_retry = can_retry or retryable(error)
        finally:
            attempt['duration_seconds'] = round(time.monotonic() - started, 3)
            attempt['ended_at'] = datetime.now(timezone.utc).isoformat()
        save(Path(registry).with_name('runtime-cleanup-status.json'), receipt)
        if receipt['status'] == 'clean' or not can_retry or number > len(RETRY_DELAYS):
            break
        delay = RETRY_DELAYS[number - 1]
        if time.monotonic() + delay >= stop_at:
            break
        time.sleep(delay)
    return receipt


def safe_error_value(value, env=None):
    """Redact leaves, keeping JSON syntax and structured diagnostic fields intact."""
    if isinstance(value, dict):
        value = {key: safe_error_value(item, env) for key, item in value.items()}
    elif isinstance(value, list):
        value = [safe_error_value(item, env) for item in value]
    elif isinstance(value, str):
        value = safe_error_text(value, env)
    return value


def cleanup(registry, uid, run_id, docker_prefix, *, env=None, elevate=True):
    # Includes Docker inspection and any privileged retry; bounds filesystem deletion too.
    with deadline(CLEANUP_SECONDS):
        return _cleanup(registry, uid, run_id, docker_prefix, env=env, elevate=elevate)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--registry', required=True)
    parser.add_argument('--uid', required=True, type=int)
    parser.add_argument('--run-id', required=True)
    parser.add_argument('--docker-prefix', required=True)
    parser.add_argument('--remove-only', action='store_true')
    args = parser.parse_args()
    prefix = json.loads(args.docker_prefix)
    if args.remove_only:
        try:
            with deadline(85):
                remove(args.registry, args.uid, args.run_id, prefix)
            return 0
        except LegacyRuntimeSkipped as error:
            print('[PERF] WARNING: ' + str(error) + ': ' + str(error.path), file=sys.stderr)
            print(json.dumps(dict(version=1, status='skipped', reason='legacy_runtime_path',
                                  path=str(error.path), warning=str(error))))
            return 0
        except Exception as error:
            # No traceback: source lines and Docker inspection output can contain secrets.
            print(json.dumps(dict(version=1, failure=error_details(error), retryable=retryable(error))))
            return 1
    receipt = cleanup(args.registry, args.uid, args.run_id, prefix)
    print(json.dumps(receipt))
    return 0 if receipt['status'] in ('clean', 'skipped') else 1


if __name__ == '__main__':
    sys.exit(main())
