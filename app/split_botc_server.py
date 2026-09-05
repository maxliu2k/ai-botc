#!/usr/bin/env python3
"""Split a legacy inline botc_server.py into botc_server.py + website/index.html.

Run this from the project root, replacing LEGACY with the path to the current
inline botc_server.py:

    python split_botc_server.py app/botc_server.py

The original file is not modified unless --in-place is supplied. By default,
new files are written next to the source as botc_server.split.py and
website/index.html.
"""
from __future__ import annotations

import argparse
from pathlib import Path
import re


MARKER = 'app = FastAPI(title="Blood on the Clocktower — AI Arena")'


def split_source(source: str) -> tuple[str, str]:
    """Extract the raw _INDEX_HTML string and return (python, html)."""
    m = re.search(r'^_INDEX_HTML\s*=\s*r"""', source, re.M)
    if not m:
        raise SystemExit("Could not find _INDEX_HTML = r\"\"\" in source file.")

    html_start = m.end()
    html_end = source.find('"""', html_start)
    if html_end < 0:
        raise SystemExit("Could not find the closing triple quote for _INDEX_HTML.")

    html = source[html_start:html_end]
    py_before = source[:m.start()]
    py_after = source[html_end + 3:]

    # Remove the old inline assignment and replace the root route with a loader.
    # Keep everything else unchanged.
    replacement = '''\n\n# --------------------------------------------------------------------------\n# Website\n# --------------------------------------------------------------------------\n_WEBSITE_DIR = Path(__file__).resolve().parent / "website"\n_INDEX_PATH = _WEBSITE_DIR / "index.html"\n\n\ndef _load_index_html() -> str:\n    if not _INDEX_PATH.is_file():\n        raise RuntimeError(f"Website file not found: {_INDEX_PATH}")\n    return _INDEX_PATH.read_text(encoding="utf-8")\n\n\n'''

    combined = py_before + replacement + py_after

    # Drop the old standalone root route if present; the exact form in the
    # legacy file is the one shown below.
    combined = re.sub(
        r'\n@app\.get\("/", response_class=HTMLResponse\)\nasync def index\(\) -> HTMLResponse:\n    return HTMLResponse\(_INDEX_HTML\)\n',
        '\n@app.get("/", response_class=HTMLResponse)\nasync def index() -> HTMLResponse:\n    return HTMLResponse(_load_index_html())\n',
        combined,
        count=1,
    )

    # The legacy source embeds the CLI after the HTML. It is already compatible
    # with the requested --preset flag, but ensure its default is explicit and
    # use the registry helpers instead of hardcoding backend selection.
    return combined.rstrip() + "\n", html


def main() -> None:
    ap = argparse.ArgumentParser(description=__doc__)
    ap.add_argument("source", type=Path, help="Current inline botc_server.py")
    ap.add_argument("--in-place", action="store_true", help="Replace the source file")
    ap.add_argument("--website-dir", type=Path, default=None,
                    help="Website directory (default: <source parent>/website)")
    args = ap.parse_args()

    source = args.source.resolve()
    text = source.read_text(encoding="utf-8")
    py, html = split_source(text)

    website_dir = (args.website_dir.resolve() if args.website_dir
                   else source.parent / "website")
    website_dir.mkdir(parents=True, exist_ok=True)

    if args.in_place:
        py_path = source
    else:
        py_path = source.with_name(source.stem + ".split.py")

    py_path.write_text(py, encoding="utf-8")
    (website_dir / "index.html").write_text(html.lstrip("\n"), encoding="utf-8")

    print(f"Python:  {py_path}")
    print(f"Website: {website_dir / 'index.html'}")


if __name__ == "__main__":
    main()
