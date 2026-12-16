"""Isolated X1W deployment tests. No ROS daemon, hardware, SSH, or system changes."""
import base64
import importlib.util
import json
import os
from pathlib import Path
import shutil
import stat
import subprocess
import sys
import tempfile
from types import SimpleNamespace
import unittest
from unittest.mock import Mock, patch

from deploy import joystick_ipc as ipc


TAG = '20261214-000001-12345678'


def pub(n):
    data = b'\0\0\0\x0bssh-ed25519\0\0\0\x20' + bytes([n])*32
    return 'ssh-ed25519 ' + base64.b64encode(data).decode()


def write(path, data):
    # A group-writable login umask must not change the SSH directory fixture.
    path.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
    path.write_text(data)


def config():
    return dict(server_ip='192.168.99.105', zenoh_port=7450, enable_control=True,
                HermesMM=dict(channel=dict(backends=[dict(type='zenoh', options={})]),
                              rpc=dict(backends=[dict(type='zmq', options={})])))


class IPCTests(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.home = Path(temp.name).resolve() / 'x1w_operator'
        self.home.mkdir(mode=0o700)
        self.feed = self.home / ipc.PY
        self.wrapper = self.home / ipc.SH
        self.auth = self.home / ipc.AUTH
        self.nav = self.home / 'galileo_nav_stack'
        self.req = dict(tag=TAG, pub=pub(1), cat_ip='192.168.99.238')

    def call(self, action, **updates):
        return ipc.execute(dict(self.req, action=action, **updates), self.home)

    def fake_ros(self):
        # A fake sourced ROS workspace provides imports only. Launching ROS
        # or instantiating a Node is a test failure.
        self.libs = self.nav / 'lib'
        write(self.nav/'setup.bash', '''export ROS_DISTRO=humble
export PATH="$HOME/galileo_nav_stack/bin:$PATH"
export PYTHONPATH="$HOME/galileo_nav_stack/lib"
echo 'vendor environment loaded'
''')
        ros2 = self.nav/'bin/ros2'
        write(ros2, '#!/bin/sh\ntouch "$HOME/unexpected-launch"\nexit 1\n')
        ros2.chmod(0o755)
        for package in ('rclpy', 'geometry_msgs', 'ament_index_python'):
            write(self.libs/package/'__init__.py', '')
        write(self.libs/'rclpy/node.py', "def Node(*a, **k): raise RuntimeError('node launched')\n")
        write(self.libs/'rclpy/signals.py', 'SignalHandlerOptions = None')
        write(self.libs/'rclpy/qos.py', 'qos_profile_sensor_data = None')
        write(self.libs/'geometry_msgs/msg.py', 'Twist = object')
        write(self.libs/'yaml.py', 'from json import loads as safe_load')
        write(self.libs/'ament_index_python/packages.py',
              'from pathlib import Path\ndef get_package_share_directory(name):\n'
              '    return str(Path.home()/"galileo_nav_stack/install"/name/"share"/name)\n')
        for pkg in ('galileo_robot_sdk', 'rmw_zenoh_cpp', 'rmw_fastrtps_cpp'):
            share = self.nav/'install'/pkg/'share'/pkg
            share.mkdir(parents=True)
        sdk = self.nav/'install/galileo_robot_sdk/share/galileo_robot_sdk'
        write(sdk/'launch/galileo_robot_sdk.launch.py', 'raise RuntimeError("no launch")')
        write(sdk/'config/galileo_robot.yaml', json.dumps(config()))

    def fake_driver(self):
        self.fake_ros()
        (self.nav/'setup.bash').unlink()
        (self.libs/'yaml.py').unlink()
        for name in ('galileo_robot_sdk', 'rmw_fastrtps_cpp'):
            shutil.rmtree(self.nav/'install'/name)
        nav = self.home/'jll_pro/code/nav'
        nav.parent.mkdir(parents=True)
        self.nav.rename(nav)
        driver = nav/'install/galileo_robot_driver/share/galileo_robot_driver'
        driver.mkdir(parents=True)
        write(nav/'lib/ament_index_python/packages.py',
              'from pathlib import Path\ndef get_package_share_directory(name):\n'
              '    return str(Path.home()/"jll_pro/code/nav/install"/name/"share"/name)\n')
        humble = self.home/'opt/ros/humble/setup.bash'
        write(humble, 'export ROS_DISTRO=humble\n')
        write(nav/'install/setup.bash', '''
test "$ROS_DISTRO" = humble
export PATH="$HOME/jll_pro/code/nav/bin:$PATH"
export PYTHONPATH="$HOME/jll_pro/code/nav/lib"
''')
        patcher = patch.object(ipc, 'HUMBLE', humble)
        patcher.start()
        self.addCleanup(patcher.stop)
        return driver

    def test_driver_only_existing_mode_authorization_and_rollback(self):
        self.fake_driver()
        old = pub(7) + ' ordinary SSH\n'
        write(self.auth, old)
        ready = self.call('check')
        self.assertEqual((ready['domain'], ready['hz'], ready['topic']),
                         (0, 50, '/galileo/joystick_data'))
        self.call('install', domain=22, mode='auto')
        self.assertIn(f'from="192.168.99.238",restrict,command="{self.wrapper}" {pub(1)} ',
                      self.auth.read_text())
        self.assertNotIn('galileo_nav_stack', self.wrapper.read_text())
        self.assertNotIn('--mode private', self.wrapper.read_text())
        self.call('commit')
        original = self.feed.read_bytes()
        self.feed.write_text(
            'import os,sys,json\nprint(json.dumps([sys.argv[1:],os.getenv("SSH_ORIGINAL_COMMAND"),'
            'os.getenv("ROS_DOMAIN_ID"),os.getenv("RMW_IMPLEMENTATION")]))')
        result = subprocess.run([str(self.wrapper), '--domain', '22', '--mode', 'private'],
                                env=dict(os.environ, SSH_ORIGINAL_COMMAND='ignore', ROS_DOMAIN_ID='22'),
                                capture_output=True, text=True, check=True)
        self.assertEqual(json.loads(result.stdout), [
            ['--hz', '50', '--mode', 'existing', '--domain', '0',
             '--idle-timeout', '3', '--heartbeat-timeout', '20'],
            None, '0', 'rmw_zenoh_cpp'])
        self.feed.write_bytes(original)
        self.assertFalse((self.home/'unexpected-launch').exists())
        shutil.rmtree(self.home/'jll_pro')
        self.call('rollback')
        self.assertFalse(self.feed.exists() or self.wrapper.exists())
        self.assertEqual(self.auth.read_text(), old)

    def test_driver_layout_rejects_incomplete_stack_before_changing_keys(self):
        driver = self.fake_driver()
        driver.rmdir()
        with self.assertRaisesRegex(RuntimeError, 'galileo_robot_driver'):
            self.call('install')
        ipc.HUMBLE.unlink()
        with self.assertRaisesRegex(RuntimeError, 'setup.bash'):
            self.call('install')
        self.assertFalse(self.auth.exists() or self.feed.exists() or self.wrapper.exists())
        self.assertEqual(self.call('history'), [])

    def test_existing_no_publisher_never_spawns_sdk(self):
        spec = importlib.util.spec_from_file_location('x1w_readonly', ipc.SOURCE/ipc.PY)
        module = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(module)
        with patch.object(sys, 'argv', [ipc.PY, '--mode', 'existing', '--domain', '0']), \
                patch.object(module, 'Liveness'), \
                patch.object(module, 'stream', return_value=module.EXIT_NO_PUBLISHER) as stream, \
                patch.object(os, 'execv') as execv:
            self.assertEqual(module.main(), module.EXIT_NO_PUBLISHER)
            self.assertEqual(stream.call_args.args[:3], ('existing', 50., '0'))
            execv.assert_not_called()

    def test_prerequisites_missing_leave_files_unchanged(self):
        write(self.auth, '# do not replace\n')
        with self.assertRaisesRegex(RuntimeError, 'setup.bash'):
            self.call('install')
        self.fake_ros()
        shutil.rmtree(self.nav/'install/galileo_robot_sdk')
        with self.assertRaisesRegex(RuntimeError, 'galileo_robot_sdk'):
            self.call('install')
        self.assertEqual(self.auth.read_text(), '# do not replace\n')
        self.assertFalse(self.wrapper.exists())
        self.assertEqual(self.call('history'), [])

    def test_install_nondefault_account_and_explicit_rollback(self):
        self.fake_ros()
        old = pub(7) + ' ordinary SSH'
        write(self.auth, old)
        self.auth.chmod(0o644)
        self.feed.write_text('previous program\n')
        ready = self.call('check')
        self.assertTrue(ready['ready'])
        self.assertEqual(ready['topic'], '/galileo/joystick_data')
        self.assertEqual(self.call('install')['command'], str(self.wrapper))
        self.assertIn('HOME='+str(self.home), self.wrapper.read_text())
        self.assertNotIn('/home/galileo', self.wrapper.read_text())
        self.assertTrue(self.auth.read_text().startswith(old+'\n'))
        self.assertIn(f'from="192.168.99.238",restrict,command="{self.wrapper}" {pub(1)} ',
                      self.auth.read_text())
        for path, mode in [(self.auth, 0o600), (self.feed, 0o755), (self.wrapper, 0o755),
                           (self.home/ipc.STORE, 0o700)]:
            self.assertEqual(stat.S_IMODE(path.stat().st_mode), mode)
        self.call('commit')
        self.assertEqual(self.call('history'), [[TAG, 'installed']])
        self.assertFalse((self.home/'unexpected-launch').exists())
        shutil.rmtree(self.nav)
        with patch.object(ipc, 'SOURCE', self.home/'staging-removed'):
            self.call('precheck')
            self.call('rollback')
            self.call('rollback')
        self.assertEqual(self.feed.read_text(), 'previous program\n')
        self.assertFalse(self.wrapper.exists())
        self.assertEqual(self.auth.read_text(), old)
        self.assertEqual(stat.S_IMODE(self.auth.stat().st_mode), 0o644)
        self.assertEqual(self.call('history'), [[TAG, 'reverted']])

    def test_atomic_rollback_after_last_file_write_failure(self):
        write(self.auth, pub(9)+' keep\n')
        self.wrapper.write_text('original')
        atomic = ipc._atomic
        def fail(path, content, mode):
            atomic(path, content, mode)
            if path == self.auth and pub(1).encode() in content:
                raise OSError('injected sync failure')
        with patch.object(ipc, 'check'), patch.object(ipc, '_atomic', side_effect=fail):
            with self.assertRaisesRegex(OSError, 'injected'):
                self.call('install')
        self.assertFalse(self.feed.exists())
        self.assertEqual(self.wrapper.read_text(), 'original')
        self.assertEqual(self.auth.read_text(), pub(9)+' keep\n')
        self.assertEqual(self.call('history'), [[TAG, 'reverted']])

    def test_concurrent_authorization_edit_reverts_only_our_changes(self):
        self.feed.write_text('previous')
        write(self.auth, pub(2)+' keep')
        atomic = ipc._atomic
        def edit(path, content, mode):
            atomic(path, content, mode)
            if path == self.wrapper:
                self.auth.write_text(pub(2)+' changed')
        with patch.object(ipc, 'check'), patch.object(ipc, '_atomic', side_effect=edit):
            with self.assertRaisesRegex(RuntimeError, '安装期间'):
                self.call('install')
        self.assertEqual(self.auth.read_text(), pub(2)+' changed')
        self.assertEqual(self.feed.read_text(), 'previous')
        self.assertFalse(self.wrapper.exists())
        self.assertEqual(self.call('history'), [[TAG, 'reverted']])

    def test_external_changes_preserved(self):
        with patch.object(ipc, 'check'):
            self.call('install')
        self.auth.write_text(self.auth.read_text() + pub(2) + ' later change\n')
        with self.assertRaisesRegex(RuntimeError, '外部修改'):
            self.call('rollback')
        self.assertIn(pub(2), self.auth.read_text())
        self.assertTrue(self.feed.is_file())
        self.assertEqual(self.call('history'), [[TAG, 'applied']])

    def test_key_migration_deduplication_and_invalid_input(self):
        def auth(data, key=pub(1), ip='192.168.99.238'):
            return ipc.authorized(data, self.home, key, ip)
        legacy = f'restrict,command="{self.wrapper}" {pub(1)} arm-x1w-base\n'.encode()
        first = auth(legacy)
        self.assertEqual(first, auth(first))
        self.assertEqual(first.count(pub(1).encode()), 1)
        self.assertNotIn(pub(1).encode(), auth(first, pub(2)))
        moved = auth(first, ip='192.168.99.239')
        self.assertEqual(moved.count(pub(1).encode()), 1)
        self.assertNotIn(b'192.168.99.238', moved)
        with self.assertRaises(RuntimeError):
            auth(pub(1).encode())
        for key in (pub(1)+'\n'+pub(2), 'ssh-ed25519 AAAA', 'ssh-rsa ABCD'):
            with self.assertRaises(ValueError):
                auth(b'', key)
        with self.assertRaises(ValueError):
            auth(b'', ip='192.168.99.238",command="other')

    def test_early_successful_shell_exit_is_not_a_valid_ros_check(self):
        write(self.nav/'setup.bash', 'exit 0\n')
        with self.assertRaisesRegex(RuntimeError, 'ROS'):
            self.call('check')
        self.assertEqual(self.call('history'), [])

    def test_refuse_group_writable_ssh_directory(self):
        write(self.auth, pub(7)+' keep')
        self.auth.parent.chmod(0o770)
        with patch.object(ipc, 'check'), self.assertRaisesRegex(RuntimeError, '权限异常'):
            self.call('install')
        self.assertEqual(self.auth.read_text(), pub(7)+' keep')
        self.assertFalse(self.feed.exists())
        self.assertFalse(self.wrapper.exists())

    def test_refuse_symlink(self):
        victim = self.home/'other'
        victim.write_text('unchanged')
        self.wrapper.symlink_to(victim)
        with patch.object(ipc, 'check'), self.assertRaises(RuntimeError):
            self.call('install')
        self.assertEqual(victim.read_text(), 'unchanged')
        self.assertFalse(self.auth.exists())

    def test_wrapper_ignores_client_command(self):
        self.fake_ros()
        self.call('install')
        self.feed.write_text('import os,sys,json\nprint(json.dumps([sys.argv[1:],os.getenv("SSH_ORIGINAL_COMMAND")]))')
        result = subprocess.run([str(self.wrapper), '--private-domain', '22'],
                                env=dict(os.environ, SSH_ORIGINAL_COMMAND='irrelevant', ROS_DOMAIN_ID='42'),
                                capture_output=True, text=True, check=True)
        args, forced = json.loads(result.stdout)
        self.assertIsNone(forced)
        self.assertEqual(args, ['--hz','50','--domain','22','--idle-timeout','3','--heartbeat-timeout','20'])

    def test_private_sdk_copy_never_enables_motion(self):
        spec = importlib.util.spec_from_file_location('x1w_readonly', ipc.SOURCE/ipc.PY)
        module = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(module)
        guard = Mock()
        guard.getsockname.return_value = ('127.0.0.1',32189)
        module.SDK_CONFIG = self.home/'vendor.yaml'
        module.SDK_CONFIG.write_text(json.dumps(config()))
        yaml = SimpleNamespace(safe_load=json.loads, safe_dump=json.dumps)
        with patch.dict(sys.modules, yaml=yaml):
            path = module.read_only_sdk_config(self.home, '82', guard)
        self.assertEqual(json.loads(module.SDK_CONFIG.read_text()), config())
        private = json.loads(path.read_text())
        self.assertEqual(private['server_ip'], '127.0.0.1')
        self.assertEqual(private['rpc_port'],32189)
        for flag in ['enable_control','auto_stand_up_on_start','idle_zero_keepalive',
                     'publish_zero_to_cmd_vel','force_take_control','stop_move_on_exit',
                     'restore_joystick_on_exit']:
            self.assertIs(private[flag], False)


if __name__ == '__main__':
    unittest.main()
