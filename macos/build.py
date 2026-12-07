"""Build one macOS Installer package on macOS or a Linux host (including WSL)."""

import argparse
import hashlib
import math
import os
import shutil
import stat
import subprocess
import sys
import tarfile
import tomllib
import xml.etree.ElementTree as ET
from pathlib import Path
from tempfile import TemporaryDirectory
from urllib.request import urlopen


PROJECT = Path(__file__).resolve().parents[1]
SOURCES = PROJECT / "macos"
IDENTIFIER = "com.sergeenkov.link-cinderella"
INSTALL_LOCATION = "/Applications/Link Cinderella"
MIN_MACOS = "14.0"
PYTHON_VERSION = "3.13.18"
PYTHON_RELEASE = "20261201"
RUNTIMES = {
    "arm64": ("aarch64", "268742d897c489ab565f7d6d00079ddf27cf5960abae4901dfb9abe51a774474"),
    "x86_64": ("x86_64", "da5273ffab2c8ea9dcade58c3f9fbf9df8cc43c7838b7d1e65b0a00b8c2e4e06"),
}


def sha256(path):
    with path.open("rb") as file:
        return hashlib.file_digest(file, "sha256").hexdigest()


def python_archive(cache, target, digest):
    name = f"cpython-{PYTHON_VERSION}+{PYTHON_RELEASE}-{target}-apple-darwin-install_only_stripped.tar.gz"
    path = cache / name
    if path.is_file() and sha256(path) == digest:
        return path
    url = f"https://github.com/astral-sh/python-build-standalone/releases/download/{PYTHON_RELEASE}/{name}"
    partial = path.with_suffix(".part")
    with urlopen(url, timeout=60) as response, partial.open("wb") as file:
        shutil.copyfileobj(response, file)
    if sha256(partial) != digest:
        raise ValueError(f"Python runtime checksum mismatch: {url}")
    partial.replace(path)
    return path


def pip(*args):
    subprocess.run([sys.executable, "-m", "pip", "--disable-pip-version-check", *args], cwd=PROJECT, check=True)


def stage_runtime(path, stage, cache, arch, wheel):
    target, digest = RUNTIMES[arch]
    with tarfile.open(python_archive(cache, target, digest)) as archive:
        archive.extractall(stage, filter="data")
    (stage / "python").rename(path)
    # Install wheels for the target Mac. The bundled interpreter can run in place
    # after installation, so pip's build-host-specific scripts stay out of site-packages.
    version = ".".join(PYTHON_VERSION.split(".")[:2])
    version_tag = version.replace(".", "")
    site_packages = path / "lib" / f"python{version}" / "site-packages"
    dependencies = stage / "dependencies"
    platform = f"macosx_{MIN_MACOS.replace('.', '_')}_{arch}"
    pip("install", "--quiet", "--only-binary=:all:", "--no-compile", "--ignore-installed",
        "--no-warn-conflicts", "--target", str(dependencies),
        "--platform", platform, "--python-version", version, "--implementation", "cp", "--abi", f"cp{version_tag}",
        str(wheel) + "[browser,mcp]")
    project_metadata, = dependencies.glob("link_cinderella-*.dist-info")
    (project_metadata / "direct_url.json").unlink(missing_ok=True)
    for entry in dependencies.iterdir():
        if entry.name != "bin":
            shutil.move(entry, site_packages / entry.name)
    shutil.rmtree(dependencies)
    assert (path / "bin/python3").is_file() and (site_packages / "link_cinderella").is_dir()
    assert (site_packages / "playwright/driver/node").stat().st_mode & 0o111


def write_xml(xml, path):
    ET.indent(xml)
    ET.ElementTree(xml).write(path, encoding="UTF-8", xml_declaration=True)


def make_bom(payload, entries, component):
    # Pass a file list to mkbom. The Linux implementation's directory walk
    # omits dotfiles, including tldextract's bundled public suffix list.
    records = [(p, p.lstat()) for p in entries]
    regular = [p for p, status in records if stat.S_ISREG(status.st_mode)]
    checksums = {}
    for start in range(0, len(regular), 200):
        batch = regular[start:start+200]
        result = subprocess.check_output(["cksum", *batch], text=True)
        checksums.update(zip(batch, (line.split()[0] for line in result.splitlines()), strict=True))
    file_list = component.parent.parent / "bom-files.txt"
    with file_list.open("w", encoding="utf-8") as file:
        for path, status in records:
            relative = "." if path == payload else "./" + path.relative_to(payload).as_posix()
            fields = [relative, f"{status.st_mode:o}", "0/80", str(int(status.st_mtime))]
            if stat.S_ISLNK(status.st_mode):
                target = os.readlink(path)
                checksum = subprocess.check_output(["cksum"], input=os.fsencode(target)).split()[0].decode("ascii")
                fields.extend((str(status.st_size), checksum, target))
            elif stat.S_ISREG(status.st_mode):
                fields.extend((str(status.st_size), checksums[path]))
            file.write("\t".join(fields) + "\n")
    subprocess.run(["mkbom", "-i", str(file_list), str(component / "Bom")], check=True)


def make_package(payload, flat, output, version):
    component = flat / "base.pkg"
    component.mkdir(parents=True)
    entries = [payload, *payload.rglob("*")]
    kilobytes = math.ceil(sum(p.lstat().st_size for p in entries) / 1024)
    info = ET.Element("pkg-info", {"format-version": "2", "identifier": IDENTIFIER, "version": version,
                                   "install-location": INSTALL_LOCATION, "auth": "root"})
    ET.SubElement(info, "payload", installKBytes=str(kilobytes), numberOfFiles=str(len(entries)))
    write_xml(info, component / "PackageInfo")
    make_bom(payload, entries, component)
    subprocess.run(["bsdtar", "-czf", str(component / "Payload"), "--format", "odc", "--no-xattrs",
                    "--uid", "0", "--gid", "80", "-C", str(payload), "."], check=True)

    distribution = ET.Element("installer-gui-script", minSpecVersion="2")
    ET.SubElement(distribution, "title").text = "Link Cinderella"
    ET.SubElement(distribution, "options", {"customize": "never", "hostArchitectures": "arm64,x86_64"})
    ET.SubElement(distribution, "domains", enable_anywhere="false", enable_currentUserHome="false",
                  enable_localSystem="true")
    check = ET.SubElement(distribution, "volume-check")
    versions = ET.SubElement(check, "allowed-os-versions")
    ET.SubElement(versions, "os-version", min=MIN_MACOS)
    outline = ET.SubElement(distribution, "choices-outline")
    ET.SubElement(outline, "line", choice="base")
    choice = ET.SubElement(distribution, "choice", id="base", title="Link Cinderella")
    ET.SubElement(choice, "pkg-ref", id=IDENTIFIER)
    ET.SubElement(distribution, "pkg-ref", id=IDENTIFIER, version=version).text = "#base.pkg"
    write_xml(distribution, flat / "Distribution")
    subprocess.run(["bsdtar", "-cf", str(output), "--format", "xar", "--uid", "0", "--gid", "80",
                    "-C", str(flat), "Distribution", "base.pkg"], check=True)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    modes = parser.add_mutually_exclusive_group()
    modes.add_argument("--both", action="store_true", help="build the standard and passive-journal installers")
    modes.add_argument("--journal-only", action="store_true", help="build only the passive-journal installer")
    args = parser.parse_args()
    if sys.platform == "win32" or not all(shutil.which(tool) for tool in ("mkbom", "bsdtar")):
        raise SystemExit("Build with Python 3.12+, bsdtar and mkbom on macOS or Linux (including WSL).")
    version = tomllib.loads((PROJECT / "pyproject.toml").read_text(encoding="utf-8"))["project"]["version"]
    cache = PROJECT / "build/macos"
    cache.mkdir(parents=True, exist_ok=True)
    dist = PROJECT / "dist"
    dist.mkdir(exist_ok=True)

    # WSL's Linux filesystem preserves executable modes and the Python runtime's symlinks.
    with TemporaryDirectory(prefix="link-cinderella-macos-") as temp:
        stage = Path(temp)
        payload = stage / "payload"
        payload.mkdir()
        pip("wheel", "--quiet", "--no-deps", "--wheel-dir", str(stage), ".")
        wheel, = stage.glob("link_cinderella-*.whl")
        for arch in RUNTIMES:
            stage_runtime(payload / f"runtime-{arch}", stage, cache, arch, wheel)
        for filename in ("Guide.txt", "link-cinderella", "Connect Codex.command", "Connect Claude Code.command"):
            destination = payload / filename
            data = (SOURCES / filename).read_text(encoding="utf-8")
            destination.write_text(data, encoding="utf-8", newline="\n")
            if filename != "Guide.txt":
                destination.chmod(0o755)
        shutil.copyfile(PROJECT / "LICENSE", payload / "LICENSE.txt")
        (payload / "Installation.txt").write_text(
            f"Link Cinderella {version} installed.\n"
            "Support email: andrey@sergeenkov.com\n"
            "Optional donation to support Link Cinderella: https://sergeenkov.com/support/\n", encoding="utf-8")
        major_minor = ".".join(PYTHON_VERSION.split(".")[:2])
        variants = [("off", "")] if not args.journal_only else []
        if args.both or args.journal_only:
            variants.append(("on", "-Journal"))
        for mode, suffix in variants:
            for arch in RUNTIMES:
                marker = (payload / f"runtime-{arch}" / "lib" / f"python{major_minor}" / "site-packages"
                          / "link_cinderella" / "audit-journal-mode.txt")
                marker.write_text(mode + "\n", encoding="ascii")
            final = dist / f"Link-Cinderella-{version}-macOS{suffix}.pkg"
            built = stage / final.name
            make_package(payload, stage / ("flat" + suffix), built, version)
            partial = final.with_suffix(".pkg.part")
            shutil.copyfile(built, partial)
            partial.replace(final)
            print(final, flush=True)


if __name__ == "__main__":
    main()
