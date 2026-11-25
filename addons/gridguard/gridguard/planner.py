"""Pure evening ratio planner — execution lives in main.

The ONE evening decision: `available >= SAFETY_FACTOR × need`, where
`need` is the median Wh of the CLEAN night buckets (learn.night_need_wh) and
`available` is the remaining pack energy in Wh. Conservative by construction:
None on either side = not-ok (keep/bring the grid on) — the None-under-2-CLEAN
default is the standing answer while the ratio ↔ grid-off-gate interlock
stays undecided (only the sun part of the release gate is settled — see the
AND-gate below).

t_fire is demoted from decision core to FAILSAFE TIMER: on a green
ratio with the switch still OFF, an ON timer is programmed at the moment the
learned drain strikes the floor — only when that crossing lies INSIDE the
learned night. No forecast anywhere IN the ratio; the release-only-with-sun
rule adds the sun gate as a SEPARATE AND-condition:
`ok = ratio_ok AND forecast_ok` (default False = conservative — the
fetch/ship lives in main.RealDeps.forecast_ok, never here).
"""
from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime, timedelta, tzinfo

from .config import Config


@dataclass(frozen=True)
class TimerPlan:
    actions: list  # list[tuple[str, dict]]


def local_cron(dt: datetime) -> str:
    return f"{dt.minute} {dt.hour} * * *"


def utc_cron(dt: datetime, tz: tzinfo) -> str:
    # hour shifted by the CURRENT offset of cfg.tz (same algorithm as _timer helper)
    off = dt.utcoffset() or datetime.now(tz).utcoffset()
    off_h = int(off.total_seconds() // 3600)
    return f"{dt.minute} {(dt.hour - off_h) % 24} * * *"


def _timer(do_switch: str, at_local: datetime, tz: tzinfo) -> dict:
    return {"type": "repeat", "coolkit_timer_type": "repeat", "enabled": 1,
            "do": {"switch": do_switch}, "at": utc_cron(at_local, tz),
            "atLocal": local_cron(at_local)}


def build_on_timer(at_local: datetime, tz: tzinfo) -> dict:
    return _timer("on", at_local, tz)


def build_off_timer(at_local: datetime, tz: tzinfo) -> dict:
    return _timer("off", at_local, tz)


def night_floor_wh(cfg: Config, full_ah: float | None, pack_v: float | None,
                   reserve_floor_pct: int | None = None) -> float | None:
    """The ONE floor law:
    - OUTSIDE the UPS mode there is NO floor subtraction: the head = the raw
      BMS remaining and the PHYSICS at the BMS's own zeros (0 Wh / 0 % SOC)
      is the floor.
    - The UPS RESERVE TIER (30 %/50 %, the bad-weather band) = the ONLY
      floor = the tier band's Wh (the tier = a BMS-SOC percent of the BMS
      capacity figure).
    - NO textbook LiFePO4 voltage→SoC table anywhere in this chain: the BMS
      is the only sensor and the only truth; any table must come from OUR
      measurement data, never from a book.
    Shared by the eve plan, the reference crossing and the gate.
    Tier-inactive → 0.0 (no floor). Tier-active → the band's Wh; None
    whenever a factor is unknown (pack_v checked HERE so the
    multiplication can never TypeError on None before a caller's
    unknown-branch guard → the conservative branch)."""
    if not reserve_floor_pct:
        return 0.0
    if full_ah is None or pack_v is None:
        return None
    return reserve_floor_pct / 100.0 * full_ah * pack_v


def action_day_floor_pct(now: datetime, cfg: Config, *, available_wh,
                         need_wh, load_wh_h, night_len_hours, full_ah,
                         pack_v, reserve_floor_pct,
                         reserve_floor_pct_next) -> int | None:
    """A timer PROGRAMMED now may FIRE after midnight — the floor it enforces
    must be the tier OF THE FIRING DAY (the day the actor acts, not the day
    the programming happens; the UPS mode is active ONLY on the bad-weather
    forecast day, never the day after). Probe the crossing under each
    candidate day's floor and return the floor whose own day matches its
    crossing:

    - crossing(today's floor) lands today      → today's floor (today's law);
    - crossing lands after midnight            → switch to tomorrow's floor
      (today's storm stop must not stop the battery a day late; tomorrow's
      storm stop must stop it ON tomorrow);
    - a probe whose inputs are unknown         → today's floor unchanged
      (conservative: the caller's unknown-branch owns it);
    - an unsatisfiable edge (each floor's crossing lands on the other day —
      possible only when the battery sits inside the band at the eve) settles
      after ≤3 iterations on the LAST-SWITCHED floor, i.e. the HIGHER one —
      the safer stop: never drain below the coming reserve."""
    if reserve_floor_pct_next is None or reserve_floor_pct_next == reserve_floor_pct:
        return reserve_floor_pct
    if available_wh is None or pack_v is None:
        return reserve_floor_pct
    if load_wh_h is not None and load_wh_h > 0:
        rate = load_wh_h * cfg.safety_factor
    elif need_wh is not None:
        rate = need_wh * cfg.safety_factor / max(1.0, night_len_hours)
    else:
        return reserve_floor_pct                     # no rate → no probe (no guess)
    if not (rate > 0):
        return reserve_floor_pct

    def _cross(pct: int | None) -> datetime | None:
        f = night_floor_wh(cfg, full_ah, pack_v, pct)
        if f is None:
            return None
        return now + timedelta(hours=max(0.0, available_wh - f) / rate)

    eff = reserve_floor_pct
    for _ in range(3):
        t = _cross(eff)
        if t is None:
            return reserve_floor_pct                 # unknown factor → conservative
        want = reserve_floor_pct_next if t.date() > now.date() else reserve_floor_pct
        if want == eff:
            break
        eff = want
    return eff


def reference_crossing(now: datetime, available_wh: float | None,
                       load_wh_h: float | None, cfg: Config, *,
                       full_ah: float | None = None,
                       pack_v: float | None = None,
                       reserve_floor_pct: int | None = None,
                       reserve_floor_pct_next: int | None = None) -> datetime | None:
    """Reference-load crossing model: the SAME crossing law as plan_evening
    restricted to the reference basis — the overnight re-estimation recomputes
    t_fire = now + max(0, avail − floor) ÷ (load × safety) from the fresh
    event-counter anchor. None whenever the available/floor/load is unknown —
    a guessed time is never returned (the emergency floors keep owning safety
    underneath).

    `reserve_floor_pct_next`: this step RE-PROGRAMS an armed timer — a
    crossing after midnight must carry the FIRING day's floor, never the
    programming day's (see action_day_floor_pct)."""
    floor_wh = night_floor_wh(cfg, full_ah, pack_v, action_day_floor_pct(
        now, cfg, available_wh=available_wh, need_wh=None,
        load_wh_h=load_wh_h, night_len_hours=0.0, full_ah=full_ah,
        pack_v=pack_v, reserve_floor_pct=reserve_floor_pct,
        reserve_floor_pct_next=reserve_floor_pct_next))
    if (available_wh is None or floor_wh is None or load_wh_h is None
            or load_wh_h <= 0):
        return None
    head = max(0.0, available_wh - floor_wh)
    t_fire = now + timedelta(hours=head / (load_wh_h * cfg.safety_factor))
    # The device cron is minute-granular — never target a minute that already
    # started (the device never fires it): an empty pack's crossing IS now,
    # so the rewrite lands on the NEXT full minute and fires for sure.
    _next_min = now.replace(second=0, microsecond=0) + timedelta(minutes=1)
    return t_fire if t_fire >= _next_min else _next_min


def ratio_ok(available_wh: float | None, need_wh: float | None,
             cfg: Config) -> bool:
    """available ≥ SAFETY × night need. None on either side is
    conservatively NOT ok (no guess without evidence)."""
    if available_wh is None or need_wh is None:
        return False
    return available_wh >= cfg.safety_factor * need_wh


def hold_reason(available_wh: float | None, need_wh: float | None,
                cfg: Config, forecast_ok: bool = True,
                sun_reason: str = "") -> str:
    """The single wording source for the grid_hold push: NO "grid on:"-prefix
    duplication (the title already carries the state); numbers only when BOTH
    figures are known, else a reason without numbers.
    Ratio held but the sun gate said no → the SUN is the reason
    (`sun_reason` = the forecast_ok() explanation; empty = the planner-internal
    call, no dangling colon). Default forecast_ok=True keeps every existing
    call site's wording untouched; None- and ratio-reasons come BEFORE the
    sun line (the ratio stays the binding restriction when IT fails)."""
    if forecast_ok is False and ratio_ok(available_wh, need_wh, cfg):
        return (f"solar not released: {sun_reason}" if sun_reason
                else "solar not released")
    if need_wh is None:
        return "reason: night need not yet determinable"
    if available_wh is None:
        return "reason: state of charge not yet determinable"
    return (f"available {available_wh:.0f} Wh < "
            f"{cfg.safety_factor:.1f}× night need {need_wh:.0f} Wh")


def plan_evening(now: datetime, available_wh: float | None,
                 need_wh: float | None, switch_state: str,
                 night_len_hours: float, cfg: Config,
                 forecast_ok: bool = False,
                 pack_v: float | None = None,
                 full_ah: float | None = None,
                 reserve_floor_pct: int | None = None,
                 reserve_floor_pct_next: int | None = None,
                 next_onset: datetime | None = None,
                 load_wh_h: float | None = None,
                 horizon_hours: float | None = None) -> TimerPlan:
    """Evening plan (MAXIMIZE SOLAR USE: battery usage first, no idle
    half-full battery; the weather gate lives in the MORNING release:
    whether/how fast the next day refills).
    The NEED is the anchor (one CLEAN night suffices, min_clean=1):
    0. need / available / pack_v unknown → conservative: OFF → bring_on_now
       (the grid-off-suppression in main still applies), ON → keep_grid.
    1. need known → battery-first schedule: floor = SoC curve(TRUE_FLOOR_V) ×
       capacity × LIVE pack_v (voltage-anchored);
       rate = safety × need ÷ max(1.0, night_len) — the plan assumes the
       night eats safety × the measured need (default safety = 1.0; the ×1.2
       was dropped because it made the return fire at ~29 % SOC and wasted
       harvest room; the insurance now is the accepted physical backstop —
       0 % BMS ≈ real end 3 V/cell ≈ 12 V pack);
       t_fire = now + max(0, available − floor) ÷ rate.
    2. OFF + crossing inside the learned night → failsafe_timer (the grid
       returns at the crossing; the battery carries the head); crossing
       beyond → none (the battery carries the whole night). head ≤ 0 (the
       pack reads empty) → the crossing IS now → the same failsafe_timer:
       the return is programmed, never refused (the actor is unreachable
       overnight, so no voltage-based emergency grid-on can follow).
    3. ON + headroom above the floor AND a projected grid-off span of at
       least `release_min_span_min` (30 min; a shorter forecast keeps the
       grid ON, and an ON caused by an empty battery is never released to
       OFF by a plan)
       → release_night THEN failsafe_timer: spend the stored solar NOW,
       program the grid back at the crossing — a passing forecast is NOT
       required at the eve (spending stored solar is always the goal; a
       sunless day simply has the grid carry loads).
    4. ON + no headroom, or a span shorter than the minimum → keep_grid
       (nothing to give above the reserve / not worth the flap).
    Unknowns never get a guessed number.

    `reserve_floor_pct`: the weather-conditional reserve tier as a BMS-SOC
    percent — floors the night target at the tier band (max with the
    voltage-curve floor, see below); main.py passes it only when the latch
    is > 0 (None/0 = unchanged behavior).

    `reserve_floor_pct_next`: the tier OF THE DAY A PROGRAMMED TIMER FIRES
    ON. The eve runs on day D but its crossing routinely lands on D+1 — a
    floor that belongs to day D must not stop the battery a day late, and a
    floor that belongs to D+1 must stop it ON D+1 (the day the actor acts,
    not the day the programming happens). action_day_floor_pct probes the
    crossing under each day's floor and re-bases the plan; None = no
    next-day information (old behavior, byte-identical).

    `next_onset`: the ABSOLUTE next solar edge (the array-onset datetime,
    naive local) — the ON-timer exists ONLY as the WiFi-blackout insurance,
    so a crossing at/after sunrise must be REFUSED (a crossing just under
    the length clamp would arm a post-sunrise device fire). The existing
    `now + night_len` length clamp stays the OUTER guard (both remain);
    None = no absolute edge known → the length clamp alone (no guess). On
    the ON-case the NIGHT RELEASE survives (spending stored solar is always
    the goal) — only the obsolete timer is dropped (after sunrise a direct
    reaction exists).

    `load_wh_h`: the measured house load of the newest qualifying calendar
    night (grid-OFF clip mean, Wh/h, reference.reference_load). Present →
    it REPLACES the median basis in the crossing rate (rate = load ×
    safety); absent (None) → the legacy rate need × safety ÷ night_len,
    byte-identical to the old behavior (night_len stays the horizon
    clamp/divisor fallback). The safety factor rides the LOAD
    (conservative-preserving); safety is CLOSED at 1.0 — NOT an open knob.

    `horizon_hours`: the LENGTH clamp may run on a horizon of ANY measured
    span length (the gate must not be horizon-blocking; the crossing's
    fallback divisor is a SEPARATE role — night_len keeps its semantics
    untouched, only the clamp reads this). None (default) → the clamp uses
    night_len_hours exactly as before."""
    # The ONE floor law lives in night_floor_wh (SoC curve × capacity ×
    # live pack_v, reserve tier via max()) — shared with the overnight
    # re-estimation; unknown factor → None → the conservative branch below
    # (no guessed floor, no TypeError). The floor is selected for the day
    # the timer FIRES on (a next-day crossing re-bases on the next day's
    # tier) — action_day_floor_pct.
    floor_wh = night_floor_wh(cfg, full_ah, pack_v, action_day_floor_pct(
        now, cfg, available_wh=available_wh, need_wh=need_wh,
        load_wh_h=load_wh_h, night_len_hours=night_len_hours, full_ah=full_ah,
        pack_v=pack_v, reserve_floor_pct=reserve_floor_pct,
        reserve_floor_pct_next=reserve_floor_pct_next))
    # The REFERENCE RATE (load_wh_h, the post-sunset grid-off clip mean
    # Wh/h) IS a need basis — the rate law below already projects it
    # (rate = load × safety → t_fire → the actor-programmed crossing, the
    # evening gate's own mechanism). Exiting on need_wh=None ALONE would
    # throw the measured load away: with no clean night (need=None) the
    # plan falls to the conservative bring_on_now, the grid-off rule
    # suppresses that to NOTHING and NO timer is programmed — the battery
    # would bleed toward the floor with nothing armed. Conservative branch
    # only when NEITHER basis exists (need AND rate unknown, non-positive
    # rate proves nothing); everything else keeps its old behavior.
    if ((need_wh is None and (load_wh_h is None or load_wh_h <= 0))
            or available_wh is None or pack_v is None
            or floor_wh is None):
        if switch_state == "on":
            return TimerPlan(actions=[("keep_grid",
                                       {"reason": hold_reason(available_wh, need_wh, cfg)})])
        return TimerPlan(actions=[("bring_on_now", {})])
    # The rate law: with a measured calendar-night clip load it IS the load
    # (× safety — the conservative-preserving placement; safety is CLOSED
    # at 1.0, NOT a knob); without it the legacy median basis
    # (need × safety ÷ night_len) stays byte-identical — night_len remains
    # the horizon fallback, never the reference's divisor.
    if load_wh_h is not None and load_wh_h > 0:
        rate = load_wh_h * cfg.safety_factor
    else:
        rate = need_wh * cfg.safety_factor / max(1.0, night_len_hours)
    head = max(0.0, available_wh - floor_wh)
    t_fire = now + timedelta(hours=head / rate)
    # The device cron is minute-granular — never arm a minute already gone
    # (a dead past minute would never fire). The crossing stands, clamped
    # to the NEXT full minute (≤ 60 s shift, fires for sure); the physics
    # below the band is the safety, never a re-timer.
    _next_min = now.replace(second=0, microsecond=0) + timedelta(minutes=1)
    if t_fire < _next_min:
        t_fire = _next_min
    # The length clamp reads the HORIZON (any measured span length via
    # horizon_hours); night_len above stays the fallback divisor role
    horizon = horizon_hours if horizon_hours is not None else night_len_hours
    if switch_state == "off":
        # head <= 0 (the BMS reports the pack empty): the crossing IS now.
        # The eve programs the imminent return instead of refusing one — the
        # eve works on the BMS Wh values alone (the middle band), and the
        # voltage observation below 0 Wh belongs to the day rescue, which
        # cannot act once the actor is unreachable overnight. t_fire is
        # already clamped to the next full minute (never a dead past cron),
        # so the device fires this return from its own clock across the
        # blackout.
        if head <= 0:
            return TimerPlan(actions=[("failsafe_timer",
                                       {"at_local": t_fire,
                                        "timer": build_on_timer(t_fire, cfg.tz),
                                        "fire_str": t_fire.strftime("%H:%M"),
                                        # marks the empty-pack plan so the eve
                                        # announces it exactly once
                                        "empty": True})])
        if t_fire >= now + timedelta(hours=horizon):
            return TimerPlan(actions=[("none",
                                       {"reason": "battery carries the whole night"})])
        # The ABSOLUTE edge — a crossing at/after the next array-onset
        # would arm a post-sunrise fire whose purpose (the blackout) is
        # over before it even starts.
        if next_onset is not None and t_fire >= next_onset:
            return TimerPlan(actions=[("none",
                                       {"reason": "battery carries until sunrise"})])
        return TimerPlan(actions=[("failsafe_timer",
                                   {"at_local": t_fire,
                                    "timer": build_on_timer(t_fire, cfg.tz),
                                    "fire_str": t_fire.strftime("%H:%M")})])
    if head <= 0:
        return TimerPlan(actions=[("keep_grid",
                                   {"reason": "reason: battery at floor reserve only"})])
    # (1) a plan whose projected grid-off span is SHORTER than
    # cfg.release_min_span_min (30) minutes must KEEP the grid ON state —
    # releasing for a span the battery barely covers only manufactures an
    # ON → OFF → ON nonsense cycle; (2) when the grid is ALREADY ON because
    # the battery is too empty, no plan may switch to GRID OFF — too-empty
    # = a short projected span, so both rules share one reality anchor:
    # head ÷ rate against the LIVE headroom and the reference rate (never
    # a guessed number).
    if (t_fire - now) < timedelta(minutes=cfg.release_min_span_min):
        return TimerPlan(actions=[("keep_grid",
                                   {"reason": "short span (<30 min): grid ON kept"})])
    # ON-case: the release stays, the post-sunrise TIMER does not —
    # the direct reaction exists once actor contact is back after sunrise.
    if next_onset is not None and t_fire >= next_onset:
        return TimerPlan(actions=[("release_night", {})])
    return TimerPlan(actions=[
        ("release_night", {}),
        ("failsafe_timer", {"at_local": t_fire,
                            "timer": build_on_timer(t_fire, cfg.tz),
                            "fire_str": t_fire.strftime("%H:%M")})])
