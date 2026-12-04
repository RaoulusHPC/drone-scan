# SPDX-License-Identifier: AGPL-3.0-or-later
"""Resumable chunked flight uploads over the API (KAN-30, US-015).

AC 1: large files (>= 4 GB) in chunks, progress, resume after an interruption.
AC 2: after the upload the flight is listed in the scan with its metadata.
"""

from __future__ import annotations

import os
import time
from collections import namedtuple
from collections.abc import Callable
from pathlib import Path

import anyio
import pytest
from fastapi.testclient import TestClient
from httpx import Response
from starlette.types import ASGIApp, Message, Scope

from dronescan.capture.scan import create_scan
from tests import test_ingest, test_server
from tests.test_ingest import needs_ffmpeg, panning, write_video
from tests.test_server import BASE_URL, new_scan, server_settings, submit, wait_for

# fixtures shared with tests/test_server.py and tests/test_ingest.py
workspace = test_server.workspace
make_client = test_server.make_client
client = test_server.client
require_ffmpeg = test_ingest.require_ffmpeg

GIB = 1024**3
DISK_USAGE = "dronescan.server.uploads.shutil.disk_usage"
UPLOAD_ID = "0f8c2a4e-5b1d-4c3e-9a7f-1234567890ab"


def put_chunk(
    client: TestClient,
    scan_id: str,
    data: bytes,
    start: int,
    total: int,
    *,
    upload_id: str = UPLOAD_ID,
    filename: str = "flug1.mp4",
    end: int | None = None,
) -> Response:
    last = start + len(data) - 1 if end is None else end
    response: Response = client.post(
        f"/api/scans/{scan_id}/flights",
        params={"filename": filename},
        content=data,
        headers={
            "content-type": "application/octet-stream",
            "upload-id": upload_id,
            "content-range": f"bytes {start}-{last}/{total}",
        },
    )
    return response


def parts(workspace: Path, scan_id: str) -> list[str]:
    root = workspace / scan_id / ".uploads"
    return sorted(p.name for p in root.iterdir()) if root.exists() else []


@pytest.fixture
def plenty_of_disk(monkeypatch: pytest.MonkeyPatch) -> None:
    usage = namedtuple("usage", "total used free")
    monkeypatch.setattr(DISK_USAGE, lambda _: usage(0, 0, 64 * GIB))


@needs_ffmpeg
def test_chunked_upload_registers_the_flight_with_metadata(
    client: TestClient, workspace: Path, tmp_path: Path
) -> None:
    """Given a scan and a synthetic video split into three chunks
    When the chunks are uploaded one after another with Upload-Id and Content-Range
    Then the first two answer 202 with the stored offset, the last one 201 with the flight,
    and GET /api/scans/{id} lists it with resolution, fps and duration (AC 1, AC 2).
    """
    scan_id = new_scan(client, workspace)
    data = write_video(tmp_path / "clip.mp4", panning(12)).read_bytes()
    size = len(data)
    cuts = [0, size // 3, 2 * size // 3, size]

    answers = [
        put_chunk(client, scan_id, data[a:b], a, size) for a, b in zip(cuts, cuts[1:], strict=False)
    ]

    assert [a.status_code for a in answers] == [202, 202, 201], answers[-1].text
    assert answers[0].json() == {
        "upload_id": UPLOAD_ID,
        "filename": "flug1.mp4",
        "offset": cuts[1],
        "total": size,
        "flight": None,
    }
    flight = answers[2].json()
    assert flight["id"] == "f01" and flight["source_name"] == "flug1.mp4"
    listed = client.get(f"/api/scans/{scan_id}").json()["flights"]
    assert [f["id"] for f in listed] == ["f01"]
    assert listed[0]["width"] > 0 and listed[0]["fps"] > 0 and listed[0]["duration_s"] > 0
    assert listed[0]["sha256"] == flight["sha256"]
    assert parts(workspace, scan_id) == [f"done-{UPLOAD_ID}.json"]  # no video data left
    status = client.get(f"/api/scans/{scan_id}/uploads/{UPLOAD_ID}").json()
    assert status["offset"] == status["total"] == size
    assert status["flight"]["id"] == "f01"


@needs_ffmpeg
def test_repeated_last_chunk_after_a_lost_answer_creates_no_second_flight(
    client: TestClient, workspace: Path, tmp_path: Path
) -> None:
    """Given a completed chunked upload whose 201 answer never reached the phone
    When the client retries the last chunk (or asks for the status)
    Then it gets the same flight back and the scan still has exactly one flight.
    """
    scan_id = new_scan(client, workspace)
    data = write_video(tmp_path / "clip.mp4", panning(12)).read_bytes()
    size, half = len(data), len(data) // 2
    put_chunk(client, scan_id, data[:half], 0, size)
    first = put_chunk(client, scan_id, data[half:], half, size)

    again = put_chunk(client, scan_id, data[half:], half, size)

    assert first.status_code == again.status_code == 201
    assert again.json() == first.json()
    assert [f["id"] for f in client.get(f"/api/scans/{scan_id}/flights").json()] == ["f01"]
    url = f"/api/scans/{scan_id}/uploads/{UPLOAD_ID}"
    assert client.delete(url).status_code == 204
    assert client.get(url).status_code == 404


def test_chunks_and_deletes_from_a_foreign_origin_are_refused(
    client: TestClient, workspace: Path, plenty_of_disk: None
) -> None:
    """Given a web page of another site in the local browser
    When it posts a chunk or deletes an upload (CSRF)
    Then the answer is 403 server.host_not_allowed and nothing is stored or removed."""
    scan_id = new_scan(client, workspace)
    assert put_chunk(client, scan_id, b"a" * 10, 0, 100).status_code == 202
    foreign = {"origin": "https://evil.example"}

    post = client.post(
        f"/api/scans/{scan_id}/flights",
        params={"filename": "flug1.mp4"},
        content=b"b" * 10,
        headers={**foreign, "upload-id": UPLOAD_ID, "content-range": "bytes 10-19/100"},
    )
    delete = client.delete(f"/api/scans/{scan_id}/uploads/{UPLOAD_ID}", headers=foreign)

    assert post.status_code == delete.status_code == 403
    assert post.json()["code"] == "server.host_not_allowed"
    assert client.get(f"/api/scans/{scan_id}/uploads/{UPLOAD_ID}").json()["offset"] == 10


async def _post_and_disconnect(
    app: ASGIApp, path: str, headers: dict[str, str], body: bytes
) -> None:
    """Send ``body`` of a larger request, then drop the connection (raw ASGI)."""
    messages: list[Message] = [
        {"type": "http.request", "body": body, "more_body": True},
        {"type": "http.disconnect"},
    ]

    async def receive() -> Message:
        return messages.pop(0) if messages else {"type": "http.disconnect"}

    async def send(_: Message) -> None:
        return None

    host, port = BASE_URL.removeprefix("http://").split(":")
    path, _, query = path.partition("?")
    scope: Scope = {
        "type": "http",
        "asgi": {"version": "3.0"},
        "http_version": "1.1",
        "method": "POST",
        "scheme": "http",
        "path": path,
        "raw_path": path.encode(),
        "query_string": query.encode(),
        "headers": [
            (k.encode(), v.encode()) for k, v in {"host": f"{host}:{port}", **headers}.items()
        ],
        "client": ("127.0.0.1", 50000),
        "server": (host, int(port)),
    }
    await app(scope, receive, send)


@needs_ffmpeg
def test_interrupted_chunk_keeps_the_received_bytes_and_the_upload_resumes(
    client: TestClient, workspace: Path, tmp_path: Path
) -> None:
    """Given an upload whose second chunk loses the connection after some bytes
    When the client asks for the upload status and continues from the reported offset
    Then the received bytes are kept, the status reports them, and the upload completes (AC 1).
    """
    scan_id = new_scan(client, workspace)
    data = write_video(tmp_path / "clip.mp4", panning(12)).read_bytes()
    size, half = len(data), len(data) // 2
    assert put_chunk(client, scan_id, data[:half], 0, size).status_code == 202

    received = (size - half) // 3
    anyio.run(
        _post_and_disconnect,
        client.app,
        f"/api/scans/{scan_id}/flights?filename=flug1.mp4",
        {
            "upload-id": UPLOAD_ID,
            "content-range": f"bytes {half}-{size - 1}/{size}",
            "content-type": "application/octet-stream",
        },
        data[half : half + received],
    )

    status = client.get(f"/api/scans/{scan_id}/uploads/{UPLOAD_ID}")
    assert status.status_code == 200
    offset = status.json()["offset"]
    assert offset == half + received
    done = put_chunk(client, scan_id, data[offset:], offset, size)
    assert done.status_code == 201, done.text
    assert parts(workspace, scan_id) == [f"done-{UPLOAD_ID}.json"]


def test_chunk_at_the_wrong_offset_is_a_conflict_with_the_current_offset(
    client: TestClient, workspace: Path, plenty_of_disk: None
) -> None:
    """Given an upload with 100 stored bytes
    When a chunk starting at 0 or at 150 arrives
    Then the answer is 409 server.upload_offset_mismatch with header Upload-Offset: 100
    and the stored bytes stay unchanged.
    """
    scan_id = new_scan(client, workspace)
    assert put_chunk(client, scan_id, b"a" * 100, 0, 1000).status_code == 202

    for start in (0, 150):
        response = put_chunk(client, scan_id, b"b" * 10, start, 1000)
        assert response.status_code == 409
        assert response.json()["code"] == "server.upload_offset_mismatch"
        assert response.headers["upload-offset"] == "100"
    assert client.get(f"/api/scans/{scan_id}/uploads/{UPLOAD_ID}").json()["offset"] == 100


def test_first_chunk_must_start_at_zero(
    client: TestClient, workspace: Path, plenty_of_disk: None
) -> None:
    """Given no stored upload, When a chunk starting at 10 arrives, Then 409 with offset 0."""
    scan_id = new_scan(client, workspace)

    response = put_chunk(client, scan_id, b"x" * 10, 10, 100)

    assert response.status_code == 409 and response.headers["upload-offset"] == "0"
    assert parts(workspace, scan_id) == []


def test_declared_size_over_the_limit_is_refused_before_any_data(
    make_client: Callable[..., TestClient], workspace: Path
) -> None:
    """Given a server with an upload limit of 4 GiB
    When the first chunk of a 5 GiB file arrives
    Then the answer is 413 server.upload_too_large and nothing is stored.
    """
    client = make_client(server_settings(max_upload_gb=4))
    scan_id = new_scan(client, workspace)

    response = put_chunk(client, scan_id, b"x" * 1024, 0, 5 * GIB)

    assert response.status_code == 413 and response.json()["code"] == "server.upload_too_large"
    assert parts(workspace, scan_id) == []


def test_uploads_larger_than_4_gib_are_accepted_and_can_be_discarded(
    client: TestClient, workspace: Path, plenty_of_disk: None
) -> None:
    """Given the default limit of 8 GiB
    When the first chunk of a 4.5 GiB file arrives (offsets beyond 32 bit)
    Then it is stored (202), the status reports the total, and DELETE discards the upload (AC 1).
    """
    scan_id = new_scan(client, workspace)
    total = 4 * GIB + GIB // 2

    first = put_chunk(client, scan_id, b"x" * 4096, 0, total)

    assert first.status_code == 202, first.text
    assert first.json()["total"] == total and first.json()["offset"] == 4096
    url = f"/api/scans/{scan_id}/uploads/{UPLOAD_ID}"
    assert client.get(url).json()["total"] == total
    assert client.delete(url).status_code == 204
    assert client.get(url).status_code == 404
    assert client.delete(url).status_code == 404
    assert parts(workspace, scan_id) == []


def test_too_little_disk_space_is_refused_before_any_data(
    client: TestClient, workspace: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Given a disk with 1 KiB free
    When the first chunk of a 1 MiB upload arrives
    Then the answer is 507 server.upload_disk_full and nothing is stored.
    """
    usage = namedtuple("usage", "total used free")
    monkeypatch.setattr(DISK_USAGE, lambda _: usage(0, 0, 1024))
    scan_id = new_scan(client, workspace)

    response = put_chunk(client, scan_id, b"x" * 10, 0, 1024 * 1024)

    assert response.status_code == 507 and response.json()["code"] == "server.upload_disk_full"
    assert parts(workspace, scan_id) == []


@pytest.mark.parametrize(
    ("upload_id", "content_range"),
    [
        ("../../etc", "bytes 0-9/100"),
        ("SHORT", "bytes 0-9/100"),
        (UPLOAD_ID, None),
        (UPLOAD_ID, "bytes 5-2/100"),
        (UPLOAD_ID, "bytes 0-99/50"),
        (UPLOAD_ID, "bytes */100"),
        (UPLOAD_ID, "items 0-9/100"),
        (None, "bytes 0-9/100"),
    ],
)
def test_invalid_upload_id_or_range_is_422(
    client: TestClient,
    workspace: Path,
    upload_id: str | None,
    content_range: str | None,
    plenty_of_disk: None,
) -> None:
    """Given a scan, When a chunk has a bad Upload-Id or Content-Range (or only one of them),
    Then the answer is 422 server.invalid_request and nothing is stored."""
    scan_id = new_scan(client, workspace)
    headers = {"upload-id": upload_id, "content-range": content_range}

    response = client.post(
        f"/api/scans/{scan_id}/flights",
        params={"filename": "a.mp4"},
        content=b"x" * 10,
        headers={k: v for k, v in headers.items() if v is not None},
    )

    assert response.status_code == 422, response.text
    assert response.json()["code"] == "server.invalid_request"
    assert parts(workspace, scan_id) == []


def test_chunk_longer_than_declared_is_refused_and_not_stored(
    client: TestClient, workspace: Path, plenty_of_disk: None
) -> None:
    """Given an upload with 10 stored bytes
    When a chunk declared as 10 bytes carries 20
    Then the answer is 422 and the offset stays at 10."""
    scan_id = new_scan(client, workspace)
    assert put_chunk(client, scan_id, b"a" * 10, 0, 100).status_code == 202

    response = put_chunk(client, scan_id, b"b" * 20, 10, 100, end=19)

    assert response.status_code == 422 and response.json()["code"] == "server.invalid_request"
    assert client.get(f"/api/scans/{scan_id}/uploads/{UPLOAD_ID}").json()["offset"] == 10


def test_upload_id_of_another_file_is_refused(
    client: TestClient, workspace: Path, plenty_of_disk: None
) -> None:
    """Given a stored upload of flug1.mp4 with 100 bytes total
    When a chunk with the same Upload-Id names another file or size
    Then the answer is 422 and the stored upload is unchanged."""
    scan_id = new_scan(client, workspace)
    assert put_chunk(client, scan_id, b"a" * 10, 0, 100).status_code == 202

    other_name = put_chunk(client, scan_id, b"b" * 10, 10, 100, filename="flug2.mp4")
    other_size = put_chunk(client, scan_id, b"b" * 10, 10, 200)

    assert other_name.status_code == 422 and other_size.status_code == 422
    assert client.get(f"/api/scans/{scan_id}/uploads/{UPLOAD_ID}").json()["offset"] == 10


def test_invalid_video_is_refused_on_the_last_chunk_and_discarded(
    client: TestClient, workspace: Path, plenty_of_disk: None
) -> None:
    """Given an upload of bytes that are no video
    When the last chunk arrives
    Then the answer is 422 capture.scan_invalid and the partial upload is removed."""
    scan_id = new_scan(client, workspace)

    response = put_chunk(client, scan_id, b"no video" * 8, 0, 64)

    assert response.status_code == 422 and response.json()["code"] == "capture.scan_invalid"
    assert parts(workspace, scan_id) == []
    assert not (workspace / scan_id / "flights").exists()


def test_chunk_during_a_job_is_a_conflict(client: TestClient, workspace: Path) -> None:
    """Given a scan with a running job, When a chunk arrives, Then 409 server.job_conflict."""
    scan_id = new_scan(client, workspace, {"ingest": {"sleep": 60}})
    job_id = submit(client, scan_id)["id"]

    response = put_chunk(client, scan_id, b"x" * 10, 0, 100)

    assert response.status_code == 409 and response.json()["code"] == "server.job_conflict"
    client.post(f"/api/jobs/{job_id}/cancel")
    wait_for(client, job_id)


def test_status_of_unknown_or_invalid_upload_is_404(client: TestClient, workspace: Path) -> None:
    """Given a scan without uploads, When the status of an unknown or malformed id is asked,
    Then the answer is 404 server.upload_not_found."""
    scan_id = new_scan(client, workspace)

    for upload_id in (UPLOAD_ID, "bad_id~x", "UPPER-case-id"):
        response = client.get(f"/api/scans/{scan_id}/uploads/{upload_id}")
        assert response.status_code == 404
        assert response.json()["code"] == "server.upload_not_found"


def test_stale_partial_uploads_are_removed_at_server_start(
    make_client: Callable[..., TestClient], workspace: Path
) -> None:
    """Given a partial upload untouched for 3 h, a fresh one and an old leftover of a single upload
    When the server starts with server.upload_stale_h = 2
    Then only the fresh partial upload remains."""
    scan_id = create_scan(workspace, "Testraum").id
    root = workspace / scan_id / ".uploads"
    old, fresh, leftover = root / "part-old-upload-1", root / "part-fresh-upload", root / "tmpab12"
    for directory in (old, fresh, leftover):
        directory.mkdir(parents=True)
        (directory / "data").write_bytes(b"x")
    hours_ago = time.time() - 3 * 3600
    for path in (old, old / "data", leftover, leftover / "data"):
        os.utime(path, (hours_ago, hours_ago))

    make_client(server_settings(upload_stale_h=2))

    assert parts(workspace, scan_id) == ["part-fresh-upload"]


def test_openapi_lists_the_upload_status_endpoint(client: TestClient) -> None:
    """Given the running server, When the OpenAPI spec is fetched,
    Then the upload status endpoint and the 202 answer of the flight upload are documented."""
    spec = client.get("/api/openapi.json").json()

    assert "/api/scans/{scan_id}/uploads/{upload_id}" in spec["paths"]
    assert "202" in spec["paths"]["/api/scans/{scan_id}/flights"]["post"]["responses"]
