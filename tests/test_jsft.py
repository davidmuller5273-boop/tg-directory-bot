"""币安极速飞艇 draws + 飞艇走势图. Mock data only (no network)."""
import asyncio
import tempfile
import unittest
from datetime import datetime, timezone
from pathlib import Path

try:
    from fastapi.testclient import TestClient
except ImportError:  # pragma: no cover
    TestClient = None

from tg_directory_bot import jsft
from tg_directory_bot.jsft import (
    BscClient, JsftRecorder, TABS, column_stats, issue_number, result_from_hash, tab_hits, trend_chart,
    winning_block_time,
)
from tests.test_tron_ai import make_config
from tests.test_tron_auto import new_store

# vectors produced by the safe bot's Go implementation (internal/lottery/bianjsft)
GO_RESULTS = {
    "0xc376e98ac3a5da7ff09b05ce805496b001f17d011f272a3abeea93103d61273c": [7, 1, 10, 9, 3, 6, 2, 4, 5, 8],
    "0x0123456789abcdef0123456789abcdef0123456789abcdef0123456789abcdef": [1, 2, 3, 4, 5, 6, 7, 8, 9, 10],
    "0xfedcba9876543210ffffffffffffffffffffffffffffffffffffffffffffffff": [1, 10, 9, 8, 7, 6, 5, 4, 3, 2],
    "0x711df16958454119775d1b8b3d0a16d722e1586d8db732eedf8a342b265d6605": [4, 6, 9, 10, 3, 1, 7, 8, 5, 2],
}
GO_ISSUES = {
    "2026-12-14T16:00:00+00:00": "2612141440",
    "2026-12-14T16:01:00+00:00": "2612150001",
    "2026-12-14T15:59:00+00:00": "2612141439",
    "2026-12-15T04:47:00+00:00": "2612150767",
}


def fake_hash(seed: int) -> str:
    import hashlib
    return "0x" + hashlib.sha256(str(seed).encode()).hexdigest()


class FakeChain(BscClient):
    """BSC with one block per 0.75 s starting at block 1_000_000 / ts 1_700_000_000."""

    def __init__(self, now_ts: int, rate: float = 0.75):
        super().__init__(["http://unused"])
        self.rate, self.now_ts, self.calls = rate, now_ts, 0
        self.base_n, self.base_ts = 1_000_000, 1_700_000_000
        self.head = self.base_n + int((now_ts - self.base_ts) / rate)

    def ts_of(self, n):
        return self.base_ts + int((n - self.base_n) * self.rate)

    async def _block_raw(self, tag):
        self.calls += 1
        n = self.head if tag == "latest" else int(tag, 16)
        if n > self.head:
            raise jsft.JsftError("future")
        return n, fake_hash(n), self.ts_of(n)


class RulesTest(unittest.TestCase):
    def test_results_match_the_go_implementation(self):
        for block_hash, expected in GO_RESULTS.items():
            self.assertEqual(result_from_hash(block_hash), expected)
            self.assertEqual(result_from_hash(block_hash.upper().replace("0X", "0x")), expected)
        self.assertIsNone(result_from_hash("0x" + "ab" * 32))      # fewer than 10 distinct characters
        self.assertIsNone(result_from_hash("0x" + "0123456789abcdef" + "zz"))

    def test_issue_numbers_match_the_go_implementation(self):
        for text, expected in GO_ISSUES.items():
            self.assertEqual(issue_number(datetime.fromisoformat(text)), expected)

    def test_winning_block_time(self):
        self.assertEqual(winning_block_time(1_700_000_040), 1_700_000_043)
        self.assertEqual(winning_block_time(1_700_000_055), 1_700_000_043)


class ChartRulesTest(unittest.TestCase):
    R = [7, 1, 10, 9, 3, 6, 2, 4, 5, 8]

    def test_position_tab(self):
        # 冠军=7: number col 6, 大 (idx 10), 单 (idx 12)
        self.assertEqual(tab_hits("p1", self.R), [6, 10, 12])
        # 亚军=1: 小, 单
        self.assertEqual(tab_hits("p2", self.R), [0, 11, 12])
        # 第三名=10: 大, 双
        self.assertEqual(tab_hits("p3", self.R), [9, 10, 13])
        self.assertEqual(tab_hits("p5", [1] * 4 + [5] + [1] * 5), [4, 11, 12])      # 5 = 小
        self.assertEqual(tab_hits("p5", [1] * 4 + [6] + [1] * 5), [5, 10, 13])      # 6 = 大

    def test_sum_tab(self):
        # columns: 和值 3..19 = idx 0..16, 大/小 = 17/18, 单/双 = 19/20 (12~19 大, 奇数单)
        self.assertEqual(tab_hits("sum", self.R), [5, 18, 20])                  # 7+1=8 小 双
        self.assertEqual(tab_hits("sum", [10, 9] + [1] * 8), [16, 17, 19])      # 19 大 单
        self.assertEqual(tab_hits("sum", [1, 2] + [3] * 8), [0, 18, 19])        # 3 小 单
        self.assertEqual(tab_hits("sum", [6, 6] + [3] * 8), [9, 17, 20])        # 12 大 双
        self.assertEqual(tab_hits("sum", [5, 6] + [3] * 8), [8, 18, 19])        # 11 小 单

    def test_dragon_tiger(self):
        r = [7, 1, 10, 9, 3, 6, 2, 4, 5, 8]
        # 7>8? no 虎 | 1>5? no 虎 | 10>2 龙 | 9>4 龙 | 3>6? no 虎
        self.assertEqual(tab_hits("lh", r), [1, 3, 4, 6, 9])

    def test_every_tab_hits_one_column_per_group(self):
        import random
        rnd = random.Random(5)
        for tab in TABS:
            sizes = [len(labels) for _title, labels in tab["groups"]]
            for _ in range(200):
                r = list(range(1, 11))
                rnd.shuffle(r)
                hits = tab_hits(tab["key"], r)
                self.assertEqual(len(hits), len(sizes))
                start = 0
                for hit, size in zip(hits, sizes):
                    self.assertTrue(start <= hit < start + size, (tab["key"], hits))
                    start += size

    def test_column_stats(self):
        st = column_stats([True, True, False, False, False, True, False])
        self.assertEqual(st, {"hits": 3, "rate": 42.9, "cur_miss": 1, "max_miss": 3, "max_streak": 2, "avg_miss": 1.0})

    def test_trend_chart(self):
        rows = [{"issue": f"26121500{i:02d}", "time": "t", "result": r} for i, r in enumerate(
            [[7, 1, 10, 9, 3, 6, 2, 4, 5, 8], [1, 7, 10, 9, 3, 6, 2, 4, 5, 8], [3, 7, 10, 9, 1, 6, 2, 4, 5, 8]])]
        out = trend_chart("p1", rows)
        self.assertEqual((out["tab"], out["title"], out["count"]), ("p1", "冠军", 3))
        self.assertEqual([g["title"] for g in out["groups"]], ["号码分布", "大小", "单双"])
        nums = out["groups"][0]["columns"]
        self.assertEqual([c["label"] for c in nums], [str(n) for n in range(1, 11)])
        self.assertEqual((nums[0]["hits"], nums[0]["cur_miss"], nums[6]["hits"], nums[6]["cur_miss"]), (1, 1, 1, 2))
        big, small = out["groups"][1]["columns"]
        self.assertEqual((big["hits"], small["hits"], small["cur_miss"]), (1, 2, 0))
        odd, even = out["groups"][2]["columns"]
        self.assertEqual((odd["hits"], even["hits"]), (3, 0))
        self.assertEqual(out["items"][0]["hit"], [6, 10, 12])
        self.assertEqual(trend_chart("zzz", rows)["tab"], "p1")
        self.assertEqual(len(trend_chart("lh", rows)["groups"]), 5)
        self.assertEqual(len(trend_chart("sum", rows)["groups"][0]["columns"]), 17)


class StoreTest(unittest.TestCase):
    def test_record_and_read(self):
        with tempfile.TemporaryDirectory() as temp:
            store = new_store(temp)
            r = [7, 1, 10, 9, 3, 6, 2, 4, 5, 8]
            self.assertTrue(store.record_jsft_draw(1_700_000_040, "2311150001", 5, "0xAB", 1_700_000_043, r))
            self.assertFalse(store.record_jsft_draw(1_700_000_040, "x", 6, "0xCD", 1, r))       # first write wins
            self.assertFalse(store.record_jsft_draw(1_700_000_100, "x", 6, "0xCD", 1, [1] * 10))  # not a permutation
            self.assertTrue(store.record_jsft_draw(1_700_000_100, "2311150002", 9, "0xCD", 1_700_000_103, r[::-1]))
            got = store.jsft_recent(10)
            self.assertEqual([g["issue"] for g in got], ["2311150001", "2311150002"])       # oldest first
            self.assertEqual(got[0]["result"], r)
            self.assertEqual(got[0]["block_hash"], "0xab")
            self.assertEqual(store.jsft_total(), 2)
            self.assertEqual(store.jsft_existing(1_700_000_000, 1_700_000_050), {1_700_000_040})
            self.assertEqual(store.jsft_floor(), 0)
            store.set_jsft_floor(123)
            self.assertEqual(store.jsft_floor(), 123)


class RecorderTest(unittest.TestCase):
    def test_block_search_matches_brute_force(self):
        now = 1_700_100_000
        chain = FakeChain(now)
        latest = (chain.head, fake_hash(chain.head), chain.ts_of(chain.head))
        for target in (now - 7, now - 3600, now - 86400, 1_700_000_001, now - 61):
            n, _h, ts = asyncio.run(chain.first_block_at_or_after(target, latest))
            self.assertGreaterEqual(ts, target)
            self.assertLess(chain.ts_of(n - 1), target)

    def test_records_missing_minutes_newest_first_and_backfills(self):
        now = 1_700_100_030                      # 30 s into a minute
        with tempfile.TemporaryDirectory() as temp:
            store = new_store(temp)
            chain = FakeChain(now)
            rec = JsftRecorder(store, chain, initial_backfill=5, per_step=2)
            self.assertEqual(rec.latest_minute(now), 1_700_100_000 // 60 * 60)
            self.assertEqual(rec.latest_minute(1_700_100_000 // 60 * 60 + 2), 1_700_100_000 // 60 * 60 - 60)
            self.assertEqual(len(rec.plan(now)), 5)
            self.assertEqual(asyncio.run(rec.step(now)), 2)
            self.assertEqual(len(rec.plan(now)), 3)
            asyncio.run(rec.step(now)); asyncio.run(rec.step(now))
            self.assertEqual(rec.plan(now), [])
            rows = store.jsft_recent(10)
            self.assertEqual(len(rows), 5)
            for row in rows:
                minute = row["minute_ts"]
                self.assertEqual(row["issue"], issue_number(datetime.fromtimestamp(minute, timezone.utc)))
                self.assertEqual(row["result"], result_from_hash(row["block_hash"]))
                self.assertTrue(winning_block_time(minute) <= chain.ts_of(row["block_number"]) < minute + 60)
                self.assertLess(chain.ts_of(row["block_number"] - 1), winning_block_time(minute))
            calls = chain.calls
            self.assertEqual(asyncio.run(rec.step(now)), 0)         # nothing to do: only the plan, no RPC
            self.assertEqual(chain.calls, calls)
            # a new minute appears
            later = now + 60
            chain2 = FakeChain(later)
            rec2 = JsftRecorder(store, chain2, initial_backfill=5, per_step=2)
            self.assertEqual(asyncio.run(rec2.step(later)), 1)
            self.assertEqual(store.jsft_total(), 6)

    def test_waits_until_second_3_and_survives_rpc_errors(self):
        now = 1_700_100_000 // 60 * 60 + 1
        with tempfile.TemporaryDirectory() as temp:
            store = new_store(temp)
            rec = JsftRecorder(store, FakeChain(now), initial_backfill=3)
            self.assertEqual(rec.latest_minute(now), now - 1 - 60)   # minute not drawable before :03

            class Down(FakeChain):
                async def _block_raw(self, tag):
                    raise jsft.JsftError("down")
            rec = JsftRecorder(store, Down(now), initial_backfill=3)
            self.assertEqual(asyncio.run(rec.step(now)), 0)          # must not raise
            self.assertEqual(rec.stats["errors"], 1)
            self.assertEqual(asyncio.run(rec.step(now)), 0)          # backing off
            self.assertEqual(store.jsft_total(), 0)


@unittest.skipIf(TestClient is None, "fastapi not installed")
class WebTest(unittest.TestCase):
    def client(self, temp, **extra):
        from tg_directory_bot.web import create_app
        from tg_directory_bot.storage import DirectoryStore
        cfg = make_config(temp, **extra)
        return TestClient(create_app(cfg)), DirectoryStore(cfg.db_path)

    def fill(self, store, n):
        base = 1_700_000_040
        for i in range(n):
            minute = base + 60 * i
            h = fake_hash(i)
            store.record_jsft_draw(minute, issue_number(datetime.fromtimestamp(minute, timezone.utc)), i, h,
                                   minute + 3, result_from_hash(h))

    def test_api(self):
        with tempfile.TemporaryDirectory() as temp:
            client, store = self.client(temp)
            with client:
                self.assertIsNone(client.get("/api/tron-draw").json()["jsft"])         # only when asked
                empty = client.get("/api/tron-draw?jsft_limit=50").json()["jsft"]
                self.assertTrue(empty["enabled"])
                self.assertEqual((empty["count"], empty["tab"], empty["total_recorded"]), (0, "p1", 0))
                self.fill(store, 120)
                j = client.get("/api/tron-draw?jsft_limit=50&jsft_tab=sum").json()["jsft"]
                p3 = client.get("/api/tron-draw?jsft_limit=30&jsft_tab=p3").json()["jsft"]
                bad = client.get("/api/tron-draw?jsft_limit=10&jsft_tab=nope").json()["jsft"]
                huge = client.get("/api/tron-draw?jsft_limit=999999").json()["jsft"]
        self.assertEqual((j["tab"], j["title"], j["count"], j["limit"], j["total_recorded"]), ("sum", "冠亚和", 50, 50, 120))
        self.assertEqual([t["title"] for t in j["tabs"]], [
            "冠军", "亚军", "第三名", "第四名", "第五名", "第六名", "第七名", "第八名", "第九名", "第十名", "冠亚和", "龙虎"])
        self.assertEqual(sum(c["hits"] for c in j["groups"][0]["columns"]), 50)
        self.assertEqual(sum(c["hits"] for c in j["groups"][1]["columns"]), 50)
        self.assertEqual(len(j["items"]), 50)
        self.assertEqual(len(j["items"][-1]["result"]), 10)
        self.assertRegex(j["items"][-1]["issue"], r"^\d{10}$")
        self.assertEqual((p3["tab"], p3["count"]), ("p3", 30))
        self.assertEqual(bad["tab"], "p1")
        self.assertEqual(huge["limit"], 1000)
        self.assertEqual(huge["count"], 120)

    def test_disabled(self):
        with tempfile.TemporaryDirectory() as temp:
            client, _ = self.client(temp, jsft_chart=False)
            with client:
                j = client.get("/api/tron-draw?jsft_limit=50").json()["jsft"]
        self.assertFalse(j["enabled"])
        self.assertIn("JSFT_CHART", j["reason"])

    def test_api_lottery_jsft(self):
        with tempfile.TemporaryDirectory() as temp:
            client, store = self.client(temp)
            with client:
                empty = client.get("/api/tron-draw?lottery=jsft&jsft_limit=50").json()
                self.fill(store, 80)
                full = client.get("/api/tron-draw?lottery=jsft&jsft_limit=30&jsft_tab=lh").json()
                folded = client.get("/api/tron-draw?lottery=jsft&jsft_limit=0").json()
        self.assertEqual(set(full), {"jsft", "stats"})                  # no TRON payload on the 飞艇 page
        self.assertEqual((empty["jsft"]["count"], empty["jsft"]["recent"]), (0, []))
        j = full["jsft"]
        self.assertEqual((j["tab"], j["count"], len(j["recent"])), ("lh", 30, 30))
        self.assertEqual(j["recent"][0]["issue"], j["items"][-1]["issue"])      # newest first
        self.assertEqual(j["recent"][0]["result"], j["items"][-1]["result"])
        self.assertEqual(len(j["recent"][0]["result"]), 10)
        self.assertTrue(folded["jsft"]["folded"])
        self.assertEqual(len(folded["jsft"]["recent"]), 30)
        self.assertEqual(folded["jsft"]["recent"], j["recent"])

    def test_api_lottery_jsft_disabled(self):
        with tempfile.TemporaryDirectory() as temp:
            client, _ = self.client(temp, jsft_chart=False)
            with client:
                self.assertEqual(client.get("/api/tron-draw?lottery=jsft&jsft_limit=50").status_code, 404)
                self.assertEqual(client.get("/jsft").status_code, 404)
                self.assertEqual(client.get("/tron-draw?lottery=jsft").status_code, 404)
                html = client.get("/tron-draw").text
        self.assertNotIn("币安飞艇一分", html)                       # selector hides a disabled lottery
        self.assertIn("波场单双一分", html)

    def test_pages_are_separate_with_selector(self):
        with tempfile.TemporaryDirectory() as temp:
            client, _ = self.client(temp)
            with client:
                tron = client.get("/tron-draw")
                jsft_q = client.get("/tron-draw?lottery=jsft")
                jsft = client.get("/jsft")
                self.assertEqual(client.get("/tron-draw?lottery=other").text, tron.text)
        for r in (tron, jsft_q, jsft):
            self.assertEqual(r.status_code, 200)
            self.assertEqual(r.headers["cache-control"], "no-store")
        t, j = tron.text, jsft.text
        self.assertEqual(jsft_q.text, j)
        # both pages carry the 彩种 selector, the current lottery is highlighted
        for html in (t, j):
            self.assertIn('id="lotnav"', html)
            self.assertIn('href="/tron-draw"', html)
            self.assertIn('href="/tron-draw?lottery=jsft"', html)
        self.assertRegex(t, r'<a href="/tron-draw" class="on"')
        self.assertRegex(j, r'<a href="/tron-draw\?lottery=jsft" class="on"')
        self.assertNotIn('<a href="/tron-draw" class="on"', j)
        # 波场 page: no 飞艇 content any more, categories renumbered
        for token in ("jcard", 'id="jtabs"', "renderJsft", "jsft_limit", "飞艇走势图", "cat-jsft"):
            self.assertNotIn(token, t)
        for token in ('id="cat-draw"', 'id="cat-chart"', 'id="cat-pred"', 'id="cat-ref"', 'id="cat-recent"',
                      "③ 预测走势", "④ 算法参考", "⑤ 最近开奖", "<title>波场一分单双 开奖走势</title>"):
            self.assertIn(token, t)
        # 飞艇 page: own title / nav / chart / recent draws, none of the TRON widgets
        for token in ("<title>币安飞艇一分 开奖走势</title>", 'id="cat-jsft"', "① 飞艇走势图", 'id="cat-recent"', "② 最近开奖",
                      'id="jcard"', 'id="jtabs"', 'id="jperiods"', "lottery=jsft&jsft_limit=", "renderJsft(d)", "renderRecent",
                      ">冠军<", ">第十名<", ">冠亚和<", ">龙虎<", "号码分布", 'id="recent"'):
            self.assertIn(token, j)
        for n in (30, 50, 100, 200, 500):
            self.assertIn(f'<button data-n="{n}"', j.split('id="jperiods"')[1].split("</div>")[0])
        self.assertEqual(len(__import__("re").findall(r'<button class="tab[^"]*" type="button" data-g="(?:p\d+|sum|lh)"', j)), 12)
        for token in ('id="cat-chart"', 'id="grid"', 'id="cfold"', "/api/tron-draw?limit="):
            self.assertNotIn(token, j)

    def test_config_env(self):
        import os
        from unittest import mock
        from tg_directory_bot.config import Config
        self.assertEqual(Config.__dataclass_fields__["bsc_rpc_url"].default, "https://bsc-dataseed.bnbchain.org")
        self.assertTrue(Config.__dataclass_fields__["jsft_chart"].default)


if __name__ == "__main__":
    unittest.main()


class TrendLineTest(unittest.TestCase):
    def test_trend_line_assets(self):
        from pathlib import Path
        tpl = Path(__file__).resolve().parents[1] / "tg_directory_bot" / "templates"
        js = (tpl / "_trendline.js").read_text()
        css = (tpl / "_draw_css.html").read_text()
        for token in ("function trendLine(", "data-gs", "ResizeObserver", "polyline", "createElementNS"):
            self.assertIn(token, js)
        self.assertIn("stroke:#1e88e5", css)
        self.assertIn("stroke-width:1.5", css)
        for name in ("tron_draw.html", "jsft.html"):
            self.assertIn('{% include "_trendline.js" %}', (tpl / name).read_text())
        self.assertIn('trendLine("cwrap","ctable")', (tpl / "tron_draw.html").read_text())
        self.assertIn('trendLine("jwrap","jtable")', (tpl / "jsft.html").read_text())

    def test_pages_served_with_line_and_no_store(self):
        try:
            from fastapi.testclient import TestClient
        except ImportError:
            self.skipTest("fastapi not installed")
        import tempfile
        from tg_directory_bot.web import create_app
        from tests.test_tron_ai import make_config
        with tempfile.TemporaryDirectory() as temp:
            with TestClient(create_app(make_config(temp, ai_api_key=""))) as client:
                for url in ("/tron-draw", "/jsft", "/tron-draw?lottery=jsft"):
                    r = client.get(url)
                    self.assertEqual(r.status_code, 200)
                    self.assertEqual(r.headers["cache-control"], "no-store")
                    self.assertIn("function trendLine(", r.text)
                    self.assertIn("stroke:#1e88e5", r.text)
