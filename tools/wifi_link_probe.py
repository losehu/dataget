"""Paired, motion-free UDP comparison on the isolated WiFi link (Linux).

Start --role cat before --role host. Use the same fresh 32-character hex
--token, --seconds and optional --preview on each end. The token is NOT a
control credential. All test bytes are synthetic. No device APIs or configs.

The host measures round trips on 120 Hz requests. The board initiates the
20 Hz ping exchange to independently measure the reverse round trip. Each
side generates only its own scheduled datagrams plus fixed-size replies.
"""
import argparse
from collections import Counter
import errno
import json
import math
import re
import select
import socket
import struct
import time

ENDPOINTS = {'host': ('192.168.57.1', 46430), 'cat': ('192.168.57.2', 46431)}
MAGIC = b'WLABv1!!'
HELLO, READY, END, SAMPLE, PULSE, ACK, STATE, FEEDBACK, PING, PONG, IMAGE = range(11)
HEADER = struct.Struct('!8s16sHBBII')
SIZES = (64, 64, 64, 570, 440, 320, 1024, 650, 256, 256, 1200)
# 160 x 1200 = 192000 payload bytes/s. This optional traffic is measured
# separately from the high priority stream.
RATES = {'host': {SAMPLE: 120, PULSE: 50}, 'cat': {FEEDBACK: 240, STATE: 50, PING: 20}}
REPLIES = {SAMPLE: ACK, PING: PONG}
RX = {'host': {READY, ACK, STATE, FEEDBACK, PING, IMAGE, END},
      'cat': {HELLO, SAMPLE, PULSE, PONG, END}}
BILLION = 10**9
SO_TIMESTAMPNS = getattr(socket, 'SO_TIMESTAMPNS', 35)


def metrics(ns):
    x = sorted(ns)
    def value(p):
        return round(x[math.ceil(p*len(x))-1] / 1e6, 4) if x else None
    return dict(n=len(x), p50=value(.5), p95=value(.95), p99=value(.99),
                p999=value(.999), max=value(1),
                over60=sum(t > 60000000 for t in x), over120=sum(t > 120000000 for t in x))


def gaps(ns):
    return metrics(b-a for a, b in zip(ns, ns[1:]))


class Track:
    def __init__(self):
        self.seen = set()
        self.arrivals = []
        self.advancing = []
        self.wire = []
        self.lags = []
        self.reordered = self.dupes = self.high = 0

    def accept(self, seq, now, lag):
        if seq in self.seen:
            self.dupes += 1
            return False
        if seq < self.high:
            self.reordered += 1
        else:
            # The real receiver discards stale sequence numbers. A late
            # datagram must not make a long silence look shorter.
            self.advancing.append(now)
        self.high = max(self.high, seq)
        self.seen.add(seq)
        self.arrivals.append(now)
        if lag is not None:
            self.lags.append(lag)
            self.wire.append(now-lag)
        return True

    def report(self, total):
        complete = total is not None and total >= self.high
        n = total if complete else self.high
        order = [0] + sorted(self.seen) + [n+1]
        lost = n-len(self.seen)
        return dict(exact_total=complete, sent=n if complete else None,
                    received=len(self.seen), lost=lost, loss_pct=round(100*lost/max(n, 1), 5),
                    max_consecutive_lost=max(b-a-1 for a,b in zip(order,order[1:])),
                    reordered=self.reordered, duplicates=self.dupes,
                    rx_gap_ms=gaps(self.arrivals),
                    advancing_gap_ms=gaps(self.advancing),
                    kernel_gap_ms=gaps(sorted(self.wire)) if len(self.wire)==len(self.arrivals) else None,
                    kernel_to_user_ms=metrics(self.lags))


def decode(buf, args):
    if len(buf) < HEADER.size:
        return None
    magic, token, seconds, preview, kind, seq, ref = HEADER.unpack_from(buf)
    if (magic != MAGIC or token != args.token or seconds != args.seconds
            or preview != args.preview or kind not in RX[args.role] or len(buf)!=SIZES[kind]
            or (kind == IMAGE and not args.preview) or max(seq, ref) > 1000*(seconds+2)
            or (kind > END and seq == 0)):
        return None
    return kind, seq, ref


def kernel_lag(ancillary, wall):
    for level, key, data in ancillary:
        if level == socket.SOL_SOCKET and key == SO_TIMESTAMPNS and len(data) >= 16:
            sec, ns = struct.unpack_from('=qq', data)
            lag = wall - (sec*BILLION+ns)
            if 0 <= lag <= BILLION:
                return lag
    return None


def run(args, sock):
    host = args.role == 'host'
    rates = dict(RATES[args.role])
    if not host and args.preview:
        rates[IMAGE] = 160
    primary, video = Track(), Track()
    latest, reversals = Counter(), Counter()
    ack_rx, feedback_rx = [], []
    sequences = [0, 0]
    totals = [None, None]
    rtts, requests, skipped, late = [], {}, Counter(), []
    errors = Counter()
    pads = [bytes(size-HEADER.size) for size in SIZES]
    priority = None
    tx = []
    def send(kind, ref=0):
        nonlocal priority
        channel = int(kind == IMAGE)
        if kind == END:
            seq, ref = sequences
        else:
            seq = sequences[channel]+1 if kind > END else 0
        packet = HEADER.pack(MAGIC, args.token, args.seconds, args.preview, kind, seq, ref) + pads[kind]
        try:
            tos = 0x20 if channel else 0xb8
            if getattr(args, 'split_priority', False) and (host or kind == ACK):
                tos = 0xc0
            if priority != tos:
                sock.setsockopt(socket.IPPROTO_IP, socket.IP_TOS, tos)
                priority = tos
            sent = time.monotonic_ns()
            sock.send(packet)
        except OSError as exc:
            errors[errno.errorcode.get(exc.errno, str(exc.errno))] += 1
            return
        if kind > END:
            sequences[channel] = seq
            if not channel:
                tx.append(sent)
            if kind in REPLIES:
                requests[seq] = sent

    def receive():
        try:
            packet, anc, flags, _ = sock.recvmsg(1500, 80)
        except BlockingIOError:
            return None
        except OSError as exc:
            errors[errno.errorcode.get(exc.errno, str(exc.errno))] += 1
            return None
        wall = time.time_ns()
        now = time.monotonic_ns()
        item = decode(packet, args) if not flags & socket.MSG_TRUNC else None
        if item is None:
            return None
        kind, seq, ref = item
        if kind == HELLO:
            send(READY)
        elif kind == END:
            totals[:] = [seq, ref]
        elif kind > END:
            track = video if kind == IMAGE else primary
            if track.accept(seq, now, kernel_lag(anc, wall)):
                if kind != IMAGE:
                    label = {SAMPLE:'sample', ACK:'ack', STATE:'status', FEEDBACK:'feedback',
                             PULSE:'heartbeat', PING:'ping', PONG:'pong'}[kind]
                    if seq < latest[label]:
                        reversals[label] += 1
                    else:
                        latest[label] = seq
                        if kind == ACK:
                            ack_rx.append(now)
                        elif kind == FEEDBACK:
                            feedback_rx.append(now)
                if kind in REPLIES and now < finish + 600000000:
                    send(REPLIES[kind], seq)
                elif kind in (ACK, PONG) and ref in requests:
                    rtts.append(now-requests.pop(ref))
        return kind

    deadline = time.monotonic()+20
    next_hello = 0
    finish = 0
    while time.monotonic() < deadline:
        if host and time.monotonic() >= next_hello:
            send(HELLO)
            next_hello = time.monotonic()+.2
        if select.select([sock], [], [], .1)[0] and receive() == (READY if host else HELLO):
            break
    else:
        raise TimeoutError('no matching peer within 20s')
    start = time.monotonic_ns()+400000000
    finish = start+args.seconds*BILLION
    # After the last scheduled packet, leave 600 ms for outstanding replies,
    # repeat final counters for 1 s, then drain through the end of the trial.
    next_end = finish+700000000
    slots = dict.fromkeys(rates, 0)
    due = dict.fromkeys(rates, start)
    while True:
        now = time.monotonic_ns()
        if now >= finish+2100000000:
            break
        if now < finish:
            for kind, hz in rates.items():
                if now < due[kind]:
                    continue
                late.append(now-due[kind])
                slot = (now-start)*hz//BILLION
                slot = max(slots[kind], slot)
                skipped[str(kind)] += slot-slots[kind]
                slots[kind] = slot+1
                due[kind] = start+((slot+1)*BILLION+hz-1)//hz
                send(kind)
            wait = max(0, min(due.values())-time.monotonic_ns())/BILLION
        else:
            if next_end <= now < finish+1700000000:
                send(END)
                next_end = now+100000000
            wait = .02
        if select.select([sock], [], [], min(wait, .02))[0]:
            for _ in range(32):
                if receive() is None:
                    break
    rx = primary.report(totals[0])
    return dict(role=args.role, seconds=args.seconds, preview=args.preview,
                split_priority=getattr(args, 'split_priority', False),
                within_kind_reordered=dict(reversals), ack_gap_ms=gaps(ack_rx),
                feedback_gap_ms=gaps(feedback_rx),
                tx=sequences[0], tx_gap_ms=gaps(tx), rx=rx,
                preview_tx=sequences[1], preview_rx=video.report(totals[1]) if args.preview else None,
                rtt_ms=metrics(rtts), unanswered=len(requests), send_late_ms=metrics(late),
                skipped_slots=sum(skipped.values()), socket_errors=dict(errors),
                complete=bool(rx['exact_total'] and rx['received'] and rtts))


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--role', required=True, choices=ENDPOINTS)
    parser.add_argument('--token', required=True, help='new 16-byte random run ID, in hex')
    parser.add_argument('--seconds', default=45, type=int)
    parser.add_argument('--preview', action='store_true')
    parser.add_argument('--split-priority', action='store_true',
                        help='mark host control and board ACKs separately from routine feedback')
    args = parser.parse_args()
    if not re.fullmatch('[0-9a-fA-F]{32}', args.token) or not 3 <= args.seconds <= 300:
        parser.error('expected a 32-character hex token and 3..300 seconds')
    args.token = bytes.fromhex(args.token)
    try:
        with socket.socket(socket.AF_INET, socket.SOCK_DGRAM) as sock:
            sock.bind(ENDPOINTS[args.role])
            sock.connect(ENDPOINTS['cat' if args.role == 'host' else 'host'])
            try:
                sock.setsockopt(socket.SOL_SOCKET, SO_TIMESTAMPNS, 1)
            except OSError:
                pass
            sock.setblocking(False)
            report = run(args, sock)
    except OSError as error:
        report = dict(role=args.role, complete=False, error=str(error))
    print(json.dumps(report, separators=(',', ':')), flush=True)
    return 0 if report['complete'] else 1


if __name__ == '__main__':
    raise SystemExit(main())
