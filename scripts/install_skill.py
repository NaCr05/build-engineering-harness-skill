#!/usr/bin/env python3
"""Safely install or upgrade Build Engineering Harness from verified release assets."""

from __future__ import annotations

import argparse
import hashlib
import json
import os
import re
import shutil
import stat
import subprocess
import sys
import tempfile
import unicodedata
import uuid
import zipfile
from contextlib import contextmanager
from pathlib import Path, PurePosixPath


SKILL_NAME = "build-engineering-harness"
DEFAULT_REPOSITORY = "NaCr05/build-engineering-harness-skill"
VERSION_PATTERN = re.compile(r"v?[0-9]+\.[0-9]+\.[0-9]+(?:-[0-9A-Za-z.-]+)?")
SHA256_PATTERN = re.compile(r"[0-9a-f]{64}")
INSTALLER_FILES = {"install_skill.py", "install.ps1", "install.sh"}
WINDOWS_RESERVED_NAMES = {
    "CON",
    "PRN",
    "AUX",
    "NUL",
    *(f"COM{number}" for number in range(1, 10)),
    *(f"LPT{number}" for number in range(1, 10)),
}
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


class InstallError(RuntimeError):
    """An installation input or filesystem operation failed safely."""


def is_link(path: Path) -> bool:
    try:
        info = path.lstat()
    except FileNotFoundError:
        return False
    # Path.is_junction is unavailable on Python 3.10 and 3.11.
    return stat.S_ISLNK(info.st_mode) or bool(
        getattr(info, "st_file_attributes", 0) & stat.FILE_ATTRIBUTE_REPARSE_POINT
    )


def plain_file(path: Path) -> bool:
    return not is_link(path) and path.is_file()


def unique_fields(pairs: list[tuple[str, object]]) -> dict:
    result = {}
    for name, value in pairs:
        if name in result:
            raise InstallError(f"Duplicate manifest field: {name}")
        result[name] = value
    return result


def raw_file_sha256(path: Path) -> str:
    digest = hashlib.sha256()
    with path.open("rb") as stream:
        for chunk in iter(lambda: stream.read(1024 * 1024), b""):
            digest.update(chunk)
    return digest.hexdigest()


def canonical_bytes(path: Path) -> bytes:
    data = path.read_bytes()
    if path.suffix.lower() in TEXT_SUFFIXES or path.name in TEXT_NAMES:
        return data.replace(b"\r\n", b"\n").replace(b"\r", b"\n")
    return data


def canonical_file_sha256(path: Path) -> str:
    return hashlib.sha256(canonical_bytes(path)).hexdigest()


def canonical_tree_sha256(root: Path) -> str:
    digest = hashlib.sha256(b"build-engineering-harness-tree-v1\0")
    files = sorted(
        (path for path in root.rglob("*") if path.is_file()),
        key=lambda path: path.relative_to(root).as_posix(),
    )
    for path in files:
        relative = path.relative_to(root).as_posix()
        data = canonical_bytes(path)
        digest.update(relative.encode("utf-8"))
        digest.update(b"\0")
        digest.update(str(len(data)).encode("ascii"))
        digest.update(b"\0")
        digest.update(hashlib.sha256(data).hexdigest().encode("ascii"))
        digest.update(b"\n")
    return digest.hexdigest()


def load_manifest(asset_dir: Path, version: str | None) -> tuple[Path, dict]:
    if version is not None:
        if not VERSION_PATTERN.fullmatch(version):
            raise InstallError("Requested version is invalid.")
        normalized = version.removeprefix("v")
        manifest_path = asset_dir / f"{SKILL_NAME}-v{normalized}.manifest.json"
        candidates = [manifest_path] if manifest_path.is_file() else []
    else:
        candidates = sorted(asset_dir.glob(f"{SKILL_NAME}-v*.manifest.json"))
    if len(candidates) != 1:
        raise InstallError(
            "Expected exactly one matching release manifest in the asset directory."
        )
    manifest_path = candidates[0]
    if not plain_file(manifest_path):
        raise InstallError("Release manifest must be a regular file.")
    try:
        manifest = json.loads(
            manifest_path.read_text(encoding="utf-8"), object_pairs_hook=unique_fields
        )
    except (OSError, UnicodeDecodeError, json.JSONDecodeError) as exc:
        raise InstallError(f"Release manifest is unreadable: {exc}") from exc
    if not isinstance(manifest, dict):
        raise InstallError("Release manifest root must be an object.")
    return manifest_path, manifest


def validate_manifest(manifest: dict, requested_version: str | None) -> None:
    if type(manifest.get("schema_version")) is not int or manifest["schema_version"] != 2:
        raise InstallError("Release manifest must use schema version 2.")
    if manifest.get("name") != SKILL_NAME:
        raise InstallError("Release manifest names an unexpected Skill.")
    version = manifest.get("version")
    if not isinstance(version, str) or version.startswith("v") or not VERSION_PATTERN.fullmatch(version):
        raise InstallError("Release manifest contains an invalid version.")
    if requested_version and version != requested_version.removeprefix("v"):
        raise InstallError("Release manifest version does not match the requested version.")

    commit = manifest.get("source_commit")
    if not isinstance(commit, str) or not re.fullmatch(r"[0-9a-f]{40}", commit):
        raise InstallError("Release manifest needs a full source commit.")
    archive = manifest.get("archive")
    package = manifest.get("package")
    installers = manifest.get("installers")
    if not isinstance(archive, dict) or set(archive) != {"file", "sha256", "size"}:
        raise InstallError("Release manifest archive record is incomplete.")
    validate_file_record(
        {"path": archive["file"], "sha256": archive["sha256"], "size": archive["size"]},
        expected_path=f"{SKILL_NAME}-v{version}.zip",
    )
    if not isinstance(package, dict) or set(package) != {
        "root",
        "tree_sha256",
        "file_count",
        "files",
    }:
        raise InstallError("Release manifest package record is incomplete.")
    if (
        type(package["file_count"]) is not int
        or not isinstance(package["files"], list)
        or not package["files"]
        or len(package["files"]) != package["file_count"]
    ):
        raise InstallError("Release manifest package file count is invalid.")
    if package.get("root") != SKILL_NAME:
        raise InstallError("Release manifest package root is unexpected.")
    if not isinstance(package.get("tree_sha256"), str) or not SHA256_PATTERN.fullmatch(
        package["tree_sha256"]
    ):
        raise InstallError("Release manifest package tree hash is invalid.")
    if not isinstance(installers, list) or len(installers) != len(INSTALLER_FILES):
        raise InstallError("Release manifest must describe all installer assets.")


def validate_file_record(record: object, *, expected_path: str | None = None) -> dict:
    if not isinstance(record, dict) or set(record) != {"path", "sha256", "size"}:
        raise InstallError("Manifest file record is malformed.")
    path = record.get("path")
    digest = record.get("sha256")
    size = record.get("size")
    if not isinstance(path, str) or not path or "\\" in path:
        raise InstallError("Manifest file path is invalid.")
    pure = PurePosixPath(path)
    if pure.is_absolute() or not pure.parts or ".." in pure.parts or pure.as_posix() != path:
        raise InstallError("Manifest file path is unsafe.")
    for part in pure.parts:
        base_name = part.split(".", 1)[0].upper()
        if (
            any(ord(char) < 32 or char in '<>:"|?*' for char in part)
            or part.endswith((" ", "."))
            or base_name in WINDOWS_RESERVED_NAMES
        ):
            raise InstallError("Manifest file path is not cross-platform safe.")
    if expected_path is not None and path != expected_path:
        raise InstallError("Manifest file path does not match its expected location.")
    if not isinstance(digest, str) or not SHA256_PATTERN.fullmatch(digest):
        raise InstallError("Manifest file hash is invalid.")
    if type(size) is not int or size < 0:
        raise InstallError("Manifest file size is invalid.")
    return record


def verify_installer_assets(asset_dir: Path, manifest: dict) -> None:
    records: dict[str, dict] = {}
    for raw_record in manifest["installers"]:
        record = validate_file_record(raw_record)
        name = str(record["path"])
        if name in records:
            raise InstallError("Release manifest repeats an installer asset.")
        records[name] = record
    if set(records) != INSTALLER_FILES:
        raise InstallError("Release manifest installer set is unexpected.")
    for name, record in records.items():
        path = asset_dir / name
        if not plain_file(path):
            raise InstallError(f"Required installer asset is missing: {name}")
        if path.stat().st_size != record["size"]:
            raise InstallError(f"Installer size mismatch: {name}")
        if canonical_file_sha256(path) != record["sha256"]:
            raise InstallError(f"Installer hash mismatch: {name}")


def verify_archive_assets(asset_dir: Path, manifest: dict) -> Path:
    archive_record = manifest["archive"]
    archive_name = archive_record.get("file")
    if not isinstance(archive_name, str) or Path(archive_name).name != archive_name:
        raise InstallError("Release manifest archive filename is unsafe.")
    archive_path = asset_dir / archive_name
    if not plain_file(archive_path):
        raise InstallError(f"Release archive is missing: {archive_name}")
    if archive_path.stat().st_size != archive_record.get("size"):
        raise InstallError("Release archive size does not match its manifest.")
    archive_hash = raw_file_sha256(archive_path)
    if archive_hash != archive_record.get("sha256"):
        raise InstallError("Release archive hash does not match its manifest.")

    checksum_path = asset_dir / f"{archive_name}.sha256"
    if not plain_file(checksum_path):
        raise InstallError("Release checksum file is missing.")
    try:
        checksum_fields = checksum_path.read_text(encoding="utf-8").strip().split()
    except UnicodeDecodeError as exc:
        raise InstallError("Release checksum file is unreadable.") from exc
    if checksum_fields != [archive_hash, archive_name]:
        raise InstallError("Release checksum file does not match the verified archive.")
    return archive_path


def validated_archive_members(
    archive: zipfile.ZipFile, manifest: dict
) -> list[tuple[zipfile.ZipInfo, dict]]:
    records: dict[str, dict] = {}
    identities: set[str] = set()
    for raw_record in manifest["package"]["files"]:
        record = validate_file_record(raw_record)
        package_path = f"{SKILL_NAME}/{record['path']}"
        identity = unicodedata.normalize("NFC", package_path).casefold()
        if identity in identities:
            raise InstallError("Release manifest repeats a package path.")
        identities.add(identity)
        records[package_path] = record
    if f"{SKILL_NAME}/SKILL.md" not in records:
        raise InstallError("Release package is missing SKILL.md.")
    for identity in identities:
        if any(str(parent) in identities for parent in PurePosixPath(identity).parents):
            raise InstallError("Release package mixes file and directory paths.")
    if manifest["package"].get("file_count") != len(records) or not records:
        raise InstallError("Release manifest package file count is invalid.")

    members = archive.infolist()
    names = [member.filename for member in members]
    if len(names) != len(set(names)):
        raise InstallError("Release archive contains duplicate paths.")
    if set(names) != set(records):
        raise InstallError("Release archive layout does not match its manifest.")

    validated: list[tuple[zipfile.ZipInfo, dict]] = []
    for member in members:
        if member.orig_filename != member.filename or member.is_dir() or "\\" in member.filename:
            raise InstallError("Release archive contains an unsafe path.")
        pure = PurePosixPath(member.filename)
        if pure.is_absolute() or ".." in pure.parts or "." in pure.parts:
            raise InstallError("Release archive contains an unsafe path.")
        mode = member.external_attr >> 16
        if stat.S_ISLNK(mode) or (mode and not stat.S_ISREG(mode)):
            raise InstallError("Release archive contains a link or special file.")
        record = records[member.filename]
        if member.file_size != record["size"]:
            raise InstallError("Release archive member size does not match its manifest.")
        validated.append((member, record))
    return validated


def extract_verified_archive(archive_path: Path, manifest: dict, staging: Path) -> Path:
    staging.mkdir(parents=False, exist_ok=False)
    try:
        with zipfile.ZipFile(archive_path) as archive:
            members = validated_archive_members(archive, manifest)
            for member, record in members:
                destination = staging.joinpath(*PurePosixPath(member.filename).parts)
                destination.parent.mkdir(parents=True, exist_ok=True)
                digest = hashlib.sha256()
                with archive.open(member) as source, destination.open("xb") as output:
                    for chunk in iter(lambda: source.read(64 * 1024), b""):
                        digest.update(chunk)
                        output.write(chunk)
                if digest.hexdigest() != record["sha256"]:
                    raise InstallError(
                        f"Release archive member hash mismatch: {member.filename}"
                    )
        package_root = staging / SKILL_NAME
        if not package_root.is_dir():
            raise InstallError("Verified archive did not produce the expected package root.")
        if canonical_tree_sha256(package_root) != manifest["package"]["tree_sha256"]:
            raise InstallError("Extracted package tree hash does not match its manifest.")
        return package_root
    except Exception:
        shutil.rmtree(staging, ignore_errors=True)
        raise


def resolve_codex_home(value: str | None) -> Path:
    if value:
        return Path(value).expanduser().resolve()
    configured = os.environ.get("CODEX_HOME")
    return Path(configured).expanduser().resolve() if configured else Path.home() / ".codex"


def download_release_assets(repository: str, version: str, destination: Path) -> None:
    if not VERSION_PATTERN.fullmatch(version):
        raise InstallError("Requested version is invalid.")
    tag = version if version.startswith("v") else f"v{version}"
    normalized = tag.removeprefix("v")
    patterns = [
        f"{SKILL_NAME}-v{normalized}.zip",
        f"{SKILL_NAME}-v{normalized}.zip.sha256",
        f"{SKILL_NAME}-v{normalized}.manifest.json",
        *sorted(INSTALLER_FILES),
    ]
    command = ["gh", "release", "download", tag, "--repo", repository, "--dir", str(destination)]
    for pattern in patterns:
        command.extend(["--pattern", pattern])
    operation = "download"
    try:
        subprocess.run(command, check=True)
        operation = "attestation verification"
        for name in patterns:
            asset = destination / name
            if not plain_file(asset):
                raise InstallError(f"Downloaded release is missing a regular asset: {name}")
            subprocess.run([
                "gh", "attestation", "verify", str(asset), "--repo", repository,
                "--source-ref", f"refs/tags/{tag}", "--signer-workflow",
                f"{repository}/.github/workflows/validate.yml",
            ], check=True)
    except FileNotFoundError as exc:
        raise InstallError("GitHub CLI is required for release downloads.") from exc
    except subprocess.CalledProcessError as exc:
        raise InstallError(
            f"GitHub Release {operation} failed with exit code {exc.returncode}."
        ) from exc


def validate_destination(skills_dir: Path, target: Path) -> None:
    for path in (skills_dir, target):
        if is_link(path) or (path.exists() and not path.is_dir()):
            raise InstallError(f"The installation path must be a real directory: {path}")


def already_installed(target: Path, manifest: dict) -> bool:
    """Compare exact installed bytes. A local change always warrants a real backup."""
    if not target.is_dir():
        return False
    expected = {record["path"]: record for record in manifest["package"]["files"]}
    pending = [target]
    matches = True
    while pending:
        for entry in pending.pop().iterdir():
            if is_link(entry):
                raise InstallError("Existing Skill contains a link or junction.")
            if entry.is_dir():
                pending.append(entry)
                continue
            if not entry.is_file():
                raise InstallError("Existing Skill contains a special file.")
            record = expected.pop(entry.relative_to(target).as_posix(), None)
            if (record is None or entry.stat().st_size != record["size"]
                    or raw_file_sha256(entry) != record["sha256"]):
                matches = False
    return matches and not expected


@contextmanager
def install_lock(skills_dir: Path):
    guard = skills_dir / ".beh-install.lock"
    try:
        guard.mkdir(mode=0o700)
    except FileExistsError as exc:
        raise InstallError(f"Installation already in progress. Inspect {guard} before retrying.") from exc
    try:
        yield
    finally:
        guard.rmdir()


def install_from_assets(
    asset_dir: Path,
    codex_home: Path,
    *,
    version: str | None = None,
    dry_run: bool = False,
    fail_after_backup: bool = False,
) -> dict[str, str | None]:
    if is_link(asset_dir):
        raise InstallError("The asset directory must not be a link or junction.")
    asset_dir = asset_dir.resolve()
    manifest_path, manifest = load_manifest(asset_dir, version)
    validate_manifest(manifest, version)
    if manifest_path.name != f"{SKILL_NAME}-v{manifest['version']}.manifest.json":
        raise InstallError("Release manifest filename does not match its version.")
    verify_installer_assets(asset_dir, manifest)
    archive_path = verify_archive_assets(asset_dir, manifest)

    skills_dir = codex_home.resolve() / "skills"
    target = skills_dir / SKILL_NAME
    validate_destination(skills_dir, target)
    result = {
        "version": str(manifest["version"]),
        "manifest": str(manifest_path),
        "target": str(target),
        "backup": None,
        "mode": "dry-run",
    }
    if dry_run:
        with tempfile.TemporaryDirectory() as directory:
            extract_verified_archive(archive_path, manifest, Path(directory) / "stage")
            already_installed(target, manifest)
        return result

    skills_dir.mkdir(parents=True, exist_ok=True)
    with install_lock(skills_dir):
        validate_destination(skills_dir, target)
        with tempfile.TemporaryDirectory(prefix=".beh-stage-", dir=skills_dir) as staging:
            package = extract_verified_archive(archive_path, manifest, Path(staging) / "package")
            if already_installed(target, manifest):
                result["mode"] = "unchanged"
                return result
            backup = None
            if target.exists():
                backup = skills_dir / f".beh-backup-{uuid.uuid4().hex}"
                os.replace(target, backup)
            try:
                if fail_after_backup:
                    raise InstallError("Injected post-backup failure.")
                if target.exists() or is_link(target):
                    raise InstallError("An unexpected installation appeared at the target.")
                os.replace(package, target)
            except BaseException as exc:
                if backup is not None:
                    # Never remove something that appeared while this installation was running.
                    if target.exists() or is_link(target):
                        raise InstallError(f"Target occupied. Previous installation is at backup {backup}") from exc
                    try:
                        os.replace(backup, target)
                    except OSError as rollback:
                        raise InstallError(f"Rollback failed. Restore the backup at {backup}") from rollback
                if isinstance(exc, OSError):
                    raise InstallError(f"Installation failed: {exc}") from exc
                raise
            result.update(mode="installed", backup=str(backup) if backup else None)
            return result


def parse_args() -> argparse.Namespace:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--version", help="Pinned release version, for example v0.3.2-beta.")
    parser.add_argument("--repo", default=DEFAULT_REPOSITORY, help="GitHub owner/repository.")
    parser.add_argument("--asset-dir", type=Path, help="Use local assets whose origin you already verified.")
    parser.add_argument("--codex-home", help="Override CODEX_HOME for the installation target.")
    parser.add_argument("--dry-run", action="store_true", help="Verify and show the plan without installing.")
    return parser.parse_args()


def main() -> int:
    args = parse_args()
    try:
        if args.asset_dir:
            result = install_from_assets(
                args.asset_dir,
                resolve_codex_home(args.codex_home),
                version=args.version,
                dry_run=args.dry_run,
            )
        else:
            if not args.version:
                raise InstallError("--version is required when downloading a release.")
            with tempfile.TemporaryDirectory() as directory:
                asset_dir = Path(directory)
                download_release_assets(args.repo, args.version, asset_dir)
                result = install_from_assets(
                    asset_dir,
                    resolve_codex_home(args.codex_home),
                    version=args.version,
                    dry_run=args.dry_run,
                )
        print(f"Mode: {result['mode']}")
        print(f"Version: {result['version']}")
        print(f"Target: {result['target']}")
        if result["backup"]:
            print(f"Previous installation backup: {result['backup']}")
        if result["mode"] == "installed":
            print("Start a new Codex task to reload the Skill catalog.")
        return 0
    except (OSError, zipfile.BadZipFile, RuntimeError, ValueError) as exc:
        print(f"ERROR: {exc}", file=sys.stderr)
        return 1


if __name__ == "__main__":
    raise SystemExit(main())
