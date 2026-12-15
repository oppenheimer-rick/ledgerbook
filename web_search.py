#!/usr/bin/env python3
"""
Zero-latency, zero-error web search for 61k-context agents.
━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━

Architecture (5-tier sequential fallback, never parallel):
  Tier 1:  ddgs (DuckDuckGo API, 9k+ ⭐)  — works, handles VQD/rate limits
  Tier 2:  DuckDuckGo Lite (direct scrape) — fresh httpx client to avoid rate-limit
  Tier 3:  Wikipedia API                  — never-fail for topical/factual queries
  Tier 4:  DuckDuckGo HTML (direct)       — last-resort fallback
  Tier 5:  SearXNG localhost              — single simple call, no retries

Cache:   LRU with 5-min TTL — repeated queries instant. FAILURES NOT CACHED.
Safety:  Input sanitized, URLs validated, output limited.
Deps:    pip install ddgs beautifulsoup4 httpx
"""

import re
import html
import time
from datetime import datetime
from urllib.parse import urlparse, unquote, quote
from collections import OrderedDict
from html.parser import HTMLParser

# ── Constants ────────────────────────────────────────────────────────────────

DDGS_TIMEOUT = 5.0  # ddgs library timeout (DDG can be slow for news)
LITE_TIMEOUT = 6.0  # DuckDuckGo Lite timeout
WIKI_TIMEOUT = 6.0  # Wikipedia API timeout
# SearXNG runs locally and is the workhorse, so it gets a real budget: a fully
# cold instance was measured at 3.1s, which the old 2.0s cap could never satisfy.
SEARXNG_TIMEOUT = 12.0  # SearXNG timeout (local instance, cold start ~3s)
DDG_HTML_TIMEOUT = 6.0  # DDG HTML scrape timeout (needs 2 requests: homepage VQD + search)
BING_TIMEOUT = 8.0  # Bing HTML timeout (keyless fallback engine)
JINA_TIMEOUT = 12.0  # Jina Reader timeout (JS render + anti-bot proxy)

# ── Persistente DDGS instance (VQD token cached across calls) ─────────────

_DDGS_INSTANCE = None


def _get_ddgs():
    global _DDGS_INSTANCE
    if _DDGS_INSTANCE is None:
        from ddgs import DDGS
        _DDGS_INSTANCE = DDGS(timeout=DDGS_TIMEOUT)
    return _DDGS_INSTANCE


# ── Input Safety ─────────────────────────────────────────────────────────────


def _sanitize_query(query: str) -> str:
    """Sanitize search query: limit length, strip control chars, prevent injection."""
    # Strip non-printable control characters
    cleaned = re.sub(r'[\x00-\x1f\x7f-\x9f]', '', query)
    # Limit to a reasonable length
    cleaned = cleaned.strip()[:200]
    return cleaned


def _validate_url(url: str) -> bool:
    """Validate URL is safe (only http/https, no data: or javascript: URIs)."""
    if not url or not isinstance(url, str):
        return False
    parsed = urlparse(url)
    return parsed.scheme in ('http', 'https') and bool(parsed.netloc)


# ── LRU Cache (zero-latency for repeated queries, NO STOP caching) ──────────


class LRUCache:
    """LRU cache with TTL. Max 32 entries, 5 min TTL. Never caches empty/STOP results."""

    def __init__(self, maxsize: int = 32, ttl: int = 300):
        self._maxsize = maxsize
        self._ttl = ttl
        self._cache: OrderedDict = OrderedDict()
        self._timestamps: dict = {}

    def get(self, key: str):
        if key not in self._cache:
            return None
        if time.monotonic() - self._timestamps.get(key, 0) > self._ttl:
            self._cache.pop(key, None)
            self._timestamps.pop(key, None)
            return None
        self._cache.move_to_end(key)
        return self._cache[key]

    def set(self, key: str, value: str):
        # NEVER cache STOP or ERROR messages — let the agent retry in a new session
        if value.startswith("STOP:") or value.startswith("ERROR:"):
            return
        self._cache[key] = value
        self._timestamps[key] = time.monotonic()
        if len(self._cache) > self._maxsize:
            oldest = next(iter(self._cache))
            self._cache.pop(oldest, None)
            self._timestamps.pop(oldest, None)


_search_cache = LRUCache()
_FETCH_CACHE = LRUCache(maxsize=24, ttl=600)

# Lines that show up on almost every page.  Keeping them out of the model
# context matters more than keeping the page "complete".
_BOILERPLATE_TAGS = (
    "script", "style", "nav", "footer", "header", "aside", "form", "button",
    "iframe", "noscript", "svg", "canvas", "template", "dialog", "select",
    "input", "textarea",
)
_BOILERPLATE_SELECTORS = (
    "[role=navigation]", "[role=banner]", "[role=contentinfo]",
    ".nav", ".navbar", ".menu", ".sidebar", ".site-header", ".site-footer",
    ".cookie", ".cookies", ".cookie-banner", ".advert", ".ads", ".advertisement",
    ".breadcrumb", ".breadcrumbs", ".share", ".social", ".newsletter",
    ".subscribe", ".modal", ".pagination",
)
_BOILERPLATE_TEXT = (
    "skip to content", "sign in", "log in", "subscribe", "newsletter",
    "accept cookies", "cookie policy", "privacy policy", "terms of service",
    "all rights reserved", "advertisement", "share this", "follow us",
    "you signed in", "you signed out", "reload to refresh",
)
_STOPWORDS = {
    "the", "and", "for", "with", "that", "this", "from", "about", "into",
    "your", "you", "are", "was", "were", "have", "has", "how", "what", "why",
    "when", "where", "which", "will", "can", "could", "should", "would",
}


# ── Tier 1: ddgs (DuckDuckGo API — PRIMARY) ────────────────────────────────


def _ddgs_search(query: str, max_results: int) -> list[dict] | None:
    """Primary search via persistent ddgs instance. Proven reliable."""
    try:
        ddgs = _get_ddgs()
        raw = list(ddgs.text(query, max_results=max_results))

        results = []
        for r in raw:
            title = (r.get("title") or "").strip()
            url = (r.get("href") or "").strip()
            body = (r.get("body") or "").strip()
            if title and url and _validate_url(url):
                results.append({"title": title, "url": url, "content": body})
        return results if results else None
    except Exception:
        return None


# ── Tier 2: DuckDuckGo Lite (fresh httpx client per call) ──────────────────


def _extract_url(redirect_url: str) -> str:
    """Extract actual URL from DuckDuckGo's redirect wrapper."""
    if "uddg=" in redirect_url:
        from urllib.parse import parse_qs
        parsed = urlparse(redirect_url.replace("//", "https://", 1) if redirect_url.startswith("//") else redirect_url)
        qs = parse_qs(parsed.query)
        if "uddg" in qs:
            return unquote(qs["uddg"][0])
    return redirect_url


def _lite_search(query: str, max_results: int) -> list[dict] | None:
    """
    DuckDuckGo Lite — fresh httpx client per call to avoid rate-limiting cookies.
    The persistent primp client was getting 202 (challenge page).
    httpx with a fresh UA handle avoids the challenge page.
    """
    import httpx
    from bs4 import BeautifulSoup

    try:
        # Use fresh client per call to avoid accumulated cookies/state
        with httpx.Client(timeout=LITE_TIMEOUT, follow_redirects=True) as client:
            resp = client.get(
                "https://lite.duckduckgo.com/lite/",
                params={"q": query},
                headers={
                    "User-Agent": (
                        "Mozilla/5.0 (Windows NT 10.0; Win64; x64) "
                        "AppleWebKit/537.36 (KHTML, like Gecko) "
                        "Chrome/120.0.0.0 Safari/537.36"
                    ),
                    "Accept": "text/html,application/xhtml+xml",
                    "Accept-Language": "en-US,en;q=0.5",
                },
            )

            # Lite returns 200 or 202 (redirect is OK, page still has links)
            if resp.status_code not in (200, 202):
                return None

            soup = BeautifulSoup(resp.text, "html.parser")
            # Lite uses a table layout, look for all <a> with href containing http
            links = soup.select("a[href*=http]")
            snippets = soup.select("td.snippet, .result-snippet")

            results = []
            for i, a in enumerate(links[:max_results]):
                title = a.get_text(strip=True)
                href = str(a.get("href") or "")
                url = _extract_url(href)
                if not _validate_url(url):
                    continue
                snippet = ""
                if i < len(snippets):
                    snippet = snippets[i].get_text(strip=True)
                if title and url:
                    results.append({"title": title, "url": url, "content": snippet})
            return results if results else None
    except Exception:
        return None


# ── Tier 3: Wikipedia API (never-fail fallback for factual/topical queries) ─


def _wiki_search(query: str, max_results: int) -> list[dict] | None:
    """
    Wikipedia search API. Always returns something for most queries.
    Free, no API key, no rate limits for reasonable usage.
    """
    import httpx

    try:
        resp = httpx.get(
            "https://en.wikipedia.org/w/api.php",
            params={
                "action": "query",
                "list": "search",
                "srsearch": query,
                "format": "json",
                "srlimit": max_results,
                "srprop": "snippet",
            },
            headers={"User-Agent": "HermesAgent/1.0 (agentic-search)"},
            timeout=WIKI_TIMEOUT,
        )
        resp.raise_for_status()
        data = resp.json()
        results = []
        for item in data.get("query", {}).get("search", []):
            title = item.get("title", "").strip()
            snippet = re.sub(r"<[^>]+>", "", item.get("snippet", "")).strip()
            # Construct Wikipedia URL
            url = f"https://en.wikipedia.org/wiki/{quote(title.replace(' ', '_'))}"
            if title and _validate_url(url):
                results.append({"title": title, "url": url, "content": snippet})
        return results if results else None
    except Exception:
        return None


# ── Tier 4: Direct DuckDuckGo HTML scrape (last-resort DDG fallback) ────────


def _ddg_html_search(query: str, max_results: int) -> list[dict] | None:
    """
    Direct DuckDuckGo HTML search. Uses the main duckduckgo.com search page.
    This is the most basic DDG endpoint — harder to block but returns HTML.
    """
    import httpx
    from bs4 import BeautifulSoup

    try:
        # First get a VQD token from the homepage
        with httpx.Client(timeout=DDG_HTML_TIMEOUT, follow_redirects=True) as client:
            home_resp = client.get(
                "https://duckduckgo.com/",
                headers={
                    "User-Agent": (
                        "Mozilla/5.0 (Windows NT 10.0; Win64; x64) "
                        "AppleWebKit/537.36 (KHTML, like Gecko) "
                        "Chrome/120.0.0.0 Safari/537.36"
                    ),
                },
            )

            # Parse VQD token from the page
            vqd_match = re.search(r'vqd=([\w-]+)', home_resp.text)
            vqd = vqd_match.group(1) if vqd_match else ""

            if not vqd:
                # Fall back to the old endpoint — POST with form data
                resp = client.post(
                    "https://html.duckduckgo.com/html/",
                    data={"q": query},
                    headers={"Content-Type": "application/x-www-form-urlencoded"},
                )
            else:
                resp = client.get(
                    "https://duckduckgo.com/",
                    params={"q": query, "vqd": vqd, "ia": "web"},
                )

            soup = BeautifulSoup(resp.text, "html.parser")

            # Try multiple result selectors (different DDG HTML layouts)
            results = []
            for article in soup.select("article, .result, .web-result")[:max_results]:
                link = article.select_one("a[href]")
                if not link:
                    continue
                url = link.get("href", "")
                title = link.get_text(strip=True)
                snippet_el = article.select_one(".snippet, .result-snippet, .content")
                snippet = snippet_el.get_text(strip=True) if snippet_el else ""

                if url and title:
                    url = _extract_url(url)
                    if not _validate_url(url):
                        continue
                    results.append({"title": title, "url": url, "content": snippet})

            return results if results else None
    except Exception:
        return None


# ── Bing HTML (keyless engine, reached when the DDG endpoints are blocked) ──


def _decode_bing_url(href: str) -> str:
    """Bing wraps results as /ck/a?...&u=a1<base64>. Decode to the real target."""
    import base64
    from urllib.parse import parse_qs

    url = html.unescape(href).strip()
    if url.startswith("//"):
        url = "https:" + url
    if "bing.com/ck/a" in url:
        query = parse_qs(urlparse(url).query)
        encoded = (query.get("u") or [""])[0]
        if len(encoded) > 4:
            b64 = encoded[2:].replace("-", "+").replace("_", "/")  # drop "a1" prefix
            b64 += "=" * (-len(b64) % 4)
            try:
                decoded = base64.b64decode(b64).decode("utf-8", "ignore")
                if decoded.startswith(("http://", "https://")):
                    return decoded
            except Exception:
                pass
        return ""  # unparseable redirect — drop rather than return a Bing URL
    return url


def _bing_search(query: str, max_results: int) -> list[dict] | None:
    """Bing HTML results. Keyless, and reachable when DuckDuckGo is not."""
    import httpx

    try:
        with httpx.Client(timeout=BING_TIMEOUT, follow_redirects=True) as client:
            resp = client.get(
                "https://www.bing.com/search",
                params={"q": query, "form": "QBLH", "sp": "-1"},
                headers={
                    "User-Agent": (
                        "Mozilla/5.0 (Windows NT 10.0; Win64; x64) "
                        "AppleWebKit/537.36 (KHTML, like Gecko) "
                        "Chrome/133.0.0.0 Safari/537.36"
                    ),
                    "Accept": "text/html,application/xhtml+xml,application/xml;q=0.9,*/*;q=0.8",
                    "Accept-Language": "en-US,en;q=0.9",
                },
            )
            if resp.status_code != 200:
                return None
            markup = resp.text
            low = markup.lower()
            if ("captcha" in low or "unusual traffic" in low) and "b_algo" not in low:
                return None

            results: list[dict] = []
            seen: set[str] = set()
            for block in re.findall(r'<li class="b_algo"[\s\S]*?</li>', markup):
                link = re.search(
                    r'<h2[^>]*>\s*<a[^>]+href="([^"]+)"[^>]*>([\s\S]*?)</a>', block
                )
                if not link:
                    continue
                url = _decode_bing_url(link.group(1))
                if not url or not _validate_url(url) or url in seen:
                    continue
                if re.match(r"^https?://(www\.)?bing\.com/", url):
                    continue
                seen.add(url)
                title = _clean_text(link.group(2), 140)
                if not title:
                    continue
                snippet_el = (
                    re.search(r'<p class="b_lineclamp[^"]*"[^>]*>([\s\S]*?)</p>', block)
                    or re.search(r'<div class="b_caption"[^>]*>([\s\S]*?)</div>', block)
                )
                snippet = _clean_text(snippet_el.group(1), 300) if snippet_el else ""
                results.append({"title": title, "url": url, "content": snippet})
                if len(results) >= max_results:
                    break
            return results if results else None
    except Exception:
        return None


# ── Tier 5: SearXNG (single call, simple message) ─────────────────────────


def _searxng_search(query: str, max_results: int) -> list[dict] | None:
    """Search local SearXNG. Single call, 2s timeout, no retries. Simple."""
    import httpx

    try:
        with httpx.Client(timeout=SEARXNG_TIMEOUT, follow_redirects=True) as client:
            r = client.get(
                "http://localhost:8081/search",
                params={"q": query, "format": "json", "language": "en-US"},
                headers={"User-Agent": "HermesAgent/1.0"},
            )

            # If JSON fails, try HTML
            if r.status_code in (403, 404, 406):
                r = client.get(
                    "http://localhost:8081/search",
                    params={"q": query, "language": "en-US"},
                )
                r.raise_for_status()
                # Simple HTML parsing — no complex parser
                from html.parser import HTMLParser

                class SimpleParser(HTMLParser):
                    def __init__(self):
                        super().__init__(convert_charrefs=True)
                        self.results = []
                        self._current = None
                        self._capture = None

                    def handle_starttag(self, tag, attrs):
                        attrs = dict(attrs)
                        classes = str(attrs.get("class", "") or "")
                        if tag == "article" and "result" in classes:
                            self._current = {"title": "", "url": "", "content": ""}
                        elif self._current and tag == "h3" and self._current:
                            self._capture = "title"
                            for k, v in attrs:
                                if k == "href" and not self._current["url"]:
                                    self._current["url"] = v
                        elif self._current and tag == "p" and "content" in str(classes or ""):
                            self._capture = "content"

                    def handle_endtag(self, tag):
                        if tag == "article" and self._current:
                            if self._current.get("title") and self._current.get("url"):
                                self.results.append(self._current)
                            self._current = None
                        elif self._capture and tag in ("h3", "p"):
                            self._capture = None

                    def handle_data(self, data):
                        if self._current and self._capture:
                            self._current[self._capture] += data

                parser = SimpleParser()
                parser.feed(r.text)
                parsed = parser.results[:max_results]
                for res in parsed:
                    res["content"] = html.unescape(res.get("content", ""))
                return parsed if parsed else None

            r.raise_for_status()
            data = r.json()
            results = []
            for res in data.get("results", [])[:max_results]:
                url = res.get("url", "")
                title = html.unescape(res.get("title") or "").strip()
                content = html.unescape(res.get("content") or "").strip()
                if url and title and _validate_url(url):
                    results.append({"title": title, "url": url, "content": content})
            return results if results else None
    except Exception:
        return None


def _playwright_search(query: str, max_results: int) -> list[dict] | None:
    """Fallback search using Playwright browser to fetch and render Yahoo Search."""
    try:
        from playwright.sync_api import sync_playwright
    except ImportError:
        return None

    try:
        with sync_playwright() as p:
            browser = p.chromium.launch(headless=True)
            context = browser.new_context(
                user_agent=(
                    "Mozilla/5.0 (Windows NT 10.0; Win64; x64) "
                    "AppleWebKit/537.36 (KHTML, like Gecko) "
                    "Chrome/122.0.0.0 Safari/537.36"
                ),
                viewport={"width": 1280, "height": 800},
                locale="en-US"
            )
            page = context.new_page()
            page.add_init_script("delete Object.getPrototypeOf(navigator).webdriver")
            
            # Speed optimization: block images, fonts, and media
            def block_resources(route):
                if route.request.resource_type in ["image", "font", "media"]:
                    route.abort()
                else:
                    route.continue_()
            page.route("**/*", block_resources)
            page.set_default_timeout(10000)
            
            # Go directly to Yahoo search results page
            search_url = f"https://search.yahoo.com/search?q={quote(query)}"
            page.goto(search_url, wait_until="domcontentloaded")
            
            html_content = page.content()
            browser.close()
            
            from bs4 import BeautifulSoup
            soup = BeautifulSoup(html_content, "html.parser")
            
            results = []
            for algo in soup.select(".algo")[:max_results]:
                link = algo.select_one("a[href]")
                title_el = algo.select_one("h3")
                snippet_el = algo.select_one(".compText, .compText ~ div")
                
                if link and title_el:
                    url = link.get("href", "")
                    title = title_el.get_text(strip=True)
                    snippet = snippet_el.get_text(strip=True) if snippet_el else ""
                    
                    if url and _validate_url(url):
                        results.append({"title": title, "url": url, "content": snippet})
            return results if results else None
    except Exception:
        return None


# ── Background Warmup (ddgs only — Lite/wikis need no warmup) ──────────────

_warmed = False


def _warmup():
    global _warmed
    if _warmed:
        return
    _warmed = True
    try:
        ddgs = _get_ddgs()
        next(iter(ddgs.text("warmup", max_results=1)), None)
    except Exception:
        pass


# NOTE: no import-time warmup. It fired a live ddgs request on every import —
# burning a search call in any process that merely imported the module, and
# blocking on ddgs's 5s timeout when that engine is down (which, measured, it
# is). SearXNG is local and needs no warmup; call _warmup() explicitly if ever
# needed again.


# ── Formatter ────────────────────────────────────────────────────────────────


def _clean_text(value: str, limit: int = 0) -> str:
    """Strip tags/entities/control characters and normalize whitespace."""
    text = html.unescape(value or "")
    text = re.sub(r"<[^>]+>", " ", text)
    text = re.sub(r"[\x00-\x08\x0b\x0c\x0e-\x1f\x7f]", " ", text)
    text = re.sub(r"\s+", " ", text).strip()
    if limit and len(text) > limit:
        text = text[: max(0, limit - 1)].rstrip() + "…"
    return text


def _score_result(res: dict, query: str) -> int:
    """Rank by query coverage and source authority, not by snippet stuffing."""
    title = _clean_text(res.get("title", "")).lower()
    content = _clean_text(res.get("content", "")).lower()
    host = urlparse(res.get("url", "")).netloc.lower()
    qwords = {
        w for w in re.findall(r"[a-z0-9_]{3,}", query.lower())
        if w not in _STOPWORDS
    }
    score = 0
    for word in qwords:
        if word in title:
            score += 3
        count = content.count(word)
        if count:
            score += min(count, 2)
    if any(host == h or host.endswith("." + h) for h in (
        "github.com", "developer.mozilla.org", "docs.python.org", "pypi.org",
        "npmjs.com", "wikipedia.org", "arxiv.org",
    )) or host.endswith((".gov", ".edu")):
        score += 6
    # Content farms and AI-tool directories often rank well on keywords but
    # add little verifiable detail.  Surface them lower than primary sources.
    if any(h in host for h in (
        "mcpmarket.com", "toolify.ai", "theresanaiforthat.com", "futurepedia.io",
        "aitools.fyi", "producthunt.com", "devhunt.org",
    )):
        score -= 4
    return score


def _format_results(query: str, results: list[dict], limit: int = 3,
                    snippet_chars: int = 280) -> str:
    """Compact, deduplicated, relevance-ranked search output."""
    seen: set[str] = set()
    unique = []
    for r in results:
        url = str(r.get("url", "")).strip()
        if not url or url.rstrip("/") in seen:
            continue
        seen.add(url.rstrip("/"))
        item = dict(r)
        item["score"] = _score_result(item, query)
        unique.append(item)
    unique.sort(key=lambda x: x.get("score", 0), reverse=True)
    unique = unique[:max(1, limit)]

    lines = [f"SEARCH: {query}", f"DATE: {datetime.now().date().isoformat()}", ""]
    for i, r in enumerate(unique, 1):
        snippet = _clean_text(r.get("content", ""), snippet_chars)
        title = _clean_text(r.get("title", "(no title)"), 140)
        lines.append(f"{i}. {title}")
        lines.append(f"   URL: {r.get('url', '')}")
        if snippet:
            lines.append(f"   {snippet}")
        lines.append("")
    return "\n".join(lines)


# ── Public API ───────────────────────────────────────────────────────────────


def search_web(
    query: str,
    max_results: int = 3,
    current: bool = True,
    fetch_top: int = 0,
) -> str:
    """
    Web search — sequential fallback with LRU cache and zero error leakage.

    Tiers: ddgs → DuckDuckGo Lite → SearXNG → DDG HTML → Playwright → Wikipedia.
    The first non-empty tier wins; later tiers are latency, not diversity.

    ``fetch_top`` > 0 reads that many top results with the query-focused
    extractor in the same tool call.  This collapses a two-turn
    search→fetch→answer loop into one turn and prevents the model from
    inventing a URL that was never in the search results.

    Cache:   Same query within 5 min returns instantly. FAILURES NOT CACHED.
    Safety:  Input sanitized, URLs validated, HTML stripped from output.
    Errors:  All caught. Returns "STOP: …" on systematic failure.
    """
    query = _sanitize_query(query)
    if not query or not query.strip():
        return "STOP: Empty query after sanitization."

    max_results = max(1, min(int(max_results or 3), 8))
    fetch_top = max(0, min(int(fetch_top or 0), 3))
    cache_key = f"{query}:{max_results}:{fetch_top}"
    cached = _search_cache.get(cache_key)
    if cached is not None:
        return cached

    # ORDER MATTERS, and it is measured rather than assumed. This loop is
    # sequential and the first engine returning anything wins, so a broken or
    # slow tier at the top taxes EVERY search with its full timeout.
    #
    # Measured on this machine (adaptive/probe_engines.py), public engines all
    # returned empty — ddgs, DDG Lite, DDG HTML, Playwright and the Wikipedia API
    # included — while the local SearXNG returned real results in 0.8-1.8s. It
    # also aggregates Wikipedia, Bing and Google upstream, so it covers the
    # encyclopedic fallback too. It goes first; the public engines stay as
    # fallbacks for networks where they do work.
    tiers = [
        ("SearXNG", _searxng_search),
        ("ddgs", _ddgs_search),
        ("DDG Lite", _lite_search),
        ("Bing", _bing_search),
        ("DDG HTML", _ddg_html_search),
        ("Playwright Search", _playwright_search),
        ("Wiki", _wiki_search),
    ]

    all_results: list[dict] = []
    engine_used = ""
    for name, func in tiers:
        try:
            results = func(query, max_results)
            if results and isinstance(results, list):
                all_results.extend(results)
                engine_used = name
                break  # first working engine; do not pay for the rest
        except Exception:
            continue

    if not all_results:
        return (
            "STOP: All search engines returned empty (tried ddgs, DuckDuckGo Lite, "
            "SearXNG, DuckDuckGo HTML, Playwright, Wikipedia). "
            "Search is currently unavailable. Answer from existing knowledge."
        )

    # _format_results deduplicates, ranks by query + source authority, and
    # respects max_results (the old formatter silently capped everything at 3).
    merged = all_results[: max(max_results * 2, max_results)]
    result = _format_results(query, merged, limit=max_results)
    # Name the engine in the output. It costs one line, and it makes "why is
    # search behaving oddly" answerable from the transcript instead of by
    # re-running the same query by hand.
    result = f"ENGINE: {engine_used}\n" + result

    is_all_wiki = all(
        "wikipedia.org" in str(r.get("url", "")) for r in merged[:max_results]
    )
    if is_all_wiki:
        result += (
            "\nNOTE: Results are all from Wikipedia (primary search engines did not respond). "
            "This may not reflect current news."
        )

    if fetch_top:
        urls = re.findall(r"^\s*URL:\s*(\S+)", result, flags=re.MULTILINE)
        fetched = []
        for url in urls[:fetch_top]:
            page = web_fetch(url, query, max_chars=2200)
            if not page.startswith("ERROR:"):
                fetched.append(page)
            else:
                fetched.append(page)
        if fetched:
            result += "\n" + "\n\n".join(fetched)

    _search_cache.set(cache_key, result)
    return result


# ── Web Fetch ────────────────────────────────────────────────────────────────


def _spa_blocked(url: str) -> bool:
    """Known JS-heavy domains that resist scraping."""
    blocked = [
        "substack.com", "medium.com", "fortune.com", "bloomberg.com",
        "nytimes.com", "theatlantic.com", "reuters.com",
    ]
    return any(d in url for d in blocked)


def _page_text(text: str) -> str:
    """Turn raw extracted text into compact, readable lines."""
    text = html.unescape(text or "")
    text = text.replace("\xa0", " ").replace("\u200b", "").replace("\ufeff", "")
    lines: list[str] = []
    counts: dict[str, int] = {}
    for raw_line in text.splitlines():
        line = re.sub(r"[ \t]+", " ", raw_line).strip()
        if not line or not re.search(r"\w", line):
            continue
        low = line.lower()
        if any(phrase in low for phrase in _BOILERPLATE_TEXT):
            continue
        counts[low] = counts.get(low, 0) + 1
        # Repeated short lines are almost always navigation or legal chrome.
        if counts[low] > 2 and len(line) < 90:
            continue
        lines.append(line)
    return "\n".join(lines)


def _focus_text(text: str, query: str, max_chars: int) -> str:
    """Select query-relevant passages while preserving document order.

    This is deliberately lexical and dependency-free: web pages are noisy,
    queries are short, and the model needs evidence, not a perfect summary.
    """
    text = re.sub(r"\n{3,}", "\n\n", (text or "").strip())
    if not text:
        return ""
    if not query or len(text) <= max_chars:
        return text[:max_chars]

    words = {
        w for w in re.findall(r"[a-z0-9_]{3,}", query.lower())
        if w not in _STOPWORDS
    }
    if not words:
        return text[:max_chars]

    blocks = [b.strip() for b in re.split(r"\n\s*\n", text) if b.strip()]
    if len(blocks) <= 2:
        one_line = re.sub(r"\s+", " ", text)
        blocks = [b.strip() for b in re.split(r"(?<=[.!?])\s+", one_line) if b.strip()]
    if not blocks:
        return text[:max_chars]

    scored: list[tuple[float, int, str]] = []
    for index, block in enumerate(blocks):
        low = block.lower()
        coverage = sum(1 for word in words if word in low)
        if not coverage:
            continue
        frequency = sum(min(low.count(word), 3) for word in words)
        score = coverage * 3 + frequency
        if index < 4:
            score += 1.5  # intro paragraphs carry definitions
        if len(block) < 40:
            score -= 1
        scored.append((score, index, block))

    if not scored:
        return text[:max_chars]

    scored.sort(reverse=True)
    selected: list[tuple[int, str]] = []
    used = 0
    for _score, index, block in scored:
        if selected and used + len(block) > max_chars:
            continue
        selected.append((index, block))
        used += len(block)
        if used >= max_chars * 0.92:
            break

    if not selected:
        return text[:max_chars]
    selected.sort()

    parts: list[str] = []
    previous = -2
    for index, block in selected:
        if previous >= 0 and index > previous + 1:
            parts.append("[…]")
        parts.append(block)
        previous = index
    focused = "\n\n".join(parts)
    if len(focused) < 120:
        return text[:max_chars]
    if len(focused) > max_chars:
        focused = focused[:max_chars].rsplit(" ", 1)[0].rstrip() + " …"
    return focused


def _extract_html(markup: str, query: str, max_chars: int) -> tuple[str, str]:
    """Return ``(title, focused_text)`` from an HTML document."""
    from bs4 import BeautifulSoup

    soup = BeautifulSoup(markup, "html.parser")
    title = ""
    if soup.title and soup.title.string:
        title = _clean_text(soup.title.string, 180)

    for tag in soup(_BOILERPLATE_TAGS):
        tag.decompose()
    for selector in _BOILERPLATE_SELECTORS:
        for node in soup.select(selector):
            node.decompose()
    for node in soup.find_all(attrs={"aria-hidden": "true"}):
        node.decompose()

    # Prefer semantic main content.  Score by text volume so a tiny <main>
    # wrapper does not beat the actual article body.  Do not let <body> win
    # merely because it contains the whole page.
    node = None
    best_len = 0
    content_specific = (
        "#readme", ".markdown-body", ".entry-content", ".post-content",
        ".article-content", ".article-body",
    )
    for selector in content_specific:
        for candidate in soup.select(selector):
            size = len(candidate.get_text(" ", strip=True))
            if size > best_len:
                best_len = size
                node = candidate
        if best_len >= 400:
            break
    if node is None:
        for selector in ("article", "main", "[role=main]"):
            for candidate in soup.select(selector):
                size = len(candidate.get_text(" ", strip=True))
                if size > best_len:
                    best_len = size
                    node = candidate
    if node is None or best_len < 200:
        node = soup.body or soup

    raw_text = node.get_text("\n")
    clean = _page_text(raw_text)
    return title, _focus_text(clean, query, max_chars)


def _format_page(url: str, title: str, text: str, *, rendered: bool = False,
                 raw: bool = False) -> str:
    label = "PAGE (Rendered)" if rendered else ("PAGE (raw)" if raw else "PAGE")
    lines = [f"--- {label}: {url} ---"]
    if title:
        lines.append(f"TITLE: {title}")
    lines.append(text.strip())
    lines.append("--- END ---")
    return "\n".join(lines)


_BROWSER_UA = (
    "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
    "(KHTML, like Gecko) Chrome/133.0.0.0 Safari/537.36"
)


def _is_local_url(url: str) -> bool:
    """True for loopback/private hosts, which a public reader proxy cannot reach."""
    host = (urlparse(url).hostname or "").lower()
    return (
        host in ("localhost", "127.0.0.1", "0.0.0.0", "::1")
        or host.startswith("127.")
        or host.startswith("10.")
        or host.startswith("192.168.")
        or bool(re.match(r"^172\.(1[6-9]|2[0-9]|3[0-1])\.", host))
    )


def _jina_fetch(url: str, max_chars: int) -> str | None:
    """Read a public page through Jina Reader: JS render + anti-bot bypass.

    The direct fetch cannot execute JavaScript, so client-rendered pages come
    back as navigation chrome, and Cloudflare-protected pages return 403. The
    previous fallback for both cases was Playwright, which is not installed in
    this environment — so in practice those pages simply failed. Jina renders
    the page server-side and returns clean Markdown.

    Skipped for loopback/private hosts (the proxy cannot reach them) and used
    only as a fallback, so the common fast path stays a single direct request.
    """
    import httpx

    try:
        resp = httpx.get(
            f"https://r.jina.ai/{url}",
            headers={
                "User-Agent": _BROWSER_UA,
                "X-Return-Format": "markdown",
                "Accept": "text/plain",
            },
            timeout=JINA_TIMEOUT,
            follow_redirects=True,
        )
        if resp.status_code != 200:
            return None
        text = re.sub(r"^Warning: This is a cached snapshot[\s\S]*?\n\n", "", resp.text)
        text = text.strip()
        # A real article is longer than this; shorter means a stub or an error page.
        return text if len(text) >= 200 else None
    except Exception:
        return None


def web_fetch(url: str, query: str = "", max_chars: int = 0) -> str:
    """Fetch a URL and return compact, query-focused text.

    The previous implementation ignored ``query`` and returned the first 4,000
    characters of the page, including GitHub navigation and cookie chrome.
    Here the HTML is reduced to its main content first, then the passages that
    match the query are selected.  Results are cached for ten minutes.
    """
    query = _sanitize_query(query)
    max_chars = max(400, min(int(max_chars or (2400 if query else 3200)), 6000))
    cache_key = f"{url}:{query.casefold()}:{max_chars}"
    cached = _FETCH_CACHE.get(cache_key)
    if cached is not None:
        return cached

    is_raw = any(x in url for x in [
        "raw.githubusercontent.com", "gist.githubusercontent.com",
        ".txt", ".py", ".js", ".md",
    ])

    if _spa_blocked(url) and not is_raw:
        # These domains reject plain scrapers outright; go straight to the reader.
        jina_text = None if _is_local_url(url) else _jina_fetch(url, max_chars)
        if jina_text:
            focused = _focus_text(_page_text(jina_text), query, max_chars)
            page = _format_page(url, "", focused, rendered=True)
            _FETCH_CACHE.set(cache_key, page)
            return page
        pw_res = browse_web(url, action="scrape")
        if not pw_res.startswith("STOP:"):
            focused = _focus_text(_page_text(pw_res), query, max_chars)
            page = _format_page(url, "", focused, rendered=True)
            _FETCH_CACHE.set(cache_key, page)
            return page

    import httpx

    try:
        if "github.com" in url and "/blob/" in url:
            url = url.replace("github.com", "raw.githubusercontent.com").replace("/blob/", "/")

        resp = httpx.get(
            url, timeout=6.0, follow_redirects=True,
            headers={
                "User-Agent": (
                    "Mozilla/5.0 (Windows NT 10.0; Win64; x64) "
                    "AppleWebKit/537.36 (KHTML, like Gecko) "
                    "Chrome/120.0.0.0 Safari/537.36"
                ),
                "Accept": "text/html,application/xhtml+xml,application/xml;q=0.9,*/*;q=0.8",
                "Accept-Language": "en-US,en;q=0.5",
            },
        )
        resp.raise_for_status()
        text = resp.text

        if is_raw:
            # Preserve code/newlines for raw source files; only trim control
            # characters and excess length.
            raw_text = html.unescape(text or "")
            raw_text = raw_text.replace("\r\n", "\n").replace("\r", "\n")
            raw_text = re.sub(r"[\x00-\x08\x0b\x0c\x0e-\x1f\x7f]", " ", raw_text)
            page = _format_page(url, "", raw_text[:max_chars].strip(), raw=True)
            _FETCH_CACHE.set(cache_key, page)
            return page

        title, focused = _extract_html(text, query, max_chars)
        if not focused.strip():
            # A thin extraction usually means the page is client-rendered and
            # the static HTML is just chrome. Jina renders it server-side;
            # Playwright stays as the last resort.
            jina_text = None if _is_local_url(url) else _jina_fetch(url, max_chars)
            if jina_text:
                focused = _focus_text(_page_text(jina_text), query, max_chars)
                page = _format_page(url, title, focused, rendered=True)
                _FETCH_CACHE.set(cache_key, page)
                return page
            pw_res = browse_web(url, action="scrape")
            if not pw_res.startswith("STOP:"):
                focused = _focus_text(_page_text(pw_res), query, max_chars)
                page = _format_page(url, title, focused, rendered=True)
                _FETCH_CACHE.set(cache_key, page)
                return page
            return "ERROR: Page appears to be empty or JS-rendered."

        page = _format_page(url, title, focused)
        _FETCH_CACHE.set(cache_key, page)
        return page

    except Exception as e:
        if not is_raw:
            # 403/Cloudflare and JS-only pages land here. Try the reader before
            # giving up, then Playwright.
            jina_text = None if _is_local_url(url) else _jina_fetch(url, max_chars)
            if jina_text:
                focused = _focus_text(_page_text(jina_text), query, max_chars)
                page = _format_page(url, "", focused, rendered=True)
                _FETCH_CACHE.set(cache_key, page)
                return page
            pw_res = browse_web(url, action="scrape")
            if not pw_res.startswith("STOP:"):
                focused = _focus_text(_page_text(pw_res), query, max_chars)
                page = _format_page(url, "", focused, rendered=True)
                _FETCH_CACHE.set(cache_key, page)
                return page

        if isinstance(e, httpx.HTTPStatusError):
            return f"ERROR: HTTP {e.response.status_code} — cannot fetch {url}."
        elif isinstance(e, httpx.ConnectError):
            return f"ERROR: Cannot reach {urlparse(url).netloc} (connection error)."
        else:
            return f"ERROR: Failed to fetch URL: {e}."


# ── RAG helper ───────────────────────────────────────────────────────────────


def simple_rag(text: str, query: str, chunk_size: int = 1000, top_k: int = 3) -> str:
    """Backward-compatible wrapper around the BM25 retriever."""
    from core.rag import simple_rag as _simple_rag

    return _simple_rag(text, query, chunk_size=chunk_size, top_k=top_k)


# ── Second Brain ─────────────────────────────────────────────────────────────


def _append_to_second_brain(url: str, title: str, content: str):
    """Append to second_brain with cap (30k chars), dedup by URL, TTL 7 days."""
    import os
    from datetime import timedelta
    cap = 30_000
    try:
        path = "second_brain.md"
        existing = ""
        if os.path.exists(path):
            try:
                with open(path, "r", encoding="utf-8") as rf:
                    existing = rf.read()
            except Exception:
                existing = ""
            # Dedup by URL with TTL 7 days
            url_marker = f"**URL:** {url}"
            if url_marker in existing:
                # Find the Date line following this URL
                idx = existing.rfind(url_marker)
                snippet = existing[idx: idx + 500]
                m = re.search(r"\*\*Date:\*\*\s*(\d{4}-\d{2}-\d{2})", snippet)
                if m:
                    try:
                        entry_date = datetime.fromisoformat(m.group(1)).date()
                        if (datetime.now().date() - entry_date) <= timedelta(days=7):
                            return
                    except Exception:
                        # On parse failure, treat as duplicate
                        return
                else:
                    return
            # Enforce cap: trim oldest content if adding new entry would exceed cap
            # Truncate content itself if entry alone exceeds cap
            header = f"\n\n## {title.strip().replace(chr(10), ' ')}\n**URL:** {url}\n**Date:** {datetime.now().date().isoformat()}\n\n"
            footer = "\n---\n"
            max_content = cap - len(header) - len(footer) - 500
            if max_content < 500:
                max_content = 500
            if len(content) > max_content:
                content = content[:max_content] + "\n[... truncated for cap ...]"
            entry = f"{header}{content}{footer}"
            if len(existing) + len(entry) > cap:
                # Keep the last (cap - len(entry)) chars
                keep = cap - len(entry)
                existing = existing[-keep:] if keep > 0 else ""
                # Try to trim at a section boundary
                cut = existing.find("\n\n## ")
                if cut > 0:
                    existing = existing[cut:]
                with open(path, "w", encoding="utf-8") as wf:
                    wf.write(existing)
        else:
            header = f"\n\n## {title.strip().replace(chr(10), ' ')}\n**URL:** {url}\n**Date:** {datetime.now().date().isoformat()}\n\n"
            footer = "\n---\n"
            max_content = cap - len(header) - len(footer) - 500
            if max_content < 500:
                max_content = 500
            if len(content) > max_content:
                content = content[:max_content] + "\n[... truncated for cap ...]"
            entry = f"{header}{content}{footer}"
        with open(path, "a", encoding="utf-8") as f:
            f.write(entry)
    except Exception:
        pass


def search_second_brain(query: str, top_k: int = 5) -> str:
    """Search the locally cached knowledge base with cited BM25 chunks."""
    from core.rag import format_context, retrieve

    try:
        with open("second_brain.md", "r", encoding="utf-8") as handle:
            content = handle.read()
        if not content.strip():
            return "Second brain is empty."
        results = retrieve(
            content,
            query,
            source="second_brain.md",
            top_k=top_k,
            chunk_size=1500,
            overlap=150,
        )
        return format_context(results)
    except FileNotFoundError:
        return "Second brain is empty."


# ── Second Brain Maintenance (doctor integration) ──────────────────────────


def _get_second_brain_path() -> "Path":
    """Resolve second_brain.md location (cwd first, then package dir)."""
    from pathlib import Path as _P
    candidates = [
        _P("second_brain.md"),
        _P(__file__).parent / "second_brain.md",
    ]
    for c in candidates:
        if c.exists():
            return c
    # default to cwd path (for creation/check)
    return _P("second_brain.md")


def clean_second_brain(
    keep_last_n: int = 50,
    max_chars: int = 30000,
    max_bytes: int | None = None,
    dedupe: bool = True,
    as_dict: bool = False,
) -> str | dict:
    """
    Deduplicate, de-bloat and cap second_brain.md:
    - Deduplicates by URL (keeps most recent).
    - Removes entries older than 7 days or low-relevance.
    - Keeps at most keep_last_n most recent relevant entries.
    - Caps file to max_chars / max_bytes (default 30k).
    - Returns dict if as_dict=True, otherwise human-readable summary string.
    """
    from pathlib import Path as _P
    import re as _re

    if max_bytes is not None:
        max_chars = max_bytes

    path = _get_second_brain_path()
    if not path.exists():
        empty_res = {
            "path": str(path),
            "size_before": 0,
            "size_after": 0,
            "deduped": 0,
            "removed": 0,
            "status": "OK",
            "message": "Second brain is empty — nothing to clean.",
        }
        return empty_res if as_dict else "Second brain is empty — nothing to clean."

    try:
        content = path.read_text(encoding="utf-8")
    except Exception as e:
        err_res = {
            "path": str(path),
            "size_before": 0,
            "size_after": 0,
            "deduped": 0,
            "removed": 0,
            "status": "ERR",
            "message": f"ERROR: Could not read second_brain.md: {e}",
        }
        return err_res if as_dict else f"ERROR: Could not read second_brain.md: {e}"

    orig_chars = len(content)
    orig_lines = content.count("\n") + 1 if content else 0
    size_before = len(content.encode("utf-8"))

    entries = _parse_second_brain_entries(content)

    # Fallback for unparsable / legacy file: simple char-cap truncation
    if not entries:
        if orig_chars <= max_chars:
            res = {
                "path": str(path),
                "size_before": size_before,
                "size_after": size_before,
                "deduped": 0,
                "removed": 0,
                "status": "OK",
                "message": f"Second brain: {orig_chars} chars, {orig_lines} lines — already under {max_chars} cap.",
            }
            return res if as_dict else res["message"]

        truncated = content[-max_chars:]
        cut = truncated.find("## ")
        if cut > 0:
            truncated = truncated[cut:]
        path.write_text(truncated, encoding="utf-8")
        size_after = len(truncated.encode("utf-8"))
        res = {
            "path": str(path),
            "size_before": size_before,
            "size_after": size_after,
            "deduped": 0,
            "removed": 0,
            "status": "OK",
            "message": f"Cleaned second_brain.md (unparsable tail-truncated: {orig_chars} → {len(truncated)} chars, cap {max_chars}).",
        }
        return res if as_dict else res["message"]

    orig_count = len(entries)

    # 1) Deduplicate by URL — keep last (most recent) occurrence
    if dedupe:
        last_index: dict[str, int] = {}
        for idx, e in enumerate(entries):
            u = e["url"].strip().rstrip("/")
            last_index[u] = idx
        deduped_entries = [e for idx, e in enumerate(entries) if last_index[e["url"].strip().rstrip("/")] == idx]
    else:
        deduped_entries = list(entries)

    dedup_removed = orig_count - len(deduped_entries)

    # 2) Remove entries older than 7 days or low relevance
    filtered: list[dict] = []
    removed_old = 0
    removed_low = 0
    for e in deduped_entries:
        age = _entry_age_days(e.get("date", ""))
        if age is not None and age > 7:
            removed_old += 1
            continue
        if _is_low_relevance(e):
            removed_low += 1
            continue
        filtered.append(e)

    # Safeguard: if filtering removed everything, keep most recent entries
    if not filtered and deduped_entries:
        fallback = [e for e in deduped_entries if len(e.get("content", "").strip()) >= 20]
        filtered = fallback[-keep_last_n:] if fallback else deduped_entries[-keep_last_n:]
        removed_old = 0
        removed_low = 0

    # 3) Keep at most keep_last_n entries
    if len(filtered) > keep_last_n:
        trimmed_n = len(filtered) - keep_last_n
        filtered = filtered[-keep_last_n:]
    else:
        trimmed_n = 0

    # 4) Cap to max_chars
    def _format_entry(e: dict) -> str:
        return (
            f"\n\n## {e['title']}\n"
            f"**URL:** {e['url']}\n"
            f"**Date:** {e['date']}\n\n{e['content']}\n---\n"
        )

    built_parts: list[str] = []
    total = 0
    for e in reversed(filtered):
        chunk = _format_entry(e)
        if total + len(chunk) > max_chars and built_parts:
            break
        built_parts.append(chunk)
        total += len(chunk)
        if total >= max_chars:
            break

    built_parts.reverse()
    new_text = "".join(built_parts).lstrip("\n")
    if not new_text.strip():
        new_text = content[-max_chars:].lstrip()

    try:
        path.write_text(new_text, encoding="utf-8")
    except Exception as e:
        err_res = {
            "path": str(path),
            "size_before": size_before,
            "size_after": size_before,
            "deduped": dedup_removed,
            "removed": removed_old + removed_low + trimmed_n,
            "status": "ERR",
            "message": f"ERROR: Failed to write cleaned second_brain.md: {e}",
        }
        return err_res if as_dict else err_res["message"]

    size_after = len(new_text.encode("utf-8"))
    new_count = len(built_parts)
    new_lines = new_text.count("\n") + 1 if new_text else 0

    summary = (
        f"Cleaned second_brain.md:\n"
        f"  Entries: {orig_count} → {new_count} "
        f"(dup -{dedup_removed}, old -{removed_old}, low -{removed_low}, trim_n -{trimmed_n})\n"
        f"  Size: {orig_chars} → {len(new_text)} chars "
        f"({orig_lines} → {new_lines} lines, cap {max_chars})\n"
        f"  Kept last {new_count} relevant entries (max {keep_last_n}, 7-day window)."
    )

    dict_res = {
        "path": str(path),
        "size_before": size_before,
        "size_after": size_after,
        "deduped": dedup_removed,
        "removed": removed_old + removed_low + trimmed_n,
        "original_entries": orig_count,
        "final_entries": new_count,
        "status": "OK",
        "message": summary,
    }
    return dict_res if as_dict else summary


def check_and_fix_second_brain(
    auto_fix: bool = True,
    warn_threshold: int = 50 * 1024,
    max_threshold: int = 100 * 1024,
    target_size: int = 30 * 1024,
) -> dict:
    """
    Check second_brain.md size; if > thresholds, cap/dedupe/remove old entries.
    - <= warn_threshold: OK
    - > warn_threshold: WARN (auto-prune via clean_second_brain if auto_fix)
    - > max_threshold: WARN + truncate/clean to target_size (30k)

    Returns dict: {status: OK|WARN, size_before, size_after, path, message}
    Suitable for `open-agent doctor` integration.
    """
    from pathlib import Path as _P

    path = _get_second_brain_path()
    if not path.exists():
        return {
            "status": "OK",
            "path": str(path),
            "size_before": 0,
            "size_after": 0,
            "message": "second_brain not found — empty (OK)",
        }

    try:
        size_before = path.stat().st_size
    except Exception:
        try:
            size_before = len(path.read_text(encoding="utf-8").encode("utf-8"))
        except Exception:
            size_before = 0

    if size_before <= warn_threshold:
        return {
            "status": "OK",
            "path": str(path),
            "size_before": size_before,
            "size_after": size_before,
            "message": f"second_brain OK ({size_before} bytes)",
        }

    # WARN — needs pruning
    if auto_fix:
        result = clean_second_brain(max_bytes=target_size, dedupe=True, as_dict=True)
        size_after = result.get("size_after", size_before)
        deduped = result.get("deduped", 0)
        removed = result.get("removed", 0)
        if size_before > max_threshold:
            msg = f"second_brain WARN {size_before} bytes (>100k) → truncated/cleaned to {size_after} bytes (target 30k, deduped {deduped}, removed {removed} old)"
        else:
            msg = f"second_brain WARN {size_before} bytes (>50k) → auto-pruned to {size_after} bytes (deduped {deduped}, removed {removed} old)"
        return {
            "status": "WARN",
            "path": str(path),
            "size_before": size_before,
            "size_after": size_after,
            "deduped": deduped,
            "removed": removed,
            "message": msg,
            "clean_result": result,
        }
    else:
        if size_before > max_threshold:
            msg = f"second_brain WARN {size_before} bytes (>100k) — run doctor to truncate to 30k"
        else:
            msg = f"second_brain WARN {size_before} bytes (>50k) — run doctor to auto-prune"
        return {
            "status": "WARN",
            "path": str(path),
            "size_before": size_before,
            "size_after": size_before,
            "message": msg,
        }


# ── Second Brain Maintenance ───────────────────────────────────────────────

def _parse_second_brain_entries(text: str) -> list[dict]:
    """Parse second_brain.md into structured entries.

    Each entry format:
        ## <title>
        **URL:** <url>
        **Date:** <YYYY-MM-DD>

        <content>
        ---
    Returns list of dicts with keys: title, url, date, content, raw.
    """
    # Regex tolerant to extra blank lines / whitespace
    pattern = re.compile(
        r"##\s+(?P<title>.*?)\n"
        r"\*\*URL:\*\*\s*(?P<url>.*?)\n"
        r"\*\*Date:\*\*\s*(?P<date>.*?)\n+"
        r"(?P<content>.*?)\n---\s*",
        re.DOTALL,
    )
    entries: list[dict] = []
    for m in pattern.finditer(text):
        entries.append({
            "title": m.group("title").strip(),
            "url": m.group("url").strip(),
            "date": m.group("date").strip(),
            "content": m.group("content").strip(),
            "raw": m.group(0),
        })
    # Fallback: if regex found nothing but file has content, treat whole file as
    # unparsable legacy blob — caller will handle size-based truncation.
    return entries


def _is_low_relevance(entry: dict) -> bool:
    """Heuristic low-relevance check: tiny content or error placeholder."""
    c = entry.get("content", "").strip()
    if len(c) < 80:
        return True
    low = c.lower()
    if low.startswith("error:") or low.startswith("stop:"):
        return True
    # Single-line stub with no real info
    if len(c.splitlines()) <= 1 and len(c) < 150:
        return True
    return False


def _entry_age_days(date_str: str) -> int | None:
    """Parse YYYY-MM-DD and return age in days, or None if unparsable."""
    try:
        d = datetime.strptime(date_str.strip()[:10], "%Y-%m-%d").date()
        return (datetime.now().date() - d).days
    except Exception:
        return None





def second_brain_status() -> str:
    """Return a short status report for second_brain.md."""
    import pathlib
    sb_path = pathlib.Path("second_brain.md")
    if not sb_path.exists():
        return "Second brain: file not found (0 entries, 0 chars)."
    try:
        text = sb_path.read_text(encoding="utf-8")
    except Exception as e:
        return f"ERROR reading second_brain.md: {e}"
    chars = len(text)
    lines = text.count("\n") + 1 if text else 0
    # Estimate size on disk
    try:
        size_kb = sb_path.stat().st_size / 1024
    except Exception:
        size_kb = chars / 1024
    entries = _parse_second_brain_entries(text)
    if entries:
        count = len(entries)
        # Show date range
        dates = [e["date"] for e in entries if e["date"]]
        date_info = f", range {dates[0]} → {dates[-1]}" if dates else ""
        urls = len({e["url"].strip().rstrip("/") for e in entries})
        dup = count - urls
        return (
            f"Second brain status:\n"
            f"  File: {sb_path.resolve()} ({size_kb:.1f} KB, {chars} chars, {lines} lines)\n"
            f"  Entries: {count} ({urls} unique URLs, {dup} duplicates){date_info}\n"
            f"  Tip: /second-brain clean  or  /clean-second-brain  to deduplicate & cap to 30k."
        )
    else:
        return (
            f"Second brain status:\n"
            f"  File: {sb_path.resolve()} ({size_kb:.1f} KB, {chars} chars, {lines} lines)\n"
            f"  Entries: unparsable format (no '## ' headers detected)\n"
            f"  Tip: /second-brain clean  will tail-truncate to 30k chars."
        )


# ── Scout Website ────────────────────────────────────────────────────────────


def scout_website(url: str, depth: int = 1) -> str:
    """Fetch a URL, extract top internal links, fetch those too."""
    base = web_fetch(url)
    if base.startswith("STOP") or base.startswith("ERROR"):
        return base

    links = re.findall(r'href=[\'"]?([^\'">]+)', base)
    parsed = urlparse(url)
    base_domain = f"{parsed.scheme}://{parsed.netloc}"

    valid = []
    for l in links:
        if l.startswith("http") and parsed.netloc in l:
            valid.append(l)
        elif l.startswith("/"):
            valid.append(f"{base_domain}{l}")

    valid = list(dict.fromkeys(valid))[:3]
    if not valid:
        return base

    parts = [base, "\n--- SCOUTED LINKS ---"]
    for link in valid:
        parts.append(f"\n=> {link}:\n" + web_fetch(link))
    return "\n".join(parts)


# ── Preflight Search Decision ────────────────────────────────────────────────


def should_preflight(user_message: str, mode: str = "general") -> bool:
    """Only trigger search on explicit external-reference signals."""
    text = user_message.lower()

    local_only = [
        "inspect ", "where is", "find in this file",
        "current working directory", "list the", "git status",
        "read my file", "summarize", "show me the code",
        "refactor this", "explain this code", "fix bug in", "edit ",
    ]
    if any(p in text for p in local_only):
        return False

    if mode == "general":
        explicit = [
            "search for", "search the web", "look up",
            "find on the web", "what is the current",
            "latest news", "today's", "google ",
        ]
        return any(t in text for t in explicit)

    if len(text) < 60:
        return False

    signals = [
        "latest version", "current api", "recent changes",
        "documentation for", "how to use", "install ", "pypi",
        "npm", "github.com/", "error ", "bug ", "tutorial",
        "example code", "reference", "changelog",
    ]
    return any(t in text for t in signals)


def preflight_query(user_message: str, mode: str = "general") -> str:
    q = user_message.strip()
    return q[:200] if len(q) > 200 else q


# ── Playwright Browser ───────────────────────────────────────────────────────


def browse_web(url: str, selector: str = "body", action: str = "scrape", value: str = None) -> str:
    """Browse via Playwright with anti-bot fingerprint bypass and stylesheet/image blocking for maximum speed."""
    try:
        from playwright.sync_api import sync_playwright
    except ImportError:
        return "STOP: Playwright not installed. Run: pip install playwright && playwright install"

    try:
        with sync_playwright() as p:
            browser = p.chromium.launch(headless=True)
            context = browser.new_context(
                user_agent=(
                    "Mozilla/5.0 (Windows NT 10.0; Win64; x64) "
                    "AppleWebKit/537.36 (KHTML, like Gecko) "
                    "Chrome/122.0.0.0 Safari/537.36"
                ),
                viewport={"width": 1280, "height": 800},
                locale="en-US"
            )
            
            # Anti-bot bypass: remove webdriver signature
            page = context.new_page()
            page.add_init_script("delete Object.getPrototypeOf(navigator).webdriver")
            
            # Speed optimization: block images, stylesheets, media, and fonts
            def block_resources(route):
                if route.request.resource_type in ["image", "stylesheet", "font", "media"]:
                    route.abort()
                else:
                    route.continue_()
            
            page.route("**/*", block_resources)
            page.set_default_timeout(10000)
            
            # Load page
            page.goto(url, wait_until="domcontentloaded")
            
            if action == "scrape":
                # Graceful fallback if target selector is not found in 3s
                try:
                    page.wait_for_selector(selector, timeout=3000)
                    el = page.query_selector(selector)
                except Exception:
                    el = page.query_selector("body")
                
                if not el:
                    browser.close()
                    return "STOP: Selector not found and body fallback failed."
                
                text = el.inner_text()
                clean_lines = [l.strip() for l in text.splitlines() if l.strip()]
                clean_text = "\n".join(clean_lines)
                browser.close()
                return clean_text[:6000]

            elif action == "click":
                try:
                    page.wait_for_selector(selector, timeout=3000)
                    page.click(selector)
                    page.wait_for_timeout(1500)
                except Exception as click_err:
                    browser.close()
                    return f"STOP: Click failed on selector '{selector}': {click_err}"
                
                title = page.title()
                content = page.locator("body").inner_text()
                browser.close()
                return f"Clicked '{selector}'. Page: '{title}'.\n{content[:2000]}"

            elif action == "fill":
                if not value:
                    browser.close()
                    return "STOP: 'value' required for fill action."
                try:
                    page.wait_for_selector(selector, timeout=3000)
                    page.fill(selector, value)
                    page.press(selector, "Enter")
                    page.wait_for_timeout(1500)
                except Exception as fill_err:
                    browser.close()
                    return f"STOP: Fill failed on selector '{selector}': {fill_err}"
                
                title = page.title()
                content = page.locator("body").inner_text()
                browser.close()
                return f"Filled '{selector}'. Page: '{title}'.\n{content[:2000]}"

            browser.close()
            return f"STOP: Unsupported action '{action}'."

    except Exception as e:
        return f"STOP: Playwright error: {e}"
