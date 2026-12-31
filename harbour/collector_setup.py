"""Short-lived, administrator-only setup streams, independent of polling SSH."""
import asyncio
import hashlib
import json
import logging
import queue
import secrets
import shlex
import sqlite3
import threading
import time
from pathlib import Path
from typing import Literal

import paramiko
from fastapi import APIRouter, Depends, HTTPException, Request
from fastapi.responses import StreamingResponse
from pydantic import BaseModel, ConfigDict, Field, SecretStr, field_validator

from . import auth, collector_bundle, install_artifacts, logins, ssh, store

router = APIRouter()
operations = {}
guard = threading.RLock()
MAX_OUTPUT = 1_000_000


class SetupInput(BaseModel):
    model_config = ConfigDict(extra='forbid')
    action: Literal['push', 'extract', 'install']


class PasswordInput(BaseModel):
    model_config = ConfigDict(extra='forbid')
    prompt: str = Field(min_length=1, max_length=64)
    password: SecretStr = Field(min_length=1, max_length=1024)

    @field_validator('password')
    @classmethod
    def one_line(cls, value):
        if any(c in value.get_secret_value() for c in '\n\r\x00'):
            raise ValueError('The sudo password must be a single line')
        return value


class Operation:
    def __init__(self, server, kind, action, user, lock, credential=None, endpoint_config=None):
        self.id = secrets.token_urlsafe(24)
        self.server, self.kind, self.action = server, kind, action
        self.session, self.lock = user['session_token'], lock
        self.cancel = ssh.Cancellation()
        self.events, self.replies = queue.Queue(maxsize=512), queue.Queue(maxsize=1)
        self.prompt = None
        self.state_lock = threading.Lock()
        self.done = threading.Event()
        self.started = False
        self.deadline = time.monotonic() + 900
        self.ephemeral = credential is not None
        self.credential = credential
        self.endpoint_config = endpoint_config
        self.keep_logs, self.was_deployed = False, False  # Endpoint removal only.
        self.released = None  # Final message once Harbour has released the endpoint.
        self.artifact = False
        self.redactor = install_artifacts.Redactor()
        self.redactor.add((credential or {}).get('password'))
        for key in ('token', 'callback_token'):
            self.redactor.add((endpoint_config or {}).get(key))

    def clear_secrets(self):
        if self.credential is not None:
            self.credential.clear()
        self.credential = None
        self.endpoint_config = None

    def emit(self, event):
        self.cancel.check()
        if event['kind'] == 'output':
            event = {'kind': 'output', 'text': self.redactor.feed(event['text'])}
            if not event['text']:
                return
            if self.artifact:
                install_artifacts.append(self.id, event['text'])
        elif event['kind'] == 'result':
            self.flush_output()
            event = {**event, 'message': self.redactor.feed(event.get('message', ''), final=True)}
            if self.artifact:
                install_artifacts.finish(self.id, 'succeeded' if event.get('ok') else 'failed', event['message'])
        elif event['kind'] == 'password' and self.artifact:
            install_artifacts.append(self.id, '\nWaiting for one-shot sudo authentication. Password omitted.\n')
        self.queue_event(event)

    def queue_event(self, event):
        try:
            self.events.put_nowait(event)
        except queue.Full:
            self.cancel.stop()
            raise RuntimeError('Progress reader is too slow') from None

    def flush_output(self):
        tail = self.redactor.feed('', final=True)
        if tail:
            if self.artifact:
                try:
                    install_artifacts.append(self.id, tail)
                except RuntimeError as exc:
                    if not str(exc).startswith('Setup output exceeded its limit'):
                        raise
                    tail = '\nOutput limit reached; final partial output omitted.\n'
            if not self.cancel.is_set():
                self.queue_event({'kind': 'output', 'text': tail})

    def finish(self, status, message):
        if self.artifact:
            self.flush_output()
            install_artifacts.finish(self.id, status, message)

    def password(self):
        if self.kind == 'call-endpoint':
            raise RuntimeError('Docker deployment does not use sudo')
        with self.state_lock:
            self.prompt = secrets.token_hex(16)
            prompt = self.prompt
        self.emit({'kind': 'password', 'prompt': prompt,
                   'message': 'Sudo needs a password on ' + self.server['name'] + '. It is used once and is not saved.'})
        deadline = min(self.deadline, time.monotonic() + 120)
        try:
            while time.monotonic() < deadline:
                self.cancel.check()
                try:
                    password = self.replies.get(timeout=.1)
                    self.redactor.add(password)
                    return password
                except queue.Empty:
                    pass
            raise TimeoutError('Sudo password prompt timed out')
        finally:
            with self.state_lock:
                self.prompt = None


def transfer(op):
    """Always open a fresh pinned client; never borrow ResourceSession or its lock."""
    server, client = op.server, None
    data = collector_bundle.build(op.kind)
    prefix, installer, files = collector_bundle.BUNDLES[op.kind]
    config = {'kind': op.kind, 'action': op.action, 'prefix': prefix, 'installer': installer, 'files': files,
              'reader': server['username'], 'interval': server.get('record_seconds') or 60,
              'size': len(data), 'sha256': hashlib.sha256(data).hexdigest()}
    if op.artifact:
        store.execute('UPDATE install_artifacts SET bundle_sha256=? WHERE id=?', (config['sha256'], op.id))
    if op.kind == 'call-endpoint':
        from . import call_endpoint
        config['endpoint'] = op.endpoint_config or call_endpoint.saved(server['id'], secret=True)
        config['keep_logs'] = op.keep_logs
        for key in ('token', 'callback_token'):
            op.redactor.add(config['endpoint'].get(key))
    credential = None
    try:
        credential = (op.credential if op.ephemeral else
                      {'password': store.cipher().decrypt(server['password_encrypted'].encode()).decode()}
                      if server.get('auth_method') == 'password' else {'pkey': ssh.stored_key(server['key_id'])})
        op.redactor.add(credential.get('password'))
        op.emit({'kind': 'output', 'text': 'Opening a separate SSH connection…\n'})
        client = ssh.connect(server, cancel=op.cancel, **credential)
        credential.clear()
        client.get_transport().set_keepalive(20)
        if op.action == 'remove':
            # From here the remote state can change, so tests stop choosing this
            # endpoint. A failed sign-in never reaches this point.
            call_endpoint.set_deployed(server['id'], False)
        source = Path(__file__).with_name('remote_collector_setup.py').read_bytes()
        bootstrap = "import sys;exec(compile(sys.stdin.buffer.read(%d),'<harbour-setup>','exec'))" % len(source)
        command = '/bin/sh -c ' + shlex.quote(ssh.REMOTE_ENV + '\nexec python3 -u -c ' + shlex.quote(bootstrap))
        stdin, stdout, _ = client.exec_command(command, timeout=15)
        channel = stdout.channel
        stdin.write(source)
        stdin.write((json.dumps(config) + '\n').encode())
        stdin.write(data); stdin.flush()
        pending, received, result = bytearray(), 0, None
        checked = 0
        while time.monotonic() < op.deadline:
            op.cancel.check()
            if not op.ephemeral and time.monotonic() - checked >= 1:
                current = store.one('SELECT * FROM servers WHERE id=?', (server['id'],))
                if not current or logins.connection_signature(current) != logins.connection_signature(server):
                    raise ssh.Cancelled('Host connection changed')
                checked = time.monotonic()
            if channel.recv_ready():
                chunk = channel.recv(16384); received += len(chunk); pending.extend(chunk)
                if received > MAX_OUTPUT:
                    raise RuntimeError('Setup output exceeded its limit')
                while b'\n' in pending:
                    line, _, rest = pending.partition(b'\n'); pending = bytearray(rest)
                    event = json.loads(line)
                    if event.get('kind') == 'password':
                        password = op.password()
                        current = store.one('SELECT * FROM servers WHERE id=?', (server['id'],))
                        if not current or logins.connection_signature(current) != logins.connection_signature(server):
                            raise ssh.Cancelled('Host connection changed')
                        stdin.write(json.dumps({'password': password}) + '\n'); stdin.flush()
                        del password
                    elif event.get('kind') == 'result':
                        result = event
                    elif event.get('kind') in ('output', 'progress'):
                        op.emit(event)
                    else:
                        raise RuntimeError('Invalid setup response')
            if channel.recv_stderr_ready():
                # Bootstrap/SSH errors are deliberately not surfaced verbatim.
                received += len(channel.recv_stderr(16384))
                if received > MAX_OUTPUT:
                    raise RuntimeError('Setup output exceeded its limit')
            if channel.exit_status_ready() and not channel.recv_ready() and not channel.recv_stderr_ready():
                code = channel.recv_exit_status()
                if pending.strip() or not result:
                    raise RuntimeError('Setup ended without a result')
                if code and result.get('ok'):
                    raise RuntimeError('Setup process failed')
                return result
            time.sleep(.02)
        raise TimeoutError('Setup timed out')
    finally:
        if credential is not None:
            credential.clear()
        op.clear_secrets()
        if client:
            client.close()
        op.cancel.unbind()


def report_release(op, username, address, result):
    """Record and send a finished removal.

    The endpoint is already gone from Harbour. A storage or delivery problem from
    here on, or a dialog closed meanwhile, must not turn that into a failure.
    """
    op.released = result['message']
    for step in (lambda: op.finish('succeeded', op.released),
                 lambda: auth.log(username, address, 'collector_setup_succeeded',
                                  op.server['id'] + ' · ' + op.kind + ' · ' + op.action + ' · install:' + op.id),
                 lambda: op.queue_event(result)):
        try:
            step()
        except Exception:
            logging.getLogger(__name__).exception('Endpoint released, but its removal could not be fully recorded')


def worker(op, username, address):
    try:
        result = transfer(op)
        if op.kind == 'call-endpoint' and op.action == 'remove':
            from . import call_endpoint
            result = call_endpoint.finish_removal(op, result)
            if result['ok']:
                return report_release(op, username, address, result)
        elif op.kind == 'call-endpoint' and result.get('ok'):
            if op.ephemeral:
                from . import call_endpoint
                op.emit({'kind': 'output', 'text': 'Docker started. Waiting for its startup confirmation and checking HTTP access…\n'})
                call_endpoint.confirm(op.server['id'], op.cancel)
                result = {'kind': 'result', 'ok': True, 'endpoint_id': op.server['id'],
                          'message': 'Endpoint confirmed and reachable. Choose a profile to start the test.'}
            else:
                store.execute('UPDATE call_endpoints SET deployed=1 WHERE server_id=?', (op.server['id'],))
        op.emit(result)
        auth.log(username, address, 'collector_setup_succeeded' if result.get('ok') else 'collector_setup_failed',
                 op.server['id'] + ' · ' + op.kind + ' · ' + op.action + ' · install:' + op.id)
    except Exception as exc:
        message = ('Host fingerprint mismatch. Verify the server identity before retrying.' if isinstance(exc, ssh.HostKeyMismatch)
                   else 'SSH sign-in failed. Check the username and password.' if isinstance(exc, paramiko.AuthenticationException)
                   else exc.detail if op.ephemeral and isinstance(exc, HTTPException)
                   else 'Endpoint removal stopped. Check SSH, Python 3.9+ and Docker access, then retry. The endpoint stays in Harbour. No sudo is used.' if op.action == 'remove'
                   else 'Endpoint setup stopped. Check SSH, Python 3.9+, Docker access and the callback address. No sudo is used.' if op.ephemeral
                   else 'Setup or its sudo prompt timed out. Check the host before retrying; completed steps are retained.' if isinstance(exc, TimeoutError)
                   else 'Setup stopped. Check SSH access, Python 3.9+, and the host service before retrying; completed steps are retained.')
        if isinstance(exc, RuntimeError) and str(exc).startswith('Setup output exceeded its limit'):
            message = 'Setup output exceeded its limit. Earlier output is retained; remote state is unconfirmed.'
        if isinstance(exc, sqlite3.Error):
            message = 'Setup stopped because Harbour could not save its Install artifact. Check local storage; remote state is unconfirmed.'
        if not op.cancel.is_set():
            try:
                op.emit({'kind': 'result', 'ok': False, 'message': message})
            except sqlite3.Error:
                # Report storage failure without pretending an audit write worked.
                op.queue_event({'kind': 'result', 'ok': False, 'message': message})
            except Exception:
                pass
        auth.log(username, address, 'collector_setup_stopped', op.server['id'] + ' · ' + op.kind + ' · ' + op.action + ' · install:' + op.id)
    finally:
        try:
            if op.released:
                op.finish('succeeded', op.released)  # No effect unless the first attempt failed.
            op.finish('stopped' if op.cancel.is_set() else 'failed',
                      'Setup stopped. Completed steps remain on the host; remote state is unconfirmed.'
                      if op.cancel.is_set() else 'Setup ended without a saved result. Check the host before retrying.')
        except sqlite3.Error:
            pass  # Previously committed chunks survive; startup marks the unfinished artifact interrupted.
        finally:
            op.clear_secrets()
            op.redactor.clear()
            with op.state_lock:
                op.prompt = None
                while not op.replies.empty():
                    op.replies.get_nowait()
            op.done.set()
            op.lock.release()
            with guard:
                operations.pop(op.id, None)


def close_all():
    with guard:
        active = list(operations.values())
    for op in active:
        op.cancel.stop()
    deadline = time.monotonic() + 20
    for op in active:
        op.done.wait(max(0, deadline - time.monotonic()))


class SetupResponse(StreamingResponse):
    """Release reservations even if the client leaves before body iteration."""
    def __init__(self, op, content):
        self.op = op
        super().__init__(content, media_type='application/x-ndjson',
                         headers={'Cache-Control': 'no-store', 'X-Accel-Buffering': 'no'})

    async def __call__(self, scope, receive, send):
        try:
            await super().__call__(scope, receive, send)
        finally:
            self.op.cancel.stop()
            if not self.op.started:
                try:
                    self.op.finish('stopped', 'Connection closed before setup started. No remote command was run.')
                finally:
                    self.op.clear_secrets()
                    self.op.redactor.clear()
                    self.op.lock.release()
                    self.op.done.set()
                    with guard:
                        operations.pop(self.op.id, None)


@router.post('/api/servers/{id_}/collector/{kind}')
def start(id_: str, kind: Literal['resources', 'logins', 'call-endpoint'], body: SetupInput, request: Request, user=Depends(auth.admin)):
    from .app import get_server, server_lock
    if get_server(id_)['server_type'] == 'openwrt':
        raise HTTPException(400, 'OpenWRT is read-only. Router collector installation is disabled.')
    if store.DEMO:
        raise HTTPException(400, 'Collector push and installation are disabled in demo mode')
    if kind == 'call-endpoint':
        from . import call_endpoint
        if body.action != 'install':
            raise HTTPException(400, 'Choose Install for the remote call endpoint')
        call_endpoint.saved(id_)
    lock = server_lock(id_)
    with guard:
        if len(operations) >= 4:
            raise HTTPException(429, 'Collector setup is busy. Try again shortly.')
        if kind == 'call-endpoint' and call_endpoint.changing(call_endpoint.saved(id_)['endpoint']):
            raise HTTPException(409, 'Wait for the current operation on this endpoint to finish')
        if not lock.acquire(blocking=False):
            raise HTTPException(409, 'Wait for the current host operation to finish')
        try:
            server = get_server(id_)
            if server['server_type'] == 'openwrt':
                raise HTTPException(400, 'OpenWRT is read-only. Router collector installation is disabled.')
            op = Operation(server, kind, body.action, user, lock)
            address = auth.client_ip(request)
            operations[op.id] = op
        except BaseException:
            lock.release()
            raise

    return response(op, request, user, address)


def response(op, request, user, address):
    try:
        install_artifacts.create(op, user['name'])
        op.artifact = True
    except Exception:
        op.clear_secrets()
        op.redactor.clear()
        op.lock.release()
        with guard:
            operations.pop(op.id, None)
        raise HTTPException(503, 'Could not create the Install artifact. No deployment was started.') from None
    async def stream():
        try:
            yield json.dumps({'kind': 'started', 'id': op.id}) + '\n'
            thread = threading.Thread(target=worker, args=(op, user['name'], address), daemon=True)
            thread.start(); op.started = True
            checked = time.monotonic()
            while not op.done.is_set() or not op.events.empty():
                if await request.is_disconnected():
                    break
                if time.monotonic() - checked >= 5:
                    # Revoked/expired sessions must not keep privileged work alive.
                    auth.admin(auth.authenticated(request))
                    checked = time.monotonic()
                    yield json.dumps({'kind': 'heartbeat'}) + '\n'
                try:
                    event = op.events.get_nowait()
                except queue.Empty:
                    await asyncio.sleep(.05)
                    continue
                yield json.dumps(event) + '\n'
        finally:
            op.cancel.stop()

    return SetupResponse(op, stream())


def owned(id_, user):
    with guard:
        op = operations.get(id_)
    if not op or op.session != user['session_token']:
        raise HTTPException(404, 'Setup operation not found')
    return op


@router.post('/api/collector-operations/{id_}/password')
def password(id_: str, body: PasswordInput, user=Depends(auth.admin)):
    op = owned(id_, user)
    with op.state_lock:
        if not op.prompt or not secrets.compare_digest(op.prompt, body.prompt):
            raise HTTPException(409, 'That sudo prompt has ended')
        op.replies.put_nowait(body.password.get_secret_value())
        op.prompt = None  # Each challenge can be answered only once.
    return {'ok': True}


@router.post('/api/collector-operations/{id_}/cancel')
def cancel(id_: str, user=Depends(auth.admin)):
    owned(id_, user).cancel.stop()
    return {'ok': True}
