"""Keep sudo credentials out of arguments, files and diagnostic messages."""
import json
import os
from pathlib import Path
import subprocess
import sys
import tempfile


def main():
    req = json.loads(sys.stdin.buffer.readline())
    password = req.pop('password')
    if '\n' in password or '\r' in password:
        raise ValueError('密码不能包含换行符')
    with tempfile.TemporaryDirectory(prefix='piper-req-') as tmp:
        file = Path(tmp) / 'settings'
        file.write_text(json.dumps(req))
        file.chmod(0o600)
        cmd = ['sudo','-k','-S','-p','','--','/usr/bin/python3','-B','-m','deploy.node',str(file)]
        result = subprocess.run(cmd, input=(password+'\n').encode(),cwd=Path(__file__).resolve().parents[1])
        return result.returncode


if __name__ == '__main__':
    sys.exit(main())
