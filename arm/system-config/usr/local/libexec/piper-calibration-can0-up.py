#!/usr/bin/python3
"""Configure a verified Piper CAN network interface. Contains no CAN sender."""
import json
import subprocess
import sys

EXPECTED='bytewerk_candleLight_USB_to_CAN_adapter_0034001C4648570C20303731'
EXPECTED_SERIALS={'can0':EXPECTED,'can1':'bytewerk_candleLight_USB_to_CAN_adapter_002E00474648570C20303731'}
IP='/usr/sbin/ip'


def ensure(check_output=None,run=None,channel='can0'):
    if channel not in EXPECTED_SERIALS:raise ValueError('Unsupported CAN interface')
    check_output=check_output or subprocess.check_output;run=run or subprocess.run
    props=check_output(['/usr/bin/udevadm','info','-q','property','-p','/sys/class/net/'+channel],text=True)
    if 'ID_SERIAL='+EXPECTED_SERIALS[channel] not in props.splitlines():raise RuntimeError(channel+' USB identity mismatch; no changes made')
    def read():return json.loads(check_output([IP,'-j','-details','link','show',channel],text=True))[0]
    info=read();bitrate=info.get('linkinfo',{}).get('info_data',{}).get('bittiming',{}).get('bitrate')
    if 'UP' in info['flags']:
        if bitrate!=1000000:raise RuntimeError('Active '+channel+' has unexpected bitrate; refusing to interrupt it')
        return dict(changed=False,channel=channel,**{channel:'UP'},bitrate=bitrate,robot_commands_sent=0)
    run([IP,'link','set',channel,'type','can','bitrate','1000000'],check=True)
    run([IP,'link','set',channel,'up'],check=True)
    info=read();bitrate=info.get('linkinfo',{}).get('info_data',{}).get('bittiming',{}).get('bitrate')
    if 'UP' not in info['flags'] or bitrate!=1000000:raise RuntimeError(channel+' initialization did not reach UP at 1Mbps')
    return dict(changed=True,channel=channel,**{channel:'UP'},bitrate=bitrate,robot_commands_sent=0)


if __name__=='__main__':
    if len(sys.argv)>2:raise SystemExit('Usage: can_setup.py [can0|can1]')
    print(json.dumps(ensure(channel=sys.argv[1] if len(sys.argv)==2 else 'can0')))
