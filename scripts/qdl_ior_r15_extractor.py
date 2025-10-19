#!/usr/bin/env python3
# -*- coding: utf-8 -*-

"""
QDL IOR/R/15 extractor

Usage examples:
  python scripts/qdl_ior_r15_extractor.py \
    --urls-file scripts/urls.sample.txt \
    --lang ar \
    --out-csv data/ior_r15_catalog.csv \
    --out-md data/ior_r15_catalog.md

Notes:
- QDL may be protected by Cloudflare. If you get 403, pass a valid cookie from a browser session using --cookie "cf_clearance=...; other=...".
- Use --lang ar to fetch Arabic pages where available (for Arabic titles).
- The script attempts IIIF manifest discovery to count pages; when unavailable it leaves Pages Count empty.
- Output is sorted chronologically ascending by parsed date when possible.
"""

from __future__ import annotations

import argparse
import csv
import dataclasses
import json
import os
import re
import sys
from typing import Dict, List, Optional, Tuple

import requests
from bs4 import BeautifulSoup
import dateparser


HEADER = [
    "Reference Number",
    "Date (Gregorian)",
    "Title (Arabic)",
    "Language",
    "Subjects",
    "Locations",
    "Pages Count",
    "Folios/Extent",
    "Physical Form",
    "Detailed Contents",
    "Link",
]


@dataclasses.dataclass
class Record:
    reference_number: str = ""
    date_gregorian: str = ""
    title_ar: str = ""
    language: str = ""
    subjects: str = ""
    locations: str = ""
    pages_count: str = ""
    folios_extent: str = ""
    physical_form: str = ""
    detailed_contents: str = ""
    link: str = ""
    # internal sort key
    _date_sort_key: Tuple[int, int, int] = dataclasses.field(default=(9999, 12, 31), repr=False)

    def to_row(self) -> List[str]:
        return [
            self.reference_number,
            self.date_gregorian,
            self.title_ar,
            self.language,
            self.subjects,
            self.locations,
            self.pages_count,
            self.folios_extent,
            self.physical_form,
            self.detailed_contents,
            self.link,
        ]


AR_LABEL_MAP = {
    # Arabic -> canonical key
    "رقم الاستدعاء": "reference_number",
    "رقم المرجع": "reference_number",
    "المرجع": "reference_number",
    "التاريخ": "date",
    "العنوان": "title",
    "اللغة": "language",
    "الموضوعات": "subjects",
    "الموضوعات الرئيسية": "subjects",
    "الكلمات الدلالية": "subjects",
    "الأماكن": "locations",
    "الأماكن المشمولة": "locations",
    "الأماكن الجغرافية": "locations",
    "المواقع": "locations",
    "الشكل": "physical_form",
    "الشكل المادي": "physical_form",
    "الوصف المادي": "physical_form",
    "الأوراق": "folios_extent",
    "عدد الأوراق": "folios_extent",
    "المقدار": "folios_extent",
    "المدى": "folios_extent",
    "عدد الصفحات": "pages",
    "عدد الصور": "pages",
    "الوصف": "detailed_contents",
    "الملخص": "detailed_contents",
    "المحتوى": "detailed_contents",
}

EN_LABEL_MAP = {
    # English -> canonical key
    "reference number": "reference_number",
    "catalogue reference": "reference_number",
    "call number": "reference_number",
    "reference": "reference_number",
    "date": "date",
    "dates": "date",
    "title": "title",
    "language": "language",
    "subjects": "subjects",
    "subject(s)": "subjects",
    "keywords": "subjects",
    "topic(s)": "subjects",
    "places": "locations",
    "place(s)": "locations",
    "geographic terms": "locations",
    "extent": "folios_extent",
    "folios/extent": "folios_extent",
    "format": "physical_form",
    "form": "physical_form",
    "physical description": "physical_form",
    "pages": "pages",
    "images": "pages",
    "description": "detailed_contents",
    "abstract": "detailed_contents",
    "content": "detailed_contents",
}


def normalize_whitespace(text: str) -> str:
    return re.sub(r"\s+", " ", (text or "").strip())


def ensure_ar_url(url: str, lang: str) -> str:
    if lang.lower().startswith("ar"):
        return url.replace("/en/", "/ar/")
    return url


def build_session(user_agent: Optional[str], cookie: Optional[str]) -> requests.Session:
    s = requests.Session()
    s.headers.update({
        "User-Agent": user_agent or (
            "Mozilla/5.0 (X11; Linux x86_64) AppleWebKit/537.36 "
            "(KHTML, like Gecko) Chrome/128.0 Safari/537.36"
        ),
        "Accept": "text/html,application/xhtml+xml,application/xml;q=0.9,*/*;q=0.8",
        "Accept-Language": "ar,en;q=0.9",
        "Connection": "keep-alive",
    })
    if cookie:
        s.headers.update({"Cookie": cookie})
    return s


def fetch_html(session: requests.Session, url: str) -> Optional[str]:
    try:
        r = session.get(url, timeout=30)
        if r.status_code == 200:
            return r.text
        sys.stderr.write(f"HTTP {r.status_code} for {url}\n")
        return None
    except requests.RequestException as e:
        sys.stderr.write(f"Request failed for {url}: {e}\n")
        return None


def find_iiif_manifest_url(soup: BeautifulSoup) -> Optional[str]:
    # Common patterns: data-iiif-manifest on elements, link[rel=manifest], script with JSON-LD
    tag = soup.find(attrs={"data-iiif-manifest": True})
    if tag and tag.get("data-iiif-manifest"):
        return tag.get("data-iiif-manifest")

    link_tag = soup.find("link", attrs={"rel": "manifest"})
    if link_tag and link_tag.get("href") and "iiif" in link_tag.get("href"):
        return link_tag.get("href")

    # Search for any URL containing "/iiif/" in the HTML
    for a in soup.select("a[href], link[href], script[src]"):
        href = a.get("href") or a.get("src")
        if href and "/iiif/" in href:
            return href

    # Try JSON-LD block
    for script in soup.find_all("script", attrs={"type": "application/ld+json"}):
        try:
            data = json.loads(script.string or "{}")
            if isinstance(data, dict):
                cand = data.get("isPartOf") or data.get("associatedMedia")
                if isinstance(cand, dict):
                    for v in cand.values():
                        if isinstance(v, str) and "/iiif/" in v:
                            return v
        except Exception:
            continue
    return None


def fetch_iiif_pages_count(session: requests.Session, manifest_url: str) -> Optional[int]:
    try:
        r = session.get(manifest_url, timeout=30)
        if r.status_code != 200:
            return None
        data = r.json()
        # IIIF v2/v3 support
        if "sequences" in data and data["sequences"]:
            canvases = data["sequences"][0].get("canvases", [])
            return len(canvases) if isinstance(canvases, list) else None
        if "items" in data and isinstance(data["items"], list):
            # IIIF v3 Collection or Manifest
            # If manifest has items as canvases
            return len(data["items"])
        return None
    except Exception:
        return None


def extract_meta_pairs(soup: BeautifulSoup) -> Dict[str, List[str]]:
    pairs: Dict[str, List[str]] = {}

    def add(label: str, value: str) -> None:
        label_n = normalize_whitespace(label).strip().lower()
        value_n = normalize_whitespace(value)
        if not label_n or not value_n:
            return
        pairs.setdefault(label_n, []).append(value_n)

    # dt/dd pairs
    for dl in soup.find_all(["dl"]):
        dts = dl.find_all("dt")
        dds = dl.find_all("dd")
        if len(dts) and len(dds):
            for dt, dd in zip(dts, dds):
                add(dt.get_text(" "), dd.get_text(" "))

    # table fallback
    for table in soup.find_all("table"):
        for tr in table.find_all("tr"):
            tds = tr.find_all(["th", "td"])
            if len(tds) >= 2:
                add(tds[0].get_text(" "), tds[1].get_text(" "))

    # generic labeled fields
    for div in soup.find_all(True, attrs={"class": re.compile(r"field|meta|metadata|details", re.I)}):
        label = None
        value = None
        # try common structures
        lab = div.find(True, class_=re.compile(r"label|title", re.I))
        val = div.find(True, class_=re.compile(r"value|content|data|item", re.I))
        if lab and val:
            label = lab.get_text(" ")
            value = val.get_text(" ")
        if label and value:
            add(label, value)

    return pairs


def pick_value(pairs: Dict[str, List[str]], lang: str, keys: List[str]) -> str:
    for k in keys:
        # exact match first
        if k in pairs and pairs[k]:
            return "; ".join(dict.fromkeys(pairs[k]))
    # fuzzy contains
    for key in list(pairs.keys()):
        for k in keys:
            if k in key:
                vals = pairs.get(key) or []
                if vals:
                    return "; ".join(dict.fromkeys(vals))
    return ""


def label_keys_for(field: str, lang: str) -> List[str]:
    if lang.lower().startswith("ar"):
        mapping = AR_LABEL_MAP
    else:
        mapping = EN_LABEL_MAP
    wanted = [k for k, v in mapping.items() if v == field]
    # Also include English keys as fallback when lang is ar
    if lang.lower().startswith("ar"):
        wanted += [k for k, v in EN_LABEL_MAP.items() if v == field]
    return [w.lower() for w in wanted]


def extract_from_html(html: str, url: str, lang: str) -> Record:
    soup = BeautifulSoup(html, "lxml")

    # Title: prefer page H1 in Arabic
    title_text = ""
    h1 = soup.find("h1")
    if h1:
        title_text = normalize_whitespace(h1.get_text(" "))

    # Meta description / abstract
    desc = ""
    meta_desc = soup.find("meta", attrs={"name": "description"})
    if meta_desc and meta_desc.get("content"):
        desc = normalize_whitespace(meta_desc["content"])
    # Longer abstract if available
    abstract_div = soup.find(True, class_=re.compile(r"abstract|summary|description|field--name.*abstract", re.I))
    if abstract_div:
        desc = normalize_whitespace(abstract_div.get_text(" ")) or desc

    pairs = extract_meta_pairs(soup)

    # Reference number: try labels, else search text for IOR/R/15 pattern
    ref = pick_value(pairs, lang, label_keys_for("reference_number", lang))
    if not ref:
        m = re.search(r"IOR\s*/\s*R\s*/\s*15\s*/[^\s<]+", soup.get_text(" "))
        if m:
            ref = normalize_whitespace(m.group(0)).replace(" ", "")

    # Date
    date_val = pick_value(pairs, lang, label_keys_for("date", lang))

    # Language
    language_val = pick_value(pairs, lang, label_keys_for("language", lang))
    if not language_val:
        html_tag = soup.find("html")
        page_lang = (html_tag.get("lang") if html_tag else None) or ("ar" if lang.startswith("ar") else "en")
        language_val = "العربية" if page_lang.startswith("ar") else "English"

    # Subjects / Locations / Physical / Folios
    subjects_val = pick_value(pairs, lang, label_keys_for("subjects", lang))
    locations_val = pick_value(pairs, lang, label_keys_for("locations", lang))
    physical_form_val = pick_value(pairs, lang, label_keys_for("physical_form", lang))
    folios_val = pick_value(pairs, lang, label_keys_for("folios_extent", lang))

    rec = Record(
        reference_number=ref,
        date_gregorian=normalize_whitespace(date_val),
        title_ar=title_text,
        language=normalize_whitespace(language_val),
        subjects=normalize_whitespace(subjects_val),
        locations=normalize_whitespace(locations_val),
        pages_count="",
        folios_extent=normalize_whitespace(folios_val),
        physical_form=normalize_whitespace(physical_form_val),
        detailed_contents=desc,
        link=url,
    )

    # sort key
    rec._date_sort_key = build_date_sort_key(rec.date_gregorian)
    return rec


def build_date_sort_key(date_str: str) -> Tuple[int, int, int]:
    if not date_str:
        return (9999, 12, 31)
    # Try dateparser; fallback to year extraction
    try:
        dt = dateparser.parse(date_str, languages=["ar", "en"], settings={"PREFER_DAY_OF_MONTH": "first"})
        if dt:
            return (dt.year, dt.month, dt.day)
    except Exception:
        pass
    m = re.search(r"(1[6-9]\d{2}|20\d{2})", date_str)
    if m:
        y = int(m.group(1))
        return (y, 12, 31)
    return (9999, 12, 31)


def generate_markdown(rows: List[Record]) -> str:
    header = (
        "| Reference Number | Date (Gregorian) | Title (Arabic) | Language | "
        "Subjects | Locations | Pages Count | Folios/Extent | Physical Form | "
        "Detailed Contents | Link |\n"
    )
    sep = "|---|---|---|---|---|---|---:|---:|---|---|---|\n"
    lines = [header, sep]
    for r in rows:
        def esc(s: str) -> str:
            return (s or "").replace("|", "\\|")
        lines.append(
            f"| {esc(r.reference_number)} | {esc(r.date_gregorian)} | {esc(r.title_ar)} | "
            f"{esc(r.language)} | {esc(r.subjects)} | {esc(r.locations)} | {esc(r.pages_count)} | "
            f"{esc(r.folios_extent)} | {esc(r.physical_form)} | {esc(r.detailed_contents)} | {esc(r.link)} |\n"
        )
    return "".join(lines)


def load_urls(path: str, lang: str) -> List[str]:
    urls: List[str] = []
    with open(path, "r", encoding="utf-8") as f:
        for line in f:
            line_s = line.strip()
            if not line_s or line_s.startswith("#"):
                continue
            urls.append(ensure_ar_url(line_s, lang))
    return urls


def write_csv(path: str, records: List[Record]) -> None:
    exists = os.path.exists(path)
    with open(path, "w", encoding="utf-8", newline="") as f:
        writer = csv.writer(f)
        writer.writerow(HEADER)
        for r in records:
            writer.writerow(r.to_row())


def main() -> None:
    ap = argparse.ArgumentParser(description="Extract QDL IOR/R/15 records into CSV/Markdown")
    ap.add_argument("--urls-file", required=True, help="Text file with one QDL record URL per line")
    ap.add_argument("--lang", default="ar", help="Preferred language: ar or en (default: ar)")
    ap.add_argument("--cookie", default=None, help="Optional Cookie header for bypassing Cloudflare")
    ap.add_argument("--user-agent", default=None, help="Optional User-Agent header")
    ap.add_argument("--out-csv", default="data/ior_r15_catalog.csv", help="Output CSV path")
    ap.add_argument("--out-md", default=None, help="Optional output Markdown table path")
    args = ap.parse_args()

    session = build_session(args.user_agent, args.cookie)
    urls = load_urls(args.urls_file, args.lang)

    records: List[Record] = []

    for url in urls:
        html = fetch_html(session, url)
        if not html:
            # try switching language path as fallback
            alt_url = url.replace("/ar/", "/en/") if "/ar/" in url else url.replace("/en/", "/ar/")
            if alt_url != url:
                html = fetch_html(session, alt_url)
                if html:
                    url = alt_url
        if not html:
            sys.stderr.write(f"Skipping due to fetch failure: {url}\n")
            continue

        rec = extract_from_html(html, url, args.lang)

        # IIIF manifest for pages count
        soup = BeautifulSoup(html, "lxml")
        manifest_url = find_iiif_manifest_url(soup)
        if manifest_url:
            cnt = fetch_iiif_pages_count(session, manifest_url)
            if isinstance(cnt, int) and cnt > 0:
                rec.pages_count = str(cnt)

        records.append(rec)

    # sort chronologically
    records.sort(key=lambda r: r._date_sort_key)

    # write CSV
    out_csv = args.out_csv
    os.makedirs(os.path.dirname(out_csv), exist_ok=True)
    write_csv(out_csv, records)

    # write Markdown if requested
    if args.out_md:
        os.makedirs(os.path.dirname(args.out_md), exist_ok=True)
        md = generate_markdown(records)
        with open(args.out_md, "w", encoding="utf-8") as f:
            f.write(md)

    print(f"Wrote {len(records)} records to {out_csv}")
    if args.out_md:
        print(f"Wrote Markdown table to {args.out_md}")


if __name__ == "__main__":
    main()
