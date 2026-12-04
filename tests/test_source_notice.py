# SPDX-License-Identifier: AGPL-3.0-or-later
"""Source code notice in server and viewer (KAN-74, US-059): AGPL-3.0 section 13."""

from __future__ import annotations

from pathlib import Path
from typing import Any

import pytest
from fastapi.testclient import TestClient
from pydantic import ValidationError

from dronescan import __version__
from dronescan.common.config import ServerSettings, load_settings
from dronescan.server.api import create_app
from dronescan.server.source_notice import LICENSE_ID, build_notice

BASE_URL = "http://127.0.0.1:8765"
DEFAULT_URL = "https://github.com/RaoulusHPC/drone-scan"
ROOT = Path(__file__).resolve().parents[1]


def client_for(tmp_path: Path, **server: Any) -> TestClient:
    settings = load_settings()
    settings = settings.model_copy(update={"server": settings.server.model_copy(update=server)})
    return TestClient(create_app(tmp_path, settings, run_queue=False), base_url=BASE_URL)


def test_about_endpoint_has_licence_link_and_version(tmp_path: Path) -> None:
    """Given the server, When /api/about is fetched,
    Then licence, source link and version are in the answer."""
    body = client_for(tmp_path, source_commit="0123456789abcdef").get("/api/about").json()

    assert body["license"] == LICENSE_ID == "AGPL-3.0-or-later"
    assert body["source_url"] == DEFAULT_URL
    assert body["version"] == __version__
    assert body["commit"] == "0123456789abcdef"
    assert DEFAULT_URL in body["text"] and "0123456789ab" in body["text"]


def test_licence_matches_the_declared_project_licence() -> None:
    """The notice must not drift from pyproject.toml."""
    assert f'license = "{LICENSE_ID}"' in (ROOT / "pyproject.toml").read_text(encoding="utf-8")


def test_openapi_description_shows_licence_and_link(tmp_path: Path) -> None:
    """Given a configured source link, When the OpenAPI document is fetched,
    Then description and licence field carry licence and link."""
    url = "https://example.test/our-fork"
    info = client_for(tmp_path, source_url=url).get("/api/openapi.json").json()["info"]

    assert url in info["description"]
    assert "AGPL-3.0-or-later" in info["description"]
    assert info["license"]["identifier"] == "AGPL-3.0-or-later"


def test_source_link_is_configurable(tmp_path: Path) -> None:
    """Given a source URL in the settings, Then it is used as a plain link."""
    server = load_settings().server.model_copy(update={"source_url": "http://intranet.test/src"})
    assert build_notice(server, root=tmp_path).source_url == "http://intranet.test/src"


def test_commit_is_optional_outside_a_checkout(tmp_path: Path) -> None:
    """Given no commit setting and no checkout, Then the notice still shows the version."""
    notice = build_notice(load_settings().server, root=tmp_path)
    assert notice.commit is None
    assert f"Version {__version__}" in notice.text


def test_viewer_has_about_section_with_source_link() -> None:
    """The viewer page offers licence and source link without any script run."""
    html = (ROOT / "viewer/index.html").read_text(encoding="utf-8")
    assert 'id="about"' in html and "Quellcode" in html
    assert 'id="source-link"' in html


def test_invalid_link_or_commit_is_rejected() -> None:
    """Given a non-http source URL or a malformed commit, Then the settings refuse it."""
    base = load_settings().server.model_dump()
    for bad in ({"source_url": "javascript:alert(1)"}, {"source_commit": "not-a-hash"}):
        with pytest.raises(ValidationError):
            ServerSettings.model_validate({**base, **bad})


def test_default_link_is_the_same_in_server_and_viewer() -> None:
    """The defaults in server settings, viewer code and build config must not drift."""
    for name in ("viewer/src/about.ts", "viewer/vite.config.ts", "viewer/index.html"):
        assert DEFAULT_URL in (ROOT / name).read_text(encoding="utf-8"), name
    assert load_settings().server.source_url == DEFAULT_URL


def test_viewer_build_ships_source_maps() -> None:
    """The Vite build is configured to ship source maps (AC 2)."""
    assert "sourcemap: true" in (ROOT / "viewer/vite.config.ts").read_text(encoding="utf-8")
