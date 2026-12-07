"""Use the Python runtime and tools installed by the macOS package."""

import os
import subprocess
import sys
from pathlib import Path

from .settings import BROWSER_ENV, ROOT_ENV, get_setting
from .setup_client import assistant_command, register


def main(argv=None):
    args = sys.argv[1:] if argv is None else argv
    if args and args[0] == "connect":
        if len(args) != 2 or args[1] not in {"codex", "claude"}:
            print("Use: link-cinderella connect codex|claude", file=sys.stderr)
            return 2
        # Finder starts .command files with a limited PATH. Keep existing CLI
        # locations first, and look in common user and Homebrew install paths too.
        extra_paths = (Path.home() / ".local/bin", "/opt/homebrew/bin", "/usr/local/bin")
        os.environ["PATH"] = os.pathsep.join([os.environ.get("PATH") or os.defpath, *map(str, extra_paths)])
        launcher = [sys.executable, "-I", "-B", "-m", "link_cinderella.macos_launcher", "mcp"]
        try:
            register(args[1], assistant_command(args[1]), launcher)
        except (OSError, ValueError, subprocess.CalledProcessError) as exc:
            print(str(exc), file=sys.stderr)
            return 1
        from .workflow import installation_confirmation
        print(installation_confirmation()["installation_markdown"])
        print("Link Cinderella is connected. Give your assistant the article URLs.")
        return 0
    if args == ["install-browser"]:
        return subprocess.call([sys.executable, "-I", "-B", "-m", "playwright", "install", "chromium"])
    if get_setting(BROWSER_ENV) is None:
        for folder in (Path("/Applications"), Path.home() / "Applications"):
            for name in ("Google Chrome", "Microsoft Edge"):
                executable = folder / f"{name}.app/Contents/MacOS/{name}"
                if executable.is_file():
                    os.environ[BROWSER_ENV] = str(executable)
                    break
            if get_setting(BROWSER_ENV):
                break
    if args == ["mcp"]:
        from .mcp_server import main as serve

        if get_setting(ROOT_ENV) is None:
            user_runs = Path.home() / "Library/Application Support/Link Cinderella/runs"
            os.environ[ROOT_ENV] = str(user_runs)
        serve()
        return 0

    from .cli import main as audit

    return audit(args)


if __name__ == "__main__":
    raise SystemExit(main())
