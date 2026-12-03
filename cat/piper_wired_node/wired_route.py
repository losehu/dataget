"""Read-only Linux rtnetlink checks, without spawning processes in the live app.
Protocol: kernel.org/doc/html/latest/netlink/specs/rt-route.html
"""
import os
import socket
import struct


def attributes(payload):
    result = {}
    offset = 0
    while offset+4 <= len(payload):
        length, kind = struct.unpack_from('=HH', payload, offset)
        if length < 4 or offset+length > len(payload):
            raise ValueError('Invalid kernel route attribute')
        result[kind & 0x3fff] = payload[offset+4:offset+length]
        offset += (length+3) & ~3
    return result


def attribute(kind, data):
    size = 4+len(data)
    return struct.pack('=HH', size, kind)+data+bytes((-size) % 4)


def query(sock, kind, flags, sequence, body):
    message = struct.pack('=IHHII', 16+len(body), kind, flags, sequence, 0)+body
    sock.sendto(message, (0, 0))
    while True:
        packet, sender = sock.recvfrom(65535)
        if sender[0] != 0:
            raise RuntimeError('Route reply did not come from the kernel')
        offset = 0
        while offset+16 <= len(packet):
            size, msg_type, msg_flags, seq, unused = struct.unpack_from('=IHHII', packet, offset)
            if size < 16 or offset+size > len(packet):
                raise ValueError('Invalid kernel route message')
            payload = packet[offset+16:offset+size]
            offset += (size+3) & ~3
            if seq != sequence:
                continue
            if msg_flags & 0x10:
                raise RuntimeError('Kernel route dump changed during inspection')
            if msg_type == 2:
                error = struct.unpack_from('=i', payload)[0]
                if error:
                    raise OSError(-error, os.strerror(-error))
                return
            if msg_type == 3:
                return
            yield msg_type, payload
            if not msg_flags & 2:
                return


def check_ipv4_route(cfg):
    index = socket.if_nametoindex(cfg['interface'])
    source = socket.inet_aton(cfg['local_ip'])
    with socket.socket(socket.AF_NETLINK, socket.SOCK_RAW, socket.NETLINK_ROUTE) as sock:
        sock.settimeout(.04)
        body = struct.pack('=BBBBI', socket.AF_INET, 0, 0, 0, 0)
        found = False
        for kind, payload in query(sock, 22, 0x301, 1, body):
            if kind != 20 or len(payload) < 8:
                continue
            family, prefix, flags, scope, device_index = struct.unpack_from('=BBBBI', payload)
            attrs = attributes(payload[8:])
            if family == socket.AF_INET and device_index == index and attrs.get(2, attrs.get(1)) == source:
                found = True
        if not found:
            raise RuntimeError('有线固定 IP 尚未就绪: '+cfg['local_ip'])
        body = struct.pack('=BBBBBBBBI', socket.AF_INET, 32, 32, 0, 0, 0, 0, 0, 0)
        body += attribute(1, socket.inet_aton(cfg['peer_ip']))+attribute(2, source)
        for kind, payload in query(sock, 26, 1, 2, body):
            if kind != 24 or len(payload) < 12:
                continue
            attrs = attributes(payload[12:])
            if attrs.get(4) == struct.pack('=I', index) and 5 not in attrs and 18 not in attrs:
                return
            raise RuntimeError('拒绝经其他网口/热点/网关转发机械臂控制')
        raise RuntimeError('内核未确认专用有线路由')
