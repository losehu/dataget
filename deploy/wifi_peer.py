"""Bind only the paired PiPER IPv4 peer on wireless networks with proxy ARP."""
import json
from pathlib import Path

from . import wifi

SCRIPT = '/etc/NetworkManager/dispatcher.d/94-piper-wireless-peer'
HEADER = '#!/usr/bin/python3 -I\n# PiPER wireless peer v1\n'


def identity(role, plan):
    peer = 'arm' if role == 'cat' else 'cat'
    port = wifi.binding(plan, role)
    other = wifi.binding(plan, peer)
    uid = (port['uuid'] if role == 'arm' and plan['wifi']['mode'] == 'lan'
           else wifi._uid(role, port['mac']))
    if not wifi.UUID.fullmatch(uid):
        raise ValueError('无线配对缺少有效网络标识')
    return dict(dev=port['name'], mac=port['mac'], uuid=uid, local=wifi.IP[role],
                peer=wifi.IP[peer], remote=other['mac'])


def dispatcher(info):
    # NM executes dispatchers by name. The .57.1 address helper runs first.
    return HEADER + 'cfg = ' + repr(info) + '\n' + """import json, os, subprocess, sys
from pathlib import Path

dev = cfg['dev']
if (sys.argv[1:] not in ([dev, 'up'], [dev, 'dhcp4-change'])
        or os.environ.get('CONNECTION_UUID') != cfg['uuid']
        or Path('/sys/class/net', dev, 'address').read_text().strip().lower() != cfg['mac']):
    sys.exit(0)
ip = '/usr/sbin/ip'
routes = json.loads(subprocess.check_output([ip, '-j', '-4', 'route', 'get', cfg['peer']]))
if (len(routes) == 1 and routes[0].get('dev') == dev and not routes[0].get('gateway')
        and routes[0].get('prefsrc') == cfg['local']):
    subprocess.run([ip, '-4', 'neigh', 'replace', cfg['peer'], 'lladdr', cfg['remote'],
                    'nud', 'permanent', 'dev', dev], check=True)
"""


def pin(info, run):
    run('ip','-4','neigh','replace',info['peer'],'lladdr',info['remote'],
        'nud','permanent','dev',info['dev'])


def install(journal, role, plan, run):
    if plan['wifi']['mode'] != 'lan':
        return
    # A shared access point may swallow ARP for a secondary subnet. No change
    # to the uplink gateway, main IP, ethernet or USB neighbors.
    info = identity(role, plan)
    path = Path(SCRIPT)
    if path.exists() and not path.read_text().startswith(HEADER):
        raise RuntimeError('已有其他无线地址配置，拒绝覆盖')
    old = json.loads(run('ip','-j','-4','neigh','show','to',info['peer'],'dev',info['dev']))
    if any(row.get('lladdr',info['remote']).lower() != info['remote'] for row in old):
        raise RuntimeError('无线专用地址已被其他设备占用')
    keep = any('PERMANENT' in row.get('state',[]) for row in old)
    journal.meta['paired_neighbor'] = dict(info, keep=keep)
    journal.save()
    journal.write(path, dispatcher(info),0o755,(0,0))
    pin(info, run)


def remove(journal, run):
    info = journal.meta.get('paired_neighbor')
    if not info or info['keep']:
        return
    rows = json.loads(run('ip','-j','-4','neigh','show','to',info['peer'],'dev',info['dev'],
                          check=False) or '[]')
    if any(row.get('lladdr') == info['remote'] and 'PERMANENT' in row.get('state',[]) for row in rows):
        run('ip','-4','neigh','del',info['peer'],'dev',info['dev'],check=False)
