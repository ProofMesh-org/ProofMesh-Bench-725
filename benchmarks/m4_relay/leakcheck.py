"""Fail closed on unscannable material, including deleted loose Git objects."""

from __future__ import annotations

import html
import json
import re
import stat
import unicodedata
import zlib
from pathlib import Path
from urllib.parse import unquote

from benchmarks.blind.blindlib.leakcheck import bundle_terms
from benchmarks.blind.blindlib.seal import check_bundle_against_commitment

from .schema import require, strings

FORBIDDEN = re.compile(
    # Lowercase "at g" is a Lean tactic location. Keep case until this exception
    # is checked, including on the CamelCase-split view of each decoding layer.
    r"(?<![a-z])(?!(?-i:at\s+g))(?:atg|a[\W_]*t[\W_]*g(?![a-z]))|open[\W_]*ai[\W_]*math"
    r"|f[\W_]*u[\W_]*z[\W_]*e[\W_]*y[\W_]*a[\W_]*m"
    r"|(?:blind[\W_]*)?(?:answer[\W_]*key|gold[\W_]*answer|standard[\W_]*answer)"
    r"|blind[\W_]*(?:test[\W_]*)?(?:answer|solution)|sealed[\W_]*bundle|标准答案|盲测答案"
    r'|["\'](?:answer|proof_body|order_seed)["\']\s*:',
    re.IGNORECASE,
)
FAMILY_ID = re.compile(r"(?:family|家族)[\W_]*(?:(?:number|no|id|编号)[\W_]*)?(\d+)")
CAMEL_BOUNDARY = re.compile(r"(?<=[a-z0-9])(?=[A-Z])|(?<=[A-Z])(?=[A-Z][a-z])")
ROLE = (r"(?:assistant|user|system|developer)\]?"
        r"(?:[ \t]*(?:\([^()\r\n]*\)|\[[^\]\r\n]*\]|\d{1,2}:\d{2}(?::\d{2})?))*")
CHAT = re.compile(
    r"""["']?role["']?\s*:\s*["'](?:assistant|user|system|developer)["']"""
    r"|(?:chat|conversation)[\W_]*(?:history|transcript)|<\|im_start\|>|<\|assistant\|>"
    r"|(?:^|/)(?:\.codex|\.claude|\.chatgpt|chats?|transcripts?)(?:[./]|$)"
    rf"""|(?:^|[\s"'\[:]){ROLE}[ \t]*:"""
)
ESCAPE = re.compile(r'\\(?:u[dD][89abAB][0-9a-fA-F]{2}\\u[dD][c-fC-F][0-9a-fA-F]{2}'
                    r'|u[0-9a-fA-F]{4}|x[0-9a-fA-F]{2}|["\\/bfnrt])')
SEPARATORS = re.compile(r"[\W_]+")
MARKDOWN = str.maketrans("", "", "*_~\x60#>")
ROLE_LINE = re.compile(rf"(?m)^[ \t|+-]*{ROLE}[ \t]*(?:[:|]|\r?$)")


def normalized(s: str) -> str:
    if s.isascii():
        return s
    s = unicodedata.normalize("NFKC", s)
    return "".join(c for c in s if unicodedata.category(c) != "Cf")


def _unescape(m: re.Match) -> str:
    token = m[0]
    return chr(int(token[2:], 16)) if token.startswith("\\x") else json.loads('"' + token + '"')


def decoded_forms(s: str):
    """Scan the original and each decoding layer, including strings inside JSON or Markdown."""
    s = normalized(s)
    for _ in range(8):
        yield s
        decoded = normalized(ESCAPE.sub(_unescape, html.unescape(unquote(s))))
        if decoded == s:
            return
        s = decoded
    raise ValueError("leakcheck: too many encoding layers")


def folded(s: str) -> str:
    for decoded in decoded_forms(s):
        s = decoded
    return " ".join(s.casefold().split())


def deny_terms(answers: list[str], bundle: dict | None, commitment: dict | None) -> list[str]:
    terms = set(strings(answers))
    if bundle is not None or commitment is not None:
        require(bundle and commitment and not check_bundle_against_commitment(bundle, commitment),
                "sealed bundle commitment mismatch")
        terms.update(term for pairs in bundle_terms(bundle).values() for _, term in pairs)
    require(terms and all(folded(t) for t in terms), "a private answer list or sealed blind set is required")
    return sorted({folded(t) for t in terms})


def _excluded_family(text: str) -> bool:
    for match in FAMILY_ID.finditer(text):
        # Accumulate decimal digits so even long or Unicode zero padding works
        # without converting an unbounded string to a Python integer.
        number = 0
        for digit in match[1]:
            number = number * 10 + int(digit)
            if number > 386:
                break
        if 382 <= number <= 386:
            return True
    return False


def scan_text(s: str, terms: list[str], *, chat: bool = True) -> None:
    # Never echo a matched answer (even when the match is in a filename).
    for decoded in decoded_forms(s):
        words = CAMEL_BOUNDARY.sub(" ", decoded)
        body = decoded.casefold()
        compact = SEPARATORS.sub("", body)
        require("\x00" not in body and not FORBIDDEN.search(decoded)
                and (words == decoded or not FORBIDDEN.search(words)) and "openaimath" not in compact
                and not _excluded_family(body) and not _excluded_family(compact),
                "leakcheck: prohibited or binary material")
        if chat:
            plain = body.translate(MARKDOWN)
            require(not CHAT.search(body) and not CHAT.search(plain) and not ROLE_LINE.search(plain),
                    "leakcheck: chat history")
        for term in terms:
            key = SEPARATORS.sub("", term.casefold())
            require(not (key in compact if key else term in body), "leakcheck: custodian exclusion")


def scan_json(value, terms: list[str]) -> None:
    if isinstance(value, str):
        scan_text(value, terms)
    elif isinstance(value, dict):
        for key, item in value.items():
            scan_text(key, terms)
            scan_json(item, terms)
    elif isinstance(value, list):
        for item in value:
            scan_json(item, terms)


def files(root: Path, *, terms: list[str] | None = None, chat: bool = True):
    """Reject all link and special file types before copying, reading or hashing."""
    require(stat.S_ISDIR(root.lstat().st_mode), "expected a real directory")
    for p in sorted(root.iterdir()):
        if terms is not None:
            scan_text(p.name, terms, chat=chat)
        st = p.lstat()
        if stat.S_ISDIR(st.st_mode):
            yield from files(p, terms=terms, chat=chat)
        else:
            require(stat.S_ISREG(st.st_mode) and st.st_nlink == 1, "links and special files forbidden")
            yield p


def git_text(rel: str, raw: bytes) -> bytes:
    # B repositories are initialized without templates, remotes, filters or packing.
    if rel == ".git/index":
        require(raw.startswith(b"DIRC"), "invalid Git index")
        return re.sub(rb"[^\x20-\x7e]+", b" ", raw)
    if re.fullmatch(r"\.git/objects/[0-9a-f]{2}/[0-9a-f]{38}", rel):
        obj = zlib.decompressobj()
        data = obj.decompress(raw) + obj.flush()
        require(obj.eof and not obj.unused_data, "invalid Git object")
        header, _, body = data.partition(b"\0")
        kind, size = header.split()
        require(int(size) == len(body), "invalid Git object size")
        if kind == b"tree":
            names = []
            while body:
                name, _, tail = body.partition(b"\0")
                require(len(tail) >= 20 and name.split()[0] in (b"100644", b"100755", b"40000"),
                        "unsafe Git tree")
                names.append(name.split(b" ", 1)[1])
                body = tail[20:]
            return b"\n".join(names)
        require(kind in (b"blob", b"commit"), "unsupported Git object")
        return body
    require(rel in {".git/config", ".git/HEAD", ".git/COMMIT_EDITMSG", ".git/refs/heads/main",
                    ".git/logs/HEAD", ".git/logs/refs/heads/main", ".git/ORIG_HEAD"},
            "only local loose-object Git history on main is supported")
    return raw


def scan_tree(root: Path, terms: list[str], *, git: bool = False, chat: bool = True) -> None:
    for path in files(root, terms=terms, chat=chat):
        rel = path.relative_to(root).as_posix()
        scan_text(rel, terms, chat=chat)
        raw = path.read_bytes()
        if ".git" in Path(rel).parts:
            require(git and rel.startswith(".git/"), "unexpected Git metadata")
            raw = git_text(rel, raw)
        scan_text(raw.decode("utf-8"), terms, chat=chat)
