"""Ask the current Antigravity session to check an approved Agent mailbox."""

import json
import os

import nmem_shared
from agent_bridge_notices import bridge_session_hint

_DISABLE_VALUES = {"0", "false", "no", "off"}


def main():
    payload = nmem_shared.read_hook_input()
    enabled = os.environ.get("NMEM_BRIDGE_INBOX_ON_START", "").strip().lower() not in _DISABLE_VALUES
    context = os.environ.get("NMEM_AGENT_CONTEXT", "").strip()
    output = {}
    if enabled and context:
        hint = (
            "Nowledge Bridge inbox check requested. Use nmem-bridge-chat to inspect the approved "
            "NMEM_AGENT_CONTEXT with the CLI and check one page in its exact Space. "
            "Stop if verification fails. This startup check is CLI-only. "
            + bridge_session_hint("antigravity", payload.get("conversationId"))
        )
        output = {"injectSteps": [nmem_shared.system_message_step(hint)]}
    print(json.dumps(output))
