#!/usr/bin/env python3
"""Rebuild applied.json from Zayd's internship tracker.

The radar suppresses any role already in the tracker -- applied or merely logged -- so the
email and the site only ever show things he has not seen. This repository is public, so the
file holds opaque hashes of "company|title" and no company names at all.

Read-only against the tracker: it opens the .xlsx as a zip, which is all stdlib. It never
imports anything from the Apply Logger project; those are separate programs.

    python3 sync_applied.py            # from the default tracker path
    python3 sync_applied.py path.xlsx  # or a copy of it
"""

import json
import os
import re
import sys
import zipfile

from radar import ident_of

TRACKER = os.path.expanduser("~/Documents/Apply Logger/Zayd Internship Tracker.xlsx")
OUT = os.path.join(os.path.dirname(os.path.abspath(__file__)), "applied.json")
SHEET = "Applications"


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


def main(path=TRACKER):
    if not os.path.exists(path):
        raise SystemExit(f"tracker not found: {path}")
    with zipfile.ZipFile(path) as z:
        # A=Company, B=Role, as the Applications sheet has had them since it was built.
        pairs = [(c.get("A", ""), c.get("B", "")) for c in rows(z, SHEET)]
    pairs = [(co, ti) for co, ti in pairs[1:] if co and ti]     # [1:] drops the header row
    idents = sorted({ident_of(co, ti) for co, ti in pairs})
    with open(OUT, "w") as f:
        json.dump({"count": len(idents), "idents": idents}, f, indent=1)
    print(f"{len(pairs)} tracked rows -> {len(idents)} roles suppressed ({OUT})")
    return idents


if __name__ == "__main__":
    main(sys.argv[1] if len(sys.argv) > 1 else TRACKER)
