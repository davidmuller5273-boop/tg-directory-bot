"""15000期最优 (newest 15000 periods only) + 常用走势图 (digit trend charts). Mock data only."""
import asyncio
import json
import tempfile
import unittest
from pathlib import Path
from unittest import mock

try:
    from fastapi.testclient import TestClient
except ImportError:  # pragma: no cover
    TestClient = None

from tg_directory_bot import tron_draw
from tg_directory_bot.tron_draw import (
    BEST_MAX_PERIODS, CHART_GROUPS, LONG_PERIODS, TronDrawRecorder, auto_best_pick, best_params,
    chart_column_stats, long_best_pick, record_next_long_prediction, trend_chart,
)
from tests.test_tron_ai import D, S, make_config
from tests.test_tron_auto import fill_random, new_store, results_of


class LongStorageTest(unittest.TestCase):
    def test_write_once_own_table(self):
        with tempfile.TemporaryDirectory() as temp:
            store = new_store(temp)
            fill_random(store, 10)
            nxt = 20 * 11
            self.assertTrue(store.record_tron_long_prediction(nxt, S, '{"a":1}'))
            self.assertFalse(store.record_tron_long_prediction(nxt, D, '{"a":2}'))
            self.assertEqual(store.tron_long_predictions(nxt, nxt), {nxt: S})
            self.assertEqual(json.loads(store.tron_long_params(nxt)), {"a": 1})
            self.assertFalse(store.record_tron_long_prediction(20 * 5, S))     # already drawn
            self.assertEqual(store.tron_auto_predictions(0, 10**9), {})
            self.assertEqual(store.tron_day_predictions(0, 10**9), {})
            fill_random(store, 1, seed=3, start=11)
            self.assertEqual(store.tron_long_scored()[0][0], nxt)
            self.assertEqual(store.tron_long_overall()[1], 1)


class LongWindowTest(unittest.TestCase):
    def test_constants_and_default_unchanged(self):
        self.assertEqual(LONG_PERIODS, 15000)
        self.assertEqual(BEST_MAX_PERIODS, 5000)                 # 自动最优 keeps its 5000 search window

    def test_max_periods_parameter(self):
        hist = [S if (i * 7919) % 13 < 6 else D for i in range(900)]
        self.assertEqual(best_params(hist)["periods"], 900)
        self.assertEqual(best_params(hist, 400)["periods"], 400)
        self.assertEqual(auto_best_pick(hist, 400), auto_best_pick(hist[-400:]))

    def test_uses_only_the_newest_15000_periods(self):
        with tempfile.TemporaryDirectory() as temp:
            store = new_store(temp)
            fill_random(store, LONG_PERIODS + 120, seed=21)
            hist = [str(r["result"]) for r in store.tron_draw_recent(LONG_PERIODS + 500)]
            self.assertEqual(len(hist), LONG_PERIODS + 120)
            self.assertTrue(record_next_long_prediction(store))
            nxt = 20 * (LONG_PERIODS + 121)
            stored = store.tron_long_predictions(nxt, nxt)[nxt]
            expect = long_best_pick(hist)
            self.assertEqual((stored, json.loads(store.tron_long_params(nxt))), (expect[0], expect[1]))
            self.assertEqual(best_params(hist, LONG_PERIODS)["periods"], LONG_PERIODS)
            # the 120 oldest periods are ignored
            altered = [S if x == D else D for x in hist[:120]] + hist[120:]
            self.assertEqual(long_best_pick(altered), long_best_pick(hist))
            self.assertFalse(record_next_long_prediction(store))   # write-once until the next draw

    def test_short_history(self):
        with tempfile.TemporaryDirectory() as temp:
            store = new_store(temp)
            fill_random(store, 299)
            self.assertFalse(record_next_long_prediction(store))
            fill_random(store, 1, seed=4, start=300)
            self.assertTrue(record_next_long_prediction(store))
            hist = results_of(store)
            self.assertEqual(long_best_pick(hist), auto_best_pick(hist))   # < 5000: same as 自动最优


class LongRecorderTest(unittest.TestCase):
    def test_job_stores_all_three_and_failures_are_isolated(self):
        with tempfile.TemporaryDirectory() as temp:
            store = new_store(temp)
            fill_random(store, 305)
            rec = TronDrawRecorder(object(), store, auto_best=True)
            with mock.patch.object(tron_draw, "record_next_auto_prediction", side_effect=RuntimeError("boom")):
                asyncio.run(rec._auto_job())
            nxt = 20 * 306
            self.assertIn(nxt, store.tron_long_predictions(nxt, nxt))
            self.assertIn(nxt, store.tron_day_predictions(nxt, nxt))


class TrendChartTest(unittest.TestCase):
    def test_column_stats(self):
        st = chart_column_stats([True, True, False, False, False, True, False])
        self.assertEqual(st, {"hits": 3, "rate": 42.9, "cur_miss": 1, "max_miss": 3, "max_streak": 2,
                              "avg_miss": 1.0})
        empty = chart_column_stats([])
        self.assertEqual((empty["hits"], empty["rate"], empty["avg_miss"]), (0, None, None))

    def test_groups_partition_the_digits(self):
        for key, _title, columns in CHART_GROUPS:
            members = sorted(d for _label, ds in columns for d in ds)
            self.assertEqual(members, list(range(10)), key)

    def test_trend_chart(self):
        digits = [1, 2, 3, 4, 5, 6, 7, 8, 9, 0, 5]
        out = trend_chart(digits)
        self.assertEqual(out["count"], 11)
        groups = {g["key"]: g for g in out["groups"]}
        self.assertEqual(list(groups), ["digit", "oe", "bs", "pc", "r012"])
        five = groups["digit"]["columns"][5]
        self.assertEqual((five["label"], five["hits"], five["cur_miss"], five["max_miss"]), ("5", 2, 0, 5))
        odd, even = groups["oe"]["columns"]
        self.assertEqual((odd["label"], odd["hits"], even["hits"]), ("单", 6, 5))
        big, small = groups["bs"]["columns"]
        self.assertEqual((big["hits"], small["hits"]), (6, 5))
        self.assertEqual([c["hits"] for c in groups["r012"]["columns"]], [4, 3, 4])


@unittest.skipIf(TestClient is None, "fastapi not installed")
class LongWebTest(unittest.TestCase):
    def client(self, temp, **extra):
        from tg_directory_bot.web import create_app
        from tg_directory_bot.storage import DirectoryStore
        cfg = make_config(temp, **extra)
        return TestClient(create_app(cfg)), DirectoryStore(cfg.db_path)

    def test_feed_payload_detail_and_chart(self):
        with tempfile.TemporaryDirectory() as temp:
            client, store = self.client(temp, ai_api_key="")
            with client:
                feed = client.get("/api/tron-draw/long-broadcast").json()
                self.assertEqual(set(feed), {"enabled", "reason"})
                self.assertIn("15000期最优", feed["reason"])
                fill_random(store, 320)
                data = client.get("/api/tron-draw?long_limit=30").json()
                self.assertTrue(data["long"]["enabled"])
                self.assertEqual(data["long"]["periods"], 15000)
                self.assertIsNone(data["long"]["next"])              # page never runs the 15000 search inline
                self.assertIsNone(data["chart"])                     # chart only when asked
                response = client.get("/api/tron-draw/long-broadcast")
                feed = response.json()
                auto = client.get("/api/tron-draw/auto-broadcast").json()
                data = client.get("/api/tron-draw?long_limit=30&chart_limit=40").json()
                nxt = 20 * 321
                detail = client.get(f"/api/tron-draw?block={20 * 320}").json()
                huge = client.get("/api/tron-draw?chart_limit=999999").json()["chart"]
        self.assertEqual(response.headers["cache-control"], "no-store")
        self.assertEqual(set(feed), set(auto))
        self.assertTrue(feed["enabled"])
        self.assertEqual(feed["next_block"], nxt)
        self.assertIn(feed["next_pick"], (S, D))
        self.assertEqual(data["long"]["next"], {"block": nxt, "pick": feed["next_pick"]})
        self.assertEqual(set(data["long"]["params"]), {"streak_n", "mode", "recent_m", "minority_m"})
        self.assertEqual(len(data["long"]["trend"]["items"]), 30)
        self.assertIn("long", detail)
        self.assertIsNone(detail["long"])
        chart = data["chart"]
        self.assertEqual((chart["limit"], chart["count"], len(chart["items"])), (40, 40, 40))
        self.assertEqual(chart["items"][-1]["block"], 20 * 320)
        self.assertEqual([g["key"] for g in chart["groups"]], ["digit", "oe", "bs", "pc", "r012"])
        self.assertEqual(sum(c["hits"] for c in chart["groups"][0]["columns"]), 40)
        self.assertEqual(huge["limit"], 2000)
        self.assertEqual(huge["count"], 320)

    def test_long_feed_not_public(self):
        conf = (Path(__file__).resolve().parent.parent / "deploy/nginx/tron-draw.conf.example").read_text()
        self.assertNotIn("long-broadcast", conf)

    def test_page_has_long_source_chart_and_categories(self):
        with tempfile.TemporaryDirectory() as temp:
            client, _ = self.client(temp)
            with client:
                html = client.get("/tron-draw").text
        for token in ('id="srcL"', 'data-src="long"', ">15000期最优算法预测<", 'id="lcard"', 'id="lfold"', "long_limit",
                      "longlimit", 'bindFold("long")', 'preRowHtml(d.long,"15000期最优"', "x.long", "15000期最优参考",
                      'id="ccard"', 'id="ctabs"', "chart_limit", "renderChart(d)", 'bindFold("chart")',
                      ">号码走势<", ">单双走势<", ">大小走势<", ">质合走势<", ">012路走势<",
                      "出现次数", "当前遗漏", "平均遗漏", "最大遗漏", "最大连出",
                      'id="catnav"', 'id="cat-draw"', 'id="cat-chart"', 'id="cat-pred"', 'id="cat-ref"', 'id="cat-recent"'):
            self.assertIn(token, html)
        # source buttons order: AI, 自动最优, 一天最优, 15000期最优, 输入参数
        order = [html.index(f'id="{i}"') for i in ("srcI", "srcO", "srcD", "srcL", "srcA")]
        self.assertEqual(order, sorted(order))
        # categories in order, each section after its heading
        pos = [html.index(t) for t in ('id="cat-draw"', 'id="grid"', 'id="cat-chart"', 'id="ccard"', 'id="cat-jsft"', 'id="jcard"', 'id="cat-pred"',
                                        'id="ofold"', 'id="dfold"', 'id="lfold"', 'id="mfold"', 'id="cat-ref"',
                                        'id="cat-recent"', 'id="recent"')]
        self.assertEqual(pos, sorted(pos))
        self.assertIn('id="lbody" hidden', html)
        self.assertNotIn("tron-draw/long-broadcast", html)


if __name__ == "__main__":
    unittest.main()
