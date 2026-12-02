from __future__ import annotations
from typing import Any, Dict, Optional
NAMES: Dict[str, str] = {
    "t3_code": "T3 Code",
    "claude_desktop": "Claude desktop app",
    "codex_desktop": "Codex desktop app",
    "vscode": "VS Code",
    "jetbrains": "JetBrains",
    "cli": "CLI",
    "sdk": "SDK",
    "github_action": "GitHub Action",
    "web": "Claude on the web",
    "mcp": "MCP",
    "telegram": "Telegram",
    "discord": "Discord",
    "slack": "Slack",
    "whatsapp": "WhatsApp",
    "signal": "Signal",
    "email": "Email",
}
T3 = "t3_code"
def _norm(raw: Any) -> str:
    return str(raw or "").strip().lower().replace("_", "-").replace(" ", "-")
def from_claude_code(raw: Any) -> Optional[str]:
    v = _norm(raw)
    if not v:
        return None
    if "t3" in v:
        return T3
    if v in ("claude-desktop", "local-agent", "desktop"):
        return "claude_desktop"
    if "vscode" in v:
        return "vscode"
    if "jetbrains" in v or "intellij" in v:
        return "jetbrains"
    if v in ("cli", "sdk-cli"):
        return "cli"
    if v.startswith("sdk"):
        return "sdk"
    if v in ("github-action", "claude-code-github-action"):
        return "github_action"
    if v in ("remote", "web"):
        return "web"
    if v == "mcp":
        return "mcp"
    return None
def from_codex(originator: Any, entry_source: Any = None) -> Optional[str]:
    v = _norm(originator)
    if v:
        if "t3" in v:
            return T3
        if v == "codex-desktop":
            return "codex_desktop"
        if "vscode" in v:
            return "vscode"
        if v in ("codex-cli-rs", "codex-tui", "codex-exec", "codex-cli"):
            return "cli"
    es = _norm(entry_source)
    if es in ("cli", "exec"):
        return "cli"
    if es == "vscode":
        return "vscode"
    return None
def from_client(raw: Any) -> Optional[str]:
    v = _norm(raw)
    if "t3" in v and v:
        return T3
    if v in ("vscode", "vscode-insiders", "cursor"):
        return "vscode" if v != "cursor" else None
    if v in ("cli", "terminal"):
        return "cli"
    return v if v in ("telegram", "discord", "slack", "whatsapp", "signal", "email") else None
def of(source: Optional[str], metadata: Optional[Dict[str, Any]]) -> Optional[str]:
    md = metadata or {}
    if source == "claude_code":
        return from_claude_code(md.get("entrypoint"))
    if source == "codex":
        return from_codex(md.get("originator"), md.get("entry_source"))
    if source in ("cline", "roo_code"):
        return from_client(md.get("client"))
    if source == "hermes":
        return from_client(md.get("origin"))
    return None
def name(key: Optional[str]) -> Optional[str]:
    return NAMES.get(key or "")
