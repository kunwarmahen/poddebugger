"""Tests for the opt-in `script` catalog action (Stage 16B — HLD §20.4)."""

from __future__ import annotations

import os
import unittest

from poddebugger import remediation
from poddebugger.approvals import ActionDescriptor, AutoApproveGate, Decision, DenyGate
from poddebugger.models import WorkloadRef
from poddebugger.providers.base import ContainerPlatform, ProviderError


class _StubProvider(ContainerPlatform):
    name = "podman"

    def __init__(self, exec_output: str = "done\n", raise_on_exec=None):
        self.exec_calls: list[tuple[WorkloadRef, list[str]]] = []
        self._out = exec_output
        self._raise = raise_on_exec

    def preflight(self): pass
    def resolve(self, target, namespace=None): return WorkloadRef(name=target, platform="podman")
    def get_workload(self, ref): raise NotImplementedError
    def get_events(self, ref): return []
    def get_logs(self, ref, tail=200): return ""
    def get_spec(self, ref): return {}

    def exec(self, ref, command):
        self.exec_calls.append((ref, command))
        if self._raise is not None:
            raise self._raise
        return self._out


class _K8sStub(_StubProvider):
    name = "kubernetes"


def _ensure_script_disabled():
    remediation.CATALOG.pop("script", None)


REF = WorkloadRef(name="app", platform="podman")


class ScriptOffByDefaultTest(unittest.TestCase):
    def setUp(self):
        self._saved_env = os.environ.pop("PODDEBUGGER_ALLOW_SCRIPT", None)
        _ensure_script_disabled()

    def tearDown(self):
        if self._saved_env is not None:
            os.environ["PODDEBUGGER_ALLOW_SCRIPT"] = self._saved_env
        _ensure_script_disabled()

    def test_script_not_in_default_catalog(self):
        self.assertNotIn("script", remediation.list_actions())
        self.assertFalse(remediation.script_action_enabled())

    def test_parse_params_unknown_action_until_enabled(self):
        with self.assertRaises(remediation.RemediationError):
            remediation.parse_params("script", {"language": "bash",
                                                "script": "echo hi"})


class ScriptEnabledTest(unittest.TestCase):
    def setUp(self):
        _ensure_script_disabled()
        remediation.enable_script_action()

    def tearDown(self):
        _ensure_script_disabled()

    def test_enable_registers_action(self):
        self.assertIn("script", remediation.list_actions())
        self.assertTrue(remediation.script_action_enabled())

    def test_spec_is_high_risk_on_both_platforms(self):
        spec = remediation.get_spec("script")
        self.assertEqual(spec.risk, "high")
        self.assertIn("podman", spec.platforms)
        self.assertIn("kubernetes", spec.platforms)

    def test_parse_requires_script_body(self):
        with self.assertRaises(remediation.RemediationError):
            remediation.parse_params("script", {"language": "bash"})

    def test_parse_rejects_unknown_language(self):
        with self.assertRaises(remediation.RemediationError):
            remediation.parse_params("script", {"language": "perl",
                                                "script": "print 1"})

    def test_parse_rejects_unknown_params(self):
        with self.assertRaises(remediation.RemediationError):
            remediation.parse_params("script", {"language": "bash",
                                                "script": "echo",
                                                "timeout": "5"})

    def test_parse_defaults_language_to_bash(self):
        p = remediation.parse_params("script", {"script": "echo hi"})
        self.assertEqual(p["language"], "bash")

    def test_plan_summary_carries_the_hash(self):
        params = remediation.parse_params(
            "script", {"language": "bash", "script": "echo hi"})
        plan = remediation.make_plan(_StubProvider(), REF, "script", params)
        digest = remediation.script_hash("bash", "echo hi")
        self.assertIn(digest[:12], plan.summary)
        self.assertEqual(plan.risk, "high")
        self.assertEqual(plan.reversal, {})

    def test_protected_namespace_refused_on_k8s(self):
        params = remediation.parse_params(
            "script", {"language": "bash", "script": "echo hi"})
        ref = WorkloadRef(name="p", namespace="kube-system",
                          platform="kubernetes")
        with self.assertRaises(remediation.RemediationError):
            remediation.make_plan(_K8sStub(), ref, "script", params)

    def test_execute_runs_interpreter_in_target(self):
        provider = _StubProvider(exec_output="fixed\n")
        params = remediation.parse_params(
            "script", {"language": "python", "script": "print('x')"})
        plan = remediation.make_plan(provider, REF, "script", params)
        result = remediation.execute(provider, REF, plan)
        self.assertTrue(result.executed)
        self.assertEqual(result.result, "fixed\n")
        (ref, argv), = provider.exec_calls
        self.assertEqual(argv[:2], ["python3", "-c"])
        self.assertEqual(argv[2], "print('x')")

    def test_execute_container_param_overrides_ref(self):
        provider = _StubProvider()
        params = remediation.parse_params(
            "script", {"language": "bash", "script": "echo",
                       "container": "sidecar"})
        plan = remediation.make_plan(provider, REF, "script", params)
        remediation.execute(provider, REF, plan)
        (ref, _), = provider.exec_calls
        self.assertEqual(ref.container, "sidecar")

    def test_execute_truncates_long_output(self):
        provider = _StubProvider(exec_output="x" * 5000)
        params = remediation.parse_params(
            "script", {"language": "bash", "script": "yes"})
        plan = remediation.make_plan(provider, REF, "script", params)
        result = remediation.execute(provider, REF, plan)
        self.assertTrue(result.executed)
        self.assertIn("truncated", result.result)
        self.assertLess(len(result.result), 4200)

    def test_execute_provider_error_is_captured(self):
        provider = _StubProvider(raise_on_exec=ProviderError("container not running"))
        params = remediation.parse_params(
            "script", {"language": "bash", "script": "echo"})
        plan = remediation.make_plan(provider, REF, "script", params)
        result = remediation.execute(provider, REF, plan)
        self.assertFalse(result.executed)
        self.assertIn("not running", result.result)


class _RecordingGate(AutoApproveGate):
    def __init__(self):
        self.descriptors: list[ActionDescriptor] = []

    def request(self, descriptor):
        self.descriptors.append(descriptor)
        return super().request(descriptor)


class ScriptGateTest(unittest.TestCase):
    def setUp(self):
        _ensure_script_disabled()
        remediation.enable_script_action()

    def tearDown(self):
        _ensure_script_disabled()

    def test_gate_descriptor_action_is_hash_scoped(self):
        provider = _StubProvider()
        params = remediation.parse_params(
            "script", {"language": "bash", "script": "echo hi"})
        plan = remediation.make_plan(provider, REF, "script", params)
        gate = _RecordingGate()
        result = remediation.execute(provider, REF, plan, gate=gate)
        self.assertTrue(result.executed)
        digest = remediation.script_hash("bash", "echo hi")
        (d,) = gate.descriptors
        self.assertEqual(d.action, f"script:bash:{digest[:12]}")
        self.assertEqual(d.kind, "remediation")
        # The full body is in the plan the gate displays.
        self.assertEqual(d.plan["params"]["script"], "echo hi")

    def test_gate_deny_blocks_execution(self):
        provider = _StubProvider()
        params = remediation.parse_params(
            "script", {"language": "bash", "script": "rm -rf /data"})
        plan = remediation.make_plan(provider, REF, "script", params)
        result = remediation.execute(provider, REF, plan, gate=DenyGate())
        self.assertFalse(result.executed)
        self.assertIn("refused by approval gate", result.result)
        self.assertEqual(provider.exec_calls, [])

    def test_persistent_rule_matches_the_hash_action(self):
        # A rule for exactly this script's hash allows it; any other
        # script (different hash) is not covered.
        from poddebugger.approvals import RulesGate
        digest = remediation.script_hash("bash", "echo hi")
        gate = RulesGate(DenyGate(), [{"kind": "remediation",
                                       "action": f"script:bash:{digest[:12]}",
                                       "decision": "allow"}])
        provider = _StubProvider()
        params = remediation.parse_params(
            "script", {"language": "bash", "script": "echo hi"})
        plan = remediation.make_plan(provider, REF, "script", params)
        self.assertTrue(remediation.execute(provider, REF, plan,
                                            gate=gate).executed)
        other = remediation.parse_params(
            "script", {"language": "bash", "script": "echo BYE"})
        plan2 = remediation.make_plan(provider, REF, "script", other)
        self.assertFalse(remediation.execute(provider, REF, plan2,
                                             gate=gate).executed)


class ScriptVerifyRuleTest(unittest.TestCase):
    def test_script_is_verifiable_on_the_same_ref(self):
        self.assertIn("script", remediation._VERIFY_SAME_REF)
        self.assertNotIn("script", remediation._VERIFY_NEW_POD_ON_K8S)


if __name__ == "__main__":
    unittest.main()
