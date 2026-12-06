"""Foreground owner controls for existing source lease interests."""
from __future__ import annotations

import json
import re
from typing import Any

try:
    from .. import paths
except ImportError:  # direct/standalone import
    import paths  # type: ignore

from .secretary_acknowledge_tool import _current_execution
from .secretary_followups import _turn_is_private_human
from .secretary_guidance_tool import _ensure_src
from .secretary_responsibilities import latest_turn

TOOL_NAME = "secretary_interest"
TOOL_DESCRIPTION = (
    "Keep or dismiss an existing interest. Call only when the owner actually says they "
    "no longer want something or asks for it again. Acknowledgement, thanks, silence, "
    "an unrelated reply or a snooze are not dismissals. For 'I don't wanna see this', "
    "use the existing interest that 'this' clearly refers to."
)
_MAX_INTEREST = 120
TOOL_SCHEMA = {
    "type": "object",
    "properties": {
        "action": {"type": "string", "enum": ["keep", "dismiss"]},
        "interest": {"type": "string", "minLength": 1, "maxLength": _MAX_INTEREST,
                     "description": "The existing interest in the owner's own wording."},
        "replacement": {"type": "string", "minLength": 1, "maxLength": _MAX_INTEREST,
                        "description": "A different interest the owner explicitly asks for instead."},
    },
    "required": ["action", "interest"],
    "additionalProperties": False,
}
TOOL_FUNCTION_SCHEMA = {"name": TOOL_NAME, "description": TOOL_DESCRIPTION, "parameters": TOOL_SCHEMA}

_DISMISS = re.compile(
    r"(?:i (?:don't|do not|no longer|never) (?:want to|wanna) (?:see|hear about|get|receive) "
    r"|i (?:don't|do not|no longer) want "
    r"|(?:(?P<request>(?:can|could|would|will) you) )?(?:please )?"
    r"(?:don't|do not|stop) (?:show(?:ing)?|send(?:ing)?) me "
    r"|i(?:'m| am) (?:not|no longer) interested in |no more (?:of |updates (?:about|on) ))"
    r"(?:any more (?:of )?|(?:updates|alerts) (?:about|on) )?"
    r"(?P<goal>.+?)(?: (?:anymore|again))?",
)
_KEEP = re.compile(
    r"(?:(?:(?:can|could|would|will) you )?(?:please )?"
    r"(?:look out for|watch|follow|track|keep an eye on|show me|send me updates (?:about|on)) "
    r"|i (?:want to|wanna|would like to) (?:see|hear about|get) "
    r"|i(?:'m| am) (?:still )?interested in )(?P<goal>.+?)(?: again)?(?:,? please)?",
)
_REPLACEMENT = re.compile(r"(?:[,;.!] ?| (?:and|but) )(?P<request>[^,;.!?]+) instead$")
_COURTESY = re.compile(r"^(?:thanks|thank you|ok(?:ay)?),? (?:but )?")
_TEMPORARY = re.compile(r"\b(?:for now|for the moment|right now|today|tomorrow|until .+|"
                        r"this (?:week|month)|for (?:a|an|\d+) (?:hours?|days?|weeks?))$")
_DEICTIC = {"it", "this", "that", "these", "those", "this stuff", "that stuff", "these updates"}


def _owner_turn(ctx, session_id, turn_id):
    if not session_id or _current_execution(ctx) is not None:
        return None
    if not turn_id:
        # Hermes binds the tool call's turn ID alongside its approval correlation IDs.
        try:
            from approval.context import _approval_turn_id
        except ImportError:
            return None
        turn_id = _approval_turn_id.get("")
    turn = latest_turn(ctx, session_id=session_id)
    if (not turn or not turn_id or turn.get("turn_id") != turn_id or not turn.get("text")
            or not _turn_is_private_human(turn)
            or turn["platform"].lower() in {"api_server", "webhook", "msgraph_webhook", "kanban"}):
        return None
    try:
        from gateway import session_context
    except ImportError:
        return turn
    bound = session_context.bound_session_env
    if session_context.bound_turn_origin() or bound("HERMES_CRON_SESSION") == "1":
        return None
    if bound("HERMES_SESSION_CHAT_TYPE") not in {"", "dm", "direct", "private"}:
        return None
    route_user = bound("HERMES_SESSION_USER_ID")
    if route_user and bound("HERMES_SESSION_ACTOR_ID") != route_user:
        return None
    return turn


def _refused(error: str) -> dict:
    return {"ok": False, "status": "refused", "error": error}


def _apply(ctx, body, *, session_id, turn_id, turn_origin):
    action, interest = body.get("action"), body.get("interest")
    if action not in ("keep", "dismiss"):
        return _refused("invalid_action")
    if not isinstance(interest, str) or not interest.strip() or len(interest) > _MAX_INTEREST:
        return _refused("invalid_interest")
    replacement = body.get("replacement")
    if replacement is not None and (action != "dismiss" or not isinstance(replacement, str)
                                    or not replacement.strip() or len(replacement) > _MAX_INTEREST):
        return _refused("invalid_replacement")
    turn = None if turn_origin else _owner_turn(ctx, session_id, turn_id)
    if not turn:
        return _refused("no_owner_message")

    _ensure_src()
    from proactive_pilot import leases
    from proactive_pilot.clock import Clock
    from proactive_pilot.contextsnapshot import context_texts, load_context_snapshot
    from proactive_pilot.state import CorruptStateError, StateStore
    from proactive_pilot.watchstore import validate_public_topic

    spoken = " ".join(turn["text"].casefold().replace("’", "'").split())
    spoken = _COURTESY.sub("", spoken.rstrip(".!?"))
    other_request = None
    if action == "dismiss":
        if other_request := _REPLACEMENT.search(spoken):
            spoken = spoken[:other_request.start()]
        match = _DISMISS.fullmatch(spoken)
        if (_TEMPORARY.search(spoken)
                or (match and turn["text"].endswith("?") and not match["request"])):
            match = None
    else:
        match = _KEEP.fullmatch(spoken)
    if match is None:
        return _refused("no_owner_dismissal" if action == "dismiss" else "no_owner_keep_request")

    try:
        goal = leases.public_lease_text(interest)
        spoken_goal = match["goal"]
        if action == "keep" or spoken_goal not in _DEICTIC:
            if leases.public_lease_text(spoken_goal).casefold() != goal.casefold():
                return _refused("interest_not_named")
        store = StateStore(paths.state_dir(), Clock())
        now = store.clock.now()
        if replacement is not None:
            other = _KEEP.fullmatch(other_request["request"]) if other_request else None
            if other is None:
                return _refused("replacement_not_named")
            private = context_texts(load_context_snapshot(store, now))
            replacement = validate_public_topic(leases.public_lease_text(replacement, private_context=private))
            if leases.public_lease_text(other["goal"]).casefold() != replacement.casefold():
                return _refused("replacement_not_named")
        if action == "keep":
            changed = leases.record_owner_interest(store, goal=goal, reference=turn["ref"],
                                                   now=now, require_existing=True)
        else:
            changed = leases.dismiss_interest(store, goal=goal, reference=turn["ref"],
                                              replacement=replacement, now=now)
    except leases.LeaseNotFound:
        return _refused("interest_not_found")
    except ValueError:
        return _refused("invalid_interest_request")
    except (CorruptStateError, OSError):
        return _refused("lease_store_unavailable")
    return {"ok": True, "status": "kept" if action == "keep" else "dismissed",
            "lease_ids": [record["id"] for record in changed]}


def tool_handler(ctx: Any):
    def handler(args: dict | None = None, session_id: Any = None, *, turn_id: str = "",
                turn_origin: str = "", **_kwargs: Any) -> str:
        result = _apply(ctx, args or {}, session_id=session_id, turn_id=turn_id, turn_origin=turn_origin)
        return json.dumps(result, ensure_ascii=False, sort_keys=True)

    return handler


def register_tool(ctx: Any) -> dict:
    register = getattr(ctx, "register_tool", None)
    if not callable(register):
        return {"interest_tool": False, "interest_tool_error": "register_tool unavailable"}
    register(TOOL_NAME, "secretary", TOOL_FUNCTION_SCHEMA, tool_handler(ctx),
             description=TOOL_DESCRIPTION, emoji="")
    return {"interest_tool": True}
