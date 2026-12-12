"""Sent over pinned SSH; uses Python 3 on Linux/macOS, plus Docker when enabled.

No shell expansion and no arbitrary commands from the browser. This module is
also imported locally to construct the exact same operation preview.
"""
import json
import datetime
import os
import re
import subprocess
import codecs
import errno
import fcntl
import pty
import selectors
import signal
import struct
import sys
import termios
import time
from pathlib import Path


def run(argv, timeout=30, cwd=None):
    result = subprocess.run(argv, cwd=cwd, capture_output=True, text=True, timeout=timeout,
                            env={**os.environ, 'LC_ALL': 'C'})
    if result.returncode:
        raise RuntimeError((result.stderr or result.stdout or "Command failed")[-4000:])
    return result.stdout


class TerminalOutput:
    """Bounded, plain-text view of Docker's cursor-addressed progress output.

    Keep parser state across SSH chunks. Interpret line editing and cursor
    movement, but discard colour, terminal titles and other escape commands.
    This is an output log, not an interactive terminal or an HTML renderer.
    """
    limit = 60000
    max_rows = 1000
    max_columns = 4096

    def __init__(self):
        self.lines = ['']
        self.row = self.column = 0
        self.state = 'text'
        self.sequence = ''

    def _position(self, row, column):
        self.row = max(0, min(self.max_rows - 1, row))
        self.column = max(0, min(self.max_columns - 1, column))
        while len(self.lines) <= self.row:
            self.lines.append('')

    def _newline(self):
        self.row += 1
        self.column = 0
        if self.row == self.max_rows:
            self.lines.pop(0)
            self.row -= 1
        self._position(self.row, 0)

    def _control(self, command):
        if not re.fullmatch(r'[0-9;]*', self.sequence):
            return
        parts = self.sequence.split(';')
        if any(len(value) > 5 for value in parts):
            return
        values = [min(int(value or '0'), self.max_columns) for value in parts]
        value, amount = values[0], values[0] or 1
        if command in 'ABCD':
            dr, dc = {'A': (-amount, 0), 'B': (amount, 0), 'C': (0, amount), 'D': (0, -amount)}[command]
            self._position(self.row + dr, self.column + dc)
        elif command in 'EF':
            self._position(self.row + (amount if command == 'E' else -amount), 0)
        elif command in 'G`':
            self._position(self.row, amount - 1)
        elif command in 'Hf':
            self._position(amount - 1, (values[1] or 1) - 1 if len(values) > 1 else 0)
        elif command == 'K':
            line = self.lines[self.row]
            if value == 0:
                self.lines[self.row] = line[:self.column]
            elif value == 1:
                self.lines[self.row] = ' ' * (self.column + 1) + line[self.column + 1:]
            elif value == 2:
                self.lines[self.row] = ''
        elif command == 'J':
            if value == 0:
                self.lines[self.row] = self.lines[self.row][:self.column]
                del self.lines[self.row + 1:]
            elif value == 1:
                self.lines[:self.row] = [''] * self.row
                self.lines[self.row] = ' ' * (self.column + 1) + self.lines[self.row][self.column + 1:]
            elif value in (2, 3):
                self.lines = [''] * (self.row + 1)

    def feed(self, text):
        for char in text:
            if self.state == 'string':
                if char == '\x07':
                    self.state = 'text'
                elif char == '\x1b':
                    self.state = 'string_escape'
                continue
            if self.state == 'string_escape':
                self.state = 'text' if char == '\\' else 'string'
                continue
            if char == '\x1b':
                self.state = 'escape'
                continue
            if self.state == 'escape':
                self.sequence = ''
                self.state = 'csi' if char == '[' else 'string' if char in ']P^_' else 'charset' if char in '()*+' else 'text'
                continue
            if self.state == 'charset':
                self.state = 'text'
                continue
            if self.state == 'csi':
                if '@' <= char <= '~':
                    self._control(char)
                    self.state = 'text'
                elif len(self.sequence) < 128:
                    self.sequence += char
                continue
            if char == '\r':
                self.column = 0
            elif char == '\n':
                self._newline()
            elif char == '\b':
                self.column = max(0, self.column - 1)
            elif char == '\t':
                self.column = min(self.max_columns - 1, (self.column // 8 + 1) * 8)
            elif char >= ' ' and not '\x7f' <= char <= '\x9f':
                line = self.lines[self.row].ljust(self.column)
                self.lines[self.row] = line[:self.column] + char + line[self.column + 1:]
                self.column = min(self.max_columns - 1, self.column + 1)
        # Trim old scrollback only after interpreting the current chunk, never
        # cut a raw escape sequence and then try to replay its tail.
        size = sum(len(line) + 1 for line in self.lines)
        while size > self.limit and self.row > 0:
            size -= len(self.lines.pop(0)) + 1
            self.row -= 1

    def text(self):
        return '\n'.join(line.rstrip() for line in self.lines)[-self.limit:]


def run_stream(argv, emit, timeout=300, cwd=None):
    """Give Docker terminal output, with no interactive input, over framed SSH."""
    output = TerminalOutput()
    decoder = codecs.getincrementaldecoder('utf-8')(errors='replace')
    master, slave = pty.openpty()
    try:
        # A stable width keeps progress columns aligned on desktop and mobile;
        # the browser scrolls horizontally. Enough rows for large Compose plans.
        fcntl.ioctl(slave, termios.TIOCSWINSZ, struct.pack('HHHH', 1000, 160, 0, 0))
        process = subprocess.Popen(argv, cwd=cwd, stdin=subprocess.DEVNULL, stdout=slave, stderr=slave,
                                   env={**os.environ, 'TERM': 'xterm', 'COMPOSE_PROGRESS': 'tty'},
                                   start_new_session=True, bufsize=0)
    except BaseException:
        os.close(master)
        raise
    finally:
        os.close(slave)
    with process, os.fdopen(master, 'rb', buffering=0) as stream, selectors.DefaultSelector() as selector:
        selector.register(stream, selectors.EVENT_READ)
        deadline, heartbeat = time.monotonic() + timeout, time.monotonic()
        try:
            while selector.get_map():
                if time.monotonic() > deadline:
                    raise TimeoutError('Command timed out. Check the server before retrying.')
                for key, _ in selector.select(.1):
                    try:
                        chunk = os.read(key.fd, 4096)
                    except OSError as exc:
                        if exc.errno != errno.EIO:
                            raise
                        chunk = b''  # Linux PTYs report EIO when the slave closes.
                    text = decoder.decode(chunk, final=not chunk)
                    if text:
                        output.feed(text)
                        emit({'kind': 'output', 'text': text})
                    if not chunk:
                        selector.unregister(key.fileobj)
                if time.monotonic() - heartbeat >= 1:
                    emit({'kind': 'heartbeat'})
                    heartbeat = time.monotonic()
            if process.wait(timeout=max(.1, deadline-time.monotonic())):
                raise RuntimeError(output.text()[-4000:] or 'Command failed')
        finally:
            if process.poll() is None:
                os.killpg(process.pid, signal.SIGKILL)
                process.wait()
    return output.text()


def image_version(labels):
    for key in ('org.opencontainers.image.version', 'org.label-schema.version', 'version'):
        value = labels.get(key)
        if isinstance(value, str) and value.strip():
            return value.strip()[:200]
    return None


def compare_versions(running, candidate):
    """Return candidate precedence, or None for labels without a known ordering.

    Accept numeric releases (including calendar versions), common prereleases
    and LinuxServer packaging revisions. Never sort arbitrary hashes as releases.
    """
    if not isinstance(running, str) or not isinstance(candidate, str):
        return None
    running, candidate = running.strip(), candidate.strip()
    if not running or not candidate:
        return None
    if running == candidate:
        return 0
    pattern = (r'[vV]?(\d+(?:\.\d+)*)'
               r'(?:[-.]?(dev|alpha|a|beta|b|rc|pre|preview)[.-]?(\d+)?)?'
               r'(?:-r(\d+))?(?:-ls(\d+))?(?:\+[0-9A-Za-z.-]+)?')
    parsed = [re.fullmatch(pattern, value) for value in (running, candidate)]
    if not all(parsed):
        return None
    width = max(len(match[1].split('.')) for match in parsed)
    def key(match):
        release = tuple(int(n) for n in match[1].split('.'))
        stage = {'dev': -1, 'alpha': 0, 'a': 0, 'beta': 1, 'b': 1,
                 'pre': 2, 'preview': 2, 'rc': 2, None: 3}[match[2]]
        return release + (0,) * (width-len(release)), stage, int(match[3] or 0), int(match[4] or 0), int(match[5] or 0)
    old, new = map(key, parsed)
    return (new > old) - (new < old)


def running_image_match(service, update):
    # Classic Docker exposes the config ID; the containerd store exposes an
    # index/image ID and the actual container's platform manifest separately.
    index_digest = update.get('index_digest')
    if index_digest and index_digest in (service.get('repo_digests') or ()):
        return True
    manifest = service.get('image_manifest_digest')
    if manifest and update.get('manifest_digest'):
        return manifest == update['manifest_digest']
    image_id = service.get('image_id')
    if image_id and image_id in (update.get('digest'), update.get('manifest_digest')):
        return True
    comparable = {'config': 'digest', 'manifest': 'manifest_digest'}.get(service.get('image_id_kind'))
    if image_id and comparable and update.get(comparable):
        return False
    return None


def image_id_kind(image, image_id):
    descriptor = image.get('Descriptor') or {}
    if descriptor:
        if descriptor.get('digest') == image_id:
            return {'application/vnd.oci.image.index.v1+json': 'index',
                    'application/vnd.docker.distribution.manifest.list.v2+json': 'index',
                    'application/vnd.oci.image.manifest.v1+json': 'manifest',
                    'application/vnd.docker.distribution.manifest.v2+json': 'manifest'}.get(descriptor.get('mediaType'))
        return None
    if image.get('Id') == image_id and not any(ref.endswith('@' + image_id) for ref in image.get('RepoDigests') or []):
        return 'config'
    return None


def classify_update(service, update):
    """Compare immutable identities for the running platform, then describe the change."""
    if update.get('status') not in {'available', 'current', 'older', 'unverified'}:
        return dict(update)
    result = dict(update)
    match = running_image_match(service, update)
    if match is True:
        result.update(status='current', reason='The running image matches the checked image.')
        return result
    if match is None:
        result.update(status='unverified', reason='Comparable running and registry image digests are unavailable.')
        return result
    precedence = compare_versions(service.get('version'), update.get('version'))
    if precedence == 1:
        result.update(status='available', reason='A newer version is available for the configured image tag.')
    elif precedence == 0:
        result.update(status='available', reason='The configured tag points to a different image with the same version label.')
    elif precedence == -1:
        result.update(status='older', reason='The configured tag points to an older version than the running image.')
    else:
        result.update(status='available', reason='The configured tag points to a different image. The version labels cannot be ordered.')
    return result


def registry_config(image, manifest_digest, timeout):
    """Fetch the selected platform config without downloading image layers."""
    if not manifest_digest or not re.fullmatch(r'sha256:[a-f0-9]{64}', manifest_digest):
        return {}
    repository = image.split('@')[0]
    if ':' in repository.rsplit('/', 1)[-1]:
        repository = repository.rsplit(':', 1)[0]
    try:
        raw = run(['docker', 'buildx', 'imagetools', 'inspect', '--format', '{{json .Image}}',
                   repository + '@' + manifest_digest], timeout=timeout)
        config = json.loads(raw)
        return config if isinstance(config, dict) else {}
    except (OSError, RuntimeError, subprocess.TimeoutExpired, ValueError):
        return {}


def inventory():
    ids = run(["docker", "ps", "-aq", "--no-trunc"]).split()
    containers = []
    for start in range(0, len(ids), 50):
        containers.extend(json.loads(run(["docker", "inspect", *ids[start:start + 50]])))
    images = {}
    # Read the container's platform from its immutable image, never a mutable
    # tag or the host's default platform within a multi-platform index.
    def image_key(container):
        platform = (container.get('ImageManifestDescriptor') or {}).get('platform') or {}
        selected = '/'.join(platform[k] for k in ('os', 'architecture', 'variant') if platform.get(k))
        return container['Image'], selected
    for ref, platform in {image_key(c) for c in containers}:
        try:
            argv = ['docker', 'image', 'inspect', ref] + (['--platform', platform] if platform else [])
            images[ref, platform] = json.loads(run(argv))[0]
        except RuntimeError:
            images[ref, platform] = {}
            if platform:
                # Older Docker clients may not expose --platform. Accept the
                # legacy inspection only if it describes the requested variant.
                try:
                    legacy = json.loads(run(['docker', 'image', 'inspect', ref]))[0]
                    actual = '/'.join(legacy.get(k, '') for k in ('Os', 'Architecture', 'Variant')).rstrip('/')
                    if actual == platform:
                        images[ref, platform] = legacy
                except RuntimeError:
                    pass
    services = []
    for c in containers:
        labels = c["Config"].get("Labels") or {}
        project = labels.get("com.docker.compose.project")
        image = images[image_key(c)]
        manifest = c.get('ImageManifestDescriptor') or {}
        platform = manifest.get('platform') or {"os": image.get("Os", "linux"), "architecture": image.get("Architecture"), "variant": image.get("Variant", "")}
        image_labels = (image.get("Config") or {}).get("Labels") or {}
        ports = []
        for port, bindings in (c["NetworkSettings"].get("Ports") or {}).items():
            ports.extend((b.get("HostIp", "") + ":" + b["HostPort"] + " → " + port) for b in (bindings or []))
        name = labels.get("com.docker.compose.service", c["Name"].lstrip("/"))
        repo_digests = [ref.split('@', 1)[1] for ref in (image.get('RepoDigests') or []) if '@sha256:' in ref]
        local_image = isinstance(image.get('RepoDigests'), list) and len(image['RepoDigests']) == 0
        services.append({
            "id": c["Id"], "name": name, "container": c["Name"].lstrip("/"),
            "project": project, "image": c["Config"]["Image"], "image_id": c["Image"],
            "image_manifest_digest": manifest.get('digest'),
            "image_id_kind": image_id_kind(image, c["Image"]),
            "repo_digests": repo_digests,
            "local_image": local_image,
            "version": image_version(image_labels) or image_version(manifest.get('annotations') or {}),
            "state": c["State"]["Status"], "health": c["State"].get("Health", {}).get("Status"),
            "started": c["State"].get("StartedAt"), "ports": ports,
            "restart_policy": c["HostConfig"].get("RestartPolicy", {}).get("Name"),
            "mounts": [{"destination": m["Destination"], "type": m["Type"], "rw": m["RW"]} for m in c.get("Mounts", [])],
            "working_dir": labels.get("com.docker.compose.project.working_dir"),
            "config_files": labels.get("com.docker.compose.project.config_files", "").split(",") if project else [],
            "platform": {k: platform.get(k, '') for k in ('os', 'architecture', 'variant')},
            "update": {"status": "unchecked"},
        })
    return services


def metrics(docker=True, collection=None):
    if sys.platform == 'darwin':
        return macos_metrics(docker, collection) if collection is not None else macos_metrics(docker)
    if sys.platform.startswith('linux'):
        return linux_metrics(docker, collection) if collection is not None else linux_metrics(docker)
    raise RuntimeError('Unsupported host OS: Harbour monitors Linux and macOS hosts.')


def linux_metrics(docker=True, collection=None):
    collection = collection or {}
    with open("/proc/stat") as f:
        # guest/guest_nice are already included in user/nice; only use the
        # first eight counters. Harbour keeps the baseline between polls.
        values = [int(v) for v in f.readline().split()[1:9]]
        boot_time = next((line.split()[1] for line in f if line.startswith('btime ')), None)
    with open("/proc/uptime") as f:
        uptime = float(f.read().split()[0])
    try:
        with open('/proc/sys/kernel/random/boot_id') as f:
            boot_id = f.read().strip()
    except OSError:
        boot_id = None
    boot_id = boot_id or ('btime:' + boot_time if boot_time else None)
    cores = os.cpu_count()
    counters = {'values': values, 'boot_id': boot_id, 'uptime': uptime, 'cores': cores}
    try:
        load = os.getloadavg()
    except OSError:
        load = (None, None, None)
    mem = {'MemTotal': 1, 'MemAvailable': 1}
    if collection.get('memory', True):
        with open("/proc/meminfo") as f:
            mem = {line.split(":")[0]: int(line.split()[1]) * 1024 for line in f}
    total = mem["MemTotal"]
    available = mem.get("MemAvailable", mem.get("MemFree", 0))
    disks = []
    seen = set()
    mounts = []
    if collection.get('disks', True):
        with open("/proc/mounts") as f:
            mounts = [line.split()[:3] for line in f]
    for device, escaped_mount, fs in mounts:
        mount = re.sub(r"\\([0-7]{3})", lambda m: chr(int(m[1], 8)), escaped_mount)
        if not collection.get('disks', True) or mount in collection.get('excluded_disks', []):
            continue
        if mount != "/" and (fs not in {"ext2", "ext3", "ext4", "xfs", "btrfs", "zfs", "nfs", "nfs4", "cifs"} or mount.startswith(("/var/lib/docker/", "/snap/"))):
            continue
        try:
            stat = os.statvfs(mount)
            identity = mount
            if identity in seen or not stat.f_blocks:
                continue
            seen.add(identity)
            capacity = stat.f_blocks * stat.f_frsize
            free = stat.f_bavail * stat.f_frsize
            used = (stat.f_blocks - stat.f_bfree) * stat.f_frsize
            disks.append({"mount": mount, "total": capacity, "used": used, "free": free,
                          "percent": round(100 * used / max(used + free, 1), 1)})
        except OSError:
            continue
    os_name = "Linux"
    try:
        with open("/etc/os-release") as f:
            for line in f:
                if line.startswith("PRETTY_NAME="):
                    os_name = line.strip().split("=", 1)[1].strip('"')
    except OSError:
        pass
    return {"cpu": None, "cpu_counters": counters, "boot_id": boot_id,
            **dict(zip(("load1", "load5", "load15"), load)),
            "cores": cores, "memory": {"total": total, "used": total - available,
            "percent": round(100 * (total - available) / total, 1)}, "disks": disks,
            "uptime": uptime, "os": os_name, "kernel": os.uname().release,
            "temperature": temperatures(excluded=collection['excluded_temperatures']) if collection.get('excluded_temperatures') else temperatures(),
            **(linux_hardware(excluded=collection['excluded_hardware']) if collection.get('excluded_hardware') else linux_hardware()), "timezone": timezone_info(),
            "docker": run(["docker", "version", "--format", "{{.Server.Version}}"]).strip() if docker else None}


def macos_cpu_ticks():
    """Read cumulative Mach CPU ticks once, without sampling delays or dependencies."""
    import ctypes
    lib = ctypes.CDLL('/usr/lib/libSystem.B.dylib')
    lib.mach_host_self.argtypes = []
    lib.mach_host_self.restype = ctypes.c_uint
    lib.host_statistics.argtypes = [ctypes.c_uint, ctypes.c_int, ctypes.POINTER(ctypes.c_uint),
                                    ctypes.POINTER(ctypes.c_uint)]
    lib.host_statistics.restype = ctypes.c_int
    lib.mach_port_deallocate.argtypes = [ctypes.c_uint, ctypes.c_uint]
    lib.mach_port_deallocate.restype = ctypes.c_int
    ticks, count = (ctypes.c_uint * 4)(), ctypes.c_uint(4)
    host = lib.mach_host_self()
    try:
        # HOST_CPU_LOAD_INFO: user, system, idle, nice (32-bit unsigned ticks).
        status = lib.host_statistics(host, 3, ticks, ctypes.byref(count))
        if status or count.value != 4:
            raise OSError('macOS CPU counters are unavailable')
        return list(ticks)
    finally:
        task = ctypes.c_uint.in_dll(lib, 'mach_task_self_').value
        lib.mach_port_deallocate(task, host)


def macos_memory(total, output):
    # vm_stat reports the actual page size: 4 KiB on Intel, often 16 KiB on ARM.
    page_size = re.search(r'page size of (\d+) bytes', output)
    pages = {name.strip(): int(value) for name, value in
             re.findall(r'^([^:\n]+):\s*(\d+)\.', output, re.MULTILINE)}
    if (total <= 0 or not page_size or int(page_size[1]) <= 0
            or not {'Pages free', 'Pages inactive'} <= pages.keys()):
        raise RuntimeError('macOS memory statistics are unavailable')
    # Free and inactive pages are reclaimable. Compressed memory stays counted
    # as used; this is a capacity percentage, not Activity Monitor's pressure.
    available = min(total, (pages['Pages free'] + pages['Pages inactive']) * int(page_size[1]))
    used = total - available
    return {'total': total, 'used': used, 'percent': round(100 * used / total, 1)}


def macos_disks(excluded=()):
    mounts = []
    for line in run(['/sbin/mount'], timeout=5).splitlines():
        match = re.match(r'^.+? on (.+) \(([^, )]+)(?:, (.*))?\)$', line)
        if match:
            mounts.append((match[1], match[2], set((match[3] or '').split(', '))))
    data = '/System/Volumes/Data'
    has_data = any(mount == data and fs == 'apfs' for mount, fs, _ in mounts)
    disks, seen = [], set()
    for path, fs, flags in mounts:
        # Show the writable startup volume as /, not its tiny sealed snapshot.
        mount = '/' if path == data else path
        if path == '/' and has_data:
            continue
        if mount != '/' and (fs not in {'apfs', 'hfs', 'exfat', 'msdos', 'ntfs', 'ufs', 'zfs', 'nfs', 'smbfs', 'afpfs', 'webdav', 'osxfuse', 'macfuse'}
                or path.startswith(('/System/Volumes/', '/Volumes/.timemachine/', '/Library/Developer/CoreSimulator/'))
                or 'nobrowse' in flags):
            continue
        if mount in seen or mount in excluded:
            continue
        try:
            stat = os.statvfs(path)
        except OSError:
            continue
        if not stat.f_blocks:
            continue
        seen.add(mount)
        total = stat.f_blocks * stat.f_frsize
        free = stat.f_bavail * stat.f_frsize
        # APFS capacity/free space belongs to the shared container; include
        # sibling volumes and snapshots in used space so fullness is meaningful.
        used = total - free if fs == 'apfs' else (stat.f_blocks - stat.f_bfree) * stat.f_frsize
        disks.append({'mount': mount, 'total': total, 'used': used, 'free': free,
                      'percent': round(100 * used / max(used + free, 1), 1)})
    return disks


def macos_metrics(docker=True, collection=None):
    collection = collection or {}
    boot = collection.get('boot_time') or run(['/usr/sbin/sysctl', '-n', 'kern.boottime'], timeout=5)
    match = re.search(r'sec\s*=\s*(\d+),\s*usec\s*=\s*(\d+)', boot)
    if not match:
        raise RuntimeError('macOS boot time is unavailable')
    uptime = max(0, time.time() - int(match[1]) - int(match[2]) / 1_000_000)
    boot_id = 'darwin:btime:' + match[1] + ':' + match[2]
    try:
        session = collection.get('boot_session') or run(['/usr/sbin/sysctl', '-n', 'kern.bootsessionuuid'], timeout=5).strip()
        if session:
            boot_id = 'darwin:' + session
    except (OSError, RuntimeError, subprocess.TimeoutExpired):
        pass
    cores, counters = os.cpu_count(), None
    try:
        user, system, idle, nice = macos_cpu_ticks()
        # Normalize to the existing user/nice/system/idle/iowait/irq/softirq/steal
        # schema. A wrap or reset rebaselines safely in harbour.cpu.
        counters = {'source': 'darwin', 'values': [user, nice, system, idle, 0, 0, 0, 0],
                    'boot_id': boot_id, 'uptime': uptime, 'cores': cores}
    except (OSError, AttributeError, ValueError):
        pass  # Keep other resources usable when CPU statistics are unavailable.
    total = collection.get('memory_total') or int(run(['/usr/sbin/sysctl', '-n', 'hw.memsize'], timeout=5).strip())
    memory = macos_memory(total, run(['/usr/bin/vm_stat'], timeout=5)) if collection.get('memory', True) else {'total': total, 'used': 0, 'percent': None}
    try:
        version = collection.get('os_version') or run(['/usr/bin/sw_vers', '-productVersion'], timeout=5).strip()
    except (OSError, RuntimeError, subprocess.TimeoutExpired):
        version = ''
    try:
        load = os.getloadavg()
    except OSError:
        load = (None, None, None)
    collection.update(boot_time=boot, boot_session=boot_id.removeprefix('darwin:'), memory_total=total, os_version=version)
    return {'cpu': None, 'cpu_counters': counters, 'boot_id': boot_id, 'cores': cores, 'memory': memory,
            **dict(zip(('load1', 'load5', 'load15'), load)), 'disks': macos_disks(collection.get('excluded_disks', [])) if collection.get('disks', True) else [],
            'uptime': uptime, 'os': ('macOS ' + version).strip(), 'kernel': os.uname().release,
            **(macos_hardware(collection.get('excluded_temperatures', []) + collection.get('excluded_hardware', []))
               if collection.get('excluded_temperatures') or collection.get('excluded_hardware') else macos_hardware()),
            'timezone': timezone_info(),
            'docker': run(['docker', 'version', '--format', '{{.Server.Version}}']).strip() if docker else None}


def temperature_kind(sensor):
    """Classify actual package/die readings, never infer one from a hot core."""
    # The legacy cpu_package category also contains explicitly identified SoC
    # and die aggregate channels. Preserve the exact source label in the UI.
    if sensor['id'] == 'smc:TCMb' and sensor['label'] == 'SMC · CPU die average':
        return 'cpu_package'
    chip, _, label = sensor["label"].partition(" · ")
    chip, label = chip.lower(), label.lower()
    if (chip == "coretemp" and re.fullmatch(r"(?:package|physical) id \d+", label)
            or chip in {"k10temp", "zenpower"} and label == "tdie"
            or chip.startswith("peci_cputemp") and label == "die"
            or chip in {"x86_pkg_temp", "cpu_thermal", "cpu-thermal", "soc_thermal", "soc-thermal", "package_thermal", "package-thermal", "bcm2835_thermal"}
            or sensor["id"] == "demo:cpu" and sensor["label"] == "CPU package"):
        return "cpu_package"
    if sensor.get("cpu") or chip in {"coretemp", "k10temp", "zenpower", "cpu_thermal", "cpu-thermal"} or "cpu" in chip or re.fullmatch(r"(?:bigcore\d*|littlecore)[_-]thermal", chip):
        return "cpu_auxiliary"
    return "other"


def package_order(sensor):
    # Package 0 before Package 1, etc. Never choose based on temperature.
    label = sensor["label"].lower()
    index = re.search(r"(?:package|physical) id (\d+)", label)
    return (0 if label.startswith("coretemp · ") else 1 if temperature_kind(sensor) == "cpu_package" and not label.startswith(("soc_thermal", "soc-thermal")) else 2, int(index[1]) if index else 0, label, sensor["id"])


def temperature_summary(sensors):
    sensors = [{**s, "kind": temperature_kind(s)} for s in sensors]
    packages = sorted((s for s in sensors if s["kind"] == "cpu_package"), key=package_order)
    package = packages[0] if packages else None
    return {"sensors": sensors, "package": package["celsius"] if package else None,
            "package_sensor_id": package["id"] if package else None,
            "package_label": package["label"] if package else None, "package_count": len(packages)}


def temperatures(root="/sys", excluded=()):
    """Read existing kernel sensor interfaces only; never load drivers or write sysfs."""
    sensors = []
    def read(path):
        try:
            return path.read_text().strip()
        except OSError:
            return ""
    for hw in sorted(Path(root).glob("class/hwmon/hwmon*")):
        chip = read(hw / "name") or hw.name
        # These legacy chips report voltages in temp*_input, not Celsius.
        if chip in {"asb100", "w83781d", "w83782d", "w83783s"}:
            continue
        for path in sorted(hw.glob("temp*_input")):
            stem = path.name.removesuffix("_input")
            if chip + ':' + hw.name + ':' + stem in excluded:
                continue
            if read(hw / (stem + "_fault")) == "1" or read(hw / (stem + "_enable")) == "0":
                continue
            try:
                value = float(read(path)) / 1000
                if not -40 <= value <= 180:
                    continue
                label = read(hw / (stem + "_label")) or stem
                cpu = chip in {"coretemp", "k10temp", "zenpower", "cpu_thermal", "cpu-thermal", "peci_cputemp"} or "cpu" in chip.lower()
                sensors.append({"id": chip + ":" + hw.name + ":" + stem, "label": chip + " · " + label, "celsius": round(value, 1), "cpu": cpu})
            except ValueError:
                continue
    # Thermal zones are independent of hwmon discovery (notably on ARM).
    # A zone can also be exposed via hwmon; retain just one copy of that type.
    chips = {s["label"].split(" · ")[0].lower().replace("-", "_") for s in sensors}
    for zone in sorted(Path(root).glob("class/thermal/thermal_zone*")):
        if zone.name in excluded:
            continue
        try:
            value = float(read(zone / "temp")) / 1000
            label = read(zone / "type") or zone.name
            if label.lower().replace("-", "_") in chips:
                continue
            # Intel exposes the same package through coretemp and this zone.
            if label == "x86_pkg_temp" and any(s["label"].startswith("coretemp · ") and temperature_kind(s) == "cpu_package" for s in sensors):
                continue
            if -40 <= value <= 180:
                sensors.append({"id": zone.name, "label": label, "celsius": round(value, 1), "cpu": "cpu" in label.lower() or "x86_pkg" in label.lower()})
        except ValueError:
            continue
    return temperature_summary(sensors)


def sensor_text(path):
    try:
        return path.read_text().strip()
    except (OSError, UnicodeError):
        return ''


def sensor_number(value):
    import math
    try:
        number = float(value)
        return number if math.isfinite(number) else None
    except (TypeError, ValueError, OverflowError):
        return None


def hardware_reading(identity, label, value, unit, source):
    return {'id': identity, 'label': label, 'value': round(value, 4), 'unit': unit, 'source': source}


def linux_hardware(root='/sys', excluded=()):
    """Optional read-only kernel interfaces; missing permissions never fail a poll."""
    readings, batteries = [], []
    root = Path(root)
    # Units from the Linux hwmon ABI. Keep each channel separate: rails and
    # package/SoC power often overlap and must never be added into a total.
    specs = [('fan', 'input', 1, 'RPM'), ('in', 'input', 1000, 'V'),
             ('curr', 'input', 1000, 'A'), ('power', 'input', 1e6, 'W'),
             ('power', 'average', 1e6, 'W'), ('energy', 'input', 1e6, 'J')]
    for hw in sorted(root.glob('class/hwmon/hwmon*')):
        chip = sensor_text(hw / 'name') or hw.name
        # hwmon indices can change after reboot. Use the physical device path
        # where available, stripping only the dynamically allocated hwmon tail.
        physical = re.sub(r'/hwmon/hwmon\d+$', '', str(hw.resolve()))
        try:
            physical = str(Path(physical).relative_to(root.resolve()))
        except ValueError:
            pass
        for prefix, attribute, divisor, unit in specs:
            for path in sorted(hw.glob(prefix + '*_' + attribute)):
                if 'hwmon:' + physical + ':' + chip + ':' + path.name in excluded:
                    continue
                if not re.fullmatch(prefix + r'\d+_' + attribute, path.name):
                    continue
                stem = path.name.rsplit('_', 1)[0]
                if (sensor_text(hw / (stem + '_fault')) == '1'
                        or sensor_text(hw / (stem + '_enable')) == '0'):
                    continue
                value = sensor_number(sensor_text(path))
                if value is None or unit in ('RPM', 'J') and value < 0:
                    continue
                label = sensor_text(hw / (stem + '_label')) or stem
                suffix = ' (average)' if attribute == 'average' else ''
                readings.append(hardware_reading('hwmon:' + physical + ':' + chip + ':' + path.name,
                    chip + ' · ' + label + suffix, value / divisor, unit, 'Linux hwmon'))
    by_label = {}
    for reading in readings:
        by_label.setdefault(reading['label'], []).append(reading)
    for group in by_label.values():
        if len(group) < 2:
            continue
        devices = [r['id'].rsplit(':', 2)[0].removeprefix('hwmon:') for r in group]
        short = [Path(device).name for device in devices]
        for reading, device in zip(group, short if len(set(short)) == len(short) else devices):
            reading['label'] += ' [' + device + ']'
    for device in sorted(root.glob('class/power_supply/*')):
        if sensor_text(device / 'type') != 'Battery' or sensor_text(device / 'present') == '0':
            continue
        name = device.name
        batteries.append({'name': name, 'status': sensor_text(device / 'status') or 'Unknown',
                          'condition': sensor_text(device / 'health') or 'Unknown'})
        specs = [('capacity', 1, '%', 'charge'), ('cycle_count', 1, 'cycles', 'cycles'),
                 ('voltage_now', 1e6, 'V', 'voltage'), ('current_now', 1e6, 'A', 'current'),
                 ('power_now', 1e6, 'W', 'battery power'), ('temp', 10, '°C', 'temperature'),
                 ('energy_now', 1e6, 'Wh', 'stored energy'), ('energy_full', 1e6, 'Wh', 'full energy'),
                 ('energy_full_design', 1e6, 'Wh', 'design energy'),
                 ('charge_now', 1e6, 'Ah', 'stored charge'), ('charge_full', 1e6, 'Ah', 'full charge'),
                 ('charge_full_design', 1e6, 'Ah', 'design charge')]
        values = {}
        for attribute, divisor, unit, label in specs:
            if 'battery:' + name + ':' + attribute in excluded:
                continue
            value = sensor_number(sensor_text(device / attribute))
            if value is None or (attribute == 'capacity' and not 0 <= value <= 100):
                continue
            if unit in ('cycles', 'Wh', 'Ah') and value < 0 or unit == '°C' and not -40 <= value / divisor <= 100:
                continue
            values[attribute] = value
            readings.append(hardware_reading('battery:' + name + ':' + attribute,
                name + ' · ' + label, value / divisor, unit, 'Linux battery'))
        for basis in ('energy', 'charge'):
            full, design = (values.get(basis + suffix) for suffix in ('_full', '_full_design'))
            if full is not None and design is not None and full >= 0 and design > 0:
                readings.append(hardware_reading('battery:' + name + ':capacity_health',
                    name + ' · capacity health', full / design * 100, '%', 'Full / design capacity'))
                break
    # Expose RAPL energy as energy, never mislabel a wrapping cumulative counter
    # as watts. Interval power needs a separately validated sampling strategy.
    seen = set()
    for path in sorted(root.glob('class/powercap/*/energy_uj')):
        if 'powercap:' + path.parent.name + ':energy' in excluded:
            continue
        resolved = str(path.resolve())
        if resolved in seen:
            continue
        seen.add(resolved)
        value = sensor_number(sensor_text(path))
        if value is not None and value >= 0:
            name = sensor_text(path.parent / 'name') or path.parent.name
            readings.append(hardware_reading('powercap:' + path.parent.name + ':energy',
                name + ' · accumulated energy', value / 1e6, 'J', 'Linux powercap (wrapping counter)'))
    return {'hardware': readings, 'batteries': batteries}


def smc_decode(type_, data):
    import struct
    if type_ == 'flt ' and len(data) == 4:
        value = struct.unpack('<f', data)[0]
    elif type_ == 'sp78' and len(data) == 2:
        value = int.from_bytes(data, 'big', signed=True) / 256
    elif type_ == 'fpe2' and len(data) == 2:
        value = int.from_bytes(data, 'big') / 4
    elif type_ in {'ui8 ', 'ui16', 'ui32', 'ui64', 'si8 ', 'si16', 'si32', 'si64'}:
        width = {'8 ': 1, '16': 2, '32': 4, '64': 8}[type_[2:]]
        if len(data) != width:
            return None
        value = int.from_bytes(data, 'big', signed=type_.startswith('si'))
    else:
        return None
    return sensor_number(value)


class MacSMC:
    """Small read-only AppleSMC client. No key enumeration or write operation."""
    def __init__(self):
        import ctypes as C
        self.C = C
        u8, u16, u32 = C.c_uint8, C.c_uint16, C.c_uint32
        class Version(C.Structure):
            _fields_ = [('major', u8), ('minor', u8), ('build', u8), ('reserved', u8), ('release', u16)]
        class Limit(C.Structure):
            _fields_ = [('version', u16), ('length', u16), ('cpu', u32), ('gpu', u32), ('memory', u32)]
        class Info(C.Structure):
            _fields_ = [('size', u32), ('type', u32), ('attributes', u8)]
        class Request(C.Structure):
            _fields_ = [('key', u32), ('version', Version), ('limit', Limit), ('info', Info),
                        ('result', u8), ('status', u8), ('command', u8), ('index', u32), ('data', u8 * 32)]
        self.Request = Request
        io = C.CDLL('/System/Library/Frameworks/IOKit.framework/IOKit')
        libc = C.CDLL('/usr/lib/libSystem.B.dylib')
        def bind(name, ret, args):
            fn = getattr(io, name)
            fn.restype, fn.argtypes = ret, args
            return fn
        matching = bind('IOServiceMatching', C.c_void_p, [C.c_char_p])
        services = bind('IOServiceGetMatchingServices', C.c_int, [u32, C.c_void_p, C.POINTER(u32)])
        next_ = bind('IOIteratorNext', u32, [u32])
        name_ = bind('IORegistryEntryGetName', C.c_int, [u32, C.c_char_p])
        release = bind('IOObjectRelease', C.c_int, [u32])
        open_ = bind('IOServiceOpen', C.c_int, [u32, u32, u32, C.POINTER(u32)])
        self.close = bind('IOServiceClose', C.c_int, [u32])
        self.call = bind('IOConnectCallStructMethod', C.c_int,
                         [u32, u32, C.c_void_p, C.c_size_t, C.c_void_p, C.POINTER(C.c_size_t)])
        iterator, self.conn = u32(), u32()
        if services(0, matching(b'AppleSMC'), C.byref(iterator)):
            raise OSError('SMC services unavailable')
        try:
            while True:
                device = next_(iterator)
                if not device:
                    break
                try:
                    name = C.create_string_buffer(128)
                    name_(device, name)
                    if name.value not in (b'AppleSMCKeysEndpoint', b'AppleSMC'):
                        continue
                    if not open_(device, u32.in_dll(libc, 'mach_task_self_').value, 0, C.byref(self.conn)) and self.conn.value:
                        break
                finally:
                    release(device)
        finally:
            release(iterator)
        if not self.conn.value:
            raise OSError('SMC endpoint unavailable')

    def query(self, request):
        if request.command not in (5, 9):
            raise ValueError('Only sensor reads are supported')
        C = self.C
        out, size = self.Request(), C.c_size_t(C.sizeof(self.Request))
        error = self.call(self.conn, 2, C.byref(request), C.sizeof(request), C.byref(out), C.byref(size))
        if error or out.result or size.value != C.sizeof(out):
            raise OSError('SMC key unavailable')
        return out

    def read(self, key):
        code = int.from_bytes(key.encode('ascii'), 'big')
        info = self.query(self.Request(key=code, command=9)).info
        if not 0 < info.size <= 32:
            return None
        data = bytes(self.query(self.Request(key=code, info=info, command=5)).data[:info.size])
        type_ = int(info.type).to_bytes(4, 'big').decode('ascii')
        return smc_decode(type_, data)


def macos_smc(chip='', excluded=()):
    temps, readings = [], []
    client = MacSMC()
    try:
        def read(key):
            if 'smc:' + key in excluded:
                return None
            try:
                return sensor_number(client.read(key))
            except (OSError, ValueError, UnicodeError):
                return None
        # SMC mappings are model-dependent and undocumented by Apple. Only
        # known channels are named; unknown channels are not guessed by prefix.
        temperature_keys = [('TCMb', 'SMC · CPU die average', True),
                            ('TCMz', 'SMC · CPU die maximum', True),
                            ('TB0T', 'SMC · Battery', False)]
        if 'Intel' in chip:
            temperature_keys += [('TC0P', 'SMC · CPU proximity', True), ('TC0D', 'SMC · CPU die', True),
                                 ('TG0P', 'SMC · GPU proximity', False), ('TG0D', 'SMC · GPU die', False)]
        if chip == 'Apple M1 Max':
            temperature_keys += [(key, 'SMC · GPU sensor ' + str(i + 1), False)
                                 for i, key in enumerate(('Tg05', 'Tg0D', 'Tg0L', 'Tg0T'))]
        for key, label, cpu in temperature_keys:
            value = read(key)
            if value is not None and -40 <= value <= 180:
                temps.append({'id': 'smc:' + key, 'label': label, 'celsius': round(value, 1), 'cpu': cpu})
        count = read('FNum')
        for i in range(int(count) if count is not None and count.is_integer() and 0 <= count <= 16 else 0):
            key = 'F' + format(i, 'X') + 'Ac'
            value = read(key)
            if value is not None and 0 <= value <= 100000:
                readings.append(hardware_reading('smc:' + key, 'Fan ' + str(i + 1), value, 'RPM', 'Apple SMC'))
        for key, label, unit in [('PSTR', 'System power estimate', 'W'), ('PDTR', 'DC input power', 'W'),
                                 ('VD0R', 'DC input voltage', 'V'), ('ID0R', 'DC input current', 'A')]:
            value = read(key)
            if value is not None and 0 <= value <= 10000:
                readings.append(hardware_reading('smc:' + key, label, value, unit, 'Apple SMC · ' + key))
    finally:
        client.close(client.conn)
    return temps, readings


def macos_battery():
    import plistlib
    from xml.parsers.expat import ExpatError
    raw = run(['/usr/sbin/ioreg', '-a', '-r', '-c', 'AppleSmartBattery'], timeout=3)
    try:
        data = plistlib.loads(raw.encode())
    except (ValueError, ExpatError, OverflowError):
        return [], []
    readings, batteries = [], []
    for index, device in enumerate(data if isinstance(data, list) else []):
        if not isinstance(device, dict) or not device.get('BatteryInstalled'):
            continue
        name = 'Battery ' + str(index + 1)
        status = ('Charging' if device.get('IsCharging') else 'Full' if device.get('FullyCharged')
                  else 'External power' if device.get('ExternalConnected') else 'Discharging')
        batteries.append({'name': name, 'status': status, 'condition': 'Unknown'})
        def add(field, value, unit, label):
            value = sensor_number(value)
            if value is not None:
                readings.append(hardware_reading('battery:mac:' + str(index) + ':' + field,
                    name + ' · ' + label, value, unit, 'macOS battery'))
        current, maximum = (sensor_number(device.get(k)) for k in ('CurrentCapacity', 'MaxCapacity'))
        if current is not None and maximum is not None and maximum > 0 and 0 <= current <= maximum:
            add('capacity', current / maximum * 100, '%', 'charge')
        cycles = sensor_number(device.get('CycleCount'))
        if cycles is not None and cycles >= 0:
            add('cycles', cycles, 'cycles', 'cycles')
        voltage = sensor_number(device.get('Voltage'))
        if voltage is not None and 0 < voltage < 100000:
            add('voltage', voltage / 1000, 'V', 'voltage')
        raw_current = device.get('Amperage')
        if type(raw_current) is int:
            # ioreg may serialize signed milliamps as unsigned 64-bit values.
            if 2 ** 63 <= raw_current < 2 ** 64:
                raw_current -= 2 ** 64
            if abs(raw_current) < 100000:
                add('current', raw_current / 1000, 'A', 'current (+ charging)')
                if voltage is not None and 0 < voltage < 100000:
                    add('power', voltage * raw_current / 1e6, 'W', 'battery power (+ charging)')
        # Modern macOS MaxCapacity is often a percentage. Only compare raw
        # capacity fields with a known matching mAh design field.
        full, design = (sensor_number(device.get(k)) for k in ('AppleRawMaxCapacity', 'DesignCapacity'))
        if full is not None and design is not None and full >= 0 and design > 0:
            add('health', full / design * 100, '%', 'capacity health')
    return readings, batteries


def macos_hardware(excluded=()):
    temps, readings, batteries = [], [], []
    try:
        chip = run(['/usr/sbin/sysctl', '-n', 'machdep.cpu.brand_string'], timeout=3).strip()
    except (OSError, RuntimeError, subprocess.TimeoutExpired):
        chip = ''
    try:
        temps, readings = macos_smc(chip, excluded) if excluded else macos_smc(chip)
    except (OSError, ValueError, AttributeError):
        pass
    try:
        battery_readings, batteries = macos_battery()
        readings.extend(r for r in battery_readings if r['id'] not in excluded)
    except (OSError, ValueError, RuntimeError, subprocess.TimeoutExpired):
        pass
    return {'temperature': temperature_summary(temps), 'hardware': readings, 'batteries': batteries}


def timezone_info():
    name = None
    resolved = os.path.realpath("/etc/localtime")
    if "/zoneinfo/" in resolved:
        name = resolved.split("/zoneinfo/", 1)[1]
    if not name:
        try:
            with open("/etc/timezone") as file:
                name = file.read().strip() or None
        except OSError:
            pass
    if not name:
        try:
            name = run(["timedatectl", "show", "-p", "Timezone", "--value"], timeout=3).strip() or None
        except (OSError, RuntimeError, subprocess.TimeoutExpired):
            pass
    # datetime uses the host's local timezone, independent of the dashboard's TZ.
    local = datetime.datetime.now().astimezone()
    offset = local.strftime("%z")
    return {"name": name, "abbreviation": local.tzname(), "offset": offset[:3] + ":" + offset[3:],
            "local_time": local.isoformat(timespec="seconds")}


def platform_matches(platform, candidate):
    if not all(platform.get(k) and platform[k] == candidate.get(k) for k in ('os', 'architecture')):
        return False
    default = 'v8' if platform['architecture'] == 'arm64' else ''
    variant = platform.get('variant') or default
    return not variant or variant == (candidate.get('variant') or default)


def remote_image_identity(manifest, platform):
    """Keep both digests and annotations from the selected platform only."""
    entries = manifest if isinstance(manifest, list) else [manifest]
    matches = []
    for entry in entries:
        descriptor = entry.get('Descriptor') or {}
        remote_platform = descriptor.get('platform') or {}
        if remote_platform and not platform_matches(platform, remote_platform):
            continue
        if not remote_platform and len(entries) > 1:
            continue
        data = entry.get('SchemaV2Manifest') or entry.get('OCIManifest') or entry
        config = data.get('config', {}).get('digest')
        if config:
            matches.append((config, descriptor.get('digest'), image_version(data.get('annotations') or {}), bool(remote_platform)))
    if len(set(matches)) != 1:
        return None
    config, manifest_digest, version, platform_verified = matches[0]
    return dict(digest=config, manifest_digest=manifest_digest, version=version, platform_verified=platform_verified)


def remote_config_digest(manifest, platform):
    identity = remote_image_identity(manifest, platform)
    return identity['digest'] if identity else None


def parse_image_ref(image):
    ref = image.split('@', 1)[0].strip()
    if not ref:
        return None
    parts = ref.split('/')
    if len(parts) > 1 and ('.' in parts[0] or ':' in parts[0] or parts[0] == 'localhost'):
        registry = parts[0]
        repo_tag = '/'.join(parts[1:])
    else:
        registry = 'registry-1.docker.io'
        repo_tag = ref if '/' in ref else 'library/' + ref
    if registry in ('docker.io', 'index.docker.io', 'registry.hub.docker.com'):
        registry = 'registry-1.docker.io'
        if '/' not in repo_tag:
            repo_tag = 'library/' + repo_tag
    last = repo_tag.rsplit('/', 1)[-1]
    if ':' in last:
        repo, tag = repo_tag.rsplit(':', 1)
    else:
        repo, tag = repo_tag, 'latest'
    if not repo or not tag:
        return None
    return registry, repo, tag


def is_rate_limit_error(message):
    text = str(message or '').lower()
    return any(token in text for token in ('toomanyrequests', 'too many requests', 'pull rate limit', 'rate limit'))


def registry_head_digest(image, timeout=15):
    """Fetch Docker-Content-Digest via HEAD so unchanged public images consume no pull quota."""
    import urllib.error
    import urllib.parse
    import urllib.request
    parsed = parse_image_ref(image)
    if not parsed:
        return 'fallback', None
    registry, repo, tag = parsed
    accept = (
        'application/vnd.oci.image.index.v1+json, '
        'application/vnd.docker.distribution.manifest.list.v2+json, '
        'application/vnd.oci.image.manifest.v1+json, '
        'application/vnd.docker.distribution.manifest.v2+json'
    )
    url = f'https://{registry}/v2/{repo}/manifests/{tag}'

    def head(headers):
        req = urllib.request.Request(url, method='HEAD', headers=headers)
        with urllib.request.urlopen(req, timeout=timeout) as resp:
            digest = (resp.headers.get('Docker-Content-Digest') or '').strip()
            if re.fullmatch(r'sha256:[a-f0-9]{64}', digest):
                return 'ok', digest
            return 'fallback', None

    try:
        return head({'Accept': accept})
    except urllib.error.HTTPError as exc:
        if exc.code == 429:
            return 'rate_limited', 'toomanyrequests: Registry pull rate limit reached.'
        if exc.code != 401:
            return 'fallback', None
        challenge = exc.headers.get('Www-Authenticate') or ''
        if not challenge.lower().startswith('bearer '):
            return 'fallback', None
        params = dict(re.findall(r'(\w+)="([^"]*)"', challenge))
        realm = params.pop('realm', '')
        if not realm.startswith('https://'):
            return 'fallback', None
        try:
            query = urllib.parse.urlencode(params)
            token_url = realm + (('?' + query) if query else '')
            with urllib.request.urlopen(token_url, timeout=timeout) as resp:
                data = json.loads(resp.read(65536))
            token = data.get('token') or data.get('access_token')
            if not isinstance(token, str) or not token:
                return 'fallback', None
            return head({'Accept': accept, 'Authorization': 'Bearer ' + token})
        except urllib.error.HTTPError as token_exc:
            if token_exc.code == 429:
                return 'rate_limited', 'toomanyrequests: Registry pull rate limit reached.'
            return 'fallback', None
        except Exception:
            return 'fallback', None
    except Exception:
        return 'fallback', None


def registry_candidate(service, deadline, index_digest=None):
    image, platform = service['image'], service['platform']
    remaining = deadline - time.monotonic()
    if remaining <= 0:
        return {'error': 'Image check time budget exhausted.', 'deferred': True}
    raw = json.loads(run(['docker', 'manifest', 'inspect', '--verbose', image], timeout=min(45, remaining)))
    identity = remote_image_identity(raw, platform)
    if not identity:
        return {'error': 'Registry did not return an unambiguous image for this platform.'}
    if index_digest:
        identity['index_digest'] = index_digest
    if running_image_match(service, identity):
        identity['version'] = service.get('version') or identity['version']
        identity['platform_verified'] = True
    remaining = deadline - time.monotonic()
    if remaining > 0 and (not identity['platform_verified'] or not identity['version'] and not running_image_match(service, identity)):
        config = registry_config(image, identity['manifest_digest'], min(20, remaining))
        identity['platform_verified'] = identity['platform_verified'] or platform_matches(platform, config)
        identity['version'] = identity['version'] or image_version((config.get('config') or {}).get('Labels') or {})
    return identity


def check_updates(services, deadline=None, known_updates=None):
    cache = {}
    head_cache = {}
    rate_limited_registries = set()
    known_updates = known_updates or {}
    deadline = time.monotonic() + 720 if deadline is None else deadline
    for s in services:
        image = s['image']
        if '@sha256:' in image or image.startswith('sha256:'):
            s['update'] = {'status': 'pinned', 'checked': time.time()}
            continue
        if s.get('local_image'):
            s['update'] = {'status': 'local', 'checked': time.time(),
                           'reason': 'Locally built image; no remote registry digest to check.'}
            continue
        parsed = parse_image_ref(image)
        registry = parsed[0] if parsed else ''
        key = (image, json.dumps(s['platform'], sort_keys=True))
        known_key = json.dumps([image, s['platform']], sort_keys=True)
        known = known_updates.get(known_key)
        use_head = bool(s.get('repo_digests') or (known and known.get('index_digest')))
        head_digest = None
        if key not in cache and use_head:
            if registry and registry in rate_limited_registries:
                cache[key] = {'error': 'Registry rate limit reached (429 toomanyrequests). Retrying automatically later.', 'rate_limited': True}
            else:
                if image not in head_cache:
                    remaining = deadline - time.monotonic()
                    if remaining <= 0:
                        head_cache[image] = ('deferred', 'Image check time budget exhausted.')
                    else:
                        head_cache[image] = registry_head_digest(image, timeout=min(15, remaining))
                head_state, head_value = head_cache[image]
                if head_state == 'deferred':
                    cache[key] = {'error': head_value, 'deferred': True}
                elif head_state == 'rate_limited':
                    if registry:
                        rate_limited_registries.add(registry)
                    cache[key] = {'error': head_value, 'rate_limited': True}
                elif head_state == 'ok':
                    head_digest = head_value
                    if head_digest in (s.get('repo_digests') or ()) or head_digest in (s.get('image_manifest_digest'), s.get('image_id')):
                        # Same digest as the running image; skip manifest GET to preserve registry rate limits.
                        cache[key] = {'index_digest': head_digest, 'digest': s.get('image_id'),
                                      'manifest_digest': s.get('image_manifest_digest'),
                                      'version': s.get('version'), 'platform_verified': True}
                    elif known and known.get('index_digest') == head_digest:
                        # Remote tag digest unchanged since the last full inspect; reuse cached platform metadata.
                        cache[key] = dict(known)
        if key not in cache:
            if registry and registry in rate_limited_registries:
                cache[key] = {'error': 'Registry rate limit reached (429 toomanyrequests). Retrying automatically later.', 'rate_limited': True}
            else:
                try:
                    cache[key] = registry_candidate(s, deadline, index_digest=head_digest)
                except Exception as exc:
                    message = str(exc)[:400]
                    limited = is_rate_limit_error(message)
                    if limited and registry:
                        rate_limited_registries.add(registry)
                    cache[key] = {'error': message, **({'rate_limited': True} if limited else {})}
                else:
                    if is_rate_limit_error(cache[key].get('error')):
                        if registry:
                            rate_limited_registries.add(registry)
                        cache[key]['rate_limited'] = True
        result = cache[key]
        if result.get('platform_verified') is False and not running_image_match(s, result):
            result = {'error': 'Could not verify the registry image platform.'}
        s['update'] = classify_update(s, {**result, 'checked': time.time(), 'status': 'unknown' if 'error' in result else 'available'})
    return services


def plan(services, action, targets):
    if action == 'prune':
        if targets:
            raise ValueError('System prune applies to the whole server, not selected services')
        return [{'argv': ['docker', 'system', 'prune', '--force'], 'cwd': None, 'label': 'Docker system prune'}]
    if action == "pull_up":
        # Validate both phases first; finish every pull before any apply.
        apply = plan(services, "up", targets)
        return plan(services, "pull", targets) + apply
    if action not in {"pull", "up", "restart", "start", "stop"}:
        raise ValueError("Unsupported action")
    if not targets or len(targets) > 200:
        raise ValueError("Select between 1 and 200 targets")
    groups = {}
    for s in services:
        if s["project"]:
            groups.setdefault(s["project"], []).append(s)
    selected = {}
    whole_groups = set()
    for target in targets:
        if target.startswith("group:"):
            project = target[6:]
            if project not in groups:
                raise ValueError("The Compose project no longer exists; refresh first")
            whole_groups.add(project)
            for s in groups[project]:
                selected[s["id"]] = s
        else:
            match = next((s for s in services if s["id"] == target), None)
            if not match:
                raise ValueError("A container changed; refresh before trying again")
            selected[match["id"]] = match
    commands = []
    for project in sorted({s["project"] for s in selected.values() if s["project"]}):
        members = [s for s in selected.values() if s["project"] == project]
        if not re.fullmatch(r"[a-z0-9][a-z0-9_-]*", project) or any(
            not re.fullmatch(r"[a-zA-Z0-9][a-zA-Z0-9_.-]*", s["name"]) for s in members
        ):
            raise ValueError("Invalid Compose project or service metadata")
        sample = members[0]
        cwd, files = sample.get("working_dir"), sample.get("config_files", [])
        if not cwd or not os.path.isabs(cwd) or not files or any(not os.path.isabs(f) for f in files):
            raise ValueError("Compose paths are missing for " + project + ". Restore its original Compose files on the host.")
        if any((s.get("working_dir"), s.get("config_files")) != (cwd, files) for s in members):
            raise ValueError("Inconsistent Compose metadata; reconcile the project on the host first")
        argv = ["docker", "compose", "--project-directory", cwd, "-p", project]
        for file in files:
            argv.extend(["-f", file])
        argv += {"pull": ["pull"], "up": ["up", "-d"], "restart": ["restart"], "start": ["start"], "stop": ["stop"]}[action]
        if project not in whole_groups:
            argv += ["--no-deps"] if action in {"up", "restart"} else []
            argv += sorted({s["name"] for s in members})
        commands.append({"argv": argv, "cwd": cwd, "label": project})
    for s in selected.values():
        if s["project"]:
            continue
        if action == "up":
            raise ValueError("Apply requires a Compose project; standalone containers must be recreated using their original deployment definition")
        argv = ["docker", "pull", s["image"]] if action == "pull" else ["docker", action, s["id"]]
        commands.append({"argv": argv, "cwd": None, "label": s["container"]})
    return commands


def execute_docker_step(command, verb, emit):
    timeout = 1800 if verb == 'pull' else 300
    for attempt in range(2):
        try:
            if emit:
                return run_stream(command['argv'], emit, timeout=timeout, cwd=command['cwd'])
            return run(command['argv'], timeout=timeout, cwd=command['cwd'])
        except RuntimeError as exc:
            transient = ('tls handshake timeout', 'i/o timeout', 'connection reset by peer',
                         'unexpected eof', 'temporary failure in name resolution',
                         '502 bad gateway', '503 service unavailable', '504 gateway timeout')
            if verb != 'pull' or attempt or not any(message in str(exc).lower() for message in transient):
                raise
            if emit:
                emit({'kind': 'output', 'text': '\nTemporary registry failure. Retrying this pull once.\n'})
            time.sleep(2)


def ssh_session_processes(output):
    """Require an authenticated sshd child and its root-owned privileged parent."""
    processes = {}
    for line in output.splitlines():
        parts = line.split(None, 9)
        if len(parts) != 10 or Path(parts[8]).name not in ('sshd', 'sshd-session'):
            continue
        try:
            pid, parent, uid = map(int, parts[:3])
            started = datetime.datetime.strptime(' '.join(parts[3:8]), '%a %b %d %H:%M:%S %Y').replace(tzinfo=datetime.timezone.utc).timestamp()
        except ValueError:
            continue
        processes[pid] = dict(pid=pid, parent=parent, uid=uid, started=started, title=parts[9])
    sessions = {}
    for process in processes.values():
        match = re.fullmatch(r'sshd(?:-session)?: ([^\s@]+)@(\S+)', process['title'])
        if not match:
            continue
        parent = processes.get(process['parent'])
        if (not parent or parent['uid'] != 0 or
                parent['title'] not in ('sshd: '+match[1]+' [priv]', 'sshd-session: '+match[1]+' [priv]')):
            continue
        sessions[parent['pid']] = dict(pid=str(parent['pid']), username=match[1],
            process_started_at=parent['started'], terminal=match[2])
    return list(sessions.values())


def current_ssh_sessions():
    """Read-only host snapshot; no collector upgrade or privileged command needed."""
    try:
        if sys.platform == 'linux':
            boot = Path('/proc/sys/kernel/random/boot_id').read_text().strip()
            mounts = Path('/proc/mounts').read_text()
            if re.search(r'\bhidepid=(?:[12]|invisible|noaccess)\b', mounts):
                return dict(state='unavailable', detail='Host process visibility is restricted.')
        elif sys.platform == 'darwin':
            boot = run(['/usr/sbin/sysctl', '-n', 'kern.bootsessionuuid'], timeout=2).strip()
        else:
            return dict(state='unavailable', detail='Live SSH verification is unavailable on this host.')
        result = subprocess.run(['ps', '-ax', '-o', 'pid=,ppid=,uid=,lstart=,comm=,args='],
            capture_output=True, text=True, timeout=2, env={**os.environ, 'LC_ALL': 'C', 'TZ': 'UTC'})
        if result.returncode or len(result.stdout) > 2_000_000 or not boot:
            raise ValueError('Incomplete process snapshot')
        sessions = ssh_session_processes(result.stdout)
        if len(sessions) > 256:
            raise ValueError('Session snapshot exceeds the limit')
        return dict(state='ok', checked_at=time.time(), boot_id=boot, sessions=sessions, scope='ssh')
    except Exception:
        return dict(state='unavailable', detail='The host could not verify its current SSH sessions.')


def login_events(acknowledgement=None, include_os=False):
    result = collected_login_events(acknowledgement)
    result['current_sessions'] = current_ssh_sessions()
    if include_os:
        result['os_sessions'] = current_os_sessions()
    return result


def collected_login_events(acknowledgement=None):
    """Bounded local exchange; never needs sudo or an extra SSH connection."""
    import socket
    def exchange(ack):
        with socket.socket(socket.AF_UNIX, socket.SOCK_STREAM) as connection:
            connection.settimeout(3)
            deadline = time.monotonic() + 3
            connection.connect('/var/run/harbour-logins/collector.sock')
            connection.sendall(json.dumps({'operation': 'exchange', 'acknowledgement': ack}).encode() + b'\n')
            data = bytearray()
            while not data.endswith(b'\n'):
                remaining = deadline - time.monotonic()
                if remaining <= 0:
                    raise TimeoutError('Collector exchange timed out')
                connection.settimeout(remaining)
                chunk = connection.recv(65536)
                if not chunk:
                    raise ValueError('Collector response was incomplete')
                data.extend(chunk)
                if len(data) > 1500000:
                    raise ValueError('Collector response exceeded the size limit')
            return json.loads(data)
    try:
        result = exchange(acknowledgement)
        if result.get('error') == 'Invalid acknowledgement' and acknowledgement:
            result = exchange(None)
            result['ack_warning'] = 'Previous acknowledgement was rejected; collector may have been replaced.'
        if result.get('error'):
            raise ValueError(result['error'])
        return result
    except FileNotFoundError:
        return {'state': 'not_installed', 'detail': 'Install the Harbour login collector on this host to record authentication events.'}
    except PermissionError:
        return {'state': 'permission_denied', 'detail': 'This SSH account cannot read the login collector socket. Check the installed reader account.'}
    except Exception as exc:
        return {'state': 'error', 'detail': str(exc)[:500]}


class ResourceSampler:
    """Session/local-service cache. Only explicit requests cause SSH-mode samples."""
    def __init__(self):
        self.options = None
        self.disks = []
        self.disk_at = None
        self.disk_due = 0
        self.platform_cache = {}

    def sample(self, options=None):
        options = options or {}
        if self.options != options:
            self.options = json.loads(json.dumps(options))
            self.disk_due = 0
        now, tick = time.time(), time.monotonic()
        disk_seconds = options.get('disk_seconds', 300)
        disk_due = tick >= self.disk_due
        collection = {**self.platform_cache, **options, 'disks': disk_due}
        result = metrics(docker=False, collection=collection)
        self.platform_cache = {k: collection[k] for k in ('boot_time', 'boot_session', 'memory_total', 'os_version') if k in collection}
        if disk_due:
            self.disks, self.disk_at = result['disks'], now
            self.disk_due = tick + max(15, min(3600, disk_seconds))
        result['disks'] = self.disks
        result['measured_at'] = now
        result['disk_measured_at'] = self.disk_at
        result['disks_sampled'] = disk_due
        result['boot_id'] = result.get('boot_id') or (result.get('cpu_counters') or {}).get('boot_id')
        result['boot_at'] = now - result['uptime']
        return result


resource_sampler = ResourceSampler()


def recorder_exchange(request):
    """Private Unix socket carried inside the existing pinned SSH session."""
    import socket
    try:
        with socket.socket(socket.AF_UNIX) as connection:
            connection.settimeout(5)
            path = ('/Library/Application Support/HarbourResources/recorder.sock' if sys.platform == 'darwin'
                    else '/var/run/harbour-resources/recorder.sock')
            connection.connect(path)
            message = {'acknowledgement': request.get('recorder_ack'), 'settings': request.get('collection', {})}
            connection.sendall(json.dumps(message).encode() + b'\n')
            data = bytearray()
            while not data.endswith(b'\n'):
                chunk = connection.recv(65536)
                if not chunk or len(data) + len(chunk) > 6_000_000:
                    raise ValueError('Incomplete or oversized recorder response')
                data.extend(chunk)
            result = json.loads(data)
            if not isinstance(result, dict) or result.get('protocol') != 1 or result.get('error'):
                raise ValueError('Recorder protocol unavailable')
            return result
    except (FileNotFoundError, ConnectionRefusedError):
        installed = Path('/usr/local/libexec/harbour-resources/installed.json').exists()
        return {'mode': 'fallback' if installed else 'remote', 'state': 'unavailable' if installed else 'not_installed'}
    except (OSError, ValueError):
        return {'mode': 'fallback', 'state': 'error', 'detail': 'Local recorder could not be read; using remote probes.'}


def harbour_block_leaves(device, depth=0):
    """Resolve dm/md layers without adding the same traffic at each layer."""
    if depth > 8:
        raise ValueError('Block device nesting exceeds measurement limit')
    root = Path('/sys/dev/block') / device
    if (root / 'partition').exists():
        root = root.resolve().parent
    children = list((root / 'slaves').iterdir())
    if children:
        leaves = set()
        for child in children:
            leaves.update(harbour_block_leaves((child / 'dev').read_text().strip(), depth+1))
        return leaves
    return {(root / 'dev').read_text().strip()}


def harbour_cgroup_footprint(directory):
    """Read a dedicated Linux service/container group, including child processes."""
    root = Path(directory)
    try:
        boot = Path('/proc/sys/kernel/random/boot_id').read_text().strip()
        memory = int((root / 'memory.current').read_text())
        memory_stat = dict(line.split() for line in (root / 'memory.stat').read_text().splitlines())
        def optional_counter(name):
            try:
                return int((root/name).read_text())
            except (OSError, ValueError):
                return None
        devices = []
        try:
            lines = (root / 'io.stat').read_text().splitlines()
        except OSError:
            lines = None
        for line in lines or []:
            device, *fields = line.split()
            values = dict(item.split('=', 1) for item in fields)
            try:
                leaves = harbour_block_leaves(device)
            except (OSError, ValueError):
                leaves = None
            devices.append({'device': device, 'read_bytes': int(values.get('rbytes', 0)),
                            'write_bytes': int(values.get('wbytes', 0)), 'leaves': sorted(leaves) if leaves is not None else None})
        # Avoid counting a write once on dm/md and again on its backing device.
        known = {d['device'] for d in devices}
        selected = [d for d in devices if d['leaves'] == [d['device']]]
        certain = lines is not None and all(d['leaves'] is not None and set(d['leaves']) <= known for d in devices)
        return {'scope': 'cgroup', 'identity': boot+':'+str(root.stat().st_ino),
                'sampled_at': time.time(), 'clock': time.monotonic(),
                'memory_bytes': memory, 'cache_bytes': int(memory_stat['file']) if 'file' in memory_stat else None,
                'app_bytes': int(memory_stat['anon']) if 'anon' in memory_stat else None,
                'kernel_bytes': int(memory_stat['kernel']) if 'kernel' in memory_stat else None,
                'dirty_cache_bytes': int(memory_stat['file_dirty']) if 'file_dirty' in memory_stat else None,
                'writeback_bytes': int(memory_stat['file_writeback']) if 'file_writeback' in memory_stat else None,
                'memory_limit_bytes': optional_counter('memory.max'), 'memory_peak_bytes': optional_counter('memory.peak'),
                'read_bytes': sum(d['read_bytes'] for d in selected) if certain else None,
                'write_bytes': sum(d['write_bytes'] for d in selected) if certain else None,
                'devices': devices, 'io_available': certain,
                'detail': 'Service/container and children; memory includes file cache.' if certain else
                          'Block I/O unavailable or backing-device counters cannot be distinguished. Memory remains available.'}
    except (OSError, ValueError, KeyError):
        return None


def harbour_self_footprint(allow_cgroup=True):
    """Never substitute whole-machine counters for Harbour's own footprint."""
    if sys.platform == 'linux':
        try:
            group = next((line[3:] for line in Path('/proc/self/cgroup').read_text().splitlines() if line.startswith('0::')), '')
            # A namespaced container root is dedicated; a host root/user slice is not.
            if allow_cgroup and ((group == '/' and Path('/.dockerenv').exists()) or 'harbour' in group.lower()):
                result = harbour_cgroup_footprint(Path('/sys/fs/cgroup') / group.lstrip('/'))
                if result:
                    return result
            fields = Path('/proc/self/stat').read_text().rsplit(')', 1)[1].split()
            values = dict(line.split(': ', 1) for line in Path('/proc/self/io').read_text().splitlines())
            memory = int(Path('/proc/self/statm').read_text().split()[1])*os.sysconf('SC_PAGE_SIZE')
            return {'scope': 'process', 'identity': Path('/proc/sys/kernel/random/boot_id').read_text().strip()+':'+str(os.getpid())+':'+fields[19],
                    'sampled_at': time.time(), 'clock': time.monotonic(), 'memory_bytes': memory, 'cache_bytes': None,
                    'read_bytes': int(values['read_bytes']), 'write_bytes': int(values['write_bytes']),
                    'io_available': True, 'devices': [],
                    'detail': 'This process only; child processes and external logging are excluded. Writes are bytes charged by the kernel, not NAND wear.'}
        except (OSError, ValueError, KeyError, StopIteration, IndexError):
            pass
    return {'scope': 'unavailable', 'sampled_at': time.time(), 'io_available': False,
            'detail': 'Scoped memory and disk I/O counters are unavailable on this host.'}


def harbour_collector_footprints():
    result = {}
    for key, unit in [('resources', 'harbour-resources.service'), ('logins', 'harbour-logins.service')]:
        value = harbour_cgroup_footprint(Path('/sys/fs/cgroup/system.slice') / unit) if sys.platform == 'linux' else None
        result[key] = value or {'scope': 'unavailable', 'sampled_at': time.time(), 'io_available': False,
                                'detail': 'Collector service counters unavailable: not installed, a different service path, or unsupported OS/cgroup version.'}
    return result


def resource_response(request):
    recorded = recorder_exchange(request)
    latest = recorded.pop('latest', None)
    samples = recorded.pop('samples', [])
    if latest and time.time() - latest.get('measured_at', 0) <= max(120, recorded.get('sample_seconds', 60) * 2 + 15):
        result = {'metrics': latest, 'samples': samples, 'recording': {**recorded, 'mode': 'local'}}
    else:
        if recorded.get('protocol') == 1:
            recorded.update(mode='fallback', state='stale', detail='Recorder has no fresh sample; using remote probes.')
        result = {'metrics': resource_sampler.sample(request.get('collection')), 'samples': samples, 'recording': recorded}
    result['logins'] = login_events(request.get('logins_ack'), request.get('login_os_sessions', False))
    result['harbour_footprint'] = {'probe': harbour_self_footprint(allow_cgroup=False), **harbour_collector_footprints()}
    return result


def serve_resources():
    # A session-bound probe, not an installed daemon. EOF closes it; no detached
    # children or background sampler remain after SSH disconnects.
    for line in iter(lambda: sys.stdin.buffer.readline(262145), b''):
        try:
            if len(line) > 262144:
                break
            request = json.loads(line)
            print(json.dumps({'ready': True}), flush=True)
            result = {'logins': login_events(request.get('logins_ack'), request.get('login_os_sessions', False))} if request.get('operation') == 'logins' else resource_response(request)
        except Exception as exc:
            result = {'error': str(exc)[:1000]}
        print(json.dumps(result, allow_nan=False), flush=True)


def handle(request, emit=None):
    operation = request["operation"]
    if operation == 'resources':
        # No Docker commands: resource polling must also work during daemon operations.
        return {'metrics': metrics(docker=False), 'logins': login_events(request.get('logins_ack'), request.get('login_os_sessions', False))}
    docker = request.get("server_type", "docker") == "docker"
    if not docker and operation != "snapshot":
        raise ValueError("Docker operations are disabled for plain servers")
    if operation == 'execute' and emit:
        emit({'kind': 'phase', 'phase': 'inventory', 'label': 'Reading Docker container inventory'})
    check_deadline = time.monotonic() + 720
    services = inventory() if docker else []
    if operation == "snapshot":
        if request.get("updates"):
            targets = set(request.get('update_targets') or [])
            examined = set(request.get('examined_containers') or [])
            selected = [s for s in services if s['id'] not in examined and
                        (not targets or s['id'] in targets or (s.get('project') and 'group:' + s['project'] in targets))]
            check_updates(selected, check_deadline, known_updates=request.get('known_updates'))
        if request.get('resources') is False:
            return {'services': services, 'docker': run(['docker', 'version', '--format', '{{.Server.Version}}']).strip() if docker else None}
        return {"metrics": metrics(docker=docker), "services": services}
    if operation == "execute":
        targets = list(request['targets'])
        # Compose may recreate a queued target. Its project/service identity and
        # exact command must still match the preview before anything is run.
        for index, target in enumerate(targets):
            ref = request.get('target_refs', {}).get(target)
            if ref and not any(s['id'] == target for s in services):
                matches = [s for s in services if s.get('project') == ref['project'] and s['name'] == ref['name']]
                if len(matches) != 1:
                    raise ValueError('Queued Compose service changed; refresh and confirm a new plan')
                targets[index] = matches[0]['id']
        commands = plan(services, request["action"], targets)
        if commands != request["expected"]:
            raise ValueError("Server state changed after the preview. Refresh and confirm a new plan.")
        completed = []
        for index, command in enumerate(commands):
            verb = request['action']
            if verb == 'pull_up':
                verb = 'pull' if index < len(commands) // 2 else 'up'
            label = verb + ' · ' + command['label']
            try:
                if emit:
                    emit({'kind': 'step', 'completed': index, 'total': len(commands), 'label': label})
                output = execute_docker_step(command, verb, emit)
                if emit:
                    emit({'kind': 'completed', 'completed': index+1, 'total': len(commands)})
                completed.append(label + ":\n" + output[-12000:])
            except Exception as exc:
                failure = f'Step {index+1}/{len(commands)} failed ({label}): {exc}'
                if request['action'] == 'pull_up' and verb == 'pull':
                    failure += '\nApply did not start.'
                return {"ok": False, "output": "\n".join(completed + [failure])[-60000:], "completed": len(completed)}
        return {"ok": True, "output": "\n".join(completed)[-60000:], "completed": len(completed)}
    raise ValueError("Unsupported operation")


def serve_login_notifications():
    """Blocking local notices, carried only by our existing authenticated SSH connection."""
    import socket
    generation, revision = None, None
    while True:
        with socket.socket(socket.AF_UNIX, socket.SOCK_STREAM) as connection:
            connection.settimeout(25)
            connection.connect('/var/run/harbour-logins/collector.sock')
            connection.sendall(json.dumps(dict(operation='watch', generation=generation, revision=revision)).encode()+b'\n')
            data = bytearray()
            while not data.endswith(b'\n'):
                chunk = connection.recv(4096)
                if not chunk or len(data)+len(chunk) > 4096:
                    return
                data.extend(chunk)
            notice = json.loads(data)
            if notice.get('kind') != 'login-change':
                return
            generation, revision = notice.get('generation'), notice.get('revision')
            print(json.dumps(notice), flush=True)
            time.sleep(.25)  # Coalesce journal bursts before asking for another revision.


def current_os_sessions():
    """OS-verified console/desktop sessions, separately from SSH process evidence."""
    if sys.platform == 'darwin':
        return current_macos_sessions()
    if sys.platform != 'linux':
        return dict(state='unavailable', detail='Console/desktop presence is unsupported on this host.')
    try:
        env = {**os.environ, 'LC_ALL': 'C', 'TZ': 'UTC'}
        listed = subprocess.run(['loginctl', 'list-sessions', '--no-legend', '--no-pager'], capture_output=True, text=True, timeout=3, env=env)
        if listed.returncode or len(listed.stdout) > 65536:
            raise ValueError()
        ids = [line.split()[0] for line in listed.stdout.splitlines() if line.split()]
        if len(ids) > 128 or any(not re.fullmatch(r'[A-Za-z0-9_-]{1,64}', x) for x in ids):
            raise ValueError()
        rows = []
        if ids:
            output = subprocess.run(['loginctl', 'show-session', *ids, '--no-pager'], capture_output=True, text=True, timeout=3, env=env)
            if output.returncode or len(output.stdout) > 500000:
                raise ValueError()
            rows = parse_os_sessions(output.stdout)
        boot = Path('/proc/sys/kernel/random/boot_id').read_text().strip()
        return dict(state='ok', checked_at=time.time(), boot_id=boot, sessions=rows, scope='linux-logind', source='Linux logind')
    except Exception:
        return dict(state='unavailable', detail='Linux logind sessions could not be read; console/desktop presence is unverified.')


def parse_os_sessions(output):
    rows = []
    for block in output.strip().split('\n\n'):
        values = dict(line.split('=', 1) for line in block.splitlines() if '=' in line)
        if (values.get('State') not in ('active', 'online') or values.get('Class') not in ('user', 'user-early')
                or values.get('Service', '').startswith('ssh') or not values.get('Name') or not values.get('Id')):
            continue
        started = None
        try:
            import calendar
            started = calendar.timegm(time.strptime(values['Timestamp'], '%a %Y-%m-%d %H:%M:%S %Z'))
        except (KeyError, ValueError):
            pass
        rows.append(dict(session_id=values['Id'], username=values['Name'], uid=values.get('User'),
            service=values.get('Service') or 'login', method=values.get('Type') or 'console',
            source_ip=values.get('RemoteHost') or None, tty=values.get('TTY') or None,
            started_at=started, result='opened', presence_source='Linux logind',
            session_type='desktop' if values.get('Type') in ('x11', 'wayland') else 'console' if values.get('Type') == 'tty' else 'other',
            locked={'yes': True, 'no': False}.get(values.get('LockedHint')),
            on_console={'yes': True, 'no': False}.get(values.get('Active'))))
    return rows


def current_macos_sessions():
    """Read loginwindow's current console users, including locked/switched-out users.

    Apple defines these IORegistry keys in xnu/iokit/IOKit/IOKitKeysPrivate.h.
    Missing/changed registry fields mean unavailable, never an empty session list.
    No login timestamp or SSH credential is inferred from a desktop snapshot.
    """
    try:
        import plistlib
        result = subprocess.run(['/usr/sbin/ioreg', '-n', 'Root', '-d', '1', '-a'],
            capture_output=True, timeout=3)
        if result.returncode or len(result.stdout) > 2_000_000:
            raise ValueError('Console registry could not be read')
        rows = parse_macos_sessions(plistlib.loads(result.stdout))
        boot = run(['/usr/sbin/sysctl', '-n', 'kern.bootsessionuuid'], timeout=2).strip()
        if not boot:
            raise ValueError('Missing boot identity')
        return dict(state='ok', checked_at=time.time(), boot_id=boot, sessions=rows,
            scope='macos-console', source='macOS console registry')
    except Exception:
        return dict(state='unavailable', detail='macOS console/desktop sessions could not be verified from the console registry.')


def parse_macos_sessions(data):
    roots = [data] if isinstance(data, dict) else data
    if not isinstance(roots, list) or len(roots) != 1 or not isinstance(roots[0], dict):
        raise ValueError('Invalid console registry')
    users = roots[0].get('IOConsoleUsers')
    if not isinstance(users, list) or len(users) > 128:
        raise ValueError('Missing console session list')
    rows, seen = [], set()
    for user in users:
        if not isinstance(user, dict) or type(user.get('kCGSessionLoginDoneKey')) is not bool:
            raise ValueError('Invalid console login state')
        if not user['kCGSessionLoginDoneKey']:
            continue  # loginwindow / incomplete login, not a logged-in user.
        uid, audit = user.get('kCGSSessionUserIDKey'), user.get('kCGSSessionAuditIDKey')
        name, session = user.get('kCGSSessionUserNameKey'), user.get('kCGSSessionIDKey')
        if (type(uid) is not int or uid < 0 or type(audit) is not int or audit <= 0
                or not isinstance(name, str) or not 1 <= len(name) <= 512 or audit in seen):
            raise ValueError('Invalid console session identity')
        if session is not None and (type(session) is not int or session < 0):
            raise ValueError('Invalid graphical session identity')
        seen.add(audit)
        rows.append(dict(session_id=str(session) if session is not None else 'audit:'+str(audit),
            presence_id='audit:'+str(audit), username=name, uid=str(uid), service='graphical-login',
            method=None, session_type='desktop', source_ip=None, tty='console', started_at=None,
            result='opened', presence_source='macOS console registry',
            locked=user.get('CGSSessionScreenIsLocked') if type(user.get('CGSSessionScreenIsLocked')) is bool else None,
            on_console=user.get('kCGSSessionOnConsoleKey') if type(user.get('kCGSSessionOnConsoleKey')) is bool else None))
    return rows
