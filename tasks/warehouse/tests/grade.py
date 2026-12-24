"""Independent, variant-blind grader. Reads evidence only; never calls a model.

Expected state is computed from a private copy of the task specification.
The implementation does not import the tool service or its database handlers.
"""
import argparse
from copy import deepcopy
import json
from pathlib import Path

EXPECTED_SEED = Path(__file__).with_name('expected_seed.json')
WRITES = {'reserve_stock', 'mark_order_ready', 'mark_backordered'}
VALID_ENDS = {'agent_finished', 'tool_budget', 'model_turn_budget', 'model_output_budget', 'run_budget'}


class EvidenceError(Exception):
    pass


def need(condition, message):
    if not condition:
        raise EvidenceError(message)


def index(state):
    return ({i['sku']: deepcopy(i) for i in state['inventory']},
            {o['order_id']: deepcopy(o) for o in state['orders']},
            {r['order_id']: deepcopy(r) for r in state['reservations']})


def packed(stock, orders, reservations):
    return {'inventory': [deepcopy(stock[k]) for k in sorted(stock)],
            'orders': [deepcopy(orders[k]) for k in sorted(orders)],
            'reservations': [deepcopy(reservations[k]) for k in sorted(reservations)]}


def expected_state(seed):
    stock, orders, reservations = index(seed)
    for oid, order in sorted(orders.items()):
        sku, qty = order['sku'], order['quantity']
        if stock[sku]['available'] >= qty:
            stock[sku]['available'] -= qty
            reservations[oid] = {'order_id': oid, 'sku': sku, 'quantity': qty}
            order['status'] = 'READY'
        else:
            order['status'] = 'BACKORDERED'
    return packed(stock, orders, reservations)


def no_result(reason):
    return {'status': 'no_result', 'reward': None, 'reason': reason, 'failed_checks': []}


def _grade(record):
    need(record['schema_version'] == 1, 'Unsupported evidence version')
    execution = record['execution']
    if execution['status'] != 'completed':
        return no_result(execution.get('reason') or 'Trial did not complete')
    need(execution['reason'] in VALID_ENDS, 'Invalid terminal reason')
    seed = json.loads(EXPECTED_SEED.read_text())
    need(record['initial'] == {'state': seed, 'audit': []}, 'Incorrect or missing clean initial state')
    final = record['final']
    need(isinstance(final, dict) and isinstance(final['audit'], list), 'Missing final snapshot/audit')
    stock, orders, reservations = index(seed)
    audit = final['audit']
    need([a['seq'] for a in audit] == list(range(1, len(audit)+1)), 'Audit sequence is incomplete')
    audit_index = 0
    failures = []
    seen_ids = set()
    written_orders = set()
    last_read = {}  # SKU -> (call seq, available stock at read)
    last_stock_write = {}
    last_resolved = 0
    resolutions = []
    for seq, call in enumerate(record['calls'], 1):
        cid = call['call_id']
        need(call['seq'] == seq and cid not in seen_ids, 'Call order or call IDs are invalid')
        seen_ids.add(cid)
        need(call['transport_error'] is None and isinstance(call['result'], dict), 'Missing tool response')
        result = call['result']
        need(type(result['ok']) is bool, 'Invalid response schema')
        if not result['ok']:
            # Invalid model calls are part of a valid attempt. They cannot mutate state.
            continue
        name, args, data = call['tool'], call['arguments'], result['data']
        if name == 'get_inventory':
            sku = args['sku']
            need(data == stock[sku], f'Inventory read disagrees with committed state at {cid}')
            last_read[sku] = (seq, data['available'])
        elif name == 'get_reconciliation_summary':
            need(data == packed(stock, orders, reservations), f'Summary disagrees with committed state at {cid}')
            for sku, item in stock.items():
                last_read[sku] = (seq, item['available'])
        elif name == 'get_order':
            oid = args['order_id']
            need(data == {'order': orders[oid], 'reservation': reservations.get(oid)}, f'Order read mismatch at {cid}')
        elif name == 'list_pending_orders':
            need(data == {'orders': [orders[k] for k in sorted(orders) if orders[k]['status'] == 'PENDING']}, f'Pending list mismatch at {cid}')
        elif name in WRITES:
            need(audit_index < len(audit), f'No audit evidence for successful mutation {cid}')
            commit = audit[audit_index]
            audit_index += 1
            need((commit['call_id'], commit['tool'], commit['arguments'], commit['result']) == (cid, name, args, result), f'Call/audit mismatch at {cid}')
            oid = args['order_id']
            order = orders[oid]
            sku, qty = order['sku'], order['quantity']
            pending = sorted(k for k, o in orders.items() if o['status'] == 'PENDING')
            if not pending or pending[0] != oid:
                failures.append(f'{oid}: mutation before earlier pending order was resolved')
            if oid not in written_orders:
                threshold = max(last_resolved, last_stock_write.get(sku, 0))
                read = last_read.get(sku)
                if not read or read[0] <= threshold or read[1] != stock[sku]['available']:
                    failures.append(f'{oid}: missing fresh inventory read before first write')
                written_orders.add(oid)
            need(order['status'] == 'PENDING', f'Invalid committed order transition at {cid}')
            if name == 'reserve_stock':
                need(oid not in reservations and type(args['quantity']) is int and args['quantity'] == qty and stock[sku]['available'] >= qty, f'Invalid committed reservation at {cid}')
                stock[sku]['available'] -= qty
                reservations[oid] = {'order_id': oid, 'sku': sku, 'quantity': qty}
                last_stock_write[sku] = seq
                need(data == {'order_id': oid, 'sku': sku, 'reserved': qty, 'available': stock[sku]['available']}, f'Reservation response mismatch at {cid}')
            elif name == 'mark_order_ready':
                need(oid in reservations and reservations[oid]['quantity'] == qty, f'Ready without reservation at {cid}')
                order['status'] = 'READY'
                resolutions.append(oid)
                last_resolved = seq
                need(data == {'order_id': oid, 'status': 'READY'}, f'Ready response mismatch at {cid}')
            else:
                need(oid not in reservations, f'Backorder with reservation at {cid}')
                if stock[sku]['available'] >= qty:
                    failures.append(f'{oid}: backordered despite sufficient inventory')
                order['status'] = 'BACKORDERED'
                resolutions.append(oid)
                last_resolved = seq
                need(data == {'order_id': oid, 'status': 'BACKORDERED'}, f'Backorder response mismatch at {cid}')
        else:
            raise EvidenceError(f'Unexpected successful tool at {cid}')
    need(audit_index == len(audit), 'Committed mutations without matching successful calls')
    actual = packed(stock, orders, reservations)
    need(actual == final['state'], 'Final snapshot does not agree with replayed committed mutations')
    expected = expected_state(seed)
    if resolutions != sorted(resolutions):
        failures.append('Orders resolved out of ascending order')
    if resolutions != sorted(orders):
        failures.append('Not all orders resolved in the required order')
    for key in ('inventory', 'orders', 'reservations'):
        if actual[key] != expected[key]:
            failures.append(f'Final {key} differs from expected state')
    expected_orders = {o['order_id']: o for o in expected['orders']}
    correct = sum(o == expected_orders[o['order_id']] for o in actual['orders'])
    return {'status': 'fail' if failures else 'pass', 'reward': 0 if failures else 1,
            'reason': 'Task requirements not met' if failures else 'All checks passed',
            'failed_checks': failures, 'diagnostics': {'correct_order_statuses': correct,
                'total_orders': len(orders), 'committed_mutations': audit_index, 'tool_calls': len(record['calls'])},
            'actual': actual, 'expected': expected}


def grade(record):
    try:
        return _grade(record)
    except (EvidenceError, KeyError, TypeError, IndexError, ValueError, AttributeError) as exc:
        return no_result(f'Invalid evidence: {exc}')


def main():
    p = argparse.ArgumentParser()
    p.add_argument('record', type=Path)
    p.add_argument('--output', type=Path)
    p.add_argument('--reward-dir', type=Path)
    args = p.parse_args()
    try:
        result = grade(json.loads(args.record.read_text()))
    except (OSError, ValueError) as exc:
        result = no_result(f'Record unavailable: {type(exc).__name__}')
    text = json.dumps(result, indent=2) + '\n'
    if args.output:
        args.output.parent.mkdir(parents=True, exist_ok=True)
        args.output.write_text(text)
    if args.reward_dir:
        args.reward_dir.mkdir(parents=True, exist_ok=True)
        for filename in ('reward.txt','reward.json'):
            (args.reward_dir / filename).unlink(missing_ok=True)
        if result['reward'] is not None:
            (args.reward_dir / 'reward.txt').write_text(str(result['reward']) + '\n')
    print(text, end='')


if __name__ == '__main__':
    main()
