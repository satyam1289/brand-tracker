import feedparser
import requests
import urllib.parse
import warnings
warnings.filterwarnings("ignore", category=SyntaxWarning)
from datetime import datetime, timezone, timedelta
from email.utils import parsedate_to_datetime
from database import get_all_companies, add_article, update_company_status, init_db, title_already_saved
import threading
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
# Topic keywords also accept a bare "Goldi" when the plant's context (solar / Surat / Navsari / Pipodara) is nearby
_GOLDI_TOPIC = _GOLDI_MUST + [
    r"\bgoldi\b[\s\S]{0,300}?\b(solar|surat|navsari|pipodara)\b",
    r"\b(solar|surat|navsari|pipodara)\b[\s\S]{0,300}?\bgoldi\b",
]
_DHRUV_MUST = [r"dhruv\s+dholaki?ya", r"ध्रुव\s*ढोलकिया", r"ધ્રુવ\s*ધોળકિયા"]
_ISHVER_MUST = [r"(ishver|ishwar)(bhai)?\s+dholaki?ya", r"[ईइ]श्वर(भाई)?\s*ढोलकिया", r"[ઈઇ]શ્વર(ભાઈ)?\s*ધોળકિયા"]

# Topic word groups (English / Hindi / Gujarati)
_LAYOFF = [r"\blay\s*-?offs?\b", r"\blay(s|ing)?\s+off\b", r"\blaid\s+off\b",
           r"\b(cuts?|cutting|slash(es|ing)?|axes|axing)\s+(\d+\s+)?(jobs|staff|workers|employees)\b", r"\bretrench", r"\bjob\s+(cuts?|loss(es)?)\b", r"\bsacked\b",
           r"\bfired\b", r"\bterminat(ed|ion|es)\b", r"\bdownsiz", r"\bpink\s+slips?\b",
           r"छंटनी", r"छँटनी", r"नौकरी\s*से\s*निकाल", r"बर्खास्त", r"છટણી", r"છૂટા\s*કર", r"બરતરફ", r"નોકરીમાંથી"]
_EMPLOYEE = [r"\bemployees?\b", r"\bstaff\b", r"\bworkers?\b", r"\bworkforce\b", r"\blabou?r(ers)?\b",
             r"कर्मचारी", r"मजदूर", r"श्रमिक", r"कामगार", r"કર્મચારી", r"કામદાર", r"મજૂર", r"શ્રમિક"]
_CRISIS = [r"\bcrisis\b", r"\bprotest", r"\bstrike\b", r"\bagitation\b", r"\bunpaid\b", r"\bsalar(y|ies)\b",
           r"\bwages?\b", r"\bdues\b", r"\bdharna\b", r"\bgherao\b",
           r"विरोध", r"हड़ताल", r"प्रदर्शन", r"वेतन", r"आंदोलन", r"વિરોધ", r"હડતાળ", r"પગાર", r"આંદોલન", r"દેખાવ"] + _LAYOFF
_CONTROVERSY = [r"\bcontrovers", r"\ballegation", r"\balleged", r"\baccus", r"\bprobe\b", r"\binvestigat",
                r"\braids?\b", r"\bfraud\b", r"\bscam\b", r"\bdispute\b", r"\blawsuit\b", r"\bcourt\b",
                r"\bfir\b", r"\bcomplaint\b", r"\bpenalt", r"\bshow[\s-]cause\b", r"\bbacklash\b", r"\bprotest",
                r"विवाद", r"आरोप", r"जांच", r"छापा", r"शिकायत", r"વિવાદ", r"આક્ષેપ", r"આરોપ", r"તપાસ", r"દરોડા", r"ફરિયાદ"]
_GUJARAT = [r"\bgujarat\b", r"\bsurat\b", r"\bahmedabad\b", r"\bvadodara\b", r"\brajkot\b", r"\bgandhinagar\b",
            r"\bbharuch\b", r"\bkutch\b", r"\bmundra\b", r"\bnavsari\b", r"गुजरात", r"सूरत", r"नवसारी", r"ગુજરાત", r"સુરત", r"નવસારી"]
_SOLAR = [r"\bsolar\b", r"\bphotovoltaic\b", r"\bpv\s+modules?\b", r"सोलर", r"सौर", r"સોલાર", r"સોલર", r"સૌર"]
_SURAT = [r"\bsurat\b", r"सूरत", r"સુરત"]
_CONTRACT = [r"\bcontract(ual)?\b", r"\boutsourc", r"\btemporary\b", r"\bcasual\b",
             r"ठेका", r"ठेके", r"संविदा", r"કોન્ટ્રાક્ટ", r"કરાર"]

# must_all -> list of groups; the text must match at least one pattern from EVERY group.
# keep_unreadable -> keep a story whose page can't be read (default True: the query itself
#                    named Goldi; False for the industry keywords, which would otherwise let noise in).
# regions -> restrict the English queries to these editions (default: the keyword's own region)
# Goldi topic keywords reuse the Goldi Solar regional feeds; the per-run RSS cache fetches them once.
_GOLDI_EDITIONS = [
    ("India-Hindi", _HI, '"गोल्डी सोलर"'),
    ("India-Hindi", _HI, '"Goldi Solar"'),
    ("India-Gujarati", _GU, '"ગોલ્ડી સોલાર"'),
    ("India-Gujarati", _GU, '"ગોલ્ડી સોલર"'),
    ("India-Gujarati", _GU, '"Goldi Solar"'),
]
STRICT_KEYWORDS = {
    "goldi solar": {
        "queries": ['"Goldi Solar"', '"GoldiSolar"'],
        "must": _GOLDI_MUST,
        "extra_editions": _GOLDI_EDITIONS,
    },
    "mahesh ramanujam": {
        "queries": ['"Mahesh Ramanujam"'],
        "must": [r"mahesh\s+ramanujam"],
    },
    "ishver dholakiya": {
        "queries": ['"Ishver Dholakiya"', '"Ishver Dholakia"', '"Ishwar Dholakiya"'],
        "must": _ISHVER_MUST,
        "extra_editions": [
            ("India-Hindi", _HI, '"ईश्वर ढोलकिया"'),
            ("India-Gujarati", _GU, '"ઈશ્વર ધોળકિયા"'),
            ("India-Gujarati", _GU, '"ઈશ્વરભાઈ ધોળકિયા"'),
        ],
    },
    "dhruv dholakiya": {
        "queries": ['"Dhruv Dholakiya"'],
        "must": _DHRUV_MUST,
        "extra_editions": [
            ("India-Hindi", _HI, '"ध्रुव ढोलकिया"'),
            ("India-Gujarati", _GU, '"ધ્રુવ ધોળકિયા"'),
        ],
    },
    "dhruv dholakia": {
        "queries": ['"Dhruv Dholakia"'],
        "must": _DHRUV_MUST,
    },
    "goldi + employees": {
        "queries": ['"Goldi Solar" employees', 'Goldi workers Navsari OR Surat'],
        "regions": ["India"],
        "must_all": [_GOLDI_TOPIC, _EMPLOYEE],
        "extra_editions": _GOLDI_EDITIONS,
    },
    "goldi solar + layoff": {
        "queries": ['"Goldi Solar" layoff', '"Goldi Solar" "laid off"'],
        "regions": ["India"],
        "must_all": [_GOLDI_TOPIC, _LAYOFF],
        "extra_editions": _GOLDI_EDITIONS,
    },
    "goldi solar + employee crisis": {
        "queries": ['"Goldi Solar" protest', '"Goldi Solar" salary'],
        "regions": ["India"],
        "must_all": [_GOLDI_TOPIC, _EMPLOYEE + _CRISIS],
        "extra_editions": _GOLDI_EDITIONS,
    },
    "goldi solar controversy": {
        "queries": ['"Goldi Solar" controversy', '"Goldi Solar" allegations'],
        "regions": ["India"],
        "must_all": [_GOLDI_TOPIC, _CONTROVERSY],
        "extra_editions": _GOLDI_EDITIONS,
    },
    "gujarat + solar industry + layoff": {
        "queries": ['Gujarat solar layoffs', 'Gujarat solar workers "laid off"'],
        "must_all": [_GUJARAT, _SOLAR, _LAYOFF],
        "keep_unreadable": False,
        "extra_editions": [
            ("India-Hindi", _HI, 'गुजरात सोलर छंटनी'),
            ("India-Gujarati", _GU, 'સોલાર કંપની છટણી'),
        ],
    },
    "surat + contract worker layoff": {
        "queries": ['Surat "contract workers" layoff', 'Surat contract workers "laid off"'],
        "must_all": [_SURAT, _CONTRACT, _EMPLOYEE, _LAYOFF],
        "keep_unreadable": False,
        "extra_editions": [
            ("India-Hindi", _HI, 'सूरत ठेका मजदूर छंटनी'),
            ("India-Gujarati", _GU, 'સુરત કોન્ટ્રાક્ટ કામદાર છટણી'),
        ],
    },
}


# Load control for strict keywords, so the extra Goldi feeds don't get the server
# rate-limited by Google (which would slow every user's fetches):
#  - RSS responses are cached for a few minutes: keywords sharing a feed fetch it once per run
#  - stories already rejected for a keyword are not decoded / re-read again for a day
_RSS_CACHE_TTL = 240
_rss_cache = {}
_rss_lock = threading.Lock()
_rejected = {}  # (keyword, google link) -> time rejected
_REJECT_TTL = 26 * 3600


def _get_rss(url: str, headers: dict, cache: bool):
    if cache:
        with _rss_lock:
            hit = _rss_cache.get(url)
            if hit and time.time() - hit[0] < _RSS_CACHE_TTL:
                return hit[1]
    response = requests.get(url, headers=headers, timeout=10)
    response.raise_for_status()
    if cache:
        with _rss_lock:
            _rss_cache[url] = (time.time(), response.content)
    return response.content


# Google rate-limits link decoding (429 "Too Many Requests"). Space the calls out, and when
# Google starts refusing, stop decoding for a while instead of hammering it (which extends
# the block). Stories that couldn't be checked are not marked rejected, so the next run
# retries them - nothing is lost, it just arrives a little later.
_DECODE_GAP = 1.5
_DECODE_COOLDOWN = 600
_decode_lock = threading.Lock()
_decode_state = {'last': 0.0, 'blocked_until': 0.0}


def _decode_google_link(link: str):
    """Original article URL for a Google News link, or None if it can't be decoded now."""
    if time.time() < _decode_state['blocked_until']:
        return None
    with _decode_lock:
        wait = _DECODE_GAP - (time.time() - _decode_state['last'])
        if wait > 0:
            time.sleep(wait)
        _decode_state['last'] = time.time()
    try:
        decoded = gnewsdecoder(link)
    except Exception as e:
        logger.error(f"Error using gnewsdecoder: {e}")
        return None
    if decoded.get("status"):
        return decoded["decoded_url"]
    msg = str(decoded.get("message", ""))
    if "429" in msg:
        _decode_state['blocked_until'] = time.time() + _DECODE_COOLDOWN
        logger.warning("Google rate-limited link decoding; pausing decoding for 10 minutes")
    else:
        logger.warning(f"gnewsdecoder failed: {msg}")
    return None


def _was_rejected(keyword: str, link: str) -> bool:
    t = _rejected.get((keyword, link))
    return bool(t and time.time() - t < _REJECT_TTL)


def _mark_rejected(keyword: str, link: str):
    now = time.time()
    if len(_rejected) > 5000:
        for k in [k for k, t in _rejected.items() if now - t >= _REJECT_TTL]:
            _rejected.pop(k, None)
    _rejected[(keyword, link)] = now


def _strip_html(text: str) -> str:
    return _html.unescape(re.sub(r"<[^>]+>", " ", text or ""))


def _rule_matches(rule: dict, text: str) -> bool:
    if "must_all" in rule:
        return all(any(re.search(p, text) for p in group) for group in rule["must_all"])
    return any(re.search(p, text) for p in rule["must"])


# "Also read: <other headline>" links embedded in unrelated stories (seen on Sandesh, Hindi sites)
_ALSO_READ = re.compile(r"(also\s+read|read\s+also|read\s+more|also\s+see|यह\s+भी\s+पढ़ें|ये\s+भी\s+पढ़ें|इसे\s+भी\s+पढ़ें|"
                        r"આ\s+પણ\s+વાંચો|વધુ\s+વાંચો)\s*[:\-–|]?[^।\n]{0,250}")  # linked headlines contain ? and :


def _page_text(html_text: str) -> str:
    """Visible article text only: scripts, styles, tags and 'Also read' links to other
    stories would otherwise produce false keyword hits."""
    html_text = re.sub(r"(?is)<(script|style|noscript|nav|header|footer|aside)[^>]*>.*?</\1>", " ", html_text)
    text = re.sub(r"\s+", " ", _strip_html(html_text)).lower()
    return _ALSO_READ.sub(" ", text)


def keep_unreadable(company_name: str) -> bool:
    rule = STRICT_KEYWORDS.get(company_name.strip().lower())
    return True if not rule else rule.get("keep_unreadable", True)


def is_relevant_for_keyword(company_name: str, title: str, summary: str) -> bool:
    """Return False when a strict keyword is not mentioned in the headline/summary."""
    rule = STRICT_KEYWORDS.get(company_name.strip().lower())
    if not rule:
        return True
    text = (title + " " + _strip_html(summary)).lower()
    return _rule_matches(rule, text)


def article_body_mentions_keyword(company_name: str, url: str, session, headers) -> bool:
    """For stories whose headline doesn't name the keyword (e.g. 'PSU ordered to pay solar
    manufacturer'), open the article and confirm the keyword is in the body.
    If the page can't be read (paywall/blocked), keep the story when the rule allows it -
    the exact-phrase Google query already matched it, and missing a crisis story is worse
    than one extra row."""
    rule = STRICT_KEYWORDS.get(company_name.strip().lower())
    if not rule:
        return True
    unreadable = rule.get("keep_unreadable", True)
    try:
        resp = session.get(url, headers=headers, timeout=10)
        if resp.status_code != 200 or not resp.text:
            return unreadable
        return _rule_matches(rule, _page_text(resp.text))
    except Exception:
        return unreadable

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
        if strict_rule:
            if _was_rejected(company_name, link):
                return None
            # Already in the sheet (e.g. found by "Goldi Solar"): saved once, no need to decode again
            if title_already_saved(user_email, title):
                return None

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
            final_url = _decode_google_link(link) or link

        if not headline_relevant:
            if final_url and "news.google.com" not in final_url:
                if not article_body_mentions_keyword(company_name, final_url, session, headers):
                    logger.info(f"Skipping irrelevant story for '{company_name}': {title}")
                    _mark_rejected(company_name, link)
                    return None
            else:
                # Couldn't decode the Google link and the headline doesn't name the keyword:
                # nothing confirms the story is relevant, so skip it
                logger.info(f"Skipping unverifiable story for '{company_name}': {title}")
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
            if r in strict_rule.get("regions", [r]):
                feeds.extend((r, suffix, q) for q in strict_rule["queries"])
        else:
            feeds.append((r, suffix, query_term))
    if strict_rule and 'India' in regions_to_fetch:
        feeds.extend(strict_rule.get("extra_editions", []))

    for r, suffix, query_term in feeds:
        encoded_query = urllib.parse.quote(query_term)
        rss_url = BASE_RSS_URL.format(query=encoded_query, suffix=suffix)
        
        try:
            feed = feedparser.parse(_get_rss(rss_url, headers, cache=bool(strict_rule)))
            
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
    # Plain keywords (one feed each, e.g. other team members') first, so the heavier
    # multi-feed crisis keywords can never delay or starve them.
    companies.sort(key=lambda c: c['name'].strip().lower() in STRICT_KEYWORDS)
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
