"""Tests for disposable-clone experiments (Stage 16C — HLD §20.5)."""

from __future__ import annotations

import json
import os
import tempfile
import unittest
from pathlib import Path
from unittest import mock

from poddebugger.approvals import ActionDescriptor, AutoApproveGate, DenyGate
from poddebugger.models import Event, Workload, WorkloadRef
from poddebugger.providers.base import ContainerPlatform
from poddebugger.scaffold import experiment
from poddebugger.scaffold.engine import InvestigationEngine

from tests.test_scaffold_solve import (
    ANALYZE,
    DONE,
    GOOD_FIX,
    REF,
    _SolveLLM,
)


# ---------------------------------------------------------------------------
# a provider where the CLONE (not the target) recovers iff recreated with
# GOOD=1 — experiments must act only on pd-exp-* names
# ---------------------------------------------------------------------------

class _CloneProvider(ContainerPlatform):
    name = "podman"

    def __init__(self):
        self.run_calls: list[list[str]] = []
        self.rm_calls: list[list[str]] = []
        # name -> running?
        self.containers: dict[str, bool] = {"app": False}

    def preflight(self): pass

    def resolve(self, target, namespace=None):
        return WorkloadRef(name=target, platform="podman")

    def get_workload(self, ref):
        running = self.containers.get(ref.name, False)
        return Workload(ref=ref, kind="container",
                        status="running" if running else "exited",
                        running=running, image="app:1",
                        restart_count=0, exit_code=None if running else 1)

    def get_events(self, ref):
        return [Event(timestamp="t", type="container", reason="died",
                      message="exit 1")]

    def get_logs(self, ref, tail=200):
        return "[ERROR] GOOD flag not set\n"

    def get_spec(self, ref):
        return {"image": "app:1", "env": []}

    def _inspect(self, name):
        return {"Name": name, "ImageName": "app:1",
                "Config": {"Env": ["BASE=1"], "Cmd": ["run"],
                           "Entrypoint": None, "Labels": {}},
                "HostConfig": {"RestartPolicy": {"Name": "always"},
                               "NetworkMode": "bridge"},
                "State": {"Running": self.containers.get(name, False)}}

    def _run(self, args, check=True):
        from tests.util import cp
        if args[:1] == ["rm"]:
            self.rm_calls.append(args)
            self.containers.pop(args[-1], None)
            return cp("gone\n")
        if args[:1] == ["run"]:
            self.run_calls.append(args)
            name = args[args.index("--name") + 1]
            self.containers[name] = any("GOOD=1" in str(a) for a in args)
            return cp("id\n")
        return cp("")


class _RecordingGate(AutoApproveGate):
    def __init__(self):
        self.descriptors: list[ActionDescriptor] = []

    def request(self, descriptor):
        self.descriptors.append(descriptor)
        return super().request(descriptor)


GOOD_CANDIDATE = {"action": "set-env", "validated": True,
                  "params": {"container": "app", "env": {"GOOD": "1"}}}
BAD_CANDIDATE = {"action": "set-env", "validated": True,
                 "params": {"container": "app", "env": {"BAD": "1"}}}

_state_dir = tempfile.mkdtemp(prefix="pd-exp-state-")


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
# the experiment unit
# ---------------------------------------------------------------------------

class CloneNameTest(unittest.TestCase):
    def test_sanitizes_and_numbers(self):
        self.assertEqual(experiment.clone_name("my app/web", 1),
                         "pd-exp-my-app-web-1")
        self.assertTrue(experiment.clone_name("x" * 100, 2)
                        .startswith("pd-exp-" + "x" * 40))


class CreateCloneTest(unittest.TestCase):
    def test_podman_clone_reuses_the_run_spec_under_a_new_name(self):
        provider = _CloneProvider()
        clone = experiment.create_clone(provider, REF, "pd-exp-app-1")
        self.assertEqual(clone.name, "pd-exp-app-1")
        (args,) = provider.run_calls
        self.assertEqual(args[args.index("--name") + 1], "pd-exp-app-1")
        self.assertIn("BASE=1", args)         # env carried over
        self.assertIn("app:1", args)          # image carried over
        # the target was NOT removed
        self.assertEqual(provider.rm_calls, [])

    def test_non_podman_is_refused(self):
        from poddebugger import remediation
        ref = WorkloadRef(name="p", namespace="default",
                          platform="kubernetes")
        with self.assertRaises(remediation.RemediationError):
            experiment.create_clone(_CloneProvider(), ref, "pd-exp-p-1")


class RunExperimentTest(unittest.TestCase):
    def test_no_gate_fails_closed(self):
        result = experiment.run_experiment(
            _CloneProvider(), REF, GOOD_CANDIDATE, 1, gate=None,
            verify_wait=1)
        self.assertTrue(result.denied)
        self.assertFalse(result.ran)

    def test_gate_deny_creates_nothing(self):
        provider = _CloneProvider()
        result = experiment.run_experiment(
            provider, REF, GOOD_CANDIDATE, 1, gate=DenyGate(), verify_wait=1)
        self.assertTrue(result.denied)
        self.assertEqual(provider.run_calls, [])

    def test_descriptor_covers_the_whole_unit(self):
        provider = _CloneProvider()
        gate = _RecordingGate()
        experiment.run_experiment(provider, REF, GOOD_CANDIDATE, 1,
                                  gate=gate, verify_wait=1)
        (d,) = gate.descriptors           # ONE request for clone+apply+destroy
        self.assertEqual(d.kind, "experiment")
        self.assertEqual(d.risk, "medium")
        self.assertIn("pd-exp-app-1", d.summary)
        self.assertIn("SHARES", d.summary)

    def test_good_candidate_recovers_the_clone_and_destroys_it(self):
        provider = _CloneProvider()
        result = experiment.run_experiment(
            provider, REF, GOOD_CANDIDATE, 1, gate=AutoApproveGate(),
            verify_wait=1)
        self.assertTrue(result.ran)
        self.assertEqual(result.outcome, "recovered")
        # clone was destroyed at the end
        self.assertIn("pd-exp-app-1", str(provider.rm_calls))
        self.assertNotIn("pd-exp-app-1", provider.containers)
        # the real workload was never mutated (still present, still down)
        self.assertIs(provider.containers["app"], False)

    def test_bad_candidate_is_not_proven_and_clone_still_destroyed(self):
        provider = _CloneProvider()
        result = experiment.run_experiment(
            provider, REF, BAD_CANDIDATE, 1, gate=AutoApproveGate(),
            verify_wait=1)
        self.assertTrue(result.ran)
        self.assertNotEqual(result.outcome, "recovered")
        self.assertNotIn("pd-exp-app-1", provider.containers)

    def test_invalid_candidate_never_creates_a_clone(self):
        provider = _CloneProvider()
        result = experiment.run_experiment(
            provider, REF, {"action": "set-env", "params": {}}, 1,
            gate=AutoApproveGate(), verify_wait=1)
        self.assertFalse(result.ran)
        self.assertIn("validation", result.error)
        self.assertEqual(provider.run_calls, [])


# ---------------------------------------------------------------------------
# engine integration
# ---------------------------------------------------------------------------

EXPERIMENT = {"action": "experiment", "target": "",
              "instruction": "try setting the GOOD flag on a clone",
              "reason": "not sure the fix is right"}


def _engine(llm, *, base, **kw):
    return InvestigationEngine(
        _CloneProvider(), llm, workspace_base=base,
        remediation_enabled=True, gate=AutoApproveGate(),
        experiments_enabled=True, **kw)


class EngineExperimentTest(unittest.TestCase):
    def test_proven_candidate_is_applied_on_the_next_fix(self):
        # experiment proves set-env GOOD on a clone; the coerced fix then
        # applies it for real WITHOUT a second Remediator call.
        llm = _SolveLLM([ANALYZE, EXPERIMENT, DONE], [GOOD_FIX])
        with tempfile.TemporaryDirectory() as tmp:
            eng = _engine(llm, base=Path(tmp))
            out = eng.solve(REF, max_risk="medium", verify_wait=1)
        self.assertEqual(out["outcome"], "resolved")
        # one Remediator call (the experiment's candidate); the real apply
        # reused the proven proposal
        self.assertEqual(llm.remediator_calls, 1)
        self.assertTrue(any("PROVEN" in e.summary
                            for e in eng.state.evidence))
        self.assertTrue(any(e.source == "experiment:1"
                            for e in eng.state.evidence))
        # the real workload recovered
        self.assertIs(eng.provider.containers["app"], True)
        # and no clone is left behind
        self.assertFalse([n for n in eng.provider.containers
                          if n.startswith("pd-exp-")])

    def test_experiment_budget_is_enforced(self):
        # Second `experiment` choice arrives after the budget (1) is spent —
        # the menu no longer offers it, so the Coordinator's answer is
        # coerced away and only ONE clone is ever created.
        llm = _SolveLLM([ANALYZE, EXPERIMENT, EXPERIMENT, DONE],
                        [BAD_FIX, BAD_FIX, BAD_FIX])
        with tempfile.TemporaryDirectory() as tmp:
            eng = _engine(llm, base=Path(tmp), max_experiments=1)
            eng.solve(REF, max_risk="medium", verify_wait=1)
        # one experiment = two pd-exp runs (clone creation + the set-env
        # recreate of the clone) — but only clone #1 must ever exist.
        exp_runs = [a for a in eng.provider.run_calls
                    if "pd-exp-" in str(a)]
        self.assertTrue(all("pd-exp-app-1" in str(a) for a in exp_runs))
        self.assertFalse(any("pd-exp-app-2" in str(a)
                             for a in eng.provider.run_calls))
        # and the clone from that one experiment was destroyed
        self.assertFalse([n for n in eng.provider.containers
                          if n.startswith("pd-exp-")])

    def test_menu_gains_experiment_only_when_enabled(self):
        llm = _SolveLLM([], [])
        with tempfile.TemporaryDirectory() as tmp:
            plain = InvestigationEngine(
                _CloneProvider(), llm, workspace_base=Path(tmp),
                remediation_enabled=True, gate=AutoApproveGate())
            self.assertNotIn("experiment",
                             [n for n, _ in plain._action_menu()])
            enabled = _engine(llm, base=Path(tmp))
            self.assertIn("experiment",
                          [n for n, _ in enabled._action_menu()])
            # experiments need a Remediator to write candidates
            no_rem = InvestigationEngine(
                _CloneProvider(), llm, workspace_base=Path(tmp),
                experiments_enabled=True, gate=AutoApproveGate())
            self.assertNotIn("experiment",
                             [n for n, _ in no_rem._action_menu()])


BAD_FIX = {"action": "set-env",
           "params": {"container": "app", "env": {"BAD": "1"}},
           "rationale": "wrong guess", "confidence": 0.4}


# ---------------------------------------------------------------------------
# the Kubernetes clone (label-stripped Deployment copy)
# ---------------------------------------------------------------------------

_ORIG_DEPLOY = {
    "apiVersion": "apps/v1", "kind": "Deployment",
    "metadata": {"name": "web", "namespace": "prod",
                 "labels": {"app": "web"},
                 "uid": "abc", "resourceVersion": "42"},
    "spec": {
        "replicas": 3,
        "selector": {"matchLabels": {"app": "web"}},
        "template": {
            "metadata": {"labels": {"app": "web"},
                         "annotations": {"sidecar": "inject"}},
            "spec": {"containers": [
                {"name": "app", "image": "app:1",
                 "env": [{"name": "BASE", "value": "1"}]}]},
        },
    },
    "status": {"readyReplicas": 0},
}


class _K8sCloneProvider(ContainerPlatform):
    """kubectl-shaped fake. The clone pod runs iff the candidate patch
    set MODE=worker; a patch replaces the clone pod (new name/timestamp),
    mirroring what a Deployment really does."""

    name = "kubernetes"

    def __init__(self, pods_appear=True):
        self.created: list[dict] = []
        self.deleted: list[str] = []
        self.patches: list[list[str]] = []
        self._pods_appear = pods_appear
        self._clone: dict | None = None
        self._pod_gen = 0
        self._pod_running = False

    def preflight(self): pass

    def resolve(self, target, namespace=None):
        return WorkloadRef(name=target, namespace=namespace or "prod",
                           platform="kubernetes")

    def get_workload(self, ref):
        running = self._pod_running and ref.name.startswith("pd-exp-")
        return Workload(ref=ref, kind="pod",
                        status="Running" if running else "CrashLoopBackOff",
                        running=running, image="app:1",
                        restart_count=0, exit_code=None if running else 1)

    def get_events(self, ref): return []
    def get_logs(self, ref, tail=200): return ""
    def get_spec(self, ref): return {}

    def get_controller(self, ref):
        if ref.name.startswith("pd-exp-") and self._clone is not None:
            return {"kind": "Deployment",
                    "name": self._clone["metadata"]["name"],
                    "namespace": "prod"}
        return {"kind": "Deployment", "name": "web", "namespace": "prod"}

    def _run(self, args, check=True):
        import json as _json

        from tests.util import cp
        if args[:2] == ["get", "deployment"]:
            name = args[2]
            if name == "web":
                return cp(_json.dumps(_ORIG_DEPLOY))
            if self._clone is not None and name == self._clone["metadata"]["name"]:
                return cp(_json.dumps(self._clone))
            return cp("", rc=1, stderr="not found")
        if args[:2] == ["create", "-f"]:
            self._clone = _json.loads(Path(args[2]).read_text())
            if self._pods_appear:
                self._pod_gen = 1
            return cp("deployment created\n")
        if args[:2] == ["get", "pods"]:
            if self._clone is None or self._pod_gen == 0:
                return cp(_json.dumps({"items": []}))
            name = self._clone["metadata"]["name"]
            return cp(_json.dumps({"items": [
                {"metadata": {"name": f"{name}-pod{self._pod_gen}",
                              "creationTimestamp":
                                  f"2026-07-17T00:0{self._pod_gen}:00Z"}}]}))
        if args[:1] == ["patch"]:
            self.patches.append(args)
            self._pod_gen += 1          # the Deployment replaces its pod
            self._pod_running = "MODE" in args[-1] and "worker" in args[-1]
            return cp("patched\n")
        if args[:2] == ["delete", "deployment"]:
            self.deleted.append(args[2])
            self._clone = None
            return cp("deleted\n")
        return cp("")


K8S_REF = WorkloadRef(name="web-1", namespace="prod", platform="kubernetes")
K8S_GOOD = {"action": "set-env", "validated": True,
            "params": {"container": "app", "env": {"MODE": "worker"}}}
K8S_BAD = {"action": "set-env", "validated": True,
           "params": {"container": "app", "env": {"BAD": "1"}}}
_NONAP = staticmethod(lambda *_: None)


class K8sCloneManifestTest(unittest.TestCase):
    def test_selector_and_labels_are_replaced(self):
        m = experiment._k8s_clone_manifest(_ORIG_DEPLOY, "pd-exp-web-1-1",
                                           "prod")
        self.assertEqual(m["spec"]["replicas"], 1)
        self.assertEqual(m["spec"]["selector"]["matchLabels"],
                         {experiment.CLONE_LABEL: "pd-exp-web-1-1"})
        tmeta = m["spec"]["template"]["metadata"]
        # the original app=web label is GONE — no Service selects the clone
        self.assertEqual(tmeta["labels"],
                         {experiment.CLONE_LABEL: "pd-exp-web-1-1"})
        self.assertNotIn("annotations", tmeta)
        # the workload spec itself is carried over untouched
        self.assertEqual(m["spec"]["template"]["spec"],
                         _ORIG_DEPLOY["spec"]["template"]["spec"])
        # no identity fields leak from the original
        self.assertNotIn("uid", m["metadata"])


class K8sRunExperimentTest(unittest.TestCase):
    def test_good_candidate_recovers_the_clone_pod(self):
        provider = _K8sCloneProvider()
        result = experiment.run_experiment(
            provider, K8S_REF, K8S_GOOD, 1, gate=AutoApproveGate(),
            verify_wait=1, sleep=lambda *_: None)
        self.assertTrue(result.ran, result.error)
        self.assertEqual(result.outcome, "recovered")
        # the patch went to the CLONE deployment, not web
        (patch,) = provider.patches
        self.assertIn("pd-exp-web-1-1", " ".join(patch))
        self.assertNotIn(" web ", " ".join(patch))
        # torn down
        self.assertEqual(provider.deleted, ["pd-exp-web-1-1"])

    def test_bad_candidate_is_still_failing_and_torn_down(self):
        provider = _K8sCloneProvider()
        result = experiment.run_experiment(
            provider, K8S_REF, K8S_BAD, 1, gate=AutoApproveGate(),
            verify_wait=1, sleep=lambda *_: None)
        self.assertTrue(result.ran)
        self.assertEqual(result.outcome, "still-failing")
        self.assertEqual(provider.deleted, ["pd-exp-web-1-1"])

    def test_no_pod_appearing_cleans_up_the_deployment(self):
        provider = _K8sCloneProvider(pods_appear=False)
        result = experiment.run_experiment(
            provider, K8S_REF, K8S_GOOD, 1, gate=AutoApproveGate(),
            verify_wait=1, sleep=lambda *_: None)
        self.assertFalse(result.ran)
        self.assertIn("no pod appeared", result.error)
        self.assertEqual(provider.deleted, ["pd-exp-web-1-1"])


if __name__ == "__main__":
    unittest.main()
