"""Parse TaoPiaoPiao's PC show list for upcoming films.

The PC page https://dianying.taobao.com/showList.htm contains both "正在热映"
and "即将上映" sections. Each movie card is rendered server-side, so we can
extract the id, title, poster, release date and basic metadata without a
browser or an mtop signature.

The HTML structure is intentionally parsed leniently: card boundaries are the
`movie-card-wrap` divs, and a card is considered upcoming when it contains a
`movie-card-soon` link (e.g. "上映时间2026-12-04 09:00").
"""

from __future__ import annotations

import html
import logging
import re
import time
import urllib.error
import urllib.request
from datetime import date, datetime, timedelta
from typing import Any

LOG = logging.getLogger(__name__)

SHOWLIST_URL = "https://dianying.taobao.com/showList.htm?n_s=new&city={city}"
DEFAULT_UA = (
    "Mozilla/5.0 (Windows NT 10.0; Win64; x64) "
    "AppleWebKit/537.36 (KHTML, like Gecko) Chrome/126 Safari/537.36"
)
CACHE_TTL_SECONDS = 600
_CACHE: dict[str, tuple[float, list[dict[str, Any]]]] = {}


class ShowlistError(RuntimeError):
    pass


def _clean(value: str) -> str:
    value = re.sub(r"<[^>]+>", " ", value or "")
    value = html.unescape(value)
    return " ".join(value.split()).strip()


def high_quality_poster(url: str) -> str:
    """Upgrade the PC page's 160x240 thumbnail to the mobile 320x320 webp."""
    if not url:
        return ""
    marker = "/bao/uploaded/"
    if marker in url:
        path = url.split(marker, 1)[1]
        path = re.sub(r"_160x240\.jpg.*$", "", path)
        return f"https://gw.alicdn.com/{path}_320x320Q75.jpg_.webp"
    return url


def _extract_info(chunk: str) -> dict[str, str]:
    info_html = ""
    match = re.search(r'<div class="movie-card-list">(.*?)</div>', chunk, re.S)
    if match:
        info_html = match.group(1)
    info: dict[str, str] = {}
    for raw in re.findall(r"<span>(.*?)</span>", info_html, re.S):
        text = _clean(raw)
        if "：" in text:
            key, value = text.split("：", 1)
            info[key.strip()] = value.strip()
        elif ":" in text:
            key, value = text.split(":", 1)
            info[key.strip()] = value.strip()
    return info


def _parse_release_date(text: str) -> date | None:
    # "上映时间2026-12-04 09:00" / "上映时间2026-12-04" / "上映时间2026"
    match = re.search(r"(\d{4})(?:-(\d{1,2})(?:-(\d{1,2}))?)?", text or "")
    if not match:
        return None
    year = int(match.group(1))
    month = match.group(2)
    day = match.group(3)
    if not month or not day:
        return None
    try:
        return date(year, int(month), int(day))
    except ValueError:
        return None


def parse_showlist_html(text: str) -> list[dict[str, Any]]:
    """Return every dated movie card from the page (no date filtering)."""
    if "movie-card-wrap" not in text:
        raise ShowlistError("TaoPiaoPiao show list did not contain any movie cards")

    films: list[dict[str, Any]] = []
    seen: set[str] = set()
    for chunk in text.split('<div class="movie-card-wrap">')[1:]:
        id_match = re.search(r"showId=(\d+)", chunk)
        if not id_match:
            continue
        show_id = id_match.group(1)
        if show_id in seen:
            continue

        soon_match = re.search(r'class="movie-card-soon">(.*?)</a>', chunk, re.S)
        if not soon_match:
            continue  # currently showing, not upcoming
        release_text = _clean(soon_match.group(1))
        release_date = _parse_release_date(release_text)
        if release_date is None:
            continue

        name_match = re.search(r'<span class="bt-l">(.*?)</span>', chunk, re.S)
        name = _clean(name_match.group(1)) if name_match else ""
        if not name:
            continue

        poster_match = re.search(
            r'(?:data-src|src)="(https://img\.alicdn\.com/[^"]+)"', chunk
        )
        poster = html.unescape(poster_match.group(1)) if poster_match else ""
        info = _extract_info(chunk)
        seen.add(show_id)
        films.append(
            {
                "id": show_id,
                "name": name,
                "release_date": release_date.isoformat(),
                "release_text": release_text,
                "poster": poster,
                "director": info.get("导演", ""),
                "actors": info.get("主演", ""),
                "genre": info.get("类型", ""),
                "region": info.get("地区", ""),
                "language": info.get("语言", ""),
                "duration": info.get("片长", ""),
                "source": "showlist",
            }
        )
    films.sort(key=lambda item: (item["release_date"], item["name"]))
    return films


def filter_upcoming(
    films: list[dict[str, Any]],
    days: int = 30,
    today: date | None = None,
) -> list[dict[str, Any]]:
    today = today or date.today()
    end = today + timedelta(days=days)
    selected = []
    for film in films:
        try:
            release = date.fromisoformat(film["release_date"])
        except (KeyError, ValueError):
            continue
        if today <= release <= end:
            selected.append(film)
    return selected


def fetch_showlist(city_code: str, timeout: float = 20.0) -> list[dict[str, Any]]:
    """Fetch and parse the show list, with a 10-minute in-process cache."""
    key = str(city_code)
    now = time.monotonic()
    cached = _CACHE.get(key)
    if cached and now - cached[0] < CACHE_TTL_SECONDS:
        return cached[1]

    url = SHOWLIST_URL.format(city=key)
    request = urllib.request.Request(
        url,
        headers={
            "User-Agent": DEFAULT_UA,
            "Referer": "https://dianying.taobao.com/",
            "Accept": "text/html,application/xhtml+xml",
        },
    )
    try:
        with urllib.request.urlopen(request, timeout=timeout) as response:
            raw = response.read()
            encoding = response.headers.get_content_charset() or "utf-8"
            text = raw.decode(encoding, "replace")
        films = parse_showlist_html(text)
        _CACHE[key] = (now, films)
        return films
    except (urllib.error.URLError, urllib.error.HTTPError, ShowlistError, OSError) as exc:
        # Serve a stale cache rather than an empty UI if the page is temporarily blocked.
        if cached:
            LOG.warning("Show list refresh failed (%s); using cached data", exc)
            return cached[1]
        raise ShowlistError(f"Could not load the TaoPiaoPiao show list: {exc}") from exc


def upcoming_films(city_code: str, days: int = 30) -> list[dict[str, Any]]:
    return filter_upcoming(fetch_showlist(city_code), days=days)
