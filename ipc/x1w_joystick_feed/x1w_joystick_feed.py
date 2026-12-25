#!/usr/bin/env python3
"""X1W 工控机（192.168.99.106）上的**只读**手柄流：/galileo/joystick_data → CSV。

输出（stdout，每行一条，ARM 的 base_feed.py 直接解析这个格式）：

    ipc_mono,x,y,yaw            例如  73421.482000,0.512500,-0.004167,0.250000

  ipc_mono  工控机 CLOCK_MONOTONIC 的接收时刻（秒，6 位小数）；ARM 侧按滑动最小值把它映射回 ARM 时钟
  x,y,yaw   geometry_msgs/Twist 的 linear.x / linear.y / angular.z，**原样转发**
            = 操作员手柄的归一化量 u ∈ [-1,1]，不是 m/s，不是里程计，这里不做任何缩放/死区/expo

对方在心跳里发 B 时，另外每 5 秒输出一行机器狗电量（取自 /battery_state，只读）：

    battery,ipc_mono,percent    例如  battery,73421.482000,98.8

  没有 B 就不输出，旧版接收端不会收到不认识的行；电量读不到时不输出，手柄数据不受影响。

本进程只订阅，不发布任何话题、不调用任何控制接口、不让机器人动。
private 模式下临时拉起的 SDK 实例全程 enable_control=False、RPC 指向本机空端口。

行为（和 ~/remote_command.py 里已验证的读取逻辑一致）：
  * 非有限值（NaN/Inf）直接丢弃，不输出；
  * **没有新数据时不输出任何东西**，更不会输出零 —— 静默不等于"手柄回中"；
  * 超过 --idle-timeout 秒没有新消息就以非零码退出，让 ARM 侧看到"链路中断"（写 NaN）而不是旧值；
  * stdin 收到 EOF（SSH 断了）或超过 --heartbeat-timeout 秒没有心跳字节就退出，不留孤儿进程。

用法（受限 authorized_keys 条目里由 x1w_joystick_feed.sh 固定调用）：
    x1w_joystick_feed.py --hz 50 --heartbeat-timeout 20
手工调试（不要心跳）：
    x1w_joystick_feed.py --hz 50 --heartbeat-timeout 0 --seconds 5
离线自检（不需要 ROS）：
    x1w_joystick_feed.py --selftest
"""
import argparse
import contextlib
import math
import os
from pathlib import Path
import random
import select
import signal
import socket
import subprocess
import sys
import tempfile
import time

TOPIC = '/galileo/joystick_data'                  # geometry_msgs/Twist，不是 Joy，也不是里程计
BATTERY = '/battery_state'                        # sensor_msgs/BatteryState，SDK 约 2 Hz
BATTERY_EVERY, BATTERY_OLD = 5., 15.              # 秒：输出间隔；超过这么久没有新消息就不再输出
SELF = str(Path(__file__).resolve())              # os.chdir 到临时目录之后还要能找回自己
HOME = Path.home()  # Fixed by the installed SSH wrapper before import.
SDK_CONFIG = HOME / 'galileo_nav_stack/install/galileo_robot_sdk/share/galileo_robot_sdk/config/galileo_robot.yaml'
TELEMETRY = ('192.168.99.105', 7450)              # 本体 zenoh 端点；和配置不一致就拒绝启动
PRIVATE_DOMAINS = range(80, 100)                  # 只读 SDK 的备用 domain：和 22 完全分开
EXIT_NO_DATA = 4
EXIT_NO_PUBLISHER = 42


def format_line(stamp, x, y, yaw):
    """唯一的输出格式。ARM base_feed.accept() 解析的就是这一行。"""
    return '%.6f,%.6f,%.6f,%.6f' % (stamp, x, y, yaw)


def battery_percent(message):
    """百分比 0..100；BatteryState 的 percentage 是 0..1。读数不可信时返回 None。"""
    share, volts = message.percentage, message.voltage
    if not message.present or not finite((share, volts)) or not 0 <= share <= 1 or volts <= 0:
        return None
    return 100. * share


class BatteryLine:
    """决定什么时候输出电量行。"""

    def __init__(self):
        self.percent, self.seen, self.sent = None, 0., -math.inf

    def update(self, message, now):
        percent = battery_percent(message)
        if percent is not None:
            self.percent, self.seen = percent, now

    def due(self, now, wanted):
        if (not wanted or self.percent is None or now - self.seen > BATTERY_OLD
                or now - self.sent < BATTERY_EVERY):
            return None
        self.sent = now
        return 'battery,%.6f,%.1f' % (self.seen, self.percent)


def finite(values):
    return all(map(math.isfinite, values))


class Grid:
    """按 1/hz 的时间网格取每格之后到达的第一帧；不累积漂移（逻辑取自 remote_command.py）。"""

    def __init__(self, hz):
        self.period = (1. / hz) if hz else 0.
        self.next = 0.

    def due(self, now):
        if not self.period:
            return True
        if self.next and now < self.next:
            return False
        self.next = (self.next + self.period
                     if self.next and 0 <= now - self.next < self.period else now + self.period)
        return True


class Liveness:
    """SSH 断开 / 没有心跳 / 收到信号就停下来，绝不留孤儿 SDK 进程。"""

    def __init__(self, timeout):
        self.timeout, self.last, self.stopping = timeout, time.monotonic(), False
        self.battery = False                      # 对方说过它认得电量行
        for sig in (signal.SIGHUP, signal.SIGTERM, signal.SIGINT):
            signal.signal(sig, self.stop)

    def stop(self, *unused):
        self.stopping = True

    def alive(self):
        if self.timeout and select.select([0], [], [], 0)[0]:
            try:
                data = os.read(0, 4096)
                if not data:
                    return False                  # stdin EOF = ARM 那头的 SSH 没了
                self.battery |= b'B' in data
            except OSError:
                return False
            self.last = time.monotonic()
        if self.stopping:
            return False
        return not self.timeout or time.monotonic() - self.last < self.timeout


def sdk_template():
    """Read and validate the vendor configuration. Never modify its file."""
    import yaml
    cfg = yaml.safe_load(SDK_CONFIG.read_text())
    if (cfg['server_ip'], cfg['zenoh_port']) != TELEMETRY:
        raise RuntimeError('unexpected telemetry endpoint; verify the current SDK config')
    channel, rpc = cfg['HermesMM']['channel']['backends'], cfg['HermesMM']['rpc']['backends']
    if len(channel) != 1 or channel[0]['type'] != 'zenoh' or len(rpc) != 1 or rpc[0]['type'] != 'zmq':
        raise RuntimeError('unexpected Hermes transport config')
    if not all(isinstance(entry.get('options'), dict) for entry in (channel[0], rpc[0])):
        raise RuntimeError('unexpected Hermes transport options')
    return cfg, channel, rpc


def check_environment(*, driver_only=False):
    """Check imports and SDK resources without starting ROS or opening any socket."""
    import shutil
    if os.environ.get('ROS_DISTRO') != 'humble' or not shutil.which('ros2'):
        raise RuntimeError('需要 ROS 2 Humble，请检查导航环境 setup.bash 及 ros2 命令')
    from rclpy.node import Node
    from rclpy.signals import SignalHandlerOptions
    from rclpy.qos import qos_profile_sensor_data
    from geometry_msgs.msg import Twist
    from ament_index_python.packages import get_package_share_directory
    packages = (('rmw_zenoh_cpp', 'galileo_robot_driver') if driver_only else
                ('rmw_zenoh_cpp', 'rmw_fastrtps_cpp', 'galileo_robot_sdk'))
    for name in packages:
        share = Path(get_package_share_directory(name))
        if not share.is_dir():
            raise RuntimeError('缺失 ROS 2 包 ' + name)
    if not driver_only:
        launch = share / 'launch/galileo_robot_sdk.launch.py'
        if not launch.is_file() or not SDK_CONFIG.is_file():
            raise RuntimeError('缺少 Galileo SDK 启动文件或配置，请核对 ' + str(share) + ' 和 ' + str(SDK_CONFIG))
        sdk_template()
    print('x1w-joystick-env-ok', flush=True)
    return 0


def read_only_sdk_config(workdir, domain, guard):
    """把厂商配置改写成"只读副本"：禁用一切控制路径，RPC 指向本机一个没人监听的端口。"""
    import yaml
    guard.bind(('127.0.0.1', 0))                  # 占住端口号但不监听：SDK 的 RPC 发不出去
    port = guard.getsockname()[1]
    cfg, channel, rpc = sdk_template()
    # The private bridge changes HOME. Keep the stock hardware model lookup.
    if cfg.get('third_config') == '~/.galileo_hardware.yaml' and (HOME/'.galileo_hardware.yaml').is_file():
        cfg['third_config'] = str(HOME/'.galileo_hardware.yaml')
    cfg.update(server_ip='127.0.0.1', rpc_port=port, ros_domain_id=domain,
               enable_control=False,              # 以下每一项都是"不许动机器人"的一部分
               auto_stand_up_on_start=False, idle_zero_keepalive=False,
               publish_zero_to_cmd_vel=False, force_take_control=False,
               stop_move_on_exit=False, restore_joystick_on_exit=False,
               stand_up_policy='', log_to_file=False, hermesmm_template='')
    channel[0]['options']['connect'] = 'tcp/%s:%d' % TELEMETRY
    channel[0]['options']['multicast_scouting'] = False
    rpc[0]['options']['zmq_address'] = 'tcp://127.0.0.1:%d' % port
    path = workdir / 'cfg.yaml'
    path.write_text(yaml.safe_dump(cfg))
    return path


def stream(mode, hz, domain, seconds, idle_timeout, liveness, out=sys.stdout):
    """订阅并输出；返回退出码。mode: 'existing'（用现成的 SDK）或 'private'（自起只读 SDK）。"""
    with tempfile.TemporaryDirectory(prefix='x1w-joystick-', dir='/dev/shm') as folder, \
            socket.socket() as guard:
        work = Path(folder)
        (work / 'logs').mkdir()
        os.environ.update(ROS_LOG_DIR=str(work / 'logs'), ROS_HOME=str(work / '.ros'),
                          ROS_DOMAIN_ID=domain,
                          RMW_IMPLEMENTATION='rmw_zenoh_cpp' if mode == 'existing' else 'rmw_fastrtps_cpp')
        if mode == 'private':
            os.environ.update(HOME=folder, ROS_LOCALHOST_ONLY='1')
        os.chdir(work)                            # ROS 的日志/缓存都落在这个临时目录里
        import rclpy
        from rclpy.node import Node
        from rclpy.signals import SignalHandlerOptions
        from rclpy.qos import qos_profile_sensor_data
        from geometry_msgs.msg import Twist

        rclpy.init(signal_handler_options=SignalHandlerOptions.NO)
        node = Node('x1w_joystick_readonly_' + str(os.getpid()), enable_rosout=False,
                    start_parameter_services=False)
        bridge = None
        grid = Grid(hz)
        state = {'count': 0, 'first': None, 'last': 0.}

        def on_twist(message):
            values = (message.linear.x, message.linear.y, message.angular.z)
            now = time.monotonic()
            if not finite(values):
                return                            # 坏值丢掉，不输出，也不当成零
            if not state['count']:
                state['first'] = now
                print('subscribed %s (geometry_msgs/Twist): normalized joystick command u, not m/s'
                      % TOPIC, file=sys.stderr, flush=True)
            state['last'] = now
            state['count'] += 1
            if not grid.due(now):
                return
            out.write(format_line(now, *values) + '\n')
            out.flush()

        node.create_subscription(Twist, TOPIC, on_twist, qos_profile_sensor_data)
        battery = BatteryLine()
        try:
            from sensor_msgs.msg import BatteryState
            node.create_subscription(BatteryState, BATTERY,
                                     lambda message: battery.update(message, time.monotonic()),
                                     qos_profile_sensor_data)
        except Exception as error:                # noqa: BLE001 - 没有电量也要照常输出手柄
            print('battery unavailable: %s' % error, file=sys.stderr, flush=True)
        saw_publisher = False
        try:
            if mode == 'private':
                for _ in range(7):
                    if not liveness.alive():
                        return 0
                    rclpy.spin_once(node, timeout_sec=.12)
                if len(node.get_node_names_and_namespaces()) != 1:
                    # 这个 domain 上还有别人（上一次没退干净的 SDK / ros2 daemon）。
                    raise RuntimeError('private domain %s is already in use' % domain)
                config = read_only_sdk_config(work, domain, guard)
                if not liveness.alive():
                    return 0
                bridge = subprocess.Popen(
                    ['ros2', 'launch', 'galileo_robot_sdk', 'galileo_robot_sdk.launch.py',
                     'robot_config:=' + str(config), 'node_name:=x1w_joystick_readonly',
                     'log_level:=error'],
                    stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL,
                    stderr=subprocess.DEVNULL, start_new_session=True)
            started, check = time.monotonic(), 0.
            while liveness.alive():
                rclpy.spin_once(node, timeout_sec=.08)
                now = time.monotonic()
                line = battery.due(now, liveness.battery)
                if line:
                    out.write(line + '\n')
                    out.flush()
                if bridge and bridge.poll() is not None:
                    raise RuntimeError('read-only status bridge exited')
                if now > check:
                    check = now + .5
                    saw_publisher |= node.count_publishers(TOPIC) > 0
                if state['first'] is None:
                    if mode == 'existing' and now - started > 4 and not saw_publisher:
                        return EXIT_NO_PUBLISHER
                    # The read-only bridge on SDK 1.0.17 needs about 31 s before
                    # its first publisher. Never extend the live stream idle timer.
                    if now - started > (50 if mode == 'private' else 18):
                        # 静默不是"手柄回中"：宁可退出让 ARM 写 NaN，也不编造零。
                        print('no Twist samples on %s; silence is not zero' % TOPIC,
                              file=sys.stderr, flush=True)
                        return EXIT_NO_DATA
                else:
                    if seconds and now - state['first'] >= seconds:
                        break
                    if now - state['last'] > idle_timeout:
                        print('no new joystick data for %.1f s' % idle_timeout,
                              file=sys.stderr, flush=True)
                        return EXIT_NO_DATA
            return 0
        finally:
            if bridge and bridge.poll() is None:
                with contextlib.suppress(ProcessLookupError):
                    os.killpg(bridge.pid, signal.SIGINT)
                try:
                    bridge.wait(timeout=6)
                except subprocess.TimeoutExpired:
                    with contextlib.suppress(ProcessLookupError):
                        os.killpg(bridge.pid, signal.SIGKILL)
                    bridge.wait(timeout=2)
            node.destroy_node()
            rclpy.try_shutdown()
            # SSH may have already closed both output pipes. Release the ROS
            # bridge before touching stderr, including on a normal UI exit.
            with contextlib.suppress(OSError, ValueError):
                if state['count'] > 1 and state['last'] > state['first']:
                    print('%d samples, %.2f Hz from %s' % (state['count'],
                          (state['count'] - 1) / (state['last'] - state['first']), TOPIC),
                          file=sys.stderr, flush=True)


def selftest():
    """不需要 ROS：只验证输出格式和取样网格 —— 它们是和 ARM 之间的全部约定。"""
    failures = []

    def check(name, condition, detail=''):
        print(('PASS ' if condition else 'FAIL ') + name + (('  ' + detail) if detail and not condition else ''))
        if not condition:
            failures.append(name)

    line = format_line(73421.482, .5125, -1 / 240, .25)
    check('输出就是 4 个逗号分隔的数，没有表头、没有空格', line == '73421.482000,0.512500,-0.004167,0.250000', line)
    check('字段顺序是 时间,linear.x,linear.y,angular.z',
          [float(v) for v in line.split(',')][1:] == [.5125, round(-1 / 240, 6), .25])
    check('不裁剪、不缩放、不加死区：±1 原样输出',
          format_line(1., 1., -1., 0.) == '1.000000,1.000000,-1.000000,0.000000')
    check('NaN / Inf 会被丢弃', not finite((0., float('nan'), 0.)) and not finite((0., 0., float('inf'))))

    grid = Grid(50)
    now, emitted = 1000., []
    for n in range(500):                          # 源端 100 Hz，取样要稳定落在 50 Hz
        now += .01
        if grid.due(now):
            emitted.append(now)
    gaps = [round(b - a, 6) for a, b in zip(emitted, emitted[1:])]
    check('100 Hz 源 → 50 Hz 输出', len(emitted) == 250, str(len(emitted)))
    check('间隔稳定在 20 ms，不累积漂移', set(gaps) == {.02}, str(sorted(set(gaps))[:4]))
    sparse = Grid(50)
    check('源端停了就一行都不输出（静默 ≠ 零）',
          [t for t in (2000., 2000.004, 2000.008) if sparse.due(t)] == [2000.])
    check('hz=0 时不抽样（每条都输出）', all(Grid(0).due(t) for t in (1., 1., 1.)))
    check('private 的备用 domain 和现场的 22 完全分开（80..99）',
          list(PRIVATE_DOMAINS) == list(range(80, 100)) and 22 not in PRIVATE_DOMAINS)

    from types import SimpleNamespace as Message
    def state(share, volts=53.5, present=True):
        return Message(percentage=share, voltage=volts, present=present)
    check('电量 0..1 换算成百分比', abs(battery_percent(state(.988)) - 98.8) < 1e-9)
    check('不可信的电量读数一律丢弃', all(battery_percent(m) is None for m in (
        state(float('nan')), state(1.2), state(-.1), state(.5, 0.), state(.5, float('nan')), state(.5, present=False))))
    battery = BatteryLine()
    battery.update(state(.42), 100.)
    check('对方没说认得电量行就不输出', battery.due(100., False) is None)
    check('电量行的格式', battery.due(100., True) == 'battery,100.000000,42.0')
    battery.update(state(.41), 104.)
    check('每 5 秒最多一行', battery.due(104., True) is None and battery.due(105., True) == 'battery,104.000000,41.0')
    check('没有新消息就不再输出', battery.due(119.5, True) is None)

    print('selftest: %d failed' % len(failures))
    return 1 if failures else 0


def _csv_stream(*args):
    # The Zenoh runtime may write progress messages to fd 1 directly.
    # Retain only the CSV writer on the SSH data pipe, restoring fd 1
    # before auto mode re-execs the private ROS reader.
    sys.stdout.flush()
    with os.fdopen(os.dup(1), 'w', buffering=1) as output:
        os.dup2(2, 1)
        try:
            return stream(*args, out=output)
        finally:
            os.dup2(output.fileno(), 1)


def main():
    parser = argparse.ArgumentParser(description='只读手柄流；不发送任何运动指令')
    parser.add_argument('--hz', type=float, default=50., help='输出频率（0 = 不抽样）')
    parser.add_argument('--domain', default='22', help='existing 模式的 ROS_DOMAIN_ID（旧版 22，JLL Pro 0）')
    parser.add_argument('--private-domain', default=None,
                        help='private 模式用的独立 domain；默认在 %d..%d 里挑一个没人用的'
                             % (PRIVATE_DOMAINS[0], PRIVATE_DOMAINS[-1]))
    parser.add_argument('--mode', choices=['auto', 'existing', 'private'], default='auto')
    parser.add_argument('--seconds', type=float, default=0., help='收到第一条后跑 N 秒（0 = 一直跑）')
    parser.add_argument('--idle-timeout', type=float, default=3.,
                        help='超过这么久没有新消息就退出（让 ARM 写 NaN，而不是保留旧值）')
    parser.add_argument('--heartbeat-timeout', type=float, default=20.,
                        help='stdin 多久没有字节就退出；0 = 关闭（手工调试用）')
    parser.add_argument('--check', action='store_true', help='只检查 ROS 环境与 SDK，不启动节点')
    parser.add_argument('--selftest', action='store_true')
    args = parser.parse_args()
    if args.check:
        return check_environment(driver_only=args.mode == 'existing' and args.domain == '0')
    if args.selftest:
        return selftest()
    liveness = Liveness(args.heartbeat_timeout)
    if args.mode == 'private':
        # 自己起的只读 SDK 绝不和现场的 22 混在一起：用一个独立 domain + 只限本机。
        # 占用检查仍在 stream() 里：domain 上只要还有别的节点就拒绝启动。
        domains = ([args.private_domain] if args.private_domain
                   else [str(d) for d in random.sample(list(PRIVATE_DOMAINS), len(PRIVATE_DOMAINS))])
        for index, domain in enumerate(domains):
            try:
                return _csv_stream('private', args.hz, domain, args.seconds,
                              args.idle_timeout, liveness)
            except RuntimeError as error:
                if 'already in use' not in str(error) or index == len(domains) - 1:
                    raise
                print('%s; trying another private domain' % error, file=sys.stderr, flush=True)
                if not liveness.alive():
                    return 0
        return EXIT_NO_PUBLISHER                  # 到不了这里；留着以免将来改坏了掉进 existing
    code = _csv_stream('existing', args.hz, args.domain, args.seconds, args.idle_timeout, liveness)
    if code == EXIT_NO_PUBLISHER and args.mode == 'auto' and liveness.alive():
        # 换 RMW 必须换进程：rclpy 的中间件在 init 时就加载了，同进程里改不回来。
        print('no publisher on %s in domain %s; restarting with a read-only SDK instance'
              % (TOPIC, args.domain), file=sys.stderr, flush=True)
        os.execv(sys.executable, [sys.executable, SELF, '--mode', 'private',
                                  '--hz', repr(args.hz),
                                  '--seconds', repr(args.seconds),
                                  '--idle-timeout', repr(args.idle_timeout),
                                  '--heartbeat-timeout', repr(args.heartbeat_timeout)])
    return code


if __name__ == '__main__':
    sys.exit(main())
