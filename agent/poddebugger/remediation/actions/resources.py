"""Resource/probe tuning actions — set-resources, adjust-probe."""

from __future__ import annotations

import json
from dataclasses import asdict

from ...models import WorkloadRef
from ..catalog import (
    _PROBE_FIELD_MAX,
    _PROBE_NAMES,
    ActionResult,
    Plan,
    RemediationError,
    _check_namespace,
    _clean,
    _coerce_int,
    _kubectl_json,
    _resolve_controller,
    parse_cpu,
    parse_memory,
)


# --- set-resources -----------------------------------------------------------

_RESOURCE_KEYS = ("memory_limit", "cpu_limit", "memory_request", "cpu_request")


def _parse_set_resources(raw: dict) -> dict:
    if "container" not in raw or not str(raw["container"]).strip():
        raise RemediationError("'set-resources' requires 'container'")
    out: dict = {"container": str(raw["container"]).strip()}
    given = [k for k in _RESOURCE_KEYS if k in raw and raw[k] not in (None, "")]
    if not given:
        raise RemediationError(
            "'set-resources' needs at least one of "
            f"{', '.join(_RESOURCE_KEYS)}"
        )
    for k in given:
        if k.startswith("memory"):
            out[k] = parse_memory(raw[k])
        else:
            out[k] = parse_cpu(raw[k])
    extra = set(raw) - {"container", *_RESOURCE_KEYS}
    if extra:
        raise RemediationError(
            f"'set-resources' got unexpected params: {sorted(extra)}"
        )
    return out


def _format_bytes(n: int) -> str:
    """Render bytes as the smallest binary-suffixed value (e.g. 268435456→256Mi)."""
    if n == 0:
        return "0"
    for suffix, unit in (("Ti", 2 ** 40), ("Gi", 2 ** 30),
                        ("Mi", 2 ** 20), ("Ki", 2 ** 10)):
        if n % unit == 0:
            return f"{n // unit}{suffix}"
    return str(n)


def _format_cpu(millicores: int) -> str:
    if millicores % 1000 == 0:
        return str(millicores // 1000)
    return f"{millicores}m"


def _plan_set_resources(provider, ref: WorkloadRef, params: dict) -> Plan:
    if provider.name == "podman":
        # Podman: read from the inspect cache, the only field that survives
        # `podman update` is the memory limit (cpus → NanoCpus).
        spec = provider.get_spec(ref)
        rs = spec.get("resources", {}) or {}
        old = {
            "memory_limit": int(rs.get("memory_limit") or 0),
            "cpu_limit": (int(rs.get("nano_cpus") or 0) // 1_000_000),  # ns→m
        }
        # Podman supports the limit fields only — reject *request* params.
        unsupported = [k for k in params if k.endswith("_request")]
        if unsupported:
            raise RemediationError(
                "podman 'set-resources' does not support resource *requests*; "
                "drop " + ", ".join(unsupported)
            )
        new = dict(old)
        if "memory_limit" in params:
            new["memory_limit"] = params["memory_limit"]
        if "cpu_limit" in params:
            new["cpu_limit"] = params["cpu_limit"]
        target = f"container {ref.name}"
        summary = (
            f"set resources on {target}: "
            + ", ".join(
                f"{k}={_format_bytes(new[k]) if k.startswith('memory') else _format_cpu(new[k])}"
                for k in new if new[k] != old.get(k)
            )
            or f"set resources on {target} (no-op)"
        )
        # Symmetric reversal — for every param the caller is changing, put its
        # pre-action value back. Zero values are kept (they mean "no limit"),
        # which the parser accepts. Without this, undoing a set-from-zero
        # action would produce an unparseable params={"container": ...}.
        reversal_params: dict = {"container": params["container"]}
        for k in (k for k in params if k != "container"):
            fmt = _format_bytes if k.startswith("memory") else _format_cpu
            reversal_params[k] = fmt(old.get(k, 0))
        return Plan(
            action="set-resources",
            risk="medium",
            params=params,
            target=target,
            summary=summary,
            old=old,
            new=new,
            reversal={"action": "set-resources", "params": reversal_params},
        )

    # Kubernetes: patch the controller (Deployment).
    _check_namespace(ref)
    controller = _resolve_controller(provider, ref)
    current = _kubectl_json(
        provider,
        ["get", controller["kind"].lower(), controller["name"],
         "-n", controller["namespace"], "-o", "json"],
    )
    container_name = params["container"]
    containers = current.get("spec", {}).get("template", {}).get("spec", {}).get("containers", [])
    target_container = next(
        (c for c in containers if c.get("name") == container_name), None
    )
    if target_container is None:
        raise RemediationError(
            f"container {container_name!r} not in {controller['kind'].lower()}/"
            f"{controller['name']} (have: {[c.get('name') for c in containers]})"
        )
    old_resources = target_container.get("resources", {}) or {}
    new_resources = _merge_resources(old_resources, params)
    target = f"{controller['kind'].lower()}/{controller['name']}/{container_name}"
    return Plan(
        action="set-resources",
        risk="medium",
        params=params,
        target=f"{target} (ns={controller['namespace']})",
        summary=(
            f"set resources on {target}: "
            + _diff_resources(old_resources, new_resources)
        ),
        old=old_resources,
        new=new_resources,
        reversal={"action": "set-resources",
                  "params": _k8s_resources_to_params(container_name, old_resources)},
    )


def _merge_resources(old: dict, params: dict) -> dict:
    limits = dict(old.get("limits", {}) or {})
    requests = dict(old.get("requests", {}) or {})
    if "memory_limit" in params:
        limits["memory"] = _format_bytes(params["memory_limit"])
    if "cpu_limit" in params:
        limits["cpu"] = _format_cpu(params["cpu_limit"])
    if "memory_request" in params:
        requests["memory"] = _format_bytes(params["memory_request"])
    if "cpu_request" in params:
        requests["cpu"] = _format_cpu(params["cpu_request"])
    out = {}
    if limits:
        out["limits"] = limits
    if requests:
        out["requests"] = requests
    return out


def _diff_resources(old: dict, new: dict) -> str:
    pieces = []
    for section in ("limits", "requests"):
        for key, val in (new.get(section, {}) or {}).items():
            prev = (old.get(section, {}) or {}).get(key)
            if prev != val:
                pieces.append(f"{section}.{key} {prev or '∅'} → {val}")
    return ", ".join(pieces) or "no-op"


def _k8s_resources_to_params(container: str, resources: dict) -> dict:
    """Inverse of _merge_resources — surface a K8s resources block as params."""
    limits = resources.get("limits", {}) or {}
    requests = resources.get("requests", {}) or {}
    out: dict = {"container": container}
    if "memory" in limits:
        out["memory_limit"] = limits["memory"]
    if "cpu" in limits:
        out["cpu_limit"] = limits["cpu"]
    if "memory" in requests:
        out["memory_request"] = requests["memory"]
    if "cpu" in requests:
        out["cpu_request"] = requests["cpu"]
    return out


def _execute_set_resources(provider, ref: WorkloadRef, plan: Plan) -> ActionResult:
    if provider.name == "podman":
        args = ["update"]
        if "memory_limit" in plan.params:
            args += ["--memory", str(plan.params["memory_limit"])]
        if "cpu_limit" in plan.params:
            cpus = plan.params["cpu_limit"] / 1000.0
            args += ["--cpus", f"{cpus:g}"]
        args += [ref.name]
        proc = provider._run(args, check=False)
        if proc.returncode != 0:
            return ActionResult(
                "set-resources", False,
                (proc.stderr or proc.stdout).strip() or "podman update failed",
                plan=asdict(plan), reversal=plan.reversal,
            )
        return ActionResult(
            "set-resources", True,
            f"container {ref.name} resources updated",
            plan=asdict(plan), reversal=plan.reversal,
        )

    controller = _resolve_controller(provider, ref)
    patch = _build_resources_patch(plan.params["container"], plan.new)
    args = [
        "patch", controller["kind"].lower(), controller["name"],
        "-n", controller["namespace"],
        "--type=strategic", "-p", json.dumps(patch),
    ]
    proc = provider._run(args, check=False)
    if proc.returncode != 0:
        return ActionResult(
            "set-resources", False,
            _clean(proc.stderr) or "patch failed",
            plan=asdict(plan), reversal=plan.reversal,
        )
    return ActionResult(
        "set-resources", True,
        f"{controller['kind'].lower()}/{controller['name']} "
        f"container {plan.params['container']!r} resources updated",
        plan=asdict(plan), reversal=plan.reversal,
    )


def _build_resources_patch(container: str, resources: dict) -> dict:
    return {
        "spec": {"template": {"spec": {"containers": [
            {"name": container, "resources": resources}
        ]}}}
    }


# --- adjust-probe (Kubernetes only) -------------------------------------------

_PROBE_FIELD_TO_K8S = {
    "initial_delay": "initialDelaySeconds",
    "period": "periodSeconds",
    "timeout": "timeoutSeconds",
    "failure_threshold": "failureThreshold",
}


def _parse_adjust_probe(raw: dict) -> dict:
    if "container" not in raw or not str(raw["container"]).strip():
        raise RemediationError("'adjust-probe' requires 'container'")
    probe = str(raw.get("probe", "")).strip()
    if probe not in _PROBE_NAMES:
        raise RemediationError(
            f"'probe' must be one of {_PROBE_NAMES} (got {probe!r})"
        )
    fields = {k: v for k, v in raw.items() if k in _PROBE_FIELD_MAX}
    if not fields:
        raise RemediationError(
            "'adjust-probe' needs at least one of "
            f"{', '.join(_PROBE_FIELD_MAX)}"
        )
    out: dict = {"container": str(raw["container"]).strip(), "probe": probe}
    for k, v in fields.items():
        n = _coerce_int(v, k)
        if n < 0:
            raise RemediationError(f"{k} must be >= 0")
        if n > _PROBE_FIELD_MAX[k]:
            raise RemediationError(
                f"{k} exceeds ceiling ({_PROBE_FIELD_MAX[k]})"
            )
        out[k] = n
    extra = set(raw) - {"container", "probe", *_PROBE_FIELD_MAX}
    if extra:
        raise RemediationError(
            f"'adjust-probe' got unexpected params: {sorted(extra)}"
        )
    return out


def _plan_adjust_probe(provider, ref: WorkloadRef, params: dict) -> Plan:
    _check_namespace(ref)
    controller = _resolve_controller(provider, ref)
    current = _kubectl_json(
        provider,
        ["get", controller["kind"].lower(), controller["name"],
         "-n", controller["namespace"], "-o", "json"],
    )
    container_name = params["container"]
    containers = current.get("spec", {}).get("template", {}).get("spec", {}).get("containers", [])
    target_container = next(
        (c for c in containers if c.get("name") == container_name), None
    )
    if target_container is None:
        raise RemediationError(
            f"container {container_name!r} not in {controller['kind'].lower()}/"
            f"{controller['name']}"
        )
    probe_key = params["probe"] + "Probe"
    old_probe = dict(target_container.get(probe_key, {}) or {})
    new_probe = dict(old_probe)
    for k, k8s in _PROBE_FIELD_TO_K8S.items():
        if k in params:
            new_probe[k8s] = params[k]
    target = f"{controller['kind'].lower()}/{controller['name']}/{container_name}"
    return Plan(
        action="adjust-probe",
        risk="medium",
        params=params,
        target=f"{target} (ns={controller['namespace']})",
        summary=f"adjust {params['probe']} probe on {target}: "
                + _diff_probe(old_probe, new_probe),
        old=old_probe,
        new=new_probe,
        reversal={"action": "adjust-probe",
                  "params": _probe_to_params(container_name, params["probe"], old_probe)},
    )


def _diff_probe(old: dict, new: dict) -> str:
    pieces = []
    for k, v in new.items():
        prev = old.get(k)
        if prev != v:
            pieces.append(f"{k} {prev or '∅'} → {v}")
    return ", ".join(pieces) or "no-op"


def _probe_to_params(container: str, probe: str, k8s_probe: dict) -> dict:
    out: dict = {"container": container, "probe": probe}
    for k, k8s in _PROBE_FIELD_TO_K8S.items():
        if k8s in k8s_probe:
            out[k] = k8s_probe[k8s]
    return out


def _execute_adjust_probe(provider, ref: WorkloadRef, plan: Plan) -> ActionResult:
    controller = _resolve_controller(provider, ref)
    probe_key = plan.params["probe"] + "Probe"
    patch = {"spec": {"template": {"spec": {"containers": [
        {"name": plan.params["container"], probe_key: plan.new}
    ]}}}}
    args = [
        "patch", controller["kind"].lower(), controller["name"],
        "-n", controller["namespace"],
        "--type=strategic", "-p", json.dumps(patch),
    ]
    proc = provider._run(args, check=False)
    if proc.returncode != 0:
        return ActionResult(
            "adjust-probe", False,
            _clean(proc.stderr) or "patch failed",
            plan=asdict(plan), reversal=plan.reversal,
        )
    return ActionResult(
        "adjust-probe", True,
        f"{controller['kind'].lower()}/{controller['name']} "
        f"{plan.params['probe']} probe updated",
        plan=asdict(plan), reversal=plan.reversal,
    )


