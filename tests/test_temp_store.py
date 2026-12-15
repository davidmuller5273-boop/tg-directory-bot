"""188.ms/188.ms 临时存储：存、取、错误密码、删除、过期、大小限制、限流、上传下载。"""
import io
import tempfile
import unittest
from pathlib import Path

try:
    from fastapi.testclient import TestClient
except ImportError:  # pragma: no cover
    TestClient = None

from tg_directory_bot.temp_store import (
    DEFAULT_EXPIRY, EXPIRY_OPTIONS, MAX_EXPIRY_SECONDS, RateLimiter, TempStore, TempStoreError, safe_filename,
)
from tg_directory_bot.temp_store_web import content_disposition
from tests.test_tron_ai import make_config

MB = 1024 * 1024


class Clock:
    def __init__(self, t=1_800_000_000.0):
        self.t = t

    def __call__(self):
        return self.t


def new_store(temp, clock=None, **kw):
    kw.setdefault("pepper", "test-pepper")
    return TempStore(Path(temp) / "ts", now=clock or Clock(), **kw)


class TempStoreTest(unittest.TestCase):
    def test_expiry_options_default_and_max_are_three_months(self):
        self.assertEqual([v[0] for v in EXPIRY_OPTIONS.values()], ["1天", "7天", "30天", "3个月"])
        self.assertEqual(DEFAULT_EXPIRY, "3m")
        self.assertEqual(EXPIRY_OPTIONS["3m"][1], 90 * 86400)
        self.assertEqual(MAX_EXPIRY_SECONDS, 90 * 86400)

    def test_store_and_retrieve_text_and_file(self):
        with tempfile.TemporaryDirectory() as temp:
            store = new_store(temp)
            item = store.store("秘密1234", "你好 hello", io.BytesIO(b"abc" * 10), "../报告 final.txt", "1d")
            self.assertEqual(item.expires_at - item.created_at, 86400)
            got = store.lookup("秘密1234")
            self.assertEqual(got.id, item.id)
            self.assertEqual(store.read_text(got), "你好 hello")
            self.assertEqual(got.file_name, "报告 final.txt")  # path stripped
            self.assertEqual(store.file_path(got).read_bytes(), b"abc" * 10)
            self.assertEqual(store.used_bytes(), 30 + len("你好 hello".encode()))
            self.assertTrue(store.file_path(got).name.endswith(".bin"))
            self.assertNotIn("报告", store.file_path(got).name)  # random on-disk name

    def test_default_expiry_is_three_months(self):
        with tempfile.TemporaryDirectory() as temp:
            item = new_store(temp).store("pass1", "x")
            self.assertEqual(item.expires_at - item.created_at, 90 * 86400)

    def test_bad_expiry_rejected(self):
        with tempfile.TemporaryDirectory() as temp:
            store = new_store(temp)
            for bad in ("6m", "180d", "", "forever", "1h"):
                with self.assertRaises(TempStoreError):
                    store.store("pass1", "x", expiry=bad)

    def test_password_not_stored_in_plaintext(self):
        with tempfile.TemporaryDirectory() as temp:
            store = new_store(temp)
            store.store("my-super-password", "SECRET-BODY", io.BytesIO(b"filebytes"), "a.bin")
            blob = b"".join(p.read_bytes() for p in Path(temp).rglob("*") if p.is_file() and p.name != ".pepper")
            self.assertNotIn(b"my-super-password", blob)
            self.assertEqual(len(store.key_hash("my-super-password")), 64)
            self.assertNotEqual(store.key_hash("my-super-password"), TempStore(
                Path(temp) / "other", pepper="another").key_hash("my-super-password"))

    def test_wrong_password_and_nothing_stored(self):
        with tempfile.TemporaryDirectory() as temp:
            store = new_store(temp)
            store.store("right-pass", "hi")
            self.assertIsNone(store.lookup("wrong-pass"))
            self.assertFalse(store.delete("wrong-pass"))
            self.assertIsNotNone(store.lookup("right-pass"))
            with self.assertRaises(TempStoreError) as ctx:
                store.store("x", "y")
            self.assertEqual(ctx.exception.code, "bad_input")  # min length 4
            with self.assertRaises(TempStoreError):
                store.store("abcd", "")  # nothing to store

    def test_duplicate_password_rejected(self):
        with tempfile.TemporaryDirectory() as temp:
            store = new_store(temp)
            store.store("same-pass", "one")
            with self.assertRaises(TempStoreError) as ctx:
                store.store("same-pass", "two", io.BytesIO(b"zz"), "z.txt")
            self.assertEqual(ctx.exception.code, "exists")
            self.assertEqual(store.read_text(store.lookup("same-pass")), "one")
            self.assertEqual(len(list(store.files_dir.iterdir())), 1)  # rejected upload left no file behind

    def test_delete_removes_item_and_files(self):
        with tempfile.TemporaryDirectory() as temp:
            store = new_store(temp)
            store.store("del-pass", "t", io.BytesIO(b"data"), "d.bin")
            self.assertEqual(len(list(store.files_dir.iterdir())), 2)
            self.assertTrue(store.delete("del-pass"))
            self.assertIsNone(store.lookup("del-pass"))
            self.assertEqual(list(store.files_dir.iterdir()), [])
            self.assertFalse(store.delete("del-pass"))
            store.store("del-pass", "again")  # the password is free again

    def test_expiry_on_access_and_purge(self):
        with tempfile.TemporaryDirectory() as temp:
            clock = Clock()
            store = new_store(temp, clock)
            store.store("p-one", "a", io.BytesIO(b"1"), "1.bin", "1d")
            store.store("p-two", "b", io.BytesIO(b"2"), "2.bin", "7d")
            store.store("p-three", "c", expiry="3m")
            clock.t += 86400 - 1
            self.assertIsNotNone(store.lookup("p-one"))
            clock.t += 2
            self.assertIsNone(store.lookup("p-one"))  # expired -> removed on access
            self.assertEqual(len(list(store.files_dir.iterdir())), 3)  # p-two (2 files) + p-three (1)
            clock.t += 7 * 86400
            self.assertEqual(store.purge_expired(), 1)  # p-two swept by the background task
            self.assertIsNone(store.lookup("p-two"))
            self.assertEqual(len(list(store.files_dir.iterdir())), 1)
            clock.t += 90 * 86400
            self.assertEqual(store.purge_expired(), 1)
            self.assertEqual(list(store.files_dir.iterdir()), [])
            store.store("p-one", "reuse after expiry")

    def test_expired_password_can_be_reused(self):
        with tempfile.TemporaryDirectory() as temp:
            clock = Clock()
            store = new_store(temp, clock)
            store.store("again-pass", "old", expiry="1d")
            clock.t += 2 * 86400
            store.store("again-pass", "new")
            self.assertEqual(store.read_text(store.lookup("again-pass")), "new")

    def test_file_size_limit(self):
        with tempfile.TemporaryDirectory() as temp:
            store = new_store(temp, max_file_bytes=1000)
            store.store("ok-pass", "", io.BytesIO(b"x" * 1000), "ok.bin")
            with self.assertRaises(TempStoreError) as ctx:
                store.store("big-pass", "", io.BytesIO(b"x" * 1001), "big.bin")
            self.assertEqual(ctx.exception.code, "too_big")
            self.assertIsNone(store.lookup("big-pass"))
            self.assertEqual(len(list(store.files_dir.iterdir())), 1)  # partial upload cleaned up

    def test_text_size_limit(self):
        with tempfile.TemporaryDirectory() as temp:
            store = new_store(temp)
            store.store("text-ok", "a" * MB)
            with self.assertRaises(TempStoreError) as ctx:
                store.store("text-big", "a" * (MB + 1))
            self.assertEqual(ctx.exception.code, "too_big")
            with self.assertRaises(TempStoreError):
                store.store("text-cn", "你" * (MB // 3 + 1))  # limit counts UTF-8 bytes

    def test_total_cap(self):
        with tempfile.TemporaryDirectory() as temp:
            clock = Clock()
            store = new_store(temp, clock, total_cap_bytes=100)
            store.store("cap-one", "", io.BytesIO(b"x" * 60), "a.bin", "1d")
            with self.assertRaises(TempStoreError) as ctx:
                store.store("cap-two", "", io.BytesIO(b"x" * 60), "b.bin")
            self.assertEqual(ctx.exception.code, "full")
            self.assertEqual(len(list(store.files_dir.iterdir())), 1)
            clock.t += 2 * 86400  # first one expired -> room again
            store.store("cap-two", "", io.BytesIO(b"x" * 60), "b.bin")

    def test_default_total_cap_is_5gb_in_config(self):
        with tempfile.TemporaryDirectory() as temp:
            cfg = make_config(temp)
            self.assertEqual(cfg.temp_store_total_mb, 5120)
            self.assertEqual(cfg.temp_store_max_mb, 100)

    def test_rate_limiter(self):
        clock = Clock(1000.0)
        limiter = RateLimiter(10, 600, now=clock)
        for _ in range(9):
            limiter.hit("1.2.3.4")
        self.assertEqual(limiter.retry_after("1.2.3.4"), 0)
        limiter.hit("1.2.3.4")
        self.assertGreater(limiter.retry_after("1.2.3.4"), 0)
        self.assertEqual(limiter.retry_after("5.6.7.8"), 0)
        clock.t += 601
        self.assertEqual(limiter.retry_after("1.2.3.4"), 0)

    def test_helpers(self):
        self.assertEqual(safe_filename("C:\\x\\y\\a.txt"), "a.txt")
        self.assertEqual(safe_filename("\x00\n"), "file")
        header = content_disposition("报告 \"1\".pdf")
        self.assertIn("filename*=UTF-8''%E6%8A%A5%E5%91%8A%20%221%22.pdf", header)
        self.assertTrue(header.startswith("attachment; filename=\""))
        self.assertTrue(header.isascii())


@unittest.skipIf(TestClient is None, "FastAPI test dependencies are not installed")
class TempStoreWebTest(unittest.TestCase):
    def client(self, temp, **extra):
        from tg_directory_bot.web import create_app
        extra.setdefault("temp_store_max_mb", 1)
        config = make_config(temp, temp_store_dir=str(Path(temp) / "ts"), **extra)
        return TestClient(create_app(config), client=("127.0.0.1", 50000))  # nginx peer: forwarded IP headers are trusted

    def save(self, c, password="web-pass", text="", file=None, expiry="3m", headers=None):
        files = {"file": file} if file else None
        return c.post("/188.ms/store", data={"password": password, "text": text, "expiry": expiry},
                      files=files, headers=headers or {})

    def test_page_and_default_expiry_option(self):
        with tempfile.TemporaryDirectory() as temp, self.client(temp) as c:
            page = c.get("/188.ms")
            self.assertEqual(page.status_code, 200)
            self.assertEqual(page.headers["cache-control"], "no-store")
            for label in ("1天", "7天", "30天", "3个月"):
                self.assertIn(label, page.text)
            self.assertNotIn("6个月", page.text)
            self.assertIn('<option value="3m" selected>3个月</option>', page.text)
            self.assertEqual(c.get("/188.ms?tab=open").status_code, 200)

    def test_store_open_download_delete_flow(self):
        with tempfile.TemporaryDirectory() as temp, self.client(temp) as c:
            r = self.save(c, "flow-pass", "你好，世界", ("中文 文件.txt", b"file-content", "text/plain"))
            self.assertEqual(r.status_code, 200)
            self.assertIn("已存入", r.text)
            self.assertEqual(r.headers["cache-control"], "no-store")
            opened = c.post("/188.ms/open", data={"password": "flow-pass"})
            self.assertEqual(opened.status_code, 200)
            self.assertIn("你好，世界", opened.text)
            self.assertIn("复制文字", opened.text)
            self.assertIn("中文 文件.txt", opened.text)
            dl = c.post("/188.ms/download", data={"password": "flow-pass"})
            self.assertEqual(dl.content, b"file-content")
            self.assertEqual(dl.headers["cache-control"], "no-store")
            disp = dl.headers["content-disposition"]
            self.assertIn("filename*=UTF-8''%E4%B8%AD%E6%96%87%20%E6%96%87%E4%BB%B6.txt", disp)
            deleted = c.post("/188.ms/delete", data={"password": "flow-pass"})
            self.assertIn("已删除", deleted.text)
            self.assertEqual(c.post("/188.ms/open", data={"password": "flow-pass"}).status_code, 404)
            self.assertEqual(c.post("/188.ms/download", data={"password": "flow-pass"}).status_code, 404)

    def test_text_is_escaped(self):
        with tempfile.TemporaryDirectory() as temp, self.client(temp) as c:
            self.save(c, "xss-pass", "</textarea><script>alert(1)</script>")
            page = c.post("/188.ms/open", data={"password": "xss-pass"}).text
            self.assertNotIn("<script>alert(1)</script>", page)
            self.assertIn("&lt;script&gt;", page)

    def test_wrong_password_and_duplicate(self):
        with tempfile.TemporaryDirectory() as temp, self.client(temp) as c:
            self.save(c, "dup-pass", "one")
            wrong = c.post("/188.ms/open", data={"password": "nope-nope"})
            self.assertEqual(wrong.status_code, 404)
            self.assertIn("密码不对", wrong.text)
            self.assertEqual(c.post("/188.ms/delete", data={"password": "nope-nope"}).status_code, 404)
            self.assertIn("one", c.post("/188.ms/open", data={"password": "dup-pass"}).text)
            dup = self.save(c, "dup-pass", "two")
            self.assertEqual(dup.status_code, 409)
            self.assertIn("换一个密码", dup.text)
            self.assertEqual(self.save(c, "abc", "x").status_code, 400)  # too short
            self.assertEqual(self.save(c, "okay-pass", "x", expiry="180d").status_code, 400)
            self.assertEqual(self.save(c, "none-pass", "").status_code, 400)

    def test_size_limit(self):
        with tempfile.TemporaryDirectory() as temp, self.client(temp) as c:  # max 1MB
            ok = self.save(c, "size-ok", file=("a.bin", b"x" * MB, "application/octet-stream"))
            self.assertIn("已存入", ok.text)
            big = self.save(c, "size-big", file=("b.bin", b"x" * (MB + 1), "application/octet-stream"))
            self.assertEqual(big.status_code, 400)
            self.assertIn("文件太大", big.text)
            huge = self.save(c, "size-huge", file=("c.bin", b"x" * (5 * MB), "application/octet-stream"))
            self.assertEqual(huge.status_code, 413)
            self.assertEqual(c.post("/188.ms/open", data={"password": "size-big"}).status_code, 404)

    def test_total_cap_via_config(self):
        with tempfile.TemporaryDirectory() as temp, self.client(temp, temp_store_total_mb=1) as c:
            self.assertIn("已存入", self.save(c, "cap-a", file=("a", b"x" * 700_000, "x/y")).text)
            full = self.save(c, "cap-b", file=("b", b"x" * 700_000, "x/y"))
            self.assertIn("存储空间已满", full.text)

    def test_rate_limit_on_failures(self):
        with tempfile.TemporaryDirectory() as temp, self.client(temp) as c:
            self.save(c, "rate-pass", "secret")
            hdr = {"x-real-ip": "203.0.113.9"}
            for i in range(10):
                r = c.post("/188.ms/open", data={"password": f"guess-{i}-x"}, headers=hdr)
                self.assertEqual(r.status_code, 404)
            blocked = c.post("/188.ms/open", data={"password": "rate-pass"}, headers=hdr)  # even the right one
            self.assertEqual(blocked.status_code, 429)
            self.assertNotIn("secret", blocked.text)
            self.assertEqual(c.post("/188.ms/delete", data={"password": "rate-pass"}, headers=hdr).status_code, 429)
            self.assertEqual(c.post("/188.ms/download", data={"password": "rate-pass"}, headers=hdr).status_code, 429)
            other = c.post("/188.ms/open", data={"password": "rate-pass"}, headers={"x-real-ip": "203.0.113.10"})
            self.assertEqual(other.status_code, 200)  # other visitors are unaffected

    def test_duplicate_store_counts_as_failed_guess(self):
        with tempfile.TemporaryDirectory() as temp, self.client(temp) as c:
            self.save(c, "taken-pass", "x")
            hdr = {"x-real-ip": "198.51.100.7"}
            for _ in range(10):
                self.assertEqual(self.save(c, "taken-pass", "y", headers=hdr).status_code, 409)
            self.assertEqual(self.save(c, "free-pass", "y", headers=hdr).status_code, 429)

    def test_expiry_through_web(self):
        with tempfile.TemporaryDirectory() as temp, self.client(temp) as c:
            clock = Clock()
            c.app.state.temp_store._now = clock
            self.save(c, "exp-pass", "temp", expiry="1d")
            self.assertEqual(c.post("/188.ms/open", data={"password": "exp-pass"}).status_code, 200)
            clock.t += 86401
            self.assertEqual(c.post("/188.ms/open", data={"password": "exp-pass"}).status_code, 404)

    def test_disabled(self):
        with tempfile.TemporaryDirectory() as temp, self.client(temp, temp_store=False) as c:
            self.assertEqual(c.get("/188.ms").status_code, 404)


if __name__ == "__main__":
    unittest.main()
