"""Marker check on synthetic pictures. No camera, MPP or image library."""
import struct
import unittest

from jpeg_check import sound


def picture(rows=90, interval=80, size=(1280, 720), row=b'\x12\xff\x00\x34' * 500):
    def segment(kind, body):
        return struct.pack('>BBH', 0xff, kind, len(body) + 2) + body
    head = b'\xff\xd8' + segment(0xdb, bytes(65)) + segment(
        0xc0, struct.pack('>BHHB', 8, size[1], size[0], 3) + b'\1\x21\0\2\x11\1\3\x11\1')
    if interval:
        head += segment(0xdd, struct.pack('>H', interval))
    head += segment(0xda, b'\3\1\0\2\x11\3\x11\0\x3f\0')
    data = b''.join(row + (bytes((0xff, 0xd0 + (i & 7))) if interval and i < rows - 1 else b'') for i in range(rows))
    return head + data + b'\xff\xd9'


class MarkerTest(unittest.TestCase):
    def test_sound_pictures(self):
        self.assertTrue(sound(picture()))
        self.assertTrue(sound(picture(interval=0)))
        self.assertTrue(sound(picture().replace(b'\xff\xd3', b'\xff\xff\xd3')))    # legal fill byte

    def test_damage(self):
        good = picture()
        middle = len(good) // 2
        for name, bad in dict(missing=good[:middle] + good[middle+3000:], zeros=good[:middle] + bytes(3000) + good[middle+3000:],
                              half=good[:middle] + b'\xff\xd9', twice=good[:middle] + good[middle-4100:],
                              stray=good[:middle] + b'\xff\xc4\0\x10' + good[middle+4:],
                              header=good[:30], broken=good[:4] + b'\0\1' + good[6:]).items():
            with self.subTest(name=name):
                self.assertFalse(sound(bad))
        self.assertFalse(sound(picture(size=(640, 480))))
        self.assertFalse(sound(picture(rows=89)))


if __name__ == '__main__':
    unittest.main()
