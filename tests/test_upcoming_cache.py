import json
import tempfile
import unittest
from datetime import timedelta
from pathlib import Path
from unittest.mock import patch

import web_server
from tpp_watcher import now_for


class UpcomingCacheTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.root = Path(self.temp.name)
        self.config_path = self.root / "config.json"
        self.config_path.write_text(
            json.dumps(
                {
                    "city": {
                        "name": "上海",
                        "code": "310100",
                        "lat": 31.2304,
                        "lng": 121.4737,
                    },
                    "state_file": "data/state.json",
                    "interval_seconds": 1800,
                    "upcoming_refresh_minutes": 60,
                    "watches": [],
                    "notify": {"providers": []},
                }
            ),
            encoding="utf-8",
        )
        self.service = web_server.WatcherService(self.config_path)
        today = now_for(self.service.config).date()
        self.films = [
            {
                "id": "111",
                "name": "缓存影片",
                "release_date": (today + timedelta(days=2)).isoformat(),
                "poster": "https://img.alicdn.com/poster.jpg",
                "on_sale": None,
                "want_count": 10,
                "remark": "",
            },
            {
                "id": "222",
                "name": "稍后影片",
                "release_date": (today + timedelta(days=20)).isoformat(),
                "poster": "",
                "on_sale": None,
                "want_count": 0,
                "remark": "",
            },
        ]

    def tearDown(self):
        self.temp.cleanup()

    def _fetch(self, *args, **kwargs):
        return [dict(film) for film in self.films]

    def test_first_read_seeds_cache_and_later_reads_are_local(self):
        with patch.object(
            web_server, "fetch_mobile_upcoming", side_effect=self._fetch
        ) as fetch:
            first = self.service.upcoming(30)
            second = self.service.upcoming(30)

        self.assertEqual(fetch.call_count, 1)
        self.assertEqual([film["id"] for film in first["films"]], ["111", "222"])
        self.assertEqual([film["id"] for film in second["films"]], ["111", "222"])
        self.assertTrue(first["from_cache"])
        self.assertTrue(self.service._upcoming_cache_path.exists())

        with patch.object(
            web_server, "fetch_mobile_upcoming", side_effect=self._fetch
        ) as fetch_after_restart:
            restarted = web_server.WatcherService(self.config_path)
            cached = restarted.upcoming(30)
            self.assertEqual(fetch_after_restart.call_count, 0)

        self.assertEqual([film["id"] for film in cached["films"]], ["111", "222"])
        self.assertTrue(cached["from_cache"])

    def test_days_filter_uses_same_cache(self):
        with patch.object(
            web_server, "fetch_mobile_upcoming", side_effect=self._fetch
        ) as fetch:
            self.service.upcoming(30)
            narrow = self.service.upcoming(7)

        self.assertEqual(fetch.call_count, 1)
        self.assertEqual([film["id"] for film in narrow["films"]], ["111"])

    def test_manual_refresh_updates_cache(self):
        refreshed = [
            {
                "id": "333",
                "name": "新缓存影片",
                "release_date": self.films[0]["release_date"],
                "poster": "",
                "on_sale": True,
                "want_count": 20,
                "remark": "",
            }
        ]

        with patch.object(
            web_server, "fetch_mobile_upcoming", side_effect=self._fetch
        ) as fetch:
            self.service.upcoming(30)
            with patch.object(
                web_server,
                "fetch_mobile_upcoming",
                side_effect=lambda *args, **kwargs: [dict(refreshed[0])],
            ):
                result = self.service.upcoming(30, refresh=True)

        self.assertEqual(fetch.call_count, 1)
        self.assertFalse(result["from_cache"])
        self.assertEqual([film["id"] for film in result["films"]], ["333"])

        restarted = web_server.WatcherService(self.config_path)
        self.assertEqual(
            [film["id"] for film in restarted.upcoming(30)["films"]], ["333"]
        )

    def test_refresh_failure_keeps_serving_cached_films(self):
        with patch.object(
            web_server, "fetch_mobile_upcoming", side_effect=self._fetch
        ):
            self.service.upcoming(30)

        with patch.object(
            web_server,
            "fetch_mobile_upcoming",
            side_effect=web_server.MobileUpcomingError("mobile unavailable"),
        ), patch.object(
            web_server,
            "fetch_showlist",
            side_effect=web_server.ShowlistError("pc unavailable"),
        ):
            result = self.service.upcoming(30, refresh=True)

        self.assertTrue(result["from_cache"])
        self.assertIn("pc unavailable", result["error"])
        self.assertEqual([film["id"] for film in result["films"]], ["111", "222"])

    def test_due_refresh_updates_cache(self):
        with patch.object(
            web_server, "fetch_mobile_upcoming", side_effect=self._fetch
        ) as fetch:
            self.service.upcoming(30)
            self.service._upcoming_cache_data["fetched_at"] = (
                now_for(self.service.config) - timedelta(minutes=90)
            ).isoformat()
            self.service.refresh_upcoming_if_due()

        self.assertEqual(fetch.call_count, 2)

    def test_zero_refresh_minutes_disables_automatic_refresh(self):
        raw = json.loads(self.config_path.read_text(encoding="utf-8"))
        raw["upcoming_refresh_minutes"] = 0
        self.config_path.write_text(json.dumps(raw), encoding="utf-8")
        service = web_server.WatcherService(self.config_path)

        with patch.object(
            web_server, "fetch_mobile_upcoming", side_effect=self._fetch
        ) as fetch:
            service.upcoming(30)
            service._upcoming_cache_data["fetched_at"] = (
                now_for(service.config) - timedelta(days=1)
            ).isoformat()
            service.refresh_upcoming_if_due()

        self.assertEqual(fetch.call_count, 1)

    def test_city_change_forces_a_refresh(self):
        with patch.object(
            web_server, "fetch_mobile_upcoming", side_effect=self._fetch
        ) as fetch:
            self.service.upcoming(30)
            self.service._upcoming_cache_data["city_code"] = "110100"
            self.service.upcoming(30)

        self.assertEqual(fetch.call_count, 2)


if __name__ == "__main__":
    unittest.main()
