"""The opt-in ``build`` action — build-and-try image (Phase 14 — HLD §21).

The Coder (or a CLI user) supplies a **Dockerfile**; this action turns it
into a local image the existing ``set-image`` action can then deploy —
with its own gate, and set-image's captured reversal. Building runs the
Dockerfile's RUN instructions in build containers (arbitrary code), so
this is the highest-trust freeform action: off by default
(:func:`enable_build_action` / ``--allow-build`` /
``PODDEBUGGER_ALLOW_BUILD=1``), risk ``high``, the gate shows the full
Dockerfile, and the descriptor action ``build:<hash12>`` lets persistent
rules pre-approve exactly one Dockerfile.

Podman only: the local image store is directly usable by the runtime.
Kubernetes needs a registry the cluster can pull from — an open question
(HLD §21.3), not a half-built path.
"""

from __future__ import annotations

import hashlib
import subprocess
import tempfile
from dataclasses import asdict
from pathlib import Path

from ...models import WorkloadRef
from ...providers.base import ContainerPlatform
from ..catalog import (
    CATALOG,
    ActionResult,
    ActionSpec,
    Plan,
    RemediationError,
)

_BUILD_ENV_FLAG = "PODDEBUGGER_ALLOW_BUILD"
_BUILD_TIMEOUT = 300           # seconds — builds outlive the 30s provider verb
_BUILD_OUTPUT_TAIL = 4000


def dockerfile_hash(dockerfile: str) -> str:
    return hashlib.sha256(dockerfile.encode()).hexdigest()


def default_tag(dockerfile: str) -> str:
    """Deterministic per Dockerfile, so a re-proposed build hits the
    local cache instead of minting a new tag."""
    return f"pd-built-{dockerfile_hash(dockerfile)[:8]}"


def _parse_build(raw: dict) -> dict:
    dockerfile = str(raw.get("dockerfile") or "").strip()
    if not dockerfile:
        raise RemediationError("'build' requires a non-empty 'dockerfile'")
    if not any(ln.strip().upper().startswith("FROM")
               for ln in dockerfile.splitlines()):
        raise RemediationError("'build' dockerfile has no FROM instruction")
    extra = set(raw) - {"dockerfile", "tag"}
    if extra:
        raise RemediationError(f"'build' got unexpected params: {sorted(extra)}")
    out = {"dockerfile": dockerfile}
    if raw.get("tag"):
        out["tag"] = str(raw["tag"]).strip()
    return out


def build_tag(params: dict) -> str:
    return params.get("tag") or default_tag(params["dockerfile"])


def _plan_build(provider: ContainerPlatform, ref: WorkloadRef,
                params: dict) -> Plan:
    dockerfile = params["dockerfile"]
    tag = build_tag(params)
    lines = len(dockerfile.splitlines())
    return Plan(
        action="build",
        risk="high",
        params=params,
        target=f"image {tag}",
        summary=f"build image {tag} from a {lines}-line Dockerfile "
                "(RUN steps execute during the build)",
        old={},
        new={"image": tag},
        # The built image is inert until set-image deploys it; remove it
        # manually with `podman rmi <tag>` if unwanted.
        reversal={},
    )


def _execute_build(provider, ref: WorkloadRef, plan: Plan) -> ActionResult:
    tag = build_tag(plan.params)
    binary = getattr(provider, "_bin", None) or "podman"
    with tempfile.TemporaryDirectory(prefix="pd-build-") as ctx:
        # An EMPTY build context, deliberately: fix-Dockerfiles start FROM
        # an existing image; COPY-from-context is impossible by design.
        dfile = Path(ctx) / "Dockerfile"
        dfile.write_text(plan.params["dockerfile"])
        try:
            proc = subprocess.run(
                [binary, "build", "-t", tag, "-f", str(dfile), ctx],
                capture_output=True, text=True, timeout=_BUILD_TIMEOUT)
        except FileNotFoundError:
            return ActionResult("build", False,
                                f"'{binary}' not found on PATH",
                                plan=asdict(plan), reversal=None)
        except subprocess.TimeoutExpired:
            return ActionResult("build", False,
                                f"build timed out after {_BUILD_TIMEOUT}s",
                                plan=asdict(plan), reversal=None)
    out = ((proc.stdout or "") + (("\n" + proc.stderr) if proc.stderr else "")).strip()
    if len(out) > _BUILD_OUTPUT_TAIL:
        out = "…" + out[-_BUILD_OUTPUT_TAIL:]
    if proc.returncode != 0:
        return ActionResult("build", False,
                            out or "build failed",
                            plan=asdict(plan), reversal=None)
    return ActionResult("build", True,
                        f"built {tag}\n{out}" if out else f"built {tag}",
                        plan=asdict(plan), reversal=None)


def _gate_action(plan: Plan) -> str:
    return f"build:{dockerfile_hash(plan.params['dockerfile'])[:12]}"


def enable_build_action() -> None:
    """Opt-in registration for the ``build`` catalog action (Phase 14).

    Off by default. The CLI enables it for ``--allow-build`` or when
    ``PODDEBUGGER_ALLOW_BUILD=1``. Building executes the Dockerfile's
    RUN instructions — the gate shows the full Dockerfile, and the
    hash-scoped descriptor (``build:<hash12>``) lets a persistent rule
    pre-approve exactly one Dockerfile, never "all builds".
    """
    CATALOG["build"] = ActionSpec(
        name="build", risk="high",
        platforms=("podman",),
        description=(
            "Build a local image from a supplied Dockerfile (empty build "
            "context — start FROM an existing image). The image is inert "
            "until set-image deploys it; no automatic reversal."
        ),
        parse=_parse_build, plan=_plan_build, execute=_execute_build,
        gate_action=_gate_action,
    )


def build_action_enabled() -> bool:
    """Whether the ``build`` action is currently in the catalog."""
    return "build" in CATALOG
