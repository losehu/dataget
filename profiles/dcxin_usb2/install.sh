#!/bin/sh
# Install the generic DCXIN USB 2.0 keeper on a paired RK3588 (Cat) board.
# Run from this directory: sudo sh install.sh
#
# - camera ports come from /home/cat/piper_wired_node/config.json, no profile
# - boot service + udev hotplug recovery (camera back on USB 3 -> switch again)
# - replaces the older per-board units (piper-dcxin-usb2@<profile>,
#   piper-ghn-usb2, piper-dcxin-usb2-recover@<profile>.timer); they have no
#   ExecStop, so stopping them never touches the hub or cameras
# - never edits config.json and never restarts piper-cat-video / piper-cat-node
# - backs everything up to /home/cat/deploy_backup_<time>_usb2 first
set -eu

[ "$(id -u)" = 0 ] || { echo "请用 sudo 运行" >&2; exit 1; }
here=$(cd "$(dirname "$0")" && pwd)
for f in camera_usb2.py piper-dcxin-usb2.service piper-dcxin-usb2-recover.service 75-piper-dcxin-usb2.rules; do
    [ -f "$here/$f" ] || { echo "缺少 $f" >&2; exit 1; }
done
config=/home/cat/piper_wired_node/config.json
[ -f "$config" ] || { echo "缺少 $config" >&2; exit 1; }

# Validate the new script against this board before changing anything.
python3 -I -B -c 'import ast,sys; ast.parse(open(sys.argv[1]).read())' "$here/camera_usb2.py"

backup=/home/cat/deploy_backup_$(date +%Y%m%d_%H%M%S)_usb2
mkdir -p "$backup"
systemctl list-unit-files --no-legend 'piper-dcxin*' 'piper-ghn*' > "$backup/unit-files.txt" 2>&1 || true
systemctl list-units --all --no-legend 'piper-dcxin*' 'piper-ghn*' > "$backup/units.txt" 2>&1 || true
for f in /usr/local/libexec/piper-camera-usb2.py /usr/local/libexec/ghn_camera_usb2.py \
         /etc/systemd/system/piper-dcxin-usb2* /etc/systemd/system/piper-ghn-usb2* \
         /etc/udev/rules.d/75-piper-dcxin-usb2.rules; do
    if [ -e "$f" ]; then cp -a "$f" "$backup/"; fi
done
for d in /etc/systemd/system/*.wants; do
    for f in "$d"/piper-dcxin-usb2* "$d"/piper-ghn-usb2*; do
        if [ -L "$f" ]; then echo "$f -> $(readlink "$f")" >> "$backup/wants.txt"; fi
    done
done
chown -R cat:cat "$backup" 2>/dev/null || true
echo "备份：$backup"

# Retire the per-board units (instances are discovered, not hard-coded).
old=$(systemctl list-units --all --no-legend --plain 'piper-dcxin-usb2@*' 'piper-dcxin-usb2-recover@*' 'piper-ghn-usb2*' | awk '{print $1}')
old="$old $(systemctl list-unit-files --no-legend --plain 'piper-ghn-usb2*' | awk '{print $1}')"
for d in /etc/systemd/system/*.wants; do
    for f in "$d"/piper-dcxin-usb2@* "$d"/piper-dcxin-usb2-recover@* "$d"/piper-ghn-usb2*; do
        if [ -L "$f" ]; then old="$old $(basename "$f")"; fi
    done
done
old=$(echo "$old" | tr ' ' '\n' | grep -E '\.(service|timer)$' | sort -u -r || true)
# Timers sort after services in reverse order, so they stop first.
for u in $old; do
    systemctl stop "$u" 2>/dev/null || true
    systemctl disable "$u" 2>/dev/null || true
    echo "停用旧单元 $u"
done
for d in /etc/systemd/system/*.wants; do
    rm -f "$d"/piper-dcxin-usb2@* "$d"/piper-dcxin-usb2-recover@* "$d"/piper-ghn-usb2*
done
rm -f /etc/systemd/system/piper-dcxin-usb2@.service \
      /etc/systemd/system/piper-dcxin-usb2-recover@.service \
      /etc/systemd/system/piper-dcxin-usb2-recover@.timer \
      /etc/systemd/system/piper-ghn-usb2.service \
      /usr/local/libexec/ghn_camera_usb2.py

install -m 0755 "$here/camera_usb2.py" /usr/local/libexec/piper-camera-usb2.py
install -m 0644 "$here/piper-dcxin-usb2.service" "$here/piper-dcxin-usb2-recover.service" /etc/systemd/system/
install -m 0644 "$here/75-piper-dcxin-usb2.rules" /etc/udev/rules.d/
systemctl daemon-reload
udevadm control --reload
systemctl enable piper-dcxin-usb2.service
# No-op when the cameras are already at 480M; switches them only when idle.
systemctl restart piper-dcxin-usb2.service || true

echo "--- 状态"
systemctl --no-pager --lines=5 status piper-dcxin-usb2.service || true
python3 -I -B /usr/local/libexec/piper-camera-usb2.py --check
