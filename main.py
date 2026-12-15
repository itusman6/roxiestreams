import base64
import html
import json
import logging
import os
import random
import re
import time
from datetime import datetime, timezone
from urllib.parse import urljoin, urlparse
from zoneinfo import ZoneInfo

import requests
from bs4 import BeautifulSoup
from playwright.sync_api import sync_playwright, TimeoutError as PWTimeout

# ---------------------------------------------------------------------------
# pip install requests beautifulsoup4 playwright
# then: playwright install chromium
# ---------------------------------------------------------------------------

BASE_URL       = os.getenv("ROXIE_BASE", "https://roxiestreams.info").rstrip("/")
EPG_URL        = "https://epgshare01.online/epgshare01/epg_ripper_DUMMY_CHANNELS.xml.gz"
ROXIE_TZ       = "America/Los_Angeles"
DISPLAY_TZ     = os.getenv("DISPLAY_TZ", "Asia/Karachi")
TIME_FORMAT    = "%Y-%m-%d %I:%M %p"
OUTPUT_M3U     = os.getenv("OUTPUT_M3U", "Roxiestreams.m3u")
OUTPUT_JSON    = os.getenv("OUTPUT_JSON", "Roxiestreams_schedule.json")
LIVE_GRACE_MIN = 15
LIVE_MAX_HOURS = 18

CATEGORIES = [
    ("/soccer",      "Soccer"),
    ("/mlb",         "MLB"),
    ("/nba",         "NBA"),
    ("/nfl",         "NFL"),
    ("/nhl",         "NHL"),
    ("/fighting",    "Fighting"),
    ("/motorsports", "Motorsports"),
]

TV_INFO = {
    "soccer":      ("Soccer.Dummy.us",         "Soccer",      "https://a.espncdn.com/i/leaguelogos/soccer/500/2.png"),
    "mlb":         ("MLB.Baseball.Dummy.us",   "Baseball",    "https://a.espncdn.com/i/teamlogos/leagues/500/mlb.png"),
    "nba":         ("NBA.Basketball.Dummy.us", "Basketball",  "https://a.espncdn.com/i/teamlogos/leagues/500/nba.png"),
    "nfl":         ("Football.Dummy.us",       "Football",    "https://a.espncdn.com/i/teamlogos/leagues/500/nfl.png"),
    "nhl":         ("NHL.Hockey.Dummy.us",     "Hockey",      "https://a.espncdn.com/i/teamlogos/leagues/500/nhl.png"),
    "fighting":    ("Combat.Sports.Dummy.us",  "Fighting",    "https://a.espncdn.com/i/teamlogos/leagues/500/ufc.png"),
    "motorsports": ("Racing.Dummy.us",         "Motorsports", "https://a.espncdn.com/i/teamlogos/leagues/500/f1.png"),
}

SPORT_EPG = {
    "f1": "Racing.Dummy.us", "motogp": "Racing.Dummy.us",
    "mxgp": "Racing.Dummy.us", "indycar": "Racing.Dummy.us",
    "nascar": "Racing.Dummy.us", "ufc": "UFC.Fight.Pass.Dummy.us",
    "boxing": "Combat.Sports.Dummy.us", "wwe": "PPV.EVENTS.Dummy.us",
}

DEFAULT_GROUP = "General Sports"
DEFAULT_EPG   = "Sports.Rox.us"
DEFAULT_LOGO  = f"{BASE_URL}/imgs/iconn.png"

UA = (
    "Mozilla/5.0 (Windows NT 10.0; Win64; x64) "
    "AppleWebKit/537.36 (KHTML, like Gecko) "
    "Chrome/131.0.0.0 Safari/537.36"
)

DEFAULT_STREAM_HEADERS = {
    "User-Agent": UA,
    "Referer": f"{BASE_URL}/",
    "Origin": BASE_URL,
}

M3U8_REGEX        = re.compile(r'(https?://[^\s"\'<>`\\,\[\]{}|^]+\.m3u8(?:\?[^\s"\'<>`\\,\[\]{}|^]*)?)', re.I)
MPD_REGEX         = re.compile(r'(https?://[^\s"\'<>`\\,\[\]{}|^]+\.mpd(?:\?[^\s"\'<>`\\,\[\]{}|^]*)?)', re.I)
DOMAINS_TXT_REGEX = re.compile(r'fetch\(\s*[\'"]([^\'"]*domains[^\'"]*\.txt)[\'"]', re.I)
STREAM_PATH_REGEX = re.compile(
    r"getRandomStream\(\s*['\"]([^'\"]+\.m3u8[^'\"]*)['\"](?:\s*,\s*['\"]([^'\"]*)['\"])?",
    re.I,
)
SUBDOMAIN_REGEX   = re.compile(r"var\s+subdomain\s*=\s*['\"]([^'\"]+)['\"]", re.I)

logging.basicConfig(level=logging.INFO, format="%(asctime)s - %(levelname)s - %(message)s")
log = logging.getLogger(__name__)

SESSION = requests.Session()
SESSION.headers.update({
    "User-Agent": UA,
    "Accept": "text/html,application/xhtml+xml,application/xml;q=0.9,image/avif,image/webp,*/*;q=0.8",
    "Accept-Language": "en-US,en;q=0.9",
    "Referer": f"{BASE_URL}/",
    "Sec-Ch-Ua": '"Google Chrome";v="131", "Chromium";v="131", "Not_A Brand";v="24"',
    "Sec-Ch-Ua-Mobile": "?0",
    "Sec-Ch-Ua-Platform": '"Windows"',
    "Sec-Fetch-Dest": "document",
    "Sec-Fetch-Mode": "navigate",
    "Sec-Fetch-Site": "same-origin",
    "Upgrade-Insecure-Requests": "1",
})


# ---------------------------------------------------------------------------
# Helpers
# ---------------------------------------------------------------------------

def origin_of(url: str) -> str:
    p = urlparse(url)
    return f"{p.scheme}://{p.netloc}" if p.scheme and p.netloc else BASE_URL


def build_stream_headers(page_url: str) -> dict:
    orig = origin_of(page_url)
    return {
        "User-Agent": UA,
        "Referer": f"{orig}/",
        "Origin": orig,
    }


def m3u_attr(val) -> str:
    text = html.unescape(str(val or "")).strip()
    text = text.replace('"', "'").replace("\r", " ").replace("\n", " ")
    return re.sub(r"\s+", " ", text)


def get_cat_info(cat_slug):
    info = TV_INFO.get(cat_slug)
    return info if info else (DEFAULT_EPG, DEFAULT_GROUP, DEFAULT_LOGO)


def get_sport_epg(href_slug, default_epg):
    slug = href_slug.strip("/").lower()
    for key, epg_id in SPORT_EPG.items():
        if key in slug:
            return epg_id
    return default_epg


def parse_roxie_time(when_str: str):
    cleaned = re.sub(r"\s+", " ", str(when_str or "")).strip()
    if not cleaned:
        return None
    for fmt in (
        "%B %d, %Y %I:%M %p",
        "%b %d, %Y %I:%M %p",
        "%B %d, %Y %H:%M",
        "%Y-%m-%d %H:%M:%S",
        "%Y-%m-%d %H:%M",
    ):
        try:
            dt = datetime.strptime(cleaned, fmt).replace(tzinfo=ZoneInfo(ROXIE_TZ))
            return int(dt.timestamp())
        except ValueError:
            continue
    return None


def resolve_event_state(ts, row_soup, now: int) -> str:
    tds = row_soup.find_all("td")
    if len(tds) >= 3 and "LIVE" in tds[2].get_text(strip=True).upper():
        return "live"
    if ts is not None:
        if now < (ts - LIVE_GRACE_MIN * 60):
            return "upcoming"
        if now <= (ts + LIVE_MAX_HOURS * 3600):
            return "live"
        return "ended"
    return "upcoming"


def sync_cookies_from_context(context):
    try:
        for c in context.cookies():
            SESSION.cookies.set(
                c["name"],
                c["value"],
                domain=c.get("domain", ""),
                path=c.get("path", "/"),
            )
    except Exception:
        pass


def fetch_text(url: str, page_obj=None, timeout: int = 18, referer: str | None = None) -> tuple[str | None, str]:
    """
    Fetch URL via requests first; if 403/503 WAF block occurs and a Playwright
    page is available, transparently retry via Playwright and sync cookies.
    Returns (text_or_None, final_url).
    """
    ref = referer or f"{origin_of(url)}/"
    headers = {
        "Referer": ref,
        "Sec-Fetch-Site": "same-origin" if origin_of(ref) == origin_of(url) else "cross-site",
    }
    try:
        r = SESSION.get(url, timeout=timeout, headers=headers, allow_redirects=True)
        if r.status_code == 200:
            return r.text, (r.url or url)
        log.warning(f"HTTP {r.status_code} on [{url}] — trying browser fallback")
    except Exception as e:
        log.warning(f"Fetch failed [{url}]: {e}")

    if page_obj is not None:
        try:
            resp = page_obj.goto(url, wait_until="domcontentloaded", timeout=25000)
            page_obj.wait_for_timeout(1500)
            sync_cookies_from_context(page_obj.context)
            if resp and resp.status in (200, 304):
                # For .txt files, extract innerText from <pre> or body
                if url.lower().endswith(".txt"):
                    body_txt = page_obj.evaluate("() => document.body ? document.body.innerText : ''")
                    return body_txt, page_obj.url
                return page_obj.content(), page_obj.url
        except Exception as e:
            log.warning(f"Browser fallback failed [{url}]: {e}")

    return None, url


def check_live_stream_status(url: str, headers: dict) -> str:
    """
    Only exclude explicit 404/410 dead streams in LIVE.
    403/401/429 or datacenter timeout = 'blocked' -> KEEP (plays fine on residential IP with Referer header).
    """
    req_headers = {
        "User-Agent": headers.get("User-Agent", UA),
        "Referer": headers.get("Referer", f"{BASE_URL}/"),
        "Origin": headers.get("Origin", BASE_URL),
        "Accept": "*/*",
    }
    try:
        r = requests.get(url, headers=req_headers, timeout=7, allow_redirects=True, stream=True)
        code = r.status_code
        r.close()
        if code in (200, 206):
            return "alive"
        if code in (404, 410):
            return "not_found"
        return "blocked"
    except Exception:
        return "blocked"


def decode_embedded_strings(page_html: str) -> str:
    chunks = [page_html]
    for b64 in re.findall(r'atob\(\s*[\'"]([A-Za-z0-9+/=]{16,})[\'"]\s*\)', page_html):
        try:
            raw = base64.b64decode(b64).decode("utf-8", errors="ignore")
            if raw:
                chunks.append(raw)
        except Exception:
            continue
    return "\n".join(chunks)


def normalize_hex_key(raw: str) -> str:
    cleaned = re.sub(r"[^0-9a-fA-F]", "", str(raw or ""))
    return cleaned.lower() if len(cleaned) == 32 else ""


def extract_clearkeys(page_html: str) -> dict[str, str]:
    keys = {}
    searchable = decode_embedded_strings(page_html)

    for block in re.findall(r"clearkeys?\s*:\s*\{([^}]*)\}", searchable, re.IGNORECASE | re.DOTALL):
        for raw_kid, raw_key in re.findall(
            r'["\']?([0-9a-fA-F-]{32,36})["\']?\s*:\s*["\']([0-9a-fA-F-]{32,36})["\']',
            block,
        ):
            kid = normalize_hex_key(raw_kid)
            key = normalize_hex_key(raw_key)
            if kid and key:
                keys[kid] = key

    for block in re.findall(r"clearkey\s*:\s*\{([^}]*)\}", searchable, re.IGNORECASE | re.DOTALL):
        m_kid = re.search(r'keyId\s*:\s*["\']([0-9a-fA-F-]{32,36})["\']', block, re.IGNORECASE)
        m_key = re.search(r'\bkey\s*:\s*["\']([0-9a-fA-F-]{32,36})["\']', block, re.IGNORECASE)
        if m_kid and m_key:
            kid = normalize_hex_key(m_kid.group(1))
            key = normalize_hex_key(m_key.group(1))
            if kid and key:
                keys[kid] = key

    return keys


def extract_subplayer_urls(page_html: str, base_url: str) -> list[str]:
    found = {}
    searchable = decode_embedded_strings(page_html)

    for m in re.finditer(
        r'<(?:iframe|embed)[^>]+(?:src|data)\s*=\s*["\']([^"\']+)["\']',
        searchable,
        re.IGNORECASE,
    ):
        u = m.group(1).strip()
        if "youtube.com" in u.lower() or "chatango" in u.lower():
            continue
        abs_u = urljoin(base_url, u)
        if abs_u.startswith(("http://", "https://")):
            found[abs_u] = True

    for m in re.finditer(
        r'(?:playIframePlayer|loadPlayer|changeStream|setStream)\s*\(\s*[\'"]([^\'"]+)[\'"]',
        searchable,
        re.IGNORECASE,
    ):
        abs_u = urljoin(base_url, m.group(1).strip())
        if abs_u.startswith(("http://", "https://")):
            found[abs_u] = True

    for m in re.finditer(r'["\']((?:https?://[^"\']+)?/raw/[^"\']+)["\']', searchable, re.IGNORECASE):
        abs_u = urljoin(base_url, m.group(1).strip())
        if abs_u.startswith(("http://", "https://")):
            found[abs_u] = True

    return list(found.keys())


def fetch_domains(domains_txt_url: str, page_url: str, page_obj=None) -> list[str]:
    text, _ = fetch_text(domains_txt_url, page_obj=page_obj, referer=page_url)
    if not text:
        return []
    return [d.strip() for d in text.strip().splitlines() if d.strip() and "." in d]


def build_stream_urls(subdomain, domains, stream_path):
    sub = subdomain.strip() if subdomain else "admin"
    path = stream_path.lstrip("/")
    if not domains:
        return [f"https://{sub}.shadow-ran.online/{path}"]
    return [f"https://{sub}.{domain}/{path}" for domain in domains]


# ---------------------------------------------------------------------------
# Layer 1 – Scrape Category Pages
# ---------------------------------------------------------------------------

def scrape_category_page(cat_path: str, cat_label: str, now: int, page_obj=None):
    cat_slug = cat_path.strip("/").lower()
    epg_id, group, default_logo = get_cat_info(cat_slug)
    cat_url = urljoin(f"{BASE_URL}/", cat_path)
    events = []
    seen = set()

    log.info(f"── Category: {cat_label}  →  {cat_url}")
    html_text, final_cat_url = fetch_text(cat_url, page_obj=page_obj, referer=f"{BASE_URL}/")
    if not html_text:
        return events

    soup = BeautifulSoup(html_text, "html.parser")
    tables = soup.select("table#eventsTable, table.schedule-table")
    if not tables:
        log.warning(f"  No #eventsTable on {final_cat_url}")
        return events

    for table in tables:
        tbody = table.find("tbody")
        rows = tbody.find_all("tr") if tbody else table.find_all("tr")[1:]

        for row in rows:
            cells = row.find_all("td")
            if not cells:
                continue
            a_tag = cells[0].find("a", href=True)
            if not a_tag:
                continue
            title = re.sub(r"\s+", " ", a_tag.get_text(" ", strip=True)).strip()
            href = a_tag.get("href", "").strip()
            if not href or not title or href == "#" or href.lower().startswith("javascript:"):
                continue
            if re.match(r"^(?:no\s+events|tbd|coming\s+soon|test)", title, re.IGNORECASE):
                continue

            td_time = row.select_one("td.event-start-time") or (cells[1] if len(cells) > 1 else None)
            when_raw = td_time.get_text(" ", strip=True) if td_time else ""
            ts = parse_roxie_time(when_raw)

            state = resolve_event_state(ts, row, now)
            if state == "ended":
                continue

            dedup_key = f"{title.lower()}|{ts or when_raw}"
            if dedup_key in seen:
                continue
            seen.add(dedup_key)

            img = row.find("img", src=True)
            logo = urljoin(final_cat_url, str(img["src"]).strip()) if img else default_logo

            events.append({
                "category":   cat_label,
                "cat_slug":   cat_slug,
                "title":      title,
                "href":       href,
                "stream_url": urljoin(final_cat_url, href),
                "start":      ts,
                "start_time": when_raw or "N/A",
                "state":      state,
                "is_live":    state == "live",
                "epg_id":     get_sport_epg(href, epg_id),
                "group":      group,
                "logo":       logo,
                "streams":    [],
            })

    log.info(f"  Found {len(events)} active (Live + Upcoming) event(s)")
    return events


# ---------------------------------------------------------------------------
# Layer 2 – Parse Pages (Static + Subplayers + Playwright)
# ---------------------------------------------------------------------------

def parse_html_blobs(pages_html: list[tuple[str, str]], domains_cache: dict, page_obj=None) -> list[dict]:
    candidates = []
    seen_urls = set()

    for page_url, raw_html in pages_html:
        searchable = decode_embedded_strings(raw_html)
        page_keys = extract_clearkeys(searchable)
        hdrs = build_stream_headers(page_url)

        # 1) DASH (.mpd) with ClearKey (skip keyless Widevine-only streams)
        mpds = set(MPD_REGEX.findall(searchable))
        for m in re.findall(
            r'(?:manifest|file|src)\s*:\s*["\']([^"\']+\.mpd(?:\?[^"\']*)?)["\']',
            searchable,
            re.IGNORECASE,
        ):
            mpds.add(urljoin(page_url, m))

        for mpd in sorted(mpds):
            if not mpd or mpd in seen_urls:
                continue
            seen_urls.add(mpd)
            if not page_keys:
                continue
            candidates.append({
                "type": "dash",
                "url": mpd,
                "keys": dict(page_keys),
                "headers": hdrs,
            })

        # 2) Direct HLS (.m3u8)
        hls_urls = set(M3U8_REGEX.findall(searchable))
        for m in re.findall(
            r'(?:file|src|stream_url)\s*[=:]\s*["\']([^"\']+\.m3u8[^"\']*)["\']',
            searchable,
            re.IGNORECASE,
        ):
            hls_urls.add(urljoin(page_url, m))

        for hls in sorted(hls_urls):
            if not hls or hls in seen_urls:
                continue
            seen_urls.add(hls)
            candidates.append({
                "type": "hls",
                "url": hls,
                "keys": {},
                "headers": hdrs,
            })

        # 3) getRandomStream('path', 'sub') + domains*.txt
        domains_txt_match = DOMAINS_TXT_REGEX.search(searchable)
        subdomain_match = SUBDOMAIN_REGEX.search(searchable)
        default_sub = subdomain_match.group(1) if subdomain_match else "admin"

        for stream_path, explicit_sub in STREAM_PATH_REGEX.findall(searchable):
            sub = explicit_sub.strip() if explicit_sub else default_sub
            if domains_txt_match:
                txt_url = urljoin(page_url, domains_txt_match.group(1))
            else:
                txt_url = f"{origin_of(page_url)}/domainsz77.txt"

            if txt_url not in domains_cache:
                domains_cache[txt_url] = fetch_domains(txt_url, page_url, page_obj=page_obj)
            domains = domains_cache[txt_url]

            for candidate_url in build_stream_urls(sub, domains, stream_path):
                if candidate_url not in seen_urls:
                    seen_urls.add(candidate_url)
                    candidates.append({
                        "type": "hls",
                        "url": candidate_url,
                        "keys": {},
                        "headers": hdrs,
                        "is_random_pool": True,
                    })

    return candidates


def extract_streams_static(page_url: str, domains_cache: dict, page_obj=None) -> list[dict]:
    seen_pages = set()
    queue = [(page_url, f"{origin_of(page_url)}/")]
    pages_html = []

    while queue:
        u, ref = queue.pop(0)
        if u in seen_pages:
            continue
        seen_pages.add(u)

        text, final_u = fetch_text(u, page_obj=page_obj, referer=ref)
        if not text:
            continue
        pages_html.append((final_u, text))

        for sub_u in extract_subplayer_urls(text, final_u):
            if sub_u not in seen_pages:
                queue.append((sub_u, final_u))

    return parse_html_blobs(pages_html, domains_cache, page_obj=page_obj)


def extract_streams_playwright(page_obj, page_url: str, domains_cache: dict) -> list[dict]:
    captured_pages = []
    seen_raw_urls = set()
    captured_direct = []
    seen_direct_urls = set()

    def on_response(response):
        url = response.url
        if ".m3u8" in url and url not in seen_direct_urls:
            seen_direct_urls.add(url)
            captured_direct.append({
                "type": "hls",
                "url": url,
                "keys": {},
                "headers": build_stream_headers(page_obj.url or page_url),
            })

        if re.search(r"domains[^/]*\.txt", url, re.I) and response.status == 200:
            try:
                lines = [l.strip() for l in response.text().splitlines() if l.strip() and "." in l]
                if lines:
                    domains_cache[url] = lines
            except Exception:
                pass

        if ("/raw/" in url.lower() or "roxiestreams" in url.lower()) and response.status == 200:
            if url not in seen_raw_urls:
                try:
                    ctype = (response.headers.get("content-type") or "").lower()
                    if any(ct in ctype for ct in ("text/html", "javascript", "json")) or "/raw/" in url.lower():
                        body = response.text()
                        if body:
                            seen_raw_urls.add(url)
                            captured_pages.append((url, body))
                except Exception:
                    pass

    page_obj.on("response", on_response)
    log.info(f"    [playwright] {page_url}")

    try:
        page_obj.goto(page_url, wait_until="domcontentloaded", timeout=25000)
        page_obj.wait_for_timeout(1500)
        sync_cookies_from_context(page_obj.context)
        captured_pages.append((page_obj.url, page_obj.content()))

        btns = page_obj.locator("[onclick*='playIframePlayer']")
        for i in range(min(btns.count(), 8)):
            try:
                btns.nth(i).click(timeout=2000)
                page_obj.wait_for_timeout(1200)
            except Exception:
                continue

        def scan_frames(frames):
            for frame in frames:
                try:
                    f_url = frame.url
                    if f_url and f_url != "about:blank":
                        captured_pages.append((f_url, frame.content()))
                except Exception:
                    pass
                scan_frames(frame.child_frames)

        scan_frames(page_obj.main_frame.child_frames)
    except PWTimeout:
        log.warning(f"    Playwright timeout: {page_url}")
    except Exception as e:
        log.warning(f"    Playwright error on {page_url}: {e}")
    finally:
        try:
            page_obj.remove_listener("response", on_response)
        except Exception:
            pass

    parsed = parse_html_blobs(captured_pages, domains_cache, page_obj=page_obj)
    seen = {s["url"] for s in parsed}
    for d in captured_direct:
        if d["url"] not in seen:
            seen.add(d["url"])
            parsed.append(d)
    return parsed


def filter_sources_for_state(candidates: list[dict], ev_state: str) -> list[dict]:
    """
    - UPCOMING: keep all streams without 404 checks (pick 1 domain per random pool).
    - LIVE: exclude ONLY 404/410 dead streams; KEEP 200/206 AND 403 runner-IP-blocked streams!
    """
    if ev_state != "live":
        out = []
        pool_picked = False
        for src in candidates:
            if src.pop("is_random_pool", False):
                if pool_picked:
                    continue
                pool_picked = True
            out.append(src)
        return out

    valid = []
    pool_candidates = [s for s in candidates if s.get("is_random_pool")]
    direct_candidates = [s for s in candidates if not s.get("is_random_pool")]

    for src in direct_candidates:
        st = check_live_stream_status(src["url"], src.get("headers", DEFAULT_STREAM_HEADERS))
        if st != "not_found":
            valid.append(src)
        else:
            log.info(f"    [SKIP 404 LIVE] {src['url']}")

    if pool_candidates:
        sample = list(pool_candidates)
        random.shuffle(sample)
        chosen = None
        blocked_fallback = None
        for src in sample[:8]:
            st = check_live_stream_status(src["url"], src.get("headers", DEFAULT_STREAM_HEADERS))
            if st == "alive":
                chosen = src
                break
            if st == "blocked" and blocked_fallback is None:
                blocked_fallback = src
        picked = chosen or blocked_fallback
        if picked:
            picked.pop("is_random_pool", None)
            valid.append(picked)

    return valid


# ---------------------------------------------------------------------------
# Main
# ---------------------------------------------------------------------------

def main():
    now = int(time.time())
    stream_cache = {}
    domains_cache = {}

    with sync_playwright() as pw:
        browser = pw.chromium.launch(
            headless=True,
            args=["--no-sandbox", "--disable-dev-shm-usage", "--disable-blink-features=AutomationControlled"],
        )
        context = browser.new_context(
            user_agent=UA,
            viewport={"width": 1920, "height": 1080},
            ignore_https_errors=True,
        )
        context.add_init_script("Object.defineProperty(navigator, 'webdriver', {get: () => undefined});")

        BLOCK_PATTERNS = [
            "doubleclick.net", "googlesyndication", "google-analytics",
            "googletagmanager", "facebook.net", "adservice",
            "amazon-adsystem", "outbrain", "taboola", "acscdn.com",
            ".png", ".jpg", ".jpeg", ".gif", ".svg",
            ".woff", ".woff2", ".ttf",
        ]

        def route_handler(route):
            if any(pat in route.request.url for pat in BLOCK_PATTERNS):
                route.abort()
            else:
                route.continue_()

        context.route("**/*", route_handler)
        page = context.new_page()

        # Warm up session cookies on BASE_URL to bypass Cloudflare/WAF 403s
        try:
            page.goto(f"{BASE_URL}/", wait_until="domcontentloaded", timeout=20000)
            page.wait_for_timeout(1500)
            sync_cookies_from_context(context)
        except Exception as e:
            log.warning(f"Initial warmup warning: {e}")

        all_events = []
        for cat_path, cat_label in CATEGORIES:
            all_events.extend(scrape_category_page(cat_path, cat_label, now, page_obj=page))

        log.info(f"\nTotal active events (Live + Upcoming): {len(all_events)}")

        for event in all_events:
            url = event["stream_url"]
            ev_state = event["state"]
            cache_key = f"{ev_state}|{url}"

            if cache_key in stream_cache:
                event["streams"] = stream_cache[cache_key]
                continue

            log.info(f"\n  ▶ [{ev_state.upper()}] {event['title']}")
            merged = []
            seen_u = set()

            for s in extract_streams_static(url, domains_cache, page_obj=page):
                if s["url"] not in seen_u:
                    seen_u.add(s["url"])
                    merged.append(s)

            has_clearkey_dash = any(s["type"] == "dash" and s.get("keys") for s in merged)
            if not has_clearkey_dash:
                for s in extract_streams_playwright(page, url, domains_cache):
                    if s["url"] not in seen_u:
                        seen_u.add(s["url"])
                        merged.append(s)

            verified = filter_sources_for_state(merged, ev_state)
            stream_cache[cache_key] = verified
            event["streams"] = verified

        browser.close()
        log.info("\nBrowser closed.")

    all_events.sort(key=lambda e: (0 if e["state"] == "live" else 1, e["start"] or 0))

    tz = ZoneInfo(DISPLAY_TZ)
    playlist_lines = [f'#EXTM3U x-tvg-url="{EPG_URL}"']
    seen_streams = set()
    mpd_total = 0
    hls_total = 0

    for event in all_events:
        srcs = event["streams"]
        if not srcs:
            continue

        state_label = "Live" if event["state"] == "live" else "Upcoming"
        badge = "[LIVE]" if state_label == "Live" else "[UPCOMING]"
        is_live_attr = "true" if state_label == "Live" else "false"
        time_str = (
            datetime.fromtimestamp(event["start"], tz=timezone.utc).astimezone(tz).strftime(TIME_FORMAT)
            if event["start"] is not None
            else event["start_time"]
        )

        base_name = f"{event['category']}: {event['title']}"
        multi = len(srcs) > 1

        for idx, src in enumerate(srcs):
            link = src["url"]
            if link in seen_streams:
                continue
            seen_streams.add(link)

            if src["type"] == "dash":
                mpd_total += 1
            else:
                hls_total += 1

            num = f" {idx + 1}" if multi else ""
            suffix = (f" [HLS{num}]" if src["type"] == "hls" else f" [DASH{num}]") if multi else ""
            safe_title = m3u_attr(f"{badge} {time_str} - {base_name}{suffix}")

            playlist_lines.append(
                f'#EXTINF:-1 tvg-id="{m3u_attr(event["epg_id"])}" '
                f'tvg-name="{safe_title}" '
                f'group-title="{m3u_attr(event["group"])}" '
                f'tvg-logo="{m3u_attr(event["logo"])}" '
                f'live="{is_live_attr}",{safe_title}'
            )

            for hk, hv in src.get("headers", {}).items():
                if hk.lower() in {"user-agent", "referer", "origin"}:
                    playlist_lines.append(f"#EXTVLCOPT:http-{hk.lower()}={hv}")

            if src["type"] == "dash" and src.get("keys"):
                for kid, key in src["keys"].items():
                    playlist_lines.append("#KODIPROP:inputstream.adaptive.license_type=clearkey")
                    playlist_lines.append(f"#KODIPROP:inputstream.adaptive.license_key={kid}:{key}")

            playlist_lines.append(link)
            playlist_lines.append("")

    with open(OUTPUT_M3U, "w", encoding="utf-8") as f:
        f.write("\n".join(playlist_lines) + "\n")
    log.info(f"\nPlaylist saved → {OUTPUT_M3U} (MPD: {mpd_total}, HLS: {hls_total}, Total: {len(seen_streams)})")

    now_iso = datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
    json_output = [
        {
            "category":    ev["category"],
            "title":       ev["title"],
            "start":       ev["start"],
            "start_time":  ev["start_time"],
            "state":       ev["state"],
            "is_live":     ev["is_live"],
            "stream_url":  ev["stream_url"],
            "group":       ev["group"],
            "epg_id":      ev["epg_id"],
            "logo":        ev["logo"],
            "sources":     ev["streams"],
            "scraped_at":  now_iso,
        }
        for ev in all_events
        if ev["streams"]
    ]

    with open(OUTPUT_JSON, "w", encoding="utf-8") as f:
        json.dump(json_output, f, indent=2, ensure_ascii=False)
    log.info(f"Schedule saved → {OUTPUT_JSON} ({len(json_output)} events)")


if __name__ == "__main__":
    main()
