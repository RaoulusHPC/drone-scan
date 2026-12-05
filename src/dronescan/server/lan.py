# SPDX-License-Identifier: AGPL-3.0-or-later
"""LAN access with HTTPS and pairing (KAN-54, ADR-0013).

* ``ensure_certs`` creates a local CA whose X.509 *name constraints* only permit the given
  LAN addresses/names plus localhost, and a server certificate signed by it. If the CA key
  ever leaks, it cannot be used against other web sites on the phone.
* ``LanState`` keeps one-time pairing tokens and the sessions they are exchanged for. Only
  SHA-256 hashes are stored, so neither file holds a usable secret.

Everything lives in the per-user state directory (``$DRONESCAN_LAN_DIR``, else
``$XDG_STATE_HOME/drone-scan/lan``, else ``~/.local/state/drone-scan/lan``): directory
0700, files 0600. Private keys and tokens are never logged or printed.

The ``socket`` use below is local only: binding the listening sockets of ``serve --lan``
and asking the kernel for the source address of the default route (a UDP ``connect``
sends no packet).
"""

from __future__ import annotations

import datetime as dt
import fcntl
import hashlib
import io
import ipaddress
import json
import os
import secrets
import socket
import tempfile
import time
from collections.abc import Callable, Iterator
from contextlib import contextmanager
from dataclasses import dataclass
from pathlib import Path

import segno
from cryptography import x509
from cryptography.hazmat.primitives import hashes, serialization
from cryptography.hazmat.primitives.asymmetric import ec
from cryptography.x509.oid import ExtendedKeyUsageOID, NameOID

LAN_DIR_ENV_VAR = "DRONESCAN_LAN_DIR"
CA_CERT, CA_KEY = "ca.crt", "ca.key"
SERVER_CERT, SERVER_KEY = "server.crt", "server.key"
STATE_FILE, LOCK_FILE = "state.json", "lan.lock"
LOCAL_NAMES = ("localhost", "127.0.0.1", "::1")  # always in the certificate (serve binds 127.0.0.1)
_DIR_MODE, _FILE_MODE = 0o700, 0o600
_CLOCK_SKEW = dt.timedelta(hours=1)  # phones with a slightly wrong clock still accept the cert
_ROUTE_PROBE = "192.0.2.1"  # TEST-NET-1 (RFC 5737): only selects the route, nothing is sent


class LanError(RuntimeError):
    """LAN setup failed; ``code`` is an id of the error catalog."""

    def __init__(self, code: str, detail: str = "") -> None:
        super().__init__(detail or code)
        self.code = code
        self.detail = detail


@dataclass(frozen=True)
class LanAccess:
    """LAN mode of the server: bound address and port, state directory, CA certificate."""

    host: str
    port: int
    directory: Path

    @property
    def ca_cert(self) -> Path:
        return self.directory / CA_CERT


@dataclass(frozen=True)
class CertInfo:
    """Paths and public facts of the certificates (no key material)."""

    ca_cert: Path
    server_cert: Path
    server_key: Path
    hosts: tuple[str, ...]
    not_after: dt.datetime
    ca_fingerprint: str  # SHA-256, colon-separated, to compare on the phone
    created_ca: bool = False
    renewed: bool = False


def lan_dir() -> Path:
    """State directory of the LAN files (not created here)."""
    override = os.environ.get(LAN_DIR_ENV_VAR)
    if override:
        return Path(override)
    state_home = os.environ.get("XDG_STATE_HOME")
    if state_home and Path(state_home).is_absolute():  # XDG: relative values are ignored
        return Path(state_home) / "drone-scan" / "lan"
    return Path.home() / ".local" / "state" / "drone-scan" / "lan"


def lan_address() -> str | None:
    """IPv4 address of the interface with the default route (None without a route)."""
    try:
        with socket.socket(socket.AF_INET, socket.SOCK_DGRAM) as probe:
            probe.connect((_ROUTE_PROBE, 9))
            address = str(probe.getsockname()[0])
    except OSError:
        return None
    return address if is_lan_ip(address) else None


def is_lan_ip(host: str) -> bool:
    """True for a concrete private address (never loopback, unspecified or public)."""
    try:
        ip = ipaddress.ip_address(host)
    except ValueError:
        return False
    return ip.is_private and not (ip.is_loopback or ip.is_unspecified or ip.is_link_local)


def bind_socket(host: str, port: int) -> socket.socket:
    """Listening TCP socket on exactly ``host`` (never a wildcard address)."""
    if ipaddress.ip_address(host).is_unspecified:
        raise LanError("server.lan_address_invalid", host)
    family = socket.AF_INET6 if ":" in host else socket.AF_INET
    sock = socket.socket(family, socket.SOCK_STREAM)
    sock.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
    try:
        sock.bind((host, port))
    except OSError as exc:
        sock.close()
        raise LanError("server.lan_bind_failed", f"{host}:{port}: {exc.strerror}") from exc
    sock.listen(128)
    sock.set_inheritable(True)
    return sock


# --- files --------------------------------------------------------------------------------
def _prepare_dir(directory: Path) -> None:
    directory.mkdir(parents=True, exist_ok=True, mode=_DIR_MODE)
    directory.chmod(_DIR_MODE)


def _write_private(path: Path, data: bytes) -> None:
    """Atomic write with mode 0600 from the first byte on (no window with umask rights)."""
    fd, tmp = tempfile.mkstemp(dir=path.parent, prefix=f".{path.name}.")
    try:
        os.fchmod(fd, _FILE_MODE)
        with os.fdopen(fd, "wb") as handle:
            handle.write(data)
        os.replace(tmp, path)
    except BaseException:
        Path(tmp).unlink(missing_ok=True)
        raise


@contextmanager
def _dir_lock(directory: Path) -> Iterator[None]:
    """``flock`` on ``lan.lock``: server and CLI share certificates and state."""
    _prepare_dir(directory)
    fd = os.open(directory / LOCK_FILE, os.O_RDWR | os.O_CREAT, _FILE_MODE)
    try:
        fcntl.flock(fd, fcntl.LOCK_EX)
        yield
    finally:
        os.close(fd)


# --- certificates -------------------------------------------------------------------------
def _now() -> dt.datetime:
    return dt.datetime.now(dt.UTC)


def _general_name(host: str) -> x509.GeneralName:
    try:
        return x509.IPAddress(ipaddress.ip_address(host))
    except ValueError:
        return x509.DNSName(host)


def _subtree(host: str) -> x509.GeneralName:
    try:
        return x509.IPAddress(ipaddress.ip_network(host))  # /32 or /128
    except ValueError:
        return x509.DNSName(host)


def normalize_hosts(hosts: list[str]) -> tuple[str, ...]:
    """Requested names plus the local ones, without duplicates; refuses wildcards."""
    result: list[str] = []
    for host in [*hosts, *LOCAL_NAMES]:
        name = host.strip().lower().strip("[]")
        try:
            ip = ipaddress.ip_address(name)
        except ValueError:
            if not name or "*" in name or not all(part for part in name.split(".")):
                raise LanError("server.lan_address_invalid", host) from None
        else:
            if ip.is_unspecified:
                raise LanError("server.lan_address_invalid", host)
            name = str(ip)
        if name not in result:
            result.append(name)
    return tuple(result)


def _fingerprint(cert: x509.Certificate) -> str:
    return cert.fingerprint(hashes.SHA256()).hex(":").upper()


def _new_key() -> ec.EllipticCurvePrivateKey:
    return ec.generate_private_key(ec.SECP256R1())


def _pem_key(key: ec.EllipticCurvePrivateKey) -> bytes:
    return key.private_bytes(
        serialization.Encoding.PEM,
        serialization.PrivateFormat.PKCS8,
        serialization.NoEncryption(),
    )


def _create_ca(
    hosts: tuple[str, ...], days: int
) -> tuple[ec.EllipticCurvePrivateKey, x509.Certificate]:
    key = _new_key()
    name = x509.Name(
        [
            x509.NameAttribute(NameOID.ORGANIZATION_NAME, "drone-scan (lokal)"),
            x509.NameAttribute(NameOID.COMMON_NAME, f"drone-scan LAN CA {secrets.token_hex(4)}"),
        ]
    )
    now = _now()
    ski = x509.SubjectKeyIdentifier.from_public_key(key.public_key())
    cert = (
        x509.CertificateBuilder()
        .subject_name(name)
        .issuer_name(name)
        .public_key(key.public_key())
        .serial_number(x509.random_serial_number())
        .not_valid_before(now - _CLOCK_SKEW)
        .not_valid_after(now + dt.timedelta(days=days))
        .add_extension(x509.BasicConstraints(ca=True, path_length=0), critical=True)
        .add_extension(
            x509.KeyUsage(
                digital_signature=False,
                content_commitment=False,
                key_encipherment=False,
                data_encipherment=False,
                key_agreement=False,
                key_cert_sign=True,
                crl_sign=True,
                encipher_only=False,
                decipher_only=False,
            ),
            critical=True,
        )
        # Every name type a TLS client checks has a permitted subtree, so the CA cannot sign
        # any other DNS name or IP address (RFC 5280 4.2.1.10).
        # Mail addresses and URIs get a subtree that never matches (.invalid, RFC 2606), and
        # the CA is limited to TLS servers: a leaked key signs no S/MIME or client certificate.
        .add_extension(
            x509.NameConstraints(
                permitted_subtrees=[
                    *(_subtree(h) for h in hosts),
                    x509.RFC822Name(".invalid"),
                    x509.UniformResourceIdentifier(".invalid"),
                ],
                excluded_subtrees=None,
            ),
            critical=True,
        )
        .add_extension(x509.ExtendedKeyUsage([ExtendedKeyUsageOID.SERVER_AUTH]), critical=False)
        .add_extension(ski, critical=False)
        .sign(key, hashes.SHA256())
    )
    return key, cert


def _issue_server_cert(
    ca_key: ec.EllipticCurvePrivateKey,
    ca_cert: x509.Certificate,
    hosts: tuple[str, ...],
    days: int,
) -> tuple[ec.EllipticCurvePrivateKey, x509.Certificate]:
    key = _new_key()
    now = _now()
    not_after = min(now + dt.timedelta(days=days), ca_cert.not_valid_after_utc)
    cert = (
        x509.CertificateBuilder()
        .subject_name(x509.Name([x509.NameAttribute(NameOID.COMMON_NAME, hosts[0])]))
        .issuer_name(ca_cert.subject)
        .public_key(key.public_key())
        .serial_number(x509.random_serial_number())
        .not_valid_before(now - _CLOCK_SKEW)
        .not_valid_after(not_after)
        .add_extension(x509.BasicConstraints(ca=False, path_length=None), critical=True)
        .add_extension(
            x509.KeyUsage(
                digital_signature=True,
                content_commitment=False,
                key_encipherment=False,
                data_encipherment=False,
                key_agreement=False,
                key_cert_sign=False,
                crl_sign=False,
                encipher_only=False,
                decipher_only=False,
            ),
            critical=True,
        )
        .add_extension(x509.ExtendedKeyUsage([ExtendedKeyUsageOID.SERVER_AUTH]), critical=False)
        .add_extension(
            x509.SubjectAlternativeName([_general_name(h) for h in hosts]), critical=False
        )
        .add_extension(x509.SubjectKeyIdentifier.from_public_key(key.public_key()), critical=False)
        .add_extension(
            x509.AuthorityKeyIdentifier.from_issuer_public_key(ca_key.public_key()),
            critical=False,
        )
        .sign(ca_key, hashes.SHA256())
    )
    return key, cert


def cert_hosts(cert: x509.Certificate) -> tuple[str, ...]:
    """Names of the subject alternative name extension (IP addresses as strings)."""
    san = cert.extensions.get_extension_for_class(x509.SubjectAlternativeName).value
    return tuple(str(name.value) for name in san)


def permitted_hosts(ca_cert: x509.Certificate) -> tuple[str, ...]:
    """Hosts the CA may sign (its permitted subtrees; /32 and /128 written as addresses)."""
    constraints = ca_cert.extensions.get_extension_for_class(x509.NameConstraints).value
    result = []
    for tree in constraints.permitted_subtrees or []:
        value = tree.value
        if isinstance(value, ipaddress.IPv4Network | ipaddress.IPv6Network):
            result.append(str(value.network_address))
        elif isinstance(tree, x509.DNSName):
            result.append(str(value))
    return tuple(result)


def _load_cert(path: Path) -> x509.Certificate | None:
    try:
        return x509.load_pem_x509_certificate(path.read_bytes())
    except (OSError, ValueError):
        return None


def _load_key(path: Path) -> ec.EllipticCurvePrivateKey | None:
    try:
        key = serialization.load_pem_private_key(path.read_bytes(), password=None)
    except (OSError, ValueError, TypeError):
        return None
    return key if isinstance(key, ec.EllipticCurvePrivateKey) else None


def ensure_certs(
    directory: Path,
    hosts: list[str],
    ca_days: int,
    cert_days: int,
    renew_days: int,
    force: bool = False,
) -> CertInfo:
    """Create the CA and server certificate for ``hosts`` or keep the valid ones (idempotent).

    A new server certificate is issued when it is missing, lacks a host or expires within
    ``renew_days``. The CA is only replaced with ``force`` (the phone must then install the
    new CA): a CA whose constraints do not cover ``hosts`` raises ``server.lan_cert_mismatch``.
    """
    wanted = normalize_hosts(hosts)
    with _dir_lock(directory):
        return _ensure_certs(directory, wanted, ca_days, cert_days, renew_days, force)


def _ensure_certs(
    directory: Path,
    wanted: tuple[str, ...],
    ca_days: int,
    cert_days: int,
    renew_days: int,
    force: bool,
) -> CertInfo:
    ca_key, ca_cert = _load_key(directory / CA_KEY), _load_cert(directory / CA_CERT)
    created_ca = False
    # e.g. interrupted between the two writes: never sign with a key the CA does not contain
    key_mismatch = (
        ca_key is not None and ca_cert is not None and ca_key.public_key() != ca_cert.public_key()
    )
    if key_mismatch and not force:
        raise LanError("server.lan_cert_mismatch", CA_KEY)
    if force or ca_key is None or ca_cert is None or ca_cert.not_valid_after_utc <= _now():
        ca_key, ca_cert = _create_ca(wanted, ca_days)
        _write_private(directory / CA_KEY, _pem_key(ca_key))
        _write_private(directory / CA_CERT, ca_cert.public_bytes(serialization.Encoding.PEM))
        created_ca = True
    elif not set(wanted) <= set(permitted_hosts(ca_cert)):
        missing = ", ".join(sorted(set(wanted) - set(permitted_hosts(ca_cert))))
        raise LanError("server.lan_cert_mismatch", missing)

    cert = _load_cert(directory / SERVER_CERT)
    renew_at = _now() + dt.timedelta(days=renew_days)
    renewed = (
        created_ca
        or cert is None
        or _load_key(directory / SERVER_KEY) is None
        or cert.issuer != ca_cert.subject
        or not set(wanted) <= set(cert_hosts(cert))
        or cert.not_valid_after_utc <= renew_at
    )
    if renewed:
        key, cert = _issue_server_cert(ca_key, ca_cert, wanted, cert_days)
        _write_private(directory / SERVER_KEY, _pem_key(key))
        _write_private(directory / SERVER_CERT, cert.public_bytes(serialization.Encoding.PEM))
    assert cert is not None
    return CertInfo(
        ca_cert=directory / CA_CERT,
        server_cert=directory / SERVER_CERT,
        server_key=directory / SERVER_KEY,
        hosts=cert_hosts(cert),
        not_after=cert.not_valid_after_utc,
        ca_fingerprint=_fingerprint(ca_cert),
        created_ca=created_ca,
        renewed=renewed,
    )


# --- pairing and sessions -----------------------------------------------------------------
def _digest(secret: str) -> str:
    return hashlib.sha256(secret.encode()).hexdigest()


class LanState:
    """One-time pairing tokens and sessions, stored as hashes in ``state.json`` (0600).

    The file is shared by the server and ``drone-scan lan pair|unpair`` (another process),
    so every access holds an ``flock`` on ``lan.lock``.
    """

    def __init__(self, directory: Path, clock: Callable[[], float] = time.time) -> None:
        self.directory = directory
        self._clock = clock

    @contextmanager
    def _locked(self) -> Iterator[dict[str, dict[str, float]]]:
        with _dir_lock(self.directory):
            path = self.directory / STATE_FILE
            try:
                raw: object = json.loads(path.read_text(encoding="utf-8"))
            except (OSError, ValueError):
                raw = {}
            # A damaged file counts as empty (no sessions), so `lan unpair` can always repair it.
            now = self._clock()
            entries = raw if isinstance(raw, dict) else {}
            state: dict[str, dict[str, float]] = {}
            for kind in ("pairing", "sessions"):
                table = entries.get(kind)
                state[kind] = {
                    str(k): float(v)
                    for k, v in (table.items() if isinstance(table, dict) else ())
                    if isinstance(v, int | float) and not isinstance(v, bool) and v > now
                }
            yield state
            if state != raw:  # changed, pruned, repaired or not yet written
                _write_private(path, json.dumps(state, sort_keys=True).encode())

    def issue_pairing_token(self, ttl_s: float) -> tuple[str, float]:
        """New one-time token (256 bit) and its expiry (epoch seconds)."""
        token = secrets.token_urlsafe(32)
        expires = self._clock() + ttl_s
        with self._locked() as state:
            state["pairing"][_digest(token)] = expires
        return token, expires

    def redeem(self, token: str, session_ttl_s: float) -> tuple[str, float] | None:
        """Session secret and expiry for a valid unused token, else None (token consumed)."""
        if not token or len(token) > 128:
            return None
        with self._locked() as state:
            if state["pairing"].pop(_digest(token), None) is None:
                return None
            session = secrets.token_urlsafe(32)
            expires = self._clock() + session_ttl_s
            state["sessions"][_digest(session)] = expires
        return session, expires

    def session_valid(self, session: str | None) -> bool:
        if not session or len(session) > 128:
            return False
        with self._locked() as state:
            return _digest(session) in state["sessions"]

    def revoke_all(self) -> int:
        """Remove every session and open pairing token; number of sessions removed."""
        with self._locked() as state:
            count = len(state["sessions"])
            state["sessions"].clear()
            state["pairing"].clear()
        return count


class FailureLimiter:
    """At most ``limit`` failed attempts per client and ``window_s`` (in memory).

    Per client, so one device in the WLAN cannot block pairing for all others.
    """

    def __init__(
        self, limit: int, window_s: float = 60.0, clock: Callable[[], float] = time.monotonic
    ) -> None:
        self.limit, self.window_s, self._clock = limit, window_s, clock
        self._failures: dict[str, list[float]] = {}

    def blocked(self, client: str) -> bool:
        now = self._clock()
        for key in list(self._failures):  # forget idle clients (bounded memory)
            recent = [t for t in self._failures[key] if now - t < self.window_s]
            if recent:
                self._failures[key] = recent
            else:
                del self._failures[key]
        return len(self._failures.get(client, ())) >= self.limit

    def failed(self, client: str) -> None:
        self._failures.setdefault(client, []).append(self._clock())


# --- QR code ------------------------------------------------------------------------------
def pairing_url(host: str, port: int, token: str) -> str:
    shown = f"[{host}]" if ":" in host else host
    return f"https://{shown}:{port}/pair?t={token}"


def qr_text(url: str) -> str:
    """QR code for a terminal (Unicode half blocks, dark modules on a light border)."""
    out = io.StringIO()
    segno.make(url, error="m").terminal(out=out, compact=True, border=2)
    return out.getvalue()


def qr_svg(url: str) -> str:
    """QR code as inline SVG (no external resources)."""
    return str(segno.make(url, error="m").svg_inline(scale=5, border=2, dark="#000", light="#fff"))
