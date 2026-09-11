# Framework / Application boundary

Classifies every symbol in this repository as either **framework** (the
domain-agnostic machinery, now the standalone
[`inquiro`](https://github.com/kunwarmahen/inquiro) package) or
**application** (PodDebugger-specific code that stays under
`poddebugger.*`).

**Why this exists.** PodDebugger's investigation machinery — the agent
base classes, the investigation state, per-agent LLM routing, the
workspace, the oversight pattern — is not specific to pods. The same
pattern works for a log-event investigator, a CI-failure triager, a
slow-query diagnoser. That machinery now lives in its own repository so
other applications can reuse it; this doc records which side of the line
each symbol in *this* repo falls on.

**Rule of thumb.** If removing the symbol would break only the "diagnose a
pod" use case, it's *application*. If removing it would break ANY
multi-agent investigation (including hypothetical non-pod ones), it's
*framework*.

> **The generic half of this document now lives upstream.** The public
> API, the contract an application implements, and the boundary-validation
> strategy are in
> [inquiro's CONTRACT.md](https://github.com/kunwarmahen/inquiro/blob/main/CONTRACT.md).
> What stays here is the inventory: how PodDebugger's own files divide.

---

## Inventory

### Framework — extracted to the [`inquiro`](https://github.com/kunwarmahen/inquiro) repository

| File | What it provides | Why framework |
|---|---|---|
| `scaffold/state.py` | `InvestigationState`, `SanityCheck`, `Lead`, `Evidence`, `Hypothesis`, `Finding`, `RuledOut`, `DispatchRecord`, lifecycle (`promote`/`refute`/`demote`), id sequencer, JSON round-trip | The state model + claim lifecycle is the framework's spine. None of these entities mention pods. |
| `scaffold/workspace.py` | `Workspace.create()`, per-iteration git commits, replay/audit/resume, graceful degradation without git | Run-level artifact store. Domain-blind — it commits whatever JSON the state serializes to. |
| `scaffold/agents/base.py` | `Agent`, `ActionAgent`, `HookAgent`, `AgentContext`, `LIFECYCLE_POINTS` | The agent base classes are the framework's public extension surface (HLD §14). Already designed to be domain-agnostic. |
| `scaffold/llms.py` | `AgentLLMs` (per-agent provider/model/base_url routing), `AgentLLMs.uniform`/`from_config`/`describe` | Per-role LLM dispatch is framework. Reads PodDebugger config today, but the *mechanism* is generic — see "split this file" below. |
| `scaffold/prompts.py` | `PREAMBLE`, `list_block`, `sanity_block`, `evidence_block`, `context_block` | `PREAMBLE`, `list_block`, `sanity_block`, `evidence_block` operate on `InvestigationState` — framework. `context_block` reaches into `DiagnosticContext` — app-specific (see "split this file" below). |
| `analyzer._extract_json` | Strips code fences, recovers the first JSON object from an LLM response | Generic JSON-from-LLM parser. The `_to_diagnosis` helper next to it is app-specific. |
| `llm/base.py` (`LLMClient` ABC + `LLMError` + `LLMUsage`) | Abstract LLM client, its error type, and token accounting | The contract every framework agent calls through. No pod awareness. **Moved**; `poddebugger.llm.base` is now a compat re-export. |

### Application — stays under `poddebugger.*`

| File | What it provides | Why application |
|---|---|---|
| `models.py` | `WorkloadRef`, `Workload`, `Event`, `DiagnosticContext`, `Fix`, `Diagnosis` | Pod/container domain model + the final RCA output type. |
| `providers/base.py` + `providers/podman.py` + `providers/kubernetes.py` | `ContainerPlatform` ABC + Podman / Kubernetes implementations | "Talk to a container runtime" is pod-specific. |
| `collector.py` | `collect(provider, ref) -> DiagnosticContext` | Gathers status/events/logs/spec for a container or pod. |
| `deepinspect.py` | Curated in-container probe shell-out (`ps`, `ss`, `df`, …) | The probe commands themselves are SRE-domain. |
| `remediation.py` | The action catalog (restart, scale, set-resources, adjust-probe, rollback), validators, `verify_recovery`, save/load for undo | Pod-runtime mutations. |
| `analyzer.py` (`_to_diagnosis`, `analyze`) | Maps an LLM response onto `Diagnosis`; legacy one-shot analyzer (pre-scaffold) | The mapping is app-specific (it targets PodDebugger's `Diagnosis`). |
| `prompts.py` (top-level) | `SYSTEM_PROMPT`, `build_user_prompt` for the one-shot analyzer | App-specific SRE prompt. |
| `cli.py`, `config.py`, `dotenv.py`, `__main__.py` | Argparse, env-driven config, env loader, CLI entry point | App entry points + config. |
| `llm/anthropic_client.py`, `llm/openai_client.py`, plus the Ollama / llama.cpp variants | Concrete `LLMClient` implementations | **Stayed here, deliberately.** inquiro ships no concrete clients — that is what keeps its dependency list empty. Supplying one is the application's side of the contract. |
| `llm/__init__.py` | The `get_client(provider, model, base_url)` factory | Stayed with the clients it builds. inquiro's `AgentLLMs` takes a `builder` callable instead, so the framework never constructs a client itself. |
| `scaffold/probes.py` | `PROBE_MENU`, `run_probe` — the SRE probe registry | Pod-specific. |
| `scaffold/search.py` | `SearchBackend` ABC, `NoopBackend`, `DuckDuckGoBackend`, `redact_query` | **Mostly framework.** The ABC, factory, and noop are domain-agnostic; `DuckDuckGoBackend` is too. `redact_query` is tuned for pod identifiers (k8s pod-suffix regex), so it stays app-side until a third application shows what a domain-neutral redactor looks like. |
| `scaffold/engine.py` | `InvestigationEngine` | **Mixed.** The loop, registry, dispatch, retry/degrade, budgets, dynamic-menu Coordinator, and audit chain are framework; the methods that touch `DiagnosticContext`, `Diagnosis`, `Fix`, `WorkloadRef`, `ContainerPlatform`, `remediation`, and `collect` are app. A future refactor could extract a `BaseInvestigationEngine` so PodDebugger subclasses (or composes) it — designed, not built. |
| `scaffold/agents/{scout,planner,coordinator,analyst,prober,verifier,auditor,adjudicator,reporter,remediator,librarian}.py` | The eleven concrete SRE agents | The role *structure* is framework (subclassing `Agent` / `ActionAgent` is the framework contract); the prompts and `apply` bodies are app. They stay under `poddebugger.scaffold.agents/`. |

### Files split along the boundary

These files mixed framework and app symbols; each was split so the
framework half moved to `inquiro` while the app half stayed under
`poddebugger.*`:

| File | Framework half | Application half |
|---|---|---|
| `scaffold/prompts.py` | `PREAMBLE`, `list_block`, `sanity_block`, `evidence_block` → `inquiro.prompts` | `context_block` (reads `DiagnosticContext`) → `poddebugger.scaffold.prompts` |
| `scaffold/llms.py` | `AgentLLMs` class + `uniform()` + `describe()` + `for_role()` (the dispatch mechanism) → `inquiro.llms` | `AgentLLMs.from_config(cfg: poddebugger.Config)` factory (reads PodDebugger env vars) → `poddebugger.scaffold.llms` (a thin app-side helper that calls into the framework) |
| `scaffold/engine.py` | **Not split — still entirely here.** `InvestigationEngine` is a plain class, not a subclass of anything upstream. The loop, registry, dispatch, budgets and audit chain remain framework-shaped in principle; extracting them waits on more applications (see [inquiro CONTRACT.md § On the missing engine](https://github.com/kunwarmahen/inquiro/blob/main/CONTRACT.md)). | everything |
| `analyzer.py` | `_extract_json` → `inquiro.json_utils` | `_to_diagnosis`, `analyze` → stay |

---

## Where the rest of this document went

Three sections used to live here and are now maintained upstream, so they
stay correct for every application rather than just this one:

| Section | Now at |
|---|---|
| The framework's public API | [CONTRACT.md § What inquiro provides](https://github.com/kunwarmahen/inquiro/blob/main/CONTRACT.md) |
| What an application supplies | [CONTRACT.md § What your application supplies](https://github.com/kunwarmahen/inquiro/blob/main/CONTRACT.md) |
| Boundary validation strategy | [CONTRACT.md § Boundary validation](https://github.com/kunwarmahen/inquiro/blob/main/CONTRACT.md) |

Two corrections were made in the move. The old public-API listing here
included `BaseInvestigationEngine` (from `inquiro.engine`) and a
`get_client` factory — both were designed but never built. inquiro
exports neither, and CONTRACT.md now says so explicitly, including *why*
the engine stays unextracted.

## What this repo still owes the boundary

- `agent/tests/test_framework_boundary.py` asserts the symbols
  re-exported through `poddebugger.framework.*` ARE the same objects
  `inquiro` exports (`is` identity), so the compat shim can't silently
  drift.
- The full PodDebugger suite staying green through an inquiro upgrade is
  the compatibility contract in this direction. inquiro is currently
  pinned to a git ref in [`agent/pyproject.toml`](agent/pyproject.toml);
  bumping it is a deliberate act, not a float.
