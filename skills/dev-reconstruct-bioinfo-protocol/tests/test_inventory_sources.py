"""Local, synthetic evidence inventory and read-only resume checks."""
from __future__ import annotations

import hashlib
import json
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

import jsonschema

SCRIPTS = Path(__file__).resolve().parents[1] / "scripts"
if str(SCRIPTS) not in sys.path:
    sys.path.insert(0, str(SCRIPTS))
import inventory_sources as inventory


class InventorySourcesTests(unittest.TestCase):
    def setUp(self):
        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        self.root = Path(temporary.name).resolve()
        self.inventory_path = self.root / inventory.INVENTORY
        self.state_path = self.root / inventory.STATE
        self.paper = self.root / "论文.pdf"
        self.paper.write_bytes(b"synthetic document")

    def cli(self, *args, expected=0):
        result = subprocess.run(
            [sys.executable, "-B", str(SCRIPTS / "inventory_sources.py"),
             "--project-dir", str(self.root), *args],
            capture_output=True, encoding="utf-8",
        )
        self.assertEqual(result.returncode, expected, result.stderr)
        self.assertNotIn("Traceback", result.stderr)
        return json.loads(result.stdout) if result.stdout else None

    def test_deterministic_recursive_inventory_and_initial_state(self):
        for name in ("code/tool.py", "code/doc.md", "data/values.tsv",
                     "code/.git/HEAD", "node_modules/tools/bin", "code/__pycache__/foo.pyc",
                     ".venv/pyvenv.cfg", "runs/a/output.tsv", "REPORT.md",
                     ".reconstruction-revisions/archive/traceability.tsv"):
            path = self.root / name
            path.parent.mkdir(parents=True, exist_ok=True)
            path.write_bytes(b"test")
        args = ["--project-id", "Demo", "--source", ".", "--source", "code",
                "--role", "code=code", "--role", "code/doc.md=main_text,methods_text"]
        first = self.cli(*args)
        snapshot = json.loads(self.inventory_path.read_text(encoding="utf-8"))
        state = json.loads(self.state_path.read_text(encoding="utf-8"))
        sources = snapshot["sources"]
        self.assertEqual([s["location"] for s in sources],
                         ["code/doc.md", "code/tool.py", "data/values.tsv", self.paper.name])
        self.assertEqual([s["source_id"] for s in sources], ["SRC001", "SRC002", "SRC003", "SRC004"])
        self.assertEqual([s["roles"] for s in sources],
                         [["main_text", "methods_text"], ["code"], ["unknown"], ["unknown"]])
        self.assertEqual(sources[-1]["fingerprint"], "sha256:" + hashlib.sha256(b"synthetic document").hexdigest())
        self.assertEqual(sources[-1]["locator_type"], "page")
        self.assertEqual(state["extraction_plan"][-1]["size_bytes"], self.paper.stat().st_size)
        self.assertEqual(first["input_fingerprint"], inventory._source_set_fingerprint(sources))
        self.assertEqual(first["input_fingerprint"], state["input_fingerprint"])
        self.assertEqual([s["stage"] for s in state["stages"]], inventory.STAGE_ORDER)
        self.assertTrue(all(s["status"] == "not_started" for s in state["stages"]))
        self.assertEqual(state["completed_artifacts"], [inventory.INVENTORY, inventory.STATE])
        definitions = json.loads(inventory.SCHEMA.read_text(encoding="utf-8"))["$defs"]
        for source in sources:
            jsonschema.Draft202012Validator(definitions["source"]).validate(source)
        for stage in state["stages"]:
            jsonschema.Draft202012Validator(definitions["stage"]).validate(stage)

        self.inventory_path.unlink()
        self.state_path.unlink()
        args[3], args[5] = args[5], args[3]
        self.assertEqual(self.cli(*args), first)
        self.assertEqual(snapshot, json.loads(self.inventory_path.read_text(encoding="utf-8")))

    def test_check_reports_drift_without_rewriting_or_scanning_for_additions(self):
        other = self.root / "notes.md"
        other.write_text("notes", encoding="utf-8")
        self.cli("--project-id", "Doc", "--source", ".")
        original = [p.read_bytes() for p in (self.inventory_path, self.state_path)]
        (self.root / "unregistered").touch()
        self.assertEqual(self.cli("--check")["unchanged"], 2)
        self.paper.write_bytes(b"changed")
        other.unlink()
        result = self.cli("--check", expected=1)
        self.assertEqual([(s["source_id"], s["reason"]) for s in result["changes"]],
                         [("SRC001", "missing"), ("SRC002", "changed")])
        self.assertEqual(original, [p.read_bytes() for p in (self.inventory_path, self.state_path)])

    def test_source_changing_during_hash_cannot_seed_or_verify_inventory(self):
        digest = inventory._sha256_file

        def changing_digest(path):
            value = digest(path)
            with path.open("ab") as stream:
                stream.write(b"changed during read")
            return value

        with patch.object(inventory, "_sha256_file", changing_digest):
            with self.assertRaisesRegex(ValueError, "changed while hashing"):
                inventory.initialize(self.root, "Doc", [self.paper.name], [])
        self.assertFalse(self.inventory_path.exists())
        self.assertFalse(self.state_path.exists())
        inventory.initialize(self.root, "Doc", [self.paper.name], [])
        with patch.object(inventory, "_sha256_file", changing_digest):
            with self.assertRaisesRegex(ValueError, "changed while hashing"):
                inventory.check_inventory(self.root)

    def test_failed_state_write_does_not_leave_half_an_inventory(self):
        dump = json.dump

        def fail_state(artifact, stream, **kwargs):
            if "stages" in artifact:
                raise OSError("simulated write failure")
            return dump(artifact, stream, **kwargs)

        with patch.object(inventory.json, "dump", fail_state), self.assertRaises(OSError):
            inventory.initialize(self.root, "Doc", [self.paper.name], [])
        self.assertFalse(self.inventory_path.exists())
        self.assertFalse(self.state_path.exists())
        self.assertEqual(self.paper.read_bytes(), b"synthetic document")

    def test_expected_absences_and_remote_leads_are_not_verified(self):
        inventory.initialize(self.root, "Doc", [self.paper.name], [])
        source = json.loads(self.inventory_path.read_text(encoding="utf-8"))["sources"][0]
        sources = [
            dict(source, source_id=f"SRC{i:03}", location=path, availability="missing",
                 locator_type="unavailable", fingerprint=None)
            for i, path in enumerate(("https://example.org/file", "10.1234/test", "data.tsv"), 1)
        ]
        self.inventory_path.write_text(json.dumps(
            {"project_id": "Doc", "schema_version": "1.0.0", "sources": sources}
        ), encoding="utf-8")
        result = inventory.check_inventory(self.root)
        self.assertEqual([s["reason"] for s in result["skipped"]], ["remote", "remote", "missing"])
        self.assertEqual(result["unchanged"], 0)
        self.assertFalse(result["changes"])
        (self.root / "data.tsv").touch()
        self.assertEqual(inventory.check_inventory(self.root)["changes"],
                         [{"source_id": "SRC003", "location": "data.tsv", "reason": "now_available"}])

    def test_existing_files_and_invalid_selections_never_overwrite(self):
        for selection, roles in [
            ("../outside", []), (str(self.paper), []), ("absent", []),
            (self.paper.name, ["absent=code"]), (self.paper.name, [self.paper.name + "=nonsense"]),
        ]:
            with self.subTest(selection=selection, roles=roles), self.assertRaises(ValueError):
                inventory.initialize(self.root, "Doc", [selection], roles)
        self.assertFalse(self.inventory_path.exists())
        self.assertFalse(self.state_path.exists())
        self.state_path.write_bytes(b"existing")
        self.cli("--project-id", "Doc", "--source", self.paper.name, expected=2)
        self.assertFalse(self.inventory_path.exists())
        self.assertEqual(self.state_path.read_bytes(), b"existing")

    def test_check_rejects_duplicate_ids_invalid_roles_and_external_locations(self):
        inventory.initialize(self.root, "Doc", [self.paper.name], [])
        content = json.loads(self.inventory_path.read_text(encoding="utf-8"))
        source = content["sources"][0]
        for sources in ([source, source], [dict(source, roles=["unregistered"])],
                        [dict(source, location="../outside")], [dict(source, fingerprint=None)],
                        [dict(source, source_id="not-an-id")], [None]):
            with self.subTest(sources=sources), self.assertRaises(ValueError):
                self.inventory_path.write_text(json.dumps(dict(content, sources=sources)), encoding="utf-8")
                inventory.check_inventory(self.root)
        self.inventory_path.write_text('{"sources":[],"sources":[]}', encoding="utf-8")
        self.cli("--check", expected=2)

    def test_symlinks_skipped_on_walk_and_refused_for_explicit_paths_or_drift_check(self):
        link = self.root / "link"
        try:
            link.symlink_to(self.root, target_is_directory=True)
        except OSError:
            self.skipTest("symlinks unavailable")
        with self.assertRaises(ValueError):
            inventory.initialize(self.root, "Doc", ["link/" + self.paper.name], [])
        self.assertEqual(inventory.initialize(self.root, "Doc", ["."], [])["source_count"], 1)
        self.paper.unlink()
        self.paper.symlink_to(self.state_path)
        with self.assertRaises(ValueError):
            inventory.check_inventory(self.root)


if __name__ == "__main__":
    unittest.main()
