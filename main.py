import base64
import json
import logging
import os
import re
import threading
import time
from concurrent.futures import ThreadPoolExecutor, as_completed
from datetime import datetime, timezone
from urllib.parse import urljoin, urlparse

import requests
from bs4 import BeautifulSoup
from playwright.sync_api import TimeoutError as PWTimeout, sync_playwright

# ---------------------------------------------------------------------------
# pip install requests beautifulsoup4 playwright
# then: playwright install chromium
# ---------------------------------------------------------------------------

UA = (
    "Mozilla/5.0 (Windows NT 10.0; Win64; x64) "
    "AppleWebKit/537.36 (KHTML, like Gecko) "
    "Chrome/159.0.0.0 Safari/537.36"
)

BASE_URL = os.getenv("ROXIE_BASE", "https://roxiestreams.su").rstrip("/")
MIRRORS = [
    u.strip().rstrip("/")
    for u in os.getenv(
        "ROXIE_MIRRORS",
        "https://roxiestreams.su,https://roxiestreams.info,https://roxiestreams.biz,https://roxiestreams.cc",
    ).split(",")
    if u.strip()
]
EPG_URL = os.getenv(
    "EPG_URL",
    "https://epgshare01.online/epgshare01/epg_ripper_DUMMY_CHANNELS.xml.gz",
)
OUTPUT_M3U = os.getenv("OUTPUT_M3U", "Roxiestreams.m3u")
OUTPUT_JSON = os.getenv("OUTPUT_JSON", "Roxiestreams_schedule.json")
KEYS_SIDECAR = os.getenv("KEYS_SIDECAR", "clearkey_overrides.json")
USE_REQUESTS = os.getenv("USE_REQUESTS", "0") == "1"
VERIFY_WORKERS = 16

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

SPORT_EPG = {
    "f1": "Racing.Dummy.us", "motogp": "Racing.Dummy.us",
    "mxgp": "Racing.Dummy.us", "indycar": "Racing.Dummy.us",
    "nascar": "Racing.Dummy.us", "ufc": "UFC.Fight.Pass.Dummy.us",
    "boxing": "Combat.Sports.Dummy.us", "wwe": "PPV.EVENTS.Dummy.us",
}

DEFAULT_GROUP = "General Sports"
DEFAULT_EPG   = "Sports.Rox.us"

MANIFEST_REGEX = re.compile(
    r'(https?://[^\s"\'<>`\\,\[\]{}|^]+\.(?:m3u8|mpd)(?:\?[^\s"\'<>`\\,\[\]{}|^]*)?)',
    re.IGNORECASE,
)
DOMAINS_TXT_REGEX = re.compile(
    r'fetch\(\s*[\'"]([^\'"]*domains[^\'"]*\.txt)[\'"]',
    re.IGNORECASE,
)
STREAM_PATH_REGEX = re.compile(
    r"getRandomStream\(\s*['\"]([^'\"]+)['\"]\s*(?:,\s*['\"]([^'\"]*)['\"])?\s*\)",
    re.IGNORECASE,
)
SUBDOMAIN_REGEX = re.compile(
    r"(?:var|let|const)\s+subdomain\s*=\s*['\"]([^'\"]+)['\"]",
    re.IGNORECASE,
)
PSSH_REGEX = re.compile(r"<cenc:pssh[^>]*>([^<]+)</cenc:pssh>", re.IGNORECASE)

logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s - %(levelname)s - %(message)s",
)
log = logging.getLogger(__name__)

SESSION = requests.Session()
SESSION.headers.update({
    "User-Agent": UA,
    "Accept": "text/html,application/xhtml+xml,application/xml;q=0.9,image/avif,image/webp,*/*;q=0.8",
    "Accept-Language": "en-US,en;q=0.9",
})
WARMED_ORIGINS = set()


# ---------------------------------------------------------------------------
# Helpers
# ---------------------------------------------------------------------------

def candidate_bases() -> list[str]:
    seen = set()
    out = []
    for b in [BASE_URL, *MIRRORS]:
        if b and b not in seen:
            seen.add(b)
            out.append(b)
    return out


def stream_headers_for(url: str, referer: str | None = None) -> dict[str, str]:
    parsed = urlparse(url)
    origin = f"{parsed.scheme}://{parsed.netloc}" if parsed.scheme and parsed.netloc else BASE_URL
    return {
        "User-Agent": UA,
        "Referer": referer or f"{origin}/",
        "Origin": origin,
    }


def atomic_write(filepath: str, content: str):
    parent = os.path.dirname(os.path.abspath(filepath))
    if parent:
        os.makedirs(parent, exist_ok=True)
    tmp = f"{filepath}.tmp.{os.getpid()}.{threading.get_ident()}"
    with open(tmp, "w", encoding="utf-8", newline="\n") as f:
        f.write(content)
    os.replace(tmp, filepath)


def decode_embedded(text: str) -> str:
    chunks = [text]
    for b64 in re.findall(r'atob\(\s*[\'"]([A-Za-z0-9+/=]{16,})[\'"]\s*\)', text):
        try:
            decoded = base64.b64decode(b64).decode("utf-8", errors="ignore")
            if decoded:
                chunks.append(decoded)
        except Exception:
            continue
    return "\n".join(chunks)


def normalize_hex_key(raw: str) -> str:
    cleaned = re.sub(r"[^0-9a-fA-F]", "", str(raw or ""))
    return cleaned.lower() if len(cleaned) == 32 else ""


def extract_clearkeys(text: str) -> dict[str, str]:
    keys = {}
    for block in re.findall(r"clearkeys?\s*:\s*\{([^}]*)\}", text, re.IGNORECASE | re.DOTALL):
        for raw_kid, raw_key in re.findall(
            r'["\']?([0-9a-fA-F-]{32,36})["\']?\s*:\s*["\']([0-9a-fA-F-]{32,36})["\']',
            block,
        ):
            kid = normalize_hex_key(raw_kid)
            key = normalize_hex_key(raw_key)
            if kid and key:
                keys[kid] = key
    return keys


def load_sidecar_keys(path: str) -> dict[str, dict[str, str]]:
    if not path or not os.path.exists(path):
        return {}
    try:
        with open(path, "r", encoding="utf-8") as f:
            data = json.load(f)
        if not isinstance(data, dict):
            return {}
        out = {}
        for k, pairs in data.items():
            if not isinstance(pairs, dict):
                continue
            clean = {}
            for kid, key in pairs.items():
                nk = normalize_hex_key(kid)
                nv = normalize_hex_key(key)
                if nk and nv:
                    clean[nk] = nv
            if clean:
                out[str(k).strip()] = clean
        return out
    except Exception:
        return {}


def lookup_sidecar_keys(url: str, sidecar: dict[str, dict[str, str]]) -> dict[str, str]:
    if not sidecar:
        return {}
    if url in sidecar:
        return dict(sidecar[url])
    path = urlparse(url).path
    if path in sidecar:
        return dict(sidecar[path])
    for k, v in sidecar.items():
        if k and k in url:
            return dict(v)
    return {}


def get_cat_info(cat_slug):
    info = TV_INFO.get(cat_slug)
    return (info[0], info[1]) if info else (DEFAULT_EPG, DEFAULT_GROUP)


def get_sport_epg(href_slug, default_epg):
    slug = href_slug.strip("/").lower()
    for key, epg_id in SPORT_EPG.items():
        if key in slug:
            return epg_id
    return default_epg


def warm_origin(origin: str):
    if origin in WARMED_ORIGINS:
        return
    WARMED_ORIGINS.add(origin)
    try:
        SESSION.get(
            origin + "/",
            timeout=12,
            headers={
                "User-Agent": UA,
                "Accept": "text/html,application/xhtml+xml,application/xml;q=0.9,*/*;q=0.8",
                "Upgrade-Insecure-Requests": "1",
            },
            allow_redirects=True,
        )
    except Exception:
        pass


def fetch(url, timeout=15, referer=None):
    parsed = urlparse(url)
    origin = f"{parsed.scheme}://{parsed.netloc}" if parsed.scheme and parsed.netloc else BASE_URL
    headers = {
        "User-Agent": UA,
        "Accept": "text/html,application/xhtml+xml,application/xml;q=0.9,image/avif,image/webp,*/*;q=0.8",
        "Referer": referer or f"{origin}/",
        "Origin": origin,
        "Cache-Control": "no-cache",
        "Upgrade-Insecure-Requests": "1",
    }
    try:
        r = SESSION.get(url, timeout=timeout, headers=headers, allow_redirects=True)
        if r.status_code in (401, 403):
            warm_origin(origin)
            r = SESSION.get(url, timeout=timeout, headers=headers, allow_redirects=True)
        r.raise_for_status()
        return r
    except Exception as e:
        log.warning(f"Fetch failed [{url}]: {e}")
        return None


def looks_like_manifest(text: str, url: str) -> bool:
    t = (text or "").lstrip()
    if not t:
        return False
    low = t.lower()
    if "<html" in low or "<!doctype html" in low or "403 forbidden" in low or "404 not found" in low:
        return False
    if ".mpd" in low_url(url) or "<mpd" in t:
        return "<MPD" in t or "urn:mpeg:dash:schema:mpd" in t
    if not t.startswith("#EXTM3U"):
        return False
    return (
        "#EXT-X-STREAM-INF" in t
        or "#EXTINF" in t
        or "#EXT-X-TARGETDURATION" in t
    )


def low_url(url: str) -> str:
    return (url or "").lower()


def check_stream(url, cookies: dict | None = None, referer: str | None = None) -> tuple[bool, str]:
    """Verify the manifest URL returns 200/206 with valid HLS/DASH content."""
    variants = [stream_headers_for(url, referer=referer)]
    fallback = stream_headers_for(url, referer=None)
    if fallback != variants[0]:
        variants.append(fallback)

    last_reason = "err"
    for headers in variants:
        try:
            r = requests.get(
                url,
                headers=headers,
                cookies=cookies or {},
                timeout=8,
                allow_redirects=True,
                stream=True,
            )
            code = r.status_code
            if code not in (200, 206):
                r.close()
                last_reason = f"http_{code}"
                continue
            chunk = next(r.iter_content(chunk_size=16384), b"")
            r.close()
            text = chunk.decode("utf-8", errors="ignore")
            if looks_like_manifest(text, url):
                return True, f"ok_{code}"
            last_reason = "invalid_manifest"
        except requests.Timeout:
            last_reason = "timeout"
        except Exception as exc:
            last_reason = f"err:{type(exc).__name__}"
    return False, last_reason


def verify_urls_parallel(
    urls,
    browser_ok_urls: set[str] | None = None,
    cookies: dict | None = None,
    referer: str | None = None,
) -> list[str]:
    browser_ok_urls = browser_ok_urls or set()
    unique = []
    seen = set()
    for u in urls:
        u = (u or "").strip()
        if not u or u in seen:
            continue
        seen.add(u)
        unique.append(u)

    if not unique:
        return []

    alive = set()
    reasons = {}
    with ThreadPoolExecutor(max_workers=min(VERIFY_WORKERS, len(unique))) as pool:
        futs = {pool.submit(check_stream, u, cookies, referer): u for u in unique}
        for fut in as_completed(futs):
            u = futs[fut]
            try:
                ok, reason = fut.result()
            except Exception as exc:
                ok, reason = False, f"fut_err:{type(exc).__name__}"
            reasons[u] = reason
            if ok:
                alive.add(u)

    for u in unique:
        if u in browser_ok_urls:
            alive.add(u)
            reasons[u] = "ok_browser"

    if not alive:
        sample = ", ".join(reasons[u] for u in sorted(unique)[:4])
        log.info(f"    Probe reasons: {sample}")

    return sorted(alive)


def is_live(row_soup):
    tds = row_soup.find_all("td")
    if len(tds) >= 3 and "LIVE" in tds[2].get_text(strip=True).upper():
        return True
    row_text = row_soup.get_text(" ", strip=True).upper()
    return "LIVE" in row_text and "UPCOMING" not in row_text


# ---------------------------------------------------------------------------
# Domains & URL builder
# ---------------------------------------------------------------------------

def fetch_domains(domains_txt_url, page_url):
    log.info(f"      Fetching domains list: {domains_txt_url}")
    r = fetch(domains_txt_url, referer=page_url)
    if not r:
        return []
    domains = [
        d.strip()
        for d in r.text.splitlines()
        if d.strip() and "." in d and " " not in d and "<" not in d
    ]
    log.info(f"      Got {len(domains)} domain(s)")
    return domains


def build_stream_urls(subdomain, domains, stream_path):
    path = stream_path.lstrip("/")
    urls = [f"https://{subdomain}.{domain}/{path}" for domain in domains]
    if not urls:
        urls.append(f"https://{subdomain}.shadow-ran.online/{path}")
    return urls


# ---------------------------------------------------------------------------
# Layer 1 – Category scraping (requests + Playwright mirror fallback)
# ---------------------------------------------------------------------------

def parse_category_html(html_text, page_url, cat_path, cat_label):
    cat_slug = cat_path.strip("/").lower()
    epg_id, group = get_cat_info(cat_slug)
    soup = BeautifulSoup(html_text, "html.parser")
    table = soup.find("table", id="eventsTable") or soup.select_one("table.schedule-table")
    if table is None:
        return []

    tbody = table.find("tbody")
    rows = tbody.find_all("tr") if tbody else table.find_all("tr")[1:]

    events = []
    seen = set()
    for row in rows:
        cells = row.find_all("td")
        if not cells:
            continue
        a_tag = cells[0].find("a")
        if not a_tag:
            continue
        title = a_tag.get_text(" ", strip=True)
        href = (a_tag.get("href") or "").strip()
        if not href or not title or href == "#" or href.lower().startswith("javascript:"):
            continue

        start_time = cells[1].get_text(" ", strip=True) if len(cells) > 1 else "N/A"
        key = (title.lower(), start_time.lower())
        if key in seen:
            continue
        seen.add(key)

        events.append({
            "category":   cat_label,
            "cat_slug":   cat_slug,
            "title":      title,
            "href":       href,
            "stream_url": urljoin(page_url, href),
            "start_time": start_time,
            "is_live":    is_live(row),
            "epg_id":     get_sport_epg(href, epg_id),
            "group":      group,
            "streams":    [],
        })
    return events


def scrape_category_page(cat_path, cat_label):
    for base in candidate_bases():
        cat_url = urljoin(base + "/", cat_path.lstrip("/"))
        log.info(f"── Category: {cat_label}  →  {cat_url}")
        resp = fetch(cat_url, referer=base + "/")
        if resp is None:
            continue
        events = parse_category_html(resp.text, resp.url or cat_url, cat_path, cat_label)
        if events:
            log.info(f"  Found {len(events)} event(s) [requests]")
            return events
    return []


def scrape_categories_playwright(page_obj, missing_categories):
    results = {}
    for cat_path, cat_label in missing_categories:
        events = []
        for base in candidate_bases():
            cat_url = urljoin(base + "/", cat_path.lstrip("/"))
            log.info(f"── Category (PW): {cat_label}  →  {cat_url}")
            try:
                resp = page_obj.goto(cat_url, wait_until="domcontentloaded", timeout=25000)
                page_obj.wait_for_timeout(1500)
                status = resp.status if resp else 0
                if status not in (200, 304):
                    continue
                events = parse_category_html(page_obj.content(), page_obj.url or cat_url, cat_path, cat_label)
                if events:
                    log.info(f"  Found {len(events)} event(s) [playwright]")
                    break
            except Exception as e:
                log.warning(f"  PW fetch failed [{cat_url}]: {e}")
        results[cat_path] = events
    return results


# ---------------------------------------------------------------------------
# Layer 2A – Static extraction (opt-in via USE_REQUESTS=1)
# ---------------------------------------------------------------------------

def extract_streams_static(page_url):
    r = fetch(page_url)
    if not r:
        return []

    soup = BeautifulSoup(r.text, "html.parser")
    scripts_text = decode_embedded(
        "\n".join(s.get_text() for s in soup.find_all("script") if s.get_text())
    )

    candidates = set(MANIFEST_REGEX.findall(scripts_text))
    domains_txt_match = DOMAINS_TXT_REGEX.search(scripts_text)
    subdomain_match = SUBDOMAIN_REGEX.search(scripts_text)
    subdomain = subdomain_match.group(1) if subdomain_match else "stream"

    stream_paths = []
    for sp, sub_arg in STREAM_PATH_REGEX.findall(scripts_text):
        sub_use = (sub_arg or subdomain or "admin").strip()
        stream_paths.append((sp, sub_use))

    if domains_txt_match and stream_paths:
        domains_txt_url = urljoin(r.url or page_url, domains_txt_match.group(1))
        domains = fetch_domains(domains_txt_url, r.url or page_url)
        for sp, sub_use in stream_paths:
            candidates.update(build_stream_urls(sub_use, domains, sp))

    return list(candidates)


# ---------------------------------------------------------------------------
# Layer 2B – Playwright network, switcher & frame interception
# ---------------------------------------------------------------------------

def click_stream_switchers(page_obj):
    selectors = [
        "button:has-text('Stream')",
        "[onclick*='playIframePlayer']",
        "[onclick*='switchStream']",
        "[data-stream]",
    ]
    for sel in selectors:
        try:
            loc = page_obj.locator(sel)
            count = min(loc.count(), 6)
            for i in range(count):
                try:
                    loc.nth(i).click(timeout=1200)
                    page_obj.wait_for_timeout(1000)
                except Exception:
                    continue
        except Exception:
            continue


def extract_streams_playwright_domains(page_obj, page_url):
    captured_urls = set()
    browser_ok_urls = set()
    captured_domains = []
    captured_keys = {}
    captured_meta = {"subdomain": None, "stream_paths": []}

    def on_request(request):
        u = request.url
        if ".m3u8" in u.lower() or ".mpd" in u.lower():
            captured_urls.update(MANIFEST_REGEX.findall(u))

    def on_response(response):
        u = response.url
        low = u.lower()
        if re.search(r"domains[^/]*\.txt", u, re.I):
            try:
                lines = [l.strip() for l in response.text().splitlines() if l.strip()]
                for d in lines:
                    if d not in captured_domains:
                        captured_domains.append(d)
            except Exception:
                pass

        if ".m3u8" in low or ".mpd" in low:
            captured_urls.update(MANIFEST_REGEX.findall(u))
            if response.status in (200, 206):
                try:
                    body = response.text()
                    if looks_like_manifest(body, u):
                        browser_ok_urls.add(u)
                except Exception:
                    pass

        ctype = (response.headers.get("content-type") or "").lower()
        if any(ct in ctype for ct in ("text/html", "javascript", "json", "mpegurl", "dash+xml")):
            try:
                body = decode_embedded(response.text())
                captured_urls.update(MANIFEST_REGEX.findall(body))
                captured_keys.update(extract_clearkeys(body))
                sd = SUBDOMAIN_REGEX.search(body)
                if sd and not captured_meta["subdomain"]:
                    captured_meta["subdomain"] = sd.group(1)
                for sp, sub_arg in STREAM_PATH_REGEX.findall(body):
                    entry = (sp, (sub_arg or "").strip())
                    if entry not in captured_meta["stream_paths"]:
                        captured_meta["stream_paths"].append(entry)
            except Exception:
                pass

    page_obj.on("request", on_request)
    page_obj.on("response", on_response)

    log.info(f"    [playwright] {page_url}")
    try:
        page_obj.goto(page_url, wait_until="domcontentloaded", timeout=25000)
    except PWTimeout:
        log.warning(f"    Timeout: {page_url}")
    except Exception as e:
        log.warning(f"    Nav error: {e}")

    try:
        page_obj.wait_for_load_state("networkidle", timeout=10000)
    except PWTimeout:
        pass
    time.sleep(2)

    click_stream_switchers(page_obj)

    try:
        page_source = decode_embedded(page_obj.content())
        captured_urls.update(MANIFEST_REGEX.findall(page_source))
        captured_keys.update(extract_clearkeys(page_source))
        sd = SUBDOMAIN_REGEX.search(page_source)
        if sd and not captured_meta["subdomain"]:
            captured_meta["subdomain"] = sd.group(1)
        for sp, sub_arg in STREAM_PATH_REGEX.findall(page_source):
            entry = (sp, (sub_arg or "").strip())
            if entry not in captured_meta["stream_paths"]:
                captured_meta["stream_paths"].append(entry)
    except Exception:
        pass

    def scan_frames(frames):
        for frame in frames:
            try:
                f_html = decode_embedded(frame.content())
                captured_urls.update(MANIFEST_REGEX.findall(f_html))
                captured_keys.update(extract_clearkeys(f_html))
            except Exception:
                pass
            scan_frames(frame.child_frames)

    scan_frames(page_obj.main_frame.child_frames)

    try:
        page_obj.remove_listener("request", on_request)
        page_obj.remove_listener("response", on_response)
    except Exception:
        pass

    synthetic = []
    if captured_domains and captured_meta["stream_paths"]:
        for sp, sub_arg in captured_meta["stream_paths"]:
            sub_use = sub_arg or captured_meta["subdomain"] or "admin"
            synthetic.extend(build_stream_urls(sub_use, captured_domains, sp))

    return list(captured_urls | set(synthetic)), browser_ok_urls, captured_keys


# ---------------------------------------------------------------------------
# Main
# ---------------------------------------------------------------------------

def main():
    sidecar_keys = load_sidecar_keys(KEYS_SIDECAR)
    all_events = []
    missing_categories = []

    if USE_REQUESTS:
        for cat_path, cat_label in CATEGORIES:
            evs = scrape_category_page(cat_path, cat_label)
            if evs:
                all_events.extend(evs)
            else:
                missing_categories.append((cat_path, cat_label))
    else:
        missing_categories = list(CATEGORIES)

    block_re = re.compile(
        r"(doubleclick\.net|googlesyndication|google-analytics|googletagmanager|facebook\.net|adservice|amazon-adsystem|outbrain|taboola|\.(?:png|jpe?g|gif|svg|webp|woff2?|ttf))",
        re.IGNORECASE,
    )

    stream_cache = {}
    keys_cache = {}

    with sync_playwright() as pw:
        browser = pw.chromium.launch(
            headless=True,
            args=[
                "--no-sandbox",
                "--disable-dev-shm-usage",
                "--disable-blink-features=AutomationControlled",
            ],
        )
        context = browser.new_context(
            user_agent=UA,
            viewport={"width": 1280, "height": 720},
            ignore_https_errors=True,
        )
        context.add_init_script("Object.defineProperty(navigator, 'webdriver', {get: () => undefined});")
        context.route(
            "**/*",
            lambda route: route.abort() if block_re.search(route.request.url) else route.continue_(),
        )
        page = context.new_page()

        if missing_categories:
            pw_cats = scrape_categories_playwright(page, missing_categories)
            for cat_path, _cat_label in missing_categories:
                all_events.extend(pw_cats.get(cat_path, []))

        log.info(f"\nTotal events: {len(all_events)}")

        if not all_events:
            browser.close()
            if os.path.exists(OUTPUT_M3U) and os.path.getsize(OUTPUT_M3U) > 32:
                log.warning(f"0 events fetched; keeping existing {OUTPUT_M3U}")
                return

        pw_cookies = {}

        for event in all_events:
            url = event["stream_url"]
            if url in stream_cache:
                event["streams"] = stream_cache[url]
                event["keys_map"] = keys_cache.get(url, {})
                continue

            log.info(f"\n  ▶ {event['title']} ({'LIVE' if event['is_live'] else 'UPCOMING'})")
            raw = set(extract_streams_static(url)) if USE_REQUESTS else set()
            pw_urls, pw_ok, pw_keys = extract_streams_playwright_domains(page, url)
            raw.update(pw_urls)

            for c in context.cookies():
                if c.get("name") and c.get("value"):
                    pw_cookies[c["name"]] = c["value"]

            if event["is_live"]:
                verified = verify_urls_parallel(raw, browser_ok_urls=pw_ok, cookies=pw_cookies, referer=url)
                log.info(f"    Live verified: {len(verified)}/{len(raw)}")
            else:
                verified = sorted(raw)

            stream_cache[url] = verified
            keys_cache[url] = pw_keys
            event["streams"] = verified
            event["keys_map"] = pw_keys

        browser.close()

    final_events = [ev for ev in all_events if not (ev["is_live"] and not ev["streams"])]

    playlist_lines = [f'#EXTM3U x-tvg-url="{EPG_URL}"']
    seen_streams = set()
    title_counter = {}

    for event in final_events:
        tag = "[LIVE]" if event["is_live"] else "[UPCOMING]"
        if not event["streams"]:
            safe_title = f"{tag} {event['start_time']} - {event['title']}"
            playlist_lines.append(
                f'#EXTINF:-1 tvg-id="{event["epg_id"]}" '
                f'group-title="{event["group"]}" live="false",{safe_title}'
            )
            playlist_lines.append(event["stream_url"])
            continue

        for link in event["streams"]:
            if link in seen_streams:
                continue
            base_title = f"{tag} {event['start_time']} - {event['title']}"
            title_counter[base_title] = title_counter.get(base_title, 0) + 1
            count = title_counter[base_title]
            display = base_title if count == 1 else f"{base_title} (Mirror {count - 1})"
            live_attr = "true" if event["is_live"] else "false"

            playlist_lines.append(
                f'#EXTINF:-1 tvg-id="{event["epg_id"]}" '
                f'group-title="{event["group"]}" live="{live_attr}",{display}'
            )

            hdrs = stream_headers_for(link, referer=event["stream_url"])
            playlist_lines.append(f"#EXTVLCOPT:http-user-agent={hdrs['User-Agent']}")
            playlist_lines.append(f"#EXTVLCOPT:http-referer={hdrs['Referer']}")
            playlist_lines.append(f"#EXTVLCOPT:http-origin={hdrs['Origin']}")

            keys = lookup_sidecar_keys(link, sidecar_keys) or event.get("keys_map") or {}
            if ".mpd" in link.lower() and keys:
                for kid, key in keys.items():
                    playlist_lines.append("#KODIPROP:inputstream.adaptive.license_type=clearkey")
                    playlist_lines.append(f"#KODIPROP:inputstream.adaptive.license_key={kid}:{key}")

            playlist_lines.append(link)
            seen_streams.add(link)

    atomic_write(OUTPUT_M3U, "\n".join(playlist_lines) + "\n")

    now = datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
    json_output = [
        {
            "category":    ev["category"],
            "title":       ev["title"],
            "start_time":  ev["start_time"],
            "is_live":     ev["is_live"],
            "stream_page": ev["stream_url"],
            "group":       ev["group"],
            "epg_id":      ev["epg_id"],
            "streams":     ev["streams"],
            "scraped_at":  now,
        }
        for ev in final_events
    ]
    atomic_write(OUTPUT_JSON, json.dumps(json_output, indent=2, ensure_ascii=False))

    live_working = sum(1 for e in final_events if e["is_live"] and e["streams"])
    upcoming_kept = sum(1 for e in final_events if not e["is_live"])
    log.info(
        f"Saved {OUTPUT_M3U} ({len(seen_streams)} verified streams) and {OUTPUT_JSON} "
        f"(live working: {live_working}, upcoming kept: {upcoming_kept})"
    )


if __name__ == "__main__":
    main()
