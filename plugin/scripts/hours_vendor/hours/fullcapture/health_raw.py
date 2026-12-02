from __future__ import annotations
from typing import Any, Callable, Dict, Iterable, Iterator, List, Optional, Tuple
from ..grader.health import RESTRICTED_PH, health_text
REMOVED = {"hours_removed": True}
VERSION = "segments-2"
_CC_SYSTEM_PREFIXES = ("<local-command-stdout>", "<local-command-stderr>", "<local-command-caveat>", "<bash-stdout>",
                       "<bash-stderr>", "<task-notification>",
                       "This session is being continued from a previous conversation")
_CODEX_INJECTED = ("<environment_context>", "<user_instructions>", "# AGENTS.md instructions",
                   "<permissions instructions>", "<turn_aborted>", "<developer", "<system")
def _blocks_text(content: Any, kinds: Tuple[str, ...]) -> str:
    if isinstance(content, str):
        return content
    out: List[str] = []
    if isinstance(content, list):
        for b in content:
            if isinstance(b, dict) and b.get("type") in kinds and isinstance(b.get("text"), str):
                out.append(b["text"])
    return "\n".join(out)
def cc_is_prompt(rec: Dict[str, Any]) -> bool:
    if rec.get("type") != "user" or rec.get("isMeta") or rec.get("isCompactSummary"):
        return False
    msg = rec.get("message") if isinstance(rec.get("message"), dict) else {}
    content = msg.get("content")
    if isinstance(content, list) and any(isinstance(b, dict) and b.get("type") == "tool_result" for b in content):
        return False
    text = _blocks_text(content, ("text",)).lstrip()
    if not text:
        return False
    return not text.startswith(_CC_SYSTEM_PREFIXES)
def cc_prose(rec: Dict[str, Any]) -> str:
    msg = rec.get("message") if isinstance(rec.get("message"), dict) else {}
    if rec.get("type") == "assistant":
        return _blocks_text(msg.get("content"), ("text",))
    if cc_is_prompt(rec):
        return _blocks_text(msg.get("content"), ("text",))
    return ""
def _codex_msg(rec: Dict[str, Any]) -> Dict[str, Any]:
    p = rec.get("payload") if isinstance(rec.get("payload"), dict) else rec
    return p if isinstance(p, dict) and p.get("type") == "message" else {}
def codex_is_prompt(rec: Dict[str, Any]) -> bool:
    m = _codex_msg(rec)
    if m.get("role") != "user":
        return False
    text = _blocks_text(m.get("content"), ("input_text", "text")).lstrip()
    return bool(text) and not text.startswith(_CODEX_INJECTED)
def codex_prose(rec: Dict[str, Any]) -> str:
    m = _codex_msg(rec)
    if m.get("role") == "assistant":
        return _blocks_text(m.get("content"), ("output_text", "text"))
    if codex_is_prompt(rec):
        return _blocks_text(m.get("content"), ("input_text", "text"))
    return ""
def chat_is_prompt(msg: Dict[str, Any]) -> bool:
    role = msg.get("sender") or ((msg.get("author") or {}).get("role") if isinstance(msg.get("author"), dict) else None)
    return role in ("human", "user")
def chat_prose(msg: Dict[str, Any]) -> str:
    parts: List[str] = []
    if isinstance(msg.get("text"), str):
        parts.append(msg["text"])
    if isinstance(msg.get("message"), str):
        parts.append(msg["message"])
    content = msg.get("content")
    if isinstance(content, list):
        for b in content:
            if isinstance(b, dict) and isinstance(b.get("text"), str):
                parts.append(b["text"])
    elif isinstance(content, dict):
        for p in content.get("parts") or []:
            if isinstance(p, str):
                parts.append(p)
    return "\n".join(parts)
def history_is_prompt(rec: Dict[str, Any]) -> bool:
    return True
def history_prose(rec: Dict[str, Any]) -> str:
    parts: List[str] = [rec["display"]] if isinstance(rec.get("display"), str) else []
    pasted = rec.get("pastedContents")
    if isinstance(pasted, dict):
        for v in pasted.values():
            if isinstance(v, dict) and isinstance(v.get("content"), str):
                parts.append(v["content"])
    return "\n".join(parts)
PROSE_CAP = 1 << 20
DESKTOP_CONFIG_KEYS = frozenset({"remoteMcpServersConfig", "enabledMcpTools", "toolSurfaceSnapshot",
                                 "promptAppendSnapshot", "pendingSystemReminder", "sessionPermissionUpdates",
                                 "alwaysAllowedReasons"})
def all_strings(rec: Any, skip: frozenset = frozenset()) -> str:
    out: List[str] = []
    n = 0
    stack = [rec]
    while stack and n < PROSE_CAP:
        o = stack.pop()
        if isinstance(o, str):
            out.append(o)
            n += len(o)
        elif isinstance(o, dict):
            stack.extend(v for k, v in o.items() if k != "hours_bytes" and k not in skip)
        elif isinstance(o, list):
            stack.extend(o)
    return "\n".join(out)[:PROSE_CAP]
def desktop_prose(rec: Any) -> str:
    return all_strings(rec, DESKTOP_CONFIG_KEYS)
def _never(rec: Dict[str, Any]) -> bool:
    return False
def _always(rec: Dict[str, Any]) -> bool:
    return True
ADAPTERS: Dict[str, Tuple[Callable[[Dict[str, Any]], bool], Callable[[Dict[str, Any]], str]]] = {
    "file": (_never, all_strings),
    "line": (_always, all_strings),
    "desktop_session": (_always, desktop_prose),
    "claude_code": (cc_is_prompt, cc_prose), "codex": (codex_is_prompt, codex_prose),
    "chat": (chat_is_prompt, chat_prose), "history": (history_is_prompt, history_prose)}
def _has_restricted(o: Any) -> bool:
    if isinstance(o, str):
        return "<RESTRICTED_" in o and bool(RESTRICTED_PH.search(o))
    if isinstance(o, dict):
        return any(_has_restricted(v) for v in o.values())
    if isinstance(o, list):
        return any(_has_restricted(v) for v in o)
    return False
class Segmenter:
    def __init__(self, kind: str) -> None:
        self.is_prompt, self.prose = ADAPTERS[kind]
        self.buf: List[Any] = []
        self.flagged = False
        self.removed = 0
    def _flush(self) -> Iterator[Any]:
        if self.buf:
            if self.flagged:
                self.removed += 1
                yield dict(REMOVED)
            else:
                yield from self.buf
        self.buf, self.flagged = [], False
    def feed(self, rec: Any) -> Iterator[Any]:
        if isinstance(rec, dict) and self.is_prompt(rec):
            yield from self._flush()
        self.buf.append(rec)
        if not self.flagged and isinstance(rec, dict):
            self.flagged = health_text(self.prose(rec)) or _has_restricted(rec)
        elif not self.flagged and isinstance(rec, str):
            self.flagged = _has_restricted(rec)
    def close(self) -> Iterator[Any]:
        yield from self._flush()
def remove_segments(records: Iterable[Any], kind: str) -> Tuple[List[Any], int]:
    seg = Segmenter(kind)
    out: List[Any] = []
    for r in records:
        out.extend(seg.feed(r))
    out.extend(seg.close())
    return out, seg.removed
def check_record(rec: Any) -> Tuple[Any, int]:
    out, removed = remove_segments([rec], "line")
    return (out[0] if out else dict(REMOVED)), removed
