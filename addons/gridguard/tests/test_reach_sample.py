"""The reach heartbeat's cluster side: every REACH_SAMPLE_MIN the daemon
writes one reach_sample event ({reachable}) into the events index, and every
consumer reads the newest one — state plus sample timestamp — straight from
the cluster (the same bounded newest-first doctrine as latest_reserve_tier)."""
from pathlib import Path

from gridguard.bms import BmsSource


def _src(hits):
    src = BmsSource("http://x", "i", ("v1",), "pack.current")
    src._search = lambda body, a, b, c: {"hits": {"hits": hits}}
    return src


def test_latest_reach_sample_returns_state_with_timestamp():
    doc = {"_source": {"ts": "2026-11-16T18:40:00+00:00",
                       "inputs": {"reachable": False}}}
    assert _src([doc]).latest_reach_sample() == {
        "ts": "2026-11-16T18:40:00+00:00", "reachable": False}


def test_latest_reach_sample_query_is_bounded_newest_first():
    got = {}

    def _search(body, os_url, index, timeout):
        got.update(body)
        got["index"] = index
        return {"hits": {"hits": []}}
    src = BmsSource("http://x", "i", ("v1",), "pack.current")
    src._search = _search
    assert src.latest_reach_sample() is None          # no docs → honest None
    assert got["index"] == "gridguard-events-*"
    assert got["size"] == 1 and got["sort"] == [{"ts": "desc"}]
    assert got["query"]["bool"]["filter"] == [
        {"term": {"event": "reach_sample"}}]
    assert got["_source"] == ["ts", "inputs"]


def test_latest_reach_sample_failure_returns_none():
    def boom(body, a, b, c):
        raise OSError("cluster down")
    src = BmsSource("http://x", "i", ("v1",), "pack.current")
    src._search = boom
    assert src.latest_reach_sample() is None


def test_malformed_sample_doc_returns_none_never_a_fabricated_state():
    assert _src([{"_source": {"ts": "x"}}]).latest_reach_sample() is None
    assert _src([{"_source": {"ts": "x", "inputs": {"reachable": "yes"}}}]
                ).latest_reach_sample() is None        # non-bool is not a state


def test_run_loop_carries_the_heartbeat_cycle():
    """Wiring pin: run() calls reach_sample_refresh inside the loop (every
    phase, every iteration, self-throttled) — right next to the forecast
    cycle."""
    src = (Path(__file__).resolve().parents[1] / "gridguard" / "main.py").read_text()
    run_body = src.split("def run(", 1)[1]
    loop_tail = run_body.split("while True:", 1)[1]
    assert "deps.reach_sample_refresh()" in loop_tail
    assert loop_tail.index("deps.forecast_refresh(st)") < loop_tail.index(
        "deps.reach_sample_refresh()")
