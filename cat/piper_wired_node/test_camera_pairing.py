"""Three free-running cameras: grouping limit and recovery after a lost frame. No device required."""
import json
from pathlib import Path
import unittest

from recorder import CameraPairer

PERIOD = 1/30
NAMES = ['cam0', 'cam1', 'cam2']
LIMIT = json.loads(Path(__file__).with_name('config.json').read_text(encoding='utf-8'))['max_camera_skew_ms']


def stream(offset_ms, count=90, late=None, lost=()):
    """Frames of one camera. `late` moves single stamps, as the USB driver does in 4 ms steps."""
    return [dict(t=100+offset_ms/1000+i*PERIOD+(late or {}).get(i, 0)/1000, number=i, clock_valid=True)
            for i in range(count) if i not in lost]


def record(streams, limit=LIMIT):
    """Deliver frames in time order, as the capture threads do."""
    pairer = CameraPairer(NAMES, 100.05, 30, limit/1000)
    buffers, groups = {name: [] for name in NAMES}, []
    for name, frame in sorted(((n, f) for n, s in zip(NAMES, streams) for f in s), key=lambda x: x[1]['t']):
        buffers[name].append(frame)
        del buffers[name][:-30]
        while (group := pairer.take(buffers)) is not None:
            groups.append(group)
    return pairer, groups


def offsets(group):
    return tuple(frame['number']-group[0]['number'] for frame in group)


class ThreeCameraPairing(unittest.TestCase):
    def assertContinuous(self, groups):
        for index in range(3):
            numbers = [group[index]['number'] for group in groups]
            self.assertEqual(numbers, list(range(numbers[0], numbers[0]+len(numbers))))

    def test_worst_phase_with_stamp_jitter_loses_nothing(self):
        # Evenly spread cameras: no grouping is tighter than 22.2 ms.
        for late in ({40: 4}, {40: 4, 41: 4}):
            early = {i: -v for i, v in late.items()}
            streams = [stream(0, late=early), stream(11.1), stream(22.2, late=late)]
            pairer, groups = record(streams)
            self.assertFalse(any(pairer.dropped.values()))
            self.assertContinuous(groups)
            self.assertGreater(len(groups), 80)
            old, _ = record(streams, limit=25)
            self.assertTrue(any(old.dropped.values()))

    def test_first_stamps_do_not_pick_a_looser_grouping(self):
        # Seen on a real recording: 16.5 ms apart, yet grouped at 24.0 ms.
        phases = (0, 16.5, 9.3)
        for first in range(12, 18):
            streams = [stream(phases[0]-400, late={i: 4 for i in range(first, first+2)}),
                       stream(phases[1]-400, late={i: -4 for i in range(first-1, first+2)}), stream(phases[2]-400)]
            pairer, groups = record(streams)
            spreads = sorted(max(f['t'] for f in g)-min(f['t'] for f in g) for g in groups)
            self.assertAlmostEqual(spreads[len(spreads)//2]*1000, 16.5, places=3)
            self.assertFalse(any(pairer.dropped.values()))

    def test_lost_frame_does_not_leave_the_group_shifted(self):
        for phases in ((0, 3, 6), (0, -8.9, -18.6), (0, 11.1, 22.2), (0, -10.7, 10)):
            for camera in range(3):
                for lost in ((40,), (40, 41)):
                    with self.subTest(phases=phases, camera=camera, lost=lost):
                        streams = [stream(p, lost=lost if i == camera else ()) for i, p in enumerate(phases)]
                        pairer, groups = record(streams)
                        self.assertEqual({offsets(group) for group in groups}, {offsets(groups[0])})
                        expected = {name: 0 if i == camera else len(lost) for i, name in enumerate(NAMES)}
                        self.assertEqual(pairer.dropped, expected)
                        self.assertGreater(len(groups), 80)

    def test_two_cameras_losing_the_same_moment(self):
        pairer, groups = record([stream(0), stream(3, lost=(40,)), stream(6, lost=(40, 41))])
        self.assertEqual({offsets(group) for group in groups}, {(0, 0, 0)})
        self.assertEqual(pairer.dropped, dict(cam0=2, cam1=1, cam2=0))

    def test_waits_for_partners_that_have_not_arrived(self):
        pairer = CameraPairer(NAMES, 100., 30, LIMIT/1000)
        streams = [stream(0, 6), stream(3, 6), stream(6, 6, lost=(2,))]
        buffers = dict(zip(NAMES, ([f for f in s if f['number'] < 2] for s in streams)))
        self.assertEqual([[f['number'] for f in pairer.take(buffers)] for _ in range(2)], [[0]*3, [1]*3])
        buffers['cam2'].append(streams[2][2])
        self.assertIsNone(pairer.take(buffers))
        buffers['cam0'] += streams[0][2:3]
        buffers['cam1'] += streams[1][2:3]
        self.assertIsNone(pairer.take(buffers))
        buffers['cam0'] += streams[0][3:4]
        buffers['cam1'] += streams[1][3:4]
        self.assertEqual([f['number'] for f in pairer.take(buffers)], [3]*3)

    def test_slow_drift_past_the_limit_regroups_once(self):
        drift = stream(0, 400)
        for index, frame in enumerate(drift):
            frame['t'] += index*.0001              # 40 ms over the clip
        pairer, groups = record([stream(0, 400), stream(2, 400), drift])
        self.assertLessEqual(sum(pairer.dropped.values()), 2)
        self.assertGreater(len(groups), 390)
        self.assertLess(len({offsets(group) for group in groups}), 3)


if __name__ == '__main__':
    unittest.main()
