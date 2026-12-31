"""WebUI-delivered Linux Docker installer and uninstaller. Host Python remains stdlib-only."""
import argparse
import fcntl
import http.client
import json
import os
import pwd
import re
import shlex
import shutil
import socket
import subprocess
import time
import zipfile
from contextlib import contextmanager, nullcontext
from pathlib import Path

PROJECT = 'harbour-c-remote'
LABEL = 'label=com.docker.compose.project=' + PROJECT
FILES = ('Dockerfile', 'compose.yaml', 'build-iperf.sh', 'call_endpoint_service.py')
MANAGED = (*FILES, 'endpoint.json', '.env', '.harbour-endpoint', '.dockerignore')
# One upload, as Harbour's bundle names it. An installed folder never contains
# the installer itself, so these contents tell the two apart.
BUNDLE = ('call_endpoint_install.py', *FILES)
DAY = re.compile(r'\d{2}-\d{2}-\d{2}')
LOG = re.compile(r'[a-zA-Z0-9_-]+\.jsonl')
UPLOAD = re.compile(r'harbour-c-remote-[a-z0-9_]{8}(\.zip)?')
UPLOAD_AGE = 1200
ABSENT, REFUSED = 3, 4


class Refused(RuntimeError):
    """A check failed before anything on the host was changed."""


def run(command, fds=(), **kwargs):
    # Only fixed Docker commands: configuration contents and credentials never
    # become command arguments. This line is captured in Harbour's Install artifact.
    print('$ ' + shlex.join(command), flush=True)
    return subprocess.run(command, pass_fds=fds, **kwargs)


def account(reader):
    user = pwd.getpwnam(reader)
    if user.pw_uid != os.getuid():
        raise Refused('Use the SSH login account; privilege escalation is not supported.')
    root = Path(user.pw_dir) / PROJECT
    if root.is_symlink():
        raise Refused('Deployment folder must not be a symlink')
    return user, root


@contextmanager
def setup_lock(root):
    """One setup at a time per deployment folder.

    Docker commands inherit the descriptor. One that outlives a stopped setup
    keeps the lock, so a removal cannot run underneath it.
    """
    try:
        fd = os.open(root, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW)
    except OSError:
        raise Refused('This account cannot open the deployment folder.') from None
    try:
        try:
            fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            raise Refused('A setup is still running on this host. Retry shortly.') from None
        except OSError:
            pass  # Some network home folders cannot lock a directory.
        yield (fd,)
    finally:
        os.close(fd)


def install(reader, source):
    if not shutil.which('docker'):
        raise RuntimeError('Install Docker Engine and its Compose plugin on this Linux host first.')
    user, root = account(reader)
    root.mkdir(mode=0o700, exist_ok=True)
    with setup_lock(root) as fds:
        deploy(user, root, source, fds)


def deploy(user, root, source, fds):
    runtime_uid, runtime_gid = (user.pw_uid, user.pw_gid) if user.pw_uid else (10001, 10001)
    marker = root / '.harbour-endpoint'
    if any(root.iterdir()) and (marker.is_symlink() or not marker.is_file()):
        raise RuntimeError('The deployment folder is not a Harbour endpoint; move its existing files first.')
    config = json.loads((source / 'endpoint.json').read_text())
    for name in (*MANAGED, 'logs'):
        if (root / name).is_symlink():
            raise RuntimeError('Deployment files must not be symlinks')
    compose = ['docker', 'compose', '--project-name', PROJECT, '--project-directory', str(root)]
    run(['docker', 'compose', 'version'], fds, check=True)
    try:
        info = run(['docker', 'info', '--format', '{{json .SecurityOptions}}'], fds, check=True,
                              stdout=subprocess.PIPE, stderr=subprocess.DEVNULL, text=True)
        if 'name=rootless' in (getattr(info, 'stdout', '') or ''):
            # Namespace uid 0 maps to the SSH user with rootless Docker. No host
            # privilege is gained, and bind-mounted private files stay readable.
            runtime_uid, runtime_gid = 0, 0
    except subprocess.CalledProcessError:
        raise RuntimeError('This SSH account cannot access Docker. Give it Docker access and retry; Harbour does not use sudo.') from None
    # An existing service owns its published ports during an update. For a fresh
    # install check availability before building; Docker rechecks on startup.
    if not marker.exists():
        for port, protocols in [(config['http_port'], [socket.SOCK_STREAM]),
                                (config['port'], [socket.SOCK_STREAM, socket.SOCK_DGRAM]),
                                (config['port'] + 1, [socket.SOCK_STREAM, socket.SOCK_DGRAM])]:
            for protocol in protocols:
                with socket.socket(socket.AF_INET, protocol) as probe:
                    if protocol == socket.SOCK_STREAM:
                        # Connections still closing after a removal are not a
                        # conflict. A listening service is refused either way.
                        probe.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
                    try:
                        probe.bind(('0.0.0.0', port))
                    except OSError:
                        raise RuntimeError('Remote port ' + str(port) + ' is unavailable. Choose another port in the deployment form.') from None
    def write(name, data):
        temporary = root / ('.' + name + '.next')
        fd = os.open(temporary, os.O_WRONLY | os.O_CREAT | os.O_TRUNC | os.O_NOFOLLOW, 0o600)
        with os.fdopen(fd, 'wb') as stream:
            stream.write(data)
        os.chmod(temporary, 0o600)
        if os.getuid() == 0:
            os.chown(temporary, user.pw_uid, user.pw_gid)
        temporary.replace(root / name)
    # Keep one protected previous configuration for failed-upgrade recovery.
    previous = root / 'previous'
    if previous.is_symlink():
        raise RuntimeError('Backup folder must not be a symlink')
    previous.mkdir(mode=0o700, exist_ok=True)
    for name in MANAGED:
        if (previous / name).is_symlink():
            raise RuntimeError('Backup files must not be symlinks')
        if (root / name).is_file():
            shutil.copyfile(root / name, previous / name)
            os.chmod(previous / name, 0o600)
    for name in FILES:
        write(name, (source / name).read_bytes())
    write('endpoint.json', json.dumps(config).encode())
    write('.env', ('TRAFFIC_PORT=%d\nDOWNLOAD_PORT=%d\nLOG_PORT=%d\nREMOTE_UID=%d\nREMOTE_GID=%d\n'
                   % (config['port'], config['port'] + 1, config['http_port'], runtime_uid, runtime_gid)).encode())
    write('.dockerignore', b'**\n!Dockerfile\n!build-iperf.sh\n!call_endpoint_service.py\n')
    write('.harbour-endpoint', b'1\n')
    logs = root / 'logs'; logs.mkdir(mode=0o700, exist_ok=True)
    if os.getuid() == 0:
        for path in (root, logs):
            os.chown(path, user.pw_uid, user.pw_gid)
        for path in (logs, root / 'endpoint.json'):
            os.chown(path, runtime_uid, runtime_gid)
    print('Building remote call endpoint in ' + str(root), flush=True)
    run([*compose, 'config', '--quiet'], fds, check=True)
    run([*compose, 'up', '-d', '--build', '--wait', '--wait-timeout', '45'], fds, check=True)
    print('Endpoint ready. Logs: ~/harbour-c-remote/logs/YY-MM-DD (UTC). HTTP port: ' + str(config['http_port']), flush=True)


def query(command, fds):
    return run(command, fds, check=True, stdout=subprocess.PIPE, stderr=subprocess.DEVNULL, text=True).stdout.splitlines()


def printable(name):
    return ascii(name)[1:-1][:120]  # Safe in any terminal and output encoding.


def installed(root):
    """The configuration of an install that names its Harbour entry, else (None, None)."""
    try:
        config = json.loads((root / 'endpoint.json').read_text())
        # The first releases recorded the entry as id or server_id only.
        id_ = next(config[key] for key in ('endpoint_id', 'id', 'server_id') if config.get(key))
        return config, id_
    except (OSError, ValueError, AttributeError, StopIteration):
        return None, None


def unfinished(root):
    """Only files written by a deployment that stopped before its configuration.

    The installer creates previous/ before any file. Without it, somebody else did.
    """
    known = {*MANAGED, *('.' + name + '.next' for name in MANAGED), 'previous'}
    names, previous = {path.name for path in root.iterdir()}, root / 'previous'
    return not names or (names <= known and previous.is_dir()
                         and {path.name for path in previous.iterdir()} <= set(MANAGED))


def answering(config):
    """Does this exact endpoint still serve its token-protected log listing?

    An unrelated program may own the port by now, so a bare success is not enough.
    """
    connection = None
    try:
        connection = http.client.HTTPConnection('127.0.0.1', config['http_port'], timeout=3)
        connection.request('GET', '/logs', headers={'Authorization': 'Bearer ' + config['token']})
        response = connection.getresponse()
        return response.status == 200 and isinstance(json.loads(response.read(1_000_000)).get('days'), list)
    except (OSError, http.client.HTTPException, ValueError, TypeError, KeyError, AttributeError):
        return False
    finally:
        if connection:
            connection.close()


def aside(home, kind):
    name = PROJECT + '-' + kind + '-' + time.strftime('%Y%m%d-%H%M%S', time.gmtime())
    path, number = home / name, 2
    while os.path.lexists(path):
        path, number = home / (name + '-' + str(number)), number + 1
    return path


def earlier_removals(home, id_):
    pattern = re.compile(re.escape(PROJECT + '-removed-' + id_) + r'-\d{8}-\d{6}(-\d+)?')
    return sorted(path for path in home.iterdir()
                  if pattern.fullmatch(path.name) and path.is_dir() and not path.is_symlink()
                  and os.getuid() in (0, path.stat().st_uid))


def log_days(folder):
    """The dated folders the service writes, and nothing else in logs/."""
    logs = folder / 'logs'
    return [path for path in logs.iterdir() if DAY.fullmatch(path.name) and path.is_dir() and not path.is_symlink()] if logs.is_dir() else []


def check_folders(folder):
    """Refuse now what could not be deleted later, once the container is gone."""
    for path in (folder, folder / 'logs'):
        if os.path.ismount(path):
            raise Refused(str(path) + ' is a separate mount. Unmount it first.')
    # Root may delete anything. Anyone else must own every folder deleted from.
    for path in (folder, folder / 'previous', folder / 'logs'):
        check_owner(path)
    for path in log_days(folder):
        check_owner(path)


def check_owner(path):
    if os.getuid() and path.is_dir() and path.stat().st_uid != os.getuid():
        raise Refused(str(path) + ' belongs to another account. Remove the endpoint as root, or fix its owner first.')


def keep_logs(folder):
    logs = folder / 'logs'
    if logs.is_dir() and not logs.is_symlink() and any(logs.iterdir()):
        target = aside(folder.parent, 'logs')
        logs.rename(target)
        print('Remote logs kept in ' + str(target), flush=True)


def clear(folder):
    """Delete what the installer and service wrote. Anything else is only listed."""
    previous, logs = folder / 'previous', folder / 'logs'
    names = [*MANAGED, *('.' + name + '.next' for name in MANAGED)]
    files = [folder / name for name in names]
    if previous.is_dir() and not previous.is_symlink():
        files += [previous / name for name in MANAGED]
    # Token files go first, so an interruption cannot leave them for later.
    files.sort(key=lambda path: 'endpoint.json' not in path.name)
    days = [] if logs.is_symlink() else log_days(folder)
    files += [path for day in days for path in day.iterdir() if LOG.fullmatch(path.name)]
    for path in files:
        if path.is_file() and not path.is_symlink():
            path.unlink()
    for path in (*days, logs, previous, folder):
        if path.is_dir() and not path.is_symlink() and not any(path.iterdir()):
            path.rmdir()
    if folder.is_dir():
        left = sorted(printable(path.name) for path in folder.iterdir())
        print('Left in ' + str(folder) + ', not created by Harbour: ' + ', '.join(left[:20])
              + (' and ' + str(len(left) - 20) + ' more' if len(left) > 20 else ''), flush=True)


def sweep(home, source):
    """Remove uploads left by earlier setups. Contents decide; a name alone never does."""
    removed = 0
    for path in home.iterdir():
        if not UPLOAD.fullmatch(path.name) or path == source or path.is_symlink():
            continue
        try:
            info = path.stat()
            if info.st_uid != os.getuid():
                continue
            if time.time() - info.st_mtime < UPLOAD_AGE:
                # Possibly another Harbour's setup in progress. Its token must not go unmentioned.
                if (path / 'endpoint.json').is_file():
                    print('Left in place, too recent to be sure it is unused: ' + str(path) + ' (contains an endpoint token)', flush=True)
                continue
            if path.is_dir():
                files = list(path.iterdir())
                names = {item.name for item in files}
                if (BUNDLE[0] not in names or not names <= {*BUNDLE, 'endpoint.json'}
                        or any(item.is_symlink() or not item.is_file() for item in files)):
                    continue
                for item in files:
                    item.unlink()
                path.rmdir()
            else:
                with zipfile.ZipFile(path) as bundle:
                    if sorted(bundle.namelist()) != sorted(BUNDLE):
                        continue
                path.unlink()
            removed += 1
        except Exception:
            continue  # Tidying up must never turn a finished removal into a failure.
    if removed:
        print('Removed ' + str(removed) + ' leftover upload files and folders from earlier setups.', flush=True)


def uninstall(reader, source, keep=False):
    """Undo install(). Every check runs before the first change on the host."""
    try:
        if not shutil.which('docker'):
            raise Refused('Docker is not available to this account.')
        _, root = account(reader)
        id_ = json.loads((source / 'endpoint.json').read_text())['endpoint_id']
        if not re.fullmatch(r'[A-Za-z0-9_-]{1,64}', id_):
            raise Refused('Invalid endpoint identity')
        if root.exists() and not root.is_dir():
            raise Refused('The deployment folder is not a folder')
        lock = setup_lock(root) if root.is_dir() else nullcontext(())
    except (OSError, ValueError, KeyError, TypeError) as exc:
        raise Refused('The deployment could not be inspected (' + type(exc).__name__ + ').') from None
    with lock as fds:
        return remove(root, source, id_, keep, fds)


def inspect(root, id_, fds):
    """Return the install's configuration, or None when nothing of this entry is installed."""
    try:
        folders = query(['docker', 'ps', '--all', '--filter', LABEL, '--format',
                         '{{.Label "com.docker.compose.project.working_dir"}}'], fds)
    except subprocess.CalledProcessError:
        raise Refused('This SSH account cannot access Docker. Give it Docker access and retry; Harbour does not use sudo.') from None
    try:
        for name in ('endpoint.json', 'logs', 'previous'):
            if (root / name).is_symlink():
                raise Refused('Deployment files must not be symlinks')
        for folder in folders:
            if folder != str(root):
                raise Refused('The endpoint container was installed from ' + (printable(folder) or 'an unknown folder')
                              + '. Remove it with the account that owns that folder.')
        config, owner = installed(root)
        if config and owner != id_:
            raise Refused('This installation belongs to another Harbour entry.')
        if not config and folders:
            raise Refused('A container exists, but its configuration in ' + str(root) + ' is missing or unreadable, so its owner cannot be confirmed.')
        if not config and root.is_dir() and not unfinished(root):
            raise Refused(str(root) + ' contains other files but no readable configuration, so its owner cannot be confirmed.')
        if root.is_dir():
            check_folders(root)
        for folder in earlier_removals(root.parent, id_):
            check_folders(folder)
        return config
    except OSError as exc:
        raise Refused('The deployment could not be inspected (' + type(exc).__name__ + ').') from None


def remove(root, source, id_, keep, fds):
    home = root.parent
    config = inspect(root, id_, fds)
    if config:
        print('Removing the remote call endpoint from ' + str(root), flush=True)
        # By project name alone Compose works from container labels, so a missing
        # or damaged Compose file cannot block removal. It would still obey a .env
        # file in the working folder, here the account's home, so run it from /.
        # The queries below decide, not its exit status.
        run(['docker', 'compose', '--project-name', PROJECT, 'down', '--rmi', 'local'], fds, cwd='/')
        # Earlier redeployments can leave untagged copies of the built image.
        images = ['docker', 'images', '--all', '--quiet', '--filter', LABEL]
        for image in sorted(set(query(images, fds))):
            run(['docker', 'image', 'rm', image], fds)
        if (query(['docker', 'ps', '--all', '--quiet', '--filter', LABEL], fds)
                or query(['docker', 'network', 'ls', '--quiet', '--filter', LABEL], fds)):
            raise RuntimeError('Docker did not remove the endpoint container or its network. Its files were left in place.')
        for image in sorted(set(query(images, fds))):
            print('Left in place, still in use: Docker image ' + printable(image), flush=True)
        if answering(config):
            raise RuntimeError('The endpoint still answers after its container was removed here, so it runs under another Docker context. '
                               'Its files were left in place.')
        if keep:
            keep_logs(root)
        # One rename frees the folder for a new deployment. The entry's identity
        # in the name lets a repeated removal finish an interrupted one.
        root.rename(aside(home, 'removed-' + id_))
    elif root.is_dir():
        if any(root.iterdir()):
            print('Removing files of an unfinished installation from ' + str(root), flush=True)
        clear(root)
    earlier = earlier_removals(home, id_)
    for folder in earlier:
        if keep:
            keep_logs(folder)
        clear(folder)
    sweep(home, source)
    if not earlier:
        print('No installed endpoint was found for this account.', flush=True)
        return ABSENT
    print('Endpoint removed. Shared Docker build cache and firewall rules were not changed.', flush=True)
    return 0


if __name__ == '__main__':
    parser = argparse.ArgumentParser()
    parser.add_argument('--reader', required=True)
    parser.add_argument('--remove', action='store_true')
    parser.add_argument('--keep-logs', action='store_true')
    args = parser.parse_args()
    try:
        source = Path(__file__).resolve().parent
        if args.remove:
            raise SystemExit(uninstall(args.reader, source, args.keep_logs))
        install(args.reader, source)
    except Exception as exc:
        # No configuration or token is printed, even for subprocess failures.
        message = (str(exc) if isinstance(exc, RuntimeError) else
                   'Check Docker, port availability and folder permissions (' + type(exc).__name__ + ').')
        print('Endpoint ' + ('removal' if args.remove else 'installation') + ' failed. ' + message, flush=True)
        raise SystemExit(REFUSED if args.remove and isinstance(exc, Refused) else 1)
