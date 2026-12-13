import argparse
import hashlib
import json
import os
import time
import requests

# --- API & RUNTIME CONFIGURATION ---
FMP_API_KEY = os.getenv("FMP_API_KEY", "YOUR_FMP_API_KEY")
DISCORD_WEBHOOK_URL = os.getenv("DISCORD_WEBHOOK_URL", "")
STATE_FILE = "seen_congress_trades.json"

# --- WATCHLIST FILTERS ---
# Leave any list empty ([]) to ignore that filter dimension.
WATCHLIST = {
    "chambers": [
        "Senate",
        "House",
    ],
    "politicians": [
        "Tommy Tuberville",
        "Nancy Pelosi",
        "Markwayne Mullin",
    ],
    "tickers": [
        "NVDA",
        "MSFT",
        "PLTR",
    ],
    "parties": [
        # Accepted values: "D" / "Democrat", "R" / "Republican", "I" / "Independent"
    ],
    "transaction_types": [
        # E.g., ["Purchase"] to ignore sales, or leave empty for all types
    ],
    "min_amount": 15001,  # Minimum lower-bound trade size in USD (0 = all sizes)
}

# "ANY" = alert if trade matches AT LEAST ONE active watchlist (politicians OR tickers OR parties)
# "ALL" = alert only if trade matches EVERY active watchlist simultaneously
MATCH_MODE = "ANY"

CHAMBER_ENDPOINTS = {
    "Senate": f"https://financialmodelingprep.com/stable/senate-latest?page=0&limit=100&apikey={FMP_API_KEY}",
    "House": f"https://financialmodelingprep.com/stable/house-latest?page=0&limit=100&apikey={FMP_API_KEY}",
}
POSITIONS_ENDPOINT = f"https://financialmodelingprep.com/stable/senate-positions?apikey={FMP_API_KEY}"


def load_seen_ids() -> set:
    if os.path.exists(STATE_FILE):
        with open(STATE_FILE, "r", encoding="utf-8") as f:
            return set(json.load(f))
    return set()


def save_seen_ids(seen_ids: set) -> None:
    with open(STATE_FILE, "w", encoding="utf-8") as f:
        json.dump(list(seen_ids), f, indent=2)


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


def fetch_party_map() -> dict:
    """Build a lookup map of lowercase politician names -> party code ('D', 'R', 'I')."""
    party_map = {}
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
    except requests.RequestException as e:
        print(f"[!] Could not fetch congressional party directory: {e}")
    return party_map


def generate_trade_id(trade: dict, chamber: str) -> str:
    """Create a deterministic unique hash including chamber to prevent collisions."""
    raw = (
        f"{chamber}_{trade.get('firstName', '')}_{trade.get('lastName', '')}_"
        f"{trade.get('symbol', '')}_{trade.get('transactionDate', '')}_"
        f"{trade.get('disclosureDate', '')}_{trade.get('type', '')}_"
        f"{trade.get('amount', '')}_{trade.get('owner', '')}"
    )
    return hashlib.sha256(raw.encode("utf-8")).hexdigest()


def parse_min_amount(amount_str: str) -> int:
    if not amount_str:
        return 0
    cleaned = amount_str.replace("$", "").replace(",", "").split("-")[0].strip()
    return int(cleaned) if cleaned.isdigit() else 0


def matches_watchlist(trade: dict, chamber: str, party_map: dict) -> tuple[bool, list[str]]:
    # 1. Hard constraints: Chamber, minimum dollar amount, and transaction type
    allowed_chambers = {c.strip().lower() for c in WATCHLIST.get("chambers", []) if c.strip()}
    if allowed_chambers and chamber.lower() not in allowed_chambers:
        return False, []

    if parse_min_amount(trade.get("amount", "")) < WATCHLIST.get("min_amount", 0):
        return False, []

    allowed_tx = [t.strip().lower() for t in WATCHLIST.get("transaction_types", []) if t.strip()]
    tx_type = (trade.get("type") or "").strip().lower()
    if allowed_tx and not any(t in tx_type for t in allowed_tx):
        return False, []

    # 2. Watchlist dimension checks
    politician_name = f"{trade.get('firstName', '')} {trade.get('lastName', '')}".strip()
    politician_lower = politician_name.lower()
    ticker = (trade.get("symbol") or "").strip().upper()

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
        return True, [f"All {chamber} Trades"]

    if MATCH_MODE.upper() == "ALL":
        return all(active_checks), matched_reasons
    return any(active_checks), matched_reasons


def get_embed_color(tx_type: str) -> int:
    """Return decimal RGB color: green for buys, red for sales, blurple otherwise."""
    lower = tx_type.lower()
    if "purchase" in lower or "buy" in lower:
        return 0x2ECC71  # Green
    if "sale" in lower or "sell" in lower:
        return 0xE74C3C  # Red
    return 0x5865F2      # Discord Blurple


def send_discord_alert(trade: dict, chamber: str, party_code: str, reasons: list[str], is_test: bool = False) -> None:
    politician = f"{trade.get('firstName', '')} {trade.get('lastName', '')}".strip()
    district = (trade.get("district") or "").strip()
    meta_parts = [chamber]
    if district:
        meta_parts.append(district)
    if party_code:
        meta_parts.append(party_code)
    meta_tag = f" ({' · '.join(meta_parts)})"

    ticker = trade.get("symbol") or "N/A"
    asset = (trade.get("assetDescription") or "Unknown Asset")[:200]
    tx_type = trade.get("type") or "Unknown"
    amount = trade.get("amount") or "Unknown"
    owner = (trade.get("owner") or "Self").strip()
    tx_date = trade.get("transactionDate") or "N/A"
    disc_date = trade.get("disclosureDate") or "N/A"
    link = trade.get("link") or ""
    trigger_text = ", ".join(reasons)[:256]

    prefix = "[TEST] " if is_test else ""
    print(f"\n{prefix}[ALERT] [{chamber}] {politician} | {ticker} | {tx_type} | {amount}")

    if not DISCORD_WEBHOOK_URL:
        print("[!] DISCORD_WEBHOOK_URL is not set; skipping HTTP post.")
        return

    fields = [
        {"name": "Member", "value": f"{politician}{meta_tag}"[:1024], "inline": True},
        {"name": "Ticker", "value": f"`{ticker}`", "inline": True},
        {"name": "Action", "value": tx_type[:1024], "inline": True},
        {"name": "Amount", "value": amount[:1024], "inline": True},
        {"name": "Owner", "value": owner[:1024], "inline": True},
        {"name": "Trade / Disclosed", "value": f"{tx_date} → {disc_date}"[:1024], "inline": True},
        {"name": "Asset", "value": asset[:1024], "inline": False},
    ]

    if link:
        fields.append({"name": "Official Filing", "value": f"[View {chamber} PTR]({link})", "inline": False})

    title_prefix = "🧪 [TEST] " if is_test else "🚨 "
    footer_suffix = " • Test Alert" if is_test else ""

    embed = {
        "title": f"{title_prefix}Congress Watchlist Alert — {ticker}"[:256],
        "description": f"**Matched:** {trigger_text}",
        "color": get_embed_color(tx_type),
        "fields": fields,
        "footer": {"text": f"U.S. {chamber} Financial Disclosure{footer_suffix}"},
    }

    payload = {
        "username": "Congress Trade Tracker",
        "embeds": [embed],
    }

    try:
        resp = requests.post(DISCORD_WEBHOOK_URL, json=payload, timeout=10)
        resp.raise_for_status()
        print("[✓] Discord embed delivered successfully.")
        time.sleep(0.5)
    except requests.RequestException as e:
        print(f"[!] Discord webhook delivery failed: {e}")


def run_test_alert() -> None:
    """Send a synthetic trade alert to verify Discord webhook formatting."""
    sample_trade = {
        "firstName": "Tommy",
        "lastName": "Tuberville",
        "symbol": "NVDA",
        "assetDescription": "NVIDIA Corporation - Common Stock",
        "type": "Purchase",
        "amount": "$50,001 - $100,000",
        "owner": "Self",
        "transactionDate": "2026-12-10",
        "disclosureDate": "2026-12-13",
        "link": "https://efdsearch.senate.gov/search/",
    }
    send_discord_alert(
        trade=sample_trade,
        chamber="Senate",
        party_code="R",
        reasons=["Senate: Tommy Tuberville", "Ticker: $NVDA"],
        is_test=True,
    )


def check_for_new_trades(party_map: dict) -> None:
    seen_ids = load_seen_ids()
    first_run = len(seen_ids) == 0
    total_alerts = 0

    for chamber, endpoint in CHAMBER_ENDPOINTS.items():
        try:
            response = requests.get(endpoint, timeout=20)
            response.raise_for_status()
            trades = response.json()
        except requests.RequestException as e:
            print(f"[!] {chamber} API request failed: {e}")
            continue

        if not isinstance(trades, list):
            print(f"[!] Unexpected {chamber} API response: {trades}")
            continue

        chamber_alerts = 0
        for trade in reversed(trades):
            trade_id = generate_trade_id(trade, chamber)
            if trade_id in seen_ids:
                continue

            seen_ids.add(trade_id)

            if first_run:
                continue

            is_match, reasons = matches_watchlist(trade, chamber, party_map)
            if is_match:
                politician_lower = f"{trade.get('firstName', '')} {trade.get('lastName', '')}".strip().lower()
                party_code = normalize_party(trade.get("party") or party_map.get(politician_lower, ""))
                send_discord_alert(trade, chamber, party_code, reasons)
                chamber_alerts += 1

        total_alerts += chamber_alerts
        if not first_run:
            print(f"[✓] {chamber} poll complete: {chamber_alerts} matching alert(s).")

    save_seen_ids(seen_ids)

    if first_run:
        print(f"[✓] Initialized state with {len(seen_ids)} existing Senate & House trades. Watching for matches...")
    else:
        print(f"[✓] Run finished. Total Discord alerts sent: {total_alerts}")


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description="Monitor U.S. Senate and House stock disclosures.")
    parser.add_argument(
        "--test",
        action="store_true",
        help="Send a sample Discord alert immediately without modifying seen_congress_trades.json.",
    )
    args = parser.parse_args()

    if args.test:
        print("Running in --test mode...")
        run_test_alert()
    else:
        print("Loading congressional directory & checking Senate + House disclosures...")
        congress_parties = fetch_party_map()
        check_for_new_trades(congress_parties)
