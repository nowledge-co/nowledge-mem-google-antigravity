# Nowledge Mem -- Google Antigravity Plugin

> Bring your Nowledge Mem knowledge base into Google Antigravity with persistent context, memory rules, and agent skills.

This package is the **Google Antigravity-native product surface** for Nowledge Mem.

It is deliberately **hybrid**:

- Google Antigravity loads memory rules plus lifecycle hooks for Context Bundle / Working Memory startup context and session capture
- the plugin exposes local Nowledge Mem MCP tools for lower-friction retrieval and memory writes
- bundled skills teach Antigravity when to recall, distill, save threads, and create handoff summaries
- Antigravity can still call `nmem` directly whenever it needs a more flexible path

The recommended setup is simple and stable: Google Antigravity on top, MCP for direct retrieval tools, and `nmem` for hooks, thread save, remote auth, and command fallback.

The bundled memory rule uses `trigger: always_on` so Antigravity applies its guidance throughout the conversation.

On Windows, the plugin uses HTTP first. If it needs the CLI, the native `nmem.exe` supports longer transcripts than the `nmem.cmd` launcher. If a transcript exceeds the Windows process command-line limit or its saved identity cannot be verified, it stays in the offline queue. Restore the original Mem connection to retry it over HTTP.

Automatic conversation capture follows the main conversation. Child-agent Stop events are ignored; short main conversations and later replies still sync normally. Offline and configuration diagnostics remain available in the conversation. Repeated configuration errors are reported once until they change or recovery is confirmed, and offline warnings distinguish sessions ready for retry from those still waiting. Background retry processes use hidden-window flags on Windows. Shared local metadata writes use process-owned native locks that release when their owner exits. See [Architecture](ARCHITECTURE.md) for the release-time lock-protocol upgrade qualification.

## Requirements

- [Google Antigravity 2.0](https://antigravity.google)
- [Nowledge Mem](https://mem.nowledge.co) running locally, or a reachable remote Nowledge Mem server
- `nmem` CLI in your `PATH` (or installed via standard Linux packages at `/usr/lib/nowledge-mem/nmem` / `/usr/lib64/nowledge-mem/nmem`)
- Python 3.9 or newer as `python3` or `python` for the lifecycle hooks, with no extra packages. On macOS, the Python that comes with the Xcode Command Line Tools (`/usr/bin/python3`) is enough. On Windows, install Python 3.9+ so that `python3` or `python` runs it; the Microsoft Store alias stubs do not.

You can install the standalone `nmem` CLI via PyPI, Fedora COPR, or Arch AUR:
```bash
# PyPI
pip install nmem-cli

# Fedora / RPM-based Linux (COPR)
sudo dnf copr enable abn/nowledge-mem
sudo dnf install nowledge-mem-cli

# Arch Linux (AUR)
yay -S nmem-cli
```

If Nowledge Mem is already running on the same machine through the desktop app, install the bundled CLI from **Settings -> Preferences -> Developer Tools -> Install CLI**. That gives Antigravity direct access to the local Mem instance. The plugin automatically resolves system installation paths if sandboxed subshells restrict user `$PATH` symlinks.

Verify connection and in-flight background tasks:

```bash
nmem status
nmem tasks
```

For the default same-machine setup, `nmem status` should show `http://127.0.0.1:14242 (default)`. Historical Antigravity conversation sessions can also be backfilled directly using `nmem t sync --from antigravity`.

## Install

For local development or a repository checkout install, you can link the plugin folder to one of the locations scanned by Antigravity:

### Option 1: Workspace Level (Active workspace only)

Place or symlink the plugin folder inside `.agents/plugins/` (or `_agents/plugins/`) at the root of your opened workspace:

```bash
mkdir -p .agents/plugins
ln -s /path/to/nowledge-mem-google-antigravity .agents/plugins/nowledge-mem
```

### Option 2: Global Level (All workspaces)

Place or symlink the plugin folder inside `~/.gemini/config/plugins/` in your user home directory:

```bash
mkdir -p ~/.gemini/config/plugins
ln -s /path/to/nowledge-mem-google-antigravity ~/.gemini/config/plugins/nowledge-mem
```

Alternatively, you can clone the repository directly into your global plugins directory:

```bash
git clone https://github.com/nowledge-co/nowledge-mem-google-antigravity.git ~/.gemini/config/plugins/nowledge-mem
```

Use the folder name `nowledge-mem` so the host's 64-character tool name limit leaves room for longer MCP tools. If you installed under `nowledge-mem-google-antigravity`, quit Antigravity and rename that folder or symlink in place to `nowledge-mem` if the destination is free. Keep only one active installation. The MCP server key remains `nowledge-mem`.

Restart Google Antigravity after linking or cloning.

Release packaging notes live in [`RELEASING.md`](./RELEASING.md).

## What You Get

**Automatic lifecycle hooks**

- **SessionStart Hook**: Automatically loads Context Bundle when available, with Working Memory as the lightweight fallback, and injects it once as situational context when a conversation starts. It stays available after tool calls and on later turns. After Antigravity compacts the conversation, the plugin restores the scoped context when it sees the completed checkpoint in the host transcript. Once the host records the restored context, later tool calls and turns skip it until the next compaction. Prioritizes direct native HTTP REST transport (<30ms latency), falling back to CLI subprocess execution. Concurrently launches a non-blocking background thread to connect and sync active host skills (`nmem skills connect antigravity` and `nmem skills sync`).
- **PostInvocation Hook**: Evaluates mid-session runtime state (such as pending offline sessions in `~/.nowledge-mem/plugins/antigravity/unsynced.json`), triggers asynchronous background synchronization only when queued sessions are past their exponential backoff window, and throttles informational notifications to at most once per conversation session.
- **Stop Hook**: Automatically imports conversation messages from Antigravity's `transcript.jsonl` log into Nowledge Mem under the current conversation ID when execution completes. When Antigravity marks message text as truncated, the hook uses the matching text from `transcript_full.jsonl` when available. If the full log is missing or stale, sync preserves any matching full text already stored. Queued retries use the same checks. Thread titles use the first user prompt, including in T3 Code sessions. Defers capture when background tasks are still running (`fullyIdle: false`), verifies long threads via a local prefix-hash checkpoint + bounded tail anchor (`~/.nowledge-mem/plugins/antigravity/cache/thread_sync_checkpoints.json`) or bounded paginated forward comparison (`offset`/`limit` pages of 32 messages) for unknown histories, sends checkpointed idempotent appends (`/threads/{id}/append` with `expected_message_count` and `idempotency_key`), and uses `/threads/{id}/reconcile-tail` only when stored history diverges after a matching prefix. Prioritizes direct native HTTP REST transport, falling back to CLI execution and local offline buffer queuing (`~/.nowledge-mem/plugins/antigravity/unsynced.json`).
- **Space Resolution & Verification**: Resolves the active space by prioritizing explicit environment overrides (`NMEM_SPACE`/`NMEM_SPACE_ID`), workspace/plugin config (`.config.json` / `~/.nowledge-mem/plugins/antigravity/config.json`), and project config (`.nmemspace`/`.nowledge/config.json`). Dynamically detected candidate spaces from workspace directory names are verified against existing backend spaces; if the space does not exist on the server, Antigravity safely falls back to `default`.

**Bundled MCP**

- Local same-machine installs expose `nowledge-mem` MCP tools at `http://127.0.0.1:14242/mcp` automatically.
- The startup hook automatically synchronizes `mcp_config.json` with effective client settings (`~/.nowledge-mem/config.json` or `NMEM_API_URL`/`NMEM_API_KEY`). For remote Mem, `mcp_config.json` is updated dynamically with the remote server URL and authentication headers (`Authorization: Bearer` and `X-NMEM-API-Key`).
- **Host MCP Avoidance**: When Antigravity's global `~/.gemini/config/mcp_config.json` or workspace `.agents/mcp_config.json` already defines a `nowledge-mem` server (for example, with custom `disabledTools`), `sync_mcp_config_file()` automatically defers to the host config: it does not recreate a missing plugin `mcp_config.json`, and removes any duplicate `nowledge-mem` entry from an existing plugin `mcp_config.json` while keeping other servers intact. Override this behavior with `NMEM_MCP_SYNC_MODE` or `mcpSyncMode` in `.config.json` / `~/.nowledge-mem/plugins/antigravity/config.json` (`auto` default, `managed` to always sync the plugin file, or `off` to disable plugin MCP sync completely).

If the selected Space cannot be verified, startup removes the Mem connection from the generated MCP configuration and reports the lookup failure. Other MCP servers stay configured. Start a new session once the Space catalog is reachable to restore the verified connection.

- The committed `mcp_config.json` is a local placeholder template. Do not commit a real `nmem_...` API key.

**Persistent context rules**

- `rules/nowledge-mem.md` tells Antigravity how to route recall across Context Bundle, Working Memory, distilled memories, conversation threads, handoff summaries, and positional CLI fallback signatures.

**Agent skills**

- `nmem-bridge-chat`
- `nmem-fs-explore`
- `nmem-graph-explore`
- `nmem-memory-distill`
- `nmem-memory-search`
- `nmem-memory-working`
- `nmem-skill-load`
- `nmem-skill-manage`
- `nmem-skill-propose`
- `nmem-status`
- `nmem-thread-handoff`
- `nmem-thread-save`

## Bridge

During approved collaboration, check one inbox page at task start or resume, handoff and before completion, even without a notice. Connecting MCP does not subscribe the session. A notice alone cannot confirm receipt or completion.

Use `/nmem-bridge-chat` to discover an Agent, check an inbox, send a message, or reply through an approved Nowledge Cloud connection. Antigravity exchanges messages using the same Agent mailbox protocol as other Bridge-capable hosts in the authorized Space.

For Cloud sessions, `SessionStart` automatically prepares this conversation's native Bridge session mailbox via `bridge session --host=antigravity --session-id=<conversationId> prepare --cloud-only` without requiring `NMEM_AGENT_CONTEXT` (opt out with `NMEM_BRIDGE_SESSION_MAILBOX=0`). It stays silent on Local backends and on Cloud accounts where Bridge is disabled, forwards any explicit workspace or plugin Space without falling back to `default`, and injects only validated non-secret session metadata (`contact`, `agent_id`, `session_args`).

For a role-mailbox startup inbox check, launch Antigravity with `NMEM_AGENT_CONTEXT` set to the approved named Context (enabled by default; set `NMEM_BRIDGE_INBOX_ON_START=0` to disable). The hook asks the agent to use the CLI to verify that Context and check one page in its Space. You can also explicitly ask for the whole Agent inbox across authorized Spaces. Each reply goes back to the original message's Space. The bundled skill includes instructions for interactive Cloud MCP requests.

## Local vs Remote & Configuration Precedence

By default, both `nmem` and the bundled MCP server point to the local Mem server at `http://127.0.0.1:14242`.

Nowledge Mem resolves connection and space settings in the following strict order of precedence:

1. **Environment Variables**: `NMEM_API_URL`, `NMEM_API_KEY`, `NMEM_SPACE` (or `NMEM_SPACE_ID`)
2. **Local Workspace Config (`.config.json`)**: Place a `.config.json` file at the root of the workspace. This file is git-ignored and allows configuring server endpoints, credentials, default space, and future settings locally for that specific workspace:
   ```json
   {
     "apiUrl": "https://mem.example.com",
     "apiKey": "nmem_your_key",
     "space": "my-project-space"
   }
   ```
3. **Explicit Workspace Space Files**: `.nmemspace` or `.nowledge/config.json` in the workspace root.
4. **Plugin Root Config (`.config.json`)**: Place a `.config.json` in the plugin repository root for plugin-wide local testing defaults.
5. **Plugin Storage Config**: `~/.nowledge-mem/plugins/antigravity/config.json` (persists Antigravity-specific plugin defaults across upgrades without polluting root files).
6. **Global Client Config**: `~/.nowledge-mem/config.json` (managed via `nmem config client set ...`).
7. **Local Defaults**: `http://127.0.0.1:14242` and `default` space.

Antigravity's passive hooks read the active project from the hook payload's
`workspacePaths`; they do not depend on the plugin process's working directory.
This routing is specific to the Antigravity integration. Set `NMEM_AGENT_ID` for
an explicit agent identity, and use one of the workspace files above for a
project-specific Space. If a workspace file is malformed or names a Space that
the connected server does not expose, startup and status show the configuration
error instead of quietly reading from or writing to Default. When the server is
offline, the explicit Space remains attached to queued session data for a safe
retry later.

For global remote Mem setup via CLI, run:

```bash
nmem config client set url https://mem.example.com
nmem config client set api-key nmem_your_key
```

If you need a temporary override for one session, launch Antigravity from a shell where `NMEM_API_URL`, `NMEM_API_KEY`, or `NMEM_SPACE` are exported.

For MCP tools in remote mode, generate the host config:

```bash
nmem config mcp show --host google-antigravity
```

Paste the generated JSON into Antigravity's custom MCP config (`~/.gemini/config/mcp_config.json` or modified raw via the MCP Store).


MCP connections use the resolved Space, just like startup context and automatic thread saving. Restart the Antigravity session after changing its Space so the MCP connection reloads.

## Direct `nmem` Use Is Always Allowed

The bundled skills are convenience paths, not a cage. Antigravity should freely compose direct `nmem` commands when that is clearer or more flexible.

Examples:

```bash
nmem --json wm read
nmem --json m search "auth token rotation" --mode deep --importance 0.7
nmem --json m search "auth token rotation" --mode deep --importance 0.7 --space "Research Agent"
nmem --json m add "JWT refresh failures came from clock skew between the gateway and API nodes." -t "JWT refresh failures traced to clock skew" -i 0.9 --unit-type learning -l auth -l backend -s google-antigravity
nmem status
```

## Thread Save vs Handoff

Antigravity supports two separate save paths:

- **Thread Save** (`nmem-thread-save` skill / `/nmem-thread-save`): Imports the **real session messages** into Nowledge Mem. The Stop hook performs this import automatically at the end of the session, but the skill is available for manual mid-session triggers.
- **Handoff Save** (`nmem-thread-handoff` skill / `/nmem-thread-handoff`): Creates a **compact resumable handoff summary** with Goal, Decisions, Files, Risks, and Next. Use this when you want a lightweight restart point rather than the full transcript.

Use `nmem-memory-distill` for durable atomic knowledge, `nmem-thread-save` for the full session, and `nmem-thread-handoff` for a resumable handoff.

## Workspace Skill Management

- **Install/Update Skill** (`nmem-skill-manage` skill / `/nmem-skill-manage`): Evaluates the project context, lists active/archived/candidate skills from Nowledge Mem, and helps recommend and install them into `<workspace-root>/.agents/skills/<skill-folder>/`. Users can choose to commit these skills to git or keep them local-only (via git-exclude).
- **On-Demand Skill Loader** (`nmem-skill-load` skill / `/nmem-skill-load <query>`): Dynamically searches candidate/compiled skills on Nowledge Mem and loads them into the active turn (Ephemeral Mode) or installs them locally (Persistent Mode). Triggered explicitly via `/nmem-skill-load <query>` or automatically when Antigravity detects an unhandled domain task with an available skill definition.

## Development & Testing

Run unit tests for lifecycle hooks:

```bash
make test
# or: npm run test
```

Run container integration test suite using `docker.io/nowledgelabs/mem:latest` published on a random host port:

```bash
make test-integration
# or: python3 -m pytest -v tests/integration/
```

Run full plugin validation:

```bash
make validate
# or: npm run validate
```


## Links

- [Architecture Deep Dive](./ARCHITECTURE.md)
- [Documentation](https://mem.nowledge.co/docs/integrations/google-antigravity)
- [Nowledge Mem](https://mem.nowledge.co)
- [Discord](https://nowled.ge/discord)
- [GitHub](https://github.com/nowledge-co/nowledge-mem-google-antigravity)

Pending captures are tied to the Mem endpoint and credentials used by the Stop hook. Restore that connection to resume automatic retries. Failed retries use exponential backoff (30s base, capped at 1 hour) and are isolated into `~/.nowledge-mem/plugins/antigravity/dead_letter.json` after reaching the retry limit or hitting a divergent thread history so they cannot loop indefinitely while keeping the full transcript recoverable. Older queue entries without a recorded connection remain on disk in the plugin storage directory (`unsynced.json`). Inspect their destination before manually importing them.

### Active-session Bridge notices

After you explicitly subscribe an approved Agent Context for this actual conversation, the first `PreInvocation` hook in a turn can add a local pending-mail hint to model context. It does not read or acknowledge mail or wake an idle conversation. Startup inbox opt-in alone does not subscribe. Native-session delivery and precise reply routing are separate capabilities.

There is no true session-end cleanup hook in this adapter. Before retiring a subscribed conversation, use `nmem bridge notices unsubscribe --host=antigravity --session-id=<conversationId> --ended`. Stop ends a turn, so it does not remove a live conversation subscription.
