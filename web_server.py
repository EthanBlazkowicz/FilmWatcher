#!/usr/bin/env python3
"""Local web UI for the TaoPiaoPiao watcher.

Runs the watcher in a background thread and exposes a small JSON API plus a
single-page UI. No third-party web framework is used.

Start with:
    python web_server.py --config config.json

Then open http://<machine>:8787/
"""

from __future__ import annotations

import argparse
import base64
import hmac
import json
import logging
import os
import random
import re
import signal
import tempfile
import threading
import time
import traceback
import uuid
from collections import deque
from dataclasses import replace
from datetime import datetime, timedelta
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Any
from urllib.parse import parse_qs, urlparse

from notifier import Notification, send_all
from tpp_api import TppClient, TppError, TppTrafficError
from tpp_mobile import MobileUpcomingError, fetch_mobile_upcoming, poster_url
from tpp_showlist import (
    ShowlistError,
    fetch_showlist,
    filter_upcoming,
    high_quality_poster,
)
from tpp_watcher import (
    VALID_NOTIFY_ON,
    Config,
    ConfigError,
    Event,
    _run_cycle,
    build_movie_index,
    build_notification,
    build_test_notification,
    evaluate_watch,
    extract_schedules,
    format_counts,
    load_config,
    load_state,
    movie_status,
    now_for,
    resolve_movie_with_detail,
    save_state,
    schedule_line,
    seconds_until_next_slot,
)

LOG = logging.getLogger("tpp-web")
WEB_DIR = Path(__file__).with_name("web")
INDEX_HTML = WEB_DIR / "index.html"
TIME_RE = re.compile(r"^\d{2}:\d{2}$")
UPCOMING_CACHE_DAYS = 90


def _iso_now(config: Config) -> str:
    return now_for(config).isoformat()


def _bool(value: Any, default: bool = True) -> bool:
    if value is None:
        return default
    if isinstance(value, bool):
        return value
    return str(value).strip().lower() in ("1", "true", "yes", "on")


def _valid_hhmm(value: str) -> bool:
    try:
        hour, minute = value.split(":", 1)
        hour, minute = int(hour), int(minute)
        return 0 <= hour < 24 and 0 <= minute < 60
    except (TypeError, ValueError):
        return False


def _minutes_from_hhmm(value: str | None, fallback: int) -> int:
    try:
        hour, minute = str(value).split(":", 1)
        return int(hour) * 60 + int(minute)
    except (TypeError, ValueError):
        return fallback


def _hhmm_from_minutes(minutes: int) -> str:
    minutes = max(0, min(minutes, 23 * 60 + 59))
    return f"{minutes // 60:02d}:{minutes % 60:02d}"


class _LogBuffer(logging.Handler):
    def __init__(self, buffer: deque[str]) -> None:
        super().__init__()
        self.buffer = buffer

    def emit(self, record: logging.LogRecord) -> None:
        try:
            self.buffer.append(self.format(record))
        except Exception:  # noqa: BLE001 - logging must never break the app
            pass


class WatcherService:
    def __init__(self, config_path: str | Path) -> None:
        self.config_path = Path(config_path)
        self.lock = threading.RLock()
        self.stop_event = threading.Event()
        self.wake_event = threading.Event()
        self.config = load_config(self.config_path)
        self.client = TppClient(platform=self.config.platform)
        self.state = load_state(self.config.state_file)
        self.thread: threading.Thread | None = None
        self.last_cycle_at = ""
        self.next_cycle_at = ""
        self.last_cycle_ok: bool | None = None
        self.last_error = ""
        self.last_events: list[dict[str, Any]] = []
        self.logs: deque[str] = deque(maxlen=300)
        self._index_cache: tuple[float, dict[str, dict[str, Any]]] | None = None
        self._index_error_until = 0.0
        self._pc_upcoming_cache: tuple[float, list[dict[str, Any]]] | None = None
        self._upcoming_cache_path = (
            self.config.state_file.parent / "upcoming_cache.json"
        )
        self._upcoming_fetch_lock = threading.Lock()
        self._upcoming_cache_data = self._load_upcoming_cache()
        self._cinema_cache: dict[str, tuple[float, list[dict[str, Any]]]] = {}
        handler = _LogBuffer(self.logs)
        handler.setFormatter(
            logging.Formatter("%(asctime)s %(levelname)-7s %(message)s", "%H:%M:%S")
        )
        logging.getLogger().addHandler(handler)

    # ------------------------------------------------------------------ lifecycle
    def start(self) -> None:
        self.thread = threading.Thread(target=self._loop, name="tpp-watcher", daemon=True)
        self.thread.start()

    def stop(self) -> None:
        self.stop_event.set()
        self.wake_event.set()

    def _loop(self) -> None:
        while not self.stop_event.is_set():
            # Refresh the upcoming-films cache on the watcher cadence, never on
            # a page visit. A visit reads data/upcoming_cache.json instead.
            self.refresh_upcoming_if_due()
            result = self.scan()
            if result.get("traffic"):
                delay = 300 + random.uniform(0, 60)
                LOG.warning("Backing off for %.0fs after a rate-limit response", delay)
            else:
                delay = seconds_until_next_slot(self.config)
            self.next_cycle_at = (
                now_for(self.config) + timedelta(seconds=delay)
            ).isoformat()
            LOG.info("Next scan at %s", self.next_cycle_at)
            self.wake_event.wait(delay)
            self.wake_event.clear()
            if self.stop_event.is_set():
                break

    def reload(self) -> None:
        with self.lock:
            self.config = load_config(self.config_path)
            self.client = TppClient(platform=self.config.platform)
            self.state = load_state(self.config.state_file)
            self._index_cache = None
            self._index_error_until = 0.0
            self._pc_upcoming_cache = None
            self._cinema_cache.clear()

    # ------------------------------------------------------------------ file I/O
    def _read_raw(self) -> dict[str, Any]:
        try:
            raw = json.loads(self.config_path.read_text(encoding="utf-8"))
        except json.JSONDecodeError as exc:
            raise ConfigError(f"config.json is not valid JSON: {exc}") from exc
        if not isinstance(raw, dict):
            raise ConfigError("config.json must contain a JSON object")
        return raw

    def _write_raw(self, raw: dict[str, Any]) -> None:
        fd, temp_name = tempfile.mkstemp(
            prefix=f".{self.config_path.name}.",
            suffix=".tmp",
            dir=str(self.config_path.parent),
        )
        temp = Path(temp_name)
        try:
            with os.fdopen(fd, "w", encoding="utf-8") as handle:
                handle.write(json.dumps(raw, ensure_ascii=False, indent=2) + "\n")
                handle.flush()
                os.fsync(handle.fileno())
            os.chmod(temp, 0o600)
            load_config(temp)  # validate before replacing the live config
            os.replace(temp, self.config_path)
            try:
                dir_fd = os.open(self.config_path.parent, os.O_DIRECTORY)
                try:
                    os.fsync(dir_fd)
                finally:
                    os.close(dir_fd)
            except (AttributeError, OSError):
                pass
        finally:
            if temp.exists():
                try:
                    temp.unlink()
                except OSError:
                    pass

    # ------------------------------------------------------------------ scanning
    def scan(self, no_notify: bool = False) -> dict[str, Any]:
        with self.lock:
            now = now_for(self.config)
            self.last_events = []
            try:
                traffic, changed, events = _run_cycle(
                    self.config, self.client, self.state, now, no_notify
                )
                if changed:
                    save_state(self.config.state_file, self.state)
                self.last_cycle_at = now.isoformat()
                self.last_cycle_ok = not traffic
                self.last_error = "" if not traffic else "rate limited by TaoPiaoPiao"
                self.last_events = [self._event_summary(event) for event in events]
                return {
                    "ok": not traffic,
                    "traffic": traffic,
                    "error": self.last_error,
                    "changed": changed,
                    "events": self.last_events,
                }
            except Exception as exc:  # noqa: BLE001 - the UI should still load
                self.last_cycle_at = now.isoformat()
                self.last_cycle_ok = False
                self.last_error = str(exc)
                LOG.error("Cycle failed:\n%s", traceback.format_exc())
                return {"ok": False, "traffic": False, "changed": False, "error": str(exc)}

    def scan_now(self) -> dict[str, Any]:
        return self.scan(no_notify=False)

    @staticmethod
    def _event_summary(event: Event) -> dict[str, Any]:
        return {
            "watch_id": event.watch.id,
            "kind": event.kind,
            "movie": event.movie.get("showName") or event.watch.movie_name,
            "movie_id": str(event.movie.get("id") or event.watch.movie_id),
            "cinema": event.cinema.name if event.cinema else "",
            "cinema_id": event.cinema.id if event.cinema else "",
            "count": len(event.schedules),
        }

    # ------------------------------------------------------------------ queries
    def _load_upcoming_cache(self) -> dict[str, Any] | None:
        path = self._upcoming_cache_path
        if not path.exists():
            return None
        try:
            data = json.loads(path.read_text(encoding="utf-8"))
        except (OSError, json.JSONDecodeError) as exc:
            LOG.warning("Could not read upcoming cache %s: %s", path, exc)
            return None
        if not isinstance(data, dict) or not isinstance(data.get("films"), list):
            LOG.warning("Upcoming cache %s has an invalid format", path)
            return None
        return data

    def _upcoming_cache_due(self) -> bool:
        cache = self._upcoming_cache_data
        if not cache or str(cache.get("city_code")) != str(self.config.city.code):
            return True
        minutes = self.config.upcoming_refresh_minutes
        if minutes <= 0:
            return False
        try:
            fetched = datetime.fromisoformat(str(cache.get("fetched_at") or ""))
        except (TypeError, ValueError):
            return True
        now = now_for(self.config)
        if fetched.tzinfo is None:
            fetched = fetched.replace(tzinfo=now.tzinfo)
        return (now - fetched) >= timedelta(minutes=minutes)

    def refresh_upcoming(self, force: bool = False) -> dict[str, Any]:
        with self._upcoming_fetch_lock:
            if not force and not self._upcoming_cache_due():
                return self._upcoming_cache_data
            with self.lock:
                client = self.client
                city_code = self.config.city.code
                city_name = self.config.city.name
                today = now_for(self.config).date()

            films: list[dict[str, Any]] = []
            source = "mobile"
            try:
                films = fetch_mobile_upcoming(
                    client, city_code, UPCOMING_CACHE_DAYS, today=today
                )
            except (MobileUpcomingError, TppTrafficError) as exc:
                LOG.warning(
                    "Mobile upcoming list failed (%s); using PC show list", exc
                )

            if not films:
                source = "pc"
                with self.lock:
                    fallback = filter_upcoming(
                        self._pc_upcoming(),
                        days=UPCOMING_CACHE_DAYS,
                        today=today,
                    )
                    index = self._movie_index()
                    for film in fallback:
                        item = dict(film)
                        movie = index.get(str(film.get("id")))
                        if movie:
                            status = movie_status(movie)
                            item.update(
                                {
                                    "on_sale": status["on_sale"],
                                    "available_schedule_count": status.get(
                                        "available_schedule_count"
                                    ),
                                    "available_cinema_count": status.get(
                                        "available_cinema_count"
                                    ),
                                    "show_marks": status.get("show_marks") or [],
                                    "open_time": status.get("open_time") or "",
                                }
                            )
                        else:
                            item.update(
                                {
                                    "on_sale": None,
                                    "available_schedule_count": None,
                                    "available_cinema_count": None,
                                    "show_marks": [],
                                    "open_time": "",
                                }
                            )
                        item["poster"] = high_quality_poster(item.get("poster", ""))
                        item["want_count"] = None
                        item["remark"] = ""
                        item["notify_default"] = (
                            "new_screening"
                            if item.get("on_sale")
                            else "movie_on_sale"
                        )
                        films.append(item)

            if not films:
                raise ShowlistError("Upcoming list is empty")

            fetched_at = now_for(self.config)
            cache = {
                "version": 1,
                "city_code": city_code,
                "city_name": city_name,
                "fetched_at": fetched_at.isoformat(),
                "fetched_at_ts": int(fetched_at.timestamp()),
                "source": source,
                "films": films,
            }
            save_state(self._upcoming_cache_path, cache)
            self._upcoming_cache_data = cache
            LOG.info(
                "Upcoming cache refreshed: %s films from %s", len(films), source
            )
            return cache

    def refresh_upcoming_if_due(self) -> None:
        if not self._upcoming_cache_due():
            return
        try:
            # refresh_upcoming re-checks under its lock, so two startup paths
            # cannot fetch the same cache twice.
            self.refresh_upcoming()
        except Exception as exc:  # noqa: BLE001 - automatic refresh must not kill the loop
            LOG.warning("Upcoming cache refresh failed: %s", exc)

    def _movie_index(self) -> dict[str, dict[str, Any]]:
        now = time.monotonic()
        if self._index_cache and now - self._index_cache[0] < 600:
            return self._index_cache[1]
        if self._index_error_until and now < self._index_error_until:
            return {}
        try:
            index = build_movie_index(self.client, self.config.city.code)
        except (TppError, TppTrafficError) as exc:
            LOG.warning("Could not load the city movie index: %s", exc)
            self._index_error_until = now + 60
            return {}
        self._index_error_until = 0.0
        self._index_cache = (now, index)
        return index

    def _pc_upcoming(self) -> list[dict[str, Any]]:
        now = time.monotonic()
        if self._pc_upcoming_cache and now - self._pc_upcoming_cache[0] < 600:
            return self._pc_upcoming_cache[1]
        films = fetch_showlist(self.config.city.code)
        self._pc_upcoming_cache = (now, films)
        return films

    def upcoming(self, days: int = 30, refresh: bool = False) -> dict[str, Any]:
        cache = self._upcoming_cache_data
        error = ""
        if refresh:
            try:
                cache = self.refresh_upcoming(force=True)
            except (ShowlistError, TppError, TppTrafficError) as exc:
                error = str(exc)
        elif not cache or str(cache.get("city_code")) != str(self.config.city.code):
            try:
                cache = self.refresh_upcoming()
            except (ShowlistError, TppError, TppTrafficError) as exc:
                if not cache:
                    raise
                error = str(exc)

        if not cache or str(cache.get("city_code")) != str(self.config.city.code):
            raise ShowlistError(error or "Upcoming cache is unavailable")

        with self.lock:
            hidden = {str(item) for item in self.config.hidden_upcoming}
            today = now_for(self.config).date()

        films = []
        for film in filter_upcoming(cache["films"], days=days, today=today):
            item = dict(film)
            item["hidden"] = str(item.get("id")) in hidden
            films.append(item)
        films.sort(
            key=lambda item: (
                item.get("release_date") or "",
                -(item.get("want_count") or 0),
                item.get("name") or "",
            )
        )
        return {
            "films": films,
            "fetched_at": cache.get("fetched_at") or "",
            "from_cache": not refresh or bool(error),
            "error": error,
            "source": cache.get("source") or "",
        }

    def search_movies(self, query: str = "") -> list[dict[str, Any]]:
        with self.lock:
            needle = (query or "").strip()[:200].lower()
            index = self._movie_index()
            results: list[dict[str, Any]] = []
            seen: set[str] = set()
            for movie in index.values():
                name = str(movie.get("showName") or "")
                if needle and needle not in name.lower():
                    continue
                status = movie_status(movie)
                seen.add(status["id"])
                results.append(
                    {
                        "id": status["id"],
                        "name": status["name"],
                        "release_date": (status.get("open_time") or "")[:10],
                        "open_time": status.get("open_time") or "",
                        "on_sale": status["on_sale"],
                        "available_schedule_count": status.get("available_schedule_count"),
                        "show_marks": status.get("show_marks") or [],
                        "poster": poster_url(movie.get("poster") or ""),
                    }
                )
            try:
                for film in self._pc_upcoming():
                    if film["id"] in seen:
                        continue
                    if needle and needle not in film["name"].lower():
                        continue
                    results.append(
                        {
                            "id": film["id"],
                            "name": film["name"],
                            "release_date": film["release_date"],
                            "open_time": film["release_text"],
                            "on_sale": None,
                            "available_schedule_count": None,
                            "show_marks": [],
                            "poster": film.get("poster", ""),
                        }
                    )
            except ShowlistError as exc:
                LOG.warning("Could not add show-list results to movie search: %s", exc)
            results.sort(key=lambda item: (item.get("release_date") or "", item["name"]))
            return results[:40]

    def search_cinemas(self, query: str = "") -> list[dict[str, Any]]:
        with self.lock:
            needle = (query or "").strip()[:200]
            if not needle:
                return []
            city = self.config.city
            cinemas = self.client.search_cinemas(
                city.code, needle, city.latitude, city.longitude
            )
            if not cinemas:
                nearby = self.client.get_cinema_list(
                    city.code, city.latitude, city.longitude, page_size=50
                )
                lowered = needle.lower()
                cinemas = [
                    cinema for cinema in nearby
                    if lowered in str(cinema.get("cinemaName") or "").lower()
                ]
            return [
                {
                    "id": str(cinema.get("cinemaId") or ""),
                    "name": cinema.get("cinemaName") or "",
                    "address": cinema.get("address") or "",
                    "distance": cinema.get("distance"),
                    "schedule_count": cinema.get("scheduleCount"),
                }
                for cinema in cinemas[:30]
                if cinema.get("cinemaId")
            ]

    # ------------------------------------------------------------------ config
    def config_summary(self) -> dict[str, Any]:
        with self.lock:
            pushplus = next(
                (p for p in self.config.providers if p.get("type") == "pushplus"), None
            )
            providers = []
            for provider in self.config.providers:
                providers.append(
                    {
                        "type": provider.get("type"),
                        "enabled": provider.get("enabled", True) is not False,
                        "token_set": bool(provider.get("token")),
                        "app_token_set": bool(
                            provider.get("app_token") or provider.get("appToken")
                        ),
                        "sendkey_set": bool(provider.get("sendkey")),
                        "uids_set": bool(provider.get("uids")),
                    }
                )
            return {
                "ok": True,
                "city": {
                    "name": self.config.city.name,
                    "code": self.config.city.code,
                    "lat": self.config.city.latitude,
                    "lng": self.config.city.longitude,
                },
                "interval_seconds": self.config.interval_seconds,
                "jitter_seconds": self.config.jitter_seconds,
                "upcoming_refresh_minutes": self.config.upcoming_refresh_minutes,
                "date_window_days": self.config.date_window_days,
                "pushplus_token_set": bool(pushplus and pushplus.get("token")),
                "providers": providers,
                "web": {
                    "username": self.config.web_username,
                    "password_set": bool(self.config.web_password),
                },
            }

    def status(self) -> dict[str, Any]:
        with self.lock:
            watches = []
            for watch in self.config.watches:
                state_watch = self.state["watches"].get(watch.id) or {}
                movie_status_value = state_watch.get("movie_status") or {}
                if movie_status_value.get("id") and str(
                    movie_status_value.get("id")
                ) != str(watch.movie_id):
                    movie_status_value = {}
                cinema_state = state_watch.get("cinemas") or {}
                cinemas = []
                for cinema in watch.cinemas:
                    cinemas.append(
                        {
                            "id": cinema.id,
                            "name": cinema.name,
                            "schedule_count": len(
                                (cinema_state.get(cinema.id) or {}).get("schedule_ids") or []
                            ),
                        }
                    )
                poster_path = movie_status_value.get("poster") or ""
                if not poster_path:
                    index_movie = self._movie_index().get(watch.movie_id) or {}
                    poster_path = index_movie.get("poster") or ""
                if not poster_path:
                    poster_path = watch.poster
                watches.append(
                    {
                        "id": watch.id,
                        "movie": {"name": watch.movie_name, "id": watch.movie_id},
                        "poster": poster_url(poster_path),
                        "cinemas": cinemas,
                        "notify_on": sorted(watch.notify_on),
                        "format_filter": watch.format_filter,
                        "time_after": watch.time_after,
                        "time_before": watch.time_before,
                        "only_sellable": watch.only_sellable,
                        "enabled": watch.enabled,
                        "state": {
                            "on_sale": movie_status_value.get("on_sale"),
                            "available_schedule_count": movie_status_value.get(
                                "available_schedule_count"
                            ),
                            "available_cinema_count": movie_status_value.get(
                                "available_cinema_count"
                            ),
                            "open_time": movie_status_value.get("open_time") or "",
                            "show_marks": movie_status_value.get("show_marks") or [],
                            "last_check": state_watch.get("last_check") or "",
                        },
                    }
                )
            return {
                "ok": True,
                "running": bool(self.thread and self.thread.is_alive()),
                "city": {
                    "name": self.config.city.name,
                    "code": self.config.city.code,
                },
                "interval_seconds": self.config.interval_seconds,
                "last_cycle_at": self.last_cycle_at,
                "next_cycle_at": self.next_cycle_at,
                "last_cycle_ok": self.last_cycle_ok,
                "last_error": self.last_error,
                "last_events": self.last_events,
                "watches": watches,
                "logs": list(self.logs)[-100:],
                "now": _iso_now(self.config),
            }

    def save_watch(self, payload: dict[str, Any]) -> dict[str, Any]:
        with self.lock:
            movie = payload.get("movie") or {}
            movie_id = str(movie.get("id") or "").strip()
            if not movie_id:
                raise ValueError("Choose a film first")
            movie_name = str(movie.get("name") or "").strip() or movie_id
            movie_poster = str(movie.get("poster") or "").strip()
            cinemas = []
            for raw in payload.get("cinemas") or []:
                if isinstance(raw, dict):
                    cinema_id = str(raw.get("id") or "").strip()
                    cinema_name = str(raw.get("name") or "").strip()
                else:
                    cinema_id = str(raw).strip()
                    cinema_name = ""
                if cinema_id:
                    cinemas.append({"id": cinema_id, "name": cinema_name})
            notify_on = [
                str(item) for item in payload.get("notify_on") or []
                if str(item) in VALID_NOTIFY_ON
            ]
            if not notify_on:
                raise ValueError("Choose at least one trigger")
            format_filter = [
                str(item).strip() for item in payload.get("format_filter") or []
                if str(item).strip()
            ]
            time_after = str(payload.get("time_after") or "").strip() or None
            time_before = str(payload.get("time_before") or "").strip() or None
            for value in (time_after, time_before):
                if value and (not TIME_RE.match(value) or not _valid_hhmm(value)):
                    raise ValueError("Time filters must be valid times like 19:00")
            watch_id = str(payload.get("id") or "").strip() or (
                f"watch-{movie_id}-{uuid.uuid4().hex[:8]}"
            )
            watch = {
                "id": watch_id,
                "movie": {"name": movie_name, "id": movie_id, "poster": movie_poster},
                "cinemas": cinemas,
                "notify_on": notify_on,
                "format_filter": format_filter,
                "time_after": time_after,
                "time_before": time_before,
                "only_sellable": _bool(payload.get("only_sellable"), True),
                "enabled": _bool(payload.get("enabled"), True),
            }
            raw = self._read_raw()
            raw["watches"] = [
                item for item in raw.get("watches") or []
                if str(item.get("id")) != watch_id
            ]
            raw["watches"].append(watch)
            self._write_raw(raw)
            self.reload()
            # Editing a watch must start a fresh baseline; old state may belong
            # to a different film/cinema set.
            self.state["watches"].pop(watch_id, None)
            save_state(self.config.state_file, self.state)
            return watch

    def delete_watch(self, watch_id: str) -> None:
        with self.lock:
            raw = self._read_raw()
            raw["watches"] = [
                item for item in raw.get("watches") or []
                if str(item.get("id")) != watch_id
            ]
            self._write_raw(raw)
            self.reload()
            self.state["watches"].pop(watch_id, None)
            save_state(self.config.state_file, self.state)

    def hide_upcoming(self, movie_id: str, hidden: bool = True) -> None:
        with self.lock:
            movie_id = str(movie_id).strip()
            if not movie_id:
                raise ValueError("Missing movie id")
            raw = self._read_raw()
            hidden_ids = {str(item) for item in raw.get("hidden_upcoming") or []}
            if hidden:
                hidden_ids.add(movie_id)
            else:
                hidden_ids.discard(movie_id)
            raw["hidden_upcoming"] = sorted(hidden_ids)
            self._write_raw(raw)
            self.reload()

    def toggle_watch(self, watch_id: str, enabled: bool) -> None:
        with self.lock:
            raw = self._read_raw()
            found = False
            was_enabled = True
            for item in raw.get("watches") or []:
                if str(item.get("id")) == watch_id:
                    was_enabled = _bool(item.get("enabled"), True)
                    item["enabled"] = bool(enabled)
                    found = True
                    break
            if not found:
                raise ValueError("Watch not found")
            self._write_raw(raw)
            self.reload()
            if enabled and not was_enabled:
                # Re-enabling must not replay every screening since the pause.
                self.state["watches"].pop(watch_id, None)
                save_state(self.config.state_file, self.state)

    def update_settings(self, payload: dict[str, Any]) -> dict[str, Any]:
        with self.lock:
            raw = self._read_raw()
            city = payload.get("city")
            if isinstance(city, dict):
                old_city = raw.get("city") if isinstance(raw.get("city"), dict) else {}
                raw["city"] = {
                    "name": str(city.get("name") or old_city.get("name") or ""),
                    "code": str(city.get("code") or old_city.get("code") or ""),
                    "lat": float(city.get("lat") or old_city.get("lat") or 0),
                    "lng": float(city.get("lng") or old_city.get("lng") or 0),
                }
            for key in (
                "interval_seconds",
                "jitter_seconds",
                "upcoming_refresh_minutes",
                "date_window_days",
            ):
                if key in payload and payload[key] not in (None, ""):
                    raw[key] = int(payload[key])
            token = str(payload.get("pushplus_token") or "").strip()
            if token and token != "__KEEP__":
                notify = raw.get("notify")
                if isinstance(notify, list):
                    notify_out = {"providers": notify}
                elif isinstance(notify, dict) and isinstance(notify.get("providers"), list):
                    notify_out = dict(notify)
                elif isinstance(notify, dict) and notify.get("type"):
                    notify_out = {"providers": [dict(notify)]}
                else:
                    notify_out = {"providers": []}
                providers = [
                    item for item in notify_out["providers"] if isinstance(item, dict)
                ]
                provider = next(
                    (p for p in providers if p.get("type") == "pushplus"), None
                )
                if provider is None:
                    providers.insert(0, {"type": "pushplus", "token": token})
                else:
                    provider["token"] = token
                    provider["enabled"] = True
                notify_out["providers"] = providers
                raw["notify"] = notify_out
            self._write_raw(raw)
            self.reload()
            self.wake_event.set()
            return self.config_summary()

    # ------------------------------------------------------------------ actions
    def test_push(self) -> list[dict[str, Any]]:
        with self.lock:
            providers = list(self.config.providers)
            note = build_test_notification(self.config)
        if not providers:
            raise ValueError("No push provider configured")
        results = send_all(providers, note)
        return [
            {"provider": result.provider, "ok": result.ok, "detail": result.detail}
            for result in results
        ]

    def _simulation_state(
        self, watch: Any, state_watch: dict[str, Any] | None
    ) -> dict[str, Any]:
        """Deep-copy the baseline so a simulation can never mutate live state."""
        sim_state = json.loads(json.dumps(state_watch or {}))
        sim_state["fingerprint"] = watch.fingerprint(
            self.config.date_window_days, self.config.city.code
        )
        movie_state = dict(sim_state.get("movie_status") or {})
        movie_state["id"] = watch.movie_id
        movie_state.setdefault("on_sale", False)
        if not isinstance(movie_state.get("available_schedule_count"), int):
            movie_state["available_schedule_count"] = 0
        if not isinstance(movie_state.get("available_cinema_count"), int):
            movie_state["available_cinema_count"] = 0
        sim_state["movie_status"] = movie_state
        cinemas = dict(sim_state.get("cinemas") or {})
        for cinema in watch.cinemas:
            entry = dict(cinemas.get(cinema.id) or {})
            if not isinstance(entry.get("schedule_ids"), list):
                entry["schedule_ids"] = []
            cinemas[cinema.id] = entry
        sim_state["cinemas"] = cinemas
        return sim_state

    def _simulation_movie(
        self, watch: Any, movie_state: dict[str, Any], now: datetime
    ) -> dict[str, Any]:
        old_count = movie_state.get("available_schedule_count")
        old_cinema_count = movie_state.get("available_cinema_count")
        count = old_count + 1 if isinstance(old_count, int) else 1
        cinema_count = (
            old_cinema_count + 1 if isinstance(old_cinema_count, int) else 1
        )
        return {
            "id": watch.movie_id,
            "showName": watch.movie_name or "模拟影片",
            "hasSchedule": True,
            "availableScheduleCount": max(1, count),
            "availableCinemaCount": max(1, cinema_count),
            "openTime": movie_state.get("open_time") or now.date().isoformat(),
            "soldType": movie_state.get("sold_type") or "PRE",
            "showMarks": movie_state.get("show_marks") or [],
            "poster": "",
        }

    def _simulated_schedule_rows(
        self, watch: Any, now: datetime
    ) -> list[dict[str, Any]]:
        """Build one matching and one non-matching fake screening."""
        start = 19 * 60
        after = _minutes_from_hhmm(watch.time_after, 0)
        before = _minutes_from_hhmm(watch.time_before, 24 * 60)
        if start < after:
            start = after
        if start >= before:
            start = max(after, before - 60)
        if start >= before:
            start = after
        end = start + 120
        day = (now + timedelta(days=1)).date().isoformat()
        match_term = watch.format_filter[0] if watch.format_filter else "IMAX"

        def row(schedule_id: str, hall: str, version: str) -> dict[str, Any]:
            return {
                "scheduleId": schedule_id,
                "showTime": f"{day} {_hhmm_from_minutes(start)}:00",
                "openTime": _hhmm_from_minutes(start),
                "closeTime": _hhmm_from_minutes(end),
                "hallName": hall,
                "showVersion": version,
                "tradePrice": 9900,
                "sellFlag": 0,
                "zeroSchedule": False,
            }

        matching = row(
            f"sim-{uuid.uuid4().hex[:10]}",
            f"模拟 {match_term} 厅",
            f"原版 {match_term} 2D",
        )

        # Make the second screening deliberately fail the format filter when
        # possible, so the simulation visibly proves that filtering happens.
        nonmatching_version = "普通 2D"
        for _ in range(10):
            haystack = f"{nonmatching_version} 1号厅".lower()
            if not any(
                str(item).lower() in haystack for item in watch.format_filter
            ):
                break
            nonmatching_version = f"X-{uuid.uuid4().hex[:6]}"
        regular = row(
            f"sim-{uuid.uuid4().hex[:10]}", "1号厅", nonmatching_version
        )
        return [matching, regular]

    def simulate_watch(
        self, watch_id: str, send: bool = False
    ) -> dict[str, Any]:
        """Run the real matching/diff/notification pipeline against fake data.

        By default this is side-effect free: no state writes, no push, and no
        TaoPiaoPiao requests. ``send=True`` explicitly sends the simulated
        notification through the configured providers with a test prefix.
        """
        with self.lock:
            watch = next(
                (item for item in self.config.watches if item.id == watch_id), None
            )
            if watch is None:
                raise ValueError("Watch not found")
            now = now_for(self.config)
            previous_state = self.state["watches"].get(watch.id)
            sim_state = self._simulation_state(watch, previous_state)
            movie_state = sim_state["movie_status"]
            fake_movie = self._simulation_movie(watch, movie_state, now)
            cinema = watch.cinemas[0] if watch.cinemas else None
            raw_rows: list[dict[str, Any]] = []
            cinema_data: dict[str, dict[str, Any]] = {}
            matching: list[dict[str, Any]] = []
            filtered: list[dict[str, Any]] = []

            if "new_screening" in watch.notify_on and cinema:
                raw_rows = self._simulated_schedule_rows(watch, now)
                cinema_data[cinema.id] = {
                    "showScheduleMap": {
                        watch.movie_id: [{"scheduleVos": raw_rows}]
                    }
                }
                matching = extract_schedules(
                    cinema_data[cinema.id],
                    watch.movie_id,
                    watch,
                    now,
                    self.config.date_window_days,
                )
                matched_ids = {item["schedule_id"] for item in matching}
                filtered = [
                    row
                    for row in raw_rows
                    if str(row.get("scheduleId")) not in matched_ids
                ]

            events, _, was_baseline = evaluate_watch(
                watch, fake_movie, sim_state, cinema_data, self.config, now
            )
            labels = {
                "movie_on_sale": "开始售票",
                "new_screening": "新增场次",
                "new_city_screenings": "全城新增排期",
            }
            event_kinds = [event.kind for event in events]
            details = [
                f"影片：{watch.movie_name or watch.movie_id}",
                "触发条件："
                + "、".join(
                    labels.get(item, item) for item in sorted(watch.notify_on)
                ),
                (
                    "当前基线：已开售。"
                    if movie_state.get("on_sale") is True
                    else "当前基线：未开售。"
                ),
            ]
            if previous_state is None:
                details.append("当前还没有扫描基线；模拟按空基线运行。")
            if cinema and "new_screening" in watch.notify_on:
                details.append(f"模拟影院：{cinema.name or cinema.id}")
            if "movie_on_sale" in watch.notify_on:
                if "new_screening" not in watch.notify_on:
                    details.append(
                        "当前只监控“开始售票”；影院和格式筛选不参与。"
                        "要验证 IMAX + 指定影院，请勾选“新增场次”。"
                    )
                if movie_state.get("on_sale"):
                    details.append(
                        "当前基线已是“已开售”，开始售票不会重复触发。"
                    )
                else:
                    details.append(
                        "模拟：影片状态变为已开售（开始售票按全城判断）。"
                    )
            if raw_rows:
                details.append(
                    f"模拟场次：{len(raw_rows)} 场，"
                    f"{len(matching)} 场通过当前影院/格式/时间/可售筛选。"
                )
                for item in matching[:5]:
                    details.append(f"  ✓ {schedule_line(item)}")
                for row in filtered[:5]:
                    details.append(
                        "  ✕ "
                        f"{row.get('showTime') or ''} · "
                        f"{row.get('hallName') or ''} · "
                        f"{row.get('showVersion') or ''}"
                    )
            elif "new_screening" in watch.notify_on:
                details.append("模拟：全城排期数量增加 1 场。")

            notification = None
            note = None
            if events:
                note = build_notification(events, watch, self.config)
                notification = {
                    "title": note.title,
                    "markdown": note.markdown(),
                    "html": note.html(),
                    "plain": note.plain(),
                }
                details.append(
                    "结果：会触发 "
                    + "、".join(
                        labels.get(kind, kind)
                        for kind in dict.fromkeys(event_kinds)
                    )
                )
            else:
                details.append("结果：不会触发")
                if was_baseline:
                    details.append("原因：当前 watch 仍处于首次基线。")
                elif raw_rows and not matching:
                    details.append(
                        "原因：模拟场次没有通过格式/时间/可售筛选。"
                    )

            event_payload = [
                {
                    "kind": event.kind,
                    "cinema": event.cinema.name if event.cinema else "",
                    "schedules": [
                        schedule_line(item) for item in event.schedules
                    ],
                }
                for event in events
            ]
            if events:
                summary = "会触发：" + "、".join(
                    labels.get(kind, kind)
                    for kind in dict.fromkeys(event_kinds)
                )
            elif raw_rows and not matching:
                summary = "不会触发：模拟场次没有通过当前筛选"
            else:
                summary = "不会触发"

            result = {
                "ok": True,
                "summary": summary,
                "details": details,
                "events": event_payload,
                "matched": bool(events),
                "notification": notification,
                "cinema": (
                    {"id": cinema.id, "name": cinema.name}
                    if cinema and "new_screening" in watch.notify_on
                    else None
                ),
                "format_filter": list(watch.format_filter),
                "notify_on": sorted(watch.notify_on),
                "simulated_schedules": len(raw_rows),
                "matched_schedules": [
                    schedule_line(item) for item in matching
                ],
                "filtered_schedules": [
                    " · ".join(
                        part
                        for part in (
                            str(row.get("showTime") or ""),
                            str(row.get("hallName") or ""),
                            str(row.get("showVersion") or ""),
                        )
                        if part
                    )
                    for row in filtered
                ],
                "baseline_assumed": previous_state is None,
                "note": (
                    "使用与真实扫描相同的匹配/差分/通知代码；仅使用内存中的"
                    "模拟场次，默认不发送推送，也不会修改 config.json/state.json "
                    "或访问淘票票。需要时可点击下方按钮发送一条带【测试】标记的通知。"
                ),
            }
            providers = list(self.config.providers) if send else []

        if send:
            if note is None:
                raise ValueError("模拟没有产生通知，无法发送")
            if not providers:
                raise ValueError("No push provider configured")
            test_note = Notification(
                title=f"【测试】{note.title}",
                lines=[
                    "这是一条模拟通知，用于验证推送链路；不会影响监控状态。",
                    *note.lines,
                ],
                link=note.link,
            )
            send_results = send_all(providers, test_note)
            result["sent"] = any(item.ok for item in send_results)
            result["send_results"] = [
                {
                    "provider": item.provider,
                    "ok": item.ok,
                    "detail": item.detail,
                }
                for item in send_results
            ]
            if result["sent"]:
                result["note"] += " 已发送一条带【测试】标记的通知。"
            else:
                result["note"] += " 测试通知发送失败，请查看发送结果或日志。"
        return result

    def test_on_sale_transition(
        self, watch_id: str, send: bool = False
    ) -> dict[str, Any]:
        """Test the real false->true on-sale branch against live TaoPiaoPiao data.

        The current movie status is real; only the previous baseline is treated
        as "not on sale". Live state is never modified.
        """
        with self.lock:
            watch = next(
                (item for item in self.config.watches if item.id == watch_id), None
            )
            if watch is None:
                raise ValueError("Watch not found")
            client = self.client
            config = self.config
            now = now_for(config)

        index = build_movie_index(client, config.city.code)
        movie = resolve_movie_with_detail(client, watch, index)
        if movie is None:
            return {
                "ok": True,
                "testable": False,
                "sent": False,
                "summary": "没有在淘票票找到这部影片",
                "details": [
                    f"影片：{watch.movie_name or watch.movie_id}",
                    "无法读取当前开售状态。",
                ],
                "notification": None,
            }

        status = movie_status(movie)
        if not status["on_sale"]:
            return {
                "ok": True,
                "testable": False,
                "sent": False,
                "summary": "该影片当前还没有开售",
                "details": [
                    f"影片：{status.get('name') or watch.movie_name}",
                    "淘票票当前状态：未开售。",
                    "真实开售转换测试需要一部当前已开售的影片。",
                    "对新片可以先用“发送模拟通知”；等真正开售后可再用本测试。",
                ],
                "notification": None,
            }

        test_watch = replace(
            watch, notify_on={"movie_on_sale"}, cinemas=[]
        )
        previous_state = {
            "fingerprint": test_watch.fingerprint(
                config.date_window_days, config.city.code
            ),
            "movie_status": {
                "id": status["id"],
                "on_sale": False,
                "available_schedule_count": 0,
                "available_cinema_count": 0,
            },
            "cinemas": {},
            "last_check": "",
        }
        events, _, was_baseline = evaluate_watch(
            test_watch, movie, previous_state, {}, config, now
        )
        if was_baseline or not events:
            return {
                "ok": True,
                "testable": True,
                "sent": False,
                "summary": "没有产生开始售票事件",
                "details": [
                    f"影片：{status.get('name') or watch.movie_name}",
                    "淘票票当前状态：已开售。",
                    "测试没有产生事件，请查看运行日志。",
                ],
                "notification": None,
            }

        note = build_notification(events, test_watch, config)
        notification = {
            "title": note.title,
            "markdown": note.markdown(),
            "html": note.html(),
            "plain": note.plain(),
        }
        bits = []
        if status.get("available_schedule_count") is not None:
            bits.append(f"{format_counts(status['available_schedule_count'])} 场")
        if status.get("available_cinema_count") is not None:
            bits.append(f"{format_counts(status['available_cinema_count'])} 家影院")
        details = [
            f"影片：{status.get('name') or watch.movie_name}",
            "淘票票当前状态：已开售。",
            "测试基线：上一轮“未开售”。",
            "转换检测：未开售 → 已开售。",
            *([f"当前排期：{' / '.join(bits)}"] if bits else []),
            "结果：产生开始售票事件。",
        ]
        result = {
            "ok": True,
            "testable": True,
            "sent": False,
            "summary": "检测到真实开售转换",
            "details": details,
            "notification": notification,
            "events": [
                {"kind": event.kind, "cinema": "", "schedules": []}
                for event in events
            ],
            "baseline_assumed": False,
            "note": (
                "当前开售状态来自淘票票实时数据；仅把上一轮基线设为"
                "“未开售”来验证转换逻辑。不会修改监控状态。"
            ),
        }
        if not send:
            return result

        providers = list(config.providers)
        if not providers:
            raise ValueError("No push provider configured")
        test_note = Notification(
            title=f"【测试】{note.title}",
            lines=[
                "这是一条真实开售状态转换测试；淘票票当前确实已开售。"
                "不会修改监控状态。",
                *note.lines,
            ],
            link=note.link,
        )
        send_results = send_all(providers, test_note)
        result["sent"] = any(item.ok for item in send_results)
        result["send_results"] = [
            {
                "provider": item.provider,
                "ok": item.ok,
                "detail": item.detail,
            }
            for item in send_results
        ]
        if result["sent"]:
            result["note"] += " 已发送一条带【测试】标记的通知。"
        else:
            result["note"] += " 测试通知发送失败，请查看发送结果或日志。"
        return result

    def preview(self, watch_id: str) -> dict[str, Any]:
        with self.lock:
            watch = next(
                (item for item in self.config.watches if item.id == watch_id), None
            )
            if watch is None:
                raise ValueError("Watch not found")
            state_watch = self.state["watches"].get(watch.id) or {}
            movie_state = state_watch.get("movie_status") or {}
            if movie_state.get("id") and str(movie_state.get("id")) != str(watch.movie_id):
                movie_state = {}
            fmt = "/".join(watch.format_filter)
            fmt_mid = f" {fmt} " if fmt else ""
            kinds = set(watch.notify_on)
            if "movie_on_sale" in kinds and "new_screening" in kinds:
                title = f"《{watch.movie_name}》开售，并新增{fmt_mid}场次"
            elif "movie_on_sale" in kinds:
                title = f"《{watch.movie_name}》开始售票"
            else:
                title = f"《{watch.movie_name}》新增{fmt_mid}场次"

            lines = [f"城市：{self.config.city.name or self.config.city.code}"]
            if movie_state.get("open_time"):
                lines.append(f"上映：{movie_state['open_time']}")
            sold_type = str(movie_state.get("sold_type") or "")
            sold_text = {"PRE": "预售", "NORMAL": "上映中"}.get(sold_type, sold_type)
            if sold_text:
                lines.append(f"状态：{sold_text}")
            if movie_state.get("show_marks"):
                lines.append(f"格式：{', '.join(movie_state['show_marks'])}")
            if "movie_on_sale" in kinds:
                bits = []
                if movie_state.get("available_schedule_count") is not None:
                    bits.append(
                        f"{format_counts(movie_state['available_schedule_count'])} 场"
                    )
                if movie_state.get("available_cinema_count") is not None:
                    bits.append(
                        f"{format_counts(movie_state['available_cinema_count'])} 家影院"
                    )
                if bits:
                    lines.append("当前排期：" + " / ".join(bits))
                elif movie_state.get("on_sale") is True:
                    lines.append("当前状态：已开售")
                elif movie_state.get("on_sale") is False:
                    lines.append("当前状态：未开售（示例）")
                else:
                    lines.append("当前状态：尚未检查")
            if "new_screening" in kinds:
                cinema = watch.cinemas[0] if watch.cinemas else None
                lines.append(f"影院：{cinema.name if cinema else '全城'}")
                sample_added = False
                if cinema:
                    try:
                        data = self.client.get_cinema_schedules(cinema.id)
                        items = extract_schedules(
                            data, watch.movie_id, watch, now_for(self.config),
                            self.config.date_window_days,
                        )
                        for item in items[:2]:
                            lines.append(schedule_line(item))
                            sample_added = True
                    except (TppError, TppTrafficError):
                        pass
                if not sample_added:
                    lines.append(
                        "示例：19:00 · 影厅 · 格式 · ¥票价"
                        "（实际触发时会替换为真实时间、影厅和价格）"
                    )
            lines.append("数据来源：淘票票，仅供参考，请以官方页面为准")
            from notifier import Notification

            note = Notification(
                title=title,
                lines=lines,
                link=f"https://m.taopiaopiao.com/main/moviemain/pages/show-detail/index.html?showid={watch.movie_id}",
            )
            return {
                "ok": True,
                "title": note.title,
                "markdown": note.markdown(),
                "html": note.html(),
                "plain": note.plain(),
            }


class TppHTTPServer(ThreadingHTTPServer):
    daemon_threads = True
    allow_reuse_address = True

    def __init__(self, address: tuple[str, int], service: WatcherService):
        self.service = service
        super().__init__(address, Handler)


class Handler(BaseHTTPRequestHandler):
    server_version = "TppWatcher/1.0"
    server: TppHTTPServer

    def log_message(self, fmt: str, *args: Any) -> None:
        LOG.debug("%s - %s", self.address_string(), fmt % args)

    # ------------------------------------------------------------------ helpers
    def _authorized(self) -> bool:
        password = self.server.service.config.web_password
        if not password:
            return True
        header = self.headers.get("Authorization", "")
        if not header.startswith("Basic "):
            return False
        try:
            decoded = base64.b64decode(header[6:]).decode("utf-8")
            username, _, supplied = decoded.partition(":")
            return hmac.compare_digest(
                username, self.server.service.config.web_username
            ) and hmac.compare_digest(supplied, password)
        except Exception:  # noqa: BLE001
            return False

    def _require_auth(self) -> bool:
        if self._authorized():
            return True
        body = b"Authentication required"
        self.send_response(401)
        self.send_header("WWW-Authenticate", 'Basic realm="tpp-watcher"')
        self.send_header("Content-Type", "text/plain; charset=utf-8")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)
        return False

    def _security_headers(self) -> None:
        self.send_header("X-Content-Type-Options", "nosniff")
        self.send_header("X-Frame-Options", "DENY")
        self.send_header("Referrer-Policy", "no-referrer")
        self.send_header(
            "Content-Security-Policy",
            "default-src 'self'; img-src 'self' https://img.alicdn.com https://gw.alicdn.com data:; "
            "style-src 'self' 'unsafe-inline'; script-src 'self' 'unsafe-inline'; "
            "connect-src 'self'",
        )

    def _send_json(self, status: int, payload: dict[str, Any]) -> None:
        body = json.dumps(payload, ensure_ascii=False).encode("utf-8")
        self.send_response(status)
        self.send_header("Content-Type", "application/json; charset=utf-8")
        self.send_header("Cache-Control", "no-store")
        self.send_header("Content-Length", str(len(body)))
        self._security_headers()
        self.end_headers()
        self.wfile.write(body)

    def _check_mutation_request(self) -> None:
        content_type = (
            self.headers.get("Content-Type", "").split(";", 1)[0].strip().lower()
        )
        if content_type != "application/json":
            raise PermissionError("Content-Type must be application/json")
        origin = self.headers.get("Origin")
        if origin:
            parsed = urlparse(origin)
            if parsed.netloc != self.headers.get("Host", ""):
                raise PermissionError("Cross-origin request rejected")
        fetch_site = self.headers.get("Sec-Fetch-Site")
        if fetch_site and fetch_site not in ("same-origin", "none"):
            raise PermissionError("Cross-site request rejected")

    def _read_json(self) -> dict[str, Any]:
        length = int(self.headers.get("Content-Length") or 0)
        if length > 1_000_000:
            raise ValueError("Request body too large")
        if length <= 0:
            return {}
        raw = self.rfile.read(length)
        try:
            value = json.loads(raw.decode("utf-8"))
        except (UnicodeDecodeError, json.JSONDecodeError) as exc:
            raise ValueError(f"Invalid JSON body: {exc}") from exc
        if not isinstance(value, dict):
            raise ValueError("JSON body must be an object")
        return value

    def _serve_index(self) -> None:
        try:
            body = INDEX_HTML.read_bytes()
        except OSError as exc:
            self._send_json(500, {"ok": False, "error": f"UI file missing: {exc}"})
            return
        self.send_response(200)
        self.send_header("Content-Type", "text/html; charset=utf-8")
        self.send_header("Cache-Control", "no-cache")
        self.send_header("Content-Length", str(len(body)))
        self._security_headers()
        self.end_headers()
        self.wfile.write(body)

    def _handle_error(self, exc: Exception) -> None:
        if isinstance(exc, PermissionError):
            self._send_json(403, {"ok": False, "error": str(exc)})
        elif isinstance(exc, (ConfigError, ValueError, KeyError)):
            self._send_json(400, {"ok": False, "error": str(exc)})
        elif isinstance(exc, ShowlistError):
            self._send_json(502, {"ok": False, "error": str(exc)})
        elif isinstance(exc, (TppError, TppTrafficError)):
            self._send_json(502, {"ok": False, "error": str(exc)})
        else:
            LOG.error("Web request failed:\n%s", traceback.format_exc())
            self._send_json(500, {"ok": False, "error": "Internal server error"})

    # ------------------------------------------------------------------ routes
    def do_GET(self) -> None:  # noqa: N802
        if not self._require_auth():
            return
        parsed = urlparse(self.path)
        path = parsed.path
        query = parse_qs(parsed.query)
        service = self.server.service
        try:
            if path in ("/", "/index.html"):
                self._serve_index()
            elif path == "/favicon.ico":
                self.send_response(204)
                self.end_headers()
            elif path == "/api/status":
                self._send_json(200, service.status())
            elif path == "/api/config":
                self._send_json(200, service.config_summary())
            elif path == "/api/upcoming":
                days = int((query.get("days") or ["30"])[0])
                days = max(1, min(days, UPCOMING_CACHE_DAYS))
                self._send_json(200, {"ok": True, **service.upcoming(days)})
            elif path == "/api/movies":
                q = (query.get("q") or [""])[0][:200]
                self._send_json(200, {"ok": True, "films": service.search_movies(q)})
            elif path == "/api/cinemas":
                q = (query.get("q") or [""])[0][:200]
                self._send_json(200, {"ok": True, "cinemas": service.search_cinemas(q)})
            elif path == "/api/preview":
                watch_id = (query.get("id") or [""])[0]
                self._send_json(200, service.preview(watch_id))
            else:
                self._send_json(404, {"ok": False, "error": "Not found"})
        except Exception as exc:  # noqa: BLE001
            self._handle_error(exc)

    def do_POST(self) -> None:  # noqa: N802
        if not self._require_auth():
            return
        path = urlparse(self.path).path
        service = self.server.service
        try:
            self._check_mutation_request()
            payload = self._read_json()
            if path == "/api/watches":
                self._send_json(200, {"ok": True, "watch": service.save_watch(payload)})
            elif path == "/api/watches/simulate":
                watch_id = str(payload.get("id") or "").strip()
                if not watch_id:
                    raise ValueError("Missing watch id")
                self._send_json(
                    200,
                    service.simulate_watch(
                        watch_id, send=_bool(payload.get("send"), False)
                    ),
                )
            elif path == "/api/watches/test-onsale":
                watch_id = str(payload.get("id") or "").strip()
                if not watch_id:
                    raise ValueError("Missing watch id")
                self._send_json(
                    200,
                    service.test_on_sale_transition(
                        watch_id, send=_bool(payload.get("send"), False)
                    ),
                )
            elif path == "/api/watches/toggle":
                service.toggle_watch(
                    str(payload.get("id") or ""), _bool(payload.get("enabled"), True)
                )
                self._send_json(200, {"ok": True})
            elif path == "/api/upcoming/refresh":
                days = int(payload.get("days") or 30)
                days = max(1, min(days, UPCOMING_CACHE_DAYS))
                self._send_json(
                    200, {"ok": True, **service.upcoming(days, refresh=True)}
                )
            elif path == "/api/upcoming/hide":
                service.hide_upcoming(
                    str(payload.get("id") or ""), _bool(payload.get("hidden"), True)
                )
                self._send_json(200, {"ok": True})
            elif path == "/api/scan":
                self._send_json(200, service.scan_now())
            elif path == "/api/test-push":
                self._send_json(200, {"ok": True, "results": service.test_push()})
            elif path == "/api/config":
                self._send_json(200, service.update_settings(payload))
            else:
                self._send_json(404, {"ok": False, "error": "Not found"})
        except Exception as exc:  # noqa: BLE001
            self._handle_error(exc)

    def do_DELETE(self) -> None:  # noqa: N802
        if not self._require_auth():
            return
        parsed = urlparse(self.path)
        query = parse_qs(parsed.query)
        try:
            self._check_mutation_request()
            if parsed.path == "/api/watches":
                watch_id = (query.get("id") or [""])[0]
                if not watch_id:
                    raise ValueError("Missing watch id")
                self.server.service.delete_watch(watch_id)
                self._send_json(200, {"ok": True})
            else:
                self._send_json(404, {"ok": False, "error": "Not found"})
        except Exception as exc:  # noqa: BLE001
            self._handle_error(exc)


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(description="TaoPiaoPiao watcher web UI")
    parser.add_argument("--config", default="config.json")
    parser.add_argument("--host", default="")
    parser.add_argument("--port", type=int, default=0)
    parser.add_argument("--verbose", action="store_true")
    return parser


def main(argv: list[str] | None = None) -> int:
    args = build_parser().parse_args(argv)
    logging.basicConfig(
        level=logging.DEBUG if args.verbose else logging.INFO,
        format="%(asctime)s %(levelname)-7s %(message)s",
        datefmt="%Y-%m-%d %H:%M:%S",
    )
    try:
        service = WatcherService(args.config)
    except ConfigError as exc:
        LOG.error("Cannot start: %s", exc)
        return 2
    service.start()
    host = args.host or service.config.web_host
    port = args.port or service.config.web_port
    server = TppHTTPServer((host, port), service)

    def _stop(_signum: int, _frame: Any) -> None:
        LOG.info("Stopping on signal %s", _signum)
        threading.Thread(target=server.shutdown, daemon=True).start()

    signal.signal(signal.SIGINT, _stop)
    signal.signal(signal.SIGTERM, _stop)
    display_host = "127.0.0.1" if host in ("0.0.0.0", "::") else host
    LOG.info("Web UI: http://%s:%s/", display_host, port)
    if not service.config.web_password:
        LOG.warning("Web UI has no password; only expose it on a trusted LAN")
    try:
        server.serve_forever()
    except KeyboardInterrupt:
        pass
    finally:
        service.stop()
        server.server_close()
        LOG.info("Stopped")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
