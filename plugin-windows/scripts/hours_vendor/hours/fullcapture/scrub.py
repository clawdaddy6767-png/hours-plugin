from __future__ import annotations
import re
import sys
from typing import Any, Dict, List, Optional
from ..grader import privacy as _p
PROFILE = "full-1"
NO_SCRUB_KEYS = frozenset({
    "uuid", "parentUuid", "sessionId", "session_id", "requestId", "request_id", "id", "tool_use_id", "toolUseID",
    "toolUseId", "messageId", "message_id", "leafUuid", "timestamp", "type", "role", "model", "stop_reason",
    "stop_sequence", "version", "gitBranch", "cwd", "userType", "isSidechain", "isMeta", "agentId", "slug",
    "parent_tool_use_id", "promptId", "sourceToolAssistantUUID", "logicalParentUuid", "entrypoint", "subtype",
    "level", "name", "signature", "media_type", "encoding",
})
BINARY_KEY = "hours_bytes"
_PROVIDER = [(k, pat) for k, pat in _p.SECRET_PATTERNS if k in _p.PROVIDER_KINDS or k in ("JWT", "CONN_STRING")]
_URL_CRED = dict(_p.SECRET_PATTERNS)["URL_CREDENTIALS"]
_KEY_SEGS = frozenset({
    "key", "secret", "token", "password", "passwd", "pwd", "pass", "passphrase", "auth", "authorization", "credential",
    "credentials", "cred", "creds", "private", "dsn", "cookie", "apikey", "accesskey", "secretkey", "privatekey",
    "authtoken", "bearer",
})
_URL_PRE = frozenset({"database", "db", "redis", "mongo", "postgres", "mysql", "sentry"})
_CAMEL = re.compile(r"([a-z0-9])([A-Z])")
_NAME_REST = r"[A-Za-z0-9_.\-]{0,60}" + ("+" if sys.version_info >= (3, 11) else "")
ENV_RE = re.compile(
    r"""(?<![\w$])(?P<name>[A-Za-z_]""" + _NAME_REST + r""")(?:\\?["'`])?[ \t]*(?::=|:|=)[ \t]*"""
    r"""(?P<pfx>(?:Bearer|Basic|Token)[ \t]+)?"""
    r"""(?:(?P<q>\\?["'`])(?P<qv>[^\s"'`\\]{6,256})|(?P<bv>[^\s"'`,;()\[\]{}<>\\]{6,256}))""")
_STOP_VALUES = frozenset({
    "none", "null", "true", "false", "undefined", "nil", "changeme", "change_me", "change-me", "placeholder", "example",
    "password", "secret", "token", "string", "required", "optional", "hidden", "redacted", "bearer", "basic",
    "disabled", "enabled", "default", "unknown", "empty", "missing", "invalid", "expired", "unset", "yourpassword",
    "password123", "mypassword", "testpassword", "test_password", "dummy", "sample", "foobar", "secret123", "apikey",
    "api_key", "api-key", "access_token", "refresh_token", "id_token", "auth_token", "authorization", "sessionid",
    "session_id", "client_secret", "mytoken", "mysecret", "tokenvalue", "token_value", "secretkey", "secret_key",
})
_PLACEHOLDERISH = re.compile(r"(?i)^(?:x{3,}|\*{3,}|\.{3,}|-{3,}|_{3,}|\?{3,}|\.\.\.|0{6,})$|your[_-]|[_-]here$|"
                             r"^(?:my|the|some|new|old|test|dummy|example|sample)[_-]?(?:api[_-]?)?"
                             r"(?:key|token|secret|password|pass)$|^<|>$|\$\{|\{\{|\}\}|^\$[A-Za-z_]|^%[sd(]|"
                             r"process\.env|os\.environ|getenv|environ|^\.{0,2}/|^~/|^https?://|^[A-Za-z]:\\|"
                             r"^(?:self|this|cls|args|kwargs|config|settings|options|opts|req|res|ctx|env|data)\.")
_IDENT_DOTTED = re.compile(r"^[A-Za-z_][A-Za-z0-9_]*(?:\.[A-Za-z_][A-Za-z0-9_]*)+$")
def _segments(name: str) -> List[str]:
    return [s for s in re.split(r"[^A-Za-z0-9]+", _CAMEL.sub(r"\1_\2", name).lower()) if s]
def _secret_name(name: str) -> bool:
    segs = _segments(name)
    if not segs:
        return False
    if segs[-1] in _KEY_SEGS:
        return True
    return len(segs) >= 2 and segs[-1] == "url" and segs[-2] in _URL_PRE
def _literal_ok(name: str, v: str, quoted: bool, nxt: str) -> bool:
    if not any(c.isalpha() for c in v) or v.lower() in _STOP_VALUES or _PLACEHOLDERISH.search(v):
        return False
    if _p.PLACEHOLDER_RE.search(v) or "<" in v or ">" in v or v.startswith("$"):
        return False
    if any(c in v for c in "()[]{};") or (not quoted and "," in v):
        return False
    if _IDENT_DOTTED.match(v):
        return False
    if not quoted and nxt and nxt in "([.":
        return False
    segs = _segments(name)
    if segs == ["key"] and not (len(v) >= 16 and any(c.isdigit() for c in v) and any(c.isalpha() for c in v)):
        return False
    if segs[-1] == "key" and not any(c.isdigit() for c in v):
        return False
    if re.fullmatch(r"[0-9a-fA-F]{8}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{12}", v):
        return False
    if re.fullmatch(r"[A-Za-z_.\-]+", v) and (v.islower() or v.isupper()):
        return False
    if "/" in v and "+" not in v and "=" not in v and re.fullmatch(r"[\w.\-]+(?:/[\w.\-]+)+", v) and not (
            len(v) >= 24 and "." not in v and "-" not in v and any(c.isupper() for c in v)
            and any(c.islower() for c in v)):
        return False
    if not quoted:
        upper_name = name.upper() == name and len(name) > 3
        has_digit = any(c.isdigit() for c in v)
        has_sym = any(c in "!@#%^&*+/=~-" for c in v)
        if not (has_digit or has_sym or (upper_name and not v.islower())):
            return False
        if re.fullmatch(r"[a-z_]+(?:[-_][a-z0-9_]+)*", v) and not has_digit:
            return False
    return True
_COOKIE_RE = re.compile(r"(?im)^([ \t]*(?:set-)?cookie[ \t]*:[ \t]*)([^\r\n]{12,2000})$")
_RUN_RE = re.compile(r"(?<![A-Za-z0-9_\-+/.\\:@%])[A-Za-z0-9_\-]{32,}(?![A-Za-z0-9_\-+/.\\:@%])")
_HEX_RE = re.compile(r"[0-9a-fA-F]+")
_UUID_IN = re.compile(r"[0-9a-fA-F]{8}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{12}")
_CTX_WORDS = ("sha1-", "sha256-", "sha384-", "sha512-", "integrity", "nonce", "hash", "checksum", "digest", "etag",
              "commit", "sha")
_ID_PREFIX = re.compile(r"^(?:toolu|msg|req|srvtoolu|call|run|sess|resp|chatcmpl|file|asst|thread|batch)[_-]")
ENTROPY_MIN = 4.3
_SSN_RE = re.compile(r"(?<![\w-])(\d{3})-(\d{2})-(\d{4})(?![\w-])")
_CARD_PREFIX = re.compile(r"^(?:4|5[1-5]|2(?:2[2-9]|[3-6]\d|7[01]|720)|3[47]|6011|65|64[4-9]|35|30[0-5]|3[689])")
class FullScrubber(_p.Scrubber):
    def __init__(self) -> None:
        super().__init__()
        self.rules: Dict[str, int] = {}
    def _count(self, rule: str) -> None:
        self.rules[rule] = self.rules.get(rule, 0) + 1
    def snapshot(self) -> Dict[str, int]:
        return dict(self.rules)
    def scrub(self, text: Optional[str]) -> Optional[str]:
        if not text or not isinstance(text, str):
            return text
        return self._full(text)
    def scrub_tree(self, obj: Any) -> Any:
        if isinstance(obj, str):
            return self.scrub(obj)
        if isinstance(obj, list):
            return [self.scrub_tree(v) for v in obj]
        if isinstance(obj, dict):
            if BINARY_KEY in obj:
                self._count("attachment")
                n = obj.get("bytes")
                return {"hours_skipped": "binary", "bytes": n if isinstance(n, int) and not isinstance(n, bool) else None}
            return {k: (v if k in NO_SCRUB_KEYS else self.scrub_tree(v)) for k, v in obj.items()}
        return obj
    def _attachment(self, m: "re.Match") -> str:
        v = m.group(0)
        self._count("attachment")
        return self._tier("ATTACHMENT", "%d:%s" % (len(v), v[:64]))
    def _full(self, text: str) -> str:
        if "base64," in text:
            text = _p.DATA_URI_RE.sub(self._attachment, text)
        if len(text) >= 400 and max(map(len, text.split())) >= 400:
            text = _p.B64_BLOB_RE.sub(self._attachment, text)
        if "-----BEGIN" in text:
            text = self._provider_sub(text, "PRIVATE_KEY", dict(_p.SECRET_PATTERNS)["PRIVATE_KEY"])
        for kind, pat in _PROVIDER:
            if kind == "PRIVATE_KEY":
                continue
            req = _p._REQUIRES.get(kind)
            if req and not _p.has_any(text, req):
                continue
            text = self._provider_sub(text, kind, pat)
        if "://" in text:
            text = _URL_CRED.sub(lambda m: self._count("url_credentials") or self._tier(
                "SECRET_URL_CREDENTIALS", m.group(0), "structured"), text)
        text = self._env(text)
        if len(text) >= 32:
            text = self._entropy(text)
        if "-" in text:
            text = _SSN_RE.sub(self._ssn, text)
        if len(text) >= 13 and _p.has_digit(text):
            text = _p.PII_PATTERNS[1][1].sub(self._card, text)
        return self._tier_a(text)
    def _provider_sub(self, text: str, kind: str, pat: "re.Pattern") -> str:
        rule = "provider" if kind in _p.PROVIDER_KINDS else "structured"
        def rep(m: "re.Match") -> str:
            self._count(kind.lower())
            return self._hit(rule, "SECRET_" + kind, m.group(0))
        return pat.sub(rep, text)
    def _ssn(self, m: "re.Match") -> str:
        a, g, s = m.group(1), m.group(2), m.group(3)
        if a in ("000", "666") or a.startswith("9") or g == "00" or s == "0000":
            return m.group(0)
        self._count("ssn")
        return self._hit("pii", "SSN", m.group(0))
    def _card(self, m: "re.Match") -> str:
        raw = m.group(0)
        digits = "".join(c for c in raw if c.isdigit())
        if not _p._luhn(raw) or not _CARD_PREFIX.match(digits):
            return raw
        self._count("card")
        return self._hit("pii", "CARD", raw)
    def _env(self, text: str) -> str:
        low = text.lower()
        if "cookie" in low:
            def cookie(m: "re.Match") -> str:
                if _p.PLACEHOLDER_RE.search(m.group(2)) and len(_p.PLACEHOLDER_RE.sub("", m.group(2))) < 6:
                    return m.group(0)
                self._count("cookie")
                return m.group(1) + self._hit("labeled", "SECRET", m.group(2))
            text = _COOKIE_RE.sub(cookie, text)
        if not _p.has_any(low, ("key", "secret", "token", "pass", "pwd", "auth", "cred", "private", "dsn",
                                      "cookie", "database_url", "db_url", "databaseurl")):
            return text
        def rep(m: "re.Match") -> str:
            name = m.group("name")
            if not _secret_name(name):
                return m.group(0)
            quoted = m.group("q") is not None
            v = m.group("qv") if quoted else m.group("bv")
            nxt = m.string[m.end():m.end() + 1]
            if not _literal_ok(name, v, quoted, nxt):
                return m.group(0)
            s, e = (m.start("qv"), m.end("qv")) if quoted else (m.start("bv"), m.end("bv"))
            self._count("env_assignment")
            return m.group(0)[:s - m.start()] + self._hit("labeled", "SECRET", v) + m.group(0)[e - m.start():]
        return ENV_RE.sub(rep, text)
    def _entropy(self, text: str) -> str:
        spans = None
        def rep(m: "re.Match") -> str:
            nonlocal spans
            v = m.group(0)
            n = len(v)
            if n >= 200:
                return v
            if (not (any(c.isupper() for c in v) and any(c.islower() for c in v) and any(c.isdigit() for c in v))
                    or _HEX_RE.fullmatch(v) or _UUID_IN.search(v) or _ID_PREFIX.match(v) or "--" in v
                    or v.count("-") + v.count("_") > n // 4):
                return v
            s = m.start()
            if any(w in text[max(0, s - 12):s].lower() for w in _CTX_WORDS):
                return v
            if text[max(0, s - 7):s] == "base64,":
                return v
            if "base64," in text:
                if spans is None:
                    spans = [(x.start(), x.end()) for x in _p.DATA_URI_RE.finditer(text)]
                if any(a <= s < b for a, b in spans):
                    return v
            if _p._entropy(v) < ENTROPY_MIN:
                return v
            self._count("entropy")
            return self._hit("entropy", "SECRET", v)
        return _RUN_RE.sub(rep, text)
