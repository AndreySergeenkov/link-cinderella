"""Build the per-user Windows installer with bundled CPython."""
from __future__ import annotations

import argparse
import platform
import shutil
import subprocess
import sys
import tomllib
from importlib.util import cache_from_source
from pathlib import Path
from tempfile import TemporaryDirectory
from urllib.request import Request, urlopen
from zipfile import ZipFile


PROJECT = Path(__file__).resolve().parents[1]
BUILD = PROJECT / "build" / "windows-x64"
PYTHON = "3.13.17"
NSIS = "3.13"


def download(url: str, filename: str) -> Path:
    path = BUILD / filename
    if not path.is_file():
        temp = path.with_suffix(".part")
        req = Request(url, headers={"User-Agent": "Link Cinderella Windows builder"})
        with urlopen(req, timeout=60) as source, temp.open("wb") as target:
            shutil.copyfileobj(source, target)
        with ZipFile(temp) as archive:
            if archive.testzip():
                raise ValueError(f"Invalid archive: {url}")
        temp.replace(path)
    return path


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    modes = parser.add_mutually_exclusive_group()
    modes.add_argument("--both", action="store_true", help="build the standard and passive-journal installers")
    modes.add_argument("--journal-only", action="store_true", help="build only the passive-journal installer")
    args = parser.parse_args()
    if sys.platform != "win32" or platform.machine().lower() != "amd64" or sys.version_info[:2] != (3, 13):
        raise SystemExit("Building the installer requires 64-bit Python 3.13 on Windows.")
    BUILD.mkdir(parents=True, exist_ok=True)
    out = PROJECT / "dist"
    out.mkdir(exist_ok=True)
    project = tomllib.loads((PROJECT / "pyproject.toml").read_text(encoding="utf-8"))["project"]
    version = project["version"]
    requirement = f"{project['name']}[browser,mcp]=={version}"
    python_zip = download(
        f"https://www.python.org/ftp/python/{PYTHON}/python-{PYTHON}-embed-amd64.zip", "python-embed.zip"
    )
    nsis_zip = download(
        f"https://downloads.sourceforge.net/project/nsis/NSIS%203/{NSIS}/nsis-{NSIS}.zip", "nsis.zip"
    )
    compiler = BUILD / f"nsis-{NSIS}" / "makensis.exe"
    if not compiler.is_file():
        with ZipFile(nsis_zip) as archive:
            archive.extractall(BUILD)

    # Each build stages its own runtime so upgraded dependencies leave no stale files.
    with TemporaryDirectory(dir=BUILD, prefix="stage-") as temp:
        stage = Path(temp)
        runtime = stage / "runtime"
        with ZipFile(python_zip) as archive:
            archive.extractall(runtime)
        (runtime / "python313._pth").write_text(
            "python313.zip\n.\npackages\npackages\\win32\npackages\\win32\\lib\n"
            "packages\\pythonwin\npackages\\pywin32_system32\n",
            encoding="ascii",
        )
        wheelhouse = stage / "wheels"
        subprocess.run(
            [sys.executable, "-X", "utf8", "-m", "pip", "wheel", "--quiet", "--disable-pip-version-check",
             "--only-binary=:all:", "--wheel-dir", str(wheelhouse), ".[browser,mcp]"],
            cwd=PROJECT, check=True,
        )
        # Install by package name so the installer contains no direct reference to the build checkout.
        dependencies = stage / "dependencies"
        subprocess.run(
            [sys.executable, "-X", "utf8", "-m", "pip", "install", "--quiet", "--disable-pip-version-check",
             "--no-warn-conflicts", "--no-index", "--find-links", str(wheelhouse), "--no-compile",
             "--ignore-installed", "--prefix", str(dependencies), requirement],
            check=True,
        )
        # The generated Scripts launchers refer to the build machine's Python.
        (dependencies / "Lib" / "site-packages").replace(runtime / "packages")
        subprocess.run(
            [str(runtime / "python.exe"), "-B", "-c",
             "import mcp, playwright, win32api, curl_cffi, pypdf, openpyxl, selectolax.lexbor, link_cinderella.windows_launcher, link_cinderella.destination_evidence; "
             "from importlib.metadata import distribution; "
             "from link_cinderella.domain_change import site_domain; "
             "assert distribution('link-cinderella').read_text('direct_url.json') is None; "
             "assert site_domain('https://news.example.co.uk/') == 'example.co.uk'"],
            cwd=stage, check=True,
        )
        marker = runtime / "packages" / "link_cinderella" / "audit-journal-mode.txt"
        marker.write_text("off\n", encoding="ascii")
        files = sorted(p for p in runtime.rglob("*") if p.is_file())
        # A Python subprocess can create bytecode after installation. Remove only
        # caches belonging to modules in this release, keeping user files intact.
        files += [Path(cache_from_source(str(p), optimization="")) for p in files if p.suffix == ".py"]
        uninstall = [f'Delete "$INSTDIR\\{p.relative_to(stage)}"' for p in files]
        parents = {parent for p in files for parent in p.parents if parent.is_relative_to(runtime)}
        uninstall.extend(f'RMDir "$INSTDIR\\{p.relative_to(stage)}"'
                         for p in sorted(parents, key=lambda p: (-len(p.parts), str(p))))
        (stage / "remove-runtime.nsh").write_text("\n".join(uninstall) + "\n", encoding="utf-8")
        variants = [("off", "")] if not args.journal_only else []
        if args.both or args.journal_only:
            variants.append(("on", "-Journal"))
        for mode, suffix in variants:
            marker.write_text(mode + "\n", encoding="ascii")
            installer = out / f"Link-Cinderella-{version}-Windows-x64{suffix}.exe"
            staged_installer = stage / installer.name
            subprocess.run(
                [str(compiler), "/V2", "/INPUTCHARSET", "UTF8", f"/DSTAGE={stage}",
                 f"/DVERSION={version}", f"/DOUTFILE={staged_installer}", str(Path(__file__).with_name("setup.nsi"))],
                check=True,
            )
            staged_installer.replace(installer)
            print(installer, flush=True)


if __name__ == "__main__":
    main()
