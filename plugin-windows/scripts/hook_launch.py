import json
import os
import re
import subprocess
import sys
WINDOWS = os.name == "nt"
DETACHED_PROCESS = 0x00000008
CREATE_NEW_PROCESS_GROUP = 0x00000200
CREATE_BREAKAWAY_FROM_JOB = 0x01000000
_SID_RE = re.compile(r"^[A-Za-z0-9_-]{1,80}$")
TOOLS = ("claude_code", "codex", "gemini_cli", "antigravity", "copilot_cli", "cursor")
JSON_OUTPUT = ("gemini_cli", "antigravity")
EVENTS = {"sessionstart": "SessionStart", "sessionend": "SessionEnd", "stop": "Stop", "agentstop": "Stop",
          "afteragent": "Stop"}
def _first(payload, *keys):
    for k in keys:
        v = payload.get(k)
        if isinstance(v, str) and v:
            return v
    return ""
def _key(v):
    if not isinstance(v, str) or not re.match(r"^[0-9][0-9A-Za-z.+_-]{0,39}$", v):
        return ()
    return tuple(int(x) if x.isdigit() else 0 for x in re.split(r"[.+_-]", v))
def update_message(data_dir=None, manifest=None):
    data_dir = data_dir or os.environ.get("CLAUDE_PLUGIN_DATA") or ""
    manifest = manifest or os.path.join(os.path.dirname(os.path.dirname(os.path.realpath(__file__))),
                                        ".claude-plugin", "plugin.json")
    if not data_dir or "${" in data_dir:
        return None
    try:
        with open(os.path.join(data_dir, "update_notice.json"), "r") as fh:
            note = json.load(fh)
        with open(manifest, "r") as fh:
            have = json.load(fh).get("version")
    except Exception:
        return None
    latest, cmd = note.get("latest"), note.get("command")
    if not _key(latest) or not _key(have) or _key(latest) <= _key(have) or not isinstance(cmd, str):
        return None
    if not re.match(r"^[a-z0-9 @&;._-]{1,120}$", cmd):
        return None
    return "Hours AI plugin %s is out (you have %s). Update: %s" % (latest, have, cmd)
def main(argv):
    tool = "claude_code"
    if len(argv) >= 2 and argv[0] == "--tool":
        tool = argv[1] if argv[1] in TOOLS else "claude_code"
        argv = argv[2:]
    event = EVENTS.get((argv[0] if argv else "").lower(), "unknown")
    payload = {}
    try:
        raw = sys.stdin.read(1_000_000)
        payload = json.loads(raw) if raw.strip() else {}
        if not isinstance(payload, dict):
            payload = {}
    except Exception:
        payload = {}
    sid = _first(payload, "session_id", "sessionId", "conversationId", "conversation_id")
    tpath = _first(payload, "transcript_path", "transcriptPath")
    detail = _first(payload, "reason", "source", "terminationReason", "stopReason").lower()
    collector = os.path.join(os.path.dirname(os.path.realpath(__file__)), "hours_collect.py")
    cmd = [background_python(), "-I", "-B", collector, "--hook", event, "--tool", tool]
    if _SID_RE.match(sid):
        cmd += ["--hook-session", sid]
    if tpath.endswith(".jsonl") and os.path.isabs(tpath) and "\n" not in tpath:
        cmd += ["--hook-transcript", tpath]
    if re.match(r"^[a-z_]{1,40}$", detail):
        cmd += ["--hook-detail", detail]
    detach(cmd)
    return tool
def background_python():
    exe = sys.executable or "/usr/bin/python3"
    if WINDOWS and os.path.basename(exe).lower() == "python.exe":
        w = os.path.join(os.path.dirname(exe), "pythonw.exe")
        if os.path.isfile(w):
            return w
    return exe
def detach(cmd):
    kw = {"stdin": subprocess.DEVNULL, "stdout": subprocess.DEVNULL, "stderr": subprocess.DEVNULL, "close_fds": True,
          "cwd": os.path.expanduser("~")}
    if not WINDOWS:
        return subprocess.Popen(cmd, start_new_session=True, **kw)
    flags = DETACHED_PROCESS | CREATE_NEW_PROCESS_GROUP
    try:
        return subprocess.Popen(cmd, creationflags=flags | CREATE_BREAKAWAY_FROM_JOB, **kw)
    except OSError:
        return subprocess.Popen(cmd, creationflags=flags, **kw)
if __name__ == "__main__":
    _tool = "claude_code"
    _args = sys.argv[1:]
    if len(_args) >= 2 and _args[0] == "--tool" and _args[1] in TOOLS:
        _tool = _args[1]
    _event = ""
    try:
        _event = EVENTS.get(([a for a in _args if a != "--tool" and a not in TOOLS] or [""])[0].lower(), "")
        main(_args)
    except Exception:
        pass
    if _tool == "claude_code" and _event == "SessionStart":
        try:
            _msg = update_message()
            if _msg:
                sys.stdout.write(json.dumps({"systemMessage": _msg}) + "\n")
                sys.stdout.flush()
        except Exception:
            pass
    if _tool in JSON_OUTPUT:
        try:
            sys.stdout.write("{}\n")
            sys.stdout.flush()
        except Exception:
            pass
    sys.exit(0)
