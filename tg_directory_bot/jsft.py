"""币安极速飞艇 draws for the 188.ms 飞艇走势图.

Same rules as the safe bot's `internal/lottery/bianjsft` + collector: each minute (UTC) the first BSC block
whose timestamp is >= minute+3s decides the ten finishing cars, derived from the block hash. The data comes
from a public BSC JSON-RPC node (no key; `BSC_RPC_URL`, same name/default as the safe bot), so the results
are the same ones the safe bot predicts on. Pure statistics; nothing here predicts anything.
"""
from __future__ import annotations

import logging
import time
from datetime import datetime, timedelta, timezone

import httpx

logger = logging.getLogger(__name__)

DEFAULT_BSC_RPC_URL = "https://bsc-dataseed.bnbchain.org"
BEIJING = timezone(timedelta(hours=8))
POSITION_NAMES = ("冠军", "亚军", "第三名", "第四名", "第五名", "第六名", "第七名", "第八名", "第九名", "第十名")
CHART_MAX_PERIODS = 1000
CHART_DEFAULT_PERIODS = 50
SUM_BIG_FROM = 12          # 冠亚和 12~19 大, 3~11 小
NUMBER_BIG_FROM = 6        # 号码 6~10 大, 1~5 小


class JsftError(RuntimeError):
    pass


def result_from_hash(block_hash: str) -> list[int] | None:
    """Finishing order (冠军 first) as car numbers 1..10 — port of bianjsft.Result."""
    text = str(block_hash or "").strip().lower()
    text = text[2:] if text.startswith("0x") else text
    seen: set[str] = set()
    cars: list[tuple[int, int]] = []   # (car number, hex value)
    for ch in reversed(text):
        if len(cars) >= 10:
            break
        if ch not in "0123456789abcdef":
            return None
        if ch in seen:
            continue
        seen.add(ch)
        cars.append((len(cars) + 1, int(ch, 16)))
    if len(cars) != 10:
        return None
    cars.sort(key=lambda item: -item[1])
    return [number for number, _ in cars]


def issue_number(draw_minute: datetime) -> str:
    """YYMMDD + 4-digit daily sequence in Beijing time (00:01 = 0001 ... 00:00 next day = 1440)."""
    local = draw_minute.astimezone(BEIJING).replace(second=0, microsecond=0)
    day = local
    seq = local.hour * 60 + local.minute
    if seq == 0:
        day = day - timedelta(days=1)
        seq = 1440
    return f"{day.strftime('%y%m%d')}{seq:04d}"


def winning_block_time(minute_ts: int) -> int:
    return int(minute_ts) // 60 * 60 + 3


class BscClient:
    """Minimal JSON-RPC client (eth_getBlockByNumber); tries the configured nodes in order."""

    def __init__(self, urls, timeout: float = 10.0):
        self.urls = tuple(u.rstrip("/") for u in urls if u)
        if not self.urls:
            self.urls = (DEFAULT_BSC_RPC_URL,)
        self.timeout = timeout
        self._cache: dict[int, tuple[str, int]] = {}
        self._rate = 0.75   # seconds per block (re-measured)

    async def _block_raw(self, tag: str) -> tuple[int, str, int]:
        last: Exception | None = None
        for url in self.urls:
            try:
                async with httpx.AsyncClient(timeout=self.timeout) as client:
                    response = await client.post(url, json={
                        "jsonrpc": "2.0", "method": "eth_getBlockByNumber", "params": [tag, False], "id": 1,
                    })
                response.raise_for_status()
                result = (response.json() or {}).get("result")
                if not result:
                    raise JsftError("BSC RPC 未返回区块")
                return int(result["number"], 16), str(result["hash"]), int(result["timestamp"], 16)
            except Exception as exc:   # try the next node
                last = exc
        raise JsftError(f"BSC RPC 不可用: {type(last).__name__}")

    async def latest(self) -> tuple[int, str, int]:
        number, block_hash, ts = await self._block_raw("latest")
        self._cache[number] = (block_hash, ts)
        return number, block_hash, ts

    async def block(self, number: int) -> tuple[str, int]:
        if number in self._cache:
            return self._cache[number]
        _, block_hash, ts = await self._block_raw(hex(int(number)))
        if len(self._cache) > 400:
            for key in sorted(self._cache)[:200]:
                self._cache.pop(key, None)
        self._cache[int(number)] = (block_hash, ts)
        return block_hash, ts

    async def first_block_at_or_after(self, target_ts: int, latest: tuple[int, str, int]):
        """(number, hash, ts) of the first block with timestamp >= target_ts (latest must be >= target)."""
        top_n, top_hash, top_ts = latest
        if top_ts < target_ts:
            raise JsftError("目标时间的区块尚未产生")
        guess = max(1, top_n - int((top_ts - target_ts) / self._rate))
        hi = min(top_n, guess)
        _, ts = await self.block(hi)
        step = 64
        if ts >= target_ts:           # guess is at/after the target: walk down to a block before it
            lo = hi
            while True:
                lo = max(0, lo - step)
                if lo == 0 or (await self.block(lo))[1] < target_ts:
                    break
                hi = lo
                step *= 2
        else:                          # guess is before the target: walk up to a block at/after it
            lo = hi
            hi = lo
            while True:
                hi = min(top_n, lo + step)
                if hi == top_n or (await self.block(hi))[1] >= target_ts:
                    break
                lo = hi
                step *= 2
        while lo < hi:
            mid = (lo + hi) // 2
            if (await self.block(mid))[1] < target_ts:
                lo = mid + 1
            else:
                hi = mid
        block_hash, ts = await self.block(lo)
        if top_n > 2000:  # keep the per-block rate calibrated (cheap: once per found block)
            older = max(1, top_n - 1000)
            try:
                _, older_ts = await self.block(older)
                if top_ts > older_ts:
                    self._rate = max(0.2, min(5.0, (top_ts - older_ts) / (top_n - older)))
            except JsftError:
                pass
        return lo, block_hash, ts


class JsftRecorder:
    """Records one draw per minute (and back-fills the ones missed) into the store."""

    def __init__(self, store, client: BscClient, *, initial_backfill: int = 600,
                 max_backfill: int = 4320, per_step: int = 2):
        self.store = store
        self.client = client
        self.initial_backfill = max(1, int(initial_backfill))
        self.max_backfill = max(1, int(max_backfill))
        self.per_step = max(1, int(per_step))
        self._retry_at = 0.0
        self.stats = {"recorded": 0, "errors": 0}

    def latest_minute(self, now: float | None = None) -> int:
        now = time.time() if now is None else now
        minute = int(now) // 60 * 60
        return minute if int(now) - minute >= 3 else minute - 60

    def plan(self, now: float | None = None) -> list[int]:
        """Missing draw minutes (newest first) in the window we promise to cover."""
        latest = self.latest_minute(now)
        floor = self.store.jsft_floor()
        if floor <= 0:
            floor = latest - 60 * (self.initial_backfill - 1)
            self.store.set_jsft_floor(floor)
        floor = max(floor, latest - 60 * (self.max_backfill - 1))
        have = self.store.jsft_existing(floor, latest)
        return [m for m in range(latest, floor - 1, -60) if m not in have]

    async def step(self, now: float | None = None) -> int:
        """Record up to `per_step` missing draws (newest first); returns how many were stored."""
        if time.monotonic() < self._retry_at:
            return 0
        pending = self.plan(now)
        if not pending:
            return 0
        recorded = 0
        try:
            latest = await self.client.latest()
            for minute in pending[: self.per_step]:
                target = winning_block_time(minute)
                if latest[2] < target:
                    break
                number, block_hash, ts = await self.client.first_block_at_or_after(target, latest)
                if ts >= minute + 60:
                    logger.warning("BSC 飞艇: %s 本分钟没有找到符合规则的区块", minute)
                    continue
                result = result_from_hash(block_hash)
                if result is None:
                    continue
                issue = issue_number(datetime.fromtimestamp(minute, timezone.utc))
                if self.store.record_jsft_draw(minute, issue, number, block_hash, ts, result):
                    recorded += 1
                    self.stats["recorded"] += 1
        except Exception as exc:
            self.stats["errors"] += 1
            self._retry_at = time.monotonic() + 5
            logger.info("BSC 飞艇 recorder waiting: %s", exc)
        return recorded


# --- 飞艇走势图: which chart columns each draw hits -------------------------------------------

def _tab_defs():
    nums = [str(n) for n in range(1, 11)]
    tabs = []
    for i, name in enumerate(POSITION_NAMES):
        tabs.append({
            "key": f"p{i + 1}", "title": name,
            "groups": [("号码分布", nums), ("大小", ["大", "小"]), ("单双", ["单", "双"])],
        })
    tabs.append({
        "key": "sum", "title": "冠亚和",
        "groups": [("和值", [str(n) for n in range(3, 20)]), ("大小", ["大", "小"]), ("单双", ["单", "双"])],
    })
    pairs = [(i, 9 - i) for i in range(5)]
    tabs.append({
        "key": "lh", "title": "龙虎",
        "groups": [(f"{POSITION_NAMES[a]}vs{POSITION_NAMES[b]}", ["龙", "虎"]) for a, b in pairs],
    })
    return tabs


TABS = _tab_defs()
TAB_KEYS = tuple(tab["key"] for tab in TABS)


def tab_hits(key: str, result: list[int]) -> list[int]:
    """Column indexes (across the tab's groups, left to right) hit by one draw."""
    if key == "sum":
        total = result[0] + result[1]
        return [total - 3, 17 + (0 if total >= SUM_BIG_FROM else 1), 19 + (0 if total % 2 else 1)]
    if key == "lh":
        return [2 * i + (0 if result[i] > result[9 - i] else 1) for i in range(5)]
    value = result[int(key[1:]) - 1]
    return [value - 1, 10 + (0 if value >= NUMBER_BIG_FROM else 1), 12 + (0 if value % 2 else 1)]


def column_stats(flags: list[bool]) -> dict:
    """出现次数 / 出现率 / 当前遗漏 / 平均遗漏 / 最大遗漏 / 最大连出 of one column (oldest first)."""
    hits = run = streak = max_streak = max_miss = 0
    for hit in flags:
        if hit:
            hits += 1
            streak += 1
            max_streak = max(max_streak, streak)
            run = 0
        else:
            streak = 0
            run += 1
            max_miss = max(max_miss, run)
    total = len(flags)
    return {
        "hits": hits, "rate": round(hits * 100 / total, 1) if total else None,
        "cur_miss": run, "max_miss": max_miss, "max_streak": max_streak,
        "avg_miss": round((total - hits) / (hits + 1), 1) if total else None,
    }


def trend_chart(key: str, rows: list[dict]) -> dict:
    """One tab of the chart for `rows` (oldest first; each has issue/time/result)."""
    tab = next((t for t in TABS if t["key"] == key), TABS[0])
    hits = [tab_hits(tab["key"], row["result"]) for row in rows]
    groups, index = [], 0
    for title, labels in tab["groups"]:
        cols = []
        for label in labels:
            flags = [index in h for h in hits]
            cols.append({"label": label, "index": index, **column_stats(flags)})
            index += 1
        groups.append({"title": title, "columns": cols})
    return {
        "tab": tab["key"], "title": tab["title"], "count": len(rows), "groups": groups,
        "items": [
            {"issue": row["issue"], "time": row["time"], "result": row["result"], "hit": h}
            for row, h in zip(rows, hits)
        ],
    }
