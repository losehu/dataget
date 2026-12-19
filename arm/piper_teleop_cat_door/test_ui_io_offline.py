"""No Tk display or external programs. Simulate a blocked local filesystem."""
from pathlib import Path
import threading
from types import SimpleNamespace as NS
import unittest
from unittest.mock import Mock, patch

import collector_support as support
import live_archive_ui
import teleop


class UiIo(unittest.TestCase):
    def test_archive_status_cannot_wait_for_disk(self):
        reading, release = threading.Event(), threading.Event()
        def block():
            reading.set()
            release.wait(2)
            return '{}'
        with patch.object(Path, 'read_text', side_effect=block) as read:
            cache = support.StatusCache('unused')
            try:
                self.assertTrue(reading.wait(1))
                app = NS(live_archive=dict(cache=cache, note=None, shown=None, bar=Mock()))
                for _ in range(10):
                    live_archive_ui._tick(app)
                self.assertEqual(read.call_count, 1)
            finally:
                release.set()
                cache.close()
                cache.worker.join(1)

    def test_ordered_log_and_config_disk_io_off_tk(self):
        app = object.__new__(teleop.App)
        app.jobs = support.SerialJobs(Mock())
        self.addCleanup(app.jobs.close)
        writes = []
        def save(*args):
            writes.append(threading.get_ident())
        app.config_path = Path('unused')
        with patch.object(teleop, 'write_config', side_effect=save), patch.object(app, '_append_log', side_effect=save):
            app.log('follow_stopped', reason='test')
            app._save_settings({}, 'failed')
            app.jobs.pool.submit(lambda: None).result(2)
        self.assertEqual(len(writes), 2)
        self.assertNotIn(threading.get_ident(), writes)
        self.assertTrue(app.config_pending)
        app.jobs.window.after.call_args.args[1]()
        self.assertFalse(app.config_pending)
