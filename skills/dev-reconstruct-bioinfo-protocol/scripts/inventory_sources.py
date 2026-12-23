#!/usr/bin/env python3
"""Initialize a local source inventory or check recorded files for drift.

Only explicitly selected files and directories are scanned. Hashes describe
bytes, not evidence quality. No content is executed or retrieved remotely.
"""
from __future__ import annotations

import argparse
import json
import re
import sys
from pathlib import Path, PureWindowsPath

from evidence_links import direct_impact
from validate_reconstruction import (
    SCHEMA_PATH as SCHEMA, SHA256_RE, STAGE_ORDER, _file_signature, _normalise_sha256,
    _read_json, _schema_validate, _sha256_file, _source_set_fingerprint,
)

SOURCE = json.loads(SCHEMA.read_text(encoding="utf-8"))["$defs"]["source"]["properties"]
ROLES = set(SOURCE["roles"]["items"]["enum"])
INVENTORY = "source_inventory.json"
STATE = "working_state.json"
GENERATED = {INVENTORY, STATE, "reconstruction_manifest.json", "validation_report.json",
             "traceability.tsv", "report.md", "runs", ".reconstruction-revisions"}
EXCLUDED = {".git", ".hg", ".svn", ".venv", "venv", "__pycache__", ".pytest_cache",
            ".ipynb_checkpoints", ".mypy_cache", ".ruff_cache", ".tox", "node_modules"}
REMOTE = re.compile(r"^(?:[a-z][a-z0-9+.-]*://|(?:doi:)?10\.\d{4,9}/)", re.I)


def _is_link(path: Path) -> bool:
    return path.is_symlink() or (hasattr(path, "is_junction") and path.is_junction())


def _local_path(root: Path, value: str) -> Path:
    relative = Path(value)
    if (not value.strip() or value != value.strip() or relative.anchor
            or PureWindowsPath(value).anchor or ".." in relative.parts or "\x00" in value):
        raise ValueError(f"expected a project-relative path: {value!r}")
    path = root
    for part in relative.parts:
        path /= part
        if _is_link(path):
            raise ValueError(f"linked paths are not supported: {value}")
    return path


def _excluded(relative: Path) -> bool:
    return bool(relative.parts) and (
        relative.parts[0].lower() in GENERATED
        or any(part.lower() in EXCLUDED for part in relative.parts)
        or relative.suffix.lower() in {".pyc", ".pyo"}
    )


def _collect(root: Path, selections: list[str]) -> set[Path]:
    files: set[Path] = set()

    def visit(path: Path) -> None:
        if path.is_file():
            files.add(path)
        elif path.is_dir():
            for child in path.iterdir():
                if _is_link(child):
                    continue
                if not _excluded(child.relative_to(root)):
                    visit(child)

    for value in selections:
        path = _local_path(root, value)
        if _excluded(path.relative_to(root)) or not (path.is_file() or path.is_dir()):
            raise ValueError(f"source is missing, excluded or not a regular file/directory: {value}")
        visit(path)
    if not files:
        raise ValueError("no eligible source files selected")
    return files


def _role_overrides(root: Path, files: set[Path], overrides: list[str]) -> dict[Path, list[str]]:
    result = {}
    for override in overrides:
        name, _, raw = override.rpartition("=")
        path = _local_path(root, name)
        roles = [value.strip() for value in raw.split(",")]
        if path in result or not set(roles) <= ROLES or len(set(roles)) != len(roles):
            raise ValueError(f"invalid or duplicate role assignment: {override}")
        if not any(file.is_relative_to(path) for file in files):
            raise ValueError(f"role assignment matches no selected sources: {name}")
        result[path] = roles
    return result


def _locator(suffix: str) -> str:
    if suffix in {".txt", ".md", ".r", ".rmd", ".py", ".sh", ".yaml", ".yml", ".json"}:
        return "line"
    if suffix in {".xlsx", ".xls", ".tsv", ".csv"}:
        return "sheet_cell"
    return {".pdf": "page", ".ipynb": "notebook_cell", ".docx": "heading_paragraph",
            ".html": "html_anchor"}.get(suffix, "artifact")


def _stable_digest(path: Path) -> str:
    signature = _file_signature(path)
    digest = _sha256_file(path)
    if signature != _file_signature(path):
        raise ValueError(f"source changed while hashing: {path}")
    return digest


def initialize(root: Path, project_id: str, selections: list[str], overrides: list[str]) -> dict:
    """Create a fresh pair of files. Leave stage completion to the evidence audit."""
    if not project_id.strip():
        raise ValueError("nonempty --project-id required")
    for name in (INVENTORY, STATE):
        if (root / name).exists() or (root / name).is_symlink():
            raise ValueError(f"{name} already exists. Use --check or start a separate revision.")
    files = _collect(root, selections)
    roles = _role_overrides(root, files, overrides)
    sources, plan = [], []
    for index, file in enumerate(sorted(files, key=Path.as_posix), 1):
        location = file.relative_to(root).as_posix()
        if REMOTE.match(location) or _local_path(root, location) != file:
            raise ValueError(f"ambiguous local source location: {location!r}")
        source_id = f"SRC{index:03d}"
        suffix = file.suffix.lower()
        locator = _locator(suffix)
        sources.append({
            "source_id": source_id,
            "roles": next((roles[p] for p in (file, *file.parents) if p in roles), ["unknown"]),
            "location": location,
            "availability": "available",
            "fingerprint": "sha256:" + _stable_digest(file),
            "locator_type": locator,
            "limitations": [],
        })
        plan.append({"source_id": source_id, "size_bytes": file.stat().st_size,
                     "format": suffix.lstrip(".") or "unknown", "locator_type": locator})

    common = {"schema_version": "1.0.0", "project_id": project_id}
    inventory = {**common, "sources": sources}
    state = {
        **common,
        "input_fingerprint": _source_set_fingerprint(sources),
        "stages": [{"stage": name, "status": "not_started", "input_fingerprint": None,
                    "artifacts": [], "blockers": []} for name in STAGE_ORDER],
        "completed_artifacts": [INVENTORY, STATE],
        "invalidations": [],
        "blockers": [],
        "extraction_plan": plan,
    }
    created = []
    try:
        for name, artifact in ((INVENTORY, inventory), (STATE, state)):
            path = root / name
            with path.open("x", encoding="utf-8", newline="\n") as stream:
                created.append(path)
                json.dump(artifact, stream, ensure_ascii=False, indent=2)
                stream.write("\n")
    except BaseException:
        for path in created:
            path.unlink(missing_ok=True)
        raise
    return {"project_id": project_id, "source_count": len(sources),
            "input_fingerprint": state["input_fingerprint"], "created": [INVENTORY, STATE]}


def _read_inventory(root: Path) -> dict:
    errors = []
    inventory = _read_json(_local_path(root, INVENTORY), errors)
    if errors:
        raise ValueError(errors[0]["message"])
    if (not isinstance(inventory, dict) or inventory.get("schema_version") != "1.0.0"
            or not isinstance(inventory.get("project_id"), str) or not inventory["project_id"].strip()
            or not isinstance(inventory.get("sources"), list) or not inventory["sources"]):
        raise ValueError("expected a version 1.0.0 source inventory with project_id and sources")
    ids = set()
    for index, source in enumerate(inventory["sources"]):
        if not isinstance(source, dict):
            raise ValueError(f"invalid source record at index {index}")
        sid, roles = source.get("source_id"), source.get("roles")
        digest = source.get("fingerprint")
        if (not isinstance(sid, str) or not re.fullmatch(SOURCE["source_id"]["pattern"], sid)
                or sid in ids):
            raise ValueError(f"invalid or duplicate source_id at index {index}")
        if (not isinstance(roles, list) or not roles
                or not all(isinstance(role, str) and role in ROLES for role in roles)
                or len(set(roles)) != len(roles)):
            raise ValueError(f"invalid roles for {sid}")
        if (not isinstance(source.get("location"), str) or not source["location"].strip()
                or source.get("availability") not in SOURCE["availability"]["enum"]):
            raise ValueError(f"invalid location or availability for {sid}")
        if ((digest is None and source["availability"] == "available")
                or (digest is not None and (not isinstance(digest, str) or not SHA256_RE.fullmatch(digest)))):
            raise ValueError(f"invalid fingerprint for {sid}")
        ids.add(sid)
    return inventory


def check_inventory(root: Path, *, impact: bool = False) -> dict:
    """Compare only recorded locations, never reassign IDs or refresh fingerprints."""
    inventory = _read_inventory(root)
    changes, skipped = [], []
    unchanged = 0
    for source in inventory["sources"]:
        location = source["location"]
        item = {"source_id": source["source_id"], "location": location}
        if REMOTE.match(location):
            skipped.append({**item, "reason": "remote"})
            continue
        path = _local_path(root, location)
        expected = source["availability"]
        try:
            if not path.is_file():
                observed = "missing"
            elif expected == "available":
                observed = ("unchanged" if _stable_digest(path) == _normalise_sha256(source["fingerprint"])
                            else "changed")
            else:
                with path.open("rb") as stream:
                    stream.read(1)
                observed = "now_available"
        except OSError:
            observed = "unreadable"
        if observed == "unchanged":
            unchanged += 1
        elif observed == expected:
            skipped.append({**item, "reason": expected})
        else:
            changes.append({**item, "reason": observed})
    if impact:
        errors = []
        manifest = _read_json(_local_path(root, "reconstruction_manifest.json"), errors)
        if _schema_validate(manifest, SCHEMA, errors, []) != "passed":
            raise ValueError("cannot map impact: " + errors[0]["message"])
        recorded = {s["source_id"]: s for s in inventory["sources"]}
        entries = manifest["sources"]
        if (inventory["project_id"] != manifest["project_id"]
                or len(entries) != len(recorded)
                or {s["source_id"]: s for s in entries} != recorded):
            raise ValueError("cannot map impact: manifest and inventory do not match")
        direct_impact(root, manifest, changes)
    return {"project_id": inventory["project_id"], "unchanged": unchanged,
            "changes": changes, "skipped": skipped}


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--project-dir", type=Path, required=True)
    parser.add_argument("--project-id", help="required for initialization")
    parser.add_argument("--source", action="append", default=[], metavar="PATH",
                        help="project-relative file or directory, repeatable")
    parser.add_argument("--role", action="append", default=[], metavar="PATH=ROLE[,ROLE...]",
                        help="override unknown role for a file or directory, most specific wins")
    parser.add_argument("--check", action="store_true",
                        help="check recorded local files without writing or scanning for additions")
    parser.add_argument("--impact", action="store_true",
                        help="with --check, list analyses and panels directly linked to changed files")
    args = parser.parse_args()
    if args.impact and not args.check:
        parser.error("--impact requires --check")
    if args.check and (args.source or args.role or args.project_id is not None):
        parser.error("--check cannot be combined with initialization options")
    if not args.check and (not args.source or not args.project_id):
        parser.error("initialization requires --source and --project-id")
    try:
        root = args.project_dir.resolve(strict=True)
        if not root.is_dir():
            raise ValueError("project directory required")
        if args.check:
            result = check_inventory(root, impact=args.impact)
        else:
            result = initialize(root, args.project_id, args.source, args.role)
    except (OSError, ValueError, RecursionError) as exc:
        parser.error(str(exc))
    print(json.dumps(result, ensure_ascii=False, indent=2))
    return 1 if result.get("changes") else 0


if __name__ == "__main__":
    sys.exit(main())
