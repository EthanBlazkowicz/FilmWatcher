import json
import tempfile
import unittest
from pathlib import Path

from tpp_watcher import load_config


class EmptyConfigTests(unittest.TestCase):
    def test_empty_watch_list_is_allowed(self):
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "config.json"
            path.write_text(
                json.dumps(
                    {
                        "city": {"name": "上海", "code": "310100"},
                        "watches": [],
                        "notify": {"providers": []},
                    }
                ),
                encoding="utf-8",
            )
            config = load_config(path)
            self.assertEqual(config.watches, [])

    def test_movie_poster_is_preserved(self):
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "config.json"
            path.write_text(
                json.dumps(
                    {
                        "city": {"name": "上海", "code": "310100"},
                        "watches": [
                            {
                                "id": "w",
                                "movie": {
                                    "name": "测试影片",
                                    "id": "123456",
                                    "poster": "https://example.com/poster.jpg",
                                },
                                "notify_on": ["movie_on_sale"],
                            }
                        ],
                        "notify": {"providers": []},
                    }
                ),
                encoding="utf-8",
            )
            config = load_config(path)
            self.assertEqual(config.watches[0].poster, "https://example.com/poster.jpg")


if __name__ == "__main__":
    unittest.main()
