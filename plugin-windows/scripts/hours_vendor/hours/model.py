from __future__ import annotations
import re
from collections import Counter
from dataclasses import asdict, dataclass, field
from datetime import datetime, timedelta, timezone
from typing import Any, Dict, Iterable, Iterator, List, Optional, Tuple
SOURCES = ("claude_code", "claude_ai", "chatgpt", "codex", "copilot", "other")
ROLES = ("user", "assistant", "tool_result", "system")
KINDS = (
    "prompt",
    "command",
    "shell",
    "response",
    "thinking",
    "tool_call",
    "tool_result",
    "interrupt",
    "compaction",
    "mode_change",
    "notification",
    "error",
    "meta",
)
@dataclass
class Tokens:
    input: int = 0
    output: int = 0
    cache_read: int = 0
    cache_creation: int = 0
    cache_creation_5m: int = 0
    cache_creation_1h: int = 0
    @property
    def total_input(self) -> int:
        return self.input + self.cache_read + self.cache_creation
    @property
    def total(self) -> int:
        return self.total_input + self.output
    def __add__(self, other: "Tokens") -> "Tokens":
        return Tokens(
            self.input + other.input,
            self.output + other.output,
            self.cache_read + other.cache_read,
            self.cache_creation + other.cache_creation,
            self.cache_creation_5m + other.cache_creation_5m,
            self.cache_creation_1h + other.cache_creation_1h,
        )
    def merge_max(self, other: "Tokens") -> None:
        self.input = max(self.input, other.input)
        self.output = max(self.output, other.output)
        self.cache_read = max(self.cache_read, other.cache_read)
        self.cache_creation = max(self.cache_creation, other.cache_creation)
        self.cache_creation_5m = max(self.cache_creation_5m, other.cache_creation_5m)
        self.cache_creation_1h = max(self.cache_creation_1h, other.cache_creation_1h)
@dataclass
class ToolInfo:
    name: str
    id: Optional[str] = None
    input_summary: Optional[str] = None
    is_error: bool = False
    is_rejected: bool = False
    is_interrupted: bool = False
    denial_kind: Optional[str] = None
    mcp_server: Optional[str] = None
    spawned_agent_id: Optional[str] = None
    category: Optional[str] = None
@dataclass
class Attachment:
    name: Optional[str] = None
    mime: Optional[str] = None
    size_bytes: Optional[int] = None
    extracted_chars: Optional[int] = None
    kind: str = "file"
@dataclass
class Turn:
    id: str
    role: str
    kind: str
    parent_id: Optional[str] = None
    text: Optional[str] = None
    char_count: int = 0
    timestamp: Optional[datetime] = None
    model: Optional[str] = None
    effort: Optional[str] = None
    tokens: Optional[Tokens] = None
    tool: Optional[ToolInfo] = None
    skill: Optional[str] = None
    plugin: Optional[str] = None
    permission_mode: Optional[str] = None
    is_sidechain: bool = False
    agent_id: Optional[str] = None
    message_id: Optional[str] = None
    request_id: Optional[str] = None
    attachments: List[Attachment] = field(default_factory=list)
    on_main_branch: bool = True
    extra: Dict[str, Any] = field(default_factory=dict)
    @property
    def is_human_input(self) -> bool:
        return self.role == "user" and self.kind in ("prompt", "command", "shell") and not self.is_sidechain
@dataclass
class Session:
    id: str
    source: str
    title: Optional[str] = None
    project: Optional[str] = None
    cwd: Optional[str] = None
    started_at: Optional[datetime] = None
    ended_at: Optional[datetime] = None
    turns: List[Turn] = field(default_factory=list)
    subagents: List["Session"] = field(default_factory=list)
    parent_session_id: Optional[str] = None
    agent_id: Optional[str] = None
    account_id: Optional[str] = None
    metadata: Dict[str, Any] = field(default_factory=dict)
    warnings: List[str] = field(default_factory=list)
    def iter_turns(self, recursive: bool = False) -> Iterator[Turn]:
        for t in self.turns:
            yield t
        if recursive:
            for s in self.subagents:
                for t in s.iter_turns(recursive=True):
                    yield t
    def iter_sessions(self) -> Iterator["Session"]:
        yield self
        for s in self.subagents:
            for x in s.iter_sessions():
                yield x
    def human_inputs(self, main_branch_only: bool = True) -> List[Turn]:
        return [t for t in self.turns if t.is_human_input and (t.on_main_branch or not main_branch_only)]
    def prompts(self, main_branch_only: bool = True) -> List[Turn]:
        return [t for t in self.human_inputs(main_branch_only) if t.kind == "prompt"]
    def tool_calls(self, recursive: bool = False) -> List[Turn]:
        return [t for t in self.iter_turns(recursive) if t.kind == "tool_call"]
    def tool_results(self, recursive: bool = False) -> List[Turn]:
        return [t for t in self.iter_turns(recursive) if t.kind == "tool_result"]
    def timestamps(self, recursive: bool = False) -> List[datetime]:
        return sorted(t.timestamp for t in self.iter_turns(recursive) if t.timestamp is not None)
    def wall_time(self) -> Optional[timedelta]:
        if self.started_at and self.ended_at:
            return self.ended_at - self.started_at
        return None
    def active_time(self, idle_cutoff: timedelta = timedelta(minutes=5), recursive: bool = False) -> timedelta:
        ts = self.timestamps(recursive)
        parts: List[Tuple[datetime, datetime]] = [(a, b) for a, b in zip(ts, ts[1:]) if b - a <= idle_cutoff]
        if not recursive:
            parts += work_bridges(self.turns, idle_cutoff)
        return interval_length(parts)
    def token_totals(self, recursive: bool = True) -> Tokens:
        tot = Tokens()
        for t in self.iter_turns(recursive):
            if t.tokens is not None:
                tot = tot + t.tokens
        return tot
    def tokens_by_model(self, recursive: bool = True) -> Dict[str, Tokens]:
        out: Dict[str, Tokens] = {}
        for t in self.iter_turns(recursive):
            if t.tokens is not None:
                key = t.model or "unknown"
                out[key] = out.get(key, Tokens()) + t.tokens
        return out
    def estimated_cost_usd(self, recursive: bool = True) -> float:
        total = 0.0
        for t in self.iter_turns(recursive):
            if t.tokens is not None:
                total += estimate_cost_usd(t.model, t.tokens, speed=t.extra.get("speed"),
                                           inference_geo=t.extra.get("inference_geo"))
        return total
    def to_dict(self) -> Dict[str, Any]:
        return asdict(self)
_FRAC_RE = re.compile(r"\.(\d+)")
def parse_ts(value: Any) -> Optional[datetime]:
    if value is None or value == "":
        return None
    try:
        if isinstance(value, (int, float)):
            v = float(value)
            if v > 1e12:
                v /= 1000.0
            return datetime.fromtimestamp(v, tz=timezone.utc)
        s = str(value).strip()
        if s.endswith("Z") or s.endswith("z"):
            s = s[:-1] + "+00:00"
        m = _FRAC_RE.search(s)
        if m:
            frac = (m.group(1) + "000000")[:6]
            s = s[: m.start()] + "." + frac + s[m.end():]
        dt = datetime.fromisoformat(s)
        if dt.tzinfo is None:
            dt = dt.replace(tzinfo=timezone.utc)
        return dt.astimezone(timezone.utc)
    except (ValueError, OverflowError, OSError):
        return None
@dataclass(frozen=True)
class Price:
    input: float
    output: float
    cache_read: float
    cache_write_5m: float
    cache_write_1h: float
PRICING: List[tuple] = [
    ("claude-fable-5-1", Price(10, 50, 0.25, 12.5, 20)),
    ("claude-mythos-5-1", Price(10, 50, 0.25, 12.5, 20)),
    ("claude-fable-5", Price(10, 50, 1.0, 12.5, 20)),
    ("claude-mythos-5", Price(10, 50, 1.0, 12.5, 20)),
    ("claude-opus-5-5", Price(4, 20, 0.20, 5, 8)),
    ("claude-opus-5", Price(5, 25, 0.50, 6.25, 10)),
    ("claude-opus-4-8", Price(5, 25, 0.50, 6.25, 10)),
    ("claude-opus-4-7", Price(5, 25, 0.50, 6.25, 10)),
    ("claude-opus-4-6", Price(5, 25, 0.50, 6.25, 10)),
    ("claude-opus-4-5", Price(5, 25, 0.50, 6.25, 10)),
    ("claude-opus-4-1", Price(15, 75, 1.50, 18.75, 30)),
    ("claude-opus-4", Price(15, 75, 1.50, 18.75, 30)),
    ("claude-sonnet-5-5", Price(2, 10, 0.10, 2.5, 4)),
    ("claude-sonnet-5", Price(2, 10, 0.20, 2.5, 4)),
    ("claude-sonnet-4", Price(3, 15, 0.30, 3.75, 6)),
    ("claude-3-7-sonnet", Price(3, 15, 0.30, 3.75, 6)),
    ("claude-haiku-5-5", Price(0.10, 0.50, 0.01, 0.125, 0.20)),
    ("claude-haiku-4", Price(1, 5, 0.10, 1.25, 2)),
    ("claude-3-5-haiku", Price(0.8, 4, 0.08, 1, 1.6)),
]
FAST_PRICING = {"claude-opus-5-5": (8.0, 40.0), "claude-opus-5": (10.0, 50.0), "claude-opus-4-8": (10.0, 50.0)}
def normalize_model(model: Optional[str]) -> Optional[str]:
    if not model:
        return None
    m = model.strip().lower()
    m = re.sub(r"\[.*?\]$", "", m)
    m = re.sub(r"-\d{8}$", "", m)
    m = re.sub(r"^(anthropic\.|us\.anthropic\.|global\.anthropic\.)", "", m)
    m = re.sub(r"-v\d+(:\d+)?$", "", m)
    m = m.replace("@", "-")
    return m
def model_family(model: Optional[str]) -> Optional[str]:
    m = normalize_model(model) or ""
    for fam in ("opus", "sonnet", "haiku", "fable", "mythos"):
        if fam in m:
            return fam
    if m.startswith("<synthetic"):
        return None
    return "other" if m else None
def price_for(model: Optional[str]) -> Optional[Price]:
    m = normalize_model(model)
    if not m:
        return None
    for prefix, p in PRICING:
        if m.startswith(prefix):
            return p
    return None
def estimate_cost_usd(model: Optional[str], tokens: Tokens, speed: Optional[str] = None,
                      inference_geo: Optional[str] = None) -> float:
    p = price_for(model)
    if p is None:
        return 0.0
    inp, out = p.input, p.output
    if speed == "fast":
        nm = normalize_model(model) or ""
        for k, (fi, fo) in FAST_PRICING.items():
            if nm.startswith(k):
                scale = fi / p.input
                inp, out = fi, fo
                p = Price(fi, fo, p.cache_read * scale, p.cache_write_5m * scale, p.cache_write_1h * scale)
                break
    w5, w1 = tokens.cache_creation_5m, tokens.cache_creation_1h
    unsplit = max(0, tokens.cache_creation - w5 - w1)
    w5 += unsplit
    cost = (tokens.input * inp + tokens.output * out + tokens.cache_read * p.cache_read
            + w5 * p.cache_write_5m + w1 * p.cache_write_1h) / 1_000_000
    if inference_geo == "us":
        cost *= 1.1
    return cost
_TOOL_CATEGORIES = {
    "shell": {"bash", "bash_tool", "monitor", "powershell", "shell", "local_shell", "exec_command"},
    "file_read": {"read", "view", "notebookread", "glob", "ls"},
    "file_edit": {"edit", "multiedit", "write", "notebookedit", "create_file", "str_replace", "apply_patch", "artifacts"},
    "search": {"grep", "toolsearch", "conversation_search", "recent_chats", "searchskills", "searchplugins"},
    "web": {"websearch", "webfetch", "web_search", "web_fetch", "web_search_fast"},
    "agent": {"agent", "task", "sendmessage", "listagents", "taskstop", "workflow", "taskoutput"},
    "skill": {"skill", "listskills"},
    "plan": {"todowrite", "exitplanmode", "enterplanmode", "askuserquestion", "ask_user_input_v0"},
}
def categorize_tool(name: Optional[str]) -> str:
    if not name:
        return "other"
    n = name.lower()
    if n.startswith("mcp__") or ":" in name:
        return "mcp"
    for cat, names in _TOOL_CATEGORIES.items():
        if n in names:
            return cat
    return "other"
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
def edit_lines_added(name: Any, inp: Any) -> int:
    if not isinstance(inp, dict):
        return 0
    n = str(name or "").lower()
    if n == "write":
        return text_lines(inp.get("content"))
    if n == "edit":
        return diff_lines_added(inp.get("old_string"), inp.get("new_string"))
    if n == "multiedit":
        return sum(diff_lines_added(e.get("old_string"), e.get("new_string"))
                   for e in inp.get("edits") or [] if isinstance(e, dict))
    return 0
def patch_lines_added(patch: Any) -> int:
    if not isinstance(patch, str):
        return 0
    return sum(1 for ln in patch.splitlines() if ln.startswith("+") and not ln.startswith("+++"))
def call_lines(session: "Session") -> List[Tuple[Optional[str], int]]:
    turns = list(session.iter_turns(recursive=True))
    failed = {t.tool.id for t in turns
              if t.kind == "tool_result" and t.tool and t.tool.id and (t.tool.is_error or t.tool.is_rejected)}
    return [(t.tool.id, int(t.extra.get("lines_added") or 0)) for t in turns
            if t.kind == "tool_call" and t.tool and t.extra.get("lines_added")
            and not (t.tool.id and t.tool.id in failed)]
def session_lines_added(session: "Session") -> int:
    return sum(n for _id, n in call_lines(session))
LIMIT_KEY_MIN = 1_500_000_000
LIMIT_KEY_MAX = 4_100_000_000
LIMIT_WINDOWS_MAX = 2_000
def limit_hour_key(ts: Any) -> Optional[int]:
    t = parse_ts(ts) if not isinstance(ts, datetime) else ts
    if t is None:
        return None
    if t.tzinfo is None:
        t = t.replace(tzinfo=timezone.utc)
    sec = int(t.timestamp())
    return sec - sec % 3600
def _epoch(v: Any) -> Optional[int]:
    if isinstance(v, bool) or not isinstance(v, (int, float)):
        return None
    v = int(v)
    return v if LIMIT_KEY_MIN <= v <= LIMIT_KEY_MAX else None
def claude_code_limit_key(rec: Dict[str, Any]) -> Optional[int]:
    if not isinstance(rec, dict) or rec.get("isApiErrorMessage") is not True or rec.get("error") != "rate_limit":
        return None
    q = rec.get("quotaLimits")
    if not isinstance(q, dict) or q.get("status") != "rejected":
        return None
    return _epoch(q.get("resetsAt")) or limit_hour_key(rec.get("timestamp"))
CODEX_PAID_PLANS = frozenset({"plus", "pro", "prolite", "go", "team", "business", "enterprise", "edu", "education"})
CODEX_LIMIT_REACHED = frozenset({"rate_limit_reached", "workspace_owner_usage_limit_reached",
                                 "workspace_member_usage_limit_reached"})
def codex_usage_limit_error(info: Any) -> bool:
    if isinstance(info, dict):
        return any(codex_usage_limit_error(k) for k in info)
    return isinstance(info, str) and info.replace("_", "").lower() == "usagelimitexceeded"
def codex_window_key(rate_limits: Any) -> Optional[int]:
    if not isinstance(rate_limits, dict):
        return None
    wins = [w for w in (rate_limits.get("primary"), rate_limits.get("secondary")) if isinstance(w, dict)]
    wins.sort(key=lambda w: float(w.get("used_percent") or 0) if isinstance(w.get("used_percent"), (int, float))
              else 0.0, reverse=True)
    for w in wins:
        k = _epoch(w.get("resets_at"))
        if k:
            return k
    return None
def usage_limit_windows(session: "Session") -> List[int]:
    keys = set()
    for s in session.iter_sessions():
        for k in s.metadata.get("usage_limit_windows") or []:
            k = _epoch(k)
            if k:
                keys.add(k)
    return sorted(keys)[:LIMIT_WINDOWS_MAX]
IMAGE_TOOL_RE = re.compile(r"(generate|create|edit|make|gen)[_\-. ]?images?\b|\bimages?[_\-. ]?(gen|edit|creat)|text2im|imagegen|"
                           r"dall[-_. ]?e|\bimagen\b|gpt[-_. ]?image|nano[-_. ]?banana", re.I)
def is_image_tool(name: Any) -> bool:
    return isinstance(name, str) and bool(IMAGE_TOOL_RE.search(name))
def session_images_generated(session: "Session") -> int:
    subs = list(session.iter_sessions())
    if any(isinstance(s.metadata.get("images_generated"), int) for s in subs):
        return sum(int(s.metadata.get("images_generated") or 0) for s in subs)
    turns = list(session.iter_turns(recursive=True))
    failed = {t.tool.id for t in turns
              if t.kind == "tool_result" and t.tool and t.tool.id and (t.tool.is_error or t.tool.is_rejected)}
    return sum(1 for t in turns if t.kind == "tool_call" and t.tool and is_image_tool(t.tool.name)
               and not (t.tool.id and t.tool.id in failed))
PLEASE_THANKS_RE = re.compile(r"\b(please|pls|plz|thank\s*you|thankyou|thanks|thx)\b", re.I)
ABSOLUTELY_RIGHT_RE = re.compile(r"\byou(?:'re|\s+are|re)\s+absolutely\s+(?:right|correct)\b", re.I)
TOLD_WRONG_PHRASES = (
    r"(?:that|this)(?:'s|\s+is|s)\s+(?:just\s+|totally\s+|completely\s+|still\s+)?wrong",
    r"you(?:'re|\s+are|re)\s+(?:just\s+|totally\s+|completely\s+|still\s+)?wrong",
    r"(?:that|this)(?:'s|\s+is|s)\s+(?:still\s+)?not\s+(?:right|correct)",
    r"(?:that|this)(?:'s|\s+is|s)\s+(?:still\s+)?incorrect",
    r"(?:that|this)(?:'s|\s+is|s)\s+not\s+what\s+i\s+(?:asked|wanted|said|meant)",
    r"you\s+(?:made|have\s+made)\s+a\s+mistake",
    r"you\s+got\s+(?:that|this)\s+wrong",
    r"(?:that|this)\s+isn't\s+(?:right|correct)",
)
TOLD_WRONG_RE = re.compile(r"\b(?:" + "|".join(TOLD_WRONG_PHRASES) + r")\b", re.I)
_NEGATED_BEFORE_RE = re.compile(r"(?:\bnot|n't|\bnever|\bif|\bwhether|\bwhy|\bunless|\bwhat\s+if)\s+(?:\w+\s+){0,2}$", re.I)
_CODE_FENCE_RE = re.compile(r"```.*?(?:```|\Z)", re.S)
_INLINE_CODE_RE = re.compile(r"`[^`\n]*`")
_TAG_BLOCK_RE = re.compile(r"<([A-Za-z][\w:-]*)(?:\s[^>]*)?>.*?</\1\s*>", re.S)
_QUOTED_LINE_RE = re.compile(r"(?m)^\s*>.*$")
PASTE_CHARS = 2000
PASTE_EDGE = 300
def _own_words(text: str) -> str:
    t = text.replace("\u2019", "'").replace("\u2018", "'")
    for rx in (_CODE_FENCE_RE, _INLINE_CODE_RE, _TAG_BLOCK_RE, _QUOTED_LINE_RE):
        t = rx.sub(" ", t)
    return t
def _edges(t: str) -> List[str]:
    return [t] if len(t) <= PASTE_CHARS else [t[:PASTE_EDGE], t[-PASTE_EDGE:]]
def says_please_or_thanks(text: Optional[str]) -> bool:
    return bool(text) and any(PLEASE_THANKS_RE.search(p) for p in _edges(_own_words(text)))
def says_absolutely_right(text: Optional[str]) -> bool:
    return bool(text) and bool(ABSOLUTELY_RIGHT_RE.search(text.replace("\u2019", "'").replace("\u2018", "'")))
def says_you_were_wrong(text: Optional[str]) -> bool:
    if not text:
        return False
    for part in _edges(_own_words(text)):
        for m in TOLD_WRONG_RE.finditer(part):
            if not _NEGATED_BEFORE_RE.search(part[max(0, m.start() - 40):m.start()]):
                return True
    return False
def session_phrase_counts(session: "Session") -> Optional[Dict[str, int]]:
    prompts = session.prompts()
    replies = [t for t in session.turns if t.kind == "response" and t.role == "assistant" and not t.is_sidechain
               and t.on_main_branch]
    if not any(t.text for t in prompts) and not any(t.text for t in replies):
        return None
    return {"please_thanks": sum(1 for t in prompts if says_please_or_thanks(t.text)),
            "absolutely_right": sum(1 for t in replies if says_absolutely_right(t.text)),
            "told_wrong": sum(1 for t in prompts if says_you_were_wrong(t.text))}
_TEST_CMD_RE = re.compile(r"\b(pytest|unittest|npm (run )?test|yarn test|pnpm test|go test|cargo test|jest|vitest|mocha|rspec|phpunit|mvn test|gradle test|make test|tox)\b")
_GIT_CMD_RE = re.compile(r"(^|[;&|\s])git\s+(commit|push|merge|rebase|checkout|switch|pull)\b")
def compute_signals(session: Session, idle_cutoff: timedelta = timedelta(minutes=5), earlier_chats: int = 0
                    ) -> Dict[str, Any]:
    main = session.turns
    everything = list(session.iter_turns(recursive=True))
    prompts = session.prompts()
    prompt_lens = [t.char_count for t in prompts]
    tool_calls = [t for t in everything if t.kind == "tool_call" and t.tool]
    tool_results = [t for t in everything if t.kind == "tool_result" and t.tool]
    tokens = session.token_totals(recursive=True)
    shell_cmds = [t.tool.input_summary or "" for t in tool_calls if t.tool.category == "shell"]
    branches = sum(1 for t in main if not t.on_main_branch)
    wall = session.wall_time()
    modes = [t.permission_mode for t in main if t.permission_mode]
    mode_changes = sum(1 for a, b in zip(modes, modes[1:]) if a != b)
    limit_windows = usage_limit_windows(session)
    return {
        "source": session.source,
        "human_prompts": len(prompts),
        "slash_commands": sum(1 for t in main if t.kind == "command" and not t.is_sidechain),
        "shell_escapes": sum(1 for t in main if t.kind == "shell"),
        "avg_prompt_chars": (sum(prompt_lens) / len(prompt_lens)) if prompt_lens else 0.0,
        "max_prompt_chars": max(prompt_lens) if prompt_lens else 0,
        "prompts_with_attachments": sum(1 for t in prompts if t.attachments),
        "assistant_responses": sum(1 for t in main if t.kind == "response"),
        "thinking_blocks": sum(1 for t in everything if t.kind == "thinking"),
        "tool_calls_total": len(tool_calls),
        "tool_calls_main": sum(1 for t in tool_calls if not t.is_sidechain),
        "tool_calls_by_name": dict(Counter(t.tool.name for t in tool_calls)),
        "tool_calls_by_category": dict(Counter(t.tool.category or "other" for t in tool_calls)),
        "tool_errors": sum(1 for t in tool_results if t.tool.is_error and not t.tool.is_rejected),
        "tool_rejections": sum(1 for t in tool_results if t.tool.is_rejected),
        "tool_interruptions": sum(1 for t in tool_results if t.tool.is_interrupted),
        "interrupts": sum(1 for t in main if t.kind == "interrupt"),
        "test_runs": sum(1 for c in shell_cmds if _TEST_CMD_RE.search(c)),
        "git_write_cmds": sum(1 for c in shell_cmds if _GIT_CMD_RE.search(c)),
        "mcp_calls": sum(1 for t in tool_calls if t.tool.category == "mcp"),
        "mcp_servers": sorted({t.tool.mcp_server for t in tool_calls if t.tool.mcp_server}),
        "subagents_direct": len(session.subagents),
        "subagents_total": sum(1 for _ in session.iter_sessions()) - 1,
        "skills_used": sorted({t.skill for t in everything if t.skill}
                              | {t.tool.input_summary for t in tool_calls if t.tool.name == "Skill" and t.tool.input_summary}),
        "plugins_used": sorted({t.plugin for t in everything if t.plugin}),
        "model_mix": dict(Counter(normalize_model(t.model) for t in everything if t.kind == "response" and t.model)),
        "effort_levels": dict(Counter(t.effort for t in everything if t.kind in ("response", "tool_call", "thinking") and t.effort)),
        "permission_modes": sorted(set(modes)),
        "permission_mode_changes": mode_changes,
        "mode_change_events": sum(1 for t in main if t.kind == "mode_change"),
        "compactions": sum(1 for t in main if t.kind == "compaction" and t.extra.get("boundary", True)),
        "api_errors": sum(1 for t in everything if t.kind == "error"),
        "branches_abandoned_turns": branches,
        "active_minutes": session.active_time(idle_cutoff).total_seconds() / 60.0,
        "wall_minutes": (wall.total_seconds() / 60.0) if wall is not None else None,
        "tokens": asdict(tokens),
        "est_tokens": session_estimate(session, earlier_chats),
        "estimated_cost_usd": round(session.estimated_cost_usd(recursive=True), 4),
        "background_launches": sum(1 for t in main if t.kind == "tool_call" and t.tool and (
            t.extra.get("background") or (t.tool.name or "").lower() in _BACKGROUND_NAMES)),
        "queued_prompts": sum(1 for t in main if t.is_human_input and t.extra.get("queued")),
        "active_spans": active_spans([t.timestamp for t in main if t.timestamp and not t.is_sidechain],
                                     bridges=work_bridges(main, idle_cutoff)),
        "work_bridges": [[_utc_iso(a), _utc_iso(b)] for a, b in work_bridges(main, idle_cutoff)][-MAX_SPANS:],
        "lines_added": session_lines_added(session),
        "images_generated": session_images_generated(session),
        **(session_phrase_counts(session) or {"please_thanks": None, "absolutely_right": None, "told_wrong": None}),
        "usage_limit_hits": len(limit_windows),
        "usage_limit_windows": limit_windows,
    }
EST_CHARS_PER_TOKEN = 4
EST_CONTEXT_CAP_TOKENS = 128_000
EST_BASE_SYSTEM_TOKENS = 2_000
EST_MEMORY_TOKENS_PER_EARLIER_CHAT = 10
EST_MEMORY_CAP_TOKENS = 3_000
EST_IMAGE_TOKENS = 1_000
EST_FILE_TOKENS = 2_000
EST_FILE_CAP_TOKENS = 32_000
EST_TOOL_RESULT_CAP_TOKENS = 32_000
def memory_tokens(earlier_chats: int) -> int:
    return min(EST_MEMORY_CAP_TOKENS, max(0, int(earlier_chats)) * EST_MEMORY_TOKENS_PER_EARLIER_CHAT)
def attachment_tokens(a: "Attachment") -> int:
    if a.kind == "image":
        return EST_IMAGE_TOKENS
    if a.extracted_chars:
        return min(EST_FILE_CAP_TOKENS, int(a.extracted_chars) // EST_CHARS_PER_TOKEN)
    if a.size_bytes and str(a.mime or "").startswith("text/"):
        return min(EST_FILE_CAP_TOKENS, int(a.size_bytes) // EST_CHARS_PER_TOKEN)
    return EST_FILE_TOKENS if a.kind in ("file", "pasted_text") else 0
def estimate_tokens(turns: Iterable[Tuple], *, earlier_chats: int = 0) -> Dict[str, int]:
    cap = EST_CONTEXT_CAP_TOKENS
    per_reply = EST_BASE_SYSTEM_TOKENS + memory_tokens(earlier_chats)
    seen = 0.0
    inp = out = 0.0
    same_call = False
    for t in turns:
        role, chars = t[0], max(0, int(t[1] or 0))
        extra = max(0, int(t[2] or 0)) if len(t) > 2 else 0
        tok = chars / EST_CHARS_PER_TOKEN
        if role == "thinking":
            out += tok
            continue
        seen += extra
        if role == "assistant":
            inp += min(seen, cap) + per_reply
            out += tok
            same_call = True
        elif role == "tool_call":
            if not same_call:
                inp += min(seen, cap) + per_reply
            out += tok
            same_call = True
        else:
            same_call = False
            if role == "tool_result":
                tok = min(tok, EST_TOOL_RESULT_CAP_TOKENS)
        seen += tok
    return {"input": int(inp), "output": int(out)}
def session_estimate(session: "Session", earlier_chats: int = 0) -> Optional[Dict[str, int]]:
    if session.token_totals(recursive=True).total > 0:
        return None
    human = {id(t) for t in session.prompts()}
    seq = []
    for t in session.turns:
        if not t.on_main_branch:
            continue
        if id(t) in human:
            seq.append(("user", t.char_count, sum(attachment_tokens(a) for a in t.attachments)))
        elif t.kind == "response":
            seq.append(("assistant", t.char_count))
        elif t.kind == "thinking":
            seq.append(("thinking", t.char_count))
        elif t.kind == "tool_call" and not t.is_sidechain:
            seq.append(("tool_call", t.char_count))
        elif t.kind == "tool_result" and not t.is_sidechain:
            seq.append(("tool_result", t.char_count))
    est = estimate_tokens(seq, earlier_chats=earlier_chats)
    return est if est["input"] or est["output"] else None
_BACKGROUND_NAMES = {"monitor", "schedulewakeup", "croncreate", "taskcreate", "remotetrigger"}
SPAN_IDLE = timedelta(minutes=5)
MAX_SPANS = 200
def _utc_iso(d: datetime) -> str:
    return d.astimezone(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
def merge_intervals(parts: Iterable[Tuple[datetime, datetime]]) -> List[List[datetime]]:
    out: List[List[datetime]] = []
    for a, b in sorted(parts):
        if out and a <= out[-1][1]:
            out[-1][1] = max(out[-1][1], b)
        else:
            out.append([a, b])
    return out
def interval_length(parts: Iterable[Tuple[datetime, datetime]]) -> timedelta:
    return sum((b - a for a, b in merge_intervals(parts)), timedelta(0))
NO_PROMPT_MODES = frozenset({"auto", "bypassPermissions", "dontAsk", "never"})
ASKS_PERSON_TOOLS = frozenset({"askuserquestion", "exitplanmode", "enterplanmode", "request_user_input"})
SHELL_DEFAULT_TIMEOUT_S = 120.0
OTHER_TOOL_LIMIT_S = 600.0
BRIDGE_SLACK_S = 30.0
def work_bridges(turns: Iterable["Turn"], idle: timedelta = SPAN_IDLE) -> List[Tuple[datetime, datetime]]:
    main = sorted((t for t in turns if t.timestamp and not t.is_sidechain), key=lambda t: t.timestamp)
    results = {t.tool.id: t for t in main if t.kind == "tool_result" and t.tool and t.tool.id}
    out: List[Tuple[datetime, datetime]] = []
    mode: Optional[str] = None
    for t in main:
        mode = t.permission_mode or mode
        if t.kind != "tool_call" or not t.tool or not t.tool.id or t.extra.get("background"):
            continue
        if (t.permission_mode or mode) not in NO_PROMPT_MODES or (t.tool.name or "").lower() in ASKS_PERSON_TOOLS:
            continue
        r = results.get(t.tool.id)
        if r is None or r.tool.is_rejected:
            continue
        run = (r.timestamp - t.timestamp).total_seconds()
        if run <= idle.total_seconds():
            continue
        if t.tool.category == "shell":
            limit = float(t.extra.get("timeout_s") or SHELL_DEFAULT_TIMEOUT_S) + BRIDGE_SLACK_S
        elif t.tool.category == "agent":
            ms = r.extra.get("agent_totalDurationMs")
            if not isinstance(ms, (int, float)) or isinstance(ms, bool) or ms <= 0:
                continue
            limit = ms / 1000.0 + BRIDGE_SLACK_S
        else:
            limit = OTHER_TOOL_LIMIT_S
        credit = min(run, limit)
        if credit > idle.total_seconds():
            out.append((t.timestamp, t.timestamp + timedelta(seconds=credit)))
    return out
def active_spans(stamps: List[datetime], idle: timedelta = SPAN_IDLE,
                 bridges: Iterable[Tuple[datetime, datetime]] = ()) -> List[List[str]]:
    ts = sorted(stamps)
    out: List[List[datetime]] = []
    for t in ts:
        if out and t - out[-1][1] <= idle:
            out[-1][1] = t
        else:
            out.append([t, t])
    merged = merge_intervals([(a, b) for a, b in out] + list(bridges))
    return [[_utc_iso(a), _utc_iso(b)] for a, b in merged][-MAX_SPANS:]
