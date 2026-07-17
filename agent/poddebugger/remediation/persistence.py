"""Undo persistence — save/load the last applied remediation (7D)."""

from __future__ import annotations

import json
import os
import re
from pathlib import Path

from ..models import WorkloadRef
from .catalog import RemediationError


_SAFE_KEY = re.compile(r"[^A-Za-z0-9._-]+")


def _state_root() -> Path:
    """Where we auto-save the last successful remediation, keyed by ref.

    Honors ``PODDEBUGGER_STATE_DIR`` for tests / locked-down environments;
    falls back to ``$XDG_STATE_HOME/poddebugger`` then
    ``~/.cache/poddebugger/state``.
    """
    explicit = os.environ.get("PODDEBUGGER_STATE_DIR")
    if explicit:
        return Path(explicit)
    xdg = os.environ.get("XDG_STATE_HOME")
    base = Path(xdg) if xdg else Path.home() / ".cache"
    return base / "poddebugger" / "state"


def _undo_file(ref: WorkloadRef) -> Path:
    key = f"{ref.platform}-{ref.namespace or '_'}-{ref.name}"
    safe = _SAFE_KEY.sub("_", key).strip("_") or "default"
    return _state_root() / f"last-remediation-{safe}.json"


def save_for_undo(ref: WorkloadRef, payload: dict) -> Path:
    """Persist a successful remediation so ``remediate --undo`` can read it.

    Best-effort — IOErrors are swallowed and the path is still returned (the
    CLI's primary path must not fail just because state can't be written).
    """
    path = _undo_file(ref)
    try:
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(json.dumps(payload, indent=2, default=str))
    except OSError:
        pass
    return path


def load_for_undo(ref: WorkloadRef | None = None, path: str | Path | None = None) -> dict:
    """Read a persisted remediation payload — by explicit path, or by ref."""
    if path is not None:
        p = Path(path)
    elif ref is not None:
        p = _undo_file(ref)
    else:
        raise RemediationError("load_for_undo needs either a ref or a path")
    if not p.exists():
        raise RemediationError(
            f"no saved remediation to undo at {p}. Pass --undo PATH to undo "
            "a specific result file, or apply an action first to populate it."
        )
    try:
        return json.loads(p.read_text())
    except (OSError, json.JSONDecodeError) as exc:
        raise RemediationError(f"could not read saved remediation {p}: {exc}") from exc


def undo_from(payload: dict) -> tuple[WorkloadRef, str, dict]:
    """Extract (ref, action, params) for an undo from a saved CLI payload.

    Expects the shape emitted by ``remediate --confirm --json``:
    ``{action, plan, reversal, target, ...}``. Rejects payloads missing the
    ``reversal`` block (the original action was self-reversing, e.g.
    ``restart``) or missing the ``target`` block (pre-7D save).
    """
    if not isinstance(payload, dict):
        raise RemediationError("saved payload is not an object")
    reversal = payload.get("reversal")
    if not isinstance(reversal, dict) or not reversal.get("action"):
        raise RemediationError(
            "saved payload has no reversal — the original action was "
            "self-reversing (e.g. restart) or pre-7D and didn't capture one"
        )
    target = payload.get("target")
    if not isinstance(target, dict) or not target.get("name"):
        raise RemediationError(
            "saved payload has no target block — re-run the original action "
            "with the Phase 7D CLI to capture it, or supply --undo PATH for a "
            "newer file"
        )
    ref = WorkloadRef(
        name=str(target.get("name", "")),
        namespace=target.get("namespace") or None,
        container=target.get("container") or None,
        platform=str(target.get("platform") or "podman"),
    )
    return ref, str(reversal["action"]), dict(reversal.get("params") or {})

