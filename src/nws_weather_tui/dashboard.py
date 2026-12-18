#!/usr/bin/env python3
"""
NWS Weather TUI — Multi-location favorites dashboard (background fetch).
"""

from __future__ import annotations

import queue
import threading
import time
from typing import Any, Dict, List, Optional, Tuple, TYPE_CHECKING

from nws_weather_tui.api.client import OutsideCoverageError
from nws_weather_tui.helpers import dbg
from nws_weather_tui.models import extract_alerts, extract_current, extract_forecast

if TYPE_CHECKING:
    from nws_weather_tui.api.client import NWSClient
    from nws_weather_tui.app import App

_DASH_TTL = 300  # seconds
_DASH_RETRY_S = 60  # when some of it failed to load

# The NWS publishes no number for its rate limit ("a generous amount for
# typical use"), but loading every favorite at once (~20 requests in a second)
# drew 503s and 5 s stalls. Two favorites at a time, four requests a second
# at most, stays clear of that and leaves room for the main refresh.
_WORKERS = 2
_REQUEST_INTERVAL_S = 0.25


def refresh_dashboard(app: "App", force: bool = False) -> None:
    if not app.favorites or app._bg_dash_running:
        return
    # A favorite without a row was added, or moved in the list, since the last fetch.
    missing = any(i not in app._dash_data for i in range(len(app.favorites)))
    if not force and not missing and (time.time() - app._dash_last) < _DASH_TTL:
        return
    app._dash_last = time.time()
    app._bg_dash_running = True
    favorites = list(app.favorites)
    app._dash_progress = (0, len(favorites))
    threading.Thread(
        target=_bg_dashboard_fetch, args=(app, favorites), daemon=True
    ).start()


def _fetch_one(
    app: "App", fav: Dict[str, Any], client: Optional["NWSClient"] = None
) -> Dict[str, Any]:
    client = client or app.client
    try:
        lat = float(fav["lat"])
        lon = float(fav["lon"])
        points_data = client.points(lat, lon)
        props = (points_data or {}).get("properties", {}) or {}
        stations_url = props.get("observationStations")
        if not stations_url:
            return {"error": "no station"}
        stations = client.stations(stations_url)
        feats = (stations or {}).get("features", []) or []
        if not feats:
            return {"error": "no station"}
        sid = ((feats[0] or {}).get("properties", {}) or {}).get("stationIdentifier")
        if not isinstance(sid, str) or not sid:
            return {"error": "no station"}
        current = extract_current(client.latest_observation(sid))
        data: Dict[str, Any] = {"current": current}
        # Today's outlook and alerts are extras — a failure only blanks them.
        try:
            fc_url = props.get("forecast")
            if isinstance(fc_url, str) and fc_url:
                data["periods"] = extract_forecast(client.forecast(fc_url, app.units))
        except Exception as fe:
            dbg(f"Dashboard forecast fetch failed for {fav.get('name')}: {fe}")
            data["partial"] = True
        try:
            data["alerts"] = extract_alerts(client.alerts(lat, lon))
        except Exception as ae:
            dbg(f"Dashboard alerts fetch failed for {fav.get('name')}: {ae}")
            data["partial"] = True
        return data
    except OutsideCoverageError:
        return {"error": "outside NWS coverage"}
    except Exception as e:
        return {"error": str(e)}


def _publish(app: "App", rows: List[Tuple[Dict[str, Any], Dict[str, Any]]],
             finished: bool = False) -> None:
    """Hand finished rows to the main thread, adding to any it hasn't taken."""
    with app._bg_lock:
        pending = app._bg_dash_pending or {"rows": [], "finished": False}
        pending["rows"].extend(rows)
        pending["finished"] = finished
        app._bg_dash_pending = pending


def _bg_dashboard_fetch(app: "App", favorites: List[Dict[str, Any]]) -> None:
    """Run in background thread — fetches every favorite at an easy pace,
    publishing each as it lands so one slow answer doesn't hold up the rest."""
    todo: "queue.SimpleQueue[Dict[str, Any]]" = queue.SimpleQueue()
    for fav in favorites:
        todo.put(fav)
    client = app.client.paced(_REQUEST_INTERVAL_S)

    def work() -> None:
        while True:
            try:
                fav = todo.get_nowait()
            except queue.Empty:
                return
            _publish(app, [(fav, _fetch_one(app, fav, client))])

    # Daemon threads, not a pool: Python waits for pool workers on exit, and
    # quitting shouldn't have to wait for the rest of the list.
    workers = [
        threading.Thread(target=work, daemon=True)
        for _ in range(min(_WORKERS, len(favorites)))
    ]
    for t in workers:
        t.start()
    for t in workers:
        t.join()
    _publish(app, [], finished=True)


def _failed(data: Dict[str, Any]) -> bool:
    """Whether fetching again could do better."""
    return bool(data.get("partial")) or data.get("error") not in (
        None, "outside NWS coverage", "no station"
    )


def apply_bg_dashboard(app: "App") -> None:
    """Main-thread: apply the dashboard rows fetched since the last call."""
    with app._bg_lock:
        result = app._bg_dash_pending
        app._bg_dash_pending = None
    if result is None:
        return
    for fav, data in result["rows"]:
        data["ts"] = time.time()
        done, total = app._dash_progress
        app._dash_progress = (done + 1, total)
        if _failed(data):
            # Try again sooner than a full interval.
            app._dash_last = min(
                app._dash_last, time.time() - _DASH_TTL + _DASH_RETRY_S
            )
        # The list may have been edited meanwhile, so go by place, not index.
        place = (fav.get("lat"), fav.get("lon"))
        for i, current in enumerate(app.favorites):
            if (current.get("lat"), current.get("lon")) != place:
                continue
            if _failed(data) and "error" in data and "current" in app._dash_data.get(i, {}):
                continue  # keep the last good row; its age shows
            app._dash_data[i] = data
    if result["finished"]:
        app._bg_dash_running = False
