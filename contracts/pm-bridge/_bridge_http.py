"""ProofMesh client configuration and hardened HTTP transport."""

from __future__ import annotations

import re
import urllib.parse
import urllib.request
from dataclasses import dataclass, field
from pathlib import Path

from _bridge_validation import BridgeError

MAX_RESPONSE_BYTES = 2 * 1024 * 1024  # 2 MiB
MAX_ERROR_BYTES = 4_096  # 4 KiB
LOOPBACK_HOSTS = frozenset({"127.0.0.1", "::1", "localhost"})
_SECRET_TOKEN_RE = re.compile(r"(?:pmt_|pm_web_|Bearer\s+)[A-Za-z0-9._+/=-]+")


class _NoRedirectHandler(urllib.request.HTTPRedirectHandler):
    """Refuse all 3xx redirects so Bearer credentials are never forwarded."""

    def redirect_request(self, req, fp, code, msg, headers, newurl):  # type: ignore[override]
        if fp is not None:
            try:
                fp.close()
            except Exception:
                pass
        raise BridgeError(
            f"HTTP {code} redirect forbidden to prevent credential leakage",
            status_code=code,
            error_code="redirect_forbidden",
        )

    def http_error_302(self, req, fp, code, msg, headers):  # type: ignore[override]
        if fp is not None:
            try:
                fp.close()
            except Exception:
                pass
        raise BridgeError(
            f"HTTP {code} redirect forbidden to prevent credential leakage",
            status_code=code,
            error_code="redirect_forbidden",
        )

    http_error_301 = http_error_303 = http_error_307 = http_error_308 = http_error_302


def _build_hardened_opener() -> urllib.request.OpenerDirector:
    """Build an HTTP/HTTPS opener with ambient proxies and redirects disabled."""
    opener = urllib.request.OpenerDirector()
    opener.add_handler(urllib.request.ProxyHandler({}))
    opener.add_handler(urllib.request.HTTPHandler())
    opener.add_handler(urllib.request.HTTPSHandler())
    opener.add_handler(_NoRedirectHandler())
    opener.add_handler(urllib.request.HTTPErrorProcessor())
    opener.add_handler(urllib.request.HTTPDefaultErrorHandler())
    return opener


_HARDENED_OPENER = _build_hardened_opener()


def _redact_secrets(text: str, token: str | None = None) -> str:
    redacted = text
    if token:
        redacted = redacted.replace(token, "[REDACTED]")
    return _SECRET_TOKEN_RE.sub("[REDACTED]", redacted)


def _validate_base_url(base_url: str) -> str:
    if not isinstance(base_url, str) or not base_url:
        raise BridgeError("base_url must be a non-empty string", error_code="invalid_base_url")
    if any(ch.isspace() or ord(ch) < 0x20 or ord(ch) == 0x7F for ch in base_url):
        raise BridgeError("base_url contains forbidden whitespace or control characters", error_code="invalid_base_url")
    parsed = urllib.parse.urlsplit(base_url)
    scheme = parsed.scheme.lower()
    if scheme not in ("https", "http"):
        raise BridgeError(
            f"unsupported base_url scheme {scheme!r}; only https:// or loopback http:// allowed",
            error_code="invalid_base_url",
        )
    if parsed.username is not None or parsed.password is not None or "@" in parsed.netloc:
        raise BridgeError("base_url must not contain userinfo credentials", error_code="invalid_base_url")
    if "?" in base_url or "#" in base_url or parsed.query or parsed.fragment:
        raise BridgeError("base_url must not contain query or fragment", error_code="invalid_base_url")
    try:
        _ = parsed.port
    except ValueError as exc:
        raise BridgeError(f"invalid port in base_url: {exc}", error_code="invalid_base_url") from exc
    host = (parsed.hostname or "").lower()
    if not host:
        raise BridgeError("base_url missing hostname", error_code="invalid_base_url")
    if scheme == "http" and host not in LOOPBACK_HOSTS:
        raise BridgeError(
            f"cleartext http:// forbidden for non-loopback host {host!r}; use https://",
            error_code="invalid_base_url",
        )
    return base_url


def _validate_token(token: str | None) -> None:
    if token is None:
        return
    if not isinstance(token, str) or not token:
        raise BridgeError("token must be a non-empty string", error_code="invalid_token")
    if any(ch.isspace() or ord(ch) < 0x20 or ord(ch) == 0x7F for ch in token):
        raise BridgeError(
            "token must not contain CR, LF, whitespace, or control characters",
            error_code="invalid_token",
        )


@dataclass
class ClientConfig:
    """Connection and outbox settings shared by all bridge operations."""

    base_url: str
    token: str | None = field(default=None, repr=False)
    outbox_dir: Path | None = None
    timeout_secs: float = 15.0
    dry_run: bool = False

    def __post_init__(self) -> None:
        _validate_base_url(self.base_url)
        _validate_token(self.token)
