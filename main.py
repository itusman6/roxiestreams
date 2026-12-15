import html
import json
import logging
import os
import re
import time
from datetime import datetime, timezone
from urllib.parse import urljoin
from zoneinfo import ZoneInfo

import requests
from bs4 import BeautifulSoup
from playwright.sync_api import sync_playwright, TimeoutError as PWTimeout

# ---------------------------------------------------------------------------
# pip install requests beautifulsoup4 playwright
# then: playwright install chromium
# ---------------------------------------------------------------------------

BASE_URL       = "https://roxiestreams.su"
ROXIE_TZ       = "America/Los_Angeles"
DISPLAY_TZ     = os.getenv("DISPLAY_TZ", "Asia/Karachi")
TIME_FORMAT    = "%Y-%m-%d %I:%M %p"
OUTPUT_M3U     = os.getenv("OUTPUT_M3U", "playlist.m3u")
OUTPUT_JSON    = os.getenv("OUTPUT_JSON", "events.json")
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
    "soccer":      ("Soccer.Dummy.us",         "Soccer"),
    "mlb":         ("MLB.Baseball.Dummy.us",   "Baseball"),
    "nba":         ("NBA.Basketball.Dummy.us", "Basketball"),
    "nfl":         ("Football.Dummy.us",       "Football"),
    "nhl":         ("NHL.Hockey.Dummy.us",     "Hockey"),
    "fighting":    ("Combat.Sports.Dummy.us",  "Combat Sports"),
    "motorsports": ("Racing.Dummy.us",         "Motorsports"),
}

CATEGORY_LOGOS = {
    "soccer":      "https://a.espncdn.com/i/leaguelogos/soccer/500/2.png",
    "mlb":         "https://a.espncdn.com/i/teamlogos/leagues/500/mlb.png",
    "nba":         "https://a.espncdn.com/i/teamlogos/leagues/500/nba.png",
    "nfl":         "https://a.espncdn.com/i/teamlogos/leagues/500/nfl.png",
    "nhl":         "https://a.espncdn.com/i/teamlogos/leagues/500/nhl.png",
    "fighting":    "https://a.espncdn.com/i/teamlogos/leagues/500/ufc.png",
    "motorsports": "https://a.espncdn.com/i/teamlogos/leagues/500/f1.png",
    "default":     f"{BASE_URL}/imgs/iconn.png",
}

SPORT_EPG = {
    "f1": "Racing.Dummy.us", "motogp": "Racing.Dummy.us",
    "mxgp": "Racing.Dummy.us", "indycar": "Racing.Dummy.us",
    "nascar": "Racing.Dummy.us", "ufc": "UFC.Fight.Pass.Dummy.us",
    "boxing": "Combat.Sports.Dummy.us", "wwe": "PPV.EVENTS.Dummy.us",
}

DEFAULT_GROUP = "General Sports"
DEFAULT_EPG   = "Sports.Rox.us"

UA = (
    "Mozilla/5.0 (Windows NT 10.0; Win64; x64) "
    "AppleWebKit/537.36 (KHTML, like Gecko) "
    "Chrome/120.0.0.0 Safari/537.36"
)

STREAM_HEADERS = {
    "User-Agent": UA,
    "Referer": f"{BASE_URL}/",
    "Origin": BASE_URL,
}

# Regex to pull m3u8 URLs from anywhere
M3U8_REGEX = re.compile(
    r'(https?://[^\s"\'<>`\\,\[\]{}|^]+\.m3u8(?:\?[^\s"\'<>`\\,\[\]{}|^]*)?)'
)

# Matches the domains txt filename pattern the site uses
DOMAINS_TXT_REGEX = re.compile(r'fetch\([\'"]([^\'"]*domains[^\'"]*\.txt)[\'"]')

# Matches the streamPath argument passed to getRandomStream(...)
STREAM_PATH_REGEX = re.compile(
    r"getRandomStream\(\s*['\"]([^'\"]+\.m3u8[^'\"]*)['\"]"
)

# Matches: var subdomain = 'something'
SUBDOMAIN_REGEX = re.compile(r"var\s+subdomain\s*=\s*['\"]([^'\"]+)['\"]")

logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s - %(levelname)s - %(message)s"
)
log = logging.getLogger(__name__)

SESSION = requests.Session()
SESSION.headers.update({
    "User-Agent": UA,
    "Referer": BASE_URL,
    "Accept-Language": "en-US,en;q=0.9",
})


# ---------------------------------------------------------------------------
# Helpers
# ---------------------------------------------------------------------------

def m3u_attr(val) -> str:
    text = html.unescape(str(val or "")).strip()
    text = text.replace('"', "'").replace("\r", " ").replace("\n", " ")
    return re.sub(r"\s+", " ", text)


def atomic_write(filepath: str, content: str):
    tmp_file = f"{filepath}.tmp.{os.getpid()}"
    with open(tmp_file, "w", encoding="utf-8", newline="\n") as f:
        f.write(content)
    os.replace(tmp_file, filepath)


def get_cat_info(cat_slug):
    info = TV_INFO.get(cat_slug)
    return (info[0], info[1]) if info else (DEFAULT_EPG, DEFAULT_GROUP)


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


def fetch(url, timeout=15, referer=None):
    try:
        headers = {}
        if referer:
            headers["Referer"] = referer
        r = SESSION.get(url, timeout=timeout, headers=headers)
        r.raise_for_status()
        return r
    except Exception as e:
        log.warning(f"Fetch failed [{url}]: {e}")
        return None


def check_stream(url):
    """Verify the m3u8 URL is reachable (not 404/offline) for LIVE events."""
    try:
        r = SESSION.head(url, timeout=7, allow_redirects=True)
        if r.status_code == 405:
            r = SESSION.get(url, timeout=7, stream=True)
        return r.status_code == 200
    except Exception:
        return False


def is_live(row_soup):
    tds = row_soup.find_all("td")
    return len(tds) >= 3 and "LIVE" in tds[2].get_text(strip=True).upper()


# ---------------------------------------------------------------------------
# Core: fetch domainsz29.txt (or whatever the txt file is named)
# and build ALL possible stream URLs
# ---------------------------------------------------------------------------

def fetch_domains(domains_txt_url, page_url):
    """
    Download the domains text file and return the list of domain strings.
    Falls back to an empty list on failure.
    """
    log.info(f"      Fetching domains list: {domains_txt_url}")
    r = fetch(domains_txt_url, referer=page_url)
    if not r:
        return []
    domains = [d.strip() for d in r.text.strip().splitlines() if d.strip()]
    log.info(f"      Got {len(domains)} domain(s)")
    return domains


def build_stream_urls(subdomain, domains, stream_path):
    """
    Replicate getRandomStream() but return ALL possible URLs
    (one per domain) instead of one random one.
    """
    urls = []
    for domain in domains:
        urls.append(f"https://{subdomain}.{domain}/{stream_path}")
    if not urls:
        # Mirror the JS fallback
        urls.append(f"https://{subdomain}.shadow-ran.online/{stream_path}")
    return urls


# ---------------------------------------------------------------------------
# Layer 1 – scrape category pages (static HTML)
# ---------------------------------------------------------------------------

def scrape_category_page(cat_path, cat_label, now: int):
    cat_slug      = cat_path.strip("/").lower()
    epg_id, group = get_cat_info(cat_slug)
    default_logo  = CATEGORY_LOGOS.get(cat_slug, CATEGORY_LOGOS["default"])
    cat_url       = urljoin(BASE_URL, cat_path)
    events        = []

    log.info(f"── Category: {cat_label}  →  {cat_url}")
    resp = fetch(cat_url)
    if resp is None:
        return events

    soup  = BeautifulSoup(resp.text, "html.parser")
    table = soup.find("table", id="eventsTable")
    if table is None:
        log.warning(f"  No #eventsTable on {cat_url}")
        return events

    tbody = table.find("tbody")
    rows  = tbody.find_all("tr") if tbody else table.find_all("tr")[1:]

    for row in rows:
        cells = row.find_all("td")
        if not cells:
            continue
        a_tag = cells[0].find("a")
        if not a_tag:
            continue
        title = a_tag.get_text(strip=True)
        href  = a_tag.get("href", "").strip()
        if not href or not title:
            continue

        start_raw = cells[1].get_text(strip=True) if len(cells) > 1 else "N/A"
        ts = parse_roxie_time(start_raw)
        state = resolve_event_state(ts, row, now)
        if state == "ended":
            continue

        img = row.find("img", src=True)
        logo = urljoin(cat_url, str(img["src"]).strip()) if img else default_logo

        events.append({
            "category":   cat_label,
            "cat_slug":   cat_slug,
            "title":      title,
            "href":       href,
            "stream_url": urljoin(BASE_URL, href),
            "start":      ts,
            "start_time": start_raw,
            "state":      state,
            "is_live":    state == "live",
            "epg_id":     get_sport_epg(href, epg_id),
            "group":      cat_label,
            "logo":       logo,
            "streams":    [],
        })

    log.info(f"  Found {len(events)} event(s)")
    return events


# ---------------------------------------------------------------------------
# Layer 2A – Static extraction: parse the event page HTML/JS
#            to find subdomain, domains txt filename, and stream path
# ---------------------------------------------------------------------------

def extract_streams_static(page_url):
    """
    Download the event page with requests, parse the inline <script> blocks
    to find:
      - the domains txt filename  (e.g. domainsz29.txt)
      - var subdomain             (e.g. 'daffodil')
      - the stream path           (e.g. 'fsp.m3u8')

    Then fetch the domains list and build all stream URLs.
    Returns a list of raw (unverified) m3u8 URLs.
    """
    r = fetch(page_url)
    if not r:
        return []

    html_text = r.text
    soup = BeautifulSoup(html_text, "html.parser")

    # Collect all inline script text
    scripts_text = "\n".join(
        s.get_text() for s in soup.find_all("script") if s.get_text()
    )

    # 1) Find the domains txt file reference
    domains_txt_match = DOMAINS_TXT_REGEX.search(scripts_text)
    if not domains_txt_match:
        log.debug(f"      No domains txt reference found in {page_url}")
        return []

    domains_txt_file = domains_txt_match.group(1)  # e.g. "domainsz29.txt"

    # Resolve the URL for the txt file relative to the page
    domains_txt_url = urljoin(page_url, domains_txt_file)

    # 2) Find the subdomain variable
    subdomain_match = SUBDOMAIN_REGEX.search(scripts_text)
    subdomain = subdomain_match.group(1) if subdomain_match else "stream"
    log.info(f"      subdomain={subdomain!r}  domains_file={domains_txt_file!r}")

    # 3) Find the stream path (e.g. 'fsp.m3u8')
    stream_path_matches = STREAM_PATH_REGEX.findall(scripts_text)
    if not stream_path_matches:
        log.debug(f"      No stream path found via getRandomStream() in {page_url}")
        return []

    # De-duplicate while preserving order
    stream_paths = list(dict.fromkeys(stream_path_matches))
    log.info(f"      Stream paths: {stream_paths}")

    # 4) Fetch the domains list
    domains = fetch_domains(domains_txt_url, page_url)
    if not domains:
        log.warning("      Empty domains list — using fallback only")
        domains = []  # build_stream_urls handles the fallback

    # 5) Build all candidate URLs
    all_urls = []
    for stream_path in stream_paths:
        all_urls.extend(build_stream_urls(subdomain, domains, stream_path))

    return all_urls


# ---------------------------------------------------------------------------
# Layer 2B – Playwright: intercept network traffic for .m3u8
#            (catches anything the static parse missed)
# ---------------------------------------------------------------------------

def extract_streams_playwright(page_obj, page_url):
    """
    Navigate to the event page in a real browser and intercept every
    network request / response for .m3u8 URLs.
    Also scans page source and all iframe sources.
    """
    captured = set()

    def on_request(request):
        if ".m3u8" in request.url:
            captured.update(M3U8_REGEX.findall(request.url))

    def on_response(response):
        if ".m3u8" in response.url:
            captured.update(M3U8_REGEX.findall(response.url))
        content_type = response.headers.get("content-type", "")
        if any(ct in content_type for ct in ["text/html", "javascript", "json"]):
            try:
                body = response.text()
                captured.update(M3U8_REGEX.findall(body))
            except Exception:
                pass

    page_obj.on("request",  on_request)
    page_obj.on("response", on_response)

    log.info(f"    [playwright] {page_url}")

    try:
        page_obj.goto(page_url, wait_until="domcontentloaded", timeout=30000)
    except PWTimeout:
        log.warning(f"    Navigation timeout: {page_url}")
    except Exception as e:
        log.warning(f"    Navigation error: {e}")

    # Wait for the domains fetch + player init to complete
    try:
        page_obj.wait_for_load_state("networkidle", timeout=20000)
    except PWTimeout:
        pass

    # Extra wait for slow players
    time.sleep(6)

    # Scan main frame source
    try:
        captured.update(M3U8_REGEX.findall(page_obj.content()))
    except Exception:
        pass

    # Recursively scan all frames
    def scan_frames(frames):
        for frame in frames:
            try:
                captured.update(M3U8_REGEX.findall(frame.content()))
            except Exception:
                pass
            js_probes = [
                "typeof hlsUrl    !== 'undefined' ? hlsUrl    : ''",
                "typeof streamUrl !== 'undefined' ? streamUrl : ''",
                "typeof videoSrc  !== 'undefined' ? videoSrc  : ''",
                """
                (function(){
                    try{
                        if(typeof clapprPlayer!=='undefined' && clapprPlayer.options && clapprPlayer.options.source)
                            return clapprPlayer.options.source;
                    }catch(e){}
                    return '';
                })()
                """,
                """
                (function(){
                    try{
                        var v=document.querySelector('video');
                        if(v && v.src && v.src.includes('.m3u8')) return v.src;
                    }catch(e){}
                    return '';
                })()
                """,
                """
                (function(){
                    try{
                        var ss=document.querySelectorAll('script');
                        for(var s of ss){
                            var m=s.textContent.match(/https?:\\/\\/[^\\s"'<>`]+\\.m3u8[^\\s"'<>`]*/);
                            if(m) return m[0];
                        }
                    }catch(e){}
                    return '';
                })()
                """,
            ]
            for js in js_probes:
                try:
                    val = frame.evaluate(js)
                    if val and isinstance(val, str) and ".m3u8" in val:
                        captured.update(M3U8_REGEX.findall(val))
                except Exception:
                    pass
            scan_frames(frame.child_frames)

    scan_frames(page_obj.main_frame.child_frames)

    try:
        page_obj.remove_listener("request",  on_request)
        page_obj.remove_listener("response", on_response)
    except Exception:
        pass

    return list(captured)


# ---------------------------------------------------------------------------
# Layer 2C – Playwright: intercept the domains txt fetch itself
#            and reconstruct all URLs (belt-and-suspenders approach)
# ---------------------------------------------------------------------------

def extract_streams_playwright_domains(page_obj, page_url):
    """
    Same as above but also intercepts the domains txt response so we can
    build the full matrix of all domain × stream-path combinations,
    matching exactly what the JS does.
    """
    captured_m3u8    = set()
    captured_domains = []
    captured_meta    = {
        "subdomain":    None,
        "stream_paths": [],
    }

    def on_response(response):
        url = response.url
        # Intercept the domains txt file
        if re.search(r'domains[^/]*\.txt', url, re.I):
            try:
                text = response.text()
                lines = [l.strip() for l in text.splitlines() if l.strip()]
                captured_domains.extend(lines)
                log.info(f"      [intercept] domains txt → {len(lines)} domain(s)")
            except Exception:
                pass

        # Intercept any direct m3u8 request
        if ".m3u8" in url:
            captured_m3u8.update(M3U8_REGEX.findall(url))

        content_type = response.headers.get("content-type", "")
        if any(ct in content_type for ct in ["text/html", "javascript", "json"]):
            try:
                body = response.text()
                captured_m3u8.update(M3U8_REGEX.findall(body))
                sd = SUBDOMAIN_REGEX.search(body)
                if sd and not captured_meta["subdomain"]:
                    captured_meta["subdomain"] = sd.group(1)
                for sp in STREAM_PATH_REGEX.findall(body):
                    if sp not in captured_meta["stream_paths"]:
                        captured_meta["stream_paths"].append(sp)
            except Exception:
                pass

    page_obj.on("response", on_response)

    log.info(f"    [playwright-domains] {page_url}")
    try:
        page_obj.goto(page_url, wait_until="domcontentloaded", timeout=30000)
    except PWTimeout:
        log.warning(f"    Timeout: {page_url}")
    except Exception as e:
        log.warning(f"    Nav error: {e}")

    # Wait for the fetch('domainsz29.txt') to complete
    try:
        page_obj.wait_for_load_state("networkidle", timeout=20000)
    except PWTimeout:
        pass

    time.sleep(6)

    # Also pull metadata from the page's own JS after render
    try:
        page_source = page_obj.content()
        sd = SUBDOMAIN_REGEX.search(page_source)
        if sd and not captured_meta["subdomain"]:
            captured_meta["subdomain"] = sd.group(1)
        for sp in STREAM_PATH_REGEX.findall(page_source):
            if sp not in captured_meta["stream_paths"]:
                captured_meta["stream_paths"].append(sp)
        captured_m3u8.update(M3U8_REGEX.findall(page_source))
    except Exception:
        pass

    # Ask the browser itself for the values (live JS context)
    js_extract = """
    (function(){
        var result = { subdomain: '', streamPaths: [], domains: [] };
        try{ result.subdomain = (typeof subdomain !== 'undefined') ? subdomain : ''; }catch(e){}
        try{ result.domains   = (typeof domains   !== 'undefined') ? domains   : []; }catch(e){}
        return result;
    })()
    """
    try:
        js_result = page_obj.evaluate(js_extract)
        if js_result.get("subdomain") and not captured_meta["subdomain"]:
            captured_meta["subdomain"] = js_result["subdomain"]
        if js_result.get("domains"):
            for d in js_result["domains"]:
                if d not in captured_domains:
                    captured_domains.append(d)
        log.info(
            f"      JS context → subdomain={js_result.get('subdomain')!r}  "
            f"domains={len(js_result.get('domains', []))}"
        )
    except Exception as e:
        log.debug(f"      JS extract error: {e}")

    try:
        page_obj.remove_listener("response", on_response)
    except Exception:
        pass

    # Build all domain × path combinations
    synthetic = []
    if captured_meta["subdomain"] and captured_domains and captured_meta["stream_paths"]:
        for path in captured_meta["stream_paths"]:
            synthetic.extend(
                build_stream_urls(
                    captured_meta["subdomain"],
                    captured_domains,
                    path
                )
            )
        log.info(
            f"      Built {len(synthetic)} synthetic URL(s) from "
            f"{len(captured_domains)} domain(s) × "
            f"{len(captured_meta['stream_paths'])} path(s)"
        )

    return list(captured_m3u8) + synthetic


def emit_entry(lines: list[str], link: str, state: str, time_str: str, display: str, group: str, logo: str):
    badge = "[LIVE]" if state == "live" else "[UPCOMING]"
    is_live_attr = "true" if state == "live" else "false"
    safe_title = m3u_attr(f"{badge} {time_str} - {display}")

    lines.append(
        f'#EXTINF:-1 tvg-id="" tvg-name="{safe_title}" '
        f'group-title="{m3u_attr(group)}" tvg-logo="{m3u_attr(logo)}" '
        f'live="{is_live_attr}",{safe_title}'
    )

    for hk, hv in STREAM_HEADERS.items():
        if hk.lower() in {"user-agent", "referer", "origin"}:
            lines.append(f"#EXTVLCOPT:http-{hk.lower()}={hv}")

    lines.append(link)
    lines.append("")


# ---------------------------------------------------------------------------
# Main
# ---------------------------------------------------------------------------

def main():
    now = int(time.time())

    # ── Step 1: collect all active events (Live + Upcoming) ───────────────
    all_events = []
    for cat_path, cat_label in CATEGORIES:
        all_events.extend(scrape_category_page(cat_path, cat_label, now))

    log.info(f"\nTotal active events (Live + Upcoming): {len(all_events)}")

    # ── Step 2: extract streams ───────────────────────────────────────────
    stream_cache = {}

    with sync_playwright() as pw:
        browser = pw.chromium.launch(
            headless=True,
            args=[
                "--no-sandbox",
                "--disable-dev-shm-usage",
                "--disable-web-security",
                "--disable-features=IsolateOrigins",
                "--disable-site-isolation-trials",
            ]
        )

        context = browser.new_context(
            user_agent=UA,
            viewport={"width": 1920, "height": 1080},
            ignore_https_errors=True,
        )

        # Block only heavy assets — keep JS / XHR / fetch alive
        BLOCK_PATTERNS = [
            "doubleclick.net", "googlesyndication", "google-analytics",
            "googletagmanager", "facebook.net", "adservice",
            "amazon-adsystem", "outbrain", "taboola",
            ".png", ".jpg", ".jpeg", ".gif", ".svg",
            ".woff", ".woff2", ".ttf",
            # NOTE: do NOT block .css or .txt — the domains file is a .txt!
        ]

        def route_handler(route):
            url = route.request.url
            if any(pat in url for pat in BLOCK_PATTERNS):
                route.abort()
            else:
                route.continue_()

        context.route("**/*", route_handler)
        page = context.new_page()

        for event in all_events:
            url = event["stream_url"]
            ev_state = event["state"]
            cache_key = f"{ev_state}|{url}"

            if cache_key in stream_cache:
                log.info(f"  ▶ (cached) {event['title']}")
                event["streams"] = stream_cache[cache_key]
                continue

            log.info(f"\n  ▶ [{ev_state.upper()}] {event['title']}")
            log.info(f"    {url}")

            raw = set()

            # ── Pass A: static HTML parse (fast, no browser needed) ──────
            static_urls = extract_streams_static(url)
            if static_urls:
                log.info(f"    [static] Found {len(static_urls)} candidate(s)")
                raw.update(static_urls)

            # ── Pass B: Playwright with domain interception ───────────────
            playwright_urls = extract_streams_playwright_domains(page, url)
            if playwright_urls:
                log.info(
                    f"    [playwright] Found {len(playwright_urls)} candidate(s) "
                    f"({len(set(playwright_urls) - raw)} new)"
                )
                raw.update(playwright_urls)

            # ── Pass C: generic Playwright scan (belt-and-suspenders) ─────
            if not raw:
                log.info("    [playwright-generic] Running fallback scan …")
                generic_urls = extract_streams_playwright(page, url)
                raw.update(generic_urls)

            # ── Verify ONLY in LIVE; keep UPCOMING candidates intact ──────
            verified = []
            if raw:
                if ev_state == "live":
                    log.info(f"    Verifying {len(raw)} LIVE candidate(s) …")
                    for link in sorted(raw):
                        if check_stream(link):
                            log.info(f"    ✔ {link}")
                            verified.append(link)
                        else:
                            log.debug(f"    ✗ 404/offline: {link}")
                else:
                    # Upcoming streams haven't started broadcasting yet (would return 404 now),
                    # so keep all discovered candidate links without running check_stream().
                    verified = sorted(raw)
                    log.info(f"    ✔ [UPCOMING] Kept {len(verified)} stream(s) without 404 probe")
            else:
                log.warning(f"    No candidates found for: {event['title']}")

            stream_cache[cache_key] = verified
            event["streams"] = verified

        browser.close()
        log.info("\nBrowser closed.")

    # Sort: Live first, then Upcoming (soonest first)
    all_events.sort(key=lambda e: (0 if e["state"] == "live" else 1, e["start"] or 0))

    # ── Step 3: write M3U playlist (matching roxiestreams.info format) ────
    tz = ZoneInfo(DISPLAY_TZ)
    playlist_lines = ["#EXTM3U"]
    seen_streams   = set()
    live_events_ok = 0
    up_events_ok   = 0

    for event in all_events:
        srcs = event["streams"]
        if not srcs:
            continue

        state = event["state"]
        if state == "live":
            live_events_ok += 1
        else:
            up_events_ok += 1

        time_str = (
            datetime.fromtimestamp(event["start"], tz=timezone.utc).astimezone(tz).strftime(TIME_FORMAT)
            if event["start"] is not None
            else event["start_time"]
        )
        base_name = f"{event['category']}: {event['title']}"
        group     = event["group"]
        logo      = event.get("logo") or CATEGORY_LOGOS["default"]
        multi     = len(srcs) > 1

        for idx, link in enumerate(srcs):
            if link in seen_streams:
                continue
            seen_streams.add(link)

            suffix = f" [HLS {idx + 1}]" if multi else ""
            emit_entry(playlist_lines, link, state, time_str, base_name + suffix, group, logo)

    atomic_write(OUTPUT_M3U, "\n".join(playlist_lines) + "\n")
    log.info(f"\nPlaylist saved → {OUTPUT_M3U} ({len(seen_streams)} streams)")

    # ── Step 4: write JSON schedule (matching roxiestreams.info format) ───
    json_output = [
        {
            "title":      ev["title"],
            "url":        ev["stream_url"],
            "start":      ev["start"],
            "start_time": ev["start_time"],
            "cat":        ev["category"],
            "slug":       ev["cat_slug"],
            "logo":       ev["logo"],
            "state":      ev["state"],
            "sources":    [
                {
                    "type":    "hls",
                    "url":     link,
                    "keys":    {},
                    "headers": STREAM_HEADERS,
                }
                for link in ev["streams"]
            ],
        }
        for ev in all_events
        if ev["streams"]
    ]

    atomic_write(OUTPUT_JSON, json.dumps(json_output, indent=2, ensure_ascii=False))
    log.info(f"Schedule saved → {OUTPUT_JSON} ({len(json_output)} events)")

    # ── Summary ───────────────────────────────────────────────────────────
    log.info(
        f"\n{'='*55}\n"
        f"  Categories         : {len(CATEGORIES)}\n"
        f"  Active Events      : {len(all_events)}\n"
        f"  Live w/ streams    : {live_events_ok}\n"
        f"  Upcoming w/ streams: {up_events_ok}\n"
        f"  Total streams      : {len(seen_streams)}\n"
        f"{'='*55}"
    )


if __name__ == "__main__":
    main()
