"""gridguard.reference — the REFERENCE-LOAD model.

The CLEAN-median WHOLE-NIGHT total must NOT be the instantaneous law of the
grid-RETURN crossing. The reference is the LOAD OF THE MOST RECENT POSSIBLE
NIGHT, measured under laboratory conditions:

* the CALENDAR night = [weather sunset, next weather sunrise] — the SAME
  weather client path `deps.solar_night_windows`/the eve-onset fallback use
  (no second weather path);
* clipped to GRID-OFF intervals — no sun input + no grid = the discharge is
  the pure house load. A mid-night grid switch is a KNOWN moment (the addon's
  own ok-confirmed journal writes) and CUTS the night into usable clip
  segments — never a discard class (plain mean over the clips, no model
  machinery);
* segment energy = (Ah_start − Ah_end) × the segment's mean pack V — the BMS
  per-minute counter, unit Wh/h is explicitly sanctioned;
* each clip must be >= `min_clip_min` (default 30 min); a night's load =
  ΣWh ÷ Σhours over ITS qualifying clips. A still-running night (sunrise
  ahead) is never a candidate — the reference is always a COMPLETED night;
* the reference = the ASTRONOMICAL night (sunset→sunrise, defined
  INDEPENDENTLY of the grid state) ∩ grid off, and the candidates are
  RANKED BY THE COVERED GRID-OFF HOURS (more covered hours = a more accurate
  load profile; the whole off-grid night = the max-hours case, NOT a
  separate class; the gapless notion is dissolved for the measurement,
  `full` = display disclosure): the freshness gate = the `n_nights` window
  (seven days, day7 inclusive); nothing in the window → the same
  hours-ranking at ANY AGE (e.g. the off-grid night right after sunset);
  tier3 = HOLD the last journaled clip value until new data arrives (the
    value WANDERS — every new measurement replaces it; grid-on nights learn
    NOTHING: the battery is isolated from the loads, no median of nothing);
* nothing of any tier and no history → return None: the caller keeps the old
  median method and the audit event carries `source: "median_fallback"`.

Every evaluation is audited by the caller (RealDeps.reference_load) as the
event class `reference_load` with the inputs built by `audit_inputs` — the
night date, every clip window, the Wh, the resulting Wh/h and the source.
"""
from __future__ import annotations

import re
import statistics
from datetime import date, datetime, timedelta, tzinfo

_MIN_CLIP_RE = re.compile(r"\d{1,2}:\d{2}")   # fire_str contract (payload mirror)

# --- measured-current vocabulary (the reference's curve side) ---------------
# GRID_NOISE_A mirrors night_buckets' GRID_ON threshold: |I| at/below it means
# the grid carries the loads (battery idle), NOT the battery. The current curve
# alone is the SWITCH-POINT detector (load <-> plateau = grid on/off, incl.
# manual switch-ons the journal never saw); the LOAD profile itself is power
# P(t) = U(t) x I(t) integrated over the load segments -> Wh.
GRID_NOISE_A = 0.6
# MEAS_STOP_A is the MEASUREMENT-STOP threshold — a SEPARATE rule from the
# GRID_NOISE_A label above (never confuse the two): while the battery carries
# the load the off-grid measurement runs; when the current falls below this
# magnitude and STAYS there for the next sample (one minute on the per-minute
# ingest), the measurement ENDS — backdated to the falling sample. The
# plateau itself never integrates and the measurement never resumes.
MEAS_STOP_A = 3.0
# Below this draw the BMS until-empty prognosis carries no information (the
# pack is idle/charging): Gate1 then simply has no BMS opinion to compare.
BMS_GATE_MIN_DRAW_A = 0.5
# A journal-"full" night whose curve shows more than this grid-on share of the
# astronomical window is NOT full off-grid (display disclosure only).
FULL_GRID_ON_TOLERANCE = 0.02
# switch list cap for the audit/payload (a healthy night has a handful; a
# flickering one must not bloat the event)
MAX_SWITCHES = 16


def _aware(dt: datetime, tz: tzinfo) -> datetime:
    """NAIVE timestamps are LOCAL wall-clock time (attach the tz);
    aware stamps convert into the reference tz."""
    if dt.tzinfo is None:
        return dt.replace(tzinfo=tz)
    return dt.astimezone(tz)


def _norm_row(row, tz: tzinfo):
    """One series row → `(ts aware, remaining_ah, pack_v, pack_current)`.

    Rows are 4-tuples since counter_series carries the current; legacy
    3-tuples `(ts, ah, v)` (no current evidence) keep their slot with
    `current = None` — the profile side then honestly reports 'no curve'."""
    ts = _aware(row[0], tz)
    ah = row[1] if len(row) > 1 else None
    v = row[2] if len(row) > 2 else None
    i = row[3] if len(row) > 3 else None
    return (ts, ah, v, i)


def classify_current(i, noise_a: float = GRID_NOISE_A) -> str:
    """One sample's grid-state class from the CURRENT curve alone.

    `load` = the battery carries the loads (real discharge, negative A),
    `grid_on` = the ~0-A plateau (grid carries — INCLUDING a manual switch-on
    the journal never saw), `charge` = positive A (solar/charge input, never
    load), `unknown` = no current evidence (no claim in either direction).

    The ±noise_a threshold is the pure CLASSIFIER: segment labels, switch
    points and contamination shares. It is NOT the measurement stop — that is
    load_profile's separate MEAS_STOP_A rule (3 A, sustained, backdated)."""
    if i is None:
        return "unknown"
    if i < -noise_a:
        return "load"
    if i <= noise_a:
        return "grid_on"
    return "charge"


def load_profile(rows, *, noise_a: float = GRID_NOISE_A,
                 stop_a: float = MEAS_STOP_A) -> dict | None:
    """The LOAD profile of one window: power P(t) = U(t) x I(t) integrated
    over the LOAD segments only (per-minute series → each load sample
    contributes `−U·I/60` Wh — the cluster-math doctrine).

    MEASUREMENT RULES (two thresholds, separate on purpose):
    * the WINDOW comes from the caller — the clips are cut to the
      astronomical night [sunset, sunrise] (_night_clips), so the profile is
      measured exclusively inside the astronomical night;
    * the measurement runs while the battery shows load (negative current)
      and ENDS at the first sample whose current falls below `stop_a` (3 A)
      and stays there for the next sample — one minute on the per-minute
      ingest. The stop is stamped BACKDATED at the falling sample
      (`meas_end`): the plateau and everything after it never integrate and
      the measurement NEVER resumes;
    * `noise_a` (0.6 A) stays the pure classifier: labels keep running over
      the whole window (switch points, contamination shares) — classifying
      is not measuring.

    Returns `None` without a measured load minute (nothing measurable); else
    `{wh, hours, wh_h, meas_min, meas_end, load_min, grid_on_min, charge_min,
    zero_share, switches}`:
    * `wh` = the consumed energy of the MEASURED window (Wh — the unit of
      record; `hours`/`wh_h` derive from the measured minutes);
    * `meas_min` / `meas_end` = the measured span and its backdated end;
    * `zero_share` = grid-on minutes ÷ classified minutes (contamination
      disclosure for the clip method);
    * `switches` = `[{at, from, to}]` for every class transition — the
      load↔plateau edges ARE the actor switch points (manual interventions
      become visible in the measurement itself)."""
    # --- the measurement window, decided BEFORE the integration pass:
    # start = the first load-classified sample (the battery shows load);
    # end (exclusive) = the first below-stop_a fall confirmed by the next
    # sample one minute later — backdated to the falling sample itself.
    start_idx = None
    end_idx = None
    for idx, (ts, v, i) in enumerate(rows):
        if i is None:
            continue                        # no current evidence — never decides
        if end_idx is not None:
            break
        kind = classify_current(i, noise_a) if v is not None else "unknown"
        if start_idx is None:
            if kind == "load":
                start_idx = idx             # the battery shows load → measuring
            continue                        # (grid still on → nothing measured yet)
        if i <= -stop_a:
            continue                        # still carrying at >= stop_a
        # the current fell below stop_a — confirmed when the NEXT sample is
        # still below stop_a one minute later (the per-minute ingest contract)
        nxt = rows[idx + 1] if idx + 1 < len(rows) else None
        if nxt is not None and nxt[2] is not None and nxt[2] > -stop_a \
                and (nxt[0] - ts) >= timedelta(minutes=1):
            end_idx = idx                   # END at the falling sample (backdated)
    # --- labels over the WHOLE window; energy only inside the window ----
    wh = 0.0
    load_min = grid_on_min = charge_min = 0
    meas_min = 0
    switches: list[dict] = []
    prev = None
    for idx, (ts, v, i) in enumerate(rows):
        kind = classify_current(i, noise_a) if v is not None else "unknown"
        if kind == "load":
            load_min += 1
        elif kind == "grid_on":
            grid_on_min += 1
        elif kind == "charge":
            charge_min += 1
        # the measured energy: load-classified samples inside the window
        # (start = the first load sample by construction; the stop cuts here)
        if kind == "load" and (end_idx is None or idx < end_idx):
            wh += -v * i / 60.0
            meas_min += 1
        if kind == "unknown":
            continue
        if prev is not None and prev != kind:
            switches.append({"at": ts.isoformat(timespec="minutes"),
                             "from": prev, "to": kind})
        prev = kind
    if meas_min <= 0:
        return None
    hours = meas_min / 60.0
    total = load_min + grid_on_min + charge_min
    return {"wh": round(wh, 1), "hours": round(hours, 6),
            "wh_h": round(wh / hours, 1),
            "meas_min": meas_min,
            "meas_end": (rows[end_idx][0].isoformat(timespec="minutes")
                         if end_idx is not None else None),
            "load_min": load_min, "grid_on_min": grid_on_min,
            "charge_min": charge_min,
            "zero_share": round(grid_on_min / total, 4) if total else 0.0,
            "switches": switches[:MAX_SWITCHES]}


def grid_off_windows(events, horizon_start, horizon_end, tz: tzinfo) -> list:
    """Positively-KNOWN grid-OFF intervals from the addon's own journal.

    `events` = the ok-confirmed act entries the payload's announced/cancel
    queries already read (dicts with ts/event/action/timer_action/result/
    inputs). Reconstruction:

    * act `switch_off` ok → OFF from its ts (positive off evidence);
    * act `switch_on`  ok → ON  from its ts (closes the open OFF window);
    * a write-confirmed program (act `failsafe_timer` ok carrying inputs.fire_str
      — apply_plan's ensure_on writes) → ON at its anchored fire instant
      (next occurrence of the bare HH:MM after the write — the payload's
      _write_confirmed_fires rule), REPEATING daily while the generation is
      armed: until the NEXT ensure_on write (the device's ON class is replaced)
      or the first later ok disable/clear act (the cancel). Known moments only —
      a state that no ok write established stays UNKNOWN and yields no clip.

    Returned windows are clipped to [horizon_start, horizon_end], ascending."""
    h0, h1 = _aware(horizon_start, tz), _aware(horizon_end, tz)
    entries: list[tuple[datetime, str]] = []
    programs: list[tuple[datetime, int, int]] = []
    cancels: list[datetime] = []
    for ev in events or []:
        if not isinstance(ev, dict) or ev.get("result") != "ok":
            continue
        try:
            ts = _aware(datetime.fromisoformat(str(ev.get("ts"))), tz)
        except (TypeError, ValueError):
            continue
        act = (ev.get("action") or {}).get("type")
        if act in ("disable_on_timers", "clear_grid_timers"):
            cancels.append(ts)
        if act == "switch_off":
            entries.append((ts, "off"))
        elif act == "switch_on":
            entries.append((ts, "on"))
        elif act == "failsafe_timer":
            fs = (ev.get("inputs") or {}).get("fire_str")
            if isinstance(fs, str) and _MIN_CLIP_RE.fullmatch(fs):
                hh, mm = (int(x) for x in fs.split(":"))
                if 0 <= hh <= 23 and 0 <= mm <= 59:
                    programs.append((ts, hh, mm))
    programs.sort(key=lambda p: p[0])
    for i, (w, hh, mm) in enumerate(programs):
        armed_until = programs[i + 1][0] if i + 1 < len(programs) else None
        # the EARLIEST cancel after the write kills the generation — min() so
        # the result is independent of the query's sort direction (desc safe)
        cancel = min((c for c in cancels if c > w), default=None)
        if cancel is not None:
            armed_until = cancel if armed_until is None else min(armed_until, cancel)
        fire = w.replace(hour=hh, minute=mm, second=0, microsecond=0)
        if fire <= w:
            fire += timedelta(days=1)
        while fire <= h1:
            if armed_until is not None and fire > armed_until:
                break
            entries.append((fire, "on"))
            fire += timedelta(days=1)
    entries.sort(key=lambda p: p[0])
    # walk the positive-evidence timeline → OFF runs (an ON without a prior
    # known OFF simply leaves the state unknown — no clip, no guess)
    windows, off_since = [], None
    for ts, state in entries:
        if state == "off":
            if off_since is None:
                off_since = ts
        elif off_since is not None:
            if ts > off_since:
                windows.append((off_since, ts))
            off_since = None
    if off_since is not None:
        windows.append((off_since, h1))
    out = []
    for a, b in windows:
        a2, b2 = max(a, h0), min(b, h1)
        if b2 > a2:
            out.append((a2, b2))
    return out


def _night_clips(sunset: datetime, sunrise: datetime, off_windows, samples,
                 min_clip_min: float, noise_a: float = GRID_NOISE_A) -> list[dict]:
    """One calendar night → its qualifying measurement clips.

    THE WINDOW IS THE ASTRONOMICAL NIGHT: every clip is cut to
    [max(off_window, sunset), min(off_window, sunrise)] — the load-profile
    measurement runs exclusively inside sunset → sunrise (the weather sun
    times), so no daytime sample ever enters a clip whatever the journal
    window says.

    With CURRENT evidence in the series the clip is the LOAD PROFILE of its
    window: the current curve classifies every minute (load / grid-on /
    charge), the measurement stops at the first sustained fall below 3 A
    (backdated — load_profile's MEAS_STOP_A rule), only the measured load
    segments integrate to Wh (U x I x t), and the clip carries the switch
    points — a manual grid-on inside the window therefore EXCLUDES its
    plateau time instead of silently diluting the reference (the `profile
    (label, not state)` gap closed by measurement).

    Without current evidence (legacy 3-tuple series) the clip keeps the
    counter method: boundary samples give the Ah delta, the clip's mean pack V
    converts it to Wh (segment Wh = ΔAh × V_mean).

    A clip is DISCARDED only when its MEASURED span is too short (the load
    path qualifies on `meas_min` — post-stop labels never pad a window), it
    has no usable evidence for its method, or (counter method) shows no
    discharge at all (ΔAh <= 0 — the pure-house-load premise is broken)."""
    clips = []
    for a, b in off_windows:
        s, e = max(a, sunset), min(b, sunrise)
        if e <= s:
            continue
        hours = (e - s).total_seconds() / 3600.0
        if hours * 60.0 < min_clip_min:
            continue
        before = after = None       # boundary counter samples (ts, Ah):
        inside_v = []                # last <= clip start / first >= clip end
        prof_rows = []               # (ts, v, i) of the clip's own curve
        for row in samples:
            ts, ah, v, i = row
            if s <= ts <= e:
                if v is not None:
                    inside_v.append(v)   # the clip's own voltage evidence
                if i is not None:
                    prof_rows.append((ts, v, i))
            if ah is None:
                continue
            if ts <= s:
                before = (ts, ah)
            elif after is None and ts >= e:
                after = (ts, ah)
        # --- the LOAD PROFILE path (current evidence present) --------------
        prof = load_profile(prof_rows, noise_a=noise_a) if prof_rows else None
        if prof is not None and prof["meas_min"] >= min_clip_min:
            clips.append({"start": s.isoformat(timespec="minutes"),
                          "end": e.isoformat(timespec="minutes"),
                          "wh": prof["wh"], "hours": prof["hours"],
                          "kind": "load",
                          "load_min": prof["load_min"],
                          "grid_on_min": prof["grid_on_min"],
                          "charge_min": prof["charge_min"],
                          "switches": prof["switches"]})
            continue
        # --- the counter path (no/insufficient curve evidence) -------------
        if before is None or after is None or after[0] <= before[0]:
            continue                 # boundary unknown → the clip proves nothing
        delta_ah = before[1] - after[1]
        if delta_ah <= 0 or not inside_v:
            continue
        v_mean = sum(inside_v) / len(inside_v)
        clip = {"start": s.isoformat(timespec="minutes"),
                "end": e.isoformat(timespec="minutes"),
                "wh": round(delta_ah * v_mean, 1),
                "hours": round(hours, 6)}
        if prof is not None:         # contamination disclosure for Gate2
            clip.update({"kind": "counter",
                         "grid_on_min": prof["grid_on_min"],
                         "load_min": prof["load_min"],
                         "charge_min": prof["charge_min"]})
        clips.append(clip)
    return clips


def _covers_night(sunset: datetime, sunrise: datetime, off_windows, tz) -> bool:
    """TIER1 classifier: does the KNOWN grid-OFF
    timeline cover the WHOLE astronomical night [sunset, sunrise] without a
    gap? Any gap = grid-ON or UNKNOWN state inside the night → not a whole
    off-grid night (grid-on learns nothing: the battery is isolated from the
    loads; unknown earns no claim). The measured current curve may still
    CORRECT this label downward (a manual switch-on the journal never saw →
    `full` = False in newest_reference); it is never raised without evidence."""
    segs = sorted((max(_aware(a, tz), sunset), min(_aware(b, tz), sunrise))
                  for a, b in off_windows)
    segs = [(a, b) for a, b in segs if b > a]
    if not segs:
        return False
    cur = sunset
    for a, b in segs:
        if a > cur:
            return False                      # gap = ON/unknown inside the night
        cur = max(cur, b)
        if cur >= sunrise:
            return True
    return cur >= sunrise


def newest_reference(nights, off_windows, samples, *, now=None,
                     min_clip_min: float = 30.0) -> dict | None:
    """THE HOURS-RANKED pick. `nights` =
    newest-first `(date, sunset, sunrise)` — one block at a time. The
    load-profile reference = the ASTRONOMICAL night (defined independently of
    the grid state) ∩ grid off, and the selection is ranked by the COVERED
    GRID-OFF HOURS (more covered hours = a more accurate load profile) —
    the whole off-grid night is just the max-hours case,
    NOT a separate class (the gapless notion is dissolved for the
    measurement; `full` stays a display disclosure only). Ties keep the
    NEWEST (nights come newest-first, the comparison is strictly greater).
    Running nights never qualify; None = nothing here (the caller walks the
    freshness window, then deeper, then holds the last value)."""
    if not nights or not off_windows:
        return None
    tz = off_windows[0][0].tzinfo
    norm = sorted((_norm_row(r, tz) for r in (samples or [])),
                  key=lambda r: r[0])
    now_a = _aware(now, tz) if now is not None else None
    best = None
    best_hours = -1.0
    for night_date, sunset, sunrise in nights:
        s0, r0 = _aware(sunset, tz), _aware(sunrise, tz)
        if now_a is not None and r0 > now_a:
            continue                          # still running → not POSSIBLE yet
        clips = _night_clips(s0, r0, off_windows, norm, min_clip_min)
        if not clips:
            continue                          # nothing measurable this night
        wh = round(sum(c["wh"] for c in clips), 1)
        hours = sum(c["hours"] for c in clips)
        if hours <= 0:
            continue
        nd = (night_date.date() if isinstance(night_date, datetime)
              else night_date)
        # a fully load-measured night = the load profile (U x I over the load
        # segments); any counter-method clip keeps the entry's honest "clip"
        # source (the gates decide which value the projection may use).
        all_load = all(c.get("kind") == "load" for c in clips)
        entry = {"night": nd.isoformat(),
                 "source": "load_profile" if all_load else "clip",
                 "clips": clips, "wh": wh, "wh_h": round(wh / hours, 1),
                 "min_clip_min": min_clip_min}
        full = _covers_night(s0, r0, off_windows, tz)     # display disclosure
        if all_load:
            load_min = sum(c.get("load_min", 0) for c in clips)
            grid_min = sum(c.get("grid_on_min", 0) for c in clips)
            charge_min = sum(c.get("charge_min", 0) for c in clips)
            total = load_min + grid_min + charge_min
            entry["zero_share"] = round(grid_min / total, 4) if total else 0.0
            entry["switches"] = [s for c in clips
                                 for s in c.get("switches", [])][:MAX_SWITCHES]
            # the journal label may claim gapless OFF while the CURVE saw the
            # grid carry part of the night — measurement beats the label.
            full = full and entry["zero_share"] <= FULL_GRID_ON_TOLERANCE
        entry["full"] = full
        if hours > best_hours:                # more grid-off hours = more accurate
            best, best_hours = entry, hours
    return best


def reference_load(*, sun_times_fn, events_fn, series_fn, now, tz: tzinfo,
                   n_nights: int = 7, min_clip_min: float = 30.0,
                   history_fn=None,
                   max_lookback_days: int = 365) -> dict | None:
    """THE THREE-TIER reference — always a RATE
    (Wh/h), consulted ONLY for the timer projection.

    Blocks of `n_nights` calendar nights, newest first: block0 = the
    FRESHNESS window (seven days, day7 inclusive — the +1
    edge date; its hours-ranked candidate wins there); deeper blocks = the
    SAME hours-ranking at ANY AGE (bounded by `max_lookback_days`), visited
    only when the window is empty. The switch acts are
    fetched FIRST per block — a span without a single `switch_off` seed cannot
    produce any window, so its sun/counter consults are skipped (the deep walk
    stays cheap); sun times are memoized per evaluation (astronomy is constant
    per date). NOTHING found in the whole walk → tier3: `history_fn()` = the
    newest journaled clip reference, returned as `source: "held"` until new
    data arrives (the value wanders — every fresh measurement replaces it).
    None only without history_fn/any history — the caller keeps the old
    median method (the `median_fallback` audit marker)."""
    now_a = _aware(now, tz)
    step = max(1, int(n_nights))
    # +1 = the window EDGE date: the night whose SUNSET sits exactly
    # `n_nights` days back must still be evaluated — day 7 is INCLUSIVE in
    # the seven-day rule and the currently-RUNNING night eats one slot
    # otherwise (else the day-7 full night falls just outside the block
    # and a shorter night wins).
    total = max(int(n_nights), int(max_lookback_days)) + 1
    _sun_memo: dict = {}

    def _sun(d):
        if d not in _sun_memo:
            _sun_memo[d] = sun_times_fn(d)
        return _sun_memo[d]

    block_start, block_no = 0, 0
    while block_start < total:
        is_first = (block_no == 0)
        count = (step + 1) if is_first else step
        block_no += 1
        dates = [now_a.date() - timedelta(days=i)
                 for i in range(block_start,
                                min(block_start + count, total))]
        block_start += count
        if not dates:
            break
        # acts first (one bounded query): no switch_off in the span → no
        # window can exist there — skip the sun/counter consults entirely
        probe_start = (datetime(min(dates).year, min(dates).month, min(dates).day)
                       - timedelta(hours=40))
        try:
            events = events_fn(_aware(probe_start, tz))
        except Exception:                     # noqa: BLE001 — consult-side rule
            events = []
        if not any((e.get("action") or {}).get("type") == "switch_off"
                   for e in events if isinstance(e, dict)):
            continue                          # no OFF seed → nothing measurable here
        nights = []
        for d in dates:
            try:
                s_rise, s_set = _sun(d)
                n_rise, _ = _sun(d + timedelta(days=1))
            except Exception:                 # noqa: BLE001
                continue
            if s_set is None or n_rise is None:
                continue                      # weather unknown → no window
            sunset, sunrise = _aware(s_set, tz), _aware(n_rise, tz)
            if sunrise <= sunset:
                continue
            nights.append((d, sunset, sunrise))
        if not nights:
            continue                          # a sunless block must not hide older ones
        horizon_start = min(n[1] for n in nights) - timedelta(hours=36)
        try:
            series = series_fn(min(n[1] for n in nights), now_a)
        except Exception:                     # noqa: BLE001
            series = []
        offs = grid_off_windows(events, horizon_start, now_a, tz)
        ref = newest_reference(nights, offs, series, now=now_a,
                               min_clip_min=min_clip_min)
        if ref is not None:
            return ref
    # --- tier3: HOLD the last journaled clip value until new data arrives ---
    if history_fn is None:
        return None
    try:
        hist = history_fn() or []
    except Exception:                         # noqa: BLE001 — consult-side rule
        return None
    for ev in hist:
        if not isinstance(ev, dict):
            continue
        inputs = ev.get("inputs") or {}
        if str(inputs.get("source")) in ("clip", "load_profile") \
                and isinstance(inputs.get("night"), str) \
                and isinstance(inputs.get("wh_h"), (int, float)) \
                and inputs.get("wh_h", 0) > 0:
            held = dict(inputs)
            held["source"] = "held"
            held["held_ts"] = ev.get("ts")
            return held
    return None


def audit_inputs(ref: dict | None) -> dict:
    """The `reference_load` event inputs: the night
    date, every clip window with its Wh and hours, the resulting Wh/h and the
    source — `median_fallback` whenever no reference exists (the caller then
    keeps the old median method)."""
    if not isinstance(ref, dict):
        return {"source": "median_fallback"}
    out = {"source": ref.get("source") or "none", "night": ref.get("night"),
           "clips": ref.get("clips") or [], "wh": ref.get("wh"),
           "wh_h": ref.get("wh_h"), "min_clip_min": ref.get("min_clip_min")}
    if ref.get("full"):                       # tier1 disclosure (partial = absent)
        out["full"] = True
    if ref.get("held_ts"):                    # tier3 provenance (the held event)
        out["held_ts"] = ref["held_ts"]
    if isinstance(ref.get("zero_share"), (int, float)):
        # grid-on share of the astronomical window (curve measurement)
        out["zero_share"] = ref["zero_share"]
    if ref.get("switches"):
        out["switches"] = ref["switches"]     # actor switch points from the curve
    return out


def gate_reference(ref, *, reading=None, v_used=None, history=None, cfg=None):
    """The two reference GATES for the crossing projection — the safety net
    BEHIND the load profile. Returns `(wh_h, gate)`:

    * `wh_h` = the effective rate (Wh/h) the projection must use — the
      reference's own value when it passes both gates, else the BMS LIVE
      power draw (`|I| x V`, the same anchor as `available`, so comparing the
      two rates IS comparing the two prognoses: reference crossing vs the BMS
      until-empty = remaining Ah ÷ current A), else honest `None` when the
      reference is unusable and no live draw exists (caller keeps the
      median/conservative path — never a guessed number);
    * `gate` = `None` when the reference stands, else the disclosure dict
      `{"reasons": [...], "reference_wh_h": ..., "bms_wh_h": ...}` (audited
      with the decision).

    Legs (all POLICY thresholds from config, tunable):
    * Gate2a band — a night measurement outside the night-load band
      (120–170 Wh/h) is a contaminated window, never a quiet night;
    * Gate2b grid-on — a counter-method window that ran longer than
      `reference_max_zero_share_pct` on grid measured NO house load;
    * Gate2c history — the reference deviates more than
      `reference_history_rel_pct` from the median of the HISTORICAL
      reference values (the current night's own morning evaluation excluded);
    * Gate1 plausibility — the reference-based prognosis diverges more than
      `bms_prognosis_rel_pct` from the BMS until-empty prognosis.

    SAFETY DIRECTION: on doubt the BMS live value wins."""
    if not isinstance(ref, dict):
        return None, None
    wh_h = ref.get("wh_h")
    if not isinstance(wh_h, (int, float)) or wh_h <= 0:
        return None, None
    wh_h = float(wh_h)
    if cfg is None:                    # no config = no policy thresholds → no
        return wh_h, None              # gate decision (the reference stands)
    reasons: list[str] = []
    # --- Gate2a: the night-load band --------------------------------------
    if not (cfg.reference_min_wh_h <= wh_h <= cfg.reference_max_wh_h):
        reasons.append(
            f"reference {wh_h:.1f} Wh/h outside the "
            f"{cfg.reference_min_wh_h:.0f}-{cfg.reference_max_wh_h:.0f} "
            f"Wh/h night-load band")
    # --- Gate2b: grid-on contamination of the measuring window ------------
    zs = ref.get("zero_share")
    if (ref.get("source") == "clip" and isinstance(zs, (int, float))
            and zs * 100.0 > cfg.reference_max_zero_share_pct):
        reasons.append(f"reference window is {zs * 100:.0f}% grid-on "
                       f"(contaminated, no house load measured)")
    # --- Gate2c: deviation from the historical reference values -----------
    hist = [float(e["inputs"]["wh_h"])
            for e in (history or [])
            if isinstance(e, dict) and isinstance(e.get("inputs"), dict)
            and isinstance(e["inputs"].get("wh_h"), (int, float))
            and e["inputs"]["wh_h"] > 0
            and str(e["inputs"].get("night")) != str(ref.get("night"))]
    if hist:
        med = float(statistics.median(hist))
        if med > 0:
            rel = abs(wh_h - med) / med * 100.0
            if rel > cfg.reference_history_rel_pct:
                reasons.append(
                    f"reference deviates {rel:.0f}% from the historical "
                    f"median {med:.1f} Wh/h")
    # --- Gate1: BMS plausibility of the reference-based prognosis ---------
    power = None
    if (reading is not None and reading.charge_a is not None
            and isinstance(v_used, (int, float)) and v_used > 0):
        draw = abs(float(reading.charge_a))
        if draw >= BMS_GATE_MIN_DRAW_A:
            power = draw * float(v_used)
    if power:
        rel = abs(wh_h - power) / power * 100.0
        if rel > cfg.bms_prognosis_rel_pct:
            reasons.append(
                f"reference prognosis deviates {rel:.0f}% from the BMS "
                f"until-empty draw ({power:.0f} Wh/h)")
    if not reasons:
        return wh_h, None
    gate = {"reasons": reasons,
            "reference_wh_h": round(wh_h, 1),
            "bms_wh_h": round(power, 1) if power else None}
    if power:
        return power, gate              # on doubt the BMS live value wins
    return None, gate                   # rejected, no BMS value → honest None
