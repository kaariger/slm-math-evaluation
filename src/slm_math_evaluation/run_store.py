"""Integrity-checked readers for immutable evaluation run directories."""

from __future__ import annotations

import json
import os
from dataclasses import dataclass
from pathlib import Path
from typing import Any

import yaml

from .data import DataError, read_json, runs_root, sha256_bytes


# An explicit evidence hold (R-02). A key check that ends in a match or is
# incomplete places it on the directories whose evidence it could not clear.
# The held bytes stay intact; every evidence reader below refuses them with
# the security exit 4 until the maintainer disposes of the hold.
HOLD_FILE = "evidence-hold.json"


def place_hold(directory: Path, hold: dict[str, Any]) -> None:
    """Add one hold entry; it names only outcomes and safe locations."""
    path = directory / HOLD_FILE
    try:
        document = json.loads(path.read_bytes())
        holds = document["holds"] if isinstance(document, dict) else []
        if not isinstance(holds, list):
            holds = []
    except (OSError, ValueError, KeyError):
        holds = []
    holds.append(hold)
    directory.mkdir(parents=True, exist_ok=True)
    temporary = directory / f".{HOLD_FILE}.partial"
    with temporary.open("wb") as stream:
        stream.write(json.dumps({"hold_version": "1", "holds": holds}, indent=2,
                                sort_keys=True).encode("ascii") + b"\n")
        stream.flush()
        os.fsync(stream.fileno())
    temporary.replace(path)


def held(directory: Path) -> list[str] | None:
    """The outcomes holding a directory; any hold file, readable or not, holds it."""
    path = directory / HOLD_FILE
    if not path.exists() and not path.is_symlink():
        return None
    try:
        holds = json.loads(path.read_bytes())["holds"]
        outcomes = sorted({str(entry.get("outcome")) for entry in holds})
    except (OSError, ValueError, KeyError, TypeError, AttributeError):
        outcomes = ["unreadable hold"]
    return outcomes or ["unknown"]


def check_hold(directory: Path, what: str) -> None:
    outcomes = held(directory)
    if outcomes is not None:
        raise DataError(f"{what} is under an evidence hold after a runtime key check "
                        f"({', '.join(outcomes)}); maintainer disposition required", 4)


@dataclass(frozen=True)
class StoredRun:
    directory: Path
    metadata: dict[str, Any]
    protocol: dict[str, Any]
    manifest: dict[str, Any]
    items: list[dict[str, Any]]
    # The run-start byte copy of a §5.2 subset, bound by ``run.json`` ``subset_sha256``.
    subset: dict[str, Any] | None = None


def load_run(run_id: str) -> StoredRun:
    if not run_id or run_id != Path(run_id).name or run_id in (".", "..") or run_id.startswith("_"):
        raise DataError("invalid run ID", 3)
    directory = runs_root() / run_id
    if not directory.is_dir():
        raise DataError(f"run missing: {run_id}", 3)
    check_hold(directory, "run")
    metadata = read_json(directory / "run.json")
    if not isinstance(metadata, dict) or metadata.get("run_id") != run_id:
        raise DataError("run identity mismatch", 2)
    copies = []
    for name, key in (("protocol.yaml", "protocol_sha256"), ("manifest.json", "manifest_sha256")):
        try:
            content = (directory / name).read_bytes()
        except FileNotFoundError as error:
            raise DataError(f"run copy missing: {name}", 3) from error
        if sha256_bytes(content) != metadata.get(key):
            raise DataError(f"run copy SHA-256 mismatch: {name}", 2)
        copies.append(content)
    try:
        protocol = yaml.safe_load(copies[0])
        manifest = json.loads(copies[1])
    except (yaml.YAMLError, ValueError) as error:
        raise DataError(f"invalid run copy: {error}", 2) from error
    if not isinstance(protocol, dict) or not isinstance(manifest, dict):
        raise DataError("invalid run copy shape", 2)
    subset = None
    if metadata.get("subset_sha256") is not None:
        try:
            content = (directory / "subset.json").read_bytes()
        except FileNotFoundError as error:
            raise DataError("run copy missing: subset.json", 3) from error
        if sha256_bytes(content) != metadata["subset_sha256"]:
            raise DataError("run copy SHA-256 mismatch: subset.json", 2)
        try:
            subset = json.loads(content)
        except ValueError as error:
            raise DataError(f"invalid run copy: {error}", 2) from error
    items = []
    try:
        with (directory / "items.jsonl").open(encoding="utf-8") as stream:
            for number, line in enumerate(stream, 1):
                row = json.loads(line)
                if not isinstance(row, dict):
                    raise ValueError("record is not an object")
                for field, hash_field in (("raw_output", "raw_output_sha256"),
                                          ("reference_answer", "reference_sha256")):
                    value = row.get(field)
                    if not isinstance(value, str) or sha256_bytes(value.encode("utf-8")) != row.get(hash_field):
                        raise DataError(f"{hash_field} mismatch at item line {number}", 2)
                items.append(row)
    except FileNotFoundError as error:
        raise DataError("items.jsonl missing", 3) from error
    except (UnicodeError, ValueError) as error:
        raise DataError(f"malformed items.jsonl: {error}", 2) from error
    pairs = [(row.get("item_id"), row.get("sample_index")) for row in items]
    if len(set(pairs)) != len(pairs):
        raise DataError("duplicate item/sample pair", 2)
    return StoredRun(directory, metadata, protocol, manifest, items, subset)


def write_text(path: Path, content: str) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(content, encoding="utf-8")
