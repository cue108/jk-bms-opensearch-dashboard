"""Restart seed for the reach-transition latch: the reach_blocked /
reach_restored announcements are edge-triggered on the IN-MEMORY latch, while
the web payload renders the actor-reachable line from the NEWEST reach event
in the cluster. A restart mid-outage resets the latch to False, so the
restoration edge never fires, the cluster trail stays on reach_blocked and the
page shows 'not reachable' all day while the actor works. Same hole class as
restore_reserve_tier — same seam: reload the durable trail before the first
tick."""
from pathlib import Path

from gridguard.bms import BmsSource
from gridguard.main import AppState, restore_reach_latch


def _deps(event):
    class D:
        def latest_reach_event(self):
            return None if event is None else {"ts": "2026-11-16T07:00:00+01:00",
                                               "event": event}
    return D()


# --- the seed -----------------------------------------------------------------
def test_blocked_trail_seeds_the_latch_true():
    st = AppState()
    restore_reach_latch(st, _deps("reach_blocked"))
    assert st.reach_blocked is True


def test_restored_trail_reseeds_the_latch_false():
    st = AppState()
    st.reach_blocked = True                 # whatever the memory held before
    restore_reach_latch(st, _deps("reach_restored"))
    assert st.reach_blocked is False


def test_absent_trail_reseds_false():
    st = AppState()
    st.reach_blocked = True
    restore_reach_latch(st, _deps(None))
    assert st.reach_blocked is False


def test_query_failure_is_crash_netted_and_leaves_the_latch_untouched():
    class Boom:
        def latest_reach_event(self):
            raise OSError("cluster down")
    st = AppState()
    st.reach_blocked = True
    restore_reach_latch(st, Boom())         # never raises, never invents
    assert st.reach_blocked is True


def test_run_boots_the_reach_seed_before_the_loop():
    """Wiring pin: run() must call restore_reach_latch before while True."""
    src = (Path(__file__).resolve().parents[1] / "gridguard" / "main.py").read_text()
    run_body = src.split("def run(", 1)[1]
    assert "restore_reach_latch(" in run_body.split("while True:", 1)[0]


# --- the durable trail query (BmsSource, same home as latest_reserve_tier) -----
def _src(hits):
    src = BmsSource("http://x", "i", ("v1",), "pack.current")
    src._search = lambda body, a, b, c: {"hits": {"hits": hits}}
    return src


def test_latest_reach_event_returns_the_newest_doc():
    doc = {"_source": {"ts": "2026-11-15T23:08:59+00:00", "event": "reach_blocked"}}
    assert _src([doc]).latest_reach_event() == {"ts": "2026-11-15T23:08:59+00:00",
                                                "event": "reach_blocked"}


def test_latest_reach_event_query_is_bounded_and_covers_both_transitions():
    got = {}

    def _search(body, os_url, index, timeout):
        got.update(body)
        got["index"] = index
        return {"hits": {"hits": []}}
    src = BmsSource("http://x", "i", ("v1",), "pack.current")
    src._search = _search
    assert src.latest_reach_event() is None                # no docs → honest None
    assert got["index"] == "gridguard-events-*"
    assert got["size"] == 1 and got["sort"] == [{"ts": "desc"}]
    assert got["query"]["bool"]["filter"] == [
        {"terms": {"event": ["reach_blocked", "reach_restored"]}}]
    assert got["_source"] == ["ts", "event"]


def test_latest_reach_event_failure_returns_none():
    def boom(body, a, b, c):
        raise OSError("cluster down")
    src = BmsSource("http://x", "i", ("v1",), "pack.current")
    src._search = boom
    assert src.latest_reach_event() is None
