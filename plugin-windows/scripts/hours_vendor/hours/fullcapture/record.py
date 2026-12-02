from __future__ import annotations
import gzip
import re
import hashlib
import io
import json
import os
from dataclasses import dataclass, field
from datetime import datetime, timezone
from typing import Any, Dict, Iterable, Iterator, List, Optional, Tuple
from . import health_raw
from .outcome import Outcome
from .scrub import PROFILE as SCRUB_PROFILE, FullScrubber
FORMAT = 1
PART_BYTES = 4 * 1024 * 1024
FILE_MAX_BYTES = 64 * 1024 * 1024
ROLE_KIND = {"history": "history", "file": "line", "file_history": "line", "upload": "line", "output": "line",
             "image": "line", "config": "line", "memory": "line", "note": "line",
             "desktop_session": "desktop_session", "table": "line", "prompts": "line"}
TEXT_CHUNK = 64 * 1024
DESKTOP_DROP = frozenset({"promptAppendSnapshot", "pendingSystemReminder"})
_PARA = re.compile(r"(?<=\n\n)")
def text_chunks(text: str) -> List[str]:
    out: List[str] = []
    for part in _PARA.split(text):
        while len(part) > TEXT_CHUNK:
            cut = part.rfind("\n", 0, TEXT_CHUNK)
            cut = cut + 1 if cut > 0 else TEXT_CHUNK
            out.append(part[:cut])
            part = part[cut:]
        if part:
            out.append(part)
    return out or [""]
ZSTD_LEVEL = 9
GZIP_LEVEL = 6
def dumps(obj: Any) -> str:
    return json.dumps(obj, ensure_ascii=False, separators=(",", ":"))
@dataclass
class Built:
    jsonl: bytes
    sha256: str
    source_bytes: int
    lines: int
    removed_segments: int
    scrub: Dict[str, int] = field(default_factory=dict)
    files: List[Dict[str, Any]] = field(default_factory=list)
    outcome: Dict[str, Any] = field(default_factory=dict)
def claude_code_files(main_path: str) -> List[Tuple[str, str, str]]:
    out = [("main.jsonl", "main", main_path)]
    side = main_path[:-len(".jsonl")] if main_path.endswith(".jsonl") else main_path + ".d"
    if os.path.isdir(side):
        found: List[Tuple[str, str, str]] = []
        for dp, dn, fn in os.walk(side):
            dn.sort()
            for f in sorted(fn):
                if f == ".DS_Store":
                    continue
                p = os.path.join(dp, f)
                if not os.path.isfile(p):
                    continue
                rel = os.path.relpath(p, side).replace(os.sep, "/")
                if f.endswith(".json"):
                    role = "meta"
                elif f.endswith(".jsonl"):
                    role = "workflow" if "/workflows/" in "/" + rel else "subagent"
                else:
                    role = "file"
                found.append((rel, role, p))
        out += found
    return out
def file_records(path: str, max_bytes: int = FILE_MAX_BYTES) -> Iterator[Tuple[Any, int]]:
    try:
        size = os.path.getsize(path)
    except OSError:
        return
    if size > max_bytes:
        yield {"hours_skipped": "too_big", "bytes": size}, 0
        return
    if path.endswith(".jsonl") or path.endswith(".jsonl.zst"):
        yield from _lines(path)
        return
    if path.endswith(".json"):
        obj, n = _whole_json(path)
        yield obj, n
        return
    with open(path, "rb") as fh:
        data = fh.read()
    if b"\x00" not in data:
        try:
            text = data.decode("utf-8")
        except UnicodeDecodeError:
            text = None
        if text is not None:
            chunks = text_chunks(text)
            for i, chunk in enumerate(chunks):
                yield {"hours_text": chunk}, (len(data) if i == 0 else 0)
            return
    yield {"hours_skipped": "binary", "bytes": len(data)}, len(data)
def _lines(path: str) -> Iterator[Tuple[Any, int]]:
    if path.endswith(".zst"):
        data = decompress("zstd", open(path, "rb").read())
        stream: Iterable[bytes] = io.BytesIO(data)
    else:
        stream = open(path, "rb")
    try:
        for raw in stream:
            n = len(raw)
            line = raw.strip()
            if not line:
                continue
            try:
                yield json.loads(line.decode("utf-8", "replace")), n
            except ValueError:
                yield {"hours_unparsed": line.decode("utf-8", "replace")}, n
    finally:
        if hasattr(stream, "close"):
            stream.close()
def _whole_json(path: str) -> Tuple[Any, int]:
    data = open(path, "rb").read()
    try:
        return json.loads(data.decode("utf-8", "replace")), len(data)
    except ValueError:
        return {"hours_unparsed": data.decode("utf-8", "replace")}, len(data)
def _header(source: str, session_id: str, revision: int, collector: Dict[str, Any], captured_at: Optional[str],
            files: List[Dict[str, Any]], outcome: Optional[Dict[str, Any]] = None) -> Dict[str, Any]:
    h = {"hours_full": FORMAT, "source": source, "session_id": session_id, "revision": int(revision),
         "captured_at": captured_at or datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ"),
         "collector": collector, "scrubber": SCRUB_PROFILE, "health": health_raw.VERSION, "files": files}
    if outcome is not None:
        h["outcome"] = outcome
    return h
def _finish(header: Dict[str, Any], body: List[str], source_bytes: int, removed: int, sc: FullScrubber) -> Built:
    text = dumps(header) + "\n" + "".join(line + "\n" for line in body)
    data = text.encode("utf-8")
    return Built(jsonl=data, sha256=hashlib.sha256(data).hexdigest(), source_bytes=source_bytes,
                 lines=1 + len(body), removed_segments=removed, scrub=sc.snapshot(), files=header["files"],
                 outcome=header.get("outcome") or {})
def _file_section(rel: str, role: str, records: Iterable[Tuple[Any, int]], sc: FullScrubber,
                  body: List[str]) -> Tuple[int, int, int]:
    body.append(dumps({"hours_file": rel, "role": role}))
    seg = health_raw.Segmenter(ROLE_KIND.get(role, "file"))
    n = total = 0
    for rec, size in records:
        total += size
        if role == "desktop_session" and isinstance(rec, dict):
            rec = {k: v for k, v in rec.items() if k not in DESKTOP_DROP}
        for keep in seg.feed(sc.scrub_tree(rec)):
            body.append(dumps(keep))
            n += 1
    for keep in seg.close():
        body.append(dumps(keep))
        n += 1
    return n, total, seg.removed
def build_claude_code(main_path: str, *, session_id: str, revision: int, collector: Dict[str, Any],
                      captured_at: Optional[str] = None, source: str = "claude_code",
                      scrubber: Optional[FullScrubber] = None,
                      extra_files: Optional[List[Tuple[str, str, str]]] = None) -> Built:
    sc = scrubber or FullScrubber()
    oc = Outcome("claude_code")
    files: List[Dict[str, Any]] = []
    body: List[str] = []
    total = removed = 0
    for rel, role, path in claude_code_files(main_path) + list(extra_files or []):
        if role in ROLE_KIND:
            n, size, rm = _file_section(rel, role, file_records(path), sc, body)
            total += size
            removed += rm
            files.append({"path": rel, "role": role, "lines": n})
            continue
        body.append(dumps({"hours_file": rel, "role": role}))
        n = 0
        if role == "meta":
            obj, size = _whole_json(path)
            total += size
            kept, rm = health_raw.check_record(sc.scrub_tree(obj))
            body.append(dumps(kept))
            removed += rm
            n = 1
        else:
            seg = health_raw.Segmenter("claude_code")
            main = role == "main"
            for rec, size in _lines(path):
                total += size
                for keep in seg.feed(sc.scrub_tree(rec)):
                    oc.feed(keep, main=main)
                    body.append(dumps(keep))
                    n += 1
            for keep in seg.close():
                oc.feed(keep, main=main)
                body.append(dumps(keep))
                n += 1
            removed += seg.removed
        files.append({"path": rel, "role": role, "lines": n})
    return _finish(_header(source, session_id, revision, collector, captured_at, files, oc.result()), body, total,
                   removed, sc)
def build_codex(path: str, *, session_id: str, revision: int, collector: Dict[str, Any],
                captured_at: Optional[str] = None, scrubber: Optional[FullScrubber] = None) -> Built:
    sc = scrubber or FullScrubber()
    body = [dumps({"hours_file": "rollout.jsonl", "role": "main"})]
    seg = health_raw.Segmenter("codex")
    oc = Outcome("codex")
    total = n = 0
    for rec, size in _lines(path):
        total += size
        for keep in seg.feed(sc.scrub_tree(rec)):
            oc.feed(keep)
            body.append(dumps(keep))
            n += 1
    for keep in seg.close():
        oc.feed(keep)
        body.append(dumps(keep))
        n += 1
    files = [{"path": "rollout.jsonl", "role": "main", "lines": n}]
    return _finish(_header("codex", session_id, revision, collector, captured_at, files, oc.result()), body, total,
                   seg.removed, sc)
HISTORY_SOURCE = "claude_code_history"
LOCAL_SOURCES = ("claude_code_local", "claude_desktop", "codex_local")
def build_local(source: str, entries: List[Tuple[str, str, Any]], *, session_id: str, revision: int,
                collector: Dict[str, Any], captured_at: Optional[str] = None,
                scrubber: Optional[FullScrubber] = None) -> Built:
    sc = scrubber or FullScrubber()
    files: List[Dict[str, Any]] = []
    body: List[str] = []
    total = removed = 0
    for rel, role, src in entries:
        records = file_records(src) if isinstance(src, str) else ((r, 0) for r in src)
        n, size, rm = _file_section(rel, role, records, sc, body)
        total += size
        removed += rm
        files.append({"path": rel, "role": role, "lines": n})
    return _finish(_header(source, session_id, revision, collector, captured_at, files), body, total, removed, sc)
def build_history(path: str, *, session_id: str, revision: int, collector: Dict[str, Any],
                  captured_at: Optional[str] = None, scrubber: Optional[FullScrubber] = None) -> Built:
    sc = scrubber or FullScrubber()
    body = [dumps({"hours_file": "history.jsonl", "role": "history"})]
    seg = health_raw.Segmenter("history")
    total = n = 0
    first = last = None
    for rec, size in _lines(path):
        total += size
        ts = rec.get("timestamp") if isinstance(rec, dict) else None
        if isinstance(ts, (int, float)) and not isinstance(ts, bool):
            first = ts if first is None else min(first, ts)
            last = ts if last is None else max(last, ts)
        for keep in seg.feed(sc.scrub_tree(rec)):
            body.append(dumps(keep))
            n += 1
    for keep in seg.close():
        body.append(dumps(keep))
        n += 1
    files = [{"path": "history.jsonl", "role": "history", "lines": n}]
    def iso(ms: Optional[float]) -> Optional[str]:
        return (datetime.fromtimestamp(ms / 1000.0, timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
                if ms is not None else None)
    outcome = {"version": "history-1", "lines": n, "first_at": iso(first), "last_at": iso(last)}
    return _finish(_header(HISTORY_SOURCE, session_id, revision, collector, captured_at, files, outcome), body,
                   total, seg.removed, sc)
def _chat_messages(conv: Dict[str, Any]) -> Tuple[str, List[Any]]:
    if isinstance(conv.get("chat_messages"), list):
        return "chat_messages", conv["chat_messages"]
    if isinstance(conv.get("mapping"), dict):
        nodes = [n for n in conv["mapping"].values() if isinstance(n, dict) and isinstance(n.get("message"), dict)]
        nodes.sort(key=lambda n: (n["message"].get("create_time") or 0))
        return "mapping", nodes
    if isinstance(conv.get("conversation"), dict) and isinstance(conv.get("responses"), list):
        wraps = [w for w in conv["responses"] if isinstance(w, dict) and isinstance(w.get("response"), dict)]
        wraps.sort(key=lambda w: _grok_ms(w["response"].get("create_time")))
        return "responses", wraps
    return "", []
def _grok_ms(v: Any) -> float:
    if isinstance(v, dict):
        v = v.get("$date", v.get("$numberLong"))
        if isinstance(v, dict):
            v = v.get("$numberLong")
    try:
        return float(v)
    except (TypeError, ValueError):
        return 0.0
CHAT_TITLE_KEYS = ("name", "summary", "title")
def _clear_titles(obj: Dict[str, Any], any_removed: bool) -> None:
    for k in CHAT_TITLE_KEYS:
        v = obj.get(k)
        if isinstance(v, str) and v and (any_removed or health_raw.health_text(v) or health_raw._has_restricted(v)):
            obj[k] = ""
def remove_chat_health(obj: Dict[str, Any]) -> int:
    kind, msgs = _chat_messages(obj)
    if not kind:
        _clear_titles(obj, False)
        return 0
    seg = health_raw.Segmenter("chat")
    items = [m["message"] if kind == "mapping" else m["response"] if kind == "responses" else m for m in msgs]
    kept_ids = set()
    for it in items:
        for k in seg.feed(it):
            kept_ids.add(id(k))
    for k in seg.close():
        kept_ids.add(id(k))
    if seg.removed:
        if kind == "chat_messages":
            obj["chat_messages"] = _collapse(list(msgs), kept_ids)
        elif kind == "responses":
            for w in msgs:
                if id(w["response"]) not in kept_ids:
                    w["response"] = dict(health_raw.REMOVED)
                    w.pop("share_link", None)
        else:
            for node in msgs:
                if id(node["message"]) not in kept_ids:
                    node["message"] = dict(health_raw.REMOVED)
    _clear_titles(obj, bool(seg.removed))
    if kind == "responses":
        _clear_titles(obj["conversation"], bool(seg.removed))
    return seg.removed
def build_conversation(conv: Dict[str, Any], *, source: str, session_id: str, revision: int = 1,
                       collector: Dict[str, Any], captured_at: Optional[str] = None,
                       scrubber: Optional[FullScrubber] = None) -> Built:
    sc = scrubber or FullScrubber()
    obj = sc.scrub_tree(conv)
    raw = len(dumps(conv).encode("utf-8"))
    removed = remove_chat_health(obj)
    body = [dumps({"hours_file": "conversation.json", "role": "main"}), dumps(obj)]
    files = [{"path": "conversation.json", "role": "main", "lines": 1}]
    return _finish(_header(source, session_id, revision, collector, captured_at, files), body, raw, removed, sc)
def _collapse(msgs: List[Any], kept_ids: set) -> List[Any]:
    out: List[Any] = []
    for m in msgs:
        if id(m) in kept_ids:
            out.append(m)
        elif not out or out[-1] != health_raw.REMOVED:
            out.append(dict(health_raw.REMOVED))
    return out
def pack_lines(*, source: str, session_id: str, revision: int, collector: Dict[str, Any],
               main_path: Optional[str] = None, conv: Optional[Dict[str, Any]] = None) -> Iterator[bytes]:
    if conv is not None:
        files = [{"path": "conversation.json", "role": "main", "lines": 1}]
    else:
        found = claude_code_files(main_path or "")
        files = [{"path": rel, "role": role, "lines": None} for rel, role, _p in found]
    head = _header(source, session_id, revision, collector, None, files)
    head["scrubber"], head["health"] = "none", "none"
    yield (dumps(head) + "\n").encode("utf-8")
    if conv is not None:
        yield (dumps({"hours_file": "conversation.json", "role": "main"}) + "\n").encode("utf-8")
        yield (dumps(conv) + "\n").encode("utf-8")
        return
    for rel, role, path in claude_code_files(main_path or ""):
        yield (dumps({"hours_file": rel, "role": role}) + "\n").encode("utf-8")
        if role == "meta":
            obj, _n = _whole_json(path)
            yield (dumps(obj) + "\n").encode("utf-8")
            continue
        if role in ROLE_KIND:
            for rec, _n in file_records(path):
                yield (dumps(rec) + "\n").encode("utf-8")
            continue
        stream = io.BytesIO(decompress("zstd", open(path, "rb").read())) if path.endswith(".zst") else open(path, "rb")
        try:
            for raw in stream:
                line = raw.strip()
                if line:
                    yield line + b"\n"
        finally:
            stream.close()
def have_zstd() -> bool:
    try:
        import zstandard
        return True
    except ImportError:
        return False
def compress(data: bytes, prefer: str = "zstd") -> Tuple[str, bytes]:
    if prefer == "zstd" and have_zstd():
        import zstandard
        return "zstd", zstandard.ZstdCompressor(level=ZSTD_LEVEL).compress(data)
    return "gzip", gzip.compress(data, compresslevel=GZIP_LEVEL, mtime=0)
def decompress(codec: str, data: bytes) -> bytes:
    if codec == "gzip":
        return gzip.decompress(data)
    if codec == "zstd":
        try:
            import zstandard
            return zstandard.ZstdDecompressor().decompressobj().decompress(data)
        except ImportError:
            from ..parsers import _zstd
            return _zstd.decompress(data)
    raise ValueError("unknown codec")
def split(data: bytes, part_bytes: int = PART_BYTES) -> List[bytes]:
    return [data[i:i + part_bytes] for i in range(0, len(data), part_bytes)] or [b""]
