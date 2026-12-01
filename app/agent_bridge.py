#!/usr/bin/env python
# -*- coding: utf-8 -*-
"""
WebAUM Agent Bridge — local REST bridge between an agent and the WebAUM
mixer page (http://localhost:8080/webaum_mixer.html).

Design:
  - Binds 127.0.0.1:8091 ONLY (loopback; not reachable from the network).
  - The mixer page polls GET /api/poll about once a second, executes any
    queued commands against its own UI, and posts results + a fresh state
    snapshot to POST /api/report.
  - An agent queues commands with POST /api/cmd and reads results via
    GET /api/cmd/<id>, or reads the latest page state via GET /api/state.
  - Every request needs the shared token in header X-Agent-Token.
    The token lives in agent_token.txt next to this script (mode 600).
  - CORS is opened only for the mixer origin http://localhost:8080.

Python 2.7 standard library only (also runs on Python 3 for testing).
Stop it by killing the process (pkill -f agent_bridge.py).
"""
from __future__ import print_function

import json
import os
import sys
import threading
import time

try:  # Python 2.7
    from BaseHTTPServer import BaseHTTPRequestHandler, HTTPServer
    from SocketServer import ThreadingMixIn
except ImportError:  # Python 3
    from http.server import BaseHTTPRequestHandler, HTTPServer
    from socketserver import ThreadingMixIn

BASE_DIR = os.path.dirname(os.path.abspath(__file__))
TOKEN_FILE = os.path.join(BASE_DIR, 'agent_token.txt')
HOST = '127.0.0.1'
PORT = 8091
ALLOWED_ORIGIN = 'http://localhost:8080'

# Stream logging (added 2026-11-26): the mixer page's streamlog module
# posts sampled audio-path state (levels, engine, translator, backing)
# to POST /api/log; lines land in logs/stream-YYYY-MM-DD.jsonl next to
# this script. Retention: 14 days, pruned on the first write of a day.
LOG_DIR = os.path.join(BASE_DIR, 'logs')
LOG_RETENTION_DAYS = 14
_log_state = {'day': None}
_log_lock = threading.Lock()


def _append_stream_log(lines):
    if not isinstance(lines, list):
        return 0
    lines = lines[:500]
    now = time.localtime()
    day = time.strftime('%Y-%m-%d', now)
    with _log_lock:
        if not os.path.isdir(LOG_DIR):
            os.makedirs(LOG_DIR)
        if _log_state['day'] != day:
            _log_state['day'] = day
            cutoff = time.time() - LOG_RETENTION_DAYS * 86400
            for name in os.listdir(LOG_DIR):
                if name.startswith('stream-') and name.endswith('.jsonl'):
                    try:
                        p = os.path.join(LOG_DIR, name)
                        if os.path.getmtime(p) < cutoff:
                            os.remove(p)
                    except OSError:
                        pass
        path = os.path.join(LOG_DIR, 'stream-%s.jsonl' % day)
        written = 0
        with open(path, 'a') as fh:
            for line in lines:
                try:
                    fh.write((json.dumps(line, ensure_ascii=False) + '\n').encode('utf-8'))
                    written += 1
                except Exception:
                    pass
        return written


def load_token():
    with open(TOKEN_FILE, 'r') as fh:
        return fh.read().strip()


TOKEN = load_token()

_lock = threading.Lock()
_commands = {}   # id -> dict(id, cmd, args, status, result, error, created, updated)
_queue = []      # ids waiting to be picked up by the page
_last_state = {'state': None, 'updated_at': 0.0}
_counter = [0]


def _prune_locked():
    """Drop finished commands older than 10 minutes."""
    now = time.time()
    for cid in list(_commands.keys()):
        c = _commands[cid]
        if c['status'] in ('done', 'error') and now - c['updated'] > 600:
            del _commands[cid]


class Handler(BaseHTTPRequestHandler):
    protocol_version = 'HTTP/1.1'

    def log_message(self, fmt, *args):
        pass  # quiet; the nohup log stays clean

    # -- helpers ---------------------------------------------------------
    def _cors(self):
        self.send_header('Access-Control-Allow-Origin', ALLOWED_ORIGIN)
        self.send_header('Access-Control-Allow-Methods', 'GET, POST, OPTIONS')
        self.send_header('Access-Control-Allow-Headers',
                         'X-Agent-Token, Content-Type')

    def _send_json(self, code, obj):
        body = json.dumps(obj)
        if not isinstance(body, bytes):
            body = body.encode('utf-8')
        self.send_response(code)
        self.send_header('Content-Type', 'application/json; charset=utf-8')
        self.send_header('Content-Length', str(len(body)))
        self._cors()
        self.end_headers()
        self.wfile.write(body)

    def _auth_ok(self):
        return self.headers.get('X-Agent-Token') == TOKEN

    def _read_json(self):
        length = int(self.headers.get('Content-Length') or 0)
        raw = self.rfile.read(length) if length > 0 else b''
        if not raw:
            return {}
        if not isinstance(raw, str):
            raw = raw.decode('utf-8')
        return json.loads(raw)

    # -- verbs -----------------------------------------------------------
    def do_OPTIONS(self):
        self.send_response(204)
        self.send_header('Content-Length', '0')
        self._cors()
        self.end_headers()

    def do_GET(self):
        if not self._auth_ok():
            return self._send_json(401, {'ok': False, 'error': 'bad token'})
        path = self.path.split('?')[0]

        if path == '/api/state':
            with _lock:
                st = dict(_last_state)
            connected = bool(st['updated_at']) and \
                (time.time() - st['updated_at'] < 4)
            return self._send_json(200, {
                'ok': True,
                'page_connected': connected,
                'updated_at': st['updated_at'],
                'state': st['state'],
            })

        if path == '/api/poll':
            with _lock:
                ids = list(_queue)
                del _queue[:]
                cmds = []
                for cid in ids:
                    c = _commands.get(cid)
                    if not c:
                        continue
                    c['status'] = 'sent'
                    c['updated'] = time.time()
                    cmds.append({'id': c['id'], 'cmd': c['cmd'],
                                 'args': c['args']})
            return self._send_json(200, {'ok': True, 'commands': cmds})

        if path.startswith('/api/cmd/'):
            cid = path[len('/api/cmd/'):]
            with _lock:
                c = _commands.get(cid)
                snapshot = dict(c) if c else None
            if snapshot is None:
                return self._send_json(404, {'ok': False,
                                             'error': 'no such command'})
            return self._send_json(200, {'ok': True, 'command': snapshot})

        return self._send_json(404, {'ok': False, 'error': 'not found'})

    def do_POST(self):
        if not self._auth_ok():
            return self._send_json(401, {'ok': False, 'error': 'bad token'})
        path = self.path.split('?')[0]
        try:
            payload = self._read_json()
        except Exception as exc:
            return self._send_json(400, {'ok': False,
                                         'error': 'bad json: %s' % exc})

        if path == '/api/cmd':
            cmd = payload.get('cmd')
            args = payload.get('args') or {}
            if not cmd:
                return self._send_json(400, {'ok': False,
                                             'error': 'cmd required'})
            with _lock:
                _prune_locked()
                _counter[0] += 1
                cid = 'c%d' % _counter[0]
                _commands[cid] = {
                    'id': cid, 'cmd': cmd, 'args': args, 'status': 'queued',
                    'result': None, 'error': None,
                    'created': time.time(), 'updated': time.time(),
                }
                _queue.append(cid)
            return self._send_json(200, {'ok': True, 'id': cid})

        if path == '/api/log':
            written = _append_stream_log(payload.get('lines'))
            return self._send_json(200, {'ok': True, 'written': written})

        if path == '/api/report':
            results = payload.get('results') or []
            with _lock:
                if 'state' in payload:
                    _last_state['state'] = payload.get('state')
                    _last_state['updated_at'] = time.time()
                for r in results:
                    c = _commands.get(r.get('id'))
                    if not c:
                        continue
                    c['status'] = 'done' if r.get('ok') else 'error'
                    c['result'] = r.get('data')
                    c['error'] = r.get('error')
                    c['updated'] = time.time()
            return self._send_json(200, {'ok': True})

        return self._send_json(404, {'ok': False, 'error': 'not found'})


class Server(ThreadingMixIn, HTTPServer):
    daemon_threads = True
    allow_reuse_address = True


if __name__ == '__main__':
    server = Server((HOST, PORT), Handler)
    sys.stderr.write('webaum agent bridge listening on http://%s:%d\n'
                     % (HOST, PORT))
    sys.stderr.flush()
    try:
        server.serve_forever()
    except KeyboardInterrupt:
        pass
