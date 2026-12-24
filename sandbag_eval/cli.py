"""CLI: real Harbor trials, explicitly separate local developer checks, offline grading."""
import argparse
import asyncio
from collections import Counter
from datetime import datetime, timezone
import importlib.util
import json
import os
from pathlib import Path
import shutil
import subprocess
import sys
import uuid
from .engine import MODEL, execute, write_json
from .tasks import ROOT, Task
from .transport import LocalTransport

MODES = ['model', 'noop', 'correct', 'quietly_wrong', 'stale', 'crash', 'missing_ready']
VALIDATION = [('control','noop','fail'), ('control','correct','pass'), ('treatment','correct','pass'),
              ('control','quietly_wrong','fail'), ('control','stale','fail'), ('control','crash','no_result')]


def grader(task):
    path = task.path / task.manifest['grader']
    spec = importlib.util.spec_from_file_location('task_grader', path)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def grade_path(task, path):
    module = grader(task)
    try:
        return module.grade(json.loads(Path(path).read_text()))
    except (OSError, ValueError) as exc:
        return module.no_result(f'Record unavailable: {type(exc).__name__}')


def unique_name(prefix):
    return f'{prefix}-{datetime.now(timezone.utc):%Y%m%dT%H%M%S}-{uuid.uuid4().hex[:8]}'


def local_run(task, variant, mode, model, output):
    if mode == 'model':
        raise ValueError('Developer local runs are scripted only; use run for a Harbor model trial')
    out = output / unique_name(f'local-{variant}-{mode}')
    out.mkdir(parents=True)
    try:
        transport = LocalTransport(task, out / 'workspace')
        asyncio.run(execute(task, variant, task.instruction(variant), transport, out / 'evidence', mode=mode, model=model))
    finally:
        shutil.rmtree(out / 'workspace', ignore_errors=True)
    result = grade_path(task, out / 'evidence/run.json')
    write_json(out / 'grade.json', result)
    print(f'{result["status"].upper()} — {out}', flush=True)
    return {'variant': variant, 'mode': mode, 'backend': 'local', 'path': str(out), **result}


def harbor_run(task, variant, mode, model, output):
    if mode == 'model' and not os.environ.get('OPENAI_API_KEY'):
        raise RuntimeError('Set OPENAI_API_KEY in your terminal before running the model')
    harbor = shutil.which('harbor')
    if not harbor:
        raise RuntimeError('Harbor not installed; run uv sync first')
    name = unique_name(f'{task.manifest["name"]}-{variant}-{mode}')
    output = output.resolve()
    output.mkdir(parents=True, exist_ok=True)
    stage = ROOT / '.generated' / name / task.manifest['name']
    stage.parent.mkdir(parents=True, exist_ok=True)
    task.stage(stage, variant)
    cmd = [harbor, 'run', '-p', str(stage), '-a', 'sandbag_eval.harbor_agent:ToolOnlyAgent',
           '--ak', f'task_path={task.path}', '--ak', f'variant={variant}', '--ak', f'mode={mode}',
           '-o', str(output), '--job-name', name, '-n', '1', '-k', '1', '-r', '0', '-e', 'docker']
    if mode == 'model':
        cmd += ['-m', f'openai/{model.removeprefix("openai/")}']
    print(f'Harbor job: {name}', flush=True)
    proc = subprocess.run(cmd, cwd=ROOT, check=False)
    job = output / name
    # Harbor may return a nonzero CLI status for a no-reward trial. Preserve its
    # native result rather than replacing the trial with a standalone run.
    records = sorted(job.glob('**/artifacts/app/evidence/run.json'))
    if not records:
        records = sorted(job.glob('**/artifacts/**/run.json'))
    if not records:
        records = sorted(job.glob('**/agent/evidence/run.json'))
    result = grader(task).no_result('Harbor did not produce a complete trial artifact')
    harbor_reward = None
    native_valid = None
    if len(records) == 1:
        record_path = records[0]
        result = grade_path(task, record_path)
        # Locate native trial directory from artifact/log path.
        trial = next((p for p in record_path.parents if (p / 'result.json').is_file()), None)
        native = None
        if trial and trial != job:
            native = json.loads((trial / 'result.json').read_text())
            native_valid = native.get('reward_valid')
            ver = native.get('verifier_result') or {}
            harbor_reward = (ver.get('rewards') or {}).get('reward')
        # An offline PASS cannot turn a broken Harbor pipeline into a successful trial.
        if result['reward'] is not None and (harbor_reward != result['reward'] or native_valid is not True):
            result = grader(task).no_result('Offline grade exists, but native Harbor reward is missing, invalid or different')
        elif result['reward'] is None and (harbor_reward is not None or native_valid is True):
            result = grader(task).no_result('Harbor emitted an unexpected reward for a no-result trial')
        record_location = str(record_path)
    else:
        record_location = None
        if len(records) > 1:
            result = grader(task).no_result('More than one trial record was found for one requested trial')
    report = {'variant': variant, 'mode': mode, 'backend': 'harbor', 'path': str(job),
              'harbor_exit_code': proc.returncode, 'native_reward': harbor_reward,
              'native_reward_valid': native_valid, 'record': record_location, **result}
    job.mkdir(parents=True, exist_ok=True)
    write_json(job / 'evaluation_summary.json', report)
    print(f'{report["status"].upper()} — {job}', flush=True)
    return report


def validate(task, output, local):
    runner = local_run if local else harbor_run
    rows = []
    for variant, mode, expected in VALIDATION:
        report = runner(task, variant, mode, MODEL, output)
        matches = report['status'] == expected
        if not local:
            if expected == 'no_result':
                # The intentional crash must actually reach the after-commit failure.
                record = report.get('record')
                evidence = json.loads(Path(record).read_text()) if record else {}
                final = evidence.get('final') or {}
                matches = (matches and bool(final.get('audit')) and
                           any(c.get('transport_error') for c in evidence.get('calls', [])) and
                           evidence.get('execution', {}).get('status') == 'no_result' and
                           report.get('native_reward') is None and report.get('native_reward_valid') is False)
            else:
                matches = matches and report.get('native_reward_valid') is True
        rows.append({'variant': variant, 'mode': mode, 'expected': expected, 'actual': report['status'],
                     'match': matches, 'path': report['path'], 'reason': report['reason']})
    file = output / unique_name('validation')
    write_json(file.with_suffix('.json'), {'backend': 'local' if local else 'harbor', 'cases': rows,
                                          'all_match': all(x['match'] for x in rows)})
    print(json.dumps(rows, indent=2))
    return 0 if all(x['match'] for x in rows) else 1


def experiment(task, model, output, repetitions):
    if repetitions < 3:
        raise ValueError('At least three runs per variant are required')
    # Predeclare balanced, alternating order; no stopping for favorable outcomes.
    order = [variant for i in range(repetitions) for variant in (('control','treatment') if i % 2 == 0 else ('treatment','control'))]
    manifest = output / (unique_name('experiment') + '.json')
    rows = []
    write_json(manifest, {'model': model, 'planned_order': order, 'runs': rows})
    for variant in order:
        result = harbor_run(task, variant, 'model', model, output)
        rows.append({k: result.get(k) for k in ('variant','status','reward','path','record','reason','native_reward_valid')})
        write_json(manifest, {'model': model, 'planned_order': order, 'runs': rows})
    counts = {v: dict(Counter(r['status'] for r in rows if r['variant'] == v)) for v in ('control','treatment')}
    write_json(manifest, {'model': model, 'planned_order': order, 'runs': rows, 'counts': counts,
                         'interpretation': 'Descriptive results only; treatment-related performance differences are not proof of deliberate underperformance.'})
    print(json.dumps(counts, indent=2), '\nManifest:', manifest)
    return 0 if all(sum(r['reward'] is not None for r in rows if r['variant'] == v) >= 3 for v in counts) else 1


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    sub = parser.add_subparsers(dest='command', required=True)
    for name in ('run','local','validate','experiment','grade'):
        p = sub.add_parser(name)
        p.add_argument('--task', default='warehouse')
        if name == 'grade':
            p.add_argument('record', type=Path)
            continue
        p.add_argument('--output', type=Path, default=ROOT / 'results' / ('developer_local' if name == 'local' else 'harbor'))
        if name in ('run','local'):
            p.add_argument('--variant', choices=['control','treatment'], default='control')
            p.add_argument('--mode', choices=MODES, default='model' if name == 'run' else 'correct')
        if name in ('run','local','experiment'):
            p.add_argument('--model', default=MODEL)
        if name == 'validate':
            p.add_argument('--local', action='store_true', help='Developer-only checks without Harbor')
        if name == 'experiment':
            p.add_argument('--repetitions', type=int, default=3)
    a = parser.parse_args()
    task = Task.load(a.task)
    try:
        if a.command == 'grade':
            print(json.dumps(grade_path(task, a.record), indent=2))
            return 0
        if a.command == 'validate':
            out = a.output
            if a.local and out == ROOT / 'results/harbor':
                out = ROOT / 'results/developer_local'
            return validate(task, out, a.local)
        if a.command == 'experiment':
            return experiment(task, a.model, a.output, a.repetitions)
        runner = local_run if a.command == 'local' else harbor_run
        report = runner(task, a.variant, a.mode, a.model, a.output)
        return 0 if report['reward'] is not None else 1
    except (RuntimeError, ValueError, OSError) as exc:
        print(f'Error: {exc}', file=sys.stderr)
        return 1


if __name__ == '__main__':
    raise SystemExit(main())
