#!/usr/bin/env python3
"""Read-only network/camera check and clearly marked diagnostic recording; no CAN TX."""
import json
import argparse
from pathlib import Path
import time

import numpy as np
from PIL import Image

from wired_client import get_link
from wired_cameras import Cameras
from recorder import Episode
from hardware import CanReader
from camera_modes import MODES


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--seconds', type=float, default=5)
    parser.add_argument('--mode',choices=list(MODES))
    args=parser.parse_args()
    seconds = args.seconds
    if not 2 <= seconds <= 60:
        raise ValueError('Diagnostic duration must be 2–60 seconds')
    root = Path(__file__).resolve().parent
    cfg = json.loads((root/'config.json').read_text())
    if args.mode:
        cfg.update({k:v for k,v in MODES[args.mode].items() if k!='label'})
    output = Path(cfg['data_root'])/'validation'
    output.mkdir(parents=True,exist_ok=True)
    cfg['data_root'] = str(output/'read_only_validation')
    link = get_link()
    link.require_ready()
    cameras = Cameras(cfg)
    readers = [CanReader(cfg[name]) for name in ['leader', 'follower']]
    try:
        deadline = time.monotonic()+8
        while True:
            try:
                cameras.latest()
                cameras.require_capture_ready()
                break
            except RuntimeError:
                if time.monotonic() >= deadline:
                    raise
                time.sleep(.05)
        start = cameras.counter_snapshot()
        started = time.monotonic()
        episode = Episode(cfg, 'WIRED_READ_ONLY_DIAGNOSTIC_NOT_TRAINING', cameras,
                          diagnostic=True, duration=seconds)
        while not episode.done.wait(1/120):
            link.send('PING')
            if time.monotonic()-started > seconds+8:
                episode.finish('diagnostic timeout')
                raise RuntimeError('Diagnostic recording did not finish')
        elapsed = time.monotonic()-started
        end = cameras.counter_snapshot()
        frames = cameras.latest()
        sampled_at = time.monotonic()
        frame_ages = {name: (sampled_at-frame['t'])*1000 for name,frame in frames.items()}
        previews = []
        for name, frame in frames.items():
            path = output/('wired-'+name+'.png')
            Image.fromarray(frame['rgb']).save(path)
            previews.append(str(path))
        can_status = {}
        for reader in readers:
            with reader.lock:
                can_status[reader.channel] = {'error': reader.error,
                    'received_ids': [hex(cid) for cid in sorted(reader.frames)]}
        report = {'ethernet': link.cfg['interface'], 'peer': link.cfg['peer_ip'],
                  'capture_mode':{k:cfg[k] for k in ('width','height','fps')},
                  'camera_usb':{name:{k:frame.get(k) for k in ('usb_speed_mbps','usb_path','factory_serial','usb_serial')}
                                for name,frame in frames.items()},
                  'clock_uncertainty_ms': link.clock.uncertainty*1000,
                  'udp_round_trip_ms': {label:float(np.percentile(link.rtts, value))
                                        for label,value in [('p50',50),('p95',95),('p99',99),('max',100)]},
                  'camera_start': start, 'camera_end': end, 'elapsed_seconds': elapsed,
                  'camera_frame_age_ms': frame_ages,
                  'can': can_status, 'diagnostic_path': episode.path,
                  'diagnostic_error': episode.error, 'diagnostic_frames': episode.frames,
                  'quality': episode.quality, 'previews': previews,
                  'motion_commands_sent': 0}
        (output/'read_only_validation.json').write_text(json.dumps(report,ensure_ascii=False,indent=2)+'\n')
        print(json.dumps(report,ensure_ascii=False,indent=2),flush=True)
        if episode.error or episode.frames < 100:
            raise RuntimeError('Diagnostic recording failed')
    finally:
        cameras.close()
        for reader in readers:
            reader.close()


if __name__ == '__main__':
    main()
