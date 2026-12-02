import json
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

import web_server
from tpp_watcher import load_config, save_state


class SimulationTests(unittest.TestCase):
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
                    "watches": [
                        {
                            "id": "w",
                            "movie": {"name": "未来影片", "id": "555"},
                            "cinemas": [
                                {
                                    "id": "77759",
                                    "name": "中影紫荆国际影城4K激光IMAX（环球中心旗舰店）",
                                }
                            ],
                            "notify_on": ["new_screening"],
                            "format_filter": ["IMAX"],
                            "only_sellable": True,
                            "enabled": True,
                        }
                    ],
                    "notify": {"providers": []},
                }
            ),
            encoding="utf-8",
        )
        config = load_config(self.config_path)
        watch = config.watches[0]
        self.state_path = self.root / "data" / "state.json"
        save_state(
            self.state_path,
            {
                "version": 1,
                "watches": {
                    watch.id: {
                        "fingerprint": watch.fingerprint(
                            config.date_window_days, config.city.code
                        ),
                        "movie_status": {
                            "id": watch.movie_id,
                            "on_sale": False,
                            "available_schedule_count": 0,
                            "available_cinema_count": 0,
                            "open_time": "2026-12-16",
                            "show_marks": [],
                        },
                        "cinemas": {
                            "77759": {"schedule_ids": [], "last_ok": ""}
                        },
                        "last_check": "",
                    }
                },
            },
        )
        self.service = web_server.WatcherService(self.config_path)

    def tearDown(self):
        self.temp.cleanup()

    def _simulate(self):
        with patch.object(
            web_server,
            "fetch_mobile_upcoming",
            side_effect=AssertionError("simulation must not use the network"),
        ), patch.object(
            web_server,
            "fetch_showlist",
            side_effect=AssertionError("simulation must not use the network"),
        ):
            return self.service.simulate_watch("w")

    def test_matching_imax_schedule_triggers_and_is_filtered(self):
        result = self._simulate()

        self.assertTrue(result["matched"])
        self.assertEqual(result["events"][0]["kind"], "new_screening")
        self.assertEqual(len(result["matched_schedules"]), 1)
        self.assertIn("IMAX", result["matched_schedules"][0])
        self.assertEqual(len(result["filtered_schedules"]), 1)
        self.assertIn("普通", result["filtered_schedules"][0])
        self.assertIn("新增 IMAX", result["notification"]["title"])
        self.assertIn("模拟 IMAX", result["notification"]["markdown"])
        self.assertIn("✓", "\n".join(result["details"]))
        self.assertIn("✕", "\n".join(result["details"]))

    def test_simulation_does_not_modify_state(self):
        before = self.state_path.read_bytes()
        result = self._simulate()
        after = self.state_path.read_bytes()

        self.assertTrue(result["matched"])
        self.assertEqual(before, after)

    def test_simulation_can_run_before_first_scan(self):
        self.service.state = {"version": 1, "watches": {}}
        result = self._simulate()

        self.assertTrue(result["baseline_assumed"])
        self.assertTrue(result["matched"])
        self.assertEqual(result["events"][0]["kind"], "new_screening")

    def test_movie_on_sale_simulation(self):
        watch = self.service.config.watches[0]
        watch.notify_on = {"movie_on_sale"}
        watch.cinemas = []

        result = self._simulate()

        self.assertTrue(result["matched"])
        self.assertEqual(result["events"][0]["kind"], "movie_on_sale")
        self.assertIn("开始售票", result["summary"])
        self.assertIn("开始售票", result["notification"]["title"])

    def test_city_level_new_screening_simulation(self):
        watch = self.service.config.watches[0]
        watch.cinemas = []

        result = self._simulate()

        self.assertTrue(result["matched"])
        self.assertEqual(result["events"][0]["kind"], "new_city_screenings")
        self.assertIn("全城", result["summary"])

    def test_impossible_time_window_reports_no_match(self):
        watch = self.service.config.watches[0]
        watch.time_after = "20:00"
        watch.time_before = "19:00"

        result = self._simulate()

        self.assertFalse(result["matched"])
        self.assertIn("没有通过", result["summary"])
        self.assertEqual(result["notification"], None)


if __name__ == "__main__":
    unittest.main()
