"""The opt-in ``script`` action — coded fixes (Stage 16B — HLD §20.4).

The Coder agent (or a CLI user) supplies a short bash/python script that
executes **inside the target container** via ``provider.exec`` — the only
place a fix can act; the 13D sandbox stays observation-only. Like
``shell`` (7E), this escapes the typed-catalog safety property, so it is
off by default: opt in via :func:`enable_script_action`, the CLI's
``--allow-script``, or ``PODDEBUGGER_ALLOW_SCRIPT=1``.

The remaining safety boundary is the approval gate. Its descriptor's
action string is ``script:<language>:<hash12>`` — the plan (and therefore
the gate prompt) carries the full script body, and a persistent rule can
pre-approve exactly one (language, script) pair by its hash, never
"all scripts". One freeform-execution boundary shared with ``shell``:
risk is hard-wired ``high``, there is no automatic reversal, and
``verify_recovery`` re-reads the same ref afterwards (the container is
not replaced by an exec).
"""

from __future__ import annotations

import hashlib
from dataclasses import asdict, replace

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

_SCRIPT_ENV_FLAG = "PODDEBUGGER_ALLOW_SCRIPT"
_SCRIPT_MAX_OUTPUT_CHARS = 4000
#: Same interpreter map as the 13D sandbox — kept local so the
#: remediation package never imports scaffold code.
LANGUAGES = {
    "bash": ("sh", "-c"),
    "python": ("python3", "-c"),
}


def script_hash(language: str, script: str) -> str:
    """sha256 over language + body — identical to the sandbox's hash, so
    a script pre-approved for sandbox probing shares its identity here."""
    return hashlib.sha256(f"{language}\n{script}".encode()).hexdigest()


def _parse_script(raw: dict) -> dict:
    language = str(raw.get("language") or "bash").strip().lower()
    if language not in LANGUAGES:
        raise RemediationError(
            f"'script' language must be one of {sorted(LANGUAGES)}"
        )
    body = str(raw.get("script") or "").strip()
    if not body:
        raise RemediationError("'script' requires a non-empty 'script' body")
    extra = set(raw) - {"language", "script", "container"}
    if extra:
        raise RemediationError(
            f"'script' got unexpected params: {sorted(extra)}"
        )
    out = {"language": language, "script": body}
    if raw.get("container"):
        out["container"] = str(raw["container"]).strip()
    return out


def _plan_script(provider: ContainerPlatform, ref: WorkloadRef,
                 params: dict) -> Plan:
    if provider.name == "kubernetes":
        _check_namespace(ref)
    body = params["script"]
    digest = script_hash(params["language"], body)
    first = next((ln for ln in body.splitlines() if ln.strip()), "")
    return Plan(
        action="script",
        risk="high",
        params=params,
        target=f"container {params.get('container') or ref.name}",
        summary=(f"{params['language']} script {digest[:12]}: "
                 f"{first if len(first) <= 60 else first[:57] + '...'}"),
        old={},
        new={"executed_script": body},
        # Open-ended side effects — no automatic reversal (like shell).
        reversal={},
    )


def _execute_script(provider, ref: WorkloadRef, plan: Plan) -> ActionResult:
    interpreter = LANGUAGES[plan.params["language"]]
    target = ref
    if plan.params.get("container"):
        target = replace(ref, container=plan.params["container"])
    try:
        output = provider.exec(target, [*interpreter, plan.params["script"]])
    except ProviderError as exc:
        return ActionResult(
            "script", False, str(exc),
            plan=asdict(plan), reversal=None,
        )
    if len(output) > _SCRIPT_MAX_OUTPUT_CHARS:
        output = output[:_SCRIPT_MAX_OUTPUT_CHARS] + "\n…(truncated)"
    return ActionResult(
        "script", True,
        output or "(no output)",
        plan=asdict(plan), reversal=None,
    )


def _gate_action(plan: Plan) -> str:
    """Hash-scoped descriptor action: a persistent approval rule matches
    exactly one script, never the action wholesale."""
    digest = script_hash(plan.params["language"], plan.params["script"])
    return f"script:{plan.params['language']}:{digest[:12]}"


def enable_script_action() -> None:
    """Opt-in registration for the freeform ``script`` catalog action.

    Off by default. Call once at startup (the CLI does so for
    ``--allow-script``, or when ``PODDEBUGGER_ALLOW_SCRIPT=1`` is set).

    Trade-offs versus the typed catalog actions — same family as 7E's
    ``shell``, with two differences:

    - Multi-line bash/python bodies instead of one command string, so
      the Coder agent's ``purpose:"fix"`` scripts can route through it
      (the engine converts them into this action inside the solve loop).
    - The gate descriptor's action is ``script:<lang>:<hash12>``, so
      ``poddebugger approvals add`` can pre-approve exactly one script.

    Risk is hard-wired ``high``; no automatic reversal; output captured
    (truncated at 4000 chars) into ``ActionResult.result``.
    """
    CATALOG["script"] = ActionSpec(
        name="script", risk="high",
        platforms=("podman", "kubernetes"),
        description=(
            "Run a short bash/python script inside the target container. "
            "Use only when no typed action fits — has no automatic "
            "reversal; recovery verification re-reads the workload."
        ),
        parse=_parse_script, plan=_plan_script, execute=_execute_script,
        gate_action=_gate_action,
    )


def script_action_enabled() -> bool:
    """Whether the ``script`` action is currently in the catalog."""
    return "script" in CATALOG
