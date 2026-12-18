#!/usr/bin/env python3
"""
Marketplace Sniper
==================
Watches Facebook Marketplace searches (via the ScrapeCreators API), has Claude
read each new listing *and its photos*, and sends the good ones to Telegram
with a ready-to-send message for the seller.

No third-party packages needed: Python 3.11+ standard library only.

Usage:
    python sniper.py                 # run one check (what the scheduler calls)
    python sniper.py --loop 10       # keep running, checking every 10 minutes
    python sniper.py --check         # test your API keys (uses 1 search credit)
    python sniper.py --telegram-setup  # find your Telegram chat ID
    python sniper.py --test-telegram   # send a test alert to your phone
    python sniper.py --assess URL    # run the AI check on one listing URL
    python sniper.py --dry-run       # do everything except send Telegram alerts

Secrets come from environment variables (never put them in config.toml):
    SCRAPECREATORS_API_KEY, ANTHROPIC_API_KEY, TELEGRAM_BOT_TOKEN, TELEGRAM_CHAT_ID
"""
from __future__ import annotations

import argparse
import base64
import hashlib
import html
import json
import os
import re
import sqlite3
import sys
import time
import tomllib
import urllib.error
import urllib.parse
import urllib.request
import uuid
from datetime import datetime, timedelta, timezone
from pathlib import Path

HERE = Path(__file__).resolve().parent
DEFAULT_CONFIG = HERE / "config.toml"
DEFAULT_DB = HERE / "state" / "sniper.db"

SCRAPECREATORS_BASE = "https://api.scrapecreators.com/v1/facebook/marketplace"
ANTHROPIC_URL = "https://api.anthropic.com/v1/messages"
TELEGRAM_BASE = "https://api.telegram.org/bot{token}/{method}"
USER_AGENT = "marketplace-sniper/1.0"
MAX_ATTEMPTS = 3


# --------------------------------------------------------------------------- #
# Small helpers
# --------------------------------------------------------------------------- #
def log(msg: str) -> None:
    stamp = datetime.now(timezone.utc).strftime("%H:%M:%S")
    print(f"[{stamp}] {msg}", flush=True)


class HttpError(Exception):
    def __init__(self, status: int, body: str, url: str):
        super().__init__(f"HTTP {status} from {url.split('?')[0]}: {body[:300]}")
        self.status = status
        self.body = body


def http_request(method: str, url: str, *, headers: dict | None = None,
                 params: dict | None = None, json_body=None, data: bytes | None = None,
                 timeout: int = 60, raw: bool = False, retries: int = 3):
    """Tiny HTTP client with retries on 429/5xx. Returns parsed JSON (or bytes if raw)."""
    if params:
        clean = {k: v for k, v in params.items() if v is not None and v != ""}
        url = f"{url}?{urllib.parse.urlencode(clean)}"
    hdrs = {"User-Agent": USER_AGENT}
    hdrs.update(headers or {})
    if json_body is not None:
        data = json.dumps(json_body).encode()
        hdrs["Content-Type"] = "application/json"

    last_err: Exception | None = None
    for attempt in range(retries):
        req = urllib.request.Request(url, data=data, headers=hdrs, method=method)
        try:
            with urllib.request.urlopen(req, timeout=timeout) as resp:
                body = resp.read()
                if raw:
                    return body, resp.headers.get("Content-Type", "")
                return json.loads(body) if body else {}
        except urllib.error.HTTPError as e:
            body = e.read().decode(errors="replace")
            last_err = HttpError(e.code, body, url)
            if e.code in (429, 500, 502, 503, 504, 529) and attempt < retries - 1:
                wait = int(e.headers.get("retry-after") or 0) or (2 ** attempt) * 3
                time.sleep(min(wait, 30))
                continue
            raise last_err
        except (urllib.error.URLError, TimeoutError, ConnectionError) as e:
            last_err = e
            if attempt < retries - 1:
                time.sleep((2 ** attempt) * 3)
                continue
            raise
    raise last_err  # pragma: no cover


def to_number(value):
    """Turn '$12,500', 12500, '12500.0' into an int (or None)."""
    if value is None:
        return None
    if isinstance(value, (int, float)):
        return int(value)
    digits = re.sub(r"[^\d.]", "", str(value))
    try:
        return int(float(digits)) if digits else None
    except ValueError:
        return None


def dig(obj, *paths, default=None):
    """Return the first non-empty value found at any of the dotted paths."""
    for path in paths:
        cur = obj
        ok = True
        for part in path.split("."):
            if isinstance(cur, dict) and part in cur:
                cur = cur[part]
            else:
                ok = False
                break
        if ok and cur not in (None, "", [], {}):
            return cur
    return default


def env(name: str, required: bool = True) -> str:
    val = os.environ.get(name, "").strip()
    if required and not val:
        sys.exit(f"Missing environment variable {name}. See SETUP.md.")
    return val


def load_config(path: Path) -> dict:
    with open(path, "rb") as f:
        cfg = tomllib.load(f)
    cfg.setdefault("general", {})
    if not cfg.get("searches"):
        sys.exit("config.toml has no [[searches]] defined.")
    return cfg


def local_now(cfg: dict) -> datetime:
    tzname = cfg["general"].get("timezone", "UTC")
    try:
        from zoneinfo import ZoneInfo
        return datetime.now(ZoneInfo(tzname))
    except Exception:
        return datetime.now(timezone.utc)


# --------------------------------------------------------------------------- #
# State (SQLite)
# --------------------------------------------------------------------------- #
SCHEMA = """
CREATE TABLE IF NOT EXISTS listings (
    id TEXT NOT NULL,
    search TEXT NOT NULL,
    title TEXT,
    price INTEGER,
    url TEXT,
    location TEXT,
    first_seen TEXT,
    last_seen TEXT,
    status TEXT,          -- seed | filtered | pending | assessed | alerted | error
    reason TEXT,
    attempts INTEGER DEFAULT 0,
    assessment TEXT,      -- JSON from the AI
    variant TEXT,
    year INTEGER,
    odometer_km INTEGER,
    deal_score INTEGER,
    alerted_at TEXT,
    PRIMARY KEY (id, search)
);
CREATE TABLE IF NOT EXISTS usage (
    day TEXT PRIMARY KEY,
    searches INTEGER DEFAULT 0,
    items INTEGER DEFAULT 0,
    ai_checks INTEGER DEFAULT 0,
    input_tokens INTEGER DEFAULT 0,
    output_tokens INTEGER DEFAULT 0,
    alerts INTEGER DEFAULT 0
);
CREATE TABLE IF NOT EXISTS meta (key TEXT PRIMARY KEY, value TEXT);
"""


def open_db(path: Path) -> sqlite3.Connection:
    path.parent.mkdir(parents=True, exist_ok=True)
    db = sqlite3.connect(path)
    db.row_factory = sqlite3.Row
    db.executescript(SCHEMA)
    # Columns added after the first version: add them to older databases.
    have = {r["name"] for r in db.execute("PRAGMA table_info(listings)")}
    for col, typ in (("photo", "TEXT"), ("created", "TEXT"), ("found_by", "TEXT"),
                     ("verified_at", "TEXT"), ("misses", "INTEGER DEFAULT 0")):
        if col not in have:
            db.execute(f"ALTER TABLE listings ADD COLUMN {col} {typ}")
    db.commit()
    return db


def bump_usage(db, day: str, **counts) -> None:
    db.execute("INSERT OR IGNORE INTO usage(day) VALUES (?)", (day,))
    for col, n in counts.items():
        db.execute(f"UPDATE usage SET {col} = {col} + ? WHERE day = ?", (n, day))
    db.commit()


def get_usage(db, day: str) -> dict:
    row = db.execute("SELECT * FROM usage WHERE day = ?", (day,)).fetchone()
    return dict(row) if row else {"searches": 0, "items": 0, "ai_checks": 0,
                                  "input_tokens": 0, "output_tokens": 0, "alerts": 0}


def meta_get(db, key, default=None):
    row = db.execute("SELECT value FROM meta WHERE key = ?", (key,)).fetchone()
    return row["value"] if row else default


def meta_set(db, key, value) -> None:
    db.execute("INSERT OR REPLACE INTO meta(key, value) VALUES (?, ?)", (key, str(value)))
    db.commit()


# --------------------------------------------------------------------------- #
# Listings source: ScrapeCreators
# --------------------------------------------------------------------------- #
def sc_get(endpoint: str, params: dict) -> dict:
    key = env("SCRAPECREATORS_API_KEY")
    return http_request("GET", f"{SCRAPECREATORS_BASE}/{endpoint}",
                        headers={"x-api-key": key}, params=params, timeout=90)


def queries_for_run(db, search: dict, backfill: bool) -> list[str]:
    """Main query every run, plus one of the extra queries in rotation (all of them on a backfill)."""
    main = [search["query"]] if search.get("query") else []
    extra = list(search.get("extra_queries", []))
    if not extra:
        return main
    if backfill:
        return main + extra
    key = f"rotation:{search['name']}"
    i = int(meta_get(db, key, 0))
    meta_set(db, key, i + 1)
    every = max(1, int(search.get("extra_every_runs", 1)))  # saves credits
    if i % every:
        return main
    return main + [extra[(i // every) % len(extra)]]


def search_listings(search: dict, pages: int, query: str | None = None) -> tuple[list[dict], int]:
    """Returns (listings, pages actually fetched)."""
    params = {
        "query": query or search.get("query"),
        "lat": search["lat"],
        "lng": search["lng"],
        "radius_km": search.get("radius_km"),
        "min_price": search.get("min_price"),
        "max_price": search.get("max_price"),
        "sort_by": search.get("sort_by", "creation_time_descend"),
        "date_listed": search.get("date_listed"),
        "category_id": search.get("category_id"),
    }
    out, cursor, fetched = [], None, 0
    for _ in range(max(1, pages)):
        if cursor:
            params["cursor"] = cursor
        data = sc_get("search", params)
        fetched += 1
        out.extend(data.get("listings") or [])
        cursor = data.get("cursor")
        if not data.get("has_next_page") or not cursor:
            break
    return out, fetched


def normalize_search_listing(raw: dict) -> dict:
    lid = str(dig(raw, "id", "listing_id", default=""))
    return {
        "id": lid,
        "title": dig(raw, "title", "marketplace_listing_title", default="").strip(),
        "price": to_number(dig(raw, "price.amount", "listing_price.amount",
                               "price.formatted_amount", "price")),
        "url": dig(raw, "url", default=f"https://www.facebook.com/marketplace/item/{lid}/"),
        "location": dig(raw, "location.display_name", "location.city",
                        "location_text", default=""),
        "photo": dig(raw, "primary_photo.url", "primary_photo.image.uri",
                     "primary_listing_photo.image.uri"),
        "created": dig(raw, "creation_time"),
    }


def fetch_item(listing_id: str, url: str | None = None) -> dict:
    params = {"id": listing_id} if listing_id else {"url": url}
    data = sc_get("item", params)
    # Some responses wrap the item; unwrap common shapes.
    for k in ("listing", "item", "data"):
        if isinstance(data.get(k), dict):
            return data[k]
    return data


def fetch_item_with_fallback(listing: dict) -> dict:
    """Full ad details. The provider sometimes says 'not available' for live ads: then try the
    ad's URL, and failing that, judge from what the search already gave us (title, price,
    first photo) rather than leave a possible bargain waiting."""
    try:
        return fetch_item(listing["id"])
    except HttpError as e:
        if e.status != 404:
            raise
    try:
        return fetch_item("", listing["url"])
    except HttpError as e:
        if e.status != 404:
            raise
    return {
        "title": listing.get("title"),
        "price": {"amount": listing.get("price")},
        "location_text": listing.get("location"),
        "photos": [{"url": listing["photo"]}] if listing.get("photo") else [],
        "_limited": True,
        "note": ("Full ad details (description, other photos) could not be fetched. Judge from "
                 "the title, price and first photo only; say so in red_flags, use 'unknown' for "
                 "anything you can't see, and have the seller message ask about it."),
    }


def item_description(item: dict) -> str:
    d = dig(item, "description", "redacted_description", "listing_description",
            "marketplace_listing_description", default="")
    if isinstance(d, dict):
        d = d.get("text") or json.dumps(d)
    return str(d).strip()


def item_photo_urls(item: dict) -> list[str]:
    urls = []
    for p in item.get("photos") or item.get("images") or []:
        if isinstance(p, str):
            urls.append(p)
        elif isinstance(p, dict):
            u = dig(p, "url", "image.uri", "uri")
            if u:
                urls.append(u)
    return urls


def item_extra_details(item: dict) -> str:
    """Everything else the API returned (vehicle fields etc.), compact, for the AI."""
    skip = {"photos", "images", "description", "redacted_description", "seller",
            "success", "credits_remaining", "credits_charged"}
    extra = {k: v for k, v in item.items() if k not in skip and v not in (None, "", [], {})}
    text = json.dumps(extra, ensure_ascii=False, default=str)
    return text[:3000]


# --------------------------------------------------------------------------- #
# Cheap rule-based pre-filter (no AI, no credits)
# --------------------------------------------------------------------------- #
YEAR_RE = re.compile(r"\b(19[89]\d|20[0-3]\d)\b")


def prefilter(listing: dict, search: dict) -> tuple[bool, str]:
    title = (listing.get("title") or "").lower()
    must = [w.lower() for w in search.get("title_must_include_any", [])]
    if must and not any(w in title for w in must):
        return False, "title missing required word"
    for group in search.get("title_require_groups", []):  # title must hit one word from EVERY group
        if not any(w.lower() in title for w in group):
            return False, "title missing required word"
    for bad in search.get("title_exclude", []):
        if bad.lower() in title:
            return False, f"title contains '{bad}'"
    for combo in search.get("title_exclude_all_of", []):
        if all(w.lower() in title for w in combo):
            return False, "title says " + " + ".join(combo)
    price = listing.get("price")
    if price is not None:
        if search.get("min_price") and price < search["min_price"]:
            return False, "price below minimum (likely parts/swap/placeholder)"
        if search.get("max_price") and price > search["max_price"]:
            return False, "price above maximum"
    m = YEAR_RE.search(title)
    if m:
        year = int(m.group(1))
        if search.get("year_min") and year < search["year_min"]:
            return False, f"year {year} too old"
        if search.get("year_max") and year > search["year_max"]:
            return False, f"year {year} too new"
    return True, "passed"


# --------------------------------------------------------------------------- #
# AI assessment (Claude reads the ad + looks at the photos)
# --------------------------------------------------------------------------- #
def sniff_media_type(data: bytes, header: str) -> str | None:
    if data[:3] == b"\xff\xd8\xff":
        return "image/jpeg"
    if data[:8] == b"\x89PNG\r\n\x1a\n":
        return "image/png"
    if data[:4] == b"RIFF" and data[8:12] == b"WEBP":
        return "image/webp"
    if data[:4] == b"GIF8":
        return "image/gif"
    h = (header or "").split(";")[0].strip().lower()
    return h if h in ("image/jpeg", "image/png", "image/webp", "image/gif") else None


def download_photos(urls: list[str], limit: int) -> list[tuple[str, str]]:
    """Returns [(media_type, base64_data)] for up to `limit` photos."""
    out = []
    for u in urls[:limit]:
        try:
            body, ctype = http_request("GET", u, raw=True, timeout=30, retries=2)
        except Exception as e:  # one bad photo shouldn't sink the listing
            log(f"  photo download failed: {e}")
            continue
        mt = sniff_media_type(body, ctype)
        if not mt or len(body) > 4_500_000:
            continue
        out.append((mt, base64.b64encode(body).decode()))
    return out


def build_tool(variants: list[str]) -> dict:
    return {
        "name": "report_listing",
        "description": "Report your assessment of this marketplace listing.",
        "input_schema": {
            "type": "object",
            "properties": {
                "matches_target": {
                    "type": "boolean",
                    "description": "True only if this is the item the buyer's brief describes "
                                   "(right model/generation/engine etc.). False for wanted ads, "
                                   "wrong model, or wrong engine, and for parts unless the "
                                   "brief is itself for a part.",
                },
                "mismatch_reason": {"type": "string",
                                    "description": "If matches_target is false or uncertain, why."},
                "variant": {"type": "string", "enum": variants + ["unknown"],
                            "description": "Which variant this is. Use 'unknown' unless the "
                                           "evidence is clear."},
                "variant_confidence": {"type": "string", "enum": ["high", "medium", "low"]},
                "variant_evidence": {"type": "string",
                                     "description": "What you saw/read that decides the variant, "
                                                    "citing photo numbers, e.g. 'Photo 4: no "
                                                    "transfer lever beside gear stick'."},
                "cab_style": {"type": "string",
                              "enum": ["single", "extra", "dual", "not applicable", "unknown"],
                              "description": "Ute/pickup cab style if relevant; 'not applicable' for cars."},
                "year": {"type": ["integer", "null"]},
                "odometer_km": {"type": ["integer", "null"]},
                "transmission": {"type": "string", "enum": ["manual", "automatic", "unknown"]},
                "condition_notes": {"type": "string",
                                    "description": "Short notes on visible condition, mods, damage."},
                "estimated_fair_price": {"type": ["integer", "null"],
                                         "description": "Your estimate of a fair private-sale "
                                                        "price in local currency."},
                "deal_score": {"type": "integer", "minimum": 1, "maximum": 10,
                               "description": "10 = exceptional bargain, 5 = fair market price, "
                                              "1 = badly overpriced."},
                "deal_reasoning": {"type": "string", "description": "One or two sentences."},
                "scam_risk": {"type": "string", "enum": ["low", "medium", "high"]},
                "red_flags": {"type": "array", "items": {"type": "string"}},
                "seller_message": {"type": "string",
                                   "description": "A short, friendly, natural opening message to "
                                                  "the seller in Australian English. If the "
                                                  "variant is unknown, ask about it. Don't "
                                                  "lowball in the first message. Under 300 chars."},
            },
            "required": ["matches_target", "variant", "variant_confidence", "variant_evidence",
                         "transmission", "deal_score", "deal_reasoning", "scam_risk",
                         "red_flags", "seller_message"],
        },
    }


def comparables_text(db, search_name: str, exclude_id: str) -> str:
    rows = db.execute(
        """SELECT year, variant, odometer_km, price, title FROM listings
           WHERE search = ? AND id != ? AND assessment IS NOT NULL
             AND json_extract(assessment, '$.matches_target') = 1 AND price IS NOT NULL
           ORDER BY last_seen DESC LIMIT 40""", (search_name, exclude_id)).fetchall()
    if not rows:
        return "(none recorded yet)"
    lines = []
    for r in rows:
        km = f"{r['odometer_km']:,} km" if r["odometer_km"] else "km ?"
        lines.append(f"- {r['year'] or '?'} | {r['variant'] or '?'} | {km} | ${r['price']:,}")
    return "\n".join(lines)


def ask_claude(model: str, system: str, content: list, tool: dict, max_tokens: int = 1500):
    """Call Claude with one tool; return (tool_input or None, usage, text)."""
    body = {
        "model": model,
        "max_tokens": max_tokens,
        "system": system,
        "tools": [tool],
        "tool_choice": {"type": "auto"},
        "messages": [{"role": "user", "content": content}],
    }
    resp = http_request("POST", ANTHROPIC_URL, json_body=body, timeout=120, headers={
        "x-api-key": env("ANTHROPIC_API_KEY"),
        "anthropic-version": "2023-06-01",
    })
    usage = resp.get("usage", {})
    texts = []
    for block in resp.get("content", []):
        if block.get("type") == "tool_use" and block.get("name") == tool["name"]:
            return block["input"], usage, ""
        if block.get("type") == "text":
            texts.append(block.get("text", ""))
    joined = "\n".join(texts)
    m = re.search(r"\{.*\}", joined, re.S)  # fallback: JSON written as text
    if m:
        try:
            return json.loads(m.group(0)), usage, joined
        except json.JSONDecodeError:
            pass
    return None, usage, joined


SCREEN_TOOL = {
    "name": "screen_listing",
    "description": "Quick first-pass verdict on whether this ad could be what the buyer wants.",
    "input_schema": {
        "type": "object",
        "properties": {
            "plausible": {"type": "boolean",
                          "description": "false ONLY if the title/photo clearly show it is not what "
                                         "the buyer wants. When in doubt, true."},
            "reason": {"type": "string", "description": "One short sentence."},
        },
        "required": ["plausible", "reason"],
    },
}


def screen_listing(cfg: dict, search: dict, listing: dict) -> tuple[bool, str, dict]:
    """Cheap check on the title + first photo, so obvious misses don't cost a full check."""
    g = cfg["general"]
    photos = download_photos([listing["photo"]], 1) if listing.get("photo") else []
    if not photos:
        return True, "no photo to pre-check", {}
    system = f"""You do a quick first-pass filter of Facebook Marketplace ads for one buyer in {search.get('region_name') or g.get('region_name', 'their area')}.
You see only the ad's title, asking price and first photo.

=== BUYER'S BRIEF ===
{search.get('brief', '').strip()}

Answer plausible=false ONLY when what you can actually see or read clearly rules the ad out
(for example: the photo clearly shows a dual cab when only single cabs are wanted, a clearly
different model, a badge for a rejected engine, a wanted/parts/wrecking ad - unless the brief
itself is for a part, in which case judge the part). If the photo
doesn't show enough, or you are at all unsure, answer plausible=true. Call screen_listing once."""
    mt, b64 = photos[0]
    content = [
        {"type": "text", "text": f"Title: {listing.get('title')}\nAsking price: "
                                 f"{('$' + format(listing['price'], ',')) if listing.get('price') is not None else 'not stated'}"},
        {"type": "image", "source": {"type": "base64", "media_type": mt, "data": b64}},
    ]
    out, usage, _ = ask_claude(g.get("screen_model", "claude-haiku-5-5"), system, content,
                               SCREEN_TOOL, max_tokens=300)
    if not out or "plausible" not in out:
        return True, "pre-check inconclusive", usage
    return bool(out["plausible"]), str(out.get("reason", "")), usage


def assess_listing(cfg: dict, search: dict, listing: dict, item: dict, comparables: str,
                   today: str) -> tuple[dict, dict]:
    g = cfg["general"]
    variants = search.get("variants", [])
    photos = download_photos(item_photo_urls(item) or
                             ([listing["photo"]] if listing.get("photo") else []),
                             int(g.get("max_photos", 10)))

    system = f"""You are an expert used-goods and used-vehicle buyer's agent working for one buyer in {search.get('region_name') or g.get('region_name', 'their area')}.
You are shown a Facebook Marketplace listing: its text and its photos (numbered in order).
Judge it strictly against the buyer's brief. Be evidence-based: say what you actually see or read.
Never decide the variant from one weak cue; if the photos and text don't show it clearly, answer "unknown".
Today's date is {today}. You MUST answer by calling the report_listing tool exactly once,
with no other reply.

=== BUYER'S BRIEF ===
{search.get('brief', '').strip()}

=== HOW TO TELL THE VARIANTS APART ===
{search.get('variant_guide', '(no variants)').strip()}

=== PRICING CONTEXT ===
{search.get('deal_context', '').strip()}

Asking prices of similar listings this tool has seen recently (asking, not sold, prices):
{comparables}
"""

    details = f"""LISTING
Title: {listing.get('title')}
Asking price: {('$' + format(listing['price'], ',')) if listing.get('price') is not None else 'not stated'}
Location: {listing.get('location') or '?'}
URL: {listing.get('url')}

Description:
{item_description(item) or '(no description)'}

Other listing fields from the API:
{item_extra_details(item)}

{len(photos)} photo(s) follow."""

    content = [{"type": "text", "text": details}]
    for i, (mt, b64) in enumerate(photos, 1):
        content.append({"type": "text", "text": f"Photo {i}:"})
        content.append({"type": "image", "source": {"type": "base64", "media_type": mt, "data": b64}})

    result, usage, text = ask_claude(g.get("model", "claude-sonnet-5-5"), system, content,
                                     build_tool(variants))
    if not result or "matches_target" not in result:
        raise RuntimeError("AI response did not include an assessment: " + text[:200])
    result["_photos_checked"] = len(photos)
    return result, usage


def brief_id(search: dict) -> str:
    """Fingerprint of what the AI was asked. Checks are only shared between searches when they
    were made under exactly the same instructions."""
    text = "|".join(str(search.get(k, "")) for k in ("brief", "variant_guide", "variants"))
    return hashlib.sha1(text.encode()).hexdigest()[:12]


def apply_ad_words(a: dict, listing: dict, item: dict | None, search: dict) -> dict:
    """If the ad's own title/description names the variant (e.g. "4x4" or "2WD") and the AI
    was unsure or disagreed without high confidence, go with the ad's words.
    config: variant_words = { "4WD" = [...], "2WD" = [...] }"""
    words = search.get("variant_words") or {}
    if not words or not a.get("matches_target"):
        return a
    text = " " + (listing.get("title") or "") + " " + (item_description(item) if item else "") + " "
    text = re.sub(r"[^a-z0-9/+-]+", " ", text.lower())
    hits = [v for v, ws in words.items()
            if any(re.search(r"(?<![a-z0-9])" + re.escape(w.lower()) + r"(?![a-z0-9])", text) for w in ws)]
    if len(hits) == 1:
        v = hits[0]
        if a.get("variant") != v and (a.get("variant") == "unknown" or a.get("variant_confidence") != "high"):
            a = dict(a)
            a["ai_variant"] = a.get("variant")
            a["variant"], a["variant_confidence"] = v, "high"
            a["variant_evidence"] = f"The ad itself says {v}. " + (a.get("variant_evidence") or "")
    return a


def decide(assessment: dict, listing: dict, search: dict) -> tuple[bool, str]:
    if not assessment.get("matches_target"):
        return False, "not the target item: " + (assessment.get("mismatch_reason") or "")
    rules = search.get("rules", {})
    variant = assessment.get("variant", "unknown")
    rule = rules.get(variant)
    if (variant == "unknown" and assessment.get("cab_style") in ("extra", "dual")
            and "unknown_multicab" in rules):
        rule = rules["unknown_multicab"]  # only a match if it turns out 2WD
    if rule is None:
        return False, f"variant {variant} not wanted"
    allowed_cabs = search.get("allowed_cabs", {}).get(variant)
    if allowed_cabs and assessment.get("cab_style") not in (None, "unknown", "not applicable") \
            and assessment.get("cab_style") not in allowed_cabs:
        return False, f"{variant} {assessment.get('cab_style')} cab not wanted"
    price = listing.get("price")
    if price is not None and rule.get("max_price") and price > rule["max_price"]:
        return False, f"{variant} over max price ${rule['max_price']:,}"
    if price is not None and rule.get("min_price") and price < rule["min_price"]:
        return False, f"{variant} under ${rule['min_price']:,}: covered by another search"
    score = int(assessment.get("deal_score", 0))
    if score < int(rule.get("min_deal_score", 1)):
        return False, f"{variant} deal score {score} below {rule.get('min_deal_score')}"
    if assessment.get("scam_risk") == "high" and not search.get("alert_high_scam_risk", False):
        return False, "high scam risk"
    return True, f"{variant} score {score}"


# --------------------------------------------------------------------------- #
# Telegram
# --------------------------------------------------------------------------- #
def tg(method: str, payload: dict | None = None, files: dict | None = None):
    token = env("TELEGRAM_BOT_TOKEN")
    url = TELEGRAM_BASE.format(token=token, method=method)
    if files:
        boundary = uuid.uuid4().hex
        parts = []
        for k, v in (payload or {}).items():
            v = json.dumps(v) if isinstance(v, (dict, list)) else str(v)
            parts.append(f'--{boundary}\r\nContent-Disposition: form-data; name="{k}"\r\n\r\n{v}\r\n'.encode())
        for k, (fname, blob, mt) in files.items():
            parts.append(f'--{boundary}\r\nContent-Disposition: form-data; name="{k}"; '
                         f'filename="{fname}"\r\nContent-Type: {mt}\r\n\r\n'.encode() + blob + b"\r\n")
        parts.append(f"--{boundary}--\r\n".encode())
        return http_request("POST", url, data=b"".join(parts), timeout=60, headers={
            "Content-Type": f"multipart/form-data; boundary={boundary}"})
    return http_request("POST", url, json_body=payload or {}, timeout=60)


def esc(s) -> str:
    return html.escape(str(s or ""), quote=False)


def deal_verdict(score) -> str:
    s = int(score or 0)
    return "Great deal" if s >= 7 else "Fair price" if s >= 5 else "Overpriced"


def format_alert(listing: dict, a: dict, search: dict) -> tuple[str, str]:
    variant = a.get("variant", "unknown")
    conf = a.get("variant_confidence", "")
    head = {"unknown": "❓ Version unclear"}.get(variant, f"✅ {variant} ({conf} confidence)")
    price = f"${listing['price']:,}" if listing.get("price") is not None else "Price not stated"
    fair = f" · AI fair price ~${a['estimated_fair_price']:,}" if a.get("estimated_fair_price") else ""
    facts = " · ".join(x for x in [
        str(a["year"]) if a.get("year") else None,
        f"{a['odometer_km']:,} km" if a.get("odometer_km") else None,
        a.get("transmission") if a.get("transmission") not in (None, "unknown") else None,
        listing.get("location") or None,
    ] if x)
    flags = a.get("red_flags") or []
    lines = [
        f"🚨 <b>{esc((search.get('variant_labels') or {}).get(variant) or search.get('label') or search['name'])}</b> · <b>{deal_verdict(a.get('deal_score'))}</b> ({a.get('deal_score')}/10)",
        f"<b>{esc(listing.get('title'))}</b>",
        f"🔗 <a href=\"{esc(listing.get('url'))}\">Open the ad on Facebook</a>",
        f"💰 {price}{fair}",
        f"📍 {esc(facts)}" if facts else None,
        f"{head}: {esc(a.get('variant_evidence'))}",
        f"💡 {esc(a.get('deal_reasoning'))}",
        (f"⚠️ {esc('; '.join(flags))}" if flags else None),
        (f"🛑 Scam risk: {esc(a.get('scam_risk'))}" if a.get("scam_risk") != "low" else None),
    ]
    caption = "\n".join(l for l in lines if l)
    if len(caption) > 1000:  # Telegram caption limit is 1024
        caption = re.sub(r"&[a-z]*$", "", caption[:990]) + "…"
    msg = (f"✉️ Tap to copy, then paste to the seller:\n<code>{esc(a.get('seller_message'))}</code>"
           f"\n\n🔗 {esc(listing.get('url'))}")
    return caption, msg


def send_alert(listing: dict, a: dict, search: dict, photo: tuple[str, str] | None) -> None:
    chat = env("TELEGRAM_CHAT_ID")
    caption, msg = format_alert(listing, a, search)
    buttons = {"inline_keyboard": [[{"text": "Open listing", "url": listing["url"]}]]}
    sent = False
    if photo:
        mt, b64 = photo
        ext = mt.split("/")[-1]
        try:
            tg("sendPhoto", {"chat_id": chat, "caption": caption, "parse_mode": "HTML",
                             "reply_markup": buttons},
               files={"photo": (f"listing.{ext}", base64.b64decode(b64), mt)})
            sent = True
        except Exception as e:
            log(f"  photo alert failed, sending text instead: {e}")
    if not sent:
        tg("sendMessage", {"chat_id": chat, "text": caption, "parse_mode": "HTML",
                           "reply_markup": buttons, "disable_web_page_preview": False})
    tg("sendMessage", {"chat_id": chat, "text": msg, "parse_mode": "HTML"})


# --------------------------------------------------------------------------- #
# Main cycle
# --------------------------------------------------------------------------- #
def upsert_seen(db, search_name: str, l: dict, status: str, reason: str, now: str,
                query: str = "") -> None:
    db.execute(
        """INSERT INTO listings(id, search, title, price, url, location, first_seen, last_seen,
                                status, reason, photo, created, found_by)
           VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?)
           ON CONFLICT(id, search) DO UPDATE SET
             title=excluded.title, price=excluded.price, last_seen=excluded.last_seen,
             status=excluded.status, reason=excluded.reason""",
        (l["id"], search_name, l["title"], l["price"], l["url"], l["location"], now, now,
         status, reason, l.get("photo"), l.get("created"), query))


def run_once(cfg: dict, db, dry_run: bool = False, backfill_pages: int = 0,
             max_checks: int | None = None) -> dict:
    g = cfg["general"]
    now_local = local_now(cfg)
    today = now_local.strftime("%Y-%m-%d")
    now = now_local.isoformat(timespec="seconds")
    stats = {"new": 0, "filtered": 0, "queued": 0, "assessed": 0, "alerts": 0, "errors": 0}

    # 0a) One-time: hand listings over from another search when one search is split in two
    #     (config: migrate_from, migrate_move_variants, migrate_copy_variants, migrate_token)
    for search in cfg["searches"]:
        token, src = search.get("migrate_token"), search.get("migrate_from")
        key = f"migrate:{search['name']}"
        if token and src and meta_get(db, key) != token:
            cols = [r["name"] for r in db.execute("PRAGMA table_info(listings)")]
            sel = ", ".join("?" if c == "search" else c for c in cols)
            moved = copied = 0
            for v in search.get("migrate_move_variants", []):
                for r in db.execute("SELECT id FROM listings WHERE search=? AND variant=?", (src, v)).fetchall():
                    db.execute(f"INSERT OR REPLACE INTO listings ({', '.join(cols)}) "
                               f"SELECT {sel} FROM listings WHERE id=? AND search=?", (search["name"], r["id"], src))
                    db.execute("DELETE FROM listings WHERE id=? AND search=?", (r["id"], src))
                    moved += 1
            for v in search.get("migrate_copy_variants", []):
                cur = db.execute(f"INSERT OR IGNORE INTO listings ({', '.join(cols)}) "
                                 f"SELECT {sel} FROM listings WHERE search=? AND variant=?", (search["name"], src, v))
                copied += cur.rowcount
            meta_set(db, key, token)
            meta_set(db, f"searched:{search['name']}", today)   # history came across: no first-run sweep
            log(f"Moved {moved} and copied {copied} listings from '{src}' to '{search['name']}'")

    # 0) One-time re-check after a search's rules were widened (config: requeue_token)
    for search in cfg["searches"]:
        token = search.get("requeue_token")
        key = f"requeue:{search['name']}"
        if token and meta_get(db, key) != token:
            n = 0
            max_age = search.get("requeue_max_age_days")
            since = (now_local - timedelta(days=float(max_age))).isoformat(timespec="seconds") if max_age else ""
            for r in db.execute("SELECT * FROM listings WHERE search=? AND status IN ('assessed','filtered') "
                                "AND COALESCE(last_seen, '') >= ?", (search["name"], since)).fetchall():
                if r["status"] == "assessed":
                    a = json.loads(r["assessment"]) if r["assessment"] else {}
                    if a.get("matches_target") and not search.get("requeue_matches"):
                        continue
                    words = search.get("requeue_reason_words")
                    if words and not any(w in (r["reason"] or "").lower() for w in words):
                        continue
                    if search.get("requeue_old_checks_only") and (a.get("_brief") == brief_id(search)
                                                                  or a.get("matches_target")):
                        continue
                else:
                    ok, _ = prefilter({"title": r["title"], "price": r["price"]}, search)
                    if not ok:
                        continue
                db.execute("UPDATE listings SET status='pending', attempts=0, reason='re-check: rules widened' "
                           "WHERE id=? AND search=?", (r["id"], r["search"]))
                n += 1
            meta_set(db, key, token)
            log(f"Re-queued {n} listings for '{search['name']}' after rule change")

    # 0b) One-time: drop queued listings that a tightened title filter now rules out (config: refilter_token)
    for search in cfg["searches"]:
        token = search.get("refilter_token")
        key = f"refilter:{search['name']}"
        if token and meta_get(db, key) != token:
            n = 0
            for r in db.execute("SELECT id, title, price FROM listings WHERE search=? AND status='pending'",
                                (search["name"],)).fetchall():
                ok, why = prefilter({"title": r["title"], "price": r["price"]}, search)
                if not ok:
                    db.execute("UPDATE listings SET status='filtered', reason=? WHERE id=? AND search=?",
                               (why, r["id"], search["name"]))
                    n += 1
            meta_set(db, key, token)
            log(f"Dropped {n} queued listings for '{search['name']}' after filter tightened")

    # 1) Find new listings
    for search in cfg["searches"]:
        name = search["name"]
        first_run = (meta_get(db, f"searched:{name}") is None and
                     db.execute("SELECT 1 FROM listings WHERE search = ? LIMIT 1",
                                (name,)).fetchone() is None)
        every = max(1, int(search.get("run_every_runs", 1)))  # search less often to save credits
        if every > 1 and not first_run and not backfill_pages:
            key = f"runcount:{name}"
            i = int(meta_get(db, key, 0))
            meta_set(db, key, i + 1)
            if i % every:
                continue
        group = search.get("dedupe_group")
        group_names = [s["name"] for s in cfg["searches"]
                       if group and s.get("dedupe_group") == group and s["name"] != name]
        if backfill_pages:
            pages = backfill_pages
        else:
            pages = int(search.get("first_run_pages", 2) if first_run else search.get("pages", 1))
        raw = []
        for q in queries_for_run(db, search, backfill=bool(backfill_pages) or first_run):
            try:
                got, fetched = search_listings(search, pages, q)
            except Exception as e:
                log(f"Search '{q}' failed: {e}")
                stats["errors"] += 1
                continue
            bump_usage(db, today, searches=fetched)
            raw.extend((r, q) for r in got)
        log(f"Searched {name}: {len(raw)} results")
        if first_run:
            meta_set(db, f"searched:{name}", today)  # no more full first-run sweeps, even if nothing was found

        for r, q in raw:
            l = normalize_search_listing(r)
            if not l["id"]:
                continue
            if group_names and db.execute(
                    f"SELECT 1 FROM listings WHERE id=? AND search IN ({','.join('?' * len(group_names))})",
                    (l["id"], *group_names)).fetchone():
                continue  # already found by another city's search in the same group
            row = db.execute("SELECT status, price, assessment FROM listings WHERE id=? AND search=?",
                             (l["id"], name)).fetchone()
            if row:
                db.execute("UPDATE listings SET last_seen=?, photo=COALESCE(photo, ?) "
                           "WHERE id=? AND search=?", (now, l.get("photo"), l["id"], name))
                # Still showing in search results, so it isn't sold: check it again.
                if row["status"] in ("gone", "error"):
                    db.execute("UPDATE listings SET status='pending', attempts=0, "
                               "reason='still listed, re-checking' WHERE id=? AND search=?",
                               (l["id"], name))
                    stats["queued"] += 1
                    continue
                # Re-check a listing if its price has dropped enough.
                old, new = row["price"], l["price"]
                drop = float(search.get("recheck_on_price_drop_pct", 0))
                was_target = row["assessment"] and json.loads(row["assessment"]).get("matches_target")
                if (drop and old and new and new <= old * (1 - drop / 100)
                        and row["status"] in ("assessed", "alerted") and was_target):
                    log(f"  price drop ${old:,} -> ${new:,}: re-checking")
                    db.execute("UPDATE listings SET price=?, status='pending', attempts=0, "
                               "reason='price drop' WHERE id=? AND search=?", (new, l["id"], name))
                    stats["queued"] += 1
                continue

            stats["new"] += 1
            if first_run and not g.get("alert_on_first_run", True):
                upsert_seen(db, name, l, "seed", "existed before first run", now)
                continue
            ok, why = prefilter(l, search)
            upsert_seen(db, name, l, "pending" if ok else "filtered", why, now, q)
            stats["queued" if ok else "filtered"] += 1
        db.commit()

    # 2) Assess queued listings with the AI (bounded by per-run and per-day limits)
    per_run = int(g.get("max_ai_checks_per_run", 8))
    per_day = int(g.get("max_ai_checks_per_day", 40))
    if max_checks and max_checks > per_run:  # a manual "catch up" run may do more
        per_day += max_checks - per_run
        per_run = max_checks
    searches = {s["name"]: s for s in cfg["searches"]}

    def siblings(search):
        grp = search.get("share_group")
        return [n for n, x in searches.items() if grp and x.get("share_group") == grp and n != search["name"]]

    def sibling_alerted(row_id, search):
        sib = siblings(search)
        if not sib:
            return False
        return db.execute(f"SELECT 1 FROM listings WHERE id=? AND status='alerted' AND search IN ({','.join('?'*len(sib))})",
                          (row_id, *sib)).fetchone() is not None

    def hand_over(row_id, a, listing, search):
        """The AI says this ad is the other kind (e.g. a 4x4 found by the 2WD search): add it to the
        sibling search that wants it, so it's judged by that search's rules in this same run."""
        for name in siblings(search):
            sib = searches[name]
            if a.get("variant") in (None, "unknown") or a.get("variant") not in sib.get("rules", {}):
                continue
            if listing.get("price") is not None and sib.get("max_price") and listing["price"] > sib["max_price"]:
                continue
            if db.execute("SELECT 1 FROM listings WHERE id=? AND search=?", (row_id, name)).fetchone():
                continue
            src = db.execute("SELECT * FROM listings WHERE id=? AND search=?", (row_id, search["name"])).fetchone()
            cols = [r["name"] for r in db.execute("PRAGMA table_info(listings)")]
            vals = [name if c == "search" else ("pending" if c == "status" else src[c]) for c in cols]
            db.execute(f"INSERT INTO listings ({', '.join(cols)}) VALUES ({', '.join('?'*len(cols))})", vals)

    def settle(row, a, src_reason, photo_url):
        """Use an assessment for this search's row: decide with THIS search's rules, alert if wanted."""
        search = searches[row["search"]]
        listing = {k: row[k] for k in ("id", "title", "price", "url", "location", "photo")}
        if a.get("screened"):
            db.execute("UPDATE listings SET status='assessed', reason=?, assessment=? WHERE id=? AND search=?",
                       (src_reason, json.dumps(a), row["id"], row["search"]))
            return "assessed", src_reason
        alert, why = decide(a, listing, search)
        status = "assessed"
        if alert and sibling_alerted(row["id"], search):
            alert, why = False, why + " (already sent by the other search)"
        if alert:
            try:
                photos = download_photos([photo_url], 1) if photo_url else []
                if dry_run:
                    log("  [dry run] would alert:\n" + "\n".join(format_alert(listing, a, search)))
                else:
                    send_alert(listing, a, search, photos[0] if photos else None)
                    bump_usage(db, today, alerts=1)
                status = "alerted"
                stats["alerts"] += 1
            except Exception as e:
                log(f"  alert failed for {row['id']}: {e}")
        db.execute("""UPDATE listings SET status=?, reason=?, assessment=?, variant=?, year=?, odometer_km=?,
                      deal_score=?, alerted_at=?, photo=COALESCE(photo, ?) WHERE id=? AND search=?""",
                   (status, why, json.dumps(a), a.get("variant"), a.get("year"), a.get("odometer_km"),
                    a.get("deal_score"), now if status == "alerted" else None, photo_url,
                    row["id"], row["search"]))
        return status, why

    def share_from_siblings():
        n = 0
        for name, search in searches.items():
            sib = siblings(search)
            if not sib:
                continue
            marks_ = ",".join("?" * len(sib))
            for r in db.execute("SELECT * FROM listings WHERE search=? AND status='pending'", (name,)).fetchall():
                src = db.execute(
                    f"SELECT * FROM listings WHERE id=? AND search IN ({marks_}) AND assessment IS NOT NULL "
                    "AND status IN ('assessed','alerted') AND (price IS ? OR price=?) "
                    "ORDER BY rowid DESC LIMIT 1", (r["id"], *sib, r["price"], r["price"])).fetchone()
                if not src:
                    continue
                a_src = json.loads(src["assessment"])
                if a_src.get("_brief") != brief_id(search):
                    continue   # made under different instructions (e.g. old rules): check it fresh
                status, why = settle(dict(r), a_src, src["reason"], src["photo"])
                log(f"  shared check for listing {r['id']} ({name}): {status} ({why})")
                n += 1
        db.commit()
        return n

    # One-time: re-apply rules to ads the AI already judged as the right vehicle, after the rules
    # changed (config: redecide_token). Free: no new AI check. Only alerts on ads seen in the last 2 days.
    for name, search in searches.items():
        token, key = search.get("redecide_token"), f"redecide:{name}"
        if not token or meta_get(db, key) == token:
            continue
        recent = (now_local - timedelta(hours=48)).isoformat(timespec="seconds")
        n = 0
        for r in db.execute("SELECT * FROM listings WHERE search=? AND status='assessed' AND assessment IS NOT NULL",
                            (name,)).fetchall():
            a = json.loads(r["assessment"])
            if not a.get("matches_target") or a.get("screened"):
                continue
            a = apply_ad_words(a, dict(r), None, search)
            if (r["last_seen"] or "") < recent:
                ok, why = decide(a, dict(r), search)
                db.execute("UPDATE listings SET reason=?, assessment=?, variant=? WHERE id=? AND search=?",
                           (why + ("" if not ok else " (older ad, no alert sent)"), json.dumps(a),
                            a.get("variant"), r["id"], name))
            else:
                settle(dict(r), a, r["reason"], r["photo"])
            n += 1
        meta_set(db, key, token)
        db.commit()
        log(f"Re-applied rules to {n} earlier checks for '{name}'")

    share_from_siblings()
    marks = ",".join("?" * len(searches))
    rows = db.execute(
        f"SELECT * FROM listings WHERE status='pending' AND search IN ({marks}) "
        "ORDER BY first_seen DESC, rowid DESC", tuple(searches)).fetchall()
    # Take turns between searches so one busy search can't starve the other.
    by_search: dict[str, list] = {}
    for r in rows:
        by_search.setdefault(r["search"], []).append(r)
    queue = []
    while any(by_search.values()):
        for k in list(by_search):
            if by_search[k]:
                queue.append(by_search[k].pop(0))
    # An ad found by two searches that share a brief is checked once; the other copy reuses it.
    seen_ids, deduped = set(), []
    for r in queue:
        grp = searches[r["search"]].get("share_group")
        key = (grp, r["id"]) if grp else None
        if key and key in seen_ids:
            continue
        if key:
            seen_ids.add(key)
        deduped.append(r)
    queue = deduped
    allowed = max(0, min(per_run, per_day - get_usage(db, today)["ai_checks"]))
    if len(queue) > allowed:
        log(f"{len(queue) - allowed} listings left for later runs (limits).")
    queue = queue[:allowed]
    comps = {name: comparables_text(db, name, "") for name in searches}

    def work(row: dict) -> dict:
        search = searches[row["search"]]
        listing = {k: row[k] for k in ("id", "title", "price", "url", "location", "photo")}
        res = {"screen_usage": {}}
        if search.get("quick_screen", True):
            ok, why, u = screen_listing(cfg, search, listing)
            res["screen_usage"] = u
            if not ok:
                res.update(kind="screened", reason=why)
                return res
        item = fetch_item_with_fallback(listing)
        if item.get("_limited"):
            seen = datetime.fromisoformat(row["last_seen"]) if row.get("last_seen") else None
            if not seen or (datetime.now(seen.tzinfo) - seen) > timedelta(hours=3):
                # Not in recent search results either: most likely sold, don't alert on old data.
                raise HttpError(404, "not found and not seen in recent searches", listing["url"])
        listing["price"] = to_number(dig(item, "price.amount")) or listing["price"]
        listing["location"] = dig(item, "location_text") or listing["location"]
        a, usage = assess_listing(cfg, search, listing, item, comps[row["search"]], today)
        a = apply_ad_words(a, listing, item, search)
        a["_brief"] = brief_id(search)
        res.update(kind="assessed", a=a, usage=usage, item=item, listing=listing)
        return res

    def fail(row, attempts_add: int, status_if_max: str, reason: str):
        attempts = row["attempts"] + attempts_add
        status = status_if_max if attempts >= MAX_ATTEMPTS else "pending"
        db.execute("UPDATE listings SET attempts=?, status=?, reason=? WHERE id=? AND search=?",
                   (attempts, status, reason[:300], row["id"], row["search"]))

    from concurrent.futures import ThreadPoolExecutor, as_completed
    with ThreadPoolExecutor(max_workers=max(1, int(g.get("parallel_checks", 4)))) as pool:
        futures = {pool.submit(work, dict(r)): r for r in queue}
        for fut in as_completed(futures):
            row = futures[fut]
            try:
                res = fut.result()
            except HttpError as e:
                if e.status == 404:
                    # The data provider sometimes says "not available" for ads that are still
                    # up, so only call it sold after several misses in a row.
                    fail(row, 1, "gone", "details not available yet, retrying")
                    if row["attempts"] + 1 >= MAX_ATTEMPTS:
                        db.execute("UPDATE listings SET reason='listing removed' WHERE id=? AND search=?",
                                   (row["id"], row["search"]))
                elif e.status in (401, 402, 403, 429):  # out of credits / bad key: no retry burnt
                    log(f"  service unavailable ({e.status}); will retry next run")
                    stats["errors"] += 1
                else:
                    fail(row, 1, "error", str(e))
                    log(f"  error on listing {row['id']}: {e}")
                    stats["errors"] += 1
                db.commit()
                continue
            except Exception as e:
                fail(row, 1, "error", str(e))
                log(f"  error on listing {row['id']}: {e}")
                stats["errors"] += 1
                db.commit()
                continue

            su = res.get("screen_usage") or {}
            if su:
                bump_usage(db, today, input_tokens=su.get("input_tokens", 0),
                           output_tokens=su.get("output_tokens", 0))
            if res["kind"] == "screened":
                a = {"matches_target": False, "mismatch_reason": "Quick check: " + res["reason"],
                     "screened": True, "_brief": brief_id(searches[row["search"]])}
                db.execute("UPDATE listings SET status='assessed', reason=?, assessment=? "
                           "WHERE id=? AND search=?",
                           ("quick check: " + res["reason"], json.dumps(a), row["id"], row["search"]))
                stats["screened"] = stats.get("screened", 0) + 1
                log(f"  quick-checked listing {row['id']}: not a match ({res['reason']})")
                db.commit()
                continue

            a, usage, item, listing = res["a"], res["usage"], res["item"], res["listing"]
            search = searches[row["search"]]
            bump_usage(db, today, items=1, ai_checks=1,
                       input_tokens=usage.get("input_tokens", 0),
                       output_tokens=usage.get("output_tokens", 0))
            stats["assessed"] += 1
            alert, why = decide(a, listing, search)
            status = "assessed"
            if alert and sibling_alerted(row["id"], search):
                alert, why = False, why + " (already sent by the other search)"
            if alert:
                try:
                    photos = download_photos(item_photo_urls(item), 1)
                    if dry_run:
                        log("  [dry run] would alert:\n" + "\n".join(format_alert(listing, a, search)))
                    else:
                        send_alert(listing, a, search, photos[0] if photos else None)
                        bump_usage(db, today, alerts=1)
                    status = "alerted"
                    stats["alerts"] += 1
                except Exception as e:
                    log(f"  alert failed for {row['id']}: {e}")
            item_photos = item_photo_urls(item)
            db.execute(
                """UPDATE listings SET status=?, reason=?, assessment=?, variant=?, year=?,
                       odometer_km=?, deal_score=?, price=?, alerted_at=?,
                       photo=COALESCE(?, photo), created=COALESCE(?, created),
                       location=? WHERE id=? AND search=?""",
                (status, why, json.dumps(a), a.get("variant"), a.get("year"),
                 a.get("odometer_km"), a.get("deal_score"), listing["price"],
                 now if status == "alerted" else None, item_photos[0] if item_photos else None,
                 dig(item, "creation_time"), listing["location"], row["id"], row["search"]))
            log(f"  checked listing {row['id']}: {status} ({why})")
            if a.get("matches_target"):
                hand_over(row["id"], a, listing, search)
            db.commit()

    if share_from_siblings():
        pass  # copies waiting on this run's checks are now settled too

    # 3) Are the good ones still for sale? Re-check matches every few hours so sold ads
    #    drop off the page (and you're told on Telegram if one you were sent has gone).
    every_h = float(g.get("recheck_matches_every_hours", 6))
    limit = int(g.get("recheck_matches_per_run", 4))
    cutoff = (now_local - timedelta(hours=every_h)).isoformat(timespec="seconds")
    due = db.execute(
        f"SELECT * FROM listings WHERE status IN ('alerted','assessed') AND search IN ({marks}) "
        "AND json_extract(assessment, '$.matches_target') = 1 "
        "AND COALESCE(verified_at, first_seen) < ? ORDER BY COALESCE(verified_at, first_seen) LIMIT ?",
        (*searches, cutoff, limit)).fetchall()
    for row in due:
        try:
            fetch_item(row["id"])
            bump_usage(db, today, items=1)
            db.execute("UPDATE listings SET verified_at=?, misses=0 WHERE id=? AND search=?",
                       (now, row["id"], row["search"]))
        except HttpError as e:
            if e.status != 404:
                continue
            misses = (row["misses"] or 0) + 1
            if misses >= 2:  # two misses in a row, hours apart: treat as sold
                db.execute("UPDATE listings SET status='gone', reason='sold or removed', misses=?, "
                           "verified_at=? WHERE id=? AND search=?", (misses, now, row["id"], row["search"]))
                log(f"  listing {row['id']} no longer available")
                if row["status"] == "alerted" and not dry_run:
                    try:
                        tg("sendMessage", {"chat_id": env("TELEGRAM_CHAT_ID"), "parse_mode": "HTML",
                            "text": f"❌ No longer available: {esc(row['title'])}"
                                    f"{' · $' + format(row['price'], ',') if row['price'] else ''}"})
                    except Exception as te:
                        log(f"  couldn't send sold notice: {te}")
            else:
                # Provider sometimes misreports; look again sooner than usual.
                db.execute("UPDATE listings SET misses=?, verified_at=? WHERE id=? AND search=?",
                           (misses, (now_local - timedelta(hours=max(0, every_h - 1))).isoformat(timespec="seconds"),
                            row["id"], row["search"]))
        db.commit()

    # 4) Once-a-day summary so you know it's alive
    hour = g.get("summary_hour")
    if (hour is not None and not dry_run and now_local.hour >= int(hour)
            and meta_get(db, "last_summary") != today):
        send_summary(cfg, db, today)
        meta_set(db, "last_summary", today)

    log("Run complete: " + ", ".join(f"{k}={v}" for k, v in stats.items()))
    return stats


# --------------------------------------------------------------------------- #
# Web page export (GitHub Pages)
# --------------------------------------------------------------------------- #
def listing_category(status: str, a: dict | None, reason: str = "") -> str:
    if status == "alerted":
        return "alert"
    if status == "assessed":
        if a and a.get("matches_target") and re.match(r"variant .* not wanted", reason or ""):
            return "other"   # right vehicle, wrong kind for this search (e.g. a 4x4 in the 2WD list)
        return "match" if a and a.get("matches_target") else "rejected"
    if status == "gone":
        return "gone"
    if status == "filtered":
        return "filtered"
    return "unchecked"


def site_searches(cfg: dict) -> list:
    """Search entries for the page. A search with split_views shows as one entry per view
    (e.g. Hilux 4x4 / Hilux 2WD); listings are split by the AI's variant on the page."""
    out = []
    for x in cfg["searches"]:
        base = {"name": x["name"], "label": x.get("label") or x["name"], "radius_km": x.get("radius_km"),
                "group": x.get("dedupe_group") or x["name"],
                "group_label": x.get("group_label") or x.get("label") or x["name"],
                "group_size": sum(1 for y in cfg["searches"] if x.get("dedupe_group")
                                  and y.get("dedupe_group") == x.get("dedupe_group")) or 1,
                "region": (x.get("region_name") or "").split(";")[0],
                "min_price": x.get("min_price"), "max_price": x.get("max_price"),
                "rules": x.get("rules", {})}
        views = x.get("split_views") or []
        if not views:
            out.append(base)
            continue
        for v in views:
            keepk = set(v["variants"]) | {k for k in base["rules"] if k.startswith("unknown")}
            out.append({**base, "label": v["label"], "group": v["key"], "group_label": v["label"],
                        "variants": v["variants"],
                        "rules": {k: r for k, r in base["rules"].items() if k in keepk}})
    return out


def export_site(cfg: dict, db, outdir: Path) -> int:
    """Write listings.json + the page into outdir. Returns number of listings exported."""
    outdir.mkdir(parents=True, exist_ok=True)
    keep = ("matches_target", "mismatch_reason", "variant", "variant_confidence",
            "variant_evidence", "cab_style", "year", "odometer_km", "transmission", "condition_notes",
            "estimated_fair_price", "deal_score", "deal_reasoning", "scam_risk", "red_flags",
            "seller_message")
    out = []
    for r in db.execute("SELECT * FROM listings ORDER BY COALESCE(created, first_seen) DESC"):
        a = json.loads(r["assessment"]) if r["assessment"] else None
        item = {
            "id": r["id"], "search": r["search"], "title": r["title"], "price": r["price"],
            "url": r["url"], "location": r["location"], "photo": r["photo"],
            "created": r["created"], "first_seen": r["first_seen"], "last_seen": r["last_seen"],
            "status": r["status"], "reason": r["reason"], "alerted_at": r["alerted_at"],
            "category": listing_category(r["status"], a, r["reason"]),
        }
        if a:
            item["ai"] = {k: a.get(k) for k in keep if a.get(k) not in (None, "", [])}
        out.append(item)
    s = cfg["searches"][0]
    payload = {
        "updated": local_now(cfg).isoformat(timespec="seconds"),
        "region": cfg["general"].get("region_name", ""),
        "searches": site_searches(cfg),
        "current_search": s["name"],
        "listings": out,
    }
    (outdir / "listings.json").write_text(json.dumps(payload, ensure_ascii=False))
    page = HERE / "site" / "index.html"
    if page.exists():
        (outdir / "index.html").write_text(page.read_text())
    (outdir / ".nojekyll").write_text("")
    return len(out)


def estimate_cost(cfg: dict, u: dict) -> float:
    g = cfg["general"]
    ai = (u["input_tokens"] * float(g.get("price_input_per_mtok", 2.0))
          + u["output_tokens"] * float(g.get("price_output_per_mtok", 10.0))) / 1e6
    credits = (u["searches"] + u["items"]) * float(g.get("price_per_scrape_credit", 0.002))
    return ai + credits


def send_summary(cfg, db, today: str) -> None:
    u = get_usage(db, today)
    month = today[:7]
    m = db.execute("""SELECT COALESCE(SUM(searches),0) searches, COALESCE(SUM(items),0) items,
                      COALESCE(SUM(input_tokens),0) input_tokens,
                      COALESCE(SUM(output_tokens),0) output_tokens,
                      COALESCE(SUM(alerts),0) alerts FROM usage WHERE day LIKE ?""",
                   (month + "%",)).fetchone()
    text = (f"📊 <b>Sniper daily check-in</b> ({today})\n"
            f"Searches run: {u['searches']}\nListings AI-checked: {u['ai_checks']}\n"
            f"Alerts sent: {u['alerts']}\n"
            f"Est. cost today: US${estimate_cost(cfg, u):.2f} · "
            f"this month: US${estimate_cost(cfg, dict(m)):.2f}")
    try:
        tg("sendMessage", {"chat_id": env("TELEGRAM_CHAT_ID"), "text": text, "parse_mode": "HTML"})
    except Exception as e:
        log(f"Summary failed: {e}")


# --------------------------------------------------------------------------- #
# Setup / test commands
# --------------------------------------------------------------------------- #
def cmd_telegram_setup() -> None:
    data = tg("getUpdates")
    chats = {}
    for upd in data.get("result", []):
        msg = upd.get("message") or upd.get("channel_post") or {}
        c = msg.get("chat") or {}
        if c.get("id"):
            chats[c["id"]] = c.get("username") or c.get("title") or c.get("first_name")
    if not chats:
        print("No messages found. Open your bot in Telegram, send it 'hi', then run this again.")
        return
    for cid, who in chats.items():
        print(f"Chat ID: {cid}   ({who})")
    print("Put that number in TELEGRAM_CHAT_ID.")


def cmd_test_telegram(cfg) -> None:
    fake_listing = {"title": "2010 Toyota Hilux SR 3.0 TD (TEST ALERT)", "price": 15500,
                    "url": "https://www.facebook.com/marketplace/", "location": "Perth, WA"}
    fake = {"variant": "2WD", "variant_confidence": "high", "deal_score": 8, "year": 2010,
            "odometer_km": 210000, "transmission": "manual", "estimated_fair_price": 18500,
            "variant_evidence": "TEST: Photo 5 shows only the gear stick, no transfer lever.",
            "deal_reasoning": "TEST: about $3k under similar 2WD listings.",
            "scam_risk": "low", "red_flags": [],
            "seller_message": "Hi mate, is the Hilux still available? Could I come take a look this week?"}
    send_alert(fake_listing, fake, cfg["searches"][0], None)
    print("Test alert sent. Check Telegram.")


def cmd_check(cfg) -> None:
    for name in ("SCRAPECREATORS_API_KEY", "ANTHROPIC_API_KEY", "TELEGRAM_BOT_TOKEN",
                 "TELEGRAM_CHAT_ID"):
        print(f"{name}: {'set' if os.environ.get(name) else 'MISSING'}")
    s = cfg["searches"][0]
    res = [normalize_search_listing(r) for r in search_listings(s, 1)[0]]
    print(f"\nSearch '{s['name']}' returned {len(res)} listings. First few:")
    for l in res[:5]:
        ok, why = prefilter(l, s)
        print(f"  {'PASS' if ok else 'skip'}  ${l['price'] or '?'}  {l['title']}  ({why})")
    r = http_request("POST", ANTHROPIC_URL, timeout=60, headers={
        "x-api-key": env("ANTHROPIC_API_KEY"), "anthropic-version": "2023-06-01"},
        json_body={"model": cfg["general"].get("model", "claude-sonnet-5-5"), "max_tokens": 10,
                   "messages": [{"role": "user", "content": "Reply with OK"}]})
    print("\nAnthropic API:", "OK" if r.get("content") else r)


def cmd_assess(cfg, db, url: str, send: bool) -> None:
    m = re.search(r"/item/(\d+)", url)
    lid = m.group(1) if m else ""
    item = fetch_item(lid, url)
    search = cfg["searches"][0]
    listing = {"id": lid or url, "title": dig(item, "title", "marketplace_listing_title", default=""),
               "price": to_number(dig(item, "price.amount")), "url": url,
               "location": dig(item, "location_text", default=""), "photo": None}
    today = local_now(cfg).strftime("%Y-%m-%d")
    a, usage = assess_listing(cfg, search, listing, item, comparables_text(db, search['name'], ''), today)
    alert, why = decide(a, listing, search)
    print(json.dumps(a, indent=2))
    print(f"\nDecision: {'ALERT' if alert else 'no alert'} ({why})")
    print(f"Tokens: {usage}")
    if send:
        photos = download_photos(item_photo_urls(item), 1)
        send_alert(listing, a, search, photos[0] if photos else None)


def main() -> None:
    ap = argparse.ArgumentParser(description="Marketplace sniper")
    ap.add_argument("--config", default=str(DEFAULT_CONFIG))
    ap.add_argument("--db", default=os.environ.get("SNIPER_DB", str(DEFAULT_DB)))
    ap.add_argument("--loop", type=float, metavar="MINUTES", help="keep running every N minutes")
    ap.add_argument("--dry-run", action="store_true", help="don't send Telegram alerts")
    ap.add_argument("--check", action="store_true")
    ap.add_argument("--telegram-setup", action="store_true")
    ap.add_argument("--test-telegram", action="store_true")
    ap.add_argument("--assess", metavar="URL")
    ap.add_argument("--send", action="store_true", help="with --assess, also send the alert")
    ap.add_argument("--backfill", type=int, default=0, metavar="PAGES",
                    help="look back this many result pages for every search phrase")
    ap.add_argument("--max-checks", type=int, default=0,
                    help="allow more AI checks this run (catch-up)")
    ap.add_argument("--export", metavar="DIR", help="write the web page + listings.json to DIR")
    args = ap.parse_args()

    if args.telegram_setup:
        return cmd_telegram_setup()
    cfg = load_config(Path(args.config))
    if args.test_telegram:
        return cmd_test_telegram(cfg)
    if args.check:
        return cmd_check(cfg)
    db = open_db(Path(args.db))
    if args.export:
        n = export_site(cfg, db, Path(args.export))
        return log(f"Exported {n} listings to {args.export}")
    if args.assess:
        return cmd_assess(cfg, db, args.assess, args.send)
    if args.loop:
        while True:
            try:
                run_once(cfg, db, args.dry_run)
            except Exception as e:
                log(f"Run failed: {e}")
            time.sleep(args.loop * 60)
    run_once(cfg, db, args.dry_run, backfill_pages=args.backfill, max_checks=args.max_checks)


if __name__ == "__main__":
    main()
