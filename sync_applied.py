#!/usr/bin/env python3
"""Rebuild applied.json from Zayd's internship tracker.

The radar suppresses any role already in the tracker -- applied or merely logged -- so the
email and the site only ever show things he has not seen. This repository is public, so the
file holds opaque hashes of "company|title" and no company names at all.

Two ways in, and they must agree or applied.json churns:

  python3 sync_applied.py              # ask the Apply Logger app (the normal path)
  python3 sync_applied.py --from-file  # read the .xlsx directly, if the app is not running

The app is the normal path because the nightly sync has no choice: macOS blocks a launchd-run
process from reading ~/Documents, so it curls the app, which holds that access. Reading the
spreadsheet here would count 3 rows the app does not, and the two writers would then undo each
other every night -- hence a flag, not an automatic fallback.

Read-only either way. It never imports anything from the Apply Logger; those are separate
programs that share one spreadsheet.
"""

import json
import os
import re
import sys
import urllib.request
import zipfile

from radar import ident_of

ENDPOINT = "http://127.0.0.1:8765/export-applied"
TRACKER = os.path.expanduser("~/Documents/Apply Logger/Zayd Internship Tracker.xlsx")
OUT = os.path.join(os.path.dirname(os.path.abspath(__file__)), "applied.json")
SHEET = "Applications"

# Same constant the nightly shell script asserts. The hashing lives in two places because the
# nightly job cannot read this repository either; if they ever drift, both sides fail loudly
# instead of quietly suppressing nothing.
GOLDEN = ("Acme Networks", "Network Engineering Intern", "d056a0116a7c572a")


def from_app(url=ENDPOINT):
    """Company and role for every tracked row, from the app that can read the tracker."""
    with urllib.request.urlopen(url, timeout=90) as r:
        data = json.load(r)
    return [(x["company"], x["role"]) for x in data["roles"]]


# ---------------------------------------------------------------- the .xlsx, read as a zip

def strings(z):
    """The shared string table: xlsx stores text once and cells point at it by index."""
    if "xl/sharedStrings.xml" not in z.namelist():
        return []
    body = z.read("xl/sharedStrings.xml").decode("utf8")
    return ["".join(re.findall(r"<t[^>]*>(.*?)</t>", si, re.S))
            for si in re.findall(r"<si>(.*?)</si>", body, re.S)]


def sheet_path(z, name):
    """Sheet name -> the file inside the zip, via the workbook's relationship ids."""
    wb = z.read("xl/workbook.xml").decode("utf8")
    rels = dict(re.findall(r'Id="(rId\d+)"[^>]*Target="([^"]+)"',
                           z.read("xl/_rels/workbook.xml.rels").decode("utf8")))
    for sheet, rid in re.findall(r'<sheet name="([^"]+)"[^>]*r:id="(rId\d+)"', wb):
        if sheet == name:
            return "xl/" + rels[rid].lstrip("/")
    raise SystemExit(f"no sheet named {name} in this workbook")


def unescape(s):
    return (s.replace("&lt;", "<").replace("&gt;", ">").replace("&quot;", '"')
             .replace("&apos;", "'").replace("&amp;", "&"))


def rows(z, name):
    """Every row of the sheet as {column letter: text}."""
    body = z.read(sheet_path(z, name)).decode("utf8")
    table = strings(z)
    for row in re.findall(r"<row[^>]*>(.*?)</row>", body, re.S):
        cells = {}
        for ref, attrs, inner in re.findall(
                r'<c r="([A-Z]+)\d+"([^>]*?)(?:/>|>(.*?)</c>)', row, re.S):
            v = re.search(r"<v>(.*?)</v>", inner or "", re.S)
            text = v.group(1) if v else ""
            if 't="s"' in attrs and text:
                text = table[int(text)]
            elif 't="inlineStr"' in attrs:
                text = "".join(re.findall(r"<t[^>]*>(.*?)</t>", inner or "", re.S))
            cells[ref] = unescape(text).strip()
        yield cells


def from_file(path=TRACKER):
    """Company and role straight out of the spreadsheet. A=Company, B=Role, [1:] drops the header."""
    if not os.path.exists(path):
        raise SystemExit(f"tracker not found: {path}")
    with zipfile.ZipFile(path) as z:
        pairs = [(c.get("A", ""), c.get("B", "")) for c in rows(z, SHEET)]
    return [(co, ti) for co, ti in pairs[1:] if co and ti]


def main(argv=()):
    assert ident_of(GOLDEN[0], GOLDEN[1]) == GOLDEN[2], "hashing changed; resync the nightly script"
    if "--from-file" in argv:
        pairs, where = from_file(), "the spreadsheet"
    else:
        try:
            pairs, where = from_app(), "the Apply Logger"
        except OSError as e:
            raise SystemExit(f"{ENDPOINT} unreachable ({e}). Open the Apply Logger, or pass "
                             f"--from-file to read the spreadsheet (counts 3 rows fewer).")
    idents = sorted({ident_of(co, ti) for co, ti in pairs})
    with open(OUT, "w") as f:
        json.dump({"count": len(idents), "idents": idents}, f, indent=1)
    print(f"{len(pairs)} tracked rows from {where} -> {len(idents)} roles suppressed ({OUT})")
    return idents


if __name__ == "__main__":
    main(sys.argv[1:])
