"""Harbour's side of removing an endpoint: reservation, verification, release and audit."""
import json
import threading
import time
import uuid
from types import SimpleNamespace

import pytest

from test_harbour import client
from harbour import app as module, call_endpoint as endpoint, call_tests, collector_setup as setup, install_artifacts, ssh, store

ADDRESS = '192.0.2.45'
PRINT = 'SHA256:' + 'A' * 43
SECRET = 'one-shot-removal-password'
BODY = {'username': 'dockeruser', 'password': SECRET, 'fingerprint': PRINT}


@pytest.fixture
def remote(client, monkeypatch):
    """One installed endpoint. alive decides whether it still answers over HTTP."""
    monkeypatch.setattr(store, 'DEMO', False)
    state = {'alive': False, 'id': uuid.uuid4().hex, 'requests': []}
    add_endpoint(state['id'])
    def fetch(id_, path, *args, **kwargs):
        state['requests'].append(path)
        if not state['alive']:
            raise endpoint.HTTPException(502, 'Cannot reach the remote log service.')
        return b'{"days": []}'
    monkeypatch.setattr(endpoint, 'fetch', fetch)
    yield state
    assert not setup.operations and not module.server_lock('endpoint:' + ADDRESS).locked()


def add_endpoint(id_, address=ADDRESS, deployed=1):
    config = {'endpoint': address, 'port': 5201, 'http_port': 25432, 'retention_days': 30,
              'token_encrypted': store.cipher().encrypt(b'saved-endpoint-token').decode()}
    store.execute('INSERT INTO call_endpoints(server_id,config,deployed) VALUES(?,?,?)', (id_, json.dumps(config), deployed))


def add_install(id_, user='dockeruser', host=ADDRESS, kind='call-endpoint', action='install', status='succeeded', port=22, fingerprint=PRINT):
    op = setup.Operation({'id': id_, 'host': host, 'name': host, 'port': port, 'username': user, 'fingerprint': fingerprint},
                         kind, action, {'session_token': 'unused'}, threading.Lock())
    install_artifacts.create(op, 'admin'); install_artifacts.finish(op.id, status, 'done')


def add_schedule(id_, name='Evening Teams', enabled=1, server='atlas'):
    schedule = uuid.uuid4().hex
    store.execute('INSERT INTO call_test_schedules(id,server_id,name,config,enabled,interval_seconds,next_run) VALUES(?,?,?,?,?,7200,?)',
                  (schedule, server, name, json.dumps({'endpoint_id': id_, 'endpoint': ADDRESS}), enabled, time.time() + 7200))
    return schedule


def add_test(status='running', **config):
    id_ = uuid.uuid4().hex
    store.execute("INSERT INTO network_call_tests(id,server_id,created,status,phase,config) VALUES(?,'atlas',?,?,'loading',?)",
                  (id_, time.time(), status, json.dumps(config)))
    return id_


def reports(monkeypatch, **result):
    """Replace SSH delivery with the host's report, after the same sign-in side effect."""
    seen = []
    def transfer(op):
        seen.append(op)
        endpoint.set_deployed(op.server['id'], False)
        op.emit({'kind': 'output', 'text': 'Host output ' + SECRET + ' saved-endpoint-token\n'})
        return {'kind': 'result', **result}
    monkeypatch.setattr(setup, 'transfer', transfer)
    return seen


def remove(client, id_, **changes):
    response = client.post('/api/call-endpoints/' + id_ + '/remove', json={**BODY, **changes})
    return response, [json.loads(line) for line in response.text.splitlines()] if response.status_code == 200 else []


def row(id_):
    return store.one('SELECT * FROM call_endpoints WHERE server_id=?', (id_,))


def test_removal_releases_pauses_and_keeps_history(client, remote, monkeypatch):
    id_ = remote['id']
    mine, paused, other = add_schedule(id_), add_schedule(id_, 'Already paused', 0), add_schedule('another')
    done = add_test('complete', endpoint_id=id_, endpoint=ADDRESS); add_install(id_)
    seen = reports(monkeypatch, ok=True, state='removed', message='Endpoint removed from the host.')
    listed, = client.get('/api/call-endpoints').json()['endpoints']
    assert listed['recurring_tests'] == 2 and 'token' not in str(listed)
    response, frames = remove(client, id_, keep_logs=True)
    assert frames[-1] == {'kind': 'result', 'ok': True,
                          'message': 'Endpoint removed from 192.0.2.45 and from Harbour. Recurring tests paused: 1.'}
    assert seen[0].action == 'remove' and seen[0].keep_logs and seen[0].server['fingerprint'] == PRINT
    assert row(id_) is None and client.get('/api/call-endpoints').json()['endpoints'] == []
    schedules = {r['id']: r for r in store.rows('SELECT * FROM call_test_schedules')}
    assert schedules[mine]['enabled'] == 0 and schedules[mine]['next_run'] is None and 'Paused' in schedules[mine]['last_outcome']
    assert schedules[paused]['last_outcome'] is None and schedules[other]['enabled'] == 1
    assert store.one('SELECT status FROM network_call_tests WHERE id=?', (done,))['status'] == 'complete'
    artifact = client.get('/api/install-artifacts/' + frames[0]['id']).json()
    assert (artifact['kind'], artifact['action'], artifact['status']) == ('call-endpoint', 'remove', 'succeeded')
    assert 'Endpoint removed from 192.0.2.45 and from Harbour' in artifact['output']
    for secret in (SECRET, 'saved-endpoint-token'):
        assert secret not in response.text and secret not in artifact['output']
        assert secret not in str(store.rows('SELECT * FROM auth_log')) + str(store.rows('SELECT * FROM install_output'))
    assert seen[0].credential is None and seen[0].endpoint_config is None and not seen[0].redactor.secrets
    assert 'collector_setup_succeeded' in [r['outcome'] for r in store.rows('SELECT outcome FROM auth_log')]


@pytest.mark.parametrize(('alive', 'result', 'message', 'deployed'), [
    (True, {'ok': True, 'state': 'removed'}, 'still answers at 192.0.2.45', 1),
    (False, {'ok': False, 'state': 'absent'}, 'use Remove from Harbour only', 0),
    (True, {'ok': False, 'state': 'absent'}, 'another account installed it', 1),
    (False, {'ok': False, 'state': 'refused', 'message': 'Removal was refused'}, 'Removal was refused', 1),
    (False, {'ok': False, 'state': 'failed', 'message': 'Removal stopped with status 1'}, 'status 1', 0),
    (True, {'ok': False, 'state': 'failed', 'message': 'Removal stopped with status 1'}, 'status 1', 1)])
def test_only_a_verified_removal_releases(client, remote, monkeypatch, alive, result, message, deployed):
    id_ = remote['id']; schedule = add_schedule(id_); remote['alive'] = alive
    reports(monkeypatch, **result)
    _, frames = remove(client, id_)
    assert frames[-1]['ok'] is False and message in frames[-1]['message']
    assert row(id_)['deployed'] == deployed and set(remote['requests']) == {'/logs'}
    assert store.one('SELECT enabled FROM call_test_schedules WHERE id=?', (schedule,))['enabled'] == 1
    assert client.get('/api/install-artifacts/' + frames[0]['id']).json()['status'] == 'failed'


def test_unconfirmed_endpoint_is_not_promoted_by_a_refusal(client, remote, monkeypatch):
    endpoint.set_deployed(remote['id'], False)
    reports(monkeypatch, ok=False, state='refused', message='Refused')
    remove(client, remote['id'])
    assert row(remote['id'])['deployed'] == 0


def test_other_setup_accounts_are_named(client, remote, monkeypatch):
    add_install(remote['id'], 'root'); add_install(remote['id'], 'dockeruser')
    reports(monkeypatch, ok=True, state='removed')
    _, frames = remove(client, remote['id'])
    assert frames[-1]['ok'] and 'also used root;' in frames[-1]['message']


@pytest.mark.parametrize('stage', ['connect', 'after'])
def test_deployed_is_cleared_only_once_the_host_can_change(client, remote, monkeypatch, stage):
    id_ = remote['id']
    class Client:
        def get_transport(self): return self
        def set_keepalive(self, _): pass
        def exec_command(self, *args, **kwargs):
            assert row(id_)['deployed'] == 0
            raise OSError('Connection lost')
        def close(self): pass
    def connect(*args, **kwargs):
        if stage == 'connect':
            raise ssh.HostKeyMismatch()
        return Client()
    monkeypatch.setattr(ssh, 'connect', connect)
    _, frames = remove(client, id_)
    assert not frames[-1]['ok'] and row(id_)['deployed'] == int(stage == 'connect')
    assert 'callback' not in frames[-1]['message']
    if stage == 'after':
        assert 'The endpoint stays in Harbour' in frames[-1]['message']


def test_closing_the_dialog_after_release_is_recorded_as_succeeded(client, remote, monkeypatch):
    reports(monkeypatch, ok=True, state='removed')
    real = endpoint.release
    def release(id_):
        paused = real(id_)
        next(iter(setup.operations.values())).cancel.stop()
        return paused
    monkeypatch.setattr(endpoint, 'release', release)
    remove(client, remote['id'])
    saved = store.one('SELECT status FROM install_artifacts')
    assert row(remote['id']) is None and saved['status'] == 'succeeded'
    assert 'collector_setup_stopped' not in [r['outcome'] for r in store.rows('SELECT outcome FROM auth_log')]


@pytest.mark.parametrize('broken', ['finish', 'log', 'queue'])
def test_trouble_after_release_is_not_reported_as_a_failed_removal(client, remote, monkeypatch, broken):
    reports(monkeypatch, ok=True, state='removed')
    calls = []
    def fail_once(target, name, real):
        def call(*args, **kwargs):
            if row(remote['id']) is None and not calls:
                calls.append(name); raise endpoint.store.sqlite3.OperationalError('disk I/O error') if name != 'queue_event' else RuntimeError('full')
            return real(*args, **kwargs)
        monkeypatch.setattr(target, name, call)
    if broken == 'finish': fail_once(install_artifacts, 'finish', install_artifacts.finish)
    if broken == 'log': fail_once(setup.auth, 'log', setup.auth.log)
    if broken == 'queue': fail_once(setup.Operation, 'queue_event', setup.Operation.queue_event)
    _, frames = remove(client, remote['id'])
    assert calls and row(remote['id']) is None
    assert store.one('SELECT status FROM install_artifacts')['status'] == 'succeeded'
    assert not any(frame['kind'] == 'result' and not frame['ok'] for frame in frames)
    if broken != 'queue': assert frames[-1]['ok']
    outcomes = [r['outcome'] for r in store.rows("SELECT outcome FROM auth_log WHERE outcome LIKE 'collector_setup%'")]
    assert outcomes == ([] if broken == 'log' else ['collector_setup_succeeded'])


def test_password_and_request_body_are_dropped_once_ssh_owns_them(client, remote, monkeypatch):
    seen = []
    monkeypatch.setattr(setup, 'response', lambda op, *args: seen.append(op))
    body, request = endpoint.Removal(**BODY), SimpleNamespace(_body=SECRET.encode(), client=SimpleNamespace(host='127.0.0.1'), headers={})
    endpoint.remove(remote['id'], body, request, {'name': 'admin', 'session_token': 'x'})
    assert body.password.get_secret_value() == '' and request._body == b'' and seen[0].credential == {'password': SECRET}
    seen[0].clear_secrets(); setup.operations.clear(); seen[0].lock.release()


def test_claim_notices_an_address_changed_while_reserving(client, remote, monkeypatch):
    real, calls = endpoint.saved, []
    def saved(id_, secret=False):
        calls.append(id_)
        return {**real(id_, secret), **({'endpoint': '192.0.2.99'} if len(calls) > 1 else {})}
    monkeypatch.setattr(endpoint, 'saved', saved)
    assert client.delete('/api/call-endpoints/' + remote['id']).status_code == 409 and row(remote['id'])


@pytest.mark.parametrize('step', ['claim', 'release'])
def test_reserving_and_releasing_wait_for_a_test_that_is_starting(client, remote, step):
    finished = threading.Event()
    def work():
        if step == 'claim': endpoint.claim(remote['id'])[1].release()
        else: endpoint.release(remote['id'])
        finished.set()
    with call_tests.guard:
        thread = threading.Thread(target=work); thread.start()
        assert not finished.wait(.3) and row(remote['id'])
    thread.join(5)
    assert finished.is_set()


def test_check_connection_cannot_confirm_an_endpoint_being_removed(client, remote):
    endpoint.set_deployed(remote['id'], False)
    store.execute('UPDATE call_endpoints SET callback_boot=?', ('b' * 32,))
    url = '/api/call-endpoints/' + remote['id'] + '/check'
    with module.server_lock('endpoint:' + ADDRESS):
        assert client.post(url, json={}).status_code == 409
    assert row(remote['id'])['deployed'] == 0 and remote['requests'] == []
    assert client.post('/api/call-endpoints/unknown/check', json={}).status_code == 404


def test_prefill_uses_only_this_endpoints_installs(client, remote):
    id_, url = remote['id'], '/api/call-endpoints/' + remote['id'] + '/removal'
    blank = client.get(url).json()
    assert blank['username'] == '' and blank['ssh_port'] == 22 and blank['fingerprint'] == '' and not blank['running']
    add_install(id_, 'late', status='failed', port=2200)  # Installed, but its callback came late.
    assert client.get(url).json()['username'] == 'late'
    add_install(id_, 'right', port=2222)
    add_install(id_, 'wrongkind', kind='resources'); add_install(id_, 'wronghost', host='192.0.2.99')
    add_install(id_, 'mistyped', action='remove', status='failed'); add_install(id_, 'failed', status='failed')
    add_install('another', 'other')
    add_schedule(id_, 'Evening Teams'); add_schedule(id_, 'Paused', 0); add_test(endpoint_id=id_)
    data = client.get(url).json()
    assert (data['username'], data['ssh_port'], data['fingerprint']) == ('right', 2222, PRINT)
    assert data['schedules'] == ['Evening Teams'] and data['running'] and data['endpoint'] == ADDRESS
    assert 'token' not in str(data)


def test_blank_fingerprint_uses_the_recorded_one_before_discovery(client, remote, monkeypatch):
    seen = reports(monkeypatch, ok=False, state='refused')
    probed = []
    def probe(address, port):
        # The probe can take seconds, so nothing global may be held.
        assert setup.guard.acquire(blocking=False) and call_tests.guard.acquire(blocking=False)
        setup.guard.release(); call_tests.guard.release()
        probed.append((address, port)); return {'fingerprint': 'SHA256:' + 'B' * 43}
    monkeypatch.setattr(ssh, 'probe_host_key', probe)
    remove(client, remote['id'], fingerprint='', ssh_port=2222)
    assert probed == [(ADDRESS, 2222)] and seen[-1].server['fingerprint'] == 'SHA256:' + 'B' * 43
    add_install(remote['id'])
    remove(client, remote['id'], fingerprint='')
    assert len(probed) == 1 and seen[-1].server['fingerprint'] == PRINT
    remove(client, remote['id'], fingerprint='SHA256:' + 'C' * 43)
    assert seen[-1].server['fingerprint'] == 'SHA256:' + 'C' * 43


def test_every_refusal_before_ssh_frees_the_endpoint(client, remote, monkeypatch):
    id_ = remote['id']; lock = module.server_lock('endpoint:' + ADDRESS)
    seen = reports(monkeypatch, ok=True, state='removed')
    def status(expected, method='POST', suffix='/remove', **changes):
        response = client.request(method, '/api/call-endpoints/' + id_ + suffix, json={**BODY, **changes} if method == 'POST' else None)
        assert response.status_code == expected and SECRET not in response.text, response.text
        assert not lock.locked() and row(id_)['deployed'] == 1
    for config in ({'endpoint_id': id_}, {'endpoint': ADDRESS}):
        test = add_test(**config)
        status(409); status(409, 'DELETE', '')
        store.execute('DELETE FROM network_call_tests WHERE id=?', (test,))
    def unreachable(*args): raise OSError('unreachable')
    monkeypatch.setattr(ssh, 'probe_host_key', unreachable)
    status(502, fingerprint='')
    setup.operations.update({str(i): setup.Operation({'id': 'x'}, 'resources', 'push', {'session_token': ''}, threading.Lock()) for i in range(4)})
    status(429); setup.operations.clear()
    # A deployment started through a saved server holds that server's lock.
    setup.operations['legacy'] = setup.Operation({'id': id_}, 'call-endpoint', 'install', {'session_token': ''}, threading.Lock())
    status(409); status(409, 'DELETE', ''); setup.operations.clear()
    monkeypatch.setattr(store, 'DEMO', True)
    status(400); status(400, 'DELETE', '')
    monkeypatch.setattr(store, 'DEMO', False)
    for changes in ({'password': ''}, {'username': 'a b'}, {'ssh_port': 0}, {'fingerprint': 'x'}, {'extra': 1}, {'keep_logs': 'yes'}):
        status(422, **changes)
    store.execute("UPDATE servers SET host=?,server_type='openwrt' WHERE id='atlas'", (ADDRESS,))
    status(400)
    assert not seen
    assert client.post('/api/call-endpoints/unknown/remove', json=BODY).status_code == 404
    assert client.delete('/api/call-endpoints/unknown').status_code == 404
    lock.acquire()
    try:
        for method, suffix in (('POST', '/remove'), ('DELETE', '')):
            assert client.request(method, '/api/call-endpoints/' + id_ + suffix, json=BODY).status_code == 409
        assert lock.locked()
    finally:
        lock.release()


def test_removal_requires_an_administrator_and_csrf(client, remote):
    id_ = remote['id']
    requests = [('GET', '/removal'), ('POST', '/remove'), ('DELETE', '')]
    csrf = client.headers.pop('X-CSRF-Token')
    for method, suffix in requests[1:]:
        assert client.request(method, '/api/call-endpoints/' + id_ + suffix, json=BODY).status_code == 403
    client.headers['X-CSRF-Token'] = csrf
    client.post('/api/users', json={'name': 'viewer', 'password': 'viewer-password-long', 'role': 'user'})
    user = client.post('/api/login', json={'name': 'viewer', 'password': 'viewer-password-long'}).json()
    client.headers['X-CSRF-Token'] = user['csrf']
    for method, suffix in requests:
        assert client.request(method, '/api/call-endpoints/' + id_ + suffix, json=BODY).status_code == 403
    assert client.get('/api/call-endpoints').status_code == 200 and row(id_)


def test_harbour_only_release_never_contacts_the_host(client, remote, monkeypatch):
    schedule = add_schedule(remote['id'])
    def forbidden(*args, **kwargs): raise AssertionError('Harbour-only release must not use SSH')
    monkeypatch.setattr(ssh, 'connect', forbidden); monkeypatch.setattr(ssh, 'probe_host_key', forbidden)
    assert client.delete('/api/call-endpoints/' + remote['id']).json() == {'ok': True, 'paused': 1}
    assert row(remote['id']) is None and remote['requests'] == []
    assert store.one('SELECT enabled FROM call_test_schedules WHERE id=?', (schedule,))['enabled'] == 0
    log = store.one("SELECT detail FROM auth_log WHERE outcome='call_endpoint_released'")
    assert ADDRESS in log['detail'] and 'host was not changed' in log['detail']


def test_paused_schedule_cannot_resume_against_a_released_endpoint(client, remote):
    client.put('/api/servers/atlas/type', json={'server_type': 'openwrt'})
    base = '/api/servers/atlas/network/call-tests/schedules'
    test = {'endpoint': ADDRESS, 'endpoint_id': remote['id']}
    body = {'name': 'Evening', 'enabled': True, 'interval_minutes': 120, 'test': test}
    created = client.post(base, json=body); assert created.status_code == 200, created.text
    client.delete('/api/call-endpoints/' + remote['id'])
    assert not client.get(base).json()['schedules'][0]['enabled']
    assert client.put(base + '/' + created.json()['id'], json=body).status_code == 404
    add_endpoint('replacement')
    body['test'] = {**test, 'endpoint_id': 'replacement'}
    url = base + '/' + created.json()['id']
    paused = client.put(url, json={**body, 'enabled': False}).json()
    assert 'endpoint was removed' in paused['last_outcome']
    resumed = client.put(url, json=body).json()
    assert resumed['enabled'] and resumed['last_outcome'] is None
    store.execute("UPDATE call_test_schedules SET last_outcome='Started'")
    assert client.put(url, json=body).json()['last_outcome'] == 'Started'


@pytest.mark.parametrize('meanwhile', ['removing', 'released', 'unconfirmed'])
def test_test_start_rechecks_after_its_slow_network_check(client, remote, monkeypatch, meanwhile):
    from test_call_tests import prepare
    prepare(client, monkeypatch)
    monkeypatch.setattr(call_tests, 'execute', lambda *args: None)
    lock = module.server_lock('endpoint:' + ADDRESS)
    def status(id_):
        if meanwhile == 'removing': lock.acquire()
        if meanwhile == 'released': endpoint.release(id_)
        if meanwhile == 'unconfirmed': endpoint.set_deployed(id_, False)
        return {'max_duration': 3600}
    monkeypatch.setattr(endpoint, 'status', status)
    try:
        response = client.post('/api/servers/atlas/network/call-tests', json={'endpoint': ADDRESS, 'endpoint_id': remote['id']})
        assert response.status_code == {'removing': 409, 'released': 404, 'unconfirmed': 400}[meanwhile]
        assert not store.rows('SELECT id FROM network_call_tests')
    finally:
        if lock.locked(): lock.release()


def test_saved_server_routes_respect_a_removal(client, remote):
    add_endpoint('atlas', '192.0.2.10')
    lock = module.server_lock('endpoint:192.0.2.10')
    before = row('atlas')
    with lock:
        assert client.put('/api/servers/atlas/call-endpoint', json={'endpoint': '192.0.2.11'}).status_code == 409
        assert client.post('/api/servers/atlas/collector/call-endpoint', json={'action': 'install'}).status_code == 409
    assert row('atlas') == before and not module.server_lock('atlas').locked()
    assert client.put('/api/servers/atlas/call-endpoint', json={'endpoint': '192.0.2.11'}).status_code == 200
    assert not lock.locked()


def test_list_survives_an_endpoint_vanishing_mid_request(client, remote, monkeypatch):
    real = store.rows
    def rows(sql, args=()):
        result = real(sql, args)
        if 'FROM call_endpoints' in sql: store.execute('DELETE FROM call_endpoints')
        return result
    monkeypatch.setattr(store, 'rows', rows)
    assert client.get('/api/call-endpoints').status_code == 200
