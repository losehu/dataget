"""Build the local legacy piper-ap80 helper without reading the WiFi key."""
import hashlib
from pathlib import Path
import sys


def build(base):
    if hashlib.sha256(base).hexdigest() != 'bf12838d3564a10d5a5ba4617c805908830a07399050436173b3368a81d099cf':
        raise ValueError('unsupported legacy AP helper')
    source = base.decode()
    functions = Path(__file__).with_name('boot_channel.py').read_text()
    source = source.replace('def prepare():',functions+'\n\ndef prepare():')
    source = source.replace('def verify():','''    request = Path('/run/piper-app-scan')
    scan_requested = request.exists()
    request.unlink(missing_ok=True)
    if not configure_fixed(dest) and scan_requested:
        configure(dest,iface)


def verify():
    config = dest.read_text()''')
    begin = source.index("        if 'type AP' in text")
    end = source.index('\n',begin)
    source = source[:begin]+'        if matches(config,text):'+source[end:]
    source = source.replace("print('PiPER 80 MHz AP online at 5210 MHz center')",
                            """PENDING.unlink(missing_ok=True)
            print('PiPER online:',next(row.strip() for row in text.splitlines() if 'channel ' in row))""")
    source = source.replace('Radio did not confirm 80 MHz at 5210 MHz center','Radio did not confirm selected channel and width')
    compile(source,'piper-ap80','exec')
    return source


if __name__ == '__main__':
    base = Path('/usr/local/libexec/piper-ap80.before-auto-20261221')
    sys.stdout.write(build((base if base.exists() else Path('/usr/local/libexec/piper-ap80')).read_bytes()))
