# SPDX-License-Identifier: AGPL-3.0-or-later
"""Hanging upload connections (KAN-85).

AC 1: reading a body has an inactivity timeout (server.upload_idle_timeout_s); afterwards the
      request counts as interrupted, the bytes read so far are kept, nothing stays blocked.
AC 2: a new chunk for the same upload does not wait for the hanging request.
AC 4: a hanging connection (a few bytes, then silence) does not stop a second chunk request
      from succeeding within the timeout.
"""

from __future__ import annotations

import json
import socket
import threading
import time
from collections.abc import Callable, Iterator
from contextlib import AbstractContextManager, contextmanager
from pathlib import Path

import httpx
import pytest
import uvicorn
from uvicorn.config import Config

from dronescan.server.api import create_app
from dronescan.server.uploads import (
    ChunkRange,
    OffsetMismatch,
    PartialUpload,
    commit_chunk,
)
from tests.test_server import fake_command, server_settings

UPLOAD_ID = "5d0c6a1e-77aa-4c1b-9e0f-abcdefabcdef"
LiveServer = Callable[[float], AbstractContextManager[httpx.Client]]


@pytest.fixture
def live_server(tmp_path: Path) -> LiveServer:
    """Real uvicorn on a free loopback port (TestClient cannot model a silent connection)."""

    @contextmanager
    def run(idle_timeout_s: float) -> Iterator[httpx.Client]:
        app = create_app(
            tmp_path / "ws",
            server_settings(upload_idle_timeout_s=idle_timeout_s),
            command=fake_command,
        )
        sock = socket.create_server(("127.0.0.1", 0))
        port = sock.getsockname()[1]
        config = Config(app, access_log=False, log_level="warning", proxy_headers=False)
        server = uvicorn.Server(config)
        thread = threading.Thread(target=server.run, kwargs={"sockets": [sock]}, daemon=True)
        thread.start()
        try:
            deadline = time.monotonic() + 10
            while not server.started and time.monotonic() < deadline:
                time.sleep(0.02)
            with httpx.Client(base_url=f"http://127.0.0.1:{port}", timeout=10) as client:
                yield client
        finally:
            server.should_exit = True
            thread.join(timeout=10)

    return run


def new_scan(client: httpx.Client) -> str:
    response = client.post("/api/scans", json={"name": "Testraum"})
    assert response.status_code == 201, response.text
    scan_id: str = response.json()["id"]
    return scan_id


def chunk_headers(start: int, last: int, total: int) -> dict[str, str]:
    return {
        "content-type": "application/octet-stream",
        "upload-id": UPLOAD_ID,
        "content-range": f"bytes {start}-{last}/{total}",
    }


def hanging_post(
    client: httpx.Client, path: str, headers: dict[str, str], length: int, sent: bytes
) -> socket.socket:
    """Open a POST announcing ``length`` body bytes, send only ``sent``, then stay silent."""
    url = httpx.URL(str(client.base_url))
    conn = socket.create_connection((url.host, url.port or 80), timeout=10)
    lines = [f"POST {path} HTTP/1.1", f"Host: {url.host}:{url.port}"]
    lines += [f"{k}: {v}" for k, v in {**headers, "content-length": str(length)}.items()]
    conn.sendall(("\r\n".join(lines) + "\r\n\r\n").encode() + sent)
    return conn


def read_response(conn: socket.socket) -> tuple[int, dict[str, str], dict[str, object]]:
    """Status, headers (lower case) and JSON body of the answer on a raw connection."""
    data = b""
    while b"\r\n\r\n" not in data:
        piece = conn.recv(65536)
        assert piece, f"connection closed without an answer: {data!r}"
        data += piece
    head, _, body = data.partition(b"\r\n\r\n")
    status_line, *header_lines = head.decode().split("\r\n")
    headers = {k.lower(): v.strip() for k, v in (h.split(":", 1) for h in header_lines)}
    while len(body) < int(headers["content-length"]):
        body += conn.recv(65536)
    return int(status_line.split()[1]), headers, json.loads(body)


def offset_of(client: httpx.Client, scan_id: str) -> int:
    status = client.get(f"/api/scans/{scan_id}/uploads/{UPLOAD_ID}")
    assert status.status_code == 200, status.text
    offset: int = status.json()["offset"]
    return offset


def test_hanging_chunk_does_not_block_a_retry_over_another_connection(
    live_server: LiveServer, tmp_path: Path
) -> None:
    """Given a chunk request whose connection sent 100 of 1000 bytes and then went silent
    (the phone's old route), with server.upload_idle_timeout_s = 3
    When the phone sends the same chunk again over a second connection
    Then the second request is stored at once (202, offset 1000) without waiting for the first,
    and the hanging request ends after the timeout with 408 server.upload_stalled and
    Upload-Offset 1000; its stale bytes are not appended (AC 1, AC 2, AC 4).
    """
    with live_server(3.0) as client:
        scan_id = new_scan(client)
        path = f"/api/scans/{scan_id}/flights?filename=flug1.mp4"
        headers = chunk_headers(0, 999, 2000)
        hanging = hanging_post(client, path, headers, 1000, b"a" * 100)
        try:
            time.sleep(0.3)  # the hanging request is reading its body now
            started = time.monotonic()
            retry = client.post(path, content=b"a" * 1000, headers=headers)
            elapsed = time.monotonic() - started

            assert retry.status_code == 202, retry.text
            assert retry.json()["offset"] == 1000
            assert elapsed < 2.5, f"retry waited {elapsed:.1f} s for the hanging request"

            status, answer_headers, body = read_response(hanging)
            assert status == 408 and body["code"] == "server.upload_stalled"
            assert answer_headers["upload-offset"] == "1000"
        finally:
            hanging.close()
        assert offset_of(client, scan_id) == 1000
        assert not list((tmp_path / "ws" / scan_id / ".uploads").glob("*/in-*"))  # no staging


def test_silent_connection_keeps_the_received_prefix_after_the_idle_timeout(
    live_server: LiveServer,
) -> None:
    """Given server.upload_idle_timeout_s = 0.5
    When a chunk request sends 100 of 1000 bytes and then nothing more
    Then after about the timeout it is answered with 408 server.upload_stalled and
    Upload-Offset 100, the status reports offset 100, and the upload continues there (AC 1).
    """
    with live_server(0.5) as client:
        scan_id = new_scan(client)
        path = f"/api/scans/{scan_id}/flights?filename=flug1.mp4"
        started = time.monotonic()
        hanging = hanging_post(client, path, chunk_headers(0, 999, 2000), 1000, b"a" * 100)
        try:
            status, headers, body = read_response(hanging)
        finally:
            hanging.close()
        elapsed = time.monotonic() - started

        assert status == 408 and body["code"] == "server.upload_stalled", body
        assert headers["upload-offset"] == "100"
        assert 0.4 < elapsed < 5
        assert offset_of(client, scan_id) == 100
        more = client.post(path, content=b"b" * 900, headers=chunk_headers(100, 999, 2000))
        assert more.status_code == 202 and more.json()["offset"] == 1000


def test_silent_whole_file_upload_is_refused_after_the_idle_timeout(
    live_server: LiveServer,
) -> None:
    """Given server.upload_idle_timeout_s = 0.5
    When an upload without chunks sends a few bytes and then nothing more
    Then it is answered with 408 server.upload_stalled and the scan has no flight (AC 1).
    """
    with live_server(0.5) as client:
        scan_id = new_scan(client)
        hanging = hanging_post(
            client,
            f"/api/scans/{scan_id}/flights?filename=flug1.mp4",
            {"content-type": "application/octet-stream"},
            1000,
            b"a" * 10,
        )
        try:
            status, _, body = read_response(hanging)
        finally:
            hanging.close()

        assert status == 408 and body["code"] == "server.upload_stalled"
        assert client.get(f"/api/scans/{scan_id}").json()["flights"] == []


@pytest.fixture
def part(tmp_path: Path) -> PartialUpload:
    upload = PartialUpload(tmp_path / ".uploads", UPLOAD_ID)
    upload.begin("flug1.mp4", 100, None)
    return upload


def staged(tmp_path: Path, data: bytes) -> Path:
    path = tmp_path / "staged"
    path.write_bytes(data)
    return path


def test_commit_appends_only_the_bytes_beyond_the_stored_offset(
    part: PartialUpload, tmp_path: Path
) -> None:
    """Given 30 stored bytes and a staged chunk 20-59 (another request stored 20-29 meanwhile)
    When the chunk is committed
    Then only bytes 30-59 are appended and the new offset is 60 (AC 2)."""
    part.data.write_bytes(bytes(range(30)))
    chunk_data = bytes(range(20, 60))

    offset = commit_chunk(part, ChunkRange(20, 59, 100), staged(tmp_path, chunk_data), 40)

    assert offset == 60 and part.data.read_bytes() == bytes(range(60))


def test_commit_of_bytes_that_end_before_the_stored_offset_is_a_mismatch(
    part: PartialUpload, tmp_path: Path
) -> None:
    """Given 50 stored bytes and a hanging request that received only bytes 0-9
    When it is committed
    Then OffsetMismatch reports 50 and the stored data is unchanged (AC 1, AC 2)."""
    part.data.write_bytes(b"x" * 50)

    with pytest.raises(OffsetMismatch) as caught:
        commit_chunk(part, ChunkRange(0, 49, 100), staged(tmp_path, b"y" * 10), 10)

    assert caught.value.offset == 50 and part.data.read_bytes() == b"x" * 50


def test_commit_of_a_prefix_keeps_it(part: PartialUpload, tmp_path: Path) -> None:
    """Given an empty upload and a chunk 0-49 of which only 10 bytes arrived
    When the received prefix is committed
    Then the offset is 10 (the client continues there, AC 1)."""
    offset = commit_chunk(part, ChunkRange(0, 49, 100), staged(tmp_path, b"z" * 10), 10)

    assert offset == 10 and part.data.read_bytes() == b"z" * 10
