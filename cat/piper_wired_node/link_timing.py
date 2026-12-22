"""Timing for a paired route, in seconds. Only an explicit WiFi link opts in."""

WIRED_TIMING = dict(
    clock_uncertainty=.0025,
    clock_sample_ttl=1.,
    clock_relative_drift=.0015,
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
)

# The ARM local watchdog, Cat local CAN checks and emergency stop path have
# independent limits. None of those depend on this network timing table.
WIFI_TIMING = dict(WIRED_TIMING,
    clock_uncertainty=.008,
    # Keep a rare low-latency sample through a congested spell. Two RAW crystal
    # clocks drift by tens of ppm (about 20 ppm measured), so 200 ppm still
    # overstates the error while 1500 ppm would discard the sample too early.
    clock_sample_ttl=10.,
    clock_relative_drift=.0002,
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
)


def timing(profile_name):
    """Use the selected local route. Never accept timing from a received packet."""
    return WIFI_TIMING if profile_name == 'wifi' else WIRED_TIMING


def feedback_max_age(channel, profile_name):
    """Only feedback from the remote follower crosses the link."""
    if channel != 'netcan0':
        return WIRED_TIMING['follower_feedback_stale']
    return timing(profile_name)['follower_feedback_stale']
