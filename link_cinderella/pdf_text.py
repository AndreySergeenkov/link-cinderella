"""Extract a small text sample from a complete PDF in a timed subprocess."""
import io
import json
import os
import subprocess
import sys


def extract_pdf(body):
    try:
        result = subprocess.run(
            [sys.executable, os.path.abspath(__file__)],
            input=body, stdout=subprocess.PIPE, stderr=subprocess.DEVNULL, timeout=6,
            creationflags=subprocess.CREATE_NO_WINDOW if os.name == "nt" else 0,
        )
        if result.returncode == 0 and len(result.stdout) <= 24_000:
            return json.loads(result.stdout)
    except subprocess.TimeoutExpired:
        return {"reason": "PDF text extraction exceeded six seconds"}
    except (OSError, ValueError):
        pass
    return {"reason": "Could not read the PDF structure"}


def _read(body):
    from itertools import islice
    from pypdf import PdfReader

    # PDF streams are compressed independently of the archive response.
    try:
        from pypdf import get_configuration, overwrite_configuration
    except ImportError:
        from pypdf import filters

        filters.ZLIB_MAX_OUTPUT_LENGTH = min(filters.ZLIB_MAX_OUTPUT_LENGTH, 8_000_000)
    else:
        current_limit = get_configuration().zlib_maximum_output_length
        overwrite_configuration(zlib_maximum_output_length=min(current_limit, 8_000_000))
    reader = PdfReader(io.BytesIO(body), root_object_recovery_limit=200)
    if reader.is_encrypted:
        return {"reason": "The PDF is encrypted"}
    paragraphs = []
    pages_read = 0
    for page in islice(reader.pages, 5):
        pages_read += 1
        text = page.extract_text() or ""
        if text.strip():
            paragraphs.append(text[:2800])
        if sum(len(p) for p in paragraphs) >= 2800:
            break
    metadata = reader.metadata
    title = metadata.title if metadata and metadata.title else ""
    excerpt = " ".join(" ".join(paragraphs).split())[:2800]
    if not excerpt:
        return {"reason": "The sampled pages have no PDF text layer", "pages_read": pages_read}
    return {"title": " ".join(title.split())[:300], "excerpt": excerpt, "pages_read": pages_read}


if __name__ == "__main__":
    # The caller verifies the type and bounds the complete response before passing it here.
    raw = sys.stdin.buffer.read(5_000_001)
    print(json.dumps(_read(raw) if len(raw) <= 5_000_000 else {}, ensure_ascii=True))
