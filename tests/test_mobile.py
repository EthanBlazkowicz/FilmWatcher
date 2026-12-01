import unittest

from tpp_mobile import (
    _collect_movie_nodes,
    _find_component,
    _movie_from_cms,
    poster_url,
)


class MobileUpcomingTests(unittest.TestCase):
    def test_poster_url(self):
        self.assertEqual(
            poster_url("i2/O1CN01abc_!!6000000001836-2-alipicbeacon.png"),
            "https://gw.alicdn.com/i2/O1CN01abc_!!6000000001836-2-alipicbeacon.png_320x320Q75.jpg_.webp",
        )
        self.assertEqual(poster_url(""), "")

    def test_movie_from_cms(self):
        data = {
            "id": "123456",
            "showName": "测试影片",
            "openTime": "2026-12-04",
            "openDay": "2026-12-04 00:00:00",
            "poster": "i2/poster.png",
            "showVersion": ["IMAX2D", "2D"],
            "hasSchedule": "true",
            "availableScheduleCount": "99",
            "availableCinemaCount": "23",
            "soldType": "PRE",
            "type": "科幻,动作",
            "country": "美国",
            "duration": "166",
            "director": "导演",
            "leadingRole": "演员",
            "wantCount": "12345",
            "features": {"openTime": "2026-12-04 09:00"},
        }
        film = _movie_from_cms(data)
        self.assertIsNotNone(film)
        assert film is not None
        self.assertEqual(film["id"], "123456")
        self.assertEqual(film["release_date"], "2026-12-04")
        self.assertEqual(film["poster"], "https://gw.alicdn.com/i2/poster.png_320x320Q75.jpg_.webp")
        self.assertTrue(film["on_sale"])
        self.assertEqual(film["show_marks"], ["IMAX2D", "2D"])
        self.assertEqual(film["notify_default"], "new_screening")

    def test_release_date_from_full_datetime(self):
        film = _movie_from_cms(
            {
                "id": "1",
                "showName": "测试影片",
                "openTime": "2026-12-04 09:00:00",
                "hasSchedule": "false",
            }
        )
        assert film is not None
        self.assertEqual(film["release_date"], "2026-12-04")

    def test_not_on_sale(self):
        film = _movie_from_cms(
            {
                "id": "1",
                "showName": "未开售",
                "openTime": "2026-12-03",
                "hasSchedule": "false",
            }
        )
        assert film is not None
        self.assertFalse(film["on_sale"])
        self.assertEqual(film["notify_default"], "movie_on_sale")

    def test_component_tree(self):
        nodes = [
            {
                "level": "1",
                "data": {"nodeId": "layer-1"},
                "nodes": [
                    {
                        "level": "2",
                        "data": {"nodeId": "section-1", "componentId": "outer_home_soonshow"},
                        "more": "true",
                        "nodes": [
                            {"level": "3", "data": {"id": "1", "showName": "A"}},
                            {"level": "3", "data": {"id": "2", "showName": "B"}},
                        ],
                    }
                ],
            }
        ]
        found = _find_component(nodes)
        self.assertIsNotNone(found)
        assert found is not None
        layer, section, component = found
        self.assertEqual(layer, "layer-1")
        self.assertEqual(section, "section-1")
        self.assertEqual(component.get("more"), "true")
        movies = _collect_movie_nodes(nodes[0])
        self.assertEqual(len(movies), 2)


if __name__ == "__main__":
    unittest.main()
