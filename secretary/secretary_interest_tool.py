"""Foreground owner controls for existing source lease interests."""
from __future__ import annotations

import json
import re
from datetime import datetime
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
    "Keep or dismiss an existing interest only from the owner's current private foreground turn. "
    "The owner must explicitly say they no longer want it or explicitly ask to keep it. "
    "If the owner asks for it again, use keep. The tool refuses changes based on acknowledgement, "
    "thanks, silence, a snooze, or a question that only asks about the interest. "
    "For 'I don't wanna see this', "
    "pass 'this' as the interest. A notice_reference can only narrow the notices in the owner's reply context."
)
_MAX_INTEREST = 120
_MAX_REFERENCE = 200
TOOL_SCHEMA = {
    "type": "object",
    "properties": {
        "action": {"type": "string", "enum": ["keep", "dismiss"]},
        "interest": {"type": "string", "minLength": 1, "maxLength": _MAX_INTEREST,
                     "description": "The existing interest in the owner's own wording."},
        "replacement": {"type": "string", "minLength": 1, "maxLength": _MAX_INTEREST,
                        "description": "A different interest the owner explicitly asks for instead."},
        "notice_reference": {"type": "string", "minLength": 1, "maxLength": _MAX_REFERENCE,
                             "description": "A reference to an emitted notice in the owner's reply context."},
    },
    "required": ["action", "interest"],
    "additionalProperties": False,
}
TOOL_FUNCTION_SCHEMA = {"name": TOOL_NAME, "description": TOOL_DESCRIPTION, "parameters": TOOL_SCHEMA}

_DISMISS = re.compile(
    r"(?:i (?:don['’]t|do not|no longer|never) (?:want to|wanna) (?:see|hear about|get|receive) "
    r"|i (?:don['’]t|do not|no longer) want "
    r"|(?:(?P<request>(?:can|could|would|will) you) )?(?:please )?"
    r"(?:don['’]t|do not|stop) (?:show(?:ing)?|send(?:ing)?) me "
    r"|i(?:['’]m| am) (?:not|no longer) interested in |no more (?:of |updates (?:about|on) ))"
    r"(?:any more (?:of )?|(?:updates|alerts) (?:about|on) )?"
    r"(?P<goal>.+?)(?: (?:anymore|again))?", re.IGNORECASE,
)
_KEEP = re.compile(
    r"(?:(?:(?P<request>(?:can|could|would|will) you) )?(?:please )?"
    r"(?:look out for|watch|follow|track|keep an eye on|show me|send me updates (?:about|on)) "
    r"|i (?:want to|wanna|would like to) (?:see|hear about|get) "
    r"|i(?:['’]m| am) (?:still )?interested in )(?P<goal>.+?)(?: again)?(?:,? please)?", re.IGNORECASE,
)
_REPLACEMENT = re.compile(r"(?:[,;.!] ?| (?:and|but) )(?P<request>[^,;.!?]+) instead$", re.IGNORECASE)
_COURTESY = re.compile(r"^(?:thanks|thank you|ok(?:ay)?),? (?:but )?", re.IGNORECASE)
_TEMPORARY = re.compile(r"\b(?:for now|for the moment|right now|today|tomorrow|until .+|"
                        r"this (?:week|month)|for (?:a|an|\d+) (?:hours?|days?|weeks?))$", re.IGNORECASE)
_QUESTION = re.compile(r"[?？][.!?。！？]*$")
_DEICTIC = re.compile(
    r"it|(?:this|that|these|those)(?: (?:one|ones|thing|things|stuff|notice|notices|"
    r"message|messages|update|updates|alert|alerts))?|the (?:one|ones|thing|things)(?: you sent)?"
)


def is_deictic_interest(text: str) -> bool:
    _ensure_src()
    from proactive_pilot.leases import canonical_interest_label

    return _DEICTIC.fullmatch(canonical_interest_label(text)) is not None


def is_interest_question(text: str) -> bool:
    return _QUESTION.search(text.rstrip()) is not None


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
    if bound("HERMES_SESSION_CHAT_TYPE") in {"dm", "direct", "private"}:
        platform, chat_id = bound("HERMES_SESSION_PLATFORM"), bound("HERMES_SESSION_CHAT_ID")
        if platform and chat_id:
            thread = bound("HERMES_SESSION_THREAD_ID")
            turn["notice_destination"] = f"{platform}:{chat_id}" + (f":{thread}" if thread else "")
    # Hermes exposes the native MessageEvent to the bound turn. Older hosts
    # without this context can still use recency.
    event_var = getattr(session_context, "_SESSION_TURN_EVENT", None)
    event = event_var.get() if event_var is not None else None
    if event is not None:
        if getattr(event, "reply_to_message_id", None) or getattr(event, "reply_to_text", None):
            turn["reply_quote"] = getattr(event, "reply_to_text", None) or ""
            turn["reply_text"] = getattr(event, "text", "") or ""
        if getattr(event, "media_urls", None):
            turn["has_attachment"] = True
    return turn


def _refused(error: str) -> dict:
    return {"ok": False, "status": "refused", "error": error}


class _DeicticRefusal(ValueError):
    pass


def _reply_body(text: str) -> str:
    if text.startswith("Cronjob Response: "):
        _, sep, body = text.partition("\n\n")
        if sep:
            text = body.partition("\n\nTo stop or manage this job,")[0]
    return " ".join(text.split())


def _resolve_notice(ctx, store, turn, reference, lease_rows, now):
    from proactive_pilot import alertrefs, deliveries, leases

    if turn.get("has_attachment") or (reference is not None and (
            not isinstance(reference, str) or not reference or len(reference) > _MAX_REFERENCE)):
        raise _DeicticRefusal("deictic_unresolved")
    destination = turn.get("notice_destination")
    if not destination and turn["platform"].lower() in {"cli", "tui"}:
        destination = "local"
    if not destination:
        raise _DeicticRefusal("deictic_unresolved")

    previous_at = turn.get("previous_at")
    reply = _reply_body(turn.get("reply_quote", ""))
    emissions = []
    for row in deliveries.recent(store, limit=deliveries.MAX_ROWS):
        if (destination not in {target.strip() for target in row.get("destination", "").split(",")}
                or row.get("status") != "emitted-unconfirmed"):
            continue
        at = datetime.fromisoformat(row["at"])
        if at > now or at.timestamp() >= turn["at"]:
            continue
        emissions.append((at, row))

    if "reply_quote" in turn:
        candidates = [row for _, row in emissions if reply and len(row["message"]) < deliveries.MAX_MESSAGE_CHARS
                      and reply == _reply_body(row["message"])]
    else:
        latest_at = max((at for at, _ in emissions), default=None)
        candidates = [row for at, row in emissions if at == latest_at
                      and (previous_at is None or at.timestamp() > previous_at)]
    if reference is not None:
        # Alert refs shown in conversation point to the same emission by signature.
        aliases = {row["signature"] for row in alertrefs.recent_alert_refs(
            getattr(ctx, "state", None), ref=reference) if row.get("signature")}
        referenced = [row for _, row in emissions if reference in (row.get("notice_id"), row.get("event_key"))
                      or row.get("notice_id") in aliases]
        candidates = [row for row in candidates if row in referenced]
        if referenced and not candidates:
            raise _DeicticRefusal("notice_not_in_reply_context")

    if len(candidates) > 1:
        raise _DeicticRefusal("deictic_ambiguous")
    if not candidates:
        raise _DeicticRefusal("deictic_unresolved")
    topic = candidates[0].get("topic")
    if not topic:
        raise leases.LeaseNotFound("interest_not_found")
    return leases.resolve_interest_label(lease_rows, topic)["goal"]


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

    raw_text = turn.get("reply_text", turn["text"])
    spoken = _COURTESY.sub("", " ".join(raw_text.split()).rstrip(".!?。！？"))
    other_request = None
    if action == "dismiss":
        if other_request := _REPLACEMENT.search(spoken):
            spoken = spoken[:other_request.start()]
        match = _DISMISS.fullmatch(spoken)
        if _TEMPORARY.search(spoken):
            match = None
    else:
        match = _KEEP.fullmatch(spoken)
    if match is None or (is_interest_question(raw_text) and not match["request"]):
        return _refused("no_owner_dismissal" if action == "dismiss" else "no_owner_keep_request")

    try:
        store = StateStore(paths.state_dir(), Clock())
        now = store.clock.now()
        revision = None
        matched_by = "exact"
        spoken_goal = match["goal"]
        if action == "dismiss" and is_deictic_interest(spoken_goal):
            state = leases.lease_state(store, now=now)
            goal = _resolve_notice(ctx, store, turn, body.get("notice_reference"), state["leases"].values(), now)
            revision = state["revision"]
        else:
            if (leases.interest_identity(spoken_goal) != leases.interest_identity(interest)
                    and leases.interest_alias(spoken_goal) != leases.interest_alias(interest)):
                return _refused("interest_not_found")
            goal = spoken_goal
        existing_pin, matched_by = leases.resolve_interest_label_match(
            leases.lease_state(store, now=now)["leases"].values(), goal)
        if other_request and replacement is None:
            return _refused("replacement_not_named")
        if replacement is not None:
            other = _KEEP.fullmatch(other_request["request"]) if other_request else None
            if other is None:
                return _refused("replacement_not_named")
            private = context_texts(load_context_snapshot(store, now))
            spoken_replacement = leases.owner_interest_label(other["goal"], private_context=private)
            replacement_key = leases.canonical_interest_label(spoken_replacement)
            if replacement_key != leases.canonical_interest_label(replacement):
                return _refused("replacement_not_named")
            validate_public_topic(replacement_key)
            replacement = spoken_replacement
        if action == "keep":
            changed = leases.record_owner_interest(store, goal=goal, reference=turn["ref"],
                                                   now=now, require_existing=True)
        else:
            changed = leases.dismiss_interest(store, goal=goal, reference=turn["ref"],
                                              replacement=replacement, now=now, revision=revision)
    except (_DeicticRefusal, leases.LeaseConflict) as exc:
        error = str(exc) if isinstance(exc, _DeicticRefusal) else "deictic_unresolved"
        return {**_refused(error), "note": "Please name the interest you want to dismiss."}
    except leases.LeaseNotFound:
        return _refused("interest_not_found")
    except leases.LeaseAmbiguous:
        return _refused("interest_ambiguous")
    except ValueError:
        return _refused("invalid_interest_request")
    except (CorruptStateError, OSError):
        return _refused("lease_store_unavailable")
    result = {"ok": True, "status": "kept" if action == "keep" else "dismissed",
              "lease_ids": [record["id"] for record in changed]}
    if matched_by == "alias":
        result.update({"match": "alias", "matched": "alias", "matched_by": "alias"})
        if (action == "keep" and existing_pin is not None
                and existing_pin["source"] == {"kind": "owner_statement", "url": ""}):
            if not changed:
                result["lease_ids"] = [existing_pin["id"]]
            note = f"already watching {existing_pin['goal']}, matched by case"
            result.update({"lease_id": existing_pin["id"], "message": note, "note": note})
    return result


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
