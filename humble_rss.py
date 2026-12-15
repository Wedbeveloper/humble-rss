#!/usr/bin/env python3
"""Generate RSS feeds of Humble Bundle bundles (all, games, books, software).

Reads humblebundle.com/bundles plus the /games, /books and /software pages
(the main page shows only a few bundles per category), extracts the listings
from the pages' embedded Next.js data, remembers when each bundle was first seen
(state.json), and writes one RSS 2.0 feed per category into the output folder.

Standard library only. Usage:
    python humble_rss.py --out docs --state state.json [--html saved_page.html ...]
"""
from __future__ import annotations

import argparse
import datetime as dt
import html
import json
import re
import sys
import time
import urllib.request
from email.utils import format_datetime
from pathlib import Path
from xml.sax.saxutils import escape

BASE = "https://www.humblebundle.com"
LISTING_URL = BASE + "/bundles"
CATEGORIES = ("games", "books", "software")
# /bundles only shows a selection per category (e.g. 1 of 27 book bundles),
# so read each category's own page too and merge.
SOURCE_URLS = [LISTING_URL] + [f"{BASE}/{c}" for c in CATEGORIES]
KEEP_DAYS = 60          # keep items in the feed this long after first seen
MAX_ITEMS = 100         # per feed
USER_AGENT = (
    "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
    "(KHTML, like Gecko) Chrome/131.0 Safari/537.36"
)

PUSH_RE = re.compile(
    r"<script[^>]*>\s*self\.__next_f\.push\(\[1,(\".*?\")\]\)\s*;?\s*</script>",
    re.S)
MARKER = '{"relationTo":"algolia-hit","value":'
IMG_P_RE = re.compile(r"^<p><img [^>]*/></p>")


def fetch(url: str, tries: int = 3) -> str:
    last = None
    for attempt in range(tries):
        try:
            req = urllib.request.Request(url, headers={
                "User-Agent": USER_AGENT,
                "Accept": "text/html,application/xhtml+xml",
                "Accept-Language": "en-US,en;q=0.9",
            })
            with urllib.request.urlopen(req, timeout=30) as r:
                return r.read().decode("utf-8", "replace")
        except Exception as e:  # noqa: BLE001
            last = e
            time.sleep(5 * (attempt + 1))
    raise RuntimeError(f"could not fetch {url}: {last}")


def flight_data(page: str) -> str:
    """Join the Next.js flight chunks embedded in the page."""
    out = []
    for m in PUSH_RE.finditer(page):
        try:
            out.append(json.loads(m.group(1)))
        except json.JSONDecodeError:
            continue
    return "".join(out)


def extract_bundles(page: str) -> list[dict]:
    data = flight_data(page)
    dec = json.JSONDecoder()
    bundles, seen = [], set()
    i = 0
    while (i := data.find(MARKER, i)) >= 0:
        start = i + len(MARKER)
        try:
            obj, end = dec.raw_decode(data, start)
        except json.JSONDecodeError:
            i = start
            continue
        i = end
        key = obj.get("productKey") or obj.get("url")
        if not key or key in seen or not obj.get("url"):
            continue
        seen.add(key)
        bundles.append(obj)
    return bundles


def category_of(b: dict) -> str:
    cat = (b.get("category") or "").lower()
    if cat in CATEGORIES:
        return cat
    first = (b.get("url") or "").strip("/").split("/")[0]
    return first if first in CATEGORIES else "other"


def money(m: dict | None) -> str | None:
    if not isinstance(m, dict) or m.get("centAmount") is None:
        return None
    digits = m.get("fractionDigits", 2)
    amount = m["centAmount"] / (10 ** digits)
    cur = m.get("currencyCode", "USD")
    return f"${amount:,.2f}" if cur == "USD" else f"{amount:,.2f} {cur}"


def parse_iso(s: str | None) -> dt.datetime | None:
    if not s or not isinstance(s, str) or s.startswith("$"):
        return None
    try:
        return dt.datetime.fromisoformat(s.replace("Z", "+00:00"))
    except ValueError:
        return None


def describe(b: dict) -> str:
    parts = []
    facts = []
    price = money((b.get("displayPrice") or {}).get("currentPrice"))
    if price:
        facts.append(f"Full bundle: {price}")
    value = money(b.get("value"))
    if value:
        facts.append(f"Value: {value}")
    if b.get("itemsCount"):
        facts.append(f"{b['itemsCount']} items")
    end = parse_iso(b.get("endDate"))
    if end:
        facts.append("Ends " + end.strftime("%b %d, %Y %H:%M UTC"))
    plats = b.get("platforms") or []
    if plats:
        facts.append("Platforms: " + ", ".join(plats))
    if facts:
        parts.append("<p>" + html.escape(" · ".join(facts)) + "</p>")
    titles = b.get("includedItemTitles") or []
    if titles:
        lis = "".join(f"<li>{html.escape(t)}</li>" for t in titles)
        more = ""
        if b.get("itemsCount") and b["itemsCount"] > len(titles):
            more = f"<p>…and {b['itemsCount'] - len(titles)} more</p>"
        parts.append(f"<p>Includes:</p><ul>{lis}</ul>{more}")
    return "".join(parts)


def update_state(state: dict, bundles: list[dict], now: dt.datetime) -> dict:
    items = state.setdefault("items", {})
    for b in bundles:
        key = b.get("productKey") or b["url"]
        entry = items.get(key, {"first_seen": now.isoformat()})
        entry.update({
            "title": b.get("title") or b.get("slug") or key,
            "link": BASE + b["url"],
            "category": category_of(b),
            "end_date": b.get("endDate"),
            "description": describe(b),
            "image": b.get("thumbnail") or b.get("titleImageUrl"),
        })
        items[key] = entry
    cutoff = now - dt.timedelta(days=KEEP_DAYS)
    state["items"] = {k: v for k, v in items.items()
                      if dt.datetime.fromisoformat(v["first_seen"]) >= cutoff}
    return state


def build_rss(title: str, link: str, desc: str, self_url: str | None,
              entries: list[tuple[str, dict]], now: dt.datetime) -> str:
    out = ['<?xml version="1.0" encoding="UTF-8"?>',
           '<rss version="2.0" xmlns:atom="http://www.w3.org/2005/Atom" '
           'xmlns:media="http://search.yahoo.com/mrss/">',
           "<channel>",
           f"<title>{escape(title)}</title>",
           f"<link>{escape(link)}</link>",
           f"<description>{escape(desc)}</description>",
           "<language>en</language>",
           f"<lastBuildDate>{format_datetime(now)}</lastBuildDate>",
           "<ttl>180</ttl>"]
    if self_url:
        out.append(f'<atom:link href="{escape(self_url)}" rel="self" '
                   'type="application/rss+xml"/>')
    for key, e in entries:
        first = dt.datetime.fromisoformat(e["first_seen"])
        out += ["<item>",
                f"<title>{escape(e['title'])}</title>",
                f"<link>{escape(e['link'])}</link>",
                f'<guid isPermaLink="false">humble-{escape(key)}</guid>',
                f"<category>{escape(e['category'])}</category>",
                f"<pubDate>{format_datetime(first)}</pubDate>",
                # Older state entries had the image inline; drop it there too.
                f"<description>{escape(IMG_P_RE.sub('', e['description']))}</description>"]
        if e.get("image"):
            img = escape(e["image"], {'"': "&quot;"})
            out += [f'<media:content url="{img}" medium="image"/>',
                    f'<media:thumbnail url="{img}"/>']
        out.append("</item>")
    out += ["</channel>", "</rss>", ""]
    return "\n".join(out)


def write_feeds(state: dict, out_dir: Path, base_url: str | None,
                now: dt.datetime) -> dict[str, int]:
    out_dir.mkdir(parents=True, exist_ok=True)
    ordered = sorted(state["items"].items(),
                     key=lambda kv: (kv[1]["first_seen"],
                                     kv[1].get("end_date") or "", kv[0]),
                     reverse=True)
    counts = {}
    for name in ("all",) + CATEGORIES:
        entries = [kv for kv in ordered
                   if name == "all" or kv[1]["category"] == name][:MAX_ITEMS]
        label = "All bundles" if name == "all" else name.capitalize()
        self_url = f"{base_url.rstrip('/')}/{name}.xml" if base_url else None
        xml = build_rss(f"Humble Bundle: {label}", LISTING_URL,
                        f"New Humble Bundle bundles ({label.lower()})",
                        self_url, entries, now)
        path = out_dir / f"{name}.xml"
        # Skip rewriting when only lastBuildDate would change (keeps git quiet).
        strip = lambda s: re.sub(r"<lastBuildDate>.*?</lastBuildDate>", "", s)
        if not (path.exists() and strip(path.read_text(encoding="utf-8")) == strip(xml)):
            path.write_text(xml, encoding="utf-8")
        counts[name] = len(entries)
    return counts


def main() -> int:
    ap = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    ap.add_argument("--out", default="docs", help="folder for the .xml feeds")
    ap.add_argument("--state", default="state.json")
    ap.add_argument("--base-url", default=None,
                    help="public URL of the feed folder (for atom:link)")
    ap.add_argument("--html", nargs="+", default=None,
                    help="read saved copies of the pages instead of fetching")
    args = ap.parse_args()

    pages = []
    if args.html:
        pages = [Path(p).read_text(encoding="utf-8") for p in args.html]
    else:
        for url in SOURCE_URLS:
            try:
                pages.append(fetch(url))
            except RuntimeError as e:
                print(f"Warning: {e}", file=sys.stderr)
    merged: dict[str, dict] = {}
    for page in pages:
        for b in extract_bundles(page):
            merged.setdefault(b.get("productKey") or b["url"], b)
    bundles = list(merged.values())
    if not bundles:
        print("No bundles found: Humble's page layout may have changed, or the "
              "request was blocked. Feeds left unchanged.", file=sys.stderr)
        return 1

    now = dt.datetime.now(dt.timezone.utc).replace(microsecond=0)
    state_path = Path(args.state)
    state = (json.loads(state_path.read_text(encoding="utf-8"))
             if state_path.exists() else {})
    state = update_state(state, bundles, now)
    state_path.write_text(json.dumps(state, indent=1, sort_keys=True),
                          encoding="utf-8")
    counts = write_feeds(state, Path(args.out), args.base_url, now)
    print(f"Found {len(bundles)} live bundles. Feed items: {counts}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
