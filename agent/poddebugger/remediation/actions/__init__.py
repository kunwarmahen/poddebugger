"""Action families. Importing this package registers every built-in
action into the shared CATALOG — same keys, same insertion order as
the original monolithic module (shell stays opt-in, appended last).
"""

import os

from ..catalog import CATALOG, ActionSpec
from . import basic, resources, spec_changes  # noqa: E402
from . import shell  # noqa: E402  (defines enable_shell_action; registers nothing)
from . import script  # noqa: E402  (defines enable_script_action; registers nothing)
from .shell import _SHELL_ENV_FLAG, enable_shell_action
from .script import _SCRIPT_ENV_FLAG, enable_script_action

CATALOG.update({
    "restart": ActionSpec(
        name="restart", risk="low",
        platforms=("podman", "kubernetes"),
        description="restart the container (Podman) or delete the pod so its "
                    "controller recreates it (Kubernetes)",
        parse=basic._parse_restart, plan=basic._plan_restart, execute=basic._execute_restart,
    ),
    "scale": ActionSpec(
        name="scale", risk="low",
        platforms=("kubernetes",),
        description="scale the workload controller (Deployment) replicas",
        parse=basic._parse_scale, plan=basic._plan_scale, execute=basic._execute_scale,
    ),
    "set-resources": ActionSpec(
        name="set-resources", risk="medium",
        platforms=("podman", "kubernetes"),
        description="set the container's CPU/memory limits and (K8s) requests",
        parse=resources._parse_set_resources, plan=resources._plan_set_resources,
        execute=resources._execute_set_resources,
    ),
    "adjust-probe": ActionSpec(
        name="adjust-probe", risk="medium",
        platforms=("kubernetes",),
        description="adjust a liveness/readiness/startup probe's timings",
        parse=resources._parse_adjust_probe, plan=resources._plan_adjust_probe,
        execute=resources._execute_adjust_probe,
    ),
    "rollback": ActionSpec(
        name="rollback", risk="medium",
        platforms=("kubernetes",),
        description="kubectl rollout undo on the workload's controller",
        parse=basic._parse_rollback, plan=basic._plan_rollback, execute=basic._execute_rollback,
    ),
    "set-env": ActionSpec(
        name="set-env", risk="medium",
        platforms=("podman", "kubernetes"),
        description="set/replace environment variables on the container "
                    "(K8s patches the Deployment; Podman recreates the "
                    "container). A null value deletes the key.",
        parse=spec_changes._parse_set_env, plan=spec_changes._plan_set_env, execute=spec_changes._execute_set_env,
    ),
    "set-image": ActionSpec(
        name="set-image", risk="medium",
        platforms=("podman", "kubernetes"),
        description="change the container's image (K8s `kubectl set image`; "
                    "Podman recreates the container on the new image).",
        parse=spec_changes._parse_set_image, plan=spec_changes._plan_set_image, execute=spec_changes._execute_set_image,
    ),
    "recreate": ActionSpec(
        name="recreate", risk="high",
        platforms=("podman", "kubernetes"),
        description="recreate the container with a modified spec — any subset "
                    "of image, env, command, args. Throws away the running "
                    "container; ports/volumes are not carried over on Podman.",
        parse=spec_changes._parse_recreate, plan=spec_changes._plan_recreate, execute=spec_changes._execute_recreate,
    ),
})


# Auto-enable from the environment so users don't have to thread
# `--allow-shell` / `--allow-script` through every invocation in
# scripted setups. Runs AFTER the registrations above so the opt-in
# actions keep their position (last) in the catalog ordering.
if os.environ.get(_SHELL_ENV_FLAG, "").strip().lower() in ("1", "true", "yes"):
    enable_shell_action()
if os.environ.get(_SCRIPT_ENV_FLAG, "").strip().lower() in ("1", "true", "yes"):
    enable_script_action()
