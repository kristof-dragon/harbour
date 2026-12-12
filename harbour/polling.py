"""Per-host resource workers and dedicated per-host task workers."""
import logging
import math
import threading
import time

from .ssh import Cancellation, Cancelled

changed = threading.Event()
_inventory_resets = set()
_inventory_resets_lock = threading.Lock()


def reset_inventory(server_id):
    with _inventory_resets_lock:
        _inventory_resets.add(server_id)
    changed.set()


def consume_inventory_resets():
    with _inventory_resets_lock:
        resets = set(_inventory_resets)
        _inventory_resets.clear()
        return resets


class ServerWorker:
    def __init__(self, server_id, run):
        self.server_id, self.run = server_id, run
        self.condition = threading.Condition()
        self.signature = None
        self.enabled = False
        self.interval = 60
        self.closed = self.pending = self.active = False
        self.cancel = None
        self.started = None
        self.next_at = 0
        self.thread = threading.Thread(target=self.loop, name='resources-' + server_id, daemon=True)
        self.thread.start()

    def configure(self, signature, enabled, interval):
        cancel = None
        with self.condition:
            changed = self.signature != signature or self.enabled != enabled
            if changed:
                self.pending = False
                self.next_at = 0
                cancel = self.cancel
            elif self.interval != interval and self.started is not None:
                self.next_at = self.started + interval
            self.signature, self.enabled, self.interval = signature, enabled, interval
            self.condition.notify_all()
        if cancel:
            cancel.stop()

    def request(self):
        with self.condition:
            if self.closed or not self.enabled or self.pending or self.active or time.monotonic() < self.next_at:
                return False
            self.pending = True
            self.condition.notify()
            return True

    def close(self):
        with self.condition:
            self.closed, self.pending = True, False
            cancel = self.cancel
            self.condition.notify_all()
        if cancel:
            cancel.stop()

    def loop(self):
        while True:
            with self.condition:
                self.condition.wait_for(lambda: self.closed or self.pending)
                if self.closed:
                    return
                self.pending, self.active = False, True
                signature = self.signature
                self.cancel = cancel = Cancellation()
                self.started = time.monotonic()
            try:
                self.run(self.server_id, cancel)
            except Cancelled:
                pass
            except Exception:
                logging.exception('Resource worker failed for server %s', self.server_id)
            finally:
                with self.condition:
                    # Skip elapsed slots instead of queueing catch-up checks.
                    if self.signature == signature and not cancel.is_set():
                        elapsed = max(0, time.monotonic() - self.started)
                        self.next_at = self.started + (math.floor(elapsed / self.interval) + 1) * self.interval
                    self.active, self.cancel = False, None
                    self.condition.notify_all()


class ServerWorkers:
    def __init__(self, run):
        self.run = run
        self.lock = threading.RLock()
        self.workers = {}
        self.retired = []
        self.closed = False

    def sync(self, configurations):
        """Configurations map IDs to (connection signature, enabled, interval)."""
        with self.lock:
            if self.closed:
                return
            self.retired = [w for w in self.retired if w.thread.is_alive()]
            for id_ in self.workers.keys() - configurations.keys():
                worker = self.workers.pop(id_)
                worker.close()
                self.retired.append(worker)
            for id_, settings in configurations.items():
                if id_ not in self.workers:
                    self.workers[id_] = ServerWorker(id_, self.run)
                self.workers[id_].configure(*settings)

    def request(self, id_):
        with self.lock:
            worker = self.workers.get(id_)
            return bool(worker and not self.closed and worker.request())

    def close(self):
        with self.lock:
            self.closed = True
            workers = [*self.workers.values(), *self.retired]
            for worker in workers:
                worker.close()
        # Cancellation closes active SSH clients. Join before the data store can
        # be replaced/reopened by another lifespan; no abandoned poll threads.
        for worker in workers:
            worker.thread.join()
        with self.lock:
            self.workers.clear()
            self.retired.clear()


class ServerTaskWorkers:
    """One dedicated task worker thread per active host; servers never queue behind each other."""
    def __init__(self):
        self.lock = threading.RLock()
        self.threads = set()
        self.closed = False

    def submit(self, server_id, fn, *args):
        with self.lock:
            if self.closed:
                raise RuntimeError('Task workers are shutting down')
            thread = threading.Thread(
                target=self._run,
                args=(server_id, fn, args),
                name='tasks-' + str(server_id),
                daemon=True,
            )
            self.threads.add(thread)
            try:
                thread.start()
            except Exception:
                self.threads.discard(thread)
                raise
            return thread

    def _run(self, server_id, fn, args):
        try:
            fn(*args)
        except Exception:
            logging.exception('Task worker failed for server %s', server_id)
        finally:
            with self.lock:
                self.threads.discard(threading.current_thread())

    def close(self, timeout=15):
        with self.lock:
            self.closed = True
            threads = list(self.threads)
        deadline = time.monotonic() + timeout
        for thread in threads:
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                break
            thread.join(timeout=remaining)
