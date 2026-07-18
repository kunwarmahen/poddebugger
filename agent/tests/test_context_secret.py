"""Tests for --context-secret redaction (IMPROVEMENTS §1.3)."""

from __future__ import annotations

import io
import json
import os
import tempfile
import unittest
from contextlib import redirect_stderr
from pathlib import Path
from unittest import mock

from poddebugger.scaffold.engine import InvestigationEngine
from poddebugger.approvals import AutoApproveGate

from tests.test_scaffold_solve import ANALYZE, FIX, REF, _SolveLLM, _SolveProvider

SECRET = "hunter2-super-secret"
GOOD_SECRET_FIX = {"action": "set-env",
                   "params": {"container": "app",
                              "env": {"GOOD": "1", "APP_TOKEN": SECRET}},
                   "rationale": "set token", "confidence": 0.9}

_state_dir = tempfile.mkdtemp(prefix="pd-secret-state-")


def setUpModule():
    global _patches
    _patches = [
        mock.patch("poddebugger.remediation.time.sleep", lambda *a, **k: None),
        mock.patch.dict(os.environ, {"PODDEBUGGER_STATE_DIR": _state_dir}),
    ]
    for p in _patches:
        p.start()


def tearDownModule():
    for p in _patches:
        p.stop()


class _CaptureLLM(_SolveLLM):
    def __init__(self, *a, **k):
        super().__init__(*a, **k)
        self.remediator_prompt = ""

    def complete(self, system, user):
        if "ROLE: Remediator" in system:
            self.remediator_prompt = user
        return super().complete(system, user)


class SecretRedactionTest(unittest.TestCase):
    def _solve(self, tmp, verbose=False):
        llm = _CaptureLLM([ANALYZE, FIX], [GOOD_SECRET_FIX])
        eng = InvestigationEngine(
            _SolveProvider(), llm, workspace_base=Path(tmp),
            remediation_enabled=True, gate=AutoApproveGate(),
            context={"APP_TOKEN": SECRET}, secret_values=[SECRET],
            verbose=verbose)
        out = eng.solve(REF, max_risk="medium", verify_wait=1)
        return eng, llm, out

    def test_workspace_trail_is_redacted(self):
        with tempfile.TemporaryDirectory() as tmp:
            eng, llm, out = self._solve(tmp)
            self.assertEqual(out["outcome"], "resolved")
            # Force secret-bearing content into the state (a probe output
            # or failed-fix evidence would carry it in real runs) and
            # commit — the workspace boundary must scrub it.
            eng.state.add_evidence("token observed in env dump",
                                   detail=f"APP_TOKEN={SECRET}")
            eng.workspace.commit(eng.state, "post-run check")
            state_json = (eng.workspace.path / "state.json").read_text()
            state_md = (eng.workspace.path / "state.md").read_text()
        self.assertNotIn(SECRET, state_json)
        self.assertNotIn(SECRET, state_md)
        self.assertIn("APP_TOKEN=***", state_json)

    def test_llm_prompt_keeps_the_real_value(self):
        # Redaction is an OUTPUT boundary — the whole point of the value
        # is that the Remediator can use it.
        with tempfile.TemporaryDirectory() as tmp:
            _, llm, _ = self._solve(tmp)
        self.assertIn(SECRET, llm.remediator_prompt)

    def test_verbose_log_is_redacted(self):
        buf = io.StringIO()
        with tempfile.TemporaryDirectory() as tmp, redirect_stderr(buf):
            eng, _, _ = self._solve(tmp, verbose=True)
            eng._log(f"pretend a proposal leaked {SECRET} into the log")
        text = buf.getvalue()
        self.assertNotIn(SECRET, text)
        self.assertIn("***", text)

    def test_redact_secrets_helper(self):
        with tempfile.TemporaryDirectory() as tmp:
            eng = InvestigationEngine(
                _SolveProvider(), _SolveLLM([], []), workspace_base=Path(tmp),
                secret_values=[SECRET, "short"])
        self.assertEqual(eng.redact_secrets(f"x {SECRET} y short z"),
                         "x *** y *** z")
        # no secrets configured -> no-op
        with tempfile.TemporaryDirectory() as tmp:
            eng2 = InvestigationEngine(
                _SolveProvider(), _SolveLLM([], []), workspace_base=Path(tmp))
        self.assertEqual(eng2.redact_secrets("anything"), "anything")


class CliParsingTest(unittest.TestCase):
    def test_context_secret_flag_parses_on_both_commands(self):
        from poddebugger.cli import build_parser
        p = build_parser()
        a = p.parse_args(["analyze", "x", "--context-secret", "K=v"])
        self.assertEqual(a.context_secret, ["K=v"])
        s = p.parse_args(["solve", "x", "--context-secret", "K=v",
                          "--context", "A=b"])
        self.assertEqual(s.context_secret, ["K=v"])
        self.assertEqual(s.context, ["A=b"])


class WorkspaceRedactorTest(unittest.TestCase):
    def test_failing_redactor_fails_closed(self):
        from poddebugger.scaffold.workspace import Workspace
        from poddebugger.scaffold.state import InvestigationState

        with tempfile.TemporaryDirectory() as tmp:
            ws = Workspace.create("t", base=Path(tmp))

            def boom(text):
                raise RuntimeError("broken redactor")

            ws.redactor = boom
            ws.commit(InvestigationState(target="t"), "msg")
            # nothing unredacted was written
            self.assertFalse((ws.path / "state.json").exists())


if __name__ == "__main__":
    unittest.main()
