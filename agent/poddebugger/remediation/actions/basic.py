"""Basic actions — restart, scale, rollback (simple controller verbs)."""

from __future__ import annotations

from dataclasses import asdict

from ...models import WorkloadRef
from ...providers.base import ContainerPlatform
from ..catalog import (
    MAX_REPLICAS,
    ActionResult,
    Plan,
    RemediationError,
    _check_namespace,
    _clean,
    _coerce_int,
    _k8s_namespace,
    _kubectl_json,
    _resolve_controller,
)


# --- restart -----------------------------------------------------------------

def _parse_restart(raw: dict) -> dict:
    if raw:
        raise RemediationError("'restart' takes no parameters")
    return {}


def _plan_restart(provider: ContainerPlatform, ref: WorkloadRef, params: dict) -> Plan:
    if provider.name == "kubernetes":
        target = f"pod {ref.namespace or 'default'}/{ref.name}"
        summary = (
            f"delete {target} — controller (if any) recreates it"
        )
    else:
        target = f"container {ref.name}"
        summary = f"restart {target}"
    return Plan(
        action="restart",
        risk="low",
        params={},
        target=target,
        summary=summary,
        old={"state": "running-or-failed"},
        new={"state": "restarted"},
        reversal={},  # restart is its own reversal
    )


def _execute_restart(provider, ref: WorkloadRef, plan: Plan) -> ActionResult:
    if provider.name == "kubernetes":
        ns = ref.namespace or _k8s_namespace(provider, ref)
        proc = provider._run(["delete", "pod", ref.name, "-n", ns], check=False)
        if proc.returncode != 0:
            return ActionResult(
                "restart", False,
                _clean(proc.stderr) or "delete pod failed",
                plan=asdict(plan),
            )
        return ActionResult(
            "restart", True,
            f"pod {ns}/{ref.name} deleted — its controller will recreate it",
            plan=asdict(plan),
        )
    proc = provider._run(["restart", ref.name], check=False)
    if proc.returncode != 0:
        return ActionResult(
            "restart", False,
            (proc.stderr or proc.stdout).strip() or "restart failed",
            plan=asdict(plan),
        )
    return ActionResult(
        "restart", True,
        f"container {ref.name} restarted",
        plan=asdict(plan),
    )


# --- scale (Kubernetes only) --------------------------------------------------

def _parse_scale(raw: dict) -> dict:
    if "replicas" not in raw:
        raise RemediationError("'scale' requires 'replicas'")
    replicas = _coerce_int(raw["replicas"], "replicas")
    if replicas < 0:
        raise RemediationError("'replicas' must be >= 0")
    if replicas > MAX_REPLICAS:
        raise RemediationError(f"'replicas' exceeds ceiling ({MAX_REPLICAS})")
    extra = set(raw) - {"replicas"}
    if extra:
        raise RemediationError(f"'scale' got unexpected params: {sorted(extra)}")
    return {"replicas": replicas}


def _plan_scale(provider, ref: WorkloadRef, params: dict) -> Plan:
    _check_namespace(ref)
    controller = _resolve_controller(provider, ref)
    current = _kubectl_json(
        provider,
        ["get", controller["kind"].lower(), controller["name"],
         "-n", controller["namespace"], "-o", "json"],
    )
    old = int(current.get("spec", {}).get("replicas", 1) or 0)
    new = params["replicas"]
    target = f"{controller['kind'].lower()}/{controller['name']}"
    return Plan(
        action="scale",
        risk="low",
        params=params,
        target=f"{target} (ns={controller['namespace']})",
        summary=f"scale {target} from {old} to {new}",
        old={"replicas": old},
        new={"replicas": new},
        reversal={"action": "scale", "params": {"replicas": old}},
    )


def _execute_scale(provider, ref: WorkloadRef, plan: Plan) -> ActionResult:
    controller = _resolve_controller(provider, ref)
    args = [
        "scale", controller["kind"].lower() + "/" + controller["name"],
        "-n", controller["namespace"],
        f"--replicas={plan.params['replicas']}",
    ]
    proc = provider._run(args, check=False)
    if proc.returncode != 0:
        return ActionResult(
            "scale", False,
            _clean(proc.stderr) or "scale failed",
            plan=asdict(plan), reversal=plan.reversal,
        )
    return ActionResult(
        "scale", True,
        f"{controller['kind'].lower()}/{controller['name']} scaled to "
        f"{plan.params['replicas']}",
        plan=asdict(plan), reversal=plan.reversal,
    )



# --- rollback (Kubernetes only) ----------------------------------------------

def _parse_rollback(raw: dict) -> dict:
    out: dict = {}
    if "revision" in raw and raw["revision"] not in (None, ""):
        rev = _coerce_int(raw["revision"], "revision")
        if rev < 1:
            raise RemediationError("'revision' must be >= 1")
        out["revision"] = rev
    extra = set(raw) - {"revision"}
    if extra:
        raise RemediationError(f"'rollback' got unexpected params: {sorted(extra)}")
    return out


def _plan_rollback(provider, ref: WorkloadRef, params: dict) -> Plan:
    _check_namespace(ref)
    controller = _resolve_controller(provider, ref)
    current = _kubectl_json(
        provider,
        ["get", controller["kind"].lower(), controller["name"],
         "-n", controller["namespace"], "-o", "json"],
    )
    annotations = (current.get("metadata", {}) or {}).get("annotations", {}) or {}
    current_revision = annotations.get("deployment.kubernetes.io/revision")
    target_rev = params.get("revision")
    target = f"{controller['kind'].lower()}/{controller['name']}"
    summary = (
        f"roll back {target} from revision {current_revision or '?'} "
        f"to {'revision ' + str(target_rev) if target_rev else 'previous revision'}"
    )
    return Plan(
        action="rollback",
        risk="medium",
        params=params,
        target=f"{target} (ns={controller['namespace']})",
        summary=summary,
        old={"revision": current_revision},
        new={"revision": str(target_rev) if target_rev else "previous"},
        # Reversal: re-rolling forward needs the revision we left from.
        reversal=(
            {"action": "rollback", "params": {"revision": int(current_revision)}}
            if current_revision and current_revision.isdigit()
            else {}
        ),
    )


def _execute_rollback(provider, ref: WorkloadRef, plan: Plan) -> ActionResult:
    controller = _resolve_controller(provider, ref)
    args = [
        "rollout", "undo",
        controller["kind"].lower() + "/" + controller["name"],
        "-n", controller["namespace"],
    ]
    if "revision" in plan.params:
        args.append(f"--to-revision={plan.params['revision']}")
    proc = provider._run(args, check=False)
    if proc.returncode != 0:
        return ActionResult(
            "rollback", False,
            _clean(proc.stderr) or "rollout undo failed",
            plan=asdict(plan), reversal=plan.reversal,
        )
    return ActionResult(
        "rollback", True,
        f"{controller['kind'].lower()}/{controller['name']} rolled back",
        plan=asdict(plan), reversal=plan.reversal,
    )


