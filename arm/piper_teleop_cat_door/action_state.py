"""Which collector actions make sense right now. One table for every button.

The conditions mirror the handlers in teleop.App, so an enabled button does what it says
and a disabled one would have been refused. Stop is not listed: Esc must always work.
"""
from device_recovery import idle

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
