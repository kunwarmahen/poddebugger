"""PodDebugger CLI — the read-only analysis entrypoint (MVP / Phase 1).

Usage:
    poddebugger analyze <container-or-pod> [options]

Gathers status/events/logs/spec for a workload, sends them to an LLM, and
prints a root-cause analysis with suggested fixes.
"""

from __future__ import annotations

import argparse
import dataclasses
import json
import sys

from . import __version__, approvals, remediation
from .collector import collect
from .config import Config
from .llm import LLMError
from .models import DiagnosticContext, Diagnosis
from .providers import ProviderError, get_provider
from .scaffold.engine import (
    DEFAULT_MAX_ITERATIONS,
    DEFAULT_MAX_LLM_CALLS,
    DEFAULT_MAX_WALL,
    SOLVE_MAX_ITERATIONS,
    SOLVE_MAX_LLM_CALLS,
    InvestigationEngine,
)
from .scaffold.llms import AgentLLMs
from .scaffold.search import SearchError, get_backend


# --- rendering ---------------------------------------------------------------

def _render_context(ctx: DiagnosticContext) -> str:
    w = ctx.workload
    lines = [f"workload: {w.ref}  ({w.ref.platform})", ""]
    lines += w.summary_lines()
    lines.append("")
    lines.append(f"events: {len(ctx.events)}")
    for e in ctx.events[-15:]:
        lines.append(f"  {e.line()}")
    if ctx.notes:
        lines.append("")
        lines.append("notes:")
        lines += [f"  - {n}" for n in ctx.notes]
    log_preview = (ctx.logs or "(no logs)").splitlines()[-20:]
    lines.append("")
    lines.append("logs (last 20 lines):")
    lines += [f"  {ln}" for ln in log_preview]
    if ctx.deep_inspection:
        lines.append("")
        lines.append("deep inspection:")
        for label, output in ctx.deep_inspection.items():
            lines.append(f"  [{label}]")
            lines += [f"    {ln}" for ln in output.splitlines()[:8]]
    return "\n".join(lines)


def _render_diagnosis(d: Diagnosis) -> str:
    bar = "=" * 60
    lines = [bar, "  PodDebugger — Diagnosis", bar, ""]
    lines.append(f"Summary:    {d.summary}")
    lines.append(f"Confidence: {d.confidence:.0%}")
    lines.append("")
    lines.append("Root cause:")
    lines.append(f"  {d.root_cause}")
    if d.evidence:
        lines.append("")
        lines.append("Evidence:")
        lines += [f"  - {e}" for e in d.evidence]
    if d.suggested_fixes:
        lines.append("")
        lines.append("Suggested fixes:")
        for i, f in enumerate(d.suggested_fixes, 1):
            lines.append(f"  {i}. [{f.risk} risk] {f.action}")
            if f.rationale:
                lines.append(f"     why: {f.rationale}")
    if d.needs_deep_inspection:
        lines.append("")
        lines.append(
            "! The model wants live in-container state — re-run with --deep "
            "(injects read-only probes; the container must be running)."
        )
    lines.append("")
    return "\n".join(lines)


def _diagnosis_to_dict(d: Diagnosis) -> dict:
    return dataclasses.asdict(d)


# --- command -----------------------------------------------------------------

def _cmd_analyze(args: argparse.Namespace) -> int:
    cfg = Config.from_env()
    if cfg.env_file:
        print(f"(loaded config from {cfg.env_file})", file=sys.stderr)
    if args.platform:
        cfg.platform = args.platform
    if args.llm_provider:
        cfg.llm_provider = args.llm_provider
    if args.model:
        cfg.llm_model = args.model
    if args.log_lines:
        cfg.log_lines = args.log_lines

    try:
        provider = get_provider(cfg.platform)
        provider.preflight()
        ref = provider.resolve(args.target, namespace=args.namespace)
        if args.container:
            ref.container = args.container
    except ProviderError as exc:
        print(f"error: {exc}", file=sys.stderr)
        return 1

    # Phase 11 — build the approval gate once; reused for direct deep
    # inspection (--no-llm --deep), the scaffold engine, and the
    # applied-proposal path below.
    analyze_gate = approvals.make_gate(
        yes=args.yes,
        no_prompt=args.no_prompt,
        mode=args.approvals or cfg.approvals_mode,
    )

    # --no-llm: dump the collected context only — no investigation.
    if args.no_llm:
        try:
            ctx = collect(provider, ref, log_lines=cfg.log_lines)
        except ProviderError as exc:
            print(f"error: {exc}", file=sys.stderr)
            return 1
        if args.deep and ctx.workload.running:
            from . import deepinspect

            try:
                ctx.deep_inspection = deepinspect.run(
                    provider, ref, gate=analyze_gate,
                )
            except ProviderError as exc:
                ctx.notes.append(f"deep inspection skipped: {exc}")
        print(_render_context(ctx))
        return 0

    # Phase 15C — optional prompt pack (validated on load).
    prompt_pack = None
    pack_dir = args.prompt_pack or cfg.prompt_pack
    if pack_dir:
        from . import promptpack

        try:
            prompt_pack = promptpack.load_pack(pack_dir)
        except (promptpack.PromptPackError, OSError) as exc:
            print(f"error: {exc}", file=sys.stderr)
            return 1

    # Full multi-agent investigation (the Phase 6 scaffold — HLD §11).
    # Each agent uses the default LLM unless a PODDEBUGGER_<ROLE>_LLM_* override
    # is set; AgentLLMs resolves that per role.
    try:
        llms = AgentLLMs.from_config(cfg)
        # Phase 8: --research enables the Librarian. The backend defaults to
        # noop (air-gap safe); ``--search-backend`` or PODDEBUGGER_SEARCH_BACKEND
        # picks a real one.
        search_backend = None
        if args.research:
            try:
                search_backend = get_backend(
                    args.search_backend or cfg.search_backend
                )
            except SearchError as exc:
                print(f"error: {exc}", file=sys.stderr)
                return 1
        # Phase 16A — `poddebugger solve` / `analyze --solve`: fixing is part
        # of the loop, so remediation is always on and budgets are raised.
        solving = bool(getattr(args, "solve", False))
        # §1.3 — --context-secret values join the context (the LLM needs
        # them) but are redacted from the workspace trail and all output.
        secrets = _parse_context(getattr(args, "context_secret", None))
        context = _parse_context(args.context)
        context.update(secrets)
        engine = InvestigationEngine(
            provider, llms,
            log_lines=cfg.log_lines,
            verbose=args.verbose,
            max_iterations=(SOLVE_MAX_ITERATIONS if solving
                            else 15 if args.deep else DEFAULT_MAX_ITERATIONS),
            max_llm_calls=(SOLVE_MAX_LLM_CALLS if solving
                           else DEFAULT_MAX_LLM_CALLS),
            remediation_enabled=bool(args.fix or solving),
            research_enabled=bool(args.research),
            search_backend=search_backend,
            gate=analyze_gate,
            context=context,
            secret_values=list(secrets.values()),
            max_remediation_attempts=args.max_attempts,
            learning_enabled=bool(args.learn or cfg.learn),
            specialists_enabled=bool(args.specialists or cfg.specialists),
            prompt_pack=prompt_pack,
            coder_enabled=bool(args.coder or cfg.coder),
            experiments_enabled=(getattr(args, "experiments", None) is not None
                                 or cfg.experiments),
            max_experiments=(args.experiments
                             if getattr(args, "experiments", None) is not None
                             else 2),
            ask_context=(_prompt_for_context
                         if getattr(args, "ask", False) else None),
        )
        if solving:
            solve_outcome = engine.solve(
                ref,
                max_risk=args.max_risk,
                verify_wait=getattr(args, "verify_wait",
                                    remediation.DEFAULT_VERIFY_WAIT),
                max_wall=getattr(args, "max_wall", DEFAULT_MAX_WALL),
                rollback=not getattr(args, "no_rollback", False),
            )
            diagnosis = solve_outcome["diagnosis"]
        else:
            solve_outcome = None
            diagnosis = engine.investigate(ref)
    except (LLMError, ProviderError) as exc:
        print(f"error: {exc}", file=sys.stderr)
        print("(tip: use --no-llm to dump the collected context without an LLM)",
              file=sys.stderr)
        return 1

    # Phase 7B/13A — investigate → propose → (optionally) apply, looping
    # until the workload recovers or the agent gives up. (Solve mode did
    # this inside the loop already.)
    remediation_outcome: dict | None = None
    if solving:
        diagnosis.proposed_remediation = solve_outcome.get("final_proposal")
    elif args.fix:
        try:
            remediation_outcome = engine.remediate(
                diagnosis,
                apply=bool(args.confirm),
                max_risk=args.max_risk,
            )
        except LLMError as exc:
            print(f"error: remediator failed: {exc}", file=sys.stderr)
        if remediation_outcome:
            diagnosis.proposed_remediation = remediation_outcome.get("final_proposal")

    # §1.3 — one output boundary: everything printed goes through the
    # engine's redactor (a no-op when no --context-secret was given).
    emit = lambda text: print(engine.redact_secrets(str(text)))  # noqa: E731
    if args.json:
        out = _diagnosis_to_dict(diagnosis)
        if remediation_outcome is not None:
            out["remediation"] = remediation_outcome
        if solve_outcome is not None:
            out["solve"] = {k: v for k, v in solve_outcome.items()
                            if k != "diagnosis"}
        emit(json.dumps(out, indent=2))
    else:
        emit(_render_diagnosis(diagnosis))
        if solve_outcome is not None:
            emit(_render_remediation_outcome(
                solve_outcome, recmd="solve …"))
            s = solve_outcome
            emit(f"(solve: {s['outcome']} — {len(s['attempts'])} attempts, "
                 f"{s['rollbacks']} rollbacks, "
                 f"{s.get('experiments', 0)} experiments, "
                 f"{s['wall_seconds']}s wall, {s['llm_calls']} LLM calls)")
        elif remediation_outcome is not None:
            emit(_render_remediation_outcome(remediation_outcome))
        elif diagnosis.proposed_remediation:
            emit(_render_proposal(diagnosis.proposed_remediation))
        st = engine.state
        footer = (f"(investigated with {llms.describe()} — "
                  f"{st.iteration} iterations, "
                  f"{len(st.confirmed_findings)} findings; "
                  f"trail: {engine.workspace.path})")
        # §3.5 — token accounting, shown only when a client reported it
        # (cloud SDKs do; local servers may not).
        u = llms.usage_total()
        if u.prompt_tokens or u.completion_tokens:
            footer += (f"\n(tokens: {u.prompt_tokens} prompt + "
                       f"{u.completion_tokens} completion over {u.calls} calls)")
        emit(footer)
    return 0


def _prompt_for_context(items: list) -> dict | None:
    """16E — TTY prompter the engine calls on ``needs_context`` when
    ``--ask`` is set. Hidden input for secret-looking keys; any aborted
    or empty answer cancels (the run then ends with the usual
    needs_context outcome and re-run hint)."""
    if not sys.stdin.isatty():
        return None
    import getpass

    from .remediation import _looks_secret

    print("\nThe fix needs values you must supply:")
    out: dict = {}
    for item in items or []:
        key = str(item.get("key") or "").strip()
        if not key:
            continue
        reason = str(item.get("reason") or "").strip()
        label = f"  {key} ({reason}): " if reason else f"  {key}: "
        try:
            value = (getpass.getpass(label) if _looks_secret(key)
                     else input(label))
        except (EOFError, KeyboardInterrupt):
            print("  (cancelled)")
            return None
        if not value:
            return None
        out[key] = value
    return out or None


def _parse_context(items) -> dict:
    """Turn repeated ``--context KEY=VALUE`` into a dict."""
    out: dict = {}
    for kv in items or []:
        key, sep, value = str(kv).partition("=")
        if not sep:
            raise SystemExit(f"error: --context {kv!r} must be KEY=VALUE")
        out[key.strip()] = value
    return out


def _render_remediation_outcome(outcome: dict, *,
                                recmd: str = "analyze … --fix --confirm") -> str:
    """Render the adaptive-remediation (or solve) result + attempt trail."""
    o = outcome.get("outcome", "?")
    headline = {
        "resolved": "✓ RESOLVED — the workload recovered after remediation.",
        "unresolved": "✗ UNRESOLVED — tried the fixes below; none recovered it.",
        "proposed": "Proposed remediation (not applied — use --confirm):",
        "refused": "Remediation refused by the approval gate.",
        "blocked": "Remediation blocked (risk tier / validation).",
        "needs_context": "Remediation needs values you must supply.",
        "no_action": "No catalog action fits this failure.",
    }.get(o, f"Remediation outcome: {o}")
    lines = ["", headline]

    if o == "needs_context":
        for item in outcome.get("needs_context", []):
            lines.append(f"  • {item.get('key')}: {item.get('reason')}")
        lines.append("  Re-run with --context KEY=VALUE for each, e.g.:")
        keys = " ".join(f"--context {i.get('key')}=…"
                        for i in outcome.get("needs_context", []))
        lines.append(f"    poddebugger {recmd} {keys}")
        return "\n".join(lines) + "\n"

    fp = outcome.get("final_proposal") or {}
    if o in ("proposed", "no_action") and fp:
        lines.append(_render_proposal(fp).rstrip())

    attempts = outcome.get("attempts") or []
    if attempts:
        lines.append("")
        lines.append(f"Attempts ({len(attempts)}):")
        for i, a in enumerate(attempts, 1):
            p = a.get("proposal", {})
            applied = a.get("applied", {})
            v = (applied.get("verification") or {})
            status = v.get("outcome") or (
                "skipped" if applied.get("skipped") else "applied")
            if a.get("rolled_back"):
                status += ", rolled back"
            lines.append(
                f"  {i}. {p.get('action')} {p.get('params', {})} → {status}")
            reason = v.get("reason") or applied.get("reason")
            if reason:
                lines.append(f"       {reason}")
    return "\n".join(lines) + "\n"


def _render_proposal(p: dict) -> str:
    """Pretty-print the Remediator's proposal under the diagnosis."""
    if p.get("action") == "none":
        body = f"none — {p.get('reason', '(no reason given)')}"
        if "validation_error" in p:
            body += f"\n  (rejected proposal: {p['validation_error']})"
        return f"Proposed remediation:\n  {body}\n"
    lines = [
        "Proposed remediation:",
        f"  action:          {p['action']}  ({p.get('risk', '?')} risk)",
        f"  params:          {p.get('params', {})}",
        f"  rationale:       {p.get('rationale', '')}",
        f"  expected effect: {p.get('expected_effect', '')}",
        f"  model confidence: {p.get('confidence', 0)}",
    ]
    if p.get("reversal"):
        lines.append(f"  reversal:        {p['reversal']}")
    lines.append("  (use --confirm to apply; --max-risk medium to allow medium-risk actions)")
    return "\n".join(lines) + "\n"


def _cmd_remediate(args: argparse.Namespace) -> int:
    cfg = Config.from_env()
    if cfg.env_file:
        print(f"(loaded config from {cfg.env_file})", file=sys.stderr)
    if args.platform:
        cfg.platform = args.platform

    # --- Phase 7D: --undo replays the reversal captured on the prior apply.
    if args.undo is not None:
        return _cmd_remediate_undo(args, cfg)

    if not args.target:
        print("error: target is required (or pass --undo to revert the prior "
              "remediation)", file=sys.stderr)
        return 2

    try:
        provider = get_provider(cfg.platform)
        provider.preflight()
        ref = provider.resolve(args.target, namespace=args.namespace)
        if args.container:
            ref.container = args.container
        params = remediation.parse_params(args.action, args.param or [])
        plan = remediation.make_plan(provider, ref, args.action, params)
    except (ProviderError, remediation.RemediationError) as exc:
        print(f"error: {exc}", file=sys.stderr)
        return 1

    return _run_plan(provider, ref, plan, args, label="remediation")


def _cmd_remediate_undo(args: argparse.Namespace, cfg: Config) -> int:
    """Replay the reversal captured by a prior ``remediate --confirm``."""
    try:
        provider = get_provider(cfg.platform)
        provider.preflight()
        # --undo takes an optional PATH (empty string = "use the auto-saved
        # file for this target"); without an explicit target we *require* a
        # path so we know whose state to read.
        path = args.undo if args.undo else None
        ref_hint = None
        if not path:
            if not args.target:
                print("error: --undo without PATH needs the original target "
                      "(or pass --undo PATH directly)", file=sys.stderr)
                return 2
            ref_hint = provider.resolve(args.target, namespace=args.namespace)
            if args.container:
                ref_hint.container = args.container
        payload = remediation.load_for_undo(ref=ref_hint, path=path)
        ref, action, params = remediation.undo_from(payload)
        # The reversal action may be supported on this provider only if its
        # platform matches; trust the saved target's platform.
        if ref.platform != provider.name and not (
            ref.platform == "openshift" and provider.name == "kubernetes"
        ):
            print(f"error: saved remediation is for platform {ref.platform!r} "
                  f"but CLI is using {provider.name!r}; pass --platform to match",
                  file=sys.stderr)
            return 1
        cleaned = remediation.parse_params(action, params)
        plan = remediation.make_plan(provider, ref, action, cleaned)
    except (ProviderError, remediation.RemediationError) as exc:
        print(f"error: {exc}", file=sys.stderr)
        return 1
    return _run_plan(provider, ref, plan, args, label="undo")


def _run_plan(provider, ref, plan, args: argparse.Namespace, *, label: str) -> int:
    """Shared dry-run / confirm / execute / verify flow."""
    # Dry-run / no --confirm: print the plan, do not execute.
    if args.dry_run or not args.confirm:
        if args.json:
            print(json.dumps({
                "action": plan.action,
                "executed": False,
                "result": f"dry run — re-run with --confirm to {label}",
                "plan": _plan_to_dict(plan),
                "reversal": plan.reversal or None,
                "target": _ref_to_dict(ref),
            }, indent=2))
        else:
            print(remediation.render_plan(plan))
            print()
            print(f"dry run — re-run with --confirm to {label}")
        return 0

    # Capture baseline *before* mutating so verify_recovery has something
    # to compare against.
    wait_seconds = 0 if args.no_verify else max(0, args.verify_wait)
    baseline = remediation.capture_baseline(provider, ref) if wait_seconds > 0 else {}

    # Phase 11 — build the approval gate based on flags + TTY state.
    gate = approvals.make_gate(
        yes=args.yes,
        no_prompt=args.no_prompt,
        mode=getattr(args, "approvals", None) or Config.from_env().approvals_mode,
    )

    result = remediation.execute(provider, ref, plan, gate=gate)
    if not result.executed and result.result.startswith("refused by approval gate"):
        # Non-TTY refusal: surface a friendly hint about --yes / --no-prompt.
        hint = (
            "  hint: re-run on a TTY to be prompted, pass --yes to auto-approve, "
            "or add a rule with `poddebugger approvals add ...`"
        )
        if not args.json:
            print(hint, file=sys.stderr)

    verification = None
    if result.executed and wait_seconds > 0:
        verification = remediation.verify_recovery(
            provider, ref, baseline, plan.action, wait_seconds,
        )
    elif result.executed:
        verification = {"outcome": "skipped",
                        "reason": "verification disabled (--no-verify)",
                        "baseline": baseline, "observed": {},
                        "waited_seconds": 0}

    # Persist a successful execution so a follow-up `--undo` can read it.
    saved_path = None
    if result.executed:
        payload = {
            "action": result.action,
            "executed": True,
            "result": result.result,
            "plan": result.plan,
            "reversal": result.reversal,
            "target": _ref_to_dict(ref),
            "verification": verification,
        }
        saved_path = str(remediation.save_for_undo(ref, payload))

    if args.json:
        out = {
            "action": result.action,
            "executed": result.executed,
            "result": result.result,
            "plan": result.plan,
            "reversal": result.reversal,
            "target": _ref_to_dict(ref),
            "verification": verification,
            "saved_to": saved_path,
        }
        print(json.dumps(out, indent=2))
    else:
        status = "executed" if result.executed else "FAILED"
        print(remediation.render_plan(plan))
        print()
        print(f"{label} [{result.action}] {status}: {result.result}")
        if verification:
            print(_render_verification(verification))
        if saved_path:
            print(f"(saved for --undo: {saved_path})")
    return 0 if result.executed else 1


def _plan_to_dict(plan: remediation.Plan) -> dict:
    return dataclasses.asdict(plan)


def _ref_to_dict(ref) -> dict:
    return {
        "name": ref.name,
        "namespace": ref.namespace,
        "container": ref.container,
        "platform": ref.platform,
    }


def _render_verification(v: dict) -> str:
    """Pretty-print a verification block under a remediation result."""
    outcome = v.get("outcome", "unknown")
    icons = {"recovered": "✓", "still-failing": "✗",
             "unknown": "?", "skipped": "-"}
    line = f"verification:    [{icons.get(outcome, '?')}] {outcome}"
    reason = v.get("reason", "")
    if reason:
        line += f"  ({reason})"
    waited = v.get("waited_seconds", 0)
    if waited:
        line += f"  after {waited}s"
    return line


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="poddebugger",
        description="AI agent that troubleshoots failing pods/containers.",
    )
    parser.add_argument("--version", action="version", version=f"%(prog)s {__version__}")
    sub = parser.add_subparsers(dest="command", required=True)

    a = sub.add_parser(
        "analyze",
        help="diagnose a container or pod (runs the multi-agent investigation)",
    )
    a.add_argument("target", help="container or pod name/id")
    a.add_argument(
        "--platform",
        choices=["podman", "kubernetes", "openshift"],
        help="container runtime",
    )
    a.add_argument("--namespace", "-n", help="namespace (Kubernetes/OpenShift only)")
    a.add_argument("--container", help="specific container within a pod")
    a.add_argument("--log-lines", type=int, help="number of log lines to collect")
    a.add_argument(
        "--llm-provider",
        choices=["anthropic", "openai", "ollama", "llamacpp"],
        help="LLM backend",
    )
    a.add_argument("--model", help="LLM model id override")
    a.add_argument(
        "--deep",
        action="store_true",
        help="thorough mode: raise the investigation iteration budget",
    )
    a.add_argument(
        "--verbose", "-v",
        action="store_true",
        help="show the investigation's role-by-role progress",
    )
    a.add_argument("--no-llm", action="store_true",
                   help="dump the collected context only, skip the investigation")
    a.add_argument("--json", action="store_true", help="emit the diagnosis as JSON")
    a.add_argument(
        "--fix",
        action="store_true",
        help="after the verdict, ask the Remediator agent to propose a "
             "catalog action; use --confirm to also apply it",
    )
    a.add_argument(
        "--confirm",
        action="store_true",
        help="with --fix: apply the proposed remediation if its risk is within "
             "--max-risk; without --confirm the proposal is shown but not executed",
    )
    a.add_argument(
        "--max-risk",
        choices=["low", "medium", "high"],
        default="low",
        help="with --fix --confirm: only auto-apply actions at or below this "
             "risk tier (default: low — restart/scale). `high` is needed for "
             "the opt-in `shell` action.",
    )
    a.add_argument(
        "--context", action="append", metavar="KEY=VALUE",
        help="supply a value the agent can't infer (db password, image name, "
             "db name, …). Repeatable. The Remediator uses these in its fix; "
             "if a fix needs a value you didn't supply it asks for it.",
    )
    a.add_argument(
        "--context-secret", action="append", metavar="KEY=VALUE",
        dest="context_secret",
        help="like --context, but the VALUE is redacted (***) from the run "
             "workspace, verbose log, and all CLI output. It still flows "
             "to the configured LLM — that is its purpose; use a local "
             "model (ollama/llamacpp) for real secrets.",
    )
    a.add_argument(
        "--max-attempts", type=int, default=3, metavar="N",
        help="with --fix --confirm: how many different fixes to try before "
             "giving up if the workload keeps failing (default: 3).",
    )
    a.add_argument(
        "--allow-shell",
        action="store_true",
        help="register the freeform `shell` action in the catalog for this "
             "run. Off by default. Combined with --fix --confirm --max-risk "
             "high, lets the Remediator agent pick `shell`; combined with "
             "`remediate --action shell --param command=...`, lets you "
             "invoke it directly. Equivalent to setting PODDEBUGGER_ALLOW_SHELL=1.",
    )
    a.add_argument(
        "--allow-script",
        action="store_true",
        help="register the freeform `script` catalog action (bash/python "
             "body executed INSIDE the target container) for this run. Off "
             "by default; risk high, so auto-apply also needs --max-risk "
             "high. In solve mode, lets the Coder agent's purpose:\"fix\" "
             "scripts execute through the catalog + gate. Equivalent to "
             "PODDEBUGGER_ALLOW_SCRIPT=1.",
    )
    a.add_argument(
        "--allow-build",
        action="store_true",
        help="register the `build` catalog action (build a local image "
             "from a supplied Dockerfile; Podman only; RUN steps execute "
             "during the build, so risk high). In solve mode, lets the "
             "Coder author a Dockerfile that is built and then deployed "
             "via set-image. Equivalent to PODDEBUGGER_ALLOW_BUILD=1.",
    )
    a.add_argument(
        "--coder",
        action="store_true",
        help="enable the Coder agent — it may write a short bash/python "
             "script that runs in a SANDBOX container sharing the target's "
             "network only (never its filesystem). High risk: every script "
             "is shown in full at the approval gate. Build the sandbox "
             "image first: podman build -t poddebugger-coder-sandbox "
             "sandbox/. Equivalent to PODDEBUGGER_ENABLE_CODER=1.",
    )
    a.add_argument(
        "--experiments", nargs="?", const=2, type=int, default=None,
        metavar="N",
        help="let the team test candidate fixes on a DISPOSABLE CLONE of "
             "the workload before touching the real one (Podman only; the "
             "clone shares the network/external state). Optional N caps "
             "clones per run (default 2). With --fix, needs a Remediator. "
             "Equivalent to PODDEBUGGER_EXPERIMENTS=1.",
    )
    a.add_argument(
        "--learn",
        action="store_true",
        help="enable cross-run experience memory (Phase 15A) — recall similar "
             "past incidents as evidence, and record this run's verified "
             "remediation outcome. Equivalent to PODDEBUGGER_LEARN=1. "
             "Inspect the store with `poddebugger experience list`.",
    )
    a.add_argument(
        "--prompt-pack", default=None, metavar="DIR",
        help="load per-agent system prompts from a prompt-pack directory "
             "(<Role>.txt files; see `poddebugger prompts dump`). "
             "Default: PODDEBUGGER_PROMPT_PACK or the built-in prompts.",
    )
    a.add_argument(
        "--specialists",
        action="store_true",
        help="let the Coordinator spawn domain-specialist agents mid-run "
             "(advisory only — they read evidence, never act). Budgeted at "
             "2 unique specialties per run; generated prompts are saved to "
             "the run workspace. Equivalent to PODDEBUGGER_SPECIALISTS=1.",
    )
    a.add_argument(
        "--research",
        action="store_true",
        help="enable the Librarian agent — the Coordinator may dispatch a "
             "web search to look up known issues. Off by default (air-gap "
             "safe); needs a backend like 'duckduckgo'.",
    )
    a.add_argument(
        "--search-backend",
        default=None, metavar="NAME-OR-PATH",
        help="with --research: search backend short name "
             "('duckduckgo'/'noop'/'off') or dotted import path. "
             "Default: PODDEBUGGER_SEARCH_BACKEND or 'noop'.",
    )
    a.add_argument(
        "--solve",
        action="store_true",
        help="unified solve loop (Phase 16A): investigate AND fix in one "
             "loop until the workload verifiably recovers or budgets run "
             "out. Implies --fix --confirm; same as `poddebugger solve`.",
    )
    _add_approval_flags(a)
    a.set_defaults(func=_cmd_analyze)

    s = sub.add_parser(
        "solve",
        help="investigate AND fix in one loop — keeps trying (propose → "
             "approve → apply → verify → replan, with rollback of failed "
             "fixes) until the workload recovers or budgets run out",
    )
    s.add_argument("target", help="container or pod name/id")
    s.add_argument(
        "--platform",
        choices=["podman", "kubernetes", "openshift"],
        help="container runtime",
    )
    s.add_argument("--namespace", "-n", help="namespace (Kubernetes/OpenShift only)")
    s.add_argument("--container", help="specific container within a pod")
    s.add_argument("--log-lines", type=int, help="number of log lines to collect")
    s.add_argument(
        "--llm-provider",
        choices=["anthropic", "openai", "ollama", "llamacpp"],
        help="LLM backend",
    )
    s.add_argument("--model", help="LLM model id override")
    s.add_argument(
        "--verbose", "-v",
        action="store_true",
        help="show the investigation's role-by-role progress",
    )
    s.add_argument("--json", action="store_true", help="emit the result as JSON")
    s.add_argument(
        "--max-risk",
        choices=["low", "medium", "high"],
        default="low",
        help="only auto-apply actions at or below this risk tier "
             "(default: low). Autonomy never raises this — set it "
             "explicitly to allow more.",
    )
    s.add_argument(
        "--context", action="append", metavar="KEY=VALUE",
        help="supply a value the agent can't infer (db password, image "
             "name, …). Repeatable.",
    )
    s.add_argument(
        "--context-secret", action="append", metavar="KEY=VALUE",
        dest="context_secret",
        help="like --context, but the VALUE is redacted (***) from the run "
             "workspace, verbose log, and all CLI output. It still flows "
             "to the LLM; use a local model for real secrets.",
    )
    s.add_argument(
        "--max-attempts", type=int, default=3, metavar="N",
        help="how many different fixes to try before giving up (default: 3)",
    )
    s.add_argument(
        "--max-wall", type=int, default=DEFAULT_MAX_WALL, metavar="SECONDS",
        help=f"wall-clock ceiling for the whole solve (default: "
             f"{DEFAULT_MAX_WALL}s; 0 = no ceiling)",
    )
    s.add_argument(
        "--verify-wait", type=int, default=remediation.DEFAULT_VERIFY_WAIT,
        metavar="SECONDS",
        help="seconds to wait after each applied fix before checking "
             f"recovery (default: {remediation.DEFAULT_VERIFY_WAIT})",
    )
    s.add_argument(
        "--no-rollback",
        action="store_true",
        help="leave failed fixes in place instead of replaying their "
             "captured reversal between attempts",
    )
    s.add_argument(
        "--ask",
        action="store_true",
        help="on a TTY, prompt for values the fix needs (db password, "
             "image name, …) mid-run instead of stopping with "
             "needs_context. Secret-looking keys use hidden input. "
             "Declarative --context remains the default path.",
    )
    s.add_argument(
        "--allow-shell",
        action="store_true",
        help="register the freeform `shell` action in the catalog for this "
             "run (needs --max-risk high). Equivalent to "
             "PODDEBUGGER_ALLOW_SHELL=1.",
    )
    s.add_argument(
        "--allow-script",
        action="store_true",
        help="register the freeform `script` action (bash/python executed "
             "inside the target; needs --max-risk high). With --coder, "
             "lets the Coder's fix scripts execute through the catalog + "
             "hash-scoped gate. Equivalent to PODDEBUGGER_ALLOW_SCRIPT=1.",
    )
    s.add_argument(
        "--allow-build",
        action="store_true",
        help="register the `build` catalog action (Dockerfile -> local "
             "image; Podman only; needs --max-risk high). With --coder, "
             "lets the agent rebuild the image and deploy it via "
             "set-image. Equivalent to PODDEBUGGER_ALLOW_BUILD=1.",
    )
    s.add_argument(
        "--coder",
        action="store_true",
        help="enable the Coder agent (sandboxed probe scripts; every "
             "script is shown in full at the approval gate). Equivalent "
             "to PODDEBUGGER_ENABLE_CODER=1.",
    )
    s.add_argument(
        "--experiments", nargs="?", const=2, type=int, default=None,
        metavar="N",
        help="test candidate fixes on a DISPOSABLE CLONE before the real "
             "workload (Podman only; clone shares network/external state). "
             "Optional N caps clones per run (default 2). A candidate that "
             "recovers its clone is applied for real on the next fix — "
             "still through the gate. Equivalent to PODDEBUGGER_EXPERIMENTS=1.",
    )
    s.add_argument(
        "--learn",
        action="store_true",
        help="cross-run experience memory: recall similar past incidents, "
             "record this run's verified outcome. Equivalent to "
             "PODDEBUGGER_LEARN=1.",
    )
    s.add_argument(
        "--prompt-pack", default=None, metavar="DIR",
        help="load per-agent system prompts from a prompt-pack directory",
    )
    s.add_argument(
        "--specialists",
        action="store_true",
        help="let the Coordinator spawn domain-specialist agents mid-run "
             "(advisory only). Equivalent to PODDEBUGGER_SPECIALISTS=1.",
    )
    s.add_argument(
        "--research",
        action="store_true",
        help="enable the Librarian web-research agent (needs a backend "
             "like 'duckduckgo')",
    )
    s.add_argument(
        "--search-backend",
        default=None, metavar="NAME-OR-PATH",
        help="with --research: search backend short name or dotted import "
             "path. Default: PODDEBUGGER_SEARCH_BACKEND or 'noop'.",
    )
    _add_approval_flags(s)
    s.set_defaults(func=_cmd_analyze, solve=True, fix=True, confirm=True,
                   no_llm=False, deep=False)

    r = sub.add_parser(
        "remediate",
        help="execute a typed catalog action on a workload (restart / scale "
             "/ set-resources / adjust-probe / rollback; opt-in `shell`)",
    )
    r.add_argument(
        "target", nargs="?",
        help="container or pod name/id (omit with --undo PATH)",
    )
    r.add_argument(
        "--action",
        choices=sorted(remediation.list_actions()),
        default="restart",
        help="catalog action (default: restart)",
    )
    r.add_argument(
        "--param", action="append", metavar="KEY=VALUE",
        help="action parameter, repeatable (e.g. --param replicas=3)",
    )
    r.add_argument(
        "--platform",
        choices=["podman", "kubernetes", "openshift"],
        help="container runtime",
    )
    r.add_argument("--namespace", "-n", help="namespace (Kubernetes/OpenShift only)")
    r.add_argument("--container", help="specific container within a pod")
    r.add_argument(
        "--confirm",
        action="store_true",
        help="actually execute the action (without it, this is a dry run)",
    )
    r.add_argument(
        "--dry-run",
        action="store_true",
        help="explicitly preview the plan and exit; overrides --confirm",
    )
    r.add_argument(
        "--undo", nargs="?", const="", default=None, metavar="PATH",
        help="replay the reversal captured by the prior --confirm run. "
             "With PATH reads that result file; without PATH reads the "
             "auto-saved file for the given target.",
    )
    r.add_argument(
        "--verify-wait", type=int, default=remediation.DEFAULT_VERIFY_WAIT,
        metavar="SECONDS",
        help=(f"wait this many seconds after the action then re-check the "
              f"workload (default: {remediation.DEFAULT_VERIFY_WAIT}). "
              "Set 0 (or pass --no-verify) to disable."),
    )
    r.add_argument(
        "--no-verify", action="store_true",
        help="skip the post-remediation recovery check",
    )
    r.add_argument("--json", action="store_true", help="emit the result as JSON")
    r.add_argument(
        "--allow-shell",
        action="store_true",
        help="register the freeform `shell` action in the catalog for this "
             "run, so `--action shell --param command=...` works. Off by "
             "default. Equivalent to setting PODDEBUGGER_ALLOW_SHELL=1.",
    )
    r.add_argument(
        "--allow-script",
        action="store_true",
        help="register the freeform `script` action in the catalog for "
             "this run, so `--action script --param language=bash "
             "--param script=...` works. Off by default. Equivalent to "
             "setting PODDEBUGGER_ALLOW_SCRIPT=1.",
    )
    r.add_argument(
        "--allow-build",
        action="store_true",
        help="register the `build` catalog action for this run, so "
             "`--action build --param dockerfile=...` works. Off by "
             "default. Equivalent to setting PODDEBUGGER_ALLOW_BUILD=1.",
    )
    _add_approval_flags(r)
    r.set_defaults(func=_cmd_remediate)

    _build_approvals_parser(sub)
    _build_experience_parser(sub)
    _build_prompts_parser(sub)
    _build_eval_parser(sub)
    _build_optimize_parser(sub)

    return parser


def _cmd_approvals_list(args: argparse.Namespace) -> int:
    path = approvals.default_rules_path()
    try:
        rules = approvals.load_rules(path)
    except approvals.ApprovalDenied as exc:
        print(f"error: {exc}", file=sys.stderr)
        return 1
    if args.json:
        print(json.dumps({"path": str(path), "rules": rules}, indent=2))
        return 0
    if not rules:
        print(f"(no rules — {path})")
        return 0
    print(f"# {path}")
    for i, rule in enumerate(rules):
        tgt = rule.get("target") or {}
        bits = [f"{rule.get('decision', '?'):5}",
                f"{rule.get('kind', '?')}",
                f"action={rule.get('action', '*')}"]
        for k in ("platform", "name", "namespace"):
            if tgt.get(k):
                bits.append(f"{k}={tgt[k]}")
        if rule.get("expires"):
            bits.append(f"expires={rule['expires']}")
        print(f"  [{i}] " + " ".join(bits))
    return 0


def _cmd_approvals_add(args: argparse.Namespace) -> int:
    path = approvals.default_rules_path()
    try:
        rules = approvals.load_rules(path)
    except approvals.ApprovalDenied as exc:
        print(f"error: {exc}", file=sys.stderr)
        return 1
    target: dict = {}
    if args.target_platform:
        target["platform"] = args.target_platform
    if args.target_name:
        target["name"] = args.target_name
    if args.target_namespace:
        target["namespace"] = args.target_namespace
    rule: dict = {
        "kind": args.kind,
        "action": args.action,
        "target": target,
        "decision": args.decision,
    }
    if args.expires:
        rule["expires"] = args.expires
    rules.append(rule)
    saved = approvals.save_rules(path, rules)
    print(f"added rule [{len(rules) - 1}] -> {saved}")
    return 0


def _cmd_approvals_remove(args: argparse.Namespace) -> int:
    path = approvals.default_rules_path()
    try:
        rules = approvals.load_rules(path)
    except approvals.ApprovalDenied as exc:
        print(f"error: {exc}", file=sys.stderr)
        return 1
    if not (0 <= args.index < len(rules)):
        print(f"error: no rule at index {args.index} (have {len(rules)})",
              file=sys.stderr)
        return 1
    removed = rules.pop(args.index)
    approvals.save_rules(path, rules)
    print(f"removed [{args.index}] {removed.get('kind')}/{removed.get('action')}")
    return 0


def _cmd_approvals_check(args: argparse.Namespace) -> int:
    from .models import WorkloadRef
    descriptor = approvals.ActionDescriptor(
        kind=args.kind,
        action=args.action,
        target=WorkloadRef(
            name=args.target_name or "",
            namespace=args.target_namespace,
            platform=args.target_platform,
        ),
    )
    path = approvals.default_rules_path()
    rules = approvals.load_rules(path) if path.exists() else []
    gate = approvals.RulesGate(approvals.DenyGate(), rules)
    decision = gate.request(descriptor)
    verdict = "ALLOW" if approvals.is_allowed(decision) else "DENY"
    print(f"{verdict} ({decision.value}) — {descriptor.kind} {descriptor.action} on "
          f"{descriptor.target}")
    return 0


def _build_approvals_parser(sub) -> None:
    """`poddebugger approvals list/add/remove/check` — Phase 11C."""
    ap = sub.add_parser(
        "approvals",
        help="manage persistent approval rules (~/.config/poddebugger/approvals.json)",
    )
    ap_sub = ap.add_subparsers(dest="approvals_cmd", required=True)

    ap_list = ap_sub.add_parser("list", help="show the current rules")
    ap_list.add_argument("--json", action="store_true")
    ap_list.set_defaults(func=_cmd_approvals_list)

    ap_add = ap_sub.add_parser("add", help="add a rule")
    ap_add.add_argument("--kind", required=True,
                        choices=["remediation", "probe", "code"])
    ap_add.add_argument("--action", required=True,
                        help="catalog action name, probe name, or (for code) "
                             "'<language>:<script-hash-12>' as shown in the "
                             "gate prompt / dispatch log")
    ap_add.add_argument("--target-platform", default=None,
                        help="platform: podman | kubernetes | openshift")
    ap_add.add_argument("--target-name", default=None)
    ap_add.add_argument("--target-namespace", default=None)
    ap_add.add_argument("--decision", choices=["allow", "deny"], default="allow")
    ap_add.add_argument("--expires", default=None, metavar="YYYY-MM-DD",
                        help="optional ISO date; rule is ignored after this day")
    ap_add.set_defaults(func=_cmd_approvals_add)

    ap_rm = ap_sub.add_parser("remove", help="remove a rule by index")
    ap_rm.add_argument("index", type=int, help="index from `approvals list`")
    ap_rm.set_defaults(func=_cmd_approvals_remove)

    ap_chk = ap_sub.add_parser(
        "check", help="what would the rules decide for this descriptor?",
    )
    ap_chk.add_argument("--kind", required=True,
                        choices=["remediation", "probe", "code"])
    ap_chk.add_argument("--action", required=True)
    ap_chk.add_argument("--target-platform", required=True)
    ap_chk.add_argument("--target-name", default="")
    ap_chk.add_argument("--target-namespace", default=None)
    ap_chk.set_defaults(func=_cmd_approvals_check)


def _cmd_experience_list(args: argparse.Namespace) -> int:
    from .experience import ExperienceStore, ToolStore

    if getattr(args, "tools", False):
        tstore = ToolStore()
        tools = tstore.load_all()
        if args.json:
            print(json.dumps({"path": str(tstore.path),
                              "tools": [t.to_dict() for t in tools]}, indent=2))
            return 0
        if not tools:
            print(f"(no remembered scripts — {tstore.path})")
            return 0
        print(f"# {tstore.path}")
        for t in tools:
            first = next((ln for ln in t.script.splitlines() if ln.strip()), "")
            print(f"  {t.created}  {t.id}  {t.recall_line()}  — {first[:50]}")
        return 0

    store = ExperienceStore()
    records = store.load_all()
    if args.json:
        print(json.dumps({"path": str(store.path),
                          "records": [r.to_dict() for r in records]}, indent=2))
        return 0
    if not records:
        print(f"(no experience records — {store.path})")
        return 0
    print(f"# {store.path}")
    for r in records:
        tried = ", ".join(a.get("action") or "?" for a in r.attempts) or "-"
        print(f"  {r.created}  {r.id}  [{r.platform}/{r.classification or '?'}] "
              f"{r.outcome:10}  tried: {tried}  — {r.root_cause[:60]}")
    return 0


def _cmd_experience_clear(args: argparse.Namespace) -> int:
    from .experience import ExperienceStore, ToolStore

    if getattr(args, "tools", False):
        tstore = ToolStore()
        removed = tstore.clear()
        print(f"removed {removed} tool script(s) from {tstore.path}")
        return 0
    store = ExperienceStore()
    removed = store.clear()
    print(f"removed {removed} record(s) from {store.path}")
    return 0


def _build_experience_parser(sub) -> None:
    """`poddebugger experience list/clear` — Phase 15A."""
    ex = sub.add_parser(
        "experience",
        help="inspect the cross-run experience store used by `analyze --learn`",
    )
    ex_sub = ex.add_subparsers(dest="experience_cmd", required=True)

    ex_list = ex_sub.add_parser("list", help="show remembered incidents")
    ex_list.add_argument("--json", action="store_true")
    ex_list.add_argument("--tools", action="store_true",
                         help="show the script toolbox (16D) instead")
    ex_list.set_defaults(func=_cmd_experience_list)

    ex_clear = ex_sub.add_parser("clear", help="delete every remembered incident")
    ex_clear.add_argument("--tools", action="store_true",
                          help="clear the script toolbox (16D) instead")
    ex_clear.set_defaults(func=_cmd_experience_clear)


def _cmd_prompts_dump(args: argparse.Namespace) -> int:
    from . import promptpack

    try:
        written = promptpack.dump_pack(args.directory, force=args.force)
    except (promptpack.PromptPackError, OSError) as exc:
        print(f"error: {exc}", file=sys.stderr)
        return 1
    print(f"wrote {len(written)} prompt files to {args.directory}")
    print("(edit them, or run `poddebugger optimize --pack` to evolve them; "
          "keep the directory under version control)")
    return 0


def _cmd_prompts_list(args: argparse.Namespace) -> int:
    from . import promptpack

    try:
        rows = promptpack.describe_pack(args.directory)
    except (promptpack.PromptPackError, OSError) as exc:
        print(f"error: {exc}", file=sys.stderr)
        return 1
    print(f"# {args.directory}")
    for role, chars, differs in rows:
        mark = "modified" if differs else "= built-in"
        print(f"  {role:14} {chars:6} chars  {mark}")
    return 0


def _build_prompts_parser(sub) -> None:
    """`poddebugger prompts dump/list` — Phase 15C prompt packs."""
    pp = sub.add_parser(
        "prompts",
        help="manage prompt packs (per-agent system prompts as files)",
    )
    pp_sub = pp.add_subparsers(dest="prompts_cmd", required=True)

    pp_dump = pp_sub.add_parser(
        "dump", help="write the built-in prompts to DIR as a starting pack")
    pp_dump.add_argument("directory")
    pp_dump.add_argument("--force", action="store_true",
                         help="overwrite an existing pack")
    pp_dump.set_defaults(func=_cmd_prompts_dump)

    pp_list = pp_sub.add_parser(
        "list", help="show what a pack overrides vs the built-ins")
    pp_list.add_argument("directory")
    pp_list.set_defaults(func=_cmd_prompts_list)


def _eval_components(args):
    """Shared setup for `eval` and `optimize`: config, LLMs, scenarios, pack."""
    from . import promptpack, scenarios

    cfg = Config.from_env()
    if args.llm_provider:
        cfg.llm_provider = args.llm_provider
    if args.model:
        cfg.llm_model = args.model
    llms = AgentLLMs.from_config(cfg)

    names = args.scenario or sorted(scenarios.BUILTIN_SCENARIOS)
    unknown = [n for n in names if n not in scenarios.BUILTIN_SCENARIOS]
    if unknown:
        raise SystemExit(
            f"error: unknown scenario(s) {unknown} — "
            f"available: {sorted(scenarios.BUILTIN_SCENARIOS)}")
    selected = [scenarios.BUILTIN_SCENARIOS[n] for n in names]
    return cfg, llms, selected, promptpack, scenarios


def _cmd_eval(args: argparse.Namespace) -> int:
    cfg, llms, selected, promptpack, scenarios = _eval_components(args)
    pack = None
    if args.prompt_pack:
        try:
            pack = promptpack.load_pack(args.prompt_pack)
        except (promptpack.PromptPackError, OSError) as exc:
            print(f"error: {exc}", file=sys.stderr)
            return 1
    investigate = scenarios.make_investigate(
        llms, prompt_pack=pack, log_lines=cfg.log_lines, verbose=args.verbose)
    log = (lambda m: print(m, file=sys.stderr)) if args.verbose else None
    score = scenarios.run_suite(selected, investigate, log=log)
    if args.json:
        print(json.dumps({
            "total": score.total, "max": score.max_total,
            "results": [dataclasses.asdict(r) for r in score.results],
        }, indent=2))
    else:
        print(scenarios.render_table(score))
        print(f"(evaluated with {llms.describe()})")
    return 0


def _build_eval_parser(sub) -> None:
    """`poddebugger eval` — Phase 15C scenario harness. Needs Podman + LLM."""
    ev = sub.add_parser(
        "eval",
        help="run the scenario eval suite (needs Podman + an LLM) — the "
             "quality regression test for prompt/model changes",
    )
    ev.add_argument("--scenario", action="append", metavar="NAME",
                    help="run only this scenario (repeatable; default: all)")
    ev.add_argument("--prompt-pack", default=None, metavar="DIR",
                    help="evaluate with this prompt pack instead of built-ins")
    ev.add_argument("--llm-provider", default=None,
                    choices=["anthropic", "openai", "ollama", "llamacpp"])
    ev.add_argument("--model", default=None, help="LLM model id override")
    ev.add_argument("--json", action="store_true")
    ev.add_argument("--verbose", action="store_true")
    ev.set_defaults(func=_cmd_eval)


def _cmd_optimize(args: argparse.Namespace) -> int:
    from . import promptopt

    cfg, llms, selected, promptpack, scenarios = _eval_components(args)
    try:
        promptpack.load_pack(args.pack)  # fail fast on a bad pack
    except (promptpack.PromptPackError, OSError) as exc:
        print(f"error: {exc}", file=sys.stderr)
        print("(create one with `poddebugger prompts dump DIR`)", file=sys.stderr)
        return 1

    def score_fn(pack: dict):
        investigate = scenarios.make_investigate(
            llms, prompt_pack=pack, log_lines=cfg.log_lines,
            verbose=args.verbose)
        return scenarios.run_suite(selected, investigate)

    critic = llms.for_role("PromptCritic")
    report = promptopt.optimize(
        args.pack, score_fn=score_fn, critic=critic,
        roles=tuple(args.role or promptopt.DEFAULT_TARGET_ROLES),
        rounds=args.rounds, log=print)
    print(f"\nbaseline {report.baseline_total}/{report.max_total} -> "
          f"final {report.final_total}/{report.max_total} "
          f"({sum(1 for r in report.rounds if r.adopted)} edit(s) adopted)")
    print(f"review the pack diff before trusting it: git -C {args.pack} diff "
          "(or your VCS of choice)")
    return 0


def _build_optimize_parser(sub) -> None:
    """`poddebugger optimize` — Phase 15C offline prompt optimization."""
    op = sub.add_parser(
        "optimize",
        help="evolve a prompt pack against the eval suite (offline, "
             "human-reviewed; needs Podman + an LLM)",
    )
    op.add_argument("--pack", required=True, metavar="DIR",
                    help="prompt-pack directory to optimize (edits land here)")
    op.add_argument("--rounds", type=int, default=1)
    op.add_argument("--role", action="append", metavar="ROLE",
                    help="roles the critic may edit (repeatable; default: "
                         "the judgment-heavy six)")
    op.add_argument("--scenario", action="append", metavar="NAME",
                    help="score on these scenarios only (repeatable)")
    op.add_argument("--llm-provider", default=None,
                    choices=["anthropic", "openai", "ollama", "llamacpp"])
    op.add_argument("--model", default=None, help="LLM model id override")
    op.add_argument("--verbose", action="store_true")
    op.set_defaults(func=_cmd_optimize)


def _add_approval_flags(parser: argparse.ArgumentParser) -> None:
    """Shared --yes / --no-prompt / --approvals flags (Phase 11)."""
    parser.add_argument(
        "--yes",
        action="store_true",
        help="auto-approve every mutating step in this run — no prompts. "
             "Use for trusted automation; the approval gate is bypassed.",
    )
    parser.add_argument(
        "--no-prompt",
        action="store_true",
        help="never ask interactively. Refuses anything not pre-approved "
             "by a persistent rule. Right default for CI.",
    )
    parser.add_argument(
        "--approvals",
        choices=approvals.VALID_MODES, default=None,
        help="approvals mode: 'session' (default — prompt + remember "
             "in-memory), 'persistent' (also offer [P]ersist to save a rule), "
             "or 'off' (ignore the rules file entirely). Overrides "
             "PODDEBUGGER_APPROVALS_MODE.",
    )


def main(argv: list[str] | None = None) -> int:
    # Sniff --allow-shell BEFORE building the parser so the freeform shell
    # action is in the catalog when argparse computes `--action` choices.
    # The flag itself is still defined on both subparsers (for --help) — this
    # just makes it order-independent.
    effective_argv = sys.argv[1:] if argv is None else argv
    if "--allow-shell" in effective_argv:
        remediation.enable_shell_action()
    if "--allow-script" in effective_argv:
        remediation.enable_script_action()
    if "--allow-build" in effective_argv:
        remediation.enable_build_action()
    parser = build_parser()
    args = parser.parse_args(argv)
    return args.func(args)


if __name__ == "__main__":
    sys.exit(main())
