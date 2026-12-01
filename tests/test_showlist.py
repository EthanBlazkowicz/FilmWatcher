import unittest
from datetime import date

from tpp_showlist import (
    ShowlistError,
    _parse_release_date,
    filter_upcoming,
    high_quality_poster,
    parse_showlist_html,
)

SAMPLE = """
<div class="tab-movie-list">
  <div class="movie-card-wrap">
    <a href="https://dianying.taobao.com/showDetail.htm?showId=111&amp;n_s=new&amp;source=current" class="movie-card">
      <div class="movie-card-name"><span class="bt-l">正在热映的片</span><span class="bt-r"></span></div>
    </a>
    <a href="https://dianying.taobao.com/showDetail.htm?showId=111&amp;n_s=new" class="movie-card-buy">选座购票</a>
  </div>
  <div class="movie-card-wrap">
    <a href="https://dianying.taobao.com/showDetail.htm?showId=222&amp;n_s=new&amp;source=soon" class="movie-card">
      <div class="movie-card-poster"><img data-src="https://img.alicdn.com/bao/uploaded/i1/poster.jpg_160x240.jpg"></div>
      <div class="movie-card-name"><span class="bt-l">测试影片</span><span class="bt-r"></span></div>
      <div class="movie-card-list">
        <span>导演：丹尼斯</span><span>主演：提莫西</span><span>类型：科幻,动作</span>
        <span>地区：美国</span><span>语言：英语</span><span>片长：166分钟</span>
      </div>
    </a>
    <a href="https://dianying.taobao.com/showDetail.htm?showId=222&amp;n_s=new&amp;source=soon" class="movie-card-soon">上映时间2026-12-04 09:00</a>
  </div>
  <div class="movie-card-wrap">
    <a href="https://dianying.taobao.com/showDetail.htm?showId=333&amp;n_s=new&amp;source=soon" class="movie-card">
      <div class="movie-card-name"><span class="bt-l">只有年份的片</span></div>
    </a>
    <a href="https://dianying.taobao.com/showDetail.htm?showId=333&amp;n_s=new&amp;source=soon" class="movie-card-soon">上映时间2027</a>
  </div>
</div>
"""


class ShowlistParserTests(unittest.TestCase):
    def test_parse_upcoming(self):
        films = parse_showlist_html(SAMPLE)
        self.assertEqual(len(films), 1)
        film = films[0]
        self.assertEqual(film["id"], "222")
        self.assertEqual(film["name"], "测试影片")
        self.assertEqual(film["release_date"], "2026-12-04")
        self.assertEqual(film["director"], "丹尼斯")
        self.assertEqual(film["genre"], "科幻,动作")
        self.assertIn("poster.jpg", film["poster"])

    def test_release_date_formats(self):
        self.assertEqual(_parse_release_date("上映时间2026-12-04 09:00"), date(2026, 12, 4))
        self.assertEqual(_parse_release_date("上映时间2026-12-04"), date(2026, 12, 4))
        self.assertIsNone(_parse_release_date("上映时间2026"))
        self.assertIsNone(_parse_release_date(""))

    def test_filter_upcoming(self):
        films = [
            {"id": "1", "name": "a", "release_date": "2026-12-02"},
            {"id": "2", "name": "b", "release_date": "2026-12-03"},
            {"id": "3", "name": "c", "release_date": "2027-01-03"},
        ]
        selected = filter_upcoming(films, days=30, today=date(2026, 12, 2))
        self.assertEqual([film["id"] for film in selected], ["1", "2"])

    def test_empty_page(self):
        with self.assertRaises(ShowlistError):
            parse_showlist_html("<html><body>no cards</body></html>")

    def test_high_quality_poster(self):
        self.assertEqual(
            high_quality_poster(
                "https://img.alicdn.com/bao/uploaded/i3/O1CN01abc_!!1-0-alipicbeacon.jpg_160x240.jpg"
            ),
            "https://gw.alicdn.com/i3/O1CN01abc_!!1-0-alipicbeacon.jpg_320x320Q75.jpg_.webp",
        )


if __name__ == "__main__":
    unittest.main()
