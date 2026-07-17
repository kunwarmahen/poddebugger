"""Post-remediation verification (Phase 7D — HLD §12.7)."""

from __future__ import annotations

import time

from ..models import WorkloadRef
from ..providers.base import ContainerPlatform, ProviderError


# Actions whose effect is observable on the same workload ref. ``restart`` on
# Kubernetes deletes the pod (the controller recreates a *different* pod), so
# the original ref becomes stale — we mark verification as "unknown" rather
# than attempt a brittle controller-walk in this iteration.
_VERIFY_SAME_REF = {"restart", "set-resources", "adjust-probe", "scale", "rollback",
                    "set-env", "set-image", "recreate",
                    # 16B: an exec doesn't replace the container, so the
                    # same ref stays observable on both platforms — and a
                    # coded fix's whole point in the solve loop is that
                    # verification is meaningful.
                    "script"}
# On Kubernetes these create a *new* pod (different name), so the original ref
# goes stale exactly like `restart`. On Podman they recreate the container
# under the SAME name, so re-reading the ref works.
_VERIFY_NEW_POD_ON_K8S = {"restart", "set-env", "set-image", "recreate"}
DEFAULT_VERIFY_WAIT = 5


def capture_baseline(provider: ContainerPlatform, ref: WorkloadRef) -> dict:
    """Snapshot the fields verify_recovery compares against.

    Tolerant by design: a provider error returns an empty dict so the caller
    can still execute (verification just reports ``unknown``).
    """
    try:
        w = provider.get_workload(ref)
    except ProviderError as exc:
        return {"error": str(exc)}
    return {
        "status": w.status,
        "running": bool(w.running),
        "restart_count": int(w.restart_count or 0),
        "exit_code": w.exit_code,
        "oom_killed": bool(w.oom_killed),
        "health_status": w.health_status,
    }


def verify_recovery(
    provider: ContainerPlatform,
    ref: WorkloadRef,
    baseline: dict,
    action: str,
    wait_seconds: int = DEFAULT_VERIFY_WAIT,
    *,
    sleep=None,
) -> dict:
    """Re-read the workload after an action and judge recovery.

    Outcome (``HLD §12.7``):
    - ``recovered``   — the workload is running and no new failure observed.
    - ``still-failing`` — restart_count climbed or the workload is back in a
      failing state.
    - ``unknown``     — the ref no longer points at a single observable pod
      (e.g. Kubernetes ``restart``), or the provider could not be read.
    - ``skipped``     — ``wait_seconds <= 0``.

    ``sleep`` is injected so tests can drive verification without waiting.
    """
    if wait_seconds is None or wait_seconds <= 0:
        return {"outcome": "skipped",
                "reason": "verification disabled (wait_seconds <= 0)",
                "baseline": baseline,
                "observed": {},
                "waited_seconds": 0}

    # Some actions destroy/recreate the original ref — don't pretend to verify.
    if action in _VERIFY_NEW_POD_ON_K8S and ref.platform in ("kubernetes", "openshift"):
        return {"outcome": "unknown",
                "reason": "the change replaces the pod; its controller creates a "
                          "new pod with a different name — check the workload",
                "baseline": baseline, "observed": {},
                "waited_seconds": 0}
    if action not in _VERIFY_SAME_REF:
        return {"outcome": "skipped",
                "reason": f"no verification rule for action {action!r}",
                "baseline": baseline, "observed": {}, "waited_seconds": 0}

    (sleep or time.sleep)(wait_seconds)

    try:
        # The K8s provider caches pod inspects; bust it so we see fresh state.
        if hasattr(provider, "_pod_cache"):
            provider._pod_cache.clear()
        if hasattr(provider, "_inspect_cache"):
            provider._inspect_cache.clear()
        observed = capture_baseline(provider, ref)
    except ProviderError as exc:
        return {"outcome": "unknown",
                "reason": f"could not re-read workload: {exc}",
                "baseline": baseline, "observed": {},
                "waited_seconds": wait_seconds}

    if "error" in observed:
        return {"outcome": "unknown",
                "reason": observed["error"],
                "baseline": baseline, "observed": observed,
                "waited_seconds": wait_seconds}

    rc_before = int(baseline.get("restart_count", 0) or 0)
    rc_after = int(observed.get("restart_count", 0) or 0)
    # restart_count climbed past the action itself → still crashing.
    if rc_after > rc_before + (1 if action == "restart" else 0):
        return {"outcome": "still-failing",
                "reason": f"restart_count rose from {rc_before} to {rc_after}",
                "baseline": baseline, "observed": observed,
                "waited_seconds": wait_seconds}
    if observed.get("oom_killed") and not baseline.get("oom_killed"):
        return {"outcome": "still-failing",
                "reason": "container was OOM-killed after the action",
                "baseline": baseline, "observed": observed,
                "waited_seconds": wait_seconds}
    if not observed.get("running"):
        # If the baseline wasn't running either, "recovered" would be a lie.
        if not baseline.get("running"):
            return {"outcome": "unknown",
                    "reason": "workload still not running — controller may "
                              "still be creating it; re-check shortly",
                    "baseline": baseline, "observed": observed,
                    "waited_seconds": wait_seconds}
        return {"outcome": "still-failing",
                "reason": f"workload not running (status={observed.get('status')!r})",
                "baseline": baseline, "observed": observed,
                "waited_seconds": wait_seconds}
    return {"outcome": "recovered",
            "reason": f"workload is running and stable (restart_count={rc_after})",
            "baseline": baseline, "observed": observed,
            "waited_seconds": wait_seconds}

