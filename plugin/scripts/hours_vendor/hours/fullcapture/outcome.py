from __future__ import annotations
import re
from typing import Any, Dict, List, Optional
VERSION = "outcome-1"
TEST_CMD = re.compile(r"(?:^|[\s;&|(])(?:python3?\s+-m\s+)?(?:pytest|py\.test|jest|vitest|rspec|phpunit|"
                      r"(?:npm|yarn|pnpm|bun)\s+(?:run\s+)?test|go\s+test|cargo\s+test|mvn\s+(?:-\S+\s+)*test|"
                      r"gradlew?\s+test|make\s+test|tox|nox)\b")
FAIL_OUT = re.compile(r"(?:\b[1-9]\d*\s+(?:failed|failing|errors?)\b|\bFAILED\b|\bFAILURES?\b|\bTests?:\s+\d+\s+failed|"
                      r"\bnot ok\b|^FAIL\b|\bpanicked\b)", re.M)
COMMIT_CMD = re.compile(r"(?:^|[\s;&|(])git\s+(?:-\S+\s+)*commit\b")
PR_CREATE = re.compile(r"(?:^|[\s;&|(])gh\s+pr\s+create\b")
PR_MERGE = re.compile(r"(?:^|[\s;&|(])gh\s+pr\s+merge\b")
INTERRUPT = "[Request interrupted"
REFUSED = ("The user doesn't want to proceed", "doesn't want to take this action", "Permission to use", "denied")
def _text(content: Any) -> str:
    if isinstance(content, str):
        return content
    out: List[str] = []
    if isinstance(content, list):
        for b in content:
            if isinstance(b, dict):
                if isinstance(b.get("text"), str):
                    out.append(b["text"])
                elif isinstance(b.get("content"), (str, list)):
                    out.append(_text(b["content"]))
    return "\n".join(out)
class Outcome:
    def __init__(self, kind: str = "claude_code") -> None:
        self.kind = kind
        self.cmd: Dict[str, str] = {}
        self.tests: Optional[str] = None
        self.commit = self.pr_created = self.pr_merged = False
        self.human_turns = self.tool_calls = self.tool_errors = 0
        self.models: Dict[str, int] = {}
        self.tools: Dict[str, int] = {}
        self.versions: Dict[str, int] = {}
        self.first_at: Optional[str] = None
        self.last_at: Optional[str] = None
        self.last_kind = ""
        self.last_turn_interrupted = False
        self.last_refused = False
        self.main = True
    def _ts(self, ts: Any) -> None:
        if isinstance(ts, str) and ts:
            if self.first_at is None or ts < self.first_at:
                self.first_at = ts
            if self.last_at is None or ts > self.last_at:
                self.last_at = ts
    def _command_result(self, command: str, ok: bool, output: str) -> None:
        if TEST_CMD.search(command):
            self.tests = "passed" if ok and not FAIL_OUT.search(output or "") else "failed"
        if ok and COMMIT_CMD.search(command):
            self.commit = True
        if ok and PR_CREATE.search(command):
            self.pr_created = True
        if ok and PR_MERGE.search(command):
            self.pr_merged = True
    def feed(self, rec: Any, main: bool = True) -> None:
        if not isinstance(rec, dict) or rec.get("hours_removed") or "hours_file" in rec:
            return
        self.main = main
        if self.kind == "codex":
            self._codex(rec)
        else:
            self._claude_code(rec)
    def _claude_code(self, rec: Dict[str, Any]) -> None:
        self._ts(rec.get("timestamp"))
        if isinstance(rec.get("version"), str):
            self.versions[rec["version"]] = self.versions.get(rec["version"], 0) + 1
        msg = rec.get("message") if isinstance(rec.get("message"), dict) else {}
        content = msg.get("content")
        if rec.get("type") == "assistant":
            m = msg.get("model")
            if isinstance(m, str) and m and not m.startswith("<"):
                self.models[m] = self.models.get(m, 0) + 1
            blocks = content if isinstance(content, list) else []
            uses = [b for b in blocks if isinstance(b, dict) and b.get("type") == "tool_use"]
            for b in uses:
                self.tool_calls += 1
                name = str(b.get("name") or "")
                self.tools[name] = self.tools.get(name, 0) + 1
                inp = b.get("input") if isinstance(b.get("input"), dict) else {}
                if isinstance(inp.get("command"), str):
                    self.cmd[str(b.get("id"))] = inp["command"]
            if not self.main:
                return
            if uses:
                self.last_kind = "tool_call"
            elif _text(content).strip():
                self.last_kind = "assistant_text"
            return
        if rec.get("type") != "user":
            return
        blocks = content if isinstance(content, list) else []
        results = [b for b in blocks if isinstance(b, dict) and b.get("type") == "tool_result"]
        if results:
            for b in results:
                out = _text(b.get("content"))
                err = bool(b.get("is_error"))
                if err:
                    self.tool_errors += 1
                if any(r in out for r in REFUSED) and err:
                    self.last_refused = True
                c = self.cmd.get(str(b.get("tool_use_id")))
                if c is not None:
                    self._command_result(c, not err, out)
            if self.main:
                self.last_kind = "tool_result"
            return
        if not self.main:
            return
        text = _text(content)
        if not text.strip() or rec.get("isMeta"):
            return
        if text.lstrip().startswith(INTERRUPT):
            self.last_turn_interrupted = True
            self.last_kind = "human"
            return
        if text.lstrip().startswith("<") and not text.lstrip().startswith("<command-"):
            return
        self.human_turns += 1
        self.last_turn_interrupted = self.last_refused = False
        self.last_kind = "human"
    def _codex(self, rec: Dict[str, Any]) -> None:
        self._ts(rec.get("timestamp"))
        p = rec.get("payload") if isinstance(rec.get("payload"), dict) else {}
        t = p.get("type")
        if rec.get("type") == "session_meta" and isinstance(p.get("cli_version"), str):
            self.versions[p["cli_version"]] = self.versions.get(p["cli_version"], 0) + 1
        if isinstance(p.get("model"), str):
            self.models[p["model"]] = self.models.get(p["model"], 0) + 1
        if t == "function_call":
            self.tool_calls += 1
            name = str(p.get("name") or "")
            self.tools[name] = self.tools.get(name, 0) + 1
            args = p.get("arguments")
            cmd = ""
            if isinstance(args, str):
                cmd = args
            elif isinstance(args, dict):
                c = args.get("command")
                cmd = " ".join(c) if isinstance(c, list) else str(c or "")
            self.cmd[str(p.get("call_id"))] = cmd
            self.last_kind = "tool_call"
        elif t == "function_call_output":
            out = p.get("output")
            text = out if isinstance(out, str) else _text(out) if isinstance(out, list) else str(out or "")
            m = re.search(r"(?:Exit code|exit_code)\W{0,3}(-?\d+)", text, re.I)
            ok = (m is None or m.group(1) == "0")
            if not ok:
                self.tool_errors += 1
            c = self.cmd.get(str(p.get("call_id")))
            if c is not None:
                self._command_result(c, ok, text)
            self.last_kind = "tool_result"
        elif t == "message":
            role = p.get("role")
            text = _text(p.get("content"))
            if role == "user" and text.strip() and not text.lstrip().startswith("<"):
                self.human_turns += 1
                self.last_turn_interrupted = self.last_refused = False
                self.last_kind = "human"
            elif role == "assistant" and text.strip():
                self.last_kind = "assistant_text"
    def result(self) -> Dict[str, Any]:
        if self.human_turns == 0:
            ended = "unclear"
        elif self.last_turn_interrupted or (self.last_refused and self.last_kind != "assistant_text"):
            ended = "abandoned"
        elif self.last_kind == "assistant_text":
            ended = "completed"
        else:
            ended = "unclear"
        top = lambda d: [k for k, _ in sorted(d.items(), key=lambda kv: (-kv[1], kv[0]))]
        return {"version": VERSION, "tests": self.tests, "commit": self.commit, "pr_created": self.pr_created,
                "pr_merged": self.pr_merged, "ended": ended, "human_turns": self.human_turns,
                "tool_calls": self.tool_calls, "tool_errors": self.tool_errors, "models": top(self.models)[:10],
                "tools": dict(sorted(self.tools.items(), key=lambda kv: (-kv[1], kv[0]))[:30]),
                "source_versions": top(self.versions)[:5], "first_at": self.first_at, "last_at": self.last_at}
