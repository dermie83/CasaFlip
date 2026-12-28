import re
import sqlite3
import time
from datetime import datetime, timezone
from typing import Any

from curl_cffi import requests

DB_PATH = "daft_sales_market.db"
GATEWAY_URL = "https://gateway.daft.ie/old/v1/listings"
HEADERS = {
    "brand": "daft",
    "platform": "web",
    "Content-Type": "application/json",
}

RENOVATED_BERS = {"A1", "A2", "A3", "B1", "B2", "B3", "C1"}
TARGET_FIXER_BERS = {"D2", "E1", "E2", "F", "G"}


def init_db(db_path: str = DB_PATH) -> sqlite3.Connection:
    conn = sqlite3.connect(db_path)
    conn.execute("PRAGMA foreign_keys = ON;")
    conn.executescript(
        """
        CREATE TABLE IF NOT EXISTS listings (
            listing_url TEXT PRIMARY KEY,
            daft_id INTEGER,
            title TEXT NOT NULL,
            area TEXT NOT NULL,
            street_key TEXT,
            property_subtype TEXT,
            bedrooms INTEGER,
            bathrooms INTEGER,
            floor_area_sqm REAL,
            ber TEXT,
            ber_tier TEXT,
            current_price INTEGER,
            raw_price TEXT,
            first_seen_at TEXT NOT NULL,
            last_seen_at TEXT NOT NULL
        );

        CREATE TABLE IF NOT EXISTS price_changes (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            listing_url TEXT NOT NULL,
            old_price INTEGER,
            new_price INTEGER,
            changed_at TEXT NOT NULL,
            FOREIGN KEY (listing_url) REFERENCES listings(listing_url)
        );
        """
    )
    conn.commit()
    return conn


def parse_int(value: Any) -> int | None:
    if value is None:
        return None
    if isinstance(value, (int, float)):
        return int(value)
    match = re.search(r"\d+", str(value).replace(",", ""))
    return int(match.group()) if match else None


def parse_sqm(raw: dict[str, Any]) -> float | None:
    floor_area = raw.get("floorArea") or {}
    if isinstance(floor_area, dict) and floor_area.get("value"):
        try:
            val = float(floor_area["value"])
            unit = str(floor_area.get("unit", "")).upper()
            return round(val * 0.092903, 1) if "FEET" in unit else val
        except (TypeError, ValueError):
            return None
    return None


def classify_ber(ber_rating: str | None) -> tuple[str | None, str]:
    if not ber_rating:
        return None, "unknown"
    code = ber_rating.strip().upper()
    if code in RENOVATED_BERS:
        return code, "renovated"
    if code in TARGET_FIXER_BERS:
        return code, "fixer"
    if code in {"C2", "C3", "D1"}:
        return code, "mid"
    return code, "unknown"


def normalize_subtype(raw_subtype: str | None) -> str:
    if not raw_subtype:
        return "House (Unspecified)"
    text = raw_subtype.strip().lower()
    if "semi" in text:
        return "Semi-Detached"
    if "end" in text and "terrace" in text:
        return "End of Terrace"
    if "terrace" in text:
        return "Terraced"
    if "detach" in text:
        return "Detached"
    if "bungalow" in text:
        return "Bungalow"
    return raw_subtype.strip()


def extract_street_key(address: str) -> str:
    first_part = address.split(",")[0].strip().lower()
    cleaned = re.sub(r"^(?:no\.?\s*|apt\.?\s*|unit\s*)?\d+[a-z]?\s+", "", first_part)
    replacements = {
        r"\brd\b": "road",
        r"\bave\b": "avenue",
        r"\bpk\b": "park",
        r"\bdr\b": "drive",
        r"\bgdns\b": "gardens",
        r"\bsq\b": "square",
        r"\bst\b": "street",
        r"\bcl\b": "close",
        r"\bct\b": "court",
    }
    for pattern, repl in replacements.items():
        cleaned = re.sub(pattern, repl, cleaned)
    cleaned = re.sub(r"[^a-z0-9\s]", "", cleaned)
    return re.sub(r"\s+", " ", cleaned).strip()


def fetch_area_houses(area_query: str = "Raheny, Dublin", max_pages: int = 3, page_size: int = 20) -> list[dict[str, Any]]:
    """Fetch live residential houses for sale using curl_cffi (Chrome TLS impersonation)."""
    normalized: list[dict[str, Any]] = []

    for page in range(max_pages):
        payload = {
            "section": "residential-for-sale",
            "filters": [
                {"name": "propertyType", "values": ["houses"]},
            ],
            "andFilters": [],
            "ranges": [],
            "paging": {"from": str(page * page_size), "pageSize": str(page_size)},
            "geoFilter": {},
            "terms": area_query.split(",")[0].strip(),  # e.g. "Raheny"
        }

        resp = requests.post(
            GATEWAY_URL,
            json=payload,
            headers=HEADERS,
            impersonate="chrome",
            timeout=20,
        )
        resp.raise_for_status()
        data = resp.json()

        raw_listings = data.get("listings") or []
        if not raw_listings:
            break

        for wrapper in raw_listings:
            raw = wrapper.get("listing") or {}
            daft_id = raw.get("id")
            seo_path = raw.get("seoFriendlyPath") or ""
            url = f"https://www.daft.ie{seo_path}" if seo_path else f"https://www.daft.ie/for-sale/x/{daft_id}"
            if not daft_id:
                continue

            title = (raw.get("title") or "Untitled").strip()
            raw_price = raw.get("price")
            raw_ber = (raw.get("ber") or {}).get("rating") if isinstance(raw.get("ber"), dict) else None
            ber_code, ber_tier = classify_ber(raw_ber)

            normalized.append(
                {
                    "url": url,
                    "daft_id": daft_id,
                    "title": title,
                    "area": area_query,
                    "street_key": extract_street_key(title),
                    "property_subtype": normalize_subtype(raw.get("propertyType")),
                    "bedrooms": parse_int(raw.get("numBedrooms")),
                    "bathrooms": parse_int(raw.get("numBathrooms")),
                    "floor_area_sqm": parse_sqm(raw),
                    "ber": ber_code,
                    "ber_tier": ber_tier,
                    "price": parse_int(raw_price),
                    "raw_price": str(raw_price) if raw_price is not None else None,
                }
            )

        if len(raw_listings) < page_size:
            break
        time.sleep(0.5)  # polite pause between pages

    return normalized


def sync_listings(conn: sqlite3.Connection, listings: list[dict[str, Any]]) -> None:
    now = datetime.now(timezone.utc).isoformat()
    with conn:
        for item in listings:
            row = conn.execute(
                "SELECT current_price FROM listings WHERE listing_url = ?",
                (item["url"],),
            ).fetchone()

            if row is None:
                conn.execute(
                    """
                    INSERT INTO listings (
                        listing_url, daft_id, title, area, street_key,
                        property_subtype, bedrooms, bathrooms, floor_area_sqm,
                        ber, ber_tier, current_price, raw_price,
                        first_seen_at, last_seen_at
                    ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                    """,
                    (
                        item["url"], item["daft_id"], item["title"], item["area"],
                        item["street_key"], item["property_subtype"], item["bedrooms"],
                        item["bathrooms"], item["floor_area_sqm"], item["ber"],
                        item["ber_tier"], item["price"], item["raw_price"], now, now,
                    ),
                )
            else:
                old_price = row[0]
                if old_price != item["price"]:
                    conn.execute(
                        """
                        INSERT INTO price_changes (listing_url, old_price, new_price, changed_at)
                        VALUES (?, ?, ?, ?)
                        """,
                        (item["url"], old_price, item["price"], now),
                    )
                conn.execute(
                    """
                    UPDATE listings
                    SET title = ?, area = ?, street_key = ?, property_subtype = ?,
                        bedrooms = ?, bathrooms = ?, floor_area_sqm = ?, ber = ?,
                        ber_tier = ?, current_price = ?, raw_price = ?, last_seen_at = ?
                    WHERE listing_url = ?
                    """,
                    (
                        item["title"], item["area"], item["street_key"],
                        item["property_subtype"], item["bedrooms"], item["bathrooms"],
                        item["floor_area_sqm"], item["ber"], item["ber_tier"],
                        item["price"], item["raw_price"], now, item["url"],
                    ),
                )


if __name__ == "__main__":
    conn = init_db()
    try:
        houses = fetch_area_houses("Raheny, Dublin", max_pages=2)
        sync_listings(conn, houses)
        print(f"Synced {len(houses)} live Raheny houses into {DB_PATH}")
        for h in houses[:5]:
            print(f" - {h['title']} | {h['bedrooms']}B {h['property_subtype']} | BER {h['ber']} | {h['floor_area_sqm']}m² | {h['raw_price']}")
    finally:
        conn.close()