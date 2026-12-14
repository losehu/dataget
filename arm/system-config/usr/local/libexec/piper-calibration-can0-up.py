#!/usr/bin/python3
"""Legacy launcher. Only the installed, serial-bound ARM leader may be configured."""
import json
import os
from pathlib import Path
import sys

if __name__ == '__main__':
    binding = json.loads(Path('/etc/piper/can.json').read_text())
    if binding['role'] != 'arm' or sys.argv[1:] not in ([], [binding['channel']]):
        raise SystemExit('Requested channel is not the bound ARM leader')
    helper = '/usr/local/sbin/piper-wired-can-up.py'
    os.execv(helper, [helper])
