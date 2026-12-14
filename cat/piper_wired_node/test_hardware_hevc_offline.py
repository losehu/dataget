"""MPP command, memory, mux metadata and error paths without camera access."""
import json
import os
import tempfile
import unittest
from unittest.mock import Mock, patch

import hardware_hevc as hw


class HardwareTest(unittest.TestCase):
    def test_encodes_once_and_preserves_range(self):
        pipe = hw._encoder()
        self.assertLess(pipe.index('mppjpegdec'), pipe.index('mpph265enc'))
        self.assertIn('qp-init=26', pipe)
        self.assertIn('gop=15', pipe)
        mux = hw._muxer(42)
        self.assertEqual(mux[mux.index('-c:v')+1], 'copy')
        self.assertIn('video_full_range_flag=1', mux[mux.index('-bsf:v')+1])
        self.assertEqual(mux[-1], '/proc/self/fd/42')

    def test_requires_correct_frame_count_range_duration_and_pts(self):
        stream = dict(codec_name='hevc', width=1280, height=720, nb_frames='3',
                      avg_frame_rate='30/1', start_pts=0, time_base='1/30000',
                      duration_ts=3000, color_range='pc', pix_fmt='yuvj420p')
        with patch.object(hw.subprocess, 'run') as run:
            run.return_value.stdout = json.dumps(dict(streams=[stream]))
            self.assertEqual(hw._probe(42, 3, 1), 'yuvj420p')
            for k,v in dict(codec_name='h264', width=640, nb_frames=2, avg_frame_rate='25/1',
                            start_pts=1, duration_ts=3001, color_range='tv').items():
                run.return_value.stdout = json.dumps(dict(streams=[{**stream, k:v}]))
                with self.subTest(k=k), self.assertRaises(hw.HardwareVideoError):
                    hw._probe(42, 3, 1)

    def test_partial_jpeg_refused_and_child_closed(self):
        lane = hw._Lane('cam0')
        with self.assertRaises(hw.HardwareVideoError):
            lane.append(b'\xff\xd8bad')
        lane.encoder = Mock()
        lane.encoder.poll.return_value = None
        lane.close()
        lane.encoder.kill.assert_called_once()
        lane.encoder.wait.assert_called_once()

    @unittest.skipUnless(hasattr(os, 'memfd_create'), 'Linux memfd')
    def test_mux_patches_header_but_never_overwrites_published_data(self):
        import recorder
        lane = hw._Lane('cam0')
        lane.fd = os.memfd_create('hevc-test')
        self.addCleanup(lane.close)
        data = bytearray(b'\x00\x00\x00\x1cftyp' + bytes(32) + b'mdat' +
                         b'x'*(hw.PREFIX + hw.BLOCK + 201))
        os.write(lane.fd, data)
        with tempfile.TemporaryDirectory() as d, recorder.h5py.File(d+'/tmp.hdf5', 'x') as f:
            ds = f.create_dataset('video',(0,),maxshape=(None,),chunks=(hw.BLOCK,),dtype='uint8')
            lane.drain(ds)
            self.assertEqual(os.fstat(lane.fd).st_size, len(data))
            self.assertEqual(os.pread(lane.fd, 8, hw.PREFIX), bytes(8))
            self.assertEqual(os.pread(lane.fd, 8, 0), data[:8])
            data[36:40] = b'abcd'
            os.pwrite(lane.fd, b'abcd', 36)
            os.write(lane.fd, b'moov')
            lane.drain(ds, final=True)
            self.assertEqual(ds[:].tobytes(), bytes(data) + b'moov')


if __name__ == '__main__':
    unittest.main()
