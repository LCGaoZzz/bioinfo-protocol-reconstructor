#!/usr/bin/env python3
"""Build the trace table, canonical report and validation result from reviewed JSON.

The default mode only creates missing outputs. Use --check to detect drift or
--refresh to archive and replace older derived files. --record-artifacts
registers the filenames in working_state.json without changing stage decisions.
Source material, the manifest and execution records are never edited.
"""
from __future__ import annotations

import argparse
import json
import sys
import tempfile
from pathlib import Path

import validate_reconstruction as validator
from evidence_links import protect_evidence
from trace_renderer import render_traceability


def _publish(root: Path, outputs: dict[str, bytes], replace: list[str]) -> str | None:
    """Keep prior versions and roll back partial writes on ordinary I/O errors."""
    archive = None
    if replace:
        parent = root / ".reconstruction-revisions"
        if parent.is_symlink() or parent.resolve() != parent:
            raise ValueError("revision storage must be a project-local directory")
        parent.mkdir(exist_ok=True)
        archive = Path(tempfile.mkdtemp(prefix="before-refresh-", dir=parent))

    moved, created = [], []
    try:
        if archive:
            for name in replace:
                (root / name).rename(archive / name)
                moved.append(name)
        for name, data in outputs.items():
            with (root / name).open("xb") as stream:
                created.append(name)
                stream.write(data)
    except BaseException:
        for name in created:
            (root / name).unlink(missing_ok=True)
        for name in moved:
            (archive / name).rename(root / name)
        raise
    return archive.relative_to(root).as_posix() if archive else None


def render_project(
    root: Path, *, check: bool = False, refresh: bool = False, record_artifacts: bool = False
) -> dict:
    """Only publish documents when the complete candidate passes the validator."""
    if check and (refresh or record_artifacts):
        raise ValueError("--check cannot be combined with write options")
    root = root.resolve(strict=True)
    errors = []
    inputs = [root / name for name in (
        "reconstruction_manifest.json", "working_state.json", "source_inventory.json"
    )]
    signatures = {path: validator._file_signature(path) for path in inputs if path.is_file()}
    manifest = validator._read_json(root / "reconstruction_manifest.json", errors)
    if validator._schema_validate(manifest, validator.SCHEMA_PATH, errors, []) != "passed":
        return {"ok": False, "errors": errors}
    documents = {
        "traceability.tsv": render_traceability(manifest),
        "REPORT.md": validator.render_report(manifest),
    }
    if record_artifacts:
        state = validator._read_json(root / "working_state.json", errors)
        if state is None:
            return {"ok": False, "errors": errors}
        completed = state.get("completed_artifacts")
        if not isinstance(completed, list) or not all(isinstance(name, str) for name in completed):
            raise ValueError("working_state.json requires a list of completed_artifacts")
        additions = [name for name in ("reconstruction_manifest.json", *documents) if name not in completed]
        if additions:
            completed.extend(additions)
            documents["working_state.json"] = json.dumps(state, ensure_ascii=False, indent=2) + "\n"
    result = validator._inspect_project(root, documents)
    if not result["valid"]:
        return {"ok": False, "validation": result}
    if any(signatures.get(path) != validator._file_signature(path) for path in inputs):
        raise ValueError("project JSON changed during rendering; review and retry")

    documents["validation_report.json"] = json.dumps(result, ensure_ascii=False, indent=2) + "\n"
    changed, missing = [], []
    for name, text in documents.items():
        path = root / name
        if path.is_symlink() or (path.exists() and not path.is_file()):
            raise ValueError(f"expected a regular output file: {name}")
        if not path.exists():
            missing.append(name)
        elif path.read_bytes() != text.encode("utf-8"):
            changed.append(name)

    summary = {
        "overall_status": result["derived_overall_status"],
        "analyses": len(result["derived_statuses"]),
        "warnings": result["warnings"],
        "missing": missing,
        "changed": changed,
    }
    if check:
        return {"ok": not (changed or missing), **summary}
    if any(name != "working_state.json" for name in changed) and not refresh:
        return {"ok": False, **summary, "error": "existing files differ; review before --refresh"}

    protect_evidence(root, changed + missing, manifest)
    outputs = {name: text.encode("utf-8") for name, text in documents.items()
               if name in changed or name in missing}
    archive = _publish(root, outputs, changed)
    return {"ok": True, **summary, "written": list(outputs), "archive": archive}


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--project-dir", required=True, type=Path)
    mode = parser.add_mutually_exclusive_group()
    mode.add_argument("--check", action="store_true", help="compare all three outputs without writing")
    mode.add_argument("--refresh", action="store_true", help="archive and replace changed outputs")
    parser.add_argument("--record-artifacts", action="store_true",
                        help="append published artifact names to working_state.json, keeping a backup")
    args = parser.parse_args()
    if args.check and args.record_artifacts:
        parser.error("--check cannot be combined with --record-artifacts")
    try:
        result = render_project(args.project_dir, check=args.check, refresh=args.refresh,
                                record_artifacts=args.record_artifacts)
    except (OSError, ValueError, RecursionError) as exc:
        result = {"ok": False, "error": str(exc)}
    print(json.dumps(result, ensure_ascii=False, indent=2))
    return 0 if result["ok"] else 1


if __name__ == "__main__":
    sys.exit(main())
