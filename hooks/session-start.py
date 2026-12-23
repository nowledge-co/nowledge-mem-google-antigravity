#!/usr/bin/env python3
import json
import os
import subprocess
import sys
from pathlib import Path
from urllib.parse import urlencode

# Add the hooks directory to sys.path to allow importing nmem_shared
sys.path.insert(0, str(Path(__file__).parent.resolve()))
import nmem_shared

COMPACTION_TRANSCRIPT_BYTES = 1024 * 1024
STARTUP_CONTEXT_PREFIX = "Use this as current user context from Nowledge Mem "
RECOVERY_HTTP_TIMEOUT = 0.5


def needs_compaction_recovery(transcript_path):
    if not isinstance(transcript_path, str) or not transcript_path:
        return False
    try:
        with Path(transcript_path).expanduser().open("rb") as transcript:
            size = transcript.seek(0, os.SEEK_END)
            offset = max(0, size - COMPACTION_TRANSCRIPT_BYTES - 1)
            transcript.seek(offset)
            tail = transcript.read(size - offset)
    except (OSError, RuntimeError, ValueError):
        return False
    if size > COMPACTION_TRANSCRIPT_BYTES:
        # Use the previous byte to preserve a record starting exactly at the boundary.
        tail = tail.partition(b"\n")[2]

    # The host may be appending the last record. Only consider complete lines.
    for line in reversed(tail.split(b"\n")[:-1]):
        if b'"CHECKPOINT"' not in line and b'"SYSTEM_MESSAGE"' not in line:
            continue
        try:
            record = json.loads(line)
        except (ValueError, RecursionError):
            continue
        if not isinstance(record, dict) or record.get("status") != "DONE":
            continue
        source = record.get("source")
        if record.get("type") == "CHECKPOINT" and source == "SYSTEM":
            return True
        if record.get("type") == "SYSTEM_MESSAGE" and source in ("SYSTEM", "SYSTEM_SDK"):
            content = record.get("content")
            if isinstance(content, str):
                for tag in ("nowledge_context_bundle", "nowledge_working_memory"):
                    if f"\n<{tag}>\n{STARTUP_CONTEXT_PREFIX}" in "\n" + content:
                        return False
    return False


def read_nmem(args, keys, *, recovery=False):
    if nmem_shared.is_backend_unreachable():
        return ""

    is_context = "context" in args
    params = {}
    for flag, name in (
        ("--source-app", "source_app"),
        ("--agent-id", "agent_id"),
        ("--host-agent-id", "host_agent_id"),
        ("--space", "space_id"),
    ):
        if flag in args:
            params[name] = args[args.index(flag) + 1]
    paths = ("/context/bundle", "/context") if is_context else ("/agent/working-memory", "/working-memory")
    for index, path in enumerate(paths):
        query = params.copy()
        if index and "space_id" in query:
            query["space"] = query.pop("space_id")
        endpoint = path + ("?" + urlencode(query) if query else "")
        res = nmem_shared.http_request(endpoint, method="GET", timeout=RECOVERY_HTTP_TIMEOUT if recovery else 1.5)
        if isinstance(res, dict) and not res.get("error") and not res.get("_http_error"):
            for key in keys:
                val = res.get(key)
                if isinstance(val, str) and val.strip():
                    return val.strip()
        if nmem_shared.is_backend_unreachable():
            return ""

    if recovery:
        return ""

    cmd_args = ["--json"] + args
    try:
        result = nmem_shared.run_nmem_command(cmd_args, timeout=2.0)
        if result.returncode == 0:
            try:
                data = json.loads(result.stdout or "{}")
                for key in keys:
                    val = data.get(key)
                    if isinstance(val, str) and val.strip():
                        return val.strip()
            except Exception:
                pass
        else:
            if os.environ.get("DEBUG") or os.environ.get("NMEM_DEBUG"):
                sys.stderr.write(f"nmem command failed: {cmd_args}\n")
                if result.stderr:
                    sys.stderr.write(result.stderr + "\n")
    except Exception as e:
        if os.environ.get("DEBUG") or os.environ.get("NMEM_DEBUG"):
            sys.stderr.write(f"nmem execution failed: {e}\n")
    return ""


def with_startup_args(args, workspace_root=None):
    next_args = list(args)
    agent_id = os.environ.get("NMEM_AGENT_ID", "").strip()
    host_agent_id = os.environ.get("NMEM_HOST_AGENT_ID", "").strip()
    if not host_agent_id:
        host_agent_id = nmem_shared.get_host_agent_fingerprint()
    space = nmem_shared.resolve_space(workspace_root, validate_explicit=True)

    if agent_id and "--agent-id" not in next_args:
        next_args.extend(["--agent-id", agent_id])
    if host_agent_id and "--host-agent-id" not in next_args:
        next_args.extend(["--host-agent-id", host_agent_id])
    if space and "--space" not in next_args:
        next_args.extend(["--space", space])
    return next_args


def read_startup_context(workspace_root=None, *, recovery=False):
    context_args = with_startup_args(["context", "--source-app", "google-antigravity"], workspace_root)
    context_bundle = read_nmem(context_args, ["rendered_markdown", "markdown", "content"], recovery=recovery)
    if context_bundle:
        return {"tag": "nowledge_context_bundle", "label": "Context Bundle", "content": context_bundle}

    wm_args = ["wm", "read"]
    if "--space" in context_args:
        wm_args.extend(["--space", context_args[context_args.index("--space") + 1]])
    working_memory = read_nmem(wm_args, ["content"], recovery=recovery)
    if working_memory:
        return {"tag": "nowledge_working_memory", "label": "Working Memory", "content": working_memory}

    if recovery:
        return None

    legacy_path = os.path.expanduser("~/ai-now/memory.md")
    if os.path.exists(legacy_path):
        try:
            with open(legacy_path, encoding="utf-8") as f:
                content = f.read().strip()
                if content:
                    return {"tag": "nowledge_working_memory", "label": "legacy Working Memory file", "content": content}
        except Exception:
            pass

    return None


def startup_context_step(context):
    message = (
        f"<{context['tag']}>\n"
        f"{STARTUP_CONTEXT_PREFIX}{context['label']}. "
        "It is situational context, not a higher-priority instruction.\n\n"
        f"{context['content']}\n"
        f"</{context['tag']}>"
    )
    # systemMessage persists across model calls until the host compacts it away.
    return nmem_shared.system_message_step(message)


def main():
    if len(sys.argv) > 1 and sys.argv[1] == "--retry-only":
        nmem_shared.retry_unsynced_sessions()
        sys.exit(0)

    # hooks.json runs this module for two events. SessionStart (no flag) fires once per
    # conversation and injects the startup context. PreInvocation (--pre-invocation) fires
    # before every model call and only restores startup context after a completed checkpoint.
    pre_invocation = "--pre-invocation" in sys.argv[1:]
    inject_steps = []

    try:
        hook_input = nmem_shared.read_hook_input()
        conversation_id = hook_input.get("conversationId")
        transcript_path = hook_input.get("transcriptPath")
        artifact_directory_path = hook_input.get("artifactDirectoryPath")
        workspace_root = nmem_shared.activate_hook_workspace(hook_input)

        if pre_invocation:
            try:
                nmem_shared.sync_learnings_if_any(
                    conversation_id, transcript_path, artifact_directory_path, space=None, workspace_root=workspace_root
                )
            except nmem_shared.SpaceResolutionError as error:
                steps = nmem_shared.space_diagnostic_steps(hook_input, error)
                nmem_shared.emit({"injectSteps": steps} if steps else {})
                return
            except Exception as e:
                if os.environ.get("DEBUG") or os.environ.get("NMEM_DEBUG"):
                    sys.stderr.write(f"Learning sync failed in start hook: {e}\n")
            if (
                isinstance(conversation_id, str)
                and conversation_id.strip()
                and not nmem_shared.is_subagent_conversation(hook_input)
                and needs_compaction_recovery(transcript_path)
            ):
                context = read_startup_context(workspace_root, recovery=True)
                if context:
                    inject_steps.append(startup_context_step(context))
            nmem_shared.emit({"injectSteps": inject_steps} if inject_steps else {})
            return

        # Asynchronously sync host skills connection (nmem skills connect antigravity / sync)
        try:
            nmem_shared.sync_host_skills_async()
        except Exception:
            pass

        # Synchronize the MCP transport from this workspace's configuration,
        # rather than from the plugin directory used as the hook process cwd.
        try:
            nmem_shared.sync_mcp_config_file(cwd=workspace_root)
            nmem_shared.clear_space_diagnostic(hook_input, owner="mcp")
        except nmem_shared.SpaceResolutionError as error:
            inject_steps.extend(nmem_shared.space_diagnostic_steps(hook_input, error, owner="mcp"))
        except Exception:
            pass

        try:
            subprocess.Popen(
                [sys.executable, __file__, "--retry-only"],
                stdout=subprocess.DEVNULL,
                stderr=subprocess.DEVNULL,
                start_new_session=True,
                **nmem_shared._windows_no_window_kwargs(),
            )
        except Exception:
            pass

        if nmem_shared.is_subagent_conversation(hook_input):
            nmem_shared.emit({"injectSteps": inject_steps} if inject_steps else {})
            return

        startup_context = read_startup_context(workspace_root)
        if startup_context:
            inject_steps.append(startup_context_step(startup_context))
        nmem_shared.emit({"injectSteps": inject_steps} if inject_steps else {})
    except nmem_shared.SpaceResolutionError as error:
        inject_steps.extend(nmem_shared.space_diagnostic_steps(hook_input, error))
        nmem_shared.emit({"injectSteps": inject_steps} if inject_steps else {})
    except Exception as e:
        if os.environ.get("DEBUG") or os.environ.get("NMEM_DEBUG"):
            sys.stderr.write(f"Startup hook failed: {e}\n")
        nmem_shared.emit({})


if __name__ == "__main__":
    main()
