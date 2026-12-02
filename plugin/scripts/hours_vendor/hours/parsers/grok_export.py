from __future__ import annotations
import codecs
import io
import json
import os
import re
import zipfile
from dataclasses import dataclass, field
from typing import IO, Any, Dict, Iterator, List, Optional, Sequence, Tuple, Union
from ..model import Attachment, Session, Turn, parse_ts
from ._common import DEFAULT_TOOL_RESULT_CHARS, as_uuid, bump, make_tool, set_text, strip_data_uris
from .chatgpt_export import _tree
from .claude_export import ItemTooLarge, iter_json_items, max_item_chars
SOURCE = "grok"
FILE_NAME = "prod-grok-backend.json"
SURFACES = {"grok_in_x": "x", "standalone": "grok_app"}
@dataclass
class GrokExport:
    sessions: List[Session] = field(default_factory=list)
    files_seen: List[str] = field(default_factory=list)
    warnings: List[str] = field(default_factory=list)
    skipped: Dict[str, int] = field(default_factory=dict)
def is_grok_name(name: str) -> bool:
    return os.path.basename(str(name).replace("\\", "/")).lower() == FILE_NAME
def looks_like_grok(obj: Any) -> bool:
    return isinstance(obj, dict) and isinstance(obj.get("conversation"), dict) and isinstance(obj.get("responses"), list)
HEAD_RE = re.compile(r'^\s*\{\s*"conversations"\s*:\s*\[\s*\{\s*"conversation"\s*:\s*\{')
def looks_like_grok_head(text: str) -> bool:
    t = text.lstrip("﻿")
    return bool(HEAD_RE.match(t) or re.match(r'^\s*\[\s*\{\s*"conversation"\s*:\s*\{', t))
class _Prefixed(io.RawIOBase):
    def __init__(self, prefix: bytes, fh: IO[bytes]):
        self._pre, self._fh = prefix, fh
    def readable(self) -> bool:
        return True
    def read(self, size: int = -1) -> bytes:
        if self._pre:
            if size is None or size < 0:
                out, self._pre = self._pre + self._fh.read(), b""
                return out
            out, self._pre = self._pre[:size], self._pre[size:]
            return out
        return self._fh.read(size)
    def readinto(self, b) -> int:
        data = self.read(len(b))
        b[:len(data)] = data
        return len(data)
def iter_conversations(fh: IO[bytes], chunk_size: int = 1 << 20, max_item: Optional[int] = None) -> Iterator[Any]:
    max_item = max_item_chars() if max_item is None else int(max_item)
    dec = codecs.getincrementaldecoder("utf-8-sig")(errors="replace")
    jd = json.JSONDecoder()
    state = {"buf": "", "eof": False}
    def fill() -> bool:
        if state["eof"]:
            return False
        chunk = fh.read(chunk_size)
        if not chunk:
            state["buf"] += dec.decode(b"", final=True)
            state["eof"] = True
            return False
        state["buf"] += dec.decode(chunk)
        return True
    def need(pos: int) -> bool:
        while len(state["buf"]) <= pos:
            if not fill():
                return False
        return True
    def skip_ws(pos: int) -> int:
        while True:
            if not need(pos):
                return pos
            if state["buf"][pos] in " \t\r\n":
                pos += 1
                continue
            return pos
    def decode_at(pos: int) -> Tuple[Any, int]:
        while True:
            try:
                return jd.raw_decode(state["buf"], pos)
            except ValueError:
                if state["eof"]:
                    raise
                if len(state["buf"]) - pos > max_item:
                    raise ItemTooLarge("item")
                target = min(2 * max(len(state["buf"]) - pos, chunk_size), max_item + 1)
                while len(state["buf"]) - pos < target and fill():
                    pass
    pos = skip_ws(0)
    if not need(pos):
        return
    first = state["buf"][pos]
    if first == "[":
        rest = state["buf"][pos:].encode("utf-8")
        yield from iter_json_items(_Prefixed(rest, fh), chunk_size=chunk_size, max_item=max_item)
        return
    if first != "{":
        raise ValueError("not a JSON array or object")
    pos += 1
    while True:
        pos = skip_ws(pos)
        if not need(pos):
            raise ValueError("truncated object")
        ch = state["buf"][pos]
        if ch == ",":
            pos += 1
            continue
        if ch == "}":
            return
        key, pos = decode_at(pos)
        pos = skip_ws(pos)
        if not need(pos) or state["buf"][pos] != ":":
            raise ValueError("bad object")
        pos = skip_ws(pos + 1)
        if not need(pos):
            raise ValueError("truncated object")
        if key == "conversations" and state["buf"][pos] == "[":
            rest = state["buf"][pos:].encode("utf-8")
            yield from iter_json_items(_Prefixed(rest, fh), chunk_size=chunk_size, max_item=max_item)
            return
        _val, pos = decode_at(pos)
        state["buf"], pos = state["buf"][pos:], 0
def response_time(value: Any) -> Optional[Any]:
    if isinstance(value, dict):
        value = value.get("$date", value.get("$numberLong"))
        if isinstance(value, dict):
            value = value.get("$numberLong")
    if isinstance(value, str) and value.strip().lstrip("-").isdigit():
        value = int(value.strip())
    if isinstance(value, bool):
        return None
    return parse_ts(value)
def _seconds(value: Any) -> float:
    d = response_time(value)
    return d.timestamp() if d is not None else 0.0
def _is_human(r: Dict[str, Any]) -> bool:
    return str(r.get("sender") or "").strip().lower() in ("human", "user")
def _attachments(r: Dict[str, Any]) -> List[Attachment]:
    out = [Attachment(kind="file") for a in (r.get("file_attachments") or []) if isinstance(a, (str, dict))]
    media = r.get("media_types") if isinstance(r.get("media_types"), list) else []
    if any(str(m).lower() == "audio" for m in media):
        out.append(Attachment(kind="voice"))
    return out
def _tool_cards(r: Dict[str, Any]) -> List[Tuple[str, str, Any, Optional[str]]]:
    out: List[Tuple[str, str, Any, Optional[str]]] = []
    for st in r.get("steps") or []:
        if not isinstance(st, dict):
            continue
        results: Dict[str, Any] = {}
        for res in st.get("tool_usage_results") or []:
            if isinstance(res, dict) and res.get("tool_usage_card_id"):
                results[str(res["tool_usage_card_id"])] = res.get("result")
        for card in st.get("tool_usage_cards") or []:
            if not isinstance(card, dict):
                continue
            tool = card.get("tool")
            if isinstance(tool, dict) and len(tool) == 1:
                name, args = next(iter(tool.items()))
            else:
                name, args = "tool", tool
            cid = str(card.get("tool_usage_card_id") or "")
            res = results.get(cid)
            text = res if isinstance(res, str) else (json.dumps(res, ensure_ascii=False) if res is not None else None)
            out.append((str(name), cid, args, text))
    return out
def _thinking_chars(r: Dict[str, Any]) -> int:
    n = len(r["thinking_trace"]) if isinstance(r.get("thinking_trace"), str) else 0
    for a in r.get("agent_thinking_traces") or []:
        if isinstance(a, dict) and isinstance(a.get("thinking_trace"), str):
            n += len(a["thinking_trace"])
    return n
def conversation_to_session(item: Dict[str, Any], *, keep_text: bool = True,
                            tool_result_chars: Optional[int] = DEFAULT_TOOL_RESULT_CHARS) -> Session:
    conv = item.get("conversation") if isinstance(item.get("conversation"), dict) else {}
    resps: Dict[str, Dict[str, Any]] = {}
    for i, w in enumerate(item.get("responses") or []):
        r = w.get("response") if isinstance(w, dict) and isinstance(w.get("response"), dict) else None
        if r is None:
            continue
        rid = str(r.get("_id") or "") or "r%d" % i
        resps.setdefault(rid, r)
    raw_id = conv.get("id")
    sid = as_uuid(raw_id, "grok", raw_id or json.dumps(sorted(resps.keys()))[:2000], conv.get("create_time"))
    s = Session(id=sid, source=SOURCE, title=conv.get("title") or None, started_at=parse_ts(conv.get("create_time")))
    mapping = {k: {"parent": r.get("parent_response_id"), "message": {"create_time": _seconds(r.get("create_time"))}}
               for k, r in resps.items()}
    order, main, counts = _tree(mapping, conv.get("leaf_response_id") or None)
    roles: Dict[str, int] = {}
    apps: Dict[str, int] = {}
    models: Dict[str, int] = {}
    n = 0
    last_ts = s.started_at
    def add(role: str, kind: str, k: str, r: Dict[str, Any]) -> Turn:
        nonlocal n, last_ts
        n += 1
        t = Turn(id="%s#%s" % (k, n), role=role, kind=kind, timestamp=response_time(r.get("create_time")),
                 message_id=k, on_main_branch=k in main, parent_id=mapping[k]["parent"])
        if t.timestamp is not None and (last_ts is None or t.timestamp > last_ts):
            last_ts = t.timestamp
        s.turns.append(t)
        return t
    for k in order:
        r = resps.get(k)
        if r is None:
            continue
        human = _is_human(r)
        bump(roles, "human" if human else "assistant")
        md = r.get("metadata") if isinstance(r.get("metadata"), dict) else {}
        rm = md.get("request_metadata") if isinstance(md.get("request_metadata"), dict) else {}
        if isinstance(rm.get("source"), str) and rm["source"]:
            bump(apps, rm["source"][:20])
        text, n_media = strip_data_uris(r["message"] if isinstance(r.get("message"), str) else "")
        atts = _attachments(r) + [Attachment(kind="image") for _ in range(n_media)]
        if human:
            if not text.strip() and not atts:
                continue
            t = add("user", "prompt", k, r)
            set_text(t, text, keep_text=keep_text)
            t.attachments = atts
            continue
        parent = resps.get(str(r.get("parent_response_id") or ""))
        model = r.get("model") if isinstance(r.get("model"), str) and r.get("model") else None
        if model is None and parent is not None and isinstance(parent.get("model"), str) and parent.get("model"):
            model = parent["model"]
        if model:
            bump(models, model)
        think = _thinking_chars(r)
        if think:
            t = add("assistant", "thinking", k, r)
            t.char_count = think
            t.model = model
        for name, cid, args, result in _tool_cards(r):
            c = add("assistant", "tool_call", k, r)
            c.tool = make_tool(name, call_id=cid or c.id, args=args if args is not None else {})
            c.model = model
            if result is not None:
                res = add("tool_result", "tool_result", k, r)
                res.tool = make_tool(name, call_id=cid or c.id)
                set_text(res, result, keep_text=keep_text, limit=tool_result_chars)
        if not text.strip() and not atts:
            continue
        t = add("assistant", "response", k, r)
        set_text(t, text, keep_text=keep_text)
        t.attachments = atts
        t.model = model
        if r.get("web_search_results"):
            t.extra["citations"] = len(r["web_search_results"]) if isinstance(r["web_search_results"], list) else 1
        if r.get("partial"):
            t.extra["partial"] = True
    upd = parse_ts(conv.get("modify_time"))
    s.ended_at = max([x for x in (last_ts, upd) if x is not None], default=None)
    created_in = conv.get("creation_source") if isinstance(conv.get("creation_source"), str) else None
    s.metadata.update({
        "message_count": sum(roles.values()), "roles": roles, "tree": counts,
        "grok_surface": SURFACES.get(created_in or "", "unknown"),
        "creation_source": created_in, "apps": apps, "models": models,
        "voice": any(str(m).lower() == "audio" for m in (conv.get("media_types") or [])),
        "starred": bool(conv.get("starred")), "temporary": bool(conv.get("temporary")),
        "id_was_uuid": as_uuid(raw_id, "x") == str(raw_id or "").lower(),
    })
    return s
def _members(path: str, warnings: List[str]) -> Iterator[Tuple[str, Any]]:
    if os.path.isdir(path):
        for dirpath, _dirs, files in os.walk(path):
            for fn in sorted(files):
                full = os.path.join(dirpath, fn)
                yield os.path.relpath(full, path), (lambda p=full: open(p, "rb"))
        return
    if zipfile.is_zipfile(path):
        with zipfile.ZipFile(path) as zf:
            for name in zf.namelist():
                if not name.endswith("/") and not name.startswith("__MACOSX/"):
                    yield name, (lambda z=zf, n=name: z.open(n))
        return
    if os.path.isfile(path):
        yield os.path.basename(path), (lambda p=path: open(p, "rb"))
        return
    warnings.append("input not found")
def parse_grok_export(paths: Union[str, Sequence[str]], *, keep_text: bool = True,
                      tool_result_chars: Optional[int] = DEFAULT_TOOL_RESULT_CHARS) -> GrokExport:
    if isinstance(paths, (str, os.PathLike)):
        paths = [str(paths)]
    out = GrokExport()
    seen: set = set()
    for p in paths:
        single = os.path.isfile(str(p)) and not zipfile.is_zipfile(str(p))
        for name, opener in _members(str(p), out.warnings):
            out.files_seen.append(name)
            if not (is_grok_name(name) or single):
                continue
            try:
                with opener() as fh:
                    for item in iter_conversations(fh):
                        if not looks_like_grok(item):
                            bump(out.skipped, "not_a_conversation")
                            continue
                        cid = str(item["conversation"].get("id") or "")
                        if cid and cid in seen:
                            bump(out.skipped, "duplicate")
                            continue
                        if cid:
                            seen.add(cid)
                        try:
                            out.sessions.append(conversation_to_session(item, keep_text=keep_text,
                                                                        tool_result_chars=tool_result_chars))
                        except Exception as exc:
                            bump(out.skipped, "unreadable")
                            out.warnings.append("conversation skipped: %s" % type(exc).__name__)
            except ValueError as exc:
                out.warnings.append("%s: invalid JSON (%s)" % (os.path.basename(name), type(exc).__name__))
    return out
__all__ = ["parse_grok_export", "conversation_to_session", "iter_conversations", "looks_like_grok",
           "looks_like_grok_head", "is_grok_name", "response_time", "GrokExport", "SOURCE", "FILE_NAME"]
