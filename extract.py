"""
extract.py — SheetCheck shared extraction layer

Pulls the sheet number + title out of every title block. The sheet NUMBER
rule is the same for every firm (biggest font in the bottom-right corner that
has a digit in it); the sheet TITLE is firm-specific and driven by the Profile
(horizontal vs rotated text), see profiles.py.

Because parsing all the large pages is slow (~1-2 min), results are cached to
disk next to the PDF, keyed on the PDF's size+mtime and the profile used, so
only the first run pays that cost.

Public API:
    extract_title_block(page, profile) -> (sheet_number, sheet_title)
    title_flags(title)                 -> [confidence flag, ...]
    extract_sheets(pdf_path)           -> [{"page", "number", "title", "flags"}, ...]
"""

import json
import os
import re

import pdfplumber
from rich.console import Console
from rich.progress import BarColumn, Progress, TaskProgressColumn, TextColumn, TimeRemainingColumn

from profiles import detect_profile, DEFAULT_PROFILE

# Progress goes to stderr so reports (and --json) on stdout stay clean.
_err = Console(stderr=True, highlight=False)


# The title block is the info strip down the right edge of each sheet.
RIGHT_STRIP_FRAC = 0.90
LOWER_STRIP_FRAC = 0.60
NUMBER_MIN_SIZE = 30.0
LINE_BUCKET_PTS = 5


def _has_digit(text):
    return any(ch.isdigit() for ch in text)


def _sheet_number(page, words):
    """Biggest-font token in the title block that contains a digit."""
    w_page, h_page = page.width, page.height
    strip = [
        w for w in words
        if w["x0"] > RIGHT_STRIP_FRAC * w_page
        and w["top"] > LOWER_STRIP_FRAC * h_page
    ]
    candidates = [w for w in strip
                  if w["size"] > NUMBER_MIN_SIZE and _has_digit(w["text"])]
    if not candidates:
        return ""
    return max(candidates, key=lambda w: w["size"])["text"]


def _title_horizontal(page, words, profile):
    """Title as upright text at ~title_size pt in the title block strip."""
    w_page, h_page = page.width, page.height
    lo, hi = profile.title_size_range
    tokens = [
        w for w in words
        if w["x0"] > RIGHT_STRIP_FRAC * w_page
        and w["top"] > LOWER_STRIP_FRAC * h_page
        and lo < w["size"] < hi
    ]

    lines = {}
    for w in tokens:
        lines.setdefault(round(w["top"] / LINE_BUCKET_PTS), []).append(w)

    ordered = []
    for bucket in sorted(lines):
        row = sorted(lines[bucket], key=lambda w: w["x0"])
        ordered.extend(t["text"] for t in row)

    # Collapse "double-struck" titles ("ROOF ROOF PLAN PLAN").
    deduped = []
    for tok in ordered:
        if not deduped or deduped[-1] != tok:
            deduped.append(tok)
    return " ".join(deduped).strip()


def _title_rotated(page, profile):
    """Title set vertically (rotated 90 deg): the leftmost column of rotated
    glyphs in the title box, read bottom-to-top."""
    W, H = page.width, page.height
    x0lo, x0hi, tlo, thi = profile.title_box_frac
    chars = [
        c for c in page.chars
        if not c["upright"]
        and x0lo * W < c["x0"] < x0hi * W
        and tlo * H < c["top"] < thi * H
    ]
    if not chars:
        return ""

    # Each rotated line stacks vertically at a roughly constant x. Group by x
    # column; the leftmost column is the sheet title (columns to its right are
    # the project name and location).
    columns = {}
    for c in chars:
        columns.setdefault(round(c["x0"] / 12), []).append(c)

    left = min(columns)
    title_chars = sorted(columns[left], key=lambda c: -c["top"])  # bottom -> top
    return "".join(c["text"] for c in title_chars).strip()


# --- confidence flags ------------------------------------------------------
# Extraction is best-effort. Rather than silently reporting a doubtful title,
# each title is screened with a few cheap, explainable rules; a flagged title
# is surfaced by the `low-confidence-title` check for a human to eyeball.
# Every rule is a pure function of the title string, so each is provable by
# example and none can flag a title that merely "looks unusual".

FLAG_EMPTY = "empty-title"          # a sheet number was read but no title text
FLAG_DIMENSION = "dimension-like"   # reads like a dimension string (3'-0", 12")
FLAG_GLYPH = "unmapped-glyph"       # pdfplumber's (cid:N) or U+FFFD placeholder

_DIMENSION_RE = re.compile(r"""\d+\s*(?:'|"|\u2019|\u201d)|\d+\s*-\s*\d+\s*(?:'|")""")


def title_flags(title):
    """Return the list of confidence flags raised by one extracted title.

    Empty list = nothing suspicious. An empty title raises only FLAG_EMPTY.
    """
    if not title.strip():
        return [FLAG_EMPTY]
    flags = []
    if _DIMENSION_RE.search(title):
        flags.append(FLAG_DIMENSION)
    if "(cid:" in title or "\ufffd" in title:
        flags.append(FLAG_GLYPH)
    return flags


def extract_title_block(page, profile):
    """Return (sheet_number, sheet_title) for one page, best-effort."""
    words = page.extract_words(extra_attrs=["size"])
    number = _sheet_number(page, words)
    if profile.title_mode == "rotated":
        title = _title_rotated(page, profile)
    else:
        title = _title_horizontal(page, words, profile)
    return number, title


# --- caching ---------------------------------------------------------------

def _cache_path(pdf_path):
    return pdf_path + ".sheetcache.json"


# Bump when the extraction logic or the cached row shape changes, so stale
# caches from an older SheetCheck are re-extracted instead of trusted.
CACHE_VERSION = 2


def _fingerprint(pdf_path):
    st = os.stat(pdf_path)
    return {"size": st.st_size, "mtime": int(st.st_mtime), "version": CACHE_VERSION}


def extract_sheets(pdf_path, use_cache=True):
    """Extract every page's sheet number + title, using a disk cache.

    Returns a list of {"page": 1-based int, "number": str, "title": str,
    "flags": [str]} — flags are low-confidence markers (see title_flags).
    """
    cache_file = _cache_path(pdf_path)
    fp = _fingerprint(pdf_path)

    if use_cache and os.path.exists(cache_file):
        try:
            with open(cache_file) as f:
                cached = json.load(f)
            if cached.get("fingerprint") == fp:
                return cached["sheets"]
        except (json.JSONDecodeError, KeyError, OSError):
            pass

    with pdfplumber.open(pdf_path) as pdf:
        profile = detect_profile(pdf)
        n = len(pdf.pages)
        # First run only (no cache): extraction is slow, so show progress on
        # stderr — otherwise the demo looks hung. Reports go to stdout, so this
        # stays out of them.
        sheets = []
        with Progress(
            TextColumn("[dim]extract[/]"),
            TextColumn("{task.description}"),
            BarColumn(),
            TaskProgressColumn(),
            TimeRemainingColumn(),
            console=_err,
        ) as progress:
            task = progress.add_task(
                f"{os.path.basename(pdf_path)} [dim]({profile.name} template, "
                f"first run; cached afterward)[/]", total=n)
            for i, page in enumerate(pdf.pages, start=1):
                number, title = extract_title_block(page, profile)
                sheets.append({"page": i, "number": number, "title": title,
                               "flags": title_flags(title) if number else []})
                progress.advance(task)

    if use_cache:
        try:
            with open(cache_file, "w") as f:
                json.dump({"fingerprint": fp, "profile": profile.name, "sheets": sheets}, f, indent=1)
        except OSError:
            pass

    return sheets
