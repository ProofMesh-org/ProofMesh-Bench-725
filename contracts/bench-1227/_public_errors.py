"""Client-facing error payloads that never expose server filesystem details.

Business errors in this package are raised with a message only (for example
``FileNotFoundError("草稿不存在：…")``); their text is meant for clients and is kept,
minus any absolute path. Errors raised by the operating system carry ``errno`` /
``filename`` and describe the server (paths, lock files, fd exhaustion). Those are
reported as ``internal_error`` with the errno name and a trace id. The full text,
including wrapped causes, goes to server-side telemetry and to stderr.
"""

from __future__ import annotations

import errno
import json
import re
import secrets
import socket
import sys
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

try:  # ssl may be absent from minimal builds
    import ssl

    _NON_ERRNO_OSERRORS: tuple[type[BaseException], ...] = (ssl.SSLError, socket.gaierror, socket.herror)
except ImportError:  # pragma: no cover
    _NON_ERRNO_OSERRORS = (socket.gaierror, socket.herror)

_REPO_ROOT = Path(__file__).resolve().parents[2]
PLACEHOLDER = "<server-path>"
EXTERNAL = "<external>"

# Absolute POSIX paths with at least two components, or Windows drive paths. The token
# must not follow a word character, ':' or '/', so URLs ("https://host/a/b") and relative
# paths ("kb/v3/x.json") are left alone. Every match is replaced the same way whether or
# not it names a real server directory, so the output cannot confirm a guessed path.
_ABS_PATH_RE = re.compile(
    r"(?<![\w:/.~-])(?:/[\w.+\-~@%=,]+){2,}/?"
    r"|(?<![\w])[A-Za-z]:\\[^\s'\"<>|]*"
)


def redact_paths(text: str) -> str:
    """Replace every absolute filesystem path in ``text`` with a fixed placeholder."""
    return _ABS_PATH_RE.sub(PLACEHOLDER, text)


def _chain(exc: BaseException) -> list[BaseException]:
    seen: list[BaseException] = []
    cur: BaseException | None = exc
    while cur is not None and cur not in seen and len(seen) < 8:
        seen.append(cur)
        nxt = cur.__cause__ or (None if cur.__suppress_context__ else cur.__context__)
        reason = getattr(cur, "reason", None)  # urllib URLError keeps the OS error in .reason
        if nxt is None and isinstance(reason, BaseException):
            nxt = reason
        cur = nxt
    return seen


def _is_os_raised(exc: BaseException) -> bool:
    return isinstance(exc, OSError) and (
        exc.errno is not None or exc.filename is not None or exc.filename2 is not None
    )


def system_error(exc: BaseException) -> OSError | None:
    """The OS-raised error behind ``exc`` (itself or a wrapped cause), if any."""
    for item in _chain(exc):
        if _is_os_raised(item):
            return item  # type: ignore[return-value]
    return None


def is_system_error(exc: BaseException) -> bool:
    return system_error(exc) is not None


def errno_name(exc: BaseException) -> str | None:
    if isinstance(exc, _NON_ERRNO_OSERRORS):
        return None
    code = getattr(exc, "errno", None)
    return errno.errorcode.get(code) if isinstance(code, int) else None


def describe_exception(exc: BaseException) -> str:
    """Full server-side description, including wrapped causes (for telemetry and logs)."""
    return " <- ".join(f"{type(e).__name__}: {e}" for e in _chain(exc))[:2000]


def new_trace_id() -> str:
    return f"err-{secrets.token_hex(8)}"


def log_server_error(trace_id: str, where: str, exc: BaseException) -> None:
    """One stderr line per system error, so the detail survives even if telemetry cannot be written."""
    try:
        line = json.dumps(
            {
                "ts": datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ"),
                "event": "internal_error",
                "trace_id": trace_id,
                "where": where,
                "detail": describe_exception(exc),
            },
            ensure_ascii=False,
        )
        sys.stderr.write(line + "\n")
        sys.stderr.flush()
    except Exception:
        pass


def public_message(exc: BaseException) -> str:
    """Client-safe message: generic for OS errors, otherwise the original text without paths."""
    sys_err = system_error(exc)
    if sys_err is None:
        return redact_paths(str(exc))
    if isinstance(sys_err, FileNotFoundError):
        return "请求的对象不存在（可能已被并发移动或删除）。"
    return "服务端内部错误，详情已记录在服务端。"


def public_error(exc: BaseException, *, trace_id: str | None = None) -> dict[str, Any]:
    """The ``{"ok": False, ...}`` body to return to a client for an unexpected exception."""
    sys_err = system_error(exc)
    if sys_err is None:
        body: dict[str, Any] = {"ok": False, "error": type(exc).__name__, "message": redact_paths(str(exc))}
    elif isinstance(sys_err, FileNotFoundError):
        # A missing object (e.g. a concurrent withdraw) keeps the type clients already handle.
        body = {"ok": False, "error": "FileNotFoundError", "message": public_message(exc)}
    else:
        body = {"ok": False, "error": "internal_error", "error_code": errno_name(sys_err), "message": public_message(exc)}
    if trace_id:
        body["trace_id"] = trace_id
    return body


def display_path(path: str, labels: dict[str, str] | None = None) -> str:
    """Repo-relative POSIX path, ``<label>/rel`` under a labelled root, else ``<external>/<name>``.

    Never returns an absolute path.
    """
    p = Path(path)
    try:
        resolved = p.resolve()
    except (OSError, RuntimeError):
        resolved = p
    try:
        return resolved.relative_to(_REPO_ROOT).as_posix()
    except ValueError:
        pass
    for root, label in sorted((labels or {}).items(), key=lambda kv: len(kv[0]), reverse=True):
        for candidate in (resolved, p):
            try:
                rel = candidate.relative_to(Path(root))
            except ValueError:
                continue
            return label if str(rel) == "." else f"{label}/{rel.as_posix()}"
    return f"{EXTERNAL}/{p.name}" if p.name else EXTERNAL
