"""Set-once + single write point for the night's grid-ON program.

Contract under test:

* SINGLE WRITE POINT — the eve programs the night's grid-ON timer exactly
  once, at TIMER_SET_AT (21:00). Earlier eve ticks evaluate and push the
  other verdicts but never touch the device program (their timer decision
  defers, audited once).
* SET-ONCE — once ANY enabled grid-ON program exists on the device —
  written by this addon earlier, or programmed MANUALLY on the device —
  every later eve/night run leaves it untouched (no reprogram, audited as
  `program exists, reprogramming skipped` where a rewrite would have run).
* The armed-state source is the DEVICE inventory read (the only source
  that sees manual device programs); the addon journal only ever sees its
  own writes.
"""
from datetime import datetime

from gridguard.config import load_config
from gridguard.main import AppState, tick
from gridguard.planner import build_on_timer

from test_main_tick import AH400, GOOD, NEED300, PACK_V, V400, D, FakeDeps

# the production schedule: the write point sits at 21:00 (owner rule);
# GOOD (test world) carries TIMER_SET_AT=00:00 = the gate always open, so
# the legacy suite keeps its pre-schedule behavior.
SETCFG = load_config({**GOOD, "TIMER_SET_AT": "21:00"})

REF = {"night": "2026-10-17", "source": "load_profile", "wh_h": 158.4,
       "wh": 1259.6, "clips": [], "min_clip_min": 30.0}


def _manual_0100():
    """The OWNER's manual device program (grid-ON at 01:00) — written on the
    device itself, never through the addon: exactly the incident program."""
    return build_on_timer(datetime(2026, 10, 19, 1, 0), SETCFG.tz)


def _on_programs(deps):
    return [t for t in deps.inventory_timers
            if (t.get("do") or {}).get("switch") == "on"
            and t.get("enabled", 1) != 0]


class DeviceDeps(FakeDeps):
    """FakeDeps that models the DEVICE: a successful apply_plan actually arms
    the inventory (write + read-back like RealDeps), and the cluster outlook
    copy serves the per-day timer floors the night phase requires."""

    def apply_plan(self, plan):
        ok = super().apply_plan(plan)
        if ok:
            for kind, data in plan.actions:
                if kind == "failsafe_timer":
                    self.inventory_timers = [
                        t for t in self.inventory_timers
                        if (t.get("do") or {}).get("switch") != "on"]
                    self.inventory_timers.append(dict(data["timer"]))
                    data["armed_local"] = data["at_local"]
        return ok

    def outlook_days(self):
        return ([{"date": d, "weather_code": 3,
                  "radiation_sum_j": 20_000_000.0}
                 for d in ("2026-10-18", "2026-10-19", "2026-10-20")],
                "2026-10-18T21:00:00+01:00")


def _deps(**kw):
    kw.setdefault("min_v", V400)
    kw.setdefault("remaining_ah", AH400)
    kw.setdefault("switch", "off")
    kw.setdefault("buckets", list(NEED300))
    kw.setdefault("ref", dict(REF))
    return DeviceDeps(**kw)


def _skips(deps):
    return [f for e, f in deps.audits if e == "night_resolve"
            and f.get("result") == "skipped"]


# ---------------------------------------------------------------------------
# 1) THE INCIDENT (2026-11-27 morning): the owner's manual 01:00 program
#    survives every eve/night run — nothing reprograms it.
# ---------------------------------------------------------------------------
def test_incident_manual_0100_program_survives_all_eve_and_night_runs():
    st, deps = AppState(), _deps(inventory_timers=[_manual_0100()])
    st.morning_done = True
    for t in (D(20, 5), D(20, 45), D(21, 0), D(21, 30), D(21, 57),
              D(22, 5), D(22, 35)):
        tick(SETCFG, st, deps, t)
    # blackout-recovery NIGHT tick pre-dawn (contact returned, phase NIGHT)
    tick(SETCFG, st, deps, datetime(2026, 10, 19, 2, 0))
    # ZERO writes all night — the manual program is untouched
    assert deps.plan_seen == []
    assert [t["atLocal"] for t in _on_programs(deps)] == ["0 1 * * *"]
    # the night phase WOULD have rewritten it (crossing far from 01:00) —
    # set-once skips the reprogram and says so in the trail
    skips = _skips(deps)
    assert skips, "the night phase must disclose its skipped reprogram"
    assert all(f["inputs"].get("reason") == "program exists, "
               "reprogramming skipped" for f in skips)
    assert all(f["inputs"].get("old_fire") == "01:00" for f in skips)
    # the eve acknowledged the standing program instead of rewriting it
    assert any(e == "eve_snapshot_kept" for e, _ in deps.audits)


# ---------------------------------------------------------------------------
# 2) SINGLE WRITE POINT: no program yet -> the eve writes EXACTLY once, at
#    21:00; every earlier and every later run leaves the program unchanged.
# ---------------------------------------------------------------------------
def test_the_night_program_is_written_exactly_once_at_the_write_point():
    st, deps = AppState(), _deps()
    st.morning_done = True
    for t in (D(20, 5), D(20, 35), D(20, 55)):              # before 21:00
        tick(SETCFG, st, deps, t)
        assert deps.plan_seen == [], "no timer write before the write point"
    # the deferral is visible ONCE in the trail (no per-tick dust) …
    deferred = [f for e, f in deps.audits if e == "timer_write_deferred"]
    assert len(deferred) == 1
    assert deferred[0]["inputs"]["write_at"] == "21:00"
    # … while the evaluation keeps running on the ESTABLISHED reference value
    nights = [f for e, f in deps.audits if e == "night_need"]
    assert len(nights) == 3
    assert all(n["inputs"]["load_wh_h"] == 158.4 for n in nights)
    tick(SETCFG, st, deps, D(21, 0))                          # THE write
    assert len(deps.plan_seen) == 1
    assert deps.plan_seen[0][0] == "failsafe_timer"
    written = [t["atLocal"] for t in _on_programs(deps)]
    assert len(written) == 1
    # every later run keeps THAT program byte-identical
    for t in (D(21, 30), D(21, 57), D(22, 5), D(22, 35)):
        tick(SETCFG, st, deps, t)
    assert len(deps.plan_seen) == 1, "exactly one write for the whole night"
    assert [t["atLocal"] for t in _on_programs(deps)] == written
    assert _on_programs(deps)[0].get("enabled") == 1
    # the night phase evaluated its rewrite and disclosed the set-once skip
    assert _skips(deps), "night_resolve must disclose the skipped reprogram"


# ---------------------------------------------------------------------------
# 3) SET-ONCE BEATS THE TIME POINT: a manual program set BEFORE 21:00 also
#    blocks the 21:00 run — the write point never overrides an armed program.
# ---------------------------------------------------------------------------
def test_manual_program_before_the_write_point_blocks_the_2100_write():
    st, deps = AppState(), _deps(inventory_timers=[_manual_0100()])
    st.morning_done = True
    tick(SETCFG, st, deps, D(20, 30))          # before the write point
    assert deps.plan_seen == []
    assert any(e == "timer_write_deferred" for e, _ in deps.audits)
    tick(SETCFG, st, deps, D(21, 0))           # the write point itself
    assert deps.plan_seen == [], "set-once wins over the write point"
    assert [t["atLocal"] for t in _on_programs(deps)] == ["0 1 * * *"]
    assert any(e == "eve_snapshot_kept" for e, _ in deps.audits)


# ---------------------------------------------------------------------------
# 4) The schedule knob: TIMER_SET_AT defaults to the owner's 21:00.
# ---------------------------------------------------------------------------
def test_timer_set_at_defaults_to_2100_and_is_overridable():
    base = {k: v for k, v in GOOD.items() if k != "TIMER_SET_AT"}
    default = load_config(base).timer_set_at
    assert (default.hour, default.minute) == (21, 0)
    over = load_config({**base, "TIMER_SET_AT": "21:45"}).timer_set_at
    assert (over.hour, over.minute) == (21, 45)
