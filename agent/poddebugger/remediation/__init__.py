"""Remediation action catalog (Phase 7A — HLD §12).

A fixed, audited catalog of mutation actions. The LLM never emits a command —
it picks a catalog action and proposes parameters which this module validates,
bounds-checks, and dry-runs (old → new) before anything executes. Each action
also captures a reversal — the snapshot ``remediate --undo`` re-applies
(Phase 7D), and Phase 7D adds post-remediation verification so PodDebugger
reports not just what it did but whether it worked.

Public surface used by the CLI / operator:

    list_actions(platform)    -> list[str]
    get_spec(name)            -> ActionSpec
    parse_params(name, items) -> dict   # turns ['k=v', ...] into a typed dict
    make_plan(provider, ref, name, params) -> Plan
    execute(provider, ref, plan)           -> ActionResult
    capture_baseline(provider, ref)        -> dict   # Phase 7D
    verify_recovery(provider, ref, baseline, action, wait_seconds) -> dict
    save_for_undo(ref, payload)            -> Path
    load_for_undo(ref, path=None)          -> dict
    undo_from(payload)                     -> tuple[WorkloadRef, str, dict]
"""

import time  # noqa: F401 — tests patch poddebugger.remediation.time.sleep

from .catalog import (  # noqa: F401
    CATALOG,
    MAX_CPU_MILLICORES,
    MAX_MEMORY_BYTES,
    MAX_REPLICAS,
    PROTECTED_NAMESPACES,
    ActionResult,
    ActionSpec,
    Plan,
    RemediationError,
    _check_namespace,
    _clean,
    _k8s_container,
    _k8s_namespace,
    _kubectl_json,
    _looks_secret,
    _resolve_controller,
    execute,
    get_spec,
    list_actions,
    make_plan,
    parse_cpu,
    parse_memory,
    parse_params,
    render_plan,
)
from . import actions as _actions  # noqa: F401 — registers the catalog
from .actions.shell import (  # noqa: F401
    enable_shell_action,
    shell_action_enabled,
)
from .actions.script import (  # noqa: F401
    enable_script_action,
    script_action_enabled,
    script_hash,
)
from .actions.build import (  # noqa: F401
    build_action_enabled,
    build_tag,
    dockerfile_hash,
    enable_build_action,
)
from .actions.spec_changes import (  # noqa: F401
    _as_str_list,
    _env_list_to_map,
    _merge_env,
    _parse_env_map,
    _podman_recreate,
    _podman_run_spec,
    _set_env_reversal,
    _validate_image,
)
from .verify import (  # noqa: F401
    DEFAULT_VERIFY_WAIT,
    _VERIFY_NEW_POD_ON_K8S,
    _VERIFY_SAME_REF,
    capture_baseline,
    verify_recovery,
)
from .persistence import (  # noqa: F401
    _state_root,
    _undo_file,
    load_for_undo,
    save_for_undo,
    undo_from,
)
