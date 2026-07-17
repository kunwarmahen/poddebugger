"""Tests for the script toolbox (Stage 16D — HLD §20.6)."""

from __future__ import annotations

import tempfile
import unittest
from pathlib import Path

from poddebugger import experience
from poddebugger.remediation import script_hash

SIG = {"platform": "podman", "classification": "ConfigError",
       "keywords": ["good", "flag", "env"]}


def _record(script="nc -z db 5432 && echo open", language="bash",
            purpose="probe", sig=SIG):
    return experience.make_tool_record(sig, language=language,
                                       script=script, purpose=purpose)


class MakeToolRecordTest(unittest.TestCase):
    def test_builds_a_hashed_record(self):
        rec = _record()
        self.assertIsNotNone(rec)
        self.assertEqual(rec.script_hash,
                         script_hash("bash", "nc -z db 5432 && echo open"))
        self.assertEqual(rec.classification, "ConfigError")
        self.assertEqual(rec.uses, 1)
        self.assertEqual(rec.wins, 0)

    def test_empty_script_refused(self):
        self.assertIsNone(_record(script="   "))

    def test_script_the_redactor_would_alter_is_refused(self):
        # An IP address would be masked by redact_query — refusing beats
        # storing a corrupted script.
        self.assertIsNone(_record(script="curl http://10.0.0.5:8080/health"))

    def test_script_with_secret_assignment_is_refused(self):
        self.assertIsNone(_record(script="export DB_PASSWORD=hunter2"))

    def test_unknown_purpose_coerces_to_probe(self):
        rec = _record(purpose="build")
        self.assertEqual(rec.purpose, "probe")


class ToolScoreTest(unittest.TestCase):
    def test_matching_signature_scores_over_the_bar(self):
        rec = _record()
        self.assertGreaterEqual(experience.tool_score(rec, SIG), 3)

    def test_unrelated_signature_scores_low(self):
        rec = _record()
        other = {"platform": "kubernetes", "classification": "OOMKilled",
                 "keywords": ["memory", "limit"]}
        self.assertLess(experience.tool_score(rec, other), 3)


class ToolStoreTest(unittest.TestCase):
    def test_round_trip_and_sibling_dir(self):
        with tempfile.TemporaryDirectory() as tmp:
            store = experience.ToolStore(tmp)
            self.assertTrue(str(store.path).endswith("tools"))
            store.save_or_bump(_record(), win=True)
            (rec,) = store.load_all()
            self.assertEqual(rec.wins, 1)
            self.assertEqual(rec.uses, 1)

    def test_same_hash_bumps_instead_of_duplicating(self):
        with tempfile.TemporaryDirectory() as tmp:
            store = experience.ToolStore(tmp)
            store.save_or_bump(_record(), win=False)
            store.save_or_bump(_record(), win=True)
            (rec,) = store.load_all()
            self.assertEqual(rec.uses, 2)
            self.assertEqual(rec.wins, 1)

    def test_find_similar_applies_the_recall_bar(self):
        with tempfile.TemporaryDirectory() as tmp:
            store = experience.ToolStore(tmp)
            store.save_or_bump(_record(), win=True)
            self.assertEqual(len(store.find_similar(SIG)), 1)
            other = {"platform": "kubernetes",
                     "classification": "OOMKilled", "keywords": []}
            self.assertEqual(store.find_similar(other), [])

    def test_incident_store_does_not_see_tools(self):
        with tempfile.TemporaryDirectory() as tmp:
            experience.ToolStore(tmp).save_or_bump(_record(), win=True)
            self.assertEqual(experience.ExperienceStore(tmp).load_all(), [])


class EngineToolFlowTest(unittest.TestCase):
    """Recall lands in the Coder's prompt; clean-exit scripts are
    recorded with the run's outcome. Uses the solve fakes."""

    def _run_solve(self, tmp, store_dir, coder_script,
                   recall_seed=None):
        import json as _json
        import os
        from unittest import mock

        from poddebugger.approvals import AutoApproveGate
        from poddebugger.scaffold.engine import InvestigationEngine
        from tests.test_scaffold_solve import (
            ANALYZE, CODE, REF, _SolveLLM, _SolveProvider)
        from poddebugger import remediation

        tool_store = experience.ToolStore(store_dir)
        if recall_seed is not None:
            tool_store.save_or_bump(recall_seed, win=True)

        captured = {}

        class _CaptureLLM(_SolveLLM):
            def complete(self, system, user):
                if "ROLE: Coder" in system:
                    captured["coder_prompt"] = user
                return super().complete(system, user)

        remediation.CATALOG.pop("script", None)
        remediation.enable_script_action()
        try:
            llm = _CaptureLLM([ANALYZE, CODE], [], coder=[coder_script])
            with mock.patch("poddebugger.remediation.time.sleep",
                            lambda *a, **k: None), \
                 mock.patch.dict(os.environ,
                                 {"PODDEBUGGER_STATE_DIR": str(tmp)}):
                eng = InvestigationEngine(
                    _SolveProvider(), llm, workspace_base=Path(tmp) / "runs",
                    remediation_enabled=True, gate=AutoApproveGate(),
                    coder_enabled=True, learning_enabled=True,
                    experience_store=experience.ExperienceStore(store_dir))
                eng._tool_store = tool_store
                out = eng.solve(REF, max_risk="high", verify_wait=1)
            return out, tool_store, captured
        finally:
            remediation.CATALOG.pop("script", None)

    def test_successful_fix_script_is_remembered_as_a_winning_tool(self):
        coder_fix = {"language": "bash", "script": "echo GOOD > /etc/flag",
                     "purpose": "fix", "rationale": "set the flag"}
        with tempfile.TemporaryDirectory() as tmp:
            out, store, _ = self._run_solve(tmp, Path(tmp) / "exp", coder_fix)
            self.assertEqual(out["outcome"], "resolved")
            (rec,) = store.load_all()
            self.assertEqual(rec.script, "echo GOOD > /etc/flag")
            self.assertEqual(rec.purpose, "fix")
            self.assertEqual(rec.wins, 1)

    def test_recalled_tool_reaches_the_coder_prompt(self):
        seed = experience.make_tool_record(
            {"platform": "podman", "classification": "ConfigError",
             "keywords": ["good", "flag"]},
            language="bash", script="echo GOOD > /etc/flag", purpose="fix")
        coder_fix = {"language": "bash", "script": "echo GOOD > /etc/flag",
                     "purpose": "fix", "rationale": "reuse the known fix"}
        with tempfile.TemporaryDirectory() as tmp:
            out, store, captured = self._run_solve(
                tmp, Path(tmp) / "exp", coder_fix, recall_seed=seed)
            self.assertEqual(out["outcome"], "resolved")
            self.assertIn("similar past incidents", captured["coder_prompt"])
            self.assertIn("echo GOOD > /etc/flag", captured["coder_prompt"])
            # the reused script's record was bumped, not duplicated
            (rec,) = store.load_all()
            self.assertEqual(rec.uses, 2)
            self.assertEqual(rec.wins, 2)


if __name__ == "__main__":
    unittest.main()
