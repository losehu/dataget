#!/usr/bin/python3
"""Additively wire 边录边传 (live archive) into a collector app directory.

Usage: patch_live_archive.py ~/piper_teleop_cat [--rate 20] [--disable]

It copies live_archive_ui.py into the app, inserts three calls into teleop.py
(import, start+tick, close), and writes the app's live_archive.json. Settings live
there, NOT in config.json, because teleop.py rewrites config.json on every follow start.
Re-running is safe; the original teleop.py is kept as teleop.py.bak_prelivearchive.
--disable only flips enabled to false (the app reads live_archive.json at startup).
"""
import argparse
import json
from pathlib import Path
import shutil
import sys

HERE = Path(__file__).resolve().parent
DEFAULTS = dict(enabled=True, rate_mb_s=20.0, rate_recording_mb_s=0.0, quiet_s=5.0, poll_s=3.0,
                archive_root=str(Path.home() / '采集数据归档'))
EDITS = [
    ("from storage import require_storage",
     "from storage import require_storage\nimport live_archive_ui"),
    ("        self.window.after(100, self.tick)\n        if self.library and self.library.counts()['pending']:",
     "        live_archive_ui.start(self)\n"
     "        self.window.after(100, self.tick)\n        if self.library and self.library.counts()['pending']:"),
    ("        self.window.after(100, self.tick)\n        if self.switching_transport:",
     "        self.window.after(100, self.tick)\n        live_archive_ui.tick(self)\n        if self.switching_transport:"),
    ("        if self.cameras:self.cameras.close()",
     "        live_archive_ui.close(self)\n        if self.cameras:self.cameras.close()"),
]


def main():
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument('app', type=Path)
    ap.add_argument('--rate', type=float, default=DEFAULTS['rate_mb_s'])
    ap.add_argument('--disable', action='store_true')
    o = ap.parse_args()
    app = o.app.expanduser().resolve()
    teleop, settings = app / 'teleop.py', app / 'live_archive.json'
    if not teleop.exists() or not (app / 'config.json').exists():
        sys.exit('not a collector app directory: %s' % app)

    current = json.loads(settings.read_text()) if settings.exists() else {}
    section = dict(DEFAULTS, **current)
    section['enabled'] = not o.disable
    section['rate_mb_s'] = o.rate
    settings.write_text(json.dumps(section, ensure_ascii=False, indent=2) + '\n')
    print('live_archive.json =', json.dumps(section, ensure_ascii=False))
    if o.disable:
        print('disabled; code left as is (restart the app to apply)')
        return

    shutil.copy2(HERE / 'live_archive_ui.py', app / 'live_archive_ui.py')
    text = teleop.read_text()
    if 'live_archive_ui' in text:
        print('teleop.py already patched')
        return
    backup = teleop.with_name('teleop.py.bak_prelivearchive')
    if not backup.exists():
        shutil.copy2(teleop, backup)
    for old, new in EDITS:
        if text.count(old) != 1:
            sys.exit('teleop.py does not match (%d hits): %r' % (text.count(old), old[:60]))
        text = text.replace(old, new)
    teleop.write_text(text)
    print('teleop.py patched (backup %s); restart the collector app to apply' % backup.name)


if __name__ == '__main__':
    main()
