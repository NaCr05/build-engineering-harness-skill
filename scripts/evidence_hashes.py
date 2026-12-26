#!/usr/bin/env python3
"""Cross-platform canonical hashing for repository evidence and release packages."""

from __future__ import annotations

import hashlib
import json
import stat
from pathlib import Path


TEXT_SUFFIXES = {
    ".cfg",
    ".css",
    ".html",
    ".ini",
    ".js",
    ".json",
    ".md",
    ".ps1",
    ".py",
    ".sh",
    ".toml",
    ".ts",
    ".tsx",
    ".txt",
    ".yaml",
    ".yml",
}
TEXT_NAMES = {".gitattributes", ".gitignore", "LICENSE", "VERSION"}
SKIP_DIRS = {".git", "__pycache__", ".pytest_cache", ".test-runs"}


def is_link(path: Path) -> bool:
    try:
        info = path.lstat()
    except FileNotFoundError:
        return False
    return stat.S_ISLNK(info.st_mode) or bool(
        getattr(info, "st_file_attributes", 0) & stat.FILE_ATTRIBUTE_REPARSE_POINT
    )


def canonical_bytes(path: Path) -> bytes:
    if is_link(path) or not path.is_file():
        raise ValueError(f"Expected a regular file: {path}")
    return canonical_data(path, path.read_bytes())


def canonical_data(path: Path, data: bytes) -> bytes:
    if path.suffix.lower() in TEXT_SUFFIXES or path.name in TEXT_NAMES:
        return data.replace(b"\r\n", b"\n").replace(b"\r", b"\n")
    return data


def sha256_bytes(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


def canonical_file_sha256(path: Path) -> str:
    return sha256_bytes(canonical_bytes(path))


def raw_file_sha256(path: Path) -> str:
    digest = hashlib.sha256()
    with path.open("rb") as stream:
        for chunk in iter(lambda: stream.read(1024 * 1024), b""):
            digest.update(chunk)
    return digest.hexdigest()


def iter_tree_files(root: Path) -> list[Path]:
    if is_link(root) or not root.is_dir():
        raise ValueError(f"Tree root must be a real directory: {root}")
    files: list[Path] = []
    directories = [root]
    while directories:
        for path in directories.pop().iterdir():
            relative = path.relative_to(root)
            if is_link(path):
                raise ValueError(f"Tree contains a symbolic link or junction: {relative}")
            mode = path.lstat().st_mode
            if stat.S_ISREG(mode):
                files.append(path)
            elif stat.S_ISDIR(mode):
                if path.name not in SKIP_DIRS:
                    directories.append(path)
            else:
                raise ValueError(f"Tree contains an unsupported special file: {relative}")

    return sorted(files, key=lambda path: path.relative_to(root).as_posix())


def tree_records(root: Path) -> list[dict[str, str | int]]:
    records: list[dict[str, str | int]] = []
    for path in iter_tree_files(root):
        data = canonical_bytes(path)
        records.append(
            {
                "path": path.relative_to(root).as_posix(),
                "sha256": sha256_bytes(data),
                "size": len(data),
            }
        )
    return records


def canonical_tree_sha256(root: Path) -> str:
    if not root.is_dir():
        raise ValueError(f"Tree root is not a directory: {root}")
    return tree_digest(tree_records(root))


def tree_digest(records: list[dict[str, str | int]]) -> str:
    digest = hashlib.sha256(b"build-engineering-harness-tree-v1\0")
    for record in sorted(records, key=lambda row: str(row["path"])):
        digest.update(str(record["path"]).encode("utf-8"))
        digest.update(b"\0")
        digest.update(str(record["size"]).encode("ascii"))
        digest.update(b"\0")
        digest.update(str(record["sha256"]).encode("ascii"))
        digest.update(b"\n")
    return digest.hexdigest()


def named_digest_sha256(domain: str, values: dict[str, str]) -> str:
    """Hash a named set of digests with an explicit domain separator."""
    payload = {
        "domain": domain,
        "values": {key: values[key] for key in sorted(values)},
    }
    encoded = json.dumps(
        payload, ensure_ascii=False, sort_keys=True, separators=(",", ":")
    ).encode("utf-8")
    return sha256_bytes(encoded)
