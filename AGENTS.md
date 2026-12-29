# Developer Agent Guidelines for `nowledge-mem-google-antigravity`

Welcome! This document outlines the project architecture, developer workflows, performance constraints, and UI guidelines for agents contributing to this repository.

---

## 1. Project Stack & Architecture

This plugin is a hybrid integration of the user's Nowledge Mem knowledge base and Google Antigravity:
* **Lifecycle Hooks**: Triggered before/after sessions and tool calls to inject context (Context Bundle / Working Memory) and save transcripts.
* **MCP Server Connection**: Exposes structured JSON tools (`nowledge-mem` server) for low-friction memory read/write operations.
* **Agent Skills**: Bundled markdown instructions (`skills/`) that teach agents when and how to search, distill, or checkpoint progress.

---

## 2. Hook Development Constraints

* The Bridge `SessionStart` hook automatically runs bounded (`3.0s`) Cloud session preparation (`bridge session --host=antigravity --session-id=<conversationId> prepare --cloud-only`) for root conversations without requiring `NMEM_AGENT_CONTEXT` (opt out with `NMEM_BRIDGE_SESSION_MAILBOX=0`), staying silent on Local backends and unconfigured `feature_disabled` Cloud accounts while forwarding explicit workspace/plugin Space config (never falling back to `default`). Whenever `NMEM_AGENT_CONTEXT` is set (opt out with `NMEM_BRIDGE_INBOX_ON_START=0`), it also emits a CLI-only, single-Space inbox instruction for the configured Context. Keep message reads and replies in the agent turn. Identity-wide CLI reads and Remote MCP require a separate user request.

When modifying or adding hook scripts under `hooks/` and configuring them in `hooks.json`, adhere to the following rules:

* **POSIX Path Safety**: Do NOT use dynamic path variables (such as `${extensionPath}`) inside `hooks.json`. They are not supported by the Antigravity hook runner. Keep invocations generic and POSIX-compliant (e.g. `python3 hooks/nmem_entrypoint.py session-start || python hooks/nmem_entrypoint.py session-start || echo {}`).
* **Python 3.9 Compatibility**: Hooks and skill scripts run on the host's `python3`, which is Python 3.9 on macOS. Start any module that uses `X | None` annotations with `from __future__ import annotations` (ruff `FA` enforces this), and do not use 3.10+ APIs such as `zip(strict=)` or `match`. CI runs `tests/test_hooks.py` on Python 3.9.
* **Valid JSON on Failure**: Lifecycle hooks run through `hooks/nmem_entrypoint.py`; register new hooks in its `HOOKS` table. A hook that cannot start (unsupported Python, import error) must exit non-zero without writing stdout, so the next interpreter in the `hooks.json` chain can try. A hook that raises while running is answered with its fallback and exit 0, unless it already wrote its reply; a hook must not exit non-zero after reading stdin, because the next interpreter would then run it on an empty payload. The final `echo` in each chain must print valid JSON in a POSIX shell, so single-quote JSON that contains double quotes (`echo '{"decision":"force_ask"}'`). PreToolUse fallbacks must answer `force_ask`: they cannot tell a delete from a read, and `ask` would let a delete through on Always Allow.
* **Startup Context Injection**: In root conversations, inject the Context Bundle once at `SessionStart` as a `systemMessage` step. `PreInvocation` may restore scoped backend context only if the recent host transcript records a completed system checkpoint with no later Nowledge startup message. Accept `SYSTEM_SDK` as a source of restored startup messages only. Require `SYSTEM` for checkpoints. Its `invocationNum` resets to `0` every turn and is not a recovery signal. Do not use `ephemeralMessage` for context the agent needs later: Antigravity drops it after the first model call.
* **Cross-Platform Compatibility (Windows & WSL Bridging)**: All hooks that run CLI commands must route through `nmem_shared.run_nmem_command()` to dynamically handle Windows shims (`nmem.cmd`), WSL path translations (mapping `/mnt/c/...` to `C:\...`), and command-wrapping (`cmd.exe /s /c`). Hooks read stdin only through `nmem_shared.read_hook_input()` or `read_hook_payload()`, which decode UTF-8 from bytes; `sys.stdin.read()` decodes with the Windows code page and fails on non-ASCII payloads.
* **Conversation ownership**: Use `is_subagent_conversation()` consistently for startup and Stop. Stop rejects child capture before workspace or connection side effects. Preserve short root conversations and immediate incremental updates; a capture cooldown must not lose the last reply. Keep capture persistence separate from backend distillation admission.
* **Diagnostic and process policy**: All model-facing hook output, including Bridge hints, uses `system_message_step()`. Report a repeated Space error once per actual conversation/error episode, clear it only at the corresponding successful resolution, and keep MCP recovery independent. An invocation without an approved proposal, a missing workspace or an unavailable Space catalog is not a recovery signal. Preserve offline destinations while distinguishing inconclusive resolution. A contended nonblocking clear, including before the first cache publication, must retain a bounded invalidation and reset suppression before consuming it. Preserve offline warning throttling and describe observed backoff without claiming a worker started. Apply `_windows_no_window_kwargs()` to every Windows background process, including startup retry and MachineGuid fallback; test real Windows process execution in the existing Windows lane.
* **Shared lock ownership**: `FileLock` uses descriptor-owned native locks for diagnostics, capture queues, migration and checkpoints. Keep its stable rendezvous files; PID checks and pathname unlink cannot establish ownership. Diagnostics try once; default callers retain the bounded 25×100ms wait policy. Exercise actual separate-process exclusion and owner-death recovery in the existing Windows lane. Follow the lock-protocol upgrade boundary in `ARCHITECTURE.md` before publishing a containing update.
* **Transcript Titles**: Normalize host wrappers only for the display title. Preserve original message content for incremental prefix reconciliation.
* **Log Flush Retry Backoff**: When parsing transcripts or saving threads (such as in `hooks/session-end.py`), wrap execution in a backoff delay loop `(0.0, 0.5, 1.5, 3.0)` to ensure that log buffers written asynchronously by the host are fully written to `transcript.jsonl`.
* **Latency Optimization**: Spawning subprocesses adds significant overhead (~300-500ms).
  - Pre-invocation, pre-tool, and stop hooks must run quickly (<50ms).
  - In hook scripts, prefer direct HTTP requests to the Nowledge Mem server using python's native `urllib` module rather than spawning `nmem` CLI subprocesses.
* **Intent-Based Gating & Command Auto-Allowing**: Preserve the auto-allow logic in `hooks/nmem-gate.py`.
  - Check the latest explicit user message in `transcript.jsonl` for save intent such as `save` or `remember`. The words `store` and `nmem` alone do not authorize writes.
  - Test both direct and wrapped calls for the standalone server and every bundled alias in `MEM_SERVERS`. Only the latest user message can authorize a write or maintenance call. Return `allow` without a permission override for that call. The host may still ask for confirmation. Keep `force_ask` for destructive operations.
  - Do not put a tool that can delete data on the read-only list. Classify a tool that both reads and deletes by the operation the server will run, as the gate does for `mem_fs`, and give `force_ask` to a call of such a tool that the gate cannot classify and to a payload the gate cannot read.
  - Memory health catchup (`trigger_memory_catchup`) is debounced (1-hour cooldown / session debounce via `nmem_shared.should_allow_catchup`) to prevent repetitive server-side compaction, and requires explicit user intent keywords (`catch up`, `rescore`, `decay`, `compaction`, `maintenance`) to auto-allow.
  - Under `PreToolUse` in `hooks.json`, the `run_command` tool is monitored. Auto-approve specific commands (such as the native status script `nmem_status.py`, `nmem status`, and `nmem tasks`) to bypass command confirmation prompts and provide a premium, prompt-free UX.
* **Notification Throttling & Async Background Retries**: In `hooks/post-invocation.py`, throttle informational warnings (e.g. pending offline sessions) to at most once per conversation session using `should_emit_unsynced_warning()` to prevent agent context nag loops, and always trigger non-blocking background queue drainage via `retry_unsynced_sessions_async()`.
* **Local Plugin Configuration (`.config.json`)**: Support a git-ignored `.config.json` file at the root of the plugin or workspace root.
  - Used for configuring server endpoints (`apiUrl`), credentials (`apiKey`), and default project space (`space`).
  - Precedence hierarchy: `env vars > workspace config (.config.json) > plugin storage config (~/.nowledge-mem/plugins/antigravity/config.json) > global config (~/.nowledge-mem/config.json) > defaults`.
  - Lifecycle hooks MUST derive the project root from Antigravity's `workspacePaths` payload via `activate_hook_workspace()`; hook command cwd points at the customization/plugin directory and is not project identity.
  - Malformed explicit workspace Space files or Spaces missing from a reachable backend must surface a diagnostic and must never fall through to Default. Preserve the explicit Space when offline so queued writes keep their destination.
* **Space Auto-Detection Heuristics**: Automatically map workspace directories to Nowledge Mem spaces.
  - Respect explicit override environment variables (`NMEM_SPACE` or `NMEM_SPACE_ID`), local config (`.config.json`), or workspace config files (`.nmemspace` / `.nowledge/config.json`) if set by the user.
  - Dynamically detected candidate spaces from workspace directory names must be verified against existing backend spaces (`get_existing_spaces()`).
  - If a dynamically detected space does NOT exist on the backend and the user has not explicitly configured a project space, hooks must fall back gracefully to the `default` space.
* **Host Agent ID Fingerprinting**: Use the shared hooks utility `hooks/nmem_shared.py` to resolve and propagate the host agent ID.
  - Fingerprinting must remain cross-platform and zero-dependency, supporting Windows, macOS, Linux, and container environments (overlay mounts).
  - Always export the resolved fingerprint to `os.environ['NMEM_HOST_AGENT_ID']` inside hooks so spawned CLI subprocesses inherit the environment context automatically.
* **MCP Config Git Index Ignored**: `mcp_config.json` is a tracked template file.
  - Runtime hooks dynamically synchronize `mcp_config.json` on disk with effective client credentials.
  - To prevent local key modifications from appearing in `git status` / `git diff`, developers and agents should run `git update-index --skip-worktree mcp_config.json` (or `make setup`).

---

MCP synchronization must propagate the resolved Space with `X-Nmem-Space-Id`, validate explicit workspace declarations, and preserve the existing configuration on validation failure. In default `auto` mode (`NMEM_MCP_SYNC_MODE` / `mcpSyncMode`), defer plugin `mcp_config.json` whenever a distinct host global (`~/.gemini/config/mcp_config.json`) or workspace (`.agents/mcp_config.json`) config already defines `nowledge-mem` so custom host policies (such as `disabledTools`) are not duplicated or overridden. Test header routing, host avoidance modes, Space changes, and invalid declarations.

Do not opt into the `exact-v1` protocol without backend capability negotiation: local backends requiring migration reject it. The Space header selects the existing configured retrieval policy, which may include shared Default memories.

## 3. Git Commit Standards

Maintain a clean, linear repository history by following these commit guidelines:

* **Conventional Commits**: Prefix all commit titles with Conventional Commit tags (e.g., `feat:`, `fix:`, `docs:`, `refactor:`).
* **Summary-Only Preference**: Prioritize terse, summary-only commit messages.
  - If adding a description summary, keep it human-friendly and high-level.
  - Avoid listing file-by-file code changes that are easily inferred from the commit diffs.

---

Exercise the actual Windows command interpreter when changing hook fallbacks or CLI invocation. Validate capture by reading back the original conversation ID and Space.

## 4. CI/CD, Validation & Integration Testing

* Keep `trigger: always_on` in the frontmatter of `rules/nowledge-mem.md`; Antigravity requires an explicit rule trigger. Validate host discovery with `agy plugin validate . --json` when the CLI is available.

* Before staging or proposing any changes, always run the validation suite:
  ```bash
  npm run validate
  ```
  Or using `make`:
  ```bash
  make validate
  ```
* **Pytest & HTTPX Standards**:
  - All unit and integration tests under `tests/` MUST use function-style `pytest` test cases (`def test_*()`).
  - All HTTP interactions in tests must use `httpx` (or `httpx.Client`).
* **Container Integration Test Suite (`tests/integration/`)**:
  - Tests spin up `docker.io/nowledgelabs/mem:latest` on dynamic random host ports (`-p 14242`) using `podman` or `docker`.
  - Run integration tests via `make test-integration` (`uv run pytest -v tests/integration/`).
  - **Host Config Isolation**: Tests MUST set `NMEM_IGNORE_HOST_CONFIG=1` so container integration runs never parse or leak host `~/.nowledge-mem/config.json` credentials.
* **Linting & Code Quality**:
  - Run `make lint` (`uv run ruff check` + `uv run ty check`).
  - Run `uv run pre-commit run --all-files` to ensure zero pre-commit regressions.
* The validation flow (`scripts/validate-plugin.mjs`) checks:
  - That all required files (rules, skills, hooks, tests, and release notes) are present, including `tests/test_hooks.py`, `tests/integration/conftest.py`, `tests/integration/test_mem_container.py`, and `hooks/nmem_status.py`.
  - That the version declared in `plugin.json` matches the version in `package.json` exactly.
  - That configuration files like `mcp_config.json` and `hooks.json` contain valid JSON structure.
  - Runs unit and integration test suites using `pytest`.


---

## 5. Token Optimization Guidelines

Help agents minimize token usage and avoid bloating the conversation context:

* **Start Informed, Once**: Read the Context Bundle or Working Memory exactly once at the beginning of the session. Do not query them on every conversation turn.
* **Nowledge FS Priority**: Prioritize the unified path-first interface (MCP `mem_fs` tool or CLI `nmem fs`) for directory listings, grep-searching, and file actions.
* **Start Broad, Then Narrow**:
  1. Use `mem_fs` `recall` or `find` to retrieve file paths.
  2. Use `mem_fs` `stat` to check file sizes and metadata cheaply *before* loading bodies.
  3. Use `mem_fs` `cat` with `--line` and `--lines` (or paging limits/offsets for thread fetches) to load only the specific window of content needed.
* **Deduplication**: Query existing memories via `memory_search` before calling writes to prevent duplicate entries.
* **CLI/Hook-Based Thread Saving**: The `nmem-save-thread` skill is uniquely designed to use host-side CLI hooks (such as `hooks/session-end.py`) rather than MCP tools. This prevents the agent from loading large, multi-megabyte `transcript.jsonl` files into its context window and serializing them over MCP, optimizing token usage and eliminating context limits on long conversations.

---

## 6. Premium UI/UX & Feedback Loops

Avoid raw text chat loops for drafting, confirmation, and multi-choice selections. Leverage Antigravity's native rich interfaces:

* **Proceed Approvals (Artifacts)**:
  - For drafting distilled memories or session handoff summaries, write them to a structured Markdown artifact (e.g. `distilled_memories_draft.md` or `handoff_draft.md`) under `<appDataDir>/brain/<conversation-id>`.
  - Set `RequestFeedback: true` and `UserFacing: true` in the `ArtifactMetadata` to present the user with a single-click "Proceed" button.
* **Interactive Prompts (`ask_question`)**:
  - Use the native `ask_question` tool with `is_multi_select: true` when asking the user to choose from multiple options (such as selecting which suggested skills to install or which memories to save).
  - List recommended options first, prefixed with `(Recommended)`.
* **Visual Formatting**: Format all structured content using GitHub-style Alerts (`[!NOTE]`, `[!TIP]`, `[!IMPORTANT]`, `[!WARNING]`, `[!CAUTION]`), Markdown Tables, and Mermaid diagrams to represent graph relationships.

---

## 7. Skill Development Guidelines

When authoring or modifying skills under `skills/`, follow these principles:

* **File Location & Naming**: Each skill must be placed in its own folder under `skills/<skill-folder>/SKILL.md` (e.g. `skills/nmem-memory-search/SKILL.md`).
* **Unified Naming Strategy (`nmem-<domain>-<action>`)**: All skills must follow the strict kebab-case pattern `nmem-<domain>-<action>`:
  - **Skill Domain**: `nmem-skill-load`, `nmem-skill-manage`, `nmem-skill-propose`
  - **Memory Domain**: `nmem-memory-search`, `nmem-memory-distill`, `nmem-memory-working`
  - **Thread Domain**: `nmem-thread-save`, `nmem-thread-handoff`
  - **Filesystem Domain**: `nmem-fs-explore`
  - **Graph Domain**: `nmem-graph-explore`
  - **System Domain**: `nmem-status`
  Slash command triggers must align with the skill name (e.g. `/nmem-skill-load <query>`, `/nmem-thread-save`).
* **YAML Frontmatter Trigger Matching**: Every `SKILL.md` must start with a YAML frontmatter block containing:
  - `name`: Kebab-cased unique name matching the folder name exactly (e.g. `nmem-skill-load`).
  - `description`: A clear, third-person explanation of what behavior the skill teaches and when the agent should use it. Include slash command triggers in the description. This description is parsed by Antigravity at startup to dynamically discover and load relevant skills.
* **Primary and Fallback Interaction Paths**: Every skill that interacts with the `nmem` backend (whether reading working memory, searching, saving handoffs, or distilling memories) should define:
  1. A **Primary Interaction Mode**: Usually native MCP tools (or specialized helper scripts) to prevent terminal permission prompts and keep execution silent.
  2. A **CLI Fallback**: A documented fallback command using the `nmem` CLI to ensure the skill remains operational if MCP tools or APIs are disabled or unavailable.
* **Preferred Execution Hierarchy**: Document these paths clearly in a "Preferred Retrieval Hierarchy" or "Preferred Execution Hierarchy" section within the skill's `SKILL.md` file.
* **Outcome Feedback Footers**: Include the standard `<!-- nmem:skill-outcome-footer v1 -->` section at the bottom of the document. This teaches using agents to output `nmem-skill-used: <skill-name>` when applying the skill and instructs them to report deviations or failures using `report_skill_outcome` or the `nmem skills outcome` CLI fallback.

---

## 8. Documentation Maintenance & Sync Standards

Whenever adding, modifying, or refactoring features, lifecycle hooks, transport logic, configuration keys, or agent skills, contributing agents **must keep documentation synchronized across all 3 key documentation files**:

1. **User Documentation ([`README.md`](./README.md))**:
   - Update user-facing feature descriptions, installation instructions, available skills list, and slash command triggers (e.g. `/nmem-load-skill`).
   - Keep `README.md` clean, approachable, and focused on user setup and usage.
2. **Technical Deep-Dive ([`ARCHITECTURE.md`](./ARCHITECTURE.md))**:
   - Document deep technical details, system diagrams (`mermaid` flowcharts), hook execution flow, transport precedence, path resolution rules, and gating security policies.
   - Update `ARCHITECTURE.md` whenever modifying internal hook mechanics, transport protocols, or configuration resolution order.
3. **Developer & Maintainer Guidelines ([`AGENTS.md`](./AGENTS.md))**:
   - Document developer rules, hook development constraints, validation requirements, token optimization guidelines, and skill authoring principles.
4. **Validation Enforcement ([`scripts/validate-plugin.mjs`](./scripts/validate-plugin.mjs))**:
   - When adding new skills, scripts, or core documentation files, agents **must** register the new file paths in the `requiredPaths` array inside `scripts/validate-plugin.mjs`.
   - Run `npm run validate` or `make validate` to verify that all documentation and code assets pass validation cleanly before completing the turn.

## Bridge notice maintenance

Keep `bridge-notice.py` local-only and first-invocation-only. Use the real `conversationId`; do not synthesize session IDs. Preserve the shared observer cache/ledger contract and emit model-facing hints via `systemMessage`. Stop is not a true session end and must not remove a live subscription. Test missing IDs, later invocations, and passive cache delivery without a CLI process.

## Bridge skill maintenance

Keep native automatic acceptance separate from role inbox/open semantics. Preserve explicit first-use Space selection and bounded checks without notices in the shipped skill and its contract test.
