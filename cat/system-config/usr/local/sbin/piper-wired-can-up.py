#!/usr/bin/python3
"""Configure one explicitly bound SocketCAN interface. Never open a CAN socket."""
import json
from pathlib import Path
import subprocess
import time


NET = Path('/sys/class/net')
BINDING = Path('/etc/piper/can.json')


def locate(binding):
    matches = []
    for net in NET.iterdir():
        try:
            if (net / 'type').read_text().strip() != '280':
                continue
            device = (net / 'device').resolve()
            usb = next((p for p in (device, *device.parents) if (p / 'idVendor').exists()), None)
            if not usb or (usb / 'serial').read_text().strip() != binding['serial']:
                continue
        except FileNotFoundError:
            continue
        matches.append(net)
    if len(matches) > 1:
        raise RuntimeError('Duplicate USB-CAN serial, refusing to select a channel')
    if not matches:
        return None
    net = matches[0]
    props = subprocess.check_output(['udevadm', 'info', '-q', 'property', '-p', str(net)],
                                    text=True).splitlines()
    if ('ID_SERIAL_SHORT=' + binding['serial'] not in props or
            'ID_SERIAL=' + binding['id_serial'] not in props):
        raise RuntimeError('USB-CAN identity mismatch')
    return net.name


def status(channel):
    data = json.loads(subprocess.check_output(['ip', '-j', '-details', 'link', 'show', 'dev', channel]))[0]
    link = data.get('linkinfo', {})
    if link.get('info_kind') != 'can':
        raise RuntimeError('Selected interface is not SocketCAN')
    return 'UP' in data['flags'], link['info_data']


def ensure(binding, timeout=15):
    deadline = time.monotonic() + timeout
    channel = locate(binding)
    while channel is None:
        if time.monotonic() >= deadline:
            raise RuntimeError('Bound USB-CAN device is absent')
        time.sleep(.2)
        channel = locate(binding)
    target = binding['channel']
    if channel != target and (NET / target).exists():
        raise RuntimeError(target + ' is occupied, refusing to replace another interface')

    def change(*args):
        if locate(binding) != channel:
            raise RuntimeError('USB-CAN changed during setup')
        subprocess.run(['ip', 'link', 'set', 'dev', channel, *args], check=True)

    up, info = status(channel)
    if not up:
        if channel != target:
            change('name', target)
            channel = target
        change('type', 'can', 'bitrate', '1000000', 'restart-ms', '0')
        if binding['role'] == 'cat':
            change('txqueuelen', '20')
        change('up')
        up, info = status(channel)
    if (not up or channel != target or locate(binding) != target or
            info.get('bittiming', {}).get('bitrate') != 1000000 or info.get('restart_ms', 0) != 0):
        raise RuntimeError('Unexpected CAN name, bitrate or restart policy. Refusing to reset an active link.')
    return dict(channel=channel, bitrate=1000000, robot_commands_sent=0)


if __name__ == '__main__':
    print(json.dumps(ensure(json.loads(BINDING.read_text()))))
