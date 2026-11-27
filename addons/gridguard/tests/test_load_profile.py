"""Load-profile extraction (U x I over the astronomical night) + the two
reference gates.

Three roles are kept strictly apart (contract):

* the CURRENT curve alone = the switch-point detector (transitions between
  real battery load and the ~0-A plateau = grid carries, INCLUDING manual
  switch-ons the journal never saw);
* the LOAD profile = power P(t) = U(t) x I(t) integrated over time -> Wh;
  the Wh/h rate is derived from it (Wh / load hours) for the eve projection;
* the GATES (Gate1 BMS plausibility, Gate2 reference sanity) sit BEHIND the
  profile as the safety net: on doubt the BMS live value wins.
"""
from datetime import date, datetime, timedelta
from zoneinfo import ZoneInfo
import importlib.util
import pathlib

import pytest

from gridguard.bms import BmsReading

try:
    from gridguard.reference import load_profile, newest_reference
    EXTRACT_MISSING = ""
except ImportError as e:                       # pragma: no cover - RED guard
    EXTRACT_MISSING = str(e)
    newest_reference = load_profile = None

try:
    from gridguard.reference import gate_reference
    GATE_MISSING = ""
except ImportError as e:                       # pragma: no cover - RED guard
    GATE_MISSING = str(e)
    gate_reference = None

from test_main_tick import D, FakeDeps, AppState, cfg, tick

TZ = ZoneInfo("Europe/Madrid")

_FIX = pathlib.Path(__file__).parent / "fixtures" / "night_series_20261125.py"
_spec = importlib.util.spec_from_file_location("night_series_20261125", _FIX)
_mod = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(_mod)
ROWS, START_UTC = _mod.ROWS, _mod.START_UTC


def _need_extract():
    assert not EXTRACT_MISSING, f"gridguard.reference newest_reference missing: {EXTRACT_MISSING}"


def _need_gate():
    assert not GATE_MISSING, f"gridguard.reference gate_reference missing: {GATE_MISSING}"


def _grid_on_night_world():
    """The real grid-on night as the reference model sees it: astronomical
    bounds from the weather client, the journal's BLIND off-window (no ok-act
    for the manual switch), the per-minute BMS series incl. current."""
    sunset = datetime(2026, 11, 25, 18, 2, tzinfo=TZ)
    sunrise = datetime(2026, 11, 26, 8, 5, tzinfo=TZ)
    nights = [(date(2026, 11, 25), sunset, sunrise)]
    offs = [(datetime(2026, 11, 25, 9, 41, tzinfo=TZ),      # morning release
             datetime(2026, 11, 26, 9, 14, tzinfo=TZ))]     # next morning off
    start = datetime.fromisoformat(START_UTC)
    samples = [(start + timedelta(minutes=k), ah, v, i)
               for k, (v, i, ah) in enumerate(ROWS)]
    now = datetime(2026, 11, 26, 9, 0, tzinfo=TZ)           # after sunrise
    return nights, offs, samples, now


# ---------------------------------------------------------------------------
# 1) The grid-on night: the manual grid-ON plateau must be recognized as
#    GRID and excluded from the reference (log case 02:03 -> 08:05 local).
# ---------------------------------------------------------------------------
def test_load_profile_excludes_the_manual_grid_on_plateau():
    _need_extract()
    nights, offs, samples, now = _grid_on_night_world()
    ref = newest_reference(nights, offs, samples, now=now, min_clip_min=30.0)
    assert ref is not None, "the night has a real load to measure"
    # the profile = integrated POWER (U x I) over the load segments only
    assert ref["source"] == "load_profile"
    assert ref["wh"] == pytest.approx(1259.6, abs=0.5)      # the known clip truth
    assert ref["wh_h"] == pytest.approx(158.4, abs=0.5)     # Wh / load hours
    assert 120.0 <= ref["wh_h"] <= 170.0                    # night-load band
    # the journal claimed gapless OFF ("full") — the CURVE knows better:
    # 6.05 h of the14.05 h astronomical night ran on grid (manual switch)
    assert ref["full"] is False
    assert ref["zero_share"] == pytest.approx(363 / 844, abs=0.02)
    # the manual switch moment is readable from the current curve
    # (load -> non-load transition at 01:59 local = 00:59 UTC)
    switches = ref.get("switches") or []
    assert switches, "the curve must expose the switch points"
    first = switches[0]
    assert first["from"] == "load" and first["to"] != "load"
    assert str(first["at"]).startswith("2026-11-26T01:59")   # local wall clock


# ---------------------------------------------------------------------------
# 2) Wh integration = U x I x t (never Ah-based); the plateau contributes 0.
# ---------------------------------------------------------------------------
def test_wh_integration_is_power_times_time_and_ignores_the_grid_plateau():
    _need_extract()
    sunset = datetime(2026, 11, 20, 18, 0, tzinfo=TZ)
    sunrise = datetime(2026, 11, 21, 7, 0, tzinfo=TZ)
    nights = [(date(2026, 11, 20), sunset, sunrise)]
    offs = [(sunset - timedelta(hours=8), sunrise + timedelta(hours=1))]
    rows = []
    # 60 min discharge at 13.0 V / -10 A -> 130.0 Wh exactly
    for k in range(60):
        rows.append((sunset + timedelta(minutes=k), 50.0 - 0.1 * k, 13.0, -10.0))
    # 720 min grid-on plateau (0 A): the battery carries NOTHING
    for k in range(60, 780):
        rows.append((sunset + timedelta(minutes=k), 44.0, 13.0, 0.0))
    rows.append((sunrise, 44.0, 13.0, 0.0))                 # boundary sample
    ref = newest_reference(nights, offs, rows,
                           now=sunrise + timedelta(hours=2), min_clip_min=30.0)
    assert ref is not None
    assert ref["wh"] == pytest.approx(130.0)                # U x I x t
    assert ref["wh_h"] == pytest.approx(130.0)              # 1 load hour
    assert ref["zero_share"] == pytest.approx(721 / 781, abs=0.01)
    assert ref["full"] is False


# ---------------------------------------------------------------------------
# 3) The current curve alone = switch-point detector (manual interventions).
# ---------------------------------------------------------------------------
def test_switch_points_are_read_from_the_current_curve():
    _need_extract()
    sunset = datetime(2026, 11, 20, 18, 0, tzinfo=TZ)
    sunrise = datetime(2026, 11, 20, 20, 0, tzinfo=TZ)
    nights = [(date(2026, 11, 20), sunset, sunrise)]
    offs = [(sunset - timedelta(hours=8), sunrise + timedelta(hours=1))]
    rows = []
    for k in range(121):                     # one sample per minute
        ts = sunset + timedelta(minutes=k)
        if k < 30 or 60 <= k < 90:
            rows.append((ts, 50.0 - 0.1 * k, 13.0, -10.0))   # battery carries
        else:
            rows.append((ts, 47.0, 13.0, 0.0))               # grid carries
    ref = newest_reference(nights, offs, rows,
                           now=sunrise + timedelta(hours=2), min_clip_min=30.0)
    assert ref is not None
    sw = ref.get("switches") or []
    kinds = [(str(s["at"]), s["from"], s["to"]) for s in sw]
    # load -> grid ON at 18:30, grid OFF again at 19:00 (manual round trip)
    assert ("load", "grid_on") in [(f, t) for _, f, t in kinds]
    assert ("grid_on", "load") in [(f, t) for _, f, t in kinds]
    on_at = [a for a, f, t in kinds if (f, t) == ("load", "grid_on")]
    off_at = [a for a, f, t in kinds if (f, t) == ("grid_on", "load")]
    assert on_at[0].startswith("2026-11-20T18:30")
    assert off_at[0].startswith("2026-11-20T19:00")


# ---------------------------------------------------------------------------
# Gate helpers — the reference reading: 58.4 Ah, -12.49 A, 13.06 V.
# ---------------------------------------------------------------------------
def _reading(charge, remain=58.4, v=13.06, soc=26.0):
    return BmsReading("t", 3.235, 3.242, charge, soc, remain, v, full_ah=222.0)


CONTAMINATED_REF = {"night": "2026-11-25", "source": "clip", "wh_h": 44.2,
                     "wh": 620.6, "min_clip_min": 30.0,
                     "clips": [{"start": "2026-11-25T18:02+01:00",
                                "end": "2026-11-26T08:05+01:00",
                                "wh": 620.6, "hours": 14.05}]}


# ---------------------------------------------------------------------------
# Gate1 — BMS plausibility: the reference-based prognosis vs the BMS
# until-empty (remaining Ah / current A). Large difference -> BMS wins.
# ---------------------------------------------------------------------------
def test_gate1_reference_crossing_diverging_from_the_bms_eta_uses_the_bms_draw():
    _need_gate()
    # in band and no history, but the prognosis diverges from the live draw
    ref = {"night": "2026-11-24", "source": "clip", "wh_h": 165.0,
           "wh": 1200.0, "clips": [], "min_clip_min": 30.0}
    wh_h, gate = gate_reference(ref, reading=_reading(-8.0), v_used=13.06,
                                history=None, cfg=cfg)
    assert wh_h == pytest.approx(8.0 * 13.06)               # the BMS live draw
    assert gate and any("until-empty" in r for r in gate["reasons"])


# ---------------------------------------------------------------------------
# Gate2 — reference sanity: outside the night-load band / contaminated by
# grid-on time / deviating from the historical references -> discard to BMS.
# ---------------------------------------------------------------------------
def test_gate2_reference_outside_the_night_load_band_is_discarded_to_the_bms():
    _need_gate()
    wh_h, gate = gate_reference(dict(CONTAMINATED_REF), reading=_reading(-12.49),
                                v_used=13.06, history=None, cfg=cfg)
    assert wh_h == pytest.approx(12.49 * 13.06)             # BMS wins
    assert gate and any("band" in r for r in gate["reasons"])


def test_gate2_grid_on_contaminated_window_is_discarded_to_the_bms():
    _need_gate()
    # in band, but 43 % of the astronomical night ran on grid (the window as
    # the counter method measured it)
    ref = {"night": "2026-11-25", "source": "clip", "wh_h": 150.0,
           "wh": 900.0, "zero_share": 0.43, "clips": [], "min_clip_min": 30.0}
    wh_h, gate = gate_reference(ref, reading=_reading(-12.49), v_used=13.06,
                                history=None, cfg=cfg)
    assert wh_h == pytest.approx(12.49 * 13.06)
    assert gate and any("grid-on" in r for r in gate["reasons"])


def test_gate2_reference_deviating_from_the_history_is_discarded_to_the_bms():
    _need_gate()
    ref = {"night": "2026-11-25", "source": "load_profile", "wh_h": 170.0,
           "wh": 1300.0, "clips": [], "min_clip_min": 30.0}
    history = [{"inputs": {"night": "2026-11-24", "wh_h": 120.0}},
               {"inputs": {"night": "2026-11-23", "wh_h": 122.0}}]
    wh_h, gate = gate_reference(ref, reading=_reading(-10.0), v_used=13.06,
                                history=history, cfg=cfg)
    assert wh_h == pytest.approx(10.0 * 13.06)
    assert gate and any("historical median" in r for r in gate["reasons"])


def test_gate2_history_excludes_the_current_nights_own_evaluation():
    _need_gate()
    ref = {"night": "2026-11-25", "source": "load_profile", "wh_h": 150.0,
           "wh": 1200.0, "clips": [], "min_clip_min": 30.0}
    # only the current night's own morning evaluation is in the journal
    history = [{"inputs": {"night": "2026-11-25", "wh_h": 150.0}}]
    wh_h, gate = gate_reference(ref, reading=_reading(-10.0), v_used=13.06,
                                history=history, cfg=cfg)
    assert gate is None                                    # nothing to compare
    assert wh_h == pytest.approx(150.0)                    # the reference stands


def test_gate_keeps_a_reference_that_agrees_with_bms_and_history():
    _need_gate()
    ref = {"night": "2026-11-25", "source": "load_profile", "wh_h": 158.4,
           "wh": 1259.6, "clips": [], "min_clip_min": 30.0}
    history = [{"inputs": {"night": "2026-11-24", "wh_h": 152.6}},
               {"inputs": {"night": "2026-11-23", "wh_h": 155.0}}]
    wh_h, gate = gate_reference(ref, reading=_reading(-12.49), v_used=13.06,
                                history=history, cfg=cfg)
    assert gate is None
    assert wh_h == pytest.approx(158.4)


def test_gate_rejects_a_contaminated_reference_even_without_a_bms_draw():
    _need_gate()
    wh_h, gate = gate_reference(dict(CONTAMINATED_REF), reading=_reading(None),
                                v_used=13.06, history=None, cfg=cfg)
    assert wh_h is None                                    # honest, no guess
    assert gate and gate["reasons"]


# ---------------------------------------------------------------------------
# The eve consult with a contaminated reference on file: pack 26 % /
# 58.4 Ah, draw -12.49 A -> the grid-ON return must be programmed at the
# BMS until-empty (~00:41 local), NEVER the carries claim.
# ---------------------------------------------------------------------------
def test_eve_programs_the_bms_crossing_not_the_carries_claim():
    # REFCFG = the live host .env shape (SAFETY_FACTOR 1.0 — the live pin);
    # with the test-default 1.2 the crossing lands earlier, same behavior.
    from test_reference_model import REFCFG
    st, deps = AppState(), FakeDeps(
        min_v=3.235, charge=-12.49, remaining_ah=58.4, soc_pct=26.0,
        pack_v=13.06, v_avg=13.06, switch="off", ref=dict(CONTAMINATED_REF))
    tick(REFCFG, st, deps, D(20, 0))
    assert deps.plan_seen, "the eve must decide with a program"
    lead, actions = deps.plan_seen[0]
    assert lead == "failsafe_timer"                         # NOT "none"/carries
    fire = actions[-1][1]["fire_str"]
    assert "00:38" <= fire <= "00:43", f"fire {fire} must be the BMS ETA ~00:41"
    # the crossing actually used the BMS live draw (audited)
    night = [f for e, f in deps.audits if e == "night_need"][-1]["inputs"]
    assert night["crossing_rate_wh_h"] == pytest.approx(12.49 * 13.06, rel=1e-3)
    assert night.get("gate"), "the gate decision must be disclosed"
    # and no "battery carries" claim anywhere
    assert not any("trägt" in str(t) for _, t in deps.pushes)


# ---------------------------------------------------------------------------
# The overnight re-estimation must apply the same gates — and, set-once,
# never reprogram: the contaminated reference is judged (the skipped rewrite
# discloses the gated rate) while the armed program stands untouched.
# ---------------------------------------------------------------------------
def test_night_resolve_gates_the_reference_but_never_reprograms():
    from test_reference_model import REFCFG, NightDeps, _at, _night_audit
    ref = dict(CONTAMINATED_REF)
    ref["zero_share"] = 0.43
    deps = NightDeps(ref=ref, remaining_ah=33.2, pack_v=13.011, v_avg=13.011,
                     charge=-12.49)
    st = AppState()
    st.night_over = True
    tick(REFCFG, st, deps, _at(29, 22, 30))
    assert deps.applied == []                     # set-once: never reprograms
    audit = _night_audit(deps)
    assert audit and audit[0]["result"] == "skipped"
    assert audit[0]["inputs"]["reason"] == \
        "program exists, reprogramming skipped"
    assert audit[0]["inputs"]["old_fire"] == "04:14"
    # the gate still judged the reference (on doubt the BMS draw wins)
    assert audit[0]["inputs"]["load_wh_h"] == pytest.approx(
        12.49 * 13.011, rel=1e-3)
    assert audit[0]["inputs"].get("gate")


# ---------------------------------------------------------------------------
# MEASUREMENT-END RULE (owner): the off-grid load measurement runs only
# while the battery carries the load; when the current falls below 3 A and
# STAYS there for a minute, the measurement ends AT the falling sample
# (backdated — not at the confirmation minute). The plateau itself never
# integrates and the measurement NEVER resumes. The 0.6-A label threshold
# (classify_current, the night_buckets mirror) stays a pure CLASSIFIER —
# the two thresholds are separate rules and are tested separately below.
# ---------------------------------------------------------------------------
def test_load_measurement_ends_at_the_falling_sample_and_never_resumes():
    _need_extract()
    sunset = datetime(2026, 11, 20, 18, 0, tzinfo=TZ)
    rows = []
    for k in range(30):                       # 30 min carrying at13 V / -10 A
        rows.append((sunset + timedelta(minutes=k), 13.0, -10.0))
    rows.append((sunset + timedelta(minutes=30), 13.0, -2.0))   # the FALL (<3 A)
    rows.append((sunset + timedelta(minutes=31), 13.0, -1.0))   # +1 min → confirmed
    for k in range(32, 60):                   # the load returns — AFTER the end
        rows.append((sunset + timedelta(minutes=k), 13.0, -10.0))
    prof = load_profile(rows)
    assert prof is not None
    # the stop is stamped at the FALLING sample, backdated
    assert prof["meas_end"] == (sunset + timedelta(minutes=30)).isoformat(
        timespec="minutes")
    # only the 30 minutes before the fall integrate: 30 x 13 V x 10 A / 60
    assert prof["wh"] == pytest.approx(65.0, abs=0.01)
    assert prof["hours"] == pytest.approx(0.5, abs=1e-6)
    assert prof["meas_min"] == 30
    # the LABELS keep running over the whole window (0.6-A classifier)
    assert prof["load_min"] == 60


def test_load_measurement_runs_exclusively_inside_the_astronomical_night():
    _need_extract()
    sunset = datetime(2026, 11, 20, 18, 0, tzinfo=TZ)
    sunrise = datetime(2026, 11, 21, 7, 0, tzinfo=TZ)
    nights = [(date(2026, 11, 20), sunset, sunrise)]
    offs = [(sunset - timedelta(hours=8),      # the journal window is WIDER
             sunrise + timedelta(hours=2))]    # than the night — the
    rows = []                                  # astronomical bounds decide
    for k in range(40, 0, -1):                 # daytime discharge BEFORE sunset
        rows.append((sunset - timedelta(minutes=k), 50.0, 13.0, -10.0))
    for k in range(60):                        # the in-night measurement
        rows.append((sunset + timedelta(minutes=k), 50.0, 13.0, -10.0))
    for k in range(1, 41):                     # daytime discharge AFTER sunrise
        rows.append((sunrise + timedelta(minutes=k), 50.0, 13.0, -10.0))
    ref = newest_reference(nights, offs, rows,
                           now=sunrise + timedelta(hours=2), min_clip_min=30.0)
    assert ref is not None
    clip = ref["clips"][0]
    # the clip window is EXACTLY sunset → sunrise
    assert clip["start"] == sunset.isoformat(timespec="minutes")
    assert clip["end"] == sunrise.isoformat(timespec="minutes")
    # only the 60 in-night minutes measure: 60 x 13 V x 10 A / 60 = 130 Wh
    # (the 80 daytime discharge minutes never enter the profile)
    assert ref["wh"] == pytest.approx(130.0, abs=0.01)


def test_label_threshold_and_measurement_stop_threshold_are_separate():
    """The0.6-A LABEL and the 3-A MEASUREMENT-STOP are distinct rules: a
    single below-3-A minute still labels 'load' (classifier) and stays part
    of the running measurement (negative current = against the load) — only
    a SUSTAINED minute below 3 A ends the measurement."""
    _need_extract()
    sunset = datetime(2026, 11, 20, 18, 0, tzinfo=TZ)
    rows = []
    for k in range(30):
        rows.append((sunset + timedelta(minutes=k), 13.0, -10.0))
    rows.append((sunset + timedelta(minutes=30), 13.0, -2.0))   # ONE minute <3 A
    for k in range(31, 61):
        rows.append((sunset + timedelta(minutes=k), 13.0, -10.0))
    prof = load_profile(rows)
    assert prof["load_min"] == 61             # the0.6-A label counts it as load
    assert prof["meas_end"] is None           # the3-A stop needs the sustained minute
    assert prof["meas_min"] == 61             # … so the measurement keeps running
    # the negative minute IS part of the running measurement:
    # 60 min x13 V x10 A + 1 min x13 V x2 A (wh is stored at 0.1 Wh)
    assert prof["wh"] == pytest.approx(
        60 * 13.0 * 10.0 / 60.0 + 13.0 * 2.0 / 60.0, abs=0.05)
