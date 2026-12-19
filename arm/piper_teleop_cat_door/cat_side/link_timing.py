"""Timing for a paired route, in seconds. Only an explicit WiFi link opts in."""

WIRED_TIMING = dict(
    clock_uncertainty=.0025,
    command_age=.025,
    peer_lease=.12,
    control_lease=.2,
    ui_lease=.6,
    peer_timeout=.12,
    hello_after=.3,
    ack_wait=.04,
    recovery_window=.070,
    recovery_min_window=.030,
    follower_feedback_stale=.15,
    network_slack=0.,
    control_gap=.1,
    control_interval_factor=1.8,
    frames_interval=.002,
    miss_budget=0.,
    record_channel_priority=False,
    control_sample_hard_age=0.,
    # ClockMap sample lifetime. The drift budget still widens every bound and
    # clock_uncertainty still caps it, so command age is never relaxed.
    clock_sample_ttl=1.,
    # Bounded retry of identical bytes after EAGAIN/ENOBUFS. Nothing was
    # queued, so the retry is no replay. Never long enough to age a command.
    tx_retry_budget=.001,
    # Oldest timed reply (STATUS, FRAMES, TARGET ACK) that may refresh the
    # ARM's view of the peer. WiFi inherits it on purpose: a PONG proves
    # life only within 100 ms and the Cat drops commands older than 60 ms,
    # so a wider limit would only let older evidence keep the link alive.
    # A latched STATUS is accepted at any age.
    reply_age=.12,
)

# The ARM local watchdog, Cat local CAN checks and emergency stop path have
# independent limits. None of those depend on this network timing table.
WIFI_TIMING = dict(WIRED_TIMING,
    clock_uncertainty=.008,
    command_age=.060,
    peer_lease=.30,
    control_lease=.35,
    ui_lease=.8,
    peer_timeout=.30,
    hello_after=.5,
    ack_wait=.075,
    recovery_window=.200,
    recovery_min_window=.080,
    follower_feedback_stale=.30,
    network_slack=.15,
    control_gap=.15,
    control_interval_factor=6.,
    frames_interval=.004,
    miss_budget=.25,
    control_sample_hard_age=.30,
    # A few seconds of high-RTT PONGs must not void a good fit. At 1.5 ms/s
    # the 8 ms cap ends any sample with RTT above 0.8 ms before this TTL
    # does; the TTL only backstops near-zero-RTT samples.
    clock_sample_ttl=5.,
    tx_retry_budget=.002,
)


def timing(profile_name):
    """Use the selected local route. Never accept timing from a received packet."""
    return WIFI_TIMING if profile_name == 'wifi' else WIRED_TIMING


def feedback_max_age(channel, profile_name):
    """Only feedback from the remote follower crosses the link."""
    if channel != 'netcan0':
        return WIRED_TIMING['follower_feedback_stale']
    return timing(profile_name)['follower_feedback_stale']
