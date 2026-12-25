"""MPP command, memory, mux metadata and error paths without camera access."""
import json
import os
from pathlib import Path
import sys
import tempfile
import time
import unittest
from unittest.mock import Mock, patch

import hardware_hevc as hw
from recorder import describe_repairs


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

    def test_memfd_error_is_video_only_but_hdf5_write_failure_propagates(self):
        lane = hw._Lane('cam0')
        lane.fd = 42
        ds = Mock()
        with patch.object(os, 'fstat', side_effect=OSError('memfd unreadable')):
            with self.assertRaisesRegex(hw.HardwareVideoError, 'memfd unreadable'):
                lane.drain(ds)
        with patch.object(os, 'fstat', return_value=Mock(st_size=hw.BLOCK)):
            ds.resize.side_effect = OSError('disk full')
            with self.assertRaisesRegex(OSError, 'disk full'):
                lane.drain(ds)
            ds.resize.side_effect = None
            with patch.object(os, 'pread', side_effect=OSError('read failed')):
                with self.assertRaisesRegex(hw.HardwareVideoError, 'read failed'):
                    lane.drain(ds)

    def test_cleanup_continues_after_pipe_error(self):
        lane = hw._Lane('cam0')
        lane.encoder, lane.mux = Mock(), Mock()
        lane.encoder.poll.return_value = lane.mux.poll.return_value = None
        lane.mux.stdin.close.side_effect = BrokenPipeError('lost pipe')
        lane.fd = 42
        with patch.object(os, 'close') as close:
            with self.assertRaisesRegex(hw.HardwareVideoError, 'lost pipe'):
                lane.close()
            close.assert_called_once_with(42)
        for child in (lane.encoder, lane.mux):
            child.kill.assert_called_once()
            child.wait.assert_called_once()

    def test_abort_deadline_includes_digest_and_broken_stdin_is_video_failure(self):
        video = hw.HardwareHEVC.__new__(hw.HardwareHEVC)
        lane = Mock(name='lane')
        video.lanes = {'cam0': lane}
        lane.frames = 3
        lane.end.side_effect = BrokenPipeError('lost encoder')
        with self.assertRaisesRegex(hw.HardwareVideoError, 'lost encoder'):
            video.finish({}, 3)
        lane.end.side_effect = None
        with patch.object(hw.time, 'monotonic', return_value=1.) as clock, \
                patch.object(hw, '_probe', return_value='yuv420p') as probe:
            with self.assertRaisesRegex(hw.HardwareVideoError, '超时'):
                video.finish({}, 3, deadline=1.)
            probe.assert_not_called()
            def drain(*args, **kwargs):
                clock.return_value = 5.
            lane.drain.side_effect = drain
            with self.assertRaisesRegex(hw.HardwareVideoError, '超时'):
                video.finish({hw.IMAGES+'cam0': b'abc'}, 3, deadline=4.)
            self.assertEqual(probe.call_args.args[-1], 3.)

    def test_stream_is_cut_between_pictures_at_any_chunk_size(self):
        pictures = [b'\0\0\0\1\x40\1vps\0\0\1\x42\1sps\0\0\1\x26\1\x80key', b'\0\0\0\1\2\1\x80second',
                    b'\0\0\1\2\1\x80two slices\0\0\1\2\1\x10rest', b'\0\0\0\1\x4e\1sei\0\0\1\2\1\x80last']
        for step in (1, 2, 3, 7, 1000):
            units, found, data = hw._AccessUnits(), [], b''.join(pictures)
            for i in range(0, len(data), step):
                found += units.feed(data[i:i+step])
            with self.subTest(step=step):
                self.assertEqual(found, pictures[:3])
                self.assertEqual(units.rest(), pictures[3])
        self.assertEqual(hw._AccessUnits().rest(), b'')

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


# Stands in for GStreamer: one coded picture per JPEG, whose text it repeats.
FAKE = r"""
import os, sys, time
folder, mode, at = sys.argv[1], sys.argv[2], int(sys.argv[3])
run = len(os.listdir(folder)); open(folder + '/%03d' % run, 'w').close()
def fail():
    out.write(b'\0\0\0\1\2\1\x80par'); out.flush()             # half a picture
    sys.stderr.write('Internal data stream error'); sys.exit(1)
out, data, count = sys.stdout.buffer, b'', 0
if mode == 'start' and run < at: fail()
while True:
    chunk = os.read(0, 65536)
    data += chunk
    while b'\xff\xd9' in data:
        jpeg, data = data.split(b'\xff\xd9', 1)
        text = jpeg[2:].rstrip(b'.')
        if text.startswith(b'BAD') or mode == 'always': fail()
        if mode == 'middle' and run < 1 and count == at: fail()
        if mode == 'hang' and run < 1 and count == at: time.sleep(60)
        out.write((b'\0\0\0\1\x26\1\x80' if count % 15 == 0 else b'\0\0\0\1\2\1\x80') + text); out.flush()
        count += 1
    if not chunk: break
"""
MUX = "import os,sys\nwhile True:\n d=os.read(0,65536)\n if not d: break\n os.write(int(sys.argv[1]),d)"


class RecoveryTest(unittest.TestCase):
    def record(self, mode='none', at=0, bad=(), frames=40, pause=.001, sound=None):
        with tempfile.TemporaryDirectory() as runs, tempfile.TemporaryFile() as store:
            script = Path(runs + '.py')
            self.addCleanup(script.unlink)
            script.write_text(FAKE)
            with patch.object(hw, '_encoder', lambda: [sys.executable, '-S', str(script), runs, mode, str(at)]), \
                    patch.object(hw, '_muxer', lambda fd: [sys.executable, '-S', '-c', MUX, str(fd)]), \
                    patch.object(hw, '_pinned', lambda args: args), patch.object(hw, 'STALL', .6), \
                    patch.object(os, 'memfd_create', lambda name: os.dup(store.fileno()), create=True), \
                    patch('builtins.print'):
                lane = hw._Lane('cam2', sound)
                try:
                    lane.start()
                    for i in range(frames):
                        text = b'%s%03d' % (b'BAD' if i in bad else b'pic', i)
                        lane.append(b'\xff\xd8' + text + b'.' * 150000 + b'\xff\xd9')
                        time.sleep(pause)
                    lane.end()
                    lane.join(20)
                    lane.mux.wait(5)
                finally:
                    lane.close()
            self.assertFalse(lane.thread.is_alive())
            store.seek(0)
            units = hw._AccessUnits()
            stored = units.feed(store.read()) + [units.rest()]
            return lane, [unit[7:].decode() for unit in stored]

    def pictures(self, frames=40, **changed):
        return [changed.get('p%d' % i, 'pic%03d' % i) for i in range(frames)]

    def test_undisturbed_recording(self):
        lane, stored = self.record()
        self.assertEqual(stored, self.pictures())
        self.assertEqual((lane.restarts, lane.replaced), ([], []))

    def test_encoder_that_fails_at_the_start_or_midway_loses_nothing(self):
        for mode, at in (('start', 1), ('middle', 0), ('middle', 21), ('middle', 39)):
            with self.subTest(mode=mode, at=at):
                lane, stored = self.record(mode, at)
                self.assertEqual(stored, self.pictures())
                self.assertEqual((len(lane.restarts), lane.replaced), (1, []))
                self.assertLessEqual(lane.restarts[0], at)

    def test_silent_encoder_is_replaced(self):
        lane, stored = self.record('hang', 5)
        self.assertEqual(stored, self.pictures())
        self.assertEqual(len(lane.restarts), 1)

    def test_damaged_picture_is_replaced_by_its_neighbour(self):
        for bad, changed in (((17,), dict(p17='pic016')), ((0,), dict(p0='pic001')), ((39,), dict(p39='pic038')),
                             ((8, 9, 30), dict(p8='pic007', p9='pic007', p30='pic029'))):
            with self.subTest(bad=bad):
                lane, stored = self.record(bad=bad, pause=.004)
                self.assertEqual(stored, self.pictures(**changed))
                self.assertEqual(tuple(lane.replaced), bad)

    def test_checked_damage_never_reaches_the_encoder(self):
        def sound(jpeg):
            return not jpeg.startswith(b'\xff\xd8BAD')
        for bad, changed in (((17,), dict(p17='pic016')), ((0, 1), dict(p0='pic002', p1='pic002')),
                             ((39,), dict(p39='pic038')), ((8, 9), dict(p8='pic007', p9='pic007'))):
            for mode, restarts in (('none', 0), ('middle', 1)):
                with self.subTest(bad=bad, mode=mode):
                    lane, stored = self.record(mode, 8, bad=bad, sound=sound)
                    self.assertEqual(stored, self.pictures(**changed))
                    self.assertEqual((tuple(lane.replaced), len(lane.restarts)), (bad, restarts))
        for bad in (range(40), range(10, 16)):
            with self.assertRaisesRegex(hw.HardwareVideoError, '损坏'):
                self.record(bad=bad, sound=sound)

    def test_persistent_failure_still_ends_the_recording(self):
        with self.assertRaisesRegex(hw.HardwareVideoError, 'cam2'):
            self.record('always')
        with self.assertRaisesRegex(hw.HardwareVideoError, '损坏'):
            self.record(bad=range(10, 40), pause=.01)

    def test_operator_text(self):
        self.assertEqual(describe_repairs(dict(cam1=dict(restarts=[0], replaced=[]),
                                                  cam2=dict(restarts=[366, 368], replaced=[369]))),
                         ['cam1 视频编码在第 1 帧中断，已自动恢复，画面没有缺失',
                          'cam2 第 370 帧图像损坏，已用相邻的一帧代替，共 1 帧'])


if __name__ == '__main__':
    unittest.main()
