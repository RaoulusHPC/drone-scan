# SPDX-License-Identifier: AGPL-3.0-or-later
"""Cache headers of the served viewer (KAN-95): a phone must never run an old build."""

from __future__ import annotations

from pathlib import Path

import pytest
from fastapi.testclient import TestClient

from dronescan.server.api import create_app
from tests.test_lan import lan_settings, viewer_dir

_FIXTURES = (viewer_dir,)


@pytest.fixture
def client(tmp_path: Path, viewer_dir: Path) -> TestClient:
    (viewer_dir / "scans.html").write_text("<!doctype html><title>Scans</title>")
    assets = viewer_dir / "assets"
    assets.mkdir()
    (assets / "main-a5yG6xSF.js").write_text("console.log(1);")
    app = create_app(tmp_path / "ws", lan_settings(viewer_dir=viewer_dir), run_queue=False)
    return TestClient(app, base_url="http://127.0.0.1:8765")


@pytest.mark.parametrize(
    "path", ["/", "/index.html", "/scans.html", "/sw.js", "/manifest.webmanifest"]
)
def test_pages_and_service_worker_are_revalidated(client: TestClient, path: str) -> None:
    """Given a built viewer,
    When a page, the service worker or the manifest is requested,
    Then the answer must be revalidated every time (no heuristic caching of an old build)."""
    answer = client.get(path)
    assert answer.status_code == 200
    assert answer.headers["cache-control"] == "no-cache"


def test_hashed_assets_are_immutable(client: TestClient) -> None:
    """Given a bundle with a content hash in its name,
    When it is requested,
    Then it may be cached for good (a new build has a new name)."""
    answer = client.get("/assets/main-a5yG6xSF.js")
    assert answer.status_code == 200
    assert answer.headers["cache-control"] == "public, max-age=31536000, immutable"


@pytest.mark.parametrize(
    ("path", "expected"),
    [
        ("/index.html", "no-cache"),
        ("/assets/main-a5yG6xSF.js", "public, max-age=31536000, immutable"),
    ],
)
def test_not_modified_answers_keep_the_cache_header(
    client: TestClient, path: str, expected: str
) -> None:
    """Given a phone with a cached copy,
    When it revalidates (If-None-Match),
    Then the 304 answer carries the same cache header."""
    etag = client.get(path).headers["etag"]
    answer = client.get(path, headers={"If-None-Match": etag})
    assert answer.status_code == 304
    assert answer.headers["cache-control"] == expected
