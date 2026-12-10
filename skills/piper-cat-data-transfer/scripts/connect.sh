#!/bin/sh
# Open ssh ControlMaster sockets for ARM and LubanCat (LubanCat is reached through ARM).
# Passwords only via env: ARM_PW, CAT_PW. Sockets: ${XFER_DIR:-~/.piper-xfer}/{arm,cat}.sock (macOS limits socket path length) (valid 4 h).
set -eu
cd "$(dirname "$0")"; W=${XFER_DIR:-$HOME/.piper-xfer}; mkdir -p "$W"; chmod 700 "$W"
ARM_HOST=${ARM_HOST:-arm@192.168.2.5}
: "${ARM_PW:?export ARM_PW}" "${CAT_PW:?export CAT_PW}"
cat > "$W/askpass" <<'A'
#!/bin/sh
printf '%s\n' "$PW"
A
chmod 700 "$W/askpass"
export SSH_ASKPASS="$W/askpass" SSH_ASKPASS_REQUIRE=force DISPLAY=${DISPLAY:-x}
opts="-o ControlMaster=yes -o ControlPersist=4h -o StrictHostKeyChecking=accept-new"
if ! ssh -o ControlPath="$W/arm.sock" -O check "$ARM_HOST" 2>/dev/null; then
  PW=$ARM_PW ssh -fN $opts -o ControlPath="$W/arm.sock" "$ARM_HOST"
fi
if ! ssh -o ControlPath="$W/cat.sock" -O check cat@192.168.56.1 2>/dev/null; then
  PW=$CAT_PW ssh -fN $opts -o ControlPath="$W/cat.sock" -o HostKeyAlias=192.168.56.1 \
    -o "ProxyCommand=ssh -o ControlPath=$W/arm.sock $ARM_HOST -W 192.168.56.1:22" cat@192.168.56.1
fi
ssh -S "$W/arm.sock" "$ARM_HOST" 'echo "ARM ok: $(hostname) $(date +%T)"'
ssh -S "$W/cat.sock" cat@192.168.56.1 'echo "LubanCat ok: $(hostname) $(date +%T) (clock is wrong, see SKILL.md)"; df -h / | tail -1'
