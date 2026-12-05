from __future__ import annotations
import json
import os
from typing import Any, Dict, Iterator, List, Optional, Tuple
from ..model import Attachment, Session, Tokens, Turn, parse_ts
from ._lines import note_lines
from ._common import (DEFAULT_TOOL_RESULT_CHARS, as_uuid, bump, encode_project_dir, iter_jsonl, json_size, make_tool,
                      set_command, set_text)
SOURCE = "qwen_code"
NEVER_READ = ("settings.json", "oauth_creds.json", "installation_id", "QWEN.md")
REAL = ("user", "assistant", "tool_result")
def _expand(path: str) -> str:
    return os.path.expanduser(path) if path == "~" or path.startswith(("~/", "~\\")) else path
def qwen_home() -> str:
    return _expand(os.environ.get("QWEN_RUNTIME_DIR") or os.environ.get("QWEN_HOME") or "~/.qwen")
def _homes() -> List[str]:
    out: List[str] = []
    for h in (qwen_home(), _expand(os.environ.get("QWEN_HOME") or "~/.qwen"), os.path.expanduser("~/.qwen")):
        if h not in out:
            out.append(h)
    return out
def _is_legacy_name(n: str) -> bool:
    return n.startswith("session-") and n.endswith(".json")
def session_files(home: Optional[str] = None) -> List[Tuple[str, str]]:
    out: List[Tuple[str, str]] = []
    seen = set()
    for base in ([home] if home else _homes()):
        for top in ("projects", "tmp"):
            root = os.path.join(base, top)
            try:
                projects = sorted(os.listdir(root))
            except OSError:
                continue
            for p in projects:
                chats = os.path.join(root, p, "chats")
                try:
                    names = sorted(os.listdir(chats))
                except OSError:
                    continue
                for n in names:
                    if n.endswith(".jsonl"):
                        sid = n[:-6]
                    elif _is_legacy_name(n):
                        sid = n[:-5]
                    else:
                        continue
                    fp = os.path.join(chats, n)
                    key = os.path.realpath(fp)
                    if key not in seen and os.path.isfile(fp):
                        seen.add(key)
                        out.append((sid, fp))
    return out
def _parts(rec: Dict[str, Any]) -> List[Dict[str, Any]]:
    m = rec.get("message")
    if isinstance(m, dict) and isinstance(m.get("parts"), list):
        return [p for p in m["parts"] if isinstance(p, dict)]
    return []
def _tokens(u: Any) -> Optional[Tokens]:
    if not isinstance(u, dict):
        return None
    prompt = int(u.get("promptTokenCount") or 0)
    cached = int(u.get("cachedContentTokenCount") or 0)
    tk = Tokens(input=max(0, prompt - cached), output=int(u.get("candidatesTokenCount") or 0)
                + int(u.get("thoughtsTokenCount") or 0), cache_read=cached)
    return tk if tk.total else None
def _active_branch(recs: List[Dict[str, Any]]) -> Optional[set]:
    by_id = {r.get("uuid"): r for r in recs if r.get("uuid")}
    tail = next((r for r in reversed(recs) if r.get("type") in REAL and r.get("uuid")), None)
    keep = set()
    cur = tail
    guard = 0
    while cur is not None and guard < 1000000:
        keep.add(cur.get("uuid"))
        cur = by_id.get(cur.get("parentUuid"))
        guard += 1
    return keep
def _legacy_text(content: Any) -> str:
    if isinstance(content, str):
        return content
    if isinstance(content, dict):
        return content["text"] if isinstance(content.get("text"), str) else ""
    if isinstance(content, list):
        return "\n".join(x for x in (_legacy_text(c) for c in content) if x)
    return ""
def _legacy_result_text(result: Any) -> Tuple[str, bool]:
    parts = result if isinstance(result, list) else [result]
    texts: List[str] = []
    err = False
    for p in parts:
        fr = p.get("functionResponse") if isinstance(p, dict) else None
        if isinstance(fr, dict):
            body = fr.get("response") if isinstance(fr.get("response"), dict) else {}
            if body.get("error"):
                err = True
            texts.append(str(body.get("output") or body.get("error") or ""))
        else:
            texts.append(_legacy_text(p))
    return "\n".join(t for t in texts if t), err
def _parse_legacy(path: str, *, keep_text: bool, tool_result_chars: Optional[int]) -> Session:
    warnings: List[str] = []
    doc: Dict[str, Any] = {}
    try:
        with open(path, "r", encoding="utf-8", errors="replace") as fh:
            v = json.load(fh)
        doc = v if isinstance(v, dict) else {}
    except (OSError, ValueError):
        warnings.append("session file unreadable")
    file_id = os.path.basename(path)[:-5]
    sid = as_uuid(doc.get("sessionId"), "qwen_code", file_id)
    s = Session(id=sid, source=SOURCE)
    types: Dict[str, int] = {}
    n = 0
    def add(role: str, kind: str, stamp: Any, mid: Any = None) -> Turn:
        nonlocal n
        n += 1
        t = Turn(id="#%d" % n, role=role, kind=kind, timestamp=parse_ts(stamp), message_id=str(mid or "") or None)
        s.turns.append(t)
        return t
    msgs = doc.get("messages") if isinstance(doc.get("messages"), list) else []
    for m in msgs:
        if not isinstance(m, dict):
            continue
        typ = str(m.get("type") or "")
        bump(types, typ)
        if typ == "user":
            text = _legacy_text(m.get("content"))
            if text.strip():
                t = add("user", "command" if text.lstrip().startswith("/") else "prompt", m.get("timestamp"), m.get("id"))
                set_text(t, text, keep_text=keep_text)
        elif typ == "qwen":
            first: Optional[Turn] = None
            for th in m.get("thoughts") or []:
                if isinstance(th, dict):
                    x = add("assistant", "thinking", th.get("timestamp") or m.get("timestamp"), m.get("id"))
                    x.char_count = len(str(th.get("description") or "")) + len(str(th.get("subject") or ""))
                    first = first or x
            text = _legacy_text(m.get("content"))
            if text.strip():
                r = add("assistant", "response", m.get("timestamp"), m.get("id"))
                set_text(r, text, keep_text=keep_text)
                r.model = m.get("model") if isinstance(m.get("model"), str) else None
                first = first or r
            for tc in m.get("toolCalls") or []:
                if not isinstance(tc, dict):
                    continue
                cid = str(tc.get("id") or "") or None
                c = add("assistant", "tool_call", tc.get("timestamp") or m.get("timestamp"), m.get("id"))
                c.tool = make_tool(tc.get("name"), call_id=cid, args=tc.get("args"))
                c.char_count = json_size(tc.get("args"))
                note_lines(c, tc.get("name"), tc.get("args"))
                c.model = m.get("model") if isinstance(m.get("model"), str) else None
                first = first or c
                if tc.get("result") is not None or tc.get("status") in ("success", "error", "cancelled"):
                    r = add("tool_result", "tool_result", tc.get("timestamp") or m.get("timestamp"), m.get("id"))
                    r.tool = make_tool(tc.get("name"), call_id=cid)
                    r.tool.category = c.tool.category
                    body, err = _legacy_result_text(tc.get("result"))
                    r.tool.is_error = err or tc.get("status") == "error"
                    r.tool.is_rejected = tc.get("status") == "cancelled"
                    set_text(r, body, keep_text=keep_text, limit=tool_result_chars)
            tk = m.get("tokens")
            if isinstance(tk, dict):
                cached = int(tk.get("cached") or 0)
                tok = Tokens(input=max(0, int(tk.get("input") or 0) - cached),
                             output=int(tk.get("output") or 0) + int(tk.get("thoughts") or 0), cache_read=cached)
                if tok.total:
                    first = first or add("assistant", "response", m.get("timestamp"), m.get("id"))
                    first.tokens = tok
    for i, t in enumerate(s.turns):
        t.id = "%s#%d" % (sid, i + 1)
    stamps = [t.timestamp for t in s.turns if t.timestamp is not None]
    s.started_at = parse_ts(doc.get("startTime")) or (min(stamps) if stamps else None)
    s.ended_at = parse_ts(doc.get("lastUpdated")) or (max(stamps) if stamps else None)
    s.metadata.update({"event_types": types, "file_id": file_id, "layout": "session-json",
                       "project_hash": doc.get("projectHash")})
    s.warnings.extend(warnings)
    return s
def parse_qwen_session(path: str, *, keep_text: bool = True,
                       tool_result_chars: Optional[int] = DEFAULT_TOOL_RESULT_CHARS) -> Session:
    if path.endswith(".json"):
        return _parse_legacy(path, keep_text=keep_text, tool_result_chars=tool_result_chars)
    warnings: List[str] = []
    recs = list(iter_jsonl(path, warnings))
    file_id = os.path.basename(path)[:-6]
    sess_id = next((str(r["sessionId"]) for r in recs if r.get("sessionId")), file_id)
    sid = as_uuid(sess_id, "qwen_code", file_id)
    s = Session(id=sid, source=SOURCE)
    types: Dict[str, int] = {}
    if any(r.get("subtype") == "rewind" for r in recs):
        keep = _active_branch(recs)
        recs = [r for r in recs if r.get("type") not in REAL or r.get("uuid") in keep]
        s.metadata["rewound"] = True
    calls: Dict[str, Turn] = {}
    n = 0
    versions: List[str] = []
    def add(role: str, kind: str, rec: Dict[str, Any]) -> Turn:
        nonlocal n
        n += 1
        t = Turn(id="#%d" % n, role=role, kind=kind, timestamp=parse_ts(rec.get("timestamp")),
                 message_id=str(rec.get("uuid") or "") or None)
        if role == "assistant":
            t.model = rec.get("model") if isinstance(rec.get("model"), str) else None
        s.turns.append(t)
        return t
    for rec in recs:
        typ = str(rec.get("type") or "")
        sub = str(rec.get("subtype") or "")
        bump(types, "%s:%s" % (typ, sub) if sub else typ)
        if isinstance(rec.get("cwd"), str) and not s.cwd:
            s.cwd = rec["cwd"]
        v = rec.get("version")
        if isinstance(v, str) and v not in versions:
            versions.append(v)
        if isinstance(rec.get("gitBranch"), str):
            s.metadata.setdefault("git_branch", rec["gitBranch"])
        parts = _parts(rec)
        if sub.startswith("managed_session_") and "managed" not in s.metadata:
            s.metadata["managed"] = True
            warnings.append("Managed Session journal: only plain records are read")
        if typ == "user" and sub in ("", "mid_turn_user_message") and rec.get("provenance") != "mod_prompt":
            text = "\n".join(str(p.get("text") or "") for p in parts if "text" in p and not p.get("thought"))
            if not text.strip() and not parts:
                continue
            t = add("user", "prompt", rec)
            set_text(t, text, keep_text=keep_text)
            for p in parts:
                if isinstance(p.get("inlineData"), dict) or isinstance(p.get("fileData"), dict):
                    t.attachments.append(Attachment(kind="image" if "image" in str(
                        (p.get("inlineData") or p.get("fileData") or {}).get("mimeType")) else "file"))
        elif typ == "system" and sub == "slash_command":
            payload = rec.get("systemPayload") if isinstance(rec.get("systemPayload"), dict) else {}
            if payload.get("phase") == "result" or payload.get("hiddenInvocation"):
                continue
            raw = payload.get("rawCommand") or payload.get("command") or "/?"
            t = add("user", "command", rec)
            set_command(t, str(raw) if str(raw).startswith("/") else "/" + str(raw), keep_text=keep_text)
        elif typ == "system" and sub == "chat_compression":
            c = add("system", "compaction", rec)
            c.extra.update({"boundary": True, "trigger": "qwen_code"})
        elif typ == "assistant":
            first: Optional[Turn] = None
            for p in parts:
                if p.get("thought") and "text" in p:
                    th = add("assistant", "thinking", rec)
                    th.char_count = len(str(p.get("text") or ""))
                    first = first or th
                elif "text" in p and str(p.get("text") or "").strip():
                    r = add("assistant", "response", rec)
                    set_text(r, str(p["text"]), keep_text=keep_text)
                    first = first or r
                elif isinstance(p.get("functionCall"), dict):
                    fc = p["functionCall"]
                    cid = str(fc.get("id") or "") or None
                    c = add("assistant", "tool_call", rec)
                    c.tool = make_tool(fc.get("name"), call_id=cid, args=fc.get("args"))
                    c.char_count = json_size(fc.get("args"))
                    note_lines(c, fc.get("name"), fc.get("args"))
                    if cid:
                        calls[cid] = c
                    first = first or c
            tk = _tokens(rec.get("usageMetadata"))
            if tk is not None:
                first = first or add("assistant", "response", rec)
                first.tokens = tk
        elif typ == "tool_result":
            res = rec.get("toolCallResult") if isinstance(rec.get("toolCallResult"), dict) else {}
            for p in parts:
                fr = p.get("functionResponse")
                if not isinstance(fr, dict):
                    continue
                cid = str(fr.get("id") or "") or None
                call = calls.get(cid or "")
                r = add("tool_result", "tool_result", rec)
                r.tool = make_tool(call.tool.name if call and call.tool else (fr.get("name") or "unknown"), call_id=cid)
                if call and call.tool:
                    r.tool.category = call.tool.category
                body = fr.get("response") if isinstance(fr.get("response"), dict) else {}
                err = body.get("error") or res.get("error")
                status = str(res.get("status") or "")
                r.tool.is_error = bool(err) or status == "error"
                r.tool.is_rejected = status == "cancelled"
                set_text(r, str(body.get("output") or body.get("error") or ""), keep_text=keep_text,
                         limit=tool_result_chars)
    for i, t in enumerate(s.turns):
        t.id = "%s#%d" % (sid, i + 1)
    stamps = [t.timestamp for t in s.turns if t.timestamp is not None]
    s.started_at = min(stamps) if stamps else None
    s.ended_at = max(stamps) if stamps else None
    s.project = os.path.basename(s.cwd.rstrip("/\\")) if s.cwd else None
    s.metadata.update({"event_types": types, "versions": versions, "file_id": file_id,
                       "encoded_project_dir": encode_project_dir(s.cwd)})
    s.warnings.extend(warnings)
    return s
def iter_sessions(home: Optional[str] = None, **kwargs: Any) -> Iterator[Session]:
    for _sid, p in session_files(home):
        yield parse_qwen_session(p, **kwargs)
__all__ = ["parse_qwen_session", "session_files", "qwen_home", "iter_sessions", "SOURCE", "NEVER_READ"]
