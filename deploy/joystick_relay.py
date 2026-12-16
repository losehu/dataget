"""Select a pinned, restricted SSH jump by the current PiPER connection."""
import json
import os
from pathlib import Path


def relay_args(directory, network):
    name = network['connection_profile']
    paired = network.get('paired_profiles')
    pins = json.loads((directory/'connection.json').read_bytes())['relay_profiles']
    if (name not in ('ethernet','usb_rndis','wifi') or not isinstance(pins,list)
            or not isinstance(paired,list) or name not in pins or name not in paired):
        raise ValueError('当前采集链路未配对手柄转发')
    return ['/usr/bin/ssh','-F',str(directory/'ssh_config'),'-T','x1w-cat-'+name]


if __name__ == '__main__':
    net = json.loads((Path.home()/'piper_teleop_cat/network.json').read_bytes())
    args = relay_args(Path(__file__).resolve().parent, net)
    os.execv(args[0],args)
