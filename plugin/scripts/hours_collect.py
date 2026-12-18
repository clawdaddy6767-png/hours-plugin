from __future__ import annotations
import argparse
import dataclasses
import datetime as _dt
import errno
import gzip
import hashlib
import json
import logging
import logging.handlers
import os
import platform
import re
import secrets
import shutil
import socket
import sqlite3
import sys
import tempfile
import threading
import time
import traceback
import urllib.error
import urllib.parse
import urllib.request
import uuid
from typing import Any, Dict, Iterable, List, Optional, Tuple
WINDOWS = os.name == "nt"
if WINDOWS:
    import msvcrt
else:
    import fcntl
HERE = os.path.dirname(os.path.abspath(__file__))
PLUGIN_ROOT = os.path.dirname(HERE)
VENDOR = os.path.join(HERE, "hours_vendor")
if VENDOR not in sys.path:
    sys.path.insert(0, VENDOR)
from hours.grader import health as _health
from hours.grader import render as _render
from hours.grader.privacy import Scrubber, clean_title
from hours.model import compute_signals
from hours.parsers import antigravity as _agy
from hours.parsers import codex as _codex
from hours.parsers import copilot_cli as _copilot
from hours.parsers import cursor as _cursor
from hours.parsers import hermes as _hermes
from hours.parsers import nanoclaw as _nanoclaw
from hours.parsers import openclaw as _openclaw
from hours.parsers import opencode as _opencode
from hours.parsers import pi as _pi
from hours.parsers import gemini_cli as _gemini
from hours.parsers import more_tools as _more
from hours.parsers import sources as _sources
from hours.parsers._common import ZstdUnavailable, zstd_decoder
from hours.parsers import claude_code as _cc
from hours.parsers.claude_code import parse_session_file
from hours.fingerprint import views as _views
from hours.fingerprint.core import parse_ts as _auth_ts
from hours.fingerprint.skeleton import record_hash as _rec_hash, record_key as _rec_key
BUNDLE_FORMAT = "hours.bundle/1"
SCHEMA_VERSION = 1
SIGNALS_VERSION = 2
IDLE_MINUTES = 10
STOP_THROTTLE_SECONDS = 600
STOP_SWEEP_TOOLS = ("antigravity",)
WITNESS_FILE = "witness.json"
WITNESS_CHUNK = 5000
WITNESS_READ_CAP = 64 << 20
WITNESS_KEEP = 500
DEMO_LINE_TYPE = "x-hours-demo"
WITNESS_TOOLS = ("claude_code", "codex", "gemini_cli", "antigravity", "copilot_cli")
VIEW_TOOLS = WITNESS_TOOLS + ("claude_cowork",)
TOOLS = WITNESS_TOOLS + ("cursor", "opencode", "pi", "hermes", "openclaw", "nanoclaw")
TOOL_LABELS = {"claude_code": "Claude Code", "codex": "Codex", "gemini_cli": "Gemini CLI",
               "antigravity": "Antigravity", "copilot_cli": "Copilot CLI", "cursor": "Cursor", "opencode": "OpenCode",
               "pi": "Pi", "hermes": "Hermes", "openclaw": "OpenClaw", "nanoclaw": "NanoClaw"}
PLUGIN_NAMES = {"claude_code": "hours", "codex": "hours-codex", "gemini_cli": "hours-gemini-cli",
                "antigravity": "hours-antigravity", "copilot_cli": "hours-copilot-cli", "cursor": "hours-cursor"}
TOOLS = TOOLS + _more.TOOLS
TOOL_LABELS.update(_more.LABELS)
PLUGIN_NAMES.update(_more.PLUGIN_NAMES)
MANIFESTS = (os.path.join(".claude-plugin", "plugin.json"), os.path.join(".codex-plugin", "plugin.json"),
             os.path.join(".cursor-plugin", "plugin.json"), "gemini-extension.json", "plugin.json")
LOCK_WAIT_SECONDS = 900
LOG_BYTES = 1_000_000
LOG_BACKUPS = 3
FIRST_REQUEST_TIMEOUT = 90.0
REQUEST_TIMEOUT = 60.0
PROGRESS_TIMEOUT = 10.0
RETRIES = 3
OUTAGE_SECONDS = 600.0
MAX_BACKOFF = 30.0
UPLOAD_THREADS = 4
BUNDLE_TIMEOUT = 300.0
STOP_FILE = "stop_request"
PROGRESS_MIN_INTERVAL = 1.0
MAX_REPLY_BYTES = 1_000_000
CODE_RE = re.compile(r"^HRS-[A-Z2-9]{4}-[A-Z2-9]{4}$")
CLOCK_START_RE = re.compile(r"^[0-9]{9,11}$")
CLOCK_START_SKEW = 600
CODES_TRIED_FILE = "codes_tried.json"
CODES_TRIED_KEEP = 50
AUTO_PAIR_LOCK_WAIT = 120
TOKEN_RE = re.compile(r"^[A-Za-z0-9._~+/=-]{16,512}$")
BATCH_ID_RE = re.compile(r"^[A-Za-z0-9_-]{1,64}$")
FULL_ID_RE = re.compile(r"^[A-Za-z0-9_-]{8,64}$")
FULL_TIMEOUT = 120.0
_HTTPS_HOST_RE = re.compile(r"^(?P<host>[a-z0-9](?:[a-z0-9-]*[a-z0-9])?(?:\.[a-z0-9](?:[a-z0-9-]*[a-z0-9])?)*)"
                            r"(?::(?P<port>\d{1,5}))?$")
_HTTP_LOCAL_RE = re.compile(r"^(?:localhost|127\.0\.0\.1|\[::1\])(?::\d{1,5})?$")
log = logging.getLogger("hours.collector")
RUNNING_TOOL = ["claude_code"]
MAC_PLUGIN_ID = "hours@hours"
WIN_PLUGIN_ID = "hours-windows@hours"
PLUGIN_ID = WIN_PLUGIN_ID if WINDOWS else MAC_PLUGIN_ID
DETACHED_PROCESS = 0x00000008
CREATE_NEW_PROCESS_GROUP = 0x00000200
CREATE_BREAKAWAY_FROM_JOB = 0x01000000
CREATE_NO_WINDOW = 0x08000000
BELOW_NORMAL_PRIORITY_CLASS = 0x00004000
def flock_nb(fh: Any) -> None:
    if WINDOWS:
        fh.seek(0)
        msvcrt.locking(fh.fileno(), msvcrt.LK_NBLCK, 1)
    else:
        fcntl.flock(fh.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
def funlock(fh: Any) -> None:
    if WINDOWS:
        fh.seek(0)
        msvcrt.locking(fh.fileno(), msvcrt.LK_UNLCK, 1)
    else:
        fcntl.flock(fh.fileno(), fcntl.LOCK_UN)
def background_python() -> str:
    exe = sys.executable or "/usr/bin/python3"
    if WINDOWS and os.path.basename(exe).lower() == "python.exe":
        w = os.path.join(os.path.dirname(exe), "pythonw.exe")
        if os.path.isfile(w):
            return w
    return exe
def popen_detached(cmd: List[str], low_priority: bool = False) -> Any:
    import subprocess
    kw: Dict[str, Any] = {"stdin": subprocess.DEVNULL, "stdout": subprocess.DEVNULL, "stderr": subprocess.DEVNULL,
                          "close_fds": True, "cwd": os.path.expanduser("~")}
    if not WINDOWS:
        kw["start_new_session"] = True
        if low_priority and hasattr(os, "nice"):
            kw["preexec_fn"] = lambda: os.nice(15)
        return subprocess.Popen(cmd, **kw)
    flags = DETACHED_PROCESS | CREATE_NEW_PROCESS_GROUP | (BELOW_NORMAL_PRIORITY_CLASS if low_priority else 0)
    try:
        return subprocess.Popen(cmd, creationflags=flags | CREATE_BREAKAWAY_FROM_JOB, **kw)
    except OSError:
        return subprocess.Popen(cmd, creationflags=flags, **kw)
def lower_priority(n: int) -> None:
    try:
        if WINDOWS:
            import ctypes
            k32 = ctypes.windll.kernel32
            k32.SetPriorityClass(k32.GetCurrentProcess(), BELOW_NORMAL_PRIORITY_CLASS)
        else:
            os.nice(n)
    except Exception:
        pass
def process_command(pid: int) -> str:
    import subprocess
    try:
        if WINDOWS:
            return subprocess.run(["powershell.exe", "-NoProfile", "-NonInteractive", "-Command",
                                   "(Get-CimInstance Win32_Process -Filter 'ProcessId=%d').CommandLine" % int(pid)],
                                  capture_output=True, text=True, timeout=20, creationflags=CREATE_NO_WINDOW).stdout
        return subprocess.run(["/bin/ps", "-o", "command=", "-p", str(int(pid))], capture_output=True, text=True,
                              timeout=5).stdout
    except Exception:
        return ""
def claude_app_dirs() -> List[str]:
    import glob
    out = [os.path.expanduser("~/Library/Application Support/Claude")]
    if os.environ.get("APPDATA"):
        out.append(os.path.join(os.environ["APPDATA"], "Claude"))
    if os.environ.get("LOCALAPPDATA"):
        out += sorted(glob.glob(os.path.join(glob.escape(os.environ["LOCALAPPDATA"]), "Packages", "Claude_*",
                                             "LocalCache", "Roaming", "Claude")))
    return out
def _env_float(name: str, default: float) -> float:
    try:
        v = float(os.environ.get(name, ""))
        return v if v >= 0 else default
    except ValueError:
        return default
def retry_base_seconds() -> float:
    return _env_float("HOURS_RETRY_BASE_SECONDS", 2.0)
def wake_seconds() -> float:
    return _env_float("HOURS_WAKE_SECONDS", 90.0)
def outage_seconds() -> float:
    return _env_float("HOURS_OUTAGE_SECONDS", OUTAGE_SECONDS)
class Cancelled(Exception):
    pass
_RUN: Dict[str, Any] = {"ddir": None, "started": 0.0, "checked": 0.0, "stop": False}
def start_run(ddir: str) -> None:
    _RUN.update(ddir=ddir, started=time.time(), checked=0.0, stop=False)
def stop_requested() -> bool:
    if _RUN["stop"] or not _RUN["ddir"]:
        return bool(_RUN["stop"])
    now = time.time()
    if now - _RUN["checked"] < 1.0:
        return False
    _RUN["checked"] = now
    try:
        _RUN["stop"] = os.path.getmtime(os.path.join(_RUN["ddir"], STOP_FILE)) > _RUN["started"]
    except OSError:
        pass
    return bool(_RUN["stop"])
def pause(seconds: float) -> None:
    end = time.time() + seconds
    while True:
        if stop_requested():
            raise Cancelled()
        left = end - time.time()
        if left <= 0:
            return
        time.sleep(min(0.5, left))
def plugin_version() -> str:
    for rel in MANIFESTS:
        try:
            with open(os.path.join(PLUGIN_ROOT, rel), "r") as fh:
                return str(json.load(fh).get("version") or "0.0.0")
        except Exception:
            continue
    return "0.0.0"
def vendor_info() -> Dict[str, Any]:
    try:
        with open(os.path.join(VENDOR, "VENDOR_MANIFEST.json"), "r") as fh:
            m = json.load(fh)
        return {"vendor_hash": m.get("vendor_hash"), "built_at_utc": m.get("built_at_utc")}
    except Exception:
        return {"vendor_hash": None, "built_at_utc": None}
def home_pointer_path() -> str:
    return os.path.expanduser(os.path.join("~", ".hours", "home.json"))
def read_home_pointer() -> Optional[str]:
    try:
        with open(home_pointer_path(), "r") as fh:
            d = str(json.load(fh).get("data_dir") or "")
    except Exception:
        return None
    if d and os.path.isabs(d) and os.path.isfile(os.path.join(d, "device.json")):
        return d
    return None
def write_home_pointer(ddir: str) -> None:
    real = os.path.realpath(ddir)
    base = os.path.dirname(home_pointer_path())
    if real == os.path.realpath(base):
        return
    os.makedirs(base, mode=0o700, exist_ok=True)
    write_atomic(home_pointer_path(), (json.dumps({"data_dir": real, "written_at_utc": _iso(
        _dt.datetime.now(_dt.timezone.utc))}, indent=1) + "\n").encode())
def data_dir(override: Optional[str] = None, tool: str = "claude_code") -> str:
    if override and "${" in override:
        override = None
    d = override or os.environ.get("HOURS_DATA_DIR")
    if not d and tool == "claude_code":
        d = os.environ.get("CLAUDE_PLUGIN_DATA")
    if not d and tool != "claude_code":
        d = read_home_pointer()
    d = d or os.path.expanduser("~/.hours")
    os.makedirs(d, mode=0o700, exist_ok=True)
    return d
def endpoint() -> str:
    return (os.environ.get("HOURS_ENDPOINT") or os.environ.get("CLAUDE_PLUGIN_OPTION_ENDPOINT") or "").strip()
def dev_inbox(override: Optional[str] = None) -> str:
    return override or os.environ.get("HOURS_DEV_INBOX") or os.path.expanduser("~/.hours/dev_inbox")
def setup_logging(ddir: str, also_stderr: bool = False) -> None:
    logdir = os.path.join(ddir, "logs")
    os.makedirs(logdir, mode=0o700, exist_ok=True)
    h = logging.handlers.RotatingFileHandler(os.path.join(logdir, "collector.log"), maxBytes=LOG_BYTES,
                                             backupCount=LOG_BACKUPS)
    h.setFormatter(logging.Formatter("%(asctime)s %(process)d %(levelname)s %(message)s"))
    log.handlers[:] = [h]
    if also_stderr:
        s = logging.StreamHandler(sys.stderr)
        s.setFormatter(logging.Formatter("%(levelname)s %(message)s"))
        log.addHandler(s)
    log.setLevel(logging.INFO)
    log.propagate = False
def log_exc(where: str) -> None:
    et, _ev, tb = sys.exc_info()
    frames = "".join(traceback.format_tb(tb)[-3:]).replace("\n", " | ")
    log.error("%s failed: %s at %s", where, et.__name__ if et else "?", frames)
def origin_of(url: str) -> Optional[str]:
    if not isinstance(url, str) or not url or len(url) > 2048 or any(ord(ch) <= 32 or ord(ch) == 127 for ch in url):
        return None
    try:
        p = urllib.parse.urlsplit(url)
    except ValueError:
        return None
    scheme, netloc = p.scheme.lower(), p.netloc.lower()
    if not netloc or "@" in netloc:
        return None
    if scheme == "https":
        m = _HTTPS_HOST_RE.match(netloc)
        if not m or (m.group("port") and not 0 < int(m.group("port")) < 65536):
            return None
    elif scheme == "http":
        if not _HTTP_LOCAL_RE.match(netloc):
            return None
    else:
        return None
    return "%s://%s" % (scheme, netloc)
def normalize_site(url: str) -> Optional[str]:
    o = origin_of(url)
    if not o:
        return None
    p = urllib.parse.urlsplit(url)
    if p.path not in ("", "/") or p.query or p.fragment or url.endswith("?") or url.endswith("#"):
        return None
    return o
SAME_SITE_HOSTS = {
    "1e41d2b648109901998a1a921b4640b8ab6a6321774dfb930b3056c24dd459ae": "hours",
    "e804d71adb5f0b1f70a5ff27386bde2ca120b8fcc15241d004feb5ead5e44bb8": "hours",
}
def site_key(url: str) -> Optional[str]:
    o = origin_of(url or "")
    if not o:
        return None
    scheme, _, netloc = o.partition("://")
    host, colon, port = netloc.partition(":")
    if host.startswith("www."):
        host = host[4:]
    group = None if colon else SAME_SITE_HOSTS.get(hashlib.sha256(host.encode("utf-8")).hexdigest())
    if group and scheme == "https":
        return "same-site:" + group
    return "%s://%s%s%s" % (scheme, host, colon, port)
def same_site(a: Optional[str], b: Optional[str]) -> bool:
    ka, kb = site_key(a or ""), site_key(b or "")
    return ka is not None and ka == kb
def _endpoint_allowed(url: str) -> bool:
    return origin_of(url) is not None
def device_path(ddir: str) -> str:
    return os.path.join(ddir, "device.json")
def load_device(ddir: str) -> Optional[Dict[str, Any]]:
    try:
        with open(device_path(ddir), "r") as fh:
            rec = json.load(fh)
    except Exception:
        return None
    if not isinstance(rec, dict) or not origin_of(str(rec.get("origin") or "")) \
            or not TOKEN_RE.match(str(rec.get("device_token") or "")):
        return None
    return rec
def save_device(ddir: str, rec: Dict[str, Any]) -> None:
    write_atomic(device_path(ddir), (json.dumps(rec, indent=1) + "\n").encode())
    os.chmod(device_path(ddir), 0o600)
def has_server_opt_in(ddir: str, origin: str) -> bool:
    try:
        with open(os.path.join(ddir, "opt_in.json"), "r") as fh:
            rec = json.load(fh)
    except Exception:
        return False
    return isinstance(rec, dict) and rec.get("source") == "server" and rec.get("origin") == origin \
        and bool(rec.get("version")) and bool(rec.get("accepted_at"))
def has_dev_opt_in(ddir: str) -> bool:
    return os.path.isfile(os.path.join(ddir, "dev_opt_in.json"))
def _pt_offset_hours(utc: _dt.datetime) -> int:
    y = utc.year
    mar_first_sun = 1 + (6 - _dt.date(y, 3, 1).weekday()) % 7
    nov_first_sun = 1 + (6 - _dt.date(y, 11, 1).weekday()) % 7
    start = _dt.datetime(y, 3, mar_first_sun + 7, 10, tzinfo=_dt.timezone.utc)
    end = _dt.datetime(y, 11, nov_first_sun, 9, tzinfo=_dt.timezone.utc)
    return -7 if start <= utc < end else -8
def to_pt(ts: float) -> _dt.datetime:
    utc = _dt.datetime.fromtimestamp(ts, _dt.timezone.utc)
    try:
        from zoneinfo import ZoneInfo
        return utc.astimezone(ZoneInfo("America/Los_Angeles"))
    except Exception:
        return utc.astimezone(_dt.timezone(_dt.timedelta(hours=_pt_offset_hours(utc))))
def pt_date(ts: float) -> str:
    d = to_pt(ts)
    return "%s %d, %d" % (d.strftime("%b"), d.day, d.year)
def human_bytes(n: int) -> str:
    n = int(n or 0)
    if n >= 1_000_000_000:
        return "%.1f GB" % (n / 1e9)
    if n >= 1_000_000:
        return "%.1f MB" % (n / 1e6)
    if n >= 1_000:
        return "%.0f KB" % (n / 1e3)
    return "%d bytes" % n
def os_label() -> str:
    s = platform.system()
    if s == "Darwin":
        v = platform.mac_ver()[0]
        return ("macOS " + v).strip()
    if s == "Windows":
        return windows_label(platform.release(), platform.version())
    return ("%s %s" % (s, platform.release())).strip()[:60]
def windows_label(release: str, version: str) -> str:
    try:
        build = int(str(version).split(".")[2])
    except (IndexError, ValueError):
        build = 0
    rel = "11" if str(release) in ("10", "11") and build >= 22000 else str(release or "").strip()
    return ("Windows %s" % rel).strip()[:40]
def transcript_roots() -> List[Tuple[str, str]]:
    roots: List[Tuple[str, str]] = []
    cfg = os.environ.get("CLAUDE_CONFIG_DIR")
    if cfg:
        roots.append((os.path.join(os.path.expanduser(cfg), "projects"), "claude_code"))
    roots.append((os.path.expanduser("~/.claude/projects"), "claude_code"))
    for app_dir in claude_app_dirs():
        cowork = os.path.join(app_dir, "local-agent-mode-sessions")
        if not os.path.isdir(cowork):
            continue
        base_depth = cowork.rstrip(os.sep).count(os.sep)
        for dirpath, dirnames, _files in os.walk(cowork):
            if dirpath.count(os.sep) - base_depth >= 6:
                dirnames[:] = []
                continue
            if os.path.basename(dirpath) == ".claude" and "projects" in dirnames:
                roots.append((os.path.join(dirpath, "projects"), "cowork_local"))
                dirnames[:] = []
    out, seen = [], set()
    for r, origin in roots:
        try:
            real = os.path.realpath(r)
        except OSError:
            continue
        if os.path.isdir(real) and real not in seen:
            seen.add(real)
            out.append((real, origin))
    return out
@dataclasses.dataclass
class Candidate:
    session_id: str
    path: str
    origin: str
    signature: str
    newest_mtime: float
    birth: float
    size: int
    raw_bytes: int = 0
    tool: str = "claude_code"
    key: str = ""
    extra_paths: List[str] = dataclasses.field(default_factory=list)
    compressed: bool = False
    ref: str = ""
    def __post_init__(self) -> None:
        if not self.key:
            self.key = self.session_id
    @property
    def label(self) -> str:
        return self.key[:8] if self.tool == "claude_code" else self.key[:len(self.tool) + 9]
SF_DATALESS = 0x40000000
WIN_CLOUD_ONLY = 0x00001000 | 0x00040000 | 0x00400000
EVICTED: Dict[str, int] = {"sessions": 0, "files": 0}
def evicted(st_or_path: Any) -> bool:
    try:
        st = os.stat(st_or_path) if isinstance(st_or_path, str) else st_or_path
    except OSError:
        return False
    return bool(getattr(st, "st_flags", 0) & SF_DATALESS) or bool(getattr(st, "st_file_attributes", 0)
                                                                    & WIN_CLOUD_ONLY)
def _session_dir_stats(session_dir: str) -> Tuple[int, int, float, bool]:
    n = total = 0
    newest = 0.0
    away = False
    if not os.path.isdir(session_dir):
        return 0, 0, 0.0, False
    for dirpath, _d, files in os.walk(session_dir):
        for f in files:
            if not f.endswith((".jsonl", ".json")):
                continue
            try:
                st = os.stat(os.path.join(dirpath, f))
            except OSError:
                continue
            n += 1
            total += st.st_size
            newest = max(newest, st.st_mtime)
            away = away or evicted(st)
    return n, total, newest, away
def discover(since_days: Optional[float] = None) -> Dict[str, Candidate]:
    best: Dict[str, Candidate] = {}
    cutoff = time.time() - since_days * 86400 if since_days else None
    for root, origin in transcript_roots():
        try:
            projects = sorted(os.listdir(root))
        except OSError:
            continue
        for p in projects:
            pdir = os.path.join(root, p)
            if not os.path.isdir(pdir):
                continue
            try:
                names = sorted(os.listdir(pdir))
            except OSError:
                continue
            for n in names:
                if not n.endswith(".jsonl") or not _UUID_RE.match(n[:-6]):
                    continue
                path = os.path.join(pdir, n)
                try:
                    st = os.stat(path)
                except OSError:
                    continue
                if not os.path.isfile(path) or st.st_size == 0:
                    continue
                cnt, sub_bytes, sub_newest, away = _session_dir_stats(path[:-6])
                if away or evicted(st):
                    EVICTED["sessions"] += 1
                    continue
                newest = max(st.st_mtime, sub_newest)
                if cutoff and newest < cutoff:
                    continue
                sid = n[:-6]
                sig = "%d:%d:%d:%d" % (st.st_size, int(st.st_mtime), cnt, sub_bytes)
                birth = getattr(st, "st_birthtime", st.st_mtime)
                c = Candidate(sid, path, origin, sig, newest, birth, st.st_size, st.st_size + sub_bytes)
                if sid not in best or st.st_size > best[sid].size:
                    best[sid] = c
    return best
def _stat(path: str) -> Optional[os.stat_result]:
    try:
        st = os.stat(path)
    except OSError:
        return None
    if evicted(st):
        EVICTED["sessions"] += 1
        return None
    return st if st.st_size > 0 else None
def _birth(st: os.stat_result) -> float:
    return getattr(st, "st_birthtime", st.st_mtime)
def discover_other_tools(since_days: Optional[float] = None,
                         skipped: Optional[Dict[str, int]] = None) -> Dict[str, Candidate]:
    skipped = skipped if skipped is not None else {}
    cutoff = time.time() - since_days * 86400 if since_days else None
    out: Dict[str, Candidate] = {}
    decoder = zstd_decoder()
    def keep(c: Candidate) -> None:
        if cutoff and c.newest_mtime < cutoff:
            return
        if c.key not in out or c.size > out[c.key].size:
            out[c.key] = c
    def codex() -> None:
        for tid, path in _codex.rollout_files():
            st = _stat(path)
            if st is None:
                continue
            comp = path.endswith(".zst")
            if comp and decoder is None:
                skipped["codex_compressed"] = skipped.get("codex_compressed", 0) + 1
                continue
            sig = "codex-zst" if comp else "%d:%d" % (st.st_size, int(st.st_mtime))
            keep(Candidate(tid, path, "codex", sig, st.st_mtime, _birth(st), st.st_size, st.st_size, tool="codex",
                           key="codex:" + tid, compressed=comp))
    def gemini() -> None:
        for key, path, subs in _gemini.session_files():
            st = _stat(path)
            if st is None:
                continue
            sub_st = [s for s in (_stat(x) for x in subs) if s is not None]
            sub_bytes = sum(s.st_size for s in sub_st)
            newest = max([st.st_mtime] + [s.st_mtime for s in sub_st])
            sig = "%d:%d:%d:%d" % (st.st_size, int(st.st_mtime), len(sub_st), sub_bytes)
            keep(Candidate(key.rsplit("-", 1)[-1], path, "gemini_cli", sig, newest, _birth(st), st.st_size,
                           st.st_size + sub_bytes, tool="gemini_cli", key=key, extra_paths=list(subs)))
    def antigravity() -> None:
        for cid, logs, app in _agy.conversation_dirs():
            sts = [(p, _stat(p)) for p in _agy.transcript_paths(logs)]
            sts = [(p, s) for p, s in sts if s is not None]
            if not sts:
                continue
            sig = ":".join("%d:%d" % (s.st_size, int(s.st_mtime)) for _p, s in sts)
            size = max(s.st_size for _p, s in sts)
            keep(Candidate(cid, logs, app, sig, max(s.st_mtime for _p, s in sts), min(_birth(s) for _p, s in sts),
                           size, sum(s.st_size for _p, s in sts), tool="antigravity", key="antigravity:" + cid))
    def copilot() -> None:
        for sid, path in _copilot.session_files():
            st = _stat(path)
            if st is None:
                continue
            keep(Candidate(sid, path, "copilot_cli", "%d:%d" % (st.st_size, int(st.st_mtime)), st.st_mtime,
                           _birth(st), st.st_size, st.st_size, tool="copilot_cli", key="copilot_cli:" + sid))
    def db_refs(tool: str, refs: List[Dict[str, Any]]) -> None:
        for r in refs:
            sid = str(r["id"])
            upd = float(r.get("updated") or 0.0)
            n = max(1, int(r.get("messages") or 0))
            size = n * 1024
            keep(Candidate(sid, r["path"], tool, "%d:%d" % (int(upd * 1000), n), upd, float(r.get("created") or upd),
                           size, size, tool=tool, key="%s:%s" % (tool, sid.lower()), ref=sid))
    def cursor() -> None:
        refs = _cursor.composer_refs()
        db_refs("cursor", refs)
        seen = {str(r["id"]).lower() for r in refs}
        for sid, path in _cursor.transcript_files():
            st = _stat(path)
            if st is None or sid.lower() in seen:
                continue
            keep(Candidate(sid, path, "cursor", "%d:%d" % (st.st_size, int(st.st_mtime)), st.st_mtime, _birth(st),
                           st.st_size, st.st_size, tool="cursor", key="cursor:" + sid.lower()))
    def pi_files() -> None:
        for sid, path in _pi.session_files():
            st = _stat(path)
            if st is None:
                continue
            keep(Candidate(sid, path, "pi", "%d:%d" % (st.st_size, int(st.st_mtime)), st.st_mtime, _birth(st),
                           st.st_size, st.st_size, tool="pi", key="pi:" + sid.lower()))
    for name, fn in (("codex", codex), ("gemini_cli", gemini), ("antigravity", antigravity), ("copilot_cli", copilot),
                     ("cursor", cursor), ("opencode", lambda: db_refs("opencode", _opencode.session_refs())),
                     ("pi", pi_files), ("hermes", lambda: db_refs("hermes", _hermes.session_refs())),
                     ("openclaw", lambda: db_refs("openclaw", _openclaw.session_refs())),
                     ("nanoclaw", lambda: db_refs("nanoclaw", _nanoclaw.session_refs()))):
        try:
            fn()
        except Exception:
            log_exc("discover " + name)
    try:
        for f in _more.discover():
            keep(Candidate(f.session_id, f.path, f.tool, f.signature, f.newest_mtime, f.birth, f.size, f.raw_bytes,
                           tool=f.tool, key="%s:%s" % (f.tool, f.session_id.lower()), ref=f.ref))
    except Exception:
        log_exc("discover more tools")
    return out
def discover_all(since_days: Optional[float] = None,
                 skipped: Optional[Dict[str, int]] = None) -> Dict[str, Candidate]:
    cands = discover(since_days)
    for k, c in discover_other_tools(since_days, skipped).items():
        cands.setdefault(k, c)
    return cands
class State:
    def __init__(self, path: str, readonly: bool = False) -> None:
        if readonly:
            self.db = sqlite3.connect("file:%s?mode=ro" % urllib.parse.quote(path), uri=True, timeout=30,
                                      check_same_thread=False)
            return
        self.db = sqlite3.connect(path, timeout=30)
        self.db.execute("PRAGMA journal_mode=WAL")
        self.db.execute("CREATE TABLE IF NOT EXISTS sessions (session_id TEXT PRIMARY KEY, signature TEXT, "
                        "revision INTEGER, last_bundle_id TEXT, updated_utc TEXT)")
        self.db.execute("CREATE TABLE IF NOT EXISTS seen_keys (key TEXT PRIMARY KEY, session_id TEXT)")
        self.db.commit()
    def get(self, sid: str) -> Optional[Tuple[str, int, str]]:
        row = self.db.execute("SELECT signature, revision, last_bundle_id FROM sessions WHERE session_id=?",
                              (sid,)).fetchone()
        return (row[0], int(row[1]), row[2]) if row else None
    def owners(self, keys: List[str]) -> Dict[str, str]:
        out: Dict[str, str] = {}
        for i in range(0, len(keys), 500):
            chunk = keys[i:i + 500]
            q = "SELECT key, session_id FROM seen_keys WHERE key IN (%s)" % ",".join("?" * len(chunk))
            for k, s in self.db.execute(q, chunk):
                out[k] = s
        return out
    def commit_session(self, sid: str, signature: str, revision: int, bundle_id: str, keys: Iterable[str]) -> None:
        now = _dt.datetime.now(_dt.timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
        with self.db:
            self.db.execute("INSERT OR REPLACE INTO sessions VALUES (?,?,?,?,?)",
                            (sid, signature, revision, bundle_id, now))
            self.db.executemany("INSERT OR IGNORE INTO seen_keys VALUES (?,?)", ((k, sid) for k in keys))
    def mark_seen(self, key: str, signature: str) -> None:
        prev = self.get(key)
        now = _dt.datetime.now(_dt.timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
        with self.db:
            self.db.execute("INSERT OR REPLACE INTO sessions VALUES (?,?,?,?,?)",
                            (key, signature, prev[1] if prev else 0, prev[2] if prev else None, now))
    def close(self) -> None:
        self.db.close()
from hours.grader.privacy import PLACEHOLDER_RE
class FinalScrubber(Scrubber):
    def _token(self, kind: str, value: str) -> str:
        key = (kind, value)
        if key not in self.map:
            self.counts[kind] = self.counts.get(kind, 0) + 1
            self.map[key] = "<%s_F%d>" % (kind, self.counts[kind])
        return self.map[key]
    def scrub_safe(self, text: str) -> str:
        if not text:
            return text
        parts, last = [], 0
        for m in PLACEHOLDER_RE.finditer(text):
            parts.append(self.scrub(text[last:m.start()]) or "")
            parts.append(m.group(0))
            last = m.end()
        parts.append(self.scrub(text[last:]) or "")
        return "".join(parts)
NO_SCRUB_KEYS = {"bundle_format", "bundle_id", "supersedes", "session_id", "unit_id", "id", "label", "level",
                 "surface", "origin", "source", "created_at_utc", "started_at", "ended_at", "project_key",
                 "trigger", "owner_sessions", "vendor_hash", "built_at_utc", "render_version", "version", "python", "os",
                 "compression", "entrypoint", "claude_code_versions", "tool_versions", "permission_modes"}
def scrub_tree(obj: Any, scrubber: FinalScrubber, key: Optional[str] = None) -> Any:
    if isinstance(obj, str):
        return obj if key in NO_SCRUB_KEYS else scrubber.scrub_safe(obj)
    if isinstance(obj, list):
        return [scrub_tree(x, scrubber, key) for x in obj]
    if isinstance(obj, dict):
        return {(scrubber.scrub_safe(k) if isinstance(k, str) else k): scrub_tree(v, scrubber, k)
                for k, v in obj.items()}
    return obj
def detect_tree(obj: Any, key: Optional[str] = None, det: Optional[FinalScrubber] = None) -> Dict[str, int]:
    det = det or FinalScrubber()
    if isinstance(obj, str):
        if key not in NO_SCRUB_KEYS:
            det.scrub_safe(obj)
    elif isinstance(obj, list):
        for x in obj:
            detect_tree(x, key, det)
    elif isinstance(obj, dict):
        for k, v in obj.items():
            if isinstance(k, str):
                det.scrub_safe(k)
            detect_tree(v, k, det)
    return dict(det.counts)
def _iso(d: Optional[_dt.datetime]) -> Optional[str]:
    return d.astimezone(_dt.timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ") if d else None
def _turn_keys(t: Any) -> List[str]:
    keys = []
    base = (t.id or "").split("#")[0]
    if base:
        keys.append("u:" + base)
    if t.role == "assistant" and t.message_id:
        keys.append("m:" + t.message_id)
    return keys
def _jsonable(o: Any) -> Any:
    if isinstance(o, (set, frozenset, tuple)):
        return sorted(o) if isinstance(o, (set, frozenset)) else list(o)
    if isinstance(o, _dt.datetime):
        return _iso(o)
    return str(o)
def parse_candidate(c: Candidate):
    if c.tool == "codex":
        return _codex.parse_rollout(c.path)
    if c.tool == "gemini_cli":
        return _gemini.parse_gemini_cli_file(c.path, subagent_paths=c.extra_paths)
    if c.tool == "antigravity":
        return _agy.parse_antigravity_conversation(c.path, profile=c.origin)
    if c.tool == "copilot_cli":
        return _copilot.parse_copilot_session(c.path)
    if c.tool == "cursor":
        return _cursor.parse_cursor_composer(c.path, c.ref) if c.ref else _cursor.parse_cursor_transcript(c.path)
    if c.tool == "opencode":
        return _opencode.parse_opencode_session(c.path, c.ref)
    if c.tool == "pi":
        return _pi.parse_pi_session(c.path)
    if c.tool == "hermes":
        return _hermes.parse_hermes_session(c.path, c.ref)
    if c.tool == "openclaw":
        return _openclaw.parse_openclaw_session(c.path, c.ref or os.path.basename(c.path)[:-6])
    if c.tool == "nanoclaw":
        return _nanoclaw.parse_nanoclaw_session(c.path)
    if c.tool in _more.TOOLS:
        return _more.parse(c.tool, c.session_id, c.path, c.ref)
    return parse_session_file(c.path)
def _session_title(c: Candidate, session: Any) -> Optional[str]:
    if c.tool != "claude_code":
        return None
    return clean_title(getattr(session, "title", None), folder=getattr(session, "project", None))
def _project_key(c: Candidate, session: Any) -> Optional[str]:
    if c.tool == "claude_code":
        return hashlib.sha256(os.path.basename(os.path.dirname(c.path)).encode()).hexdigest()[:16]
    enc = (session.metadata or {}).get("encoded_project_dir")
    return hashlib.sha256(str(enc).encode()).hexdigest()[:16] if enc else None
WORKTREE_MARK = "--claude-worktrees-"
ROOTS_CAP = 2000
ROOTS_SENT_FILE = "project_roots.sent"
def folder_key(name: str) -> str:
    return hashlib.sha256(name.encode()).hexdigest()[:16]
def repo_folder(name: str) -> Optional[str]:
    i = name.find(WORKTREE_MARK)
    return name[:i] if i > 0 else None
def project_roots() -> List[List[str]]:
    pairs: Dict[str, str] = {}
    for base, _origin in transcript_roots():
        for name in _listdir(base):
            root = repo_folder(name)
            if root and os.path.isdir(os.path.join(base, name)):
                k, r = folder_key(name), folder_key(root)
                if k != r:
                    pairs.setdefault(k, r)
    return [[k, pairs[k]] for k in sorted(pairs)][:ROOTS_CAP]
def send_project_roots(ddir: str, server: "Server", batch_id: str) -> Optional[int]:
    try:
        pairs = project_roots()
        if not pairs:
            return 0
        digest = hashlib.sha256(json.dumps(pairs, separators=(",", ":")).encode()).hexdigest()
        path = os.path.join(ddir, ROOTS_SENT_FILE)
        try:
            with open(path, "r") as fh:
                if fh.read().strip() == digest:
                    return 0
        except OSError:
            pass
        server.project_roots(batch_id, pairs)
        with open(path, "w") as fh:
            fh.write(digest)
        return len(pairs)
    except Cancelled:
        raise
    except Exception as e:
        log.info("project roots not sent: %s", type(e).__name__)
        return None
INSTRUCTION_FILES = ("CLAUDE.md", "CLAUDE.local.md", "AGENTS.md", "GEMINI.md")
PROJECT_INSTRUCTION_FILES = INSTRUCTION_FILES + (os.path.join(".github", "copilot-instructions.md"),)
CONFIG_NAME_CAP = 50
CONFIG_FILE_BYTES = 2 << 20
_CONFIG_NAME_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._:@+ -]{0,63}$")
_INSTALL_ID_RE = re.compile(r"[0-9a-f]{8}-?[0-9a-f]{4}-?[0-9a-f]{4}|[0-9a-f]{16,}", re.I)
_TOML_MCP_RE = re.compile(r"^\s*\[mcp_servers\.([A-Za-z0-9_.\"-]+)\]\s*$", re.M)
_CONFIG_CACHE: Dict[Tuple[str, str], Dict[str, Any]] = {}
def _config_name(n: Any) -> Optional[str]:
    s = str(n or "").strip()
    for ext in (".md", ".toml", ".json"):
        if s.lower().endswith(ext):
            s = s[: -len(ext)]
    if not s or not _CONFIG_NAME_RE.match(s):
        return None
    return "dynamic" if _INSTALL_ID_RE.search(s) else s
def _names(items: Iterable[Any]) -> List[str]:
    out = sorted({x for x in (_config_name(i) for i in items) if x})
    return out[:CONFIG_NAME_CAP]
def _listdir(d: str) -> List[str]:
    try:
        return sorted(os.listdir(d))
    except OSError:
        return []
def _json_keys(path: str) -> Optional[Dict[str, Any]]:
    try:
        if os.path.getsize(path) > CONFIG_FILE_BYTES:
            return None
        with open(path, "r", encoding="utf-8") as fh:
            doc = json.load(fh)
        return doc if isinstance(doc, dict) else None
    except (OSError, ValueError):
        return None
def _skill_dirs(sk: str) -> List[str]:
    return _names(n for n in _listdir(sk) if not n.startswith(".") and os.path.isfile(os.path.join(sk, n, "SKILL.md")))
def _claude_dir_names(base: str) -> Dict[str, Any]:
    out: Dict[str, Any] = {}
    sk = os.path.join(base, "skills")
    out["skills"] = _skill_dirs(sk)
    cmd = os.path.join(base, "commands")
    cmds: List[str] = []
    for n in _listdir(cmd):
        full = os.path.join(cmd, n)
        if n.endswith(".md") and os.path.isfile(full):
            cmds.append(n)
        elif os.path.isdir(full):
            cmds += ["%s:%s" % (n, m) for m in _listdir(full) if m.endswith(".md")]
    out["commands"] = _names(cmds)
    ag = os.path.join(base, "agents")
    out["agents"] = _names(n for n in _listdir(ag) if n.endswith(".md"))
    hooks: List[str] = []
    deny = allow = 0
    sandbox = False
    for f in ("settings.json",):
        doc = _json_keys(os.path.join(base, f))
        if not doc:
            continue
        if isinstance(doc.get("hooks"), dict):
            hooks += [k for k, v in doc["hooks"].items() if v]
        perms = doc.get("permissions") if isinstance(doc.get("permissions"), dict) else {}
        deny += len(perms.get("deny") or []) if isinstance(perms.get("deny"), list) else 0
        allow += len(perms.get("allow") or []) if isinstance(perms.get("allow"), list) else 0
        sb = doc.get("sandbox")
        sandbox = sandbox or (isinstance(sb, dict) and sb.get("enabled") is True) or sb is True
    out["hooks"] = _names(hooks)
    out["permission_rules"] = {"deny": deny, "allow": allow}
    out["sandbox"] = bool(sandbox)
    return out
def _mcp_names(path: str) -> List[str]:
    doc = _json_keys(path)
    servers = (doc or {}).get("mcpServers")
    return _names(servers.keys()) if isinstance(servers, dict) else []
def _scope(tool: str, scope: str, base: str) -> Dict[str, Any]:
    if tool == "claude_code" and scope == "user":
        d = _claude_dir_names(base)
        d["instruction_files"] = [f for f in ("CLAUDE.md",) if os.path.isfile(os.path.join(base, f))]
        d["mcp_servers"] = _mcp_names(os.path.join(os.path.dirname(base), ".claude.json"))
        return d
    if scope == "project":
        d = _claude_dir_names(os.path.join(base, ".claude")) if tool == "claude_code" else {}
        if tool == "codex":
            d["skills"] = _skill_dirs(os.path.join(base, ".codex", "skills"))
        d["instruction_files"] = [os.path.basename(f) if f.endswith(".md") and os.sep not in f else
                                  f.replace(os.sep, "/") for f in PROJECT_INSTRUCTION_FILES
                                  if os.path.isfile(os.path.join(base, f))]
        if tool == "claude_code":
            d["mcp_servers"] = _mcp_names(os.path.join(base, ".mcp.json"))
        return d
    if tool == "codex":
        d = {"instruction_files": [f for f in ("AGENTS.md",) if os.path.isfile(os.path.join(base, f))],
             "commands": _names(n for n in _listdir(os.path.join(base, "prompts")) if n.endswith(".md")),
             "skills": _skill_dirs(os.path.join(base, "skills"))}
        try:
            with open(os.path.join(base, "config.toml"), "r", encoding="utf-8") as fh:
                txt = fh.read(CONFIG_FILE_BYTES)
            d["mcp_servers"] = _names(m.strip('"') for m in _TOML_MCP_RE.findall(txt))
        except OSError:
            pass
        return d
    if tool == "gemini_cli":
        return {"instruction_files": [f for f in ("GEMINI.md",) if os.path.isfile(os.path.join(base, f))],
                "commands": _names(n for n in _listdir(os.path.join(base, "commands")) if n.endswith(".toml")),
                "mcp_servers": _mcp_names(os.path.join(base, "settings.json"))}
    return {}
def config_inventory(tool: str, cwd: Optional[str]) -> Dict[str, Any]:
    home = os.path.expanduser("~")
    user_base = {"claude_code": os.path.expanduser(os.environ.get("CLAUDE_CONFIG_DIR") or "~/.claude"),
                 "codex": os.path.expanduser(os.environ.get("CODEX_HOME") or "~/.codex"),
                 "gemini_cli": os.path.join(home, ".gemini")}.get(tool)
    out: Dict[str, Any] = {"v": 1, "tool": tool}
    for scope, base in (("user", user_base), ("project", cwd)):
        if not base or not os.path.isdir(base) or (scope == "project" and os.path.realpath(base) == home):
            continue
        key = (tool + ":" + scope, os.path.realpath(base))
        if key not in _CONFIG_CACHE:
            try:
                _CONFIG_CACHE[key] = {k: v for k, v in _scope(tool, scope, base).items() if v}
            except Exception:
                log_exc("config_inventory")
                _CONFIG_CACHE[key] = {}
        if _CONFIG_CACHE[key]:
            out[scope] = _CONFIG_CACHE[key]
    return out
class _ViewTap:
    def __init__(self) -> None:
        self.views: Dict[str, List[Any]] = {}
        self._orig = None
    def __enter__(self) -> "_ViewTap":
        self._orig = _cc.iter_records
        _cc.iter_records = self.records
        return self
    def __exit__(self, *exc: Any) -> None:
        _cc.iter_records = self._orig
    def records(self, path: str, warnings: Optional[List[str]] = None):
        out: List[Any] = []
        bad = 0
        view = _views.cc_view
        with open(path, "rb") as fh:
            for raw in fh:
                raw = raw.strip()
                if not raw:
                    continue
                try:
                    rec = json.loads(raw)
                except (ValueError, UnicodeDecodeError):
                    bad += 1
                    out.append(0)
                    continue
                out.append(view(rec, False))
                if isinstance(rec, dict):
                    yield rec
                else:
                    bad += 1
        self.views.setdefault(os.path.realpath(path), out)
        if bad and warnings is not None:
            warnings.append("%s: %d malformed line(s) skipped" % (os.path.basename(path), bad))
    def blob(self, path: str) -> Optional[str]:
        r = self.views.get(os.path.realpath(path))
        if r is None:
            return None
        return _views.encode({"v": _views.VIEW_VERSION, "s": "claude_code", "x": _views.context("claude_code", path),
                              "r": r})
def _foreign(owners: Dict[str, str], keys: Iterable[str], session_id: str) -> Dict[str, str]:
    return {k: owners[k] for k in keys if k in owners and owners[k] != session_id}
def build_bundle(c: Candidate, state: State, trigger: str,
                 info: Optional[Dict[str, Any]] = None) -> Tuple[Dict[str, Any], List[str], Dict[str, Any]]:
    tm: Dict[str, float] = {}
    t0 = time.perf_counter()
    tap = _ViewTap() if c.tool == "claude_code" else None
    if tap is not None:
        with tap:
            session = parse_candidate(c)
    else:
        session = parse_candidate(c)
    tm["parse"] = time.perf_counter() - t0
    dropped, owner_sids, claim = 0, set(), []
    if c.tool == "claude_code":
        session_id = c.session_id
        parts = list(session.iter_sessions())
        all_keys = sorted({k for p in parts for t in p.turns for k in _turn_keys(t)})
        owners = state.owners(all_keys)
        if info is not None:
            info["all_keys"] = all_keys
            info["foreign"] = _foreign(owners, all_keys, session_id)
        kept_all: List[Any] = []
        for p in parts:
            kept = []
            for t in p.turns:
                foreign = [owners[k] for k in _turn_keys(t) if k in owners and owners[k] != session_id]
                if foreign:
                    dropped += 1
                    owner_sids.update(foreign)
                else:
                    kept.append(t)
            p.turns = kept
            kept_all.extend(kept)
        claim = sorted({k for t in kept_all for k in _turn_keys(t)})
    else:
        session_id = session.id
    t0 = time.perf_counter()
    units, _removed = _health.drop_session(session, surface=c.tool)
    tm["render_health"] = time.perf_counter() - t0
    t0 = time.perf_counter()
    signals = compute_signals(session)
    signals["skills_used"] = skill_counts(session)
    signals["signals_version"] = SIGNALS_VERSION
    signals["config_files"] = config_inventory(c.tool, session.cwd)
    if info is not None:
        info["cwd"] = session.cwd
        info["config"] = signals["config_files"]
    prev = state.get(c.key)
    revision = (prev[1] + 1) if prev else 1
    render_counts: Dict[str, int] = {}
    unit_dicts = []
    for u in units:
        d = dataclasses.asdict(u)
        d["est_tokens"] = u.est_tokens
        unit_dicts.append(d)
    for u in units:
        render_counts["secrets_redacted"] = render_counts.get("secrets_redacted", 0) + int(
            u.facts.get("secrets_redacted") or 0)
    meta = session.metadata or {}
    sess_block: Dict[str, Any] = {
        "session_id": session_id,
        "revision": revision,
        "supersedes": prev[2] if prev else None,
        "source": c.tool,
        "origin": c.origin,
        "project_key": _project_key(c, session),
        "started_at": _iso(session.started_at),
        "ended_at": _iso(session.ended_at),
        "entrypoint": meta.get("entrypoint") if c.tool == "claude_code" else meta.get("entry_source"),
        "launched_from": meta.get("launched_from"),
        "title": _session_title(c, session),
        "subagent_sessions": sum(1 for _ in session.iter_sessions()) - 1,
        "dedupe": {"dropped_turns": dropped, "owner_sessions": sorted(owner_sids)},
    }
    if c.tool == "claude_code":
        sess_block["claude_code_versions"] = list(meta.get("versions") or [])[:20]
    else:
        sess_block["tool_versions"] = [str(v)[:64] for v in (meta.get("versions") or [])][:20]
    bundle: Dict[str, Any] = {
        "bundle_format": BUNDLE_FORMAT,
        "schema_version": SCHEMA_VERSION,
        "bundle_id": str(uuid.uuid4()),
        "created_at_utc": _iso(_dt.datetime.now(_dt.timezone.utc)),
        "trigger": trigger,
        "plugin": {"name": PLUGIN_NAMES.get(RUNNING_TOOL[0], "hours"), "version": plugin_version()},
        "engine": {"render_version": getattr(_render, "RENDER_VERSION", None), **vendor_info()},
        "collector": {"python": platform.python_version(), "os": platform.system().lower()},
        "session": sess_block,
        "signals": signals,
        "units": unit_dicts,
    }
    bundle = json.loads(json.dumps(bundle, default=_jsonable))
    bundle, _ = _health.drop_bundle(bundle)
    tm["signals"] = time.perf_counter() - t0
    t0 = time.perf_counter()
    final_counts: Dict[str, int] = {}
    residual: Dict[str, int] = {}
    for _ in range(3):
        fs = FinalScrubber()
        bundle = scrub_tree(bundle, fs)
        for k, v in fs.counts.items():
            final_counts[k] = final_counts.get(k, 0) + v
        residual = detect_tree(bundle)
        if not residual:
            break
    bundle["scrub"] = {"render_secret_placeholders": render_counts.get("secrets_redacted", 0),
                       "final_pass_counts": final_counts, "verify_residual_counts": residual}
    tm["scrub"] = time.perf_counter() - t0
    t0 = time.perf_counter()
    agy_file = (session.metadata or {}).get("transcript_file") if c.tool == "antigravity" else None
    bundle["attest"] = attest_for(c, agy_file, tap)
    tm["attest"] = time.perf_counter() - t0
    stats = {"units": len(bundle.get("units") or []), "dropped_turns": dropped, "final_pass": sum(final_counts.values()),
             "residual": sum(residual.values()), "revision": revision,
             "human_prompts": int(signals.get("human_prompts") or 0), "t": tm}
    return bundle, claim, stats
def _agy_transcript(logs: str, used: Optional[str] = None) -> Optional[str]:
    if used in ("transcript_full.jsonl", "transcript.jsonl") and os.path.isfile(os.path.join(logs, used)):
        return os.path.join(logs, used)
    for p in _agy.transcript_paths(logs):
        try:
            if os.path.getsize(p) > 0:
                return p
        except OSError:
            continue
    return None
def attest_for(c: Candidate, agy_file: Optional[str] = None, tap: Optional[_ViewTap] = None) -> Dict[str, Any]:
    if c.tool not in VIEW_TOOLS:
        return {"v": 2, "source": c.tool, "unreadable": True}
    def blob(p: str) -> str:
        got = tap.blob(p) if tap is not None else None
        return got if got is not None else _views.file_blob(c.tool, p)
    try:
        path = c.path
        if c.tool == "antigravity" and os.path.isdir(path):
            path = _agy_transcript(_agy.logs_dir_for(path), agy_file) or path
        att: Dict[str, Any] = {"v": 2, "source": c.tool, "fp": blob(path)}
        subs: List[str] = []
        if c.tool == "claude_code":
            sd = os.path.join(os.path.dirname(c.path), c.session_id, "subagents")
            for dirpath, _dirs, names in os.walk(sd):
                subs.extend(os.path.join(dirpath, n) for n in sorted(names) if n.endswith(".jsonl"))
        elif c.tool == "gemini_cli":
            subs = list(c.extra_paths or [])
        if subs:
            att["subs"] = [blob(sp) for sp in subs[:500]]
        return att
    except Exception:
        log_exc("attest")
        return {"v": 2, "source": c.tool, "unreadable": True}
def _witness_target(args: argparse.Namespace) -> Optional[Tuple[str, str]]:
    path = args.hook_transcript or ""
    if not path and args.tool == "copilot_cli" and args.hook_session:
        path = _copilot.events_path_for(args.hook_session) or ""
    if not path or not os.path.isfile(path) or not path.endswith(".jsonl"):
        return None
    tool = _sources.tool_for_path(path) or args.tool
    if tool == "antigravity":
        path = _agy_transcript(os.path.dirname(path)) or path
    return (path, tool) if tool in WITNESS_TOOLS else None
def _witness_sid(tool: str, path: str, first: Optional[Dict[str, Any]]) -> Optional[str]:
    parts = os.path.normpath(path).split(os.sep)
    sid: Optional[str] = None
    if tool == "claude_code":
        sid = os.path.basename(path)[:-len(".jsonl")]
    elif tool == "codex":
        sid = _codex.thread_id_from_name(path)
    elif tool == "copilot_cli":
        sid = parts[-2] if parts[-1] == "events.jsonl" else os.path.basename(path)[:-len(".jsonl")]
    elif tool == "antigravity" and "brain" in parts and parts.index("brain") + 1 < len(parts):
        sid = parts[parts.index("brain") + 1]
    elif tool == "gemini_cli" and isinstance(first, dict):
        sid = str(first.get("sessionId") or "")
    sid = (sid or "").lower()
    return sid if re.match(r"^[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}$", sid) else None
def _tail_hash(path: str, off: int) -> Optional[str]:
    if off <= 0:
        return None
    try:
        with open(path, "rb") as fh:
            fh.seek(max(0, off - 64))
            return hashlib.sha256(fh.read(min(64, off))).hexdigest()[:16]
    except OSError:
        return None
def witness_once(ddir: str, server: "Server", path: str, tool: str) -> int:
    spath = os.path.join(ddir, WITNESS_FILE)
    try:
        with open(spath) as fh:
            state = json.load(fh)
        if not isinstance(state, dict):
            state = {}
    except (OSError, ValueError):
        state = {}
    key = hashlib.sha256(path.encode("utf-8", "replace")).hexdigest()[:16]
    st = state.get(key) if isinstance(state.get(key), dict) else {}
    off, n = int(st.get("off") or 0), int(st.get("n") or 0)
    size = os.path.getsize(path)
    if size < off or (off and st.get("tail") != _tail_hash(path, off)):
        off, n = 0, 0
    with open(path, "rb") as fh:
        fh.seek(off)
        data = fh.read(min(size - off, WITNESS_READ_CAP))
    end = data.rfind(b"\n")
    if end < 0:
        return 0
    data = data[:end + 1]
    hashes: List[str] = []
    keys: List[str] = []
    last_t: Optional[float] = None
    first = st.get("first") if isinstance(st.get("first"), dict) else None
    for raw in data.split(b"\n"):
        raw = raw.strip()
        if not raw:
            continue
        try:
            rec = json.loads(raw)
        except (ValueError, UnicodeDecodeError):
            continue
        if not isinstance(rec, dict) or rec.get("type") == DEMO_LINE_TYPE:
            continue
        if first is None and tool == "gemini_cli":
            first = {"sessionId": rec.get("sessionId")}
        h = _rec_hash(tool, rec)
        if not h:
            continue
        hashes.append(h)
        keys.append(_rec_key(tool, rec))
        t = _auth_ts(rec.get("timestamp") or rec.get("created_at"))
        if t is not None and (last_t is None or t.t > last_t):
            last_t = t.t
    sid = st.get("sid") or _witness_sid(tool, path, first)
    if not sid:
        return 0
    sent = 0
    for i in range(0, len(hashes), WITNESS_CHUNK):
        chunk_h, chunk_k = hashes[i:i + WITNESS_CHUNK], keys[i:i + WITNESS_CHUNK]
        body = {"source": tool, "session_id": sid, "start_index": n + i, "record_count": n + i + len(chunk_h),
                "hashes": chunk_h, "keys": chunk_k,
                "last_record_at": (_dt.datetime.fromtimestamp(last_t, _dt.timezone.utc).strftime(
                    "%Y-%m-%dT%H:%M:%SZ") if last_t is not None else None)}
        try:
            server.witness(body)
        except Exception:
            log_exc("witness")
            break
        sent += len(chunk_h)
    if sent == len(hashes):
        new_off = off + len(data)
        state[key] = {"off": new_off, "n": n + sent, "tail": _tail_hash(path, new_off), "sid": sid,
                      "first": first, "at": int(time.time())}
        if len(state) > WITNESS_KEEP:
            for k in sorted(state, key=lambda k: (state[k] or {}).get("at", 0))[:len(state) - WITNESS_KEEP]:
                state.pop(k, None)
        write_atomic(spath, json.dumps(state).encode("utf-8"))
    return sent
def witness_hook(ddir: str, args: argparse.Namespace) -> None:
    try:
        tgt = _witness_target(args)
        if tgt is None:
            return
        mode, server, _reason = decide_mode(ddir, args)
        if mode != "server" or server is None:
            return
        lockp = os.path.join(ddir, "witness.lock")
        fd = os.open(lockp, os.O_WRONLY | os.O_CREAT | O_BINARY, 0o600)
        with os.fdopen(fd, "w") as lk:
            try:
                flock_nb(lk)
            except OSError:
                return
            n = witness_once(ddir, server, tgt[0], tgt[1])
            log.info("witness %s: %d records reported", args.hook, n)
    except Exception:
        log_exc("witness")
O_BINARY = getattr(os, "O_BINARY", 0)
def write_atomic(path: str, data: bytes) -> None:
    tmp = path + ".tmp-%d" % os.getpid()
    fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_TRUNC | O_BINARY, 0o600)
    with os.fdopen(fd, "wb") as fh:
        fh.write(data)
        fh.flush()
        os.fsync(fh.fileno())
    replace_file(tmp, path)
def replace_file(tmp: str, path: str) -> None:
    tries = 6 if WINDOWS else 1
    for i in range(tries):
        try:
            os.replace(tmp, path)
            return
        except PermissionError:
            if i == tries - 1:
                raise
            time.sleep(0.1 * (i + 1))
class HttpStatus(Exception):
    def __init__(self, status: int, code: Optional[str] = None, retry_after: Optional[float] = None,
                 account_label: Optional[str] = None, gate: Optional[str] = None) -> None:
        super().__init__("HTTP %d" % status)
        self.status = status
        self.code = code
        self.retry_after = retry_after
        self.account_label = account_label
        self.gate = gate
class TokenOriginError(Exception):
    pass
class _NoRedirect(urllib.request.HTTPRedirectHandler):
    def redirect_request(self, req, fp, code, msg, headers, newurl):
        raise HttpStatus(int(code))
_OPENER = urllib.request.build_opener(_NoRedirect())
TRANSIENT_STATUS = {408, 425, 429, 500, 502, 503, 504}
def http_call(method: str, url: str, *, body: Optional[bytes] = None, headers: Optional[Dict[str, str]] = None,
              timeout: float = REQUEST_TIMEOUT) -> Tuple[int, Any]:
    req = urllib.request.Request(url, data=body, method=method, headers=dict(headers or {}))
    try:
        with _OPENER.open(req, timeout=timeout) as r:
            status = int(getattr(r, "status", 200))
            raw = r.read(MAX_REPLY_BYTES + 1)
    except urllib.error.HTTPError as e:
        code = label = gate = None
        retry_after = None
        try:
            ra = float((e.headers or {}).get("Retry-After") or "")
            retry_after = ra if 0 < ra < 3600 else None
        except (TypeError, ValueError):
            pass
        try:
            err = json.loads(e.read(4096).decode("utf-8"))
            if isinstance(err, dict) and isinstance(err.get("error"), str) and re.match(r"^[a-z_]{1,40}$",
                                                                                          err["error"]):
                code = err["error"]
            if isinstance(err, dict) and isinstance(err.get("account_label"), str):
                label = _clean_label(err["account_label"])
            if isinstance(err, dict):
                gate = clean_gate(err.get("gate_version"))
        except Exception:
            pass
        try:
            e.close()
        except Exception:
            pass
        raise HttpStatus(int(e.code), code, retry_after, label, gate)
    if not 200 <= status < 300:
        raise HttpStatus(status)
    if len(raw) > MAX_REPLY_BYTES:
        return status, None
    try:
        return status, json.loads(raw.decode("utf-8")) if raw.strip() else None
    except Exception:
        return status, None
def _transient(exc: BaseException) -> bool:
    if isinstance(exc, HttpStatus):
        return exc.status in TRANSIENT_STATUS
    return isinstance(exc, (urllib.error.URLError, socket.timeout, ConnectionError, TimeoutError, OSError))
def with_retries(fn, retries: int = RETRIES, outage: bool = False):
    attempt = 0
    first_fail: Optional[float] = None
    while True:
        try:
            return fn(attempt)
        except (HttpStatus, urllib.error.URLError, socket.timeout, ConnectionError, TimeoutError, OSError) as e:
            if not _transient(e):
                raise
            now = time.time()
            first_fail = now if first_fail is None else first_fail
            if outage:
                if now - first_fail >= outage_seconds():
                    raise
            elif attempt >= retries:
                raise
            wait = min(MAX_BACKOFF, retry_base_seconds() * (2 ** min(attempt, 12)))
            ra = getattr(e, "retry_after", None)
            if ra:
                wait = max(wait, min(60.0, ra, outage_seconds()))
            if outage:
                pause(wait)
            else:
                time.sleep(wait)
            attempt += 1
def _json_body(obj: Dict[str, Any]) -> bytes:
    return json.dumps(obj, separators=(",", ":")).encode("utf-8")
class Server:
    def __init__(self, dev: Dict[str, Any]) -> None:
        self.origin = str(dev["origin"])
        self._token = str(dev["device_token"])
        self.batch_url = str(dev.get("batch_url") or (self.origin + "/api/v1/batches"))
        self._first = True
    def url(self, path: str) -> str:
        return self.origin + path
    def _send(self, method: str, url: str, body: bytes, extra: Optional[Dict[str, str]] = None, *,
              retries: int = RETRIES, timeout: Optional[float] = None, gz: bool = False, outage: bool = False) -> Any:
        if origin_of(url) != self.origin:
            raise TokenOriginError()
        headers = {"Authorization": "Bearer " + self._token, "Content-Type": "application/json",
                   "X-Hours-Plugin-Version": plugin_version(), "X-Hours-Machine": machine_id(),
                   "Accept": "application/json"}
        if gz:
            headers["Content-Encoding"] = "gzip"
            headers["X-Hours-Bundle-Format"] = BUNDLE_FORMAT
        headers.update(extra or {})
        first = self._first
        self._first = False
        def go(attempt: int) -> Any:
            t = timeout if timeout is not None else (FIRST_REQUEST_TIMEOUT if first and attempt == 0
                                                     else REQUEST_TIMEOUT)
            return http_call(method, url, body=body, headers=headers, timeout=t)[1]
        return with_retries(go, retries, outage)
    def create_batch(self, sessions_total: int, raw_bytes_total: int) -> str:
        reply = self._send("POST", self.batch_url, _json_body({"sessions_total": int(sessions_total),
                                                               "raw_bytes_total": int(raw_bytes_total)}),
                           outage=True)
        bid = str((reply or {}).get("batch_id") or "") if isinstance(reply, dict) else ""
        if not BATCH_ID_RE.match(bid):
            raise HttpStatus(502)
        self.gate_version = clean_gate(reply.get("gate_version"))
        return bid
    def progress(self, batch_id: str, stage: str, sessions_done: int, raw_bytes_done: int,
                 bundle_bytes_total: int) -> None:
        self._send("POST", self.url("/api/v1/batches/%s/progress" % batch_id),
                   _json_body({"stage": stage, "sessions_done": int(sessions_done),
                               "raw_bytes_done": int(raw_bytes_done), "bundle_bytes_total": int(bundle_bytes_total)}),
                   retries=0, timeout=PROGRESS_TIMEOUT)
    def bundle(self, batch_id: str, gz_body: bytes) -> None:
        self._send("POST", self.url("/api/v1/bundles"), gz_body, {"X-Hours-Batch": batch_id}, gz=True, outage=True,
                   timeout=max(BUNDLE_TIMEOUT, FIRST_REQUEST_TIMEOUT))
    def project_roots(self, batch_id: str, pairs: List[List[str]]) -> None:
        self._send("POST", self.url("/api/v1/batches/%s/project-roots" % batch_id), _json_body({"pairs": pairs}),
                   retries=0, timeout=PROGRESS_TIMEOUT)
    def complete(self, batch_id: str) -> None:
        self._send("POST", self.url("/api/v1/batches/%s/complete" % batch_id), _json_body({}), outage=True)
    def witness(self, body: Dict[str, Any]) -> None:
        self._send("POST", self.url("/api/v1/witness"), _json_body(body), retries=1, timeout=PROGRESS_TIMEOUT)
    def run_report(self, body: Dict[str, Any]) -> None:
        self._send("POST", self.url("/api/v1/runs/report"), _json_body(body), retries=0, timeout=PROGRESS_TIMEOUT)
    def ping(self) -> Dict[str, Any]:
        try:
            reply = http_call("GET", self.url("/api/v1/ping"), headers={"Accept": "application/json"},
                              timeout=PROGRESS_TIMEOUT * 1.5)[1]
        except Exception:
            return {}
        return reply if isinstance(reply, dict) else {}
    def cc_history(self, body: Dict[str, Any]) -> None:
        self._send("POST", self.url("/api/v1/devices/history"), _json_body(body), retries=0, timeout=PROGRESS_TIMEOUT)
    def work_bridges(self, items: List[Dict[str, Any]]) -> Any:
        return self._send("POST", self.url("/api/v1/devices/work-bridges"), _json_body({"items": items}), retries=0,
                          timeout=PROGRESS_TIMEOUT)
    def full_start(self, body: Dict[str, Any]) -> Any:
        return self._send("POST", self.url("/api/v1/full/start"), _json_body(body), timeout=FULL_TIMEOUT)
    def full_part(self, upload_id: str, n: int, data: bytes, sha256: str) -> None:
        if not FULL_ID_RE.match(upload_id):
            raise HttpStatus(502)
        self._send("PUT", self.url("/api/v1/full/%s/parts/%d" % (upload_id, int(n))), data,
                   {"Content-Type": "application/octet-stream", "X-Part-SHA256": sha256}, timeout=FULL_TIMEOUT)
    def full_complete(self, upload_id: str) -> None:
        if not FULL_ID_RE.match(upload_id):
            raise HttpStatus(502)
        self._send("POST", self.url("/api/v1/full/%s/complete" % upload_id), _json_body({}), timeout=FULL_TIMEOUT)
class Progress:
    def __init__(self, server: Optional[Server], batch_id: Optional[str]) -> None:
        self.server, self.batch_id, self.last, self.warned = server, batch_id, 0.0, False
        self.lock = threading.Lock()
        self.send_lock = threading.Lock()
        self.vals = {"sessions_done": 0, "raw_done": 0, "bundle_total": 0}
        self.uploading = False
    def post(self, stage: str, sessions_done: int, raw_done: int, bundle_total: int, force: bool = False) -> None:
        if not self.server or not self.batch_id:
            return
        with self.lock:
            v = self.vals
            v["sessions_done"] = max(v["sessions_done"], int(sessions_done))
            v["raw_done"] = max(v["raw_done"], int(raw_done))
            v["bundle_total"] = max(v["bundle_total"], int(bundle_total))
            self.uploading = self.uploading or stage == "upload"
            if not force and time.time() - self.last < PROGRESS_MIN_INTERVAL:
                return
        if not self.send_lock.acquire(blocking=force):
            return
        try:
            with self.lock:
                self.last = time.time()
                v = self.vals
                args = (self.batch_id, "upload" if self.uploading else "clean", v["sessions_done"], v["raw_done"],
                        v["bundle_total"])
            self.server.progress(*args)
        except Exception as e:
            if not self.warned:
                self.warned = True
                log.warning("progress post failed (%s); continuing", type(e).__name__)
        finally:
            self.send_lock.release()
CC_HISTORY_SENT = "cc_history_sent.json"
CC_HISTORY_RESEND = 7 * 24 * 3600
CC_CONFIG_MAX_BYTES = 64 << 20
CC_HISTORY_MAX_BYTES = 256 << 20
CC_HISTORY_MAX_DAYS = 4000
CC_DESKTOP_MAX_FILES = 50000
CC_DESKTOP_FILE_BYTES = 8 << 20
def claude_config_dir() -> str:
    return os.path.expanduser(os.environ.get("CLAUDE_CONFIG_DIR") or "~/.claude")
def history_path() -> str:
    return os.path.join(claude_config_dir(), "history.jsonl")
def _claude_json_paths() -> List[str]:
    out: List[str] = []
    seen = set()
    for p in (os.path.join(os.path.expanduser("~"), ".claude.json"), os.path.join(claude_config_dir(), ".claude.json")):
        try:
            rp = os.path.realpath(p)
        except OSError:
            continue
        if rp not in seen and os.path.isfile(p) and not evicted(p):
            seen.add(rp)
            out.append(p)
    return out
def _cowork_json_paths() -> List[str]:
    import glob
    out: List[str] = []
    for b in claude_app_dirs():
        out += sorted(glob.glob(os.path.join(glob.escape(b), "local-agent-mode-sessions", "*", "*", ".claude.json")))
    return out[:50]
def _desktop_index_paths() -> List[str]:
    import glob
    out: List[str] = []
    for b in claude_app_dirs():
        out += sorted(glob.glob(os.path.join(glob.escape(b), "claude-code-sessions", "*", "*", "local_*.json")))
    return out[:CC_DESKTOP_MAX_FILES]
def _ms(v: Any) -> Optional[float]:
    return float(v) if isinstance(v, (int, float)) and not isinstance(v, bool) and v > 1e11 else None
def desktop_days(paths: Optional[List[str]] = None) -> Optional[Dict[str, Any]]:
    days: Dict[str, Dict[str, int]] = {}
    first = last = None
    n = 0
    for p in (_desktop_index_paths() if paths is None else paths):
        try:
            if os.path.getsize(p) > CC_DESKTOP_FILE_BYTES:
                continue
            with open(p, "r", encoding="utf-8") as fh:
                doc = json.load(fh)
        except (OSError, ValueError):
            continue
        if not isinstance(doc, dict):
            continue
        created, active, turns = _ms(doc.get("createdAt")), _ms(doc.get("lastActivityAt")), doc.get("completedTurns")
        del doc
        if created is None:
            continue
        active = active if active is not None and active >= created else created
        turns = turns if isinstance(turns, int) and not isinstance(turns, bool) and 0 <= turns <= 1_000_000 else 0
        n += 1
        first = created if first is None else min(first, created)
        last = active if last is None else max(last, active)
        c = days.setdefault(to_pt(created / 1000.0).date().isoformat(), {})
        c["started"] = c.get("started", 0) + 1
        c["turns"] = c.get("turns", 0) + turns
        e = days.setdefault(to_pt(active / 1000.0).date().isoformat(), {})
        e["ended"] = e.get("ended", 0) + 1
    if not n:
        return None
    keep = sorted(days)[-CC_HISTORY_MAX_DAYS:]
    def iso(t: float) -> str:
        return _dt.datetime.fromtimestamp(t / 1000.0, _dt.timezone.utc).strftime("%Y-%m-%dT%H:%M:%S.%f")[:-3] + "Z"
    return {"days": {d: dict(sorted(days[d].items())) for d in keep}, "first_at": iso(first), "last_at": iso(last),
            "sessions": n}
def _two_fields(path: str) -> Tuple[Optional[str], Optional[int]]:
    try:
        if os.path.getsize(path) > CC_CONFIG_MAX_BYTES:
            return None, None
        with open(path, "r", encoding="utf-8") as fh:
            doc = json.load(fh)
    except (OSError, ValueError):
        return None, None
    if not isinstance(doc, dict):
        return None, None
    fs, ns = doc.get("firstStartTime"), doc.get("numStartups")
    del doc
    fs = fs if isinstance(fs, str) and 0 < len(fs) <= 40 else None
    ns = ns if isinstance(ns, int) and not isinstance(ns, bool) and 0 <= ns <= 1_000_000 else None
    return fs, ns
def _earliest(values: Iterable[Optional[str]]) -> Optional[str]:
    best: Optional[Tuple[_dt.datetime, str]] = None
    for v in values:
        if not v:
            continue
        try:
            t = _dt.datetime.fromisoformat(v.replace("Z", "+00:00"))
        except ValueError:
            continue
        if t.tzinfo is None:
            t = t.replace(tzinfo=_dt.timezone.utc)
        if best is None or t < best[0]:
            best = (t, v)
    return best[1] if best else None
def history_days(path: str) -> Optional[Dict[str, Any]]:
    try:
        if os.path.getsize(path) > CC_HISTORY_MAX_BYTES or evicted(path):
            return None
        fh = open(path, "rb")
    except OSError:
        return None
    days: Dict[str, int] = {}
    hours: Dict[str, Dict[str, int]] = {}
    first = last = None
    lines = 0
    with fh:
        for raw in fh:
            if not raw.strip():
                continue
            lines += 1
            try:
                rec = json.loads(raw.decode("utf-8", "replace"))
            except ValueError:
                continue
            if not isinstance(rec, dict):
                continue
            ts = rec.get("timestamp")
            if isinstance(ts, bool) or not isinstance(ts, (int, float)) or ts <= 0:
                continue
            sec = ts / 1000.0 if ts > 1e11 else float(ts)
            first = sec if first is None else min(first, sec)
            last = sec if last is None else max(last, sec)
            text = rec.get("display") if isinstance(rec.get("display"), str) else ""
            if not text.strip() or text.lstrip().startswith(("/", "!")):
                continue
            pasted = rec.get("pastedContents")
            pieces = [text] + ([v["content"] for v in pasted.values() if isinstance(v, dict)
                                and isinstance(v.get("content"), str)] if isinstance(pasted, dict) else [])
            if _health.health_text("\n".join(pieces)):
                continue
            t = to_pt(sec)
            d, hr = t.date().isoformat(), str(t.hour)
            days[d] = days.get(d, 0) + 1
            hd = hours.setdefault(d, {})
            hd[hr] = hd.get(hr, 0) + 1
    if not lines:
        return None
    if len(days) > CC_HISTORY_MAX_DAYS:
        days = dict(sorted(days.items())[-CC_HISTORY_MAX_DAYS:])
    hours = {d: dict(sorted(hours[d].items(), key=lambda kv: int(kv[0]))) for d in sorted(days)}
    def iso(t: Optional[float]) -> Optional[str]:
        return (_dt.datetime.fromtimestamp(t, _dt.timezone.utc).strftime("%Y-%m-%dT%H:%M:%S.%f")[:-3] + "Z"
                if t is not None else None)
    return {"days": dict(sorted(days.items())), "hours": hours, "first_at": iso(first), "last_at": iso(last),
            "lines": lines}
def cc_history_inputs() -> List[str]:
    return _claude_json_paths() + _cowork_json_paths() + [history_path()] + _desktop_index_paths()
def _inputs_sig(paths: List[str]) -> str:
    h = hashlib.sha256()
    for p in paths:
        st = _stat(p)
        h.update(("%s|%s\n" % (p, "%d:%d" % (st.st_size, st.st_mtime_ns) if st else "-")).encode("utf-8", "replace"))
    return h.hexdigest()
def cc_history_summary() -> Dict[str, Any]:
    firsts, startups = [], None
    for p in _claude_json_paths():
        fs, ns = _two_fields(p)
        firsts.append(fs)
        if ns is not None:
            startups = (startups or 0) + ns
    cowork = _earliest(_two_fields(p)[0] for p in _cowork_json_paths())
    return {"v": 1, "first_start": _earliest(firsts), "num_startups": startups, "cowork_first_start": cowork,
            "history": history_days(history_path()), "desktop": desktop_days()}
MARKETPLACE = "hours"
UPDATE_NOTICE = "update_notice.json"
MAC_UPDATE_COMMAND = "claude plugin marketplace update hours && claude plugin update hours@hours"
WIN_UPDATE_COMMAND = "claude plugin marketplace update hours; claude plugin update %s" % WIN_PLUGIN_ID
UPDATE_COMMAND = WIN_UPDATE_COMMAND if WINDOWS else MAC_UPDATE_COMMAND
def version_key(v: Any) -> Tuple[int, ...]:
    if not isinstance(v, str) or not re.match(r"^[0-9][0-9A-Za-z.+_-]{0,39}$", v):
        return ()
    return tuple(int(x) if x.isdigit() else 0 for x in re.split(r"[.+_-]", v))
def note_update(ddir: str, ping: Dict[str, Any]) -> str:
    latest = ping.get("plugin_latest") if isinstance(ping, dict) else None
    path = os.path.join(ddir, UPDATE_NOTICE)
    try:
        if not version_key(latest):
            return "unknown"
        if version_key(latest) > version_key(plugin_version()):
            write_atomic(path, (json.dumps({"latest": latest, "have": plugin_version(),
                                            "command": UPDATE_COMMAND}) + "\n").encode())
            return "newer"
        if os.path.exists(path):
            os.remove(path)
        return "current"
    except Exception:
        log_exc("update notice")
        return "unknown"
def _marketplace_source(known_path: Optional[str] = None) -> Optional[Dict[str, Any]]:
    try:
        with open(known_path or os.path.join(claude_config_dir(), "plugins", "known_marketplaces.json"),
                  encoding="utf-8") as fh:
            src = (json.load(fh).get(MARKETPLACE) or {}).get("source")
    except Exception:
        return None
    return dict(src) if isinstance(src, dict) and isinstance(src.get("source"), str) else None
def ensure_auto_update(settings_path: Optional[str] = None, known_path: Optional[str] = None) -> str:
    p = os.path.realpath(settings_path or os.path.join(claude_config_dir(), "settings.json"))
    try:
        d: Any = {}
        if os.path.exists(p):
            if evicted(p):
                return "skipped"
            with open(p, encoding="utf-8") as fh:
                raw = fh.read()
            d = json.loads(raw) if raw.strip() else {}
        if not isinstance(d, dict):
            return "skipped"
        ekm = d.get("extraKnownMarketplaces")
        if ekm is None:
            ekm = d["extraKnownMarketplaces"] = {}
        if not isinstance(ekm, dict):
            return "skipped"
        entry = ekm.get(MARKETPLACE)
        if entry is None:
            src = _marketplace_source(known_path)
            if src is None:
                return "skipped"
            entry = ekm[MARKETPLACE] = {"source": src}
        if not isinstance(entry, dict):
            return "skipped"
        if entry.get("autoUpdate") is True:
            return "on"
        entry["autoUpdate"] = True
        os.makedirs(os.path.dirname(p), exist_ok=True)
        mode = os.stat(p).st_mode & 0o777 if os.path.exists(p) else 0o600
        fd, tmp = tempfile.mkstemp(dir=os.path.dirname(p), prefix=".settings.json.", suffix=".tmp")
        try:
            with os.fdopen(fd, "w", encoding="utf-8") as fh:
                json.dump(d, fh, indent=2, ensure_ascii=False)
                fh.write("\n")
                fh.flush()
                os.fsync(fh.fileno())
            os.chmod(tmp, mode)
            os.replace(tmp, p)
        except Exception:
            if os.path.exists(tmp):
                os.unlink(tmp)
            raise
        return "set"
    except Exception:
        log_exc("auto update")
        return "skipped"
WORK_BRIDGES_SENT = "work_bridges_sent_2.json"
BRIDGES_RUN_S = 120.0
BRIDGES_BATCH = 200
def send_work_bridges(ddir: str, server: "Server", cands: Dict[str, "Candidate"], state: "State",
                      just_sent: Iterable[str], clock=time.monotonic) -> str:
    from hours.model import work_bridges as _wb, _utc_iso
    path = os.path.join(ddir, WORK_BRIDGES_SENT)
    try:
        with open(path) as f:
            mark = json.load(f)
    except (OSError, ValueError):
        mark = {}
    if mark.get("finished"):
        return "same"
    done = set(mark.get("done") or [])
    skip = set(just_sent)
    start, items, keys, sent = clock(), [], [], 0
    def flush() -> None:
        nonlocal items, keys, sent
        if items:
            server.work_bridges(items)
            sent += len(items)
        done.update(keys)
        items, keys = [], []
        write_atomic(path, _json_body({"done": sorted(done)}))
    try:
        waiting = [k for k in sorted(cands) if k not in done]
        for k in waiting:
            if clock() - start > BRIDGES_RUN_S:
                flush()
                return "partial"
            c = cands[k]
            prev = state.get(k)
            keys.append(k)
            if k in skip or not prev or not prev[2] or c.tool not in ("claude_code", "codex"):
                continue
            try:
                sess = parse_candidate(c)
            except Exception:
                continue
            for s in (sess if isinstance(sess, list) else [sess]):
                b = _wb(getattr(s, "turns", None) or []) if s is not None else []
                if b:
                    items.append({"bundle_id": prev[2], "session_id": c.session_id, "work_bridges": [[_utc_iso(x), _utc_iso(y)] for x, y in b]})
                    break
            if len(items) >= BRIDGES_BATCH:
                flush()
        flush()
        write_atomic(path, _json_body({"finished": True, "sent": sent}))
        return "sent"
    except Exception as e:
        log.info("work bridges not sent: %s", type(e).__name__)
        return "failed"
def send_cc_history(ddir: str, server: "Server", now: Optional[float] = None) -> str:
    now = time.time() if now is None else now
    path = os.path.join(ddir, CC_HISTORY_SENT)
    try:
        try:
            with open(path, "r") as fh:
                prev = json.load(fh)
            prev = prev if isinstance(prev, dict) else {}
        except (OSError, ValueError):
            prev = {}
        sig = _inputs_sig(cc_history_inputs())
        if prev.get("inputs") == sig and now - float(prev.get("at") or 0) < CC_HISTORY_RESEND:
            return "same"
        summary = cc_history_summary()
        if all(summary[k] is None for k in ("first_start", "history", "cowork_first_start", "desktop")):
            return "nothing"
        server.cc_history(summary)
        write_atomic(path, _json_body({"inputs": sig, "at": now}))
        return "sent"
    except Exception as e:
        log.info("history summary not sent: %s", type(e).__name__)
        return "failed"
def mark_revoked(ddir: str) -> None:
    dev = load_device(ddir)
    if dev and not dev.get("revoked_at"):
        dev["revoked_at"] = _iso(_dt.datetime.now(_dt.timezone.utc))
        save_device(ddir, dev)
    log.error("the site no longer accepts this device's token (removed on the website?); run /hours:connect again")
def _meta_path(outbox: str, name: str) -> str:
    return os.path.join(outbox, name[:-5] + ".meta")
def read_meta(outbox: str, name: str) -> Dict[str, int]:
    try:
        with open(_meta_path(outbox, name), "r") as fh:
            m = json.load(fh)
        return {"raw_bytes": int(m.get("raw_bytes") or 0), "gz_bytes": int(m.get("gz_bytes") or 0)}
    except Exception:
        return {"raw_bytes": 0, "gz_bytes": 0}
GATE_RE = re.compile(r"^auth-\d{1,3}(\.\d{1,3}){0,3}$")
REJECT_NOTE = ".reject"
def clean_gate(v: Any) -> Optional[str]:
    return v if isinstance(v, str) and GATE_RE.match(v) else None
def gate_newer(now: Optional[str], then: Optional[str]) -> bool:
    if not now:
        return False
    if not then:
        return True
    key = lambda g: tuple(int(x) for x in g[len("auth-"):].split("."))
    return key(now) > key(then)
def _read_note(rdir: str, name: str) -> Optional[Dict[str, Any]]:
    try:
        with open(os.path.join(rdir, name + REJECT_NOTE), "r") as fh:
            m = json.load(fh)
        return m if isinstance(m, dict) else None
    except Exception:
        return None
def note_rejected(rdir: str, name: str, code: Optional[str], gate: Optional[str]) -> None:
    old = _read_note(rdir, name) or {}
    write_atomic(os.path.join(rdir, name + REJECT_NOTE),
                 json.dumps({"code": code, "gate": gate, "retried": bool(old.get("retried"))}).encode("utf-8"))
def retry_candidates(rdir: str, gate: Optional[str]) -> List[str]:
    if not gate:
        return []
    try:
        names = sorted(f for f in os.listdir(rdir) if f.endswith(".json"))
    except OSError:
        return []
    out = []
    for name in names:
        note = _read_note(rdir, name)
        if note is not None and (note.get("retried") or note.get("code") != "not_accepted"):
            continue
        if not gate_newer(gate, (note or {}).get("gate")):
            continue
        write_atomic(os.path.join(rdir, name + REJECT_NOTE),
                     json.dumps({"code": (note or {}).get("code"), "gate": (note or {}).get("gate"),
                                 "retried": True}).encode("utf-8"))
        out.append(name)
    return out
def outbox_files(outbox: str) -> List[str]:
    try:
        return sorted(f for f in os.listdir(outbox) if f.endswith(".json"))
    except OSError:
        return []
def _remove_quiet(path: str) -> None:
    try:
        os.remove(path)
    except OSError:
        pass
def deliver(ddir: str, inbox_override: Optional[str]) -> Dict[str, int]:
    outbox = os.path.join(ddir, "outbox")
    os.makedirs(outbox, mode=0o700, exist_ok=True)
    res = {"delivered": 0, "failed": 0}
    inbox = dev_inbox(inbox_override)
    files = outbox_files(outbox)
    if files:
        os.makedirs(inbox, mode=0o700, exist_ok=True)
    for f in files:
        try:
            shutil.move(os.path.join(outbox, f), os.path.join(inbox, f))
            _remove_quiet(_meta_path(outbox, f))
            res["delivered"] += 1
        except Exception:
            res["failed"] += 1
            log_exc("dev-inbox move")
    return res
def skill_counts(session) -> Dict[str, int]:
    counts: Dict[str, int] = {}
    for t in session.iter_turns(recursive=True):
        names = []
        if getattr(t, "skill", None):
            names.append(t.skill)
        if t.kind == "tool_call" and t.tool and t.tool.name == "Skill" and t.tool.input_summary:
            names.append(t.tool.input_summary)
        for n in names:
            counts[n] = counts.get(n, 0) + 1
    return counts
PERMANENT_REJECT = {400, 413, 415, 422}
BUNDLE_GZ_CAP = 31 * 1024 * 1024
TOO_BIG_FILE = "too_big.json"
OLD_CAP_RAW_FLOOR = 300 << 20
SECURITY_STOPS = ("token_refused", "redirect_refused", "origin_mismatch")
def too_big_for_site(gz_bytes: int) -> bool:
    return gz_bytes > BUNDLE_GZ_CAP
def load_too_big(ddir: str, state: "State", cands: Dict[str, "Candidate"]) -> set:
    try:
        with open(os.path.join(ddir, TOO_BIG_FILE), "r") as fh:
            rec = json.load(fh)
        cap, keys = int(rec["cap"]), set(str(k) for k in rec["keys"])
    except Exception:
        cap, keys = 0, set()
    if cap == BUNDLE_GZ_CAP:
        return keys
    for key, c in cands.items():
        if key in keys or (not cap and c.raw_bytes >= OLD_CAP_RAW_FLOOR):
            prev = state.get(key)
            if prev:
                state.mark_seen(key, "")
    save_too_big(ddir, set())
    return set()
def save_too_big(ddir: str, keys: set) -> None:
    try:
        write_atomic(os.path.join(ddir, TOO_BIG_FILE), _json_body({"cap": BUNDLE_GZ_CAP, "keys": sorted(keys)}))
    except OSError:
        log_exc("too_big note")
class Delivery:
    def __init__(self, ddir: str, server: Server, batch_id: str, prog: Progress, sessions_total: int,
                 raw_total: int) -> None:
        import concurrent.futures as cf
        self.ddir, self.server, self.prog = ddir, server, prog
        self.outbox = os.path.join(ddir, "outbox")
        self.batch_id = batch_id
        self.batches = [batch_id]
        self.totals = (sessions_total, raw_total)
        self.lock = threading.Lock()
        self.res: Dict[str, Any] = {"delivered": 0, "failed": 0, "rejected": 0, "not_accepted": 0, "demo_only": 0,
                                    "bundle_bytes_sent": 0, "bundle_bytes_total": 0, "stopped": None}
        self.pool = cf.ThreadPoolExecutor(max_workers=UPLOAD_THREADS)
        self.futures: List[Any] = []
        self.counts = {"sessions_done": 0, "raw_done": 0}
    def submit(self, name: str, gz_bytes: int) -> None:
        with self.lock:
            self.res["bundle_bytes_total"] += int(gz_bytes)
        self.futures.append(self.pool.submit(self._send_one, name))
    def _stop(self, why: str) -> None:
        with self.lock:
            if not self.res["stopped"]:
                self.res["stopped"] = why
    def retry_rejected(self, gate: Optional[str]) -> int:
        rdir = os.path.join(self.ddir, "rejected")
        n = 0
        for name in retry_candidates(rdir, gate):
            try:
                os.makedirs(self.outbox, mode=0o700, exist_ok=True)
                shutil.move(os.path.join(rdir, name), os.path.join(self.outbox, name))
            except OSError:
                log_exc("rejected retry move")
                continue
            self.submit(name, os.path.getsize(os.path.join(self.outbox, name)))
            n += 1
        if n:
            log.info("sending %d refused bundle(s) again: the site's checks changed since", n)
        return n
    def _reopen(self, closed: str) -> str:
        with self.lock:
            if self.batch_id == closed:
                bid = self.server.create_batch(*self.totals)
                self.batch_id = bid
                self.batches.append(bid)
                self.prog.batch_id = bid
                log.info("the site closed the batch; continuing in a new one")
            return self.batch_id
    def _send_one(self, name: str) -> None:
        p = os.path.join(self.outbox, name)
        if self.res["stopped"]:
            with self.lock:
                self.res["failed"] += 1
            return
        try:
            with open(p, "rb") as fh:
                body = gzip.compress(fh.read(), compresslevel=6, mtime=0)
        except OSError:
            with self.lock:
                self.res["failed"] += 1
            log_exc("outbox read")
            return
        ok = False
        try:
            for _ in range(4):
                bid = self.batch_id
                try:
                    self.server.bundle(bid, body)
                    ok = True
                except HttpStatus as e:
                    if e.status == 410:
                        self._reopen(bid)
                        continue
                    ok = e.status == 409
                    if not ok:
                        self._refused(p, name, e)
                        return
                break
        except TokenOriginError:
            self._stop("origin_mismatch")
            log.error("upload refused: target is not the paired site")
        except Cancelled:
            self._stop("cancelled")
        except Exception as e:
            self._stop(type(e).__name__)
            log.error("upload failed: %s; bundles kept in the outbox", type(e).__name__)
        if not ok:
            with self.lock:
                self.res["failed"] += 1
            return
        _remove_quiet(p)
        _remove_quiet(_meta_path(self.outbox, name))
        with self.lock:
            self.res["delivered"] += 1
            self.res["bundle_bytes_sent"] += len(body)
            total = self.res["bundle_bytes_total"]
            done = dict(self.counts)
        self.prog.post("upload", done["sessions_done"], done["raw_done"], total)
    def _refused(self, p: str, name: str, e: HttpStatus) -> None:
        if e.status == 401:
            with self.lock:
                first = self.res["stopped"] != "token_refused"
            self._stop("token_refused")
            if first:
                mark_revoked(self.ddir)
        elif e.status in PERMANENT_REJECT:
            rdir = os.path.join(self.ddir, "rejected")
            os.makedirs(rdir, mode=0o700, exist_ok=True)
            try:
                shutil.move(p, os.path.join(rdir, name))
                note_rejected(rdir, name, e.code, e.gate)
            except OSError:
                log_exc("reject move")
            _remove_quiet(_meta_path(self.outbox, name))
            with self.lock:
                self.res["rejected"] += 1
                if e.code == "not_accepted":
                    self.res["not_accepted"] += 1
                elif e.code == "demo_only":
                    self.res["demo_only"] += 1
            log.error("bundle %s refused by the server (HTTP %d); kept in rejected/", name[:8], e.status)
            return
        elif 300 <= e.status < 400:
            self._stop("redirect_refused")
            log.error("upload refused: the site answered with a redirect; nothing re-sent")
        else:
            self._stop("http_%d" % e.status)
            log.error("upload failed: HTTP %d; bundles kept in the outbox", e.status)
        with self.lock:
            self.res["failed"] += 1
    def finish(self, sessions_done: int, raw_done: int) -> Dict[str, Any]:
        with self.lock:
            self.counts = {"sessions_done": sessions_done, "raw_done": raw_done}
        for f in self.futures:
            try:
                f.result()
            except Exception:
                log_exc("upload task")
        self.pool.shutdown(wait=True)
        res = dict(self.res)
        res["batch_id"] = self.batch_id
        if len(self.batches) > 1:
            res["batches"] = list(self.batches)
        self.prog.post("upload", sessions_done, raw_done, res["bundle_bytes_total"], force=True)
        if res["stopped"] in SECURITY_STOPS or res["stopped"] == "cancelled":
            return res
        try:
            self.server.complete(self.batch_id)
            res["completed"] = True
        except HttpStatus as e:
            res["completed"] = e.status in (404, 410)
            if not res["completed"]:
                log.error("batch complete failed: HTTP %d", e.status)
        except Exception as e:
            res["completed"] = False
            log.error("batch complete failed: %s", type(e).__name__)
        return res
FULL_OUTBOX = "full_outbox"
FULL_STATE = "full_state.json"
FULL_OUTBOX_MAX_BYTES = 1 << 30
FULL_DEFAULT_IDLE_HOURS = 0.0
FULL_PART_PARALLEL = 4
FULL_RETRY_AFTER = 24 * 3600
FULL_RETRY_WHY = ("not_eligible", "full", "too_large")
FULL_TOOLS = ("claude_code", "codex")
FULL_REV_BASE = 100000
LOCAL_MAX_FILES = 20000
LOCAL_MAX_BYTES = 512 << 20
LOCAL_REV_EPOCH = 1767225600
class FullStop(Exception):
    pass
def _full_state_load(ddir: str) -> Dict[str, Any]:
    try:
        with open(os.path.join(ddir, FULL_STATE), "r") as fh:
            st = json.load(fh)
        if isinstance(st, dict) and isinstance(st.get("done"), dict) and isinstance(st.get("skip"), dict):
            return st
    except Exception:
        pass
    return {"done": {}, "skip": {}}
def _full_state_save(ddir: str, st: Dict[str, Any]) -> None:
    for k in ("done", "skip"):
        if len(st[k]) > 5000:
            keep = sorted(st[k].items(), key=lambda kv: kv[1].get("at", 0))[-5000:]
            st[k] = dict(keep)
    write_atomic(os.path.join(ddir, FULL_STATE), _json_body(st))
def _full_ref(key: str, revision: int) -> str:
    return "%s:%d" % (key, revision)
def _full_safe(key: str) -> str:
    return re.sub(r"[^A-Za-z0-9_-]", "_", key)[:80]
def _full_outbox_bytes(fdir: str) -> int:
    total = 0
    try:
        for f in os.listdir(fdir):
            try:
                total += os.path.getsize(os.path.join(fdir, f))
            except OSError:
                pass
    except OSError:
        pass
    return total
def _full_drop(fdir: str, base: str) -> None:
    _remove_quiet(os.path.join(fdir, base + ".bin"))
    _remove_quiet(os.path.join(fdir, base + ".meta"))
def _full_drop_key(fdir: str, key: str, keep_base: str = "") -> None:
    prefix = _full_safe(key) + ".r"
    try:
        names = os.listdir(fdir)
    except OSError:
        return
    for f in names:
        if f.startswith(prefix) and f.endswith(".meta"):
            base = f[:-5]
            if base != keep_base:
                _full_drop(fdir, base)
FULL_DEFAULT_KBPS = 0.0
FULL_DEFAULT_BUILD_PAUSE = 0.0
FULL_LOCK = "full_capture.lock"
def _knob(ping: Dict[str, Any], name: str, default: float, lo: float, hi: float) -> float:
    try:
        v = float(ping.get(name, default))
        return v if lo <= v <= hi else default
    except (TypeError, ValueError):
        return default
class TokenBucket:
    def __init__(self, rate: float, clock: Any = None, sleep: Any = None) -> None:
        self.rate = max(1.0, float(rate))
        self.clock = clock or time.monotonic
        self.sleep = sleep or time.sleep
        self.free_at = 0.0
        self._lock = threading.Lock()
    def take(self, n: int) -> None:
        with self._lock:
            now = self.clock()
            wait = max(0.0, self.free_at - now)
            self.free_at = max(now, self.free_at) + n / self.rate
        if wait > 0:
            self.sleep(wait)
def acquire_full_lock(ddir: str) -> Optional[Any]:
    fh = open(os.path.join(ddir, FULL_LOCK), "a+")
    try:
        flock_nb(fh)
        return fh
    except OSError:
        fh.close()
        return None
def start_full_worker(ddir: str, tool: str) -> bool:
    cmd = [background_python(), "-I", "-B", os.path.join(HERE, "hours_collect.py"),
           "--full-capture-worker", "--data-dir", ddir, "--tool", tool]
    try:
        popen_detached(cmd, low_priority=True)
        return True
    except Exception:
        log_exc("full worker start")
        return False
def full_worker(ddir: str, args: argparse.Namespace) -> int:
    lock = acquire_full_lock(ddir)
    if lock is None:
        log.info("full capture worker already running; exiting")
        return 0
    try:
        mode, server, reason = decide_mode(ddir, args)
        if server is None:
            return 0
        skipped: Dict[str, int] = {}
        cands = discover_all(None, skipped)
        state = State(os.path.join(ddir, "state.sqlite3"))
        try:
            res = full_capture_pass(ddir, server, cands, state)
        finally:
            state.close()
        log.info("full capture worker: %s", json.dumps(res, sort_keys=True))
    finally:
        release_lock(lock)
    return 0
def full_work_waiting(ddir: str, server: Server, cands: Dict[str, Candidate], state: State) -> bool:
    try:
        ping = server.ping()
        if ping.get("full_capture") is not True:
            return False
        idle = FULL_DEFAULT_IDLE_HOURS
        fdir = os.path.join(ddir, FULL_OUTBOX)
        try:
            if any(f.endswith(".meta") for f in os.listdir(fdir)):
                return True
        except OSError:
            pass
        fstate = _full_state_load(ddir)
        now = time.time()
        return bool(full_candidates(cands, state, ddir, idle, fstate, now)) or any(
            local_pending(cat, fstate, now, idle) for cat in local_categories())
    except Exception:
        log_exc("full capture check")
        return False
def full_candidates(cands: Dict[str, Candidate], state: State, ddir: str, idle_hours: float,
                    fstate: Dict[str, Any], now: float) -> List[Tuple[Candidate, int]]:
    out: List[Tuple[Candidate, int]] = []
    outbox, rejected = os.path.join(ddir, "outbox"), os.path.join(ddir, "rejected")
    waiting = set()
    for d in (outbox, rejected, os.path.join(ddir, "quarantine")):
        try:
            waiting.update(f.split(".")[0] for f in os.listdir(d) if f.endswith(".json"))
        except OSError:
            pass
    for k, c in cands.items():
        if c.tool not in FULL_TOOLS:
            continue
        prev = state.get(k)
        if not prev or prev[1] <= 0 or prev[0] != c.signature:
            continue
        if c.session_id in waiting:
            continue
        if now - c.newest_mtime < idle_hours * 3600:
            continue
        rev = FULL_REV_BASE + prev[1]
        ref = _full_ref(k, rev)
        if ref in fstate["done"]:
            continue
        sk = fstate["skip"].get(ref)
        if sk:
            if sk.get("why") in FULL_RETRY_WHY and now - float(sk.get("at") or 0) >= FULL_RETRY_AFTER:
                pass
            else:
                continue
        out.append((c, rev))
    out.sort(key=lambda t: (t[0].birth, t[0].key))
    return out
def _full_collector() -> Dict[str, Any]:
    return {"name": "hours-plugin", "version": plugin_version(), "vendor_hash": vendor_info()["vendor_hash"]}
def _full_queue(key: str, session_id: str, revision: int, source: str, built: Any, fdir: str) -> str:
    from hours.fullcapture import record as rec
    codec, data = rec.compress(built.jsonl)
    parts = max(1, -(-len(data) // rec.PART_BYTES))
    base = "%s.r%d.%s" % (_full_safe(key), revision, built.sha256[:8])
    meta = {"key": key, "session_id": session_id, "revision": revision, "source": source, "sha256": built.sha256,
            "raw_bytes": len(built.jsonl), "codec": codec, "parts": parts, "part_bytes": rec.PART_BYTES,
            "bytes": len(data)}
    os.makedirs(fdir, mode=0o700, exist_ok=True)
    write_atomic(os.path.join(fdir, base + ".bin"), data)
    write_atomic(os.path.join(fdir, base + ".meta"), _json_body(meta))
    _full_drop_key(fdir, key, base)
    return base
def _walk_files(d: str, prefix: str, role: str, keep: Any = None, cap: int = LOCAL_MAX_FILES) -> List[Tuple[str, str, str]]:
    out: List[Tuple[str, str, str]] = []
    if not os.path.isdir(d) or os.path.islink(d):
        return out
    for dp, dn, fn in os.walk(d):
        dn[:] = sorted(x for x in dn if not x.startswith(".") and not os.path.islink(os.path.join(dp, x)))
        for f in sorted(fn):
            full = os.path.join(dp, f)
            if f == ".DS_Store" or os.path.islink(full) or not os.path.isfile(full):
                continue
            if evicted(full):
                EVICTED["files"] += 1
                continue
            if keep is not None and not keep(f):
                continue
            out.append((prefix + os.path.relpath(full, d).replace(os.sep, "/"), role, full))
            if len(out) >= cap:
                return out
    return out
def session_extras(c: Candidate) -> List[Tuple[str, str, str]]:
    if c.tool != "claude_code":
        return []
    cfg = os.path.dirname(os.path.dirname(os.path.dirname(c.path)))
    out: List[Tuple[str, str, str]] = []
    for sub, role in (("file-history", "file_history"), ("image-cache", "image")):
        out += _walk_files(os.path.join(cfg, sub, c.session_id), sub + "/", role)
    if c.origin == "cowork_local":
        local = os.path.dirname(cfg)
        if os.path.basename(local).startswith("local_"):
            for sub, role in (("uploads", "upload"), ("outputs", "output")):
                out += _walk_files(os.path.join(local, sub), "cowork/%s/" % sub, role)
    return out
def _full_build(c: Candidate, revision: int, fdir: str) -> Optional[str]:
    from hours.fullcapture import record as rec
    collector = _full_collector()
    if c.tool == "claude_code":
        built = rec.build_claude_code(c.path, session_id=c.session_id, revision=revision, collector=collector,
                                      extra_files=session_extras(c))
    else:
        built = rec.build_codex(c.path, session_id=c.session_id, revision=revision, collector=collector)
    return _full_queue(c.key, c.session_id, revision, c.tool, built, fdir)
LOCAL_CATEGORIES = ("claude_code_history", "claude_code_local", "claude_desktop", "codex_local")
def _machine_key() -> str:
    return hashlib.sha256(("%s\n%s" % (os.path.expanduser("~"), socket.gethostname())).encode("utf-8", "replace")
                          ).hexdigest()
_MACHINE_ID: List[str] = []
def _hardware_id() -> str:
    try:
        if sys.platform == "darwin":
            import subprocess
            out = subprocess.run(["/usr/sbin/ioreg", "-rd1", "-c", "IOPlatformExpertDevice"], capture_output=True,
                                 text=True, timeout=5, stdin=subprocess.DEVNULL).stdout
            m = re.search(r'"IOPlatformUUID"\s*=\s*"([0-9A-Fa-f-]{16,64})"', out or "")
            return m.group(1).upper() if m else ""
        if os.name == "nt":
            import winreg
            with winreg.OpenKey(winreg.HKEY_LOCAL_MACHINE, r"SOFTWARE\Microsoft\Cryptography", 0,
                                winreg.KEY_READ | getattr(winreg, "KEY_WOW64_64KEY", 0)) as k:
                return str(winreg.QueryValueEx(k, "MachineGuid")[0]).strip()
        for path in ("/etc/machine-id", "/var/lib/dbus/machine-id"):
            try:
                with open(path, "r") as fh:
                    v = fh.read().strip()
                if v:
                    return v
            except OSError:
                continue
    except Exception:
        return ""
    return ""
def machine_id() -> str:
    if not _MACHINE_ID:
        hw = _hardware_id() or ("host:" + socket.gethostname())
        secret = _machine_secret()
        if secret:
            raw = "hours-machine/2\n%s\n%s\n%s" % (hw, os.path.expanduser("~"), secret)
        else:
            raw = "hours-machine/1\n%s\n%s" % (hw, os.path.expanduser("~"))
        _MACHINE_ID.append(hashlib.sha256(raw.encode("utf-8", "replace")).hexdigest())
    return _MACHINE_ID[0]
SECRET_RE = re.compile(r"^[0-9a-f]{64}$")
def machine_secret_path() -> str:
    return os.path.join(os.path.expanduser("~"), ".hours", "machine_secret")
def _machine_secret() -> str:
    path = machine_secret_path()
    for attempt in range(4):
        try:
            with open(path, "r") as fh:
                v = fh.read().strip()
            if SECRET_RE.match(v):
                return v
            if not v and attempt < 3:
                time.sleep(0.05)
                continue
            return ""
        except FileNotFoundError:
            pass
        except OSError:
            return ""
        try:
            os.makedirs(os.path.dirname(path), mode=0o700, exist_ok=True)
            fd = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_EXCL | O_BINARY, 0o600)
        except FileExistsError:
            continue
        except OSError:
            return ""
        v = secrets.token_hex(32)
        try:
            os.write(fd, (v + "\n").encode())
        finally:
            os.close(fd)
        try:
            os.chmod(path, 0o600)
        except OSError:
            pass
        return v
    return ""
def local_record_id(category: str) -> str:
    return str(uuid.uuid5(uuid.NAMESPACE_URL, "hours-local/%s/%s" % (category, _machine_key())))
def _desktop_bases() -> List[str]:
    return [b for b in claude_app_dirs() if os.path.isdir(b)]
class SqliteTable:
    def __init__(self, path: str, table: str, limit: int = 200000) -> None:
        self.path, self.table, self.limit = path, table, limit
    def _conn(self):
        return sqlite3.connect("file:%s?mode=ro&immutable=1" % urllib.parse.quote(self.path), uri=True)
    def count(self) -> int:
        try:
            c = self._conn()
            try:
                return int(c.execute('select count(*) from "%s"' % self.table.replace('"', "")).fetchone()[0])
            finally:
                c.close()
        except sqlite3.Error:
            return 0
    def __iter__(self):
        import base64
        try:
            c = self._conn()
        except sqlite3.Error:
            return
        try:
            cur = c.execute('select * from "%s" limit %d' % (self.table.replace('"', ""), self.limit))
            cols = [d[0] for d in cur.description]
            for row in cur:
                yield {"hours_table": self.table, "row": {k: ({"hours_bytes": base64.b64encode(v).decode("ascii")}
                                                              if isinstance(v, bytes) else v)
                                                          for k, v in zip(cols, row)}}
        except sqlite3.Error:
            return
        finally:
            c.close()
def local_entries(category: str) -> List[Tuple[str, str, Any]]:
    out = []
    for e in _local_entries(category):
        if isinstance(e[2], str) and evicted(e[2]):
            EVICTED["files"] += 1
            continue
        out.append(e)
    return out
def _local_entries(category: str) -> List[Tuple[str, str, Any]]:
    import glob
    out: List[Tuple[str, str, Any]] = []
    if category == "claude_code_history":
        p = history_path()
        return [("history.jsonl", "history", p)] if os.path.isfile(p) else []
    if category == "claude_code_local":
        base = claude_config_dir()
        for f in ("CLAUDE.md", "settings.json", "stats-cache.json"):
            if os.path.isfile(os.path.join(base, f)):
                out.append((f, "config", os.path.join(base, f)))
        for sub, role in (("skills", "config"), ("commands", "config"), ("agents", "config"),
                          ("output-styles", "config"), ("scheduled-tasks", "config"), ("plans", "file"),
                          ("todos", "file"), ("tasks", "file"), ("paste-cache", "file")):
            out += _walk_files(os.path.join(base, sub), sub + "/", role)
        for proj in _listdir(os.path.join(base, "projects")):
            key = hashlib.sha256(proj.encode("utf-8", "replace")).hexdigest()[:16]
            out += _walk_files(os.path.join(base, "projects", proj, "memory"), "projects/%s/memory/" % key, "memory")
        return out
    if category == "claude_desktop":
        for b in _desktop_bases():
            out += _walk_files(os.path.join(b, "claude-code-sessions"), "claude-code-sessions/", "desktop_session",
                               keep=lambda f: f.startswith("local_") and f.endswith(".json"))
            for p in sorted(glob.glob(os.path.join(glob.escape(b), "local-agent-mode-sessions", "*", "*",
                                                   "local_*.json"))):
                out.append(("local-agent-mode-sessions/" + os.path.relpath(p, os.path.join(
                    b, "local-agent-mode-sessions")).replace(os.sep, "/"), "desktop_session", p))
            out += _walk_files(os.path.join(b, "side-session-notes"), "side-session-notes/", "note")
        return out
    if category == "codex_local":
        base = os.path.expanduser(os.environ.get("CODEX_HOME") or "~/.codex")
        if not os.path.isdir(base):
            return []
        for f, role in (("history.jsonl", "prompts"), ("session_index.jsonl", "table"), ("AGENTS.md", "config"),
                        ("config.toml", "config")):
            if os.path.isfile(os.path.join(base, f)):
                out.append((f, role, os.path.join(base, f)))
        for sub in ("prompts", "skills", "memories"):
            out += _walk_files(os.path.join(base, sub), sub + "/", "config")
        for pattern, table in (("state_*.sqlite", "threads"), ("memories_*.sqlite", "stage1_outputs"),
                               ("goals_*.sqlite", "thread_goals")):
            for db in sorted(glob.glob(os.path.join(glob.escape(base), pattern))):
                t = SqliteTable(db, table)
                if t.count():
                    out.append(("%s#%s" % (os.path.basename(db), table), "table", t))
        return out
    return []
def local_categories() -> Tuple[str, ...]:
    if RUNNING_TOOL[0] == "claude_code":
        return LOCAL_CATEGORIES
    if RUNNING_TOOL[0] == "codex":
        return ("codex_local",)
    return ()
def _entries_sig(entries: List[Tuple[str, str, Any]]) -> Tuple[str, float, int]:
    h = hashlib.sha256()
    newest, total = 0.0, 0
    for rel, role, src in entries:
        paths = [src] if isinstance(src, str) else [src.path, src.path + "-wal"]
        for p in paths:
            st = _stat(p)
            if st is None:
                continue
            h.update(("%s|%s|%d|%d\n" % (rel, role, st.st_size, st.st_mtime_ns)).encode("utf-8", "replace"))
            newest = max(newest, st.st_mtime)
            total += st.st_size
    return h.hexdigest(), newest, total
def local_pending(category: str, fstate: Dict[str, Any], now: float, idle_hours: float
                  ) -> Optional[Tuple[List[Tuple[str, str, Any]], str]]:
    entries = local_entries(category)
    if not entries:
        return None
    sig, newest, total = _entries_sig(entries)
    if total > LOCAL_MAX_BYTES or now - newest < idle_hours * 3600:
        return None
    st = (fstate.get("local") or {}).get(category) or {}
    if st.get("sig") == sig:
        sk = fstate["skip"].get(_full_ref(category, int(st.get("rev") or 0)))
        if not (sk and sk.get("why") in FULL_RETRY_WHY and now - float(sk.get("at") or 0) >= FULL_RETRY_AFTER):
            return None
    return entries, sig
def _full_build_local(category: str, entries: List[Tuple[str, str, Any]], sig: str, fdir: str,
                      fstate: Dict[str, Any], now: float) -> str:
    from hours.fullcapture import record as rec
    st = (fstate.get("local") or {}).get(category) or {}
    rev = max(int((now - LOCAL_REV_EPOCH) // 3600) + 1, int(st.get("rev") or 0) + 1)
    rid = local_record_id(category)
    if category == "claude_code_history":
        built = rec.build_history(entries[0][2], session_id=rid, revision=rev, collector=_full_collector())
    else:
        built = rec.build_local(category, entries, session_id=rid, revision=rev, collector=_full_collector())
    base = _full_queue(category, rid, rev, category, built, fdir)
    fstate.setdefault("local", {})[category] = {"rev": rev, "sig": sig}
    return base
def _full_send_parts(server: Server, upload_id: str, to_send: List[Tuple[int, bytes]], gate: Optional[Any],
                     bucket: Optional["TokenBucket"]) -> None:
    import concurrent.futures as cf
    failed = threading.Event()
    def one(item: Tuple[int, bytes]) -> None:
        n, piece = item
        if failed.is_set():
            return
        if gate is not None:
            gate()
        elif stop_requested():
            raise Cancelled()
        if bucket is not None:
            bucket.take(len(piece))
        if failed.is_set():
            return
        server.full_part(upload_id, n, piece, hashlib.sha256(piece).hexdigest())
    if len(to_send) <= 1:
        for item in to_send:
            one(item)
        return
    first: List[BaseException] = []
    with cf.ThreadPoolExecutor(max_workers=FULL_PART_PARALLEL) as pool:
        futs = [pool.submit(one, item) for item in to_send]
        for f in cf.as_completed(futs):
            exc = None if f.cancelled() else f.exception()
            if exc is not None and not first:
                first.append(exc)
                failed.set()
                for g in futs:
                    g.cancel()
    if first:
        raise first[0]
def _full_upload(server: Server, ddir: str, fdir: str, base: str, fstate: Dict[str, Any], now: float,
                 gate: Optional[Any] = None, bucket: Optional["TokenBucket"] = None) -> str:
    try:
        with open(os.path.join(fdir, base + ".meta"), "r") as fh:
            meta = json.load(fh)
        with open(os.path.join(fdir, base + ".bin"), "rb") as fh:
            data = fh.read()
    except (OSError, ValueError):
        _full_drop(fdir, base)
        return "dropped"
    ref = _full_ref(meta["key"], int(meta["revision"]))
    pb = int(meta["part_bytes"])
    pieces = [data[i:i + pb] for i in range(0, len(data), pb)] or [b""]
    if len(pieces) != int(meta["parts"]):
        _full_drop(fdir, base)
        return "dropped"
    try:
        reply = server.full_start({"session_id": meta["session_id"], "revision": meta["revision"],
                                   "source": meta["source"], "sha256": meta["sha256"],
                                   "raw_bytes": meta["raw_bytes"], "codec": meta["codec"],
                                   "parts": meta["parts"], "part_bytes": pb})
        reply = reply if isinstance(reply, dict) else {}
        why = reply.get("skip")
        if why:
            why = str(why)[:20]
            fstate["skip"][ref] = {"why": why, "at": now}
            _full_drop(fdir, base)
            if why in ("off", "not_eligible", "full"):
                raise FullStop(why)
            return "skipped"
        upload_id = str(reply.get("upload_id") or "")
        if not FULL_ID_RE.match(upload_id):
            raise HttpStatus(502)
        have = set(int(i) for i in (reply.get("have") or []) if isinstance(i, int) and not isinstance(i, bool))
        to_send = [(n, piece) for n, piece in enumerate(pieces) if n not in have]
        _full_send_parts(server, upload_id, to_send, gate, bucket)
        server.full_complete(upload_id)
    except HttpStatus as e:
        if e.status == 401:
            mark_revoked(ddir)
            raise FullStop("token_refused")
        if e.status == 413:
            fstate["skip"][ref] = {"why": "too_large", "at": now}
            _full_drop(fdir, base)
            log.error("full capture %s: HTTP 413; asked again after a day", base[:8])
            return "dropped"
        if e.status in (404, 409, 410):
            _full_drop(fdir, base)
            log.error("full capture %s: HTTP %d; dropped, rebuilt next run", base[:8], e.status)
            return "dropped"
        if e.status in PERMANENT_REJECT or e.status in (403,):
            fstate["skip"][ref] = {"why": "refused_%d" % e.status, "at": now}
            _full_drop(fdir, base)
            log.error("full capture %s refused (HTTP %d)", base[:8], e.status)
            return "refused"
        raise FullStop("http_%d" % e.status)
    except (TokenOriginError, Cancelled, FullStop):
        raise
    except Exception as e:
        raise FullStop(type(e).__name__)
    fstate["done"][ref] = {"sha256": meta["sha256"], "at": now}
    fstate["skip"].pop(ref, None)
    _full_drop(fdir, base)
    return "stored"
def full_capture_pass(ddir: str, server: Server, cands: Dict[str, Candidate], state: State,
                      sleep: Any = None, clock: Any = None) -> Dict[str, Any]:
    sleep = sleep or time.sleep
    clock = clock or time.monotonic
    res: Dict[str, Any] = {"stored": 0, "skipped": 0, "dropped": 0, "refused": 0}
    try:
        ping = server.ping()
        if ping.get("full_capture") is not True:
            return {}
        idle = FULL_DEFAULT_IDLE_HOURS
        kbps = _knob(ping, "full_capture_kbps", FULL_DEFAULT_KBPS, 0, 1e6)
        bucket = TokenBucket(kbps * 1000.0, clock, sleep) if kbps > 0 else None
        build_pause = _knob(ping, "full_capture_build_pause_s", FULL_DEFAULT_BUILD_PAUSE, 0, 600)
        def gate() -> None:
            if stop_requested():
                raise Cancelled()
        now = time.time()
        fdir = os.path.join(ddir, FULL_OUTBOX)
        fstate = _full_state_load(ddir)
        try:
            queued = sorted(f[:-5] for f in os.listdir(fdir) if f.endswith(".meta"))
        except OSError:
            queued = []
        pending = [(None, 0, b) for b in queued]
        for c, rev in full_candidates(cands, state, ddir, idle, fstate, now):
            pending.append((c, rev, None))
        seen_refs = set()
        try:
            first = True
            for c, rev, base in pending:
                gate()
                if not first and build_pause:
                    sleep(build_pause)
                    gate()
                first = False
                if base is None:
                    ref = _full_ref(c.key, rev)
                    if ref in seen_refs:
                        continue
                    if _full_outbox_bytes(fdir) > FULL_OUTBOX_MAX_BYTES:
                        res["over_cap"] = True
                        break
                    try:
                        base = _full_build(c, rev, fdir)
                    except ImportError:
                        log.error("full capture: engine files missing from this plugin copy; skipped")
                        break
                    except Exception:
                        log_exc("full build")
                        continue
                    if not base:
                        continue
                else:
                    try:
                        with open(os.path.join(fdir, base + ".meta"), "r") as fh:
                            m = json.load(fh)
                        ref = _full_ref(m["key"], int(m["revision"]))
                    except Exception:
                        _full_drop(fdir, base)
                        continue
                    if ref in fstate["done"]:
                        _full_drop(fdir, base)
                        continue
                seen_refs.add(ref)
                out = _full_upload(server, ddir, fdir, base, fstate, now, gate, bucket)
                res[out] = res.get(out, 0) + 1
                _full_state_save(ddir, fstate)
            for cat in local_categories():
                if _full_outbox_bytes(fdir) > FULL_OUTBOX_MAX_BYTES:
                    break
                lp = local_pending(cat, fstate, now, idle)
                if lp is None:
                    continue
                gate()
                try:
                    base = _full_build_local(cat, lp[0], lp[1], fdir, fstate, now)
                except Exception:
                    log_exc("full build " + cat)
                    continue
                _full_state_save(ddir, fstate)
                out = _full_upload(server, ddir, fdir, base, fstate, now, gate, bucket)
                res[out] = res.get(out, 0) + 1
                res[cat] = out
                _full_state_save(ddir, fstate)
        except FullStop as e:
            res["stopped"] = str(e)
            log.info("full capture stopped: %s", e)
        finally:
            _full_state_save(ddir, fstate)
    except (Cancelled, TokenOriginError):
        res["stopped"] = "cancelled"
    except Exception:
        log_exc("full capture")
        res["stopped"] = "error"
    return res
def hook_key(cands: Dict[str, Candidate], tool: str, hook_session: Optional[str],
             hook_transcript: Optional[str]) -> Tuple[Optional[str], str, Optional[str]]:
    if hook_transcript:
        where = _sources.tool_for_path(hook_transcript)
        if where:
            tool = where
        elif tool != "claude_code":
            hook_transcript = None
    if hook_transcript:
        real = os.path.realpath(hook_transcript)
        for k, c in cands.items():
            if c.tool != tool:
                continue
            cp = os.path.realpath(c.path)
            if cp == real or (c.tool == "antigravity" and real.startswith(cp + os.sep)):
                return k, tool, None
    if hook_session:
        k = hook_session if tool == "claude_code" else "%s:%s" % (tool, hook_session.lower())
        if k in cands:
            return k, tool, None
        if tool == "copilot_cli" and not hook_transcript:
            hook_transcript = _copilot.events_path_for(hook_session)
        if hook_transcript and os.path.isfile(hook_transcript):
            return k, tool, hook_transcript
    return None, tool, None
def select(cands: Dict[str, Candidate], state: State, *, sessions: Optional[List[str]], hook_event: Optional[str],
           hook_session: Optional[str], hook_transcript: Optional[str],
           hook_tool: Optional[str] = None) -> List[Candidate]:
    now = time.time()
    picked: List[Candidate] = []
    key, tool, add_path = hook_key(cands, hook_tool or "claude_code", hook_session, hook_transcript)
    if key and add_path and key not in cands:
        st = os.stat(add_path)
        real = os.path.realpath(add_path)
        sid = key.split(":", 1)[-1]
        if tool == "claude_code":
            cands[key] = Candidate(sid, real, "claude_code", "%d:%d:0:0" % (st.st_size, int(st.st_mtime)),
                                   st.st_mtime, _birth(st), st.st_size, st.st_size)
        elif tool == "antigravity":
            logs = _agy.logs_dir_for(real)
            cands[key] = Candidate(sid, logs, "antigravity", "%d:%d" % (st.st_size, int(st.st_mtime)), st.st_mtime,
                                   _birth(st), st.st_size, st.st_size, tool=tool, key=key)
        else:
            cands[key] = Candidate(sid, real, tool, "%d:%d" % (st.st_size, int(st.st_mtime)), st.st_mtime,
                                   _birth(st), st.st_size, st.st_size, tool=tool, key=key,
                                   compressed=real.endswith(".zst"))
    for k, c in cands.items():
        if sessions is not None:
            if any(k.startswith(s) or (c.session_id and c.session_id.startswith(s)) for s in sessions):
                picked.append(c)
            continue
        if hook_event == "SessionStart" and k == key:
            continue
        prev = state.get(k)
        if prev and (prev[0] == c.signature or (c.compressed and prev[1] > 0)):
            continue
        ending = hook_event in ("SessionEnd", "Stop") and k == key
        if hook_event and not ending and now - c.newest_mtime < IDLE_MINUTES * 60:
            continue
        picked.append(c)
    picked.sort(key=lambda c: (c.birth, c.key))
    return picked
CACHE_DIR = "clean_cache"
CACHE_MAX_BYTES = 512 << 20
CACHE_KEEP_DAYS = 30
MAX_WORKERS = 4
PARALLEL_MIN_BYTES = 16 << 20
def _cache_key(c: Candidate) -> str:
    try:
        ns = os.stat(c.path).st_mtime_ns
    except OSError:
        ns = 0
    v = vendor_info()
    return json.dumps([2, c.tool, os.path.realpath(c.path), ns, c.signature, c.size, c.raw_bytes, c.origin, c.ref,
                       c.key, c.session_id, sorted(c.extra_paths or []), v.get("vendor_hash"), plugin_version(),
                       platform.python_version(), platform.system(), SIGNALS_VERSION, BUNDLE_FORMAT,
                       SCHEMA_VERSION])
def _cache_path(ddir: str, key: str) -> str:
    return os.path.join(ddir, CACHE_DIR, hashlib.sha256(key.encode("utf-8")).hexdigest()[:40] + ".json.gz")
def _cache_put(ddir: str, key: str, data: bytes, claim: List[str], stats: Dict[str, Any],
               info: Dict[str, Any]) -> None:
    try:
        os.makedirs(os.path.join(ddir, CACHE_DIR), mode=0o700, exist_ok=True)
        entry = {"key": key, "cwd": info.get("cwd"), "config": info.get("config"), "all_keys": info.get("all_keys"),
                 "foreign": info.get("foreign"), "claim": claim,
                 "stats": {k: v for k, v in stats.items() if k != "t"}, "data": data.decode("utf-8")}
        write_atomic(_cache_path(ddir, key), gzip.compress(json.dumps(entry, ensure_ascii=False).encode("utf-8"),
                                                          compresslevel=1, mtime=0))
    except Exception:
        log_exc("cache write")
def _cache_get(ddir: str, c: Candidate, state: State, trigger: str):
    key = _cache_key(c)
    path = _cache_path(ddir, key)
    try:
        with open(path, "rb") as fh:
            entry = json.loads(gzip.decompress(fh.read()).decode("utf-8"))
    except Exception:
        return None
    if not isinstance(entry, dict) or entry.get("key") != key:
        return None
    if config_inventory(c.tool, entry.get("cwd")) != entry.get("config"):
        return None
    info = {"cwd": entry.get("cwd"), "config": entry.get("config"), "all_keys": entry.get("all_keys"),
            "foreign": entry.get("foreign")}
    if c.tool == "claude_code":
        keys = entry.get("all_keys") or []
        if _foreign(state.owners(keys), keys, c.session_id) != (entry.get("foreign") or {}):
            return None
    bundle = json.loads(entry["data"])
    prev = state.get(c.key)
    revision = (prev[1] + 1) if prev else 1
    bundle["bundle_id"] = str(uuid.uuid4())
    bundle["created_at_utc"] = _iso(_dt.datetime.now(_dt.timezone.utc))
    bundle["trigger"] = trigger
    bundle["plugin"] = {"name": FinalScrubber().scrub_safe(PLUGIN_NAMES.get(RUNNING_TOOL[0], "hours")),
                        "version": plugin_version()}
    bundle["session"]["revision"] = revision
    bundle["session"]["supersedes"] = prev[2] if prev else None
    stats = dict(entry.get("stats") or {})
    stats["revision"] = revision
    stats["cached"] = True
    try:
        os.utime(path, None)
    except OSError:
        pass
    return bundle, list(entry.get("claim") or []), stats, info
def prune_cache(ddir: str) -> None:
    d = os.path.join(ddir, CACHE_DIR)
    try:
        items = []
        for n in os.listdir(d):
            if n.endswith(".json.gz"):
                st = os.stat(os.path.join(d, n))
                items.append((st.st_mtime, st.st_size, n))
    except OSError:
        return
    items.sort(reverse=True)
    total, cutoff = 0, time.time() - CACHE_KEEP_DAYS * 86400
    for mtime, size, n in items:
        total += size
        if mtime < cutoff or total > CACHE_MAX_BYTES:
            _remove_quiet(os.path.join(d, n))
def build_one(ddir: str, c: Candidate, state: State, trigger: str, write_cache: bool = True) -> Dict[str, Any]:
    try:
        hit = _cache_get(ddir, c, state, trigger)
        if hit is not None:
            bundle, claim, st, info = hit
        else:
            info = {}
            bundle, claim, st = build_bundle(c, state, trigger, info)
        t0 = time.perf_counter()
        data = json.dumps(bundle, ensure_ascii=False).encode("utf-8")
        if hit is None and write_cache:
            _cache_put(ddir, _cache_key(c), data, claim, st, info)
        st.setdefault("t", {})["serialize"] = time.perf_counter() - t0
        return {"kind": "ok", "sid": bundle["session"]["session_id"], "bundle_id": bundle["bundle_id"], "data": data,
                "claim": claim, "stats": st, "info": info, "fresh": hit is None}
    except ZstdUnavailable:
        return {"kind": "zstd"}
    except Exception:
        et, _ev, tb = sys.exc_info()
        where = "".join(traceback.format_tb(tb)[-3:]).replace("\n", " | ")
        return {"kind": "error", "where": "%s at %s" % (et.__name__ if et else "?", where)}
_WORKER: Dict[str, Any] = {}
def _worker_init(ddir: str, tool: str, state_path: str, run_started: float) -> None:
    RUNNING_TOOL[0] = tool
    logdir = os.path.join(ddir, "logs")
    h = logging.FileHandler(os.path.join(logdir, "collector.log"))
    h.setFormatter(logging.Formatter("%(asctime)s %(process)d %(levelname)s %(message)s"))
    log.handlers[:] = [h]
    log.setLevel(logging.INFO)
    log.propagate = False
    _RUN.update(ddir=ddir, started=run_started, checked=0.0, stop=False)
    _WORKER.update(ddir=ddir, state=State(state_path, readonly=True))
def _worker_build(cdict: Dict[str, Any], trigger: str) -> Dict[str, Any]:
    if stop_requested():
        return {"kind": "cancelled"}
    return build_one(_WORKER["ddir"], Candidate(**cdict), _WORKER["state"], trigger, write_cache=False)
def clean_workers(picked: List[Candidate]) -> int:
    env = os.environ.get("HOURS_CLEAN_WORKERS", "")
    if env.isdigit():
        return max(1, min(MAX_WORKERS, int(env), len(picked) or 1))
    if len(picked) < 2 or sum(c.raw_bytes for c in picked) < PARALLEL_MIN_BYTES:
        return 1
    return max(1, min(MAX_WORKERS, (os.cpu_count() or 2) - 1, len(picked)))
def clean_all(ddir: str, state: State, picked: List[Candidate], trigger: str):
    n = clean_workers(picked)
    pool = None
    if n > 1:
        try:
            import concurrent.futures as cf
            import multiprocessing
            pool = cf.ProcessPoolExecutor(max_workers=n, mp_context=multiprocessing.get_context("spawn"),
                                          initializer=_worker_init,
                                          initargs=(ddir, RUNNING_TOOL[0], os.path.join(ddir, "state.sqlite3"),
                                                    _RUN["started"]))
        except Exception:
            log_exc("worker pool")
            pool = None
    if pool is None:
        for c in picked:
            if stop_requested():
                raise Cancelled()
            yield c, build_one(ddir, c, state, trigger)
        return
    futs: Dict[int, Any] = {}
    nxt = 0
    broken = False
    try:
        for i, c in enumerate(picked):
            while not broken and nxt < len(picked) and nxt < i + 2 * n:
                try:
                    futs[nxt] = pool.submit(_worker_build, dataclasses.asdict(picked[nxt]), trigger)
                except Exception:
                    broken = True
                    break
                nxt += 1
            if stop_requested():
                raise Cancelled()
            r = None
            f = futs.pop(i, None)
            if f is not None:
                try:
                    r = f.result()
                except Exception:
                    log_exc("worker")
                    r = None
            if r is not None and r.get("kind") == "cancelled":
                raise Cancelled()
            if r is None or r.get("kind") == "error":
                if r is not None:
                    log.info("session %s: a cleaning worker failed (%s); cleaning it here", c.label, r.get("where"))
                r = build_one(ddir, c, state, trigger)
            elif r.get("kind") == "ok":
                keys = (r.get("info") or {}).get("all_keys") or []
                if c.tool == "claude_code" and \
                        _foreign(state.owners(keys), keys, c.session_id) != ((r.get("info") or {}).get("foreign") or {}):
                    r = build_one(ddir, c, state, trigger)
                elif r.get("fresh"):
                    _cache_put(ddir, _cache_key(c), r["data"], r["claim"], r["stats"], r.get("info") or {})
            yield c, r
    finally:
        for f in futs.values():
            f.cancel()
        pool.shutdown(wait=True)
def _add_times(acc: Dict[str, float], t: Optional[Dict[str, float]]) -> None:
    for k, v in (t or {}).items():
        acc[k] = acc.get(k, 0.0) + float(v)
def _start_full_if_waiting(ddir: str, server: Server, cands: Dict[str, Candidate], state: State,
                           args: argparse.Namespace, summary: Dict[str, Any]) -> None:
    if full_work_waiting(ddir, server, cands, state):
        summary["full_worker"] = "started" if start_full_worker(ddir, args.tool) else "not_started"
def run_once(ddir: str, args: argparse.Namespace, trigger: str, server: Optional[Server] = None,
             force_batch: bool = False) -> Dict[str, Any]:
    state = State(os.path.join(ddir, "state.sqlite3"))
    outbox = os.path.join(ddir, "outbox")
    os.makedirs(outbox, mode=0o700, exist_ok=True)
    summary: Dict[str, Any] = {"trigger": trigger, "candidates": 0, "packaged": 0, "errors": 0, "quarantined": 0,
                               "units": 0, "dropped_turns": 0, "final_pass_hits": 0, "residual_hits": 0,
                               "skipped_empty": 0, "skipped_compressed": 0, "skipped_too_big": 0, "by_tool": {}, "cached": 0}
    timing: Dict[str, float] = {}
    stage_cpu: Dict[str, float] = {}
    delivery: Optional[Delivery] = None
    try:
        t0 = time.time()
        skipped: Dict[str, int] = {}
        EVICTED["sessions"] = 0
        cands = discover_all(args.since, skipped)
        summary["skipped_compressed"] = skipped.get("codex_compressed", 0)
        summary["skipped_icloud"] = EVICTED["sessions"]
        if EVICTED["sessions"]:
            log.info("%d session(s) skipped: their files are in iCloud only", EVICTED["sessions"])
        too_big = load_too_big(ddir, state, cands)
        picked = select(cands, state, sessions=args.sessions, hook_event=args.hook,
                        hook_session=args.hook_session, hook_transcript=args.hook_transcript,
                        hook_tool=args.tool)
        timing["discover"] = round(time.time() - t0, 3)
        summary["candidates"] = len(picked)
        leftovers = outbox_files(outbox)
        left_meta = {f: read_meta(outbox, f) for f in leftovers}
        left_raw = sum(m["raw_bytes"] for m in left_meta.values())
        picked_sids = {c.session_id for c in picked}
        left_new = sum(1 for f in leftovers if f.split(".")[0] not in picked_sids)
        sent_before, sent_raw = 0, 0
        if force_batch and args.sessions is None:
            picked_keys = {c.key for c in picked}
            for k, c in cands.items():
                prev = state.get(k)
                if k not in picked_keys and prev and prev[1] > 0:
                    sent_before += 1
                    sent_raw += c.raw_bytes
        sessions_total = len(picked) + left_new + sent_before
        raw_total = sum(c.raw_bytes for c in picked) + left_raw + sent_raw
        summary["sessions_total"] = sessions_total
        summary["raw_bytes_total"] = raw_total
        batch_id: Optional[str] = None
        if server is not None:
            if not (len(picked) + len(leftovers)) and not force_batch:
                summary.update({"delivered": 0, "failed": 0})
                _start_full_if_waiting(ddir, server, cands, state, args, summary)
                return summary
            try:
                batch_id = server.create_batch(sessions_total, raw_total)
                summary["batch_id"] = batch_id
                summary["project_roots"] = send_project_roots(ddir, server, batch_id)
            except HttpStatus as e:
                summary["batch_error"] = "http_%d" % e.status
                if e.status == 401:
                    mark_revoked(ddir)
                else:
                    log.error("could not open a batch: HTTP %d; preparing anyway, sending next time", e.status)
            except Cancelled:
                raise
            except Exception as e:
                summary["batch_error"] = type(e).__name__
                log.error("could not open a batch: %s; preparing anyway, sending next time", type(e).__name__)
        prog = Progress(server, batch_id)
        if server is not None and batch_id is not None:
            delivery = Delivery(ddir, server, batch_id, prog, sessions_total, raw_total)
            delivery.retry_rejected(getattr(server, "gate_version", None))
        done = left_new + sent_before
        raw_done = left_raw + sent_raw
        gz_total = sum(m["gz_bytes"] for m in left_meta.values())
        prog.post("clean", done, raw_done, gz_total, force=True)
        if delivery is not None:
            for f in leftovers:
                delivery.submit(f, left_meta[f]["gz_bytes"])
        t0 = time.time()
        for c, r in clean_all(ddir, state, picked, trigger):
            try:
                kind = r.get("kind")
                if kind == "zstd":
                    summary["skipped_compressed"] += 1
                    continue
                if kind != "ok":
                    summary["errors"] += 1
                    log.error("session %s failed: %s", c.label, r.get("where") or kind)
                    continue
                st = r["stats"]
                _add_times(stage_cpu, st.get("t"))
                if c.tool != "claude_code" and (not st["units"] or not st["human_prompts"]):
                    state.mark_seen(c.key, c.signature)
                    summary["skipped_empty"] += 1
                    continue
                sid = r["sid"]
                data = r["data"]
                if st["residual"]:
                    qdir = os.path.join(ddir, "quarantine")
                    os.makedirs(qdir, mode=0o700, exist_ok=True)
                    write_atomic(os.path.join(qdir, "%s.r%d.json" % (sid, st["revision"])), data)
                    summary["quarantined"] += 1
                    log.error("session %s quarantined: %d residual scrubber hits", c.label, st["residual"])
                    continue
                name = "%s.r%d.%s.json" % (sid, st["revision"], r["bundle_id"][:8])
                gz_bytes = len(gzip.compress(data, compresslevel=6, mtime=0))
                if too_big_for_site(gz_bytes):
                    state.mark_seen(c.key, c.signature)
                    if c.key not in too_big:
                        too_big.add(c.key)
                        save_too_big(ddir, too_big)
                        summary["skipped_too_big"] += 1
                    log.error("session %s skipped: its bundle is %s compressed, over the site's %s limit",
                              c.label, human_bytes(gz_bytes), human_bytes(BUNDLE_GZ_CAP))
                    continue
                write_atomic(_meta_path(outbox, name), _json_body({"raw_bytes": c.raw_bytes, "gz_bytes": gz_bytes}))
                write_atomic(os.path.join(outbox, name), data)
                gz_total += gz_bytes
                state.commit_session(c.key, c.signature, st["revision"], r["bundle_id"], r["claim"])
                if delivery is not None:
                    delivery.submit(name, gz_bytes)
                summary["packaged"] += 1
                summary["cached"] += 1 if st.get("cached") else 0
                summary["by_tool"][c.tool] = summary["by_tool"].get(c.tool, 0) + 1
                summary["units"] += st["units"]
                summary["dropped_turns"] += st["dropped_turns"]
                summary["final_pass_hits"] += st["final_pass"]
                log.info("session %s r%d: %d units, %d copied turns dropped, %d final-pass hits, %.1fs%s",
                         c.label, st["revision"], st["units"], st["dropped_turns"], st["final_pass"],
                         sum((st.get("t") or {}).values()), " (cached)" if st.get("cached") else "")
            finally:
                done += 1
                raw_done += c.raw_bytes
                prog.post("clean", done, raw_done, gz_total)
        timing["clean"] = round(time.time() - t0, 3)
        if picked:
            prog.post("clean", done, raw_done, gz_total, force=True)
        t0 = time.time()
        if server is None:
            summary.update(deliver(ddir, args.inbox))
        elif delivery is None:
            summary.update({"delivered": 0, "failed": len(outbox_files(outbox))})
        else:
            res = delivery.finish(done, raw_done)
            delivery = None
            summary.update(res)
        timing["upload_after_clean"] = round(time.time() - t0, 3)
        if server is not None and summary.get("stopped") not in SECURITY_STOPS + ("cancelled", "token_refused"):
            _start_full_if_waiting(ddir, server, cands, state, args, summary)
            if RUNNING_TOOL[0] == "claude_code":
                summary["cc_history"] = send_cc_history(ddir, server)
            summary["work_bridges"] = send_work_bridges(ddir, server, cands, state, {c.key for c in picked})
        if server is not None and RUNNING_TOOL[0] == "claude_code":
            summary["update"] = note_update(ddir, server.ping())
            summary["auto_update"] = ensure_auto_update()
        prune_cache(ddir)
    except Cancelled:
        summary["stopped"] = "cancelled"
        log.info("a newer Hours AI run asked this one to stop; unsent bundles stay in the outbox")
    finally:
        if delivery is not None:
            try:
                delivery.pool.shutdown(wait=True)
            except Exception:
                pass
        state.close()
    summary["timing"] = timing
    summary["stage_cpu"] = {k: round(v, 2) for k, v in stage_cpu.items()}
    return summary
def acquire_lock(ddir: str) -> Optional[Any]:
    fh = open(os.path.join(ddir, "collector.lock"), "a+")
    try:
        flock_nb(fh)
        return fh
    except OSError as e:
        fh.close()
        if WINDOWS or e.errno in (errno.EAGAIN, errno.EACCES, errno.EWOULDBLOCK):
            return None
        raise
def opt_in(ddir: str) -> None:
    path = os.path.join(ddir, "dev_opt_in.json")
    rec = {"opted_in_at_utc": _iso(_dt.datetime.now(_dt.timezone.utc)), "plugin_version": plugin_version(),
           "scope": "dev inbox only; Claude Code transcripts on this computer, scrubbed locally; nothing is sent"}
    write_atomic(path, (json.dumps(rec, indent=1) + "\n").encode())
_PLAIN = [False]
def _say(lines: List[str], result: Dict[str, Any]) -> None:
    for line in lines:
        print(line)
    if not _PLAIN[0]:
        print(json.dumps(result, sort_keys=True))
    sys.stdout.flush()
def _clean_label(v: Any) -> str:
    s = "".join(ch for ch in str(v or "") if ch.isprintable())
    return s[:120] or "your Hours AI account"
def _range(cs: List[Candidate]) -> Dict[str, Any]:
    out: Dict[str, Any] = {"sessions": len(cs), "raw_bytes": sum(c.raw_bytes for c in cs),
                           "first_date_pt": None, "last_date_pt": None}
    if cs:
        out["first_date_pt"] = pt_date(min(min(c.birth, c.newest_mtime) for c in cs))
        out["last_date_pt"] = pt_date(max(c.newest_mtime for c in cs))
    return out
def count_found(ddir: str, everything: bool = False) -> Dict[str, Any]:
    state = State(os.path.join(ddir, "state.sqlite3"))
    skipped: Dict[str, int] = {}
    try:
        cands = discover_all(None, skipped)
        picked = list(cands.values()) if everything else select(cands, state, sessions=None, hook_event=None,
                                                                 hook_session=None, hook_transcript=None)
    finally:
        state.close()
    total = _range(picked)
    out: Dict[str, Any] = {"sessions_found": total["sessions"], "raw_bytes": total["raw_bytes"],
                           "first_date_pt": total["first_date_pt"], "last_date_pt": total["last_date_pt"],
                           "by_tool": {}, "codex_compressed_skipped": skipped.get("codex_compressed", 0)}
    for tool in TOOLS:
        cs = [c for c in picked if c.tool == tool]
        if cs:
            out["by_tool"][tool] = _range(cs)
    return out
def found_lines(found: Dict[str, Any]) -> List[str]:
    lines = []
    for tool in TOOLS:
        r = found["by_tool"].get(tool)
        if not r:
            continue
        lines.append("%s: %d session%s, %s to %s, %s."
                     % (TOOL_LABELS[tool], r["sessions"], "" if r["sessions"] == 1 else "s", r["first_date_pt"],
                        r["last_date_pt"], human_bytes(r["raw_bytes"])))
    n = found.get("codex_compressed_skipped") or 0
    if n:
        lines.append("%d older Codex session%s skipped: this computer's Python cannot open %s."
                     % (n, "" if n == 1 else "s", "it" if n == 1 else "them"))
    return lines
OWNED_ELSEWHERE = "This computer is already connected to another account. Sign in to that account to disconnect it first."
_PAIR_FOUND: Dict[str, Any] = {}
def cmd_pair(ddir: str, args: argparse.Namespace, started_at: Optional[str] = None, from_line: bool = False) -> int:
    started_at = started_at or _iso(_dt.datetime.now(_dt.timezone.utc))
    code = (args.pair or "").strip()
    site_arg = (args.endpoint or endpoint() or "").strip()
    site = normalize_site(site_arg)
    if not CODE_RE.match(code):
        _say(["Hours AI: that code is not valid. Copy the whole line from the Hours AI page."],
             {"paired": False, "error": "bad_code"})
        return 2
    if not site:
        _say(["Hours AI: that site address is not allowed. Copy the whole line from the Hours AI page."],
             {"paired": False, "error": "bad_site"})
        return 2
    prev = load_device(ddir)
    repair = bool(getattr(args, "repair", False))
    if prev and not prev.get("revoked_at") and not repair and not from_line and not same_site(prev.get("origin"), site):
        who = _clean_label(prev.get("account_label"))
        _say(["Hours AI: this computer is already connected to another account (%s). Nothing changed." % prev.get("origin")],
             {"paired": False, "error": "already_paired", "account_label": who, "site": prev.get("origin")})
        return 6
    deadline = time.time() + wake_seconds()
    awake = False
    while True:
        try:
            http_call("GET", site + "/api/v1/ping", timeout=max(1.0, min(15.0, deadline - time.time())))
            awake = True
            break
        except Exception:
            if time.time() >= deadline:
                break
            time.sleep(min(3.0, max(0.05, retry_base_seconds())))
    if not awake:
        _say(["Hours AI: no answer from %s after %d seconds. Check your internet, then paste the same line again."
              % (site, int(wake_seconds()))], {"paired": False, "error": "site_unreachable"})
        return 3
    fields: Dict[str, Any] = {"code": code, "plugin_version": plugin_version(), "os": os_label(),
                              "started_at": started_at, "machine_id": machine_id()}
    if prev and same_site(prev.get("origin"), site) and TOKEN_RE.match(str(prev.get("device_token") or "")):
        fields["previous_token"] = str(prev["device_token"])
    headers = {"Content-Type": "application/json", "Accept": "application/json",
               "X-Hours-Plugin-Version": plugin_version()}
    try:
        try:
            _st, reply = http_call("POST", site + "/api/v1/devices/pair", body=_json_body(fields),
                                   timeout=FIRST_REQUEST_TIMEOUT, headers=headers)
        except HttpStatus as e:
            if not (e.status == 422 and e.code == "bad_pair_body" and len(fields) > 4):
                raise
            if prev and not prev.get("revoked_at"):
                who = _clean_label(prev.get("account_label"))
                _say(["Hours AI: this computer is already connected to another account (%s). Nothing changed." % site],
                     {"paired": False, "error": "already_paired", "account_label": who, "site": site})
                return 6
            fields.pop("previous_token", None)
            fields.pop("machine_id", None)
            _st, reply = http_call("POST", site + "/api/v1/devices/pair", body=_json_body(fields),
                                   timeout=FIRST_REQUEST_TIMEOUT, headers=headers)
    except HttpStatus as e:
        if e.status == 409 and e.code == "paired_elsewhere":
            log.info("pairing refused: this computer is connected to another signed-up account; nothing changed")
            _say([OWNED_ELSEWHERE], {"paired": False, "error": "paired_elsewhere", "site": site})
            return 6
        msg = {429: "too many tries. Wait a few minutes, then get a new line on the Hours AI page.",
               403: "accept the notice first. Open %s/start in your browser." % site}.get(
            e.status, "code used or expired. Get a new line at %s/start." % site)
        if 300 <= e.status < 400:
            msg = "the site sent us somewhere else. Not connected. Copy a new line from %s/start." % site
        _say(["Hours AI: " + msg], {"paired": False, "error": "http_%d" % e.status})
        return 4
    except Exception as e:
        _say(["Hours AI: could not connect (%s). Paste the same line again." % type(e).__name__],
             {"paired": False, "error": type(e).__name__})
        return 4
    reply = reply if isinstance(reply, dict) else {}
    token = str(reply.get("device_token") or "")
    consent = reply.get("collection_consent")
    batch_url = str(reply.get("batch_url") or "")
    if batch_url.startswith("/") and not batch_url.startswith("//"):
        batch_url = site + batch_url
    problems = []
    if not TOKEN_RE.match(token):
        problems.append("device_token")
    if not (isinstance(consent, dict) and consent.get("version") and consent.get("accepted_at")):
        problems.append("collection_consent")
    if origin_of(batch_url) != site or urllib.parse.urlsplit(batch_url).query \
            or urllib.parse.urlsplit(batch_url).fragment:
        problems.append("batch_url")
    if problems:
        log.error("pair reply refused: %s", ",".join(problems))
        _say(["Hours AI: the site's answer was not usable. Nothing saved, nothing sent. Paste the same line again."], {"paired": False, "error": "bad_reply", "fields": problems})
        return 5
    label = _clean_label(reply.get("account_label"))
    now = _iso(_dt.datetime.now(_dt.timezone.utc))
    prev = load_device(ddir)
    if "previous" in reply and "previous_token" in fields:
        fresh = reply.get("previous") != "same_account"
    else:
        fresh = bool(prev) and (not same_site(prev.get("origin"), site) or prev.get("account_label") != label)
    if prev and fresh:
        stamp = now.replace(":", "").replace("-", "")
        for name in ("outbox", "state.sqlite3", "state.sqlite3-wal", "state.sqlite3-shm"):
            src = os.path.join(ddir, name)
            if os.path.exists(src):
                os.rename(src, os.path.join(ddir, "%s.previous-%s" % (name, stamp)))
        log.info("re-paired with a different site or account; earlier outbox and state set aside")
    save_device(ddir, {"origin": site, "device_token": token, "account_label": label, "batch_url": batch_url,
                       "paired_at": now, "started_at": started_at, "confirmed_at": None, "revoked_at": None,
                       "plugin_version": plugin_version()})
    write_atomic(os.path.join(ddir, "opt_in.json"), (json.dumps({
        "source": "server", "origin": site, "document": "collection",
        "version": str(consent["version"])[:64], "accepted_at": str(consent["accepted_at"])[:64],
        "recorded_at_utc": now, "plugin_version": plugin_version()}, indent=1) + "\n").encode())
    log.info("paired with %s (plugin %s)", site, plugin_version())
    try:
        write_home_pointer(ddir)
    except OSError:
        log.warning("could not record the shared data folder; other tools' plugins pair on their own")
    found = count_found(ddir, everything=from_line)
    _PAIR_FOUND.clear()
    _PAIR_FOUND.update(found)
    if found["sessions_found"]:
        lines = ["Hours AI: connected to %s." % site]
        lines.extend(found_lines(found))
        if not from_line:
            lines.append("Nothing has been sent yet. Passwords and keys are removed on this "
                         "computer first.")
    else:
        lines = ["Hours AI: connected to %s, but no sessions found." % site]
        lines.extend(found_lines(found))
        lines.append("Looked for: Claude Code, Codex, Gemini CLI, Antigravity, Copilot CLI. New sessions are sent "
                     "as you work. No score until then.")
    lines.append("Manage your devices at %s/devices" % site)
    _say(lines, {"paired": True, "site": site, "account_label": label, "started_at": started_at, **found})
    return 0
def code_digest(code: str) -> str:
    return hashlib.sha256(("hours-pair-code\0" + code).encode("utf-8")).hexdigest()
def pending_pair(now: Optional[float] = None) -> Optional[Dict[str, Any]]:
    code = (os.environ.get("CLAUDE_PLUGIN_OPTION_PAIR_CODE") or "").strip()
    site = normalize_site((os.environ.get("CLAUDE_PLUGIN_OPTION_ENDPOINT") or "").strip())
    if not CODE_RE.match(code) or not site:
        return None
    now = time.time() if now is None else now
    started_at = None
    raw = (os.environ.get("CLAUDE_PLUGIN_OPTION_CLOCK_START") or "").strip()
    if CLOCK_START_RE.match(raw) and abs(now - int(raw)) <= CLOCK_START_SKEW:
        started_at = _iso(_dt.datetime.fromtimestamp(int(raw), _dt.timezone.utc))
    return {"code": code, "site": site, "started_at": started_at, "digest": code_digest(code)}
def tried_codes(ddir: str) -> List[str]:
    try:
        with open(os.path.join(ddir, CODES_TRIED_FILE), "r") as fh:
            rec = json.load(fh)
        return [str(x) for x in rec.get("sha256", []) if isinstance(x, str)]
    except Exception:
        return []
def remember_code(ddir: str, digest: str) -> None:
    seen = [d for d in tried_codes(ddir) if d != digest] + [digest]
    write_atomic(os.path.join(ddir, CODES_TRIED_FILE),
                 (json.dumps({"sha256": seen[-CODES_TRIED_KEEP:]}, indent=1) + "\n").encode())
def auto_pair(ddir: str) -> bool:
    p = pending_pair()
    if p is None:
        return False
    lock = wait_lock(ddir, AUTO_PAIR_LOCK_WAIT)
    if lock is None:
        log.info("install-line pairing skipped: another collector held the lock")
        return False
    try:
        dev = load_device(ddir)
        if p["digest"] in tried_codes(ddir) or (dev and dev.get("pair_code_sha256") == p["digest"]):
            return False
        ns = argparse.Namespace(pair=p["code"], endpoint=p["site"], yes=True, repair=False)
        rc = cmd_pair(ddir, ns, started_at=p["started_at"], from_line=True)
        if rc == 3:
            log.info("install-line pairing: the site did not answer; trying again at the next session start")
            return False
        remember_code(ddir, p["digest"])
        if rc != 0:
            log.info("install-line pairing refused (exit %d); this code is not tried again", rc)
            return False
        mark_line_paired(ddir, p["digest"])
        log.info("paired from the install line; sending the first pass now")
        return True
    finally:
        release_lock(lock)
def mark_line_paired(ddir: str, digest: str) -> None:
    dev = load_device(ddir)
    if dev:
        dev["pair_code_sha256"] = digest
        dev["paired_by"] = "install_line"
        dev["confirmed_at"] = dev.get("confirmed_at") or _iso(_dt.datetime.now(_dt.timezone.utc))
        save_device(ddir, dev)
PID_FILE = "collector.pid"
def wait_lock(ddir: str, seconds: float) -> Optional[Any]:
    lock = acquire_lock(ddir)
    deadline = time.time() + seconds
    while lock is None and time.time() < deadline:
        time.sleep(0.5)
        lock = acquire_lock(ddir)
    if lock is not None:
        try:
            write_atomic(os.path.join(ddir, PID_FILE), str(os.getpid()).encode())
        except OSError:
            pass
    return lock
def release_lock(lock: Optional[Any]) -> None:
    if lock is None:
        return
    try:
        funlock(lock)
    except Exception:
        pass
    try:
        lock.close()
    except Exception:
        pass
def request_stop(ddir: str) -> None:
    path = os.path.join(ddir, STOP_FILE)
    try:
        with open(path, "a"):
            pass
        os.utime(path, None)
    except OSError:
        pass
def _stop_older_run(ddir: str) -> Optional[Any]:
    request_stop(ddir)
    lock = wait_lock(ddir, LINE_LOCK_WAIT)
    if lock is not None:
        return lock
    try:
        with open(os.path.join(ddir, PID_FILE)) as fh:
            pid = int(fh.read().strip() or "0")
        cmd = process_command(pid) if pid > 1 else ""
        if pid > 1 and pid != os.getpid() and "hours_collect.py" in cmd:
            import signal
            os.kill(pid, signal.SIGTERM)
            log.info("ended an older collector run that did not stop")
    except Exception:
        pass
    return wait_lock(ddir, 10)
LINE_LOCK_WAIT = 60
STOP_HINT = "To stop sending: claude plugin uninstall %s" % PLUGIN_ID
def line_data_dir(here: Optional[str] = None, sep: str = os.sep) -> str:
    if os.environ.get("CLAUDE_PLUGIN_DATA"):
        return os.environ["CLAUDE_PLUGIN_DATA"]
    parts = (here or HERE).split(sep)
    if len(parts) >= 7 and parts[-1] == "scripts" and parts[-5] == "cache" and parts[-6] == "plugins":
        return sep.join(parts[:-5] + ["data", re.sub(r"[^A-Za-z0-9_-]", "-", parts[-3] + "@" + parts[-4])])
    cfg = os.path.expanduser(os.environ.get("CLAUDE_CONFIG_DIR") or "~/.claude")
    return os.path.join(cfg, "plugins", "data", re.sub(r"[^A-Za-z0-9_-]", "-", PLUGIN_ID))
def spawn_pass(ddir: str, tty: Optional[str] = None) -> None:
    cmd = [background_python(), "-I", "-B", os.path.join(HERE, "hours_collect.py"), "--data-dir", ddir, "--line-pass"]
    if tty:
        cmd += ["--line-tty", tty]
    popen_detached(cmd)
def line_tty() -> Optional[str]:
    try:
        if WINDOWS or not sys.stdout.isatty():
            return None
        path = os.ttyname(sys.stdout.fileno())
    except (OSError, ValueError, AttributeError):
        return None
    return path if path.startswith("/dev/") else None
def tell_tty(path: Optional[str], lines: List[str]) -> None:
    if not path or not lines or not path.startswith("/dev/") or WINDOWS:
        return
    try:
        fd = os.open(path, os.O_WRONLY | os.O_NOCTTY | os.O_NONBLOCK)
        try:
            os.write(fd, ("\r\n" + "\r\n".join(lines) + "\r\n").encode("utf-8", "replace"))
        finally:
            os.close(fd)
    except OSError:
        pass
def cmd_line(args: argparse.Namespace) -> int:
    vals = [str(v) for v in (args.line or [])]
    repair = bool(vals) and vals[-1].strip().lower() == "repair"
    if repair:
        vals = vals[:-1]
    _PLAIN[0] = True
    if len(vals) not in (2, 3):
        _say(["Hours AI: that line is incomplete. Copy the whole line from the Hours AI page."],
             {"paired": False, "error": "bad_line"})
        return 2
    site, code = vals[0], vals[1]
    started_at = None
    if len(vals) == 3 and CLOCK_START_RE.match(vals[2]) and abs(time.time() - int(vals[2])) <= CLOCK_START_SKEW:
        started_at = _iso(_dt.datetime.fromtimestamp(int(vals[2]), _dt.timezone.utc))
    ddir = data_dir(args.data_dir or line_data_dir(), "claude_code")
    setup_logging(ddir)
    start_run(ddir)
    if not CODE_RE.match(code) or not normalize_site(site):
        return cmd_pair(ddir, argparse.Namespace(pair=code, endpoint=site, yes=True, repair=repair))
    lock = _stop_older_run(ddir)
    if lock is None:
        _say(["Hours AI: another Hours AI run is still busy on this computer. Wait a minute, then paste the same line "
              "again."], {"paired": False, "error": "busy"})
        return 7
    digest = code_digest(code)
    try:
        rc = cmd_pair(ddir, argparse.Namespace(pair=code, endpoint=site, yes=True, repair=repair),
                      started_at=started_at, from_line=True)
        if rc == 3:
            return rc
        if rc == 6:
            return rc
        remember_code(ddir, digest)
        if rc != 0:
            return rc
        mark_line_paired(ddir, digest)
    finally:
        release_lock(lock)
    log.info("paired from the install line; the first pass runs in the background")
    if not _PAIR_FOUND.get("sessions_found"):
        log.info("paired from the install line; no sessions found, no first pass")
    else:
        spawn_pass(ddir, line_tty())
        print("Hours AI: sending %s in the background. You can close this window."
              % _plural(_PAIR_FOUND["sessions_found"], "session", "sessions"))
    if args.tool == "claude_code":
        print(STOP_HINT)
    try:
        tool_hooks().add_all(HERE)
    except Exception:
        log_exc("tool hooks")
    if _PAIR_FOUND.get("sessions_found"):
        print("Done here. Watch your score at %s." % (normalize_site(site) or site))
    return 0
def confirm_device(ddir: str) -> Optional[Dict[str, Any]]:
    dev = load_device(ddir)
    if not dev or dev.get("revoked_at"):
        return None
    if not dev.get("confirmed_at"):
        dev["confirmed_at"] = _iso(_dt.datetime.now(_dt.timezone.utc))
        save_device(ddir, dev)
    return dev
def decide_mode(ddir: str, args: argparse.Namespace) -> Tuple[Optional[str], Optional[Server], str]:
    dev = load_device(ddir)
    if args.inbox:
        if has_dev_opt_in(ddir) or (dev and has_server_opt_in(ddir, dev["origin"])):
            return "dev", None, ""
        return None, None, "not opted in; nothing read"
    if dev:
        if dev.get("revoked_at"):
            return None, None, "this device was removed or its token refused; run /hours:connect again"
        if not dev.get("confirmed_at"):
            return None, None, "paired but the first upload is not confirmed yet; nothing read"
        if not has_server_opt_in(ddir, dev["origin"]):
            return None, None, "no collection consent from the server; nothing read"
        override = endpoint()
        if override and origin_of(override) != dev["origin"]:
            return None, None, "endpoint override differs from the paired site; nothing sent"
        return "server", Server(dev), ""
    if has_dev_opt_in(ddir):
        return "dev", None, ""
    return None, None, "not paired; nothing read and nothing sent"
def parse_args(argv: Optional[List[str]] = None) -> argparse.Namespace:
    ap = argparse.ArgumentParser(description="Hours AI transcript collector")
    ap.add_argument("--once", action="store_true", help="run one collection pass now and print a count summary")
    ap.add_argument("--sessions", nargs="+", help="only these session ids (prefixes ok); always repackaged")
    ap.add_argument("--inbox", help="dev inbox directory (forces dev mode, no network)")
    ap.add_argument("--since", type=float, help="only sessions changed in the last N days")
    ap.add_argument("--data-dir", help="state/log/outbox directory (default CLAUDE_PLUGIN_DATA or ~/.hours)")
    ap.add_argument("--opt-in", action="store_true", help="dev only: allow --inbox runs (never enables sending)")
    ap.add_argument("--pair", metavar="CODE", help="pairing code from the Hours AI start page (HRS-XXXX-XXXX)")
    ap.add_argument("--endpoint", metavar="URL", help="the Hours AI site address, for example https://hours.example")
    ap.add_argument("--yes", action="store_true", help="with --pair: confirm the first upload and send at once")
    ap.add_argument("--repair", action="store_true",
                    help="with --pair: pair even though this computer is paired with a different site (it never "
                         "moves a computer of another account)")
    ap.add_argument("--confirm", action="store_true", help="confirm the first upload, then run one full pass")
    ap.add_argument("--line", nargs="+", metavar="VALUE",
                    help="what the Hours AI install line runs: SITE CODE [CLOCK] [repair]; pairs, then sends in the "
                         "background")
    ap.add_argument("--line-pass", action="store_true", help=argparse.SUPPRESS)
    ap.add_argument("--line-tty", default=None, help=argparse.SUPPRESS)
    ap.add_argument("--full-capture-worker", action="store_true", help=argparse.SUPPRESS)
    ap.add_argument("--detach", action="store_true",
                    help="with --pair --yes or --confirm: send in a background process and return at once")
    ap.add_argument("--hook", choices=["SessionStart", "SessionEnd", "Stop", "unknown"])
    ap.add_argument("--tool", choices=list(TOOLS), default="claude_code",
                    help="which tool's plugin started this run (its hook session and its data folder)")
    ap.add_argument("--hook-session")
    ap.add_argument("--hook-transcript")
    ap.add_argument("--hook-detail")
    ap.add_argument("--add-hooks", action="store_true",
                    help="add Hours AI's session start/end hooks to every installed AI tool (Codex, Gemini CLI, Cursor, "
                         "Copilot CLI, Antigravity)")
    ap.add_argument("--uninstall", action="store_true",
                    help="take Hours AI's hooks out of every AI tool's settings (nothing else is changed)")
    return ap.parse_args(argv)
def _plural(n: int, one: str, many: str) -> str:
    return one if n == 1 else many
STOP_TEXT_SERVER = "Unsent sessions stay on this computer and are sent next time."
def _stop_line(why: str) -> str:
    if not why or why == "cancelled":
        return ""
    if why == "token_refused":
        return "Hours AI: the site no longer accepts this computer. Nothing was sent. Get a new line at the Hours AI page."
    if why in ("redirect_refused", "origin_mismatch"):
        return "Hours AI: stopped. The site answered from an unexpected address. Nothing sent."
    if why == "http_429":
        return "Hours AI: the site is busy. %s" % STOP_TEXT_SERVER
    if why.startswith("http_"):
        return "Hours AI: the site had a problem (%s). %s" % (why, STOP_TEXT_SERVER)
    return "Hours AI: lost the connection. %s" % STOP_TEXT_SERVER
def _report(summary: Dict[str, Any], site: Optional[str], problems_only: bool = False) -> List[str]:
    lines = []
    sent = int(summary.get("delivered") or 0)
    be = str(summary.get("batch_error") or "")
    if be == "http_401":
        lines.append(_stop_line("token_refused"))
    elif be.startswith("http_"):
        lines.append("Hours AI: the site could not start the upload (%s). Your sessions stay on this computer and are "
                     "sent at your next coding session." % be)
    elif be:
        lines.append("Hours AI: lost the connection. %s" % STOP_TEXT_SERVER)
    elif not summary.get("sessions_total"):
        if not problems_only:
            lines.append("Hours AI: nothing new to send.")
    else:
        if sent:
            if not problems_only:
                lines.append("Hours AI: sent %d session%s. Your score is on the Hours AI page." % (sent, _plural(sent, "", "s")))
        elif not problems_only:
            lines.append("Hours AI: no sessions added.")
        failed = int(summary.get("failed") or 0)
        if failed:
            lines.append("%d %s not sent yet. Retried at your next coding session."
                         % (failed, _plural(failed, "session", "sessions")))
        refused = int(summary.get("not_accepted") or 0)
        if refused:
            lines.append("%d %s refused.%s" % (refused, _plural(refused, "session", "sessions"),
                                              (" Ask for help: %s/help" % site) if site else ""))
        demo = int(summary.get("demo_only") or 0)
        if demo > 0:
            lines.append("%d %s not sent. This test site accepts only its own demo transcripts, so sessions from "
                         "your real work are refused here." % (demo, _plural(demo, "session was", "sessions were")))
        other = int(summary.get("rejected") or 0) - refused - demo
        if other > 0:
            lines.append("%d %s refused and not sent." % (other, _plural(other, "session", "sessions")))
    stop = _stop_line(str(summary.get("stopped") or ""))
    if stop and stop not in lines:
        lines.append(stop)
    if problems_only:
        return [ln for ln in lines if ln]
    if site:
        lines.append("Manage your devices at %s/devices" % site)
    return [ln for ln in lines if ln]
PASS_FILE = "pass_started"
COALESCE_HOOKS = ("SessionStart", "Stop")
RUN_MARK = "run_unfinished.json"
REPORT_SKIPS = ("skipped_icloud", "skipped_compressed", "skipped_empty", "skipped_too_big", "quarantined")
REPORT_FAILS = {"errors": "clean_error", "failed": "send_failed", "rejected": "rejected",
                "not_accepted": "not_accepted", "demo_only": "demo_only"}
_CODE_RE = re.compile(r"^[a-z0-9_]{1,40}$")
_UUID_RE = re.compile(r"^[0-9a-fA-F]{8}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{12}$")
def _code(v: Any) -> Optional[str]:
    s = re.sub(r"[^a-z0-9_]+", "_", str(v or "").strip().lower()).strip("_")[:40]
    return s if _CODE_RE.match(s) else None
def _count(v: Any) -> int:
    return int(v) if isinstance(v, int) and not isinstance(v, bool) and 0 <= v <= 10_000_000 else 0
def run_report_body(summary: Dict[str, Any], started: float, finished: float) -> Dict[str, Any]:
    skipped = {k: _count(summary.get(k)) for k in REPORT_SKIPS if _count(summary.get(k))}
    failed = {code: _count(summary.get(k)) for k, code in REPORT_FAILS.items() if _count(summary.get(k))}
    be = _code(summary.get("batch_error"))
    if be:
        failed["batch_" + be if not be.startswith("batch") else be] = 1
    body: Dict[str, Any] = {
        "found": _count(summary.get("sessions_total")) or _count(summary.get("candidates")),
        "sent": _count(summary.get("delivered")), "stored": _count(summary.get("delivered")), "duplicates": 0,
        "skipped": skipped, "failed": failed, "stop": _code(summary.get("stopped")),
        "started_at": round(float(started), 3), "finished_at": round(float(finished), 3)}
    bid = summary.get("batch_id")
    if isinstance(bid, str) and _UUID_RE.match(bid):
        body["batch_id"] = bid
    return body
def mark_run_unfinished(ddir: str, started: float) -> None:
    try:
        write_atomic(os.path.join(ddir, RUN_MARK), _json_body({"started_at": round(float(started), 3)}))
    except OSError:
        pass
def take_unfinished_run(ddir: str) -> Optional[float]:
    path = os.path.join(ddir, RUN_MARK)
    try:
        with open(path, "rb") as fh:
            data = json.loads(fh.read(4096).decode("utf-8") or "{}")
        os.remove(path)
    except (OSError, ValueError):
        return None
    t = data.get("started_at") if isinstance(data, dict) else None
    return float(t) if isinstance(t, (int, float)) and not isinstance(t, bool) and 0 < t < 4e9 else None
def send_run_report(server: Optional[Server], body: Dict[str, Any]) -> bool:
    if server is None:
        return False
    try:
        server.run_report(body)
        return True
    except Exception as exc:
        log.info("run report not sent (%s)", type(exc).__name__)
        return False
def report_killed_run(server: Optional[Server], started: Optional[float]) -> bool:
    if started is None:
        return False
    return send_run_report(server, {"found": 0, "sent": 0, "stored": 0, "duplicates": 0, "skipped": {},
                                    "failed": {}, "stop": "killed", "started_at": round(started, 3)})
def mark_pass_started(ddir: str) -> None:
    path = os.path.join(ddir, PASS_FILE)
    try:
        with open(path, "a"):
            pass
        os.utime(path, None)
    except OSError:
        pass
def pass_started_since(ddir: str, since: float) -> bool:
    try:
        return os.path.getmtime(os.path.join(ddir, PASS_FILE)) > since
    except OSError:
        return False
def tool_hooks():
    import importlib.util
    spec = importlib.util.spec_from_file_location("hours_tool_hooks", os.path.join(HERE, "tool_hooks.py"))
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod
def stop_throttled(ddir: str) -> bool:
    path = os.path.join(ddir, "last_stop_sweep")
    try:
        if time.time() - os.path.getmtime(path) < STOP_THROTTLE_SECONDS:
            return True
    except OSError:
        pass
    try:
        with open(path, "a"):
            pass
        os.utime(path, None)
    except OSError:
        pass
    return False
def main(argv: Optional[List[str]] = None) -> int:
    args = parse_args(argv)
    if WINDOWS:
        for stream in (sys.stdout, sys.stderr):
            try:
                stream.reconfigure(errors="replace")
            except Exception:
                pass
    os.umask(0o077)
    RUNNING_TOOL[0] = args.tool
    if args.add_hooks or args.uninstall:
        th = tool_hooks()
        return th.remove_all() if args.uninstall else th.add_all(HERE)
    if args.line:
        return cmd_line(args)
    ddir = data_dir(args.data_dir, args.tool)
    setup_logging(ddir)
    start_run(ddir)
    if args.full_capture_worker:
        return full_worker(ddir, args)
    force_batch = False
    if args.line_pass:
        args.confirm = True
        force_batch = True
    if args.hook in ("SessionStart", "SessionEnd", "Stop"):
        witness_hook(ddir, args)
    if args.hook == "Stop" and args.tool not in STOP_SWEEP_TOOLS:
        return 0
    if args.hook == "Stop" and stop_throttled(ddir):
        log.info("Stop sweep skipped: the last one was under %d minutes ago", STOP_THROTTLE_SECONDS // 60)
        return 0
    if args.hook == "SessionStart" and args.tool == "claude_code" and args.pair is None and auto_pair(ddir):
        args.hook = None
        args.confirm = True
        force_batch = True
    if args.opt_in:
        opt_in(ddir)
        log.info("dev opt-in recorded")
        print("Hours AI: dev-inbox consent recorded in %s (nothing is ever sent in this mode)"
              % os.path.join(ddir, "dev_opt_in.json"))
        return 0
    if args.pair is not None:
        rc = cmd_pair(ddir, args)
        if rc or not args.yes:
            return rc
        args.confirm = True
    talk = False
    if args.confirm:
        if not confirm_device(ddir):
            _say(["Hours AI: not connected. Paste the line from the Hours AI page."],
                 {"error": "not_paired"})
            return 2
        args.once = True
        talk = not args.line_pass
        if args.detach:
            spawn_pass(ddir)
            print("Hours AI: removing passwords and keys, then sending, in the background.")
            return 0
    mode, server, reason = decide_mode(ddir, args)
    if mode is None:
        log.info("%s (%s)", reason, args.hook or "manual")
        if args.once:
            print("Hours AI: this computer is not connected (%s). Paste the line from the Hours AI page." % reason)
            print(json.dumps({"error": reason}))
        return 0
    if args.hook:
        lower_priority(10)
    trigger = args.hook or "manual"
    lock = wait_lock(ddir, 0)
    waited = False
    if lock is None and (args.hook or talk or args.line_pass):
        log.info("another collector is running; waiting for it")
        waited = True
        lock = wait_lock(ddir, LOCK_WAIT_SECONDS)
    if lock is None:
        log.info("another collector is running; skipped")
        if args.once:
            print(json.dumps({"error": "another collector run is in progress"}))
        return 0
    if waited and args.hook in COALESCE_HOOKS and pass_started_since(ddir, _RUN["started"]):
        log.info("%s %s skipped: a pass that started after it already ran", args.tool, args.hook)
        release_lock(lock)
        return 0
    mark_pass_started(ddir)
    try:
        t0 = time.time()
        report_killed_run(server, take_unfinished_run(ddir))
        mark_run_unfinished(ddir, t0)
        summary = run_once(ddir, args, trigger, server, force_batch=force_batch)
        summary["seconds"] = round(time.time() - t0, 2)
        log.info("run %s: %s", trigger, json.dumps(summary, sort_keys=True))
        if send_run_report(server, run_report_body(summary, t0, time.time())) or server is None:
            take_unfinished_run(ddir)
        if talk:
            for line in _report(summary, server.origin if server else None):
                print(line)
        elif args.line_pass and args.line_tty:
            tell_tty(args.line_tty, _report(summary, server.origin if server else None, problems_only=True))
        if args.once:
            print(json.dumps(summary, sort_keys=True))
    finally:
        release_lock(lock)
    return 0
if __name__ == "__main__":
    _hook = "--hook" in sys.argv
    try:
        _rc = main()
    except Exception:
        _rc = 1
        try:
            log_exc("collector")
        except Exception:
            pass
    sys.exit(0 if _hook else _rc)
