"""Keep recorder buffers encoded; decode only frames actually used by the UI."""
import cv2
import numpy as np


def jpeg_dimensions(data):
    if data[:2] != b'\xff\xd8' or data[-2:] != b'\xff\xd9':
        raise ValueError('JPEG 起止标记错误')
    offset = 2
    while offset+4 <= len(data):
        if data[offset] != 255:
            raise ValueError('JPEG 标记错误')
        while offset < len(data) and data[offset] == 255:
            offset += 1
        if offset >= len(data):
            break
        marker = data[offset]
        offset += 1
        if marker in (1, 0xd8) or 0xd0 <= marker <= 0xd7:
            continue
        if marker in (0xd9, 0xda):
            break
        length = int.from_bytes(data[offset:offset+2], 'big')
        if length < 2 or offset+length > len(data):
            raise ValueError('JPEG 片段长度错误')
        if 0xc0 <= marker <= 0xcf and marker not in (0xc4, 0xc8, 0xcc):
            if length < 8 or data[offset+2] != 8 or data[offset+7] != 3:
                raise ValueError('JPEG 必须是 8 位三通道图像')
            height = int.from_bytes(data[offset+3:offset+5], 'big')
            width = int.from_bytes(data[offset+5:offset+7], 'big')
            return width, height
        offset += length
    raise ValueError('JPEG 缺少图像尺寸')


class EncodedFrame(dict):
    def __getitem__(self, key):
        if key == 'rgb':
            bgr = cv2.imdecode(np.frombuffer(super().__getitem__('jpeg'), dtype=np.uint8), cv2.IMREAD_COLOR)
            if bgr is None or bgr.shape != (super().__getitem__('height'), super().__getitem__('width'), 3):
                raise ValueError('JPEG 解码尺寸不符')
            return cv2.cvtColor(bgr, cv2.COLOR_BGR2RGB)
        return super().__getitem__(key)

    def get(self, key, default=None):
        return self[key] if key == 'rgb' else super().get(key, default)
