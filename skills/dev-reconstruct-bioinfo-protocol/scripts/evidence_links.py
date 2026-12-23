"""Direct links from analyses to evidence and checks for overlapping output paths."""
from __future__ import annotations

from collections import defaultdict
from pathlib import Path
from typing import Iterable, Iterator


def analysis_files(manifest: dict) -> Iterator[tuple[str, list[str]]]:
    """Yield referenced project files and their owners, including shared runs."""
    for analysis in manifest["analyses"]:
        owners = [analysis["analysis_id"]]
        for code in analysis["code_locations"]:
            if code["path"]:
                yield code["path"], owners
        for direction in ("inputs", "outputs"):
            for item in analysis["inputs_outputs"][direction]:
                yield item["path"], owners
        guidance = analysis["code_guidance"]
        if guidance and guidance.get("entrypoint"):
            yield guidance["entrypoint"], owners
    for execution in manifest["execution_records"]:
        owners = execution["analysis_ids"]
        for key in ("entrypoint", "stdout_log", "stderr_log", "receipt_path"):
            if execution[key]:
                yield execution[key], owners
        for key in ("code_files", "inputs", "outputs"):
            for item in execution[key]:
                yield item["path"], item.get("analysis_ids", owners)


def direct_impact(root: Path, manifest: dict, changes: list[dict]) -> None:
    """Map drift to direct consumers only. No inference from names or matching hashes."""
    by_source = defaultdict(set)
    for analysis in manifest["analyses"]:
        for lane in ("paper_claim", "figure_panel", "method_parameters"):
            for item in analysis[lane]["evidence"]:
                by_source[item["source_id"]].add(analysis["analysis_id"])
        for item in analysis["code_locations"]:
            by_source[item["source_id"]].add(analysis["analysis_id"])

    by_path = defaultdict(set)
    for name, owners in analysis_files(manifest):
        by_path[(root / name.strip()).resolve()].update(owners)
    panels = {a["analysis_id"]: a["figure_panel"]["ids"] for a in manifest["analyses"]}
    for change in changes:
        linked = by_source[change["source_id"]] | by_path[(root / change["location"]).resolve()]
        change["linked_analyses"] = [
            {"analysis_id": key, "panels": panels[key]} for key in sorted(linked) if key in panels
        ]


def protect_evidence(root: Path, names: Iterable[str], *records: dict) -> None:
    """Refuse to publish generated files over a source, input, output or run record."""
    targets = {root / name for name in names}
    if not targets:
        return
    for name in ("reconstruction_manifest.json", "source_inventory.json", "working_state.json"):
        path = root / name
        if path.is_symlink() and path.resolve() in targets:
            raise ValueError(f"output is also the target of {name}")
    # Even invalid or partial projects can request a validation report. Look for
    # path fields without assuming that all nested containers match the schema.
    fields = {"location", "path", "entrypoint", "stdout_log", "stderr_log", "receipt_path"}
    pending = list(records)
    while pending:
        node = pending.pop()
        if isinstance(node, list):
            pending.extend(node)
        elif isinstance(node, dict):
            for key, value in node.items():
                if isinstance(value, (dict, list)):
                    pending.append(value)
                elif key in fields and isinstance(value, str) and "://" not in value:
                    if (root / value.strip()).resolve() in targets:
                        raise ValueError(f"output is registered as evidence: {value}")
