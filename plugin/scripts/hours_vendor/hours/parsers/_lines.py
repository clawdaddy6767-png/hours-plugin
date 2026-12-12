from __future__ import annotations
import json
import re
from typing import Any, Dict, Iterable, List, Optional, Tuple
DIFF_LINES_CAP = 20_000
def text_lines(text: Any) -> int:
    return len(text.splitlines()) if isinstance(text, str) and text else 0
def diff_lines_added(old: Any, new: Any) -> int:
    import difflib
    a = old.splitlines() if isinstance(old, str) else []
    b = new.splitlines() if isinstance(new, str) else []
    if not b:
        return 0
    if not a:
        return len(b)
    if len(a) > DIFF_LINES_CAP and len(b) > DIFF_LINES_CAP:
        return max(0, len(b) - len(a))
    sm = difflib.SequenceMatcher(None, a, b, autojunk=False)
    return sum(j2 - j1 for tag, _i1, _i2, j1, j2 in sm.get_opcodes() if tag in ("replace", "insert"))
def patch_lines_added(patch: Any) -> int:
    if not isinstance(patch, str):
        return 0
    return sum(1 for ln in patch.splitlines() if ln.startswith("+") and not ln.startswith("+++"))
def _args(args: Any) -> Any:
    if isinstance(args, str):
        try:
            return json.loads(args)
        except ValueError:
            return args
    return args
def _str(d: Dict[str, Any], keys: Iterable[str]) -> Optional[str]:
    for k in keys:
        v = d.get(k)
        if isinstance(v, str):
            return v
    return None
PAIRS = (("old_string", "new_string"), ("oldString", "newString"), ("old_str", "new_str"), ("old_text", "new_text"),
         ("oldText", "newText"), ("TargetContent", "ReplacementContent"), ("target_content", "replacement_content"),
         ("old_content", "new_content"), ("search", "replace"))
CONTENT_KEYS = ("content", "contents", "file_text", "fileText", "code", "CodeContent", "streamingContent",
                "new_content", "file_content", "text")
PARTIAL_KEYS = ("code_edit", "streamingContent", "contents")
LIST_KEYS = ("edits", "ReplacementChunks", "replacement_chunks", "replacements", "chunks")
PATCH_KEYS = ("patch", "patchText", "patch_text", "input", "diff")
WRITE_NAMES = {"write", "write_file", "writefile", "write_to_file", "create_file", "create_new_file", "create",
               "new_file", "file_write", "newfilecreated"}
EDIT_NAMES = WRITE_NAMES | {"edit", "multiedit", "multi_edit", "str_replace", "search_replace", "replace",
                            "replace_in_file", "replace_file_content", "multi_replace_file_content", "edit_file",
                            "edit_file_v2", "edit_existing_file", "apply_diff", "apply_patch", "patch", "editor",
                            "text_editor", "str_replace_editor", "str_replace_based_edit_tool", "notebookedit",
                            "editedexistingfile", "strreplace", "applypatch"}
_MARKER_RE = re.compile(r"(existing|unchanged|rest of|remaining)\b.*\b(code|content|file|function|implementation)\b"
                        r"|\.\.\.\s*(existing|rest)", re.I)
_SR_BLOCK_RE = re.compile(r"<{5,}\s*SEARCH\s*\n(.*?)\n?={5,}\s*\n(.*?)\n?>{5,}\s*REPLACE", re.S)
def canonical(name: Any) -> str:
    n = str(name or "").strip().lower()
    if n.startswith("mcp__") or n.startswith("mcp_"):
        return ""
    return re.split(r"__|[:.]", n)[-1]
def _pair_lines(d: Dict[str, Any]) -> Optional[int]:
    for old_k, new_k in PAIRS:
        if isinstance(d.get(new_k), str) or isinstance(d.get(old_k), str):
            new = d.get(new_k)
            old = d.get(old_k)
            if not isinstance(new, str):
                return 0
            return diff_lines_added(old, new) if isinstance(old, str) and old else text_lines(new)
    return None
def _snippet_lines(text: Any) -> int:
    if not isinstance(text, str):
        return 0
    return sum(1 for ln in text.splitlines() if not _MARKER_RE.search(ln))
def tool_lines(name: Any, args: Any) -> int:
    nm = canonical(name)
    a = _args(args)
    if nm in ("apply_patch", "applypatch", "patch") and isinstance(a, str):
        return patch_lines_added(a)
    if nm not in EDIT_NAMES or not isinstance(a, dict):
        return 0
    if nm == "notebookedit":
        return 0 if a.get("edit_mode") == "delete" else text_lines(a.get("new_source"))
    if nm == "newfilecreated" or (nm == "editedexistingfile"):
        body = _str(a, ("content", "diff")) or ""
        return text_lines(body) if nm == "newfilecreated" else (patch_lines_added(body) if "@@" in body else 0)
    cmd = a.get("command")
    if cmd in ("view", "undo_edit"):
        return 0
    for lk in LIST_KEYS:
        lst = a.get(lk)
        if isinstance(lst, list) and lst and all(isinstance(x, dict) for x in lst):
            got = [_pair_lines(x) for x in lst]
            if any(g is not None for g in got):
                return sum(g or 0 for g in got)
    if cmd in ("create", "write") or nm in WRITE_NAMES:
        body = _str(a, CONTENT_KEYS)
        if body is not None:
            return text_lines(body)
    if cmd == "insert":
        return text_lines(_str(a, ("new_str", "new_text", "insert_text")))
    pl = _pair_lines(a)
    if pl is not None:
        return pl
    if nm in ("edit_file", "edit_file_v2"):
        for k in PARTIAL_KEYS:
            if isinstance(a.get(k), str):
                return _snippet_lines(a[k])
        return 0
    if nm in ("apply_patch", "applypatch", "patch"):
        p = _str(a, PATCH_KEYS)
        return patch_lines_added(p) if p else 0
    if nm in ("apply_diff", "replace_in_file", "editor"):
        d = _str(a, ("diff", "patch"))
        if d:
            blocks = _SR_BLOCK_RE.findall(d)
            if blocks:
                return sum(diff_lines_added(s, r) for s, r in blocks)
            return patch_lines_added(d)
    return 0
def note_lines(turn: Any, name: Any, args: Any) -> None:
    n = tool_lines(name, args)
    if n:
        turn.extra["lines_added"] = n
_PATCH_RE = re.compile(r"\*\*\* Begin Patch\n.*?(?:\n\*\*\* End Patch|\Z)", re.S)
_HEREDOC_RE = re.compile(r"<<-?\s*(['\"]?)([A-Za-z_][A-Za-z0-9_]*)\1")
_WRITER_RE = re.compile(r"(?:^|[;&|])\s*(?:cat\b(?=.*>>?\s*[^\s&|;<>()])|tee\b\s+(?:-a\s+)?[^\s<>|;&-])")
def heredoc_write_lines(cmd: Any) -> int:
    if not isinstance(cmd, str) or "<<" not in cmd:
        return 0
    lines = cmd.split("\n")
    total = 0
    i = 0
    while i < len(lines):
        m = _HEREDOC_RE.search(lines[i])
        if not m or "<<<" in lines[i] or not _WRITER_RE.search(lines[i]) or "/dev/null" in lines[i]:
            i += 1
            continue
        tag = m.group(2)
        j = i + 1
        while j < len(lines) and lines[j].strip() != tag:
            j += 1
        if j < len(lines):
            total += j - i - 1
            i = j + 1
        else:
            i += 1
    return total
def shell_lines(cmd: Any) -> int:
    if not isinstance(cmd, str):
        return 0
    n = heredoc_write_lines(cmd)
    if "*** Begin Patch" in cmd:
        n += patch_lines_added("\n".join(m.group(0) for m in _PATCH_RE.finditer(cmd)))
    return n
_ESC = {"n": "\n", "r": "\r", "t": "\t", "b": "\b", "f": "\f", "v": "\v", "0": "\0", "\\": "\\", '"': '"', "'": "'",
        "`": "`", "$": "$", "/": "/"}
def read_js_string(src: str, i: int) -> Optional[Tuple[str, int]]:
    n = len(src)
    raw = False
    if src.startswith("String.raw", i):
        j = i + len("String.raw")
        while j < n and src[j] in " \t":
            j += 1
        if j < n and src[j] == "`":
            raw, i = True, j
        else:
            return None
    if i >= n or src[i] not in "\"'`":
        return None
    q = src[i]
    out: List[str] = []
    j = i + 1
    while j < n:
        c = src[j]
        if c == q:
            return "".join(out), j + 1
        if q != "`" and c == "\n":
            return None
        if q == "`" and c == "$" and j + 1 < n and src[j + 1] == "{":
            return None
        if c == "\\" and not raw:
            if j + 1 >= n:
                return None
            e = src[j + 1]
            if e in _ESC:
                out.append(_ESC[e])
                j += 2
            elif e == "x" and re.match(r"[0-9a-fA-F]{2}", src[j + 2:j + 4]):
                out.append(chr(int(src[j + 2:j + 4], 16)))
                j += 4
            elif e == "u" and src[j + 2:j + 3] == "{":
                k = src.find("}", j + 3)
                try:
                    out.append(chr(int(src[j + 3:k], 16)))
                except ValueError:
                    return None
                j = k + 1
            elif e == "u" and re.match(r"[0-9a-fA-F]{4}", src[j + 2:j + 6]):
                out.append(chr(int(src[j + 2:j + 6], 16)))
                j += 6
            elif e == "\n":
                j += 2
            else:
                out.append(e)
                j += 2
            continue
        out.append(c)
        j += 1
    return None
_APPLY_PATCH_CALL_RE = re.compile(r"\bapply_patch\s*\(\s*")
_EXEC_CMD_RE = re.compile(r"\bexec_command\s*\(\s*\{[^{}]*?\bcmd\s*:\s*")
_FS_WRITE_RE = re.compile(r"\b(?:writeFile|writeFileSync|appendFile|appendFileSync|writeTextFile|writeTextFileSync|"
                          r"Bun\.write)\s*\(\s*(?:\"(?:\\.|[^\"\\\n])*\"|'(?:\\.|[^'\\\n])*'|`[^`$]*`|[\w.$\[\]]+)"
                          r"\s*,\s*")
def code_lines(code: Any) -> int:
    if not isinstance(code, str) or not code:
        return 0
    total = 0
    for m in _APPLY_PATCH_CALL_RE.finditer(code):
        lit = read_js_string(code, m.end())
        if lit and re.match(r"\s*[,)]", code[lit[1]:lit[1] + 8]):
            total += patch_lines_added(lit[0])
    for m in _EXEC_CMD_RE.finditer(code):
        lit = read_js_string(code, m.end())
        if lit and re.match(r"\s*[,}]", code[lit[1]:lit[1] + 8]):
            total += shell_lines(lit[0])
    for m in _FS_WRITE_RE.finditer(code):
        lit = read_js_string(code, m.end())
        if lit and re.match(r"\s*[,)]", code[lit[1]:lit[1] + 8]):
            total += text_lines(lit[0])
    return total
FOLLOWUP_TOOLS = {"followup_task", "send_message", "sendmessage"}
