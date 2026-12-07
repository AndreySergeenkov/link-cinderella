"""Render the published audit as a local page or an MCP Apps view."""
from __future__ import annotations

from html import escape

from .artifacts import AUDITED_ARTICLES_TXT, FIXES_REPORT_CSV, NEW_FIXES_CSV, REPORT_FILES
from .settings import PROJECT_SUPPORT_EMAIL, PROJECT_SUPPORT_URL


CARD_URI = "ui://link-cinderella/report.html"
CARD_MEDIA_TYPE = "text/html;profile=mcp-app"

_FILES = (
    ("fixes", FIXES_REPORT_CSV, "Main (short)", "Основной (короткий)", "CSV"),
    ("full", REPORT_FILES[1], "Supplementary (extended)", "Дополнительный (расширенный)", "CSV"),
    ("summary", REPORT_FILES[2], "Audit summary", "Сводка проверки", "MD"),
    ("articles", AUDITED_ARTICLES_TXT, "Article list", "Список статей", "TXT"),
)
_NEW_FIXES = ("new_fixes", NEW_FIXES_CSV, "New fixes from this pass", "Новые исправления за проход", "CSV")

_STYLE = """
  :root { color-scheme: light dark; font: 15px/1.45 system-ui, sans-serif;
    --sheet: light-dark(#fff, #202322); --text: light-dark(#202c25, #edf2ed);
    --muted: light-dark(#56665d, #b3c2b9); --line: light-dark(#dce5de, #405049);
    --accent: light-dark(#1d603d, #b1e2c0); --first: light-dark(#edf7f0, #26382e);
    --yellow: light-dark(#ffef9f, #60470d); --on-yellow: light-dark(#4e3700, #fff2bd); }
  * { box-sizing: border-box; }
  body { margin: 0; color: var(--text); padding: clamp(8px, 3vw, 22px); }
  main { max-width: 550px; margin: auto; padding: clamp(12px, 3vw, 24px);
    border: 1px solid var(--line); border-radius: 14px; background: var(--sheet); }
  header, footer { display: flex; align-items: flex-start; justify-content: space-between;
    flex-wrap: wrap; gap: 8px 16px; }
  h1 { font-size: clamp(18px, 4vw, 24px); margin: 2px 0; line-height: 1.25; }
  .brand, .caption, .meta { margin: 0; color: var(--muted); font-size: 13px; }
  .caption { display: block; }
  .meta { margin-top: 6px; }
  #lost-sources { margin: 8px 0; font-weight: 600; }
  .languages { display: flex; gap: 4px; }
  .languages button { color: var(--text); border: 1px solid var(--line); background: var(--sheet);
    border-radius: 6px; padding: 4px 8px; }
  .languages button[aria-pressed=true] { background: var(--first); }
  ul { padding: 0; margin: 16px 0; list-style: none; }
  li { border-top: 1px solid var(--line); }
  li:last-child { border-bottom: 1px solid var(--line); }
  .file { width: 100%; padding: 9px; min-height: 43px; display: flex; align-items: center;
    justify-content: space-between; gap: 8px; font: inherit; font-weight: 600; text-decoration: none;
    color: var(--text); border: none; background: transparent; text-align: left; }
  .file:hover { text-decoration: underline; }
  .file:disabled { opacity: .65; }
  .format { font-size: 12px; color: var(--muted); flex: 0 0 auto; }
  li:first-child { background: var(--first); }
  a { color: var(--accent); overflow-wrap: anywhere; }
  .donate { align-self: flex-end; background: var(--yellow); color: var(--on-yellow);
    border-radius: 7px; padding: 6px 10px; text-decoration: none; font-weight: 600; }
  .donate:hover { text-decoration: underline; }
  .heart { margin-inline-end: 4px; }
  input { width: 100%; margin-top: 6px; font: inherit; padding: 5px; }
"""

_SCRIPT = """
  const root = document.documentElement;
  const inline = root.dataset.surface === "mcp";
  const languageButtons = document.querySelectorAll("[data-lang]");
  const state = document.querySelector("#audit-state");
  const counts = document.querySelector("#audit-counts");
  const lostSources = document.querySelector("#lost-sources");
  const pathBox = document.querySelector("#file-path");
  const announcement = document.querySelector("#announcement");
  let language = "en";
  let loaded = !inline;
  let interim = state.dataset.interim === "true";
  let passNumber = Number(state.dataset.pass);
  let articles = Number(counts.dataset.articles);
  let links = Number(counts.dataset.links);
  let lost = Number(lostSources.dataset.count);

  function localize() {
    root.lang = language;
    document.querySelectorAll("[data-en]").forEach(node => {
      node.textContent = node.dataset[language];
    });
    languageButtons.forEach(button => button.setAttribute("aria-pressed", String(button.dataset.lang === language)));
    if (!loaded) return;
    state.textContent = language === "ru"
      ? (passNumber ? "Проход " + passNumber + " завершён" : interim ? "Промежуточный отчёт" : "Аудит завершён")
      : (passNumber ? "Pass " + passNumber + " complete" : interim ? "Interim report" : "Audit completed");
    const format = new Intl.NumberFormat(language);
    const plural = new Intl.PluralRules(language).select(lost);
    const linksLabel = {one: "ссылка потеряла источник", few: "ссылки потеряли источник",
                        many: "ссылок потеряли источник", other: "ссылок потеряли источник"};
    lostSources.hidden = lost === 0;
    lostSources.textContent = language === "ru"
      ? format.format(lost) + " " + linksLabel[plural]
      : "Lost sources on " + format.format(lost) + (lost === 1 ? " published link" : " published links");
    counts.textContent = language === "ru"
      ? "Статьи — " + format.format(articles) + " · Ссылки — " + format.format(links)
      : "Articles — " + format.format(articles) + " · Links — " + format.format(links);
  }
  languageButtons.forEach(button => button.addEventListener("click", () => {
    language = button.dataset.lang;
    localize();
  }));
  localize();
  if (inline && window.parent !== window) {
    function showResult(report) {
      if ((!report?.pass_report && report?.report_state !== "final") || !Array.isArray(report.report_files)) return;
      loaded = true;
      interim = report.report_state !== "final";
      passNumber = report.pass_number ?? 0;
      articles = report.summary?.articles_discovered ?? 0;
      links = report.summary?.occurrences ?? 0;
      lost = report.summary?.lost_source_urls ?? 0;
      document.querySelectorAll("button[data-role]").forEach(button => {
        const file = report.report_files.find(item => item.role === button.dataset.role);
        button.disabled = typeof file?.path !== "string";
        button.dataset.path = file?.path || "";
        if (button.dataset.role === "new_fixes") button.closest("li").hidden = !file;
      });
      localize();
    }

    function send(message) {
      window.parent.postMessage({jsonrpc: "2.0", ...message}, "*");
    }
    window.addEventListener("message", event => {
      if (event.source !== window.parent) return;
      const message = event.data;
      if (message?.id === "report-card-init" && message.result) {
        send({method: "ui/notifications/initialized"});
      }
      if (message?.method === "ui/notifications/tool-result") {
        showResult(message.params?.structuredContent);
      }
    });
    window.addEventListener("openai:set_globals", event => showResult(event.detail?.globals?.toolOutput));
    showResult(window.openai?.toolOutput);
    document.querySelectorAll("button[data-role]").forEach(button => button.addEventListener("click", async () => {
      if (!button.dataset.path) return;
      pathBox.value = button.dataset.path;
      pathBox.hidden = false;
      try {
        await navigator.clipboard.writeText(pathBox.value);
        announcement.textContent = language === "ru" ? "Путь скопирован" : "Path copied";
      } catch {
        pathBox.focus();
        pathBox.select();
      }
    }));
    document.querySelector(".donate").addEventListener("click", event => {
      event.preventDefault();
      send({id: "open-support", method: "ui/open-link", params: {url: event.currentTarget.href}});
    });
    send({id: "report-card-init", method: "ui/initialize", params: {
      appInfo: {name: "Link Cinderella", version: "1"},
      appCapabilities: {}, protocolVersion: "2026-01-26"
    }});
  }
"""


def _label(en: str, ru: str) -> str:
    return f'<span data-en="{escape(en)}" data-ru="{escape(ru)}">{escape(en)}</span>'


def render_report_card(summary: dict | None = None, *, interim: bool = False) -> str:
    inline = summary is None
    data = summary or {}
    articles = data.get("articles_discovered", 0)
    links = data.get("occurrences", 0)
    lost = data.get("lost_source_urls", 0)
    headline = f"Lost sources on {lost:,} published {'link' if lost == 1 else 'links'}" if lost else ""
    hidden_headline = "" if lost else " hidden"
    pass_number = data.get("pass_number", 0)
    state = "" if inline else f"Pass {pass_number} complete" if pass_number else "Interim report" if interim else "Audit completed"
    metrics = "" if inline else f"Articles — {articles:,} · Links — {links:,}"
    rows = []
    files = (_FILES[:1] + (_NEW_FIXES,) + _FILES[1:] if inline or pass_number > 1 else _FILES)
    for role, name, en, ru, kind in files:
        label = f'{_label(en, ru)}<span class="format">{kind}</span>'
        if inline:
            action = f'<button type="button" class="file" data-role="{role}" disabled>{label}</button>'
        else:
            action = f'<a class="file" href="{name}">{label}</a>'
        hidden = " hidden" if inline and role == "new_fixes" else ""
        rows.append(f"<li{hidden}>{action}</li>")
    return f"""<!doctype html>
<html lang="en" data-surface="{'mcp' if inline else 'local'}">
<head><meta charset="utf-8"><meta name="viewport" content="width=device-width, initial-scale=1">
<title>Link Cinderella</title><style>{_STYLE}</style></head>
<body><main>
  <header><div><p class="brand">Link Cinderella</p><h1>{_label("Link audit report", "Отчёт проверки ссылок")}</h1>
    <p id="audit-state" class="meta" data-interim="{str(interim).lower()}" data-pass="{pass_number}">{state}</p>
    <p id="lost-sources" data-count="{lost}"{hidden_headline}>{headline}</p>
    <p id="audit-counts" class="meta" data-articles="{articles}" data-links="{links}">{metrics}</p></div>
    <div class="languages" role="group" aria-label="Language">
      <button type="button" data-lang="en" aria-pressed="true" aria-label="English">EN</button>
      <button type="button" data-lang="ru" aria-pressed="false" aria-label="Русский">RU</button>
    </div></header>
  <ul>{''.join(rows)}</ul>
  <footer>
    <div><span class="caption">{_label("Contact", "Контакт")}</span>
      <a href="mailto:{PROJECT_SUPPORT_EMAIL}">{PROJECT_SUPPORT_EMAIL}</a></div>
    <a class="donate" href="{PROJECT_SUPPORT_URL}" target="_blank" rel="noopener noreferrer">
      <span class="heart" aria-hidden="true">♥</span>{_label("Support the project", "Поддержите проект")}</a>
  </footer>
  <input id="file-path" aria-label="Report file path" readonly hidden>
  <span id="announcement" class="meta" aria-live="polite"></span>
</main><script>{_SCRIPT}</script></body></html>
"""
