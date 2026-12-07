"""Verify the installed Mac runtime and publish a report via its MCP server."""

import asyncio
import csv
import json
import os
import platform
import subprocess
import sys
from pathlib import Path
from tempfile import TemporaryDirectory

from mcp import ClientSession, StdioServerParameters
from mcp.client.stdio import stdio_client

from link_cinderella.browser import BrowserRenderer
from link_cinderella.net import Response
from link_cinderella.run import Options, run
from link_cinderella.workflow import advance_audit


ARTICLE = "https://news.example/article"
REPLACED = "https://events.example/conference"
LOST = "https://institute.example/figures"
AUDIT_ID = "audit-20261203-100000-00000001"


class FixturePages:
    def fetch(self, url, limit=2_000_000):
        body = {
            ARTICLE: f'<article><p>Read the <a href="{REPLACED}">city climate conference programme</a>'
                     f' and the <a href="{LOST}">2024 flooding figures</a>.</p></article>',
            REPLACED: "<main><h1>Sunny Coast Hotel</h1><p>Book a room.</p></main>",
            LOST: "<main><h1>Flooding figures for 2025</h1><p>Figures for last year.</p></main>",
        }[url]
        return Response(url, url, 200, "text/html", body.encode())


async def check_mcp(launcher, temp):
    root = temp / "runs"
    audit = root / AUDIT_ID
    run(audit, Options(urls=[ARTICLE], capture_for_review=True, assistant_search=False, managed_workflow=True,
                       guided_review=True, require_review_receipts=True, staged_workflow=True,
                       max_recovery_requests=0), fetcher=FixturePages())
    advance_audit(audit)
    params = StdioServerParameters(command=str(launcher), args=["mcp"], cwd=str(temp),
                                    env={"LINK_CINDERELLA_ROOT": str(root)})
    async with stdio_client(params) as (read, write), ClientSession(read, write) as session:
        initialized = await session.initialize()
        assert "clean up links" in initialized.instructions

        async def call(name, **args):
            result = await session.call_tool(name, {"run_id": AUDIT_ID, **args})
            assert not result.isError, result.content
            return result.structuredContent or json.loads(result.content[0].text)

        first = await call("audit_status")
        assert first["pass_number"] == 1 and len(first["report_files"]) == 4
        assert first["continuation_available"] and first["review_remaining"] == 2, first
        previous = Path(first["summary_path"])
        original = previous.read_bytes()
        automatic = await call("audit_resume", automatic=True, background=False)
        assert automatic["pass_number"] == 1 and automatic["continuation_requires_operator_request"], automatic
        assert automatic["report_files"] == first["report_files"]
        continued = await call("audit_resume", background=False)
        batch = continued["next_batch"]
        verdicts = []
        for item in batch["items"]:
            url = item["href"]
            state = "replaced" if url == REPLACED else "citation_lost"
            explanation = ("The conference programme was replaced by a hotel booking page." if url == REPLACED
                           else "The page contains 2025 figures. The article cites 2024 figures.")
            verdicts.append({
                "id": item["id"], "state": state, "explanation": explanation,
                "article_evidence_id": "a2", "destination_evidence_id": "d1",
            })
        report = await call("audit_review_submit", verdicts=verdicts, batch_id=batch["batch_id"])
        assert report["pass_number"] == 2 and report["report_state"] == "final", report
        assert len(report["report_files"]) == 5 and previous.read_bytes() == original
        markdown = Path(report["summary_path"]).read_text(encoding="utf-8")
        assert "1 replacement" in markdown and "1 lost citation" in markdown
        for item in report["report_files"]:
            if item["role"] not in {"fixes", "full", "new_fixes"}:
                continue
            with Path(item["path"]).open(encoding="utf-8-sig", newline="") as file:
                results = {row["url"]: row["conclusion"] for row in csv.DictReader(file)}
            assert results == {REPLACED: "Replacement", LOST: "Cited material lost"}, results


def main():
    launcher = Path(sys.argv[1])
    assert Path(sys.executable).is_relative_to(launcher.parent / f"runtime-{platform.machine()}")
    assert "clean up links" in " ".join(subprocess.check_output([launcher, "--help"], text=True).split())
    if os.environ.get("CHECK_PACKAGED_BROWSER") == "1":
        html = b'<title>Before</title><script>document.title = "JavaScript checked"</script>'
        with BrowserRenderer() as browser:
            result = browser.render(Response(ARTICLE, ARTICLE, 200, "text/html", html))
        assert result.title == "JavaScript checked", result
    with TemporaryDirectory() as temp:
        asyncio.run(check_mcp(launcher, Path(temp)))


if __name__ == "__main__":
    main()
