"""Install the local auditor and register it in the chosen assistant."""
from __future__ import annotations

import argparse
import os
import subprocess
import sys
import venv
from pathlib import Path


from link_cinderella.settings import BROWSER_ENV, PROJECT_SUPPORT_URL, ROOT_ENV
from link_cinderella.setup_client import assistant_command, call, installed_browser, register


def main() -> int:
    parser = argparse.ArgumentParser(description="Install Link Cinderella")
    parser.add_argument("client", choices=("codex", "claude", "cli"))
    parser.add_argument("--directory", type=Path, default=Path.home() / ".link-cinderella",
                        help="installation and audit directory")
    args = parser.parse_args()
    if sys.version_info < (3, 11):
        parser.error("Python 3.11 or later is required.")

    try:
        command = assistant_command(args.client) if args.client != "cli" else []
        target = args.directory.expanduser().resolve()
        environment = target / "venv"
        bin_dir = environment / ("Scripts" if os.name == "nt" else "bin")
        python = bin_dir / ("python.exe" if os.name == "nt" else "python")
        if not python.is_file():
            venv.EnvBuilder(with_pip=True).create(environment)
        extras = "[browser,mcp]" if command else "[browser]"
        package = str(Path(__file__).resolve().parent) + extras
        call([str(python), "-m", "pip", "install", "--disable-pip-version-check", package])
        browser = installed_browser() if command else None
        if browser is None:
            call([str(python), "-m", "playwright", "install", "chromium"])
        if command:
            script = target / "start-mcp.py"
            script.write_text(
                "import os\nfrom link_cinderella.mcp_server import main\n"
                f"os.environ[{ROOT_ENV!r}] = {str(target / 'runs')!r}\n"
                + (f"os.environ[{BROWSER_ENV!r}] = {str(browser)!r}\n" if browser else "")
                + "main()\n", encoding="utf-8",
            )
            register(args.client, command, [str(python), str(script)])
        binary = bin_dir / ("link-cinderella.exe" if os.name == "nt" else "link-cinderella")
        print("Link Cinderella is installed. Send your article URLs in this chat.")
        if command:
            print("If the MCP tools are unavailable here, use the local command.")
        print(f"Command: {binary}")
        print(f"Optional donation to support Link Cinderella: {PROJECT_SUPPORT_URL}")
        return 0
    except (OSError, ValueError, subprocess.CalledProcessError) as exc:
        print(f"Installation failed: {exc}", file=sys.stderr)
        return 1


if __name__ == "__main__":
    raise SystemExit(main())
