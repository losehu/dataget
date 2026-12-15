"""Exercise three Cat MPP lanes with synthetic JPEGs, without opening cameras or CAN."""
import argparse
from contextlib import closing
import hashlib
import io
import json
from pathlib import Path
import subprocess
import sys
import tempfile

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))


def check(profile='usb_rndis'):
    from PIL import Image
    import hardware_hevc as hw
    import native_hdf5

    # Run past the second keyframe to exercise both I- and P-frame handling.
    count = hw.GOP + 3
    cameras = [dict(name='cam%d' % i, pixel_format='MJPG', identity_method='uvc_port')
               for i in range(3)]
    cfg = dict(cameras=cameras, width=1280, height=720, fps=hw.FPS, recording_host='cat',
               recording_codec='rk3588_mpp', connection_profile=profile)
    result = {}
    with tempfile.TemporaryDirectory(prefix='piper-hevc-') as tmp:
        path = Path(tmp)/'test.hdf5'
        with native_hdf5.File(str(path), 'x') as f, closing(hw.HardwareHEVC(cfg)) as writer:
            writer.start(f)
            for index in range(count):
                for i, camera in enumerate(cameras):
                    frame = Image.new('RGB', (1280, 720), (48 + i*64, 64, 96))
                    x = index * 32
                    frame.paste((245, 205, 75), (x, 175, x + 220, 525))
                    buf = io.BytesIO()
                    frame.save(buf, format='JPEG', quality=90)
                    writer.append(camera['name'], buf.getvalue())
                writer.drain(f)
            writer.finish(f, count)

        with native_hdf5.File(str(path), 'r') as f:
            for camera in cameras:
                name = camera['name']
                ds = f[hw.IMAGES + name]
                data = ds[:].tobytes()
                if (ds.attrs['video_sha256'] != hashlib.sha256(data).hexdigest()
                        or ds.attrs['video_frames'] != count):
                    raise RuntimeError(name + ' HDF5 video metadata mismatch')
                video = Path(tmp)/(name + '.mp4')
                video.write_bytes(data)
                decoded = subprocess.run(
                    ['/usr/bin/ffmpeg', '-nostdin', '-v', 'error', '-xerror', '-i', str(video),
                     '-map', '0:v:0', '-vsync', '0', '-f', 'framemd5', '-'],
                    check=True, timeout=20, stdout=subprocess.PIPE)
                frames = [line for line in decoded.stdout.splitlines() if line.startswith(b'0,')]
                if len(frames) != count:
                    raise RuntimeError('%s decoded %d/%d frames' % (name, len(frames), count))
                result[name] = dict(frames=count, bytes=len(data), encoder=ds.attrs['video_encoder'])
    return result


if __name__ == '__main__':
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--profile', choices=('usb_rndis', 'ethernet'), default='usb_rndis')
    print(json.dumps(check(parser.parse_args().profile)))
