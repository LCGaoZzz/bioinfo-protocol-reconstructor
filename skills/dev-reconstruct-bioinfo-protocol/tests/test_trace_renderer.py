"""Synthetic trace exports checked against the packaged contract validator."""

from __future__ import annotations

import copy
import csv
import io
import tempfile
import unittest
from pathlib import Path

import test_contract_scenarios as fixtures
from trace_renderer import render_traceability
from validate_reconstruction import TRACE_HEADER, _validate_trace_row_content, validate_project


class TraceRendererTests(unittest.TestCase):
    def _rows(self, manifest: dict) -> list[dict]:
        before = copy.deepcopy(manifest)
        text = render_traceability(manifest)
        self.assertEqual(manifest, before)
        self.assertEqual(text, render_traceability(manifest))
        self.assertEqual(len(text.splitlines()), len(manifest["analyses"]) + 1)
        reader = csv.DictReader(io.StringIO(text), delimiter="\t")
        self.assertEqual(reader.fieldnames, TRACE_HEADER)
        rows = list(reader)
        errors = []
        for index, (analysis, row) in enumerate(zip(manifest["analyses"], rows), 2):
            self.assertEqual(list(row), TRACE_HEADER)
            self.assertTrue(all(row.values()))
            self.assertEqual(row["analysis_id"], analysis["analysis_id"])
            self.assertEqual(row["复现状态"], analysis["reproduction_status"])
            _validate_trace_row_content(row, analysis, index, errors)
        self.assertFalse(errors, errors)
        return rows

    def test_audit_and_blocked_projects_validate(self) -> None:
        for blocked in (False, True):
            with self.subTest(blocked=blocked), tempfile.TemporaryDirectory() as tmp:
                root = Path(tmp)
                manifest = fixtures.base_manifest()
                fixtures._materialize_sources(root, manifest)
                if blocked:
                    fixtures._add_failed_environment_record(root, manifest)
                row = self._rows(manifest)[0]
                fixtures._write_project(root, manifest, row, fixtures._canonical_report(manifest))
                self.assertEqual(
                    (root / "traceability.tsv").read_bytes(), render_traceability(manifest).encode()
                )
                result = validate_project(root, write_report=False)
                self.assertTrue(result["valid"], result["errors"])
                self.assertIn("fingerprint=missing", row["输入/输出"])
                if blocked:
                    self.assertIn("RUN_FAILED", row["输入/输出"])
                    self.assertIn("G_ENV", row["冲突或缺口"])

    def test_missing_lanes_and_conflict_history(self) -> None:
        manifest = fixtures.base_manifest()
        analysis = manifest["analyses"][0]
        analysis["reproduction_status"] = "材料冲突"
        analysis["paper_claim"]["summary"] = '=保留"带引号"的原文'
        analysis["figure_panel"]["source_mode"] = "caption_only"
        issue = dict(
            issue_id="C1", topic="alpha", kind="conflict", description="0.05 vs 0.1",
            impact="Decisions may differ.", evidence_refs=["E_CODE", "E_METHOD"],
            blocking=True, resolved=False,
        )
        analysis["conflicts_gaps"] = [
            issue,
            dict(issue, issue_id="C2", resolved=True, resolution="Reviewed evidence.",
                 resolution_evidence_refs=["E_FIG"]),
        ]
        partial = copy.deepcopy(analysis)
        partial.update(analysis_id="A000", reproduction_status="受阻", code_locations=[],
                       conflicts_gaps=[], inputs_outputs={"inputs": [], "outputs": []})
        partial["paper_claim"]["evidence"] = []
        partial["figure_panel"].update(evidence=[], ids=[], source_mode="absent")
        partial["method_parameters"].update(evidence=[], parameters=[])
        manifest["analyses"].append(partial)
        first, second = self._rows(manifest)
        self.assertIn("caption_only", first["figure/panel"])
        self.assertIn("E_CODE@SRC004/L1-L24", first["冲突或缺口"])
        self.assertIn("Reviewed evidence.", first["冲突或缺口"])
        self.assertIn("未找到", second["正文主张"])
        self.assertIn("未提供", second["输入/输出"])
        self.assertNotIn("无已知冲突", second["冲突或缺口"])

    def test_parameter_provenance_and_falsey_values(self) -> None:
        manifest = fixtures.base_manifest()
        params = manifest["analyses"][0]["method_parameters"]["parameters"]
        params.extend([
            dict(name="flag", value=False, value_status="inferred",
                 evidence_refs=["E_CODE"], inference_rationale="Evidence is indirect."),
            dict(name="threshold", value=None, value_status="unreported", evidence_refs=["E_METHOD"]),
            dict(name="count", value=0, unit="cells", value_status="observed_runtime",
                 evidence_refs=["OUT001"], execution_record_refs=["RUN_A"]),
            dict(name="groups", value=["A", "B"], value_status="reported", evidence_refs=["E_METHOD"]),
        ])
        method = self._rows(manifest)[0]["method与参数"]
        self.assertIn("threshold=未报告", method)
        self.assertIn("count=0 cells", method)

    def test_does_not_silently_change_exact_tokens(self) -> None:
        for separator in ("\n", "\r", "\t"):
            manifest = fixtures.base_manifest()
            manifest["analyses"][0]["paper_claim"]["summary"] += separator + "second line"
            with self.assertRaisesRegex(ValueError, "A001 / 正文主张"):
                render_traceability(manifest)

    def test_oversized_cell_fails_before_csv_readback(self) -> None:
        manifest = fixtures.base_manifest()
        manifest["analyses"][0]["paper_claim"]["summary"] = "x" * csv.field_size_limit()
        with self.assertRaisesRegex(ValueError, "A001 / 正文主张.*CSV reader limit"):
            render_traceability(manifest)
