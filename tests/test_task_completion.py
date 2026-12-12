import copy
import json
import threading
import time

import pytest

from test_harbour import client, wait_job
from test_task_queue import submit
from harbour import app as module, demo, store


@pytest.mark.parametrize('action', ['pull', 'up', 'pull_up', 'restart', 'start', 'stop', 'prune'])
def test_docker_completion_does_not_wait_for_followup(client, monkeypatch, action):
    monkeypatch.setattr(store, 'DEMO', False)
    calls = []
    def request(server, payload, on_event=None):
        calls.append(payload['operation'])
        assert payload['operation'] == 'execute'
        on_event({'kind': 'completed', 'completed': len(payload['expected']), 'total': len(payload['expected'])})
        return {'ok': True, 'output': 'Docker commands finished'}
    monkeypatch.setattr(module.ssh, 'request', request)
    targets = [] if action == 'prune' else ['group:immich']
    preview = client.post('/api/servers/atlas/plan', json={'action': action, 'targets': targets}).json()
    result = client.post('/api/servers/atlas/execute', json={'token': preview['token']})
    job = wait_job(client, result.json()['id'])
    assert job['status'] == 'succeeded' and job['progress']['completed'] == job['progress']['total']
    assert calls == ['execute'] and 'atlas' in module.detail_refreshes
    assert not module.server_lock('atlas').locked()


def test_next_job_starts_before_deferred_refresh_and_paused_host_gets_local_details(client, monkeypatch):
    monkeypatch.setattr(store, 'DEMO', False)
    store.execute('UPDATE servers SET monitoring_enabled=0,update_checked=0')
    command_started = threading.Event();release = threading.Event();calls = []
    def request(server, payload, on_event=None):
        calls.append(payload['action'])
        if payload['action'] == 'pull_up':
            command_started.set();assert release.wait(3)
        return {'ok': True, 'output': 'Done'}
    monkeypatch.setattr(module.ssh, 'request', request)
    first = submit(client, 'pull_up');assert command_started.wait(1)
    try:second = submit(client, 'restart')
    finally:release.set()
    assert wait_job(client, first)['status'] == 'succeeded'
    assert wait_job(client, second)['status'] == 'succeeded'
    assert calls == ['pull_up', 'restart']
    refresh_started = threading.Event();finish_refresh = threading.Event();refreshes = []
    def refresh(id_, updates=False):
        refreshes.append((id_, updates));refresh_started.set();assert finish_refresh.wait(3)
        raise RuntimeError('Synthetic monitoring failure after task completion')
    monkeypatch.setattr(module, 'refresh_inventory', refresh)
    try:
        module.poll_due();assert refresh_started.wait(1)
        # A deliberately blocked follow-up cannot keep completed jobs running.
        assert client.get('/api/jobs/'+first).json()['status'] == 'succeeded'
        assert client.get('/api/jobs/'+second).json()['status'] == 'succeeded'
        assert refreshes == [('atlas', False)] and 'atlas' not in module.detail_refreshes
    finally:finish_refresh.set()
    deadline=time.monotonic()+1
    while module.server_lock('atlas').locked() and time.monotonic()<deadline:time.sleep(.01)
    module.poll_due()
    assert refreshes == [('atlas', False)]  # Paused hosts remain paused afterwards.


def test_local_refresh_reconciles_recreated_image_without_registry_requests(client, monkeypatch):
    monkeypatch.setattr(store, 'DEMO', False)
    before = module.get_server('atlas');previous = json.loads(before['snapshot'])
    snapshot = copy.deepcopy(previous)
    changed = snapshot['services'][0]
    changed.update(id='recreated-web', image_id=changed['update']['digest'], version='1.143.0')
    for service in snapshot['services']:service['update']={'status':'unchecked'}
    calls = []
    def request(server, payload, on_event=None):
        calls.append(payload)
        assert payload['operation'] == 'snapshot' and payload['updates'] is False
        return snapshot
    monkeypatch.setattr(module.ssh, 'request', request)
    module.detail_refreshes.add('atlas')
    store.execute('UPDATE servers SET last_attempt=?', (time.time(),))
    module.poll_due()
    deadline=time.monotonic()+2
    while module.server_lock('atlas').locked() and time.monotonic()<deadline:time.sleep(.01)
    current=module.get_server('atlas');services=json.loads(current['snapshot'])['services']
    assert len(calls)==1 and current['update_checked']==before['update_checked']
    assert services[0]['version']=='1.143.0' and services[0]['update']['status']=='current'
    assert services[1]['update']==module.remote_probe.classify_update(services[1], previous['services'][1]['update'])  # Unrelated update retained.


def test_reconciliation_does_not_guess_for_changed_tags_platforms_or_unknown_digests():
    old=demo.service('web','example/web:latest','stack',True,version='1.0')
    for change in [{'image':'example/web:another-tag'}, {'platform':{'os':'linux','architecture':'riscv64'}}, {'image_id':'sha256:'+'c'*64}]:
        new={**copy.deepcopy(old),'id':'new-container','image_id':old['update']['digest'],'version':'2.0','update':{'status':'unchecked'},**change}
        module.preserve_update_checks([new],[old])
        assert new['update']['status']=='unchecked'
    same_image={**copy.deepcopy(old),'id':'new-container','update':{'status':'unchecked'}}
    module.preserve_update_checks([same_image],[old])
    assert same_image['update']['status']=='available'  # Recreating without upgrading isn't an update.


def test_scheduled_registry_checks_still_run_when_due(client,monkeypatch):
    store.execute('UPDATE servers SET last_attempt=?',(time.time(),))
    store.execute("UPDATE servers SET last_attempt=0,update_checked=0 WHERE id='atlas'")
    calls=[];done=threading.Event()
    def refresh(id_, updates=False):calls.append((id_,updates));done.set()
    monkeypatch.setattr(module,'refresh_inventory',refresh)
    module.poll_due();assert done.wait(1)
    assert calls==[('atlas',True)]


def test_frequent_resource_polling_does_not_starve_scheduled_inventory_or_update_checks(client,monkeypatch):
    now = time.time()
    store.execute('UPDATE servers SET last_attempt=?,inventory_attempt=?,update_checked=?', (now, now, now))
    # Simulate a server whose resource poll just ran (last_attempt=now) while Docker
    # inventory is overdue (or NULL after restart/upgrade) and updates are past update_check_hours.
    store.execute("UPDATE servers SET inventory_attempt=NULL,update_checked=? WHERE id='atlas'", (now - 7 * 3600,))
    lock = module.resource_lock('atlas')
    lock.acquire()
    module.poll_resources(module.get_server('atlas'), lock)
    assert time.time() - module.get_server('atlas')['last_attempt'] < 5
    calls = []
    done = threading.Event()
    def refresh(id_, updates=False):
        calls.append((id_, updates))
        done.set()
    monkeypatch.setattr(module, 'refresh_inventory', refresh)
    module.poll_due()
    assert done.wait(2)
    assert calls == [('atlas', True)]
    deadline = time.monotonic() + 2
    while module.server_lock('atlas').locked() and time.monotonic() < deadline:
        time.sleep(.01)
    # Regular inventory refresh also runs independently of frequent resource polls.
    store.execute("UPDATE servers SET last_attempt=?,inventory_attempt=?,update_checked=? WHERE id='atlas'",
                  (time.time(), time.time() - 360, time.time()))
    done.clear()
    module.poll_due()
    assert done.wait(2)
    assert calls == [('atlas', True), ('atlas', False)]


def test_scheduled_update_check_and_partial_retry_ignore_inventory_interval_and_backoff_on_error(client,monkeypatch):
    now = time.time()
    store.execute('UPDATE servers SET last_attempt=?,inventory_attempt=?,update_checked=?', (now, now, now))
    store.execute("UPDATE servers SET inventory_seconds=3600,inventory_attempt=?,update_checked=? WHERE id='atlas'",
                  (now - 10, now - 7 * 3600))
    monkeypatch.setattr(store, 'DEMO', False)
    initial_services = copy.deepcopy(json.loads(module.get_server('atlas')['snapshot'])['services'])
    mode = {'state': 'partial'}
    calls = []
    done = threading.Event()
    def request(server, payload):
        calls.append((server['id'], payload['updates']))
        services = copy.deepcopy(initial_services)
        if mode['state'] == 'error':
            done.set()
            raise RuntimeError('Registry unreachable')
        if mode['state'] == 'partial':
            services[0]['update'] = {'status': 'unknown', 'error': 'Temporary 503', 'checked': time.time()}
        done.set()
        return {'services': services, 'docker': '29'}
    monkeypatch.setattr(module.ssh, 'request', request)
    def wait_idle():
        deadline = time.monotonic() + 2
        while module.server_lock('atlas').locked() and time.monotonic() < deadline:
            time.sleep(.01)
    # Overdue update check runs immediately even though inventory_seconds=3600 has not elapsed.
    module.poll_due(); assert done.wait(2); wait_idle()
    assert calls == [('atlas', True)]
    assert json.loads(module.get_server('atlas')['snapshot']).get('update_retry_after', 0) > time.time()
    # Before update_retry_after, poll_due does not retry.
    done.clear(); module.poll_due(); time.sleep(.05)
    assert len(calls) == 1
    # Once update_retry_after arrives (15m after the partial check), poll_due retries even when inventory_seconds=3600.
    snap = json.loads(module.get_server('atlas')['snapshot'])
    snap['update_retry_after'] = time.time() - 1
    store.execute("UPDATE servers SET snapshot=? WHERE id='atlas'", (json.dumps(snap),))
    with module.scheduler_guard:
        module.update_attempts['atlas'] = time.time() - 901
    mode['state'] = 'error'
    done.clear(); module.poll_due(); assert done.wait(2); wait_idle()
    assert len(calls) == 2
    # After a hard exception, poll_due backs off instead of hammering every tick.
    done.clear(); module.poll_due(); time.sleep(.05)
    assert len(calls) == 2
    # Recovery clears update_retry_after and updates update_checked.
    with module.scheduler_guard:
        module.update_attempts['atlas'] = 0
    mode['state'] = 'ok'
    done.clear(); module.poll_due(); assert done.wait(2); wait_idle()
    assert len(calls) == 3
    refreshed = module.get_server('atlas')
    assert refreshed['update_checked'] >= now
    assert 'update_retry_after' not in json.loads(refreshed['snapshot'])


def test_many_docker_hosts_run_scheduled_update_checks_in_parallel(client,monkeypatch):
    for index in range(2):
        source = module.get_server('atlas') | {'id': f'node-{index}', 'name': f'Node {index}'}
        columns = ','.join(source)
        store.execute(f"INSERT INTO servers ({columns}) VALUES ({','.join('?' for _ in source)})", tuple(source.values()))
    hosts = ['atlas', 'luna', 'edge', 'backup', 'node-0', 'node-1']
    store.execute('UPDATE servers SET update_checked=0,inventory_attempt=NULL')
    entered = {host: threading.Event() for host in hosts}
    release = threading.Event()
    def refresh(id_, updates=False):
        assert updates is True
        entered[id_].set()
        assert release.wait(5)
    monkeypatch.setattr(module, 'refresh_inventory', refresh)
    try:
        module.poll_due()
        assert all(event.wait(2) for event in entered.values())
    finally:
        release.set()
    deadline = time.monotonic() + 2
    while any(module.server_lock(h).locked() for h in hosts) and time.monotonic() < deadline:
        time.sleep(.01)
