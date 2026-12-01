"""TaoPiaoPiao H5 API client.

This uses the same public H5 gateway the TaoPiaoPiao web app uses:
  https://h5api.m.taobao.com/h5/{api}/{version}/

It only reads movie/cinema/schedule metadata. It does not log in, lock seats,
create orders, or bypass captchas.

The signing scheme is the standard Taobao H5 one:
  sign = md5(token + "&" + t + "&" + appKey + "&" + data)

The first request returns FAIL_SYS_TOKEN_EMPTY and sets the `_m_h5_tk` cookie;
the next request signs with that token and succeeds. The client keeps the
cookie jar so a long-running process normally makes one HTTP request per call.
"""

from __future__ import annotations

import hashlib
import http.cookiejar
import json
import logging
import random
import time
import urllib.error
import urllib.parse
import urllib.request
from typing import Any

LOG = logging.getLogger(__name__)

APP_KEY = "12574478"
H5_BASE = "https://h5api.m.taobao.com/h5/{api}/{version}/"
DEFAULT_UA = (
    "Mozilla/5.0 (iPhone; CPU iPhone OS 16_0 like Mac OS X) "
    "AppleWebKit/605.1.15 (KHTML, like Gecko) Version/16.0 Mobile/15E148 Safari/604.1"
)

# Ret/response fragments that mean "try again later" rather than "bad config".
TRAFFIC_MARKERS = (
    "FAIL_SYS_TRAFFIC_LIMIT",
    "FAIL_SYS_ACCESS_DENIED",
    "RGV587_ERROR",
    "RGV587",
    "FAIL_SYS_USER_VALIDATE",
)
TOKEN_MARKERS = ("FAIL_SYS_TOKEN_EMPTY", "FAIL_SYS_TOKEN_EXOIRED", "FAIL_SYS_TOKEN_EXPIRED")
SUCCESS_MARKER = "SUCCESS"


class TppError(RuntimeError):
    """A non-retryable TaoPiaoPiao API/config error."""


class TppTrafficError(TppError):
    """Rate limit / anti-bot response. The caller should back off."""


def _as_list(value: Any) -> list[Any]:
    if isinstance(value, list):
        return value
    if value is None:
        return []
    return [value]


def _ret_text(response: dict[str, Any]) -> str:
    return " ".join(str(x) for x in _as_list(response.get("ret")))


def _is_success(response: dict[str, Any]) -> bool:
    return SUCCESS_MARKER in _ret_text(response)


class TppClient:
    def __init__(
        self,
        platform: int = 2,
        timeout: float = 20.0,
        min_interval: float = 1.2,
        user_agent: str = DEFAULT_UA,
    ) -> None:
        self.platform = platform
        self.timeout = timeout
        self.min_interval = min_interval
        self.user_agent = user_agent
        self.cookies = http.cookiejar.CookieJar()
        self.opener = urllib.request.build_opener(
            urllib.request.HTTPCookieProcessor(self.cookies)
        )
        self._last_request_at = 0.0

    # ------------------------------------------------------------------ tokens
    def _token(self) -> str:
        for cookie in self.cookies:
            if cookie.name == "_m_h5_tk":
                return cookie.value.split("_", 1)[0]
        return ""

    def _wait_for_slot(self) -> None:
        if self.min_interval <= 0:
            return
        elapsed = time.monotonic() - self._last_request_at
        if elapsed < self.min_interval:
            time.sleep(self.min_interval - elapsed + random.uniform(0, 0.25))
        self._last_request_at = time.monotonic()

    def _http_get(self, url: str) -> str:
        request = urllib.request.Request(
            url,
            headers={
                "User-Agent": self.user_agent,
                "Referer": "https://h5.m.taopiaopiao.com/",
                "Origin": "https://h5.m.taopiaopiao.com",
                "Accept": "*/*",
            },
        )
        self._wait_for_slot()
        try:
            with self.opener.open(request, timeout=self.timeout) as response:
                return response.read().decode("utf-8", "replace")
        except urllib.error.HTTPError as exc:
            body = exc.read().decode("utf-8", "replace")[:500]
            if exc.code in (403, 429, 502, 503, 504):
                raise TppTrafficError(
                    f"HTTP {exc.code} from TaoPiaoPiao: {body}"
                ) from exc
            raise TppError(f"HTTP {exc.code} from TaoPiaoPiao: {body}") from exc
        except urllib.error.URLError as exc:
            raise TppError(f"Network error talking to TaoPiaoPiao: {exc.reason}") from exc

    def call(self, api: str, data: dict[str, Any], version: str = "1.0") -> dict[str, Any]:
        """Call an mtop API and return the parsed JSON response."""
        data_text = json.dumps(data, ensure_ascii=False, separators=(",", ":"))
        last_response: dict[str, Any] = {}

        for attempt in range(4):
            timestamp = str(int(time.time() * 1000))
            sign = hashlib.md5(
                f"{self._token()}&{timestamp}&{APP_KEY}&{data_text}".encode("utf-8")
            ).hexdigest()
            params = {
                "jsv": "2.7.4",
                "appKey": APP_KEY,
                "t": timestamp,
                "sign": sign,
                "api": api,
                "v": version,
                "type": "originaljson",
                "dataType": "json",
                "data": data_text,
            }
            url = H5_BASE.format(api=api, version=version) + "?" + urllib.parse.urlencode(params)
            raw = self._http_get(url)
            try:
                response = json.loads(raw)
            except json.JSONDecodeError as exc:
                raise TppError(f"Non-JSON response from {api}: {raw[:300]}") from exc

            last_response = response
            ret = _ret_text(response)
            LOG.debug("%s v%s ret=%s", api, version, ret or "<empty>")

            if _is_success(response):
                return response
            if any(marker in ret for marker in TOKEN_MARKERS):
                # The gateway just planted a new token cookie. Retry with it.
                if attempt < 3:
                    continue
                raise TppError(f"TaoPiaoPiao token did not stabilise: {ret}")
            if any(marker in ret for marker in TRAFFIC_MARKERS):
                raise TppTrafficError(f"TaoPiaoPiao rate limit / anti-bot: {ret}")
            raise TppError(f"{api} v{version} failed: {ret or raw[:300]}")

        ret = _ret_text(last_response)
        raise TppError(f"{api} v{version} failed after token retries: {ret}")

    # ------------------------------------------------------------- high-level
    @staticmethod
    def _return_value(response: dict[str, Any]) -> Any:
        return (response.get("data") or {}).get("returnValue")

    def get_city_movies(self, city_code: str) -> list[dict[str, Any]]:
        """All movies TaoPiaoPiao knows for a city, with schedule counts.

        platform=1 is the variant that includes availableScheduleCount and
        availableCinemaCount, which we use for the "on sale" transition.
        """
        response = self.call(
            "mtop.film.MtopShowAPI.getShowsByCityCode",
            {"citycode": str(city_code), "platform": 1},
            "4.0",
        )
        value = self._return_value(response)
        return value if isinstance(value, list) else []

    def get_soon_shows(self, city_code: str) -> list[dict[str, Any]]:
        """Upcoming movies for a city (includes films not in the main list)."""
        response = self.call(
            "mtop.film.MtopShowAPI.getAllCitySoonShows",
            {"citycode": str(city_code), "platform": 2},
            "1.0",
        )
        value = self._return_value(response)
        return value if isinstance(value, list) else []

    def get_now_shows(self, city_code: str) -> list[dict[str, Any]]:
        response = self.call(
            "mtop.film.MtopShowAPI.getAllCityNowShows",
            {"citycode": str(city_code), "platform": 2},
            "1.0",
        )
        value = self._return_value(response)
        return value if isinstance(value, list) else []

    def get_movie_detail(self, show_id: str) -> dict[str, Any]:
        response = self.call(
            "mtop.film.MtopShowAPI.getExtendShowById",
            {"showid": str(show_id)},
            "5.4",
        )
        value = self._return_value(response)
        return value if isinstance(value, dict) else {}

    def search_cinemas(
        self,
        city_code: str,
        keyword: str,
        latitude: float,
        longitude: float,
    ) -> list[dict[str, Any]]:
        response = self.call(
            "mtop.film.MtopSearchAPI.searchCinemas",
            {
                "platform": self.platform,
                "cityCode": str(city_code),
                "latitude": latitude,
                "longitude": longitude,
                "keyword": keyword,
            },
            "7.5",
        )
        cinemas = (response.get("data") or {}).get("cinemas")
        return cinemas if isinstance(cinemas, list) else []

    def get_cinema_list(
        self,
        city_code: str,
        latitude: float,
        longitude: float,
        page: int = 1,
        page_size: int = 50,
    ) -> list[dict[str, Any]]:
        response = self.call(
            "mtop.film.MtopCinemaAPI.getCinemaListInPage",
            {
                "platform": self.platform,
                "cityCode": str(city_code),
                "latitude": latitude,
                "longitude": longitude,
                "pageNum": page,
                "pageSize": page_size,
            },
            "8.0",
        )
        value = self._return_value(response) or {}
        cinemas = value.get("cinemas") if isinstance(value, dict) else None
        return cinemas if isinstance(cinemas, list) else []

    def get_cinema_schedules(self, cinema_id: str) -> dict[str, Any]:
        """All current/future schedules for one cinema.

        The response's `showScheduleMap` is keyed by show id and contains
        several days per show. One request covers every movie at that cinema.
        """
        response = self.call(
            "mtop.film.MtopScheduleAPI.getNewCinemaSchedules",
            {"platform": self.platform, "cinemaId": str(cinema_id)},
            "2.0",
        )
        value = self._return_value(response)
        if not isinstance(value, dict) or "showScheduleMap" not in value:
            raise TppError("TaoPiaoPiao cinema schedule response was incomplete")
        return value
