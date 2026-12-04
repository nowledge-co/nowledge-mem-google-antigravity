#!/usr/bin/env python3
"""PostInvocation hook handler for Nowledge Mem Google Antigravity plugin."""

import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).parent.resolve()))
import nmem_shared


def main():
    try:
        hook_input = nmem_shared.read_hook_input()
        conversation_id = hook_input.get("conversationId")
        artifact_dir = hook_input.get("artifactDirectoryPath")
        transcript_path = hook_input.get("transcriptPath")
        workspace_root = nmem_shared.activate_hook_workspace(hook_input)
        try:
            configuration_confirmed = nmem_shared.validate_workspace_space_configuration(workspace_root)
        except nmem_shared.SpaceResolutionError as error:
            steps = nmem_shared.space_diagnostic_steps(hook_input, error)
            nmem_shared.emit({"injectSteps": steps} if steps else {})
            return
        if configuration_confirmed is True:
            nmem_shared.clear_space_diagnostic(hook_input)
        # PostInvocation handler can return injectSteps or terminationBehavior.
        # Check if there are pending unsynced offline sessions or warning signals
        # that should be injected mid-turn.
        unsynced = nmem_shared.get_unsynced_sessions()
        if isinstance(unsynced, dict) and len(unsynced) > 0:
            # Trigger asynchronous background retry only when at least one session is past its backoff window
            has_due_sessions = nmem_shared.has_due_unsynced_sessions(unsynced)
            if has_due_sessions:
                nmem_shared.retry_unsynced_sessions_async()

            # Throttle warning to at most once per conversation/session to prevent context nag loops
            if nmem_shared.should_emit_unsynced_warning(
                conversation_id, session_dir=artifact_dir, transcript_path=transcript_path
            ):
                nmem_shared.record_unsynced_warning_emitted(
                    conversation_id, session_dir=artifact_dir, transcript_path=transcript_path
                )
                count = len(unsynced)
                retry_status = (
                    "Some sessions are ready for retry. "
                    if has_due_sessions
                    else "No pending session is ready for retry. "
                )
                msg = (
                    f"[Nowledge Mem Info] There are {count} pending offline session(s) "
                    "queued in ~/.nowledge-mem/plugins/antigravity/unsynced.json. "
                    f"{retry_status}(Do NOT call trigger_memory_catchup for offline queue sync)."
                )
                nmem_shared.emit({"injectSteps": [nmem_shared.system_message_step(msg)]})
                return

        nmem_shared.emit({})
    except Exception:
        nmem_shared.emit({})


if __name__ == "__main__":
    main()
