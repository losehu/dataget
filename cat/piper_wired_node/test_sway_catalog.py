"""Swing result from the host through the board's catalog, and the wrist preview's pace."""
import json
from pathlib import Path
import sys
import tempfile
import threading
from types import SimpleNamespace
import unittest
from unittest.mock import Mock, patch

try:
    import h5py
except ImportError:
    import native_hdf5 as h5py      # the board itself

import board_library
from catalog_service import Catalog, bag_sway
with patch.dict(sys.modules, {'local_recorder': Mock()}):
    import preview_service as preview

REPORT = dict(version=2, status='measured', max_deg=12.4, over_limit=True, limit_deg=10., over_s=.9,
              max_at_s=3.2, held_s=6., measured_s=5.4)


class DayAverage(unittest.TestCase):
    def test_only_kept_and_measured_recordings_count(self):
        def row(idx, created, max_deg, status='accepted', version=2):
            return dict(id=idx, status=status, created=created, file=None,
                        quality=dict(issues=[], bag_sway=dict(version=version, max_deg=max_deg)))
        day, other = '2026-12-24T12:00:00+08:00', '2026-12-22T12:00:00+08:00'
        rows = [row(1, day, 4.), row(2, day, 9.1, 'retained_issues'), row(3, day, None), row(4, day, 30., version=1),
                row(5, day, 30., 'discarded'), row(6, other, 5.), dict(id=7, status='accepted', created=day, file=None),
                dict(row(8, day, 2.), quality=dict(bag_sway='x')), row(9, None, 3.)]
        library = board_library.Library.__new__(board_library.Library)
        library.data, library.root = dict(episodes=rows), Path('/none')
        library._inventory_lock, library._inventory_generation = threading.Lock(), 0
        library._publish({})
        key = board_library._local_day(day)
        self.assertEqual(library._counts['swing_by_day'], {key: [2, 13.1], board_library._local_day(other): [1, 5.]})
        self.assertEqual(library._counts['collected_by_day'][key], 6)
        json.dumps(library._counts, allow_nan=False)


class SwayCatalog(unittest.TestCase):
    def save(self, sway, keep=True):
        with tempfile.TemporaryDirectory() as folder:
            root = Path(folder).resolve()
            recorder = SimpleNamespace(lock=threading.Lock(), report=None)
            catalog = Catalog(recorder, threading.Event(), root)
            with patch.object(board_library, 'require_nvidia_path', create=True), \
                    patch.object(board_library, '_run_review', lambda job, fd: board_library._review_hdf5(job)):
                idx = catalog.handle(dict(op='reserve', created='2026-12-24T18:00:00+08:00'))
                path = root/'raw'/('episode_%06d.pending.hdf5' % idx)
                path.parent.mkdir(exist_ok=True)
                with h5py.File(path, 'x') as f:
                    f.attrs.update(episode_id=idx, complete=True, quality_json=json.dumps({'issues': [], 'cameras': {}}))
                    f.create_dataset('action', shape=(3, 7), dtype='f4')
                recorder.report = dict(request='r', path=str(path), frames=3, quality=dict(issues=[], quality_checked=True))
                message = dict(op='pending', id=idx, request='r', issues=[])
                if sway is not None:
                    message['bag_sway'] = sway
                entry = catalog.handle(message)
                saved = catalog.handle(dict(op='decide', id=idx, file=entry['file'], created=entry['created'], keep=keep))
                catalog.library.close()
            file = root/saved['file']
            with h5py.File(file) as f:
                stored = json.loads(f.attrs['quality_json'])
            index = json.loads((root/'manifest.json').read_text())['episodes'][-1]
            return saved, stored, json.loads(file.with_suffix('.quality.json').read_text()), index['quality']

    def test_result_is_in_the_reply_file_report_and_index(self):
        saved, *places = self.save(REPORT)
        self.assertEqual(saved['status'], 'accepted')
        for place in (saved['quality'], *places):
            self.assertEqual(place['bag_sway'], REPORT)
            self.assertIs(place['bag_sway_alert'], True)
            self.assertEqual(place['issues'], [])

    def test_calm_recording_has_no_mark(self):
        for place in self.save(dict(REPORT, max_deg=4., over_limit=False))[1:]:
            self.assertEqual(place['bag_sway']['max_deg'], 4.)
            self.assertNotIn('bag_sway_alert', place)

    def test_missing_or_odd_result_never_blocks_a_save(self):
        for value in (None, 'x', dict(REPORT, status='?'), dict(REPORT, max_deg=float('nan')), dict(REPORT, held_s='1')):
            self.assertEqual(bag_sway(value), {})
        self.assertEqual(self.save(None)[0]['status'], 'accepted')
        self.assertEqual(self.save('x')[0]['status'], 'accepted')


class WristPace(unittest.TestCase):
    CONFIGURED = [dict(name='cam0', role='wrist'), dict(name='cam1', role='top_left'), dict(name='cam2', role='top_right')]

    def drive(self, seconds=4, silent=(), credit=1):
        cameras = SimpleNamespace(lock=threading.Lock(), buffers={c['name']: [] for c in self.CONFIGURED})
        state, previous, sent = dict(at=0., tick=0, credit=credit), {}, []
        number = 0
        for step in range(int(seconds*100)):
            now = step/100
            if step % 10 in (0, 3, 6):
                number += 1
                for name, frames in cameras.buffers.items():
                    if name not in silent:
                        frames.append(dict(number=number, t=now-.02, arrival_t=now, clock_valid=True))
                        del frames[:-8]
            due = preview.wrist_schedule(cameras, self.CONFIGURED, previous, state, now)
            for camera, frame in due:
                previous[camera['name']] = frame['number']
                sent.append((now, camera['name'], frame['number']))
            self.assertLessEqual(len(due), 2)
        return {c['name']: [row for row in sent if row[1] == c['name']] for c in self.CONFIGURED}

    def test_wrist_fifteen_and_others_four_a_second(self):
        sent = self.drive()
        self.assertAlmostEqual(len(sent['cam0'])/4, 15, delta=1)
        self.assertEqual({b[2]-a[2] for a, b in zip(sent['cam0'], sent['cam0'][1:])}, {2})
        for name in ('cam1', 'cam2'):
            self.assertAlmostEqual(len(sent[name])/4, 3.75, delta=.5)
        self.assertFalse({row[0] for row in sent['cam1']} & {row[0] for row in sent['cam2']})

    def test_over_budget_only_the_other_views_wait(self):
        sent = self.drive(credit=-1)
        self.assertAlmostEqual(len(sent['cam0'])/4, 15, delta=1)
        self.assertFalse(sent['cam1'] or sent['cam2'])

    def test_silent_wrist_does_not_freeze_the_other_views(self):
        sent = self.drive(silent=('cam0',))
        self.assertGreater(len(sent['cam1']), 4)
        self.assertGreater(len(sent['cam2']), 4)


if __name__ == '__main__':
    unittest.main()
