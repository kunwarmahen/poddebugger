"""The opt-in freeform `shell` action (Stage 7E — HLD §12.9)."""

from __future__ import annotations

from dataclasses import asdict

from ...models import WorkloadRef
from ...providers.base import ContainerPlatform, ProviderError
from ..catalog import (
    CATALOG,
    ActionResult,
    ActionSpec,
    Plan,
    RemediationError,
    _check_namespace,
)


# --- shell action (opt-in — HLD §12.9) --------------------------------------
#
# The `shell` action runs an arbitrary command inside the target container.
# It is NOT in the catalog by default because it weakens the safety
# property that "the LLM never emits a command" — with `shell` enabled, the
# LLM proposes a command string that the engine executes verbatim. Opt in
# via :func:`enable_shell_action` or, from the CLI, the `--allow-shell`
# flag.
#
# Even when enabled, the action is `risk: high`, which keeps it out of the
# default `--max-risk low` auto-apply tier. A run that wants the agent to
# auto-pick shell needs BOTH `--allow-shell` AND `--max-risk high`.

# CLI users may set this for direct invocations too (`remediate --action
# shell`); the env var avoids needing to pass `--allow-shell` every time.
_SHELL_ENV_FLAG = "PODDEBUGGER_ALLOW_SHELL"
_SHELL_MAX_OUTPUT_CHARS = 4000


def _parse_shell(raw: dict) -> dict:
    cmd = str(raw.get("command", "")).strip()
    if not cmd:
        raise RemediationError("'shell' requires a non-empty 'command' string")
    extra = set(raw) - {"command"}
    if extra:
        raise RemediationError(f"'shell' got unexpected params: {sorted(extra)}")
    return {"command": cmd}


def _plan_shell(provider: ContainerPlatform, ref: WorkloadRef, params: dict) -> Plan:
    if provider.name == "kubernetes":
        _check_namespace(ref)
    cmd = params["command"]
    return Plan(
        action="shell",
        risk="high",
        params=params,
        target=f"container {ref.name}",
        summary=f"shell: {cmd if len(cmd) <= 80 else cmd[:77] + '...'}",
        old={},
        new={"executed_command": cmd},
        # No automatic reversal — shell side effects are open-ended.
        reversal={},
    )


def _execute_shell(provider, ref: WorkloadRef, plan: Plan) -> ActionResult:
    cmd = plan.params["command"]
    try:
        output = provider.exec(ref, ["sh", "-c", cmd])
    except ProviderError as exc:
        return ActionResult(
            "shell", False, str(exc),
            plan=asdict(plan), reversal=None,
        )
    if len(output) > _SHELL_MAX_OUTPUT_CHARS:
        output = output[:_SHELL_MAX_OUTPUT_CHARS] + "\n…(truncated)"
    return ActionResult(
        "shell", True,
        output or "(no output)",
        plan=asdict(plan), reversal=None,
    )


def enable_shell_action() -> None:
    """Opt-in registration for the freeform ``shell`` catalog action.

    Off by default. Call this once at startup (the CLI does so when
    ``--allow-shell`` is passed, or when ``PODDEBUGGER_ALLOW_SHELL=1`` is
    set in the environment).

    Trade-offs versus the typed catalog actions:

    - The LLM (or a CLI user) now supplies a command string that the
      engine executes verbatim. The safety boundary is the *approval
      gate*, not the catalog — so this is meaningful only when paired
      with a real :class:`poddebugger.approvals.ApprovalGate`.
    - Risk is hard-wired to ``"high"``. The agent path
      (``analyze --fix --confirm``) only auto-applies it when
      ``--max-risk high`` is also passed.
    - No automatic reversal; ``verify_recovery`` skips this action.
    - Output is captured (truncated at 4000 chars) and surfaced in the
      ``ActionResult.result`` field.
    """
    CATALOG["shell"] = ActionSpec(
        name="shell", risk="high",
        platforms=("podman", "kubernetes"),
        description=(
            "Run an arbitrary shell command inside the target container. "
            "Use only when no typed action fits — has no automatic reversal "
            "and no recovery verification."
        ),
        parse=_parse_shell, plan=_plan_shell, execute=_execute_shell,
    )


def shell_action_enabled() -> bool:
    """Whether the ``shell`` action is currently in the catalog."""
    return "shell" in CATALOG

