"""Settings for the autonomous pursuit / deterrence loop (config.yaml `autonomy:`).

Every distance, altitude and time here is a GUESS for a first field season
with the F450: there is no published data on how close a quadcopter has to
be to move a feral hog sounder. Start high and slow, and come down only after
watching real reactions (see knowledge/kb/drone-wildlife-disturbance.md).

Safety limits are NOT set here. The geofence, battery rules, link loss and
pilot override come from `safety:` and failsafe.py and always win; the
altitudes below are additionally clamped to [min_alt_m, safety.max_alt_m].
"""

from __future__ import annotations

from dataclasses import dataclass, field


@dataclass
class TexasConfig:
    """The tactical brain (autonomy/brain.py + behavior_texas.py), config.yaml `autonomy.texas:`.

    Every number below is a GUESS for a first field season unless a comment
    cites a source; the knowledge base (knowledge/kb) holds the citations.
    """
    enabled: bool = True
    # Farm terrain the brain reasons about. Each item:
    #   {kind: brush|creek|water|crop|fence|road|building, points: [[lat, lon], ...],
    #    name: "...", value: 1.0, hog_proof: false}
    # brush / water / crop / building are polygons; creek / fence / road are lines.
    terrain: list[dict] = field(default_factory=list)

    # ── Sounder tracking
    cluster_radius_m: float = 30.0        # sightings closer than this belong to one group
    track_window_s: float = 12.0          # velocity is fitted over this window
    cohesion_scale_m: float = 20.0        # rms spread at which cohesion reaches 0
    piglet_rel_size: float = 0.55         # smaller than this x the largest member: a piglet (GUESS)
    max_speed_ms: float = 13.5            # faster than ~30 mph is a wrong track (Mayer: 20-30 mph)
    # Safety review item 6: a sounder not seen for longer than this is never
    # matched again (a new sighting starts a new group), and evidence (best
    # confidence, thermal confirmation, camera count) older than
    # evidence_ttl_s is dropped instead of being kept as "max ever".
    max_match_gap_s: float = 20.0
    evidence_ttl_s: float = 60.0

    # ── Prediction
    horizon_s: float = 20.0               # predicted escape path length
    flee_speed_ms: float = 3.0            # GUESS: trot away from the drone (sim/autonomy/sim.py uses the same)
    cover_search_m: float = 400.0         # look this far for dense cover / creek beds
    cover_pull: float = 0.6               # 0 = flee straight away from the drone, 1 = straight to cover

    # ── Prioritisation
    switch_ratio: float = 1.5             # change target only if the new one scores this much higher

    # ── Safety buffers around animals and people that must never be chased or stampeded
    cattle_buffer_m: float = 40.0         # cattle, horses, other livestock
    dog_buffer_m: float = 40.0
    human_buffer_m: float = 60.0
    buffer_ttl_s: float = 90.0            # a sighting protects its spot this long

    # ── Anti-habituation (Gilsdorf et al. 2002: animals habituate quickly to frightening
    # devices; random stimuli and sight + sound combinations delay it)
    no_response_s: float = 20.0           # no measurable reaction for this long: switch tactic
    response_push_m: float = 8.0          # herd moved this far along the push: it responded
    response_speed_ms: float = 1.2        # or sped up past this
    habituation_file: str = ""            # "" = <data_dir>/ai/habituation.json (set by app)
    seed: int | None = None               # fixed seed for repeatable tests only


@dataclass
class PayloadConfig:
    """Deterrence payload on the drone. The F450 prototype has none fitted, so
    light / sound tactics are skipped until a channel is set here. Channels are
    ArduPilot relay numbers (MAV_CMD_DO_SET_RELAY) or servo outputs
    (MAV_CMD_DO_SET_SERVO)."""
    light_relay: int | None = None        # strobe on/off relay
    ir_relay: int | None = None           # IR illuminator relay (helps the camera; hogs' response unknown)
    sound_servo: int | None = None        # servo output driving a siren/tone board (PWM selects the sweep)
    sound_pwm_low: int = 1300
    sound_pwm_high: int = 1800
    sound_pwm_off: int = 1000


@dataclass
class AutonomyConfig:
    # Off by default: a confirmed hog then gets the classic "fly there and
    # watch" mission. On: the drone chases and pushes it without waiting.
    enabled: bool = False
    # Confidence a confirmed target must have before the drone engages on its
    # own. Thermal-confirmed targets always pass (the thermal check is the
    # second opinion). Never below safety.min_dispatch_conf.
    engage_min_conf: float = 0.5

    # ── Altitudes (m above home). Floor first: mesquite / live oak in Texas
    # brush is often 8-12 m, and there is no obstacle avoidance on the F450.
    min_alt_m: float = 15.0
    intercept_alt_m: float = 30.0     # fast transit, out of the trees, wide camera view
    track_alt_m: float = 25.0         # watching from behind the herd
    deter_alt_m: float = 18.0         # low enough to be heard, still above the floor

    # ── Speeds (m/s)
    intercept_speed_ms: float = 10.0
    track_speed_ms: float = 5.0
    deter_speed_ms: float = 4.0       # hogs walk 0.5-1.5 m/s; push, do not stampede

    # ── Geometry (m)
    track_radius_m: float = 60.0      # closer than this: stop intercepting, start tracking
    standoff_m: float = 25.0          # stay this far behind the herd (horizontal)
    max_push_deviation_deg: float = 60.0
    exit_margin_m: float = 60.0       # herd this far outside the farm boundary = done
    clear_distance_m: float = 300.0   # no boundary configured: this far from home = done
    # Areas to push hogs AWAY from (crops, feeders, stock tanks), [[lat, lon], ...] each.
    # Empty = push away from the home point.
    protected_zones: list[list[list[float]]] = field(default_factory=list)

    # ── Timing (s, mission time)
    track_confirm_s: float = 6.0      # watch before pushing (and re-check it is still a hog)
    lost_after_s: float = 20.0        # no fresh position for this long: search
    search_s: float = 45.0            # search around the last position, then give up
    search_radius_m: float = 25.0
    max_engage_s: float = 420.0       # pursuit time limit (safety.max_mission_s still applies)
    max_target_jump_m: float = 150.0  # ignore a position this far from the last one (wrong track)

    # ── Patrol (optional): fly these points in a loop; a confirmed hog seen by
    # any camera during the patrol re-tasks the drone straight into intercept.
    patrol_points: list[list[float]] = field(default_factory=list)   # [[lat, lon], ...]
    patrol_alt_m: float = 30.0
    patrol_speed_ms: float = 7.0
    patrol_laps: int = 1

    # Tactical brain: Texas sounder behaviour, prediction, prioritisation, buffers, anti-habituation.
    texas: TexasConfig = field(default_factory=TexasConfig)
    payload: PayloadConfig = field(default_factory=PayloadConfig)

    def clamp_alt(self, alt_m: float, ceiling_m: float) -> float:
        return max(self.min_alt_m, min(alt_m, ceiling_m))
