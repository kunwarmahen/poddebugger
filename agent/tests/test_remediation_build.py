"""Tests for the opt-in `build` catalog action (Phase 14 — HLD §21)."""

from __future__ import annotations

import os
import subprocess
import unittest
from unittest import mock

from poddebugger import remediation
from poddebugger.approvals import ActionDescriptor, AutoApproveGate, DenyGate
from poddebugger.models import WorkloadRef
from poddebugger.providers.base import ContainerPlatform


class _StubProvider(ContainerPlatform):
    name = "podman"
    _bin = "podman"

    def preflight(self): pass
    def resolve(self, target, namespace=None): return WorkloadRef(name=target, platform="podman")
    def get_workload(self, ref): raise NotImplementedError
    def get_events(self, ref): return []
    def get_logs(self, ref, tail=200): return ""
    def get_spec(self, ref): return {}


def _ensure_build_disabled():
    remediation.CATALOG.pop("build", None)


REF = WorkloadRef(name="app", platform="podman")
DOCKERFILE = "FROM docker.io/library/alpine:latest\nRUN touch /etc/app-ready\n"


class BuildOffByDefaultTest(unittest.TestCase):
    def setUp(self):
        self._saved = os.environ.pop("PODDEBUGGER_ALLOW_BUILD", None)
        _ensure_build_disabled()

    def tearDown(self):
        if self._saved is not None:
            os.environ["PODDEBUGGER_ALLOW_BUILD"] = self._saved
        _ensure_build_disabled()

    def test_not_in_default_catalog(self):
        self.assertNotIn("build", remediation.list_actions())
        self.assertFalse(remediation.build_action_enabled())

    def test_unknown_action_until_enabled(self):
        with self.assertRaises(remediation.RemediationError):
            remediation.parse_params("build", {"dockerfile": DOCKERFILE})


class BuildEnabledTest(unittest.TestCase):
    def setUp(self):
        _ensure_build_disabled()
        remediation.enable_build_action()

    def tearDown(self):
        _ensure_build_disabled()

    def test_registered_podman_only_high_risk(self):
        spec = remediation.get_spec("build")
        self.assertEqual(spec.risk, "high")
        self.assertEqual(spec.platforms, ("podman",))
        # not plannable on kubernetes
        class _K8s(_StubProvider):
            name = "kubernetes"
        params = remediation.parse_params("build", {"dockerfile": DOCKERFILE})
        with self.assertRaises(remediation.RemediationError):
            remediation.make_plan(_K8s(), REF, "build", params)

    def test_parse_requires_from_instruction(self):
        with self.assertRaises(remediation.RemediationError):
            remediation.parse_params("build", {"dockerfile": "RUN echo hi"})
        with self.assertRaises(remediation.RemediationError):
            remediation.parse_params("build", {"dockerfile": ""})

    def test_parse_rejects_unknown_params(self):
        with self.assertRaises(remediation.RemediationError):
            remediation.parse_params(
                "build", {"dockerfile": DOCKERFILE, "push": "yes"})

    def test_default_tag_is_deterministic(self):
        p = remediation.parse_params("build", {"dockerfile": DOCKERFILE})
        self.assertEqual(remediation.build_tag(p),
                         remediation.build_tag(dict(p)))
        self.assertTrue(remediation.build_tag(p).startswith("pd-built-"))

    def test_plan_carries_tag_and_no_reversal(self):
        p = remediation.parse_params(
            "build", {"dockerfile": DOCKERFILE, "tag": "custom:1"})
        plan = remediation.make_plan(_StubProvider(), REF, "build", p)
        self.assertEqual(plan.new, {"image": "custom:1"})
        self.assertEqual(plan.reversal, {})
        self.assertIn("custom:1", plan.summary)

    def test_execute_invokes_podman_build_with_empty_context(self):
        p = remediation.parse_params("build", {"dockerfile": DOCKERFILE})
        plan = remediation.make_plan(_StubProvider(), REF, "build", p)
        calls = {}

        def fake_run(argv, capture_output, text, timeout):
            calls["argv"] = argv
            calls["dockerfile"] = open(argv[argv.index("-f") + 1]).read()
            return subprocess.CompletedProcess(argv, 0, "built ok\n", "")

        with mock.patch("poddebugger.remediation.actions.build."
                        "subprocess.run", fake_run):
            result = remediation.execute(_StubProvider(), REF, plan)
        self.assertTrue(result.executed)
        self.assertEqual(calls["argv"][:3],
                         ["podman", "build", "-t"])
        # parse_params normalizes (strips) the body — that stripped form
        # is the identity everything hashes against
        self.assertEqual(calls["dockerfile"], DOCKERFILE.strip())
        self.assertIn("built pd-built-", result.result)

    def test_failing_build_is_captured_not_raised(self):
        p = remediation.parse_params("build", {"dockerfile": DOCKERFILE})
        plan = remediation.make_plan(_StubProvider(), REF, "build", p)
        with mock.patch("poddebugger.remediation.actions.build."
                        "subprocess.run",
                        return_value=subprocess.CompletedProcess(
                            [], 1, "", "no such base image")):
            result = remediation.execute(_StubProvider(), REF, plan)
        self.assertFalse(result.executed)
        self.assertIn("no such base image", result.result)

    def test_gate_descriptor_is_dockerfile_hash_scoped(self):
        p = remediation.parse_params("build", {"dockerfile": DOCKERFILE})
        plan = remediation.make_plan(_StubProvider(), REF, "build", p)
        seen: list[ActionDescriptor] = []

        class _Gate(AutoApproveGate):
            def request(self, d):
                seen.append(d)
                return super().request(d)

        with mock.patch("poddebugger.remediation.actions.build."
                        "subprocess.run",
                        return_value=subprocess.CompletedProcess([], 0, "", "")):
            remediation.execute(_StubProvider(), REF, plan, gate=_Gate())
        digest = remediation.dockerfile_hash(DOCKERFILE.strip())
        self.assertEqual(seen[0].action, f"build:{digest[:12]}")
        self.assertEqual(seen[0].plan["params"]["dockerfile"],
                         DOCKERFILE.strip())

    def test_gate_deny_never_builds(self):
        p = remediation.parse_params("build", {"dockerfile": DOCKERFILE})
        plan = remediation.make_plan(_StubProvider(), REF, "build", p)
        with mock.patch("poddebugger.remediation.actions.build."
                        "subprocess.run") as fake:
            result = remediation.execute(_StubProvider(), REF, plan,
                                         gate=DenyGate())
        self.assertFalse(result.executed)
        fake.assert_not_called()


if __name__ == "__main__":
    unittest.main()
