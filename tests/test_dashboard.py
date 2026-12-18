"""The favorites dashboard's background fetch: rows arrive one by one, at an
easy pace, and land on the right favorite."""

from __future__ import annotations

import threading
import time
from typing import Any, Dict, List

import pytest

from nws_weather_tui import dashboard

DENVER = {"name": "Denver, CO", "lat": 39.7392, "lon": -104.9903}
COLUMBUS = {"name": "Columbus, OH", "lat": 39.9612, "lon": -82.9988}
VENTURA = {"name": "Ventura, CA", "lat": 34.2805, "lon": -119.2945}


class _Client:
    def paced(self, interval: float) -> "_Client":
        assert interval > 0
        return self


class _App:
    def __init__(self, *favorites: Dict[str, Any]) -> None:
        self.favorites = list(favorites)
        self.client = _Client()
        self._bg_lock = threading.Lock()
        self._bg_dash_pending: Any = None
        self._bg_dash_running = False
        self._dash_data: Dict[int, Dict[str, Any]] = {}
        self._dash_last = 0.0
        self._dash_progress = (0, 0)


def _tick_until(app: _App, cond: Any) -> None:
    deadline = time.monotonic() + 5
    while not cond():
        assert time.monotonic() < deadline, "timed out"
        dashboard.apply_bg_dashboard(app)  # type: ignore[arg-type]
        time.sleep(0.005)


def _load(app: _App) -> None:
    dashboard.refresh_dashboard(app, force=True)  # type: ignore[arg-type]
    _tick_until(app, lambda: not app._bg_dash_running)


def _answer(monkeypatch: Any, fn: Any) -> None:
    monkeypatch.setattr(dashboard, "_fetch_one", lambda app, fav, client: fn(fav))


def test_a_slow_favorite_does_not_hold_up_the_others(monkeypatch: Any) -> None:
    release = threading.Event()

    def fetch(fav: Dict[str, Any]) -> Dict[str, Any]:
        if fav is DENVER:
            release.wait(5)
        return {"current": fav["name"], "alerts": []}

    _answer(monkeypatch, fetch)
    app = _App(DENVER, COLUMBUS, VENTURA)
    dashboard.refresh_dashboard(app)  # type: ignore[arg-type]
    _tick_until(app, lambda: len(app._dash_data) == 2)
    assert set(app._dash_data) == {1, 2} and app._bg_dash_running
    assert app._dash_progress == (2, 3)
    release.set()
    _tick_until(app, lambda: not app._bg_dash_running)
    assert app._dash_data[0]["current"] == "Denver, CO"


def test_only_a_couple_of_favorites_load_at_once(monkeypatch: Any) -> None:
    lock, active, peak = threading.Lock(), [0], [0]

    def fetch(fav: Dict[str, Any]) -> Dict[str, Any]:
        with lock:
            active[0] += 1
            peak[0] = max(peak[0], active[0])
        time.sleep(0.01)
        with lock:
            active[0] -= 1
        return {"current": 1, "alerts": []}

    _answer(monkeypatch, fetch)
    app = _App(*({"name": str(i), "lat": 30.0 + i, "lon": -100.0} for i in range(8)))
    _load(app)
    assert len(app._dash_data) == 8 and peak[0] <= 2


def test_rows_follow_a_favorite_moved_while_loading(monkeypatch: Any) -> None:
    release = threading.Event()

    def fetch(fav: Dict[str, Any]) -> Dict[str, Any]:
        release.wait(5)
        return {"current": fav["name"], "alerts": []}

    _answer(monkeypatch, fetch)
    app = _App(DENVER, COLUMBUS)
    dashboard.refresh_dashboard(app)  # type: ignore[arg-type]
    app.favorites = [COLUMBUS, VENTURA, DENVER]
    release.set()
    _tick_until(app, lambda: not app._bg_dash_running)
    assert {i: d["current"] for i, d in app._dash_data.items()} == {
        0: "Columbus, OH", 2: "Denver, CO"}
    # Ventura has no row, so the next draw fetches without waiting out the TTL.
    dashboard.refresh_dashboard(app)  # type: ignore[arg-type]
    _tick_until(app, lambda: not app._bg_dash_running)
    assert app._dash_data[1]["current"] == "Ventura, CA"


@pytest.mark.parametrize("bad, retried, kept", [
    ({"error": "429 Too Many Requests"}, True, True),
    ({"current": "new", "partial": True}, True, False),
    ({"error": "outside NWS coverage"}, False, False),
])
def test_failures_retry_soon_and_keep_the_last_good_row(
    monkeypatch: Any, bad: Dict[str, Any], retried: bool, kept: bool
) -> None:
    answers: List[Dict[str, Any]] = [{"current": "old", "alerts": []}, dict(bad)]
    _answer(monkeypatch, lambda fav: answers.pop(0))
    app = _App(DENVER)
    _load(app)
    assert time.time() - app._dash_last < 5
    _load(app)
    assert (app._dash_data[0].get("current") == "old") is kept
    due_in = app._dash_last + dashboard._DASH_TTL - time.time()
    assert (50 < due_in <= 60) if retried else due_in > 290


def test_unknown_alerts_are_not_shown_as_none(monkeypatch: Any) -> None:
    from types import SimpleNamespace

    from nws_weather_tui.views import dashboard as view

    monkeypatch.setattr(view.curses, "color_pair", lambda n: 0)
    c = SimpleNamespace(temperature_c=1.0, wind_mps=1.0, text_description="Clear", icon_key="")
    app: Any = SimpleNamespace(units="us")
    assert view._row(app, {"current": c, "partial": True})["alerts"][0] == "—"
    assert view._row(app, {"current": c, "alerts": []})["alerts"][0] == "none"


def test_progress_line_says_when_rate_limited() -> None:
    from types import SimpleNamespace

    from nws_weather_tui.views.dashboard import _progress

    hold = [0.0]
    app: Any = SimpleNamespace(
        _bg_dash_running=True, _spinner_frames=["|"], _spinner_idx=0, _dash_progress=(2, 5),
        client=SimpleNamespace(rate_limit_wait=lambda: hold[0]))
    assert _progress(app) == "| Loading 2/5"
    hold[0] = 3.2
    assert _progress(app) == "| Loading 2/5 (NWS rate limit reached, resuming in 4s)"
    app._bg_dash_running = False
    assert _progress(app) == ""
