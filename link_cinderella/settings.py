"""Read settings under the current name, with a fallback for earlier installations."""
import os


PROJECT_SUPPORT_URL = "https://sergeenkov.com/support/"
PROJECT_SUPPORT_EMAIL = "andrey@sergeenkov.com"
ROOT_ENV = "LINK_CINDERELLA_ROOT"
BROWSER_ENV = "LINK_CINDERELLA_BROWSER"
MAX_DESTINATIONS = 50_000
MAX_BROWSER_CHECKS = 10_000


def get_setting(name: str) -> str | None:
    legacy = name.replace("LINK_CINDERELLA_", "NEWS_LINK_AUDIT_", 1)
    return os.environ.get(name, os.environ.get(legacy))
