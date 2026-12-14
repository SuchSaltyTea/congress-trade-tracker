import argparse
from collections import Counter
from datetime import datetime, timezone
import hashlib
import json
import os
import re
import time
import requests

# --- API & RUNTIME CONFIGURATION ---
FMP_API_KEY = os.getenv("FMP_API_KEY", "YOUR_FMP_API_KEY")
DISCORD_WEBHOOK_URL = os.getenv("DISCORD_WEBHOOK_URL", "")
DISCORD_ROLE_ID = os.getenv("DISCORD_ROLE_ID", "")  # Numeric Discord Role ID (e.g., "123456789012345678")
STATE_FILE = "seen_congress_trades.json"

MAX_SEEN_IDS = 2500
PARTY_CACHE_TTL_SECONDS = 7 * 24 * 3600  # Refresh party directory once every 7 days
CLUSTER_WINDOW_DAYS = 30
CLUSTER_MIN_MEMBERS = 3
WEEKLY_SUMMARY_DAYS = 7
WEEKLY_TOP_N = 10
WHALE_PING_MIN_AMOUNT = 500001  # Ping role for $500,001+ brackets (or set to 500000)

# --- WATCHLIST FILTERS ---
WATCHLIST = {
    "chambers": [
        "Senate",
        "House",
    ],
    "politicians": [],        # Empty = all Senators & Representatives
    "tickers": [],            # Empty = all stocks & assets
    "parties": [],            # Empty = all parties (D, R, I)
    "transaction_types": [],  # Empty = all actions (Purchase, Sale, Exchange)
    "min_amount": 100001,     # Minimum lower-bound trade size in USD ($100,001+ bracket)
    "require_valid_ticker": True,  # Skip rows with missing / "--" / "N/A" tickers
    "exclude_asset_keywords": [
        "treasury",
        "u.s. t-bill",
        "t-bill",
        "municipal",
        "muni bond",
        "corporate bond",
        "promissory note",
        "money market",
        "certificate of deposit",
    ],
}

# "ANY" = alert if trade matches AT LEAST ONE active watchlist (or all if empty)
# "ALL" = alert only if trade matches EVERY active watchlist simultaneously
MATCH_MODE = "ANY"

CHAMBER_ENDPOINTS = {
    "Senate": f"https://financialmodelingprep.com/stable/senate-latest?page=0&limit=100&apikey={FMP_API_KEY}",
    "House": f"https://financialmodelingprep.com/stable/house-latest?page=0&limit=100&apikey={FMP_API_KEY}",
}
POSITIONS_ENDPOINT = f"https://financialmodelingprep.com/stable/senate-positions?apikey={FMP_API_KEY}"

# Fallback public JSON mirror for House filings if FMP returns 402/429
FALLBACK_HOUSE_URL = (
    "https://raw.githubusercontent.com/TattooedHead/house-stock-watcher-data/master/data/all_transactions.json"
)

# Expanded congressional committee mappings (119th Congress)
COMMITTEE_DIRECTORY = {
    # --- U.S. SENATORS ---
    # Armed Services
    "roger wicker": ["Senate Armed Services (Chair)", "Commerce & Science"],
    "jack reed": ["Senate Armed Services (Ranking)", "Appropriations", "Banking"],
    "tommy tuberville": ["Senate Armed Services", "Agriculture", "Veterans' Affairs"],
    "markwayne mullin": ["Senate Armed Services", "Appropriations", "Health (HELP)"],
    "mark kelly": ["Senate Armed Services", "Environment & Public Works", "Aging"],
    "kirsten gillibrand": ["Senate Armed Services", "Intelligence", "Appropriations"],
    "elissa slotkin": ["Senate Armed Services", "Agriculture", "Homeland Security"],
    "dan sullivan": ["Senate Armed Services", "Commerce & Science", "Environment"],
    "rick scott": ["Senate Armed Services", "Budget", "Homeland Security"],
    "kevin cramer": ["Senate Armed Services", "Banking", "Environment"],
    "mike rounds": ["Senate Armed Services", "Intelligence", "Banking"],
    "joni ernst": ["Senate Armed Services", "Small Business (Chair)", "Agriculture"],
    "deb fischer": ["Senate Armed Services", "Appropriations", "Commerce"],
    "tammy duckworth": ["Senate Armed Services", "Commerce & Science", "Foreign Relations"],
    "mazie hirono": ["Senate Armed Services", "Judiciary", "Small Business"],
    "richard blumenthal": ["Senate Armed Services", "Judiciary", "Veterans' Affairs"],
    "jeanne shaheen": ["Senate Armed Services", "Foreign Relations (Ranking)", "Appropriations"],
    "tim kaine": ["Senate Armed Services", "Foreign Relations", "Budget"],
    "elizabeth warren": ["Senate Armed Services", "Banking (Ranking)", "Finance"],

    # Finance & Banking
    "mike crapo": ["Senate Finance (Chair)", "Banking", "Budget"],
    "ron wyden": ["Senate Finance (Ranking)", "Intelligence", "Energy & Natural Resources"],
    "tim scott": ["Senate Banking (Chair)", "Finance", "Foreign Relations"],
    "chuck grassley": ["Senate Finance", "Judiciary (Chair)", "Budget"],
    "john cornyn": ["Senate Finance", "Intelligence", "Judiciary"],
    "john barrasso": ["Senate Finance", "Energy & Natural Resources", "Foreign Relations"],
    "todd young": ["Senate Finance", "Commerce & Science", "Small Business"],
    "thom tillis": ["Senate Finance", "Banking", "Judiciary"],
    "marsha blackburn": ["Senate Finance", "Commerce & Science", "Judiciary"],
    "steve daines": ["Senate Finance", "Energy & Natural Resources", "Foreign Relations"],
    "bill cassidy": ["Senate Finance", "Health (HELP Chair)", "Veterans' Affairs"],
    "maria cantwell": ["Senate Finance", "Commerce & Science (Ranking)", "Energy"],
    "michael bennet": ["Senate Finance", "Intelligence", "Agriculture"],
    "catherine cortez masto": ["Senate Finance", "Banking", "Energy & Natural Resources"],
    "sheldon whitehouse": ["Senate Finance", "Budget", "Environment"],
    "maggie hassan": ["Senate Finance", "Health (HELP)", "Homeland Security"],
    "raphael warnock": ["Senate Finance", "Banking", "Agriculture"],
    "cynthia lummis": ["Senate Banking (Digital Assets)", "Commerce", "Environment"],
    "bill hagerty": ["Senate Banking", "Appropriations", "Foreign Relations"],

    # Intelligence
    "tom cotton": ["Senate Intelligence (Chair)", "Armed Services", "Judiciary"],
    "mark warner": ["Senate Intelligence (Vice Chair)", "Finance", "Banking"],
    "susan collins": ["Senate Intelligence", "Appropriations (Chair)"],
    "james lankford": ["Senate Intelligence", "Finance", "Homeland Security"],
    "jerry moran": ["Senate Intelligence", "Appropriations", "Commerce"],
    "angus king": ["Senate Intelligence", "Armed Services", "Energy & Natural Resources"],
    "martin heinrich": ["Senate Intelligence", "Energy & Natural Resources (Ranking)", "Appropriations"],
    "jon ossoff": ["Senate Intelligence", "Appropriations"],

    # Energy & Natural Resources / Commerce
    "mike lee": ["Senate Energy & Natural Resources (Chair)", "Judiciary", "Budget"],
    "dave mccormick": ["Senate Energy & Natural Resources", "Banking", "Foreign Relations"],
    "ruben gallego": ["Senate Energy & Natural Resources", "Banking", "Homeland Security"],
    "john hickenlooper": ["Senate Energy & Natural Resources", "Commerce & Science", "HELP"],
    "lisa murkowski": ["Senate Energy & Natural Resources", "Appropriations", "Indian Affairs (Chair)"],
    "john hoeven": ["Senate Energy & Natural Resources", "Appropriations", "Agriculture"],
    "ted cruz": ["Senate Commerce & Science (Chair)", "Judiciary", "Foreign Relations"],
    "shelley moore capito": ["Senate Environment (Chair)", "Appropriations", "Commerce"],

    # --- U.S. REPRESENTATIVES ---
    # Armed Services
    "mike rogers": ["House Armed Services (Chair)"],
    "adam smith": ["House Armed Services (Ranking)"],
    "ro khanna": ["House Armed Services", "Oversight", "Select Committee on China"],
    "pat fallon": ["House Armed Services", "Oversight"],
    "ronny jackson": ["House Armed Services", "Intelligence"],
    "jack bergman": ["House Armed Services", "Budget"],
    "trent kelly": ["House Armed Services", "Agriculture"],
    "scott desjarlais": ["House Armed Services", "Agriculture"],
    "joe courtney": ["House Armed Services", "Education & Workforce"],
    "seth moulton": ["House Armed Services", "Transportation"],
    "chrissy houlahan": ["House Armed Services", "Intelligence"],
    "gilbert cisneros": ["House Armed Services"],

    # Financial Services & Ways and Means
    "french hill": ["House Financial Services (Chair)"],
    "maxine waters": ["House Financial Services (Ranking)"],
    "josh gottheimer": ["House Financial Services", "Intelligence"],
    "ann wagner": ["House Financial Services (Capital Markets)", "Foreign Affairs"],
    "bryan steil": ["House Financial Services (Digital Assets/AI)", "House Admin (Chair)"],
    "andy barr": ["House Financial Services", "Foreign Affairs"],
    "bill huizenga": ["House Financial Services", "Foreign Affairs"],
    "dan meuser": ["House Financial Services", "Small Business"],
    "brad sherman": ["House Financial Services", "Foreign Affairs"],
    "bill foster": ["House Financial Services", "Science & Tech"],
    "jason smith": ["House Ways & Means (Chair)"],
    "richard neal": ["House Ways & Means (Ranking)"],
    "vern buchanan": ["House Ways & Means (Health)"],
    "mike kelly": ["House Ways & Means (Tax)"],
    "adrian smith": ["House Ways & Means (Trade)"],
    "david schweikert": ["House Ways & Means", "Joint Economic"],
    "lloyd doggett": ["House Ways & Means", "Budget"],
    "mike thompson": ["House Ways & Means"],

    # Intelligence & Foreign Affairs
    "rick crawford": ["House Intelligence (Chair)", "Agriculture", "Transportation"],
    "jim himes": ["House Intelligence (Ranking)", "Financial Services"],
    "dan crenshaw": ["House Intelligence", "Energy & Commerce"],
    "brian fitzpatrick": ["House Intelligence", "Ways & Means"],
    "austin scott": ["House Intelligence", "Armed Services", "Agriculture"],
    "mike quigley": ["House Intelligence", "Appropriations"],
    "jason crow": ["House Intelligence", "Foreign Affairs"],
    "joaquin castro": ["House Intelligence", "Foreign Affairs"],
    "michael mccaul": ["House Foreign Affairs", "Homeland Security"],
    "john moolenaar": ["House Select Committee on China (Chair)", "Appropriations"],
    "raja krishnamoorthi": ["House Select Committee on China (Ranking)", "Oversight"],

    # Energy & Commerce / Science & Tech
    "brett guthrie": ["House Energy & Commerce (Chair)"],
    "frank pallone": ["House Energy & Commerce (Ranking)"],
    "bob latta": ["House Energy & Commerce (Energy)"],
    "rich hudson": ["House Energy & Commerce", "Communications"],
    "doris matsui": ["House Energy & Commerce"],
    "brian babin": ["House Science, Space & Tech (Chair)", "Transportation"],
    "zoe lofgren": ["House Science, Space & Tech (Ranking)", "Judiciary"],
    "jay obernolte": ["House Science & Tech (AI/Research)", "Energy & Commerce"],
    "nancy pelosi": ["House (Speaker Emerita)"],
}


def lookup_committees(politician_name: str) -> list[str]:
    clean = re.sub(r"\s+", " ", politician_name.strip().lower())
    if clean in COMMITTEE_DIRECTORY:
        return COMMITTEE_DIRECTORY[clean]
    tokens = [t.rstrip(".") for t in clean.split(" ") if t]
    if len(tokens) >= 2:
        first_last = f"{tokens[0]} {tokens[-1]}"
        if first_last in COMMITTEE_DIRECTORY:
            return COMMITTEE_DIRECTORY[first_last]
    return []


# --- STATE MANAGEMENT ---
def load_state() -> dict:
    default_state = {
        "seen_ids": [],
        "party_cache": {"updated_at": 0, "map": {}},
        "recent_purchases": [],
    }
    if not os.path.exists(STATE_FILE):
        return default_state

    try:
        with open(STATE_FILE, "r", encoding="utf-8") as f:
            data = json.load(f)
        if isinstance(data, list):
            default_state["seen_ids"] = data[-MAX_SEEN_IDS:]
            return default_state
        if isinstance(data, dict):
            default_state["seen_ids"] = data.get("seen_ids", [])[-MAX_SEEN_IDS:]
            default_state["party_cache"] = data.get("party_cache", default_state["party_cache"])
            default_state["recent_purchases"] = data.get("recent_purchases", [])
            return default_state
    except (OSError, json.JSONDecodeError) as e:
        print(f"[!] Could not read {STATE_FILE}, starting fresh: {e}")

    return default_state


def save_state(state: dict) -> None:
    state["seen_ids"] = state.get("seen_ids", [])[-MAX_SEEN_IDS:]
    cutoff_ts = time.time() - (CLUSTER_WINDOW_DAYS * 86400)
    pruned_purchases = []
    for item in state.get("recent_purchases", []):
        dt = parse_date_safe(item.get("date", ""))
        if dt and dt.timestamp() >= cutoff_ts:
            pruned_purchases.append(item)
    state["recent_purchases"] = pruned_purchases

    with open(STATE_FILE, "w", encoding="utf-8") as f:
        json.dump(state, f, indent=2)


# --- HELPERS: DATES, AMOUNTS, PARTIES, TICKERS ---
def parse_date_safe(date_str: str):
    if not date_str:
        return None
    for fmt in ("%Y-%m-%d", "%m/%d/%Y", "%Y/%m/%d"):
        try:
            return datetime.strptime(date_str.strip()[:10], fmt).replace(tzinfo=timezone.utc)
        except ValueError:
            continue
    return None


def compute_filing_lag(tx_date_str: str, disc_date_str: str) -> str:
    tx_dt = parse_date_safe(tx_date_str)
    disc_dt = parse_date_safe(disc_date_str)
    if not tx_dt or not disc_dt:
        return "Lag: N/A"
    days = max(0, (disc_dt - tx_dt).days)
    if days <= 2:
        return f"⚡ Fast ({days}d lag)"
    if days >= 35:
        return f"🐢 Late ({days}d lag)"
    return f"{days}d lag"


def normalize_party(raw_party: str) -> str:
    if not raw_party:
        return ""
    p = raw_party.strip().upper()
    if p.startswith("D"):
        return "D"
    if p.startswith("R"):
        return "R"
    if p.startswith("I"):
        return "I"
    return p


def is_valid_equity_ticker(ticker: str) -> bool:
    if not ticker:
        return False
    clean = ticker.strip().upper()
    if clean in {"N/A", "NA", "NONE", "--", "-", "NULL", "UNKNOWN"}:
        return False
    return bool(re.match(r"^[A-Z]{1,5}(\.[A-Z])?$", clean))


def is_excluded_asset(asset_desc: str) -> bool:
    desc_lower = (asset_desc or "").strip().lower()
    excluded_kw = [kw.strip().lower() for kw in WATCHLIST.get("exclude_asset_keywords", []) if kw.strip()]
    return bool(excluded_kw and any(kw in desc_lower for kw in excluded_kw))


def parse_amount_bounds(amount_str: str) -> tuple[int, int]:
    """Extract (lower_bound, upper_bound) integers from strings like '$500,001 - $1,000,000'."""
    if not amount_str:
        return 0, 0
    numbers = [int(n.replace(",", "")) for n in re.findall(r"\d[\d,]*", amount_str)]
    if not numbers:
        return 0, 0
    if len(numbers) == 1:
        return numbers[0], numbers[0]
    return numbers[0], numbers[1]


def format_compact_usd(value: int) -> str:
    if value >= 1_000_000:
        return f"${value / 1_000_000:.2f}M"
    if value >= 1_000:
        return f"${value / 1_000:.0f}K"
    return f"${value:,}"


# --- CACHED PARTY LOOKUP ---
def get_party_map(state: dict) -> dict:
    cache = state.get("party_cache", {})
    now = time.time()
    if cache.get("map") and (now - cache.get("updated_at", 0)) < PARTY_CACHE_TTL_SECONDS:
        return cache["map"]

    party_map = dict(cache.get("map", {}))
    try:
        resp = requests.get(POSITIONS_ENDPOINT, timeout=15)
        resp.raise_for_status()
        positions = resp.json()
        if isinstance(positions, list):
            for entry in positions:
                full_name = f"{entry.get('firstName', '')} {entry.get('lastName', '')}".strip().lower()
                party = normalize_party(entry.get("party", ""))
                if full_name and party:
                    party_map[full_name] = party
            state["party_cache"] = {"updated_at": now, "map": party_map}
            print(f"[✓] Refreshed Senate party directory ({len(party_map)} members cached for 7d).")
    except requests.RequestException as e:
        print(f"[!] Could not refresh party directory (using cached map): {e}")

    return party_map


# --- LIVE MARKET QUOTE ENRICHMENT (YAHOO FINANCE V8) ---
def fetch_live_quote(ticker: str) -> dict | None:
    if not is_valid_equity_ticker(ticker):
        return None
    url = f"https://query1.finance.yahoo.com/v8/finance/chart/{ticker}?range=5d&interval=1d"
    headers = {"User-Agent": "Mozilla/5.0"}
    try:
        resp = requests.get(url, headers=headers, timeout=8)
        resp.raise_for_status()
        data = resp.json()
        result = data.get("chart", {}).get("result", [])
        if not result:
            return None
        meta = result[0].get("meta", {})
        price = meta.get("regularMarketPrice")
        prev_close = meta.get("chartPreviousClose") or meta.get("previousClose")
        if price is None:
            return None
        pct_change = ((price - prev_close) / prev_close * 100) if prev_close else 0.0
        return {"price": float(price), "pct_change": float(pct_change)}
    except Exception:
        return None


# --- PURCHASE HISTORY (USED FOR CLUSTER DETECTION + WEEKLY SUMMARY) ---
def record_and_check_cluster(
    state: dict,
    trade: dict,
    chamber: str,
    party_code: str,
    trade_id: str,
) -> int:
    """Record equity purchases in rolling 30-day ledger and return 30-day distinct buyer count."""
    ticker = (trade.get("symbol") or "").strip().upper()
    tx_type = (trade.get("type") or "").strip()
    asset_desc = trade.get("assetDescription") or ""

    if not is_valid_equity_ticker(ticker):
        return 0
    if is_excluded_asset(asset_desc):
        return 0
    if "purchase" not in tx_type.lower() and "buy" not in tx_type.lower():
        return 0

    member = f"{trade.get('firstName', '')} {trade.get('lastName', '')}".strip()
    tx_date = trade.get("transactionDate") or ""
    disc_date = trade.get("disclosureDate") or ""
    amount_str = trade.get("amount") or "Unknown"
    lower_usd, upper_usd = parse_amount_bounds(amount_str)

    anchor_date = disc_date if parse_date_safe(disc_date) else (
        tx_date if parse_date_safe(tx_date) else datetime.now(timezone.utc).strftime("%Y-%m-%d")
    )

    purchases = state.setdefault("recent_purchases", [])
    already_logged = any(
        p.get("trade_id") == trade_id
        or (
            p.get("ticker") == ticker
            and p.get("member", "").lower() == member.lower()
            and p.get("date") == anchor_date
            and p.get("amount") == amount_str
        )
        for p in purchases
    )
    if not already_logged:
        purchases.append({
            "trade_id": trade_id,
            "ticker": ticker,
            "member": member,
            "chamber": chamber,
            "party": party_code,
            "amount": amount_str,
            "lower_usd": lower_usd,
            "upper_usd": upper_usd,
            "tx_date": tx_date,
            "disc_date": disc_date,
            "date": anchor_date,
            "link": trade.get("link") or "",
        })

    distinct_buyers = {
        p.get("member", "").lower()
        for p in purchases
        if p.get("ticker") == ticker
    }
    return len(distinct_buyers)


# --- DATA FETCHING WITH FALLBACK ---
def fetch_chamber_trades(chamber: str, endpoint: str) -> list:
    try:
        resp = requests.get(endpoint, timeout=20)
        if resp.status_code in (402, 429):
            raise requests.HTTPError(f"HTTP {resp.status_code} (Plan/Rate limit)", response=resp)
        resp.raise_for_status()
        data = resp.json()
        if isinstance(data, list):
            return data
    except requests.RequestException as e:
        print(f"[!] Primary FMP {chamber} feed failed ({e}).")

    if chamber == "House":
        try:
            print("[*] Attempting fallback House mirror...")
            fb_resp = requests.get(FALLBACK_HOUSE_URL, timeout=25)
            fb_resp.raise_for_status()
            raw_items = fb_resp.json()
            if isinstance(raw_items, list) and raw_items:
                newest_dt = parse_date_safe(raw_items[0].get("disclosure_date", ""))
                if not newest_dt or (datetime.now(timezone.utc) - newest_dt).days > 14:
                    print("[!] Fallback mirror data is stale (>14 days old); skipping fallback.")
                    return []
                normalized = []
                for item in raw_items[:100]:
                    parts = (item.get("representative") or "").split(" ", 1)
                    normalized.append({
                        "firstName": parts[0] if parts else "",
                        "lastName": parts[1] if len(parts) > 1 else "",
                        "symbol": item.get("ticker", ""),
                        "assetDescription": item.get("asset_description", ""),
                        "type": item.get("type", ""),
                        "amount": item.get("amount", ""),
                        "owner": item.get("owner", "Self"),
                        "transactionDate": item.get("transaction_date", ""),
                        "disclosureDate": item.get("disclosure_date", ""),
                        "district": item.get("district", ""),
                        "link": item.get("ptr_link", ""),
                    })
                print(f"[✓] Loaded {len(normalized)} House records from fallback mirror.")
                return normalized
        except Exception as fb_err:
            print(f"[!] Fallback House mirror failed: {fb_err}")

    return []


# --- WATCHLIST FILTERING ---
def generate_trade_id(trade: dict, chamber: str) -> str:
    raw = (
        f"{chamber}_{trade.get('firstName', '')}_{trade.get('lastName', '')}_"
        f"{trade.get('symbol', '')}_{trade.get('transactionDate', '')}_"
        f"{trade.get('disclosureDate', '')}_{trade.get('type', '')}_"
        f"{trade.get('amount', '')}_{trade.get('owner', '')}"
    )
    return hashlib.sha256(raw.encode("utf-8")).hexdigest()


def matches_watchlist(trade: dict, chamber: str, party_map: dict) -> tuple[bool, list[str]]:
    allowed_chambers = {c.strip().lower() for c in WATCHLIST.get("chambers", []) if c.strip()}
    if allowed_chambers and chamber.lower() not in allowed_chambers:
        return False, []

    lower_amt, _ = parse_amount_bounds(trade.get("amount", ""))
    if lower_amt < WATCHLIST.get("min_amount", 0):
        return False, []

    allowed_tx = [t.strip().lower() for t in WATCHLIST.get("transaction_types", []) if t.strip()]
    tx_type = (trade.get("type") or "").strip().lower()
    if allowed_tx and not any(t in tx_type for t in allowed_tx):
        return False, []

    ticker = (trade.get("symbol") or "").strip().upper()
    if WATCHLIST.get("require_valid_ticker", False) and not is_valid_equity_ticker(ticker):
        return False, []

    if is_excluded_asset(trade.get("assetDescription") or ""):
        return False, []

    politician_name = f"{trade.get('firstName', '')} {trade.get('lastName', '')}".strip()
    politician_lower = politician_name.lower()

    raw_party = trade.get("party") or party_map.get(politician_lower, "")
    party_code = normalize_party(raw_party)

    active_checks = []
    matched_reasons = []

    target_politicians = [p.strip().lower() for p in WATCHLIST.get("politicians", []) if p.strip()]
    if target_politicians:
        hit = any(target in politician_lower for target in target_politicians)
        active_checks.append(hit)
        if hit:
            matched_reasons.append(f"{chamber}: {politician_name}")

    target_tickers = {t.strip().upper() for t in WATCHLIST.get("tickers", []) if t.strip()}
    if target_tickers:
        hit = ticker in target_tickers
        active_checks.append(hit)
        if hit:
            matched_reasons.append(f"Ticker: ${ticker}")

    target_parties = {normalize_party(p) for p in WATCHLIST.get("parties", []) if p.strip()}
    if target_parties:
        hit = party_code in target_parties
        active_checks.append(hit)
        if hit:
            matched_reasons.append(f"Party: {party_code}")

    if not active_checks:
        return True, [f"All {chamber} Equities ($100,001+)"]

    if MATCH_MODE.upper() == "ALL":
        return all(active_checks), matched_reasons
    return any(active_checks), matched_reasons


# --- DISCORD EMBED & ROLE PING DELIVERY ---
def get_embed_color(tx_type: str, is_cluster: bool = False, is_whale: bool = False) -> int:
    if is_cluster or is_whale:
        return 0xF1C40F  # Gold highlight for high-priority alerts
    lower = tx_type.lower()
    if "purchase" in lower or "buy" in lower:
        return 0x2ECC71  # Green
    if "sale" in lower or "sell" in lower:
        return 0xE74C3C  # Red
    return 0x5865F2      # Discord Blurple


def send_discord_alert(
    trade: dict,
    chamber: str,
    party_code: str,
    reasons: list[str],
    cluster_count: int = 0,
    is_test: bool = False,
) -> None:
    politician = f"{trade.get('firstName', '')} {trade.get('lastName', '')}".strip()
    district = (trade.get("district") or "").strip()

    meta_parts = [chamber]
    if district:
        meta_parts.append(district)
    if party_code:
        meta_parts.append(party_code)
    meta_tag = f" ({' · '.join(meta_parts)})"

    ticker = (trade.get("symbol") or "N/A").strip().upper()
    asset = (trade.get("assetDescription") or "Unknown Asset")[:200]
    tx_type = trade.get("type") or "Unknown"
    amount = trade.get("amount") or "Unknown"
    owner = (trade.get("owner") or "Self").strip()
    tx_date = trade.get("transactionDate") or "N/A"
    disc_date = trade.get("disclosureDate") or "N/A"
    lag_badge = compute_filing_lag(tx_date, disc_date)
    link = trade.get("link") or ""
    trigger_text = ", ".join(reasons)[:256]

    lower_usd, upper_usd = parse_amount_bounds(amount)
    is_cluster = cluster_count >= CLUSTER_MIN_MEMBERS
    is_whale = lower_usd >= WHALE_PING_MIN_AMOUNT

    quote = fetch_live_quote(ticker)
    if quote:
        price = quote["price"]
        pct = quote["pct_change"]
        sign = "+" if pct >= 0 else ""
        est_shares = ""
        if price > 0 and lower_usd > 0:
            low_sh = int(lower_usd / price)
            high_sh = int(upper_usd / price)
            est_shares = f" (~{low_sh:,}–{high_sh:,} sh)" if high_sh > low_sh else f" (~{low_sh:,} sh)"
        market_value = f"${price:,.2f} ({sign}{pct:.2f}%){est_shares}"
    else:
        market_value = "Quote unavailable"

    committees = lookup_committees(politician)
    committee_str = ", ".join(committees) if committees else "Not in major oversight list"

    banners = []
    if is_cluster:
        banners.append(
            f"🔥 **CLUSTER BUY:** {cluster_count} Congress members bought `${ticker}` in the last {CLUSTER_WINDOW_DAYS} days!"
        )
    if is_whale:
        banners.append(f"🐋 **WHALE TRADE:** Disclosed size exceeds $500,000 ({amount})")
    banner_block = ("\n" + "\n".join(banners)) if banners else ""

    prefix = "[TEST] " if is_test else ""
    print(f"\n{prefix}[ALERT] [{chamber}] {politician} | {ticker} | {tx_type} | {amount} | {lag_badge}")

    if not DISCORD_WEBHOOK_URL:
        print("[!] DISCORD_WEBHOOK_URL is not set; skipping HTTP post.")
        return

    fields = [
        {"name": "Member", "value": f"{politician}{meta_tag}"[:1024], "inline": True},
        {"name": "Ticker", "value": f"`{ticker}`", "inline": True},
        {"name": "Action", "value": tx_type[:1024], "inline": True},
        {"name": "Amount", "value": amount[:1024], "inline": True},
        {"name": "Live Price / Est. Size", "value": market_value[:1024], "inline": True},
        {"name": "Owner", "value": owner[:1024], "inline": True},
        {"name": "Trade → Disclosed", "value": f"{tx_date} → {disc_date} ({lag_badge})"[:1024], "inline": False},
        {"name": "Key Committees", "value": committee_str[:1024], "inline": False},
        {"name": "Asset", "value": asset[:1024], "inline": False},
    ]

    if link:
        fields.append({"name": "Official Filing", "value": f"[View {chamber} PTR]({link})", "inline": False})

    title_prefix = "🧪 [TEST] " if is_test else ("🔥 " if (is_cluster or is_whale) else "🚨 ")
    footer_suffix = " • Test Alert" if is_test else ""

    embed = {
        "title": f"{title_prefix}Congress Trade Alert — {ticker}"[:256],
        "description": f"**Filter:** {trigger_text}{banner_block}",
        "color": get_embed_color(tx_type, is_cluster=is_cluster, is_whale=is_whale),
        "fields": fields,
        "footer": {"text": f"U.S. {chamber} Financial Disclosure{footer_suffix}"},
    }

    payload = {
        "username": "Congress Trade Tracker",
        "embeds": [embed],
    }

    clean_role_id = DISCORD_ROLE_ID.strip()
    if clean_role_id and (is_cluster or is_whale):
        ping_reasons = []
        if is_cluster:
            ping_reasons.append(f"Cluster Buy ({cluster_count} members)")
        if is_whale:
            ping_reasons.append(f"Trade > $500k ({amount})")
        payload["content"] = f"<@&{clean_role_id}> **Priority Signal:** {' + '.join(ping_reasons)}"
        payload["allowed_mentions"] = {"parse": [], "roles": [clean_role_id]}
    else:
        payload["allowed_mentions"] = {"parse": []}

    try:
        resp = requests.post(DISCORD_WEBHOOK_URL, json=payload, timeout=10)
        resp.raise_for_status()
        print("[✓] Discord embed delivered successfully.")
        time.sleep(0.5)
    except requests.RequestException as e:
        print(f"[!] Discord webhook delivery failed: {e}")


# --- WEEKLY DIGEST SUMMARY ---
def send_weekly_summary(is_test: bool = False) -> None:
    """Compile and post a 7-day Discord digest of the largest congressional equity purchases."""
    state = load_state()
    party_map = get_party_map(state)

    if not is_test:
        for chamber, endpoint in CHAMBER_ENDPOINTS.items():
            trades = fetch_chamber_trades(chamber, endpoint)
            for trade in reversed(trades):
                trade_id = generate_trade_id(trade, chamber)
                politician = f"{trade.get('firstName', '')} {trade.get('lastName', '')}".strip()
                party_code = normalize_party(trade.get("party") or party_map.get(politician.lower(), ""))
                record_and_check_cluster(state, trade, chamber, party_code, trade_id)
        save_state(state)

    cutoff_ts = time.time() - (WEEKLY_SUMMARY_DAYS * 86400)
    weekly_buys = []

    if is_test:
        weekly_buys = [
            {
                "member": "Tommy Tuberville",
                "chamber": "Senate",
                "party": "R",
                "ticker": "NVDA",
                "amount": "$500,001 - $1,000,000",
                "lower_usd": 500001,
                "upper_usd": 1000000,
                "tx_date": "2026-12-10",
                "disc_date": "2026-12-12",
            },
            {
                "member": "Nancy Pelosi",
                "chamber": "House",
                "party": "D",
                "ticker": "MSFT",
                "amount": "$250,001 - $500,000",
                "lower_usd": 250001,
                "upper_usd": 500000,
                "tx_date": "2026-12-09",
                "disc_date": "2026-12-11",
            },
            {
                "member": "Mark Warner",
                "chamber": "Senate",
                "party": "D",
                "ticker": "PLTR",
                "amount": "$100,001 - $250,000",
                "lower_usd": 100001,
                "upper_usd": 250000,
                "tx_date": "2026-12-08",
                "disc_date": "2026-12-10",
            },
        ]
    else:
        for item in state.get("recent_purchases", []):
            dt = parse_date_safe(item.get("date", ""))
            if dt and dt.timestamp() >= cutoff_ts:
                if "lower_usd" not in item:
                    lo, hi = parse_amount_bounds(item.get("amount", ""))
                    item["lower_usd"] = lo
                    item["upper_usd"] = hi
                weekly_buys.append(item)

    if not weekly_buys:
        print(f"[✓] No congressional equity purchases recorded in the last {WEEKLY_SUMMARY_DAYS} days.")
        if not DISCORD_WEBHOOK_URL:
            return
        empty_embed = {
            "title": "📊 Weekly Congress Purchase Digest",
            "description": f"No qualifying U.S. Senate or House equity purchases were disclosed over the past {WEEKLY_SUMMARY_DAYS} days.",
            "color": 0x5865F2,
            "footer": {"text": "U.S. Congress Weekly Summary"},
        }
        requests.post(
            DISCORD_WEBHOOK_URL,
            json={"username": "Congress Trade Tracker", "embeds": [empty_embed], "allowed_mentions": {"parse": []}},
            timeout=10,
        )
        return

    ranked_buys = sorted(
        weekly_buys,
        key=lambda x: (x.get("lower_usd", 0), x.get("upper_usd", 0), x.get("date", "")),
        reverse=True,
    )

    total_count = len(ranked_buys)
    total_lower = sum(x.get("lower_usd", 0) for x in ranked_buys)
    total_upper = sum(x.get("upper_usd", 0) for x in ranked_buys)
    senate_count = sum(1 for x in ranked_buys if x.get("chamber", "").lower() == "senate")
    house_count = sum(1 for x in ranked_buys if x.get("chamber", "").lower() == "house")

    top_trades = ranked_buys[:WEEKLY_TOP_N]
    quote_cache = {}
    for item in top_trades:
        t = item.get("ticker", "")
        if t and t not in quote_cache:
            quote_cache[t] = fetch_live_quote(t)

    leaderboard_lines = []
    for idx, item in enumerate(top_trades, start=1):
        member = item.get("member", "Unknown")
        chamber = item.get("chamber", "Congress")
        party = item.get("party", "")
        tag = f"{chamber} · {party}" if party else chamber
        ticker = item.get("ticker", "N/A")
        amount = item.get("amount", "Unknown")
        disc_date = item.get("disc_date") or item.get("date") or "N/A"

        q = quote_cache.get(ticker)
        price_note = f" | Now `${q['price']:,.2f}`" if q else ""

        committees = lookup_committees(member)
        comm_note = f"\n   ↳ *Committees:* {', '.join(committees[:2])}" if committees else ""

        line = (
            f"**{idx}. {member}** ({tag}) — **`${ticker}`**\n"
            f"   💰 {amount}{price_note} · Disclosed `{disc_date}`{comm_note}"
        )
        leaderboard_lines.append(line)

    leaderboard_text = "\n".join(leaderboard_lines)[:3800]

    ticker_counts = Counter(x.get("ticker", "") for x in ranked_buys if x.get("ticker"))
    top_tickers = ticker_counts.most_common(5)
    hot_tickers_str = " · ".join(f"`${sym}` ({cnt}x)" for sym, cnt in top_tickers) or "None"

    end_date = datetime.now(timezone.utc).strftime("%Y-%m-%d")
    title_prefix = "🧪 [TEST] " if is_test else "📊 "

    embed = {
        "title": f"{title_prefix}Weekly Congress Purchase Digest (Last {WEEKLY_SUMMARY_DAYS} Days)"[:256],
        "description": (
            f"**Total Equity Purchases:** {total_count} ({senate_count} Senate · {house_count} House)\n"
            f"**Est. Total Buy Volume:** {format_compact_usd(total_lower)} – {format_compact_usd(total_upper)}\n"
            f"**Most-Bought Tickers:** {hot_tickers_str}\n\n"
            f"### 🏆 Top {len(top_trades)} Largest Disclosed Purchases\n"
            f"{leaderboard_text}"
        )[:4096],
        "color": 0x2ECC71,
        "footer": {"text": f"U.S. Senate & House STOCK Act Digest • Period ending {end_date}"},
    }

    print("\n" + embed["title"])
    print(embed["description"].replace("**", "").replace("`", ""))

    if not DISCORD_WEBHOOK_URL:
        print("[!] DISCORD_WEBHOOK_URL is not set; skipping HTTP post.")
        return

    payload = {
        "username": "Congress Trade Tracker",
        "embeds": [embed],
        "allowed_mentions": {"parse": []},
    }

    try:
        resp = requests.post(DISCORD_WEBHOOK_URL, json=payload, timeout=10)
        resp.raise_for_status()
        print("[✓] Weekly Discord summary delivered successfully.")
    except requests.RequestException as e:
        print(f"[!] Weekly Discord summary delivery failed: {e}")


# --- ENTRY POINTS ---
def run_test_alert() -> None:
    sample_trade = {
        "firstName": "Tommy",
        "lastName": "Tuberville",
        "symbol": "NVDA",
        "assetDescription": "NVIDIA Corporation - Common Stock",
        "type": "Purchase",
        "amount": "$500,001 - $1,000,000",
        "owner": "Self",
        "transactionDate": "2026-12-12",
        "disclosureDate": "2026-12-14",
        "link": "https://efdsearch.senate.gov/search/",
    }
    send_discord_alert(
        trade=sample_trade,
        chamber="Senate",
        party_code="R",
        reasons=["All Senate Equities ($100,001+)"],
        cluster_count=3,
        is_test=True,
    )


def check_for_new_trades() -> None:
    state = load_state()
    seen_set = set(state.get("seen_ids", []))
    first_run = len(seen_set) == 0
    party_map = get_party_map(state)
    total_alerts = 0

    for chamber, endpoint in CHAMBER_ENDPOINTS.items():
        trades = fetch_chamber_trades(chamber, endpoint)
        if not trades:
            continue

        chamber_alerts = 0
        for trade in reversed(trades):
            trade_id = generate_trade_id(trade, chamber)
            if trade_id in seen_set:
                continue

            seen_set.add(trade_id)
            state["seen_ids"].append(trade_id)

            politician = f"{trade.get('firstName', '')} {trade.get('lastName', '')}".strip()
            party_code = normalize_party(trade.get("party") or party_map.get(politician.lower(), ""))

            cluster_count = record_and_check_cluster(state, trade, chamber, party_code, trade_id)

            if first_run:
                continue

            is_match, reasons = matches_watchlist(trade, chamber, party_map)
            if is_match:
                send_discord_alert(
                    trade=trade,
                    chamber=chamber,
                    party_code=party_code,
                    reasons=reasons,
                    cluster_count=cluster_count,
                )
                chamber_alerts += 1

        total_alerts += chamber_alerts
        if not first_run:
            print(f"[✓] {chamber} poll complete: {chamber_alerts} matching alert(s).")

    save_state(state)

    if first_run:
        print(f"[✓] Initialized state with {len(state['seen_ids'])} existing trades. Watching for $100k+ equities...")
    else:
        print(f"[✓] Run finished. Total Discord alerts sent: {total_alerts}")


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description="Monitor U.S. Senate and House stock disclosures.")
    parser.add_argument(
        "--test",
        action="store_true",
        help="Send a sample enriched Discord alert immediately without modifying state.",
    )
    parser.add_argument(
        "--weekly-summary",
        action="store_true",
        help="Post a 7-day Discord digest of the largest congressional equity purchases.",
    )
    args = parser.parse_args()

    if args.weekly_summary:
        print("Generating weekly Congress purchase summary...")
        send_weekly_summary(is_test=args.test)
    elif args.test:
        print("Running in --test mode...")
        run_test_alert()
    else:
        print("Checking U.S. Senate + House disclosures ($100,001+ equities)...")
        check_for_new_trades()
