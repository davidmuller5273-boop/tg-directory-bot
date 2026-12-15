"""Stream a multipart upload straight into the temp-store directory.

Starlette's request.form() spools uploaded files into SpooledTemporaryFile, which rolls over to the
system temp dir (/tmp, often a small tmpfs, and PrivateTmp in the service) once it passes 1MB, and the
file would then be copied a second time into the store. Here the request body is fed chunk by chunk to
python-multipart and the file part is written directly to its final random name under files_dir, so
nothing is held in memory beyond one chunk and nothing is written twice. Free-space and size limits are
checked while the data arrives, so a huge upload is stopped early and its partial file removed.
"""
from __future__ import annotations

import contextlib
from dataclasses import dataclass, field
from typing import AsyncIterator
from urllib.parse import parse_qsl

try:
    from python_multipart.multipart import MultipartParser, parse_options_header
except ImportError:  # older package name
    from multipart.multipart import MultipartParser, parse_options_header  # type: ignore

from .temp_store import MAX_PASSWORD_LEN, TEXT_MAX_BYTES, TempStore, TempStoreError

FIELD_LIMITS = {"text": TEXT_MAX_BYTES * 2, "password": MAX_PASSWORD_LEN * 8, "expiry": 64}
URLENCODED_MAX = TEXT_MAX_BYTES * 4 + 64 * 1024  # percent-encoding can triple the text size
SPACE_CHECK_EVERY = 8 * 1024 * 1024


@dataclass
class Received:
    fields: dict[str, str] = field(default_factory=dict)
    file_name: str = ""
    stored_name: str = ""
    file_size: int = 0


class _Writer:
    def __init__(self, store: TempStore) -> None:
        self.store = store
        self.out = Received()
        self.header_name = b""
        self.header_value = b""
        self.disposition = b""
        self.part_field = ""
        self.part_is_file = False
        self.buf = bytearray()
        self.handle = None
        self.since_check = 0
        self.files_seen = 0

    def on_part_begin(self) -> None:
        self.header_name = self.header_value = self.disposition = b""
        self.part_field, self.part_is_file = "", False
        self.buf = bytearray()

    def on_header_field(self, data: bytes, start: int, end: int) -> None:
        self.header_name += data[start:end]

    def on_header_value(self, data: bytes, start: int, end: int) -> None:
        self.header_value += data[start:end]

    def on_header_end(self) -> None:
        if self.header_name.lower() == b"content-disposition":
            self.disposition = self.header_value
        self.header_name = self.header_value = b""

    def on_headers_finished(self) -> None:
        _, options = parse_options_header(self.disposition)
        name = options.get(b"name", b"")
        try:
            self.part_field = name.decode("utf-8")
        except UnicodeDecodeError:
            self.part_field = name.decode("latin-1")
        if b"filename" in options:
            self.files_seen += 1
            if self.files_seen > 1:
                raise TempStoreError("bad_input", "一次只能存一个文件")
            self.part_is_file = True
            raw = options[b"filename"]
            try:
                self.out.file_name = raw.decode("utf-8")
            except UnicodeDecodeError:
                self.out.file_name = raw.decode("latin-1")
            if self.out.file_name:
                self.out.stored_name = self.store.new_upload_name()
                self.handle = open(self.store.files_dir / self.out.stored_name, "wb")

    def on_part_data(self, data: bytes, start: int, end: int) -> None:
        chunk = data[start:end]
        if self.part_is_file:
            if self.handle is None:
                return  # empty filename: the browser's "no file chosen"
            self.out.file_size += len(chunk)
            self.store.check_upload_size(self.out.file_size)
            self.since_check += len(chunk)
            if self.since_check >= SPACE_CHECK_EVERY:
                self.since_check = 0
                self.store.check_space()
            self.handle.write(chunk)
        else:
            limit = FIELD_LIMITS.get(self.part_field, 4096)
            if len(self.buf) + len(chunk) > limit:
                if self.part_field == "text":
                    raise TempStoreError("too_big", "文字太长了，最多 1MB")
                raise TempStoreError("bad_input", "提交内容格式不对")
            self.buf += chunk

    def on_part_end(self) -> None:
        if self.part_is_file:
            if self.handle is not None:
                self.handle.close()
                self.handle = None
        elif self.part_field:
            self.out.fields[self.part_field] = bytes(self.buf).decode("utf-8", "replace")

    def close(self) -> None:
        if self.handle is not None:
            with contextlib.suppress(Exception):
                self.handle.close()
            self.handle = None

    def discard(self) -> None:
        self.close()
        if self.out.stored_name:
            with contextlib.suppress(OSError):
                (self.store.files_dir / self.out.stored_name).unlink()


async def receive_store_request(store: TempStore, content_type: str, stream: AsyncIterator[bytes],
                                content_length: int = 0) -> Received:
    """Parse the upload, streaming the file to disk. On any error the partial file is deleted."""
    ctype, params = parse_options_header(content_type or "")
    if content_length:
        if store.max_file_bytes and content_length > store.max_file_bytes + URLENCODED_MAX:
            raise TempStoreError("too_big", f"文件太大了，单个文件最多 {store.max_file_bytes // (1024 * 1024)}MB")
        store.check_space(content_length)
    else:
        store.check_space()

    if ctype == b"application/x-www-form-urlencoded":
        body = bytearray()
        async for chunk in stream:
            body += chunk
            if len(body) > URLENCODED_MAX:
                raise TempStoreError("too_big", "文字太长了，最多 1MB")
        out = Received()
        for k, v in parse_qsl(bytes(body).decode("utf-8", "replace"), keep_blank_values=True):
            out.fields[k] = v
        return out

    boundary = params.get(b"boundary")
    if ctype != b"multipart/form-data" or not boundary:
        raise TempStoreError("bad_input", "提交内容格式不对")
    writer = _Writer(store)
    parser = MultipartParser(boundary, {
        "on_part_begin": writer.on_part_begin,
        "on_part_data": writer.on_part_data,
        "on_part_end": writer.on_part_end,
        "on_header_field": writer.on_header_field,
        "on_header_value": writer.on_header_value,
        "on_header_end": writer.on_header_end,
        "on_headers_finished": writer.on_headers_finished,
    })
    try:
        async for chunk in stream:
            parser.write(chunk)
        parser.finalize()
        writer.close()
        if writer.out.file_size == 0 and writer.out.stored_name:
            writer.discard()
            writer.out.stored_name = ""
        return writer.out
    except BaseException:
        writer.discard()
        raise
