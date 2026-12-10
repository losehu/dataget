#!/bin/sh
# Was a frame drop / slow write caused by data transfer? Lists camera sequence gaps
# (LubanCat pipeline monitor, needs sudo -> CAT_PW) and per-episode frame_to_write.
# Usage: ./check_capture.sh [hours=3]
set -eu
cd "$(dirname "$0")"; W=${XFER_DIR:-$HOME/.piper-xfer}
ARM_HOST=${ARM_HOST:-arm@192.168.2.5}
: "${CAT_PW:?export CAT_PW}"
HOURS=${1:-3}
ARM_NOW=$(ssh -S "$W/arm.sock" "$ARM_HOST" 'date +%s.%N')
CAT="ssh -S $W/cat.sock cat@192.168.56.1"
N=$(( HOURS * 120 ))   # pipeline files are 30 s each
printf '%s\n' "$CAT_PW" | $CAT "sudo -S -p '' sh -c 'cd /var/log/piper-camera-monitor/pipeline && for f in \$(ls pipeline-*.json.gz | tail -$N); do zcat \$f; echo; done' > /tmp/cc_pipe_check.json"
$CAT "python3 - $ARM_NOW" <<'PY'
import json, sys, time, glob, os
arm_now = float(sys.argv[1]); cat_now = time.time()
up = float(open('/proc/uptime').read().split()[0])
off = arm_now - cat_now
def t(mono, shift=0): return time.strftime('%m-%d %H:%M:%S', time.localtime(cat_now - up + mono + shift))
last = {}; ev = []; first = None
for line in open('/tmp/cc_pipe_check.json'):
    line = line.strip()
    if not line: continue
    d = json.loads(line); first = d['start_mono'] if first is None else first
    for fr in d['frames']:
        c, s, cap, dq = fr[0], fr[1], fr[2], fr[3]
        if c in last and s - last[c] > 1:
            ev.append((cap, c, s - last[c] - 1, (dq - cap) * 1000))
        last[c] = s
os.unlink('/tmp/cc_pipe_check.json')
print('== camera device drops (ARM time / LubanCat time); log covers from ARM', t(first, off) if first else '-')
for cap, c, n, dq in ev:
    print('  ARM %s  Cat %s  %s lost %d  dq-cap %.1f ms' % (t(cap, off), t(cap), c, n, dq))
if not ev: print('  none')
print('== episodes: frame_to_write p95/max (s), QC issues   [ARM time of quality.json]')
for f in sorted(glob.glob('/home/cat/Piper网线遥操数据/raw/*.quality.json')):
    q = json.load(open(f)); q = q.get('quality', q); w = q.get('frame_to_write_ms') or {}
    mt = time.strftime('%H:%M:%S', time.localtime(os.path.getmtime(f) + off))
    print('  %s [%s] write %.2f/%.2f  %s' % (os.path.basename(f)[:14], mt, w.get('p95', 0) / 1000, w.get('max', 0) / 1000,
          '; '.join(q.get('issues', [])) or 'ok'))
print('Normal write p95 ~0.2 s. Compare drop times with ~/.piper-xfer/migration.log and the archive start time (~/采集数据归档/LubanCat_<date>_<HHMMSS>).')
PY
