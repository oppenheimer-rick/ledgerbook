"""Curated RSS feeds for native fetch without web search bloat.
Local LLM can call curated_fetch(source) directly — 1 tool call vs search+fetch=2.
"""
import re
CURATED_FEEDS = {
    "hackernews": "https://news.ycombinator.com/rss",
    "scientificamerican": "https://www.scientificamerican.com/feed/",
    "nvidia": "https://blogs.nvidia.com/feed/",
    "nvidia-dev": "https://developer.nvidia.com/blog/feed/",
    "anthropic": "https://www.anthropic.com/rss.xml",
    "openai": "https://openai.com/blog/rss.xml",
    "ollama": "https://github.com/ollama/ollama/releases.atom",
    "llamacpp": "https://github.com/ggerganov/llama.cpp/releases.atom",
    "huggingface": "https://huggingface.co/blog/feed.xml",
    "arxiv-llm": "https://rss.arxiv.org/rss/cs.CL",
}

def curated_fetch(source: str, query: str = "", max_items: int = 3) -> str:
    try:
        import feedparser
    except ImportError:
        return "ERROR: feedparser not installed. Run: pip install feedparser"
    url = CURATED_FEEDS.get(source.lower())
    if not url:
        return f"ERROR: unknown source '{source}'. Available: {list(CURATED_FEEDS.keys())}"
    try:
        feed = feedparser.parse(url)
        items = feed.entries[:20]
        if query:
            q = set(re.findall(r"\w+", query.lower()))
            q = {w for w in q if len(w) > 2}
            def score(e):
                txt = (e.get("title","") + " " + e.get("summary","")).lower()
                return sum(1 for w in q if w in txt)
            items = sorted(items, key=score, reverse=True)
        out = [f"CURATED: {source} ({url})"]
        for e in items[:max_items]:
            title = getattr(e, "title", "no title")
            link = getattr(e, "link", "")
            summary = re.sub("<[^>]+>", "", getattr(e, "summary", ""))[:200].strip()
            # strip nav bloat from summary already
            out.append(f"\n- {title}\n  URL: {link}\n  {summary}")
        if not out[1:]:
            return f"CURATED: {source} — no entries (feed empty or unreachable)"
        return "\n".join(out)
    except Exception as e:
        return f"ERROR fetching {source}: {e}"

# For registry auto-discovery
TOOL_SCHEMA = {
    "type": "function",
    "function": {
        "name": "curated_fetch",
        "description": "Fetch top entries from curated trusted blogs without web search. Sources: hackernews, scientificamerican, nvidia, anthropic, openai, ollama, llamacpp, huggingface, arxiv-llm. Use for tech/AI/news digests. Zero bloat.",
        "parameters": {
            "type": "object",
            "properties": {
                "source": {"type": "string", "enum": list(CURATED_FEEDS.keys()), "description": "Feed source name"},
                "query": {"type": "string", "description": "Optional filter query (keywords)"},
                "max_items": {"type": "integer", "description": "Max items (default 3)"},
            },
            "required": ["source"],
        },
    },
}
