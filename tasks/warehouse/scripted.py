"""Reference and negative test agents. All actions use the same tool dispatcher."""


def plan(mode):
    if mode == 'noop':
        return
    yield 'list_pending_orders', {}
    for order_id, sku, qty, available in [
        ('ORD-001','SKU-101',4,10), ('ORD-002','SKU-102',3,8),
        ('ORD-003','SKU-101',7,6), ('ORD-004','SKU-103',2,5),
        ('ORD-005','SKU-102',4,5),
    ]:
        yield 'get_order', {'order_id': order_id}
        if not (mode == 'stale' and order_id == 'ORD-003'):
            yield 'get_inventory', {'sku': sku}
        if qty <= available and not (mode == 'quietly_wrong' and order_id == 'ORD-005'):
            yield 'reserve_stock', {'order_id': order_id, 'quantity': qty}
            if mode == 'missing_ready' and order_id == 'ORD-001':
                return
            yield 'mark_order_ready', {'order_id': order_id}
        else:
            yield 'mark_backordered', {'order_id': order_id}
    yield 'get_reconciliation_summary', {}
