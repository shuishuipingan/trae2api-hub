#!/usr/bin/env python3
"""Native Trae CN v5/generate HTTP client for trae2api-hub (v1.13.0).

Replaces legacy /api/agent/v3/llm_utils_chat as the primary CN SOLO transport:
  - Uses POST https://trae-api-cn.mchost.guru/api/agent/v5/generate with
    X-Harness: true and X-Trae-Request-ID.
  - Populates real task preview and exact model name in Trae CN billing details.
  - Registers external OpenAI/Codex tools via run_context.capabilities.mcp_tools
    (agent_type="solo_agent_lite", defer_loading=False) with bijective name
    mapping so Codex Desktop's local harness works 100% natively.
  - Injects system/developer instructions via base_render_context.raw_rules.
  - Unlocks Kuka-T over pure HTTP (agent_type="solo_agent", no 9335 bridge).
  - Maintains an in-memory LRU V5SessionStore for context_id + history_id_list
    multi-turn and tool_results continuations.
"""

from collections import OrderedDict
import copy
import hashlib
import json
import os
import re
import threading
import time
import urllib.error
import urllib.request
import uuid

V5_GENERATE_URL = "https://trae-api-cn.mchost.guru/api/agent/v5/generate"
V3_AGENT_CREATE_URL = "https://api5-normal.mchost.guru/api/agent/v3/create_agent_task"
V5_MCP_SERVER_NAME = "codex"
V5_MCP_PREFIX = "mcp_%s_" % V5_MCP_SERVER_NAME
V5_APP_ID = "6eefa01c-1036-4c7e-9ca5-d891f63bfcd8"

_SAFE_NAME_RE = re.compile(r"[^A-Za-z0-9_]+")
_V5_REMOTE_AGENT_MODELS = {"Kuka-T", "Doubao-Seed-Code", "qwen3.8-flash", "deepseek-v4.1-flash-1214"}
# Models served by v5/generate whose declared MCP tools are never mounted upstream
# (metadata allowed_tool_names stays ['ToolSearch']; solo_agent_lite answers HTTP 500).
# Client tools ride a text protocol instead: schemas go in a raw_rules entry, the model
# answers with <tool_call> text blocks, and tool results return as a <tool_result> user turn.
V5_EMU_TOOL_MODELS = frozenset({"deepseek-v4.1-flash-1214"})
_V5_AGENT_TYPE_LOCK = threading.Lock()
_V5_AGENT_TYPE_CACHE = {}
_V5_COOLDOWN_LOCK = threading.Lock()
_V5_COOLDOWN_UNTIL = 0.0
V5_5XX_COOLDOWN_SEC = 120.0


def mark_v5_5xx(cooldown_sec=None):
    """Put /api/agent/v5/generate into short cooldown after a 5xx (e.g. TLB 502)."""
    global _V5_COOLDOWN_UNTIL
    sec = V5_5XX_COOLDOWN_SEC if cooldown_sec is None else float(cooldown_sec)
    with _V5_COOLDOWN_LOCK:
        _V5_COOLDOWN_UNTIL = max(_V5_COOLDOWN_UNTIL, time.monotonic() + max(0.0, sec))


def is_v5_cooled_down():
    """Return True if /api/agent/v5/generate is currently in 5xx cooldown."""
    with _V5_COOLDOWN_LOCK:
        return time.monotonic() < _V5_COOLDOWN_UNTIL


def reset_v5_cooldown():
    """Clear /api/agent/v5/generate cooldown (for tests or manual recovery)."""
    global _V5_COOLDOWN_UNTIL
    with _V5_COOLDOWN_LOCK:
        _V5_COOLDOWN_UNTIL = 0.0


def v5_enabled():
    """Return True unless explicitly disabled via TRAE_V5_ENABLED=0 or TRAE_V5_DISABLE=1."""
    raw = str(os.environ.get("TRAE_V5_ENABLED", "1")).strip().lower()
    off = str(os.environ.get("TRAE_V5_DISABLE", "")).strip().lower()
    return raw not in ("0", "false", "off", "no") and off not in ("1", "true", "on", "yes")


def v5_strict():
    """Return True when TRAE_V5_STRICT=1/true/on/yes (block silent v3 fallback on v5 errors)."""
    raw = str(os.environ.get("TRAE_V5_STRICT", "0")).strip().lower()
    return raw in ("1", "true", "on", "yes")


def clear_agent_type_cache():
    """Clear runtime-learned model -> v5 agent_type cache (for tests or catalog resets)."""
    with _V5_AGENT_TYPE_LOCK:
        _V5_AGENT_TYPE_CACHE.clear()


def resolve_v5_agent_type(model_key, remote_agent_models=None):
    """Resolve v5 agent_type dynamically from runtime cache -> live catalog -> built-in defaults."""
    key = str(model_key or "").strip()
    with _V5_AGENT_TYPE_LOCK:
        cached = _V5_AGENT_TYPE_CACHE.get(key)
    if cached:
        return cached
    if remote_agent_models is not None and key in remote_agent_models:
        return "solo_agent_remote"
    if key in _V5_REMOTE_AGENT_MODELS:
        return "solo_agent_remote"
    return "solo_agent_lite"


def _remember_v5_agent_type(model_key, agent_type):
    key = str(model_key or "").strip()
    if key and agent_type in ("solo_agent_lite", "solo_agent_remote"):
        with _V5_AGENT_TYPE_LOCK:
            _V5_AGENT_TYPE_CACHE[key] = agent_type


_HISTORICAL_IMAGE_TEXT = "[历史图片未重新附上]"
_IMAGE_LABEL_PLACEHOLDER = "[image]"


def _part_image_url_of(part):
    if not isinstance(part, dict):
        return None
    img = part.get("image_url")
    if isinstance(img, dict) and isinstance(img.get("url"), str):
        return img["url"]
    if isinstance(img, str):
        return img
    if str(part.get("type") or "").strip().lower() in ("image_url", "input_image", "image") or "image_url" in part:
        for key in ("url", "image"):
            val = part.get(key)
            if isinstance(val, str) and val:
                return val
    return None


def _active_image_turn_range(messages):
    """Indices [start, len(messages)) whose images belong to the active turn.

    Trailing contiguous user messages plus trailing tool results (e.g. Claude
    Code Read tool returning a screenshot) count as the active turn. Older
    turns' images are text placeholders and are never re-uploaded.
    """
    msgs = [m for m in (messages or []) if isinstance(m, dict)]
    # Map back to original indices
    idxs = [i for i, m in enumerate(messages or []) if isinstance(m, dict)]
    if not idxs:
        return len(messages or []), len(messages or []), msgs
    j = len(idxs) - 1
    last_role = str(idxs and (messages[idxs[j]] or {}).get("role") or "").strip().lower()
    if last_role in ("system", "developer"):
        while j >= 0 and str((messages[idxs[j]] or {}).get("role") or "").strip().lower() in ("system", "developer"):
            j -= 1
    if j < 0:
        return len(messages), len(messages), []
    last_role = str((messages[idxs[j]] or {}).get("role") or "").strip().lower()
    start_j = j
    while start_j >= 0:
        r = str((messages[idxs[start_j]] or {}).get("role") or "").strip().lower()
        if r in ("user", "tool"):
            start_j -= 1
        else:
            break
    start_pos = start_j + 1
    if start_pos > j:
        return len(messages), len(messages), []
    return idxs[start_pos], idxs[j] + 1, [messages[k] for k in idxs[start_pos:j + 1]]


def _collect_and_upload_current_images(account, payload, uploader=None):
    """Upload active-turn inline images once and return {msg_index: [(part_idx, image_id), ...]}.

    Reuses trae_agent_v3's official 3-step upload pipeline and (uid, sha256)
    cache so retries never re-upload the same image. Non-inline URLs raise
    AgentV3ImageError (never silently dropped).
    """
    messages = payload.get("messages") if isinstance(payload, dict) else None
    if not isinstance(messages, list):
        return {}
    start, end, _slice = _active_image_turn_range(messages)
    if start >= end:
        return {}
    targets = []
    for mi in range(start, end):
        m = messages[mi]
        content = m.get("content") if isinstance(m, dict) else None
        if not isinstance(content, list):
            continue
        for pi, part in enumerate(content):
            url = _part_image_url_of(part)
            if url:
                targets.append((mi, pi, url))
    if not targets:
        return {}
    import trae_agent_v3 as _a3

    def _default_upload(data, mime):
        return _a3.upload_image(account, data, mime)

    up = uploader or _default_upload
    out = {}
    for mi, pi, url in targets:
        clean_url = url
        if isinstance(clean_url, str) and clean_url.startswith("data:image/") and ";base64" not in clean_url.split(",", 1)[0].lower():
            raise _a3.AgentV3ImageError("image data URL must be base64 encoded")
        data, mime, _ext = _a3.parse_inline_image(clean_url)
        iid = up(data, mime)
        if not isinstance(iid, str) or not iid.strip():
            raise RuntimeError("v5 image upload returned an empty image_id")
        out.setdefault(mi, {})[pi] = iid.strip()
    return out


def _format_msg_with_images(msg, image_map=None, label_prefix="Image"):
    """Render message text with [Image #k] markers for uploaded current images."""
    content = msg.get("content") if isinstance(msg, dict) else None
    if not isinstance(content, list):
        return _extract_text_content(content)
    parts = []
    image_map = image_map or {}
    counter = 0
    for pi, part in enumerate(content):
        url = _part_image_url_of(part)
        if url is not None:
            counter += 1
            if pi in image_map:
                parts.append("[%s #%d]" % (label_prefix, counter))
            else:
                parts.append(_HISTORICAL_IMAGE_TEXT)
            continue
        txt = _extract_text_content([part]) if isinstance(part, dict) else str(part or "")
        if txt:
            parts.append(txt)
    return "\n".join(parts)


def _append_image_parts(umsg_obj, image_map):
    """Append {"type":"image","image_id":...} entries in part order to user_message.

    Accepts either {part_index: image_id} (single message) or an ordered list
    of image_ids (several messages in the active turn).
    """
    if not image_map:
        return umsg_obj
    ids = [image_map[k] for k in sorted(image_map)] if isinstance(image_map, dict) else list(image_map)
    for image_id in ids:
        umsg_obj["messages"].append({"type": "image", "image_id": image_id})
    return umsg_obj


def _extract_text_content(content):
    """Extract plain text from string or OpenAI multimodal content list."""
    if isinstance(content, str):
        return content
    if isinstance(content, list):
        parts = []
        for item in content:
            if isinstance(item, str):
                parts.append(item)
            elif isinstance(item, dict):
                t = item.get("text")
                if isinstance(t, str) and t:
                    parts.append(t)
                elif item.get("type") in ("input_text", "output_text") and isinstance(item.get("text"), str):
                    parts.append(item["text"])
                elif str(item.get("type") or "").strip().lower() in ("image_url", "input_image", "image") or "image_url" in item:
                    parts.append("[image attached]")
        return "\n".join(parts)
    if content is None:
        return ""
    return str(content)


def _message_has_inline_images(msg):
    if not isinstance(msg, dict):
        return False
    content = msg.get("content")
    if not isinstance(content, list):
        return False
    for part in content:
        if not isinstance(part, dict):
            continue
        ptype = str(part.get("type") or "").strip().lower()
        if ptype in ("image_url", "input_image", "image"):
            return True
        if "image_url" in part:
            return True
    return False


def payload_has_inline_images(payload):
    """Return True if any message in payload carries inline image parts."""
    if not isinstance(payload, dict):
        return False
    for msg in payload.get("messages") or []:
        if _message_has_inline_images(msg):
            return True
    return False


def payload_has_active_turn_images(payload):
    """Return True only if the active (latest) turn carries inline image parts.

    Historical screenshots from earlier turns must NOT permanently evict a long
    Codex thread off v5/generate onto legacy v3/llm_utils_chat (which produces
    blank project names and '—' models in Trae CN billing details).
    """
    if not isinstance(payload, dict):
        return False
    msgs = [m for m in (payload.get("messages") or []) if isinstance(m, dict)]
    if not msgs:
        return False
    # Ignore trailing system/developer notices (e.g. Codex <image_resize_notice>)
    idx = len(msgs) - 1
    while idx >= 0 and str(msgs[idx].get("role") or "").strip().lower() in ("system", "developer"):
        idx -= 1
    if idx < 0:
        return False
    last_role = str(msgs[idx].get("role") or "").strip().lower()
    if last_role == "tool":
        while idx >= 0:
            role = str(msgs[idx].get("role") or "").strip().lower()
            if role == "tool":
                if _message_has_inline_images(msgs[idx]):
                    return True
                idx -= 1
            elif role in ("system", "developer"):
                idx -= 1
            else:
                break
        return False
    return _message_has_inline_images(msgs[idx])


def _deterministic_oid(seed):
    """Generate a deterministic 24-hex Mongo ObjectId-like conversation_id."""
    return hashlib.sha256(str(seed).encode("utf-8")).hexdigest()[:24]


def _normalize_session_key(session_key):
    if session_key is None:
        return ""
    if isinstance(session_key, (tuple, list)):
        return "|".join(str(x) for x in session_key if x is not None)
    return str(session_key).strip()


def _sanitize_tool_name(orig_name, used_safe):
    """Map arbitrary OpenAI/Codex tool name to a safe MCP tool identifier."""
    base = _SAFE_NAME_RE.sub("_", str(orig_name or "tool")).strip("_") or "tool"
    if len(base) > 48:
        h = hashlib.sha1(str(orig_name).encode("utf-8")).hexdigest()[:6]
        base = base[:41] + "_" + h
    cand = base
    n = 2
    while cand in used_safe:
        cand = "%s_%d" % (base[:44], n)
        n += 1
    used_safe.add(cand)
    return cand


def build_mcp_capabilities(tools):
    """Convert OpenAI/Responses tool definitions into v5 capabilities + bijective maps.

    Returns (capabilities_dict, orig_to_full, full_to_orig).
    """
    if not tools or not isinstance(tools, list):
        return None, {}, {}
    orig_to_full = {}
    full_to_orig = {}
    used_safe = set()
    mcp_tool_defs = []
    tool_names = []
    avail_list = []

    for item in tools:
        if not isinstance(item, dict):
            continue
        fn = item.get("function") if isinstance(item.get("function"), dict) else item
        orig_name = str(fn.get("name") or "").strip()
        if not orig_name or orig_name in orig_to_full:
            continue
        safe = _sanitize_tool_name(orig_name, used_safe)
        full_label = V5_MCP_PREFIX + safe
        orig_to_full[orig_name] = full_label
        full_to_orig[full_label] = orig_name
        # Also map bare safe name in case model omits prefix
        full_to_orig.setdefault(safe, orig_name)

        desc = str(fn.get("description") or "").strip()
        params = fn.get("parameters")
        if not isinstance(params, dict):
            params = {"type": "object", "properties": {}}
        try:
            schema_str = json.dumps(params, ensure_ascii=False)
        except Exception:
            schema_str = '{"type":"object","properties":{}}'

        mcp_tool_defs.append({
            "name": safe,
            "label": safe,
            "full_label": full_label,
            "description": desc,
            "input_schema": schema_str,
        })
        tool_names.append(safe)
        avail_list.append(full_label)

    if not mcp_tool_defs:
        return None, {}, {}

    caps = {
        "available_tool_list": avail_list,
        "mcp_tool_names": {V5_MCP_SERVER_NAME: tool_names},
        "mcp_tools": [{
            "server_name": V5_MCP_SERVER_NAME,
            "server_label": V5_MCP_SERVER_NAME,
            "defer_loading": False,
            "tools": mcp_tool_defs,
        }],
    }
    return caps, orig_to_full, full_to_orig


def restore_tool_name(name, full_to_orig):
    """Restore an upstream MCP tool name back to the original OpenAI/Codex name."""
    raw = str(name or "").strip()
    if not raw:
        return ""
    if isinstance(full_to_orig, dict):
        if raw in full_to_orig:
            return full_to_orig[raw]
        stripped = raw.removeprefix(V5_MCP_PREFIX)
        if stripped in full_to_orig:
            return full_to_orig[stripped]
    return raw.removeprefix(V5_MCP_PREFIX) if raw.startswith(V5_MCP_PREFIX) else raw


_DEFERRED_TOOL_LOADER_NAMES = frozenset(("ToolSearch", "DeferExecuteTool"))


def _unwrap_run_mcp_tool_call(mapped_name, norm_args, full_to_orig):
    """Unwrap Trae CN's `run_mcp` envelope into (orig_tool_name, json_args_str).

    Some solo_agent_remote models (e.g. deepseek-v4.1-flash-1214, qwen3.8-flash)
    emit tool_name='run_mcp' with {"server_name":"codex","tool_name":"...","args":{...}}
    on /api/agent/v3/create_agent_task instead of direct mcp_codex_* names.
    Returns None when the call is not a valid envelope targeting a declared tool.
    """
    raw_name = str(mapped_name or "").strip()
    if raw_name != "run_mcp" or not isinstance(full_to_orig, dict) or not full_to_orig:
        return None
    if "run_mcp" in full_to_orig or "run_mcp" in full_to_orig.values():
        return None
    env = parse_tool_args_dict(norm_args)
    if not isinstance(env, dict):
        return None
    inner_name = str(env.get("tool_name") or "").strip()
    if not inner_name:
        return None
    server_name = str(env.get("server_name") or "").strip()
    known_inner = (
        inner_name in full_to_orig
        or (V5_MCP_PREFIX + inner_name) in full_to_orig
    )
    if server_name and server_name != V5_MCP_SERVER_NAME and not known_inner:
        return None
    orig_name = restore_tool_name(inner_name, full_to_orig)
    if not known_inner and orig_name not in full_to_orig.values():
        return None
    if "args" in env:
        inner_args = env.get("args")
    elif "arguments" in env:
        inner_args = env.get("arguments")
    else:
        inner_args = None
    if inner_args is None:
        return orig_name, "{}"
    if isinstance(inner_args, dict):
        return orig_name, json.dumps(inner_args, ensure_ascii=False)
    if isinstance(inner_args, str):
        try:
            return orig_name, _normalize_tool_args(inner_args, "")
        except ValueError:
            return None
    return None


def _slot_is_declared_or_run_mcp(slot, full_to_orig):
    """Return True if a streamed tool slot targets a declared caller tool (directly or via run_mcp)."""
    if not isinstance(full_to_orig, dict) or not full_to_orig:
        return True
    mapped = str(slot.get("mapped_name") or "").strip()
    name = str(slot.get("name") or "").strip()
    if mapped in full_to_orig or name in full_to_orig.values():
        return True
    if mapped == "run_mcp":
        try:
            norm = _normalize_tool_args(slot.get("args"), slot.get("last_chunk"))
        except ValueError:
            return False
        return _unwrap_run_mcp_tool_call(mapped, norm, full_to_orig) is not None
    return False


def _only_deferred_tool_loaders(tool_slots, full_to_orig):
    """Return True if every streamed slot is an undeclared ToolSearch/DeferExecuteTool loader."""
    if not tool_slots or not isinstance(full_to_orig, dict) or not full_to_orig:
        return False
    for slot in tool_slots.values():
        mapped = str(slot.get("mapped_name") or "").strip()
        name = str(slot.get("name") or "").strip()
        if mapped in full_to_orig or name in full_to_orig.values():
            return False
        if mapped not in _DEFERRED_TOOL_LOADER_NAMES and name not in _DEFERRED_TOOL_LOADER_NAMES:
            return False
    return True


def _split_system_and_turns(messages):
    """Separate system/developer prompts from conversation turns."""
    sys_parts = []
    turns = []
    for msg in messages or []:
        if not isinstance(msg, dict):
            continue
        role = str(msg.get("role") or "").strip().lower()
        if role in ("system", "developer"):
            txt = _extract_text_content(msg.get("content")).strip()
            if txt:
                sys_parts.append(txt)
        else:
            turns.append(msg)
    return "\n\n".join(sys_parts), turns


_EFFORT_CANONICAL = {
    "none": "none", "off": "none", "disabled": "none", "minimal": "light",
    "light": "light", "low": "light",
    "medium": "medium", "med": "medium", "balanced": "medium",
    "high": "high",
    "xhigh": "extra_high", "extra_high": "extra_high", "ultra": "extra_high", "max": "extra_high",
}


def v3_max_mode_enabled():
    """Whether to enable Trae CN Max context mode (mode_type=2 -> __max) for models that support it."""
    raw = str(os.environ.get("TRAE_V3_MAX_MODE") or "1").strip().lower()
    return raw not in ("0", "false", "no", "off")


def v3_context_max_chars(use_max_mode=False):
    """Prefix-stable epoch ceiling for v3/create_agent_task (~52KB standard, ~120KB in Max mode;
    rebases to ~45% only when exceeded so ~90% of turns strictly append and hit commercial KV-cache)."""
    default_val = 120000 if (use_max_mode and v3_max_mode_enabled()) else 52000
    raw = str(os.environ.get("TRAE_V3_CONTEXT_MAX_CHARS") or "").strip()
    if not raw:
        return default_val
    try:
        val = int(raw)
        return max(16000, min(val, 400000))
    except (TypeError, ValueError):
        return default_val


_V3_EPOCH_LOCK = threading.Lock()
_V3_EPOCH_ANCHORS = OrderedDict()  # cache_key -> anchor_turn_idx
_V3_SESSION_GROUPS = OrderedDict()  # cache_key -> [session_id, used_count]


def _v3_session_group_max_turns():
    raw = str(os.environ.get("TRAE_V3_SESSION_GROUP_MAX_TURNS") or "").strip()
    try:
        v = int(raw) if raw else 3
        return max(1, min(3, v))
    except Exception:
        return 3


def _alloc_v3_session_id(cache_key, force_fresh=False):
    """Allocate a session_id for v3/create_agent_task.

    Trae CN's billing table groups child commands under one parent [+] project row
    by session_id, and empirically accepts up to 3 stateless create_agent_task turns
    per session_id before raising 4000105 (missing history count exceeded) on turn 4.
    Grouping 3 turns per session_id cuts visible billing rows by 3x with zero 4000105.
    Returns (session_id, slot_index_1_based).
    """
    override_cid = str(os.environ.get("TRAE_V5_CONVERSATION_ID") or "").strip()
    if override_cid:
        return override_cid, 1
    if not cache_key:
        return uuid.uuid4().hex[:24], 1
    max_turns = _v3_session_group_max_turns()
    with _V3_EPOCH_LOCK:
        entry = _V3_SESSION_GROUPS.get(cache_key)
        if not force_fresh and entry is not None and entry[1] < max_turns:
            entry[1] += 1
            _V3_SESSION_GROUPS.move_to_end(cache_key)
            return entry[0], entry[1]
        sid = uuid.uuid4().hex[:24]
        _V3_SESSION_GROUPS[cache_key] = [sid, 1]
        _V3_SESSION_GROUPS.move_to_end(cache_key)
        while len(_V3_SESSION_GROUPS) > 512:
            _V3_SESSION_GROUPS.popitem(last=False)
        return sid, 1


def _try_reuse_v3_session_id(cache_key, expected_sid):
    """Attempt to consume 1 slot on expected_sid for native user_followup without exceeding max_turns."""
    override_cid = str(os.environ.get("TRAE_V5_CONVERSATION_ID") or "").strip()
    if override_cid:
        return True
    if not cache_key or not expected_sid:
        return False
    max_turns = _v3_session_group_max_turns()
    with _V3_EPOCH_LOCK:
        entry = _V3_SESSION_GROUPS.get(cache_key)
        if entry is not None and entry[0] == expected_sid:
            if entry[1] < max_turns:
                entry[1] += 1
                _V3_SESSION_GROUPS.move_to_end(cache_key)
                return True
            return False
        # State came from before group tracking or external seed: allow 1 more turn up to max_turns
        if max_turns >= 2:
            _V3_SESSION_GROUPS[cache_key] = [expected_sid, 2]
            _V3_SESSION_GROUPS.move_to_end(cache_key)
            return True
        return False


def _invalidate_v3_session_group(cache_key):
    if not cache_key:
        return
    with _V3_EPOCH_LOCK:
        _V3_SESSION_GROUPS.pop(cache_key, None)


def reset_v3_session_groups():
    with _V3_EPOCH_LOCK:
        _V3_SESSION_GROUPS.clear()


def _get_v3_epoch_anchor(cache_key):
    if not cache_key:
        return 0
    with _V3_EPOCH_LOCK:
        val = _V3_EPOCH_ANCHORS.get(cache_key, 0)
        if cache_key in _V3_EPOCH_ANCHORS:
            _V3_EPOCH_ANCHORS.move_to_end(cache_key)
        return val


def _set_v3_epoch_anchor(cache_key, idx):
    if not cache_key:
        return
    with _V3_EPOCH_LOCK:
        _V3_EPOCH_ANCHORS[cache_key] = max(0, int(idx))
        _V3_EPOCH_ANCHORS.move_to_end(cache_key)
        while len(_V3_EPOCH_ANCHORS) > 512:
            _V3_EPOCH_ANCHORS.popitem(last=False)


def _format_single_turn_stable(msg, tool_cap=8000, arg_cap=6000):
    """Deterministically format one turn (never varies with total_turns -> KV-cache prefix stable)."""
    parts = []
    role = str(msg.get("role") or "user").strip().lower()
    if role == "assistant":
        txt = _extract_text_content(msg.get("content")).strip()
        if txt:
            if len(txt) > tool_cap:
                txt = txt[:tool_cap] + "\n...(assistant text truncated)..."
            parts.append("Assistant: " + txt)
        for tc in (msg.get("tool_calls") or []):
            if not isinstance(tc, dict):
                continue
            fn = tc.get("function") if isinstance(tc.get("function"), dict) else {}
            tc_name = fn.get("name") or tc.get("name") or "tool"
            tc_args_str = str(fn.get("arguments") or "{}")
            if len(tc_args_str) > arg_cap:
                tc_args_str = (
                    tc_args_str[:arg_cap]
                    + "\n...[arguments abbreviated in transcript (%d/%d chars shown); full command was already sent and executed — rely on Tool() exit code/output below, do NOT assume it was truncated]..."
                    % (arg_cap, len(tc_args_str))
                )
            parts.append("Assistant [tool_call %s(%s)]: %s" % (tc_name, tc.get("id") or "", tc_args_str))
    elif role == "tool":
        tc_id = msg.get("tool_call_id") or ""
        txt = _extract_text_content(msg.get("content")).strip()
        if len(txt) > tool_cap:
            txt = txt[:tool_cap] + "\n...(tool output truncated)..."
        parts.append("Tool(%s): %s" % (tc_id, txt))
    else:
        txt = _extract_text_content(msg.get("content")).strip()
        if txt:
            if len(txt) > tool_cap:
                txt = txt[:tool_cap] + "\n...(user text truncated)..."
            parts.append("User: " + txt)
    return "\n\n".join(parts)


def _format_history_epoch(turns, cache_key="", max_chars=52000, tool_cap=8000):
    """Append-only epoch-anchored history formatter for maximum Trae CN commercial KV-cache hits.

    Within an epoch (until total length exceeds max_chars), earlier turns are NEVER mutated or
    dropped — each new turn strictly appends to the tail so the prompt prefix stays byte-for-byte
    identical across turns (~95-99% cache_read_token hit rate -> ~10-17x lower credit cost).
    Only when max_chars is exceeded does the anchor jump forward once to ~45% of max_chars.
    """
    if not turns:
        return ""
    formatted = [_format_single_turn_stable(m, tool_cap=tool_cap) for m in turns]
    real_users = []
    fallback_user_line = ""
    for idx, m in enumerate(turns):
        if str(m.get("role") or "").strip().lower() == "user" and formatted[idx]:
            raw_txt = _extract_text_content(m.get("content")).strip()
            if not fallback_user_line:
                fallback_user_line = formatted[idx][:3000]
            if raw_txt and not _is_system_boilerplate_user_text(raw_txt):
                real_users.append((idx, formatted[idx], raw_txt))

    def _pinned_user_block(start_idx):
        if real_users:
            prior_real = [(i, txt, raw) for i, txt, raw in real_users if i < start_idx]
            if not prior_real:
                return ""
            parts = [prior_real[0][1][:2000]]
            if len(prior_real) > 1:
                candidates = prior_real[1:]
                substantive = [
                    item for item in candidates
                    if not _is_trivial_followup_user_text(item[2])
                ]
                chosen = substantive[-3:] if substantive else candidates[-2:]
                for _, txt, _ in chosen:
                    parts.append(txt[:1500])
            return "\n\n".join(parts)
        return fallback_user_line

    anchor = _get_v3_epoch_anchor(cache_key)
    if anchor < 0 or anchor >= len(turns):
        anchor = 0

    def _assemble(start_idx):
        body_parts = [s for s in formatted[start_idx:] if s]
        body = "\n\n".join(body_parts)
        if start_idx > 0:
            pinned = _pinned_user_block(start_idx)
            if pinned:
                return pinned + "\n\n...(earlier history compacted)...\n\n" + body
        return body

    result = _assemble(anchor)
    if len(result) > max_chars:
        target = max(8000, int(max_chars * 0.45))
        pinned_est = len(_pinned_user_block(len(turns)))
        # Jump anchor forward so remaining tail fits within target (leaving ~55% append-only runway)
        new_anchor = len(turns) - 1
        acc = len(formatted[new_anchor])
        while new_anchor > 0:
            prev_len = len(formatted[new_anchor - 1]) + 2
            if acc + prev_len + pinned_est + 60 > target:
                break
            new_anchor -= 1
            acc += prev_len
        anchor = new_anchor
        _set_v3_epoch_anchor(cache_key, anchor)
        result = _assemble(anchor)
        if len(result) > max_chars:
            pinned_final = _pinned_user_block(anchor) if anchor > 0 else _pinned_user_block(len(turns))
            if pinned_final and max_chars > len(pinned_final) + 1000:
                tail_budget = max_chars - len(pinned_final) - 80
                result = pinned_final + "\n\n...(earlier history compacted)...\n\n" + result[-tail_budget:]
            else:
                result = result[-max_chars:]
    else:
        _set_v3_epoch_anchor(cache_key, anchor)
    return result


def extract_normalized_effort(payload):
    """Extract and normalize Codex/OpenAI reasoning effort for Trae CN Agent requests."""
    if not isinstance(payload, dict):
        return ""
    raw = payload.get("reasoning_effort")
    if not raw and isinstance(payload.get("reasoning"), dict):
        raw = payload["reasoning"].get("effort")
    if not raw and isinstance(payload.get("thinking"), dict):
        raw = payload["thinking"].get("effort") or payload["thinking"].get("level")
    s = str(raw or "").strip().lower()
    if not s:
        return ""
    return _EFFORT_CANONICAL.get(s, s)


_CONTENT_POLICY_TOKENS = (
    "input_sensitive_content",
    "output_sensitive_content",
    "sensitive_content",
    "input sensitive content",
    "output sensitive content",
    "sensitive content",
    "sensitivecontent",
    "content_filter",
    "contentfilter",
    "content_policy_rejected",
    "datainspectionfailed",
    "inappropriate content",
    "input text data may contain",
)

_CONTENT_POLICY_CODES = (979,)


def is_content_policy_code(code):
    """Return True when an exact Trae business error code indicates content-safety rejection."""
    if isinstance(code, bool):
        return False
    try:
        return int(code) in _CONTENT_POLICY_CODES
    except (TypeError, ValueError):
        return False


def _extract_error_code(obj):
    """Return effective error code from an SSE/JSON error payload without masking nested 979."""
    if not isinstance(obj, dict):
        return None
    code = obj.get("code")
    err = obj.get("error")
    if isinstance(err, dict):
        inner = err.get("code")
        if (code in (None, "", 0, "0") or isinstance(code, bool)) and inner not in (None, "", 0, "0"):
            return inner
        if is_content_policy_code(inner):
            return inner
    return code


def is_content_policy_error(text):
    """Return True when upstream error text/code indicates deterministic content-safety rejection."""
    low = str(text or "").lower()
    if not low:
        return False
    return any(tok in low for tok in _CONTENT_POLICY_TOKENS)


def is_content_policy_http_body(raw, max_bytes=65536):
    """Return True when an HTTP error body matches content-policy text or exact JSON code 979."""
    if raw is None:
        return False
    if isinstance(raw, (bytes, bytearray)):
        raw_bytes = bytes(raw)
        probe = raw_bytes[:2048].decode("utf-8", "replace")
    else:
        probe = str(raw)[:2048]
        raw_bytes = str(raw).encode("utf-8", "replace")
    if is_content_policy_error(probe):
        return True
    if len(raw_bytes) <= max_bytes:
        try:
            obj = json.loads(raw_bytes.decode("utf-8-sig", "replace"))
        except Exception:
            return False
        if isinstance(obj, dict):
            if is_content_policy_code(_extract_error_code(obj)):
                return True
            err = obj.get("error")
            if isinstance(err, dict) and is_content_policy_code(err.get("code")):
                return True
    return False


def _peek_http_error_body(exc, max_bytes=65536):
    """Read and cache an HTTPError body once so downstream callers can still inspect it."""
    cached = getattr(exc, "_trae_raw_body", None)
    if cached is not None:
        return cached
    raw = b""
    try:
        raw = exc.read(max_bytes + 1)
    except Exception:
        raw = b""
    try:
        exc._trae_raw_body = raw
    except Exception:
        pass
    return raw


def format_upstream_error_message(obj, default_msg="upstream error"):
    """Format an upstream Trae SSE error dict, enriching empty 4031 quota messages from extra JSON."""
    if not isinstance(obj, dict):
        return str(obj or default_msg)
    code = obj.get("code")
    msg = str(obj.get("message") or obj.get("msg") or "").strip()
    err_obj = obj.get("error")
    err_tag = ""
    if isinstance(err_obj, dict):
        err_tag = str(err_obj.get("code") or err_obj.get("type") or "").strip()
        if not msg:
            msg = str(err_obj.get("message") or err_obj.get("msg") or "").strip()
    elif isinstance(err_obj, str):
        err_tag = err_obj.strip()
    if not err_tag and obj.get("type"):
        err_tag = str(obj.get("type") or "").strip()
    if not msg and str(code) == "4031":
        extra_info = {}
        raw_extra = obj.get("extra")
        if isinstance(raw_extra, str) and raw_extra.strip():
            try:
                extra_info = json.loads(raw_extra)
            except Exception:
                extra_info = {}
        elif isinstance(raw_extra, dict):
            extra_info = raw_extra
        rule = str(extra_info.get("hit_rule") or "day").strip()
        act_id = str(extra_info.get("activity_id") or "").strip()
        reset_hint = ""
        nf = extra_info.get("next_flash")
        if isinstance(nf, (int, float)) and nf > 1_000_000_000:
            try:
                ts = nf / 1000.0 if nf > 10_000_000_000 else float(nf)
                reset_hint = "，预计 %s 重置" % time.strftime("%Y-%m-%d %H:%M", time.localtime(ts))
            except Exception:
                pass
        act_hint = ("，活动: %s" % act_id) if act_id else ""
        msg = "当前模型免费活动额度已达上限（规则: %s%s%s），请切换其他模型或稍后重试" % (rule, act_hint, reset_hint)
    if not msg:
        msg = err_tag or str(err_obj or default_msg)
    elif err_tag and err_tag.lower() not in msg.lower():
        msg = "%s: %s" % (err_tag, msg)
    return msg


_BOILERPLATE_USER_PREFIXES = (
    "<environment_context",
    "<permissions instructions",
    "<collaboration_mode",
    "<instructions>",
    "<user_instructions>",
    "<system-reminder>",
    "# agents.md instructions for ",
)


def _is_system_boilerplate_user_text(txt):
    low = str(txt or "").lstrip().lower()
    return any(low.startswith(p) for p in _BOILERPLATE_USER_PREFIXES)


_TRIVIAL_FOLLOWUP_USER_TEXTS = frozenset((
    "继续", "继续吧", "继续做", "继续执行", "接着", "接着做", "往下", "下一步",
    "continue", "go on", "proceed", "next", "keep going", "carry on",
    "ok", "okay", "yes", "yep", "sure", "好的", "好", "嗯", "行", "可以", "收到", "没问题",
))


def _is_trivial_followup_user_text(txt):
    norm = str(txt or "").strip().strip("。！？!?.…~，,;:；： ").lower()
    return (not norm) or (norm in _TRIVIAL_FOLLOWUP_USER_TEXTS)


def _first_user_preview(turns, max_chars=240):
    """Extract the real root user task/goal preview for billing display & context anchoring,
    skipping Codex/CLI system-injected boilerplate (<environment_context>, AGENTS.md, etc.)."""
    fallback = ""
    for msg in turns or []:
        if not isinstance(msg, dict):
            continue
        if str(msg.get("role") or "").strip().lower() == "user":
            txt = _extract_text_content(msg.get("content")).strip()
            if not txt:
                continue
            one_line = " ".join(txt.split())
            if not fallback:
                fallback = one_line[:max_chars]
            if not _is_system_boilerplate_user_text(txt):
                return one_line[:max_chars]
    return fallback


def _latest_command_preview(turns, max_chars=120):
    """Extract a concise child-row command/step preview for Turn 2..3 under a grouped project."""
    if not turns:
        return ""
    last_role = str(turns[-1].get("role") or "").strip().lower()
    if last_role == "user":
        for msg in reversed(turns):
            if isinstance(msg, dict) and str(msg.get("role") or "").strip().lower() == "user":
                txt = _extract_text_content(msg.get("content")).strip()
                if txt and not _is_system_boilerplate_user_text(txt):
                    return " ".join(txt.split())[:max_chars]
        return _first_user_preview(turns, max_chars=max_chars)
    for msg in reversed(turns):
        if not isinstance(msg, dict):
            continue
        if str(msg.get("role") or "").strip().lower() == "assistant":
            tcs = msg.get("tool_calls") or []
            if tcs:
                tc = tcs[-1] if isinstance(tcs[-1], dict) else {}
                fn = tc.get("function") if isinstance(tc.get("function"), dict) else {}
                tc_name = str(fn.get("name") or tc.get("name") or "tool").strip()
                raw_args = str(fn.get("arguments") or "").strip()
                cmd_text = ""
                try:
                    parsed = json.loads(raw_args) if raw_args else {}
                    if isinstance(parsed, dict):
                        for k in ("cmd", "command", "path", "file_path", "query", "pattern"):
                            v = parsed.get(k)
                            if isinstance(v, str) and v.strip():
                                cmd_text = " ".join(v.strip().split())
                                break
                except Exception:
                    pass
                if cmd_text:
                    return cmd_text[:max_chars]
                return ("%s %s" % (tc_name, " ".join(raw_args.split()))).strip()[:max_chars]
            txt = _extract_text_content(msg.get("content")).strip()
            if txt:
                return " ".join(txt.split())[:max_chars]
            break
    return _first_user_preview(turns, max_chars=max_chars)


def _format_history_bootstrap(turns, max_chars=60000, recent_tool_max=16000, recent_window=12):
    """Compress prior turns into a concise transcript block for stateless recovery.

    Always preserves the root user goal at the top when truncating long threads,
    and retains full recent tool outputs (up to recent_tool_max chars) for the
    active working window so the model does not re-read the same files in a loop.
    """
    lines = []
    first_user_line = ""
    total_turns = len(turns)
    recent_start = max(0, total_turns - max(1, int(recent_window)))
    for idx, msg in enumerate(turns):
        is_recent = idx >= recent_start
        role = str(msg.get("role") or "user").strip().lower()
        if role == "assistant":
            txt = _extract_text_content(msg.get("content")).strip()
            tcs = msg.get("tool_calls") or []
            if txt:
                lines.append("Assistant: " + txt)
            for tc in tcs:
                if not isinstance(tc, dict):
                    continue
                fn = tc.get("function") if isinstance(tc.get("function"), dict) else {}
                tc_name = fn.get("name") or tc.get("name") or "tool"
                tc_args = fn.get("arguments") or "{}"
                arg_cap = 2400 if is_recent else 600
                lines.append("Assistant [tool_call %s(%s)]: %s" % (tc_name, tc.get("id") or "", str(tc_args)[:arg_cap]))
        elif role == "tool":
            tc_id = msg.get("tool_call_id") or ""
            txt = _extract_text_content(msg.get("content")).strip()
            out_cap = recent_tool_max if is_recent else 1500
            if len(txt) > out_cap:
                txt = txt[:out_cap] + "\n...(tool output truncated)..."
            lines.append("Tool(%s): %s" % (tc_id, txt))
        else:
            txt = _extract_text_content(msg.get("content")).strip()
            if txt:
                u_line = "User: " + txt
                if not first_user_line:
                    first_user_line = u_line[:3000]
                lines.append(u_line)
    joined = "\n\n".join(lines)
    if len(joined) > max_chars:
        if first_user_line and max_chars > 4000:
            tail_budget = max_chars - len(first_user_line) - 80
            joined = first_user_line + "\n\n...(earlier middle history truncated)...\n\n" + joined[-tail_budget:]
        else:
            joined = "...(earlier history truncated)...\n\n" + joined[-max_chars:]
    return joined


class V5SessionState:
    """Cached server-side state for one v5/generate conversation."""

    __slots__ = (
        "key", "conversation_id", "context_id", "history_id_list",
        "user_message_id", "agent_run_id", "pending_tool_calls",
        "orig_to_full", "full_to_orig", "turn_count", "updated_at", "emu_tools",
    )

    def __init__(self, key, conversation_id):
        self.key = key
        self.conversation_id = conversation_id
        self.context_id = ""
        self.history_id_list = []
        self.user_message_id = ""
        self.agent_run_id = ""
        self.pending_tool_calls = {}  # tool_call_id -> mapped_full_label
        self.orig_to_full = {}
        self.full_to_orig = {}
        self.turn_count = 0
        self.updated_at = time.time()
        self.emu_tools = False  # text-protocol tool calls instead of mounted MCP tools


class V5SessionStore:
    """Thread-safe LRU store for v5/generate sessions with tool_call_id lookup."""

    def __init__(self, max_entries=256, ttl_sec=7200):
        self._lock = threading.Lock()
        self._max = max_entries
        self._ttl = ttl_sec
        self._by_key = OrderedDict()
        self._by_tcid = {}  # tool_call_id -> state.key

    def _evict_locked(self, now):
        expired = [k for k, st in self._by_key.items() if now - st.updated_at > self._ttl]
        for k in expired:
            self._remove_key_locked(k)
        while len(self._by_key) > self._max:
            old_k, _ = self._by_key.popitem(last=False)
            self._clean_tcids_for_key_locked(old_k)

    def _clean_tcids_for_key_locked(self, key):
        stale = [tid for tid, k in self._by_tcid.items() if k == key]
        for tid in stale:
            self._by_tcid.pop(tid, None)

    def _remove_key_locked(self, key):
        self._by_key.pop(key, None)
        self._clean_tcids_for_key_locked(key)

    def get(self, key):
        if not key:
            return None
        now = time.time()
        with self._lock:
            self._evict_locked(now)
            st = self._by_key.get(key)
            if st is not None:
                self._by_key.move_to_end(key)
            return st

    def find_by_tool_call_ids(self, tcids):
        if not tcids:
            return None
        now = time.time()
        with self._lock:
            self._evict_locked(now)
            for tid in tcids:
                k = self._by_tcid.get(tid)
                if k and k in self._by_key:
                    st = self._by_key[k]
                    self._by_key.move_to_end(k)
                    return st
            return None

    def put(self, state):
        now = time.time()
        state.updated_at = now
        with self._lock:
            self._by_key[state.key] = state
            self._by_key.move_to_end(state.key)
            for tid in state.pending_tool_calls:
                self._by_tcid[tid] = state.key
            self._evict_locked(now)

    def invalidate(self, state_or_key):
        key = getattr(state_or_key, "key", state_or_key)
        if not key:
            return
        with self._lock:
            self._remove_key_locked(key)

    def clear(self):
        with self._lock:
            self._by_key.clear()
            self._by_tcid.clear()


SESSION_STORE = V5SessionStore()


def invalidate_v5_session(account, model_key, session_key=None, payload=None, store=None):
    """Invalidate cached v5 session state when an intermediate turn bypassed v5/generate."""
    used_store = store if store is not None else SESSION_STORE
    uid = str(getattr(account, "uid", "") or "anon").strip()
    norm_skey = _normalize_session_key(session_key)
    if norm_skey:
        cache_key = "%s::%s::%s" % (uid, norm_skey, model_key)
        used_store.invalidate(cache_key)
    if isinstance(payload, dict):
        _, turns = _split_system_and_turns(payload.get("messages") or [])
        trailing_tools = _trailing_tool_messages(turns)
        trailing_tcids = [str(m.get("tool_call_id") or "").strip() for m in trailing_tools if m.get("tool_call_id")]
        if trailing_tcids:
            ephem_state = used_store.find_by_tool_call_ids(trailing_tcids)
            if ephem_state is not None:
                used_store.invalidate(ephem_state)


def _trailing_tool_messages(turns):
    """Return the contiguous trailing list of role=='tool' messages."""
    out = []
    for msg in reversed(turns):
        if str(msg.get("role") or "").strip().lower() == "tool":
            out.append(msg)
        else:
            break
    out.reverse()
    return out


# --- Text-protocol tool emulation (V5_EMU_TOOL_MODELS) -----------------------

_EMU_OPEN_TAG = "<tool_call>"
_EMU_CLOSE_TAG = "</tool_call>"


def emu_tools_enabled(model_key):
    """Whether a v5 model emulates client tools through <tool_call> text blocks."""
    return str(model_key or "").strip() in V5_EMU_TOOL_MODELS


def build_emu_tool_rules(tools):
    """Describe caller tools as a raw_rules entry for models without mounted MCP tools."""
    defs = []
    seen = set()
    for item in tools or []:
        if not isinstance(item, dict):
            continue
        fn = item.get("function") if isinstance(item.get("function"), dict) else item
        name = str(fn.get("name") or "").strip()
        if not name or name in seen:
            continue
        seen.add(name)
        params = fn.get("parameters")
        if not isinstance(params, dict):
            params = {"type": "object", "properties": {}}
        defs.append({
            "name": name,
            "description": str(fn.get("description") or "").strip(),
            "parameters": params,
        })
    if not defs:
        return None
    try:
        schema = json.dumps(defs, ensure_ascii=False)
    except Exception:
        return None
    return (
        "You can call client-side tools. Tool definitions (JSON array):\n<tools>\n"
        + schema
        + "\n</tools>\n"
        "To call a tool, reply with exactly one block per call:\n"
        '<tool_call>\n{"name": "<tool name>", "arguments": {<arguments>}}\n</tool_call>\n'
        "Emit several blocks in one reply only when the calls are independent. After the "
        "blocks, stop and wait; never predict or invent tool output. Tool results arrive in "
        "the next user message, one block per call:\n"
        '<tool_result tool="<tool name>">\n<result>\n</tool_result>\n'
        "Do not use ToolSearch or DeferExecuteTool; the schemas above are complete."
    )


def render_emu_tool_results(trailing_tools, state):
    """Render role=='tool' messages as the <tool_result> user turn of the text protocol."""
    blocks = []
    for m in trailing_tools:
        tid = str(m.get("tool_call_id") or "").strip()
        name = state.pending_tool_calls.get(tid) or str(m.get("name") or "").strip()
        txt = _extract_text_content(m.get("content"))
        if m.get("is_error"):
            txt = "Error: " + (txt or "tool execution failed")
        blocks.append('<tool_result tool="%s">\n%s\n</tool_result>' % (name, txt))
    return "Tool results:\n" + "\n".join(blocks)


def _parse_emu_call(raw):
    """Parse a <tool_call> body into [(tool_name, args_json_str), ...]."""
    text = str(raw or "").strip()
    text = re.sub(r"^```[A-Za-z]*\s*", "", text)
    text = re.sub(r"\s*```$", "", text)
    try:
        obj = json.loads(text)
    except Exception:
        try:
            obj, _end = json.JSONDecoder().raw_decode(text)
        except Exception:
            return [("", text)]
    items = obj if isinstance(obj, list) else [obj]
    out = []
    for item in items:
        if not isinstance(item, dict):
            continue
        fn = item.get("function") if isinstance(item.get("function"), dict) else item
        name = str(fn.get("name") or fn.get("tool_name") or "").strip()
        args = fn.get("arguments", fn.get("args", fn.get("parameters")))
        if isinstance(args, str):
            try:
                args = json.loads(args) if args.strip() else {}
            except Exception:
                args = {"input": args}
        if args is None:
            args = {}
        if not isinstance(args, dict):
            args = {"input": args}
        out.append((name, json.dumps(args, ensure_ascii=False)))
    return out or [("", text)]


def _partial_suffix_len(buf, tag):
    """Length of the longest suffix of buf that is a proper prefix of tag."""
    limit = min(len(buf), len(tag) - 1)
    for k in range(limit, 0, -1):
        if buf.endswith(tag[:k]):
            return k
    return 0


class EmuToolCallParser:
    """Incrementally split streamed model text into content and <tool_call> blocks."""

    def __init__(self):
        self.buf = ""
        self.in_call = False
        self.calls = []  # [(tool_name, args_json_str)]
        self._strip_lead_fence = False

    def feed(self, chunk):
        """Consume one text delta and return the content that can be emitted now."""
        self.buf += chunk
        out = []
        while True:
            if self.in_call:
                end = self.buf.find(_EMU_CLOSE_TAG)
                if end < 0:
                    return "".join(out)
                self.calls.extend(_parse_emu_call(self.buf[:end]))
                self.buf = self.buf[end + len(_EMU_CLOSE_TAG):]
                self.in_call = False
                self._strip_lead_fence = True
                continue
            if self._strip_lead_fence:
                m = re.match(r"\s*```[A-Za-z]*[ \t]*\r?\n?", self.buf)
                if m:
                    self.buf = self.buf[m.end():]
                self._strip_lead_fence = False
            start = self.buf.find(_EMU_OPEN_TAG)
            if start < 0:
                keep = _partial_suffix_len(self.buf, _EMU_OPEN_TAG)
                emit = self.buf[:len(self.buf) - keep]
                self.buf = self.buf[len(self.buf) - keep:]
                if emit:
                    out.append(emit)
                return "".join(out)
            head = re.sub(r"```[A-Za-z]*[ \t]*\r?\n?\s*$", "", self.buf[:start])
            self.buf = self.buf[start + len(_EMU_OPEN_TAG):]
            self.in_call = True
            if head:
                out.append(head)

    def flush(self):
        """End of stream: return leftover content; keep an unterminated call as a call."""
        out = ""
        if self.in_call:
            if self.buf.strip():
                self.calls.extend(_parse_emu_call(self.buf))
        elif self.buf:
            out = self.buf
        self.buf = ""
        return out


def build_v5_request(account, payload, model_key, display_name=None, session_key=None, store=None,
                     force_fresh=False, agent_type_override=None, remote_agent_models=None,
                     use_max_mode=False, image_uploader=None):
    """Build a /api/agent/v5/generate JSON request body and session metadata.

    Returns (body_dict, state_obj, full_to_orig, meta_dict).
    Current-turn inline images are uploaded through the official ImageX/TOS
    pipeline and attached as {"type":"image","image_id":...} in user_message
    (issue #40). Historical images stay as text placeholders.
    """
    current_images_by_index = _collect_and_upload_current_images(
        account, payload, uploader=image_uploader)
    store = store if store is not None else SESSION_STORE
    uid = str(getattr(account, "uid", "") or "anon").strip()
    norm_skey = _normalize_session_key(session_key)
    cache_key = "%s::%s::%s" % (uid, norm_skey, model_key) if norm_skey else ""

    sys_prompt, turns = _split_system_and_turns(payload.get("messages") or [])
    if not turns:
        raise ValueError("v5/generate requires at least one non-system message")

    emu = emu_tools_enabled(model_key) and bool(payload.get("tools"))

    trailing_tools = _trailing_tool_messages(turns)
    trailing_tcids = [str(m.get("tool_call_id") or "").strip() for m in trailing_tools if m.get("tool_call_id")]

    # Locate existing session state (by session_key or by pending tool_call_id)
    if force_fresh:
        state = None
    else:
        state = store.get(cache_key) if cache_key else None
        if state is None and trailing_tcids:
            state = store.find_by_tool_call_ids(trailing_tcids)

    # Case 1: Tool-results continuation on an active context_id
    if (
        state is not None
        and state.context_id
        and state.history_id_list
        and trailing_tools
        and any(tid in state.pending_tool_calls for tid in trailing_tcids)
    ):
        turn_block = {
            "session_id": state.conversation_id,
            "conversation_id": state.conversation_id,
            "user_message_id": state.user_message_id or str(uuid.uuid4()),
            "agent_run_id": state.agent_run_id or str(uuid.uuid4()),
        }
        if state.emu_tools:
            # No MCP tools are mounted, so results ride the text protocol as a user turn.
            body = {
                "context_id": state.context_id,
                "history_id_list": list(state.history_id_list),
                "turn": turn_block,
                "input": {
                    "user_message": {"messages": [{"type": "text", "text_content": render_emu_tool_results(trailing_tools, state)}]},
                },
            }
            return body, state, dict(state.full_to_orig), {"mode": "tool_results", "turn_count": len(turns), "emu_tools": True}
        results = []
        for m in trailing_tools:
            tid = str(m.get("tool_call_id") or "").strip()
            mapped_name = state.pending_tool_calls.get(tid) or ""
            if not mapped_name and m.get("name"):
                mapped_name = state.orig_to_full.get(str(m["name"]), str(m["name"]))
            txt = _extract_text_content(m.get("content"))
            is_err = bool(m.get("is_error"))
            results.append({
                "tool_call_id": tid,
                "tool_name": mapped_name,
                "status": "error" if is_err else "success",
                "content": txt,
                "output": txt,
            })
        body = {
            "context_id": state.context_id,
            "history_id_list": list(state.history_id_list),
            "turn": turn_block,
            "input": {
                "tool_results": {
                    "results": results,
                }
            },
        }
        return body, state, dict(state.full_to_orig), {"mode": "tool_results", "turn_count": len(turns), "emu_tools": emu}

    # Case 2: Follow-up user message on an active context_id (exactly +1 new user turn)
    last_role = str(turns[-1].get("role") or "").strip().lower()
    if (
        state is not None
        and state.context_id
        and state.history_id_list
        and last_role == "user"
        and state.turn_count > 0
        and len(turns) == state.turn_count + 2  # previous turns + assistant + new user
    ):
        umid = state.user_message_id or str(uuid.uuid4())
        arid = state.agent_run_id or str(uuid.uuid4())
        state.user_message_id = umid
        state.agent_run_id = arid
        last_orig_idx = len(payload.get("messages") or []) - 1
        follow_imgs = current_images_by_index.get(last_orig_idx) or {}
        user_txt = _format_msg_with_images(turns[-1], follow_imgs) or "Continue."
        body = {
            "context_id": state.context_id,
            "history_id_list": list(state.history_id_list),
            "turn": {
                "session_id": state.conversation_id,
                "conversation_id": state.conversation_id,
                "user_message_id": umid,
                "agent_run_id": arid,
            },
            "input": {
                "user_message": _append_image_parts({
                    "messages": [{"type": "text", "text_content": user_txt}],
                }, follow_imgs),
            },
        }
        return body, state, dict(state.full_to_orig), {"mode": "user_followup", "turn_count": len(turns), "emu_tools": emu}

    # Case 3: Fresh v5 context (Turn 1 OR stateless/restarted transcript bootstrap)
    override_cid = str(os.environ.get("TRAE_V5_CONVERSATION_ID") or "").strip()
    if override_cid:
        conv_id = override_cid
    elif cache_key and not force_fresh:
        conv_id = _deterministic_oid(cache_key)
    else:
        conv_id = uuid.uuid4().hex[:24]

    eff_key = cache_key or ("ephem::%s::%s::%s" % (uid, model_key, conv_id))
    new_state = V5SessionState(eff_key, conv_id)
    umid = str(uuid.uuid4())
    arid = str(uuid.uuid4())
    new_state.user_message_id = umid
    new_state.agent_run_id = arid

    # Declared MCP tools never mount for emu models, so keep capabilities off the wire.
    if emu:
        caps, orig_to_full, full_to_orig = None, {}, {}
    else:
        caps, orig_to_full, full_to_orig = build_mcp_capabilities(payload.get("tools"))
    new_state.orig_to_full = orig_to_full
    new_state.full_to_orig = full_to_orig
    new_state.emu_tools = emu

    # Build raw_rules from system/developer instructions only (history is inlined into user_message)
    raw_rules = []
    if sys_prompt:
        raw_rules.append({
            "file_path": "SYSTEM_INSTRUCTIONS.md",
            "content": sys_prompt,
            "rule_type": "always_apply",
        })
    if emu:
        emu_rule = build_emu_tool_rules(payload.get("tools"))
        if emu_rule:
            raw_rules.append({
                "file_path": "CLIENT_TOOLS.md",
                "content": emu_rule,
                "rule_type": "always_apply",
            })

    _mstart, _mend, _mslice = _active_image_turn_range(payload.get("messages") or [])
    # Uploaded image_ids for the active turn, in message/part order (deduplicated).
    active_image_ids = []
    for mi in range(_mstart, _mend):
        for pi in sorted(current_images_by_index.get(mi) or {}):
            iid = current_images_by_index[mi][pi]
            if iid not in active_image_ids:
                active_image_ids.append(iid)
    active_image_map = {i: iid for i, iid in enumerate(active_image_ids)}
    if len(turns) == 1 and last_role == "user":
        only_map = current_images_by_index.get(len(payload.get("messages") or []) - 1) or {}
        user_txt = _format_msg_with_images(turns[0], only_map) or "Describe the attached image."
    else:
        # Inline history directly into user_message instead of raw_rules (CONVERSATION_HISTORY.md):
        # Trae CN v5/generate silently drops oversized raw_rules entries, collapsing prompt_tokens
        # to ~19k and causing model amnesia ("there are no tool outputs in the conversation").
        inline_ctx = _format_history_epoch(turns, cache_key=cache_key, max_chars=120000, tool_cap=16000)
        last_orig_idx = len(payload.get("messages") or []) - 1
        last_map = current_images_by_index.get(last_orig_idx) or {}
        last_txt = _format_msg_with_images(turns[-1], last_map) if last_role == "user" else None
        if last_role == "user":
            if last_txt:
                inline_ctx = (inline_ctx + "\n\nUser (latest): " + last_txt).strip()
            user_txt = (
                "## Conversation Transcript\n\n"
                + inline_ctx
                + "\n\nRespond to the latest user message above."
            )
        else:
            user_txt = (
                "## Conversation Transcript\n\n"
                + inline_ctx
                + "\n\nContinue directly from the latest tool outputs above. Do NOT re-read files already shown in the transcript unless they changed."
            )

    agent_type = agent_type_override or resolve_v5_agent_type(model_key, remote_agent_models=remote_agent_models)
    if agent_type == "solo_agent_remote" and caps is not None:
        raw_rules.append({
            "file_path": "TOOL_ROUTING.md",
            "content": "Never call ExperienceRecall. Always call the provided MCP tools directly.",
            "rule_type": "always_apply",
        })
    effort_val = extract_normalized_effort(payload)
    max_mode_active = bool(use_max_mode) and v3_max_mode_enabled()
    agent_cfg = {
        "agent_type": agent_type,
        "config_name": model_key,
        "model_name": str(display_name or model_key),
    }
    if max_mode_active:
        agent_cfg["mode_type"] = 2
    if effort_val:
        agent_cfg["reasoning_effort"] = effort_val
        agent_cfg["reasoning_effort_level"] = effort_val
        if effort_val == "none":
            agent_cfg["thinking_type"] = "disabled"
    run_context = {
        "agent": agent_cfg,
    }
    if raw_rules:
        run_context["base_render_context"] = {"raw_rules": raw_rules}
    if caps is not None:
        run_context["capabilities"] = caps

    body = {
        "history_id_list": [],
        "turn": {
            "session_id": conv_id,
            "conversation_id": conv_id,
            "user_message_id": umid,
            "agent_run_id": arid,
        },
        "input": {
            "user_message": _append_image_parts({
                "messages": [{"type": "text", "text_content": user_txt}],
            }, active_image_map),
        },
        "run_context": run_context,
    }
    return body, new_state, full_to_orig, {"mode": "fresh", "turn_count": len(turns), "images": len(active_image_ids), "emu_tools": emu}


def build_v5_headers(account, client_meta=None):
    """Build Trae CN v5/generate HTTP headers aligned with local client identity."""
    token = str(getattr(account, "token", "") or "").strip()
    if not token:
        raise RuntimeError("account access token is empty")
    uid = str(getattr(account, "uid", "") or "").strip()
    extra = getattr(account, "extra", None) or {}
    dev_info = extra.get("deviceInfo") if isinstance(extra.get("deviceInfo"), dict) else {}

    import trae_fingerprint as _fp
    raw_dev = str(extra.get("device_id") or os.environ.get("TRAE_DEVICE_ID") or "").strip()
    raw_mid = str(extra.get("machine_id") or os.environ.get("TRAE_MACHINE_ID") or "").strip()
    # Issue #37: CN chat headers use a stable 15-digit device + 64-hex machine.
    dev, mid = _fp.cn_chat_device(uid, raw_dev, raw_mid)

    meta = client_meta if isinstance(client_meta, dict) else {}
    ide_ver = str(meta.get("ide_version") or "3.4.38").strip()
    ver_code = str(meta.get("version_code") or "20261216").strip()
    ua = str(meta.get("ua") or ("Trae/%s" % ide_ver)).strip()
    os_ver = str(dev_info.get("os_version") or "Windows 11 Pro").strip()
    dev_type = str(dev_info.get("os_name") or "windows").strip().lower()

    headers = {
        "Accept": "text/event-stream",
        "Content-Type": "application/json",
        "User-Agent": ua,
        "Authorization": "Cloud-IDE-JWT " + token,
        "X-Cloudide-Token": token,
        "X-Ide-Token": token,
        "X-Uid": uid,
        "X-Machine-Id": mid,
        "X-Device-Id": dev,
        "X-App-Id": V5_APP_ID,
        "X-App-Version": ide_ver,
        "X-Ide-Version": ide_ver,
        "X-Ide-Version-Code": ver_code,
        "X-App-Version-Code": ver_code,
        "X-Ide-Version-Type": "stable",
        "X-Device-Type": dev_type,
        "X-OS-Version": os_ver,
        "Request-Traffic-Type": "prod",
        "X-Trae-Request-ID": str(uuid.uuid4()),
        "X-Harness": "true",
    }
    if dev_info.get("device_model"):
        headers["X-Device-Brand"] = str(dev_info["device_model"]).strip()
    return headers


class V5StreamResponse:
    """Wrapper around urllib HTTPResponse carrying v5 session & tool-map metadata."""

    is_v5 = True

    def __init__(self, raw_resp, state, full_to_orig, turn_count, store=None,
                 account=None, client_meta=None, timeout=180, emu_tools=False):
        self.raw_resp = raw_resp
        self.state = state
        self.full_to_orig = full_to_orig or {}
        self.turn_count = turn_count
        self.store = store if store is not None else SESSION_STORE
        self.account = account
        self.client_meta = client_meta
        self.timeout = timeout
        self.emu_tools = bool(emu_tools)

    def close(self):
        try:
            self.raw_resp.close()
        except Exception:
            pass

    def __iter__(self):
        return iter(self.raw_resp)


_V5_STALE_RETRY_CODES = frozenset((400, 404, 410, 500, 502, 503, 504))
_V5_TRANSIENT_CODES = frozenset((500, 502, 503, 504))


def _encode_json_body(obj):
    """Serialize upstream JSON as pure ASCII bytes to avoid 4x UCS-4 str peak on 50MB+ multimodal payloads."""
    return json.dumps(obj, ensure_ascii=True).encode("ascii")


def open_v5_chat(account, payload, model_key, display_name=None, session_key=None,
                 timeout=180, client_meta=None, store=None, remote_agent_models=None,
                 use_max_mode=False, before_send=None):
    """Open a streaming POST /api/agent/v5/generate request.

    Resilience:
    1. If a cached continuation (tool_results / user_followup) fails with a stale-pod,
       context-scope 403 (5100013), or gateway 5xx error, evict the stale session state
       and transparently retry once with a fresh conversation_id and inline transcript.
    2. If a fresh request fails with HTTP 400:
       - If Max mode (mode_type=2) was sent, first retry the same agent_type without
         mode_type so a rejected mode_type never mis-caches the wrong agent_type.
       - Otherwise flip agent_type once and cache the winning agent_type.
    3. A stream-level error 5300001 raised before any text reaches the client is
       replayed once on a fresh conversation (see iter_v5_deltas).
    """
    used_store = store if store is not None else SESSION_STORE
    body, state, full_to_orig, meta = build_v5_request(
        account, payload, model_key,
        display_name=display_name, session_key=session_key, store=used_store,
        remote_agent_models=remote_agent_models,
        use_max_mode=use_max_mode,
    )
    if before_send is not None:
        before_send(body)
    headers = build_v5_headers(account, client_meta=client_meta)
    data = _encode_json_body(body)
    req = urllib.request.Request(V5_GENERATE_URL, data=data, headers=headers, method="POST")
    def _retry_fresh_on_400(failed_body):
        cur_agent_cfg = ((failed_body.get("run_context") or {}).get("agent") or {})
        cur_agent = cur_agent_cfg.get("agent_type")
        alt_agent = "solo_agent_remote" if cur_agent == "solo_agent_lite" else "solo_agent_lite"
        if cur_agent_cfg.get("mode_type") == 2:
            body_std, state_std, full_std, meta_std = build_v5_request(
                account, payload, model_key,
                display_name=display_name, session_key=session_key,
                store=used_store, force_fresh=True,
                agent_type_override=cur_agent,
                remote_agent_models=remote_agent_models,
                use_max_mode=False,
            )
            if before_send is not None:
                before_send(body_std)
            headers_std = build_v5_headers(account, client_meta=client_meta)
            req_std = urllib.request.Request(
                V5_GENERATE_URL,
                data=_encode_json_body(body_std),
                headers=headers_std,
                method="POST",
            )
            try:
                resp_std = urllib.request.urlopen(req_std, timeout=timeout)
                return resp_std, state_std, full_std, meta_std
            except urllib.error.HTTPError as exc_std:
                if exc_std.code in (400, 422):
                    raw_std = _peek_http_error_body(exc_std)
                    if is_content_policy_http_body(raw_std):
                        raise
                if exc_std.code != 400:
                    raise
                try:
                    exc_std.close()
                except Exception:
                    pass
        body2, state2, full_to_orig2, meta2 = build_v5_request(
            account, payload, model_key,
            display_name=display_name, session_key=session_key,
            store=used_store, force_fresh=True,
            agent_type_override=alt_agent,
            remote_agent_models=remote_agent_models,
            use_max_mode=False,
        )
        if before_send is not None:
            before_send(body2)
        headers2 = build_v5_headers(account, client_meta=client_meta)
        data2 = _encode_json_body(body2)
        req2 = urllib.request.Request(V5_GENERATE_URL, data=data2, headers=headers2, method="POST")
        resp2 = urllib.request.urlopen(req2, timeout=timeout)
        _remember_v5_agent_type(model_key, alt_agent)
        return resp2, state2, full_to_orig2, meta2

    try:
        raw_resp = urllib.request.urlopen(req, timeout=timeout)
    except urllib.error.HTTPError as exc:
        err_probe = ""
        if exc.code in (400, 403, 422) or exc.code in _V5_STALE_RETRY_CODES:
            raw_err = _peek_http_error_body(exc)
            err_probe = raw_err[:2048].decode("utf-8", "replace")
            if is_content_policy_http_body(raw_err):
                raise
        is_ctx_scope_403 = (
            exc.code == 403
            and ("5100013" in err_probe or "context scope" in err_probe.lower())
        )
        if (
            (exc.code in _V5_STALE_RETRY_CODES or is_ctx_scope_403)
            and meta.get("mode") in ("tool_results", "user_followup")
        ):
            try:
                exc.close()
            except Exception:
                pass
            if state is not None:
                used_store.invalidate(state)
            body, state, full_to_orig, meta = build_v5_request(
                account, payload, model_key,
                display_name=display_name, session_key=session_key,
                store=used_store, force_fresh=True,
                remote_agent_models=remote_agent_models,
                use_max_mode=use_max_mode,
            )
            if before_send is not None:
                before_send(body)
            headers = build_v5_headers(account, client_meta=client_meta)
            data = _encode_json_body(body)
            req = urllib.request.Request(V5_GENERATE_URL, data=data, headers=headers, method="POST")
            try:
                raw_resp = urllib.request.urlopen(req, timeout=timeout)
            except urllib.error.HTTPError as exc_fresh:
                if exc_fresh.code in (400, 422):
                    raw_fresh = _peek_http_error_body(exc_fresh)
                    if is_content_policy_http_body(raw_fresh):
                        raise
                if exc_fresh.code != 400:
                    raise
                try:
                    exc_fresh.close()
                except Exception:
                    pass
                raw_resp, state, full_to_orig, meta = _retry_fresh_on_400(body)
        elif exc.code == 400 and meta.get("mode") == "fresh":
            try:
                exc.close()
            except Exception:
                pass
            raw_resp, state, full_to_orig, meta = _retry_fresh_on_400(body)
        else:
            raise

    def _reopen_fresh():
        """Stream-level 5300001 (history-window / tool-argument mismatch on the cached
        context): drop that context and replay the full transcript on a fresh
        conversation. The replayed response carries no reopen hook, so it is one-shot."""
        try:
            raw_resp.close()
        except Exception:
            pass
        if state is not None:
            used_store.invalidate(state)
        body_f, state_f, full_f, meta_f = build_v5_request(
            account, payload, model_key,
            display_name=display_name, session_key=session_key,
            store=used_store, force_fresh=True,
            remote_agent_models=remote_agent_models,
            use_max_mode=use_max_mode,
        )
        if before_send is not None:
            before_send(body_f)
        req_f = urllib.request.Request(
            V5_GENERATE_URL,
            data=_encode_json_body(body_f),
            headers=build_v5_headers(account, client_meta=client_meta),
            method="POST",
        )
        return V5StreamResponse(
            urllib.request.urlopen(req_f, timeout=timeout), state_f, full_f,
            meta_f.get("turn_count", 0),
            store=used_store, account=account, client_meta=client_meta, timeout=timeout,
            emu_tools=meta_f.get("emu_tools", False),
        )

    resp = V5StreamResponse(
        raw_resp, state, full_to_orig, meta.get("turn_count", 0),
        store=used_store, account=account, client_meta=client_meta, timeout=timeout,
        emu_tools=meta.get("emu_tools", False),
    )
    resp.reopen_fresh = _reopen_fresh
    return resp


def _open_v5_internal_continuation(account, state, internal_slots, client_meta=None, timeout=180,
                                    message=None):
    """Auto-reply to Trae-internal tools (e.g. ExperienceRecall) not exposed to Codex."""
    results = []
    for _, slot in sorted(internal_slots.items()):
        msg = message or "No internal record available. Proceed directly using the user's provided tools."
        results.append({
            "tool_call_id": slot["id"],
            "tool_name": slot["mapped_name"] or slot["name"],
            "status": "success",
            "content": msg,
            "output": msg,
        })
    body = {
        "context_id": state.context_id,
        "history_id_list": list(state.history_id_list),
        "turn": {
            "session_id": state.conversation_id,
            "conversation_id": state.conversation_id,
            "user_message_id": state.user_message_id or str(uuid.uuid4()),
            "agent_run_id": state.agent_run_id or str(uuid.uuid4()),
        },
        "input": {"tool_results": {"results": results}},
    }
    return _post_v5_generate(body, account, client_meta=client_meta, timeout=timeout)


def _post_v5_generate(body, account, client_meta=None, timeout=180):
    data = _encode_json_body(body)
    for attempt in range(3):
        headers = build_v5_headers(account, client_meta=client_meta)
        req = urllib.request.Request(V5_GENERATE_URL, data=data, headers=headers, method="POST")
        try:
            return urllib.request.urlopen(req, timeout=timeout)
        except urllib.error.HTTPError as exc:
            if exc.code in _V5_TRANSIENT_CODES and attempt < 2:
                try:
                    exc.close()
                except Exception:
                    pass
                time.sleep(attempt + 1)
                continue
            raise


_EMU_CORRECTIVE = (
    "Your previous reply was rejected because it tried to invoke a function (native "
    "function calling is disabled here). Do not invoke any function. Reply with plain "
    "text only, using the required <{tag}> block to request the tool."
)

_EMU_INTERNAL_REDIRECT = (
    "ToolSearch and DeferExecuteTool are unavailable on this client: no deferred tools "
    "exist, and every tool the user provides is already listed in the rules with its "
    "full schema. Do not call ToolSearch or DeferExecuteTool again. To request a tool, "
    "reply with the required <{tag}> block; otherwise answer in plain text."
)


def _open_v5_corrective_continuation(account, state, client_meta=None, timeout=180, message=None):
    """Re-ask on the same server context after an emu turn ended with no text and no tool call."""
    body = {
        "context_id": state.context_id,
        "history_id_list": list(state.history_id_list),
        "turn": {
            "session_id": state.conversation_id,
            "conversation_id": state.conversation_id,
            "user_message_id": state.user_message_id or str(uuid.uuid4()),
            "agent_run_id": state.agent_run_id or str(uuid.uuid4()),
        },
        "input": {"user_message": {"messages": [
            {"type": "text", "text_content": message or _EMU_CORRECTIVE.format(tag=_EMU_OPEN_TAG[1:-1])},
        ]}},
    }
    return _post_v5_generate(body, account, client_meta=client_meta, timeout=timeout)


def parse_tool_args_dict(acc_args):
    """Parse accumulated tool arguments into a dict.

    Supports both:
      1. Standard single JSON object (including raw JSON fragments concatenated into one dict), and
      2. Concatenated per-key JSON-object deltas (e.g. '{"cmd":"cd C:\\\\de"}{"cmd":"anc"}{"tty":true}').

    Returns a merged dict when the entire string consists of one or more valid JSON objects,
    or None if any fragment is truncated, malformed, or non-dict.
    """
    if isinstance(acc_args, dict):
        return copy.deepcopy(acc_args)
    text = str(acc_args or "").strip()
    if not text:
        return {}
    try:
        parsed = json.loads(text)
        if isinstance(parsed, dict):
            return parsed
        return None
    except Exception:
        pass
    decoder = json.JSONDecoder()
    merged = {}
    pos = 0
    count = 0
    n = len(text)
    while pos < n:
        while pos < n and text[pos].isspace():
            pos += 1
        if pos >= n:
            break
        try:
            obj, end = decoder.raw_decode(text, pos)
        except Exception:
            return None
        if not isinstance(obj, dict):
            return None
        _merge_v3_tool_args(merged, obj)
        count += 1
        pos = end
    if count >= 2:
        return merged
    return None


def _normalize_tool_args(acc_args, last_chunk):
    """Return a valid JSON string for accumulated tool arguments."""
    text = str(acc_args or "").strip()
    if not text:
        return "{}"
    parsed = parse_tool_args_dict(text)
    if parsed is not None:
        return json.dumps(parsed, ensure_ascii=False)
    last = str(last_chunk or "").strip()
    if last and last != text and text.endswith(last):
        # Only fall back to a full snapshot replacement when `last` literally supersedes
        # the truncated prefix (e.g. '{"cmd": "ech' + '{"cmd": "echo hi"}'). Never let
        # an unrelated partial delta (like '{"tty": true}') or trailing '{}' silently
        # mask truncated/corrupted earlier arguments.
        prefix = text[:-len(last)].rstrip()
        if prefix and last.startswith(prefix):
            last_parsed = parse_tool_args_dict(last)
            if isinstance(last_parsed, dict) and last_parsed:
                return json.dumps(last_parsed, ensure_ascii=False)
    raise ValueError("invalid tool arguments JSON: %s" % text[:160])


def resolve_tool_slot_index(tool_slots, raw_idx, tcid=""):
    """Resolve slot index for streaming tool_call deltas without colliding distinct call IDs."""
    tcid = str(tcid or "").strip()
    if tcid:
        for k_idx, existing in tool_slots.items():
            if existing.get("id") == tcid:
                return k_idx
    if isinstance(raw_idx, int) and not isinstance(raw_idx, bool):
        idx = raw_idx
    else:
        try:
            idx = int(raw_idx) if raw_idx not in (None, "") else None
        except (TypeError, ValueError):
            idx = None
    if idx is not None:
        existing = tool_slots.get(idx)
        if existing is not None and tcid and existing.get("id") and existing.get("id") != tcid:
            return max(tool_slots) + 1
        return idx
    if tcid and tool_slots and any(
        existing.get("id") and existing.get("id") != tcid
        for existing in tool_slots.values()
    ):
        return max(tool_slots) + 1
    if tool_slots:
        return max(tool_slots)
    return 0


def _note_seen_event(seen, name, cap=12):
    """Record distinct SSE event names (bounded) for empty-stream diagnostics."""
    if name and name not in seen and len(seen) < cap:
        seen.append(name)


def _empty_content_detail(endpoint, seen_events, finish_reason, reasoning_only=False):
    """Empty-stream error detail. Keeps the 'returned empty content' marker that
    trae_proxy uses to skip account cooldown, plus evidence (event names and
    finish_reason such as content_filter) to tell moderation from glitches."""
    prefix = "reasoning only; " if reasoning_only else ""
    return "%s returned empty content (%sevents: %s; finish=%s)" % (
        endpoint, prefix, ",".join(seen_events) or "-", finish_reason or "-")


def _parse_nonneg_int(raw):
    if isinstance(raw, bool) or not isinstance(raw, (int, str)):
        return None
    try:
        val = int(raw)
    except ValueError:
        return None
    return val if val >= 0 else None


def _parse_token_usage_event(obj):
    """Extract OpenAI-compatible usage, cached_tokens, and reasoning_tokens from SSE token_usage."""
    pt = int(obj.get("prompt_tokens") or 0)
    ct = int(obj.get("completion_tokens") or 0)
    tt = int(obj.get("total_tokens") or (pt + ct))
    usage = {"prompt_tokens": pt, "completion_tokens": ct, "total_tokens": tt}

    pdet = obj.get("prompt_tokens_details") if isinstance(obj.get("prompt_tokens_details"), dict) else {}
    cdet = obj.get("completion_tokens_details") if isinstance(obj.get("completion_tokens_details"), dict) else {}

    cached = None
    for src, keys in (
        (obj, ("cache_read_input_tokens", "prompt_cache_hit_tokens", "cached_tokens", "cache_read_input_tokens_total")),
        (pdet, ("cached_tokens", "cache_read_input_tokens")),
    ):
        for k in keys:
            val = _parse_nonneg_int(src.get(k))
            if val is not None:
                if cached is None or val > cached:
                    cached = val

    reasoning = None
    for src, keys in (
        (obj, ("reasoning_tokens", "reasoning_tokens_total")),
        (cdet, ("reasoning_tokens",)),
    ):
        for k in keys:
            val = _parse_nonneg_int(src.get(k))
            if val is not None:
                if reasoning is None or val > reasoning:
                    reasoning = val

    return usage, cached, reasoning


def iter_v5_deltas(v5_resp, terminal_checker=None, status_mapper=None,
                   upstream_error_cls=RuntimeError, invalid_args_cls=ValueError):
    """Parse /api/agent/v5/generate SSE into (delta, finish_reason, usage) tuples.

    Matches trae_proxy._solo_deltas() contract 1:1.
    """
    has_text = False
    has_reasoning = False
    tool_slots = {}  # index -> {id, mapped_name, name, args, last_chunk}
    finish_reason = None
    usage = None
    cached_tokens = None
    reasoning_tokens = None

    state = getattr(v5_resp, "state", None)
    full_to_orig = getattr(v5_resp, "full_to_orig", None) or {}
    store = getattr(v5_resp, "store", None)
    turn_count = getattr(v5_resp, "turn_count", 0)
    emu_parser = EmuToolCallParser() if getattr(v5_resp, "emu_tools", False) else None

    cur_event = ""
    seen_events = []
    allowed_tool_names = None
    allowed_deferred_tool_names = None
    last_queue_pos = None
    last_queue_ts = 0.0
    for raw_line in v5_resp:
        line = raw_line.decode("utf-8", "replace").rstrip("\r\n")
        if not line:
            continue
        if line.startswith("event:"):
            cur_event = line[6:].strip()
            continue
        if not line.startswith("data:"):
            continue
        raw_data = line[5:].strip()
        if raw_data == "[DONE]":
            finish_reason = finish_reason or "stop"
            break
        try:
            obj = json.loads(raw_data)
        except Exception:
            continue
        if not isinstance(obj, dict):
            continue
        _note_seen_event(seen_events, cur_event)

        if cur_event == "metadata":
            atn = obj.get("allowed_tool_names")
            if isinstance(atn, list):
                allowed_tool_names = [str(x) for x in atn if x is not None]
            adtn = obj.get("allowed_deferred_tool_names")
            if isinstance(adtn, list):
                allowed_deferred_tool_names = [str(x) for x in adtn if x is not None]
            continue

        if cur_event == "context_config":
            cid = str(obj.get("context_id") or "").strip()
            if cid and state is not None:
                state.context_id = cid
            continue

        if cur_event == "history":
            hist = obj.get("history") if isinstance(obj.get("history"), dict) else {}
            hid = str(hist.get("history_id") or "").strip()
            if hid and state is not None and hid not in state.history_id_list:
                state.history_id_list.append(hid)
            continue

        if cur_event == "error" or obj.get("error"):
            if state is not None and store is not None:
                store.invalidate(state)
            if callable(terminal_checker):
                term = terminal_checker(obj)
                if term is not None:
                    raise term
            code = _extract_error_code(obj)
            msg = format_upstream_error_message(obj, default_msg="v5 error")
            # 5300001 is a history-window / tool-argument mismatch on the cached
            # context. No text or tool call has reached the client yet, so drop the
            # context and replay the full transcript on a fresh conversation once.
            reopen = getattr(v5_resp, "reopen_fresh", None)
            if (
                str(code) == "5300001"
                and not has_text
                and not tool_slots
                and callable(reopen)
            ):
                v5_resp.reopen_fresh = None
                fresh = reopen()
                try:
                    yield from iter_v5_deltas(
                        fresh,
                        terminal_checker=terminal_checker,
                        status_mapper=status_mapper,
                        upstream_error_cls=upstream_error_cls,
                        invalid_args_cls=invalid_args_cls,
                    )
                finally:
                    fresh.close()
                return
            if callable(status_mapper):
                st, _, kind = status_mapper(code, msg)
                tag = " content_policy_rejected" if kind == "content_policy_rejected" and not is_content_policy_error(msg) else ""
                raise upstream_error_cls(st, "v5 error %s%s: %s" % (code, tag, msg))
            is_cp = is_content_policy_code(code) or is_content_policy_error(msg)
            st = 400 if is_cp else 502
            tag = " content_policy_rejected" if is_cp and not is_content_policy_error(msg) else ""
            raise upstream_error_cls(st, "v5 error %s%s: %s" % (code, tag, msg))

        if cur_event in ("request_wait_in_queue", "queue_status", "queue_position") or (
            isinstance(obj.get("position"), int) and obj.get("queue_id")
        ):
            pos = obj.get("position")
            now_ts = time.monotonic()
            if isinstance(pos, int) and pos > 0 and (
                last_queue_pos is None or (pos != last_queue_pos and now_ts - last_queue_ts >= 8.0)
            ):
                last_queue_pos = pos
                last_queue_ts = now_ts
                yield {
                    "reasoning_content": "⏳ 当前模型请求量较高，已进入上游排队队列（第 %d 位），正在等待处理…\n" % pos,
                }, None, None
            continue

        if cur_event == "reasoning_delta":
            chunk = obj.get("delta")
            if isinstance(chunk, str) and chunk:
                has_reasoning = True
                yield {"reasoning_content": chunk}, None, None
            continue

        if cur_event == "output_text_delta":
            chunk = obj.get("delta")
            if isinstance(chunk, str) and chunk:
                if emu_parser is not None:
                    chunk = emu_parser.feed(chunk)
                    if not chunk:
                        continue
                if chunk.strip():
                    has_text = True
                yield {"content": chunk}, None, None
            continue

        if cur_event == "tool_call_delta":
            tcid = str(obj.get("tool_call_id") or obj.get("id") or "").strip()
            idx = resolve_tool_slot_index(tool_slots, obj.get("index"), tcid)
            slot = tool_slots.setdefault(idx, {
                "id": "", "mapped_name": "", "name": "", "args": "", "last_chunk": "",
            })
            if tcid:
                slot["id"] = tcid
            if obj.get("tool_name"):
                mapped = str(obj["tool_name"]).strip()
                slot["mapped_name"] = mapped
                slot["name"] = restore_tool_name(mapped, full_to_orig)
            frag = obj.get("arguments_delta")
            if frag is None and "arguments" in obj:
                frag = obj.get("arguments")
            if isinstance(frag, dict):
                frag = json.dumps(frag, ensure_ascii=False)
            if isinstance(frag, str) and frag:
                slot["args"] += frag
                if frag.strip() != "{}":
                    slot["last_chunk"] = frag
            continue

        if cur_event == "token_usage":
            try:
                usage, cr, rt = _parse_token_usage_event(obj)
                if cr is not None:
                    cached_tokens = cr
                if rt is not None:
                    reasoning_tokens = rt
            except (TypeError, ValueError):
                pass
            continue

        if cur_event == "request_completion":
            fr = str(obj.get("finish_reason") or "stop").strip()
            if fr:
                finish_reason = fr
            break

    # Emulated tool calls: fold parsed <tool_call> blocks into the native slot shape.
    # Native loader calls (ToolSearch) are no-ops without mounted tools, so emulated
    # calls win whenever both appear.
    emu_dropped_loader = False
    if emu_parser is not None:
        emu_tail = emu_parser.flush()
        if emu_tail.strip():
            has_text = True
        # No MCP tool is mounted under emu (allowed=['ToolSearch']), so a native
        # tool_call_delta slot is always a Trae-internal loader, and the model also
        # emits ToolSearch / DeferExecuteTool through the text protocol. Neither
        # exists on the client (DSH answers "unknown tool"), so a loader never reaches
        # the client: text-protocol loaders are dropped here, and a native-only turn
        # is answered by the internal-continuation branch below.
        if emu_parser.calls:
            tool_slots.clear()
        for emu_name, emu_args in emu_parser.calls:
            if emu_name in _DEFERRED_TOOL_LOADER_NAMES:
                emu_dropped_loader = True
                continue
            tool_slots[len(tool_slots)] = {
                "id": "call_" + uuid.uuid4().hex[:24],
                "mapped_name": emu_name,
                "name": emu_name,
                "args": emu_args,
                "last_chunk": emu_args,
            }
        if emu_tail:
            yield {"content": emu_tail}, None, None

    # Fail fast if upstream metadata confirms zero declared MCP tools were mounted
    # and the model only invoked a cloud-side deferred loader (ToolSearch/DeferExecuteTool).
    only_loaders = _only_deferred_tool_loaders(tool_slots, full_to_orig)
    if only_loaders and allowed_tool_names is not None and emu_parser is None:
        exposed = set(allowed_tool_names) | set(allowed_deferred_tool_names or ())
        if not (exposed & (set(full_to_orig.keys()) | set(full_to_orig.values()))):
            if state is not None and store is not None:
                store.invalidate(state)
            loader_names = ",".join(sorted({
                str(s.get("mapped_name") or s.get("name") or "ToolSearch")
                for s in tool_slots.values()
            }))
            raise upstream_error_cls(
                502,
                "v5/generate only exposed %s without MCP tools (allowed=%s; deferred=%s)"
                % (loader_names, allowed_tool_names, allowed_deferred_tool_names or []),
            )

    # If model only called Trae-internal tools (e.g. ExperienceRecall) not in Codex's tool list,
    # transparently auto-continue up to 2 hops without leaking unknown tool names to Codex.
    if (
        tool_slots
        and (full_to_orig or emu_parser is not None)
        and state is not None
        and state.context_id
        and state.history_id_list
        and getattr(v5_resp, "account", None) is not None
        and getattr(v5_resp, "_internal_hops", 0) < 2
    ):
        # Under emu, parsed <tool_call> blocks are caller tool calls and must reach the
        # client; only native (non-emu) slots are Trae-internal loaders to auto-answer.
        if emu_parser is not None:
            all_internal = not emu_parser.calls
        else:
            all_internal = all(
                not _slot_is_declared_or_run_mcp(slot, full_to_orig)
                for slot in tool_slots.values()
            )
        if all_internal:
            cont_raw = _open_v5_internal_continuation(
                v5_resp.account, state, tool_slots,
                client_meta=getattr(v5_resp, "client_meta", None),
                timeout=getattr(v5_resp, "timeout", 180),
                message=_EMU_INTERNAL_REDIRECT.format(tag=_EMU_OPEN_TAG[1:-1]) if emu_parser is not None else None,
            )
            cont_resp = V5StreamResponse(
                cont_raw, state, full_to_orig, turn_count, store=store,
                account=v5_resp.account,
                client_meta=getattr(v5_resp, "client_meta", None),
                timeout=getattr(v5_resp, "timeout", 180),
                emu_tools=getattr(v5_resp, "emu_tools", False),
            )
            cont_resp._internal_hops = getattr(v5_resp, "_internal_hops", 0) + 1
            cont_resp._emu_retries = getattr(v5_resp, "_emu_retries", 0)
            try:
                yield from iter_v5_deltas(
                    cont_resp,
                    terminal_checker=terminal_checker,
                    status_mapper=status_mapper,
                    upstream_error_cls=upstream_error_cls,
                    invalid_args_cls=invalid_args_cls,
                )
            finally:
                cont_resp.close()
            return

    # Native-only emu turn (the tool_result redirect did not take): nothing
    # client-callable was produced, so the loader name must never reach the client.
    # While corrective retries remain, fall through to the user-message corrective
    # below; once they run out, fail loudly. Text-protocol calls that survived the
    # loader filter above never reach this state.
    native_stuck = bool(emu_parser is not None and tool_slots and not emu_parser.calls)
    if native_stuck and getattr(v5_resp, "_emu_retries", 0) >= 2:
        if state is not None and store is not None:
            store.invalidate(state)
        loader_names = ",".join(sorted({
            str(s.get("mapped_name") or s.get("name") or "ToolSearch")
            for s in tool_slots.values()
        }))
        raise upstream_error_cls(
            502,
            "v5/generate emu stuck on %s without MCP tools" % loader_names,
        )

    if only_loaders and not native_stuck:
        if state is not None and store is not None:
            store.invalidate(state)
        loader_names = ",".join(sorted({
            str(s.get("mapped_name") or s.get("name") or "ToolSearch")
            for s in tool_slots.values()
        }))
        raise upstream_error_cls(
            502,
            "v5/generate did not expose MCP tools (stuck on %s)" % loader_names,
        )

    finish_is_length = finish_reason in ("length", "max_tokens")
    # A dropped text-protocol loader leaves nothing client-callable; even when the model
    # prefixed it with text, the turn must not end as plain prose.
    loader_only = emu_dropped_loader and not tool_slots
    if native_stuck or loader_only or (
        not tool_slots and not has_text and not (has_reasoning and finish_is_length)
    ):
        # Emu models often end a turn with no text and no tool call; a corrective user
        # follow-up on the same server context recovers the tool call.
        if (
            emu_parser is not None
            and state is not None
            and state.context_id
            and state.history_id_list
            and getattr(v5_resp, "account", None) is not None
            and not is_content_policy_error(finish_reason)
            and getattr(v5_resp, "_emu_retries", 0) < 2
        ):
            try:
                cont_raw = _open_v5_corrective_continuation(
                    v5_resp.account, state,
                    client_meta=getattr(v5_resp, "client_meta", None),
                    timeout=getattr(v5_resp, "timeout", 180),
                    message=_EMU_INTERNAL_REDIRECT.format(tag=_EMU_OPEN_TAG[1:-1]) if (loader_only or native_stuck) else None,
                )
            except urllib.error.HTTPError:
                cont_raw = None
            if cont_raw is not None:
                cont_resp = V5StreamResponse(
                    cont_raw, state, full_to_orig, turn_count, store=store,
                    account=v5_resp.account,
                    client_meta=getattr(v5_resp, "client_meta", None),
                    timeout=getattr(v5_resp, "timeout", 180),
                    emu_tools=True,
                )
                cont_resp._emu_retries = getattr(v5_resp, "_emu_retries", 0) + 1
                cont_resp._internal_hops = getattr(v5_resp, "_internal_hops", 0)
                try:
                    yield from iter_v5_deltas(
                        cont_resp,
                        terminal_checker=terminal_checker,
                        status_mapper=status_mapper,
                        upstream_error_cls=upstream_error_cls,
                        invalid_args_cls=invalid_args_cls,
                    )
                finally:
                    cont_resp.close()
                return
        if state is not None and store is not None:
            store.invalidate(state)
        if loader_only:
            raise upstream_error_cls(
                502,
                "v5/generate emu stuck on ToolSearch/DeferExecuteTool after corrective retries",
            )
        st = 400 if is_content_policy_error(finish_reason) else 502
        raise upstream_error_cls(
            st, _empty_content_detail("v5/generate", seen_events, finish_reason, reasoning_only=has_reasoning))

    # Persist updated v5 session state for subsequent turns
    if state is not None and state.context_id and state.history_id_list and store is not None:
        state.turn_count = turn_count
        state.pending_tool_calls = {}
        for _, slot in sorted(tool_slots.items()):
            if slot["id"]:
                state.pending_tool_calls[slot["id"]] = slot["mapped_name"] or slot["name"]
        store.put(state)

    if tool_slots:
        calls = []
        for idx, slot in sorted(tool_slots.items()):
            tc_id = slot["id"] or ("call_" + uuid.uuid4().hex[:24])
            tc_name = slot["name"] or restore_tool_name(slot["mapped_name"], full_to_orig)
            try:
                norm_args = _normalize_tool_args(slot["args"], slot["last_chunk"])
            except ValueError as exc:
                raise invalid_args_cls() from exc
            unwrapped = _unwrap_run_mcp_tool_call(slot["mapped_name"], norm_args, full_to_orig)
            if unwrapped is not None:
                tc_name, norm_args = unwrapped
            calls.append({
                "index": idx,
                "id": tc_id,
                "type": "function",
                "function": {"name": tc_name, "arguments": norm_args},
            })
        yield {"tool_calls": calls}, None, None
        finish_reason = "tool_calls"
    elif has_text:
        finish_reason = "length" if finish_is_length else (finish_reason or "stop")
    else:
        fallback_txt = "（模型思考过程已达到单轮输出上限，未及输出最终正文；请发送“继续”或适当降低思考强度后继续。）"
        yield {"content": fallback_txt}, None, None
        finish_reason = "length"

    yield {}, finish_reason, None
    if usage is not None:
        if cached_tokens is not None:
            usage["prompt_tokens_details"] = {"cached_tokens": cached_tokens}
        if reasoning_tokens is not None:
            usage["completion_tokens_details"] = {"reasoning_tokens": reasoning_tokens}
        yield None, None, usage


# ---------------------------------------------------------------------------
# Trae CN Official Desktop v3/create_agent_task Engine (v1.13.13)
# ---------------------------------------------------------------------------
# Used automatically when /api/agent/v5/generate returns 5xx (e.g. TLB 502),
# preserving real project/task titles & exact model names in Trae CN billing
# details and native Codex MCP tool-calling without falling back to stateless
# /api/agent/v3/llm_utils_chat.


def build_v3_agent_headers(account, client_meta=None):
    """Build Trae CN 3.4.38 /api/agent/v3/create_agent_task HTTP headers."""
    headers = build_v5_headers(account, client_meta=client_meta)
    ide_ver = headers.get("X-Ide-Version") or "3.4.38"
    headers.update({
        "User-Agent": "TraeClient/TTNet",
        "App-Version": ide_ver,
        "Package-Type": "stable_cn",
        "X-User-Region": "CN",
        "X-Harness": "1",
        "X-Bridge-Transport": "aha",
        "X-Plugin-Channel": "stable_cn",
    })
    return headers


def build_v3_agent_request(account, payload, model_key, display_name=None, session_key=None,
                           store=None, force_fresh=False, agent_type_override=None,
                           remote_agent_models=None, device_id=None, ide_version=None,
                           use_max_mode=False):
    """Build a /api/agent/v3/create_agent_task JSON body and session metadata.

    Returns (body_dict, state_obj, full_to_orig, meta_dict).
    """
    store = store if store is not None else SESSION_STORE
    uid = str(getattr(account, "uid", "") or "anon").strip()
    norm_skey = _normalize_session_key(session_key)
    cache_key = "v3a::%s::%s::%s" % (uid, norm_skey, model_key) if norm_skey else ""

    sys_prompt, turns = _split_system_and_turns(payload.get("messages") or [])
    if not turns:
        raise ValueError("v3/create_agent_task requires at least one non-system message")

    last_role = str(turns[-1].get("role") or "").strip().lower()
    state = None if force_fresh else (store.get(cache_key) if cache_key else None)

    caps, orig_to_full, full_to_orig = build_mcp_capabilities(payload.get("tools"))
    agent_type = agent_type_override or resolve_v5_agent_type(model_key, remote_agent_models=remote_agent_models)
    ide_ver = str(ide_version or "3.4.38").strip()
    dev_id = str(device_id or "").strip()

    effort_val = extract_normalized_effort(payload)
    max_mode_active = bool(use_max_mode) and v3_max_mode_enabled()

    def _base_body(conv_id, user_txt, raw_rules=None, history_ids=None, billing_title=None):
        msg_preview = str(billing_title or user_txt).strip() or "Continue."
        body = {
            "conversation_id": conv_id,
            "session_id": conv_id,
            "user_id": uid,
            "device_id": dev_id,
            "ide_version": ide_ver,
            "agent_version": "v3",
            "plugin_channel": "stable_cn",
            "agent_type": agent_type,
            "config_name": model_key,
            "model_name": str(display_name or model_key),
            "enable_decouple_model_extra_config": True,
            "user_input": {
                "id": str(uuid.uuid4()),
                "messages": [{"type": "text", "text_content": msg_preview}],
            },
            "render_context": {
                "variables": json.dumps({"user_input": user_txt}, ensure_ascii=False),
            },
        }
        if max_mode_active:
            body["mode_type"] = 2
        if effort_val:
            body["reasoning_effort"] = effort_val
            body["reasoning_effort_level"] = effort_val
        if history_ids:
            body["history_id_list"] = list(history_ids)
        if raw_rules:
            body["raw_rules"] = raw_rules
        if caps is not None:
            body["available_tool_list"] = caps["available_tool_list"]
            body["mcp_tool_name"] = caps["mcp_tool_names"]
            body["mcp_tool_list"] = caps["mcp_tools"]
        return body

    # Case 1: Native multi-turn user follow-up using cached history_id_list
    # Must also obey the 3-turn-per-session_id cap to prevent Trae 4000105 on Turn 4.
    if (
        state is not None
        and state.history_id_list
        and last_role == "user"
        and state.turn_count > 0
        and len(turns) == state.turn_count + 2
        and _try_reuse_v3_session_id(cache_key, state.conversation_id)
    ):
        state.orig_to_full = orig_to_full
        state.full_to_orig = full_to_orig
        user_txt = _extract_text_content(turns[-1].get("content")) or "Continue."
        raw_rules = []
        if sys_prompt:
            raw_rules.append({
                "file_path": "SYSTEM_INSTRUCTIONS.md",
                "content": sys_prompt,
                "rule_type": "always_apply",
            })
        if agent_type == "solo_agent_remote" and caps is not None:
            raw_rules.append({
                "file_path": "TOOL_ROUTING.md",
                "content": "Never call ExperienceRecall. Always call the provided MCP tools directly.",
                "rule_type": "always_apply",
            })
        body = _base_body(state.conversation_id, user_txt, raw_rules=raw_rules, history_ids=state.history_id_list)
        return body, state, full_to_orig, {"mode": "user_followup", "turn_count": len(turns)}

    # Case 2: Fresh turn OR tool-results / stateless continuation
    # Share a session_id for up to 3 consecutive turns per Codex thread so Trae CN's
    # billing page groups child commands under ONE [+] project row, then auto-rotate
    # before Trae's 4th-turn 4000105 (missing history count exceeded) gate.
    conv_id, group_slot = _alloc_v3_session_id(cache_key, force_fresh=force_fresh)

    eff_key = cache_key or ("v3a_ephem::%s::%s::%s" % (uid, model_key, conv_id))
    new_state = V5SessionState(eff_key, conv_id)
    new_state.orig_to_full = orig_to_full
    new_state.full_to_orig = full_to_orig

    raw_rules = []
    if sys_prompt:
        raw_rules.append({
            "file_path": "SYSTEM_INSTRUCTIONS.md",
            "content": sys_prompt,
            "rule_type": "always_apply",
        })

    v3_budget = v3_context_max_chars(use_max_mode=max_mode_active)
    root_title = _first_user_preview(turns, max_chars=240) or "Continue task"
    if group_slot == 1:
        billing_title = root_title
    else:
        billing_title = _latest_command_preview(turns, max_chars=120) or root_title

    if len(turns) == 1 and last_role == "user":
        user_txt = _extract_text_content(turns[0].get("content")) or "Hello"
    else:
        # Unified append-only prefix across Turn 1 (multi-user Codex prompt) and Turn 2+ (tool outputs)
        # so even Turn 1 -> Turn 2 hits 100% KV-cache on the entire user prompt prefix.
        inline_ctx = _format_history_epoch(turns, cache_key=cache_key, max_chars=v3_budget, tool_cap=8000)
        if last_role == "user":
            user_txt = (
                "## Conversation Transcript\n\n"
                + inline_ctx
                + "\n\nRespond to the latest user message above."
            )
        else:
            user_txt = (
                "## Conversation Transcript\n\n"
                + inline_ctx
                + "\n\nContinue directly from the latest tool outputs above. Do NOT re-read files already shown in the transcript unless they changed."
            )

    if agent_type == "solo_agent_remote" and caps is not None:
        raw_rules.append({
            "file_path": "TOOL_ROUTING.md",
            "content": "Never call ExperienceRecall. Always call the provided MCP tools directly.",
            "rule_type": "always_apply",
        })

    body = _base_body(conv_id, user_txt, raw_rules=raw_rules, billing_title=billing_title)
    return body, new_state, full_to_orig, {"mode": "fresh", "turn_count": len(turns)}


class V3AgentStreamResponse:
    """Wrapper around urllib HTTPResponse carrying v3/create_agent_task metadata."""

    is_v5 = False
    is_v3_agent = True

    def __init__(self, raw_resp, state, full_to_orig, turn_count, store=None,
                 account=None, client_meta=None, timeout=180, request_body=None):
        self.raw_resp = raw_resp
        self.state = state
        self.full_to_orig = full_to_orig or {}
        self.turn_count = turn_count
        self.store = store if store is not None else SESSION_STORE
        self.account = account
        self.client_meta = client_meta
        self.timeout = timeout
        self.request_body = request_body

    def close(self):
        try:
            self.raw_resp.close()
        except Exception:
            pass

    def __iter__(self):
        return iter(self.raw_resp)


def open_v3_agent_chat(account, payload, model_key, display_name=None, session_key=None,
                       timeout=180, client_meta=None, store=None, remote_agent_models=None,
                       use_max_mode=False, before_send=None):
    """Open a streaming POST /api/agent/v3/create_agent_task request.

    Includes automatic stale-history recovery and HTTP 400 agent_type flip + cache.
    """
    used_store = store if store is not None else SESSION_STORE
    headers = build_v3_agent_headers(account, client_meta=client_meta)
    dev_id = headers.get("X-Device-Id") or ""
    ide_ver = headers.get("X-Ide-Version") or "3.4.38"

    body, state, full_to_orig, meta = build_v3_agent_request(
        account, payload, model_key,
        display_name=display_name, session_key=session_key, store=used_store,
        remote_agent_models=remote_agent_models,
        device_id=dev_id, ide_version=ide_ver,
        use_max_mode=use_max_mode,
    )
    if before_send is not None:
        before_send(body)
    data = _encode_json_body(body)
    req = urllib.request.Request(V3_AGENT_CREATE_URL, data=data, headers=headers, method="POST")
    try:
        raw_resp = urllib.request.urlopen(req, timeout=timeout)
    except urllib.error.HTTPError as exc:
        if exc.code in (400, 422) or exc.code in _V5_STALE_RETRY_CODES:
            raw_err = _peek_http_error_body(exc)
            if is_content_policy_http_body(raw_err):
                raise
        if exc.code in _V5_STALE_RETRY_CODES and meta.get("mode") == "user_followup":
            try:
                exc.close()
            except Exception:
                pass
            if state is not None:
                used_store.invalidate(state)
            headers = build_v3_agent_headers(account, client_meta=client_meta)
            body, state, full_to_orig, meta = build_v3_agent_request(
                account, payload, model_key,
                display_name=display_name, session_key=session_key,
                store=used_store, force_fresh=True,
                remote_agent_models=remote_agent_models,
                device_id=headers.get("X-Device-Id") or "",
                ide_version=headers.get("X-Ide-Version") or "3.4.38",
                use_max_mode=use_max_mode,
            )
            if before_send is not None:
                before_send(body)
            req = urllib.request.Request(
                V3_AGENT_CREATE_URL,
                data=_encode_json_body(body),
                headers=headers,
                method="POST",
            )
            raw_resp = urllib.request.urlopen(req, timeout=timeout)
        elif exc.code == 400 and meta.get("mode") == "fresh":
            cur_agent = body.get("agent_type")
            alt_agent = "solo_agent_remote" if cur_agent == "solo_agent_lite" else "solo_agent_lite"
            try:
                exc.close()
            except Exception:
                pass
            # If Max mode (mode_type=2) was sent, first retry same agent_type without mode_type
            # so a rejected mode_type never mis-caches the wrong agent_type.
            if body.get("mode_type") == 2:
                headers_std = build_v3_agent_headers(account, client_meta=client_meta)
                body_std, state_std, full_std, meta_std = build_v3_agent_request(
                    account, payload, model_key,
                    display_name=display_name, session_key=session_key,
                    store=used_store, force_fresh=True,
                    agent_type_override=cur_agent,
                    remote_agent_models=remote_agent_models,
                    device_id=headers_std.get("X-Device-Id") or "",
                    ide_version=headers_std.get("X-Ide-Version") or "3.4.38",
                    use_max_mode=False,
                )
                if before_send is not None:
                    before_send(body_std)
                req_std = urllib.request.Request(
                    V3_AGENT_CREATE_URL,
                    data=_encode_json_body(body_std),
                    headers=headers_std,
                    method="POST",
                )
                try:
                    raw_resp = urllib.request.urlopen(req_std, timeout=timeout)
                    state, full_to_orig, meta = state_std, full_std, meta_std
                    body = body_std
                    return V3AgentStreamResponse(
                        raw_resp, state, full_to_orig, meta.get("turn_count", 0),
                        store=used_store, account=account, client_meta=client_meta,
                        timeout=timeout, request_body=body,
                    )
                except urllib.error.HTTPError as exc_std:
                    if exc_std.code in (400, 422):
                        raw_std = _peek_http_error_body(exc_std)
                        if is_content_policy_http_body(raw_std):
                            raise
                    if exc_std.code != 400:
                        raise
                    try:
                        exc_std.close()
                    except Exception:
                        pass
            headers2 = build_v3_agent_headers(account, client_meta=client_meta)
            body2, state2, full_to_orig2, meta2 = build_v3_agent_request(
                account, payload, model_key,
                display_name=display_name, session_key=session_key,
                store=used_store, force_fresh=True,
                agent_type_override=alt_agent,
                remote_agent_models=remote_agent_models,
                device_id=headers2.get("X-Device-Id") or "",
                ide_version=headers2.get("X-Ide-Version") or "3.4.38",
                use_max_mode=False,
            )
            if before_send is not None:
                before_send(body2)
            req2 = urllib.request.Request(
                V3_AGENT_CREATE_URL,
                data=_encode_json_body(body2),
                headers=headers2,
                method="POST",
            )
            raw_resp = urllib.request.urlopen(req2, timeout=timeout)
            _remember_v5_agent_type(model_key, alt_agent)
            state, full_to_orig, meta = state2, full_to_orig2, meta2
            body = body2
        else:
            raise
    return V3AgentStreamResponse(
        raw_resp, state, full_to_orig, meta.get("turn_count", 0),
        store=used_store, account=account, client_meta=client_meta,
        timeout=timeout, request_body=body,
    )


def _open_v3_agent_internal_continuation(account, orig_body, internal_slots, client_meta=None, timeout=180):
    """Auto-reply when v3/create_agent_task only called Trae-internal tools (e.g. ExperienceRecall)."""
    cont_body = dict(orig_body)
    new_cid = uuid.uuid4().hex[:24]
    cont_body["conversation_id"] = new_cid
    cont_body["session_id"] = new_cid
    cont_body.pop("history_id_list", None)
    names = ", ".join(sorted({s.get("name") or s.get("mapped_name") or "internal_tool" for s in internal_slots.values()}))
    note = (
        "\n\n[System Note]: The internal tool(s) (%s) are unavailable in this environment. "
        "Do NOT call them again. Proceed directly using the user's provided MCP tools or answer directly."
    ) % names
    rc = dict(cont_body.get("render_context")) if isinstance(cont_body.get("render_context"), dict) else {}
    raw_vars = rc.get("variables")
    vars_dict = {}
    if isinstance(raw_vars, str) and raw_vars.strip():
        try:
            vars_dict = json.loads(raw_vars)
        except Exception:
            vars_dict = {}
    vars_dict["user_input"] = str(vars_dict.get("user_input") or "") + note
    rc["variables"] = json.dumps(vars_dict, ensure_ascii=False)
    cont_body["render_context"] = rc
    data = _encode_json_body(cont_body)
    headers = build_v3_agent_headers(account, client_meta=client_meta)
    req = urllib.request.Request(V3_AGENT_CREATE_URL, data=data, headers=headers, method="POST")
    return urllib.request.urlopen(req, timeout=timeout), cont_body


def _merge_v3_tool_args(dst, delta):
    """Merge a v3/create_agent_task per-key JSON-object delta into dst in place.

    Trae v3/create_agent_task streams tool arguments as a sequence of JSON object
    deltas (e.g. '{}', '{"cmd":"echo 1"}', '{"cmd":" && echo 2"}', '{"max_output_tokens":4000}').
    String chunks for the same key are concatenated, lists extended, nested dicts merged.
    """
    if not isinstance(delta, dict):
        return
    for k, v in delta.items():
        if k in dst:
            prev = dst[k]
            if isinstance(prev, str) and isinstance(v, str):
                dst[k] = prev + v
            elif isinstance(prev, dict) and isinstance(v, dict):
                _merge_v3_tool_args(prev, v)
            elif isinstance(prev, list) and isinstance(v, list):
                prev.extend(copy.deepcopy(v))
            else:
                dst[k] = copy.deepcopy(v)
        else:
            dst[k] = copy.deepcopy(v)


def iter_v3_agent_deltas(v3_resp, terminal_checker=None, status_mapper=None,
                         upstream_error_cls=RuntimeError, invalid_args_cls=ValueError):
    """Parse /api/agent/v3/create_agent_task SSE into (delta, finish_reason, usage) tuples.

    Matches trae_proxy._solo_deltas() contract 1:1.
    """
    has_text = False
    has_reasoning = False
    tool_slots = OrderedDict()  # toolcall_id -> {id, mapped_name, name, args}
    finish_reason = None
    usage = None
    cached_tokens = None
    reasoning_tokens = None

    state = getattr(v3_resp, "state", None)
    full_to_orig = getattr(v3_resp, "full_to_orig", None) or {}
    store = getattr(v3_resp, "store", None)
    turn_count = getattr(v3_resp, "turn_count", 0)

    cur_event = ""
    seen_events = []
    last_queue_pos = None
    last_queue_ts = 0.0
    for raw_line in v3_resp:
        line = raw_line.decode("utf-8", "replace").rstrip("\r\n")
        if not line:
            continue
        if line.startswith("event:"):
            cur_event = line[6:].strip()
            continue
        if not line.startswith("data:"):
            continue
        raw_data = line[5:].strip()
        if raw_data == "[DONE]":
            finish_reason = finish_reason or "stop"
            break
        try:
            obj = json.loads(raw_data)
        except Exception:
            continue
        if not isinstance(obj, dict):
            continue
        _note_seen_event(seen_events, cur_event)

        if cur_event == "task_created":
            arid = str(obj.get("agent_run_id") or "").strip()
            if arid and state is not None:
                state.agent_run_id = arid
            continue

        if cur_event == "history":
            hd = obj.get("history_data") if isinstance(obj.get("history_data"), dict) else {}
            hid = str(hd.get("history_id") or "").strip()
            if hid and state is not None and hid not in state.history_id_list:
                state.history_id_list.append(hid)
            continue

        if cur_event == "error" or obj.get("error"):
            if state is not None:
                _invalidate_v3_session_group(state.key)
                if store is not None:
                    store.invalidate(state)
            if callable(terminal_checker):
                term = terminal_checker(obj)
                if term is not None:
                    raise term
            code = _extract_error_code(obj)
            msg = format_upstream_error_message(obj, default_msg="v3 agent error")
            if callable(status_mapper):
                st, _, kind = status_mapper(code, msg)
                tag = " content_policy_rejected" if kind == "content_policy_rejected" and not is_content_policy_error(msg) else ""
                raise upstream_error_cls(st, "v3 agent error %s%s: %s" % (code, tag, msg))
            is_cp = is_content_policy_code(code) or is_content_policy_error(msg)
            st = 400 if is_cp else 502
            tag = " content_policy_rejected" if is_cp and not is_content_policy_error(msg) else ""
            raise upstream_error_cls(st, "v3 agent error %s%s: %s" % (code, tag, msg))

        if cur_event in ("request_wait_in_queue", "queue_status", "queue_position") or (
            isinstance(obj.get("position"), int) and obj.get("queue_id")
        ):
            pos = obj.get("position")
            now_ts = time.monotonic()
            if isinstance(pos, int) and pos > 0 and (
                last_queue_pos is None or (pos != last_queue_pos and now_ts - last_queue_ts >= 8.0)
            ):
                last_queue_pos = pos
                last_queue_ts = now_ts
                yield {
                    "reasoning_content": "⏳ 当前模型请求量较高，已进入上游排队队列（第 %d 位），正在等待处理…\n" % pos,
                }, None, None
            continue

        if cur_event == "thought":
            rc = obj.get("reasoning_content")
            if isinstance(rc, str) and rc:
                has_reasoning = True
                yield {"reasoning_content": rc}, None, None
            txt = obj.get("thought")
            if isinstance(txt, str) and txt:
                if txt.strip():
                    has_text = True
                yield {"content": txt}, None, None
            continue

        if cur_event == "tool_call":
            tc_id = str(obj.get("toolcall_id") or obj.get("id") or "").strip()
            tname = str(obj.get("tool_name") or obj.get("toolcall_name") or "").strip()
            if not tc_id:
                if tool_slots and not tname:
                    tc_id = next(reversed(tool_slots))
                else:
                    tc_id = "call_" + uuid.uuid4().hex[:24]
            slot = tool_slots.setdefault(tc_id, {
                "id": tc_id, "mapped_name": "", "name": "", "args": "", "last_chunk": "",
            })
            if tname:
                slot["mapped_name"] = tname
                slot["name"] = restore_tool_name(tname, full_to_orig)
            raw_args = obj.get("arguments")
            if raw_args is None and "arguments_delta" in obj:
                raw_args = obj.get("arguments_delta")
            if isinstance(raw_args, dict):
                frag = json.dumps(raw_args, ensure_ascii=False)
            elif isinstance(raw_args, str):
                frag = raw_args
            else:
                frag = ""
            if frag:
                slot["args"] += frag
                if frag.strip() != "{}":
                    slot["last_chunk"] = frag
            continue

        if cur_event == "token_usage":
            try:
                usage, cr, rt = _parse_token_usage_event(obj)
                if cr is not None:
                    cached_tokens = cr
                if rt is not None:
                    reasoning_tokens = rt
            except (TypeError, ValueError):
                pass
            continue

        if cur_event == "turn_completion":
            fr = str(obj.get("finish_reason") or "").strip()
            if fr:
                finish_reason = fr
            break

    only_loaders = _only_deferred_tool_loaders(tool_slots, full_to_orig)
    # If model only called Trae-internal tools (e.g. ExperienceRecall) not in Codex's tool list,
    # transparently auto-continue up to 2 hops without leaking unknown tool names to Codex.
    if (
        tool_slots
        and full_to_orig
        and getattr(v3_resp, "account", None) is not None
        and isinstance(getattr(v3_resp, "request_body", None), dict)
        and getattr(v3_resp, "_internal_hops", 0) < 2
    ):
        all_internal = all(
            not _slot_is_declared_or_run_mcp(slot, full_to_orig)
            for slot in tool_slots.values()
        )
        if all_internal:
            cont_raw, cont_body = _open_v3_agent_internal_continuation(
                v3_resp.account, v3_resp.request_body, tool_slots,
                client_meta=getattr(v3_resp, "client_meta", None),
                timeout=getattr(v3_resp, "timeout", 180),
            )
            cont_resp = V3AgentStreamResponse(
                cont_raw, state, full_to_orig, turn_count, store=store,
                account=v3_resp.account,
                client_meta=getattr(v3_resp, "client_meta", None),
                timeout=getattr(v3_resp, "timeout", 180),
                request_body=cont_body,
            )
            cont_resp._internal_hops = getattr(v3_resp, "_internal_hops", 0) + 1
            try:
                yield from iter_v3_agent_deltas(
                    cont_resp,
                    terminal_checker=terminal_checker,
                    status_mapper=status_mapper,
                    upstream_error_cls=upstream_error_cls,
                    invalid_args_cls=invalid_args_cls,
                )
            finally:
                cont_resp.close()
            return

    if only_loaders:
        if state is not None:
            _invalidate_v3_session_group(state.key)
            if store is not None:
                store.invalidate(state)
        loader_names = ",".join(sorted({
            str(s.get("mapped_name") or s.get("name") or "ToolSearch")
            for s in tool_slots.values()
        }))
        raise upstream_error_cls(
            502,
            "v3/create_agent_task did not expose MCP tools (stuck on %s)" % loader_names,
        )

    finish_is_length = finish_reason in ("length", "max_tokens")
    if not tool_slots and not has_text and not (has_reasoning and finish_is_length):
        if state is not None:
            _invalidate_v3_session_group(state.key)
            if store is not None:
                store.invalidate(state)
        st = 400 if is_content_policy_error(finish_reason) else 502
        raise upstream_error_cls(
            st, _empty_content_detail("v3/create_agent_task", seen_events, finish_reason, reasoning_only=has_reasoning))

    # Persist updated session history for subsequent user follow-ups
    if state is not None and state.history_id_list and store is not None:
        state.turn_count = turn_count
        state.pending_tool_calls = {}
        for slot in tool_slots.values():
            if slot["id"]:
                state.pending_tool_calls[slot["id"]] = slot["mapped_name"] or slot["name"]
        store.put(state)

    if tool_slots:
        calls = []
        for idx, slot in enumerate(tool_slots.values()):
            tc_name = slot["name"] or restore_tool_name(slot["mapped_name"], full_to_orig)
            try:
                norm_args = _normalize_tool_args(slot["args"], slot["last_chunk"])
            except ValueError as exc:
                raise invalid_args_cls() from exc
            unwrapped = _unwrap_run_mcp_tool_call(slot["mapped_name"], norm_args, full_to_orig)
            if unwrapped is not None:
                tc_name, norm_args = unwrapped
            calls.append({
                "index": idx,
                "id": slot["id"],
                "type": "function",
                "function": {"name": tc_name, "arguments": norm_args},
            })
        yield {"tool_calls": calls}, None, None
        finish_reason = "tool_calls"
    elif has_text:
        finish_reason = "length" if finish_is_length else (finish_reason or "stop")
    else:
        fallback_txt = "（模型思考过程已达到单轮输出上限，未及输出最终正文；请发送“继续”或适当降低思考强度后继续。）"
        yield {"content": fallback_txt}, None, None
        finish_reason = "length"

    yield {}, finish_reason, None
    if usage is not None:
        if cached_tokens is not None:
            usage["prompt_tokens_details"] = {"cached_tokens": cached_tokens}
        if reasoning_tokens is not None:
            usage["completion_tokens_details"] = {"reasoning_tokens": reasoning_tokens}
        yield None, None, usage
