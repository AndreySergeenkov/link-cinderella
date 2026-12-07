from pathlib import Path
import sys
import unittest
from unittest.mock import patch

from link_cinderella import windows_launcher
from link_cinderella.cli import parser
from link_cinderella.settings import ROOT_ENV, get_setting
from link_cinderella.setup_client import MCP_NAME


class BrandingTest(unittest.TestCase):
    def test_launcher_and_registration_use_the_current_name(self):
        self.assertEqual(parser().prog, "link-cinderella")
        self.assertEqual(MCP_NAME, "link_cinderella")
        command = ["codex"]
        with (patch.object(sys, "argv", ["launcher", "register", "codex"]),
              patch.object(windows_launcher, "assistant_command", return_value=command),
              patch.object(windows_launcher, "register") as register):
            self.assertEqual(windows_launcher.main(), 0)
        register.assert_called_once_with(
            "codex", command, [sys.executable, "-B", "-m", "link_cinderella.windows_launcher", "mcp"])

    def test_current_setting_overrides_the_old_environment_name(self):
        with patch.dict("os.environ", {"NEWS_LINK_AUDIT_ROOT": "existing-audits"}, clear=True):
            self.assertEqual(get_setting(ROOT_ENV), "existing-audits")
            with patch.dict("os.environ", {ROOT_ENV: "new-audits"}):
                self.assertEqual(get_setting(ROOT_ENV), "new-audits")
            with patch.dict("os.environ", {ROOT_ENV: ""}):
                self.assertEqual(get_setting(ROOT_ENV), "")

    def test_windows_launcher_uses_the_renamed_data_directory(self):
        local_app_data = Path("local-app-data")
        with (patch.object(sys, "argv", ["launcher", "mcp"]),
              patch.dict("os.environ", {"LOCALAPPDATA": str(local_app_data)}, clear=True),
              patch.object(windows_launcher, "installed_browser", return_value=None),
              patch("link_cinderella.mcp_server.main") as serve):
            self.assertEqual(windows_launcher.main(), 0)
            self.assertEqual(Path(get_setting(ROOT_ENV)), local_app_data / "Link Cinderella" / "runs")
        serve.assert_called_once_with()
