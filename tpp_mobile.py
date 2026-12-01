"""Upcoming films from TaoPiaoPiao's mobile H5 CMS.

The mobile page uses the `mtop.film.life.aristotle.get` CMS endpoint with
pattern `outer_soonshow`. It returns ten films per page and a `more` flag;
pagination is done with a `dr` target containing the layer/section node ids and
`{pageSize: 10, pageIndex: N}`.

Besides being the same source as the mobile "即将上映" tab, it gives 320x320
poster paths, which look much better than the PC page's 160x240 thumbnails.
"""

from __future__ import annotations

import json
import logging
from datetime import date, timedelta
from typing import Any

from tpp_api import TppClient, TppError, TppTrafficError

LOG = logging.getLogger(__name__)

PLATFORM = "8"
COMBO_CHANNEL = "109"
DM_CHANNEL = "damai@tppnewh5_h5"
COMPONENT_ID = "outer_home_soonshow"
MAX_PAGES = 12


class MobileUpcomingError(TppError):
    pass


def poster_url(path: str) -> str:
    """Turn the CMS poster path into the mobile page's 320x320 webp URL."""
    if not path:
        return ""
    if path.startswith("http://") or path.startswith("https://"):
        return path
    return f"https://gw.alicdn.com/{path}_320x320Q75.jpg_.webp"


def _as_int(value: Any) -> int | None:
    try:
        return int(value)
    except (TypeError, ValueError):
        return None


def _as_list(value: Any) -> list[Any]:
    if isinstance(value, list):
        return value
    if value in (None, ""):
        return []
    return [value]


def _find_component(nodes: list[dict[str, Any]]) -> tuple[str, str, dict[str, Any]] | None:
    def walk(node: dict[str, Any], parent_id: str = "") -> tuple[str, str, dict[str, Any]] | None:
        data = node.get("data") or {}
        if data.get("componentId") == COMPONENT_ID:
            return parent_id, str(data.get("nodeId") or ""), node
        for child in node.get("nodes") or []:
            found = walk(child, str(data.get("nodeId") or parent_id))
            if found:
                return found
        return None

    for node in nodes:
        found = walk(node)
        if found:
            return found
    return None


def _collect_movie_nodes(node: dict[str, Any]) -> list[dict[str, Any]]:
    data = node.get("data") or {}
    movies: list[dict[str, Any]] = []
    if str(node.get("level")) == "3" and data.get("id"):
        movies.append(data)
    for child in node.get("nodes") or []:
        movies.extend(_collect_movie_nodes(child))
    return movies


def _movie_from_cms(data: dict[str, Any]) -> dict[str, Any] | None:
    show_id = str(data.get("id") or "")
    name = str(data.get("showName") or "")
    if not show_id or not name:
        return None

    features = data.get("features") or {}
    release_text = str(
        features.get("openTime") or data.get("openDay") or data.get("openTime") or ""
    )
    release_date = str(data.get("openTime") or release_text[:10])
    if not release_date:
        return None

    has_schedule = str(data.get("hasSchedule") or "").lower() == "true"
    schedule_count = _as_int(data.get("availableScheduleCount"))
    cinema_count = _as_int(data.get("availableCinemaCount"))
    on_sale = bool(has_schedule and (schedule_count > 0 if schedule_count is not None else True))

    marks = [str(x) for x in _as_list(data.get("showVersion")) if str(x).strip()]
    if not marks and data.get("showMark"):
        marks = [str(data["showMark"])]

    return {
        "id": show_id,
        "name": name,
        "show_name_en": data.get("showNameEn") or "",
        "release_date": release_date,
        "release_text": release_text,
        "poster": poster_url(str(data.get("poster") or "")),
        "genre": data.get("type") or "",
        "region": data.get("country") or "",
        "language": data.get("language") or "",
        "duration": (f"{data.get('duration')}分钟" if data.get("duration") else ""),
        "director": data.get("director") or "",
        "actors": data.get("leadingRole") or "",
        "show_marks": marks,
        "has_schedule": has_schedule,
        "available_schedule_count": schedule_count,
        "available_cinema_count": cinema_count,
        "sold_type": data.get("soldType") or "",
        "on_sale": on_sale,
        "want_count": _as_int(data.get("wantCount")),
        "remark": data.get("remark") or "",
        "source": "mobile",
        "notify_default": "new_screening" if on_sale else "movie_on_sale",
    }


def _page_data(
    city_code: str,
    page_index: int,
    layer_id: str = "",
    section_id: str = "",
) -> dict[str, Any]:
    args = {
        "comboChannel": COMBO_CHANNEL,
        "comboCityId": str(city_code),
        "advertiseCode": "1,19,18,31,34",
        "advertiseType": 4071,
        "platform": PLATFORM,
        "dmChannel": DM_CHANNEL,
    }
    data: dict[str, Any] = {
        "args": json.dumps(args, separators=(",", ":")),
        "patternName": "outer_soonshow",
        "patternVersion": "1.0",
        "platform": PLATFORM,
        "comboChannel": COMBO_CHANNEL,
        "dmChannel": DM_CHANNEL,
    }
    if page_index > 1:
        data["dr"] = json.dumps(
            [
                {
                    "targetLayerId": layer_id,
                    "targetSectionId": section_id,
                    "targetArgs": {"pageSize": 10, "pageIndex": page_index},
                }
            ],
            separators=(",", ":"),
        )
    return data


def _more(component: dict[str, Any] | None) -> bool:
    if not component:
        return False
    return str(component.get("more") or "").lower() == "true"


def fetch_mobile_upcoming(
    client: TppClient,
    city_code: str,
    days: int = 30,
    max_pages: int = MAX_PAGES,
) -> list[dict[str, Any]]:
    """Fetch upcoming films from the mobile CMS, filtered to the next N days.

    Raises MobileUpcomingError if the first page cannot be read. Later page
    failures return the pages already collected.
    """
    today = date.today()
    end = today + timedelta(days=days)
    films: list[dict[str, Any]] = []
    seen: set[str] = set()
    layer_id = ""
    section_id = ""

    for page_index in range(1, max_pages + 1):
        try:
            response = client.call(
                "mtop.film.life.aristotle.get",
                _page_data(city_code, page_index, layer_id, section_id),
                "3.0",
            )
        except TppTrafficError:
            if page_index == 1:
                raise
            LOG.warning("Mobile upcoming page %s rate-limited; keeping %s films", page_index, len(films))
            break
        except TppError as exc:
            if page_index == 1:
                raise MobileUpcomingError(f"Mobile upcoming list failed: {exc}") from exc
            LOG.warning("Mobile upcoming page %s failed: %s", page_index, exc)
            break

        nodes = (response.get("data") or {}).get("nodes") or []
        found = _find_component(nodes)
        if not found:
            if page_index == 1:
                raise MobileUpcomingError("Mobile upcoming response had no outer_home_soonshow component")
            break
        new_layer, new_section, component = found
        layer_id = new_layer or layer_id
        section_id = new_section or section_id

        page_movies = []
        for node in nodes:
            page_movies.extend(_collect_movie_nodes(node))
        if not page_movies:
            break

        last_date: date | None = None
        for raw in page_movies:
            film = _movie_from_cms(raw)
            if film is None:
                continue
            try:
                release = date.fromisoformat(film["release_date"])
            except ValueError:
                continue
            if last_date is None or release > last_date:
                last_date = release
            if today <= release <= end and film["id"] not in seen:
                seen.add(film["id"])
                films.append(film)

        # The list is sorted by release date. Once this page is past the window
        # (and we have at least one page), stop early.
        if last_date is not None and last_date > end:
            break
        if not _more(component):
            break

    films.sort(key=lambda item: (item.get("release_date") or "", item.get("name") or ""))
    return films
