from pathlib import Path
import unittest
from unittest.mock import patch
from deploy import cat_wifi_boot, host_ap80


class SharedFiles(unittest.TestCase):
    def test_cat_sources_are_identical(self):
        root = Path(__file__).resolve().parents[2]
        arm = root / 'arm/piper_teleop_cat_door'
        cat = root / 'cat/piper_wired_node'
        copies = sorted((arm/'cat_side').glob('*.py'))
        self.assertGreaterEqual(len(copies), 7)
        for source in copies:
            with self.subTest(name=source.name):
                self.assertEqual(source.read_bytes(), (cat/source.name).read_bytes())
        self.assertEqual((arm/'link_timing.py').read_bytes(), (cat/'link_timing.py').read_bytes())
        def normalized(path):
            # The desktop reads the original installation's config and key.
            return [s for s in path.read_text().splitlines() if not s.startswith('ROOT = ')]
        self.assertEqual(normalized(arm/'wired_common.py'), normalized(cat/'wired_common.py'))

    def test_only_default_fifo_is_replaced(self):
        for module in (host_ap80, cat_wifi_boot):
            for kind in ('mq', 'fq_codel', 'noqueue', 'pfifo_fast'):
                with patch.object(module.os, 'access', return_value=True), patch.object(module.subprocess, 'run') as run:
                    run.return_value.stdout = 'qdisc %s 0: root refcnt 2' % kind
                    module.tune_queue('wlan0')
                    self.assertEqual(run.call_count, 2 if kind == 'pfifo_fast' else 1)
