"""NVIDIA ARM64 / Python 3.10 only. Extract the verified official wheel locally."""
import hashlib,json,zipfile
from pathlib import Path
root=Path(__file__).resolve().parent
metadata=json.loads((root/'realsense_sdk_wheel.json').read_text())
wheel=root/metadata['filename']
assert hashlib.sha256(wheel.read_bytes()).hexdigest()==metadata['sha256'],'SDK wheel checksum mismatch'
with zipfile.ZipFile(wheel) as z:z.extractall(root/'realsense_sdk')
print(root/'realsense_sdk')
