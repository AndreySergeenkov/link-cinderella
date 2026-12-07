# macOS packaging

The package installs both CPU architectures in `/Applications/Link Cinderella`. It targets macOS 14 and later. The installed command selects the runtime for the current processor. The connection commands run as the signed-in user and register the bundled MCP server with the available Codex or Claude Code CLI.

## Build and verify

Use Python 3.12 or later with pip, `bsdtar` with XAR and cpio support, and `mkbom`. On Linux or in WSL, use libarchive's `bsdtar` and [bomutils](https://github.com/hogliux/bomutils). Run from the project root.

```sh
python3 macos/build.py
```

The package is written to `dist/Link-Cinderella-<version>-macOS.pkg`. Bundled Python distributions are downloaded from [Python Build Standalone](https://github.com/astral-sh/python-build-standalone) and checked against pinned SHA-256 digests.

The **macOS installer** GitHub Actions workflow builds the package once, installs that file on Apple Silicon and Intel runners, tests JavaScript rendering, and checks that the installed MCP server publishes all three report files with the expected editorial findings.

The build produces an unsigned test package. For public distribution, use a Developer ID Installer identity and follow [Apple's signing and notarization instructions](https://developer.apple.com/documentation/xcode/packaging-mac-software-for-distribution).
