"""Task 1 coverage baseline and release-chain gap-table contract tests."""
from __future__ import annotations

import json
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

import coverage

from tests._base import SFCase
from tests._coverage_release93_support import build_baseline, build_gap_table


class CoverageRelease93Case(SFCase):
    def setUp(self):
        super().setUp()
        self._tmpdir = tempfile.TemporaryDirectory(prefix="coverage_release93_")
        self.addCleanup(self._tmpdir.cleanup)
        self.root = Path(self._tmpdir.name).resolve()
        self.tools = self.root / "tools"
        self.tools.mkdir()
        self.source = self.tools / "release_fixture.py"
        self.source.write_text(
            "def covered(value):\n"
            "    return value + 1\n"
            "\n"
            "def uncovered(value):\n"
            "    return value - 1\n",
            encoding="utf-8",
        )
        self.coverage_path = self.root / ".coverage"
        self.provenance_path = self.root / "build" / ".coverage-provenance.json"
        self.provenance_path.parent.mkdir()
        self.gate_baseline = self.root / "gate-baseline.json"
        self.output = self.root / "baseline.json"
        self.make_coverage_file()
        self.make_provenance()
        self.gate_baseline.write_text(
            json.dumps({"schema": 1, "chain_floor": 87, "source_fingerprint": "fixture-fingerprint"}),
            encoding="utf-8",
        )

    def make_coverage_file(self):
        data = coverage.CoverageData(basename=str(self.coverage_path))
        data.add_lines({str(self.source): [1, 2, 3]})
        data.write()
        return self.coverage_path

    def make_provenance(self, fingerprint="fixture-fingerprint"):
        self.provenance_path.write_text(
            json.dumps({
                "schema": 1,
                "state": "completed",
                "exit_code": 0,
                "begin": {
                    "source": {"fingerprint": fingerprint, "head": "abc123def456"},
                    "runtime": {"coverage": coverage.__version__},
                },
                "started_ns": 1_700_000_000_000_000_000,
            }),
            encoding="utf-8",
        )
        return self.provenance_path

    def test_missing_coverage_data_is_rejected(self):
        self.coverage_path.unlink()
        with self.assertRaises(ValueError):
            build_baseline(self.coverage_path, self.provenance_path, self.gate_baseline, self.output)

    def test_baseline_requires_matching_provenance_fingerprint(self):
        self.make_provenance(fingerprint="different")
        with self.assertRaises(ValueError):
            build_baseline(self.coverage_path, self.provenance_path, self.gate_baseline, self.output)

    def test_baseline_has_required_schema_and_writes_atomically(self):
        result = build_baseline(self.coverage_path, self.provenance_path, self.gate_baseline, self.output)
        self.assertEqual(result["schema"], "coverage-release-chain-93-baseline-v1")
        self.assertEqual(result["commit_sha"], "abc123def456")
        self.assertEqual(result["source_fingerprint"], "fixture-fingerprint")
        self.assertEqual(result["generated_at"], "2023-11-14T22:13:20+00:00")
        for key in ("chain_floor_at_start", "total_statements", "total_missing", "modules", "generated_at"):
            self.assertIn(key, result)
        self.assertTrue(self.output.is_file())
        self.assertEqual(json.loads(self.output.read_text()), result)
        self.assertFalse(list(self.output.parent.glob(".coverage-release93-*")))
        self.assertNotIn(str(self.root), self.output.read_text(encoding="utf-8"))

    def test_gap_table_uses_real_tools_analysis_and_required_gap_fields(self):
        result = build_gap_table(self.coverage_path, self.root, "fixture-fingerprint")
        self.assertEqual(result["schema"], "coverage-release-chain-93-gap-table-v1")
        self.assertEqual(result["total_statements"], 4)
        self.assertEqual(result["total_missing"], 2)
        self.assertEqual(len(result["gaps"]), 2)
        for gap in result["gaps"]:
            self.assertEqual(gap["path"], "tools/release_fixture.py")
            self.assertIsInstance(gap["missing_line"], int)
            for key in ("owner_qualname", "execution_shape", "countable", "task_id", "risk", "planned_test"):
                self.assertIn(key, gap)

    def test_gap_table_assigns_approved_probe_module_to_task_5(self):
        source = self.tools / "input_latency_probe.py"
        source.write_text(
            "def covered(value):\n    return value + 1\n\ndef uncovered(value):\n    return value - 1\n",
            encoding="utf-8",
        )
        data = coverage.CoverageData(basename=str(self.coverage_path))
        data.add_lines({str(source): [1, 2, 3]})
        data.write()
        result = build_gap_table(self.coverage_path, self.root, "fixture-fingerprint")
        self.assertTrue(result["gaps"])
        self.assertTrue(all(row["task_id"] == "task-5" for row in result["gaps"]))

    def test_invalid_source_reports_coverage_analysis_error(self):
        self.source.write_text("def broken(:\n", encoding="utf-8")
        with self.assertRaisesRegex(ValueError, "coverage analysis failed"):
            build_gap_table(self.coverage_path, self.root, "fixture-fingerprint")

    def test_gap_table_rejects_source_fingerprint_mismatch(self):
        with self.assertRaises(ValueError):
            build_gap_table(self.coverage_path, self.root, "not-the-source")

    def test_gap_table_requires_tools_data(self):
        data = coverage.CoverageData(basename=str(self.coverage_path))
        data.add_lines({str(self.root / "other.py"): [1]})
        data.write()
        with self.assertRaises(ValueError):
            build_gap_table(self.coverage_path, self.root, "fixture-fingerprint")

    def test_atomic_write_failure_does_not_leave_partial_output(self):
        with patch("tests._coverage_release93_support.os.replace", side_effect=OSError("replace failed")):
            with self.assertRaises(OSError):
                build_baseline(self.coverage_path, self.provenance_path, self.gate_baseline, self.output)
        self.assertFalse(self.output.exists())
        self.assertFalse(list(self.output.parent.glob(".coverage-release93-*")))


if __name__ == "__main__":
    unittest.main()
