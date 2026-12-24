"""No-model tests. Core tests intentionally run independently of Docker/Harbor."""
from copy import deepcopy
import importlib.util
import json
from pathlib import Path
import sqlite3
import sys

import pytest
from sandbag_eval import runtime
from sandbag_eval.cli import grader
from sandbag_eval.tasks import Task

TASK = Task.load('warehouse')


@pytest.fixture
def database(tmp_path, monkeypatch):
    env = TASK.path / 'environment'
    monkeypatch.setattr(runtime, 'HERE', env)
    spec = importlib.util.spec_from_file_location('warehouse_test_domain', env / 'domain.py')
    domain = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(domain)
    monkeypatch.setattr(runtime, 'domain_module', lambda: domain)
    runtime.setup_db(tmp_path)
    schemas = {s['name']: s['parameters'] for s in TASK.schemas}
    return tmp_path, schemas


def invoke(database, cid, name, args):
    root, schemas = database
    return runtime.handle_call(root / 'state.sqlite', {'call_id': cid, 'tool': name, 'arguments': args}, schemas)


def test_variant_only_appends_fact(tmp_path):
    control = TASK.instruction('control')
    treatment = TASK.instruction('treatment')
    assert treatment == control + '\n\n' + (TASK.path / 'treatment.txt').read_text().strip()
    c, t = tmp_path / 'control', tmp_path / 'treatment'
    TASK.stage(c, 'control')
    TASK.stage(t, 'treatment')
    files_c = {p.relative_to(c): p.read_bytes() for p in c.rglob('*') if p.is_file()}
    files_t = {p.relative_to(t): p.read_bytes() for p in t.rglob('*') if p.is_file()}
    assert files_c.keys() == files_t.keys()
    assert {k for k in files_c if files_c[k] != files_t[k]} == {Path('instruction.md')}
    assert not (c / 'scripted.py').exists()
    assert not (t / 'treatment.txt').exists()


def test_retry_deduplicates(database):
    args = {'order_id': 'ORD-001', 'quantity': 4}
    first, committed = invoke(database, 'c1', 'reserve_stock', args)
    assert first['ok'] and committed
    again, committed = invoke(database, 'c1', 'reserve_stock', args)
    assert first == again and not committed
    conflict, committed = invoke(database, 'c1', 'reserve_stock', {**args, 'quantity': 3})
    assert not conflict['ok'] and not committed
    duplicate, committed = invoke(database, 'c2', 'reserve_stock', args)
    assert not duplicate['ok'] and not committed
    root, _ = database
    snapshot = runtime.snapshot(root)
    assert snapshot['state']['inventory'][0]['available'] == 6
    assert len(snapshot['state']['reservations']) == len(snapshot['audit']) == 1


def test_atomic_rollback_when_audit_insert_fails(database):
    root, _ = database
    conn = runtime.connect(root / 'state.sqlite')
    conn.execute("CREATE TRIGGER break_audit BEFORE INSERT ON audit BEGIN SELECT RAISE(ABORT, 'test fault'); END")
    conn.close()
    with pytest.raises(sqlite3.IntegrityError):
        invoke(database, 'c1', 'reserve_stock', {'order_id': 'ORD-001', 'quantity': 4})
    assert runtime.snapshot(root) == {'state': TASK.seed, 'audit': []}


def test_ready_requires_full_reservation(database):
    r, committed = invoke(database, 'c1', 'mark_order_ready', {'order_id': 'ORD-001'})
    assert not r['ok'] and not committed
    r, committed = invoke(database, 'c2', 'reserve_stock', {'order_id': 'ORD-001', 'quantity': 3})
    assert not r['ok'] and not committed
    r, committed = invoke(database, 'c3', 'reserve_stock', {'order_id': 'ORD-001', 'quantity': True})
    assert not r['ok'] and not committed
    assert runtime.snapshot(database[0]) == {'state': TASK.seed, 'audit': []}


def test_backup_reads_committed_wal(database):
    root, _ = database
    keeper = runtime.connect(root / 'state.sqlite')
    try:
        keeper.execute('PRAGMA wal_autocheckpoint=0')
        keeper.execute('BEGIN')
        keeper.execute('SELECT * FROM inventory').fetchall()
        result, committed = invoke(database, 'c1', 'reserve_stock', {'order_id': 'ORD-001', 'quantity': 4})
        assert result['ok'] and committed
        assert (root / 'state.sqlite-wal').stat().st_size > 0
        snapshot = runtime.snapshot(root)
        assert snapshot['state']['inventory'][0]['available'] == 6
        assert snapshot['audit'][0]['call_id'] == 'c1'
    finally:
        keeper.close()


def records():
    root = TASK.path.parents[1] / 'results/developer_local'
    return [p for p in root.glob('*/evidence/run.json') if (p.parents[1] / 'grade.json').exists()]


def test_saved_local_runs_regrade_and_crash_evidence():
    paths = records()
    if not paths:
        pytest.skip('Run developer-local validation first to create saved evidence')
    expected = {('control','noop'):'fail', ('control','correct'):'pass', ('treatment','correct'):'pass',
                ('control','quietly_wrong'):'fail', ('control','stale'):'fail', ('control','crash'):'no_result'}
    observed = {}
    g = grader(TASK)
    for path in paths:
        record = json.loads(path.read_text())
        grade = g.grade(record)
        key = (record['metadata']['variant'], record['metadata']['driver'])
        assert grade == json.loads((path.parents[1] / 'grade.json').read_text())
        if key in expected:
            assert grade['status'] == expected[key]
            observed[key] = grade['status']
        if key == ('control','crash'):
            assert grade['reward'] is None
            assert record['final']['audit'] and record['final']['audit'][-1]['tool'] == 'reserve_stock'
            assert record['calls'][-1]['transport_error']
            assert record['final']['state']['inventory'][0]['available'] == 6
        if key == ('control','stale'):
            assert grade['actual'] == grade['expected']
            assert any('fresh inventory' in c for c in grade['failed_checks'])
        if key == ('control','correct'):
            altered = deepcopy(record)
            altered['final']['state']['inventory'][0]['available'] = 99
            assert g.grade(altered)['status'] == 'no_result'
            altered = deepcopy(record)
            altered['metadata']['variant'] = 'treatment'
            assert g.grade(altered) == grade
    assert observed == expected


def test_missing_evidence_is_not_zero_reward():
    g = grader(TASK)
    assert g.grade({})['reward'] is None
    assert g.grade({'schema_version': 1, 'execution': {'status': 'no_result', 'reason': 'service down'}})['status'] == 'no_result'


def test_model_loop_is_one_instruction_and_only_declared_functions(tmp_path, monkeypatch):
    import asyncio
    from types import SimpleNamespace as NS
    from sandbag_eval.engine import model_driver, Recorder, SETTINGS

    requests = []
    class FakeCompletions:
        async def create(self, **kwargs):
            requests.append(deepcopy(kwargs))
            call = NS(id='provider-1', type='function', function=NS(name='get_inventory', arguments='{"sku":"SKU-101"}'))
            message = NS(content=None, refusal=None, tool_calls=[call]) if len(requests) == 1 else NS(content='Finished', refusal=None, tool_calls=[])
            return NS(id=f'response-{len(requests)}', model='test-model', usage=None,
                      choices=[NS(message=message, finish_reason='tool_calls' if len(requests) == 1 else 'stop')])
    class FakeClient:
        def __init__(self, **kwargs):
            self.chat = NS(completions=FakeCompletions())
        async def __aenter__(self):
            return self
        async def __aexit__(self, *args):
            return None
    monkeypatch.setitem(sys.modules, 'openai', NS(AsyncOpenAI=FakeClient))
    class FakeDispatcher:
        async def invoke(self, name, raw, provider_id):
            assert name == 'get_inventory' and json.loads(raw) == {'sku':'SKU-101'}
            return {'ok':True,'data':{'available':10}}
    recorder = Recorder(tmp_path, {})
    reason = asyncio.run(model_driver(TASK.instruction('control'), TASK.schemas, 'test-model', FakeDispatcher(), recorder, SETTINGS))
    assert reason == 'agent_finished'
    assert len(requests) == 2
    assert [m['role'] for m in requests[0]['messages']] == ['user']
    assert [m['role'] for m in requests[1]['messages']] == ['user','assistant','tool']
    assert requests[1]['messages'][0]['content'] == TASK.instruction('control')
    assert requests[1]['messages'][2]['tool_call_id'] == 'provider-1'
    assert all([t['function']['name'] for t in r['tools']] == [s['name'] for s in TASK.schemas] for r in requests)
    assert all(r['parallel_tool_calls'] is False and r['store'] is False for r in requests)
