"""Reconnect passive listeners only. The operator owns every motion start."""
import time

from collector_support import describe
from operator_messages import explain


LABELS = dict(cameras='相机', leader='主臂', follower='从臂', link='采集板', feedback='从臂反馈')
REGISTER_TRIES = 3


def unregistered(app):
    """The last recording is sealed on the board, but its registration failed."""
    episode = app.episode
    return bool(episode and episode.done.is_set() and getattr(app, 'pending_error', None) is episode)


def idle(app):
    control = app.control
    guard = getattr(control, 'guard', None)
    episode = app.episode
    return not (app.closing or app.diagnostic_seconds or app.busy or app.config_pending
                or app.switching_transport or app.switching_views or app.transport_failed
                or app.io_action or (control and control.thread.is_alive())
                or (guard and guard.is_alive())
                # A failed registration needs the connection back. Waiting for it here
                # would block the reconnect, and homing, until the window is reopened.
                or (episode and (not episode.done.is_set()
                                 or (app.last_ep is not episode and not unregistered(app)))))


class DeviceRecovery:
    """Tk owns swaps and deadlines. SerialJobs performs blocking close/open calls."""
    def __init__(self):
        self.running = False
        self.close_requested = False
        self.retry_at = {}
        self.failures = {}
        self.stream = None
        self.preview_generation = 0
        self.last_frame_set = None
        self.first_numbers = None
        self.confirmed = False
        self.waiting = set()
        self.camera_reason = ''
        self.restored = False       # everything lost since the last stop is back
        self.register_tries = 0

    def observe(self, stream, frames, now):
        # Require fresh frames from the replacement socket itself. A prior
        # session's UDP acquisition status alone cannot confirm recovery.
        generation = getattr(stream, 'preview_generation', 0)
        if self.stream is not stream or self.preview_generation != generation:
            self.stream = stream
            self.preview_generation = generation
            self.last_frame_set = now
            self.confirmed = False
            self.first_numbers = None
        if not frames:
            if stream is not None and stream.errors:
                error = stream.errors.get('wired') or stream.errors.get('recording_connection')
                if error:
                    self.camera_reason = str(error)
            return False
        self.last_frame_set = now
        if self.confirmed:
            return True
        numbers = {name: f['number'] for name, f in frames.items()}
        if self.first_numbers is None:
            self.first_numbers = numbers
            return False
        if not all(n > self.first_numbers.get(name, n) for name, n in numbers.items()):
            return False
        stream.require_capture_ready()
        self.camera_reason = ''
        self.confirmed = True
        self.retry_at.pop('cameras', None)
        self.failures.pop('cameras', None)
        return True

    def _schedule_retry(self, part, now):
        count = min(4, self.failures.get(part, 0) + 1)
        self.failures[part] = count
        self.retry_at[part] = now + min(5, 2 ** (count - 1))

    def retry_registration(self, app, now):
        """Repeat the exact registration once the devices are back; tick submits it."""
        if not unregistered(app):
            self.register_tries = 0
            self.retry_at.pop('register', None)
            return
        due = self.retry_at.setdefault('register', now + 1)
        if not app.cameras_ready or now < due or self.register_tries >= REGISTER_TRIES:
            return
        self.register_tries += 1
        self.retry_at['register'] = now + 5
        app.pending_error = None
        app.log('registration_retried', attempt=self.register_tries)

    def poll(self, app, link, now):
        if self.running or not idle(app):
            return
        from hardware import FramesUnavailable, reader_needs_reopen
        stream = app.cameras
        stale = (stream is self.stream and self.last_frame_set is not None
                 and now - self.last_frame_set > (3 if self.confirmed else 9))
        lost = {name for name in ('leader', 'follower')
                if reader_needs_reopen(getattr(app, name))}
        # The split preview worker has a bounded receive deadline and retries
        # on its own. Missing thumbnails must not tear down the recorder.
        separate = getattr(stream, 'split_preview', False) is True
        if stream.errors or stream.closed.is_set() or not stream.thread.is_alive() or (stale and not separate):
            lost.add('cameras')
        online = link is not None and link.healthy()
        if not online:
            lost.add('link')  # Link already retries HELLO and clock sync.
        elif 'follower' not in lost and not app.follower.error:
            # Unplugging only the arm-side cable leaves the USB adapter
            # registered. Keep listening, but wait for live feedback again.
            try:
                app.follower.status_frames()
            except FramesUnavailable:
                lost.add('feedback')
            except RuntimeError:
                # A latched bus fault still requires the manual probe.
                pass
        for name in sorted(lost - self.waiting):
            self.waiting.add(name)
            app._clear_next_recording()
            detail = ''
            if name == 'cameras':
                detail = (str(stream.errors)[:300] if stream.errors else
                          '视频连接已关闭' if stream.closed.is_set() else
                          '视频接收线程已退出' if not stream.thread.is_alive() else
                          '完整预览未刷新 %.1f 秒' % (now - self.last_frame_set))
            app.log('device_disconnected', device=name, profile=app.transport_name, detail=detail)
        for name in sorted(self.waiting - lost):
            if name == 'cameras' and not app.cameras_ready:
                continue
            self.waiting.remove(name)
            self.failures.pop(name, None)
            self.retry_at.pop(name, None)
            app.log('device_reconnected', device=name, motion_started=False)
            if not self.waiting:
                self.restored, self.register_tries = True, 0
                self.retry_at.pop('register', None)
                app.status.set('通信已重连，未启动跟随。请检查画面和机械臂状态。')
        if not self.waiting:
            self.retry_registration(app, now)
            return
        self.restored = False
        message = '、'.join(LABELS[n] for n in sorted(self.waiting))
        if self.waiting == {'cameras'} and self.camera_reason:
            message = explain(self.camera_reason, app.cfg)
        elif self.waiting == {'feedback'}:
            message = '从臂反馈未到齐，请检查从臂供电和通信线。'
        else:
            message += '连接中断，请检查连接线。'
        app.status.set(message + ' 正在自动重连，恢复后需手动启动跟随。')
        # A stream already opening is not a second failure. Permit the local
        # adapter to return even while the Cat is still booting.
        due = [n for n in ('leader','follower','cameras') if n in lost
               and (online or n == 'leader') and now >= self.retry_at.get(n, 0)]
        if not due:
            return
        part = due[0]
        old = getattr(app, part)
        self.running = app.busy = True
        app.start_button.configure(state='disabled')
        if part == 'cameras':
            app.cameras_ready = False
            for pane in app.camera_panes.values():
                pane.update_preview(None)

        def reconnect():
            from hardware import Cameras, reopen_reader
            if part == 'cameras':
                old.close()
                return Cameras(app.cfg)
            replacement = reopen_reader(app.cfg, old)
            try:
                old.close()
            except Exception:
                replacement.close()
                raise
            return replacement

        def complete(replacement, error):
            self.running = app.busy = False
            self._schedule_retry(part, time.monotonic())
            if error is None:
                setattr(app, part, replacement)
            elif self.failures[part] == 1:
                app.log('device_retry_failed', device=part, reason=describe(error))
            if self.close_requested:
                app.close()

        app.jobs.submit(reconnect, complete)
