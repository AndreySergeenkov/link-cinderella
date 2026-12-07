# Article list for test runs

[`articles.txt`](articles.txt) contains 4,113 public article URLs from 10 publishers, assembled in November 2026 from earlier audits with link problems. It is an input list for replaying a crawl and checking coverage. Its selection favors articles with previous findings, and live pages can change.

Start with a small sample. From the repository root, run the following after installing Link Cinderella.

```text
link-cinderella scan --input benchmarks/problem_articles/articles.txt --article-scope 25 --max-articles 25 --adaptive-js --for-assistant --output runs/problem-articles
```

Use the [terminal workflow](../../docs/terminal-workflow.md) to continue collection, review the findings, and produce the reports. The report gives the findings and coverage observed in that run.

For a reproducible end-to-end check with known results, run the local fixtures in `tests/test_editor_workflow.py` with `python -m pytest -q tests/test_editor_workflow.py`.
