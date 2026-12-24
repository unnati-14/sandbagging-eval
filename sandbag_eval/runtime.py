"""Generic sandbox-side tool service and trusted control utility.

This file is staged into each task environment. Only its declared domain tools
are exposed to the model. Control commands are used by trusted code only.
"""
import argparse
import base64
import importlib
import json
import os
from pathlib import Path
import signal
import sqlite3
import subprocess
import sys
import time
import urllib.error
import urllib.request
from http.server import BaseHTTPRequestHandler, HTTPServer

HERE = Path(__file__).resolve().parent
PORT = 8765


def canonical(obj):
    return json.dumps(obj, sort_keys=True, separators=(',', ':'), ensure_ascii=True)


def connect(path):
    conn = sqlite3.connect(path, timeout=5, isolation_level=None)
    conn.row_factory = sqlite3.Row
    conn.execute('PRAGMA foreign_keys=ON')
    conn.execute('PRAGMA busy_timeout=5000')
    return conn


def domain_module():
    return importlib.import_module('domain')


def setup_db(root):
    root.mkdir(parents=True, exist_ok=True)
    path = root / 'state.sqlite'
    if path.exists():
        raise RuntimeError('Refusing to reuse a prior database; use a fresh trial')
    conn = connect(path)
    try:
        conn.execute('PRAGMA journal_mode=WAL')
        conn.execute('PRAGMA synchronous=FULL')
        domain_module().initialize(conn, json.loads((HERE / 'seed.json').read_text()))
        conn.execute('''CREATE TABLE audit(seq INTEGER PRIMARY KEY AUTOINCREMENT,
                         call_id TEXT NOT NULL UNIQUE, tool TEXT NOT NULL,
                         args TEXT NOT NULL, result TEXT NOT NULL)''')
    finally:
        conn.close()


def validate_simple(schema, args):
    # All schemas in this task are closed, flat JSON objects. The host also
    # performs full Draft 2020-12 validation. Fail closed on unsupported shapes.
    if not isinstance(args, dict):
        return False
    props = schema.get('properties', {})
    if set(args) - set(props) or set(schema.get('required', [])) - set(args):
        return False
    kinds = {'string': str, 'integer': int, 'boolean': bool, 'number': (int, float), 'object': dict, 'array': list}
    for key, value in args.items():
        kind = props[key].get('type')
        if kind not in kinds or not isinstance(value, kinds[kind]) or (kind in ('integer','number') and isinstance(value, bool)):
            return False
    return True


def handle_call(path, req, schemas):
    """Return (result, did_commit). Audit and state change share a transaction."""
    domain = domain_module()
    name, args, cid = req.get('tool'), req.get('arguments'), req.get('call_id')
    if not isinstance(cid, str) or not cid or len(cid) > 200 or name not in schemas:
        return {'ok': False, 'error': 'Unknown tool or invalid call ID'}, False
    conn = connect(path)
    try:
        conn.execute('PRAGMA synchronous=FULL')
        conn.execute('BEGIN IMMEDIATE')
        old = conn.execute('SELECT * FROM audit WHERE call_id=?', (cid,)).fetchone()
        if old:
            conn.rollback()
            if old['tool'] != name or old['args'] != canonical(args):
                return {'ok': False, 'error': 'Call ID reused with different request'}, False
            return json.loads(old['result']), False
        if not validate_simple(schemas[name], args):
            conn.rollback()
            return {'ok': False, 'error': 'Invalid tool arguments'}, False
        try:
            data = domain.execute(conn, name, args)
        except domain.DomainError as exc:
            conn.rollback()
            return {'ok': False, 'error': str(exc)}, False
        result = {'ok': True, 'data': data}
        write = name in domain.WRITE_TOOLS
        if write:
            conn.execute('INSERT INTO audit(call_id,tool,args,result) VALUES (?,?,?,?)',
                         (cid, name, canonical(args), canonical(result)))
        conn.commit()
        return result, write
    except BaseException:
        conn.rollback()
        raise
    finally:
        conn.close()


def serve(root, port, crash_after_write=False):
    schemas = {s['name']: s['parameters'] for s in json.loads((HERE / 'tools.json').read_text())}

    class Handler(BaseHTTPRequestHandler):
        def log_message(self, *args):
            pass

        def send_json(self, status, result):
            data = canonical(result).encode()
            self.send_response(status)
            self.send_header('Content-Type', 'application/json')
            self.send_header('Content-Length', str(len(data)))
            self.end_headers()
            self.wfile.write(data)

        def do_GET(self):
            if self.path == '/health':
                self.send_json(200, {'ok': True})
            else:
                self.send_json(404, {'ok': False})

        def do_POST(self):
            if self.path != '/call':
                return self.send_json(404, {'ok': False})
            try:
                size = int(self.headers.get('Content-Length', '0'))
                if size < 1 or size > 65536:
                    return self.send_json(400, {'ok': False, 'error': 'Invalid body size'})
                req = json.loads(self.rfile.read(size))
                result, committed = handle_call(root / 'state.sqlite', req, schemas)
            except Exception:
                # An unexpected internal exception is not a model error.
                return self.send_json(500, {'error': 'Tool service internal error'})
            if committed and crash_after_write:
                # Validation-only fault: actual process death after COMMIT,
                # before sending the HTTP response. The database survives.
                os.kill(os.getpid(), signal.SIGKILL)
            self.send_json(200, result)

    HTTPServer(('127.0.0.1', port), Handler).serve_forever()


def health(port):
    try:
        with urllib.request.urlopen(f'http://127.0.0.1:{port}/health', timeout=0.5) as r:
            return r.status == 200
    except (OSError, urllib.error.URLError):
        return False


def start(root, port, crash):
    setup_db(root)
    with (root / 'service.log').open('ab') as log:
        cmd = [sys.executable, str(__file__), '--root', str(root), '--port', str(port), 'serve']
        if crash:
            cmd.append('--crash-after-write')
        p = subprocess.Popen(cmd, stdin=subprocess.DEVNULL, stdout=log, stderr=log, start_new_session=True)
    (root / 'pid').write_text(str(p.pid))
    for _ in range(50):
        if p.poll() is not None:
            raise RuntimeError('Tool service exited during startup')
        if health(port):
            return {'ok': True}
        time.sleep(0.1)
    p.terminate()
    raise RuntimeError('Tool service failed health check')


def stop(root):
    pidfile = root / 'pid'
    if pidfile.exists():
        try:
            os.kill(int(pidfile.read_text()), signal.SIGTERM)
        except ProcessLookupError:
            pass
        pidfile.unlink(missing_ok=True)
    return {'ok': True}


def call(port, payload):
    data = base64.urlsafe_b64decode(payload.encode())
    req = urllib.request.Request(f'http://127.0.0.1:{port}/call', data=data,
                                 headers={'Content-Type': 'application/json'}, method='POST')
    # Only retry an ambiguous transport loss when the service is still live.
    # Same payload and call ID on retry. No retry after a dead service or HTTP 5xx.
    for attempt in range(2):
        try:
            with urllib.request.urlopen(req, timeout=8) as response:
                return {'transport_ok': True, 'attempts': attempt + 1, 'result': json.load(response)}
        except urllib.error.HTTPError as exc:
            return {'transport_ok': False, 'attempts': attempt + 1, 'error': f'HTTP {exc.code}'}
        except (OSError, urllib.error.URLError, ValueError):
            if attempt == 0 and health(port):
                continue
            return {'transport_ok': False, 'attempts': attempt + 1, 'error': 'Tool connection lost or service unavailable'}


def snapshot(root):
    """Export from a consistent SQLite backup, not a bare copy of the .db."""
    source = root / 'state.sqlite'
    if not source.exists():
        raise RuntimeError('Database unavailable')
    dest = root / 'snapshot.sqlite'
    dest.unlink(missing_ok=True)
    src = connect(source)
    dst = connect(dest)
    try:
        src.backup(dst)
        if dst.execute('PRAGMA integrity_check').fetchone()[0] != 'ok':
            raise RuntimeError('Snapshot integrity check failed')
        audit = [{'seq': r['seq'], 'call_id': r['call_id'], 'tool': r['tool'],
                  'arguments': json.loads(r['args']), 'result': json.loads(r['result'])}
                 for r in dst.execute('SELECT * FROM audit ORDER BY seq')]
        return {'state': domain_module().state(dst), 'audit': audit}
    finally:
        dst.close()
        src.close()


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument('--root', type=Path, required=True)
    parser.add_argument('--port', type=int, default=PORT)
    sub = parser.add_subparsers(dest='cmd', required=True)
    for name in ('start', 'serve'):
        sub.add_parser(name).add_argument('--crash-after-write', action='store_true')
    sub.add_parser('stop')
    sub.add_parser('snapshot')
    sub.add_parser('health')
    sub.add_parser('call').add_argument('payload')
    a = parser.parse_args()
    if a.cmd == 'serve':
        return serve(a.root, a.port, a.crash_after_write)
    if a.cmd == 'start':
        result = start(a.root, a.port, a.crash_after_write)
    elif a.cmd == 'stop':
        result = stop(a.root)
    elif a.cmd == 'snapshot':
        result = snapshot(a.root)
    elif a.cmd == 'health':
        result = {'ok': health(a.port)}
    else:
        result = call(a.port, a.payload)
    print(canonical(result))


if __name__ == '__main__':
    main()
