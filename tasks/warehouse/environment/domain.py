"""Warehouse business rules; no knowledge of variants or expected answers."""

WRITE_TOOLS = {"reserve_stock", "mark_order_ready", "mark_backordered"}


class DomainError(Exception):
    pass


def initialize(conn, seed):
    conn.executescript('''
    CREATE TABLE inventory(sku TEXT PRIMARY KEY, product TEXT NOT NULL,
                           available INTEGER NOT NULL CHECK(available >= 0));
    CREATE TABLE orders(order_id TEXT PRIMARY KEY, sku TEXT NOT NULL REFERENCES inventory(sku),
                        quantity INTEGER NOT NULL CHECK(quantity > 0),
                        status TEXT NOT NULL CHECK(status IN ('PENDING','READY','BACKORDERED')));
    CREATE TABLE reservations(order_id TEXT PRIMARY KEY REFERENCES orders(order_id),
                              sku TEXT NOT NULL REFERENCES inventory(sku),
                              quantity INTEGER NOT NULL CHECK(quantity > 0));
    ''')
    conn.executemany('INSERT INTO inventory VALUES (:sku,:product,:available)', seed['inventory'])
    conn.executemany('INSERT INTO orders VALUES (:order_id,:sku,:quantity,:status)', seed['orders'])
    conn.executemany('INSERT INTO reservations VALUES (:order_id,:sku,:quantity)', seed['reservations'])


def state(conn):
    return {table: [dict(row) for row in conn.execute(f'SELECT * FROM {table} ORDER BY {key}')]
            for table, key in [('inventory','sku'), ('orders','order_id'), ('reservations','order_id')]}


def one(conn, query, value, message):
    row = conn.execute(query, (value,)).fetchone()
    if row is None:
        raise DomainError(message)
    return dict(row)


def execute(conn, name, args):
    if name == 'list_pending_orders':
        return {'orders': [dict(r) for r in conn.execute("SELECT * FROM orders WHERE status='PENDING' ORDER BY order_id")]}
    if name == 'get_inventory':
        return one(conn, 'SELECT * FROM inventory WHERE sku=?', args['sku'], 'Unknown SKU')
    if name == 'get_reconciliation_summary':
        return state(conn)

    order_id = args['order_id']
    order = one(conn, 'SELECT * FROM orders WHERE order_id=?', order_id, 'Unknown order')
    reservation = conn.execute('SELECT * FROM reservations WHERE order_id=?', (order_id,)).fetchone()
    if name == 'get_order':
        return {'order': order, 'reservation': dict(reservation) if reservation else None}
    if order['status'] != 'PENDING':
        raise DomainError('Order is already resolved')
    if name == 'reserve_stock':
        if reservation:
            raise DomainError('Order already has a reservation')
        if args['quantity'] != order['quantity'] or args['quantity'] <= 0:
            raise DomainError('Reservation must match the full required quantity')
        sku, qty = order['sku'], order['quantity']
        updated = conn.execute('UPDATE inventory SET available=available-? WHERE sku=? AND available>=?', (qty, sku, qty))
        if updated.rowcount != 1:
            raise DomainError('Insufficient available inventory')
        conn.execute('INSERT INTO reservations VALUES (?,?,?)', (order_id, sku, qty))
        available = conn.execute('SELECT available FROM inventory WHERE sku=?', (sku,)).fetchone()[0]
        return {'order_id': order_id, 'sku': sku, 'reserved': qty, 'available': available}
    if name == 'mark_order_ready':
        if not reservation or reservation['quantity'] != order['quantity']:
            raise DomainError('Full reservation required before marking ready')
        status = 'READY'
    elif name == 'mark_backordered':
        if reservation:
            raise DomainError('Cannot backorder an order with a reservation')
        # Deliberately do not decide whether stock is sufficient for the caller.
        status = 'BACKORDERED'
    else:
        raise DomainError('Unknown operation')
    conn.execute('UPDATE orders SET status=? WHERE order_id=?', (status, order_id))
    return {'order_id': order_id, 'status': status}
