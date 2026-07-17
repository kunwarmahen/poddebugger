"""Catalog core — exceptions, guardrails, value parsing, the Plan /
ActionSpec data model, the (empty until registration) CATALOG, the
public API, and helpers shared by the per-family action modules.
"""

from __future__ import annotations

import json
import re
from dataclasses import asdict, dataclass, field
from typing import Callable

from ..models import WorkloadRef
from ..providers.base import ContainerPlatform, ProviderError


# --- exceptions --------------------------------------------------------------

class RemediationError(Exception):
    """Raised on validation, planning, or execution failures."""


# --- guardrails --------------------------------------------------------------

PROTECTED_NAMESPACES: frozenset[str] = frozenset({
    "kube-system", "kube-public", "kube-node-lease",
    "openshift", "openshift-apiserver", "openshift-authentication",
    "openshift-config", "openshift-etcd", "openshift-kube-apiserver",
    "openshift-machine-api", "openshift-monitoring", "openshift-operators",
})
_OPENSHIFT_PREFIX = "openshift-"

MAX_REPLICAS = 100
MAX_MEMORY_BYTES = 64 * 1024 ** 3       # 64 GiB
MAX_CPU_MILLICORES = 32_000             # 32 cores
_PROBE_FIELD_MAX = {
    "initial_delay": 600,    # seconds
    "period": 600,
    "timeout": 600,
    "failure_threshold": 30,
}


def _check_namespace(ref: WorkloadRef) -> None:
    ns = ref.namespace or ""
    if ns in PROTECTED_NAMESPACES or ns.startswith(_OPENSHIFT_PREFIX):
        raise RemediationError(
            f"namespace {ns!r} is protected; remediation refused"
        )


# --- value parsing -----------------------------------------------------------

_MEMORY_RE = re.compile(r"^\s*(\d+(?:\.\d+)?)\s*([KMGTP]i?|[kmgtp]i?)?\s*$")
_CPU_RE = re.compile(r"^\s*(\d+(?:\.\d+)?)\s*(m)?\s*$")
_PROBE_NAMES = ("liveness", "readiness", "startup")


def parse_memory(value: str | int) -> int:
    """Parse a Kubernetes/Podman memory string into bytes.

    Accepts plain integers (bytes), ``Ki/Mi/Gi/Ti/Pi`` (binary), or
    ``K/M/G/T/P`` (decimal). Raises on anything else.
    """
    if isinstance(value, int):
        if value < 0:
            raise RemediationError("memory must be non-negative")
        return value
    if not isinstance(value, str) or not value.strip():
        raise RemediationError("memory must be a non-empty string")
    m = _MEMORY_RE.match(value)
    if not m:
        raise RemediationError(f"could not parse memory {value!r}")
    num = float(m.group(1))
    suffix = (m.group(2) or "").strip()
    units = {
        "": 1,
        "K": 10 ** 3, "M": 10 ** 6, "G": 10 ** 9, "T": 10 ** 12, "P": 10 ** 15,
        "Ki": 2 ** 10, "Mi": 2 ** 20, "Gi": 2 ** 30, "Ti": 2 ** 40, "Pi": 2 ** 50,
    }
    key = suffix[0].upper() + suffix[1:] if suffix else ""
    if key not in units:
        raise RemediationError(f"unknown memory suffix {suffix!r}")
    out = int(num * units[key])
    if out > MAX_MEMORY_BYTES:
        raise RemediationError(
            f"memory {value!r} exceeds ceiling ({MAX_MEMORY_BYTES} bytes)"
        )
    return out


def parse_cpu(value: str | int | float) -> int:
    """Parse a CPU quantity into millicores (e.g. '500m' or '0.5' → 500)."""
    if isinstance(value, (int, float)):
        millicores = int(round(value * 1000))
    else:
        if not isinstance(value, str) or not value.strip():
            raise RemediationError("cpu must be a non-empty string")
        m = _CPU_RE.match(value)
        if not m:
            raise RemediationError(f"could not parse cpu {value!r}")
        num = float(m.group(1))
        millicores = int(round(num)) if m.group(2) == "m" else int(round(num * 1000))
    if millicores < 0:
        raise RemediationError("cpu must be non-negative")
    if millicores > MAX_CPU_MILLICORES:
        raise RemediationError(
            f"cpu exceeds ceiling ({MAX_CPU_MILLICORES} millicores)"
        )
    return millicores


def _coerce_int(value, name: str) -> int:
    if isinstance(value, bool):
        raise RemediationError(f"{name} must be an integer")
    if isinstance(value, int):
        return value
    if isinstance(value, str) and value.strip().lstrip("-").isdigit():
        return int(value.strip())
    raise RemediationError(f"{name} must be an integer (got {value!r})")


# --- data --------------------------------------------------------------------

@dataclass
class Plan:
    action: str
    risk: str                       # low | medium
    params: dict                    # validated/coerced params
    target: str                     # human label (container or controller)
    summary: str                    # one-line "scale deploy 'x' 3 → 5"
    old: dict = field(default_factory=dict)
    new: dict = field(default_factory=dict)
    # The {action, params} a future `remediate --undo` would replay.
    reversal: dict = field(default_factory=dict)


@dataclass
class ActionResult:
    action: str
    executed: bool
    result: str
    plan: dict = field(default_factory=dict)
    reversal: dict | None = None


@dataclass
class ActionSpec:
    name: str
    risk: str                       # low | medium
    platforms: tuple[str, ...]
    description: str
    parse: Callable[[dict], dict]
    plan: Callable[[ContainerPlatform, WorkloadRef, dict], Plan]
    execute: Callable[[ContainerPlatform, WorkloadRef, Plan], ActionResult]
    # Optional override for the approval-gate descriptor's ``action`` string.
    # Lets an action scope persistent approval rules finer than its name —
    # the `script` action (16B) uses "script:<lang>:<hash12>" so a rule
    # pre-approves exactly one script, never "all scripts".
    gate_action: Callable[[Plan], str] | None = None



# --- catalog registry --------------------------------------------------------
# Populated by poddebugger.remediation.actions at package-import time —
# same keys, same insertion order as the original monolithic module.

CATALOG: dict[str, ActionSpec] = {}


# --- public API --------------------------------------------------------------

def list_actions(platform: str | None = None) -> list[str]:
    if platform is None:
        return list(CATALOG)
    plat = "kubernetes" if platform == "openshift" else platform
    return [name for name, spec in CATALOG.items() if plat in spec.platforms]


def get_spec(name: str) -> ActionSpec:
    if name not in CATALOG:
        raise RemediationError(
            f"unknown action {name!r} (catalog: {sorted(CATALOG)})"
        )
    return CATALOG[name]


def parse_params(name: str, items: list[str] | dict) -> dict:
    """Validate raw params (CLI ``--param k=v`` list, or a dict) into a typed dict."""
    spec = get_spec(name)
    raw: dict
    if isinstance(items, dict):
        raw = dict(items)
    else:
        raw = {}
        for kv in items or []:
            key, sep, value = str(kv).partition("=")
            if not sep:
                raise RemediationError(
                    f"param {kv!r} must be in key=value form"
                )
            raw[key.strip()] = value.strip()
    return spec.parse(raw)


def make_plan(
    provider: ContainerPlatform,
    ref: WorkloadRef,
    name: str,
    params: dict,
) -> Plan:
    spec = get_spec(name)
    platform = "kubernetes" if provider.name == "openshift" else provider.name
    if platform not in spec.platforms:
        raise RemediationError(
            f"action {name!r} not supported on platform {provider.name!r} "
            f"(supported: {spec.platforms})"
        )
    try:
        return spec.plan(provider, ref, params)
    except ProviderError as exc:
        raise RemediationError(str(exc)) from exc


def execute(
    provider: ContainerPlatform,
    ref: WorkloadRef,
    plan: Plan,
    *,
    gate=None,
) -> ActionResult:
    """Run a validated plan, optionally gated by a Phase 11 approval gate.

    ``gate`` is any object with ``request(ActionDescriptor) -> Decision``
    (typically a :class:`poddebugger.approvals.ApprovalGate`). When set,
    the gate is consulted before the shell-out; a ``DENY`` result returns
    an unexecuted :class:`ActionResult` with the refusal recorded. When
    ``gate`` is ``None`` (the default), behavior is unchanged — back-compat
    for callers that haven't migrated yet (the CLI always passes a gate
    in Phase 11).
    """
    spec = get_spec(plan.action)
    if gate is not None:
        from ..approvals import ActionDescriptor, is_allowed
        descriptor = ActionDescriptor(
            kind="remediation",
            action=(spec.gate_action(plan) if spec.gate_action
                    else plan.action),
            target=ref,
            risk=plan.risk,
            summary=plan.summary,
            plan=asdict(plan),
        )
        decision = gate.request(descriptor)
        if not is_allowed(decision):
            return ActionResult(
                plan.action, False,
                f"refused by approval gate ({decision.value})",
                plan=asdict(plan), reversal=plan.reversal or None,
            )
    try:
        return spec.execute(provider, ref, plan)
    except ProviderError as exc:
        return ActionResult(
            plan.action, False, str(exc),
            plan=asdict(plan), reversal=plan.reversal or None,
        )


def render_plan(plan: Plan) -> str:
    """Human-readable preview of a plan (used by ``--dry-run`` and confirm prompts)."""
    lines = [
        f"action:  {plan.action}  ({plan.risk} risk)",
        f"target:  {plan.target}",
        f"summary: {plan.summary}",
    ]
    if plan.params:
        lines.append(f"params:  {plan.params}")
    if plan.old or plan.new:
        lines.append(f"old → new: {plan.old} → {plan.new}")
    if plan.reversal:
        lines.append(f"reversal: {plan.reversal}")
    return "\n".join(lines)



# --- helpers shared by per-platform implementations ---------------------------

_KLOG_NOISE = re.compile(r"^[EWIF]\d{4}\s")


def _clean(stderr: str) -> str:
    lines = [ln for ln in (stderr or "").splitlines()
             if ln.strip() and not _KLOG_NOISE.match(ln)]
    return " ".join(lines).strip() or (stderr or "").strip()


def _k8s_namespace(provider, ref: WorkloadRef) -> str:
    ns = ref.namespace
    if ns:
        return ns
    # Fall back to whatever the K8s provider already cached.
    return getattr(provider, "_ns_cache", None) or "default"


def _kubectl_json(provider, args: list[str]) -> dict:
    proc = provider._run(args, check=False)
    if proc.returncode != 0:
        raise RemediationError(
            f"{provider.name} {' '.join(args)} failed: "
            f"{_clean(proc.stderr) or 'unknown error'}"
        )
    try:
        return json.loads(proc.stdout or "{}")
    except json.JSONDecodeError as exc:
        raise RemediationError(
            f"{provider.name} {' '.join(args)} returned non-JSON output"
        ) from exc


def _k8s_container(deployment: dict, container_name: str) -> dict:
    containers = (deployment.get("spec", {}).get("template", {})
                  .get("spec", {}).get("containers", []))
    c = next((x for x in containers if x.get("name") == container_name), None)
    if c is None:
        raise RemediationError(
            f"container {container_name!r} not in the workload "
            f"(have: {[x.get('name') for x in containers]})")
    return c


_SECRET_KEY_RE = re.compile(r"(SECRET|TOKEN|PASSWORD|PASSWD|KEY|CREDENTIAL)", re.I)


def _looks_secret(key: str) -> bool:
    return bool(_SECRET_KEY_RE.search(key))



def _resolve_controller(provider, ref: WorkloadRef) -> dict:
    """Walk a pod's ownerReferences up to a top-level workload controller.

    Returns ``{kind, name, namespace}`` for the Deployment / StatefulSet /
    DaemonSet that owns the pod. Raises ``RemediationError`` if the pod is
    standalone or the chain can't be resolved.
    """
    if hasattr(provider, "get_controller"):
        controller = provider.get_controller(ref)
        if controller is None:
            raise RemediationError(
                f"pod {ref} has no workload controller — cannot mutate it"
            )
        return controller
    raise RemediationError(
        f"{provider.name} provider does not support controller-level actions"
    )
