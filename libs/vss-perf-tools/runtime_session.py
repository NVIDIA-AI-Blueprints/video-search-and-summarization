#!/usr/bin/env python3
# SPDX-FileCopyrightText: Copyright (c) 2026 NVIDIA CORPORATION & AFFILIATES. All rights reserved.
# SPDX-License-Identifier: Apache-2.0
"""Own a disposable service runtime around an unchanged benchmark entrypoint.

Jenkins performs final directory removal after its owned-resource cleanup. Local
runs use the same helper after service teardown. Reports and caches stay external.
"""
from __future__ import annotations

import argparse
import hashlib
import os
from pathlib import Path
import signal
import shutil
import subprocess
import sys
import uuid

import runtime_cleanup as cleanup


def ensure_external(path, runtime, label):
    path = Path(path).expanduser().resolve()
    if cleanup.related(path, runtime):
        raise RuntimeError(label + ' overlaps disposable runtime; refusing execution')
    return path


def environment(service, runtime, registry, execution, env):
    """Only deployment/data locations change; reports, workload and caches do not."""
    result = dict(env, PERF_RUNTIME_DIR=str(runtime), PERF_RUNTIME_REGISTRY=str(registry),
                  PERF_RUNTIME_EXECUTION_ID=execution, PERF_RUNTIME_SERVICE=service)
    bindings = {}
    if service == 'behavior-analytics':
        bindings = {'BA_PERF_DATA_DIR': runtime / 'data', 'BA_PERF_ALLOWED_ROOT': runtime}
    elif service == 'video-analytics-api':
        bindings = {'VA_API_PERF_DATA_DIR': runtime / 'data', 'VA_API_PERF_ALLOWED_ROOT': runtime}
    elif service in ('rtvi-vlm', 'rtvi-embed'):
        bindings = {'VST_DIR': runtime / 'deployment/vst',
                    'CACHE_CLEANER_PID_FILE': runtime / 'cache-cleaner.pid'}
    for name, path in bindings.items():
        existing = result.get(name)
        if existing and Path(existing).resolve() != path:
            raise RuntimeError(name + ' must use this registered runtime; external data was left untouched')
        result[name] = str(path)
    for name in ('PERF_OUTPUT_DIR', 'PERF_DIAGNOSTICS_DIR', 'LOCAL_NIM_CACHE', 'NGC_MODEL_CACHE',
                 'MODEL_ROOT_DIR', 'PERF_VIDEOS_DIR', 'VST_LOCAL_PACKAGE', 'LVS_VIDEO_DATA_DIR',
                 'ASSET_STORAGE_DIR', 'VIA_LOG_DIR', 'RTVI_LOG_DIR', 'OUTPUT_DIR',
                 'VIA_OUTPUT_DIR', 'PERF_VENV_DIR', 'VENV_DIR'):
        value = result.get(name)
        # Named Docker volumes are persistent too, but are not host filesystem paths.
        if value and (value.startswith('/') or name.endswith('_DIR') or name == 'VST_LOCAL_PACKAGE'):
            ensure_external(value, runtime, name)
    return result


def invocation_output(arguments, perf, env):
    output = env.get('PERF_OUTPUT_DIR')
    if '--output-json' in arguments:
        position = arguments.index('--output-json') + 1
        if position < len(arguments):
            output = arguments[position]
    return Path(output or perf / 'results').expanduser().resolve()


def run(service, entrypoint, arguments, env=None):
    env = dict(os.environ if env is None else env)
    entrypoint = Path(entrypoint).resolve(strict=True)
    perf = entrypoint.parent.parent
    output = invocation_output(arguments, perf, env)
    # Existing provided datasets/caches are never adopted by this runtime.
    execution = env.get('PERF_RUN_ID') if env.get('PERF_SESSION_DIR') else uuid.uuid4().hex
    execution = execution or uuid.uuid4().hex
    if env.get('PERF_SESSION_DIR'):
        session = Path(env['PERF_SESSION_DIR'])
        st = session.lstat()
        if not session.is_dir() or session.is_symlink() or st.st_uid != os.getuid() or st.st_mode & 0o077:
            raise RuntimeError('Invalid private lifecycle session')
    else:
        output.mkdir(parents=True, exist_ok=True)
        # Keep the private registry out of archived diagnostics (it contains a token).
        session = output / '.runtime-registration' / execution
        session.mkdir(parents=True, mode=0o700)
    registry = session / 'runtime-owner.json'
    runtime = cleanup.create_runtime(registry, execution, service=service)
    # Pin the complete stdlib cleanup helper, independently of the checkout.
    helper = session / 'runtime-cleanup.py'
    helper.write_bytes(Path(cleanup.__file__).read_bytes())
    helper.chmod(0o700)
    cleanup.save(session / 'runtime-tool.json', {'sha256': hashlib.sha256(helper.read_bytes()).hexdigest()})
    child = None
    status = 1
    try:
        child_env = environment(service, runtime, registry, execution, env)
        ensure_external(output, runtime, 'Report directory')
        child_env['PERF_RUNTIME_ACTIVE'] = str(entrypoint)
        if service in ('rtvi-vlm', 'rtvi-embed'):
            (runtime / 'deployment/vst').mkdir(parents=True)
        if service == 'lvs':
            compose = runtime / 'deployment/compose'
            compose.parent.mkdir()
            shutil.copytree(perf / 'setup/compose', compose, symlinks=True)
            child_env['PERF_COMPOSE_ROOT'] = str(compose)
        def interrupted(signum, _frame):
            if child is not None:
                try:
                    os.killpg(child.pid, signum)
                    child.wait(timeout=30)
                except ProcessLookupError:
                    pass
                except subprocess.TimeoutExpired:
                    os.killpg(child.pid, signal.SIGKILL)
                    child.wait(timeout=5)
            raise InterruptedError('Benchmark runtime interrupted')
        previous = {sig: signal.signal(sig, interrupted) for sig in (signal.SIGTERM, signal.SIGINT)}
        try:
            child = subprocess.Popen(['bash', str(entrypoint), *arguments], env=child_env, start_new_session=True)
            status = child.wait()
        finally:
            for sig, handler in previous.items():
                signal.signal(sig, handler)
    finally:
        if not env.get('PERF_SESSION_DIR'):
            # A local invocation has no orchestrator to clean registered directories.
            # Do not delete any still-mounted runtime or any unowned container.
            # Native LVS short-option runs intentionally leave the stack up
            # unless -d is supplied. Preserve that interface and its bind data.
            retain = (service == 'lvs' and '-d' not in arguments and
                      not any(arg.startswith('--') for arg in arguments))
            if retain:
                receipt = dict(status='retained', reason='native_stack_retained', path=str(runtime))
                print('[PERF] Native LVS stack/runtime retained: ' + str(runtime), file=sys.stderr)
            else:
                prefix = ['sudo', '-n', 'docker'] if env.get('DOCKER_USE_SUDO', '').lower() not in ('', '0', 'false') else ['docker']
                receipt = cleanup.cleanup(registry, os.getuid(), execution, prefix)
            output.mkdir(parents=True, exist_ok=True)
            receipt_path = output / 'diagnostics/runtime-cleanup-status.json'
            if os.path.lexists(receipt_path):
                # Keep the service's original failure/retry evidence intact.
                receipt_path = output / 'diagnostics/runtime-session-cleanup-status.json'
            cleanup.save(receipt_path, receipt)
            if receipt['status'] not in ('clean', 'retained') and status == 0:
                status = 1
        # Under Jenkins the parent lifecycle guard collects final diagnostics,
        # cleans owned resources and invokes the pinned helper after child exit.
    return status if status >= 0 else 128 - status


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--service', required=True)
    parser.add_argument('--entrypoint', type=Path, required=True)
    parser.add_argument('arguments', nargs=argparse.REMAINDER)
    args = parser.parse_args()
    arguments = args.arguments[1:] if args.arguments[:1] == ['--'] else args.arguments
    try:
        return run(args.service, args.entrypoint, arguments)
    except Exception as error:
        print('[PERF] Runtime integration failed: ' + cleanup.safe_error_text(error), file=sys.stderr)
        return 1


if __name__ == '__main__':
    raise SystemExit(main())
