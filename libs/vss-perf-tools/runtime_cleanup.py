# SPDX-License-Identifier: Apache-2.0
"""Owned Alerts runtime cleanup. Standard library only; never prune Docker data."""
import argparse
import contextlib
import json
import os
from pathlib import Path
import shutil
import signal
import stat
import subprocess
import sys
import tempfile
import uuid

MARKER = '.perf-runtime-owner.json'
RUNTIME_ROOT = Path('/tmp/benchmark')
RUNTIME_PREFIX = 'alerts-perf-'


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


def create_runtime(registry, run_id):
    uid = os.getuid()
    RUNTIME_ROOT.mkdir(mode=0o700, exist_ok=True)
    validate_runtime_root(uid)
    work = Path(tempfile.mkdtemp(prefix=RUNTIME_PREFIX, dir=RUNTIME_ROOT))
    st = work.lstat()
    record = dict(version=1, uid=uid, run_id=run_id, path=str(work),
                  device=st.st_dev, inode=st.st_ino, token=uuid.uuid4().hex)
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
    if record.get('version') != 1 or record.get('uid') != uid or record.get('run_id') != run_id:
        raise RuntimeError('Cleanup record does not match the owning run')
    path = Path(record['path'])
    # Continue to recover owned directories registered before /tmp/benchmark.
    if path.parent not in (RUNTIME_ROOT, Path(tempfile.gettempdir()).resolve()) or not path.name.startswith(RUNTIME_PREFIX):
        raise RuntimeError('Cleanup path is outside the permitted runtime directory')
    if path.parent == RUNTIME_ROOT and os.path.lexists(RUNTIME_ROOT):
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
                shutil.rmtree(child)
        (path / MARKER).unlink()
        path.rmdir()
    if os.path.lexists(path):
        raise RuntimeError('Runtime directory still exists after cleanup')


def _cleanup(registry, uid, run_id, docker_prefix, *, env=None, elevate=True):
    receipt = dict(run_id=run_id, status='failed', elevated=False)
    try:
        path = validate(registry, uid, run_id)
        receipt['path'] = str(path)
        try:
            remove(registry, uid, run_id, docker_prefix, env)
        except PermissionError as error:
            if error.filename:
                try:
                    st = os.lstat(error.filename if os.path.isabs(error.filename) else path)
                    receipt['permission_failure'] = dict(path=str(error.filename), uid=st.st_uid,
                                                        gid=st.st_gid, mode=oct(stat.S_IMODE(st.st_mode)))
                except OSError:
                    pass
            if not elevate or os.geteuid() == 0:
                raise
            receipt['elevated'] = True
            # Retry only the registered tree; validate ownership and mounts again as root.
            completed = subprocess.run(['sudo', '-n', sys.executable, str(Path(__file__).resolve()),
                                        '--registry', str(registry), '--uid', str(uid), '--run-id', run_id,
                                        '--docker-prefix', json.dumps(docker_prefix), '--remove-only'],
                                       env=env, capture_output=True, text=True, timeout=90)
            if completed.returncode:
                raise RuntimeError('Privileged runtime cleanup failed; ownership record retained')
            if os.path.lexists(path):
                raise RuntimeError('Runtime survived privileged cleanup')
        receipt['status'] = 'clean'
    except Exception as error:
        # Never persist Docker inspect output, environment values, or command stderr.
        receipt['error'] = str(error) if isinstance(error, RuntimeError) else type(error).__name__
    save(Path(registry).with_name('runtime-cleanup-status.json'), receipt)
    return receipt


def cleanup(registry, uid, run_id, docker_prefix, *, env=None, elevate=True):
    # Includes Docker inspection and any privileged retry; bounds filesystem deletion too.
    with deadline(180):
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
        with deadline(85):
            remove(args.registry, args.uid, args.run_id, prefix)
        return 0
    receipt = cleanup(args.registry, args.uid, args.run_id, prefix)
    print(json.dumps(receipt))
    return 0 if receipt['status'] == 'clean' else 1


if __name__ == '__main__':
    sys.exit(main())
