"""The pinned, keyed llama.cpp server boundary for the MATH-500 path."""

from __future__ import annotations

from datetime import datetime, timezone
import fcntl
import hashlib
import http.client
import json
import math
import os
from pathlib import Path
import re
import secrets
import stat
import signal
import socket
import subprocess
from threading import current_thread, main_thread
import time
from typing import Any

import yaml

from .data import DataError, cache_root, runs_root
from .run_store import check_hold, place_hold
from .gguf_metadata import chat_template as gguf_chat_template
from . import model_adapters
from ._runtime_pin import ARCHIVE_SHA256, REGULAR_SHA256, SYMLINK_TARGETS


BUILD = "b10412"
COMMIT = "0d0bfcd4fd8828e3e7906b6fc4561725b534511e"
ALIAS = "qwen3-8b"
SERVER_SHA256 = REGULAR_SHA256["llama-server"]
SERVER_IMPL_SHA256 = REGULAR_SHA256["libllama-server-impl.dylib"]
SERVER_LOG_VERBOSITY = 3  # INFO; TRACE (4) prints an API-key suffix.
# Full-length Q4 items have taken about 755 s. Q8 has no measured full-length
# rate, so use the maintainer's conservative 5 tokens/s floor plus startup margin.
MIN_GENERATION_TOKENS_PER_SECOND = 5
ROUTES = tuple(
    tuple(line.split(" ", 1))
    for line in """GET /health
GET /v1/health
GET /metrics
GET /props
POST /props
GET /models
GET /v1/models
POST /completion
POST /completions
POST /v1/completions
POST /chat/completions
POST /v1/chat/completions
POST /v1/chat/completions/control
POST /v1/responses
POST /responses
POST /v1/audio/transcriptions
POST /audio/transcriptions
POST /v1/messages
POST /infill
POST /embedding
POST /embeddings
POST /v1/embeddings
POST /rerank
POST /reranking
POST /v1/rerank
POST /v1/reranking
POST /tokenize
POST /detokenize
POST /apply-template
POST /chat/completions/input_tokens
POST /v1/chat/completions/input_tokens
POST /responses/input_tokens
POST /v1/responses/input_tokens
POST /v1/messages/count_tokens
GET /lora-adapters
POST /lora-adapters
GET /slots
POST /slots/0
GET /v1/stream
POST /v1/streams/lookup
DELETE /v1/stream
GET /cors-proxy
POST /cors-proxy
GET /tools
POST /tools""".splitlines()
)
EXEMPT = {("GET", path) for path in ("/health", "/v1/health", "/models", "/v1/models")}

# Asset names extracted from the pinned b10412 server library. Its auth
# middleware treats every embedded UI path as public even with --no-webui;
# disabled UI must therefore return only the same fixed not-found body.
WEB_UI_PATHS = ("/",
    "/index.html",
    "/_app/immutable/assets/bundle.Dnj2pKqv.css",
    "/_app/immutable/bundle.DHRVET94.js",
    "/_app/version.json",
    "/apple-splash-landscape-1136x640.png",
    "/apple-splash-landscape-1334x750.png",
    "/apple-splash-landscape-2266x1488.png",
    "/apple-splash-landscape-2360x1640.png",
    "/apple-splash-landscape-2388x1668.png",
    "/apple-splash-landscape-2532x1170.png",
    "/apple-splash-landscape-2556x1179.png",
    "/apple-splash-landscape-2622x1206.png",
    "/apple-splash-landscape-2732x2048.png",
    "/apple-splash-landscape-2778x1284.png",
    "/apple-splash-landscape-2796x1290.png",
    "/apple-splash-landscape-2868x1320.png",
    "/apple-splash-landscape-dark-1136x640.png",
    "/apple-splash-landscape-dark-1334x750.png",
    "/apple-splash-landscape-dark-2266x1488.png",
    "/apple-splash-landscape-dark-2360x1640.png",
    "/apple-splash-landscape-dark-2388x1668.png",
    "/apple-splash-landscape-dark-2532x1170.png",
    "/apple-splash-landscape-dark-2556x1179.png",
    "/apple-splash-landscape-dark-2622x1206.png",
    "/apple-splash-landscape-dark-2732x2048.png",
    "/apple-splash-landscape-dark-2778x1284.png",
    "/apple-splash-landscape-dark-2796x1290.png",
    "/apple-splash-landscape-dark-2868x1320.png",
    "/apple-splash-portrait-1170x2532.png",
    "/apple-splash-portrait-1179x2556.png",
    "/apple-splash-portrait-1206x2622.png",
    "/apple-splash-portrait-1284x2778.png",
    "/apple-splash-portrait-1290x2796.png",
    "/apple-splash-portrait-1320x2868.png",
    "/apple-splash-portrait-1488x2266.png",
    "/apple-splash-portrait-1640x2360.png",
    "/apple-splash-portrait-1668x2388.png",
    "/apple-splash-portrait-2048x2732.png",
    "/apple-splash-portrait-640x1136.png",
    "/apple-splash-portrait-750x1334.png",
    "/apple-splash-portrait-dark-1170x2532.png",
    "/apple-splash-portrait-dark-1179x2556.png",
    "/apple-splash-portrait-dark-1206x2622.png",
    "/apple-splash-portrait-dark-1284x2778.png",
    "/apple-splash-portrait-dark-1290x2796.png",
    "/apple-splash-portrait-dark-1320x2868.png",
    "/apple-splash-portrait-dark-1488x2266.png",
    "/apple-splash-portrait-dark-1640x2360.png",
    "/apple-splash-portrait-dark-1668x2388.png",
    "/apple-splash-portrait-dark-2048x2732.png",
    "/apple-splash-portrait-dark-640x1136.png",
    "/apple-splash-portrait-dark-750x1334.png",
    "/apple-touch-icon-180x180.png",
    "/build.json",
    "/favicon-dark.ico",
    "/favicon-dark.svg",
    "/favicon.ico",
    "/favicon.svg",
    "/manifest.webmanifest",
    "/maskable-icon-512x512.png",
    "/pwa-192x192.png",
    "/pwa-512x512.png",
    "/pwa-64x64.png",
    "/recommended-mcp/context7.png",
    "/recommended-mcp/exa.ico",
    "/recommended-mcp/github-dark.png",
    "/recommended-mcp/github-light.png",
    "/recommended-mcp/huggingface.ico",
    "/sw.js",
    "/workbox-b3c04f83.js",
)


class RuntimeErrorWithCode(Exception):
    def __init__(self, message: str, code: int) -> None:
        super().__init__(message)
        self.code = code


# Download credentials stay with the converter's own Hugging Face requests (§12.5).
# No llama.cpp child or other tool child needs them, so none inherits them.
HF_CREDENTIAL_VARIABLES = ("HF_TOKEN", "HF_HUB_TOKEN", "HUGGING_FACE_HUB_TOKEN",
                           "HUGGINGFACE_TOKEN")


def credential_free_environment() -> dict[str, str]:
    """The current environment without any Hugging Face credential binding."""
    return {name: value for name, value in os.environ.items()
            if name not in HF_CREDENTIAL_VARIABLES}


def llama_environment(key: str | None = None) -> dict[str, str]:
    """Environment for a pinned llama.cpp child: no credentials, no ``LLAMA_ARG_*``.

    llama.cpp reads ``LLAMA_ARG_*`` settings from the environment, so only the
    explicit arguments configure it. A server child receives its run key here.
    """
    environment = {name: value for name, value in credential_free_environment().items()
                   if not name.startswith("LLAMA_ARG_") and name != "LLAMA_API_KEY"}
    if key is not None:
        environment["LLAMA_API_KEY"] = key
    return environment


def install_cleanup_signals() -> dict[signal.Signals, Any]:
    """Turn process termination into an exception so server finally runs."""
    if current_thread() is not main_thread():
        return {}
    previous = {}

    def interrupt(_signum: int, _frame: Any) -> None:
        raise KeyboardInterrupt

    for name in ("SIGTERM", "SIGHUP"):
        if hasattr(signal, name):
            sig = getattr(signal, name)
            previous[sig] = signal.getsignal(sig)
            signal.signal(sig, interrupt)
    return previous


def restore_cleanup_signals(previous: dict[signal.Signals, Any]) -> None:
    for sig, handler in previous.items():
        signal.signal(sig, handler)


def sha256_file(path: Path) -> str:
    digest = hashlib.sha256()
    with path.open("rb") as stream:
        for chunk in iter(lambda: stream.read(1 << 20), b""):
            digest.update(chunk)
    return digest.hexdigest()


# Producer-boundary key check (§10: the key is never written to disk). It
# supplements the registered pattern check: while the harness still holds the
# key it generated for one server instance, the outputs that instance's
# lifetime owns are read in bounded chunks and compared byte for byte.
KEY_CHECK_FILE = "key-check.jsonl"
KEY_CHECK_CHUNK = 1 << 20
REDACTED = b"[redacted]"
# Receipt version 2 (M-03): a clean verification closure carries ``record`` and
# ``record_sha256``, the digest of the exact record bytes that check read.
KEY_CHECK_VERSION = "2"


def _location(root: Path, path: Path) -> str:
    """A safe location: relative to the run store, never an absolute local path."""
    try:
        return path.relative_to(root).as_posix()
    except ValueError:
        return path.name


def _scan_descriptor(descriptor: int, needle: bytes,
                     chunk_size: int) -> tuple[bool, int, str | None]:
    """Whether ``needle`` occurs, including across chunk boundaries; bytes read; and
    the SHA-256 of every byte read, or None when a match ended the read early."""
    carry, total, digest = b"", 0, hashlib.sha256()
    while chunk := os.read(descriptor, chunk_size):
        total += len(chunk)
        digest.update(chunk)
        window = carry + chunk
        if needle in window:
            return True, total, None
        carry = window[-(len(needle) - 1):] if len(needle) > 1 else b""
    return False, total, digest.hexdigest()


def scan_for_key(key: str, root: Path, required: list[Path], optional: list[Path] = (),
                 *, open_scopes: list[str] = (), chunk_size: int = KEY_CHECK_CHUNK,
                 expected_sha256: dict[Path, str] | None = None) -> dict[str, Any]:
    """Check every declared output for the exact key bytes; nothing identifying it is kept.

    ``expected_sha256`` names files whose checked bytes must be exactly those the
    caller wrote: any other byte sequence is incomplete. The digest of each file
    read in full is kept under the private ``_sha256`` field for key_check.
    """
    if not key:
        raise ValueError("no runtime key is held")
    needle = key.encode("utf-8")
    result: dict[str, Any] = {"scope": [], "matched": [], "missing": [], "unreadable": [],
                              "open_write_scopes": list(open_scopes), "_sha256": {}}
    expected_sha256 = expected_sha256 or {}
    declared = [(path, True) for path in required] + [(path, False) for path in optional]
    for path, needed in declared:
        name = _location(root, path)
        try:
            descriptor = os.open(path, os.O_RDONLY | getattr(os, "O_NOFOLLOW", 0))
        except FileNotFoundError:
            if needed:
                result["missing"].append(name)
            continue
        except OSError:
            result["scope"].append(name)
            result["unreadable"].append(name)
            continue
        result["scope"].append(name)
        try:
            before = os.fstat(descriptor)
            if not stat.S_ISREG(before.st_mode):
                result["unreadable"].append(name)
                continue
            found, total, digest = _scan_descriptor(descriptor, needle, chunk_size)
            after = os.fstat(descriptor)
            if found:
                result["matched"].append(name)
            elif (total != before.st_size or after.st_size != before.st_size
                  or after.st_mtime_ns != before.st_mtime_ns):
                result["unreadable"].append(name)  # Incomplete: it changed while being read.
            elif path in expected_sha256 and digest != expected_sha256[path]:
                result["unreadable"].append(name)  # Incomplete: not the bytes that were written.
            else:
                result["_sha256"][name] = digest
        except OSError:
            result["unreadable"].append(name)
        finally:
            os.close(descriptor)
    result["outcome"] = ("match" if result["matched"] else
                         "incomplete" if (result["missing"] or result["unreadable"]
                                          or result["open_write_scopes"]) else "clean")
    return result


def _redact_file(path: Path, needle: bytes, chunk_size: int) -> None:
    """Replace every occurrence of ``needle`` in bounded chunks, then swap atomically."""
    temporary = path.with_name(f".{path.name}.redacting")
    with path.open("rb") as source, temporary.open("wb") as target:
        carry = b""
        while True:
            chunk = source.read(chunk_size)
            window = carry + chunk
            start = 0
            while (found := window.find(needle, start)) >= 0:
                target.write(window[start:found] + REDACTED)
                start = found + len(needle)
            if not chunk:
                target.write(window[start:])
                break
            keep = max(start, len(window) - (len(needle) - 1))
            target.write(window[start:keep])
            carry = window[keep:]
        target.flush()
        os.fsync(target.fileno())
    temporary.replace(path)


def _append_receipt(directory: Path, entry: dict[str, Any]) -> None:
    line = json.dumps(entry, ensure_ascii=True, separators=(",", ":")).encode("ascii") + b"\n"
    directory.mkdir(parents=True, exist_ok=True)
    descriptor = os.open(directory / KEY_CHECK_FILE, os.O_WRONLY | os.O_APPEND | os.O_CREAT, 0o644)
    try:
        os.write(descriptor, line)  # One write keeps a crash from splitting a line.
        os.fsync(descriptor)
    finally:
        os.close(descriptor)


def _receipts(directory: Path) -> list[dict[str, Any]]:
    """Complete receipt lines; an unreadable or torn line is skipped, never trusted."""
    entries = []
    try:
        with (directory / KEY_CHECK_FILE).open("rb") as stream:
            for line in stream:
                try:
                    entry = json.loads(line)
                except ValueError:
                    continue
                if isinstance(entry, dict):
                    entries.append(entry)
    except FileNotFoundError:
        pass
    return entries


def _utc_now() -> str:
    return datetime.now(timezone.utc).isoformat()


def key_check(key: str, root: Path, record_directory: Path, required: list[Path],
              optional: list[Path] = (), *, logs: set[Path] = frozenset(),
              open_scopes: list[str] = (), chunk_size: int = KEY_CHECK_CHUNK,
              bind: tuple[Path, str] | None = None, **context: Any) -> dict[str, Any]:
    """Scan, resolve any match, and persist the outcome without the key.

    Only a mutable application-owned log (``logs``) is redacted in place, the
    established handling. Every other file is protected evidence: its bytes are
    left intact. A match or an incomplete check places an explicit hold
    (run_store.HOLD_FILE) on the owning directory and on each directory with an
    affected protected file; evidence readers refuse held directories. The
    receipt names only the checked scope, the outcome and safe locations.

    ``bind`` is a (record path, SHA-256 of the bytes written) pair. The record
    must then read back as exactly those bytes, and a clean closure binds the
    record's location and the digest of the bytes this check read. Nothing
    else about a record is kept.
    """
    result = scan_for_key(key, root, required, optional, open_scopes=open_scopes,
                          chunk_size=chunk_size,
                          expected_sha256=({bind[0]: bind[1]} if bind is not None else None))
    digests = result.pop("_sha256")
    result.update(redacted=[], held=[], hold_directories=[], unresolved=[])
    by_name = {_location(root, path): path for path in [*required, *optional]}
    affected: set[Path] = set()
    for name in result["matched"]:
        path = by_name[name]
        if path in logs:
            try:
                _redact_file(path, key.encode("utf-8"), chunk_size)
                result["redacted"].append(name)
            except OSError:
                result["unresolved"].append(name)
                affected.add(path)
        else:
            result["held"].append(name)
            affected.add(path)
    for name in result["missing"] + result["unreadable"]:
        if by_name[name] not in logs:
            affected.add(by_name[name])
    if result["outcome"] != "clean":
        directories = {record_directory, *(path.parent for path in affected)}
        result["hold_directories"] = sorted(_location(root, directory) for directory in directories)
    entry = {"key_check_version": KEY_CHECK_VERSION, "checked_utc": _utc_now(),
             "state": "closed", **context, **result}
    if bind is not None and result["outcome"] == "clean":
        entry["record"] = _location(root, bind[0])
        entry["record_sha256"] = digests[entry["record"]]
    if result["outcome"] != "clean":
        hold = {"outcome": result["outcome"], "checked_utc": entry["checked_utc"],
                "context": context.get("context"), "attempt": context.get("attempt"),
                "invocation": context.get("invocation"),
                "locations": sorted(set(result["held"] + result["missing"] + result["unreadable"]
                                        + result["unresolved"]))}
        for directory in sorted({record_directory, *(path.parent for path in affected)}):
            place_hold(directory, hold)
    _append_receipt(record_directory, entry)
    return entry


def key_check_failure(entry: dict[str, Any]) -> RuntimeErrorWithCode:
    """Exit 4 for both outcomes; the message keeps a match distinct from an incomplete check."""
    return RuntimeErrorWithCode(f"runtime key check {entry['outcome']}: run-owned outputs "
                                f"are held; see {KEY_CHECK_FILE}", 4)


def record_uncovered_attempts(directory: Path, attempts: list[dict[str, Any]]) -> None:
    """After an abrupt end, mark run attempts whose key was never checked as incomplete.

    The key of such an attempt is gone, so it is never reconstructed; only
    the gap in coverage is recorded. No hold is placed: contract §6.3 and
    §13.4 require resume to recover after a crash or power loss.
    """
    covered = {entry.get("attempt") for entry in _receipts(directory)
               if entry.get("final") is True or entry.get("outcome") not in (None, "clean")}
    for attempt in attempts:
        if attempt.get("n") in covered:
            continue
        _append_receipt(directory, {
            "key_check_version": KEY_CHECK_VERSION, "checked_utc": _utc_now(), "state": "closed",
            "context": "recovery", "attempt": attempt.get("n"), "final": True,
            "outcome": "incomplete", "reason": "attempt_ended_without_key_check",
            "scope": [], "matched": [], "missing": [], "unreadable": [], "open_write_scopes": [],
            "redacted": [], "held": [], "hold_directories": [], "unresolved": []})


# Verification records (R-02, M-03). One invocation at a time owns a
# `_verification/<protocol_sha256>/` directory through an advisory lock that the
# kernel releases when its process ends, so a live owner is told apart from an
# abrupt end without guessing from process IDs.
VERIFICATION_LOCK = ".verification.lock"
# The documented discriminator. A record whose ``verification_version`` is
# LEGACY_VERIFICATION_VERSION was written before receipts existed. It keeps its
# original admission rules only while no receipt names its context: any receipt
# means a receipt-era invocation ran for it, so it must carry an exact binding.
# Every other record, including one with no version, is a new record and needs
# an exact bound receipt. A missing receipt never makes a record legacy.
LEGACY_VERIFICATION_VERSION = "1"
VERIFICATION_VERSION = "2"


def _open_lock(directory: Path, create: bool) -> int | None:
    flags = os.O_RDWR | getattr(os, "O_NOFOLLOW", 0) | (os.O_CREAT if create else 0)
    try:
        return os.open(directory / VERIFICATION_LOCK, flags, 0o600)
    except FileNotFoundError:
        if create:
            raise
        return None


def _unclosed(receipts: list[dict[str, Any]]) -> list[dict[str, Any]]:
    closed = {entry.get("invocation") for entry in receipts if entry.get("state") == "closed"}
    return [entry for entry in receipts
            if entry.get("state") == "open" and entry.get("invocation") not in closed]


class VerificationGuard:
    """Owns one verification directory from before any child until the closure.

    Acquiring it changes nothing in the directory except creating its lock
    file. Another live owner stops this invocation with exit 3 and its
    receipts, record and hold are left untouched. Then, before any launch or
    overwrite: an existing hold stops with exit 4; an earlier invocation that
    opened and never closed (its owner is gone, since the lock was free) is
    closed now as incomplete, its directory is held and this invocation stops
    with exit 4. The protected record keeps its bytes in both cases.
    """

    def __init__(self, directory: Path, context: str) -> None:
        self.directory, self.context = directory, context
        directory.mkdir(parents=True, exist_ok=True)
        self._descriptor: int | None = _open_lock(directory, create=True)
        try:
            fcntl.flock(self._descriptor, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            os.close(self._descriptor)
            self._descriptor = None
            raise RuntimeErrorWithCode("another verification of this protocol is in progress; "
                                       "its records were left untouched", 3) from None
        try:
            check_hold(directory, "verification record")
            self._close_unfinished()
        except BaseException:
            self.release()
            raise

    def _close_unfinished(self) -> None:
        unfinished = _unclosed(_receipts(self.directory))
        if not unfinished:
            return
        checked = _utc_now()
        location = _location(runs_root(), self.directory)
        for entry in unfinished:
            place_hold(self.directory, {"outcome": "incomplete", "checked_utc": checked,
                                        "context": entry.get("context"), "attempt": None,
                                        "invocation": entry.get("invocation"), "locations": []})
            _append_receipt(self.directory, {
                "key_check_version": KEY_CHECK_VERSION, "checked_utc": checked,
                "state": "closed", "context": entry.get("context"),
                "invocation": entry.get("invocation"), "final": True, "outcome": "incomplete",
                "reason": "invocation_ended_without_key_check", "scope": [], "matched": [],
                "missing": [], "unreadable": [], "open_write_scopes": [], "redacted": [],
                "held": [], "hold_directories": [location], "unresolved": []})
        raise DataError(f"an earlier verification of this protocol never closed; it is recorded "
                        f"incomplete and held, and {self.context} stopped before launch", 4)

    def open(self) -> str:
        """The durable open receipt, appended immediately before the server launch."""
        invocation = secrets.token_hex(8)  # Random; derived from nothing else.
        _append_receipt(self.directory, {"key_check_version": KEY_CHECK_VERSION,
                                         "checked_utc": _utc_now(), "state": "open",
                                         "context": self.context, "invocation": invocation})
        return invocation

    def release(self) -> None:
        if self._descriptor is not None:
            os.close(self._descriptor)  # Closing the descriptor releases the lock.
            self._descriptor = None


def write_record(path: Path, content: bytes) -> None:
    """Replace a verification record atomically: a crash leaves old or new bytes, never torn."""
    path.parent.mkdir(parents=True, exist_ok=True)
    temporary = path.with_name(f".{path.name}.partial")
    with temporary.open("wb") as stream:
        stream.write(content)
        stream.flush()
        os.fsync(stream.fileno())
    temporary.replace(path)


def _read_regular(path: Path) -> bytes:
    descriptor = os.open(path, os.O_RDONLY | getattr(os, "O_NOFOLLOW", 0))
    try:
        if not stat.S_ISREG(os.fstat(descriptor).st_mode):
            raise FileNotFoundError(path)
        chunks = []
        while chunk := os.read(descriptor, KEY_CHECK_CHUNK):
            chunks.append(chunk)
        return b"".join(chunks)
    finally:
        os.close(descriptor)


def _require_bound_closure(receipts: list[dict[str, Any]], context: str, location: str,
                           content: bytes) -> None:
    """Exit 4 unless the latest invocation of ``context`` closed clean on exactly ``content``."""
    opened = [entry for entry in receipts
              if entry.get("state") == "open" and entry.get("context") == context]
    if not opened:
        raise DataError(f"{context} record has no key-check receipt; re-verify", 4)
    invocation = opened[-1].get("invocation")
    closures = [entry for entry in receipts
                if entry.get("state") == "closed" and entry.get("invocation") == invocation]
    if not closures:
        raise DataError(f"{context} invocation has no key-check closure; its evidence is "
                        "incomplete and ineligible", 4)
    outcomes = {entry.get("outcome") for entry in closures}
    if "match" in outcomes:
        raise DataError(f"{context} key check found a match; its evidence is ineligible", 4)
    if outcomes != {"clean"}:
        raise DataError(f"{context} key check was incomplete; its evidence is ineligible", 4)
    bound = [(entry.get("record"), entry.get("record_sha256")) for entry in closures]
    if any(not isinstance(sha, str) or record is None for record, sha in bound):
        raise DataError(f"{context} receipt is not bound to the checked record bytes; "
                        "re-verify", 4)
    digest = hashlib.sha256(content).hexdigest()
    if any(record != location or sha != digest for record, sha in bound):
        raise DataError(f"{context} record bytes differ from the bytes its key check read", 4)


def admitted_verification_bytes(directory: Path, name: str, context: str, *,
                                legacy_allowed: bool) -> bytes:
    """The verification record bytes that may be admitted or copied, read once.

    An existing hold refuses first (exit 4). A live verification owning the
    directory refuses with exit 3; this reader neither waits for nor alters
    it. The bytes returned are the bytes checked against the binding. A new
    record needs a clean closure bound to exactly these bytes; a missing,
    incomplete or mismatched binding is exit 4, and a match stays distinct
    from an incomplete check. A legacy record (see LEGACY_VERIFICATION_VERSION)
    keeps its original rules where ``legacy_allowed``; elsewhere it is exit 4.
    """
    check_hold(directory, "verification record")
    descriptor = _open_lock(directory, create=False) if directory.is_dir() else None
    try:
        if descriptor is not None:
            try:
                fcntl.flock(descriptor, fcntl.LOCK_SH | fcntl.LOCK_NB)
            except BlockingIOError:
                raise DataError("a verification of this protocol is in progress; its records "
                                "are not admitted until it closes", 3) from None
        check_hold(directory, "verification record")
        path = directory / name
        try:
            content = _read_regular(path)
        except FileNotFoundError as error:
            raise DataError(f"verification record missing: {path}", 3) from error
        except OSError as error:  # A symlink or an unreadable file is never admitted.
            raise DataError(f"verification record missing: {path}", 3) from error
        try:
            record = json.loads(content)
        except ValueError as error:
            raise DataError(f"invalid verification record: {path}", 2) from error
        version = record.get("verification_version") if isinstance(record, dict) else None
        receipts = [entry for entry in _receipts(directory) if entry.get("context") == context]
        if version == LEGACY_VERIFICATION_VERSION and not receipts:
            if not legacy_allowed:
                raise DataError(f"{context} record predates exact-byte receipts and is not "
                                "admissible for this protocol; re-verify", 4)
            return content
        _require_bound_closure(receipts, context, _location(runs_root(), path), content)
        return content
    finally:
        if descriptor is not None:
            os.close(descriptor)


def verify_runtime_files(directory: Path) -> dict[str, Any]:
    """Check the entire installed runtime against the pinned release archive."""
    expected = set(REGULAR_SHA256) | set(SYMLINK_TARGETS)
    try:
        actual = {path.name for path in directory.iterdir()}
    except OSError as error:
        raise RuntimeErrorWithCode("pinned runtime directory is unavailable", 3) from error
    if actual != expected:
        raise RuntimeErrorWithCode("pinned runtime file set differs from archive", 2)
    for name, digest in REGULAR_SHA256.items():
        path = directory / name
        if path.is_symlink() or not path.is_file() or sha256_file(path) != digest:
            raise RuntimeErrorWithCode(f"pinned runtime file SHA-256 mismatch: {name}", 2)
    for name, target in SYMLINK_TARGETS.items():
        path = directory / name
        # Copies of the release archive may dereference its links. In either
        # representation the bytes must match the pinned regular-file target.
        target_name = name
        visited = set()
        while target_name in SYMLINK_TARGETS:
            if target_name in visited:
                raise RuntimeErrorWithCode(f"pinned runtime link mismatch: {name}", 2)
            visited.add(target_name)
            target_name = SYMLINK_TARGETS[target_name]
        expected_digest = REGULAR_SHA256.get(target_name)
        if expected_digest is None:
            raise RuntimeErrorWithCode(f"pinned runtime link mismatch: {name}", 2)
        if path.is_symlink():
            try:
                valid_target = path.resolve(strict=True) == (directory / target).resolve(strict=True)
            except (OSError, RuntimeError):
                valid_target = False
            if not valid_target:
                raise RuntimeErrorWithCode(f"pinned runtime link mismatch: {name}", 2)
        elif not path.is_file():
            raise RuntimeErrorWithCode(f"pinned runtime link mismatch: {name}", 2)
        try:
            valid_content = sha256_file(path) == expected_digest
        except OSError:
            valid_content = False
        if not valid_content:
            raise RuntimeErrorWithCode(f"pinned runtime link mismatch: {name}", 2)
    return {"archive_sha256": ARCHIVE_SHA256,
            "regular_files_checked": len(REGULAR_SHA256),
            "symlinks_checked": len(SYMLINK_TARGETS)}


def read_protocol(path: Path) -> tuple[dict[str, Any], str]:
    if not path.is_file():
        raise RuntimeErrorWithCode(f"protocol missing: {path}", 3)
    try:
        document = yaml.safe_load(path.read_bytes())
    except yaml.YAMLError as error:
        raise RuntimeErrorWithCode(f"invalid protocol YAML: {error}", 3) from error
    if not isinstance(document, dict):
        raise RuntimeErrorWithCode("protocol must be a mapping", 3)
    return document, sha256_file(path)


def pinned_paths(protocol: dict[str, Any]) -> tuple[Path, Path]:
    try:
        runtime = protocol["runtime"]
        artifact = protocol["model"]["artifact"]
        adapter = model_adapters.from_protocol(protocol)
        if runtime["build"] != BUILD or runtime["model_alias"] != adapter.alias:
            raise ValueError("runtime build or model alias differs from the pin")
        name = artifact["file"]
        if name != Path(name).name:
            raise ValueError("artifact file must be a base name")
        if len(artifact["sha256"]) != 64:
            raise ValueError("artifact SHA-256 is malformed")
    except (KeyError, TypeError, ValueError) as error:
        raise RuntimeErrorWithCode(f"invalid runtime protocol: {error}", 3) from error
    root = cache_root() / "models"
    server = root / f"llama-{BUILD}" / "llama-server"
    model = root / name
    if not server.is_file() or not model.is_file():
        raise RuntimeErrorWithCode("pinned runtime or model artifact is missing", 3)
    verify_runtime_files(server.parent)
    return server, model


def template_pin_valid(protocol: dict[str, Any], adapter: Any) -> bool:
    """Targets pin their approved source template; a fixture pins its own file's.

    A fixture (§4) is never reported and has no approved source template, so its
    protocol declares the SHA-256 of the template embedded in its converted file.
    That hash is still verified against the file before every use.
    """
    declared = protocol.get("model", {}).get("chat_template")
    if not isinstance(declared, dict) or declared.get("source") != "embedded":
        return False
    digest = declared.get("sha256")
    if protocol.get("role", "target") == "fixture":
        return (isinstance(digest, str) and len(digest) == 64
                and all(character in "0123456789abcdef" for character in digest))
    return digest == adapter.template_sha256


def verify_chat_template(protocol: dict[str, Any], model: Path) -> str | None:
    """Compare a new model's embedded template with both approved source and protocol."""
    try:
        adapter = model_adapters.from_protocol(protocol)
    except ValueError as error:
        raise RuntimeErrorWithCode(str(error), 3) from error
    if protocol.get("model", {}).get("adapter") is None:
        return None  # v0.7 Qwen3 files did not declare a template hash.
    declared = protocol.get("model", {}).get("chat_template")
    if not template_pin_valid(protocol, adapter):
        raise RuntimeErrorWithCode("chat template pin differs from approved source", 2)
    try:
        embedded = gguf_chat_template(model)
    except (OSError, UnicodeError, ValueError) as error:
        raise RuntimeErrorWithCode(f"embedded chat template unavailable: {error}", 2) from error
    actual = hashlib.sha256(embedded.encode("utf-8")).hexdigest()
    if actual != declared["sha256"]:
        raise RuntimeErrorWithCode("embedded chat template SHA-256 mismatch", 2)
    return actual


# The converter (§12.2 step 5) writes `<name>-Q4_K_M.gguf` and, beside it,
# `<name>-conversion-record.json`; `<name>` follows the spec-name rule.
CONVERTED_ARTIFACT = re.compile(r"([a-zA-Z0-9][a-zA-Z0-9._-]*)-Q4_K_M\.gguf\Z")
CONVERSION_RECORD_SUFFIX = "-conversion-record.json"
CONVERSION_RECORD_MAX_BYTES = 1 << 20
# The approved Phi and Gemma inventory (decisions 0002-0004) names converted
# targets only. No approved inventory establishes a vendor-supplied target, so
# none of these targets may carry a null conversion record.
CONVERTED_TARGET_ADAPTERS = ("phi4-reasoning", "gemma4")


def conversion_record_required(protocol: dict[str, Any]) -> bool:
    """Whether admission binds this protocol's artifact to its conversion record.

    Legacy v0.7 protocols, every qwen3 protocol and fixtures keep their existing
    behaviour; the converted Qwen fixture question is held for separate ruling.
    """
    adapter = protocol.get("model", {}).get("adapter")
    return (isinstance(adapter, dict) and adapter.get("id") in CONVERTED_TARGET_ADAPTERS
            and protocol.get("role", "target") == "target")


def _unique_object(pairs: list[tuple[str, Any]]) -> dict[str, Any]:
    keys = [key for key, _ in pairs]
    if len(keys) != len(set(keys)):
        raise ValueError("duplicate key")
    return dict(pairs)


def verify_conversion_record(protocol: dict[str, Any], model: Path, artifact_sha: str,
                             template_sha: str | None) -> str | None:
    """Bind a converted target to the record beside its artifact (§4, §12.5).

    ``artifact_sha`` and ``template_sha`` are the values the caller already
    computed from the artifact, so the large file is never hashed twice. Every
    refusal happens before a runtime child is started. Returns the record's
    SHA-256, or None where no binding applies.
    """
    if not conversion_record_required(protocol):
        return None
    pin = protocol.get("model", {}).get("artifact", {}).get("conversion_record_sha256")
    if pin is None:
        raise RuntimeErrorWithCode("converted target has no conversion record SHA-256; "
                                   "no approved inventory names a vendor-supplied artifact", 3)
    if not isinstance(pin, str) or re.fullmatch(r"[0-9a-f]{64}", pin) is None:
        raise RuntimeErrorWithCode("conversion record SHA-256 is malformed", 3)
    match = CONVERTED_ARTIFACT.fullmatch(model.name)
    if match is None:
        raise RuntimeErrorWithCode("artifact name does not identify one converter record", 3)
    path = model.parent / (match.group(1) + CONVERSION_RECORD_SUFFIX)
    if path.is_symlink() or not path.is_file():
        raise RuntimeErrorWithCode("conversion record is missing beside the artifact", 3)
    try:
        with path.open("rb") as stream:
            content = stream.read(CONVERSION_RECORD_MAX_BYTES + 1)
    except OSError as error:
        raise RuntimeErrorWithCode("conversion record is unreadable", 3) from error
    if len(content) > CONVERSION_RECORD_MAX_BYTES:
        raise RuntimeErrorWithCode("conversion record exceeds its size bound", 2)
    if hashlib.sha256(content).hexdigest() != pin:
        raise RuntimeErrorWithCode("conversion record SHA-256 mismatch", 2)
    try:
        record = json.loads(content, object_pairs_hook=_unique_object)
        output = record["output"]
        valid = (isinstance(record, dict) and record.get("record_version") == "1"
                 and isinstance(output, dict) and output.get("quantization") == "Q4_K_M"
                 and output.get("calibration") == "none")
    except (ValueError, KeyError, TypeError) as error:
        raise RuntimeErrorWithCode("conversion record is malformed", 2) from error
    if not valid:
        raise RuntimeErrorWithCode("conversion record is malformed", 2)
    if output.get("file") != model.name or output.get("sha256") != artifact_sha:
        raise RuntimeErrorWithCode("conversion record names a different output artifact", 2)
    if template_sha is None or record.get("chat_template_sha256") != template_sha:
        raise RuntimeErrorWithCode("conversion record chat template SHA-256 mismatch", 2)
    return pin


def generation_timeout(max_tokens: int) -> int:
    if not isinstance(max_tokens, int) or max_tokens < 1:
        raise RuntimeErrorWithCode("max output tokens must be positive", 3)
    return 120 + math.ceil(max_tokens / MIN_GENERATION_TOKENS_PER_SECOND)


def request(port: int, method: str, path: str, key: str | None = None,
            payload: dict[str, Any] | None = None, *, timeout: float = 30) -> tuple[int, bytes]:
    headers = {"Content-Type": "application/json"}
    if key is not None:
        headers["Authorization"] = "Bearer " + key
    body = b"{" if method == "POST" and payload is None else None
    if payload is not None:
        body = json.dumps(payload, separators=(",", ":")).encode("utf-8")
    connection = http.client.HTTPConnection("127.0.0.1", port, timeout=timeout)
    try:
        connection.request(method, path, body=body, headers=headers)
        response = connection.getresponse()
        return response.status, response.read()
    finally:
        connection.close()


SAMPLING_FIELDS = ("temperature", "top_p", "top_k", "min_p",
                   "presence_penalty", "repeat_penalty", "max_tokens", "seed")


def confirm_sampling(port: int, key: str, requested: dict[str, Any]) -> dict[str, Any]:
    """Read the server's actual last-request parameters from its keyed slot."""
    status, body = request(port, "GET", "/slots", key)
    if status != 200:
        raise RuntimeErrorWithCode("server did not expose keyed slot parameters", 4)
    try:
        slots = json.loads(body)
        if not isinstance(slots, list) or len(slots) != 1:
            raise ValueError("expected exactly one slot")
        params = slots[0]["params"]
        confirmed = {name: params[name] for name in SAMPLING_FIELDS}
        if params["n_predict"] != requested["max_tokens"]:
            raise ValueError("n_predict differs")
    except (ValueError, KeyError, TypeError) as error:
        raise RuntimeErrorWithCode(f"server sampling confirmation incomplete: {error}", 4) from error
    for name, expected in requested.items():
        if not _sampling_matches({name: expected}, confirmed):
            raise RuntimeErrorWithCode(f"server sampling differs: {name}", 4)
    return confirmed


def _sampling_matches(expected: dict[str, Any], actual: dict[str, Any]) -> bool:
    for name, value in expected.items():
        observed = actual.get(name)
        if isinstance(value, float):
            if not isinstance(observed, (int, float)) or not math.isclose(
                    observed, value, rel_tol=1e-6, abs_tol=1e-8):
                return False
        elif observed != value:
            return False
    return True


def server_arguments(server: Path, model: Path, port: int,
                     protocol: dict[str, Any]) -> list[str]:
    runtime = protocol["runtime"]
    try:
        adapter = model_adapters.from_protocol(protocol)
        reasoning_arg, _ = adapter.settings(protocol.get("reasoning_mode", {}).get("value", "hybrid"))
    except ValueError as error:
        raise RuntimeErrorWithCode(str(error), 3) from error
    if runtime.get("host") != "127.0.0.1" or runtime.get("port") != "ephemeral":
        raise RuntimeErrorWithCode("runtime must use loopback and an ephemeral port", 3)
    if runtime.get("ui") is not False or runtime.get("reasoning_format") != "none":
        raise RuntimeErrorWithCode("runtime must disable the UI and reasoning parsing", 3)
    try:
        context = int(runtime["context_size"])
        context_setting = protocol.get("sampling", {}).get("context_length")
        if context_setting is not None:
            if not isinstance(context_setting, dict) or context_setting.get("value") != context:
                raise ValueError("context_length differs from runtime context_size")
        threads = int(runtime["threads"])
        threads_batch = int(runtime["threads_batch"])
        batch_size = int(runtime["batch_size"])
        ubatch_size = int(runtime["ubatch_size"])
        gpu_layers = int(runtime["gpu_layers"])
        parallel = int(runtime["parallel_slots"])
        flash = "on" if runtime["flash_attention"] is True else "off"
    except (KeyError, TypeError, ValueError) as error:
        raise RuntimeErrorWithCode(f"invalid runtime setting: {error}", 3) from error
    if context <= 0 or gpu_layers < 0 or parallel <= 0 or batch_size <= 0 or ubatch_size <= 0:
        raise RuntimeErrorWithCode("invalid runtime setting range", 3)
    logical_cores = os.cpu_count()
    if not logical_cores or logical_cores < 1:
        raise RuntimeErrorWithCode("host CPU count unavailable", 3)
    # Resolve approved -1 auto settings before launch, then pass the exact
    # values. This makes them observable without enabling the server's trace
    # logger, which prints a fragment of the API key.
    threads = logical_cores if threads == -1 else threads
    threads_batch = threads if threads_batch == -1 else threads_batch
    if threads < 1 or threads_batch < 1:
        raise RuntimeErrorWithCode("invalid resolved thread count", 3)
    http_threads = max(parallel + 4, logical_cores - 1)
    if (runtime.get("cache_type_k") != "f16" or runtime.get("cache_type_v") != "f16"
            or runtime.get("load_mode") != "mmap" or runtime.get("context_shift") is not False
            or runtime.get("jinja") is not True or runtime.get("reasoning_budget") != -1):
        raise RuntimeErrorWithCode("unsupported runtime settings in protocol", 3)
    return [str(server), "--model", str(model), "--alias", adapter.alias,
            "--log-verbosity", str(SERVER_LOG_VERBOSITY),
            "--host", "127.0.0.1", "--port", str(port),
            "--threads", str(threads), "--threads-batch", str(threads_batch),
            "--threads-http", str(http_threads),
            "--batch-size", str(batch_size), "--ubatch-size", str(ubatch_size),
            "--ctx-size", str(context), "--n-gpu-layers", str(gpu_layers),
            "--flash-attn", flash, "--parallel", str(parallel),
            "--cache-type-k", "f16", "--cache-type-v", "f16",
            "--load-mode", "mmap", "--no-context-shift", "--jinja",
            "--reasoning", reasoning_arg, "--reasoning-budget", "-1",
            "--reasoning-format", "none", "--no-webui"]


def _check_exempt_body(path: str, body: bytes, model: Path, alias: str = ALIAS) -> bool:
    content = body.decode("utf-8", errors="replace").lower()
    if any(marker in content for marker in
           (str(model).lower(), "/private/", "/users/", "prompt", "output",
            "slot", "property", "generation")):
        return False
    if path in ("/models", "/v1/models"):
        try:
            response = json.loads(body)
            entries = response["data"]
            return bool(entries) and all(item["id"] == alias for item in entries)
        except (ValueError, KeyError, TypeError):
            return False
    return True


def _fixed_not_found(body: bytes) -> bool:
    try:
        return json.loads(body) == {"error": {"message": "File Not Found",
                                               "type": "not_found_error", "code": 404}}
    except ValueError:
        return False


def _stream_content(body: bytes) -> str:
    pieces: list[str] = []
    for line in body.splitlines():
        if not line.startswith(b"data: ") or line == b"data: [DONE]":
            continue
        event = json.loads(line[6:])
        for choice in event.get("choices", []):
            content = choice.get("delta", {}).get("content")
            if isinstance(content, str):
                pieces.append(content)
    return "".join(pieces)


def template_arguments(protocol: dict[str, Any]) -> dict[str, Any]:
    adapter = model_adapters.from_protocol(protocol)
    _, arguments = adapter.settings(protocol.get("reasoning_mode", {}).get("value", "hybrid"))
    return arguments


def render_prompt(port: int, key: str, messages: list[dict[str, str]],
                  protocol: dict[str, Any]) -> str:
    """Get the exact prompt from the keyed server, including template inserts."""
    payload: dict[str, Any] = {"messages": messages, "add_generation_prompt": True}
    arguments = template_arguments(protocol)
    if arguments:
        payload["chat_template_kwargs"] = arguments
    status, body = request(port, "POST", "/apply-template", key, payload)
    if status != 200:
        raise RuntimeErrorWithCode(f"template rendering returned HTTP {status}", 4)
    try:
        prompt = json.loads(body)["prompt"]
    except (ValueError, KeyError, TypeError) as error:
        raise RuntimeErrorWithCode("template rendering response is malformed", 4) from error
    if not isinstance(prompt, str) or not prompt:
        raise RuntimeErrorWithCode("template rendering returned no prompt", 4)
    return prompt


def _fixture_checks(port: int, key: str, protocol: dict[str, Any]) -> dict[str, Any]:
    """Check request mapping and byte-exact content capture with a tiny fixture."""
    try:
        configured = {name: protocol["sampling"][name]["value"] for name in
                      ("temperature", "top_p", "top_k", "min_p",
                       "presence_penalty", "repeat_penalty")}
        configured["max_tokens"] = protocol["sampling"]["max_output_tokens"]["value"]
    except (KeyError, TypeError) as error:
        raise RuntimeErrorWithCode(f"incomplete sampling protocol: {error}", 3) from error
    fixture_parameters = dict(configured)
    fixture_parameters.update(temperature=0, max_tokens=16)
    adapter = model_adapters.from_protocol(protocol)
    payload: dict[str, Any] = {
        "model": adapter.alias, "messages": [{"role": "user", "content": "Reply with 391."}],
        "seed": 42, **fixture_parameters,
    }
    arguments = template_arguments(protocol)
    if arguments:
        payload["chat_template_kwargs"] = arguments
    stop = protocol.get("sampling", {}).get("stop")
    if stop is not None:
        payload["stop"] = stop["value"]
    status, body = request(port, "POST", "/v1/chat/completions", key,
                           {**payload, "stream": False})
    if status != 200:
        raise RuntimeErrorWithCode(f"fixture generation returned HTTP {status}", 4)
    confirmed = confirm_sampling(port, key, {"seed": 42, **fixture_parameters})
    response = json.loads(body)
    if response.get("model") != adapter.alias:
        raise RuntimeErrorWithCode("fixture response model alias mismatch", 4)
    content = response["choices"][0]["message"]["content"]
    if not isinstance(content, str) or not content:
        raise RuntimeErrorWithCode("fixture returned no raw content", 4)
    stream_status, stream_body = request(port, "POST", "/v1/chat/completions", key,
                                         {**payload, "stream": True})
    if stream_status != 200:
        raise RuntimeErrorWithCode(f"fixture stream returned HTTP {stream_status}", 4)
    stream_confirmed = confirm_sampling(port, key, {"seed": 42, **fixture_parameters})
    streamed = _stream_content(stream_body)
    match = content == streamed
    expected_sampling = {"seed": 42, **fixture_parameters}
    request_mapping_checked = _sampling_matches(expected_sampling, confirmed)
    parameter_match = (request_mapping_checked
                       and _sampling_matches(expected_sampling, stream_confirmed))
    return {
        "parameter_equivalence": {
            "configured": configured,
            "submitted": fixture_parameters,
            "fixture_overrides": {"temperature": 0, "max_tokens": 16},
            "server_confirmed": confirmed,
            "stream_server_confirmed": stream_confirmed,
            "request_mapping_checked": request_mapping_checked,
            "match": parameter_match,
        },
        "raw_capture_fidelity": {
            "nonstream_sha256": hashlib.sha256(content.encode("utf-8")).hexdigest(),
            "stream_sha256": hashlib.sha256(streamed.encode("utf-8")).hexdigest(),
            "nonstream_length": len(content), "stream_length": len(streamed),
            "match": match,
        },
    }


def _verification_key_check(key: str, output: Path, record: dict[str, Any], context: str,
                            invocation: str) -> None:
    """Write this invocation's record and check exactly those bytes; its server's output
    went to DEVNULL. A clean closure is bound to the digest of the bytes it read.

    Raised inside ``finally``, a failure supersedes the original outcome, which
    stays recorded as ``attempt_status`` and in the exception context.
    """
    content = (json.dumps(record, indent=2, sort_keys=True) + "\n").encode("utf-8")
    write_record(output, content)
    entry = key_check(key, runs_root(), output.parent, [output],
                      bind=(output, hashlib.sha256(content).hexdigest()), context=context,
                      invocation=invocation, attempt_status=record["status"], final=True)
    if entry["outcome"] != "clean":
        raise key_check_failure(entry)


def verify_runtime(protocol_path: Path) -> Path:
    protocol, protocol_sha = read_protocol(protocol_path)
    server, model = pinned_paths(protocol)
    alias = model_adapters.from_protocol(protocol).alias
    actual_sha = sha256_file(model)
    if actual_sha != protocol["model"]["artifact"]["sha256"]:
        raise RuntimeErrorWithCode("model artifact SHA-256 mismatch", 2)
    template_sha = verify_chat_template(protocol, model)
    verify_conversion_record(protocol, model, actual_sha, template_sha)
    output = runs_root() / "_verification" / protocol_sha / "runtime-verification.json"
    # Before any child, admission read or overwrite: see VerificationGuard.
    guard = VerificationGuard(output.parent, "verify-runtime")
    try:
        version = subprocess.run([str(server), "--version"], capture_output=True,
                                 text=True, timeout=15, check=False, env=llama_environment())
        if version.returncode or COMMIT[:9] not in version.stdout + version.stderr:
            raise RuntimeErrorWithCode("runtime build mismatch", 2)
        with socket.socket() as reservation:
            reservation.bind(("127.0.0.1", 0))
            port = reservation.getsockname()[1]
        arguments = server_arguments(server, model, port, protocol)
        key = secrets.token_urlsafe(32)
        environment = llama_environment(key)
        record: dict[str, Any] = {
            "verification_version": VERIFICATION_VERSION,
            "contract_version": ("v0.8.1" if protocol.get("model", {}).get("adapter") else "v0.6"),
            "protocol_sha256": protocol_sha, "runtime_build": BUILD,
            "runtime_commit": COMMIT, "model_artifact_sha256": protocol["model"]["artifact"]["sha256"],
            "model_alias": alias, "chat_template_sha256": template_sha,
            "bind": "127.0.0.1", "ephemeral_port": port,
            "routes": [], "web_ui_paths": [], "options_probes": [], "unexpected_open_routes": [],
            "status": "incomplete",
        }
        invocation = guard.open()
        process = subprocess.Popen(arguments, env=environment, stdin=subprocess.DEVNULL,
                                   stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
        previous_signals = install_cleanup_signals()
        try:
            deadline = time.monotonic() + 120
            while time.monotonic() < deadline:
                if process.poll() is not None:
                    raise RuntimeErrorWithCode("runtime exited during startup", 3)
                try:
                    if request(port, "GET", "/health", key)[0] == 200:
                        break
                except (OSError, TimeoutError):
                    pass
                time.sleep(0.5)
            else:
                raise RuntimeErrorWithCode("runtime did not become healthy", 3)
            fixed_not_found_body: bytes | None = None
            for method, path in ROUTES + tuple(("GET", path) for path in WEB_UI_PATHS):
                without, body = request(port, method, path)
                try:
                    with_key, _ = request(port, method, path, key)
                except (OSError, TimeoutError):
                    with_key = None
                ui_path = path in WEB_UI_PATHS
                exempt = (method, path) in EXEMPT
                fixed_not_found = (ui_path and without == 404 and with_key == 404
                                   and _fixed_not_found(body))
                if fixed_not_found:
                    if fixed_not_found_body is None:
                        fixed_not_found_body = body
                    fixed_not_found = body == fixed_not_found_body
                row = {"method": method, "path": path, "without_key": without,
                       "with_key": with_key,
                       "classification": ("fixed_not_found" if fixed_not_found else
                                          "exempt" if exempt else "protected")}
                if ui_path:
                    row["body"] = (body.decode("utf-8") if fixed_not_found
                                   else "<unexpected body omitted>")
                    row["without_key_body"] = row["body"]
                    row["without_key_body_length"] = len(body)
                    record["web_ui_paths"].append(dict(row))
                if exempt:
                    row["no_sensitive_data"] = _check_exempt_body(path, body, model, alias)
                    if without != 200 or with_key != 200 or not row["no_sensitive_data"]:
                        record["unexpected_open_routes"].append({"method": method, "path": path})
                elif fixed_not_found:
                    pass
                elif without != 401:
                    record["unexpected_open_routes"].append({"method": method, "path": path,
                                                             "without_key": without})
                record["routes"].append(row)
                options_without, options_body = request(port, "OPTIONS", path)
                options_with, options_body_with = request(port, "OPTIONS", path, key)
                options = {"method": "OPTIONS", "path": path, "companion_method": method,
                           "companion_without_key": without,
                           "without_key": options_without,
                           "without_key_body_length": len(options_body),
                           "with_key": options_with,
                           "with_key_body_length": len(options_body_with),
                           "classification": "exempt" if ui_path else "cors_preflight"}
                record["options_probes"].append(options)
                if options_body:
                    record["unexpected_open_routes"].append({"method": "OPTIONS", "path": path,
                                                             "without_key_body_length": len(options_body)})
            record["security_passed"] = not record["unexpected_open_routes"]
            if record["security_passed"]:
                props_status, props_body = request(port, "GET", "/props", key)
                if props_status != 200:
                    raise RuntimeErrorWithCode("keyed properties endpoint unavailable", 4)
                props = json.loads(props_body)
                settings = {
                    "context_size": props["default_generation_settings"]["n_ctx"],
                    "parallel_slots": props["total_slots"],
                    "model_alias": props["model_alias"],
                    "ui": props["ui"],
                }
                expected = {"context_size": int(protocol["runtime"]["context_size"]),
                            "parallel_slots": int(protocol["runtime"]["parallel_slots"]),
                            "model_alias": alias, "ui": False}
                record["server_parameter_equivalence"] = {
                    "observed": settings, "expected": expected, "match": settings == expected,
                }
                if settings != expected or props.get("model_path") != str(model):
                    raise RuntimeErrorWithCode("server settings differ from protocol", 4)
                record.update(_fixture_checks(port, key, protocol))
                if not record["parameter_equivalence"]["match"]:
                    raise RuntimeErrorWithCode("server parameters differ from protocol", 4)
                if not record["raw_capture_fidelity"]["match"]:
                    raise RuntimeErrorWithCode("raw capture differs from streamed content", 4)
            record["status"] = "passed" if record["security_passed"] else "failed"
        except Exception:
            record["status"] = "failed"
            raise
        finally:
            process.terminate()
            try:
                process.wait(timeout=10)
            except subprocess.TimeoutExpired:
                process.kill()
                process.wait(timeout=10)
            restore_cleanup_signals(previous_signals)
            record["cleanup"] = process.poll() is not None
            _verification_key_check(key, output, record, "verify-runtime", invocation)
            key = environment = ""  # Discarded only after its outputs were checked.
    finally:
        guard.release()
    if not record.get("security_passed"):
        raise RuntimeErrorWithCode("runtime security verification failed", 4)
    return output


def verify_artifact(protocol_path: Path) -> Path:
    protocol, protocol_sha = read_protocol(protocol_path)
    server, model = pinned_paths(protocol)
    alias = model_adapters.from_protocol(protocol).alias
    expected_sha = protocol["model"]["artifact"]["sha256"]
    actual_sha = sha256_file(model)
    if actual_sha != expected_sha:
        raise RuntimeErrorWithCode("model artifact SHA-256 mismatch", 2)
    template_sha = verify_chat_template(protocol, model)
    verify_conversion_record(protocol, model, actual_sha, template_sha)
    output = runs_root() / "_verification" / protocol_sha / "artifact-verification.json"
    # Before any child, admission read or overwrite: see VerificationGuard.
    guard = VerificationGuard(output.parent, "verify-artifact")
    try:
        version = subprocess.run([str(server), "--version"], capture_output=True,
                                 text=True, timeout=15, check=False, env=llama_environment())
        if version.returncode or COMMIT[:9] not in version.stdout + version.stderr:
            raise RuntimeErrorWithCode("runtime build mismatch", 2)
        with socket.socket() as reservation:
            reservation.bind(("127.0.0.1", 0))
            port = reservation.getsockname()[1]
        key = secrets.token_urlsafe(32)
        environment = llama_environment(key)
        arguments = server_arguments(server, model, port, protocol)
        record: dict[str, Any] = {
            "verification_version": VERIFICATION_VERSION, "protocol_sha256": protocol_sha,
            "model_artifact_sha256": actual_sha, "runtime_build": BUILD,
            "runtime_commit": COMMIT, "model_alias": alias,
            "chat_template_sha256": template_sha, "status": "incomplete",
        }
        invocation = guard.open()
        process = subprocess.Popen(arguments, env=environment, stdin=subprocess.DEVNULL,
                                   stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
        previous_signals = install_cleanup_signals()
        try:
            deadline = time.monotonic() + 120
            while time.monotonic() < deadline:
                if process.poll() is not None:
                    raise RuntimeErrorWithCode("runtime exited during artifact check", 3)
                try:
                    if request(port, "GET", "/health", key)[0] == 200:
                        break
                except (OSError, TimeoutError):
                    pass
                time.sleep(0.5)
            else:
                raise RuntimeErrorWithCode("runtime did not become healthy", 3)
            model_status, model_body = request(port, "GET", "/v1/models")
            if model_status != 200 or not _check_exempt_body("/v1/models", model_body, model, alias):
                raise RuntimeErrorWithCode("model listing did not expose only the alias", 4)
            record.update(_fixture_checks(port, key, protocol))
            record["compatible"] = record["raw_capture_fidelity"]["match"]
            record["status"] = "passed" if record["compatible"] else "failed"
        except Exception:
            record["status"] = "failed"
            raise
        finally:
            process.terminate()
            try:
                process.wait(timeout=10)
            except subprocess.TimeoutExpired:
                process.kill()
                process.wait(timeout=10)
            restore_cleanup_signals(previous_signals)
            record["cleanup"] = process.poll() is not None
            _verification_key_check(key, output, record, "verify-artifact", invocation)
            key = environment = ""  # Discarded only after its outputs were checked.
    finally:
        guard.release()
    if not record.get("compatible"):
        raise RuntimeErrorWithCode("model artifact is not compatible", 4)
    return output
