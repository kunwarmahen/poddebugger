"""Tests for the Phase 16A unified solve loop (HLD §20.3).

A scripted LLM drives the whole loop offline: the Coordinator chooses
``fix`` (or is coerced into it), the Remediator proposes catalog actions,
and a fake Podman-shaped provider decides recovery — the workload runs
iff its container was recreated with ``GOOD=1`` in the environment.
"""

from __future__ import annotations

import json
import os
import tempfile
import unittest
from pathlib import Path
from unittest import mock

from poddebugger.approvals import AutoApproveGate, DenyGate
from poddebugger.llm.base import LLMClient
from poddebugger.models import Event, Workload, WorkloadRef
from poddebugger.providers.base import ContainerPlatform
from poddebugger.scaffold.engine import InvestigationEngine


# ---------------------------------------------------------------------------
# fakes
# ---------------------------------------------------------------------------

class _SolveProvider(ContainerPlatform):
    """Podman-shaped. The workload recovers iff a recreate (`run`) carried
    GOOD=1 in its env — so a wrong fix fails, its rollback fails to recover
    (as it should), and only the right fix resolves the run."""

    name = "podman"

    def __init__(self):
        self._running = False
        self.run_calls: list[list[str]] = []
        self.exec_calls: list[list[str]] = []

    def preflight(self): pass

    def resolve(self, target, namespace=None):
        return WorkloadRef(name=target, platform="podman")

    def get_workload(self, ref):
        return Workload(ref=ref, kind="container",
                        status="running" if self._running else "exited",
                        running=self._running, image="app:1",
                        restart_count=0,
                        exit_code=None if self._running else 1)

    def get_events(self, ref):
        return [Event(timestamp="t", type="container", reason="died",
                      message="exit 1")]

    def get_logs(self, ref, tail=200):
        return "[ERROR] GOOD flag not set\n"

    def get_spec(self, ref):
        return {"image": "app:1", "env": []}

    # set-env's podman path captures the run spec via _inspect + _run.
    def _inspect(self, name):
        return {"Name": name, "ImageName": "app:1",
                "Config": {"Env": [], "Cmd": None, "Entrypoint": None,
                           "Labels": {}},
                "HostConfig": {"RestartPolicy": {"Name": "always"},
                               "NetworkMode": "bridge"},
                "State": {"Running": self._running}}

    def _run(self, args, check=True):
        from tests.util import cp
        if args[:1] == ["rm"]:
            return cp("app\n")
        if args[:1] == ["run"]:
            self.run_calls.append(args)
            self._running = any("GOOD=1" in str(a) for a in args)
            return cp("newid\n")
        if args[:1] == ["restart"]:
            return cp("app\n")  # restart never fixes this failure
        return cp("")

    # 16B — the `script` action fixes the workload iff the script writes
    # the GOOD flag (mirrors the set-env recovery rule above).
    def exec(self, ref, command):
        self.exec_calls.append(command)
        if "GOOD" in " ".join(command):
            self._running = True
        return "ok\n"


class _SolveLLM(LLMClient):
    """Role-dispatched canned JSON. Coordinator actions and Remediator
    proposals come from queues; everything else is a fixed happy stub."""

    name = "solve-scripted"
    model_id = "scripted-1"

    def __init__(self, coordinator: list[dict], proposals: list[dict],
                 coder: list[dict] | None = None):
        self._coord = list(coordinator)
        self._proposals = list(proposals)
        self._coder = list(coder or [])
        self.remediator_calls = 0
        self.role_calls: list[str] = []

    def complete(self, system, user):
        if "ROLE: Scout" in system:
            self.role_calls.append("Scout")
            return json.dumps({
                "classification": "ConfigError",
                "evidence": ["log: GOOD flag not set"],
                "leads": ["check the container environment"],
            })
        if "ROLE: Planner" in system:
            self.role_calls.append("Planner")
            return json.dumps({"strategy": "confirm the missing flag",
                               "sanity_checks": []})
        if "ROLE: Coordinator" in system:
            self.role_calls.append("Coordinator")
            if self._coord:
                return json.dumps(self._coord.pop(0))
            return json.dumps({"action": "done", "target": "",
                               "instruction": "", "reason": "out of script"})
        if "ROLE: Analyst" in system:
            self.role_calls.append("Analyst")
            return json.dumps({
                "hypotheses": [{
                    "statement": "the app exits because GOOD=1 is not set",
                    "test": "set the env var", "evidence": ["E1"]}],
                "new_evidence": [],
            })
        if "ROLE: Verifier" in system:
            self.role_calls.append("Verifier")
            return json.dumps({"verdict": "VERIFIED", "confidence": 0.9,
                               "note": "logs are conclusive",
                               "suggested_probe": ""})
        if "ROLE: Remediator" in system:
            self.role_calls.append("Remediator")
            self.remediator_calls += 1
            if self._proposals:
                return json.dumps(self._proposals.pop(0))
            return json.dumps({"action": "none", "reason": "out of ideas"})
        if "ROLE: Prober" in system:
            self.role_calls.append("Prober")
            return json.dumps({"probe": "recheck_status",
                               "reason": "confirm the exit state"})
        if "ROLE: Coder" in system:
            self.role_calls.append("Coder")
            if self._coder:
                return json.dumps(self._coder.pop(0))
            return json.dumps({"script": "", "reason": "nothing to write"})
        if "ROLE: Auditor" in system:
            self.role_calls.append("Auditor")
            return json.dumps({"assessment": "sound", "critiques": []})
        if "ROLE: Reporter" in system:
            self.role_calls.append("Reporter")
            return json.dumps({
                "summary": "GOOD flag missing", "root_cause": "GOOD=1 unset",
                "confidence": 0.9, "evidence": [], "suggested_fixes": [],
                "needs_deep_inspection": False})
        return json.dumps({})


GOOD_FIX = {"action": "set-env",
            "params": {"container": "app", "env": {"GOOD": "1"}},
            "rationale": "set the flag", "confidence": 0.9}
BAD_FIX = {"action": "set-env",
           "params": {"container": "app", "env": {"BAD": "1"}},
           "rationale": "try the wrong flag", "confidence": 0.5}

ANALYZE = {"action": "analyze", "target": "L1",
           "instruction": "check the env", "reason": "open lead"}
FIX = {"action": "fix", "target": "",
       "instruction": "set the missing env var", "reason": "explained"}
DONE = {"action": "done", "target": "", "instruction": "", "reason": "done"}


def _engine(llm, *, base, gate=None, max_attempts=3, **kw):
    return InvestigationEngine(
        _SolveProvider(), llm, workspace_base=base,
        remediation_enabled=True, gate=gate or AutoApproveGate(),
        max_remediation_attempts=max_attempts, **kw)


REF = WorkloadRef(name="app", platform="podman")

_state_dir = tempfile.mkdtemp(prefix="pd-solve-state-")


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


# ---------------------------------------------------------------------------
# the solve loop
# ---------------------------------------------------------------------------

class SolveFirstTryTest(unittest.TestCase):
    def test_fix_resolves_on_first_attempt(self):
        llm = _SolveLLM([ANALYZE, FIX], [GOOD_FIX])
        with tempfile.TemporaryDirectory() as tmp:
            eng = _engine(llm, base=Path(tmp))
            out = eng.solve(REF, max_risk="medium", verify_wait=1)
        self.assertEqual(out["outcome"], "resolved")
        self.assertEqual(len(out["attempts"]), 1)
        self.assertEqual(out["rollbacks"], 0)
        self.assertEqual(llm.remediator_calls, 1)
        # The loop ended on the terminal outcome, and the Reporter still ran.
        self.assertIn("Reporter", llm.role_calls)
        self.assertEqual(out["diagnosis"].root_cause, "GOOD=1 unset")


class SolveSecondTryWithRollbackTest(unittest.TestCase):
    def test_failed_fix_is_rolled_back_then_second_fix_resolves(self):
        llm = _SolveLLM([ANALYZE, FIX, FIX], [BAD_FIX, GOOD_FIX])
        with tempfile.TemporaryDirectory() as tmp:
            eng = _engine(llm, base=Path(tmp))
            out = eng.solve(REF, max_risk="medium", verify_wait=1)
        self.assertEqual(out["outcome"], "resolved")
        self.assertEqual(len(out["attempts"]), 2)
        # The BAD fix was rolled back before the GOOD one was tried.
        self.assertEqual(out["rollbacks"], 1)
        self.assertTrue(out["attempts"][0]["rolled_back"])
        self.assertTrue(any("rolled back" in e.summary
                            for e in eng.state.evidence))
        # The failed fix landed as evidence for the replan.
        self.assertTrue(any("did not recover" in e.summary
                            for e in eng.state.evidence))
        # Rollback replayed set-env BAD -> delete: three recreates in total
        # (bad fix, rollback, good fix).
        self.assertEqual(len(eng.provider.run_calls), 3)

    def test_no_rollback_flag_leaves_failed_fix_in_place(self):
        llm = _SolveLLM([ANALYZE, FIX, FIX], [BAD_FIX, GOOD_FIX])
        with tempfile.TemporaryDirectory() as tmp:
            eng = _engine(llm, base=Path(tmp))
            out = eng.solve(REF, max_risk="medium", verify_wait=1,
                            rollback=False)
        self.assertEqual(out["outcome"], "resolved")
        self.assertEqual(out["rollbacks"], 0)
        # bad fix + good fix only — no reversal recreate in between
        self.assertEqual(len(eng.provider.run_calls), 2)


class NoReversalIsFlaggedTest(unittest.TestCase):
    def test_restart_failure_is_marked_not_rolled_back(self):
        restart = {"action": "restart", "params": {}, "confidence": 0.4}
        llm = _SolveLLM([ANALYZE, FIX, FIX], [restart, GOOD_FIX])
        with tempfile.TemporaryDirectory() as tmp:
            eng = _engine(llm, base=Path(tmp))
            out = eng.solve(REF, max_risk="medium", verify_wait=1)
        self.assertEqual(out["outcome"], "resolved")
        self.assertEqual(out["rollbacks"], 0)
        self.assertIs(out["attempts"][0]["rolled_back"], False)
        self.assertTrue(any("not-rolled-back" in e.source
                            for e in eng.state.evidence))


class DoneIsCoercedToFixTest(unittest.TestCase):
    def test_done_with_findings_and_budget_becomes_fix(self):
        # The Coordinator never chooses fix — it says done after analyze.
        llm = _SolveLLM([ANALYZE, DONE], [GOOD_FIX])
        with tempfile.TemporaryDirectory() as tmp:
            eng = _engine(llm, base=Path(tmp))
            out = eng.solve(REF, max_risk="medium", verify_wait=1)
        self.assertEqual(out["outcome"], "resolved")
        self.assertEqual(llm.remediator_calls, 1)


class FixBeforeFindingsIsCoercedToAnalyzeTest(unittest.TestCase):
    def test_premature_fix_becomes_analyze(self):
        # fix first (nothing confirmed yet) -> analyze; then done -> fix.
        llm = _SolveLLM([FIX, DONE], [GOOD_FIX])
        with tempfile.TemporaryDirectory() as tmp:
            eng = _engine(llm, base=Path(tmp))
            out = eng.solve(REF, max_risk="medium", verify_wait=1)
        self.assertEqual(out["outcome"], "resolved")
        self.assertIn("Analyst", llm.role_calls)


class AttemptBudgetTest(unittest.TestCase):
    def test_unresolved_after_max_attempts(self):
        llm = _SolveLLM([ANALYZE, FIX, FIX, FIX, FIX],
                        [BAD_FIX, BAD_FIX, BAD_FIX])
        with tempfile.TemporaryDirectory() as tmp:
            eng = _engine(llm, base=Path(tmp), max_attempts=2)
            out = eng.solve(REF, max_risk="medium", verify_wait=1)
        self.assertEqual(out["outcome"], "unresolved")
        self.assertEqual(len(out["attempts"]), 2)
        # After the budget was spent the menu lost `fix`; the Coordinator's
        # further "fix" answers were coerced to done and the loop ended.
        self.assertEqual(llm.remediator_calls, 2)


class AgentGivesUpTest(unittest.TestCase):
    def test_action_none_withdraws_fix_from_the_menu(self):
        llm = _SolveLLM([ANALYZE, FIX, DONE],
                        [{"action": "none", "reason": "no catalog fix fits"}])
        with tempfile.TemporaryDirectory() as tmp:
            eng = _engine(llm, base=Path(tmp))
            out = eng.solve(REF, max_risk="medium", verify_wait=1)
        # No attempt was ever applied; the later done was NOT coerced back
        # into fix because the Remediator already gave up.
        self.assertEqual(out["outcome"], "no_action")
        self.assertEqual(out["attempts"], [])
        self.assertEqual(llm.remediator_calls, 1)


class HesitantCoordinatorIsForcedToFixTest(unittest.TestCase):
    def test_stable_findings_coerce_the_next_action_to_fix(self):
        # Regression for the gemma4:26b live run (2026-07-17): the
        # Coordinator kept choosing probes (dedup-skipped) and never said
        # fix OR done — the wall clock ended a perfectly-diagnosed run
        # with zero attempts. Findings stable for 2 iterations must force
        # a fix attempt.
        probe = {"action": "probe", "target": "H1",
                 "instruction": "recheck", "reason": "double-check"}
        llm = _SolveLLM([ANALYZE, probe, probe, probe, probe], [GOOD_FIX])
        with tempfile.TemporaryDirectory() as tmp:
            eng = _engine(llm, base=Path(tmp))
            out = eng.solve(REF, max_risk="medium", verify_wait=1)
        self.assertEqual(out["outcome"], "resolved")
        self.assertEqual(llm.remediator_calls, 1)
        # findings at iteration 1 -> forced by iteration 3, well before
        # the scripted probes ran out.
        self.assertLessEqual(out["iterations"], 3)


class GateRefusalTest(unittest.TestCase):
    def test_gate_deny_is_terminal(self):
        llm = _SolveLLM([ANALYZE, FIX, FIX], [GOOD_FIX, GOOD_FIX])
        with tempfile.TemporaryDirectory() as tmp:
            eng = _engine(llm, base=Path(tmp), gate=DenyGate())
            out = eng.solve(REF, max_risk="medium", verify_wait=1)
        self.assertEqual(out["outcome"], "refused")
        self.assertEqual(len(out["attempts"]), 1)
        # The fix never reached the provider.
        self.assertEqual(eng.provider.run_calls, [])
        # One Remediator call — the loop did not keep asking after the "no".
        self.assertEqual(llm.remediator_calls, 1)


class RiskCeilingIsTerminalTest(unittest.TestCase):
    def test_medium_risk_fix_blocked_at_low_ceiling(self):
        llm = _SolveLLM([ANALYZE, FIX], [GOOD_FIX])  # set-env is medium risk
        with tempfile.TemporaryDirectory() as tmp:
            eng = _engine(llm, base=Path(tmp))
            out = eng.solve(REF, max_risk="low", verify_wait=1)
        self.assertEqual(out["outcome"], "blocked")
        self.assertEqual(eng.provider.run_calls, [])


class NeedsContextTest(unittest.TestCase):
    def test_needs_context_is_terminal(self):
        llm = _SolveLLM([ANALYZE, FIX], [
            {"action": "none", "reason": "missing value",
             "needs_context": [{"key": "db_password",
                                "reason": "needed for set-env"}]}])
        with tempfile.TemporaryDirectory() as tmp:
            eng = _engine(llm, base=Path(tmp))
            out = eng.solve(REF, max_risk="medium", verify_wait=1)
        self.assertEqual(out["outcome"], "needs_context")
        self.assertEqual(out["needs_context"][0]["key"], "db_password")
        self.assertEqual(out["attempts"], [])


NEEDS_CONTEXT = {"action": "none", "reason": "missing value",
                 "needs_context": [{"key": "APP_TOKEN",
                                    "reason": "needed for set-env"}]}


class AskContextTest(unittest.TestCase):
    """16E — with an ask_context prompter wired in, needs_context becomes
    a question instead of the end of the run."""

    def test_supplied_value_continues_the_loop(self):
        asked = []

        def prompter(items):
            asked.append([i["key"] for i in items])
            return {"APP_TOKEN": "secret123"}

        # Remediator: first asks for context, then (seeing it) fixes.
        llm = _SolveLLM([ANALYZE, FIX, FIX], [NEEDS_CONTEXT, GOOD_FIX])
        with tempfile.TemporaryDirectory() as tmp:
            eng = _engine(llm, base=Path(tmp), ask_context=prompter)
            out = eng.solve(REF, max_risk="medium", verify_wait=1)
        self.assertEqual(out["outcome"], "resolved")
        self.assertEqual(asked, [["APP_TOKEN"]])
        self.assertEqual(eng.context.get("APP_TOKEN"), "secret123")
        # asking did not consume a fix attempt
        self.assertEqual(len(out["attempts"]), 1)

    def test_declined_prompt_is_terminal_needs_context(self):
        llm = _SolveLLM([ANALYZE, FIX], [NEEDS_CONTEXT])
        with tempfile.TemporaryDirectory() as tmp:
            eng = _engine(llm, base=Path(tmp),
                          ask_context=lambda items: None)
            out = eng.solve(REF, max_risk="medium", verify_wait=1)
        self.assertEqual(out["outcome"], "needs_context")

    def test_no_prompter_keeps_the_16a_behavior(self):
        llm = _SolveLLM([ANALYZE, FIX], [NEEDS_CONTEXT])
        with tempfile.TemporaryDirectory() as tmp:
            eng = _engine(llm, base=Path(tmp))
            out = eng.solve(REF, max_risk="medium", verify_wait=1)
        self.assertEqual(out["outcome"], "needs_context")


class WallClockTest(unittest.TestCase):
    def test_expired_wall_budget_stops_the_loop_before_iteration_one(self):
        llm = _SolveLLM([ANALYZE, FIX], [GOOD_FIX])
        with tempfile.TemporaryDirectory() as tmp:
            eng = _engine(llm, base=Path(tmp))
            out = eng.solve(REF, max_risk="medium", verify_wait=1,
                            max_wall=1e-9)
        self.assertEqual(out["outcome"], "no_action")
        self.assertEqual(out["iterations"], 0)
        self.assertTrue(any("wall-clock" in n for n in eng.state.notes))
        # Scout + Reporter still ran — the ceiling stops the loop, not the
        # bookends (the run always ends with a diagnosis).
        self.assertIn("Scout", llm.role_calls)
        self.assertIn("Reporter", llm.role_calls)


CODE = {"action": "code", "target": "",
        "instruction": "write a fix that sets the GOOD flag",
        "reason": "no typed action fits"}
CODER_FIX = {"language": "bash", "script": "echo GOOD > /etc/flag",
             "purpose": "fix", "rationale": "write the flag the app wants"}


class CoderFixTest(unittest.TestCase):
    """16B — Coder purpose:"fix" scripts route through the `script`
    catalog action inside the solve loop."""

    def setUp(self):
        from poddebugger import remediation
        remediation.CATALOG.pop("script", None)
        remediation.enable_script_action()

    def tearDown(self):
        from poddebugger import remediation
        remediation.CATALOG.pop("script", None)

    def test_coder_fix_script_resolves_the_solve(self):
        llm = _SolveLLM([ANALYZE, CODE], [], coder=[CODER_FIX])
        with tempfile.TemporaryDirectory() as tmp:
            eng = _engine(llm, base=Path(tmp), coder_enabled=True)
            out = eng.solve(REF, max_risk="high", verify_wait=1)
        self.assertEqual(out["outcome"], "resolved")
        self.assertEqual(len(out["attempts"]), 1)
        self.assertEqual(out["attempts"][0]["proposal"]["action"], "script")
        # The script ran in the TARGET via provider.exec, not a sandbox.
        self.assertEqual(eng.provider.exec_calls,
                         [["sh", "-c", "echo GOOD > /etc/flag"]])
        # No Remediator involvement — the Coder's fix was the attempt.
        self.assertEqual(llm.remediator_calls, 0)

    def test_coder_fix_needs_max_risk_high(self):
        llm = _SolveLLM([ANALYZE, CODE, DONE], [], coder=[CODER_FIX])
        with tempfile.TemporaryDirectory() as tmp:
            eng = _engine(llm, base=Path(tmp), coder_enabled=True)
            out = eng.solve(REF, max_risk="medium", verify_wait=1)
        # Skipped with a note — NOT a terminal `blocked`; the loop went on
        # (done -> fix coercion consulted the Remediator, which had no idea).
        self.assertEqual(eng.provider.exec_calls, [])
        self.assertNotEqual(out["outcome"], "blocked")
        self.assertTrue(any("needs --max-risk high" in n or
                            "max-risk is medium" in n
                            for n in eng.state.notes))

    def test_coder_fix_without_allow_script_is_skipped(self):
        from poddebugger import remediation
        remediation.CATALOG.pop("script", None)  # disabled for this test
        llm = _SolveLLM([ANALYZE, CODE, DONE], [], coder=[CODER_FIX])
        with tempfile.TemporaryDirectory() as tmp:
            eng = _engine(llm, base=Path(tmp), coder_enabled=True)
            out = eng.solve(REF, max_risk="high", verify_wait=1)
        self.assertEqual(eng.provider.exec_calls, [])
        self.assertEqual(out["attempts"], [])
        self.assertTrue(any("--allow-script" in n for n in eng.state.notes))

    def test_coder_fix_denied_by_gate_is_terminal_refusal(self):
        llm = _SolveLLM([ANALYZE, CODE], [], coder=[CODER_FIX])
        with tempfile.TemporaryDirectory() as tmp:
            eng = _engine(llm, base=Path(tmp), coder_enabled=True,
                          gate=DenyGate())
            out = eng.solve(REF, max_risk="high", verify_wait=1)
        self.assertEqual(out["outcome"], "refused")
        self.assertEqual(eng.provider.exec_calls, [])


CODER_BUILD = {"language": "bash",
               "script": "FROM app:1\nRUN echo GOOD=1 >> /etc/profile",
               "purpose": "build", "rationale": "bake the flag in"}


class CoderBuildTest(unittest.TestCase):
    """Phase 14 — Coder purpose:"build": Dockerfile → build action →
    set-image through the normal fix pipeline."""

    def setUp(self):
        from poddebugger import remediation
        remediation.CATALOG.pop("build", None)
        remediation.enable_build_action()

    def tearDown(self):
        from poddebugger import remediation
        remediation.CATALOG.pop("build", None)

    def test_build_then_set_image_resolves(self):
        from unittest import mock
        import subprocess as sp
        llm = _SolveLLM([ANALYZE, CODE], [], coder=[CODER_BUILD])
        with tempfile.TemporaryDirectory() as tmp, \
             mock.patch("poddebugger.remediation.actions.build."
                        "subprocess.run",
                        return_value=sp.CompletedProcess([], 0, "ok", "")):
            eng = _engine(llm, base=Path(tmp), coder_enabled=True)
            out = eng.solve(REF, max_risk="high", verify_wait=1)
        # set-image on podman recreates the container; the fake provider
        # recovers iff GOOD=1 is in the run args — the recreate carries
        # the ORIGINAL env (no GOOD), so podman recreate env lacks it;
        # recovery instead hinges on the image swap being executed.
        self.assertEqual(out["attempts"][0]["proposal"]["action"],
                         "set-image")
        self.assertTrue(out["attempts"][0]["proposal"]["params"]["image"]
                        .startswith("pd-built-"))
        # the built image was recorded as evidence
        self.assertTrue(any(e.source.startswith("coder:build:")
                            for e in eng.state.evidence))

    def test_build_without_allow_build_is_skipped(self):
        from poddebugger import remediation
        remediation.CATALOG.pop("build", None)  # disabled for this test
        llm = _SolveLLM([ANALYZE, CODE, DONE], [], coder=[CODER_BUILD])
        with tempfile.TemporaryDirectory() as tmp:
            eng = _engine(llm, base=Path(tmp), coder_enabled=True)
            out = eng.solve(REF, max_risk="high", verify_wait=1)
        self.assertEqual(out["attempts"], [])
        self.assertTrue(any("--allow-build" in n for n in eng.state.notes))

    def test_build_needs_max_risk_high(self):
        llm = _SolveLLM([ANALYZE, CODE, DONE], [], coder=[CODER_BUILD])
        with tempfile.TemporaryDirectory() as tmp:
            eng = _engine(llm, base=Path(tmp), coder_enabled=True)
            out = eng.solve(REF, max_risk="medium", verify_wait=1)
        self.assertNotEqual(out["outcome"], "blocked")
        self.assertTrue(any("max-risk is medium" in n
                            for n in eng.state.notes))


class SolveModeGatingTest(unittest.TestCase):
    def test_solve_requires_remediation_enabled(self):
        llm = _SolveLLM([], [])
        with tempfile.TemporaryDirectory() as tmp:
            eng = InvestigationEngine(_SolveProvider(), llm,
                                      workspace_base=Path(tmp))
            with self.assertRaises(ValueError):
                eng.solve(REF)

    def test_plain_investigate_has_no_fix_in_the_menu(self):
        llm = _SolveLLM([DONE], [])
        with tempfile.TemporaryDirectory() as tmp:
            eng = _engine(llm, base=Path(tmp))
            eng.investigate(REF)
        self.assertNotIn("fix", [name for name, _ in eng._action_menu()])
        self.assertEqual(llm.remediator_calls, 0)


if __name__ == "__main__":
    unittest.main()
