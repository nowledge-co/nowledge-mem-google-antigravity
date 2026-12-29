# Changelog

## 0.1.14 - Unreleased

- Use the shorter `nowledge-mem` plugin name to fit long MCP tools. Rename older installation folders as described in the README. The gate recognizes both legacy and current server names.
- The `PreToolUse` gate reads only the user's latest message when it decides whether a memory write or maintenance run was requested, and no longer sends `permissionOverrides` with that approval. The words "store" and "nmem" alone no longer count as a save request.

## 0.1.13 - 2026-12-24

- Stop re-injecting the startup context bundle on every model call after `/compact`: a completed Nowledge startup message recorded as `SYSTEM_SDK` (as Windows Antigravity does) now counts as recovery, so context is restored once per compaction checkpoint (#53).

## 0.1.12 - 2026-12-21

- Automatically prepare Cloud Bridge sessions on `SessionStart` via bounded single-shot `bridge session prepare --cloud-only` without requiring `NMEM_AGENT_CONTEXT` (`NMEM_BRIDGE_SESSION_MAILBOX=0` opts out), surfacing validated public contacts and timeout diagnostics (#44).
- Forward explicit workspace, plugin-root, and plugin-storage Space configuration with exact precedence (never falling back to `default`), and stay silent on Cloud accounts where Bridge is disabled (`feature_disabled`) when no explicit Context is set (#51).
- Restore scoped startup context cleanly after Antigravity compaction (#45).
- Clarify first-use Space selection, native receipt and role inbox checks in /nmem-bridge-chat (#46).

## 0.1.11 - 2026-12-10

- Enable the Bridge `SessionStart` inbox check by default whenever `NMEM_AGENT_CONTEXT` is configured (set `NMEM_BRIDGE_INBOX_ON_START=0` to opt out; stays quiet when `NMEM_AGENT_CONTEXT` is unset).
- Preserve capture ownership and persistent host messages in lifecycle hooks (#37).

## 0.1.10 - 2026-12-01

- Capture full messages when Antigravity clips its transcript but still has the original text. Offline retries preserve newer conversation history.
- Allow extra time for local Bridge arrival hooks under host load.

## 0.1.9 - 2026-11-28

- Use the first user prompt as the title of captured ACP sessions.

- Sync long conversations in bounded pages and detect edits before an unchanged tail.
- Back off failed retries and preserve quarantined transcripts for recovery.
- Respect existing host MCP settings, including disabled tools.

## 0.1.8 - 2026-11-26

- Offer Agent-mailbox subscriptions using the actual Antigravity conversation ID.
- Consume bounded local notice hints on the first model call of an active user turn with a compatible CLI. Older CLIs keep the existing inbox path; no native session or wakeup is enabled.

All notable changes to the Nowledge Mem Google Antigravity plugin will be documented in this file.

The format is based on [Keep a Changelog](https://keepachangelog.com/en/1.0.0/),
and this project adheres to [Semantic Versioning](https://semver.org/spec/v2.0.0.html).

## [Unreleased]

- Use native descriptor locks for shared hook metadata so stale PID observations cannot admit overlapping writers.

- Ignore child-agent Stop events when capturing conversations. Keep short main conversations and later replies synchronized.
- Hide Windows startup retry and machine-identity fallback processes. Keep diagnostics and Bridge hints in the supported system-message format, suppress repeated configuration errors, and report offline retry state accurately.

## [0.1.7]

- Fix Windows CLI fallback and UTF-8 status output, verify scoped capture readback, and use the current startup context routes.

## [0.1.6] - 2026-11-21

- Adds the graph exploration skill and updates search and Space guidance.
- Routes MCP through the configured Space on the selected server. Unresolved Space selections produce a diagnostic.
- Checks the complete captured prefix before writing a transcript tail and keeps refused updates pending.
- Keeps queued sessions with their originating connection and requests confirmation for ambiguous entity alias changes.

## [0.1.5] - 2026-11-21

### Fixed
- Bridge chat now verifies the requested sending role before using a mailbox and follows contact pages across authorized Spaces.

## [0.1.4] - 2026-11-20

### Added
- Added `/nmem-bridge-chat` and an opt-in startup inbox check for the approved Nowledge Cloud Agent mailbox.

### Fixed
- The startup Context Bundle is now injected once per conversation and stays available for the whole conversation. Previously it was injected again on every user turn, and the agent lost it as soon as it called a tool. Subagent conversations still receive their own copy, once.
- Offline session retry now removes empty queue markers, preserves malformed queues as timestamped recovery files, and avoids overlapping workers without letting a recycled process ID block retries forever.
- Project-specific Space settings now follow the workspace opened in Antigravity, including for globally installed plugins whose hooks run from the plugin directory. Invalid project settings are reported instead of silently sending memories to Default.
- Hooks and skill scripts now run on the macOS system Python 3.9. Previously every hook failed there, and the PreToolUse fallback printed invalid JSON, so Antigravity aborted every terminal command and MCP call the hook matches.
- Python older than 3.9 is not supported. The hooks now say so and try `python` next; with no usable Python, Antigravity asks for confirmation before each matched tool call, even one the user chose to Always Allow, instead of aborting it. A PreToolUse hook that fails while running answers the same way, and the other hooks also answer with valid JSON.
- The PreToolUse gate no longer auto-allows every `mem_fs` command. Reads (`ls`, `cat`, `stat`, `find`, `grep`, `recall`, `capabilities`) are still allowed. `rm` and `delete` now require confirmation every time, like other deletes, and so does a command the gate cannot classify. `write` follows the same rule as other memory writes.
- The PreToolUse gate now requires confirmation every time for a tool call it cannot read, instead of allowing it.
- On Windows with a code page such as Chinese GBK, the hooks now read payloads that contain non-ASCII text, such as a user name in a path. They used to fail to decode them, so the PreToolUse gate allowed the call and Stop returned without saving the session.

## [0.1.3] - 2026-07-30

### Added
- Added `restore-merge` subcommand in the skill manager CLI (`manage_skills.py`) to reverse accidental skill merges.
- Enforced proper gating classifications in `nmem-gate.py` to auto-allow read-only MCP queries and properly gate new mutations/destructive actions.

### Fixed
- Added Git worktree and submodule compatibility by resolving `.git` file pointers during skill installations.
- Implemented robust token rotation auto-reload and retries on REST HTTP 401/403 errors.

## [0.1.2] - 2026-06-23

### Added
- Implemented `nmem-propose-skill` agent skill to allow creating new skill submissions or proposing skill improvements to Nowledge Mem.
- Guided creation/improvements via user-facing review drafts and interactive "Proceed" button approvals.

## [0.1.1] - 2026-06-18

### Added
- Implemented `nmem-manage-skills` agent skill.
- Added `manage_skills.py` script to list, recommend, compile, and install skills locally.
- Added local Git exclude support via `.git/info/exclude` to support ignoring user-specific skills.

## [0.1.0] - 2026-06-12

### Added
- Initial release of the `nowledge-mem-google-antigravity` plugin.
- Added `plugin.json`, `mcp_config.json`, and `hooks.json` mapping for Google Antigravity.
- Ported memory rules to `rules/nowledge-mem.md`.
- Implemented `PreInvocation` hook in `hooks/session-start.mjs` to inject Context Bundle / Working Memory startup briefings.
- Implemented `Stop` hook in `hooks/session-end.mjs` to extract conversation logs from `transcript.jsonl` and sync them into `nmem`.
- Implemented validation and packaging scripts (`scripts/validate-plugin.mjs`, `scripts/package-plugin.mjs`).
- Ported the 5 core memory skills: `distill-memory`, `read-working-memory`, `save-handoff`, `save-thread`, and `search-memory`.
