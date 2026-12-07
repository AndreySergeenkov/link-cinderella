"""Select short, original evidence fragments from the captured page."""

import re
import sqlite3
from contextlib import closing


WORD = re.compile(r"[^\W_]+")
STOP = frozenset("""about according been bitcoin could crypto from have here link more said says
that their these this those were what when where which will with would https website источник ссылка""".split())


def terms(text: str) -> list[str]:
    return list(dict.fromkeys(word for word in WORD.findall(text.casefold())
                              if (len(word) >= 4 or word.isdigit()) and word not in STOP))


def rank_blocks(blocks, focus: str, context: str, limit: int = 3):
    rows = list({(block["kind"], block["text"]): block for block in blocks}.values())
    if len(rows) <= limit:
        return rows
    preferred = terms(focus)[:8]
    words = list(dict.fromkeys([*preferred, *terms(context)[:22]]))
    if not words:
        return rows[:limit]
    search = " OR ".join(f'"{word}"' for word in words)
    top = []
    try:
        with closing(sqlite3.connect(":memory:")) as db:
            db.execute("CREATE VIRTUAL TABLE excerpts USING fts5(body, emphasis, tokenize='unicode61')")
            db.executemany("INSERT INTO excerpts(rowid, body, emphasis) VALUES (?, ?, ?)",
                           ((i, row["text"], row["text"] if row["kind"] == "heading" else "")
                            for i, row in enumerate(rows, 1)))
            top = [i - 1 for i, in db.execute(
                "SELECT rowid FROM excerpts WHERE excerpts MATCH ? ORDER BY bm25(excerpts, 1, 0.35), rowid LIMIT ?",
                (search, limit))]
    except sqlite3.OperationalError:
        # Some system Python builds omit FTS5.
        pass
    chosen = set(top)
    if len(top) < limit:
        wanted = set(words)
        remaining = sorted((i for i in range(len(rows)) if i not in chosen),
                           key=lambda i: -len(wanted.intersection(terms(rows[i]["text"]))))
        top.extend(remaining[:limit - len(top)])
    return [rows[i] for i in top]
