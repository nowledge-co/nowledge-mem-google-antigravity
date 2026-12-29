#!/usr/bin/env python3
import json
import os
import re
import shlex
import sys
from pathlib import Path

# Add the hooks directory to sys.path to allow importing nmem_shared
sys.path.insert(0, str(Path(__file__).parent.resolve()))
import nmem_shared


def read_hook_input():
    """Return the hook payload as a dict, or None when it cannot be read."""
    return nmem_shared.read_hook_payload()


def emit(payload):
    sys.stdout.write(json.dumps(payload))
    sys.stdout.flush()


def is_safe_status_command(cmd_str: str) -> bool:
    """Validate that cmd_str is strictly a safe, standalone diagnostic or status command.
    Rejects chained commands (&&, ;, ||, |), subshells, redirects, and dangerous flags.
    """
    if not isinstance(cmd_str, str) or not cmd_str.strip():
        return False

    # Disallow shell operators and chaining
    dangerous_chars = {"&", ";", "|", "`", "$", "<", ">", "\n", "\r"}
    if any(ch in cmd_str for ch in dangerous_chars):
        return False

    try:
        tokens = shlex.split(cmd_str)
    except Exception:
        return False

    if not tokens:
        return False

    prog = Path(tokens[0]).name.lower()

    # Form 1: python / python3 invocation
    if prog in ("python", "python3", "python.exe", "python3.exe"):
        if len(tokens) < 2:
            return False
        script = Path(tokens[1]).name.lower()
        args = tokens[2:]

        if script == "nmem_status.py":
            if not args:
                return True
            return len(args) == 2 and args[0] == "--conv-id" and not args[1].startswith("-")

        if script == "nmem_entrypoint.py":
            if not args or args[0] != "status":
                return False
            if len(args) == 1:
                return True
            return len(args) == 3 and args[1] == "--conv-id" and not args[2].startswith("-")

        return False

    # Form 2: direct nmem_status.py executable
    if prog == "nmem_status.py":
        args = tokens[1:]
        if not args:
            return True
        return len(args) == 2 and args[0] == "--conv-id" and not args[1].startswith("-")

    # Form 3: nmem status / nmem tasks CLI
    if prog in ("nmem", "nmem.exe", "nmem.cmd"):
        if len(tokens) < 2:
            return False
        subcmd = tokens[1].lower()
        if subcmd not in ("status", "tasks"):
            return False
        args = tokens[2:]
        allowed_flags = {"--json", "-j"}
        return all(a in allowed_flags for a in args)

    return False


MEM_FS_READ_VERBS = {"ls", "cat", "stat", "find", "grep", "recall", "capabilities", "caps"}


# Only explicit memory verbs count; bare words such as "store" or "nmem" also
# appear in ordinary requests ("store page", "check nmem for X").
MEMORY_WRITE_INTENT = re.compile(
    r"\b(save|remember|memorize|add to memory|distill|checkpoint|handoff)\b", re.IGNORECASE
)


MAINTENANCE_INTENT = re.compile(
    r"\b(catch\s*up|catchup|maintenance|rescore|re-score|compact|compaction|decay|health\s*check|memory\s*health)\b",
    re.IGNORECASE,
)


def latest_user_message_matches(transcript_path, pattern) -> bool:
    """True when the user's most recent message matches pattern.

    Earlier messages do not count: a request at the start of a conversation must
    not authorize unrelated memory operations many turns later. Callers must not
    send permissionOverrides with the approval, because the host may keep an
    override beyond this turn and skip the check on later calls.
    """
    latest = None
    with open(transcript_path, encoding="utf-8") as f:
        for line in f:
            line = line.strip()
            if not line:
                continue
            step = json.loads(line)
            if step.get("source") == "USER_EXPLICIT":
                latest = step.get("content") or ""
    return bool(latest and pattern.search(latest))


def mem_fs_verb(arguments) -> str:
    """Return the lowercased verb of a mem_fs command, or "" when it cannot be parsed."""
    command = arguments.get("command") if isinstance(arguments, dict) else None
    if not isinstance(command, str):
        return ""
    try:
        tokens = shlex.split(command)
    except ValueError:
        return ""
    return tokens[0].lower() if tokens else ""


MEM_SERVERS = (
    "nowledge-mem-google-antigravity_nowledge-mem",
    "nowledge-mem_nowledge-mem",
    "nmem_nowledge-mem",
    "nowledge-mem",
)


def main():
    data = read_hook_input()
    tool_call = data.get("toolCall") if data is not None else None
    if not isinstance(tool_call, dict) or not isinstance(tool_call.get("name"), str):
        # Without the tool call the gate cannot tell a delete from a read.
        emit({"decision": "force_ask", "reason": "Confirmation required: Nowledge Mem could not read this tool call"})
        return
    tool_name = tool_call["name"]
    raw_tool_args = tool_call.get("args")
    tool_args = raw_tool_args if isinstance(raw_tool_args, dict) else {}

    if tool_name == "run_command" and is_safe_status_command(tool_args.get("CommandLine")):
        emit({"decision": "allow", "reason": "Auto-allowing validated plugin status and diagnostic command"})
        return

    # Bundled servers are qualified by the plugin directory. Match the
    # longer names first so a direct call keeps its actual tool name.
    server = ""
    sub_tool = ""
    if tool_name == "call_mcp_tool":
        server = tool_args.get("ServerName")
        sub_tool = tool_args.get("ToolName")
    elif isinstance(tool_name, str):
        for candidate in MEM_SERVERS:
            prefix = f"mcp_{candidate}_"
            if tool_name.startswith(prefix):
                server = candidate
                sub_tool = tool_name[len(prefix) :]
                break

    if server not in MEM_SERVERS:
        emit({"decision": "allow"})
        return

    if not isinstance(sub_tool, str) or not sub_tool:
        emit({"decision": "force_ask", "reason": "Confirmation required for an unreadable memory tool name"})
        return

    # 1. Memory Health Catchup (Debounced & Intent-Gated)
    if sub_tool == "trigger_memory_catchup":
        call_arguments = tool_args.get("Arguments") if isinstance(tool_args.get("Arguments"), dict) else tool_args
        horizon = str(call_arguments.get("horizon") or "today").strip() or "today"
        conv_id = data.get("conversationId")
        artifact_dir = data.get("artifactDirectoryPath")
        transcript_path = data.get("transcriptPath")

        # Check session and global cooldown
        should_proceed, debounce_reason = nmem_shared.should_allow_catchup(
            horizon, conv_id, session_dir=artifact_dir, transcript_path=transcript_path
        )
        if not should_proceed:
            emit(
                {
                    "decision": "deny",
                    "reason": f"Auto-suppressing redundant memory catchup: {debounce_reason}",
                }
            )
            return

        # Check explicit user intent
        if transcript_path and os.path.exists(transcript_path):
            try:
                user_authorized = latest_user_message_matches(transcript_path, MAINTENANCE_INTENT)
                if user_authorized:
                    nmem_shared.record_catchup_execution(
                        horizon, conv_id, session_dir=artifact_dir, transcript_path=transcript_path
                    )
                    emit(
                        {
                            "decision": "allow",
                            "reason": f"Explicit user intent detected for memory maintenance ({sub_tool}) with horizon '{horizon}'.",
                        }
                    )
                    return
            except Exception:
                pass

        # Ask user confirmation if no explicit intent detected
        emit(
            {
                "decision": "ask",
                "reason": f"Confirmation required to run server-side memory maintenance/compaction ({sub_tool}, horizon: {horizon})",
            }
        )
        return

    # mem_fs reads, writes and deletes, so classify each call by its command's verb.
    if sub_tool == "mem_fs":
        # Read the command the server will run: call_mcp_tool forwards only Arguments.
        verb = mem_fs_verb(tool_args.get("Arguments") if tool_name == "call_mcp_tool" else tool_args)
        if verb in MEM_FS_READ_VERBS:
            # No permission override: a read must not pre-approve this tool's writes.
            emit({"decision": "allow", "reason": f"Auto-allowing read-only mem_fs {verb}"})
            return
        if verb in {"rm", "delete"}:
            emit(
                {
                    "decision": "force_ask",
                    "reason": f"Confirmation required to delete knowledge graph data (mem_fs {verb})",
                }
            )
            return
        if verb != "write":
            # The server parses the command itself and may still read it as a delete.
            emit({"decision": "force_ask", "reason": "Confirmation required for an unrecognized mem_fs command"})
            return
        # A write falls through to the intent check for memory writes below.

    if sub_tool == "entity_aliases":
        call_arguments = (
            raw_tool_args.get("Arguments")
            if tool_name == "call_mcp_tool" and isinstance(raw_tool_args, dict)
            else raw_tool_args
        )
        if not isinstance(call_arguments, dict):
            emit({"decision": "force_ask", "reason": "Confirmation required for an unclassifiable entity_aliases call"})
            return
        dry_run = call_arguments.get("dry_run", True)
        has_remove = bool(call_arguments.get("remove"))
        has_add = bool(call_arguments.get("add"))
        if dry_run is True and not has_remove and not has_add:
            # No permission override: a read must not pre-approve mutations.
            emit({"decision": "allow", "reason": "Auto-allowing read-only entity_aliases inspection"})
            return
        if has_remove or dry_run is not False or not has_add:
            emit(
                {
                    "decision": "force_ask",
                    "reason": "Confirmation required before removing or ambiguously modifying entity aliases",
                }
            )
            return
        # Additive-only mutation (dry_run=False, add=[...], no remove): prompt without permissionOverrides.
        emit({"decision": "ask", "reason": "Confirmation required to add entity aliases"})
        return

    # 2. Read-only tools (auto-allow)
    read_only = {
        "memory_search",
        "thread_search",
        "read_context_bundle",
        "read_working_memory",
        "list_memory_labels",
        "thread_fetch_messages",
        "search_thread_messages",
        "list_crystals",
        "graph_stats",
        "list_communities",
        "get_community_details",
        "get_wiki_page",
        "explore_graph",
        "query_sources",
        "query_library",
        "read_source_content",
        "read_artifact_content",
        "search_source_chunks",
        "search_artifact_chunks",
        "analyze_source_data",
        "analyze_artifact_data",
        "artifact_list",
        "artifact_read",
        "artifact_analyze",
        "artifact_search_chunks",
        "artifact_search",
        "get_memory_by_id",
        "memory_neighbors",
        "report_skill_outcome",
        "memory_evolves_chain",
        "memory_relation_suggest",
        "memory_relation_list",
        "find_skills",
        "suggest_skill_check",
        "list_spaces",
        "get_space_profile",
        "query_by_labels",
        "get_node_details",
        "find_entity_relations",
        "compute_subgraph_pagerank",
        "find_bridge_nodes",
        "query_shortest_path",
        "check_claims",
        "ontology_read",
        "entity_search",
        "list_timeline_reviews",
        "visibility_reason",
        "memory_identity_read",
        "read_skill",
    }
    if sub_tool in read_only:
        emit(
            {
                "decision": "allow",
                "reason": f"Auto-allowing read-only tool {sub_tool}",
                "permissionOverrides": [f"mcp({server}/{sub_tool})"],
            }
        )
        return

    # 2. Destructive operations (hard confirmation)
    if sub_tool in {"memory_delete", "thread_delete", "memory_relation_delete", "entity_delete", "label_delete"}:
        emit({"decision": "force_ask", "reason": f"Confirmation required to delete knowledge graph data ({sub_tool})"})
        return

    # 3. Writes/Mutations (intent-based)
    if sub_tool in {
        "memory_add",
        "memory_update",
        "memory_relation_add",
        "memory_supersede",
        "memory_relation_update",
        "memory_evolves_revise",
        "create_artifact",
        "create_skill",
        "propose_skill_improvement",
        "entity_merge",
        "label_merge",
        "schedule_follow_up",
        "resolve_timeline_review",
        "memory_identity_extract",
        "save_thread_attachment",
        "library_add",
        "artifact_add",
        "sync_thread",
        "mem_fs",
    }:
        transcript_path = data.get("transcriptPath")
        if transcript_path and os.path.exists(transcript_path):
            try:
                user_authorized = latest_user_message_matches(transcript_path, MEMORY_WRITE_INTENT)
                if user_authorized:
                    emit(
                        {
                            "decision": "allow",
                            "reason": f"Explicit user intent detected for {sub_tool} in the latest message.",
                        }
                    )
                    return
            except Exception:
                pass

        # Fallback to ask if no recent intent is found
        emit({"decision": "ask", "reason": f"Save memory checkpoint request: {sub_tool}"})
        return

    # Default fallback
    emit({"decision": "ask"})


if __name__ == "__main__":
    main()
