# SPDX-License-Identifier: AGPL-3.0-or-later
"""PWA in the LAN over HTTPS (KAN-54, US-039, ADR-0013).

AC 1: script for a local certificate; manifest and service worker are served.
AC 2: QR code in the terminal/UI to open the address on the phone.
ADR-0013 (accepted by the PO with conditions): LAN only with ``--lan``; access only for
paired devices; the token never appears in logs; /pair redirects (303) to a URL without it;
the CA's name constraints are enforced.

Only documentation addresses of private ranges are used; nothing leaves the machine except
the TLS end-to-end test, which talks to 127.0.0.1.
"""

from __future__ import annotations

import datetime as dt
import io
import ipaddress
import json
import logging
import ssl
import stat
import threading
import time
from collections.abc import Iterator
from pathlib import Path
from typing import Any

import httpx
import pytest
import segno
import structlog
import uvicorn
from cryptography import x509
from cryptography.hazmat.primitives import hashes, serialization
from cryptography.hazmat.primitives.asymmetric import ec
from cryptography.x509.oid import NameOID
from cryptography.x509.verification import PolicyBuilder, Store, VerificationError
from fastapi.testclient import TestClient
from typer.testing import CliRunner

from dronescan.cli import app as cli_app
from dronescan.common.config import Settings, load_settings
from dronescan.server.api import SESSION_COOKIE, create_app
from dronescan.server.lan import (
    CA_CERT,
    CA_KEY,
    SERVER_CERT,
    SERVER_KEY,
    STATE_FILE,
    FailureLimiter,
    LanAccess,
    LanError,
    LanState,
    bind_socket,
    ensure_certs,
    is_lan_ip,
    pairing_url,
)

LAN_IP = "192.168.50.7"  # the server
PHONE = ("192.168.50.20", 50123)  # a device in the same WLAN
LAN_URL = f"https://{LAN_IP}:8765"
runner = CliRunner()


def lan_settings(**server: Any) -> Settings:
    settings = load_settings()
    values = {"events_poll_s": 0.05, "queue_poll_s": 0.05, **server}
    return settings.model_copy(update={"server": settings.server.model_copy(update=values)})


def certs_for(directory: Path, *hosts: str, force: bool = False, renew_days: int = 30) -> Any:
    return ensure_certs(directory, list(hosts), 3650, 397, renew_days, force=force)


def load(path: Path) -> x509.Certificate:
    return x509.load_pem_x509_certificate(path.read_bytes())


def verify(ca: Path, leaf: x509.Certificate, host: str) -> None:
    """Chain check like a browser (cryptography's webpki verifier, incl. name constraints)."""
    subject: x509.GeneralName
    try:
        subject = x509.IPAddress(ipaddress.ip_address(host))
    except ValueError:
        subject = x509.DNSName(host)
    verifier = (
        PolicyBuilder()
        .store(Store([load(ca)]))
        .time(dt.datetime.now(dt.UTC))
        .build_server_verifier(subject)
    )
    verifier.verify(leaf, [])


@pytest.fixture
def lan_dir(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    directory = tmp_path / "state" / "lan"
    monkeypatch.setenv("DRONESCAN_LAN_DIR", str(directory))
    return directory


@pytest.fixture
def viewer_dir(tmp_path: Path) -> Path:
    dist = tmp_path / "dist"
    dist.mkdir()
    (dist / "index.html").write_text("<!doctype html><title>drone-scan</title>")
    (dist / "manifest.webmanifest").write_text('{"name": "drone-scan"}')
    (dist / "sw.js").write_text("self.addEventListener('fetch', () => {});")
    return dist


@pytest.fixture
def lan_app(tmp_path: Path, lan_dir: Path, viewer_dir: Path) -> Iterator[LanAccess]:
    certs_for(lan_dir, LAN_IP)
    yield LanAccess(LAN_IP, 8765, lan_dir)


def client_for(
    tmp_path: Path, viewer_dir: Path, lan: LanAccess | None, client: tuple[str, int] = PHONE
) -> TestClient:
    app = create_app(
        tmp_path / "workspace",
        lan_settings(viewer_dir=viewer_dir),
        run_queue=False,
        lan=lan,
    )
    base = LAN_URL if lan is not None and client == PHONE else "https://127.0.0.1:8765"
    return TestClient(app, base_url=base, client=client, follow_redirects=False)


# --- AC 1: certificate ------------------------------------------------------------------
def test_cert_creates_name_constrained_ca_and_server_cert(lan_dir: Path) -> None:
    """Given an empty state directory,
    When the certificates for a LAN address are created,
    Then a CA (name constraints: only that address and localhost) and a server certificate
    for exactly these names exist, the chain verifies, keys are 0600 and the directory 0700.
    """
    info = certs_for(lan_dir, LAN_IP)

    ca = load(lan_dir / CA_CERT)
    leaf = load(lan_dir / SERVER_CERT)
    constraints = ca.extensions.get_extension_for_class(x509.NameConstraints)
    assert constraints.critical
    assert set(map(str, (t.value for t in constraints.value.permitted_subtrees or []))) == {
        f"{LAN_IP}/32",
        "127.0.0.1/32",
        "::1/128",
        "localhost",
        ".invalid",  # mail addresses and URIs: never matches
    }
    assert ca.extensions.get_extension_for_class(
        x509.ExtendedKeyUsage
    ).value == x509.ExtendedKeyUsage([x509.oid.ExtendedKeyUsageOID.SERVER_AUTH])
    assert ca.extensions.get_extension_for_class(x509.BasicConstraints).value.ca
    assert set(info.hosts) == {LAN_IP, "localhost", "127.0.0.1", "::1"}
    assert leaf.not_valid_after_utc - leaf.not_valid_before_utc <= dt.timedelta(days=398)
    verify(lan_dir / CA_CERT, leaf, LAN_IP)
    verify(lan_dir / CA_CERT, leaf, "localhost")
    assert stat.S_IMODE(lan_dir.stat().st_mode) == 0o700
    for name in (CA_KEY, SERVER_KEY, CA_CERT, SERVER_CERT):
        assert stat.S_IMODE((lan_dir / name).stat().st_mode) == 0o600
    assert info.created_ca and info.renewed


def test_name_constraints_refuse_other_hosts(lan_dir: Path) -> None:
    """Given the local CA
    When its key signs a certificate for another address or a public domain (leaked key),
    Then a browser-like verifier refuses it because of the name constraints.
    """
    certs_for(lan_dir, LAN_IP)
    ca = load(lan_dir / CA_CERT)
    ca_key = serialization.load_pem_private_key((lan_dir / CA_KEY).read_bytes(), None)
    assert isinstance(ca_key, ec.EllipticCurvePrivateKey)

    for rogue in ("192.168.50.99", "bank.example"):
        key = ec.generate_private_key(ec.SECP256R1())
        now = dt.datetime.now(dt.UTC)
        name: x509.GeneralName = (
            x509.IPAddress(ipaddress.ip_address(rogue))
            if rogue[0].isdigit()
            else x509.DNSName(rogue)
        )
        leaf = (
            x509.CertificateBuilder()
            .subject_name(x509.Name([x509.NameAttribute(NameOID.COMMON_NAME, rogue)]))
            .issuer_name(ca.subject)
            .public_key(key.public_key())
            .serial_number(x509.random_serial_number())
            .not_valid_before(now - dt.timedelta(hours=1))
            .not_valid_after(now + dt.timedelta(days=30))
            .add_extension(x509.SubjectAlternativeName([name]), critical=False)
            .add_extension(
                x509.AuthorityKeyIdentifier.from_issuer_public_key(ca_key.public_key()), False
            )
            .add_extension(x509.ExtendedKeyUsage([x509.oid.ExtendedKeyUsageOID.SERVER_AUTH]), False)
            .sign(ca_key, hashes.SHA256())
        )
        with pytest.raises(VerificationError):
            verify(lan_dir / CA_CERT, leaf, rogue)


def test_cert_is_idempotent_renews_and_refuses_other_address(lan_dir: Path) -> None:
    """Given existing certificates,
    When `ensure_certs` runs again, for an address outside the CA, close to expiry, or forced,
    Then nothing changes / server.lan_cert_mismatch / only the server cert is renewed / a
    new CA is created.
    """
    first = certs_for(lan_dir, LAN_IP)
    again = certs_for(lan_dir, LAN_IP)
    assert (again.ca_fingerprint, again.renewed, again.created_ca) == (
        first.ca_fingerprint,
        False,
        False,
    )

    with pytest.raises(LanError) as exc:
        certs_for(lan_dir, "192.168.50.8")
    assert exc.value.code == "server.lan_cert_mismatch"

    renewed = certs_for(lan_dir, LAN_IP, renew_days=400)  # expires "soon"
    assert renewed.renewed and renewed.ca_fingerprint == first.ca_fingerprint

    forced = certs_for(lan_dir, "192.168.50.8", force=True)
    assert forced.created_ca and forced.ca_fingerprint != first.ca_fingerprint


@pytest.mark.parametrize("host", ["0.0.0.0", "::", "8.8.8.8", "127.0.0.1", "*.example", ""])
def test_only_concrete_private_addresses_count_as_lan(host: str) -> None:
    """Given wildcard, public, loopback or empty addresses,
    When they are checked as LAN address,
    Then none is accepted (the server never binds a wildcard address).
    """
    assert not is_lan_ip(host)
    assert is_lan_ip(LAN_IP) and is_lan_ip("10.1.2.3")


def test_wildcard_bind_is_refused() -> None:
    """Given 0.0.0.0
    When a listening socket is requested,
    Then it is refused (ADR-0013: never all interfaces)."""
    with pytest.raises(LanError):
        bind_socket("0.0.0.0", 0)


def test_cli_cert_prints_fingerprint_but_never_a_key(lan_dir: Path) -> None:
    """Given `drone-scan lan cert --host <LAN-IP>`,
    When it runs twice,
    Then it reports the CA file, fingerprint and validity, the second run changes nothing,
    and no private key appears in the output.
    """
    first = runner.invoke(cli_app, ["lan", "cert", "--host", LAN_IP])
    second = runner.invoke(cli_app, ["lan", "cert", "--host", LAN_IP])

    assert first.exit_code == 0, first.output
    assert "CA-Fingerabdruck (SHA-256)" in first.output and "Neue lokale CA" in first.output
    assert "Zertifikate sind aktuell" in second.output
    assert "PRIVATE KEY" not in first.output + second.output


@pytest.mark.parametrize("host", ["0.0.0.0", "8.8.8.8"])
def test_cli_refuses_wildcard_or_public_lan_address(lan_dir: Path, host: str) -> None:
    """Given a wildcard or public address,
    When `lan cert` or `serve --lan` is called with it,
    Then both exit with 2 (server.lan_address_invalid) and nothing is created or bound.
    """
    for args in (["lan", "cert", "--host", host], ["serve", "--lan", "--host", host]):
        result = runner.invoke(cli_app, args)
        assert result.exit_code == 2, result.output
        assert "server.lan_address_invalid" in result.output
    assert not lan_dir.exists()


def test_serve_without_lan_stays_on_loopback(lan_dir: Path) -> None:
    """Given `serve --host 0.0.0.0` without --lan,
    When it starts,
    Then it refuses like before (exit 2, server.not_loopback) and points to --lan."""
    result = runner.invoke(cli_app, ["serve", "--host", "0.0.0.0"])
    assert result.exit_code == 2
    assert "server.not_loopback" in result.output
    assert "--lan" in result.output


def test_serve_lan_prints_qr_code_and_binds_lan_plus_loopback_with_tls(
    tmp_path: Path, lan_dir: Path, viewer_dir: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Given `drone-scan serve --lan --host <LAN-IP>` (sockets and uvicorn replaced),
    When it starts,
    Then it creates the certificates, prints a QR code of the pairing URL and the CA
    fingerprint, binds exactly the LAN address and 127.0.0.1, and runs uvicorn with TLS,
    without access log and without trusting proxy headers (AC 2).
    """
    monkeypatch.setenv("DRONESCAN_SERVER__VIEWER_DIR", str(viewer_dir))
    bound: list[tuple[str, int]] = []
    started: dict[str, Any] = {}

    def fake_bind(host: str, port: int) -> Any:
        bound.append((host, port))
        return object()

    def fake_run(self: uvicorn.Server, sockets: list[Any] | None = None) -> None:
        started.update(config=self.config, sockets=sockets)

    monkeypatch.setattr("dronescan.server.lan.bind_socket", fake_bind)
    monkeypatch.setattr(uvicorn.Server, "run", fake_run)
    result = runner.invoke(
        cli_app,
        ["serve", "--lan", "--host", LAN_IP, "--port", "8765", "--workspace", str(tmp_path / "ws")],
    )

    assert result.exit_code == 0, result.output
    assert bound == [("127.0.0.1", 8765), (LAN_IP, 8765)]
    config = started["config"]
    assert config.ssl_certfile == str(lan_dir / SERVER_CERT)
    assert config.ssl_keyfile == str(lan_dir / SERVER_KEY)
    assert config.access_log is False and config.proxy_headers is False
    url = next(line for line in result.output.splitlines() if line.startswith("https://"))
    assert url.startswith(f"https://{LAN_IP}:8765/pair?t=")
    token = url.split("t=", 1)[1]
    qr = segno.make(url, error="m")
    out = io.StringIO()
    qr.terminal(out=out, compact=True, border=2)
    assert out.getvalue() in result.output  # the printed QR code encodes exactly this URL
    assert "CA-Fingerabdruck" in result.output
    assert token not in (lan_dir / STATE_FILE).read_text()  # stored as hash only


def test_serve_lan_aborts_without_built_viewer(
    tmp_path: Path, lan_dir: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Given a viewer directory without index.html (PWA not built),
    When `drone-scan serve --lan` starts,
    Then it exits with 1 (server.viewer_missing) and the hint `make viewer-build`,
    and creates no certificates and binds no socket.
    """
    empty = tmp_path / "dist"
    empty.mkdir()
    monkeypatch.setenv("DRONESCAN_SERVER__VIEWER_DIR", str(empty))

    def no_bind(host: str, port: int) -> Any:
        raise AssertionError("must not bind")

    monkeypatch.setattr("dronescan.server.lan.bind_socket", no_bind)
    result = runner.invoke(cli_app, ["serve", "--lan", "--host", LAN_IP])

    assert result.exit_code == 1, result.output
    assert "server.viewer_missing" in result.output
    assert "make viewer-build" in result.output
    assert not lan_dir.exists()


def test_serve_without_lan_only_warns_when_viewer_is_missing(tmp_path: Path) -> None:
    """Given no built viewer,
    When the app is created for local development (no --lan),
    Then it still starts (warning only) and answers the API."""
    with client_for(tmp_path, tmp_path / "none", None) as client:
        assert client.get("/api/about").status_code == 200


def test_lan_pair_and_unpair(tmp_path: Path, lan_dir: Path, viewer_dir: Path) -> None:
    """Given a paired phone,
    When `drone-scan lan pair` issues a code and `drone-scan lan unpair` runs,
    Then the code pairs a second device, and afterwards no session is valid any more."""
    certs_for(lan_dir, LAN_IP)
    phone = client_for(tmp_path, viewer_dir, LanAccess(LAN_IP, 8765, lan_dir))
    result = runner.invoke(cli_app, ["lan", "pair", "--host", LAN_IP, "--port", "8765"])
    assert result.exit_code == 0, result.output
    url = next(line for line in result.output.splitlines() if line.startswith("https://"))

    assert phone.get(url.removeprefix(LAN_URL)).status_code == 303
    assert phone.get("/api/scans").status_code == 200

    unpaired = runner.invoke(cli_app, ["lan", "unpair"])
    assert unpaired.exit_code == 0 and "1 Kopplung" in unpaired.output
    assert phone.get("/api/scans").status_code == 401


# --- access control (ADR-0013) ----------------------------------------------------------
def test_unpaired_lan_client_gets_only_the_static_pwa(
    tmp_path: Path, viewer_dir: Path, lan_app: LanAccess
) -> None:
    """Given the server in LAN mode and an unpaired phone,
    When it requests the API, a scene file, the PWA files and the CA certificate,
    Then every /api request answers 401 server.not_paired, while index, manifest, service
    worker and ca.crt (public, no key) are delivered (AC 1).
    """
    phone = client_for(tmp_path, viewer_dir, lan_app)

    for path in ("/api/scans", "/api/health", "/api/scans/x/results/compress/files/scene.spz"):
        answer = phone.get(path)
        assert answer.status_code == 401, path
        assert answer.json()["code"] == "server.not_paired"
    assert phone.post("/api/scans", json={"name": "x"}).status_code == 401
    assert phone.get("/").status_code == 200
    manifest = phone.get("/manifest.webmanifest")
    assert manifest.headers["content-type"].startswith("application/manifest+json")
    assert "javascript" in phone.get("/sw.js").headers["content-type"]
    ca = phone.get("/ca.crt")
    assert ca.status_code == 200 and b"BEGIN CERTIFICATE" in ca.content
    assert b"PRIVATE" not in ca.content


def test_pairing_sets_a_strict_session_cookie_and_redirects_without_token(
    tmp_path: Path, viewer_dir: Path, lan_app: LanAccess
) -> None:
    """Given a fresh pairing token,
    When the phone opens /pair?t=<token>,
    Then it gets 303 to the scan overview (no token in the URL) and a __Host- cookie that is
    HttpOnly, Secure and SameSite=Strict; the API then works, and the token is used up.
    """
    token, _ = LanState(lan_app.directory).issue_pairing_token(600)
    phone = client_for(tmp_path, viewer_dir, lan_app)

    answer = phone.get(f"/pair?t={token}")

    assert answer.status_code == 303
    assert answer.headers["location"] == "/scans.html"
    assert answer.headers["referrer-policy"] == "no-referrer"
    cookie = answer.headers["set-cookie"]
    assert cookie.startswith(f"{SESSION_COOKIE}=")
    for attribute in ("HttpOnly", "Secure", "SameSite=strict", "Path=/"):
        assert attribute.lower() in cookie.lower()
    assert "domain" not in cookie.lower()
    assert phone.get("/api/scans").status_code == 200

    stranger = client_for(tmp_path, viewer_dir, lan_app)
    again = stranger.get(f"/pair?t={token}")
    assert again.status_code == 403 and again.json()["code"] == "server.pairing_invalid"
    state = (lan_app.directory / STATE_FILE).read_text()
    assert token not in state and phone.cookies[SESSION_COOKIE] not in state
    assert stat.S_IMODE((lan_app.directory / STATE_FILE).stat().st_mode) == 0o600


def test_expired_token_and_foreign_cookie_are_refused(lan_dir: Path) -> None:
    """Given a token older than its TTL and a made-up session,
    When they are used,
    Then both are refused."""
    now = [1000.0]
    state = LanState(lan_dir, clock=lambda: now[0])
    token, _ = state.issue_pairing_token(60)
    now[0] += 61
    assert state.redeem(token, 3600) is None
    assert not state.session_valid("made-up")
    assert not state.session_valid(None)


def test_failed_pairing_attempts_are_rate_limited(
    tmp_path: Path, viewer_dir: Path, lan_app: LanAccess
) -> None:
    """Given 5 failed attempts within a minute (profile),
    When a sixth follows, even with a valid token,
    Then it answers 429 server.pairing_rate_limited."""
    token, _ = LanState(lan_app.directory).issue_pairing_token(600)
    phone = client_for(tmp_path, viewer_dir, lan_app)
    for _ in range(5):
        assert phone.get("/pair?t=wrong").status_code == 403
    blocked = phone.get(f"/pair?t={token}")
    assert blocked.status_code == 429
    assert blocked.json()["code"] == "server.pairing_rate_limited"


def test_rate_limit_is_per_device(tmp_path: Path, viewer_dir: Path, lan_app: LanAccess) -> None:
    """Given one device that used up its failed attempts,
    When another device pairs with a valid token,
    Then it succeeds (one device cannot block pairing for all)."""
    token, _ = LanState(lan_app.directory).issue_pairing_token(600)
    noisy = client_for(tmp_path, viewer_dir, lan_app)
    for _ in range(6):
        noisy.get("/pair?t=wrong")
    other = client_for(tmp_path, viewer_dir, lan_app, client=("192.168.50.21", 50000))
    other.base_url = httpx.URL(LAN_URL)
    assert other.get(f"/pair?t={token}").status_code == 303


@pytest.mark.parametrize("content", ["[]", '{"sessions": [1]}', '{"pairing": {"x": "y"}}', "{"])
def test_damaged_state_counts_as_empty_and_is_repaired(lan_dir: Path, content: str) -> None:
    """Given a damaged state.json,
    When sessions are checked, a token is issued and unpair runs,
    Then nothing crashes, no session is valid, and the file is rewritten."""
    state = LanState(lan_dir)
    lan_dir.mkdir(parents=True)
    (lan_dir / STATE_FILE).write_text(content)
    assert not state.session_valid("x")
    assert state.revoke_all() == 0
    token, _ = state.issue_pairing_token(60)
    assert state.redeem(token, 60) is not None
    assert json.loads((lan_dir / STATE_FILE).read_text()).keys() == {"pairing", "sessions"}


def test_ca_key_that_does_not_match_its_certificate_is_refused(lan_dir: Path) -> None:
    """Given ca.key of another CA (e.g. an interrupted write),
    When the certificates are ensured,
    Then nothing is signed with it (server.lan_cert_mismatch) until --force."""
    certs_for(lan_dir, LAN_IP)
    other = ec.generate_private_key(ec.SECP256R1())
    (lan_dir / CA_KEY).write_bytes(
        other.private_bytes(
            serialization.Encoding.PEM,
            serialization.PrivateFormat.PKCS8,
            serialization.NoEncryption(),
        )
    )
    with pytest.raises(LanError) as exc:
        certs_for(lan_dir, LAN_IP)
    assert exc.value.code == "server.lan_cert_mismatch"
    assert certs_for(lan_dir, LAN_IP, force=True).created_ca


def test_unpair_ends_open_event_streams(
    tmp_path: Path, viewer_dir: Path, lan_app: LanAccess
) -> None:
    """Given a paired phone that follows a waiting job via SSE,
    When all devices are unpaired,
    Then the open stream ends (revocation is not only for new requests)."""
    token, _ = LanState(lan_app.directory).issue_pairing_token(600)
    phone = client_for(tmp_path, viewer_dir, lan_app)
    phone.get(f"/pair?t={token}")
    headers = {"origin": LAN_URL}
    assert phone.post("/api/scans", json={"name": "Flur"}, headers=headers).status_code == 201
    scan_id = phone.get("/api/scans").json()[0]["id"]
    job = phone.post("/api/jobs", json={"scan_id": scan_id, "stages": ["ingest"]}, headers=headers)
    assert job.status_code == 201, job.text

    revoker = threading.Timer(0.5, LanState(lan_app.directory).revoke_all)
    revoker.start()
    started = time.monotonic()
    with phone.stream("GET", f"/api/jobs/{job.json()['id']}/events") as stream:
        for _ in stream.iter_lines():
            pass
    revoker.join()
    assert time.monotonic() - started < 10


def test_ipv6_lan_address_is_canonicalised(lan_dir: Path) -> None:
    """Given an IPv6 ULA written in a long form,
    When `lan cert` runs,
    Then the certificate holds the canonical form the browser sends as Host."""
    result = runner.invoke(cli_app, ["lan", "cert", "--host", "FD00:0::7"])
    assert result.exit_code == 0, result.output
    assert "fd00::7" in result.output


def test_failure_limiter_window() -> None:
    """Given the limiter with 2 failures per 60 s,
    When the window passes,
    Then requests are allowed again."""
    now = [0.0]
    limiter = FailureLimiter(2, 60, clock=lambda: now[0])
    limiter.failed("a")
    limiter.failed("a")
    assert limiter.blocked("a") and not limiter.blocked("b")
    now[0] = 61
    assert not limiter.blocked("a")


def test_host_and_origin_checks_extend_to_the_lan_address_only(
    tmp_path: Path, viewer_dir: Path, lan_app: LanAccess
) -> None:
    """Given a paired phone,
    When a request names a foreign Host (DNS rebinding) or a write comes from a foreign
    Origin or plain http,
    Then it is refused with 403 server.host_not_allowed; the server's own HTTPS origin works.
    """
    token, _ = LanState(lan_app.directory).issue_pairing_token(600)
    phone = client_for(tmp_path, viewer_dir, lan_app)
    phone.get(f"/pair?t={token}")

    assert phone.get("/api/scans", headers={"host": "evil.example"}).status_code == 403
    for origin in ("https://evil.example", f"http://{LAN_IP}:8765", f"https://{LAN_IP}:9999"):
        answer = phone.post("/api/scans", json={"name": "Küche"}, headers={"origin": origin})
        assert answer.status_code == 403, origin
    ok = phone.post("/api/scans", json={"name": "Küche"}, headers={"origin": LAN_URL})
    assert ok.status_code == 201, ok.text


def test_loopback_client_needs_no_pairing_and_may_issue_codes(
    tmp_path: Path, viewer_dir: Path, lan_app: LanAccess
) -> None:
    """Given the server in LAN mode,
    When the browser on the server machine (loopback) uses the API and asks for a pairing
    code, and a phone asks for one too,
    Then the local browser needs no cookie and gets URL plus SVG QR code (AC 2, UI), the
    phone gets 403 server.pairing_local_only.
    """
    local = client_for(tmp_path, viewer_dir, lan_app, client=("127.0.0.1", 40000))
    assert local.get("/api/scans").status_code == 200
    assert local.get("/api/health").json()["lan"] is True

    offer = local.post("/api/lan/pairing")
    assert offer.status_code == 201
    body = offer.json()
    assert body["url"].startswith(f"https://{LAN_IP}:8765/pair?t=")
    assert body["qr_svg"].startswith("<svg")

    phone = client_for(tmp_path, viewer_dir, lan_app)
    phone.get(body["url"].removeprefix(LAN_URL))
    denied = phone.post("/api/lan/pairing", headers={"origin": LAN_URL})
    assert denied.status_code == 403 and denied.json()["code"] == "server.pairing_local_only"


def test_without_lan_there_is_no_pairing(tmp_path: Path, viewer_dir: Path) -> None:
    """Given the server without --lan,
    When /pair, /ca.crt or the pairing API are requested,
    Then they answer 404 server.lan_disabled, and the PWA is still served on loopback."""
    local = TestClient(
        create_app(tmp_path / "ws", lan_settings(viewer_dir=viewer_dir), run_queue=False),
        base_url="http://127.0.0.1:8765",
        follow_redirects=False,
    )
    for answer in (local.get("/pair?t=x"), local.get("/ca.crt"), local.post("/api/lan/pairing")):
        assert answer.status_code == 404
        assert answer.json()["code"] == "server.lan_disabled"
    assert local.get("/api/health").json()["lan"] is False
    assert local.get("/manifest.webmanifest").status_code == 200


# --- ADR-0013 condition 1/2: no token in any log ------------------------------------------
def test_pairing_token_never_appears_in_logs(
    tmp_path: Path,
    viewer_dir: Path,
    lan_app: LanAccess,
    caplog: pytest.LogCaptureFixture,
    capfd: pytest.CaptureFixture[str],
) -> None:
    """Given structlog, stdlib logging and stderr captured,
    When a phone pairs successfully, retries the used token and tries an unknown one,
    Then neither token nor session secret appears in any log output.
    """
    caplog.set_level(logging.DEBUG)
    good, _ = LanState(lan_app.directory).issue_pairing_token(600)
    bad = "x" * 43
    phone = client_for(tmp_path, viewer_dir, lan_app)
    with structlog.testing.capture_logs() as events:
        phone.get(f"/pair?t={good}")
        phone.get(f"/pair?t={good}")
        phone.get(f"/pair?t={bad}")

    session = phone.cookies[SESSION_COOKIE]
    # httpx is the test's own client (it logs the URL it requested); everything else is server
    server_records = [r.getMessage() for r in caplog.records if not r.name.startswith("httpx")]
    logs = json.dumps(events, default=str) + "\n".join(server_records)
    logs += "".join(capfd.readouterr())
    assert {"device_paired", "pairing_failed"} <= {e["event"] for e in events}
    for secret in (good, bad, session):
        assert secret not in logs


# --- TLS end to end ------------------------------------------------------------------------
def test_https_end_to_end_with_the_local_ca(
    tmp_path: Path, lan_dir: Path, viewer_dir: Path, capfd: pytest.CaptureFixture[str]
) -> None:
    """Given a real uvicorn with the generated certificate on 127.0.0.1,
    When a client that trusts only the local CA pairs over HTTPS,
    Then the TLS handshake succeeds (certificate valid for the name), the pairing works, and
    neither uvicorn's nor our logs contain the token.
    """
    certs = certs_for(lan_dir, LAN_IP)
    sock = bind_socket("127.0.0.1", 0)
    port = sock.getsockname()[1]
    access = LanAccess(LAN_IP, port, lan_dir)
    config = uvicorn.Config(
        create_app(
            tmp_path / "ws", lan_settings(viewer_dir=viewer_dir), run_queue=False, lan=access
        ),
        ssl_certfile=str(certs.server_cert),
        ssl_keyfile=str(certs.server_key),
        access_log=False,
        log_level="warning",
        proxy_headers=False,
    )
    server = uvicorn.Server(config)
    thread = threading.Thread(target=server.run, kwargs={"sockets": [sock]}, daemon=True)
    thread.start()
    try:
        deadline = time.monotonic() + 10
        while not server.started and time.monotonic() < deadline:
            time.sleep(0.05)
        context = ssl.create_default_context(cafile=str(certs.ca_cert))
        token, _ = LanState(lan_dir).issue_pairing_token(600)
        with httpx.Client(base_url=f"https://127.0.0.1:{port}", verify=context) as client:
            assert client.get("/api/health").json()["lan"] is True
            assert client.get(f"/pair?t={token}").status_code == 303
            assert client.get("/manifest.webmanifest").status_code == 200
        with (
            httpx.Client(
                base_url=f"https://127.0.0.1:{port}", verify=ssl.create_default_context()
            ) as untrusted,
            pytest.raises(httpx.ConnectError),
        ):
            untrusted.get("/api/health")  # without the local CA: no trust
    finally:
        server.should_exit = True
        thread.join(timeout=10)
    assert token not in "".join(capfd.readouterr())


def test_pairing_url_brackets_ipv6() -> None:
    """Given an IPv6 LAN address,
    When the pairing URL is built,
    Then the address is bracketed."""
    assert pairing_url("fd00::7", 8765, "t") == "https://[fd00::7]:8765/pair?t=t"
