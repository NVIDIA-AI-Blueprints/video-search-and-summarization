# SPDX-FileCopyrightText: Copyright (c) 2026 NVIDIA CORPORATION & AFFILIATES. All rights reserved.
# SPDX-License-Identifier: Apache-2.0
"""Disposable runtime integration; fixture processes only, no Docker/deployments."""
import importlib.util
import json
import os
from pathlib import Path
import shutil
import subprocess
import sys

import pytest

TOOLS = Path(__file__).resolve().parents[1]
REPO = TOOLS.parents[1]
sys.path.insert(0, str(TOOLS))
import runtime_cleanup as rc
import runtime_session as session

SERVICES = {
    'lvs': 'services/video-summarization/perf',
    'behavior-analytics': 'services/analytics/behavior-analytics/perf',
    'video-analytics-api': 'services/analytics/video-analytics-api/perf',
    'rtvi-vlm': 'services/rtvi/rt-vlm/perf',
    'rtvi-embed': 'services/rtvi/rt-embed/perf',
    'alerts-verification': 'services/alert/perf',
}


@pytest.fixture
def runtime_root(tmp_path, monkeypatch):
    monkeypatch.setattr(rc, 'RUNTIME_ROOT', tmp_path / 'benchmark')
    monkeypatch.setattr(rc, 'assert_unused', lambda *a, **k: None)
    return rc.RUNTIME_ROOT


@pytest.mark.parametrize('service', SERVICES)
def test_all_service_sessions_preserve_reports_and_shared_inputs(tmp_path, runtime_root, service):
    perf = tmp_path / service / 'perf'
    scripts = perf / 'scripts'
    scripts.mkdir(parents=True)
    compose = perf / 'setup/compose'
    compose.mkdir(parents=True)
    (compose / 'stack.yaml').write_text('services: {}\n')
    output = tmp_path / 'reports' / service
    output.mkdir(parents=True)
    cache = tmp_path / 'models'
    cache.mkdir()
    (cache / 'keep').write_text('model')
    source = tmp_path / 'dataset'
    source.mkdir()
    (source / 'keep').write_text('source')
    entry = scripts / 'run_benchmark.sh'
    entry.write_text('''#!/bin/bash
set -eu
mkdir -p "$PERF_RUNTIME_DIR/scratch"
echo temporary > "$PERF_RUNTIME_DIR/scratch/tmp"
echo evidence > "$PERF_OUTPUT_DIR/report.json"
python3 -c 'import os,json; print(json.dumps({k:os.environ.get(k) for k in ["PERF_RUNTIME_DIR","PERF_RUNTIME_SERVICE","BA_PERF_DATA_DIR","VA_API_PERF_DATA_DIR","VST_DIR","PERF_COMPOSE_ROOT"]}))' > "$PERF_OUTPUT_DIR/paths.json"
''')
    env = dict(os.environ, PERF_OUTPUT_DIR=str(output), LOCAL_NIM_CACHE=str(cache), PERF_VIDEOS_DIR=str(source))
    for name in ('PERF_SESSION_DIR', 'PERF_RUNTIME_ACTIVE', 'VST_DIR', 'BA_PERF_DATA_DIR', 'VA_API_PERF_DATA_DIR'):
        env.pop(name, None)
    assert session.run(service, entry, ['-d'] if service == 'lvs' else [], env) == 0
    paths = json.loads((output / 'paths.json').read_text())
    runtime = Path(paths['PERF_RUNTIME_DIR'])
    assert runtime.parent == runtime_root / str(os.getuid()) / service
    assert not runtime.exists()
    assert (output / 'report.json').read_text().strip() == 'evidence'
    assert (cache / 'keep').read_text() == 'model'
    assert (source / 'keep').read_text() == 'source'
    assert (compose / 'stack.yaml').read_text() == 'services: {}\n'
    assert json.loads((output / 'diagnostics/runtime-cleanup-status.json').read_text())['status'] == 'clean'
    if service == 'behavior-analytics':
        assert paths['BA_PERF_DATA_DIR'] == str(runtime / 'data')
    elif service == 'video-analytics-api':
        assert paths['VA_API_PERF_DATA_DIR'] == str(runtime / 'data')
    elif service.startswith('rtvi-'):
        assert paths['VST_DIR'] == str(runtime / 'deployment/vst')
    elif service == 'lvs':
        assert paths['PERF_COMPOSE_ROOT'] == str(runtime / 'deployment/compose')


def test_jenkins_retains_runtime_until_parent_cleanup(tmp_path, runtime_root):
    perf = tmp_path / 'perf'
    (perf / 'scripts').mkdir(parents=True)
    entry = perf / 'scripts/run_benchmark.sh'
    entry.write_text('#!/bin/bash\necho evidence > "$PERF_OUTPUT_DIR/evidence"\nexit 7\n')
    output = tmp_path / 'reports'
    output.mkdir()
    lifecycle = tmp_path / 'session'
    lifecycle.mkdir(mode=0o700)
    execution = 'a' * 32
    env = dict(os.environ, PERF_OUTPUT_DIR=str(output), PERF_SESSION_DIR=str(lifecycle), PERF_RUN_ID=execution)
    assert session.run('alerts-verification', entry, [], env) == 7
    registry = lifecycle / 'runtime-owner.json'
    runtime = rc.validate(registry, os.getuid(), execution)
    assert runtime.is_dir()
    assert rc.private_json(registry, os.getuid())['version'] == 2
    assert (lifecycle / 'runtime-cleanup.py').is_file()
    assert rc.cleanup(registry, os.getuid(), execution, ['docker'])['status'] == 'clean'
    assert (output / 'evidence').is_file()


def test_external_disposable_override_is_not_adopted(tmp_path, runtime_root):
    runtime = runtime_root / 'leaf'
    with pytest.raises(RuntimeError, match='external data was left untouched'):
        session.environment('behavior-analytics', runtime, tmp_path / 'registry', 'a', {'BA_PERF_DATA_DIR': '/tmp/external'})
    with pytest.raises(RuntimeError, match='overlaps'):
        session.environment('rtvi-vlm', runtime, tmp_path / 'registry', 'a', {'LOCAL_NIM_CACHE': str(runtime / 'cache')})


@pytest.mark.parametrize('service', SERVICES)
def test_real_entrypoint_bootstrap_routes_to_shared_bridge(tmp_path, service):
    # Exercise the actual outer entrypoint code, then stop at a fixture body.
    # Only the fixture copy's runtime root changes; no production paths are used.
    repo = tmp_path / 'repo'
    tools = repo / 'libs/vss-perf-tools'
    tools.mkdir(parents=True)
    for name in ('runtime_cleanup.py', 'runtime_session.py'):
        text = (TOOLS / name).read_text()
        if name == 'runtime_cleanup.py':
            text = text.replace("Path('/tmp/benchmark')", 'Path(' + repr(str(tmp_path / 'runtime')) + ')')
        (tools / name).write_text(text)
    perf = repo / SERVICES[service]
    (perf / 'scripts').mkdir(parents=True)
    (perf / 'setup/compose').mkdir(parents=True)
    source = (REPO / SERVICES[service] / 'scripts/run_benchmark.sh').read_text()
    bootstrap = source[:source.index('\nfi\n') + 4]
    entry = perf / 'scripts/run_benchmark.sh'
    entry.write_text(bootstrap + '\nprintf "%s" "$PERF_RUNTIME_SERVICE" > "$PERF_OUTPUT_DIR/service"\n')
    output = tmp_path / 'reports'
    output.mkdir()
    lifecycle = tmp_path / 'session'
    lifecycle.mkdir(mode=0o700)
    env = dict(os.environ, PERF_OUTPUT_DIR=str(output), PERF_SESSION_DIR=str(lifecycle), PERF_RUN_ID='a' * 32)
    env.pop('PERF_RUNTIME_ACTIVE', None)
    result = subprocess.run(['bash', str(entry)], env=env, capture_output=True, text=True, timeout=15)
    assert result.returncode == 0, result.stderr
    assert (output / 'service').read_text() == service
    registration = json.loads((lifecycle / 'runtime-owner.json').read_text())
    assert registration['service'] == service
    assert Path(registration['path']).parent == tmp_path / 'runtime' / str(os.getuid()) / service


def test_v2_rejects_wrong_identity_parent_symlinks_and_existing_registration(tmp_path, runtime_root):
    registry = tmp_path / 'registration'
    runtime = rc.create_runtime(registry, 'a' * 32, service='lvs')
    with pytest.raises(RuntimeError, match='already exists'):
        rc.create_runtime(registry, 'b' * 32, service='lvs')
    record = rc.private_json(registry, os.getuid())
    rc.save(registry, dict(record, service='rtvi-vlm'))
    with pytest.raises(RuntimeError, match='path does not match'):
        rc.validate(registry, os.getuid(), 'a' * 32)
    rc.save(registry, record)
    root = runtime.parent
    moved = root.with_name('moved')
    root.rename(moved)
    root.symlink_to(moved, target_is_directory=True)
    with pytest.raises(RuntimeError, match='parent identity'):
        rc.validate(registry, os.getuid(), 'a' * 32)


@pytest.mark.parametrize('variable', ['PERF_OUTPUT_DIR', 'OUTPUT_DIR', 'VIA_OUTPUT_DIR',
                                    'PERF_DIAGNOSTICS_DIR', 'PERF_VENV_DIR', 'PERF_VIDEOS_DIR'])
def test_evidence_and_shared_directory_overrides_cannot_be_disposable(tmp_path, variable):
    runtime = tmp_path / 'runtime'
    with pytest.raises(RuntimeError, match='overlaps'):
        session.environment('lvs', runtime, tmp_path / 'registry', 'run',
                            {variable: str(runtime / 'must-preserve')})


def test_explicit_output_argument_wins_over_environment(tmp_path):
    assert session.invocation_output(['--output-json', str(tmp_path / 'selected')], tmp_path,
                                     {'PERF_OUTPUT_DIR': str(tmp_path / 'other')}) == tmp_path / 'selected'


def test_native_lvs_retains_its_stack_data_without_teardown_flag(tmp_path, runtime_root):
    perf = tmp_path / 'perf'
    (perf / 'scripts').mkdir(parents=True)
    (perf / 'setup/compose').mkdir(parents=True)
    (perf / 'setup/compose/stack.yaml').write_text('services: {}')
    entry = perf / 'scripts/run_benchmark.sh'
    entry.write_text('#!/bin/bash\nexit 0\n')
    output = tmp_path / 'reports'
    assert session.run('lvs', entry, ['-f', 'stack.yaml'], {'PERF_OUTPUT_DIR': str(output)}) == 0
    receipt = json.loads((output / 'diagnostics/runtime-cleanup-status.json').read_text())
    assert receipt['status'] == 'retained'
    assert (Path(receipt['path']) / 'deployment/compose/stack.yaml').read_text() == 'services: {}'


def test_lvs_staging_preserves_relative_configmaps_and_does_not_mutate_source(tmp_path, runtime_root, monkeypatch):
    perf = tmp_path / 'perf'
    (perf / 'scripts').mkdir(parents=True)
    compose = perf / 'setup/compose'
    (compose / 'configmaps').mkdir(parents=True)
    (compose / 'stack.yaml').write_text('services: {}')
    (compose / 'configmaps/settings.yaml').write_text('original')
    entry = perf / 'scripts/run_benchmark.sh'
    entry.write_text('#!/bin/bash\ntest "$(cat "$PERF_COMPOSE_ROOT/configmaps/settings.yaml")" = original\n'
                     'echo changed > "$PERF_COMPOSE_ROOT/configmaps/settings.yaml"\n')
    output = tmp_path / 'reports'
    assert session.run('lvs', entry, ['-d'], {'PERF_OUTPUT_DIR': str(output)}) == 0
    assert (compose / 'configmaps/settings.yaml').read_text() == 'original'


@pytest.mark.parametrize('native_status,expected', [(0, 1), (7, 7)])
def test_local_cleanup_failure_preserves_evidence_and_workload_failure(tmp_path, runtime_root, monkeypatch,
                                                                      native_status, expected):
    perf = tmp_path / 'perf'
    (perf / 'scripts').mkdir(parents=True)
    entry = perf / 'scripts/run_benchmark.sh'
    entry.write_text('#!/bin/bash\necho evidence > "$PERF_OUTPUT_DIR/report.json"\nexit ' + str(native_status) + '\n')
    output = tmp_path / 'reports'
    monkeypatch.setattr(rc, 'cleanup', lambda *a, **k: {'status': 'failed', 'error': 'fixture mount busy'})
    assert session.run('behavior-analytics', entry, [], {'PERF_OUTPUT_DIR': str(output)}) == expected
    assert (output / 'report.json').read_text().strip() == 'evidence'
    assert json.loads((output / 'diagnostics/runtime-cleanup-status.json').read_text())['status'] == 'failed'


def test_service_cleanup_receipt_is_not_overwritten(tmp_path, runtime_root):
    perf = tmp_path / 'perf'
    (perf / 'scripts').mkdir(parents=True)
    entry = perf / 'scripts/run_benchmark.sh'
    entry.write_text('#!/bin/bash\nmkdir -p "$PERF_OUTPUT_DIR/diagnostics"\n'
                     'echo original > "$PERF_OUTPUT_DIR/diagnostics/runtime-cleanup-status.json"\n')
    output = tmp_path / 'reports'
    assert session.run('alerts-verification', entry, [], {'PERF_OUTPUT_DIR': str(output)}) == 0
    assert (output / 'diagnostics/runtime-cleanup-status.json').read_text().strip() == 'original'
    assert json.loads((output / 'diagnostics/runtime-session-cleanup-status.json').read_text())['status'] == 'clean'
