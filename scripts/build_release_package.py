#!/usr/bin/env python3
"""Build a deterministic, versioned Skill archive and provenance manifest."""

from __future__ import annotations

import argparse
import json
import os
import re
import subprocess
import tempfile
import zipfile
from pathlib import Path

from evidence_hashes import (
    canonical_bytes,
    canonical_file_sha256,
    canonical_tree_sha256,
    is_link,
    raw_file_sha256,
    tree_records,
)


SKILL_NAME = "build-engineering-harness"
VERSION_PATTERN = re.compile(r"[0-9]+\.[0-9]+\.[0-9]+(?:-[0-9A-Za-z.-]+)?")
ZIP_TIMESTAMP = (1980, 1, 1, 0, 0, 0)
PACKAGE_INPUTS = ("VERSION", f"skill/{SKILL_NAME}")
INSTALLER_INPUTS = (
    "scripts/install_skill.py",
    "scripts/install.ps1",
    "scripts/install.sh",
)
PACKAGE_INPUTS += INSTALLER_INPUTS


def read_version(root: Path) -> str:
    version = canonical_bytes(root / "VERSION").decode("utf-8").strip()
    if not VERSION_PATTERN.fullmatch(version):
        raise ValueError(f"Invalid VERSION value: {version!r}")
    return version


def git_commit(root: Path) -> str:
    result = subprocess.run(
        ["git", "-C", str(root), "rev-parse", "HEAD"],
        check=True,
        capture_output=True,
        text=True,
    )
    commit = result.stdout.strip().lower()
    if not re.fullmatch(r"[0-9a-f]{40}", commit):
        raise ValueError("Git did not return a full commit SHA.")
    return commit


def validate_source_commit(root: Path, source_commit: str) -> None:
    if not (root / ".git").exists():
        raise ValueError("Source-commit verification requires a Git checkout.")

    commit_exists = subprocess.run(
        ["git", "-C", str(root), "cat-file", "-e", f"{source_commit}^{{commit}}"],
        check=False,
        capture_output=True,
        text=True,
    )
    if commit_exists.returncode != 0:
        raise ValueError(f"source_commit does not identify a local commit: {source_commit}")

    is_ancestor = subprocess.run(
        ["git", "-C", str(root), "merge-base", "--is-ancestor", source_commit, "HEAD"],
        check=False,
        capture_output=True,
        text=True,
    )
    if is_ancestor.returncode != 0:
        raise ValueError("source_commit must be HEAD or an ancestor of HEAD.")

    differs = subprocess.run(
        ["git", "-C", str(root), "diff", "--quiet", source_commit, "--", *PACKAGE_INPUTS],
        check=False,
        capture_output=True,
        text=True,
    )
    if differs.returncode == 1:
        raise ValueError("Package inputs do not match source_commit.")
    if differs.returncode != 0:
        raise ValueError("Git could not compare package inputs with source_commit.")

    untracked = subprocess.run(
        [
            "git",
            "-C",
            str(root),
            "status",
            "--porcelain=v1",
            "--untracked-files=all",
            "--",
            *PACKAGE_INPUTS,
        ],
        check=True,
        capture_output=True,
        text=True,
    )
    if untracked.stdout.strip():
        raise ValueError("Package inputs contain uncommitted changes.")


def expected_artifact_names(root: Path) -> set[str]:
    base = f"{SKILL_NAME}-v{read_version(root)}"
    return {
        f"{base}.zip", f"{base}.zip.sha256", f"{base}.manifest.json",
        *(Path(name).name for name in INSTALLER_INPUTS),
    }


def check_asset_dir(root: Path, directory: Path, *, allow_empty: bool = False) -> None:
    if is_link(directory) or not directory.is_dir():
        raise ValueError(f"Release output must be a real directory: {directory}")
    entries = list(directory.iterdir())
    if not entries and allow_empty:
        return
    if ({entry.name for entry in entries} != expected_artifact_names(root)
            or any(is_link(entry) or not entry.is_file() for entry in entries)):
        raise ValueError(f"Unexpected release files or links in {directory}")


def build_release_artifacts(
    root: Path,
    output_dir: Path,
    source_commit: str,
    *,
    verify_source: bool = True,
) -> dict:
    root = root.resolve()
    if is_link(output_dir):
        raise ValueError("Release output must not be a link or junction.")
    output_dir = output_dir.resolve()
    if not re.fullmatch(r"[0-9a-f]{40}", source_commit):
        raise ValueError("source_commit must be a full lowercase commit SHA.")
    if verify_source:
        validate_source_commit(root, source_commit)

    if is_link(root / "skill") or is_link(root / "scripts"):
        raise ValueError("Release input directories must not be links.")
    version = read_version(root)
    skill_root = root / "skill" / SKILL_NAME
    if output_dir == skill_root or skill_root in output_dir.parents:
        raise ValueError("Release output cannot be inside the packaged Skill.")
    records = tree_records(skill_root)
    if not records:
        raise ValueError("Installable Skill package is empty.")

    if verify_source:
        # git status intentionally omits ignored files, but the packager reads the tree.
        tracked = subprocess.check_output([
            "git", "-C", str(root), "ls-tree", "-rz", "--name-only",
            source_commit, "--", f"skill/{SKILL_NAME}",
        ]).decode("utf-8").split("\0")
        if set(filter(None, tracked)) != {f"skill/{SKILL_NAME}/{r['path']}" for r in records}:
            raise ValueError("Packaged files do not match the source commit inventory.")

    output_dir.mkdir(parents=True, exist_ok=True)
    check_asset_dir(root, output_dir, allow_empty=True)
    # Generate all six assets before touching any previous successful build.
    with tempfile.TemporaryDirectory(prefix=".beh-build-", dir=output_dir.parent) as temp:
        staging = Path(temp)
        built = _write_assets(root, staging, source_commit, version, skill_root, records)
        check_asset_dir(root, staging)
        check_asset_dir(root, output_dir, allow_empty=True)
        _publish_assets(staging, output_dir)
        for key in ("archive", "checksum", "manifest"):
            built[key] = output_dir / Path(built[key]).name
        built["installers"] = [output_dir / path.name for path in built["installers"]]
        return built


def _publish_assets(staging: Path, output: Path) -> None:
    # A sibling rename leaves no partially mixed set of old and new assets.
    # Keep the previous directory if either the replacement or rollback fails.
    previous = staging.with_name(staging.name + ".previous")
    if previous.exists() or is_link(previous):
        raise ValueError(f"Backup path is already occupied: {previous}")
    published_names = {asset.name for asset in staging.iterdir()}
    staging.chmod(output.stat().st_mode & 0o777)
    os.replace(output, previous)
    try:
        os.replace(staging, output)
    except BaseException:
        if not output.exists() and not is_link(output):
            try:
                os.replace(previous, output)
            except OSError as exc:
                raise OSError(f"Previous build retained at {previous}") from exc
        else:
            raise OSError(f"Output occupied. Previous build retained at {previous}")
        raise
    # Only the validated, known release names may be removed. A concurrent
    # foreign file prevents rmdir and stays in the backup directory.
    for name in published_names:
        (previous / name).unlink(missing_ok=True)
    previous.rmdir()


def _write_assets(
    root: Path, output_dir: Path, source_commit: str, version: str,
    skill_root: Path, records: list[dict[str, str | int]],
) -> dict:
    base_name = f"{SKILL_NAME}-v{version}"
    archive_path = output_dir / f"{base_name}.zip"
    checksum_path = output_dir / f"{base_name}.zip.sha256"
    manifest_path = output_dir / f"{base_name}.manifest.json"
    installer_paths: list[Path] = []
    installer_records: list[dict[str, str | int]] = []

    for relative in INSTALLER_INPUTS:
        source = root / relative
        if not source.is_file():
            raise ValueError(f"Installer source is missing: {relative}")
        destination = output_dir / source.name
        data = canonical_bytes(source)
        destination.write_bytes(data)
        installer_paths.append(destination)
        installer_records.append(
            {
                "path": destination.name,
                "sha256": canonical_file_sha256(destination),
                "size": len(data),
            }
        )

    with zipfile.ZipFile(
        archive_path,
        "w",
        compression=zipfile.ZIP_DEFLATED,
        compresslevel=9,
    ) as archive:
        for record in records:
            source = skill_root / str(record["path"])
            info = zipfile.ZipInfo(
                f"{SKILL_NAME}/{record['path']}",
                date_time=ZIP_TIMESTAMP,
            )
            info.create_system = 3
            info.compress_type = zipfile.ZIP_DEFLATED
            info.external_attr = 0o100644 << 16
            archive.writestr(info, canonical_bytes(source), compresslevel=9)

    archive_sha256 = raw_file_sha256(archive_path)
    checksum_path.write_text(
        f"{archive_sha256}  {archive_path.name}\n", encoding="utf-8", newline="\n"
    )

    manifest = {
        "schema_version": 2,
        "name": SKILL_NAME,
        "version": version,
        "source_commit": source_commit,
        "archive": {
            "file": archive_path.name,
            "sha256": archive_sha256,
            "size": archive_path.stat().st_size,
        },
        "package": {
            "root": SKILL_NAME,
            "tree_sha256": canonical_tree_sha256(skill_root),
            "file_count": len(records),
            "files": records,
        },
        "installers": installer_records,
    }
    manifest_path.write_text(
        json.dumps(manifest, ensure_ascii=False, indent=2) + "\n",
        encoding="utf-8",
        newline="\n",
    )

    return {
        "version": version,
        "archive": archive_path,
        "archive_sha256": archive_sha256,
        "checksum": checksum_path,
        "checksum_sha256": raw_file_sha256(checksum_path),
        "manifest": manifest_path,
        "manifest_sha256": raw_file_sha256(manifest_path),
        "package_tree_sha256": canonical_tree_sha256(skill_root),
        "installers": installer_paths,
        "installer_hashes": {
            path.name: raw_file_sha256(path) for path in installer_paths
        },
    }


def parse_args() -> argparse.Namespace:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument(
        "--root",
        type=Path,
        default=Path(__file__).resolve().parents[1],
        help="Repository root.",
    )
    parser.add_argument(
        "--output-dir",
        type=Path,
        default=Path("dist"),
        help="Directory for generated release artifacts.",
    )
    parser.add_argument(
        "--source-commit",
        help="Full source commit SHA; defaults to the repository HEAD.",
    )
    return parser.parse_args()


def main() -> int:
    args = parse_args()
    source_commit = (args.source_commit or git_commit(args.root.resolve())).lower()
    artifacts = build_release_artifacts(args.root, args.output_dir, source_commit)
    print(f"Version: {artifacts['version']}")
    print(f"Archive: {artifacts['archive']}")
    print(f"Archive SHA-256: {artifacts['archive_sha256']}")
    print(f"Checksum: {artifacts['checksum']}")
    print(f"Manifest: {artifacts['manifest']}")
    print("Installers:")
    for installer in artifacts["installers"]:
        print(f"  {installer}")
    print(f"Package tree SHA-256: {artifacts['package_tree_sha256']}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
