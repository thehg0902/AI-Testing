"""brain.py — v1 brain shim: Claude tool-use loop with STRUCTURAL tool allowlists.

The v2-critical property (spec T6.1 / §8.9): a Brain is constructed with
`allowed_tools`; tools outside that list are never sent to the API in the
tools parameter and cannot be dispatched — a guest session physically has no
file/system tools to jailbreak into.

Destructive tools are never executed directly: dispatch calls the injected
`confirm_destructive` callback (main.py wires this to the liveness challenge,
spec T7); tests inject a fake.
"""

import json
from datetime import datetime
from pathlib import Path

ROOT = Path(__file__).resolve().parent
SANDBOX = ROOT / "sandbox"          # v1 rule: file tools operate here only

FULL_TOOLSET = ["get_current_datetime", "list_sandbox", "read_sandbox_file",
                "write_sandbox_file", "delete_sandbox_file", "web_fetch"]
GUEST_TOOLSET = ["web_fetch"]        # Q&A only (spec §4.4); web_search via fetch
DESTRUCTIVE = {"delete_sandbox_file"}

_SCHEMAS = {
    "get_current_datetime": ("Current local date and time.", {}),
    "list_sandbox": ("List files in the sandbox working directory.", {}),
    "read_sandbox_file": ("Read a text file from the sandbox.",
                          {"name": {"type": "string"}}),
    "write_sandbox_file": ("Write a text file into the sandbox.",
                           {"name": {"type": "string"}, "content": {"type": "string"}}),
    "delete_sandbox_file": ("Delete a file from the sandbox. DESTRUCTIVE.",
                            {"name": {"type": "string"}}),
    "web_fetch": ("Fetch a URL and return readable text (truncated).",
                  {"url": {"type": "string"}}),
}


def _sandbox_path(name: str) -> Path:
    p = (SANDBOX / name).resolve()
    if not str(p).startswith(str(SANDBOX.resolve())):
        raise ValueError("path escapes sandbox")
    return p


def _execute(name: str, args: dict) -> str:
    SANDBOX.mkdir(exist_ok=True)
    if name == "get_current_datetime":
        return datetime.now().astimezone().isoformat()
    if name == "list_sandbox":
        return json.dumps(sorted(p.name for p in SANDBOX.iterdir()))
    if name == "read_sandbox_file":
        return _sandbox_path(args["name"]).read_text()[:20000]
    if name == "write_sandbox_file":
        _sandbox_path(args["name"]).write_text(args["content"])
        return "written"
    if name == "delete_sandbox_file":
        _sandbox_path(args["name"]).unlink()
        return "deleted"
    if name == "web_fetch":
        import httpx
        r = httpx.get(args["url"], follow_redirects=True, timeout=15)
        return r.text[:20000]
    raise KeyError(name)


class Brain:
    def __init__(self, cfg: dict, allowed_tools: list | None = None,
                 mcp_servers: list | None = None, confirm_destructive=None,
                 system_extra: str = ""):
        self.cfg = cfg
        self.allowed_tools = FULL_TOOLSET if allowed_tools is None else list(allowed_tools)
        self.mcp_servers = mcp_servers or []       # guest: empty (spec T6.1)
        self.confirm_destructive = confirm_destructive or (lambda tool, args: False)
        self.history: list = []
        persona = (ROOT / "CLAUDE.md")
        self.system = (persona.read_text() if persona.exists() else
                       "You are Jarvis, Tim's assistant.") + system_extra

    def tool_schemas(self) -> list:
        return [{"name": n, "description": _SCHEMAS[n][0],
                 "input_schema": {"type": "object", "properties": _SCHEMAS[n][1],
                                  "required": list(_SCHEMAS[n][1])}}
                for n in self.allowed_tools]

    def dispatch(self, name: str, args: dict) -> str:
        """Structural gate: unknown-to-this-session tools cannot run at all."""
        if name not in self.allowed_tools:
            return json.dumps({"error": "tool not available in this session"})
        if name in DESTRUCTIVE and not self.confirm_destructive(name, args):
            return json.dumps({"error": "cancelled: confirmation failed or declined"})
        try:
            return _execute(name, args)
        except Exception as e:  # tool errors go back to the model, never crash
            return json.dumps({"error": f"{type(e).__name__}: {e}"})

    def respond(self, user_text: str) -> str:
        """Claude tool-use loop (lazy client; capped iterations)."""
        import anthropic
        client = anthropic.Anthropic()
        self.history.append({"role": "user", "content": user_text})
        for _ in range(15):
            resp = client.messages.create(
                model=self.cfg["brain"]["model"],
                max_tokens=self.cfg["brain"]["max_tokens"],
                system=self.system,
                tools=self.tool_schemas(),
                messages=self.history)
            self.history.append({"role": "assistant", "content": resp.content})
            if resp.stop_reason != "tool_use":
                return "".join(b.text for b in resp.content if b.type == "text")
            results = [{"type": "tool_result", "tool_use_id": b.id,
                        "content": self.dispatch(b.name, b.input)}
                       for b in resp.content if b.type == "tool_use"]
            self.history.append({"role": "user", "content": results})
        return "I hit my tool budget on that one, sir."
