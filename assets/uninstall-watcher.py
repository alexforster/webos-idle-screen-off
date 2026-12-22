#!/usr/bin/env python3
"""Watch the installed app without keeping any of its files open."""
import ctypes
import errno
import fcntl
import os
import select
import socket
import stat
import struct
import subprocess
import sys
import time

STATE = '/var/lib/webosbrew'
LIFECYCLE_LOCK = os.path.join(STATE, 'idlescreenoff.lock')
WATCHER_LOCK = os.path.join(STATE, 'idlescreenoff-watcher.lock')
SOCKET = os.path.join(STATE, 'idlescreenoff-watcher.sock')
LOG = os.path.join(STATE, 'idlescreenoff.log')
SETTLE = 60.0
RETRY = 30.0
IN_MODIFY = 0x2
IN_ATTRIB = 0x4
IN_CLOSE_WRITE = 0x8
IN_MOVED_FROM = 0x40
IN_MOVED_TO = 0x80
IN_CREATE = 0x100
IN_DELETE = 0x200
IN_DELETE_SELF = 0x400
IN_MOVE_SELF = 0x800
IN_Q_OVERFLOW = 0x4000
IN_IGNORED = 0x8000
MASK = (IN_ATTRIB | IN_MOVED_FROM | IN_MOVED_TO | IN_CREATE | IN_DELETE |
        IN_DELETE_SELF | IN_MOVE_SELF)
EVENT = struct.Struct('iIII')


def log(message):
    print('uninstall watcher: ' + message, file=sys.stderr, flush=True)


def absent(path):
    try:
        os.lstat(path)
        return False
    except OSError as exc:
        if exc.errno in (errno.ENOENT, errno.ENOTDIR):
            return True
        raise


def request(command):
    sock = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
    sock.settimeout(2)
    try:
        sock.connect(SOCKET)
        sock.sendall(command.encode('ascii'))
        return sock.recv(32) == b'OK'
    finally:
        sock.close()


def lock_free(timeout):
    deadline = time.monotonic() + timeout
    with open(WATCHER_LOCK, 'a') as lock:
        while True:
            try:
                fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
                return True
            except OSError as exc:
                if exc.errno not in (errno.EACCES, errno.EAGAIN):
                    raise
                if time.monotonic() >= deadline:
                    return False
                time.sleep(0.05)


def stop():
    try:
        if not request('STOP'):
            raise RuntimeError('watcher rejected stop')
    except OSError as exc:
        if exc.errno not in (errno.ENOENT, errno.ECONNREFUSED):
            raise
    if not lock_free(5):
        raise RuntimeError('watcher did not stop')


def start(assets):
    if absent(os.path.dirname(assets)):
        raise RuntimeError('app is missing')
    try:
        if request('PING'):
            return
        raise RuntimeError('watcher rejected readiness check')
    except OSError as exc:
        if exc.errno not in (errno.ENOENT, errno.ECONNREFUSED):
            raise
    if not lock_free(1):
        raise RuntimeError('watcher is running but not responding')
    executable = sys.executable or os.readlink('/proc/self/exe')
    with open(LOG, 'a') as output:
        process = subprocess.Popen([executable, __file__, 'daemon', assets],
                                   stdin=subprocess.DEVNULL, stdout=subprocess.PIPE,
                                   stderr=output, close_fds=True, start_new_session=True)
    ready, _, _ = select.select([process.stdout], [], [], 10)
    if not ready or process.stdout.readline() != b'READY\n':
        process.kill()
        process.wait()
        raise RuntimeError('watcher did not become ready; see ' + LOG)
    process.stdout.close()


class Watcher:
    def __init__(self, assets):
        self.assets = assets
        self.app = os.path.dirname(assets)
        # Read all code needed after removal before acknowledging readiness.
        with open(os.path.join(assets, 'apply.sh'), 'rb') as source:
            self.script = source.read()
        self.source_fd = os.open(os.path.join(assets, 'screensaver'), os.O_RDONLY | os.O_CLOEXEC)
        source = os.fstat(self.source_fd)
        self.source_device = source.st_dev
        self.source_inode = source.st_ino
        if absent(self.app):
            raise RuntimeError('app disappeared during startup')
        self.libc = ctypes.CDLL(None, use_errno=True)
        self.libc.inotify_init1.argtypes = [ctypes.c_int]
        self.libc.inotify_init1.restype = ctypes.c_int
        self.libc.inotify_add_watch.argtypes = [ctypes.c_int, ctypes.c_char_p, ctypes.c_uint32]
        self.libc.inotify_add_watch.restype = ctypes.c_int
        self.fd = None
        self.rebuild()
        if absent(self.app):
            raise RuntimeError('app disappeared during startup')

        self.deadline = None
        self.failures = 0
        self.contentions = 0

    def rebuild(self):
        if self.fd is not None:
            os.close(self.fd)
        self.fd = self.libc.inotify_init1(os.O_NONBLOCK | os.O_CLOEXEC)
        if self.fd < 0:
            raise OSError(ctypes.get_errno(), 'inotify_init1 failed')
        self.watches = {}
        self.refresh()


    def refresh(self):
        # Watch each existing ancestor, filtering events to the next component.
        # This also lets us recover if the applications directory is replaced.
        parts = []
        path = self.app
        while path != '/':
            parts.append(path)
            path = os.path.dirname(path)
        for path in reversed(parts + ['/']):
            if path in self.watches.values() or absent(path):
                continue
            wd = self.libc.inotify_add_watch(self.fd, os.fsencode(path), MASK)
            if wd < 0:
                err = ctypes.get_errno()
                if err in (errno.ENOENT, errno.ENOTDIR):
                    continue
                raise OSError(err, 'inotify_add_watch failed for ' + path)
            self.watches[wd] = path
        if not self.watches:
            raise RuntimeError('no filesystem watches available')

    def events(self):
        relevant = False
        while True:
            try:
                data = os.read(self.fd, 65536)
            except OSError as exc:
                if exc.errno == errno.EAGAIN:
                    break
                raise
            if not data:
                raise RuntimeError('inotify closed unexpectedly')
            pos = 0
            while pos < len(data):
                wd, mask, cookie, length = EVENT.unpack_from(data, pos)
                name = os.fsdecode(data[pos + EVENT.size:pos + EVENT.size + length].split(b'\0', 1)[0])
                pos += EVENT.size + length
                path = self.watches.get(wd)
                if mask & IN_Q_OVERFLOW:
                    relevant = True
                if mask & IN_IGNORED:
                    self.watches.pop(wd, None)
                    relevant = True
                if path and (mask & (IN_DELETE_SELF | IN_MOVE_SELF) or
                             (name and os.path.join(path, name) in self.ancestors())):
                    relevant = True
        if relevant:
            # Rebuild even after overflow or a watched directory is moved. The
            # state check below covers changes during the short rebuild gap.
            self.rebuild()
            self.reconcile(reset=True)

    def ancestors(self):
        paths = set()
        path = self.app
        while path != '/':
            paths.add(path)
            path = os.path.dirname(path)
        return paths

    def reconcile(self, reset=False):
        if absent(self.app):
            if self.deadline is None:
                log('app absent; waiting for installation activity to settle')
            if self.deadline is None or reset:
                self.deadline = time.monotonic() + SETTLE
        else:
            self.deadline = None
            self.failures = 0
            self.contentions = 0

    def cleanup(self):
        with open(LIFECYCLE_LOCK, 'a') as lock:
            try:
                fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
            except OSError as exc:
                if exc.errno not in (errno.EACCES, errno.EAGAIN):
                    raise
                self.contentions += 1
                if self.contentions <= 5:
                    log('lifecycle lock busy; retrying' +
                        (' (further messages suppressed)' if self.contentions == 5 else ''))
                self.deadline = time.monotonic() + RETRY
                return False
            # Events can queue between select and lock acquisition.
            self.events()
            if not absent(self.app):
                self.deadline = None
                return False
            if self.deadline is None or time.monotonic() < self.deadline:
                return False
            process = subprocess.Popen(['/bin/sh', '-s', '--', 'uninstall-revert', self.assets,
                                        str(self.source_device), str(self.source_inode)],
                                       stdin=subprocess.PIPE, stdout=subprocess.PIPE,
                                       stderr=subprocess.STDOUT, close_fds=True)
            output, _ = process.communicate(self.script)
            if process.returncode == 0:
                log('uninstall cleanup completed')
                return True
            self.failures += 1
            if self.failures <= 5:
                if output:
                    log('cleanup output: ' + output[:4096].decode('utf-8', 'replace').rstrip())
                log('uninstall cleanup failed (exit %s); retrying%s' %
                    (process.returncode, ' (further messages suppressed)' if self.failures == 5 else ''))
            self.deadline = time.monotonic() + RETRY
            return False

    def run(self, server):
        while True:
            timeout = None if self.deadline is None else max(0, self.deadline - time.monotonic())
            ready, _, _ = select.select([self.fd, server], [], [], timeout)
            if self.fd in ready:
                self.events()
            if server in ready:
                conn, _ = server.accept()
                with conn:
                    conn.settimeout(1)
                    try:
                        command = conn.recv(32)
                        if command in (b'PING', b'STOP'):
                            conn.sendall(b'OK')
                            if command == b'STOP':
                                return
                    except (OSError, socket.timeout):
                        pass
            if self.deadline is not None and time.monotonic() >= self.deadline:
                if self.cleanup():
                    return


def daemon(assets):
    with open(WATCHER_LOCK, 'a') as lock:
        fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        watcher = Watcher(assets)
        server = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
        bound = False
        try:
            try:
                if not stat.S_ISSOCK(os.lstat(SOCKET).st_mode):
                    raise RuntimeError('refusing to replace a non-socket watcher entry')
                os.unlink(SOCKET)
            except OSError as exc:
                if exc.errno != errno.ENOENT:
                    raise
            old_umask = os.umask(0o077)
            try:
                server.bind(SOCKET)
                bound = True
            finally:
                os.umask(old_umask)
            server.listen(4)
            print('READY', flush=True)
            sys.stdout.close()
            watcher.run(server)
        finally:
            server.close()
            if bound:
                try:
                    os.unlink(SOCKET)
                except OSError as exc:
                    if exc.errno != errno.ENOENT:
                        raise


def main():
    if len(sys.argv) != 3 or sys.argv[1] not in ('start', 'stop', 'daemon'):
        raise RuntimeError('invalid watcher invocation')
    if sys.argv[1] == 'start':
        start(sys.argv[2])
    elif sys.argv[1] == 'stop':
        stop()
    else:
        daemon(sys.argv[2])


if __name__ == '__main__':
    try:
        main()
    except Exception as exc:
        log(str(exc))
        sys.exit(1)
