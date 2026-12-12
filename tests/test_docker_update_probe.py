"""Exercise the probe sent to the Docker host, with no daemon or registry required."""
import copy
import json
import sqlite3

import pytest

from harbour import docker_updates, remote_probe as probe, store


def digest(char):
    return 'sha256:' + char * 64


def manifest(arch='arm64', variant=None, config='b', image='c'):
    platform = {'os': 'linux', 'architecture': arch}
    if variant:
        platform['variant'] = variant
    return {'Descriptor': {'digest': digest(image), 'platform': platform},
            'OCIManifest': {'config': {'digest': digest(config)}}}


@pytest.mark.parametrize('local,remote', [('v8', None), (None, 'v8')])
def test_arm64_default_variant_in_both_directions(local, remote):
    platform = {'os': 'linux', 'architecture': 'arm64', 'variant': local}
    images = [manifest(variant='v9', config='d'), manifest(arch='amd64', config='e'), manifest(variant=remote)]
    assert probe.remote_image_identity(images, platform)['digest'] == digest('b')
    assert probe.remote_image_identity(images[:-1], platform) is None
    assert probe.remote_image_identity(images + [manifest(variant=remote, config='f')], platform) is None


@pytest.mark.parametrize('image_id,kind,expected', [
    ('c', None, 'current'), ('b', None, 'current'), ('a', None, 'unverified'),
    ('a', 'index', 'unverified'), ('a', 'manifest', 'available'), ('a', 'config', 'available'),
])
def test_registry_and_running_digest_types(image_id, kind, expected):
    svc = {'image_id': digest(image_id), 'image_id_kind': kind}
    candidate = {'status': 'available', 'digest': digest('b'), 'manifest_digest': digest('c')}
    assert probe.classify_update(svc, candidate)['status'] == expected


def test_inspection_records_which_digests_are_comparable():
    image = {'Id': digest('a'), 'RepoDigests': ['example/app@'+digest('b')]}
    assert probe.image_id_kind(image, digest('a')) == 'config'
    image['RepoDigests'] = ['example/app@'+digest('a')]
    assert probe.image_id_kind(image, digest('a')) is None
    for kind in ('manifest', 'index'):
        image['Descriptor'] = {'mediaType': f'application/vnd.oci.image.{kind}.v1+json', 'digest': digest('a')}
        assert probe.image_id_kind(image, digest('a')) == kind
        assert probe.image_id_kind(image, digest('b')) is None
    assert probe.image_id_kind({}, digest('a')) is None


def test_absent_version_still_detects_an_image_change(monkeypatch):
    service = {'image': 'example/app:stable', 'image_id': digest('a'), 'image_id_kind': 'config',
               'platform': {'os': 'linux', 'architecture': 'arm64', 'variant': 'v8'}}
    def run(argv, **kw):
        if argv[1] == 'manifest':
            return json.dumps([manifest()])
        assert argv[1:4] == ['buildx', 'imagetools', 'inspect']
        raise RuntimeError('Buildx unavailable')
    monkeypatch.setattr(probe, 'run', run)
    assert probe.check_updates([service])[0]['update']['status'] == 'available'
    service['image_id'] = digest('b')
    assert probe.check_updates([service])[0]['update']['status'] == 'current'


@pytest.mark.parametrize('failed_phase,error,expected_calls,ok', [
    ('pull', 'tls handshake timeout', ['pull', 'pull', 'up'], True),
    ('pull', 'manifest unknown', ['pull'], False),
    ('up', 'connection reset by peer', ['pull', 'up'], False),
])
def test_combined_execution_retries_only_transient_pulls(monkeypatch, failed_phase, error, expected_calls, ok):
    service = {'id': '1', 'name': 'pull', 'project': 'pull', 'working_dir': '/app',
               'config_files': ['/app/compose.yaml']}
    services, targets = [service], ['group:pull']
    monkeypatch.setattr(probe, 'inventory', lambda: services)
    monkeypatch.setattr(probe.time, 'sleep', lambda seconds: None)
    calls = []
    def run(argv, emit, *, timeout, cwd):
        phase = 'up' if argv[-2:] == ['up', '-d'] else 'pull'
        calls.append(phase)
        assert cwd == '/app' and timeout == (1800 if phase == 'pull' else 300)
        if phase == failed_phase and calls.count(phase) == 1:
            raise RuntimeError(error)
        return 'completed'
    monkeypatch.setattr(probe, 'run_stream', run)
    commands = probe.plan(services, 'pull_up', targets)
    assert commands == probe.plan(services, 'pull', targets) + probe.plan(services, 'up', targets)
    events = []
    result = probe.handle(dict(operation='execute', action='pull_up', targets=targets, expected=commands), events.append)
    assert calls == expected_calls and result['ok'] is ok
    if not ok:
        assert f'({failed_phase} · pull)' in result['output']
        assert ('Apply did not start' in result['output']) == (failed_phase == 'pull')


def test_persistent_transient_pull_stops_after_one_retry(monkeypatch):
    calls = []
    def fail(argv, **kw):
        calls.append(argv)
        raise RuntimeError('unexpected EOF')
    monkeypatch.setattr(probe, 'run', fail)
    monkeypatch.setattr(probe.time, 'sleep', lambda _: None)
    with pytest.raises(RuntimeError, match='unexpected EOF'):
        probe.execute_docker_step({'argv': ['docker', 'pull', 'image'], 'cwd': None}, 'pull', None)
    assert len(calls) == 2


@pytest.mark.parametrize('platform,expected', [({}, 'unknown'), ({'os': 'linux', 'architecture': 'amd64'}, 'unknown'),
                                               ({'os': 'linux', 'architecture': 'arm64'}, 'available')])
def test_single_manifest_without_platform_needs_proof(monkeypatch, platform, expected):
    raw = manifest()
    del raw['Descriptor']['platform']
    service = {'image': 'sample:latest', 'platform': {'os': 'linux', 'architecture': 'arm64'},
               'image_id_kind': 'config', 'image_id': digest('a')}
    monkeypatch.setattr(probe, 'run', lambda argv, **kw: json.dumps(raw if argv[1] == 'manifest' else platform))
    assert probe.check_updates([service])[0]['update']['status'] == expected
    service['image_id'] = digest('b')
    assert probe.check_updates([service])[0]['update']['status'] == 'current'


def checked_service(name):
    return dict(id=name, container=name, name=name, project=None, image=name+':latest', image_id=digest('a'),
                image_id_kind='config', platform={'architecture': 'arm64', 'os': 'linux'},
                update=dict(status='available', checked=1, digest=digest('b'), manifest_digest=digest('c')))


@pytest.mark.parametrize('status,field', [('unknown', 'error'), ('unverified', 'reason')])
def test_partial_scan_retains_candidate_and_error_until_recovery(status, field):
    previous = [checked_service('cache'), checked_service('web')]
    snapshot = {'services': previous}
    fresh = copy.deepcopy(previous)
    fresh[0]['update'] = {'status': status, field: 'Registry unreadable', 'checked': 3}
    fresh[1]['update'].update(status='current', digest=digest('a'), checked=3)
    failures = docker_updates.merge_inventory(snapshot, fresh, True, [], 3)
    assert failures == ['cache: Registry unreadable']
    assert snapshot['update_retry_after'] == 903
    cached = fresh[0]['update']
    assert (cached['status'], cached['digest'], cached['checked'], cached['last_attempt'], cached['error']) == (
        'available', digest('b'), 1, 3, 'Registry unreadable')
    assert fresh[1]['update']['status'] == 'current'
    inventory = copy.deepcopy(fresh)
    for s in inventory:
        s['update'] = {'status': 'unchecked'}
    docker_updates.merge_inventory(snapshot, inventory, False, [], 4)
    assert inventory[0]['update'] == cached
    recovered = copy.deepcopy(inventory)
    recovered[0]['update'] = {'status': 'current', 'digest': digest('a'), 'checked': 5}
    assert not docker_updates.merge_inventory(snapshot, recovered, True, [], 5)
    assert 'update_retry_after' not in snapshot and 'error' not in recovered[0]['update']


def test_preview_probe_only_checks_selected_targets_and_reports_recreation(monkeypatch):
    services = [checked_service('one'), checked_service('two')]
    for s in services:
        s['update'] = {'status': 'unchecked'}
    monkeypatch.setattr(probe, 'inventory', lambda: services)
    called = []
    def run(argv, **kw):
        if argv[1] == 'version':
            return '29'
        called.append(argv[-1])
        return json.dumps([manifest()] if argv[1] == 'manifest' else {})
    monkeypatch.setattr(probe, 'run', run)
    result = probe.handle({'operation':'snapshot','updates':True,'resources':False,'update_targets':['two','gone']})
    assert called[0] == 'two:latest' and 'one:latest' not in called
    snapshot = {'services':[checked_service('one')], 'update_retry_after': 100}
    assert docker_updates.merge_inventory(snapshot, result['services'], True, ['two','gone'], 30) == [
        'gone: Target changed before the check.']
    assert snapshot['services'][0]['update']['checked'] == 1
    assert snapshot['update_retry_after'] == 100


def test_budget_finishes_a_scan_round_across_multiple_platforms(monkeypatch):
    services = [checked_service(name) for name in ['one', 'two', 'three']]
    for s in services:
        s.update(image='shared:latest', image_id=digest('b'))
        s['update'] = {'status':'unchecked'}
    services[1]['platform']['architecture'] = 'amd64'
    services[2]['image'] = 'other:latest'
    ticks, lookups = [0], []
    monkeypatch.setattr(probe.time, 'monotonic', lambda: ticks[0])
    monkeypatch.setattr(probe, 'inventory', lambda: copy.deepcopy(services))
    def run(argv, timeout=30):
        if argv[1] == 'version':
            return '29'
        assert 0 < timeout <= 45
        ticks[0] += 720
        lookups.append(argv[-1])
        return json.dumps([manifest(), manifest('amd64', image='f')])
    monkeypatch.setattr(probe, 'run', run)
    snapshot = {}
    for i in range(3):
        result = probe.handle(dict(operation='snapshot', updates=True, resources=False,
                                   examined_containers=snapshot.get('update_examined', [])))
        failures = docker_updates.merge_inventory(snapshot, result['services'], True, [], ticks[0])
        assert len(failures) == 2-i
        assert all(s['update']['status'] == 'current' for s in snapshot['services'][:i+1])
    assert lookups == ['shared:latest', 'shared:latest', 'other:latest']
    assert 'update_examined' not in snapshot and 'update_retry_after' not in snapshot


def test_legacy_dismissal_moves_to_the_checked_platform_manifest():
    db = sqlite3.connect(':memory:')
    db.executescript('CREATE TABLE settings (key PRIMARY KEY,value); CREATE TABLE servers (id,snapshot);'
                     'CREATE TABLE dismissals (user_id,server_id,service_id,digest, UNIQUE(user_id,server_id,service_id,digest));')
    service = checked_service('web')
    service['image_manifest_digest'] = digest('e')
    db.execute('INSERT INTO servers VALUES (?,?)', ('op5',json.dumps({'services':[service]})))
    db.execute('INSERT INTO dismissals VALUES (1,?,?,?)', ('op5','web',digest('b')))
    store.migrate_image_dismissals(db)
    store.migrate_image_dismissals(db)
    assert db.execute('SELECT digest FROM dismissals').fetchall() == [(store.image_dismissal_digest(service),)]
    service['update']['manifest_digest'] = digest('f')
    assert db.execute('SELECT 1 FROM dismissals WHERE digest=?', (store.image_dismissal_digest(service),)).fetchone() is None


def test_local_image_skips_registry_calls_and_is_not_a_failure(monkeypatch):
    c_local = {'Id': 'loc', 'Name': '/harbour-harbour-1', 'Image': digest('a'),
               'Config': {'Image': 'harbour-harbour', 'Labels': {}}, 'NetworkSettings': {},
               'State': {'Status': 'running'}, 'HostConfig': {}}
    c_remote = {'Id': 'rem', 'Name': '/nextcloud-app-1', 'Image': digest('b'),
                'Config': {'Image': 'nextcloud', 'Labels': {}}, 'NetworkSettings': {},
                'State': {'Status': 'running'}, 'HostConfig': {}}
    def run(argv, **kw):
        if argv[1] == 'ps':
            return 'loc\nrem'
        if argv[1] == 'inspect':
            return json.dumps([c_local, c_remote])
        if argv[3] == digest('a'):
            return json.dumps([{'Id': digest('a'), 'Os': 'linux', 'Architecture': 'arm64', 'RepoDigests': []}])
        return json.dumps([{'Id': digest('b'), 'Os': 'linux', 'Architecture': 'arm64',
                            'RepoDigests': ['nextcloud@' + digest('e')]}])
    monkeypatch.setattr(probe, 'run', run)
    services = probe.inventory()
    local_svc = next(s for s in services if s['id'] == 'loc')
    remote_svc = next(s for s in services if s['id'] == 'rem')
    assert local_svc['local_image'] is True and local_svc['repo_digests'] == []
    assert remote_svc['local_image'] is False and remote_svc['repo_digests'] == [digest('e')]
    monkeypatch.setattr(probe, 'run', lambda *a, **kw: pytest.fail('Local image must not run manifest inspect'))
    monkeypatch.setattr(probe, 'registry_head_digest', lambda *a, **kw: pytest.fail('Local image must not query registry'))
    probe.check_updates([local_svc])
    assert local_svc['update']['status'] == 'local'
    snapshot = {'services': [], 'update_retry_after': 999}
    assert docker_updates.merge_inventory(snapshot, [local_svc], True, [], 100) == []
    assert 'update_retry_after' not in snapshot


def test_head_check_skips_manifest_get_for_unchanged_and_cached_updates(monkeypatch):
    svc = checked_service('web')
    svc.update(image='nextcloud', repo_digests=[digest('d')], update={'status': 'unchecked'})
    # Fast-path 1: HEAD digest matches local repo_digests -> 0 manifest GET calls.
    monkeypatch.setattr(probe, 'registry_head_digest', lambda image, timeout=15: ('ok', digest('d')))
    monkeypatch.setattr(probe, 'run', lambda *a, **kw: pytest.fail('Unchanged image must not call manifest GET'))
    probe.check_updates([svc])
    assert svc['update']['status'] == 'current' and svc['update']['index_digest'] == digest('d')
    # New remote tag digest -> 1 manifest GET, saves index_digest.
    manifest_calls = []
    def run(argv, **kw):
        manifest_calls.append(argv)
        if argv[1] == 'manifest':
            return json.dumps([manifest()])
        return json.dumps({'config': {'Labels': {'org.opencontainers.image.version': '2.1.0'}}})
    monkeypatch.setattr(probe, 'registry_head_digest', lambda image, timeout=15: ('ok', digest('f')))
    monkeypatch.setattr(probe, 'run', run)
    probe.check_updates([svc])
    assert svc['update']['status'] == 'available' and svc['update']['index_digest'] == digest('f')
    assert len(manifest_calls) == 2
    # Fast-path 2: Next check sees same HEAD digest -> reuses known_updates with 0 manifest GET calls.
    known_key = json.dumps([svc['image'], svc['platform']], sort_keys=True)
    known = {known_key: {k: svc['update'][k] for k in ('digest', 'manifest_digest', 'index_digest', 'version', 'platform_verified')}}
    svc['update'] = {'status': 'unchecked'}
    monkeypatch.setattr(probe, 'run', lambda *a, **kw: pytest.fail('Cached unchanged update must not call manifest GET'))
    probe.check_updates([svc], known_updates=known)
    assert svc['update']['status'] == 'available' and svc['update']['version'] == '2.1.0'


def test_rate_limit_short_circuits_same_registry_and_backs_off_longer(monkeypatch):
    hub1 = checked_service('nextcloud')
    hub1.update(image='nextcloud:latest', repo_digests=[digest('d')], update={'status': 'unchecked'})
    hub2 = checked_service('mariadb')
    hub2.update(image='mariadb:10.6', repo_digests=[digest('e')], update={'status': 'unchecked'})
    ghcr = checked_service('hass')
    ghcr.update(image='ghcr.io/home-assistant/home-assistant:stable', repo_digests=[digest('f')], update={'status': 'unchecked'})
    head_calls = []
    def head(image, timeout=15):
        head_calls.append(image)
        if image.startswith('ghcr.io/'):
            return 'ok', digest('f')
        return 'rate_limited', 'toomanyrequests: Registry pull rate limit reached.'
    monkeypatch.setattr(probe, 'registry_head_digest', head)
    monkeypatch.setattr(probe, 'run', lambda *a, **kw: pytest.fail('Rate-limited registry must not call manifest GET'))
    probe.check_updates([hub1, hub2, ghcr])
    # Second Docker Hub image was short-circuited without hitting the registry again; ghcr.io still checked.
    assert head_calls == ['nextcloud:latest', 'ghcr.io/home-assistant/home-assistant:stable']
    assert hub1['update']['status'] == 'unknown' and hub1['update'].get('rate_limited') is True
    assert hub2['update']['status'] == 'unknown' and hub2['update'].get('rate_limited') is True
    assert ghcr['update']['status'] == 'current'
    snapshot = {'services': []}
    failures = docker_updates.merge_inventory(snapshot, [hub1, hub2, ghcr], True, [], 1000, check_hours=6)
    assert len(failures) == 2
    assert snapshot['update_retry_after'] >= 4600  # At least 1 hour backoff, not 15 minutes.
    assert snapshot['update_examined'] == ['hass']


def test_permanent_registry_auth_failure_waits_for_normal_schedule_not_15m_retry():
    denied = checked_service('private')
    denied['update'] = {'status': 'unknown', 'error': 'errors:\ndenied: requested access to the resource is denied\nunauthorized: authentication required', 'checked': 100}
    ok = checked_service('web')
    ok['update'] = {'status': 'current', 'digest': digest('a'), 'checked': 100}
    snapshot = {'services': []}
    failures = docker_updates.merge_inventory(snapshot, [denied, ok], True, [], 1000, check_hours=6)
    assert len(failures) == 1
    assert snapshot['update_retry_after'] == 1000 + 6 * 3600
    assert 'update_examined' not in snapshot
