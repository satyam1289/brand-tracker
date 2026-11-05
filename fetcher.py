import feedparser
import requests
import urllib.parse
import warnings
warnings.filterwarnings("ignore", category=SyntaxWarning)
from datetime import datetime, timezone, timedelta
from email.utils import parsedate_to_datetime
from database import get_all_companies, add_article, update_company_status, init_db
import logging
from concurrent.futures import ThreadPoolExecutor
from googlenewsdecoder import gnewsdecoder
import time

# Setup basic logging
logging.basicConfig(level=logging.INFO)
logger = logging.getLogger(__name__)

# Base URL for Global and India regions
BASE_RSS_URL = "https://news.google.com/rss/search?q={query}+when:1d{suffix}"

import re
import html as _html

# Crisis-tracked keywords that need strict relevance.
# key     -> tracked keyword (lowercase)
# queries -> exact-phrase Google News queries, each fetched separately
#            (Google's OR across quoted phrases silently returns 0 results in some editions)
# must    -> regexes; headline/summary - or, failing that, the article body - must match one
# extra_editions -> regional-language editions searched when region is India or Both
#            (Hindi media carries Goldi Solar stories that never appear in the English feeds)
_HI = "&hl=hi&gl=IN&ceid=IN:hi"
_GU = "&hl=gu&gl=IN&ceid=IN:gu"
# Full "Goldi Solar" only: bare "Goldi"/"गोल्डी" mostly matches unrelated people (e.g. gangster Goldy Brar)
_GOLDI_MUST = [r"goldi\s*solar", r"गोल्डी\s*सोल(ा)?र", r"ગોલ્ડી\s*સોલ(ા)?ર"]
_DHRUV_MUST = [r"dhruv\s+dholaki?ya", r"ध्रुव\s*ढोलकिया", r"ધ્રુવ\s*ધોળકિયા"]
STRICT_KEYWORDS = {
    "goldi solar": {
        "queries": ['"Goldi Solar"', '"GoldiSolar"'],
        "must": _GOLDI_MUST,
        "extra_editions": [
            ("India-Hindi", _HI, '"गोल्डी सोलर"'),
            ("India-Hindi", _HI, '"Goldi Solar"'),
            ("India-Gujarati", _GU, '"ગોલ્ડી સોલાર"'),
            ("India-Gujarati", _GU, '"ગોલ્ડી સોલર"'),
            ("India-Gujarati", _GU, '"Goldi Solar"'),
        ],
    },
    "mahesh ramanujam": {
        "queries": ['"Mahesh Ramanujam"'],
        "must": [r"mahesh\s+ramanujam"],
    },
    "ishver dholakiya": {
        "queries": ['"Ishver Dholakiya"', '"Ishver Dholakia"', '"Ishwar Dholakiya"'],
        "must": [r"(ishver|ishwar)\s+dholaki?ya", r"ईश्वर\s*ढोलकिया", r"ઈશ્વર\s*ધોળકિયા"],
    },
    "dhruv dholakiya": {
        "queries": ['"Dhruv Dholakiya"'],
        "must": _DHRUV_MUST,
    },
    "dhruv dholakia": {
        "queries": ['"Dhruv Dholakia"'],
        "must": _DHRUV_MUST,
    },
}


def _strip_html(text: str) -> str:
    return _html.unescape(re.sub(r"<[^>]+>", " ", text or ""))


def is_relevant_for_keyword(company_name: str, title: str, summary: str) -> bool:
    """Return False when a strict keyword is not mentioned in the headline/summary."""
    rule = STRICT_KEYWORDS.get(company_name.strip().lower())
    if not rule:
        return True
    text = (title + " " + _strip_html(summary)).lower()
    return any(re.search(p, text) for p in rule["must"])


def article_body_mentions_keyword(company_name: str, url: str, session, headers) -> bool:
    """For stories whose headline doesn't name the keyword (e.g. 'PSU ordered to pay solar
    manufacturer'), open the article and confirm the keyword is in the body.
    If the page can't be read (paywall/blocked), keep the story - the exact-phrase
    Google query already matched it, and missing a crisis story is worse than one extra row."""
    rule = STRICT_KEYWORDS.get(company_name.strip().lower())
    if not rule:
        return True
    try:
        resp = session.get(url, headers=headers, timeout=10)
        if resp.status_code != 200 or not resp.text:
            return True
        body = resp.text.lower()
        return any(re.search(p, body) for p in rule["must"])
    except Exception:
        return True

def is_within_24_hours(published_at: str) -> bool:
    if published_at == 'Unknown Date':
        return False
    try:
        pub_dt = parsedate_to_datetime(published_at)
        now = datetime.now(timezone.utc)
        return (now - pub_dt) <= timedelta(hours=24)
    except Exception:
        return False

def fetch_rss_for_company(company_name: str, company_id: int, region: str = 'Global', sync_time=None, user_email: str = ''):
    regions_to_fetch = []
    if region == 'Both':
        regions_to_fetch = ['Global', 'India']
    else:
        regions_to_fetch = [region]
        
    all_new_articles = []
    
    headers = {
        'User-Agent': 'Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/116.0.0.0 Safari/537.36'
    }

    session = requests.Session()
    adapter = requests.adapters.HTTPAdapter(pool_connections=10, pool_maxsize=20)
    session.mount("https://", adapter)
    session.mount("http://", adapter)

    def process_entry(args):
        entry, current_region = args if isinstance(args, tuple) else (args, 'Global')
        title = getattr(entry, 'title', 'No Title')
        link = getattr(entry, 'link', '')
        published_at = getattr(entry, 'published', 'Unknown Date')
        source = getattr(entry, 'source', {}).get('title', 'Google News')
        summary = getattr(entry, 'summary', '')
        
        # 0. Strict relevance for crisis-tracked keywords (e.g. Goldi Solar and its leadership):
        #    headline match is enough; otherwise the article body is checked after URL decoding.
        headline_relevant = is_relevant_for_keyword(company_name, title, summary)

        # 1. Enforce strict keyword relevance in the headline (title) only for I/O Connect queries
        comp_lower = company_name.lower()
        if "i/o" in comp_lower or "io" in comp_lower or "connect" in comp_lower:

            import re
            title_lower = title.lower()
            
            # 1. Check for any valid multi-word representation of the Google I/O or I/O Connect event in the headline
            has_event_phrase = (
                "google i/o" in title_lower or
                "google io" in title_lower or
                
                "google i o" in title_lower or
                "i/o connect" in title_lower or
                "io connect" in title_lower or
                
                "io-connect" in title_lower or
               
                "google connect" in title_lower or
                "google connected" in title_lower
            )
            
            # 2. Check for standalone 'i/o' in the headline (ignoring .io domains)
            has_standalone_io = re.search(r'(?<!\.)\bi/o\b', title_lower) is not None
            
            # 3. If it is a standalone i/o in the headline, confirm it is related to the Google event
            # by checking the combined title + summary for Google-event-related terms.
            is_confirmed_io_event = False
            if has_standalone_io:
                context_text = title_lower + " " + summary.lower()
                
                # Avoid false positives from disk I/O, medical I/O, or finance I/O
                exclusions = [
                    "disk", "drive", "read/write", "throughput", "latency", "ssd", "storage",
                    "controller", "multiplexing", "memory", "cpu", "ports", "virtualization",
                    "mortgage", "interest only", "finance", "intraosseous", "pressure",
                    "infusion", "clinical", "socket.io", "itch.io", "drizzle.io"
                ]
                has_exclusion = any(word in context_text for word in exclusions)
                
                if not has_exclusion:
                    # Strictly require Google context keywords for verification
                    has_google_context = (
                        "google" in context_text or
                        "android" in context_text or
                        "developer" in context_text or
                        "keynote" in context_text or
                        "gemini" in context_text or
                        "pixel" in context_text or
                        "sundar pichai" in context_text or
                        "firebase" in context_text or
                        "flutter" in context_text
                    )
                    if has_google_context:
                        is_confirmed_io_event = True

            
            # Match if we have the multi-word phrase OR a verified standalone IO event mention
            if not (has_event_phrase or is_confirmed_io_event):
                logger.info(f"Skipping irrelevant headline (no event context match): {title}")
                return None




        
        # 2. Resolve redirect if it's a Google News link to get the original URL
        final_url = link
        if link and "news.google.com" in link:
            try:
                decoded = gnewsdecoder(link)
                if decoded.get("status"):
                    final_url = decoded["decoded_url"]
                    logger.debug(f"Decoded Google News URL → {final_url}")
                else:
                    logger.warning(f"gnewsdecoder failed: {decoded.get('message')}")
            except Exception as e:
                logger.error(f"Error using gnewsdecoder: {e}")

        if not headline_relevant and final_url and "news.google.com" not in final_url:
            if not article_body_mentions_keyword(company_name, final_url, session, headers):
                logger.info(f"Skipping irrelevant story for '{company_name}': {title}")
                return None

        # 2. Add to Google Sheets database (with region column)
        if final_url:
            is_new = add_article(
                company_id=company_id,
                title=title,
                link=final_url,
                published_at=published_at,
                source=source,
                user_email=user_email,
                company_name=company_name,
                region=current_region
            )
            if is_new:
                logger.info(f"New article found & saved ({current_region}): {title}")
                return {
                    'title': title, 
                    'link': final_url, 
                    'published_at': published_at,
                    'source': source, 
                    'company_name': company_name,
                    'region': current_region
                }
        return None

    strict_rule = STRICT_KEYWORDS.get(company_name.strip().lower())
    feeds = []  # (region_label, url_suffix, query)
    for r in regions_to_fetch:
        query_term = company_name
        comp_clean = company_name.lower().replace(" ", "").replace("-", "")
        if "oister" in comp_clean:
            query_term = 'Oister Global OR OisterGlobal OR Oister'
        suffix = "&gl=IN&ceid=IN:en" if r == 'India' else ""
        if strict_rule:
            feeds.extend((r, suffix, q) for q in strict_rule["queries"])
        else:
            feeds.append((r, suffix, query_term))
    if strict_rule and 'India' in regions_to_fetch:
        feeds.extend(strict_rule.get("extra_editions", []))

    for r, suffix, query_term in feeds:
        encoded_query = urllib.parse.quote(query_term)
        rss_url = BASE_RSS_URL.format(query=encoded_query, suffix=suffix)
        
        try:
            response = requests.get(rss_url, headers=headers, timeout=10)
            response.raise_for_status()
            feed = feedparser.parse(response.content)
            
            entries_to_process = [(e, r) for e in feed.entries if is_within_24_hours(getattr(e, 'published', 'Unknown Date'))]
            
            # Process in parallel (10 workers for fast link decoding & storage)
            with ThreadPoolExecutor(max_workers=10) as executor:
                results = list(executor.map(process_entry, entries_to_process))
                
            for art in results:
                if art:
                    all_new_articles.append(art)

        except Exception as e:
            print(f"Error fetching {r} RSS for {company_name}: {e}")

    session.close()

    ref_time = sync_time if sync_time else datetime.now(timezone.utc)
    ist_now = ref_time + timedelta(hours=5, minutes=30)
    now_str = ist_now.strftime("%H:%M:%S")
    status_msg = f"[{now_str}] Checked {region}: "
    if all_new_articles:
        status_msg += f"Found {len(all_new_articles)} new items"
    else:
        status_msg += "No new items found"
    
    update_company_status(company_id, status_msg)
    return all_new_articles

def fetch_all_companies():
    from database import is_paused
    if is_paused():
        logger.info("Scraper is paused. Skipping fetch_all_companies.")
        return []
        
    companies = get_all_companies()
    all_new_articles = []
    
    session_start_utc = datetime.now(timezone.utc)
    from database import set_last_fetch_time
    set_last_fetch_time(session_start_utc.isoformat())

    def fetch_comp(comp):
        if "paused" in comp.get("last_status", "").lower():
            logger.info(f"Company '{comp['name']}' is paused. Skipping.")
            return []
        return fetch_rss_for_company(comp['name'], comp['id'], comp.get('region', 'Global'), sync_time=session_start_utc, user_email=comp.get('user_email', ''))

    with ThreadPoolExecutor(max_workers=2) as executor:
        results = list(executor.map(fetch_comp, companies))
        
    for res in results:
        all_new_articles.extend(res)
        
    return all_new_articles

if __name__ == "__main__":
    init_db()
    
    comp_added = add_company("Boston Consulting Group")
    new_docs = fetch_all_companies()
    print(f"Fetched {len(new_docs)} new articles.")
