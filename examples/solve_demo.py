"""Walk-through of the unified solve loop (HLD §20.3 — Stage 16A).

``analyze --fix`` investigates first and fixes after, in two separate
loops. ``solve`` merges them: ``fix`` is a move on the Coordinator's own
menu, a failed fix is rolled back (its captured reversal replays) before
the next idea, and the loop only ends on *verified recovery* or an
explicit budget — iterations, LLM calls, fix attempts, or wall-clock
seconds.

This file demonstrates the loop deterministically (no LLM, no container):

  1. The Coordinator choosing ``fix`` once the failure is confirmed.
  2. A wrong fix → verification fails → **auto-rollback** → the same
     loop replans → the right fix → ``resolved``.
  3. The ``done → fix`` coercion: in solve mode, an explanation is not
     the finish line — verified recovery is.

Run it:

    python ../examples/solve_demo.py --demo

Live, against a real Podman container + local Ollama:

    podman run -d --name pd-solve --restart=no alpine sh -c \
        '[ -n "$APP_TOKEN" ] || { echo "FATAL: APP_TOKEN not set"; exit 1; }; sleep 3600'
    poddebugger solve pd-solve --llm-provider ollama --model qwen3.5:9b \
        --max-risk medium --yes --context APP_TOKEN=secret123 -v
"""

from __future__ import annotations

import json
import sys
import tempfile
from pathlib import Path

from poddebugger.approvals import AutoApproveGate
from poddebugger.llm.base import LLMClient
from poddebugger.models import Event, Workload, WorkloadRef
from poddebugger.providers.base import ContainerPlatform
from poddebugger.scaffold.engine import InvestigationEngine


# ---------------------------------------------------------------------------
# A provider whose container runs only when recreated with GOOD=1 in its
# env — so the scripted "wrong" fix fails verification and is rolled back,
# and only the second fix resolves the run.
# ---------------------------------------------------------------------------

class _DemoProvider(ContainerPlatform):
    name = "podman"

    def __init__(self):
        self.running = False
        self.runs: list[list[str]] = []

    def preflight(self): pass

    def resolve(self, t, namespace=None):
        return WorkloadRef(name=t, platform="podman")

    def get_workload(self, ref):
        return Workload(ref=ref, kind="container",
                        status="running" if self.running else "exited",
                        running=self.running, image="app:1",
                        restart_count=0, exit_code=None if self.running else 1)

    def get_events(self, ref):
        return [Event(timestamp="t", type="container", reason="died",
                      message="exit 1")]

    def get_logs(self, ref, tail=200):
        return "[ERROR] GOOD flag not set\n"

    def get_spec(self, ref):
        return {"image": "app:1", "env": []}

    def _inspect(self, name):
        return {"Name": name, "ImageName": "app:1",
                "Config": {"Env": [], "Cmd": None, "Entrypoint": None,
                           "Labels": {}},
                "HostConfig": {"RestartPolicy": {"Name": "always"},
                               "NetworkMode": "bridge"},
                "State": {"Running": self.running}}

    def _run(self, args, check=True):
        import subprocess
        if args[:1] == ["run"]:
            self.runs.append(args)
            self.running = any("GOOD=1" in str(a) for a in args)
        return subprocess.CompletedProcess(args=[], returncode=0,
                                           stdout="ok\n", stderr="")


# ---------------------------------------------------------------------------
# A scripted LLM: the Coordinator analyzes, then says *done* — and the
# engine coerces that into `fix`, because in solve mode recovery is the
# finish line. The Remediator tries the wrong env var first.
# ---------------------------------------------------------------------------

class _DemoLLM(LLMClient):
    name = "demo"
    model_id = "demo-1"

    def __init__(self):
        self._coord = [
            {"action": "analyze", "target": "L1",
             "instruction": "check the env", "reason": "open lead"},
            {"action": "done", "target": "", "instruction": "",
             "reason": "the failure is explained"},   # -> coerced to fix
            {"action": "done", "target": "", "instruction": "",
             "reason": "explained"},                  # -> coerced to fix again
        ]
        self._proposals = [
            {"action": "set-env",
             "params": {"container": "app", "env": {"BAD": "1"}},
             "rationale": "try the wrong flag", "confidence": 0.5},
            {"action": "set-env",
             "params": {"container": "app", "env": {"GOOD": "1"}},
             "rationale": "the log names the right flag", "confidence": 0.9},
        ]

    def complete(self, system, user):
        if "ROLE: Scout" in system:
            return json.dumps({"classification": "ConfigError",
                               "evidence": ["log: GOOD flag not set"],
                               "leads": ["check the container environment"]})
        if "ROLE: Planner" in system:
            return json.dumps({"strategy": "confirm the missing flag",
                               "sanity_checks": []})
        if "ROLE: Coordinator" in system:
            return json.dumps(self._coord.pop(0) if self._coord
                              else {"action": "done", "target": "",
                                    "instruction": "", "reason": ""})
        if "ROLE: Analyst" in system:
            return json.dumps({"hypotheses": [{
                "statement": "the app exits because GOOD=1 is not set",
                "test": "set the env var", "evidence": ["E1"]}],
                "new_evidence": []})
        if "ROLE: Verifier" in system:
            return json.dumps({"verdict": "VERIFIED", "confidence": 0.9,
                               "note": "logs are conclusive",
                               "suggested_probe": ""})
        if "ROLE: Remediator" in system:
            return json.dumps(self._proposals.pop(0) if self._proposals
                              else {"action": "none", "reason": "out of ideas"})
        if "ROLE: Auditor" in system:
            return json.dumps({"assessment": "sound", "critiques": []})
        if "ROLE: Reporter" in system:
            return json.dumps({"summary": "GOOD flag missing",
                               "root_cause": "GOOD=1 unset",
                               "confidence": 0.9, "evidence": [],
                               "suggested_fixes": [],
                               "needs_deep_inspection": False})
        return json.dumps({})


def demo() -> None:
    import os
    from unittest import mock

    print("=== Stage 16A demo — the unified solve loop ===\n")
    with tempfile.TemporaryDirectory() as tmp, \
         mock.patch("poddebugger.remediation.time.sleep", lambda *a: None), \
         mock.patch.dict(os.environ, {"PODDEBUGGER_STATE_DIR": tmp}):
        engine = InvestigationEngine(
            _DemoProvider(), _DemoLLM(),
            workspace_base=Path(tmp) / "runs",
            remediation_enabled=True, gate=AutoApproveGate(), verbose=True)
        out = engine.solve(WorkloadRef(name="app", platform="podman"),
                           max_risk="medium", verify_wait=1)

    print("\n--- solve result ---")
    print(f"outcome:   {out['outcome']}")
    for i, a in enumerate(out["attempts"], 1):
        p, applied = a["proposal"], a["applied"]
        v = (applied.get("verification") or {}).get("outcome", "?")
        rb = "  (rolled back)" if a.get("rolled_back") else ""
        print(f"attempt {i}: {p['action']} {p['params']} -> {v}{rb}")
    print(f"rollbacks: {out['rollbacks']}")
    print(f"budgets:   {out['iterations']} iterations, "
          f"{out['llm_calls']} LLM calls, {out['wall_seconds']}s wall")
    print("\nNote the trail: the wrong fix failed verification, was rolled "
          "back,\nbecame evidence, and the SAME loop tried again — no "
          "separate remediation\npass, no residue from failed attempts. "
          "The Coordinator's two `done`\nanswers were coerced to `fix`: in "
          "solve mode, verified recovery is the\nfinish line, not an "
          "explanation.")


if __name__ == "__main__":
    if "--demo" in sys.argv:
        demo()
    else:
        print(__doc__)
