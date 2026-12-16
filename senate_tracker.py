import argparse
from collections import Counter
from datetime import datetime, timedelta, timezone
import hashlib
import io
import json
import os
import re
import time
import xml.etree.ElementTree as ET
import zipfile
from pypdf import PdfReader
import requests

# --- RUNTIME CONFIGURATION (DIRECT .GOV SOURCES — NO API KEY NEEDED) ---
DISCORD_WEBHOOK_URL = os.getenv("DISCORD_WEBHOOK_URL", "")
DISCORD_ROLE_ID = os.getenv("DISCORD_ROLE_ID", "")  # Numeric Discord Role ID (e.g., "123456789012345678")
STATE_FILE = "seen_congress_trades.json"

MAX_SEEN_IDS = 2500
LEGISLATOR_CACHE_TTL_SECONDS = 7 * 24 * 3600
CLUSTER_WINDOW_DAYS = 30
CLUSTER_MIN_MEMBERS = 3
WEEKLY_SUMMARY_DAYS = 7
WEEKLY_TOP_N = 10
WHALE_PING_MIN_AMOUNT = 500001  # Ping role for $500,001+ brackets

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
    "require_valid_ticker": True,
    "include_scanned_house_pdfs": False,  # Set True if you also want alerts on non-searchable scanned House PDFs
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

MATCH_MODE = "ANY"

# Official .gov endpoints
LEGISLATORS_CURRENT_URL = (
    "https://raw.githubusercontent.com/unitedstates/congress-legislators/main/legislators-current.json"
)
SENATE_EFD_HOME = "https://efdsearch.senate.gov/search/home/"
SENATE_EFD_DATA = "https://efdsearch.senate.gov/search/report/data/"

COMMITTEE_DIRECTORY = {
    # --- U.S. SENATORS ---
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
    "tom cotton": ["Senate Intelligence (Chair)", "Armed Services", "Judiciary"],
    "mark warner": ["Senate Intelligence (Vice Chair)", "Finance", "Banking"],
    "susan collins": ["Senate Intelligence", "Appropriations (Chair)"],
    "james lankford": ["Senate Intelligence", "Finance", "Homeland Security"],
    "jerry moran": ["Senate Intelligence", "Appropriations", "Commerce"],
    "angus king": ["Senate Intelligence", "Armed Services", "Energy & Natural Resources"],
    "martin heinrich": ["Senate Intelligence", "Energy & Natural Resources (Ranking)", "Appropriations"],
    "jon ossoff": ["Senate Intelligence", "Appropriations"],
    "mike lee": ["Senate Energy & Natural Resources (Chair)", "Judiciary", "Budget"],
    "dave mccormick": ["Senate Energy & Natural Resources", "Banking", "Foreign Relations"],
    "ruben gallego": ["Senate Energy & Natural Resources", "Banking", "Homeland Security"],
    "john hickenlooper": ["Senate Energy & Natural Resources", "Commerce & Science", "HELP"],
    "lisa murkowski": ["Senate Energy & Natural Resources", "Appropriations", "Indian Affairs (Chair)"],
    "john hoeven": ["Senate Energy & Natural Resources", "Appropriations", "Agriculture"],
    "ted cruz": ["Senate Commerce & Science (Chair)", "Judiciary", "Foreign Relations"],
    "shelley moore capito": ["Senate Environment (Chair)", "Appropriations", "Commerce"],

    # --- U.S. REPRESENTATIVES ---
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
        "legislator_cache": {"updated_at": 0, "map": {}},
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
            default_state["legislator_cache"] = data.get("legislator_cache", default_state["legislator_cache"])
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


# --- HELPERS ---
def parse_date_safe(date_str: str):
    if not date_str:
        return None
    for fmt in ("%Y-%m-%d", "%m/%d/%Y", "%Y/%m/%d", "%m/%d/%y"):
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
    if clean in {"N/A", "NA", "NONE", "--", "-", "NULL", "UNKNOWN", "PTR"}:
        return False
    return bool(re.match(r"^[A-Z]{1,5}(\.[A-Z])?$", clean))


def is_excluded_asset(asset_desc: str) -> bool:
    desc_lower = (asset_desc or "").strip().lower()
    excluded_kw = [kw.strip().lower() for kw in WATCHLIST.get("exclude_asset_keywords", []) if kw.strip()]
    return bool(excluded_kw and any(kw in desc_lower for kw in excluded_kw))


def parse_amount_bounds(amount_str: str) -> tuple[int, int]:
    if not amount_str:
        return 0, 0
    numbers = [int(n.replace(",", "")) for n in re.findall(r"\d[\d,]*", str(amount_str))]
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


# --- CONGRESS LEGISLATOR DIRECTORY ---
def get_legislator_directory(state: dict) -> dict:
    cache = state.get("legislator_cache", {})
    now = time.time()
    if cache.get("map") and (now - cache.get("updated_at", 0)) < LEGISLATOR_CACHE_TTL_SECONDS:
        return cache["map"]

    leg_map = dict(cache.get("map", {}))
    try:
        resp = requests.get(LEGISLATORS_CURRENT_URL, timeout=20)
        resp.raise_for_status()
        legislators = resp.json()
        if isinstance(legislators, list):
            for person in legislators:
                name_obj = person.get("name", {})
                terms = person.get("terms", [])
                if not terms:
                    continue
                latest_term = terms[-1]
                party = normalize_party(latest_term.get("party", ""))
                term_type = latest_term.get("type", "")
                chamber = "Senate" if term_type == "sen" else ("House" if term_type == "rep" else "")
                state_code = latest_term.get("state", "")
                dist_num = latest_term.get("district")
                district = f"{state_code}{dist_num:02d}" if (chamber == "House" and isinstance(dist_num, int)) else state_code

                info = {"party": party, "chamber": chamber, "district": district}
                official = (name_obj.get("official_full") or "").strip().lower()
                first_last = f"{name_obj.get('first', '')} {name_obj.get('last', '')}".strip().lower()
                if official:
                    leg_map[official] = info
                if first_last:
                    leg_map[first_last] = info

            state["legislator_cache"] = {"updated_at": now, "map": leg_map}
            print(f"[✓] Refreshed official Congress directory ({len(leg_map)} entries cached for 7d).")
    except requests.RequestException as e:
        print(f"[!] Could not refresh legislator directory (using cached map): {e}")

    return leg_map


def lookup_member_meta(member_name: str, leg_map: dict) -> dict:
    clean = re.sub(r"\s+", " ", member_name.strip().lower())
    if clean in leg_map:
        return leg_map[clean]
    tokens = [t.rstrip(".") for t in clean.split(" ") if t]
    if len(tokens) >= 2:
        first_last = f"{tokens[0]} {tokens[-1]}"
        if first_last in leg_map:
            return leg_map[first_last]
    return {}


# --- OFFICIAL .GOV SCRAPERS (SENATE EFD + HOUSE CLERK PDF PARSER) ---
def fetch_senate_efd_trades(leg_map: dict, lookback_days: int = 14, max_reports: int = 25) -> list[dict]:
    """Query official U.S. Senate eFD (efdsearch.senate.gov) Periodic Transaction Reports."""
    session = requests.Session()
    session.headers.update({
        "User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 Chrome/124.0 Safari/537.36",
        "Referer": SENATE_EFD_HOME,
    })

    try:
        home_resp = session.get(SENATE_EFD_HOME, timeout=20)
        home_resp.raise_for_status()
        match = re.search(r'name="csrfmiddlewaretoken"\s+value="([^"]+)"', home_resp.text)
        if not match:
            print("[!] Senate eFD: Could not locate CSRF token.")
            return []
        csrf_token = match.group(1)

        agree_resp = session.post(
            SENATE_EFD_HOME,
            data={"prohibition_agreement": "1", "csrfmiddlewaretoken": csrf_token},
            timeout=20,
        )
        agree_resp.raise_for_status()
        csrftoken_cookie = session.cookies.get("csrftoken", csrf_token)

        start_date = (datetime.now(timezone.utc) - timedelta(days=lookback_days)).strftime("%m/%d/%Y 00:00:00")
        end_date = datetime.now(timezone.utc).strftime("%m/%d/%Y 23:59:59")

        data_resp = session.post(
            SENATE_EFD_DATA,
            headers={"X-CSRFToken": csrftoken_cookie, "X-Requested-With": "XMLHttpRequest"},
            data={
                "start": "0",
                "length": str(max_reports),
                "report_types": "[11]",
                "filer_types": "[1]",
                "submitted_start_date": start_date,
                "submitted_end_date": end_date,
                "candidate_state": "",
                "senator_state": "",
                "office_id": "",
                "first_name": "",
                "last_name": "",
            },
            timeout=25,
        )
        data_resp.raise_for_status()
        rows = data_resp.json().get("data", [])
        print(f"[✓] Senate eFD returned {len(rows)} recent PTR filing(s).")

        extracted_trades = []
        for row in rows:
            if len(row) < 5:
                continue
            first_name = re.sub(r"<[^>]+>", "", row[0]).strip()
            last_name = re.sub(r"<[^>]+>", "", row[1]).strip()
            member = f"{first_name} {last_name}".strip()
            href_match = re.search(r'href="([^"]+)"', row[3])
            rel_link = href_match.group(1) if href_match else ""
            full_link = f"https://efdsearch.senate.gov{rel_link}" if rel_link.startswith("/") else rel_link
            disc_dt = parse_date_safe(row[4])
            disc_date = disc_dt.strftime("%Y-%m-%d") if disc_dt else row[4].strip()

            meta = lookup_member_meta(member, leg_map)
            party = meta.get("party", "")
            district = meta.get("district", "")

            if "/ptr/" in full_link:
                try:
                    ptr_resp = session.get(full_link, timeout=15)
                    ptr_resp.raise_for_status()
                    tr_blocks = re.findall(r"<tr[^>]*>(.*?)</tr>", ptr_resp.text, flags=re.S | re.I)
                    for tr in tr_blocks:
                        tds = [
                            re.sub(r"\s+", " ", re.sub(r"<[^>]+>", "", td)).strip()
                            for td in re.findall(r"<td[^>]*>(.*?)</td>", tr, flags=re.S | re.I)
                        ]
                        if len(tds) >= 8 and tds[0].isdigit():
                            tx_dt = parse_date_safe(tds[1])
                            tx_date = tx_dt.strftime("%Y-%m-%d") if tx_dt else tds[1]
                            extracted_trades.append({
                                "member": member,
                                "chamber": "Senate",
                                "party": party,
                                "district": district,
                                "symbol": tds[3].upper(),
                                "assetDescription": tds[4],
                                "type": tds[6],
                                "amount": tds[7],
                                "owner": tds[2] or "Self",
                                "transactionDate": tx_date,
                                "disclosureDate": disc_date,
                                "link": full_link,
                            })
                    time.sleep(0.3)
                except Exception as ptr_err:
                    print(f"[!] Could not parse Senate PTR {full_link}: {ptr_err}")

        print(f"[✓] Extracted {len(extracted_trades)} individual Senate trade row(s).")
        return extracted_trades

    except Exception as e:
        print(f"[!] Senate eFD scrape failed: {e}")
        return []


def parse_house_ptr_pdf(
    pdf_bytes: bytes,
    member: str,
    party: str,
    district: str,
    disc_date: str,
    ptr_link: str,
) -> list[dict]:
    """Extract individual equity transactions from a U.S. House Clerk PTR PDF using pypdf."""
    try:
        reader = PdfReader(io.BytesIO(pdf_bytes))
        full_text = "\n".join(page.extract_text() or "" for page in reader.pages)
    except Exception as e:
        print(f"[!] pypdf failed to read {ptr_link}: {e}")
        return []

    # Collapse whitespace/newlines so multi-line table rows can be parsed cleanly
    flat = re.sub(r"\s+", " ", full_text).strip()
    if len(flat) < 40:
        return []

    # House PTR standard amount brackets
    amount_pattern = re.compile(
        r"(\$1,001\s*-\s*\$15,000|\$15,001\s*-\s*\$50,000|\$50,001\s*-\s*\$100,000|"
        r"\$100,001\s*-\s*\$250,000|\$250,001\s*-\s*\$500,000|\$500,001\s*-\s*\$1,000,000|"
        r"\$1,000,001\s*-\s*\$5,000,000|\$5,000,001\s*-\s*\$25,000,000|"
        r"\$25,000,001\s*-\s*\$50,000,000|Over\s*\$50,000,000|\$50,000,000\+)",
        flags=re.I,
    )

    # Match ticker symbols enclosed in parentheses e.g. "(NVDA)" or "(BRK.B)"
    ticker_matches = list(re.finditer(r"\(([A-Z]{1,5}(?:\.[A-Z])?)\)", flat))
    if not ticker_matches:
        return []

    parsed_rows = []
    for idx, t_match in enumerate(ticker_matches):
        ticker = t_match.group(1).upper()
        if not is_valid_equity_ticker(ticker):
            continue

        # Look backward up to 140 chars for asset name & owner code (SP, JT, DC)
        pre_start = max(0, t_match.start() - 140)
        pre_window = flat[pre_start:t_match.start()].strip()

        # Trim everything before the previous row's dollar amount or status marker if present
        pre_window = re.split(r"(?:New|Subholding Of:|Filing Status:|\$\d[\d,]*)", pre_window)[-1].strip()
        owner_match = re.match(r"^(SP|JT|DC)\b\s*(.*)$", pre_window)
        if owner_match:
            owner_code = {"SP": "Spouse", "JT": "Joint", "DC": "Dependent Child"}.get(owner_match.group(1), "Self")
            asset_desc = owner_match.group(2).strip() or f"{ticker} Equity"
        else:
            owner_code = "Self"
            asset_desc = pre_window or f"{ticker} Equity"

        # Look forward until the next ticker match (or 260 chars) for tx_type, dates, and amount
        next_start = ticker_matches[idx + 1].start() if (idx + 1) < len(ticker_matches) else len(flat)
        post_window = flat[t_match.end():min(next_start, t_match.end() + 260)]

        amt_match = amount_pattern.search(post_window)
        if not amt_match:
            continue
        amount_str = re.sub(r"\s+", " ", amt_match.group(1)).strip()

        # Transaction type appears between ticker and dollar bracket: P, S, S (partial), E
        between = post_window[:amt_match.start()]
        tx_match = re.search(r"\b(S\s*\(partial\)|P|S|E)\b", between, flags=re.I)
        raw_tx = (tx_match.group(1) if tx_match else "").upper().replace(" ", "")
        if raw_tx == "P":
            tx_type = "Purchase"
        elif raw_tx == "S":
            tx_type = "Sale"
        elif raw_tx.startswith("S("):
            tx_type = "Sale (Partial)"
        elif raw_tx == "E":
            tx_type = "Exchange"
        else:
            tx_type = "Unknown"

        dates = re.findall(r"\b(\d{2}/\d{2}/\d{4})\b", between)
        tx_dt = parse_date_safe(dates[0]) if dates else None
        tx_date = tx_dt.strftime("%Y-%m-%d") if tx_dt else disc_date

        parsed_rows.append({
            "member": member,
            "chamber": "House",
            "party": party,
            "district": district,
            "symbol": ticker,
            "assetDescription": asset_desc[:200],
            "type": tx_type,
            "amount": amount_str,
            "owner": owner_code,
            "transactionDate": tx_date,
            "disclosureDate": disc_date,
            "link": ptr_link,
        })

    return parsed_rows


def fetch_house_clerk_filings(leg_map: dict, lookback_days: int = 14, max_pdfs: int = 25) -> list[dict]:
    """
    Download the official U.S. House Clerk XML index and parse individual trade rows
    from recent Periodic Transaction Report (PTR) PDFs using pypdf.
    """
    year = datetime.now(timezone.utc).year
    url = f"https://disclosures-clerk.house.gov/public_disc/financial-pdfs/{year}FD.zip"
    headers = {"User-Agent": "Mozilla/5.0 (CongressTradeTracker/1.0)"}

    try:
        resp = requests.get(url, headers=headers, timeout=25)
        resp.raise_for_status()
        with zipfile.ZipFile(io.BytesIO(resp.content)) as zf:
            xml_names = [n for n in zf.namelist() if n.lower().endswith(".xml")]
            if not xml_names:
                return []
            xml_bytes = zf.read(xml_names[0])

        root = ET.fromstring(xml_bytes)
        cutoff = datetime.now(timezone.utc) - timedelta(days=lookback_days)
        recent_reports = []

        for member_el in root.findall(".//Member"):
            filing_type = (member_el.findtext("FilingType") or "").strip().upper()
            if filing_type != "P":
                continue
            filing_date_raw = (member_el.findtext("FilingDate") or "").strip()
            disc_dt = parse_date_safe(filing_date_raw)
            if not disc_dt or disc_dt < cutoff:
                continue

            first = (member_el.findtext("First") or "").strip()
            last = (member_el.findtext("Last") or "").strip()
            member = f"{first} {last}".strip()
            doc_id = (member_el.findtext("DocID") or "").strip()
            state_dst = (member_el.findtext("StateDst") or "").strip()
            if not doc_id:
                continue

            recent_reports.append({
                "member": member,
                "doc_id": doc_id,
                "state_dst": state_dst,
                "disc_date": disc_dt.strftime("%Y-%m-%d"),
            })

        recent_reports.sort(key=lambda x: x["disc_date"], reverse=True)
        target_reports = recent_reports[:max_pdfs]
        print(f"[✓] House Clerk XML index found {len(recent_reports)} PTR filing(s); parsing newest {len(target_reports)} PDF(s)...")

        extracted_trades = []
        for rep in target_reports:
            member = rep["member"]
            doc_id = rep["doc_id"]
            disc_date = rep["disc_date"]
            ptr_link = f"https://disclosures-clerk.house.gov/public_disc/ptr-pdfs/{year}/{doc_id}.pdf"
            meta = lookup_member_meta(member, leg_map)
            party = meta.get("party", "")
            district = rep["state_dst"] or meta.get("district", "")

            try:
                pdf_resp = requests.get(ptr_link, headers=headers, timeout=15)
                pdf_resp.raise_for_status()
                pdf_trades = parse_house_ptr_pdf(
                    pdf_bytes=pdf_resp.content,
                    member=member,
                    party=party,
                    district=district,
                    disc_date=disc_date,
                    ptr_link=ptr_link,
                )
                if pdf_trades:
                    extracted_trades.extend(pdf_trades)
                elif WATCHLIST.get("include_scanned_house_pdfs", False):
                    extracted_trades.append({
                        "member": member,
                        "chamber": "House",
                        "party": party,
                        "district": district,
                        "symbol": "PTR",
                        "assetDescription": f"Scanned/Handwritten House PTR PDF (Doc #{doc_id})",
                        "type": "PTR Filing",
                        "amount": "See PDF",
                        "owner": "Member/Spouse",
                        "transactionDate": disc_date,
                        "disclosureDate": disc_date,
                        "link": ptr_link,
                        "is_scanned_pdf": True,
                    })
                time.sleep(0.25)
            except Exception as pdf_err:
                print(f"[!] Could not download House PDF {ptr_link}: {pdf_err}")

        print(f"[✓] Extracted {len(extracted_trades)} individual House trade row(s) from PDFs.")
        return extracted_trades

    except Exception as e:
        print(f"[!] House Clerk XML/PDF fetch failed: {e}")
        return []


# --- LIVE MARKET QUOTE ENRICHMENT ---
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


# --- PURCHASE HISTORY ---
def record_and_check_cluster(
    state: dict,
    trade: dict,
    chamber: str,
    party_code: str,
    trade_id: str,
) -> int:
    ticker = (trade.get("symbol") or "").strip().upper()
    tx_type = (trade.get("type") or "").strip()
    asset_desc = trade.get("assetDescription") or ""

    if not is_valid_equity_ticker(ticker):
        return 0
    if is_excluded_asset(asset_desc):
        return 0
    if "purchase" not in tx_type.lower() and "buy" not in tx_type.lower():
        return 0

    member = trade.get("member") or "Unknown"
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


# --- WATCHLIST FILTERING ---
def generate_trade_id(trade: dict) -> str:
    raw = (
        f"{trade.get('chamber', '')}_{trade.get('member', '')}_"
        f"{trade.get('symbol', '')}_{trade.get('transactionDate', '')}_"
        f"{trade.get('disclosureDate', '')}_{trade.get('type', '')}_"
        f"{trade.get('amount', '')}_{trade.get('link', '')}"
    )
    return hashlib.sha256(raw.encode("utf-8")).hexdigest()


def matches_watchlist(trade: dict) -> tuple[bool, list[str]]:
    chamber = trade.get("chamber") or "Congress"
    allowed_chambers = {c.strip().lower() for c in WATCHLIST.get("chambers", []) if c.strip()}
    if allowed_chambers and chamber.lower() not in allowed_chambers:
        return False, []

    is_scanned = bool(trade.get("is_scanned_pdf"))

    if not is_scanned:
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
    else:
        ticker = "PTR"

    politician_name = trade.get("member") or "Unknown"
    politician_lower = politician_name.lower()
    party_code = normalize_party(trade.get("party", ""))

    active_checks = []
    matched_reasons = []

    target_politicians = [p.strip().lower() for p in WATCHLIST.get("politicians", []) if p.strip()]
    if target_politicians:
        hit = any(target in politician_lower for target in target_politicians)
        active_checks.append(hit)
        if hit:
            matched_reasons.append(f"{chamber}: {politician_name}")

    target_tickers = {t.strip().upper() for t in WATCHLIST.get("tickers", []) if t.strip()}
    if target_tickers and not is_scanned:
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
        label = "Scanned House PTR PDF" if is_scanned else f"All {chamber} Equities ($100,001+)"
        return True, [label]

    if MATCH_MODE.upper() == "ALL":
        return all(active_checks), matched_reasons
    return any(active_checks), matched_reasons


# --- DISCORD EMBED & ROLE PING DELIVERY ---
def get_embed_color(tx_type: str, is_cluster: bool = False, is_whale: bool = False) -> int:
    if is_cluster or is_whale:
        return 0xF1C40F
    lower = tx_type.lower()
    if "purchase" in lower or "buy" in lower:
        return 0x2ECC71
    if "sale" in lower or "sell" in lower:
        return 0xE74C3C
    return 0x5865F2


def send_discord_alert(
    trade: dict,
    reasons: list[str],
    cluster_count: int = 0,
    is_test: bool = False,
) -> None:
    politician = trade.get("member") or "Unknown"
    chamber = trade.get("chamber") or "Congress"
    party_code = normalize_party(trade.get("party", ""))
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

    is_scanned = bool(trade.get("is_scanned_pdf"))
    lower_usd, upper_usd = (0, 0) if is_scanned else parse_amount_bounds(amount)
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
        market_value = "See PDF filing" if is_scanned else "Quote unavailable"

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
    print(f"\n{prefix}[ALERT] [{chamber}] {politician} | {ticker} | {tx_type} | {amount}")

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
        fields.append({"name": "Official Filing", "value": f"[View Official {chamber} PTR]({link})", "inline": False})

    title_prefix = "🧪 [TEST] " if is_test else ("🔥 " if (is_cluster or is_whale) else "🚨 ")
    footer_suffix = " • Test Alert" if is_test else ""

    embed = {
        "title": f"{title_prefix}Congress Trade Alert — {politician} ({ticker})"[:256],
        "description": f"**Filter:** {trigger_text}{banner_block}",
        "color": get_embed_color(tx_type, is_cluster=is_cluster, is_whale=is_whale),
        "fields": fields,
        "footer": {"text": f"Official U.S. {chamber} Financial Disclosure (.gov){footer_suffix}"},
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
    state = load_state()
    leg_map = get_legislator_directory(state)

    if not is_test:
        senate_trades = fetch_senate_efd_trades(leg_map, lookback_days=14, max_reports=30)
        house_trades = fetch_house_clerk_filings(leg_map, lookback_days=14, max_pdfs=30)
        for trade in reversed(senate_trades + house_trades):
            trade_id = generate_trade_id(trade)
            record_and_check_cluster(
                state,
                trade,
                trade.get("chamber", "Congress"),
                trade.get("party", ""),
                trade_id,
            )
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

        leaderboard_lines.append(
            f"**{idx}. {member}** ({tag}) — **`${ticker}`**\n"
            f"   💰 {amount}{price_note} · Disclosed `{disc_date}`{comm_note}"
        )

    leaderboard_text = "\n".join(leaderboard_lines)[:3800]
    ticker_counts = Counter(x.get("ticker", "") for x in ranked_buys if x.get("ticker"))
    hot_tickers_str = " · ".join(f"`${sym}` ({cnt}x)" for sym, cnt in ticker_counts.most_common(5)) or "None"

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
        "footer": {"text": f"Official U.S. Senate & House STOCK Act Digest • Period ending {end_date}"},
    }

    if DISCORD_WEBHOOK_URL:
        resp = requests.post(
            DISCORD_WEBHOOK_URL,
            json={"username": "Congress Trade Tracker", "embeds": [embed], "allowed_mentions": {"parse": []}},
            timeout=10,
        )
        resp.raise_for_status()
        print("[✓] Weekly Discord summary delivered successfully.")


# --- REPLAY LATEST REAL DISCLOSURES ---
def replay_latest_trades(limit: int = 5) -> None:
    state = load_state()
    leg_map = get_legislator_directory(state)

    senate_trades = fetch_senate_efd_trades(leg_map, lookback_days=30, max_reports=30)
    house_trades = fetch_house_clerk_filings(leg_map, lookback_days=30, max_pdfs=30)
    combined = senate_trades + house_trades

    all_recent = []
    for trade in combined:
        is_match, reasons = matches_watchlist(trade)
        if is_match:
            all_recent.append((trade, reasons))

    if not all_recent:
        print("[!] No matching disclosures found in the lookback window.")
        return

    all_recent.sort(key=lambda x: x[0].get("disclosureDate") or "", reverse=True)
    to_send = all_recent[:limit]
    print(f"[✓] Sending {len(to_send)} real official .gov trade(s) to Discord...")

    for trade, reasons in reversed(to_send):
        send_discord_alert(
            trade=trade,
            reasons=[f"Replay · {r}" for r in reasons],
            cluster_count=1,
        )


# --- ENTRY POINTS ---
def run_test_alert() -> None:
    sample_trade = {
        "member": "Tommy Tuberville",
        "chamber": "Senate",
        "party": "R",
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
        reasons=["All Senate Equities ($100,001+)"],
        cluster_count=3,
        is_test=True,
    )


def check_for_new_trades() -> None:
    state = load_state()
    seen_set = set(state.get("seen_ids", []))
    first_run = len(seen_set) == 0
    leg_map = get_legislator_directory(state)

    senate_trades = fetch_senate_efd_trades(leg_map, lookback_days=14, max_reports=25)
    house_trades = fetch_house_clerk_filings(leg_map, lookback_days=14, max_pdfs=25)
    trades = senate_trades + house_trades

    if not trades:
        print("[!] No official disclosures fetched this run.")
        save_state(state)
        return

    total_alerts = 0
    for trade in reversed(trades):
        trade_id = generate_trade_id(trade)
        if trade_id in seen_set:
            continue

        seen_set.add(trade_id)
        state["seen_ids"].append(trade_id)

        chamber = trade.get("chamber", "Congress")
        party_code = normalize_party(trade.get("party", ""))
        cluster_count = record_and_check_cluster(state, trade, chamber, party_code, trade_id)

        if first_run:
            continue

        is_match, reasons = matches_watchlist(trade)
        if is_match:
            send_discord_alert(
                trade=trade,
                reasons=reasons,
                cluster_count=cluster_count,
            )
            total_alerts += 1

    save_state(state)

    if first_run:
        print(f"[✓] Initialized state with {len(state['seen_ids'])} existing official trades.")
    else:
        print(f"[✓] Poll complete. Total Discord alerts sent: {total_alerts}")


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description="Monitor U.S. Senate and House stock disclosures.")
    parser.add_argument("--test", action="store_true", help="Send a sample Discord alert immediately.")
    parser.add_argument("--weekly-summary", action="store_true", help="Post a 7-day Discord digest.")
    parser.add_argument("--replay", type=int, default=0, metavar="N", help="Send N most recent real disclosures.")
    args = parser.parse_args()

    if args.replay > 0:
        print(f"Replaying top {args.replay} real official .gov trades...")
        replay_latest_trades(limit=args.replay)
    elif args.weekly_summary:
        print("Generating weekly Congress purchase summary...")
        send_weekly_summary(is_test=args.test)
    elif args.test:
        print("Running in --test mode...")
        run_test_alert()
    else:
        print("Checking official U.S. Senate eFD + House Clerk PDFs...")
        check_for_new_trades()
