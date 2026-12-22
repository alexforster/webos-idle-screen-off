import fcntl
import json
import os
from pathlib import Path
import shutil
import socket
import subprocess
import sys
import tempfile
import time
import unittest

ROOT = Path(__file__).resolve().parents[1]
SUPPORTED = sys.platform.startswith('linux') or sys.platform == 'darwin'

# All commands used by the copied lifecycle script operate on this fixture only.
FAKE_COMMAND = r'''#!/usr/bin/env python3
import json, os, sys
from pathlib import Path
root = Path(os.environ['FAKE_ROOT'])
state_file = root / 'state.json'
state = json.loads(state_file.read_text())
args = sys.argv[1:]
cmd = os.path.basename(sys.argv[0])
fail = (root / 'fail').read_text() if (root / 'fail').exists() else ''
def save():
    state_file.write_text(json.dumps(state))
    count = state['mounts']
    (root / 'mountinfo').write_text(''.join('1 0 0:1 / %s rw - tmpfs tmpfs rw\n' % state['target'] for _ in range(count)))
if cmd == 'findmnt':
    if args[-1] == '/':
        print('/dev/root'); sys.exit(0)
    if state['mounts']:
        print(state['source']); sys.exit(0)
    sys.exit(1)
if cmd == 'mount':
    if fail == 'mount': sys.exit(1)
    state['mounts'] = 1
    state['source'] = '/dev/fake[' + args[-2] + ']'
    st = os.stat(args[-2])
    state['source_dev'], state['source_ino'] = st.st_dev, st.st_ino
    save(); sys.exit(0)
if cmd == 'umount':
    if fail == 'umount': sys.exit(1)
    state['mounts'] = 0
    save(); sys.exit(0)
if cmd == 'sleep': sys.exit(0)
if cmd == 'luna-send':
    endpoint = args[-2].split('/')[-1]
    payload = json.loads(args[-1])
    if endpoint == 'setSystemSettings':
        settings = payload['settings']
        if fail == 'set:' + settings.get('screenSaverEnabled', ''):
            print('{"returnValue":false}'); sys.exit(0)
        state.update(settings); save()
    elif endpoint == 'getSystemSettings':
        print(json.dumps({'returnValue': True, 'settings': {k: state.get(k) for k in payload['keys']}})); sys.exit(0)
    elif endpoint == 'getAppInfo':
        print(json.dumps({'returnValue': True, 'appInfo': {'type': 'web' if state['mounts'] else 'flutter'}})); sys.exit(0)
    elif fail == endpoint:
        print('{"returnValue":false}'); sys.exit(0)
    print('{"returnValue":true}'); sys.exit(0)
sys.exit(1)
'''

# On macOS only, simulate inotify notifications in the copied test fixture.
# Linux exercises the real ctypes/inotify implementation without substitution.
DARWIN_NOTIFICATIONS = r'''
import threading

class _Function:
    def __init__(self, function):
        self.function = function
    def __call__(self, *args):
        return self.function(*args)

class _FixtureInotify:
    def __init__(self):
        self.inotify_init1 = _Function(self.init)
        self.inotify_add_watch = _Function(self.add)
        self.paths = {}
    def init(self, flags):
        readfd, writefd = os.pipe()
        os.set_blocking(readfd, False)
        os.set_blocking(writefd, False)
        self.paths = {}
        threading.Thread(target=self.monitor, args=(writefd, self.paths), daemon=True).start()
        return readfd
    def snapshot(self, path):
        try:
            s = os.lstat(path)
            return (s.st_dev, s.st_ino, s.st_mtime_ns, s.st_ctime_ns)
        except OSError:
            return None
    def add(self, fd, path, mask):
        path = os.fsdecode(path)
        self.paths[path] = self.snapshot(path)
        return len(self.paths)
    def monitor(self, writefd, paths):
        while True:
            time.sleep(0.03)
            for path, before in list(paths.items()):
                after = self.snapshot(path)
                if after != before:
                    paths[path] = after
                    try:
                        os.write(writefd, EVENT.pack(-1, IN_Q_OVERFLOW, 0, 0))
                    except OSError:
                        os.close(writefd)
                        return
'''


@unittest.skipUnless(SUPPORTED, 'requires Linux or macOS')
class LifecycleTests(unittest.TestCase):
    def setUp(self):
        temp_base = Path('/tmp').resolve()
        forbidden = ('/usr/palm', '/media/developer/apps', '/var/lib/webosbrew')
        if any(str(temp_base) == p or str(temp_base).startswith(p + '/') for p in forbidden):
            raise RuntimeError('unsafe temporary directory')
        self.temp = tempfile.TemporaryDirectory(prefix='iso-', dir=str(temp_base))
        self.root = Path(self.temp.name).resolve()
        self.app = self.root / 'apps' / 'com.github.alexforster.idlescreenoff'
        self.assets = self.app / 'assets'
        self.assets.mkdir(parents=True)
        self.state_dir = self.root / 'state'
        (self.state_dir / 'init.d').mkdir(parents=True)
        self.bin = self.root / 'bin'
        self.bin.mkdir()
        (self.bin / 'fake').write_text(FAKE_COMMAND)
        (self.bin / 'fake').chmod(0o755)
        for name in ('findmnt', 'mount', 'umount', 'luna-send', 'sleep'):
            (self.bin / name).symlink_to('fake')
        (self.bin / 'python3').symlink_to(os.path.realpath(sys.executable))
        for name in ('dirname', 'realpath', 'readlink', 'mkdir', 'rm'):
            executable = shutil.which(name, path=os.defpath)
            if not executable:
                raise RuntimeError('fixture utility unavailable: ' + name)
            (self.bin / name).symlink_to(executable)
        shutil.copytree(ROOT / 'assets' / 'screensaver', self.assets / 'screensaver')
        self.target = self.root / 'stock'
        self.target.mkdir()
        hook = (ROOT / 'assets' / 'init-hook.sh').read_text()
        hook = hook.replace('/media/developer/apps/usr/palm/applications/com.github.alexforster.idlescreenoff', str(self.app))
        hook = hook.replace('/usr/palm/applications/com.webos.app.screensaver', str(self.target))
        hook = hook.replace('/var/lib/webosbrew', str(self.state_dir))
        if any(path in hook for path in ('/media/developer/apps', '/usr/palm', '/var/lib/webosbrew')):
            raise AssertionError('real system paths remain in boot fixture')
        (self.assets / 'init-hook.sh').write_text(hook)
        (self.assets / 'init-hook.sh').chmod(0o755)
        self.mountinfo = self.root / 'mountinfo'
        self.mountinfo.write_text('')
        self.state = self.root / 'state.json'
        self.write_state({'mounts': 0, 'target': str(self.target), 'source': '',
                          'screenSaverEnabled': 'off', 'screenSaverTimer': '20',
                          'checkChangedScreenSaverTimerByUser': 'factory'})
        source = (ROOT / 'assets' / 'apply.sh').read_text()
        source = source.replace('/media/developer/apps/usr/palm/applications/com.github.alexforster.idlescreenoff', str(self.app))
        source = source.replace('/developer/apps/usr/palm/applications/com.github.alexforster.idlescreenoff', str(self.app))
        source = source.replace('/usr/palm/applications/$APP_ID', str(self.target))
        source = source.replace('/var/lib/webosbrew', str(self.state_dir))
        source = source.replace('/proc/self/mountinfo', str(self.mountinfo))
        # Simulate the stat of the mounted root using the identity recorded by
        # the fake mount command; no actual bind mount is created.
        real_stat = 'import os, sys; s = os.stat(sys.argv[1]);'
        fake_stat = ('import os, sys, json; m = json.load(open(' + json.dumps(str(self.state)) + ')); '
                     's = type("Mount", (), {"st_dev": m["source_dev"], "st_ino": m["source_ino"]})();')
        if real_stat not in source:
            raise AssertionError('mount identity interception missing')
        source = source.replace(real_stat, fake_stat)
        if any(path in source for path in ('/var/lib/webosbrew', '/proc/self/mountinfo',
                                           '/usr/palm/applications/')):
            raise AssertionError('real system paths remain in lifecycle fixture')
        (self.assets / 'apply.sh').write_text(source)
        (self.assets / 'apply.sh').chmod(0o755)
        watcher = (ROOT / 'assets' / 'uninstall-watcher.py').read_text()
        if "STATE = '/var/lib/webosbrew'" not in watcher:
            raise AssertionError('watcher state interception missing')
        watcher = watcher.replace("STATE = '/var/lib/webosbrew'", 'STATE = ' + repr(str(self.state_dir)))
        watcher = watcher.replace('SETTLE = 60.0', 'SETTLE = 0.4').replace('RETRY = 30.0', 'RETRY = 0.4')
        if sys.platform == 'darwin':
            watcher = watcher.replace('class Watcher:', DARWIN_NOTIFICATIONS + '\nclass Watcher:')
            watcher = watcher.replace('ctypes.CDLL(None, use_errno=True)', '_FixtureInotify()')
        (self.assets / 'uninstall-watcher.py').write_text(watcher)
        self.control = self.root / 'control.py'
        self.control.write_text(watcher)
        self.env = {'PATH': str(self.bin), 'FAKE_ROOT': str(self.root), 'LC_ALL': 'C'}

    def tearDown(self):
        subprocess.run([sys.executable, str(self.control), 'stop', str(self.assets)],
                       env=self.env, stdout=subprocess.PIPE, stderr=subprocess.PIPE, timeout=8)
        self.temp.cleanup()

    def write_state(self, state):
        self.state.write_text(json.dumps(state))

    def read_state(self):
        return json.loads(self.state.read_text())

    def command(self, *args):
        return subprocess.run([str(self.assets / 'apply.sh')] + list(args), env=self.env,
                              stdout=subprocess.PIPE, stderr=subprocess.PIPE, timeout=15, text=True)

    def wait_for(self, condition, timeout=8):
        end = time.monotonic() + timeout
        while time.monotonic() < end:
            if condition():
                return
            time.sleep(0.03)
        self.fail('condition not met; log: ' + self.log())

    def log(self):
        path = self.state_dir / 'idlescreenoff.log'
        return path.read_text() if path.exists() else ''

    def ping(self):
        sock = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
        sock.settimeout(0.5)
        try:
            sock.connect(str(self.state_dir / 'idlescreenoff-watcher.sock'))
            sock.sendall(b'PING')
            return sock.recv(16) == b'OK'
        except OSError:
            return False
        finally:
            sock.close()

    def apply(self, *args):
        result = self.command('apply', *args)
        self.assertEqual(result.returncode, 0, result.stderr + result.stdout)

    def test_timers_no_timer_reapply_duplicate_and_off(self):
        for timer in ('3', '10', '20', '30'):
            self.apply(timer)
            self.assertEqual(self.read_state()['screenSaverTimer'], timer)
            self.assertEqual(self.read_state()['checkChangedScreenSaverTimerByUser'], 'user')
        socket_path = self.state_dir / 'idlescreenoff-watcher.sock'
        inode = socket_path.stat().st_ino
        self.apply()
        self.assertEqual(socket_path.stat().st_ino, inode)
        self.assertEqual(self.read_state()['screenSaverTimer'], '30')
        # The detached child must not inherit the apply process's lifecycle lock.
        with (self.state_dir / 'idlescreenoff.lock').open('a') as lock:
            fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        result = self.command('revert')
        self.assertEqual(result.returncode, 0, result.stderr + result.stdout)
        self.assertFalse(self.ping())
        self.assertEqual(self.read_state()['screenSaverTimer'], '30')
        self.assertEqual(self.read_state()['screenSaverEnabled'], 'off')
        self.assertEqual(self.read_state()['mounts'], 0)
        self.assertEqual(self.command('revert').returncode, 0)

    def test_boot_reapply_restarts_watcher_without_changing_timer(self):
        self.apply('20')
        subprocess.check_call([sys.executable, str(self.control), 'stop', str(self.assets)], env=self.env)
        result = subprocess.run([str(self.assets / 'init-hook.sh')], env=self.env, timeout=15)
        self.assertEqual(result.returncode, 0)
        self.wait_for(lambda: 'sam_type: web' in self.log())
        self.assertTrue(self.ping())
        self.assertEqual(self.read_state()['screenSaverTimer'], '20')

    @unittest.skipUnless(sys.platform.startswith('linux'), 'requires Linux /proc/self/exe')
    def test_watcher_starts_without_exported_path(self):
        env = dict(self.env)
        env.pop('PATH')
        result = subprocess.run(
            ['/bin/sh', '-c', 'PATH="$1"; python3 "$2" start "$3"',
             'sh', str(self.bin), str(self.control), str(self.assets)],
            env=env, stdout=subprocess.PIPE, stderr=subprocess.PIPE, timeout=15, text=True)
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        self.assertTrue(self.ping())

    def test_boot_reapply_skips_after_off(self):
        self.apply('20')
        self.assertEqual(self.command('revert').returncode, 0)
        result = subprocess.run([str(self.assets / 'init-hook.sh')], env=self.env, timeout=3)
        self.assertEqual(result.returncode, 0)
        self.wait_for(lambda: 'boot: hook no longer installed; skipping' in self.log())
        self.assertEqual(self.read_state()['mounts'], 0)
        self.assertEqual(self.read_state()['screenSaverEnabled'], 'off')
        self.assertEqual(self.read_state()['screenSaverTimer'], '20')
        self.assertFalse(self.ping())

    def test_boot_hook_returns_before_reapply_and_logs_failure(self):
        fifo = self.root / 'resume-boot'
        os.mkfifo(fifo)
        apply = self.assets / 'apply.sh'
        apply.write_text('#!/bin/sh\necho "boot worker started"\nread value < ' +
                         repr(str(fifo)) + '\necho "worker error" >&2\nexit 7\n')
        apply.chmod(0o755)
        try:
            result = subprocess.run([str(self.assets / 'init-hook.sh')], env=self.env,
                                    stdout=subprocess.PIPE, stderr=subprocess.PIPE, timeout=3)
            self.assertEqual(result.returncode, 0)
            self.wait_for(lambda: 'boot worker started' in self.log())
            with fifo.open('w') as resume:
                resume.write('continue\n')
            self.wait_for(lambda: 'boot apply failed (exit 7)' in self.log())
            self.assertIn('worker error', self.log())
        finally:
            try:
                fd = os.open(str(fifo), os.O_WRONLY | os.O_NONBLOCK)
                os.write(fd, b'continue\n')
                os.close(fd)
            except OSError:
                pass

    def test_uninstall_after_all_package_files_are_deleted(self):
        self.apply('10')
        shutil.rmtree(self.app)
        self.wait_for(lambda: 'uninstall cleanup completed' in self.log())
        state = self.read_state()
        self.assertEqual((state['mounts'], state['screenSaverEnabled'], state['screenSaverTimer']), (0, 'off', '10'))
        self.assertFalse(os.path.lexists(str(self.state_dir / 'init.d' / '50-idlescreenoff')))
        self.wait_for(lambda: not self.ping())

    def test_upgrade_reappears_before_settle_or_while_lock_is_busy(self):
        self.apply('3')
        with (self.state_dir / 'idlescreenoff.lock').open('a') as lock:
            fcntl.flock(lock, fcntl.LOCK_EX)
            moved = self.app.with_name('old')
            self.app.rename(moved)
            self.wait_for(lambda: 'lifecycle lock busy' in self.log())
            self.app.mkdir()
        time.sleep(1)
        self.assertEqual(self.read_state()['mounts'], 1)
        self.assertEqual(self.read_state()['screenSaverEnabled'], 'on')
        self.assertTrue(self.ping())
        shutil.rmtree(self.app)
        self.wait_for(lambda: 'uninstall cleanup completed' in self.log())

    def test_parent_watch_replaced_during_reinstall(self):
        self.apply('10')
        with (self.state_dir / 'idlescreenoff.lock').open('a') as lock:
            fcntl.flock(lock, fcntl.LOCK_EX)
            self.app.parent.rename(self.root / 'previous-apps')
            self.app.mkdir(parents=True)
        time.sleep(1)
        self.assertEqual(self.read_state()['mounts'], 1)
        shutil.rmtree(self.app)
        self.wait_for(lambda: 'uninstall cleanup completed' in self.log())
        self.assertEqual(self.read_state()['mounts'], 0)

    def test_failed_off_retains_watcher_and_uninstall_retries(self):
        self.apply('20')
        (self.root / 'fail').write_text('set:off')
        result = self.command('revert')
        self.assertNotEqual(result.returncode, 0)
        self.assertTrue(self.ping())
        shutil.rmtree(self.app)
        self.wait_for(lambda: 'uninstall cleanup failed' in self.log())
        self.assertTrue(self.ping())
        (self.root / 'fail').unlink()
        self.wait_for(lambda: 'uninstall cleanup completed' in self.log())
        self.assertEqual(self.read_state()['screenSaverEnabled'], 'off')

    def test_foreign_and_stacked_mounts_are_not_unmounted(self):
        for count, source in ((1, '/foreign'), (2, '/dev/fake[' + str(self.assets / 'screensaver') + ']')):
            with self.subTest(count=count):
                self.apply()
                state = self.read_state()
                state.update(mounts=count, source=source)
                self.write_state(state)
                self.mountinfo.write_text(''.join('1 0 0:1 / %s rw - tmpfs tmpfs rw\n' % self.target for _ in range(count)))
                result = self.command('revert')
                self.assertNotEqual(result.returncode, 0)
                self.assertEqual(self.read_state()['mounts'], count)
                self.assertTrue(self.ping())
                state.update(mounts=0, source='')
                self.write_state(state)
                self.mountinfo.write_text('')
                self.assertEqual(self.command('revert').returncode, 0)

    def assert_uninstall_refuses_mount(self, stacked):
        self.apply('10')
        state = self.read_state()
        if stacked:
            state['mounts'] = 2
        else:
            state['source'] = '/foreign'
            state['source_ino'] += 1
        self.write_state(state)
        self.mountinfo.write_text(''.join('1 0 0:1 / %s rw - tmpfs tmpfs rw\n' % self.target for _ in range(state['mounts'])))
        shutil.rmtree(self.app)
        self.wait_for(lambda: 'uninstall cleanup failed' in self.log())
        self.assertNotIn('SyntaxError', self.log())
        self.assertIn('multiple mounts' if stacked else 'source identity does not match', self.log())
        self.assertEqual(self.read_state()['mounts'], state['mounts'])
        self.assertTrue(self.ping())

    def test_uninstall_refuses_foreign_mount(self):
        self.assert_uninstall_refuses_mount(False)

    def test_uninstall_refuses_foreign_hook(self):
        self.apply('10')
        hook = self.state_dir / 'init.d' / '50-idlescreenoff'
        hook.unlink()
        hook.symlink_to('/foreign/hook')
        shutil.rmtree(self.app)
        self.wait_for(lambda: 'uninstall cleanup failed' in self.log())
        self.assertEqual(os.readlink(str(hook)), '/foreign/hook')
        self.assertTrue(self.ping())

    def test_uninstall_refuses_stacked_mount(self):
        self.assert_uninstall_refuses_mount(True)

    def test_apply_fails_before_mutation_if_watcher_cannot_start(self):
        (self.assets / 'uninstall-watcher.py').unlink()
        result = self.command('apply', '3')
        self.assertNotEqual(result.returncode, 0)
        state = self.read_state()
        self.assertEqual((state['mounts'], state['screenSaverEnabled'], state['screenSaverTimer']), (0, 'off', '20'))

    def test_reapply_after_watcher_death(self):
        self.apply('10')
        subprocess.check_call([sys.executable, str(self.control), 'stop', str(self.assets)], env=self.env)
        self.assertFalse(self.ping())
        self.apply()
        self.assertTrue(self.ping())
        self.assertEqual(self.read_state()['screenSaverTimer'], '10')

    def test_start_refuses_missing_app(self):
        shutil.rmtree(self.app)
        result = subprocess.run([sys.executable, str(self.control), 'start', str(self.assets)],
                                env=self.env, stdout=subprocess.PIPE, stderr=subprocess.PIPE)
        self.assertNotEqual(result.returncode, 0)
        self.assertFalse(self.ping())


if __name__ == '__main__':
    unittest.main()
