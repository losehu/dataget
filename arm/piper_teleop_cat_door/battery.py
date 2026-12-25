"""Robot dog battery: a warning and no new recording when it is low. Never touches the arms.

The industrial PC sends the charge on the joystick's read-only channel. Without a
reading nothing is refused, the window only says that the charge is unknown.
"""
import math
import time

LOW, MARGIN = 15., 3.      # percent; recording is offered again at LOW + MARGIN
MAX_AGE = 60.              # seconds a reading counts
SETTLE = 10.               # a low reading must last, one wrong value must not stop work
REMIND = 60.
RED, ORANGE, BLUE, GREY = '#ff656d', '#ffa545', '#8ad8ff', '#8593a6'


def number(value):
    return type(value) in (int, float) and math.isfinite(value)


class Battery:
    def __init__(self, cfg=None, clock=time.monotonic):
        cfg = cfg or {}
        limit = cfg.get('battery_low_percent', LOW)
        self.limit = float(limit) if number(limit) and 0 <= limit <= 90 else LOW
        self.clock = clock
        self.percent, self.measured = None, -math.inf
        self.low = False
        self.since = None
        self.sounded = -math.inf

    def known(self):
        return self.percent is not None and self.clock() - self.measured <= MAX_AGE

    def update(self, report):
        """From the newest status, also an empty one. True when the warning should sound."""
        now = self.clock()
        percent, age = (report or {}).get('battery_pct'), (report or {}).get('battery_age_s')
        if number(percent) and 0 <= percent <= 100 and number(age) and age >= 0:
            self.percent, self.measured = percent, now - age
        if not self.known() or self.percent >= self.limit + (MARGIN if self.low else 0):
            self.low, self.since = False, None
            return False
        if self.percent < self.limit:
            self.since = now if self.since is None else self.since
            self.low = self.low or now - self.since >= SETTLE
        if not self.low or now - self.sounded < REMIND:
            return False
        self.sounded = now
        return True

    def reason(self):
        """Why no recording may start, None when it may."""
        if not self.low:
            return None
        return ('未开始录制：机器狗电量 %.0f%%，低于 %g%%，禁止开始新的录制。请先充电，回到 %g%% 后自动恢复。'
                % (math.floor(self.percent), self.limit, self.limit + MARGIN))

    def text(self):
        if not self.known():
            return '机器狗电量未知', GREY
        percent = math.floor(self.percent)
        if self.low:
            return '电量 %d%% 请充电' % percent, RED
        return '机器狗电量 %d%%' % percent, ORANGE if self.percent < self.limit + 10 else BLUE
