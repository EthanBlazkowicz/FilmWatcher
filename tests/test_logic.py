import unittest
from datetime import datetime, timedelta, timezone
from pathlib import Path

from notifier import Notification
from tpp_watcher import (
    Cinema,
    City,
    Config,
    Watch,
    build_notification,
    evaluate_watch,
    extract_schedules,
    movie_status,
    resolve_movie,
    resolve_movie_with_detail,
    seconds_until_next_slot,
)


def make_config(watches, date_window_days=60):
    return Config(
        city=City("上海", "310100", 31.2304, 121.4737),
        watches=watches,
        providers=[],
        state_file=Path("state.json"),
        date_window_days=date_window_days,
        timezone="Asia/Shanghai",
    )


def make_movie(**overrides):
    movie = {
        "id": "123456",
        "showName": "测试影片",
        "hasSchedule": True,
        "availableScheduleCount": 10,
        "availableCinemaCount": 3,
        "openTime": "2026-12-20",
        "soldType": "PRE",
        "showMarks": ["IMAX 2D"],
        "poster": "i1/test-poster.jpg",
    }
    movie.update(overrides)
    return movie


def schedule_payload(schedule_id="new", hall="测试 IMAX 厅", version="原版 IMAX2D", price=9900):
    return {
        "showScheduleMap": {
            "123456": [
                {
                    "dateDesc": "周日12-20",
                    "scheduleVos": [
                        {
                            "scheduleId": schedule_id,
                            "showTime": "2026-12-20 19:00:00",
                            "openTime": "19:00",
                            "closeTime": "21:30",
                            "hallName": hall,
                            "showVersion": version,
                            "tradePrice": price,
                            "sellFlag": 0,
                            "zeroSchedule": False,
                        }
                    ],
                }
            ]
        }
    }


NOW = datetime(2026, 12, 2, 12, 0, tzinfo=timezone(timedelta(hours=8)))


class MovieStatusTests(unittest.TestCase):
    def test_not_on_sale_without_schedule(self):
        status = movie_status(make_movie(hasSchedule=False, availableScheduleCount=None))
        self.assertFalse(status["on_sale"])

    def test_not_on_sale_with_zero_schedules(self):
        status = movie_status(make_movie(hasSchedule=True, availableScheduleCount=0))
        self.assertFalse(status["on_sale"])

    def test_on_sale_with_schedules(self):
        status = movie_status(make_movie())
        self.assertTrue(status["on_sale"])

    def test_soon_list_fallback_without_count(self):
        status = movie_status(
            make_movie(hasSchedule=True, availableScheduleCount=None, availableCinemaCount=None)
        )
        self.assertTrue(status["on_sale"])

    def test_string_false_has_schedule_is_not_on_sale(self):
        status = movie_status(
            make_movie(hasSchedule="false", availableScheduleCount="10")
        )
        self.assertFalse(status["on_sale"])


class ResolveMovieTests(unittest.TestCase):
    def test_exact_name(self):
        watch = Watch("w", "测试影片", "")
        index = {
            "123456": make_movie(),
            "123457": make_movie(id="123457", showName="测试影片2"),
        }
        self.assertEqual(resolve_movie(watch, index)["id"], "123456")

    def test_ambiguous_partial_returns_none(self):
        watch = Watch("w", "测", "")
        index = {
            "123456": make_movie(),
            "123457": make_movie(id="123457", showName="测试影片2"),
        }
        self.assertIsNone(resolve_movie(watch, index))


class FilterTests(unittest.TestCase):
    def test_imax_filter(self):
        watch = Watch("w", "测试影片", "123456", format_filter=["IMAX"], notify_on={"new_screening"})
        items = extract_schedules(schedule_payload(), "123456", watch, NOW, 60)
        self.assertEqual(len(items), 1)
        self.assertEqual(items[0]["schedule_id"], "new")

    def test_non_imax_filtered_out(self):
        watch = Watch("w", "测试影片", "123456", format_filter=["IMAX"], notify_on={"new_screening"})
        items = extract_schedules(
            schedule_payload(hall="2号厅", version="原版 2D"), "123456", watch, NOW, 60
        )
        self.assertEqual(items, [])

    def test_date_window(self):
        watch = Watch("w", "测试影片", "123456", notify_on={"new_screening"})
        items = extract_schedules(schedule_payload(), "123456", watch, NOW, 1)
        self.assertEqual(items, [])

    def test_non_sellable_filtered_out(self):
        watch = Watch("w", "测试影片", "123456", notify_on={"new_screening"}, only_sellable=True)
        payload = schedule_payload()
        payload["showScheduleMap"]["123456"][0]["scheduleVos"][0]["sellFlag"] = 1
        items = extract_schedules(payload, "123456", watch, NOW, 60)
        self.assertEqual(items, [])


class EvaluateTests(unittest.TestCase):
    def test_first_run_is_baseline(self):
        watch = Watch("w", "测试影片", "123456", notify_on={"movie_on_sale"})
        config = make_config([watch])
        events, new_state, baseline = evaluate_watch(
            watch, make_movie(), None, {}, config, NOW
        )
        self.assertTrue(baseline)
        self.assertEqual(events, [])
        self.assertTrue(new_state["movie_status"]["on_sale"])

    def test_on_sale_transition(self):
        watch = Watch("w", "测试影片", "123456", notify_on={"movie_on_sale"})
        config = make_config([watch])
        state = {
            "fingerprint": watch.fingerprint(config.date_window_days, config.city.code),
            "movie_status": {"on_sale": False},
            "cinemas": {},
        }
        events, _, baseline = evaluate_watch(
            watch, make_movie(), state, {}, config, NOW
        )
        self.assertFalse(baseline)
        self.assertEqual([event.kind for event in events], ["movie_on_sale"])

    def test_no_repeat_when_already_on_sale(self):
        watch = Watch("w", "测试影片", "123456", notify_on={"movie_on_sale"})
        config = make_config([watch])
        state = {
            "fingerprint": watch.fingerprint(config.date_window_days, config.city.code),
            "movie_status": {"on_sale": True},
            "cinemas": {},
        }
        events, _, _ = evaluate_watch(watch, make_movie(), state, {}, config, NOW)
        self.assertEqual(events, [])

    def test_new_screening_after_baseline(self):
        cinema = Cinema("99999", "测试影院")
        watch = Watch(
            "w", "测试影片", "123456",
            cinemas=[cinema], notify_on={"new_screening"}, format_filter=["IMAX"],
        )
        config = make_config([watch])
        state = {
            "fingerprint": watch.fingerprint(config.date_window_days, config.city.code),
            "movie_status": {"on_sale": True},
            "cinemas": {"99999": {"schedule_ids": ["old"]}},
        }
        events, new_state, baseline = evaluate_watch(
            watch, make_movie(), state, {"99999": schedule_payload()}, config, NOW
        )
        self.assertFalse(baseline)
        self.assertEqual(len(events), 1)
        self.assertEqual(events[0].kind, "new_screening")
        self.assertEqual(events[0].schedules[0]["schedule_id"], "new")
        self.assertEqual(new_state["cinemas"]["99999"]["schedule_ids"], ["new"])

    def test_new_cinema_is_baseline_only(self):
        cinema = Cinema("99999", "测试影院")
        watch = Watch("w", "测试影片", "123456", cinemas=[cinema], notify_on={"new_screening"})
        config = make_config([watch])
        state = {
            "fingerprint": watch.fingerprint(config.date_window_days, config.city.code),
            "movie_status": {"on_sale": True},
            "cinemas": {},
        }
        events, new_state, _ = evaluate_watch(
            watch, make_movie(), state, {"99999": schedule_payload()}, config, NOW
        )
        self.assertEqual(events, [])
        self.assertEqual(new_state["cinemas"]["99999"]["schedule_ids"], ["new"])


class DetailFallbackTests(unittest.TestCase):
    def test_detail_fallback_keeps_poster(self):
        class FakeClient:
            def get_movie_detail(self, movie_id):
                return {
                    "id": movie_id,
                    "showName": "测试影片",
                    "hasSchedule": False,
                    "poster": "i1/test-poster.jpg",
                }

        watch = Watch("w", "测试影片", "123456")
        movie = resolve_movie_with_detail(FakeClient(), watch, {})
        self.assertEqual(movie["poster"], "i1/test-poster.jpg")


class ScheduleTests(unittest.TestCase):
    def test_aligned_to_30_minute_clock_slots(self):
        config = make_config([Watch("w", "测试影片", "123456")])
        config.interval_seconds = 1800
        config.align_to_clock = True
        at_0141 = datetime(2026, 12, 2, 1, 41, 0, tzinfo=timezone(timedelta(hours=8)))
        at_0200 = datetime(2026, 12, 2, 2, 0, 0, tzinfo=timezone(timedelta(hours=8)))
        self.assertAlmostEqual(seconds_until_next_slot(config, at_0141), 1140, delta=0.01)
        self.assertAlmostEqual(seconds_until_next_slot(config, at_0200), 1800, delta=0.01)

    def test_non_aligned_uses_interval(self):
        config = make_config([Watch("w", "测试影片", "123456")])
        config.interval_seconds = 1800
        config.jitter_seconds = 0
        config.align_to_clock = False
        at_0141 = datetime(2026, 12, 2, 1, 41, 0, tzinfo=timezone(timedelta(hours=8)))
        self.assertAlmostEqual(seconds_until_next_slot(config, at_0141), 1800, delta=0.01)

    def test_city_is_part_of_fingerprint(self):
        watch = Watch("w", "测试影片", "123456")
        self.assertNotEqual(
            watch.fingerprint(60, "310100"),
            watch.fingerprint(60, "110100"),
        )


class NotificationTests(unittest.TestCase):
    def test_rendering(self):
        note = Notification(
            "《测试影片》新增 IMAX 场次",
            ["影院：测试影院", "12-20 19:00 · IMAX 厅"],
            "https://example.com",
        )
        markdown = note.markdown()
        html = note.html()
        plain = note.plain()
        self.assertIn("《测试影片》", markdown)
        self.assertIn("[查看详情](https://example.com)", markdown)
        self.assertIn("<li>影院：测试影院</li>", html)
        self.assertIn("https://example.com", plain)

    def test_build_notification_has_link(self):
        cinema = Cinema("99999", "测试影院")
        watch = Watch("w", "测试影片", "123456", cinemas=[cinema], notify_on={"new_screening"})
        config = make_config([watch])
        movie = make_movie()
        status = movie_status(movie)
        from tpp_watcher import Event
        item = extract_schedules(schedule_payload(), "123456", watch, NOW, 60)[0]
        note = build_notification(
            [Event("new_screening", watch, movie, status, cinema=cinema, schedules=[item])],
            watch,
            config,
        )
        self.assertIn("showid=123456", note.link)
        self.assertTrue(any("12-20 19:00" in line for line in note.lines))


if __name__ == "__main__":
    unittest.main()
