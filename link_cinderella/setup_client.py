"""Register the local MCP command with a supported assistant."""
from __future__ import annotations

import json
import os
import shutil
import subprocess
from pathlib import Path


MCP_NAME = "link_cinderella"


def windows_app(client: str) -> str | None:
    per_user = Path.home() / ".local" / "bin" / f"{client}.exe"
    if per_user.is_file():
        return str(per_user)
    if client != "codex":
        return None
    try:
        package = subprocess.run(
            ["powershell.exe", "-NoProfile", "-NonInteractive", "-Command",
             "[Console]::OutputEncoding = [Text.Encoding]::UTF8; "
             "(Get-AppxPackage -Name OpenAI.Codex).InstallLocation"],
            capture_output=True, encoding="utf-8", errors="replace", timeout=10,
        )
    except (OSError, subprocess.TimeoutExpired):
        return None
    for line in package.stdout.splitlines():
        location = Path(line.strip())
        if location.is_absolute():
            binary = location / "app" / "resources" / "codex.exe"
            if binary.is_file():
                return str(binary)
    return None


def assistant_command(client: str) -> list[str]:
    executable = shutil.which(client)
    if not executable and os.name == "nt":
        executable = windows_app(client)
    if not executable:
        name = "Claude Code" if client == "claude" else "Codex"
        raise ValueError(f"Could not find {name}. Install the client or add {client} to PATH.")
    if os.name == "nt" and Path(executable).suffix.lower() in {".cmd", ".bat"}:
        entrypoint = Path(executable).parent / "node_modules" / (
            "@openai/codex/bin/codex.js" if client == "codex" else "@anthropic-ai/claude-code/cli.js"
        )
        node = shutil.which("node")
        if node and entrypoint.is_file():
            return [node, str(entrypoint)]
        native = shutil.which(f"{client}.exe") or windows_app(client)
        if native:
            return [native]
        raise ValueError(f'Found "{client}" as a Windows script. Install the native CLI or Node.js.')
    return [executable]


def installed_browser() -> Path | None:
    if os.name != "nt":
        return None
    for key in ("ProgramFiles(x86)", "ProgramFiles", "LOCALAPPDATA"):
        location = os.environ.get(key)
        if not location:
            continue
        for name in ("Microsoft/Edge/Application/msedge.exe", "Google/Chrome/Application/chrome.exe"):
            path = Path(location) / name
            if path.is_file():
                return path
    # Assistant subprocesses may omit Windows' Program Files variables.
    import winreg

    apps = r"SOFTWARE\Microsoft\Windows\CurrentVersion\App Paths"
    for hive in (winreg.HKEY_CURRENT_USER, winreg.HKEY_LOCAL_MACHINE):
        for executable in ("msedge.exe", "chrome.exe"):
            try:
                registered = winreg.QueryValue(hive, f"{apps}\\{executable}")
            except OSError:
                continue
            path = Path(registered)
            if path.is_absolute() and path.is_file():
                return path
    return None


def call(command: list[str], *, capture: bool = False) -> subprocess.CompletedProcess:
    return subprocess.run(command, check=not capture, capture_output=capture, encoding="utf-8", errors="replace")


def _registered(client: str, command: list[str], launcher: list[str]) -> bool | None:
    current = call([*command, "mcp", "get", MCP_NAME, *(["--json"] if client == "codex" else [])], capture=True)
    if current.returncode:
        return None
    if client == "codex":
        transport = json.loads(current.stdout).get("transport", {})
        return [transport.get("command"), *transport.get("args", [])] == launcher
    return all(argument in current.stdout for argument in launcher)


def register(client: str, command: list[str], launcher: list[str]) -> None:
    current = _registered(client, command, launcher)
    if current is False:
        raise ValueError(f"The name {MCP_NAME} is already used by another configuration in {client}. "
                         "Free the name or use the existing configuration.")
    if current is True:
        print("The tool is already connected.", flush=True)
        return
    scope = ["--scope", "user"] if client == "claude" else []
    call([*command, "mcp", "add", *scope, MCP_NAME, "--", *launcher])


def unregister(client: str, command: list[str], launcher: list[str]) -> None:
    if _registered(client, command, launcher):
        scope = ["--scope", "user"] if client == "claude" else []
        call([*command, "mcp", "remove", *scope, MCP_NAME])
