"""188.ms/188.ms 临时存储：用密码存文字/文件，用同一个密码取出或删除。

- 密码就是"钥匙"：只保存 scrypt(密码, 服务器私有 pepper) 的哈希，不保存明文，也没有"列表"接口。
- 文件和文字都放在磁盘上随机命名的文件里；元数据放在同目录下的 SQLite（扩展名 .tsdb，
  避免被 backup-to-github 当成数据库打包上传——这里存的是别人的临时内容，不该进备份）。
- 过期自动清理（后台任务 + 每次访问时）。
"""
from __future__ import annotations

import contextlib
import hashlib
import os
import re
import secrets
import shutil
import sqlite3
import threading
import time
import unicodedata
from dataclasses import dataclass
from pathlib import Path
from typing import BinaryIO, Callable

DAY = 86400
# key -> (界面文字, 秒数)；最长 3 个月（90 天），默认也是 3 个月
EXPIRY_OPTIONS: dict[str, tuple[str, int]] = {
    "1d": ("1天", 1 * DAY),
    "7d": ("7天", 7 * DAY),
    "30d": ("30天", 30 * DAY),
    "3m": ("3个月", 90 * DAY),
}
DEFAULT_EXPIRY = "3m"
MAX_EXPIRY_SECONDS = max(sec for _, sec in EXPIRY_OPTIONS.values())
MIN_PASSWORD_LEN = 4
MAX_PASSWORD_LEN = 200
TEXT_MAX_BYTES = 1024 * 1024  # 文字最多 1MB
CHUNK = 1024 * 1024


class TempStoreError(Exception):
    """User-facing error. code: bad_input / exists / too_big / full / not_found."""

    def __init__(self, code: str, message: str) -> None:
        super().__init__(message)
        self.code = code
        self.message = message


@dataclass(frozen=True)
class Item:
    id: str
    text_file: str
    text_size: int
    file_name: str
    file_stored: str
    file_size: int
    created_at: float
    expires_at: float


def safe_filename(name: str) -> str:
    """Original file name made safe for headers/storage metadata (no path, no control chars)."""
    name = (name or "").replace("\\", "/").split("/")[-1]
    name = re.sub(r"[\x00-\x1f\x7f]", "", name).strip().strip(".")
    return (name[:200] or "file")


class TempStore:
    def __init__(
        self, directory: str | Path, max_file_bytes: int = 0,
        total_cap_bytes: int = 0, pepper: str = "",
        now: Callable[[], float] = time.time, min_free_bytes: int = 1024 * 1024 * 1024,
    ) -> None:
        self.dir = Path(directory)
        self.files_dir = self.dir / "files"
        self.db_path = self.dir / "temp_store.tsdb"
        self.max_file_bytes = int(max_file_bytes)
        self.total_cap_bytes = int(total_cap_bytes)   # 0 = 不限
        self.min_free_bytes = int(min_free_bytes)
        self.free_space: Callable[[], int] = self._disk_free  # 测试可替换
        self._now = now
        self._lock = threading.Lock()
        self.files_dir.mkdir(parents=True, exist_ok=True)
        self._pepper = (pepper or self._load_pepper()).encode()
        with self._conn() as conn:
            conn.execute("PRAGMA journal_mode = WAL")
            conn.executescript(
                """
                CREATE TABLE IF NOT EXISTS temp_items (
                    id TEXT PRIMARY KEY,
                    key_hash TEXT NOT NULL UNIQUE,
                    text_file TEXT NOT NULL DEFAULT '',
                    text_size INTEGER NOT NULL DEFAULT 0,
                    file_name TEXT NOT NULL DEFAULT '',
                    file_stored TEXT NOT NULL DEFAULT '',
                    file_size INTEGER NOT NULL DEFAULT 0,
                    created_at REAL NOT NULL,
                    expires_at REAL NOT NULL
                );
                CREATE INDEX IF NOT EXISTS idx_temp_items_expires ON temp_items(expires_at);
                """
            )

    # ---- internals ----
    def _load_pepper(self) -> str:
        path = self.dir / ".pepper"
        if path.exists():
            value = path.read_text().strip()
            if value:
                return value
        value = secrets.token_hex(32)
        fd = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
        with os.fdopen(fd, "w") as handle:
            handle.write(value)
        return value

    @contextlib.contextmanager
    def _conn(self):
        conn = sqlite3.connect(self.db_path, timeout=15)
        conn.row_factory = sqlite3.Row
        try:
            with conn:
                yield conn
        finally:
            conn.close()

    def key_hash(self, password: str) -> str:
        pw = unicodedata.normalize("NFC", password)
        return hashlib.scrypt(pw.encode(), salt=self._pepper, n=2 ** 14, r=8, p=1, dklen=32).hex()

    @staticmethod
    def _row_item(row: sqlite3.Row) -> Item:
        return Item(
            id=row["id"], text_file=row["text_file"], text_size=row["text_size"],
            file_name=row["file_name"], file_stored=row["file_stored"], file_size=row["file_size"],
            created_at=row["created_at"], expires_at=row["expires_at"],
        )

    def _remove_files(self, *names: str) -> None:
        for name in names:
            if name:
                with contextlib.suppress(OSError):
                    (self.files_dir / name).unlink()

    def _drop_row(self, conn: sqlite3.Connection, row: sqlite3.Row) -> None:
        conn.execute("DELETE FROM temp_items WHERE id = ?", (row["id"],))
        self._remove_files(row["text_file"], row["file_stored"])

    @staticmethod
    def check_password(password: str) -> None:
        if len(password) < MIN_PASSWORD_LEN:
            raise TempStoreError("bad_input", f"密码至少 {MIN_PASSWORD_LEN} 位")
        if len(password) > MAX_PASSWORD_LEN:
            raise TempStoreError("bad_input", f"密码最长 {MAX_PASSWORD_LEN} 位")

    def _disk_free(self) -> int:
        return shutil.disk_usage(self.dir).free

    def check_space(self, extra: int = 0) -> None:
        "Refuse when writing extra more bytes would leave less than min_free_bytes free."
        if self.free_space() - extra < self.min_free_bytes:
            raise TempStoreError("no_space", "服务器磁盘空间不足，暂时不能存入，请稍后再试")

    def check_upload_size(self, size: int) -> None:
        if self.max_file_bytes and size > self.max_file_bytes:
            raise TempStoreError("too_big", f"文件太大了，单个文件最多 {self.max_file_bytes // (1024 * 1024)}MB")

    def new_upload_name(self) -> str:
        return secrets.token_hex(16) + ".bin"

    # ---- public API ----
    def used_bytes(self) -> int:
        with self._conn() as conn:
            row = conn.execute(
                "SELECT COALESCE(SUM(text_size + file_size), 0) AS n FROM temp_items WHERE expires_at > ?",
                (self._now(),),
            ).fetchone()
        return int(row["n"])

    def purge_expired(self) -> int:
        with self._conn() as conn:
            rows = conn.execute("SELECT * FROM temp_items WHERE expires_at <= ?", (self._now(),)).fetchall()
            for row in rows:
                self._drop_row(conn, row)
        return len(rows)

    def exists(self, password: str) -> bool:
        return self.lookup(password) is not None

    def lookup(self, password: str) -> Item | None:
        """The live item stored under this password, or None (expired items are removed on the way)."""
        if not password or len(password) > MAX_PASSWORD_LEN:
            return None
        return self._find(self.key_hash(password))

    def _find(self, key: str) -> Item | None:
        with self._conn() as conn:
            row = conn.execute("SELECT * FROM temp_items WHERE key_hash = ?", (key,)).fetchone()
            if row is None:
                return None
            if row["expires_at"] <= self._now():
                self._drop_row(conn, row)
                return None
        return self._row_item(row)

    def delete(self, password: str) -> bool:
        if not password or len(password) > MAX_PASSWORD_LEN:
            return False
        key = self.key_hash(password)
        with self._conn() as conn:
            row = conn.execute("SELECT * FROM temp_items WHERE key_hash = ?", (key,)).fetchone()
            if row is None:
                return False
            live = row["expires_at"] > self._now()
            self._drop_row(conn, row)
        return live

    def read_text(self, item: Item) -> str:
        if not item.text_file:
            return ""
        try:
            return (self.files_dir / item.text_file).read_text(encoding="utf-8")
        except OSError:
            return ""

    def file_path(self, item: Item) -> Path | None:
        if not item.file_stored:
            return None
        path = self.files_dir / item.file_stored
        return path if path.is_file() else None

    def store(
        self, password: str, text: str = "", upload: BinaryIO | None = None, filename: str = "",
        expiry: str = DEFAULT_EXPIRY, stored: tuple[str, int] | None = None,
    ) -> Item:
        """Store text and/or one file under password. Raises TempStoreError (rejects an already-used password)."""
        self.check_password(password)
        if expiry not in EXPIRY_OPTIONS:
            raise TempStoreError("bad_input", "保存时间不对，请从列表里选")
        seconds = EXPIRY_OPTIONS[expiry][1]
        text_bytes = (text or "").encode("utf-8")
        if len(text_bytes) > TEXT_MAX_BYTES:
            raise TempStoreError("too_big", "文字太长了，最多 1MB")
        key = self.key_hash(password)
        if self._find(key) is not None:
            raise TempStoreError("exists", "这个密码已经有内容了，请换一个密码")
        item_id = secrets.token_hex(8)
        text_name = file_stored = ""
        file_size = 0
        created: list[str] = []
        try:
            if stored is not None:
                file_stored, file_size = stored
                created.append(file_stored)
                self.check_upload_size(file_size)
                if file_size == 0:
                    self._remove_files(file_stored)
                    created.clear()
                    file_stored = ""
            elif upload is not None:
                file_stored = secrets.token_hex(16) + ".bin"
                created.append(file_stored)
                with open(self.files_dir / file_stored, "wb") as out:
                    while True:
                        chunk = upload.read(CHUNK)
                        if not chunk:
                            break
                        file_size += len(chunk)
                        self.check_upload_size(file_size)
                        self.check_space()
                        out.write(chunk)
                if file_size == 0:
                    self._remove_files(file_stored)
                    created.clear()
                    file_stored = ""
            if text_bytes:
                text_name = secrets.token_hex(16) + ".txt"
                created.append(text_name)
                (self.files_dir / text_name).write_bytes(text_bytes)
            if not text_bytes and not file_stored:
                raise TempStoreError("bad_input", "请输入文字，或选择一个文件")
            self.check_space(len(text_bytes))
            now = self._now()
            with self._lock:
                with self._conn() as conn:
                    for row in conn.execute("SELECT * FROM temp_items WHERE expires_at <= ?", (now,)).fetchall():
                        self._drop_row(conn, row)
                    used = conn.execute(
                        "SELECT COALESCE(SUM(text_size + file_size), 0) AS n FROM temp_items").fetchone()["n"]
                    if self.total_cap_bytes and used + len(text_bytes) + file_size > self.total_cap_bytes:
                        raise TempStoreError("full", "存储空间已满，请稍后再试或先删除旧内容")
                    try:
                        conn.execute(
                            "INSERT INTO temp_items (id, key_hash, text_file, text_size, file_name, file_stored,"
                            " file_size, created_at, expires_at) VALUES (?,?,?,?,?,?,?,?,?)",
                            (item_id, key, text_name, len(text_bytes), safe_filename(filename) if file_stored else "",
                             file_stored, file_size, now, now + seconds),
                        )
                    except sqlite3.IntegrityError:
                        raise TempStoreError("exists", "这个密码已经有内容了，请换一个密码") from None
            created.clear()
        finally:
            self._remove_files(*created)
        return Item(
            id=item_id, text_file=text_name, text_size=len(text_bytes),
            file_name=safe_filename(filename) if file_stored else "", file_stored=file_stored,
            file_size=file_size, created_at=now, expires_at=now + seconds,
        )


class RateLimiter:
    """Sliding-window counter per key (process-local). hit() records one event."""

    def __init__(self, limit: int = 10, window: float = 600.0, now: Callable[[], float] = time.time) -> None:
        self.limit, self.window, self._now = limit, window, now
        self._hits: dict[str, list[float]] = {}
        self._lock = threading.Lock()

    def _fresh(self, key: str) -> list[float]:
        cutoff = self._now() - self.window
        hits = [t for t in self._hits.get(key, ()) if t > cutoff]
        if hits:
            self._hits[key] = hits
        else:
            self._hits.pop(key, None)
        return hits

    def retry_after(self, key: str) -> int:
        """Seconds until a blocked key may try again; 0 when not blocked."""
        with self._lock:
            hits = self._fresh(key)
            if len(hits) < self.limit:
                return 0
            return max(1, int(hits[len(hits) - self.limit] + self.window - self._now()) + 1)

    def hit(self, key: str) -> None:
        with self._lock:
            hits = self._fresh(key)
            hits.append(self._now())
            self._hits[key] = hits
            if len(self._hits) > 20000:  # keep memory bounded under a flood of addresses
                for stale in list(self._hits)[:5000]:
                    self._fresh(stale)
