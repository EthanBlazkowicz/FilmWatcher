#!/usr/bin/env python3
"""TaoPiaoPiao movie ticket / screening watcher.

Reads the public TaoPiaoPiao H5 endpoints, diffs the result against a local
state file, and sends a notification when:

  * a film goes on sale (has schedules / schedule count becomes non-zero), and/or
  * a new screening appears for a film at one of your cinemas.

It is read-only: no login, no seat locking, no ordering, no captcha bypass.
"""

from __future__ import annotations

import argparse
import hashlib
import json
import logging
import os
import random
import signal
import sys
import tempfile
import time
import traceback
from dataclasses import dataclass, field
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any
from zoneinfo import ZoneInfo

from notifier import Notification, send_all
from tpp_api import TppClient, TppError, TppTrafficError

LOG = logging.getLogger("tpp-watcher")

DEFAULT_CONFIG = "config.json"
MIN_INTERVAL_SECONDS = 60
VALID_NOTIFY_ON = {"movie_on_sale", "new_screening"}
MOVIE_LINK = "https://m.taopiaopiao.com/main/moviemain/pages/show-detail/index.html?showid={id}"


class ConfigError(RuntimeError):
    pass


# --------------------------------------------------------------------------- models
@dataclass
class Cinema:
    id: str
    name: str = ""


@dataclass
class Watch:
    id: str
    movie_name: str
    movie_id: str
    cinemas: list[Cinema] = field(default_factory=list)
    notify_on: set[str] = field(default_factory=lambda: {"movie_on_sale", "new_screening"})
    format_filter: list[str] = field(default_factory=list)
    time_after: str | None = None
    time_before: str | None = None
    only_sellable: bool = True
    enabled: bool = True
    poster: str = ""

    def fingerprint(self, date_window_days: int, city_code: str = "") -> str:
        payload = {
            "movie_id": self.movie_id,
            "movie_name": self.movie_name,
            "city_code": city_code,
            "cinemas": [c.id for c in self.cinemas],
            "notify_on": sorted(self.notify_on),
            "format_filter": [x.lower() for x in self.format_filter],
            "time_after": self.time_after,
            "time_before": self.time_before,
            "only_sellable": self.only_sellable,
            "date_window_days": date_window_days,
        }
        raw = json.dumps(payload, ensure_ascii=False, sort_keys=True).encode("utf-8")
        return hashlib.sha1(raw).hexdigest()[:16]


@dataclass
class City:
    name: str
    code: str
    latitude: float = 0.0
    longitude: float = 0.0


@dataclass
class Config:
    city: City
    watches: list[Watch]
    providers: list[dict[str, Any]]
    state_file: Path
    interval_seconds: int = 1800
    jitter_seconds: int = 0
    align_to_clock: bool = True
    upcoming_refresh_minutes: int = 60
    date_window_days: int = 60
    platform: int = 2
    timezone: str = "Asia/Shanghai"
    log_level: str = "INFO"
    web_host: str = "0.0.0.0"
    web_port: int = 8787
    web_username: str = "admin"
    web_password: str = ""
    hidden_upcoming: list[str] = field(default_factory=list)


@dataclass
class Event:
    kind: str
    watch: Watch
    movie: dict[str, Any]
    status: dict[str, Any]
    cinema: Cinema | None = None
    schedules: list[dict[str, Any]] = field(default_factory=list)
    old_counts: dict[str, Any] = field(default_factory=dict)


# --------------------------------------------------------------------------- config
def _as_list(value: Any) -> list[Any]:
    if isinstance(value, list):
        return value
    if value is None:
        return []
    return [value]


def _string_list(value: Any) -> list[str]:
    return [str(x) for x in _as_list(value) if str(x).strip()]


def _truthy(value: Any, default: bool = True) -> bool:
    if value is None:
        return default
    if isinstance(value, bool):
        return value
    return str(value).strip().lower() not in ("", "0", "false", "no", "off")


def _valid_hhmm(value: str | None) -> bool:
    if not value:
        return True
    try:
        hour, minute = str(value).split(":", 1)
        hour, minute = int(hour), int(minute)
        return 0 <= hour < 24 and 0 <= minute < 60
    except (TypeError, ValueError):
        return False


def load_config(path: str | Path) -> Config:
    p = Path(path)
    if not p.exists():
        raise ConfigError(f"Config file not found: {p}")
    try:
        raw = json.loads(p.read_text(encoding="utf-8"))
    except json.JSONDecodeError as exc:
        raise ConfigError(f"Config is not valid JSON: {exc}") from exc
    if not isinstance(raw, dict):
        raise ConfigError("Config must be a JSON object")

    city_raw = raw.get("city")
    if isinstance(city_raw, str):
        city = City(name=city_raw, code=city_raw)
    elif isinstance(city_raw, dict):
        city = City(
            name=str(city_raw.get("name") or ""),
            code=str(city_raw.get("code") or city_raw.get("city_code") or ""),
            latitude=float(city_raw.get("lat") or city_raw.get("latitude") or 0),
            longitude=float(city_raw.get("lng") or city_raw.get("longitude") or 0),
        )
    else:
        raise ConfigError("config.city must be a string or an object")

    if not city.code:
        raise ConfigError("config.city.code is required (e.g. Shanghai = 310100)")

    watches_raw = raw.get("watches")
    if not isinstance(watches_raw, list):
        raise ConfigError("config.watches must be an array")

    watches: list[Watch] = []
    for index, item in enumerate(watches_raw):
        if not isinstance(item, dict):
            raise ConfigError(f"watches[{index}] must be an object")
        movie_raw = item.get("movie")
        if isinstance(movie_raw, str):
            movie_name, movie_id, movie_poster = movie_raw, "", ""
        elif isinstance(movie_raw, dict):
            movie_name = str(movie_raw.get("name") or "")
            movie_id = str(movie_raw.get("id") or movie_raw.get("show_id") or "")
            movie_poster = str(movie_raw.get("poster") or "")
        else:
            raise ConfigError(f"watches[{index}].movie must be a name or an object")

        cinemas: list[Cinema] = []
        for cinema_raw in _as_list(item.get("cinemas")):
            if isinstance(cinema_raw, dict):
                cid = str(cinema_raw.get("id") or cinema_raw.get("cinema_id") or "")
                cname = str(cinema_raw.get("name") or "")
            else:
                cid, cname = str(cinema_raw), ""
            if cid:
                cinemas.append(Cinema(id=cid, name=cname))

        notify_on = set(_string_list(item.get("notify_on"))) or {"movie_on_sale"}
        unknown = notify_on - VALID_NOTIFY_ON
        if unknown:
            raise ConfigError(
                f"watches[{index}].notify_on has unknown values: {', '.join(sorted(unknown))}. "
                f"Use {', '.join(sorted(VALID_NOTIFY_ON))}"
            )

        time_after = item.get("time_after")
        time_before = item.get("time_before")
        time_after = str(time_after).strip() if time_after else None
        time_before = str(time_before).strip() if time_before else None
        if not _valid_hhmm(time_after) or not _valid_hhmm(time_before):
            raise ConfigError(
                f"watches[{index}].time_after/time_before must be valid HH:MM values"
            )

        watch = Watch(
            id=str(item.get("id") or movie_id or movie_name or f"watch-{index + 1}"),
            movie_name=movie_name,
            movie_id=movie_id,
            cinemas=cinemas,
            notify_on=notify_on,
            format_filter=_string_list(item.get("format_filter")),
            time_after=time_after,
            time_before=time_before,
            only_sellable=_truthy(item.get("only_sellable"), True),
            enabled=_truthy(item.get("enabled"), True),
            poster=movie_poster,
        )
        if not watch.movie_name and not watch.movie_id:
            raise ConfigError(f"watches[{index}] needs movie.name or movie.id")
        watches.append(watch)

    notify_raw = raw.get("notify") or {}
    if isinstance(notify_raw, list):
        providers = notify_raw
    elif isinstance(notify_raw, dict):
        providers = _as_list(notify_raw.get("providers"))
        if not providers and notify_raw.get("type"):
            providers = [notify_raw]
    else:
        providers = []
    providers = [p for p in providers if isinstance(p, dict)]
    for provider in providers:
        if not provider.get("type"):
            raise ConfigError("every notify provider needs a type")

    interval = int(raw.get("interval_seconds", 1800))
    if interval < MIN_INTERVAL_SECONDS:
        raise ConfigError(
            f"interval_seconds must be >= {MIN_INTERVAL_SECONDS}; "
            "the TaoPiaoPiao gateway will rate-limit you otherwise"
        )

    state_file = Path(os.path.expanduser(str(raw.get("state_file", "data/state.json"))))
    if not state_file.is_absolute():
        state_file = p.parent / state_file

    web_raw = raw.get("web") or {}
    if not isinstance(web_raw, dict):
        web_raw = {}

    return Config(
        city=city,
        watches=watches,
        providers=providers,
        state_file=state_file,
        interval_seconds=interval,
        jitter_seconds=max(0, int(raw.get("jitter_seconds", 0))),
        align_to_clock=_truthy(raw.get("align_to_clock"), True),
        upcoming_refresh_minutes=max(
            0, int(raw.get("upcoming_refresh_minutes", 60))
        ),
        date_window_days=max(1, int(raw.get("date_window_days", 60))),
        platform=int(raw.get("platform", 2)),
        timezone=str(raw.get("timezone", "Asia/Shanghai")),
        log_level=str(raw.get("log_level", "INFO")).upper(),
        web_host=str(web_raw.get("host", "0.0.0.0")),
        web_port=int(web_raw.get("port", 8787)),
        web_username=str(web_raw.get("username", "admin")),
        web_password=str(web_raw.get("password", "")),
        hidden_upcoming=sorted(set(_string_list(raw.get("hidden_upcoming")))),
    )


# --------------------------------------------------------------------------- state
def load_state(path: Path) -> dict[str, Any]:
    if not path.exists():
        return {"version": 1, "watches": {}}
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
        if isinstance(data, dict) and isinstance(data.get("watches"), dict):
            data.setdefault("version", 1)
            return data
    except (OSError, json.JSONDecodeError) as exc:
        LOG.warning("Could not read state file %s (%s); starting fresh", path, exc)
    return {"version": 1, "watches": {}}


def save_state(path: Path, state: dict[str, Any]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    fd, temp_name = tempfile.mkstemp(
        prefix=f".{path.name}.", suffix=".tmp", dir=str(path.parent)
    )
    temp = Path(temp_name)
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as handle:
            handle.write(json.dumps(state, ensure_ascii=False, indent=2))
            handle.flush()
            os.fsync(handle.fileno())
        os.chmod(temp, 0o600)
        os.replace(temp, path)
        try:
            dir_fd = os.open(path.parent, os.O_DIRECTORY)
            try:
                os.fsync(dir_fd)
            finally:
                os.close(dir_fd)
        except (AttributeError, OSError):
            pass
    finally:
        if temp.exists():
            temp.unlink(missing_ok=True)


# --------------------------------------------------------------------------- helpers
def timezone_for(name: str):
    """ZoneInfo with a fallback for minimal Windows/Alpine installs."""
    try:
        return ZoneInfo(name)
    except Exception:
        if name in ("Asia/Shanghai", "Asia/Chongqing", "PRC", "Asia/Harbin"):
            # China has no DST; +08:00 is the correct fixed offset.
            return timezone(timedelta(hours=8))
        return datetime.now().astimezone().tzinfo or timezone.utc


def now_for(config: Config) -> datetime:
    return datetime.now(timezone_for(config.timezone))


def seconds_until_next_slot(config: Config, now: datetime | None = None) -> float:
    """Seconds until the next wall-clock slot (e.g. 00:00, 00:30).

    In aligned mode the delay is measured from local midnight, so a 1800-second
    interval always lands on :00 and :30 regardless of when the process started.
    jitter_seconds is intentionally ignored in aligned mode.
    """
    interval = max(MIN_INTERVAL_SECONDS, config.interval_seconds)
    if not config.align_to_clock:
        return interval + random.uniform(0, max(0, config.jitter_seconds))

    current = now or now_for(config)
    seconds_today = (
        current.hour * 3600
        + current.minute * 60
        + current.second
        + current.microsecond / 1_000_000
    )
    remainder = seconds_today % interval
    delay = interval - remainder
    if delay < 1:
        delay += interval
    return delay


def parse_show_time(value: str, config: Config) -> datetime | None:
    value = (value or "").strip()
    for fmt in ("%Y-%m-%d %H:%M:%S", "%Y-%m-%d %H:%M"):
        try:
            parsed = datetime.strptime(value, fmt)
            return parsed.replace(tzinfo=timezone_for(config.timezone))
        except ValueError:
            continue
    return None


def format_show_time(value: str) -> str:
    # Display only; the API returns Beijing local time.
    for fmt in ("%Y-%m-%d %H:%M:%S", "%Y-%m-%d %H:%M"):
        try:
            return datetime.strptime((value or "").strip(), fmt).strftime("%m-%d %H:%M")
        except ValueError:
            continue
    return (value or "").strip()


def format_price(value: Any) -> str:
    try:
        cents = int(value)
    except (TypeError, ValueError):
        return ""
    if cents <= 0:
        return ""
    return f"¥{cents / 100:.2f}"


def format_counts(value: Any) -> str:
    try:
        return f"{int(value):,}"
    except (TypeError, ValueError):
        return "?"


def movie_status(movie: dict[str, Any]) -> dict[str, Any]:
    has_schedule = _truthy(movie.get("hasSchedule"), False)
    count = movie.get("availableScheduleCount")
    try:
        count = int(count) if count is not None else None
    except (TypeError, ValueError):
        count = None
    cinema_count = movie.get("availableCinemaCount")
    try:
        cinema_count = int(cinema_count) if cinema_count is not None else None
    except (TypeError, ValueError):
        cinema_count = None

    # A film is "on sale" when TaoPiaoPiao has at least one schedule for it.
    # Some responses omit availableScheduleCount, so hasSchedule is the fallback.
    on_sale = bool(has_schedule and (count > 0 if count is not None else True))
    marks = movie.get("showMarks") or []
    if isinstance(marks, str):
        marks = [marks]

    return {
        "id": str(movie.get("id") or ""),
        "name": movie.get("showName") or "",
        "has_schedule": has_schedule,
        "available_schedule_count": count,
        "available_cinema_count": cinema_count,
        "sold_type": movie.get("soldType"),
        "open_time": movie.get("openTime") or movie.get("openDay") or "",
        "show_marks": [str(x) for x in marks],
        "on_sale": on_sale,
        "poster": movie.get("poster") or "",
    }


def build_movie_index(client: TppClient, city_code: str) -> dict[str, dict[str, Any]]:
    index: dict[str, dict[str, Any]] = {}
    errors: list[str] = []
    for fetch in (client.get_city_movies, client.get_soon_shows):
        try:
            source = fetch(city_code)
        except TppTrafficError:
            raise
        except TppError as exc:
            errors.append(str(exc))
            LOG.warning("Movie index source failed: %s", exc)
            continue
        for movie in source:
            mid = str(movie.get("id") or "")
            if not mid:
                continue
            if mid not in index:
                index[mid] = dict(movie)
                continue
            # Merge: keep the richer city-list fields, fill gaps from the soon list.
            for key, value in movie.items():
                if index[mid].get(key) in (None, "", [], {}) and value not in (None, "", [], {}):
                    index[mid][key] = value
    if not index:
        raise TppError("; ".join(errors) or "TaoPiaoPiao movie index was empty")
    return index


def resolve_movie_with_detail(
    client: TppClient,
    watch: Watch,
    index: dict[str, dict[str, Any]],
) -> dict[str, Any] | None:
    """City/soon index first, then the movie detail endpoint."""
    movie = resolve_movie(watch, index)
    if movie is not None or not watch.movie_id:
        return movie
    try:
        detail = client.get_movie_detail(watch.movie_id)
    except TppTrafficError:
        raise
    except TppError as exc:
        LOG.warning("Watch %s: movie detail lookup failed: %s", watch.id, exc)
        return None
    if not detail:
        return None
    return {
        "id": str(detail.get("id") or watch.movie_id),
        "showName": detail.get("showName") or watch.movie_name,
        "hasSchedule": detail.get("hasSchedule"),
        "openTime": detail.get("openTime") or detail.get("openDay") or "",
        "soldType": detail.get("soldType"),
        "showMarks": detail.get("showMarks") or [],
        "poster": detail.get("poster") or "",
    }


def resolve_movie(
    watch: Watch, index: dict[str, dict[str, Any]]
) -> dict[str, Any] | None:
    if watch.movie_id:
        return index.get(str(watch.movie_id))

    wanted = watch.movie_name.strip().lower()
    if not wanted:
        return None

    exact = [
        movie for movie in index.values()
        if str(movie.get("showName") or "").strip().lower() == wanted
    ]
    if len(exact) == 1:
        return exact[0]
    if len(exact) > 1:
        LOG.warning(
            "Watch %s: multiple exact title matches for %r; set movie.id explicitly",
            watch.id, watch.movie_name,
        )
        return None

    partial = [
        movie for movie in index.values()
        if wanted in str(movie.get("showName") or "").strip().lower()
    ]
    if len(partial) == 1:
        return partial[0]
    if partial:
        names = ", ".join(f"{m.get('id')}={m.get('showName')}" for m in partial[:8])
        LOG.warning(
            "Watch %s: multiple title matches for %r (%s); set movie.id explicitly",
            watch.id, watch.movie_name, names,
        )
    return None


def matches_filters(
    item: dict[str, Any], watch: Watch, now: datetime, date_window_days: int
) -> bool:
    if watch.only_sellable:
        sell_flag = item.get("sell_flag")
        if sell_flag is not None:
            try:
                if int(sell_flag) != 0:
                    return False
            except (TypeError, ValueError):
                pass
        if item.get("zero_schedule") is True:
            return False

    if watch.format_filter:
        haystack = f"{item.get('version', '')} {item.get('hall', '')}".lower()
        if not any(term.lower() in haystack for term in watch.format_filter):
            return False

    show_time = item.get("show_time") or ""
    if show_time:
        parsed = None
        for fmt in ("%Y-%m-%d %H:%M:%S", "%Y-%m-%d %H:%M"):
            try:
                parsed = datetime.strptime(show_time.strip(), fmt)
                break
            except ValueError:
                continue
        if parsed is not None:
            try:
                parsed = parsed.replace(tzinfo=now.tzinfo)
            except Exception:
                pass
            if parsed > now + timedelta(days=date_window_days):
                return False

    open_time = item.get("open_time") or ""
    if watch.time_after and open_time and open_time < watch.time_after:
        return False
    if watch.time_before and open_time and open_time >= watch.time_before:
        return False

    return True


def extract_schedules(
    cinema_data: dict[str, Any],
    movie_id: str,
    watch: Watch,
    now: datetime,
    date_window_days: int,
) -> list[dict[str, Any]]:
    show_map = cinema_data.get("showScheduleMap") or {}
    days = show_map.get(str(movie_id)) or show_map.get(movie_id) or []
    if not isinstance(days, list):
        return []

    items: list[dict[str, Any]] = []
    seen: set[str] = set()
    for day in days:
        if not isinstance(day, dict):
            continue
        for raw in day.get("scheduleVos") or []:
            if not isinstance(raw, dict):
                continue
            schedule_id = str(raw.get("scheduleId") or "")
            item = {
                "schedule_id": schedule_id,
                "show_time": str(raw.get("showTime") or ""),
                "open_time": str(raw.get("openTime") or ""),
                "close_time": str(raw.get("closeTime") or ""),
                "hall": str(raw.get("hallName") or ""),
                "version": str(raw.get("showVersion") or ""),
                "price": raw.get("tradePrice") or raw.get("cinemaPrice"),
                "sell_flag": raw.get("sellFlag"),
                "zero_schedule": raw.get("zeroSchedule"),
            }
            if not item["schedule_id"]:
                item["schedule_id"] = (
                    f"{item['show_time']}|{item['hall']}|{item['version']}"
                )
            if item["schedule_id"] in seen:
                continue
            if not matches_filters(item, watch, now, date_window_days):
                continue
            seen.add(item["schedule_id"])
            items.append(item)
    items.sort(key=lambda x: (x.get("show_time") or "", x.get("open_time") or ""))
    return items


def schedule_line(item: dict[str, Any]) -> str:
    parts = [
        format_show_time(item.get("show_time") or ""),
        item.get("hall") or "",
        item.get("version") or "",
        format_price(item.get("price")),
    ]
    return " · ".join(part for part in parts if part)


def movie_link(movie_id: str) -> str:
    return MOVIE_LINK.format(id=movie_id)


# --------------------------------------------------------------------------- detection
def evaluate_watch(
    watch: Watch,
    movie: dict[str, Any] | None,
    state_watch: dict[str, Any] | None,
    cinema_data: dict[str, dict[str, Any] | None],
    config: Config,
    now: datetime,
) -> tuple[list[Event], dict[str, Any], bool]:
    """Return (events, new_state, was_baseline)."""
    fingerprint = watch.fingerprint(config.date_window_days, config.city.code)
    first_run = (
        state_watch is None
        or state_watch.get("fingerprint") != fingerprint
    )

    if movie is None:
        new_state = dict(state_watch or {})
        new_state["fingerprint"] = fingerprint
        new_state["last_check"] = now.isoformat()
        return [], new_state, first_run

    status = movie_status(movie)
    movie_id = status["id"]

    current_cinemas: dict[str, list[dict[str, Any]]] = {}
    cinema_errors: set[str] = set()
    for cinema in watch.cinemas:
        data = cinema_data.get(cinema.id)
        if data is None:
            cinema_errors.add(cinema.id)
            continue
        current_cinemas[cinema.id] = extract_schedules(
            data, movie_id, watch, now, config.date_window_days
        )

    events: list[Event] = []
    previous_cinemas = (state_watch or {}).get("cinemas") or {}
    previous_status = (state_watch or {}).get("movie_status") or {}

    if not first_run and "movie_on_sale" in watch.notify_on:
        if not bool(previous_status.get("on_sale")) and status["on_sale"]:
            events.append(Event("movie_on_sale", watch, movie, status))

    if "new_screening" in watch.notify_on:
        if watch.cinemas:
            if not first_run:
                for cinema in watch.cinemas:
                    if cinema.id in cinema_errors:
                        continue
                    previous = previous_cinemas.get(cinema.id)
                    if previous is None:
                        continue  # baseline this cinema, don't fire
                    previous_ids = {str(x) for x in previous.get("schedule_ids") or []}
                    new_items = [
                        item for item in current_cinemas.get(cinema.id, [])
                        if item["schedule_id"] not in previous_ids
                    ]
                    if new_items:
                        events.append(Event(
                            "new_screening", watch, movie, status,
                            cinema=cinema, schedules=new_items,
                        ))
        elif not first_run:
            # No specific cinemas: fire only when the city-level schedule count grows.
            old_count = previous_status.get("available_schedule_count")
            new_count = status.get("available_schedule_count")
            old_cinemas = previous_status.get("available_cinema_count")
            new_cinemas = status.get("available_cinema_count")
            grew = (
                isinstance(old_count, int) and isinstance(new_count, int)
                and new_count > old_count
            ) or (
                isinstance(old_cinemas, int) and isinstance(new_cinemas, int)
                and new_cinemas > old_cinemas
            )
            if grew and status["on_sale"]:
                events.append(Event(
                    "new_city_screenings", watch, movie, status,
                    old_counts={
                        "available_schedule_count": old_count,
                        "available_cinema_count": old_cinemas,
                    },
                ))

    # Do not overwrite a cinema's state if its request failed this cycle.
    merged_cinemas: dict[str, Any] = dict(previous_cinemas)
    for cinema in watch.cinemas:
        if cinema.id in cinema_errors:
            continue
        merged_cinemas[cinema.id] = {
            "schedule_ids": [item["schedule_id"] for item in current_cinemas.get(cinema.id, [])],
            "last_ok": now.isoformat(),
        }

    new_state = {
        "fingerprint": fingerprint,
        "movie_status": status,
        "cinemas": merged_cinemas,
        "last_check": now.isoformat(),
    }
    return events, new_state, first_run


# --------------------------------------------------------------------------- messages
def build_notification(events: list[Event], watch: Watch, config: Config) -> Notification:
    movie = events[0].movie
    status = events[0].status
    name = status.get("name") or watch.movie_name or "影片"
    kinds = {event.kind for event in events}
    fmt = "/".join(watch.format_filter) if watch.format_filter else ""
    fmt_mid = f" {fmt} " if fmt else ""

    if kinds == {"movie_on_sale"}:
        title = f"《{name}》开始售票"
    elif kinds == {"new_screening"}:
        title = f"《{name}》新增{fmt_mid}场次"
    elif kinds == {"new_city_screenings"}:
        title = f"《{name}》新增排期"
    else:
        title = f"《{name}》开售，并新增{fmt_mid}场次"

    sold_type = str(status.get("sold_type") or "")
    sold_type_text = {"PRE": "预售", "NORMAL": "上映中"}.get(sold_type, sold_type)

    lines: list[str] = [f"城市：{config.city.name or config.city.code}"]
    if status.get("open_time"):
        lines.append(f"上映：{status['open_time']}")
    if sold_type_text:
        lines.append(f"状态：{sold_type_text}")
    if status.get("show_marks"):
        lines.append(f"格式：{', '.join(status['show_marks'])}")

    if "movie_on_sale" in kinds:
        count = status.get("available_schedule_count")
        cinema_count = status.get("available_cinema_count")
        bits = []
        if count is not None:
            bits.append(f"{format_counts(count)} 场")
        if cinema_count is not None:
            bits.append(f"{format_counts(cinema_count)} 家影院")
        if bits:
            lines.append("当前排期：" + " / ".join(bits))
        else:
            lines.append("当前状态：已开售")

    if "new_city_screenings" in kinds:
        old = events[0].old_counts
        old_schedules = old.get("available_schedule_count")
        new_schedules = status.get("available_schedule_count")
        old_cinemas = old.get("available_cinema_count")
        new_cinemas = status.get("available_cinema_count")
        if old_schedules is not None or new_schedules is not None:
            lines.append(
                f"排期：{format_counts(old_schedules)} → {format_counts(new_schedules)} 场"
            )
        if old_cinemas is not None or new_cinemas is not None:
            lines.append(
                f"影院：{format_counts(old_cinemas)} → {format_counts(new_cinemas)} 家"
            )

    if "new_screening" in kinds:
        total = sum(
            len(event.schedules) for event in events if event.kind == "new_screening"
        )
        shown = 0
        for event in events:
            if event.kind != "new_screening" or event.cinema is None:
                continue
            lines.append(f"影院：{event.cinema.name or event.cinema.id}")
            for item in event.schedules:
                if shown >= 10:
                    break
                lines.append(schedule_line(item))
                shown += 1
            if shown >= 10:
                break
        if total > shown:
            lines.append(f"… 另有 {total - shown} 场")

    lines.append("数据来源：淘票票，仅供参考，请以官方页面为准")
    return Notification(title=title, lines=lines, link=movie_link(status.get("id") or watch.movie_id))


def build_test_notification(config: Config) -> Notification:
    stamp = now_for(config).strftime("%Y-%m-%d %H:%M:%S")
    return Notification(
        title="【测试】淘票票监控通知",
        lines=[
            "推送链路已经打通。",
            f"时间：{stamp}",
            f"城市：{config.city.name or config.city.code}",
            f"监控任务：{len(config.watches)} 个",
        ],
        link="https://m.taopiaopiao.com/",
    )


# --------------------------------------------------------------------------- commands
def _client_for(config: Config) -> TppClient:
    return TppClient(platform=config.platform)


def _print_status(watch: Watch, movie: dict[str, Any] | None, status: dict[str, Any] | None) -> None:
    label = watch.id
    if movie is None:
        print(f"- {label}: NOT FOUND in {watch.movie_name or watch.movie_id}")
        return
    assert status is not None
    counts = []
    if status.get("available_schedule_count") is not None:
        counts.append(f"{format_counts(status['available_schedule_count'])} schedules")
    if status.get("available_cinema_count") is not None:
        counts.append(f"{format_counts(status['available_cinema_count'])} cinemas")
    print(
        f"- {label}: {status['name']} (id={status['id']}) "
        f"on_sale={'yes' if status['on_sale'] else 'no'} "
        f"open={status.get('open_time') or '?'} "
        + (" ".join(counts) if counts else "")
    )


def cmd_check(args: argparse.Namespace) -> int:
    config = load_config(args.config)
    _setup_logging(config.log_level, args.verbose)
    client = _client_for(config)
    state = load_state(config.state_file)
    now = now_for(config)

    try:
        index = build_movie_index(client, config.city.code)
    except TppTrafficError as exc:
        LOG.error("TaoPiaoPiao rate limit while loading the city list: %s", exc)
        return 2
    except TppError as exc:
        LOG.error("Could not load the city list: %s", exc)
        return 1

    cinema_cache: dict[str, dict[str, Any] | None] = {}
    all_events: list[Event] = []
    pending_states: dict[str, dict[str, Any]] = {}
    baselines: list[str] = []

    for watch in config.watches:
        if not watch.enabled:
            print(f"- {watch.id}: disabled")
            continue
        movie = resolve_movie_with_detail(client, watch, index)
        status = movie_status(movie) if movie else None
        _print_status(watch, movie, status)

        if movie is None:
            continue

        for cinema in watch.cinemas:
            if cinema.id in cinema_cache:
                continue
            try:
                cinema_cache[cinema.id] = client.get_cinema_schedules(cinema.id)
            except TppTrafficError:
                raise
            except TppError as exc:
                LOG.warning("Cinema %s (%s) failed: %s", cinema.name, cinema.id, exc)
                cinema_cache[cinema.id] = None

        if args.schedules and status is not None:
            for cinema in watch.cinemas:
                data = cinema_cache.get(cinema.id)
                if not data:
                    continue
                items = extract_schedules(
                    data, status["id"], watch, now, config.date_window_days
                )
                print(f"    {cinema.name or cinema.id}: {len(items)} matching schedule(s)")
                for item in items[:10]:
                    print(f"      {schedule_line(item)}")
                if len(items) > 10:
                    print(f"      … 另有 {len(items) - 10} 场")

        events, new_state, was_baseline = evaluate_watch(
            watch, movie, state["watches"].get(watch.id), cinema_cache, config, now
        )
        pending_states[watch.id] = new_state
        if was_baseline:
            baselines.append(watch.id)
        for event in events:
            if event.kind == "new_screening":
                print(
                    f"    NEW {len(event.schedules)} screening(s) at "
                    f"{event.cinema.name if event.cinema else event.cinema}"
                )
                for item in event.schedules[:10]:
                    print(f"      {schedule_line(item)}")
            elif event.kind == "movie_on_sale":
                print("    ON SALE now")
            else:
                print("    CITY SCHEDULE COUNT GREW")
        all_events.extend(events)

    if args.notify:
        by_watch: dict[str, list[Event]] = {}
        for event in all_events:
            by_watch.setdefault(event.watch.id, []).append(event)
        all_ok = True
        for watch in config.watches:
            if not watch.enabled:
                continue
            events = by_watch.get(watch.id)
            if not events:
                # No event this cycle: advancing the baseline is safe.
                if watch.id in pending_states:
                    state["watches"][watch.id] = pending_states[watch.id]
                continue
            note = build_notification(events, watch, config)
            print(f"\nSending: {note.title}")
            results = send_all(config.providers, note)
            for result in results:
                print(f"  {result.provider}: {'OK' if result.ok else 'FAIL'} {result.detail}")
            if not results:
                all_ok = False
                print("  No notify providers configured; state was not advanced.")
            elif not any(result.ok for result in results):
                all_ok = False
                print("  Not updating state so this event can be retried.")
            else:
                state["watches"][watch.id] = pending_states[watch.id]
        save_state(config.state_file, state)
        print(f"\nState saved to {config.state_file}")
        return 0 if all_ok else 3

    if args.save:
        for watch_id, new_state in pending_states.items():
            state["watches"][watch_id] = new_state
        save_state(config.state_file, state)
        print(f"\nState saved to {config.state_file}")
    elif baselines:
        print(
            "\nNo saved baseline for: " + ", ".join(baselines)
            + "\nRun `check --save` (or start `run`) once to create it."
        )

    return 0


def _run_cycle(
    config: Config,
    client: TppClient,
    state: dict[str, Any],
    now: datetime,
    no_notify: bool,
) -> tuple[bool, bool, list[Event]]:
    """Run one cycle. Returns (traffic_error, state_changed, events)."""
    cycle_events: list[Event] = []
    if not any(watch.enabled for watch in config.watches):
        LOG.debug("No enabled watches; skipping cycle")
        return False, False, cycle_events
    try:
        index = build_movie_index(client, config.city.code)
    except TppTrafficError as exc:
        LOG.error("TaoPiaoPiao rate limit while loading the city list: %s", exc)
        return True, False, cycle_events
    except TppError as exc:
        LOG.error("Could not load the city list: %s", exc)
        raise

    cinema_cache: dict[str, dict[str, Any] | None] = {}
    changed = False

    for watch in config.watches:
        if not watch.enabled:
            continue
        movie = resolve_movie_with_detail(client, watch, index)
        if movie is None:
            LOG.warning(
                "Watch %s: film %r (id=%s) is not in the city list yet",
                watch.id, watch.movie_name, watch.movie_id or "-",
            )
            continue

        for cinema in watch.cinemas:
            if cinema.id in cinema_cache:
                continue
            try:
                cinema_cache[cinema.id] = client.get_cinema_schedules(cinema.id)
            except TppTrafficError as exc:
                LOG.error("TaoPiaoPiao rate limit on cinema %s: %s", cinema.id, exc)
                return True, changed, cycle_events
            except TppError as exc:
                LOG.warning("Cinema %s (%s) failed: %s", cinema.name, cinema.id, exc)
                cinema_cache[cinema.id] = None

        try:
            events, new_state, was_baseline = evaluate_watch(
                watch, movie, state["watches"].get(watch.id), cinema_cache, config, now
            )
        except Exception:  # noqa: BLE001 - one bad watch must not kill the service
            LOG.error("Watch %s failed:\n%s", watch.id, traceback.format_exc())
            continue

        if was_baseline:
            LOG.info("Baseline created for watch %s (%s)", watch.id, watch.movie_name)
            state["watches"][watch.id] = new_state
            changed = True
            continue

        if not events:
            state["watches"][watch.id] = new_state
            changed = True
            continue

        cycle_events.extend(events)
        note = build_notification(events, watch, config)
        LOG.info("Event(s) for %s: %s", watch.id, note.title)
        for line in note.lines:
            LOG.info("  %s", line)

        enabled_providers = [
            provider for provider in config.providers
            if provider.get("enabled", True) is not False
        ]
        if no_notify or not enabled_providers:
            if not enabled_providers:
                LOG.warning(
                    "No enabled notify providers; advancing state without sending"
                )
            else:
                LOG.warning("--no-notify is set; state will be advanced without sending")
            state["watches"][watch.id] = new_state
            changed = True
            continue

        results = send_all(enabled_providers, note)
        if any(result.ok for result in results):
            state["watches"][watch.id] = new_state
            changed = True
        else:
            LOG.error("All notification providers failed; will retry next cycle")

    return False, changed, cycle_events


def cmd_run(args: argparse.Namespace) -> int:
    config = load_config(args.config)
    _setup_logging(config.log_level, args.verbose)
    client = _client_for(config)
    state = load_state(config.state_file)
    stop = False

    def _stop(_signum: int, _frame: Any) -> None:
        nonlocal stop
        stop = True
        LOG.info("Stopping on signal %s", _signum)

    signal.signal(signal.SIGINT, _stop)
    signal.signal(signal.SIGTERM, _stop)

    enabled_providers = [
        provider for provider in config.providers
        if provider.get("enabled", True) is not False
    ]
    LOG.info(
        "Starting: city=%s (%s), watches=%d, interval=%ss, providers=%s",
        config.city.name or "?", config.city.code, len(config.watches),
        config.interval_seconds,
        ", ".join(str(p.get("type")) for p in enabled_providers) or "none",
    )
    if not enabled_providers:
        LOG.warning(
            "No enabled notify providers; events will be logged but not delivered"
        )

    while not stop:
        now = now_for(config)
        try:
            traffic_error, changed, _events = _run_cycle(
                config, client, state, now, args.no_notify
            )
        except Exception:  # noqa: BLE001 - keep the daemon alive
            LOG.error("Unexpected cycle failure:\n%s", traceback.format_exc())
            traffic_error, changed = False, False

        if changed:
            save_state(config.state_file, state)

        if args.once:
            break

        if traffic_error:
            delay = 300 + random.uniform(0, 60)
            LOG.warning("Backing off for %.0fs after a rate-limit response", delay)
        else:
            delay = seconds_until_next_slot(config)
        next_at = now_for(config) + timedelta(seconds=delay)
        LOG.info("Next scan at %s", next_at.strftime("%Y-%m-%d %H:%M:%S"))

        slept = 0.0
        while slept < delay and not stop:
            step = min(1.0, delay - slept)
            time.sleep(step)
            slept += step

    LOG.info("Stopped")
    return 0


def cmd_find_movie(args: argparse.Namespace) -> int:
    config = load_config(args.config) if Path(args.config).exists() else None
    city_code = args.city or (config.city.code if config else "")
    if not city_code:
        raise ConfigError("Use --city 310100 or provide a config file with city.code")
    client = _client_for(config or Config(
        city=City("", city_code), watches=[], providers=[], state_file=Path("state.json")
    ))
    index = build_movie_index(client, city_code)
    wanted = (args.name or "").strip().lower()
    matches = [
        movie for movie in index.values()
        if wanted in str(movie.get("showName") or "").lower()
    ] if wanted else list(index.values())
    matches.sort(key=lambda m: (m.get("showName") or ""))

    if not matches:
        print(f"No movie matching {args.name!r} in city {city_code}.")
        print("Known titles:")
        for movie in sorted(index.values(), key=lambda m: m.get("showName") or "")[:30]:
            print(f"  {movie.get('id')}  {movie.get('showName')}")
        return 1

    print(f"{'ID':<12} {'NAME':<28} {'OPEN':<12} {'ON SALE':<8} {'SCHED':>7} {'CINEMAS':>8}  MARKS")
    for movie in matches:
        status = movie_status(movie)
        print(
            f"{status['id']:<12} {status['name'][:26]:<28} "
            f"{str(status.get('open_time') or '')[:10]:<12} "
            f"{'yes' if status['on_sale'] else 'no':<8} "
            f"{format_counts(status.get('available_schedule_count')):>7} "
            f"{format_counts(status.get('available_cinema_count')):>8}  "
            f"{', '.join(status.get('show_marks') or [])}"
        )
    return 0


def cmd_find_cinema(args: argparse.Namespace) -> int:
    config = load_config(args.config) if Path(args.config).exists() else None
    city_code = args.city or (config.city.code if config else "")
    if not city_code:
        raise ConfigError("Use --city 310100 or provide a config file with city.code")
    lat = args.lat or (config.city.latitude if config else 0)
    lng = args.lng or (config.city.longitude if config else 0)
    if not lat or not lng:
        raise ConfigError("Use --lat and --lng (city center coordinates), or set them in config.city")

    client = _client_for(config or Config(
        city=City("", city_code), watches=[], providers=[], state_file=Path("state.json")
    ))
    keyword = (args.name or "").strip()
    cinemas = client.search_cinemas(city_code, keyword, lat, lng) if keyword else []
    if not cinemas:
        # The keyword search does not index every cinema name; the nearby list does.
        nearby = client.get_cinema_list(city_code, lat, lng, page_size=50)
        needle = keyword.lower()
        cinemas = [
            c for c in nearby
            if not needle or needle in str(c.get("cinemaName") or "").lower()
        ]
    if not cinemas:
        print(f"No cinema matching {keyword!r} near {lat},{lng} in city {city_code}.")
        return 1

    print(f"{'ID':<10} {'NAME':<44} {'DIST':>6} {'SCHED':>7}  ADDRESS")
    for cinema in cinemas[:30]:
        print(
            f"{str(cinema.get('cinemaId')):<10} "
            f"{str(cinema.get('cinemaName') or '')[:42]:<44} "
            f"{str(cinema.get('distance') if cinema.get('distance') is not None else '?'):>6} "
            f"{format_counts(cinema.get('scheduleCount')):>7}  "
            f"{cinema.get('address') or ''}"
        )
    return 0


def cmd_test_notify(args: argparse.Namespace) -> int:
    config = load_config(args.config)
    _setup_logging(config.log_level, args.verbose)
    if not config.providers:
        print("No notify providers configured. Add one under notify.providers.")
        return 1
    note = build_test_notification(config)
    results = send_all(config.providers, note)
    ok = False
    for result in results:
        print(f"{result.provider}: {'OK' if result.ok else 'FAIL'} {result.detail}")
        ok = ok or result.ok
    return 0 if ok else 1


def cmd_state(args: argparse.Namespace) -> int:
    config = load_config(args.config)
    state = load_state(config.state_file)
    print(json.dumps(state, ensure_ascii=False, indent=2))
    return 0


# --------------------------------------------------------------------------- entry point
def _setup_logging(level: str, verbose: bool) -> None:
    logging.basicConfig(
        level=logging.DEBUG if verbose else getattr(logging, level, logging.INFO),
        format="%(asctime)s %(levelname)-7s %(message)s",
        datefmt="%Y-%m-%d %H:%M:%S",
        stream=sys.stdout,
    )


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        description="Watch TaoPiaoPiao ticket sales and new screenings."
    )
    parser.add_argument("--config", default=DEFAULT_CONFIG, help="config JSON path")
    parser.add_argument("--verbose", action="store_true", help="debug logging")
    sub = parser.add_subparsers(dest="command", required=True)

    run = sub.add_parser("run", help="run the watcher loop")
    run.add_argument("--once", action="store_true", help="run one cycle and exit")
    run.add_argument("--no-notify", action="store_true", help="log events but do not send")
    run.set_defaults(func=cmd_run)

    check = sub.add_parser("check", help="one-shot inspection")
    check.add_argument("--save", action="store_true", help="write the current baseline")
    check.add_argument("--notify", action="store_true", help="send events that would fire")
    check.add_argument("--schedules", action="store_true", help="show current matching schedules")
    check.set_defaults(func=cmd_check)

    find_movie = sub.add_parser("find-movie", help="search movies in a city")
    find_movie.add_argument("name", nargs="?", default="")
    find_movie.add_argument("--city", default="", help="TaoPiaoPiao city code, e.g. 310100")
    find_movie.set_defaults(func=cmd_find_movie)

    find_cinema = sub.add_parser("find-cinema", help="search cinemas near a point")
    find_cinema.add_argument("name", nargs="?", default="")
    find_cinema.add_argument("--city", default="", help="TaoPiaoPiao city code, e.g. 310100")
    find_cinema.add_argument("--lat", type=float, default=0.0)
    find_cinema.add_argument("--lng", type=float, default=0.0)
    find_cinema.set_defaults(func=cmd_find_cinema)

    test_notify = sub.add_parser("test-notify", help="send a test push")
    test_notify.set_defaults(func=cmd_test_notify)

    state = sub.add_parser("state", help="print the saved state")
    state.set_defaults(func=cmd_state)

    return parser


def main(argv: list[str] | None = None) -> int:
    parser = build_parser()
    args = parser.parse_args(argv)
    try:
        return int(args.func(args))
    except ConfigError as exc:
        print(f"Config error: {exc}", file=sys.stderr)
        return 2
    except KeyboardInterrupt:
        return 130
    except TppError as exc:
        print(f"TaoPiaoPiao error: {exc}", file=sys.stderr)
        return 1


if __name__ == "__main__":
    raise SystemExit(main())
