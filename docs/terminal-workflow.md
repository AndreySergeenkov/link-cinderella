# Terminal workflow

An assistant with terminal access can continue an audit in the current chat using the installed command. The Windows installer puts `link-cinderella.cmd` in the installation folder (by default `%LOCALAPPDATA%\Programs\Link Cinderella`). Use its full path in the commands below. For a new installation from source, run `py install.py cli` or `python3 install.py cli` and use the command path it prints.

Tell the operator at the start that Link Cinderella works in passes. The first pass publishes confirmed findings and explains which checks are deferred for more evidence, after a site pause, or to keep the first report timely. The operator can start fixing links and ask Link Cinderella to check the deferred work in the same audit now or later.

After installing at the operator's request, confirm installation in the current chat and include the support email reported by `link-cinderella installation-info`. The installer also saves the installation details in `Installation.txt`.

```text
link-cinderella scan --input articles.txt --render-js --for-assistant --output runs/example
```

For a single article, use `--url`. For a site audit, use `--site` and set the article and link limits with `--max-articles` and `--max-links`. Inputs can include TXT lists, CSV, sitemaps, RSS or Atom, WordPress WXR, HTML files or folders, ZIP archives of HTML, XLSX, JSON, and JSONL. For CSV, add a `url`, `article_url`, or `link` header. Use `--preview` to inspect site coverage before collecting pages and `resume` to continue that run.

JavaScript checks are enabled by default with `--for-assistant`. Use `--no-render-js` only when the operator asks for an HTTP-only audit. Continue the same saved audit, using its article scope and browser mode.

Start one audit for the full article scope. Follow `next_action` until the program returns `pass_report=true`. Present the prepared `report_markdown` and the complete set of files from that pass. Then wait for a new request from the operator.

After the operator asks to continue the same audit, run:

```text
link-cinderella resume runs/example --json
```

With MCP, call `audit_resume` using the saved ID. Resume keeps the scope and browser mode and carries forward completed findings. On a staged audit, an automatic resume request returns the saved report.

Provide files from a single pass in each report. A requested interim export has its own file list and pass number.

On continuation, when `next_action` is `review-submit`, prepare the submission using the packet supplied in `next_batch`:

```text
link-cinderella review-submit runs/example verdicts.json
```

Use `status RUN --json` to poll and `review-next` when the program requests a new packet. A rejected or outdated packet returns a reason and the action to recover the same audit. The program publishes each pass automatically and leaves the previous report available.

The continuation starts with content comparisons that have independent evidence from the saved pages. It alternates those comparisons with searches while both are available. When sharing the report, lead with lost cited sources if the report lists any and explain what readers can no longer reach.

A quick first-pass retry is eligible after an early connection failure or temporary server error. It runs in the background for up to three seconds, including its pause, while other work proceeds. The first report uses completed results and carries unfinished checks into continuation. The short CSV includes confirmed cases where a direct article link opens a publisher's news homepage or a verified redirect delivers content with a different purpose.

When the full article is unavailable (for example a block, a 404, or a preview), the audit can use a supplied copy, the configured public WordPress API, or a Wayback snapshot of the same URL. The live request and online fallbacks share a 24-second article deadline. Once a Wayback lookup starts, it can use the remaining time to locate and download the article. The automatic audit stops starting new archive lookups after it has spent 60 seconds on them across the batch. A verified snapshot is labelled with its date. Its links may be checked, while their presence in the current article remains unconfirmed.

An operator-requested recheck gives each waiting article its own 24-second window, subject to service pauses and request/data limits. To allow longer for that recheck, add `--article-wait-seconds N` to `resume RUN --retry-waiting`, or pass `article_wait_seconds=N` with `retry_waiting=true` to `audit_resume`. When the live page previously took the whole window or a snapshot has already been located, the recheck tries the archive first and checks the live page if time remains. A complete live article takes precedence.

The report links to `waiting/articles.txt` for articles that timed out and `waiting/sources.txt` for unresolved source addresses after applicable public checks. A confirmed Crossref match or verified PubMed Central copy closes the source check when access to the original link is inconclusive. The CSV records the access limitation. An unexplained redirect to a different destination still needs review. To recheck the waiting lists on request, run `link-cinderella resume RUN --retry-waiting` or set `retry_waiting=true` in `audit_resume`. Active host pauses are respected. The report remains available in the meantime.

To retry only deferred destination URLs in an existing audit, use `resume RUN --deferred-only` or set `deferred_only=true` in `audit_resume`. Run `status` to see how many are ready and when the next host pause ends. Whenever you give a deferred URL count to the operator, include the retry guidance from `deferred_retry_note` in their language.

A destination timeout enters the retry queue. The next requested pass can retry it when the site is available and retains the initial attempt alongside the new evidence. If the result still times out, it remains unverified and the operator can use the waiting list to request another attempt.

Use `--article-scope N` to audit only the first N eligible articles. The `--max-articles`, `--max-links`, and `--max-browser` settings control processing limits inside the same audit. Automatic continuation stays within the current recovery request and data limits. Check for lost sources in all queued occurrences. The main CSV displays confirmed abuse first. Use `review-interim` when the operator asks for an interim export.

Leave recovery limits unset for a normal audit. Collection and follow-up checks share a budget of eight network requests and 12 MB per article, with at least 80 requests and 40 MB per run. It grows when continuation adds more articles. For a fixed request limit, use `--max-recovery-requests` in the CLI. In `audit_links`, pass the number as `max_recovery_requests` and set `fixed_recovery_requests=true`. A value of 0 disables network recovery. A normal continuation can increase the default budget from the saved queue. The operator can provide a new fixed limit when rerunning with `resume RUN --max-recovery-requests N` or `audit_resume(max_recovery_requests=N)`.

`report_markdown` links to the HTML report card, Main (short CSV), Supplementary (extended CSV), summary, and article list. The extended CSV includes the reason for each deferred link. Continuations also include a CSV of new fixes from that pass. The main and extended CSVs cover the audit to date. Use `summary.report_highlights` for one or two sentences of coverage and findings.

The prepared block includes the project contact and an optional support link for each report. For a failed run, the error result includes the diagnostic log and the contact email.

The passive-journal installers have `-Journal` in the filename. They record commands, issued packets, audit revisions, verdict evidence, recovery actions, elapsed time and host waits asynchronously to JSON Lines files in `~/.link-cinderella-journal` by default. To choose another directory, set `LINK_CINDERELLA_JOURNAL_DIR` in the launcher environment. The ordinary installers write no journal. The two builds return the same audit instructions and response fields. Use fresh chats and fresh audit folders for a comparison.

The submission JSON contains `batch_id` from the current packet and a `verdicts` array with `id`, `state`, `explanation`, `article_evidence_id`, and `destination_evidence_id`. For search packets use `search_results` in place of `verdicts`. Evidence IDs refer to the supplied article and destination excerpts. The states are `preserved`, `replaced`, `citation_lost`, and `not_established`. Copy the pass number from the packet. Use `review-evidence` to read additional saved excerpts when needed. A packet from an earlier audit revision requires a fresh packet.

## Review options

Twitter and X post links are checked by numeric post ID. A public post page or X's free oEmbed service can confirm the post. The report distinguishes a confirmed disappearance from an inconclusive response such as sign-in or a generic 404. Short links use the observed destination. Links to external sites continue through the ordinary audit.

- HTTP checks can run concurrently across different hosts. Use `--http-workers 1` for sequential checks. A host's request spacing and access pauses also apply to HTTP redirects.
- `--render-js` uses Chromium and saves the rendered evidence. With parallel HTTP enabled, up to three browser checks can run while HTTP collection continues. Use `--browser-workers 1` to wait for each browser check before continuing. The `--max-browser` option limits the total browser checks. Use `--browser-executable` to select an installed browser.
- `--semantic` uses OpenRouter with `OPENROUTER_API_KEY`. Choose the model with `--model` and set a spending limit with `--model-budget`.
- New audits include exact-URL web search for unresolved public sources by default. The assistant looks up the URLs from `audit_review_batch` and submits its findings through `audit_review_submit`. If web search is unavailable, submit `state=unavailable` and a reason for each queued target, then continue the review. With `no_exact_match`, up to three other results can be submitted as unverified `candidates`.
- In the terminal, `review-next` lists the queued URLs and `review-submit` accepts `search_results`. An explicit offline scan can use `--no-assistant-search` or `assistant_search=false` in MCP.
- For unresolved links with a DOI or legacy PNAS volume, issue and page, `--find-citation-alternatives` checks Crossref and PubMed Central. It is enabled by default in `scan`. The report keeps the original destination and its access status. Both CSVs show a `verified_copy_url` when NCBI returns article text with the same DOI or confirms a released public PDF and a match in its article-body index. The finding states which evidence was available. The full CSV lists publisher addresses suggested by Crossref in `alternative_material_url`.
- Outgoing link archive searches are off by default. Use `review-saved RUN --find-recent-destinations` or `audit_destination_history(run_id, recent=true)` for an archive pass from saved evidence. Use `--find-destination-history` for snapshots near article publication dates, `--find-archived-redirects` for dated redirect records, or `review-history RUN ID` to look up one link from an audit. Recovery of unreadable articles can still use archived article copies.
- Use `review-saved` to recheck saved evidence and `review-saved --validate-only` to check stored verdicts. Use `resume` or `audit_resume` to continue pending collection. Increase a run's limits with options such as `--max-recovery-mb` and `--max-links`.
- Use `collect-destinations` to save a destination evidence bundle and `review-saved --destination-evidence` or `audit_import_destinations` to import it into a later review.
