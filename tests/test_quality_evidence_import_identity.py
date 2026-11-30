"""Regression coverage for the release-tool module identity convention."""
import importlib.util
import subprocess
import sys
from pathlib import Path

from tests._base import SFCase


class QualityEvidenceImportIdentityTests(SFCase):
    def test_runner_removes_tool_alias_when_canonical_module_is_loaded(self):
        root = Path(__file__).resolve().parents[1]
        tool_path = root / "tools" / "release_identity.py"
        alias_spec = importlib.util.spec_from_file_location("release_identity", tool_path)
        alias = importlib.util.module_from_spec(alias_spec)
        sys.modules[alias_spec.name] = alias
        alias_spec.loader.exec_module(alias)
        from tools import release_identity as canonical
        from tools import test_runner as runner

        self.assertIsNot(alias, canonical)
        self.assertIn("release_identity", sys.modules)
        self.assertIs(sys.modules["tools.release_identity"], canonical)

        runner._cleanup_tool_aliases()  # discipline-ok(R5): test must invoke the runner's cache-isolation seam directly

        self.assertNotIn("release_identity", sys.modules)
        self.assertIs(sys.modules["tools.release_identity"], canonical)

    def test_mypy_sees_quality_evidence_under_one_module_name(self):
        root = Path(__file__).resolve().parents[1]
        tool_files = sorted(str(path.relative_to(root)) for path in (root / "tools").glob("*.py"))
        result = subprocess.run(
            [
                str(root / ".venv" / "bin" / "python3"),
                "-m",
                "mypy",
                "--no-error-summary",
                "--check-untyped-defs",
                "--ignore-missing-imports",
                "--follow-imports=silent",
                *tool_files,
            ],
            cwd=root,
            capture_output=True,
            text=True,
        )
        output = result.stdout + result.stderr
        self.assertNotIn("Source file found twice under different module names", output)
        self.assertNotIn('"quality_evidence" and "tools.quality_evidence"', output)
