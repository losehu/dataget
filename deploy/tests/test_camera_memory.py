"""Synthetic DMC sysfs tree, never open a host's frequency controls."""
from pathlib import Path
from tempfile import TemporaryDirectory
import unittest
from unittest.mock import patch

from deploy import camera_memory as memory


class CameraMemory(unittest.TestCase):
    def setUp(self):
        temp=TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.root=Path(temp.name)
        self.floor=self.root/'min_freq'
        for name,text in [('model','Embedfire LubanCat-5 V2\0'),('governor','dmc_ondemand'),
                          ('available_frequencies','528000000 1068000000 1560000000 1848000000'),
                          ('min_freq','528000000'),('max_freq','1848000000')]:
            (self.root/name).write_text(text)
        for field,value in [('MODEL',self.root/'model'),('DMC',self.root)]:
            m=patch.object(memory,field,value)
            m.start()
            self.addCleanup(m.stop)

    def test_reservation_ends_on_exception(self):
        with self.assertRaises(EOFError):
            with memory.reserve():
                self.assertEqual(int(self.floor.read_text()),1848000000)
                raise EOFError()
        self.assertEqual(int(self.floor.read_text()),528000000)

    def test_does_not_override_operator_or_other_board(self):
        with memory.reserve():
            self.floor.write_text('1068000000')
        self.assertEqual(int(self.floor.read_text()),1068000000)
        memory.MODEL.write_text('other')
        with memory.reserve():
            self.assertEqual(int(self.floor.read_text()),1068000000)

    def test_lowered_ceiling_never_overridden(self):
        (self.root/'max_freq').write_text('1068000000')
        with memory.reserve():
            self.assertEqual(int(self.floor.read_text()),528000000)

    def test_helper_only_accepts_local_account(self):
        with self.assertRaises(ValueError):
            list(memory.files('user\nExecStart=anything'))
        entries=list(memory.files('cat'))
        self.assertTrue(any('SocketUser=cat\nSocketMode=0600' in data for _,data,_ in entries))
        compile(entries[0][1],memory.PROGRAM,'exec')
