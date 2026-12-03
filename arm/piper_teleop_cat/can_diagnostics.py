"""Linux SocketCAN error decoding. Only explicit healthy recovery is informational."""


def decode_can_error(can_id, data):
    payload = bytes(data)
    mask = int(can_id) & 0x1FFFFFFF
    labels = []
    for bit, label in [(0x1, '发送超时'), (0x2, '仲裁丢失'), (0x4, '控制器状态'),
                       (0x8, '协议错误'), (0x10, '收发器错误'), (0x20, '发送无应答 ACK'),
                       (0x40, 'BUS-OFF'), (0x80, '总线错误'), (0x100, '接口重启'),
                       (0x200, '错误计数')]:
        if mask & bit:
            labels.append(label)
    if mask & 0x4 and len(payload) >= 2:
        for bit, label in [(1, '接收溢出'), (2, '发送溢出'), (4, '接收告警'),
                           (8, '发送告警'), (16, '接收被动错误'), (32, '发送被动错误'),
                           (64, '恢复 ERROR-ACTIVE')]:
            if payload[1] & bit:
                labels.append(label)
    # CAN_ERR_CRTL_ACTIVE explicitly means recovered to the healthy state.
    # Any co-occurring fault class/bit, restart, unknown bit or malformed frame
    # remains fatal. Healthy recovery does not clear an existing fault latch.
    recovery_only = (len(payload) == 8 and mask in (0x4, 0x204)
                     and payload[:6] == b'\x00\x40'+bytes(4)
                     and payload[6] < 96 and payload[7] < 96)
    return {'mask': mask, 'mask_hex': hex(mask), 'data': payload.hex(),
            'labels': labels or ['未知 CAN 错误'], 'fatal': not recovery_only,
            'tx_error_count': payload[6] if len(payload) == 8 else None,
            'rx_error_count': payload[7] if len(payload) == 8 else None}


def describe_can_error(channel, event):
    return '%s CAN 错误帧 [%s; mask=%s; data=%s]' % (
        channel, ' / '.join(event['labels']), event['mask_hex'], event['data'])
