from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch

from deploy import gsusb


class GsUsbTests(unittest.TestCase):
    def test_only_affected_bsp(self):
        with patch.object(Path,'is_file',return_value=True), patch.object(
                Path,'read_text',return_value='# CONFIG_CAN_GS_USB is not set\n'):
            self.assertTrue(gsusb.required('5.10.160'))
            self.assertFalse(gsusb.required('6.1.84'))
        with patch.object(Path,'is_file',return_value=True), patch.object(
                Path,'read_text',return_value='CONFIG_CAN_GS_USB=m\n'):
            self.assertFalse(gsusb.required('5.10.160'))

    def test_reject_modified_source_before_build(self):
        with tempfile.TemporaryDirectory() as td, patch.object(gsusb,'required',return_value=True):
            folder=Path(td)
            (folder/'gs_usb.c').write_bytes(b'wrong')
            with self.assertRaisesRegex(RuntimeError,'SHA256'):
                gsusb.build(folder,folder,gsusb.KERNEL)
            self.assertFalse((folder/'.piper-build').exists())
