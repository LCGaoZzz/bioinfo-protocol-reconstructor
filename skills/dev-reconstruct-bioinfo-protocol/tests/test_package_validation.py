"""Regression tests for whole-package validation and per-call fingerprint reuse."""
from __future__ import annotations

import csv
import json
import os
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

import test_contract_scenarios as fixtures
import validate_reconstruction as validator


class PackageValidationTests(unittest.TestCase):
    def setUp(self):
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.root = Path(directory.name).resolve()
        self.manifest = fixtures.base_manifest()
        fixtures._materialize_sources(self.root, self.manifest)
        fixtures._write_project(self.root, self.manifest, fixtures.trace_row(self.manifest),
                                fixtures._canonical_report(self.manifest))

    def assert_invalid(self, code):
        result = validator.validate_project(self.root, write_report=True)
        self.assertFalse(result["valid"], result)
        self.assertIn(code, {error["code"] for error in result["errors"]})
        saved = self.root / "validation_report.json"
        self.assertEqual(json.loads(saved.read_text(encoding="utf-8")), result)
        return result

    def test_json_roots_must_be_objects(self):
        for filename in ("reconstruction_manifest.json", "source_inventory.json", "working_state.json"):
            path = self.root / filename
            original = path.read_bytes()
            for value in ("null", "[]", '"wrong"'):
                with self.subTest(file=filename, value=value):
                    path.write_text(value, encoding="utf-8")
                    result = self.assert_invalid("invalid_json_root")
                    if filename == "reconstruction_manifest.json":
                        self.assertEqual(result["schema_validation"], "failed")
            path.write_bytes(original)

    def test_nested_type_errors_are_reported(self):
        path = self.root / "reconstruction_manifest.json"
        for key in ("sources", "stage_state", "analyses", "execution_records"):
            with self.subTest(key=key):
                path.write_text(json.dumps(dict(self.manifest, **{key: None})), encoding="utf-8")
                self.assert_invalid("schema_violation")

    def test_inventory_rejects_bad_and_duplicate_records(self):
        path = self.root / "source_inventory.json"
        inventory = json.loads(path.read_text(encoding="utf-8"))
        sources = inventory["sources"]
        for items, code in ((None, "invalid_inventory_sources"),
                            ([*sources, 1], "invalid_inventory_sources"),
                            ([sources[0], *sources], "duplicate_inventory_source")):
            with self.subTest(code=code):
                path.write_text(json.dumps(dict(inventory, sources=items)), encoding="utf-8")
                self.assert_invalid(code)

    def test_incompatible_schema_library_fails_closed(self):
        with patch.object(validator.metadata, "version", return_value="3.2.0"):
            self.assert_invalid("jsonschema_required")

    def test_bad_tsv_is_reported_without_a_traceback(self):
        path = self.root / "traceability.tsv"
        original = path.read_text(encoding="utf-8")
        for extra, code in (('"unterminated', "invalid_trace_table"),
                            ("x" * (csv.field_size_limit() + 1), "invalid_trace_table"),
                            ('"extra\nline"', "invalid_trace_cell")):
            with self.subTest(code=code):
                path.write_text(original + extra, encoding="utf-8")
                self.assert_invalid(code)

    def test_shared_input_is_streamed_once_but_rehashed_on_next_call(self):
        path = self.root / "data/input.tsv"
        with patch.object(validator, "_stream_sha256", wraps=validator._stream_sha256) as hashed:
            self.assertTrue(validator.validate_project(self.root)["valid"])
            self.assertEqual([call.args[0] for call in hashed.call_args_list].count(path), 1)
            stat = path.stat()
            path.write_bytes(path.read_bytes().replace(b"S1", b"Q1"))
            os.utime(path, ns=(stat.st_atime_ns, stat.st_mtime_ns))
            self.assert_invalid("source_fingerprint_mismatch")
            self.assertEqual([call.args[0] for call in hashed.call_args_list].count(path), 2)

    def test_inconsistent_snapshot_fails_and_cache_is_released(self):
        original = validator._stream_sha256

        def changing_file(path):
            digest = original(path)
            stat = path.stat()
            os.utime(path, ns=(stat.st_atime_ns, stat.st_mtime_ns + 2_000_000_000))
            return digest

        with patch.object(validator, "_stream_sha256", changing_file):
            result = self.assert_invalid("validation_input_error")
            self.assertEqual(result["derived_statuses"], {})
        self.assertTrue(validator.validate_project(self.root)["valid"])

    def test_unwritable_report_destination_is_an_error(self):
        path = self.root / "validation_report.json"
        path.mkdir()
        result = validator.validate_project(self.root, write_report=True)
        self.assertFalse(result["valid"])
        self.assertEqual(result["errors"][-1]["code"], "report_write_failed")
        self.assertTrue(path.is_dir())

    def test_report_cannot_replace_registered_source(self):
        path = self.root / "validation_report.json"
        original = (self.root / "paper.md").read_bytes()
        path.write_bytes(original)
        self.manifest["sources"][0]["location"] = path.name
        fixtures._write_project(self.root, self.manifest, fixtures.trace_row(self.manifest),
                                fixtures._canonical_report(self.manifest))
        result = validator.validate_project(self.root, write_report=True)
        self.assertFalse(result["valid"])
        self.assertEqual(result["errors"][-1]["code"], "report_write_failed")
        self.assertEqual(path.read_bytes(), original)
