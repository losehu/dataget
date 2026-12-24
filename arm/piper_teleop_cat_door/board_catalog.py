"""Small UI cache. All file and index operations belong to the paired Cat."""
from datetime import datetime
from pathlib import Path
import threading

class BoardCatalog:
    def __init__(self, root, cameras, trial=None):
        self.trial = trial
        self.root = Path(root)
        self.cameras = cameras
        self.lock = threading.Lock()
        self.stop = threading.Event()
        self.snapshot = None
        self.pending_rows = []
        self.error = None
        self.thread = threading.Thread(target=self.refresh, daemon=True)
        self.thread.start()

    def catalog_camera(self, getter):
        self.cameras = getter

    @property
    def data(self):
        return self.snapshot

    def rpc(self, op, **fields):
        with self.lock:
            cam = self.cameras()
            if cam is None or not cam.split_preview:
                raise RuntimeError('板端目录连接未就绪')
            if self.trial:
                fields["trial"] = self.trial
            reply = cam.catalog_rpc(op, **fields)
            if 'pending' in reply:
                self.pending_rows = reply['pending']
            self.snapshot = dict(counts=reply['counts'], next_id=reply['next_id'])
            self.error = None
            return reply['result']

    def refresh(self):
        previous = None
        while not self.stop.is_set():
            cam = self.cameras()
            if cam is None or not cam.split_preview:
                self.stop.wait(.2)
                continue
            try:
                self.rpc('summary', pending=previous is not cam or self.error is not None)
                previous = cam
            except Exception as exc:
                self.error = str(exc)
            self.stop.wait(3)

    def counts(self):
        if not self.snapshot or self.error:
            raise OSError(self.error or '等待板端目录')
        return self.snapshot['counts'].copy()

    def pending_entries(self):
        return self.pending_rows.copy()

    def reserve(self):
        return self.rpc('reserve', created=datetime.now().astimezone().isoformat())

    def cancel(self, idx, reason):
        return self.rpc('cancel', id=idx, reason=str(reason))

    def pending(self, episode):
        if episode.start_rejected:
            return self.cancel(episode.episode_id, episode.error)
        extra = {key: episode.quality[key] for key in ('bag_sway',) if key in episode.quality}
        return self.rpc('pending', id=episode.episode_id, request=episode.request,
                        issues=episode.quality.get('issues', []), **extra)

    def decide(self, entry, keep):
        return self.rpc('decide', id=entry['id'], file=entry['file'],
                        created=entry.get('created'), keep=keep)

    def close(self):
        self.stop.set()
        if self.trial:
            with self.lock:
                self.cameras().catalog_rpc('close_trial',trial=self.trial)
