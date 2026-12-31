"""The remote uninstaller, run for real in a temporary home against a stateful fake docker."""
import io
import json
import os
import random
import shutil
import signal
import socket
import subprocess
import sys
import threading
import time
import zipfile
from http.server import BaseHTTPRequestHandler, HTTPServer
from pathlib import Path
from types import SimpleNamespace

import pytest

from harbour import call_endpoint_install as installer, call_endpoint_service as service, collector_bundle

ID = 'a' * 32
TOKEN = 'private-remote-token-' + 'x' * 32
FAKE = '''#!%s -IS
import json, os, sys, time
from pathlib import Path
path = Path(%r)
state = json.loads(path.read_text())
args = sys.argv[1:]
state['calls'].append(args)
if args[:1] == ['ps']:
    for folder in state['containers']:
        print('id' if '--quiet' in args else folder)
elif args[:2] == ['network', 'ls']:
    for _ in range(state['networks']): print('net')
elif args[:1] == ['images']:
    for image in state['images']: print(image)
elif args[:2] == ['image', 'rm']:
    if state['image_busy']: sys.exit(1)
    state['images'].remove(args[2])
elif args[:1] == ['info']:
    print('[]')
elif 'up' in args:
    time.sleep(state['up_seconds'])
    state.update(containers=[args[args.index('--project-directory') + 1]], networks=1, images=['new', 'orphan'])
elif 'down' in args and not state['stuck']:
    state.update(down_from=os.getcwd(), containers=[], networks=state['stuck_networks'], images=[i for i in state['images'] if i == 'orphan'])
path.write_text(json.dumps(state))
'''


def free_ports(count):
    """Below the range of outgoing connections, which would collide at random."""
    while True:
        first = random.randrange(20000, 32000)
        try:
            for port in range(first, first + count):
                for kind in (socket.SOCK_STREAM, socket.SOCK_DGRAM):
                    with socket.socket(socket.AF_INET, kind) as probe:
                        probe.bind(('0.0.0.0', port))
            return first
        except OSError:
            continue


class Host:
    def __init__(self, tmp_path):
        self.home = tmp_path / 'home'; self.home.mkdir()
        self.root = self.home / 'harbour-c-remote'
        self.state = tmp_path / 'docker.json'
        self.bin = tmp_path / 'bin'; self.bin.mkdir()
        self.docker = self.bin / 'docker'
        self.docker.write_text(FAKE % (sys.executable, str(self.state))); self.docker.chmod(0o755)
        self.set(containers=[], networks=0, images=[], stuck=False, stuck_networks=0, image_busy=False, up_seconds=0, calls=[])
        self.port, self.traffic = free_ports(1), free_ports(2)
        self.install_source = self.stage(tmp_path / 'install', self.config())
        self.remove_source = self.stage(tmp_path / 'remove', {'endpoint_id': ID})

    def config(self, **changes):
        return {'endpoint_id': ID, 'port': self.traffic, 'http_port': self.port, 'token': TOKEN, 'retention_days': 30, **changes}

    @staticmethod
    def stage(folder, config):
        folder.mkdir()
        with zipfile.ZipFile(io.BytesIO(collector_bundle.build('call-endpoint'))) as bundle:
            bundle.extractall(folder)
        (folder / 'endpoint.json').write_text(json.dumps(config))
        return folder

    def get(self):
        return json.loads(self.state.read_text())

    def set(self, **changes):
        self.state.write_text(json.dumps({**(self.get() if self.state.exists() else {}), **changes}))

    def install(self, config=None):
        if config:
            (self.install_source / 'endpoint.json').write_text(json.dumps(config))
        installer.install('fixture', self.install_source)

    def remove(self, keep=False):
        return installer.uninstall('fixture', self.remove_source, keep)

    def snapshot(self):
        return {str(p.relative_to(self.home)): p.read_bytes() if p.is_file() else None for p in self.home.rglob('*')}

    def names(self):
        return sorted(p.name for p in self.home.iterdir())


@pytest.fixture
def host(tmp_path, monkeypatch):
    host = Host(tmp_path)
    monkeypatch.setenv('PATH', str(host.bin) + os.pathsep + os.environ['PATH'])
    monkeypatch.setattr(installer.pwd, 'getpwnam',
                        lambda _: SimpleNamespace(pw_dir=str(host.home), pw_uid=os.getuid(), pw_gid=os.getgid()))
    return host


def add_logs(host):
    day = host.root / 'logs' / '26-12-30'; day.mkdir(parents=True)
    (day / 'run-x-upload.jsonl').write_text('evidence')


def test_bundle_names_match_the_uploads_the_sweep_recognises():
    assert set(installer.BUNDLE) == set(collector_bundle.BUNDLES['call-endpoint'][2])
    assert installer.PROJECT == collector_bundle.BUNDLES['call-endpoint'][0]


def test_removal_leaves_nothing_and_allows_a_new_install(host, capsys):
    host.install(); host.install(); add_logs(host)
    assert host.get()['containers'] == [str(host.root)] and (host.root / 'previous' / 'endpoint.json').exists()
    assert host.remove() == 0
    assert host.names() == []
    state = host.get()
    assert not state['containers'] and not state['networks'] and not state['images']
    out = capsys.readouterr().out
    assert TOKEN not in out and 'Endpoint removed' in out and 'build cache' in out
    assert ['compose', '--project-name', 'harbour-c-remote', 'down', '--rmi', 'local'] in state['calls']
    # Compose obeys a .env file in its working folder, so never the account's home.
    assert state['down_from'] == '/'
    host.install()
    assert host.get()['containers'] == [str(host.root)]


@pytest.mark.parametrize('in_use', [False, True])
def test_port_check_ignores_closing_connections_only(host, in_use):
    with socket.socket() as listener:
        listener.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
        listener.bind(('127.0.0.1', host.port)); listener.listen()
        # The side that closes first keeps the port in TIME_WAIT for a minute.
        with socket.create_connection(('127.0.0.1', host.port)) as peer:
            listener.accept()[0].close(); peer.recv(1)
        if in_use:
            with pytest.raises(RuntimeError, match='Remote port ' + str(host.port) + ' is unavailable'):
                host.install()
            return
    host.install()


def test_kept_logs_survive_later_removals(host):
    host.install(); add_logs(host)
    assert host.remove(keep=True) == 0
    kept, = host.home.iterdir()
    assert kept.name.startswith('harbour-c-remote-logs-') and (kept / '26-12-30' / 'run-x-upload.jsonl').read_text() == 'evidence'
    os.utime(kept, (1, 1))
    host.install()
    assert host.remove() == 0 and host.names() == [kept.name]
    assert (kept / '26-12-30' / 'run-x-upload.jsonl').exists()


@pytest.mark.parametrize('key', ['endpoint_id', 'id', 'server_id'])
def test_every_released_identity_key_is_accepted(host, key):
    config = host.config(); config[key] = config.pop('endpoint_id')
    host.install(config)
    assert host.remove() == 0 and host.names() == []


def refuse_other_entry(host): host.install(host.config(endpoint_id='b' * 32))
def refuse_other_account(host): host.install(); host.set(containers=['/home/somebody/harbour-c-remote'])
def refuse_unlabelled_container(host): host.install(); host.set(containers=[''])
def refuse_unreadable_with_container(host): host.install(); (host.root / 'endpoint.json').write_text('{broken')
def refuse_keyless_with_container(host): host.install(); (host.root / 'endpoint.json').write_text('{}')
def refuse_folder_deleted_by_hand(host): host.install(); shutil.rmtree(host.root)
def refuse_unidentified_folder(host): host.root.mkdir(); (host.root / 'notes.txt').write_text('mine')
def refuse_logs_without_configuration(host): host.install(); add_logs(host); host.set(containers=[]); (host.root / 'endpoint.json').unlink()
def refuse_lookalike_folder(host):
    # Named like our files, but the installer creates previous/ first.
    host.root.mkdir(); [(host.root / name).write_text('mine') for name in ('Dockerfile', 'compose.yaml', '.env')]
def refuse_unfinished_with_foreign_backup(host):
    (host.root / 'previous').mkdir(parents=True); (host.root / 'Dockerfile').write_text('x'); (host.root / 'previous' / 'mine.txt').write_text('mine')
def refuse_unsafe_identity(host):
    # Matching on both sides, so only the pattern keeps it out of a folder name.
    host.install(host.config(endpoint_id='../../x')); (host.remove_source / 'endpoint.json').write_text('{"endpoint_id": "../../x"}')
def refuse_linked_folder(host): (host.home / 'real').mkdir(); host.root.symlink_to(host.home / 'real')
def refuse_plain_file(host): host.root.write_text('not a folder')
def refuse_linked_logs(host):
    host.install(); (host.root / 'logs').rmdir(); (host.home / 'mine').mkdir(); (host.home / 'mine' / 'x').write_text('x')
    (host.root / 'logs').symlink_to(host.home / 'mine')


@pytest.mark.parametrize('prepare', [refuse_other_entry, refuse_other_account, refuse_unlabelled_container,
    refuse_unreadable_with_container, refuse_keyless_with_container, refuse_folder_deleted_by_hand, refuse_unidentified_folder,
    refuse_lookalike_folder, refuse_unfinished_with_foreign_backup, refuse_unsafe_identity, refuse_logs_without_configuration, refuse_linked_folder, refuse_plain_file, refuse_linked_logs])
def test_refusals_change_nothing(host, prepare):
    prepare(host)
    before, docker = host.snapshot(), host.get()
    with pytest.raises(installer.Refused):
        host.remove()
    after = host.get()
    assert host.snapshot() == before
    assert {**after, 'calls': 0} == {**docker, 'calls': 0}
    assert not any('down' in call or 'rm' in call for call in after['calls'])


def test_no_docker_is_refused_not_absent(host, monkeypatch):
    host.install(); before = host.snapshot()
    monkeypatch.setattr(installer.shutil, 'which', lambda _: None)
    with pytest.raises(installer.Refused, match='Docker is not available'):
        host.remove()
    assert host.snapshot() == before


def test_docker_without_access_is_refused(host):
    host.install(); before = host.snapshot()
    host.docker.write_text('#!/bin/sh\nexit 1\n')
    with pytest.raises(installer.Refused, match='cannot access Docker'):
        host.remove()
    assert host.snapshot() == before


def test_nothing_installed_is_absent_and_empty_folder_goes(host):
    assert host.remove() == installer.ABSENT
    host.root.mkdir()
    assert host.remove() == installer.ABSENT and host.names() == []


def owned(monkeypatch, uid, foreign):
    """Pretend to be uid; folders accepted by foreign() belong to 10001."""
    real = Path.stat
    def stat(path, **kwargs):
        values = list(real(path, **kwargs)); values[4] = 10001 if foreign(path) else uid
        return os.stat_result(values)
    monkeypatch.setattr(Path, 'stat', stat)
    monkeypatch.setattr(installer.os, 'getuid', lambda: uid)
    monkeypatch.setattr(installer.pwd, 'getpwnam', lambda _: SimpleNamespace(pw_dir=str(HOME[0]), pw_uid=uid, pw_gid=uid))


HOME = []


@pytest.mark.parametrize('foreign', [False, True])
def test_unreadable_logs_are_refused_before_teardown(host, monkeypatch, foreign):
    """The service keeps logs private, so another account's folder cannot even be listed."""
    host.install(); add_logs(host); HOME[:] = [host.home]; logs = host.root / 'logs'
    if foreign:
        owned(monkeypatch, 1234, lambda path: 'logs' in path.parts)
    logs.chmod(0)
    try:
        with pytest.raises(installer.Refused, match='another account' if foreign else 'could not be inspected'):
            host.remove()
        assert host.get()['containers'] and (host.root / 'endpoint.json').exists()
    finally:
        logs.chmod(0o700)


def test_undeletable_earlier_removal_is_refused_before_teardown(host, monkeypatch):
    host.install(); HOME[:] = [host.home]
    earlier = 'harbour-c-remote-removed-' + ID + '-20261230-120000'
    (host.home / earlier / 'logs' / '26-12-30').mkdir(parents=True)
    before = host.snapshot()
    owned(monkeypatch, 1234, lambda path: earlier in path.parts and 'logs' in path.parts)
    with pytest.raises(installer.Refused, match='another account'):
        host.remove()
    assert host.snapshot() == before and host.get()['containers']


@pytest.mark.parametrize('mounted', ['harbour-c-remote', 'logs'])
def test_separate_mounts_are_refused_before_teardown(host, monkeypatch, mounted):
    host.install(); before = host.snapshot()
    monkeypatch.setattr(installer.os.path, 'ismount', lambda path: Path(path).name == mounted)
    with pytest.raises(installer.Refused, match='separate mount'):
        host.remove()
    assert host.snapshot() == before and host.get()['containers']


@pytest.mark.parametrize('uid', [0, 1234])
def test_root_removes_container_owned_logs_and_others_refuse(host, monkeypatch, uid):
    host.install(); add_logs(host); HOME[:] = [host.home]
    owned(monkeypatch, uid, lambda path: 'logs' in path.parts)
    if uid:
        before = host.snapshot()
        with pytest.raises(installer.Refused, match='belongs to another account'):
            host.remove()
        assert host.snapshot() == before and host.get()['containers']
    else:
        assert host.remove() == 0 and host.names() == []


def test_root_finishes_even_if_the_folder_changed_owner(host, monkeypatch):
    host.install(); add_logs(host); HOME[:] = [host.home]
    owned(monkeypatch, 0, lambda path: 'harbour-c-remote' in str(path))
    assert host.remove() == 0 and host.names() == []


def test_container_that_will_not_go_keeps_its_files(host):
    host.install(); before = host.snapshot(); host.set(stuck=True)
    with pytest.raises(RuntimeError, match='did not remove') as exc:
        host.remove()
    assert not isinstance(exc.value, installer.Refused) and host.snapshot() == before
    host.set(stuck=False)
    assert host.remove() == 0


def test_leftover_network_is_a_failure(host):
    host.install(); before = host.snapshot(); host.set(stuck_networks=1)
    with pytest.raises(RuntimeError, match='or its network'):
        host.remove()
    assert host.snapshot() == before


def test_folder_that_cannot_be_locked_is_still_removable(host, monkeypatch):
    def unsupported(*args): raise OSError('No locks available')
    monkeypatch.setattr(installer.fcntl, 'flock', unsupported)
    host.install()
    assert host.remove() == 0 and host.names() == []


def test_image_in_use_is_reported_not_hidden(host, capsys):
    host.install(); host.set(image_busy=True)
    assert host.remove() == 0
    assert 'Left in place, still in use: Docker image orphan' in capsys.readouterr().out


class Unrelated(BaseHTTPRequestHandler):
    def log_message(self, *args): pass
    def do_GET(self):
        body = self.server.body
        self.send_response(200); self.send_header('Content-Length', str(len(body))); self.end_headers(); self.wfile.write(body)


def serving(server):
    threading.Thread(target=server.serve_forever, daemon=True).start()
    return server


def test_endpoint_running_elsewhere_blocks_before_files_change(host, tmp_path):
    host.install(); before = host.snapshot()
    server = serving(service.Server(('127.0.0.1', host.port), service.Logs(tmp_path / 'other-logs'), TOKEN))
    try:
        with pytest.raises(RuntimeError, match='another Docker context'):
            host.remove()
        assert host.snapshot() == before
    finally:
        server.shutdown(); server.server_close()
    assert host.remove() == 0


@pytest.mark.parametrize('body', [b'<html>any page</html>', b'{}', b'[]', b'{"days":"no"}'])
def test_unrelated_program_on_the_port_does_not_block(host, body):
    host.install()
    server = HTTPServer(('127.0.0.1', host.port), Unrelated); server.body = body; serving(server)
    try:
        assert host.remove() == 0 and host.names() == []
    finally:
        server.shutdown(); server.server_close()


def test_unknown_files_are_kept_listed_and_do_not_block_a_deployment(host, capsys):
    host.install()
    (host.root / 'notes\x1b[31m.txt').write_text('mine')
    (host.root / 'previous' / 'mine.txt').write_text('mine')
    assert host.remove() == 0
    out = capsys.readouterr().out
    assert 'not created by Harbour: notes\\x1b[31m.txt, previous' in out and '\x1b' not in out
    left, = host.home.iterdir()
    assert left.name.startswith('harbour-c-remote-removed-' + ID)
    assert sorted(p.name for p in left.rglob('*')) == ['mine.txt', 'notes\x1b[31m.txt', 'previous']
    host.install()
    assert host.remove() == 0


def test_own_files_inside_logs_are_kept(host, capsys):
    host.install(); add_logs(host)
    logs = host.root / 'logs'
    (logs / 'my-analysis').mkdir(); (logs / 'my-analysis' / 'report.md').write_text('mine')
    (logs / '26-12-30' / 'notes.txt').write_text('mine')
    (logs / '26-12-31').symlink_to(logs / 'my-analysis')
    (logs / 'my-analysis' / 'data.jsonl').write_text('mine')
    assert host.remove() == 0
    left, = host.home.iterdir()
    assert sorted(str(p.relative_to(left)) for p in left.rglob('*')) == [
        'logs', 'logs/26-12-30', 'logs/26-12-30/notes.txt', 'logs/26-12-31', 'logs/my-analysis',
        'logs/my-analysis/data.jsonl', 'logs/my-analysis/report.md']
    assert 'not created by Harbour: logs' in capsys.readouterr().out


def test_linked_folders_in_an_earlier_removal_are_not_followed(host):
    folder = host.home / ('harbour-c-remote-removed-' + ID + '-20261230-120000'); folder.mkdir()
    for name in ('logs', 'previous'):
        mine = host.home / ('my-' + name); (mine / '26-12-30').mkdir(parents=True)
        (mine / '26-12-30' / 'a.jsonl').write_text('mine'); (mine / 'endpoint.json').write_text('mine')
        (folder / name).symlink_to(mine)
    (folder / 'compose.yaml').symlink_to(host.home / 'my-logs' / 'endpoint.json')
    before = host.snapshot()
    assert host.remove() == 0 and host.snapshot() == before


class Crash(BaseException):
    """Stands in for a killed process: ordinary error handling must not see it."""


def crash_at(monkeypatch, number):
    """Die just before the numbered change to files or Docker. Returns the counter."""
    seen = []
    def wrap(target, name):
        real = getattr(target, name)
        def call(*args, **kwargs):
            seen.append(name)
            if len(seen) == number:
                raise Crash()
            return real(*args, **kwargs)
        monkeypatch.setattr(target, name, call)
    for name in ('rename', 'replace', 'unlink', 'rmdir', 'mkdir'):
        wrap(Path, name)
    wrap(installer.shutil, 'copyfile'); wrap(installer, 'run')
    return seen


@pytest.mark.parametrize('keep', [False, True])
def test_removal_interrupted_anywhere_can_be_repeated(host, monkeypatch, keep):
    number, finished = 1, False
    while not finished:
        host.install(); host.install(); add_logs(host)
        with monkeypatch.context() as patch:
            crash_at(patch, number)
            try:
                host.remove(keep); finished = True
            except Crash:
                pass
        for folder in host.home.glob('harbour-c-remote-removed-*'):
            # Kept logs are out before the folder is given up, and the token is the first thing to go.
            assert not (keep and (folder / 'logs').exists()), number
            assert not list(folder.rglob('*endpoint.json')) or (folder / 'Dockerfile').exists(), number
        if not finished:
            # A deployment must never be blocked, nor its result confused.
            code = host.remove(keep)
            assert code in (0, installer.ABSENT), number
        assert not host.get()['containers'], number
        left = host.names()
        assert all(name.startswith('harbour-c-remote-logs-') for name in left) and len(left) == int(keep), (number, left)
        assert TOKEN not in str(host.snapshot())
        for path in host.home.iterdir():
            assert (path / '26-12-30' / 'run-x-upload.jsonl').read_text() == 'evidence'
            shutil.rmtree(path)
        number += 1
    assert number > 20


@pytest.mark.parametrize('keep', [False, True])
def test_deployment_after_interrupted_removal(host, monkeypatch, keep):
    """Redeploying instead of repeating the removal also works at every point."""
    number, finished = 1, False
    while not finished:
        host.install(); add_logs(host)
        with monkeypatch.context() as patch:
            crash_at(patch, number)
            try:
                host.remove(keep); finished = True
            except Crash:
                pass
        # Once the marker's folder is moved aside the name is free; before that it is still an install.
        host.install()
        assert host.get()['containers'] == [str(host.root)], number
        assert host.remove() == 0
        for path in host.home.iterdir():
            shutil.rmtree(path)
        number += 1


@pytest.mark.parametrize('previous', [False, True])
def test_deployment_that_died_anywhere_can_be_removed(host, monkeypatch, previous):
    number, finished = 1, False
    while not finished:
        if previous:
            host.install()
        with monkeypatch.context() as patch:
            crash_at(patch, number)
            try:
                host.install(); finished = True
            except Crash:
                pass
        assert host.remove() in (0, installer.ABSENT), number
        assert host.names() == [] and not host.get()['containers'], (number, host.names())
        number += 1
    assert number > 15


def upload(host, name, files=None, age=7200, token=False):
    folder = host.home / name; folder.mkdir()
    for item in files or installer.BUNDLE:
        (folder / item).write_text('x')
    if token:
        (folder / 'endpoint.json').write_text(TOKEN)
    os.utime(folder, (time.time() - age,) * 2)


def archive(host, name, files=None, age=7200):
    path = host.home / name
    with zipfile.ZipFile(path, 'w') as bundle:
        for item in files or installer.BUNDLE:
            bundle.writestr(item, 'x')
    os.utime(path, (time.time() - age,) * 2)


def test_sweep_takes_only_our_old_uploads(host):
    upload(host, 'harbour-c-remote-abcd1234'); upload(host, 'harbour-c-remote-tok_en01', token=True)
    archive(host, 'harbour-c-remote-abcd1234.zip')
    keep = {
        'harbour-c-remote-20261230': lambda n: upload(host, n, [*installer.MANAGED]),
        'harbour-c-remote-20261229': lambda n: upload(host, n, [*installer.FILES, 'endpoint.json']),
        'harbour-c-remote-20261230.zip': lambda n: archive(host, n, ['compose.yaml', 'endpoint.json', 'logs/x']),
        'harbour-c-remote-backup_1': lambda n: upload(host, n, [*installer.BUNDLE, 'my-notes.txt']),
        'harbour-c-remote-backup_2.zip': lambda n: (host.home / n).write_text('not a zip'),
        'harbour-c-remote-recent01': lambda n: upload(host, n, age=60),
        'harbour-c-remote-recent01.zip': lambda n: archive(host, n, age=60),
        'harbour-c-remote-old': lambda n: upload(host, n),
        'harbour-c-remote-removed-' + 'b' * 32 + '-20261230-120000': lambda n: upload(host, n, ['endpoint.json']),
        'elsewhere': lambda n: upload(host, n),
    }
    for name, create in keep.items():
        create(name)
    (host.home / 'harbour-c-remote-linked01').symlink_to(host.home / 'elsewhere')
    # A zip that Python's reader does not support at all.
    archive(host, 'harbour-c-remote-backup_3.zip'); odd = host.home / 'harbour-c-remote-backup_3.zip'
    data = bytearray(odd.read_bytes()); data[data.index(b'PK\x01\x02') + 6] = 99; odd.write_bytes(data); os.utime(odd, (1, 1))
    keep['harbour-c-remote-backup_3.zip'] = None
    before = host.snapshot()
    assert host.remove() == installer.ABSENT
    assert host.names() == sorted([*keep, 'harbour-c-remote-linked01'])
    after = host.snapshot()
    assert after == {name: data for name, data in before.items() if name in after}


def test_recent_upload_with_a_token_is_mentioned(host, capsys):
    upload(host, 'harbour-c-remote-recent01', age=60, token=True); upload(host, 'harbour-c-remote-recent02', age=60)
    host.remove(); out = capsys.readouterr().out
    assert 'harbour-c-remote-recent01 (contains an endpoint token)' in out and 'recent02' not in out and TOKEN not in out


def test_other_accounts_uploads_and_folders_are_not_touched(host, monkeypatch):
    upload(host, 'harbour-c-remote-abcd1234'); HOME[:] = [host.home]
    earlier = 'harbour-c-remote-removed-' + ID + '-20261230-120000'; upload(host, earlier, ['endpoint.json'])
    before = host.snapshot()
    owned(monkeypatch, os.getuid(), lambda path: path.name in ('harbour-c-remote-abcd1234', earlier))
    assert host.remove() == installer.ABSENT and host.snapshot() == before


def test_similar_entry_names_are_not_confused(host):
    """Entry a must not finish the removal of entry a-2."""
    (host.remove_source / 'endpoint.json').write_text(json.dumps({'endpoint_id': 'atlas'}))
    other = host.home / 'harbour-c-remote-removed-atlas-2-20261230-120000'; other.mkdir(); (other / 'endpoint.json').write_text('x')
    assert host.remove() == installer.ABSENT and (other / 'endpoint.json').exists()


def script(host, *flags):
    """Run the installer as its own process, as the bootstrap does."""
    source = host.remove_source if '--remove' in flags else host.install_source
    wrapper = ('import os,pwd,runpy,sys;from types import SimpleNamespace;'
               'pwd.getpwnam=lambda _:SimpleNamespace(pw_dir=%r,pw_uid=os.getuid(),pw_gid=os.getgid());'
               'sys.argv=[%r,"--reader","fixture",*%r];runpy.run_path(sys.argv[0],run_name="__main__")'
               % (str(host.home), str(source / installer.BUNDLE[0]), list(flags)))
    return subprocess.Popen([sys.executable, '-c', wrapper], stdout=subprocess.PIPE, stderr=subprocess.STDOUT,
                            text=True, start_new_session=True)


def test_exit_codes_and_messages(host):
    def finish(process):
        out = process.communicate(timeout=20)[0]
        return process.returncode, out
    assert finish(script(host, '--remove'))[0] == installer.ABSENT
    assert finish(script(host))[0] == 0
    host.set(stuck=True)
    code, out = finish(script(host, '--remove'))
    assert code == 1 and 'Endpoint removal failed. Docker did not remove' in out
    host.set(stuck=False, containers=['/home/somebody/harbour-c-remote'])
    code, out = finish(script(host, '--remove'))
    assert code == installer.REFUSED and 'installed from /home/somebody/harbour-c-remote' in out
    host.set(containers=[str(host.root)])
    code, out = finish(script(host, '--remove', '--keep-logs'))
    assert code == 0 and TOKEN not in out and host.names() == []


def test_docker_outliving_a_stopped_deployment_blocks_removal(host):
    """Stopping a deployment ends the installer, not the Docker command it started."""
    host.set(up_seconds=2)
    process = script(host)
    try:
        deadline = time.monotonic() + 10
        for line in process.stdout:
            if ' up ' in line or time.monotonic() > deadline:
                break
        time.sleep(.3)
        process.send_signal(signal.SIGTERM); process.wait(timeout=5)
        before = host.snapshot()
        with pytest.raises(installer.Refused, match='still running on this host'):
            host.remove()
        with pytest.raises(RuntimeError, match='still running on this host'):
            host.install()
        assert host.snapshot() == before
        deadline = time.monotonic() + 10
        while not host.get()['containers'] and time.monotonic() < deadline:
            time.sleep(.05)
        time.sleep(.3)
        assert host.remove() == 0 and not host.get()['containers'] and host.names() == []
    finally:
        process.stdout.close()
        if process.poll() is None: process.kill(); process.wait()
