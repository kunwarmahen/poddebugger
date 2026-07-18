"""Disposable-clone experiments (Stage 16C — HLD §20.5).

"Try different things" is cheap only if trying is safe. An experiment
clones the target workload, applies a candidate fix to the CLONE, runs
the ordinary recovery verification against it, records the verdict, and
destroys the clone — the real workload is never touched. A candidate
that recovered its clone is *proven*; the solve loop prefers proven
candidates when fixing for real, but proof never skips consent — the
real apply still passes the normal gate and risk tier.

Platform support: **Podman only** in this version. A Podman clone is a
fresh ``podman run`` built from the target's captured run-spec (same
image/env/entrypoint/cmd, ports and volumes NOT carried over — the 13B
recreate caveat) under a ``pd-exp-…`` name. Kubernetes cloning (a
label-stripped Deployment copy) is designed in HLD §20.5 but needs
pod-discovery and rollout-wait machinery — tracked in TODO.md.

Safety properties:

* **Fail closed** — with no approval gate, the experiment is refused
  (like the 13D sandbox: new workloads don't run on nobody's say-so).
* One gate request covers the whole experiment (clone + candidate +
  teardown); the descriptor is ``kind="experiment"``, risk ``medium``,
  and its summary states the honest caveat: the clone shares the
  network and external state (databases, queues) with everything else —
  a cloned consumer can double-process work.
* The clone is destroyed in a ``finally:`` — success, failure, or
  denial of the candidate's execution all end with teardown.
"""

from __future__ import annotations

import os
import re
from dataclasses import dataclass

from .. import remediation
from ..approvals import ActionDescriptor, is_allowed
from ..models import WorkloadRef
from ..providers.base import ContainerPlatform, ProviderError

#: cap on how many clones one investigation may create (engine default).
DEFAULT_MAX_EXPERIMENTS = 2

_NAME_SAFE = re.compile(r"[^a-zA-Z0-9_.-]+")


def clone_name(target: str, n: int) -> str:
    base = _NAME_SAFE.sub("-", target).strip("-")[:40] or "workload"
    return f"pd-exp-{base}-{n}"


@dataclass
class ExperimentResult:
    ran: bool = False
    denied: bool = False
    outcome: str = ""       # recovered | still-failing | unknown | skipped
    detail: str = ""
    clone: str = ""
    error: str = ""


def _gate_descriptor(ref: WorkloadRef, name: str, proposal: dict,
                     plan_dict: dict) -> ActionDescriptor:
    return ActionDescriptor(
        kind="experiment",
        action=proposal.get("action", "?"),
        target=ref,
        risk="medium",
        summary=(f"clone {ref.name} as {name}, apply "
                 f"'{proposal.get('action')}' to the CLONE, verify, destroy "
                 "it. The real workload is untouched, but the clone SHARES "
                 "the network and external state (DBs, queues)."),
        plan={"clone": name, "candidate": plan_dict},
    )


#: label stamped on every clone pod — how the K8s path finds them and how
#: a human can list strays (`kubectl get deploy -l pd-exp-clone`).
CLONE_LABEL = "pd-exp-clone"
_K8S_POD_WAIT_TRIES = 15  # × _K8S_POD_WAIT_SECONDS
_K8S_POD_WAIT_SECONDS = 2


def create_clone(provider: ContainerPlatform, ref: WorkloadRef,
                 name: str) -> WorkloadRef:
    """Stand up a disposable copy of the target under ``name``.

    Podman: a fresh ``podman run`` from the captured run-spec. The
    Kubernetes path lives in :func:`_k8s_create_clone` (a label-stripped
    Deployment copy) — callers should use :func:`run_experiment`, which
    routes per platform.
    """
    if ref.platform != "podman":
        raise remediation.RemediationError(
            "create_clone is the Podman path — Kubernetes experiments "
            "route through _k8s_create_clone via run_experiment"
        )
    spec = remediation._podman_run_spec(provider, ref)
    args = ["run", "-d", "--name", name]
    rp = spec.get("restart_policy")
    if rp and rp != "no":
        args += ["--restart", rp]
    net = spec.get("network_mode")
    if net and net not in ("", "default", "bridge"):
        args += ["--network", net]
    for kv in spec.get("env") or []:
        args += ["-e", kv]
    entrypoint = spec.get("entrypoint")
    if entrypoint:
        import json as _json
        args += ["--entrypoint",
                 _json.dumps(entrypoint) if isinstance(entrypoint, list)
                 else str(entrypoint)]
    args += [spec.get("image") or ""]
    cmd = spec.get("cmd")
    if cmd:
        args += list(cmd)
    proc = provider._run(args, check=False)
    if proc.returncode != 0:
        raise remediation.RemediationError(
            (proc.stderr or proc.stdout or "").strip() or "podman run failed"
        )
    return WorkloadRef(name=name, platform="podman")


def destroy_clone(provider: ContainerPlatform, clone: WorkloadRef,
                  deployment: str | None = None) -> None:
    """Best-effort teardown — a clone that won't die becomes a note, not
    an exception (the caller records the name so a human can clean up).
    On Kubernetes ``deployment`` names the clone Deployment to delete."""
    try:
        if clone.platform == "podman":
            provider._run(["rm", "-f", clone.name], check=False)
        elif deployment:
            args = ["delete", "deployment", deployment,
                    "--ignore-not-found", "--wait=false"]
            if clone.namespace:
                args += ["-n", clone.namespace]
            provider._run(args, check=False)
    except Exception:  # noqa: BLE001 — teardown must never mask the result
        pass


# --- the Kubernetes clone: a label-stripped Deployment copy ------------------

def _k8s_clone_manifest(deployment: dict, name: str, namespace: str) -> dict:
    """The clone Deployment: original pod template, 1 replica, own labels
    and selector — so no Service or controller selects the clone."""
    template = dict((deployment.get("spec") or {}).get("template") or {})
    tmeta = dict(template.get("metadata") or {})
    tmeta["labels"] = {CLONE_LABEL: name}   # replace, don't merge — a
    tmeta.pop("annotations", None)          # Service must never route here
    template["metadata"] = tmeta
    return {
        "apiVersion": "apps/v1",
        "kind": "Deployment",
        "metadata": {"name": name, "namespace": namespace,
                     "labels": {CLONE_LABEL: name}},
        "spec": {
            "replicas": 1,
            "selector": {"matchLabels": {CLONE_LABEL: name}},
            "template": template,
        },
    }


def _k8s_create_clone(provider: ContainerPlatform, ref: WorkloadRef,
                      name: str, *, sleep=None) -> WorkloadRef:
    """Copy the target pod's owning Deployment as a one-replica clone and
    wait for its pod. Returns the clone POD's ref (catalog actions resolve
    controllers from pod refs)."""
    import json as _json
    import tempfile as _tempfile
    import time as _time

    controller = remediation._resolve_controller(provider, ref)
    if controller.get("kind", "").lower() != "deployment":
        raise remediation.RemediationError(
            f"experiments clone Deployments; {ref.name} is owned by "
            f"{controller.get('kind') or 'nothing'}"
        )
    namespace = controller.get("namespace") or ref.namespace or "default"
    current = remediation._kubectl_json(
        provider, ["get", "deployment", controller["name"],
                   "-n", namespace, "-o", "json"])
    manifest = _k8s_clone_manifest(current, name, namespace)
    with _tempfile.NamedTemporaryFile("w", suffix=".json",
                                      delete=False) as fh:
        fh.write(_json.dumps(manifest))
        path = fh.name
    try:
        proc = provider._run(["create", "-f", path], check=False)
        if proc.returncode != 0:
            raise remediation.RemediationError(
                (proc.stderr or "").strip() or "kubectl create failed")
    finally:
        try:
            os.unlink(path)
        except OSError:
            pass

    # Wait for the clone pod to exist (it may still be Pending — that's
    # fine; the verify step judges its eventual state).
    napper = sleep or _time.sleep
    for _ in range(_K8S_POD_WAIT_TRIES):
        pods = remediation._kubectl_json(
            provider, ["get", "pods", "-n", namespace,
                       "-l", f"{CLONE_LABEL}={name}", "-o", "json"])
        items = pods.get("items") or []
        if items:
            pod_name = (items[0].get("metadata") or {}).get("name", "")
            if pod_name:
                return WorkloadRef(name=pod_name, namespace=namespace,
                                   platform="kubernetes")
        napper(_K8S_POD_WAIT_SECONDS)
    # Don't leak the deployment we just created.
    destroy_clone(provider,
                  WorkloadRef(name=name, namespace=namespace,
                              platform="kubernetes"),
                  deployment=name)
    raise remediation.RemediationError(
        f"clone deployment {name} created but no pod appeared "
        f"(label {CLONE_LABEL}={name})")


def _k8s_find_clone_pod(provider: ContainerPlatform, namespace: str,
                        name: str) -> WorkloadRef | None:
    """The newest pod carrying the clone label — after a spec-change
    candidate, the clone Deployment replaces its pod, so verification
    must re-discover rather than re-read a stale ref."""
    try:
        pods = remediation._kubectl_json(
            provider, ["get", "pods", "-n", namespace,
                       "-l", f"{CLONE_LABEL}={name}", "-o", "json"])
    except remediation.RemediationError:
        return None
    items = pods.get("items") or []
    if not items:
        return None
    newest = max(items, key=lambda p: (p.get("metadata") or {}
                                       ).get("creationTimestamp", ""))
    pod_name = (newest.get("metadata") or {}).get("name", "")
    if not pod_name:
        return None
    return WorkloadRef(name=pod_name, namespace=namespace,
                       platform="kubernetes")


def run_experiment(provider: ContainerPlatform, ref: WorkloadRef,
                   proposal: dict, n: int, *, gate=None,
                   verify_wait: int = remediation.DEFAULT_VERIFY_WAIT,
                   sleep=None) -> ExperimentResult:
    """Gate, clone, apply the candidate to the clone, verify, destroy.

    ``proposal`` is a **validated** catalog proposal (the shape
    ``propose_remediation`` returns). Never raises for a candidate that
    doesn't work — the verdict is the result. ``sleep`` is injectable
    for tests.
    """
    import time as _time

    name = clone_name(ref.name, n)
    result = ExperimentResult(clone=name)
    napper = sleep or _time.sleep

    # Validate the candidate against the catalog BEFORE creating anything.
    try:
        params = remediation.parse_params(
            proposal["action"], proposal.get("params") or {})
        plan = remediation.make_plan(provider, ref, proposal["action"], params)
    except (remediation.RemediationError, ProviderError, KeyError) as exc:
        result.error = f"candidate failed validation: {exc}"
        return result

    # Fail closed: a new workload doesn't run on nobody's say-so.
    if gate is None:
        result.denied = True
        result.error = ("no approval gate supplied — experiments are "
                        "deny-by-default")
        return result
    from dataclasses import asdict
    decision = gate.request(_gate_descriptor(ref, name, proposal, asdict(plan)))
    if not is_allowed(decision):
        result.denied = True
        result.error = "denied by approval gate"
        return result

    is_k8s = ref.platform in ("kubernetes", "openshift")
    try:
        if is_k8s:
            clone = _k8s_create_clone(provider, ref, name, sleep=sleep)
        else:
            clone = create_clone(provider, ref, name)
    except (remediation.RemediationError, ProviderError) as exc:
        result.error = f"could not create clone: {exc}"
        return result

    try:
        # Re-plan against the clone so the action targets it, then apply
        # ungated — the experiment gate above covered the whole unit.
        clone_plan = remediation.make_plan(provider, clone,
                                           proposal["action"], params)
        baseline = ({} if is_k8s
                    else remediation.capture_baseline(provider, clone))
        applied = remediation.execute(provider, clone, clone_plan, gate=None)
        if not applied.executed:
            result.error = f"candidate did not execute on the clone: " \
                           f"{applied.result}"
            return result
        result.ran = True
        if is_k8s:
            # Spec changes replace the clone pod — wait, re-discover the
            # newest one by label, and judge its state directly.
            napper(max(1, verify_wait))
            fresh = _k8s_find_clone_pod(provider, clone.namespace or
                                        "default", name)
            if fresh is None:
                result.outcome = "unknown"
                result.detail = "clone pod not found after the candidate"
                return result
            try:
                w = provider.get_workload(fresh)
            except ProviderError as exc:
                result.outcome = "unknown"
                result.detail = f"could not read clone pod: {exc}"
                return result
            if w.running:
                result.outcome = "recovered"
                result.detail = (f"clone pod {fresh.name} is running "
                                 f"(status={w.status})")
            else:
                result.outcome = "still-failing"
                result.detail = (f"clone pod {fresh.name} not running "
                                 f"(status={w.status}, "
                                 f"exit={w.exit_code})")
            return result
        verification = remediation.verify_recovery(
            provider, clone, baseline, clone_plan.action, verify_wait)
        result.outcome = verification.get("outcome", "unknown")
        result.detail = verification.get("reason", "")
        return result
    except (remediation.RemediationError, ProviderError) as exc:
        result.error = f"experiment failed: {exc}"
        return result
    finally:
        destroy_clone(provider, clone, deployment=name if is_k8s else None)
