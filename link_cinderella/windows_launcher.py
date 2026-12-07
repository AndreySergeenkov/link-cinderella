"""Entry point used by the self-contained Windows distribution."""
from __future__ import annotations

import os
import subprocess
import sys
from pathlib import Path

from .settings import BROWSER_ENV, ROOT_ENV, get_setting
from .setup_client import assistant_command, installed_browser, register, unregister


def main() -> int:
    args = sys.argv[1:]
    if not args:
        return 2
    action, *args = args
    if action in {"register", "unregister"} and len(args) == 1 and args[0] in {"codex", "claude"}:
        client = args[0]
        try:
            command = assistant_command(client)
            launcher = [sys.executable, "-B", "-m", "link_cinderella.windows_launcher", "mcp"]
            change = register if action == "register" else unregister
            change(client, command, launcher)
        except (OSError, ValueError, subprocess.CalledProcessError) as exc:
            print(str(exc), file=sys.stderr)
            return 1
        return 0
    browser = installed_browser()
    if browser and get_setting(BROWSER_ENV) is None:
        os.environ[BROWSER_ENV] = str(browser)
    if action == "mcp" and not args:
        from .mcp_server import main as serve

        if get_setting(ROOT_ENV) is None:
            os.environ[ROOT_ENV] = str(Path(os.environ["LOCALAPPDATA"]) / "Link Cinderella" / "runs")
        serve()
        return 0
    if action == "cli":
        from .cli import main as audit

        return audit(args)
    return 2


if __name__ == "__main__":
    raise SystemExit(main())
