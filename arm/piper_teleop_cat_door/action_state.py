"""Which collector actions make sense right now. One table for every button.

The conditions mirror the handlers in teleop.App, so an enabled button does what it says
and a disabled one would have been refused. Stop is not listed: Esc must always work.
"""
from device_recovery import LABELS, idle

OFF = ('#2a3444', '#6f7d90')            # background, text


def following(app):
    control = app.control
    return bool(control and control.ready and not control.error and not control.stop.is_set()
                and control.thread.is_alive())


def available(app):
    """Read only in-memory state; called on every UI tick."""
    ep, saving = app.episode, app.saving_episode
    switching = app.switching_transport or app.switching_views
    usable = not (app.closing or app.diagnostic_seconds or switching)
    reserving = bool(app.io_action and app.io_action[0] == '预留' and not app.cancel_start)
    recording = bool(ep and not ep.stop.is_set() and not ep.done.is_set())
    settled = ep is None or (ep.done.is_set() and app.last_ep is ep)
    queueing = saving is not None and saving is ep
    if queueing:
        start = (not app.start_after_save and ep.controller is app.control and not ep.error
                 and not ep.discard_requested and app.task.get().strip() == ep.task)
    else:
        start = settled and not app.busy
    homing = bool(app.control and app.control.thread.is_alive() and not app.control.ready)
    at_rest = usable and not (app.busy or app.config_pending or not settled
                              or (app.control and app.control.thread.is_alive())
                              or (getattr(app.control, 'guard', None) and app.control.guard.is_alive()))
    return dict(
        motion=usable and idle(app) and app.cameras_ready
        and not (app.recovery.running or app.recovery.waiting),
        start=usable and following(app) and start and not getattr(getattr(app, 'battery', None), 'low', False),
        queueing=queueing,
        save=usable and recording,
        discard=usable and (app.start_after_save or reserving or (recording and not app.busy)),
        cancelling=bool(app.start_after_save or reserving),
        review=bool(usable and app.library and not app.busy and not homing and not recording
                    and (ep is None or ep.done.is_set()) and (app.pending_error or app.pending_count)),
        setup=bool(at_rest and not app.transport_failed),
        # Between recordings, also while following: it does not touch the arms.
        swing=bool(usable and settled and not (app.busy or app.config_pending or homing or reserving)),
        transport=bool(at_rest),        # a failed link is repaired by choosing one again
    )


HINTS = dict(cameras='查相机 USB 线', leader='查主臂的 USB 转接器', follower='查从臂的 USB 转接器',
             link='查采集板电源和网络', feedback='查从臂供电和 CAN 线')


def start_blocker(app):
    """In plain words, what keeps the start button off after a stop. None: nothing."""
    recovery, control, episode = app.recovery, app.control, app.episode
    if app.closing or app.diagnostic_seconds or (control and control.thread.is_alive()):
        return None
    if app.transport_failed:
        return '请重新选择连接方式'
    if ((getattr(control, 'guard', None) and control.guard.is_alive())
            or (episode and not episode.done.is_set())):
        return '上一次跟随或录像还在收尾，请稍等'
    if app.busy and not recovery.running and getattr(app, 'record_phase', None) == '等待审查':
        return '先在弹出的质量报告里选保留或丢弃'
    if recovery.waiting:
        names = sorted(recovery.waiting)
        # Without the board, whatever hangs on it cannot answer either.
        names = ['link'] if 'link' in names else names
        return '、'.join(LABELS[n] for n in names) + '还没连上，' + '；'.join(HINTS[n] for n in names)
    if not idle(app):
        return '正在处理上一步，请稍等'
    return None if app.cameras_ready else '三路画面还没有全部恢复'


class StartGate:
    """Steady text for the banner, and a log line for every change of the reason."""
    def __init__(self):
        self.shown = self.candidate = None
        self.since = 0.

    def update(self, app, now):
        reason = start_blocker(app)
        if reason != self.candidate:
            self.candidate, self.since = reason, now
        if reason != self.shown and now - self.since >= 1:   # a late thumbnail is no reason
            self.shown = reason
            app.log('start_blocked' if reason else 'start_available', reason=reason)
        return self.shown


def paint(widget, enabled, text=None):
    """Touch Tk only on a change. Other code may also have set the state."""
    state = 'normal' if enabled else 'disabled'
    if str(widget['state']) != state:
        widget.configure(state=state)
        if hasattr(widget, 'colour'):
            widget.configure(bg=widget.colour if enabled else OFF[0])
    if text is not None and widget['text'] != text:
        widget.configure(text=text)


def refresh(app):
    can = available(app)
    paint(app.start_button, can['motion'])
    paint(app.record_button, can['start'], 'Enter 排队' if can['queueing'] else 'Enter 开始')
    paint(app.save_button, can['save'])
    paint(app.discard_button, can['discard'], 'Backspace 取消' if can['cancelling'] else 'Backspace 作废')
    paint(app.review_button, can['review'], '待审 %d' % app.pending_count if app.pending_count else '待审')
    if hasattr(app, 'views_button'):
        paint(app.views_button, can['setup'])
    if hasattr(app, 'sway_check'):
        paint(app.sway_check, can['swing'])
    for selector, enabled in ((app.preset_selector, can['setup']), (app.mode_selector, can['setup']),
                              (app.transport_selector, can['transport'])):
        state = 'readonly' if enabled else 'disabled'
        if str(selector['state']) != state:
            selector.configure(state=state)
