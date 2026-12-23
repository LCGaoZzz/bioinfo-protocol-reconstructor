"""Round trips from reviewed synthetic JSON to a validated evidence package."""
from __future__ import annotations

import json
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

import test_contract_scenarios as fixtures
import inventory_sources as inventory
import render_reconstruction as renderer
import validate_reconstruction as validator


OUTPUTS = ("traceability.tsv", "REPORT.md", "validation_report.json")


class RenderProjectTests(unittest.TestCase):
    def setUp(self):
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.root = Path(directory.name).resolve()
        self.manifest = fixtures.base_manifest()
        fixtures._materialize_sources(self.root, self.manifest)

    def prepare(self):
        rows = [fixtures.trace_row(self.manifest, i) for i in range(len(self.manifest["analyses"]))]
        fixtures._write_project(self.root, self.manifest, rows, fixtures._canonical_report(self.manifest))
        for name in OUTPUTS:
            (self.root / name).unlink(missing_ok=True)

    def cli(self, *args, status=0):
        completed = subprocess.run(
            [sys.executable, "-B", str(Path(renderer.__file__)), "--project-dir", str(self.root), *args],
            capture_output=True, encoding="utf-8",
        )
        self.assertEqual(completed.returncode, status, completed.stdout + completed.stderr)
        return json.loads(completed.stdout)

    def snapshot(self):
        return {p.relative_to(self.root): (p.read_bytes(), p.stat().st_mtime_ns)
                for p in self.root.rglob("*") if p.is_file()}

    def test_cli_round_trip_check_and_archived_refresh(self):
        self.prepare()
        before = self.snapshot()
        self.assertEqual(self.cli("--check", status=1)["missing"], list(OUTPUTS))
        self.assertEqual(self.snapshot(), before)
        self.assertEqual(self.cli()["written"], list(OUTPUTS))
        self.assertEqual((self.root / "REPORT.md").read_text(encoding="utf-8"),
                         fixtures._canonical_report(self.manifest))
        self.assertTrue(validator.validate_project(self.root)["valid"])
        complete = self.snapshot()
        self.assertTrue(self.cli("--check")["ok"])
        self.assertFalse(self.cli()["written"])
        self.assertEqual(complete, self.snapshot())
        self.assertTrue(before.items() <= complete.items())
        report = self.root / "REPORT.md"
        report.write_bytes(b"older draft")
        changed = self.snapshot()
        self.assertEqual(self.cli("--check", status=1)["changed"], ["REPORT.md"])
        self.assertFalse(self.cli(status=1)["ok"])
        self.assertEqual(changed, self.snapshot())
        result = self.cli("--refresh")
        self.assertEqual((self.root / result["archive"] / "REPORT.md").read_bytes(), b"older draft")
        self.assertTrue(validator.validate_project(self.root)["valid"])

    def test_invalid_manifest_declared_success_and_drift_never_publish(self):
        self.prepare()
        manifest = self.root / "reconstruction_manifest.json"
        manifest.write_text("null", encoding="utf-8")
        self.assertFalse(renderer.render_project(self.root)["ok"])
        self.manifest["analyses"][0]["reproduction_status"] = "已执行验证"
        self.manifest["overall_status"] = "已执行验证"
        self.prepare()
        result = renderer.render_project(self.root)
        self.assertFalse(result["ok"])
        self.assertIn("status_mismatch", {e["code"] for e in result["validation"]["errors"]})
        self.assertTrue(all(not (self.root / name).exists() for name in OUTPUTS))
        self.manifest["analyses"][0]["reproduction_status"] = "材料完整但未执行"
        self.manifest["overall_status"] = "材料完整但未执行"
        self.prepare()
        (self.root / "paper.md").write_bytes(b"changed paper")
        self.assertFalse(renderer.render_project(self.root, refresh=True)["ok"])
        self.assertTrue(all(not (self.root / name).exists() for name in OUTPUTS))

    def test_inventory_to_handoff_then_trace_changed_inputs_to_panels(self):
        sources = self.manifest["sources"]
        inventory.initialize(
            self.root, self.manifest["project_id"], [s["location"] for s in sources],
            [s["location"] + "=" + ",".join(s["roles"]) for s in sources],
        )
        source_path = self.root / "source_inventory.json"
        current = json.loads(source_path.read_text(encoding="utf-8"))["sources"]
        ids = {item["location"]: item["source_id"] for item in current}
        mapping = {s["source_id"]: ids[s["location"]] for s in sources}
        analysis = self.manifest["analyses"][0]
        for lane in ("paper_claim", "figure_panel", "method_parameters"):
            for item in analysis[lane]["evidence"]:
                item["source_id"] = mapping[item["source_id"]]
        analysis["code_locations"][0]["source_id"] = ids["code/analysis.py"]
        self.manifest["sources"] = current
        state_path = self.root / "working_state.json"
        state = json.loads(state_path.read_text(encoding="utf-8"))
        for stage in self.manifest["stage_state"]:
            stage["input_fingerprint"] = state["input_fingerprint"]
        state["stages"] = self.manifest["stage_state"]
        state_path.write_text(json.dumps(state), encoding="utf-8")
        (self.root / "reconstruction_manifest.json").write_text(json.dumps(self.manifest), encoding="utf-8")
        before = self.snapshot()
        self.assertFalse(renderer.render_project(self.root)["ok"])
        self.assertEqual(self.snapshot(), before)
        result = self.cli("--record-artifacts")
        backup = self.root / result["archive"] / state_path.name
        self.assertEqual(json.loads(backup.read_text(encoding="utf-8")), state)
        state["completed_artifacts"] += ["reconstruction_manifest.json", "traceability.tsv", "REPORT.md"]
        self.assertEqual(json.loads(state_path.read_text(encoding="utf-8")), state)
        self.assertTrue(validator.validate_project(self.root)["valid"])
        self.assertTrue(renderer.render_project(self.root, check=True)["ok"])
        (self.root / "paper.md").unlink()
        (self.root / "data/input.tsv").write_bytes(b"modified")
        before = self.snapshot()
        changes = inventory.check_inventory(self.root, impact=True)["changes"]
        self.assertEqual({c["location"] for c in changes}, {"data/input.tsv", "paper.md"})
        for change in changes:
            self.assertEqual(change["linked_analyses"], [{"analysis_id": "A001", "panels": ["Fig1A"]}])
        self.assertEqual(self.snapshot(), before)

    def test_concurrent_state_edit_stops_artifact_registration(self):
        self.prepare()
        path = self.root / "working_state.json"
        state = json.loads(path.read_text(encoding="utf-8"))
        state["completed_artifacts"] = ["source_inventory.json", path.name]
        path.write_text(json.dumps(state), encoding="utf-8")
        inspect = validator._inspect_project

        def edit(*args):
            result = inspect(*args)
            state["invalidations"].append("newly reported change")
            path.write_text(json.dumps(state), encoding="utf-8")
            return result

        with patch.object(validator, "_inspect_project", edit), self.assertRaisesRegex(ValueError, "changed"):
            renderer.render_project(self.root, record_artifacts=True)
        self.assertEqual(state, json.loads(path.read_text(encoding="utf-8")))
        self.assertTrue(all(not (self.root / name).exists() for name in OUTPUTS))

    def test_refresh_refuses_to_replace_an_input(self):
        original = (self.root / "data/input.tsv").read_bytes()
        self.manifest["analyses"][0]["inputs_outputs"]["inputs"][0]["path"] = "REPORT.md"
        self.prepare()
        report = self.root / "REPORT.md"
        report.write_bytes(original)
        with self.assertRaisesRegex(ValueError, "registered as evidence"):
            renderer.render_project(self.root, refresh=True)
        self.assertEqual(report.read_bytes(), original)

    def test_refresh_rolls_back_a_partial_write(self):
        self.prepare()
        for name in OUTPUTS:
            (self.root / name).write_bytes(b"prior")
        original = Path.open

        def fail_report(path, mode="r", *args, **kwargs):
            if path.name == "REPORT.md" and mode == "xb":
                raise OSError("simulated write failure")
            return original(path, mode, *args, **kwargs)

        with patch.object(Path, "open", fail_report), self.assertRaises(OSError):
            renderer.render_project(self.root, refresh=True)
        for name in OUTPUTS:
            self.assertEqual((self.root / name).read_bytes(), b"prior")

    def test_mixed_execution_can_report_only_its_qualified_row(self):
        second = self.manifest["analyses"][0]
        for ref in ("E_FIG", "E_CLAIM", "E_METHOD", "E_CODE"):
            second = json.loads(json.dumps(second).replace(ref, ref + "_B"))
        second.update(analysis_id="A002", reproduction_status="受阻", conflicts_gaps=[{
            "issue_id": "G_SECOND", "kind": "gap", "topic": "missing execution",
            "description": "No execution record is available for this panel.",
            "impact": "The panel is unverified.", "evidence_refs": ["E_CODE_B"],
            "blocking": True, "resolved": False,
        }])
        fixtures._run_successful_fixture(self.root, self.manifest)
        self.manifest["analyses"].append(second)
        self.manifest["stage_state"][3].update(status="partial", blockers=["G_SECOND"])
        self.manifest["stage_state"][4]["status"] = "not_started"
        self.manifest["overall_status"] = "受阻"
        self.prepare()
        result = renderer.render_project(self.root)
        self.assertTrue(result["ok"], result)
        self.assertEqual(result["overall_status"], "受阻")
        report = (self.root / "REPORT.md").read_text(encoding="utf-8")
        self.assertEqual(report, fixtures._canonical_report(self.manifest))
        self.assertIn("binding: result_check:RUN_OK/CHK_MEAN_DIFF", report)
        self.assertTrue(validator.validate_project(self.root)["valid"])
        with (self.root / "REPORT.md").open("a", encoding="utf-8") as stream:
            stream.write("复现成功\n")
        errors = validator.validate_project(self.root)["errors"]
        self.assertIn("unsupported_completion_language", {item["code"] for item in errors})
