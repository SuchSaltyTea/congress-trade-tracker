import argparse
from collections import Counter, defaultdict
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
from requests.adapters import HTTPAdapter
from urllib3.util.retry import Retry

# --- RUNTIME CONFIGURATION (DIRECT .GOV SOURCES — NO API KEY NEEDED) ---
DISCORD_WEBHOOK_URL = os.getenv("DISCORD_WEBHOOK_URL", "")
DISCORD_ROLE_ID = os.getenv("DISCORD_ROLE_ID", "")  # Numeric Discord Role ID (e.g., "123456789012345678")
STATE_FILE = "seen_congress_trades.json"

MAX_SEEN_IDS = 2500
MAX_PROCESSED_HOUSE_DOCS = 1000
CACHE_TTL_SECONDS = 7 * 24 * 3600           # Refresh official Congress roster & committees every 7 days
SECTOR_CACHE_TTL_SECONDS = 30 * 24 * 3600   # Cache Yahoo Finance sector/industry for 30 days
SECTOR_CACHE_PRUNE_SECONDS = 90 * 24 * 3600 # Drop unused sector cache entries after 90 days
HEARTBEAT_COOLDOWN_SECONDS = 24 * 3600      # At most 1 failure warning per 24h
CLUSTER_WINDOW_DAYS = 30
CLUSTER_MIN_MEMBERS = 3
WEEKLY_SUMMARY_DAYS = 7
WEEKLY_TOP_N = 10
WHALE_PING_MIN_AMOUNT = 500001  # Ping role for $500,001+ brackets
STALE_FILING_LAG_DAYS = 30      # Muted gray color for filings older than 30 days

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
    "min_amount": 50001,      # Minimum lower-bound trade size in USD ($50,001+ bracket)
    "max_filing_lag_days": None,  # Set to e.g. 14 to drop late filings, or None to keep all
    "require_valid_ticker": True,
    "include_scanned_house_pdfs": False,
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

# Official .gov and unitedstates/congress-legislators gh-pages JSON endpoints
LEGISLATORS_CURRENT_URL = (
    "https://unitedstates.github.io/congress-legislators/legislators-current.json"
)
COMMITTEES_CURRENT_URL = (
    "https://unitedstates.github.io/congress-legislators/committees-current.json"
)
COMMITTEE_MEMBERSHIP_URL = (
    "https://unitedstates.github.io/congress-legislators/committee-membership-current.json"
)
SENATE_EFD_HOME = "https://efdsearch.senate.gov/search/home/"
SENATE_EFD_DATA = "https://efdsearch.senate.gov/search/report/data/"

# Sector/industry keyword mapping to Congressional committee keywords
COMMITTEE_OVERLAP_MAP = {
    "armed services": ["defense", "aerospace", "military", "security"],
    "intelligence": ["defense", "aerospace", "cybersecurity", "semiconductor", "software", "telecom", "cloud"],
    "energy": ["energy", "oil", "gas", "utility", "utilities", "power", "solar", "nuclear", "semiconductor", "telecom"],
    "natural resources": ["energy", "oil", "gas", "mining", "metals", "materials"],
    "financial services": ["financial", "bank", "insurance", "asset management", "capital", "fintech", "crypto"],
    "banking": ["financial", "bank", "insurance", "asset management", "capital", "real estate", "crypto"],
    "finance": ["financial", "bank", "healthcare", "pharmaceutical", "biotech", "insurance", "tax"],
    "ways and means": ["healthcare", "pharmaceutical", "financial", "retail", "trade"],
    "health": ["healthcare", "health", "biotech", "pharmaceutical", "medical", "drug"],
    "agriculture": ["agriculture", "farm", "food", "packaged foods", "fertilizer", "consumer defensive"],
    "commerce": ["technology", "telecom", "communication", "media", "aviation", "airline", "railroad", "shipping"],
    "transportation": ["airline", "aviation", "railroad", "trucking", "logistics", "infrastructure", "auto"],
    "science": ["technology", "semiconductor", "software", "aerospace", "biotech"],
    "judiciary": ["technology", "internet", "software", "media", "entertainment"],
}


# --- SHARED HTTP SESSION WITH AUTOMATIC RETRIES ---
def build_retry_session(headers: dict | None = None) -> requests.Session:
    """Create a requests.Session with automatic exponential backoff retries."""
    session = requests.Session()
    retry_policy = Retry(
        total=3,
        backoff_factor=1,
        status_forcelist=[429, 500, 502, 503, 504],
        allowed_methods=frozenset(["GET", "POST"]),
    )
    adapter = HTTPAdapter(max_retries=retry_policy)
    session.mount("https://", adapter)
    session.mount("http://", adapter)
    if headers:
        session.headers.update(headers)
    return session


HTTP = build_retry_session({"User-Agent": "Mozilla/5.0 (CongressTradeTracker/1.0)"})


# --- STATE MANAGEMENT ---
def load_state() -> dict:
    default_state = {
        "seen_ids": [],
        "processed_house_doc_ids": [],
        "legislator_cache": {"updated_at": 0, "map": {}},
        "committee_cache": {"updated_at": 0, "map": {}},
        "sector_cache": {},
        "recent_purchases": [],
        "last_heartbeat_alert_ts": 0,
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
            default_state["processed_house_doc_ids"] = data.get("processed_house_doc_ids", [])[-MAX_PROCESSED_HOUSE_DOCS:]
            default_state["legislator_cache"] = data.get("legislator_cache", default_state["legislator_cache"])
            default_state["committee_cache"] = data.get("committee_cache", default_state["committee_cache"])
            default_state["sector_cache"] = data.get("sector_cache", {})
            default_state["recent_purchases"] = data.get("recent_purchases", [])
            default_state["last_heartbeat_alert_ts"] = data.get("last_heartbeat_alert_ts", 0)
            return default_state
    except (OSError, json.JSONDecodeError) as e:
        print(f"[!] Could not read {STATE_FILE}, starting fresh: {e}")

    return default_state


def save_state(state: dict) -> None:
    state["seen_ids"] = state.get("seen_ids", [])[-MAX_SEEN_IDS:]
    state["processed_house_doc_ids"] = state.get("processed_house_doc_ids", [])[-MAX_PROCESSED_HOUSE_DOCS:]

    # Prune old purchases outside cluster window
    cutoff_ts = time.time() - (CLUSTER_WINDOW_DAYS * 86400)
    pruned_purchases = []
    for item in state.get("recent_purchases", []):
        dt = parse_date_safe(item.get("date", ""))
        if dt and dt.timestamp() >= cutoff_ts:
            pruned_purchases.append(item)
    state["recent_purchases"] = pruned_purchases

    # Prune stale sector_cache entries older than 90 days
    sector_cutoff = time.time() - SECTOR_CACHE_PRUNE_SECONDS
    state["sector_cache"] = {
        sym: info
        for sym, info in state.get("sector_cache", {}).items()
        if isinstance(info, dict) and info.get("updated_at", 0) >= sector_cutoff
    }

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


def compute_filing_lag_days(tx_date_str: str, disc_date_str: str) -> int | None:
    tx_dt = parse_date_safe(tx_date_str)
    disc_dt = parse_date_safe(disc_date_str)
    if not tx_dt or not disc_dt:
        return None
    return max(0, (disc_dt - tx_dt).days)


def format_filing_lag(tx_date_str: str, disc_date_str: str) -> str:
    days = compute_filing_lag_days(tx_date_str, disc_date_str)
    if days is None:
        return "Lag: N/A"
    if days <= 2:
        return f"⚡ Fast ({days}d lag)"
    if days > STALE_FILING_LAG_DAYS:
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


def detect_option_trade(asset_desc: str) -> str | None:
    text = asset_desc or ""
    lower = text.lower()
    if not any(k in lower for k in ("call", "put", "option", "strike", "exp:")):
        return None
    if re.search(r"\bcalls?\b", lower):
        return "CALL Option"
    if re.search(r"\bputs?\b", lower):
        return "PUT Option"
    if re.search(r"\boptions?\b|\bstrike\b|\bexp(?:iration)?\b", lower):
        return "Option Contract"
    return None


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


# --- YAHOO FINANCE SESSION (COOKIE + CRUMB FOR ASSET PROFILE) ---
def init_yahoo_session() -> tuple[requests.Session, str]:
    """Mint a paired cookie and crumb token for Yahoo Finance quoteSummary."""
    session = build_retry_session({
        "User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 Chrome/124.0 Safari/537.36"
    })
    crumb = ""
    try:
        session.get("https://fc.yahoo.com", timeout=8)
        c_resp = session.get("https://query1.finance.yahoo.com/v1/test/getcrumb", timeout=8)
        if c_resp.status_code == 200 and c_resp.text.strip():
            crumb = c_resp.text.strip()
    except Exception:
        pass
    return session, crumb


def fetch_ticker_sector(
    ticker: str,
    state: dict,
    yf_session: requests.Session | None = None,
    crumb: str = "",
) -> dict:
    """Return {"sector": str, "industry": str} cached for 30 days."""
    if not is_valid_equity_ticker(ticker):
        return {"sector": "", "industry": ""}
    cache = state.setdefault("sector_cache", {})
    entry = cache.get(ticker)
    now = time.time()
    if entry and (now - entry.get("updated_at", 0)) < SECTOR_CACHE_TTL_SECONDS:
        return {"sector": entry.get("sector", ""), "industry": entry.get("industry", "")}

    if not yf_session or not crumb:
        return {"sector": "", "industry": ""}

    try:
        url = f"https://query1.finance.yahoo.com/v10/finance/quoteSummary/{ticker}?modules=assetProfile&crumb={crumb}"
        resp = yf_session.get(url, timeout=8)
        resp.raise_for_status()
        res = resp.json().get("quoteSummary", {}).get("result", [])
        if res:
            profile = res[0].get("assetProfile", {})
            sector = (profile.get("sector") or "").strip()
            industry = (profile.get("industry") or "").strip()
            cache[ticker] = {"sector": sector, "industry": industry, "updated_at": now}
            return {"sector": sector, "industry": industry}
    except Exception:
        pass

    return {"sector": "", "industry": ""}


def find_committee_overlaps(committees: list[str], sector: str, industry: str) -> list[str]:
    """Return committee names whose jurisdiction keywords match the stock's sector or industry."""
    if not committees or (not sector and not industry):
        return []
    stock_text = f"{sector} {industry}".lower()
    overlaps = []
    for comm in committees:
        comm_lower = comm.lower()
        for comm_kw, sector_kws in COMMITTEE_OVERLAP_MAP.items():
            if comm_kw in comm_lower and any(sk in stock_text for sk in sector_kws):
                overlaps.append(comm)
                break
    return overlaps


def compute_signal_score(
    lower_usd: int,
    lag_days: int | None,
    has_overlap: bool,
    is_option: bool,
    is_cluster: bool,
    is_bipartisan: bool,
    owner: str,
    tx_type: str,
) -> int:
    """Compute a simple 1–10 conviction/signal score from objective filing attributes."""
    score = 2
    if "purchase" in tx_type.lower() or "buy" in tx_type.lower():
        score += 1
    if lower_usd >= 500001:
        score += 2
    elif lower_usd >= 250001:
        score += 1
    if lag_days is not None and lag_days <= 5:
        score += 1
    if has_overlap:
        score += 2
    if is_option:
        score += 1
    if is_cluster:
        score += 1
    if is_bipartisan:
        score += 1
    if (owner or "").strip().lower() == "self":
        score += 1
    return max(1, min(10, score))


# --- DYNAMIC CONGRESS ROSTER & COMMITTEE DIRECTORY ---
def get_congress_directories(state: dict) -> tuple[dict, dict]:
    now = time.time()
    leg_cache = state.get("legislator_cache", {})
    comm_cache = state.get("committee_cache", {})

    leg_map = dict(leg_cache.get("map", {}))
    comm_map = dict(comm_cache.get("map", {}))

    if not leg_map or (now - leg_cache.get("updated_at", 0)) >= CACHE_TTL_SECONDS:
        try:
            resp = HTTP.get(LEGISLATORS_CURRENT_URL, timeout=20)
            resp.raise_for_status()
            legislators = resp.json()
            if isinstance(legislators, list):
                leg_map = {}
                for person in legislators:
                    name_obj = person.get("name", {})
                    bioguide = person.get("id", {}).get("bioguide", "")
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

                    info = {"party": party, "chamber": chamber, "district": district, "bioguide": bioguide}
                    official = (name_obj.get("official_full") or "").strip().lower()
                    first_last = f"{name_obj.get('first', '')} {name_obj.get('last', '')}".strip().lower()
                    if official:
                        leg_map[official] = info
                    if first_last:
                        leg_map[first_last] = info

                state["legislator_cache"] = {"updated_at": now, "map": leg_map}
                print(f"[✓] Refreshed official Congress roster ({len(leg_map)} entries cached for 7d).")
        except requests.RequestException as e:
            print(f"[!] Could not refresh legislator roster (using cache): {e}")

    if not comm_map or (now - comm_cache.get("updated_at", 0)) >= CACHE_TTL_SECONDS:
        try:
            c_resp = HTTP.get(COMMITTEES_CURRENT_URL, timeout=20)
            c_resp.raise_for_status()
            m_resp = HTTP.get(COMMITTEE_MEMBERSHIP_URL, timeout=20)
            m_resp.raise_for_status()

            committee_names = {}
            for c in c_resp.json():
                cid = c.get("thomas_id")
                cname = (c.get("name") or "").replace("Committee on ", "").replace("Select ", "").strip()
                ctype = (c.get("type") or "").title()
                if cid and cname:
                    committee_names[cid] = f"{ctype} {cname}".strip() if ctype in ("House", "Senate") else cname

            membership = m_resp.json()
            comm_map = defaultdict(list)
            for cid, members in membership.items():
                if cid not in committee_names:
                    continue
                label = committee_names[cid]
                for m in members:
                    bio = m.get("bioguide")
                    title = (m.get("title") or "").strip()
                    if bio:
                        display = f"{label} ({title})" if title else label
                        comm_map[bio].append(display)

            comm_map = dict(comm_map)
            state["committee_cache"] = {"updated_at": now, "map": comm_map}
            print(f"[✓] Refreshed live committee assignments ({len(comm_map)} members cached for 7d).")
        except requests.RequestException as e:
            print(f"[!] Could not refresh committee directory (using cache): {e}")

    return leg_map, comm_map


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


def lookup_committees(member_name: str, leg_map: dict, comm_map: dict) -> list[str]:
    meta = lookup_member_meta(member_name, leg_map)
    bio = meta.get("bioguide")
    if not bio:
        return []
    return comm_map.get(bio, [])[:5]


# --- OFFICIAL .GOV SCRAPERS (SENATE EFD + CACHED HOUSE CLERK PDF PARSER) ---
def fetch_senate_efd_trades(leg_map: dict, lookback_days: int = 14, max_reports: int = 25) -> tuple[list[dict], bool]:
    session = build_retry_session({
        "User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 Chrome/124.0 Safari/537.36",
        "Referer": SENATE_EFD_HOME,
    })

    try:
        home_resp = session.get(SENATE_EFD_HOME, timeout=20)
        home_resp.raise_for_status()
        match = re.search(r'name="csrfmiddlewaretoken"\s+value="([^"]+)"', home_resp.text)
        if not match:
            print("[!] Senate eFD: Could not locate CSRF token.")
            return [], False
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
            raw_link_cell = row[3]
            is_amended = bool(re.search(r"amend|ptr-?a", raw_link_cell, flags=re.I))
            href_match = re.search(r'href="([^"]+)"', raw_link_cell)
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
                            comment = tds[8].strip() if len(tds) >= 9 else ""
                            if comment in ("--", "-", "N/A"):
                                comment = ""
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
                                "comment": comment,
                                "is_amended": is_amended,
                            })
                    time.sleep(0.3)
                except Exception as ptr_err:
                    print(f"[!] Could not parse Senate PTR {full_link}: {ptr_err}")

        print(f"[✓] Extracted {len(extracted_trades)} individual Senate trade row(s).")
        return extracted_trades, True

    except Exception as e:
        print(f"[!] Senate eFD scrape failed: {e}")
        return [], False


def parse_house_ptr_pdf(
    pdf_bytes: bytes,
    member: str,
    party: str,
    district: str,
    disc_date: str,
    ptr_link: str,
) -> list[dict]:
    try:
        reader = PdfReader(io.BytesIO(pdf_bytes))
        full_text = "\n".join(page.extract_text() or "" for page in reader.pages)
    except Exception as e:
        print(f"[!] pypdf failed to read {ptr_link}: {e}")
        return []

    flat = re.sub(r"\s+", " ", full_text).strip()
    if len(flat) < 40:
        return []

    is_amended = bool(re.search(r"Filing\s*Type:\s*.*Amend|PTR-?A\b|Amended\s*Filing", flat, flags=re.I))

    amount_pattern = re.compile(
        r"(\$1,001\s*-\s*\$15,000|\$15,001\s*-\s*\$50,000|\$50,001\s*-\s*\$100,000|"
        r"\$100,001\s*-\s*\$250,000|\$250,001\s*-\s*\$500,000|\$500,001\s*-\s*\$1,000,000|"
        r"\$1,000,001\s*-\s*\$5,000,000|\$5,000,001\s*-\s*\$25,000,000|"
        r"\$25,000,001\s*-\s*\$50,000,000|Over\s*\$50,000,000|\$50,000,000\+)",
        flags=re.I,
    )

    ticker_matches = list(re.finditer(r"\(([A-Z]{1,5}(?:\.[A-Z])?)\)", flat))
    if not ticker_matches:
        return []

    parsed_rows = []
    for idx, t_match in enumerate(ticker_matches):
        ticker = t_match.group(1).upper()
        if not is_valid_equity_ticker(ticker):
            continue

        pre_start = max(0, t_match.start() - 140)
        pre_window = flat[pre_start:t_match.start()].strip()
        pre_window = re.split(r"(?:New|Subholding Of:|Filing Status:|\$\d[\d,]*)", pre_window)[-1].strip()
        owner_match = re.match(r"^(SP|JT|DC)\b\s*(.*)$", pre_window)
        if owner_match:
            owner_code = {"SP": "Spouse", "JT": "Joint", "DC": "Dependent Child"}.get(owner_match.group(1), "Self")
            asset_desc = owner_match.group(2).strip() or f"{ticker} Equity"
        else:
            owner_code = "Self"
            asset_desc = pre_window or f"{ticker} Equity"

        next_start = ticker_matches[idx + 1].start() if (idx + 1) < len(ticker_matches) else len(flat)
        post_window = flat[t_match.end():min(next_start, t_match.end() + 260)]

        amt_match = amount_pattern.search(post_window)
        if not amt_match:
            continue
        amount_str = re.sub(r"\s+", " ", amt_match.group(1)).strip()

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
            "comment": "",
            "is_amended": is_amended,
        })

    return parsed_rows


def fetch_house_clerk_filings(
    leg_map: dict,
    state: dict,
    lookback_days: int = 14,
    max_pdfs: int = 25,
    ignore_doc_cache: bool = False,
) -> tuple[list[dict], bool]:
    now_utc = datetime.now(timezone.utc)
    years_to_check = [now_utc.year]
    if now_utc.month == 1 and now_utc.day <= lookback_days:
        years_to_check.insert(0, now_utc.year - 1)

    processed_docs = set(state.get("processed_house_doc_ids", [])) if not ignore_doc_cache else set()
    cutoff = now_utc - timedelta(days=lookback_days)
    recent_reports = []
    any_year_ok = False

    for year in years_to_check:
        url = f"https://disclosures-clerk.house.gov/public_disc/financial-pdfs/{year}FD.zip"
        try:
            resp = HTTP.get(url, timeout=25)
            resp.raise_for_status()
            any_year_ok = True
            with zipfile.ZipFile(io.BytesIO(resp.content)) as zf:
                xml_names = [n for n in zf.namelist() if n.lower().endswith(".xml")]
                if not xml_names:
                    continue
                xml_bytes = zf.read(xml_names[0])

            root = ET.fromstring(xml_bytes)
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
                if not doc_id or doc_id in processed_docs:
                    continue

                recent_reports.append({
                    "member": member,
                    "doc_id": doc_id,
                    "year": year,
                    "state_dst": state_dst,
                    "disc_date": disc_dt.strftime("%Y-%m-%d"),
                })
        except Exception as e:
            print(f"[!] House Clerk XML fetch failed for {year}: {e}")

    if not any_year_ok:
        return [], False

    recent_reports.sort(key=lambda x: x["disc_date"], reverse=True)
    target_reports = recent_reports[:max_pdfs]
    print(f"[✓] House Clerk XML found {len(recent_reports)} new unseen PTR PDF(s); parsing {len(target_reports)}...")

    extracted_trades = []
    for rep in target_reports:
        member = rep["member"]
        doc_id = rep["doc_id"]
        disc_date = rep["disc_date"]
        ptr_link = f"https://disclosures-clerk.house.gov/public_disc/ptr-pdfs/{rep['year']}/{doc_id}.pdf"
        meta = lookup_member_meta(member, leg_map)
        party = meta.get("party", "")
        district = rep["state_dst"] or meta.get("district", "")

        try:
            pdf_resp = HTTP.get(ptr_link, timeout=15)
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

            if not ignore_doc_cache:
                state.setdefault("processed_house_doc_ids", []).append(doc_id)
            time.sleep(0.25)
        except Exception as pdf_err:
            print(f"[!] Could not download House PDF {ptr_link}: {pdf_err}")

    print(f"[✓] Extracted {len(extracted_trades)} individual House trade row(s) from new PDFs.")
    return extracted_trades, True


# --- YAHOO FINANCE LIVE + HISTORICAL PRICE + SPY ALPHA ---
def fetch_close_move(ticker: str, tx_date_str: str) -> tuple[float | None, float | None, float | None]:
    """Return (current_price, trade_date_close, pct_change_since_trade)."""
    current_price = None
    try:
        url = f"https://query1.finance.yahoo.com/v8/finance/chart/{ticker}?range=5d&interval=1d"
        resp = HTTP.get(url, timeout=8)
        resp.raise_for_status()
        res = resp.json().get("chart", {}).get("result", [])
        if res:
            price = res[0].get("meta", {}).get("regularMarketPrice")
            if price is not None:
                current_price = float(price)
    except Exception:
        return None, None, None

    if current_price is None:
        return None, None, None

    tx_dt = parse_date_safe(tx_date_str)
    if not tx_dt or (datetime.now(timezone.utc) - tx_dt).days < 2:
        return current_price, None, None

    try:
        p1 = int((tx_dt - timedelta(days=2)).timestamp())
        p2 = int((tx_dt + timedelta(days=4)).timestamp())
        h_url = f"https://query1.finance.yahoo.com/v8/finance/chart/{ticker}?period1={p1}&period2={p2}&interval=1d"
        h_resp = HTTP.get(h_url, timeout=8)
        h_resp.raise_for_status()
        h_res = h_resp.json().get("chart", {}).get("result", [])
        if h_res:
            closes = h_res[0].get("indicators", {}).get("quote", [{}])[0].get("close", [])
            valid_closes = [c for c in closes if c is not None]
            if valid_closes and valid_closes[0] > 0:
                trade_price = float(valid_closes[0])
                pct_since = ((current_price - trade_price) / trade_price) * 100
                return current_price, trade_price, pct_since
    except Exception:
        pass

    return current_price, None, None


def fetch_price_and_alpha(ticker: str, tx_date_str: str, spy_cache: dict) -> dict | None:
    """Return current price, trade-date move, and alpha relative to SPY over the same window."""
    if not is_valid_equity_ticker(ticker):
        return None
    cur, trade_price, pct_since = fetch_close_move(ticker, tx_date_str)
    if cur is None:
        return None

    alpha_vs_spy = None
    if pct_since is not None and tx_date_str:
        if tx_date_str not in spy_cache:
            _, _, spy_pct = fetch_close_move("SPY", tx_date_str)
            spy_cache[tx_date_str] = spy_pct
        spy_pct = spy_cache.get(tx_date_str)
        if spy_pct is not None:
            alpha_vs_spy = pct_since - spy_pct

    return {
        "current": cur,
        "trade_price": trade_price,
        "pct_since_trade": pct_since,
        "alpha_vs_spy": alpha_vs_spy,
    }


# --- CLUSTER BUY TRACKING (BIPARTISAN & DUAL-CHAMBER AWARE) ---
def record_and_check_cluster(
    state: dict,
    trade: dict,
    chamber: str,
    party_code: str,
    trade_id: str,
) -> dict:
    empty = {"count": 0, "bipartisan": False, "dual_chamber": False}
    ticker = (trade.get("symbol") or "").strip().upper()
    tx_type = (trade.get("type") or "").strip()
    asset_desc = trade.get("assetDescription") or ""

    if not is_valid_equity_ticker(ticker):
        return empty
    if is_excluded_asset(asset_desc):
        return empty
    if "purchase" not in tx_type.lower() and "buy" not in tx_type.lower():
        return empty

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

    matching = [p for p in purchases if p.get("ticker") == ticker]
    buyers = {p.get("member", "").lower() for p in matching}
    parties = {p.get("party", "") for p in matching if p.get("party") in ("D", "R")}
    chambers = {p.get("chamber", "") for p in matching if p.get("chamber") in ("Senate", "House")}

    return {
        "count": len(buyers),
        "bipartisan": len(parties) >= 2,
        "dual_chamber": len(chambers) >= 2,
    }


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

    max_lag = WATCHLIST.get("max_filing_lag_days")
    if max_lag is not None:
        lag_days = compute_filing_lag_days(trade.get("transactionDate", ""), trade.get("disclosureDate", ""))
        if lag_days is not None and lag_days > max_lag:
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
        label = "Scanned House PTR PDF" if is_scanned else f"All {chamber} Equities ($50,001+)"
        return True, [label]

    if MATCH_MODE.upper() == "ALL":
        return all(active_checks), matched_reasons
    return any(active_checks), matched_reasons


# --- MULTI-LINE FILING GROUPING ---
def group_identical_alerts(alert_items: list[dict]) -> list[dict]:
    grouped = defaultdict(list)
    for item in alert_items:
        t = item["trade"]
        key = (
            (t.get("member") or "").lower(),
            (t.get("symbol") or "").upper(),
            (t.get("type") or "").lower(),
            t.get("disclosureDate") or "",
        )
        grouped[key].append(item)

    merged = []
    for items in grouped.values():
        base = dict(items[0])
        base_trade = dict(base["trade"])
        count = len(items)
        if count > 1:
            total_lo = sum(parse_amount_bounds(i["trade"].get("amount", ""))[0] for i in items)
            total_hi = sum(parse_amount_bounds(i["trade"].get("amount", ""))[1] for i in items)
            base_trade["amount"] = (
                f"{count}x trades (Combined ~{format_compact_usd(total_lo)}–{format_compact_usd(total_hi)})"
            )
            base_trade["grouped_lower"] = total_lo
            base_trade["grouped_upper"] = total_hi
            owners = sorted({(i["trade"].get("owner") or "Self") for i in items})
            base_trade["owner"] = ", ".join(owners)
        base["trade"] = base_trade
        merged.append(base)

    return merged


# --- DISCORD HEARTBEAT & ALERTS ---
def send_heartbeat_warning(state: dict, message: str) -> None:
    now = time.time()
    if (now - state.get("last_heartbeat_alert_ts", 0)) < HEARTBEAT_COOLDOWN_SECONDS:
        return
    if not DISCORD_WEBHOOK_URL:
        return

    embed = {
        "title": "⚠️ Congress Tracker Health Warning",
        "description": message[:4096],
        "color": 0xE67E22,
        "footer": {"text": "Throttled to at most 1 warning per 24 hours"},
    }
    try:
        resp = HTTP.post(
            DISCORD_WEBHOOK_URL,
            json={"username": "Congress Trade Tracker", "embeds": [embed], "allowed_mentions": {"parse": []}},
            timeout=10,
        )
        resp.raise_for_status()
        state["last_heartbeat_alert_ts"] = now
        print("[✓] Heartbeat warning delivered to Discord.")
    except requests.RequestException as e:
        print(f"[!] Could not send heartbeat warning: {e}")


def get_embed_color(tx_type: str, is_cluster: bool, is_whale: bool, is_stale: bool) -> int:
    if is_cluster or is_whale:
        return 0xF1C40F
    if is_stale:
        return 0x95A5A6
    lower = tx_type.lower()
    if "purchase" in lower or "buy" in lower:
        return 0x2ECC71
    if "sale" in lower or "sell" in lower:
        return 0xE74C3C
    return 0x5865F2


def send_discord_alert(
    trade: dict,
    reasons: list[str],
    state: dict,
    leg_map: dict,
    comm_map: dict,
    spy_cache: dict,
    yf_session: requests.Session | None = None,
    crumb: str = "",
    cluster_info: dict | None = None,
    is_test: bool = False,
) -> None:
    cluster_info = cluster_info or {"count": 0, "bipartisan": False, "dual_chamber": False}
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
    option_tag = detect_option_trade(asset)
    is_amended = bool(trade.get("is_amended"))
    comment = (trade.get("comment") or "").strip()
    tx_type = trade.get("type") or "Unknown"
    action_display = f"🎯 {tx_type} ({option_tag})" if option_tag else tx_type
    amount = trade.get("amount") or "Unknown"
    owner = (trade.get("owner") or "Self").strip()
    tx_date = trade.get("transactionDate") or "N/A"
    disc_date = trade.get("disclosureDate") or "N/A"
    lag_days = compute_filing_lag_days(tx_date, disc_date)
    lag_badge = format_filing_lag(tx_date, disc_date)
    is_stale = lag_days is not None and lag_days > STALE_FILING_LAG_DAYS
    link = trade.get("link") or ""
    trigger_text = ", ".join(reasons)[:256]

    is_scanned = bool(trade.get("is_scanned_pdf"))
    if "grouped_lower" in trade:
        lower_usd, upper_usd = trade["grouped_lower"], trade["grouped_upper"]
    elif is_scanned:
        lower_usd, upper_usd = 0, 0
    else:
        lower_usd, upper_usd = parse_amount_bounds(amount)

    cluster_count = cluster_info.get("count", 0)
    is_cluster = cluster_count >= CLUSTER_MIN_MEMBERS
    is_bipartisan = cluster_info.get("bipartisan", False)
    is_dual_chamber = cluster_info.get("dual_chamber", False)
    is_whale = lower_usd >= WHALE_PING_MIN_AMOUNT

    # Sector & Committee Overlap
    sec_info = fetch_ticker_sector(ticker, state, yf_session=yf_session, crumb=crumb)
    sector = sec_info.get("sector", "")
    industry = sec_info.get("industry", "")
    committees = lookup_committees(politician, leg_map, comm_map)
    overlaps = find_committee_overlaps(committees, sector, industry)
    has_overlap = len(overlaps) > 0
    committee_str = ", ".join(committees) if committees else "No standing committee match"
    sector_str = f"{sector} / {industry}" if (sector and industry) else (sector or industry or "N/A")

    # Signal Score (1-10)
    signal_score = compute_signal_score(
        lower_usd=lower_usd,
        lag_days=lag_days,
        has_overlap=has_overlap,
        is_option=bool(option_tag),
        is_cluster=is_cluster,
        is_bipartisan=is_bipartisan,
        owner=owner,
        tx_type=tx_type,
    )

    # Price Performance & Alpha vs. SPY
    perf = fetch_price_and_alpha(ticker, tx_date, spy_cache)
    if perf:
        cur = perf["current"]
        est_sh = ""
        if cur > 0 and lower_usd > 0:
            lo_sh = int(lower_usd / cur)
            hi_sh = int(upper_usd / cur)
            est_sh = f" (~{lo_sh:,}–{hi_sh:,} sh)" if hi_sh > lo_sh else f" (~{lo_sh:,} sh)"
        price_str = f"${cur:,.2f}{est_sh}"

        if perf["trade_price"] is not None and perf["pct_since_trade"] is not None:
            tp = perf["trade_price"]
            pm = perf["pct_since_trade"]
            sm = "+" if pm >= 0 else ""
            move_str = f"~${tp:,.2f} → ${cur:,.2f} ({sm}{pm:.1f}%)"
            if perf["alpha_vs_spy"] is not None:
                al = perf["alpha_vs_spy"]
                sa = "+" if al >= 0 else ""
                move_str += f"\nAlpha vs. SPY: {sa}{al:.1f}%"
        else:
            move_str = "Historical close unavailable"
    else:
        price_str = "See PDF filing" if is_scanned else "Quote unavailable"
        move_str = "N/A"

    # Banners
    banners = []
    if is_amended:
        banners.append("📝 **AMENDED FILING:** Lawmaker updated a previously filed PTR")
    if has_overlap:
        banners.append(f"⚖️ **COMMITTEE OVERLAP:** {', '.join(overlaps[:2])} ↔ `{sector_str}`")
    if option_tag:
        banners.append(f"🎯 **OPTIONS TRADE:** Disclosed `{option_tag}` activity")
    if is_cluster:
        tags = []
        if is_bipartisan:
            tags.append("🤝 BIPARTISAN")
        if is_dual_chamber:
            tags.append("🏛️ DUAL-CHAMBER")
        extra = f" ({' · '.join(tags)})" if tags else ""
        banners.append(
            f"🔥 **CLUSTER BUY{extra}:** {cluster_count} Congress members bought `${ticker}` in the last {CLUSTER_WINDOW_DAYS} days!"
        )
    if is_whale:
        banners.append(f"🐋 **WHALE TRADE:** Disclosed size exceeds $500,000 ({amount})")
    banner_block = ("\n" + "\n".join(banners)) if banners else ""

    prefix = "[TEST] " if is_test else ""
    print(f"\n{prefix}[ALERT] [Score {signal_score}/10] [{chamber}] {politician} | {ticker} | {action_display} | {amount}")

    if not DISCORD_WEBHOOK_URL:
        print("[!] DISCORD_WEBHOOK_URL is not set; skipping HTTP post.")
        return

    fields = [
        {"name": "Member", "value": f"{politician}{meta_tag}"[:1024], "inline": True},
        {"name": "Ticker / Score", "value": f"`{ticker}` · **{signal_score}/10**", "inline": True},
        {"name": "Action", "value": action_display[:1024], "inline": True},
        {"name": "Amount", "value": amount[:1024], "inline": True},
        {"name": "Live Price / Est. Size", "value": price_str[:1024], "inline": True},
        {"name": "Move Since Trade", "value": move_str[:1024], "inline": True},
        {"name": "Owner", "value": owner[:1024], "inline": True},
        {"name": "Trade → Disclosed", "value": f"{tx_date} → {disc_date} ({lag_badge})"[:1024], "inline": True},
        {"name": "Sector / Industry", "value": sector_str[:1024], "inline": True},
        {"name": "Key Committees", "value": committee_str[:1024], "inline": False},
        {"name": "Asset", "value": asset[:1024], "inline": False},
    ]

    if comment:
        fields.append({"name": "Filing Note / Footnote", "value": comment[:1024], "inline": False})

    if link:
        fields.append({"name": "Official Filing", "value": f"[View Official {chamber} PTR]({link})", "inline": False})

    title_prefix = "🧪 [TEST] " if is_test else (
        "📝 " if is_amended else ("🔥 " if (is_cluster or is_whale) else ("🎯 " if option_tag else "🚨 "))
    )
    footer_suffix = " • Test Alert" if is_test else (" • Stale Filing (>30d)" if is_stale else "")

    embed = {
        "title": f"{title_prefix}Congress Trade Alert — {politician} ({ticker})"[:256],
        "description": f"**Filter:** {trigger_text}{banner_block}",
        "color": get_embed_color(tx_type, is_cluster=is_cluster, is_whale=is_whale, is_stale=is_stale),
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
            label = f"Bipartisan Cluster ({cluster_count})" if is_bipartisan else f"Cluster Buy ({cluster_count})"
            ping_reasons.append(label)
        if is_whale:
            ping_reasons.append(f"Trade > $500k ({amount})")
        payload["content"] = f"<@&{clean_role_id}> **Priority Signal ({signal_score}/10):** {' + '.join(ping_reasons)}"
        payload["allowed_mentions"] = {"parse": [], "roles": [clean_role_id]}
    else:
        payload["allowed_mentions"] = {"parse": []}

    try:
        resp = HTTP.post(DISCORD_WEBHOOK_URL, json=payload, timeout=10)
        resp.raise_for_status()
        print("[✓] Discord embed delivered successfully.")
        time.sleep(0.5)
    except requests.RequestException as e:
        print(f"[!] Discord webhook delivery failed: {e}")


# --- WEEKLY DIGEST SUMMARY ---
def send_weekly_summary(is_test: bool = False) -> None:
    state = load_state()
    leg_map, comm_map = get_congress_directories(state)
    spy_cache = {}

    if not is_test:
        senate_trades, _ = fetch_senate_efd_trades(leg_map, lookback_days=14, max_reports=30)
        house_trades, _ = fetch_house_clerk_filings(leg_map, state, lookback_days=14, max_pdfs=30)
        for trade in reversed(senate_trades + house_trades):
            trade_id = generate_trade_id(trade)
            record_and_check_cluster(state, trade, trade.get("chamber", "Congress"), trade.get("party", ""), trade_id)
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
            quote_cache[t] = fetch_price_and_alpha(t, item.get("tx_date", ""), spy_cache)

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
        price_note = f" | Now `${q['current']:,.2f}`" if q else ""

        committees = lookup_committees(member, leg_map, comm_map)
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
        resp = HTTP.post(
            DISCORD_WEBHOOK_URL,
            json={"username": "Congress Trade Tracker", "embeds": [embed], "allowed_mentions": {"parse": []}},
            timeout=10,
        )
        resp.raise_for_status()
        print("[✓] Weekly Discord summary delivered successfully.")


# --- REPLAY LATEST REAL DISCLOSURES ---
def replay_latest_trades(limit: int = 5) -> None:
    state = load_state()
    leg_map, comm_map = get_congress_directories(state)
    yf_session, crumb = init_yahoo_session()
    spy_cache = {}

    senate_trades, _ = fetch_senate_efd_trades(leg_map, lookback_days=30, max_reports=30)
    house_trades, _ = fetch_house_clerk_filings(leg_map, state, lookback_days=30, max_pdfs=30, ignore_doc_cache=True)
    combined = senate_trades + house_trades

    matched = []
    for trade in combined:
        is_match, reasons = matches_watchlist(trade)
        if is_match:
            matched.append({"trade": trade, "reasons": [f"Replay · {r}" for r in reasons], "cluster": {"count": 1}})

    if not matched:
        print("[!] No matching disclosures found in the lookback window.")
        return

    grouped = group_identical_alerts(matched)
    grouped.sort(key=lambda x: x["trade"].get("disclosureDate") or "", reverse=True)
    to_send = grouped[:limit]
    print(f"[✓] Sending {len(to_send)} grouped real official .gov trade(s) to Discord...")

    for item in reversed(to_send):
        send_discord_alert(
            trade=item["trade"],
            reasons=item["reasons"],
            state=state,
            leg_map=leg_map,
            comm_map=comm_map,
            spy_cache=spy_cache,
            yf_session=yf_session,
            crumb=crumb,
            cluster_info=item["cluster"],
        )

    save_state(state)


# --- ENTRY POINTS ---
def run_test_alert() -> None:
    state = load_state()
    leg_map, comm_map = get_congress_directories(state)
    yf_session, crumb = init_yahoo_session()
    spy_cache = {}
    sample_trade = {
        "member": "Tommy Tuberville",
        "chamber": "Senate",
        "party": "R",
        "symbol": "LMT",
        "assetDescription": "Lockheed Martin Corporation - Common Stock Call Option Exp 01/15/2027",
        "type": "Purchase",
        "amount": "$500,001 - $1,000,000",
        "owner": "Self",
        "transactionDate": "2026-12-01",
        "disclosureDate": "2026-12-18",
        "comment": "Exercised vested contract and rolled position.",
        "is_amended": True,
        "link": "https://efdsearch.senate.gov/search/",
    }
    send_discord_alert(
        trade=sample_trade,
        reasons=["All Senate Equities ($50,001+)"],
        state=state,
        leg_map=leg_map,
        comm_map=comm_map,
        spy_cache=spy_cache,
        yf_session=yf_session,
        crumb=crumb,
        cluster_info={"count": 3, "bipartisan": True, "dual_chamber": True},
        is_test=True,
    )


def check_for_new_trades() -> None:
    state = load_state()
    seen_set = set(state.get("seen_ids", []))
    first_run = len(seen_set) == 0
    leg_map, comm_map = get_congress_directories(state)

    senate_trades, senate_ok = fetch_senate_efd_trades(leg_map, lookback_days=14, max_reports=25)
    house_trades, house_ok = fetch_house_clerk_filings(leg_map, state, lookback_days=14, max_pdfs=25)
    trades = senate_trades + house_trades

    if not senate_ok and not house_ok:
        send_heartbeat_warning(
            state,
            "Both the **U.S. Senate eFD** and **U.S. House Clerk** feeds failed to respond during the latest check. Check your GitHub Actions logs.",
        )
        save_state(state)
        return

    pending_alerts = []
    for trade in reversed(trades):
        trade_id = generate_trade_id(trade)
        if trade_id in seen_set:
            continue

        seen_set.add(trade_id)
        state["seen_ids"].append(trade_id)

        chamber = trade.get("chamber", "Congress")
        party_code = normalize_party(trade.get("party", ""))
        cluster_info = record_and_check_cluster(state, trade, chamber, party_code, trade_id)

        if first_run:
            continue

        is_match, reasons = matches_watchlist(trade)
        if is_match:
            pending_alerts.append({"trade": trade, "reasons": reasons, "cluster": cluster_info})

    grouped_alerts = group_identical_alerts(pending_alerts)
    if grouped_alerts:
        yf_session, crumb = init_yahoo_session()
        spy_cache = {}
        for item in grouped_alerts:
            send_discord_alert(
                trade=item["trade"],
                reasons=item["reasons"],
                state=state,
                leg_map=leg_map,
                comm_map=comm_map,
                spy_cache=spy_cache,
                yf_session=yf_session,
                crumb=crumb,
                cluster_info=item["cluster"],
            )

    save_state(state)

    if first_run:
        print(f"[✓] Initialized state with {len(state['seen_ids'])} existing official trades.")
    else:
        print(f"[✓] Poll complete. Sent {len(grouped_alerts)} grouped Discord alert(s) from {len(pending_alerts)} raw trade(s).")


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
