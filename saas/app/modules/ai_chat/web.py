"""Live web data for AI chat: news (NewsAPI.ai, Google News RSS fallback), Google search and Google
Trends (SerpApi).

Each fetcher returns a Section: prompt text with citation refs ([N1], [G1], [T1]) and the sources
behind them. Only a cleaned search query leaves the service (AWBs, phone numbers and emails removed),
never WhatsApp data. Results are cached in memory because the paid quotas are small
(SerpApi free plan: 250 searches/month; NewsAPI.ai: 2,000 tokens/month).
"""
from __future__ import annotations

import logging
import re
import threading
import time
import xml.etree.ElementTree as ET
from dataclasses import dataclass, field, replace
from datetime import datetime, timedelta, timezone
from email.utils import parsedate_to_datetime

import httpx

from app.shared.awb import find_awbs

logger = logging.getLogger("escalation_analyst.ai_chat.web")

TIMEOUT = 12.0
NEWS_CACHE = 15 * 60
SEARCH_CACHE = 60 * 60
TRENDS_CACHE = 60 * 60
PHONE = re.compile(r"(?<!\d)(?:\+?91[\s-]?)?\d{10}(?!\d)")
EMAIL = re.compile(r"\S+@\S+\.\S+")
# Filler words in news / trends / search questions (in addition to the weather STOP list).
FILLER = set("""
news khabar khabre khabrein khabren samachar headline headlines breaking latest update updates top recent
trend trends trending google search internet web online viral popular interest searches searched baare
bare regarding related information info dhundo dhoondo dhoondho nikalo karke karo karna chahiye dekho dekhna
hamare hamari humare humari apne apni our group groups grp asar effect impact affect pe bhi hafte week
""".split())


# Words that name a category, not a company: the question then compares the main couriers.
GENERIC_TERMS = set("shipping shipment shipments company companies courier couriers logistics delivery "
                    "transport which who what best top most india indian".split())
DEFAULT_COMPANIES = ["Delhivery", "Shiprocket", "Blue Dart", "DTDC", "Ecom Express"]


@dataclass
class Section:
    title: str
    lines: list[str]
    sources: list[dict] = field(default_factory=list)
    answer: str = ""  # a finished reply (Gemini): shown as is, no second AI call
    usage: dict = field(default_factory=dict)  # Gemini tokens of the call that made it (empty from cache)

    def text(self) -> str:
        return "\n".join([f"## {self.title}", *self.lines])


def gemini_usage(payload: dict, model: str, seconds: float) -> dict:
    """Tokens of one Gemini generateContent call (thinking tokens are billed as output)."""
    meta = payload.get("usageMetadata") or {}
    if not meta:
        return {}
    thoughts = int(meta.get("thoughtsTokenCount") or 0)
    return {"model": payload.get("modelVersion") or model,
            "input_tokens": int(meta.get("promptTokenCount") or 0) + int(meta.get("toolUsePromptTokenCount") or 0),
            "output_tokens": int(meta.get("candidatesTokenCount") or 0) + thoughts,
            "reasoning_tokens": thoughts, "latency_ms": round(seconds * 1000, 3)}


class _Cache:
    def __init__(self):
        self._data: dict[str, tuple[float, object]] = {}
        self._lock = threading.Lock()

    def get(self, key: str, ttl: int):
        with self._lock:
            hit = self._data.get(key)
            return hit[1] if hit and time.monotonic() - hit[0] < ttl else None

    def put(self, key: str, value) -> None:
        with self._lock:
            if len(self._data) > 500:
                self._data.clear()
            self._data[key] = (time.monotonic(), value)


def clean_query(question: str, limit: int = 120) -> str:
    """The question without private values, safe to send to a search engine."""
    text = question
    for awb in find_awbs(question):
        text = text.replace(awb, " ")
    text = EMAIL.sub(" ", PHONE.sub(" ", text))
    return re.sub(r"\s+", " ", text).strip(" ?.!,")[:limit]


def keywords(question: str, stop: set[str], limit: int = 4) -> list[str]:
    words = re.findall(r"[^\W\d_][\w.&\-]*", clean_query(question), re.UNICODE)
    out = []
    for word in words:
        low = word.lower()
        if low in stop or low in FILLER or len(word) < 2 or low in (w.lower() for w in out):
            continue
        out.append(word)
    return out[:limit]


class Web:
    def __init__(self, newsapi_key: str = "", serpapi_key: str = "", timeout: float = TIMEOUT,
                 gemini_key: str = "", gemini_model: str = ""):
        self.newsapi_key = newsapi_key
        self.serpapi_key = serpapi_key
        self.gemini_key = gemini_key
        self.gemini_model = gemini_model
        self.timeout = timeout
        self.cache = _Cache()

    # ------------------------------------------------------------------ Gemini + Google Search grounding

    def grounded(self, question: str) -> Section | None:
        """Live answer from Gemini with Google Search grounding (news, prices, trends, latest facts).

        Only the cleaned question is sent, never WhatsApp data. Returns None when not configured or
        when Gemini gives no answer, so the caller can fall back to the NewsAPI / SerpApi fetchers."""
        if not (self.gemini_key and self.gemini_model):
            return None
        query = clean_query(question, 300)
        if not query:
            return None
        key = "grounded:" + query.lower()
        cached = self.cache.get(key, NEWS_CACHE)
        if cached is not None:
            return cached  # cached copy has no usage: no new tokens were spent
        today = datetime.now(timezone(timedelta(hours=5, minutes=30))).strftime("%Y-%m-%d")
        body = {"contents": [{"parts": [{"text": (
                    f"Today is {today} (India). Using Google Search, answer this question with current facts. "
                    f"Be concise (under 200 words), give dates and numbers, and do not guess.\n\nQuestion: {query}")}]}],
                "tools": [{"google_search": {}}]}
        started = time.monotonic()
        response = httpx.post(
            f"https://generativelanguage.googleapis.com/v1beta/models/{self.gemini_model}:generateContent",
            json=body, headers={"x-goog-api-key": self.gemini_key}, timeout=max(self.timeout, 30.0))
        response.raise_for_status()
        payload = response.json()
        usage = gemini_usage(payload, self.gemini_model, time.monotonic() - started)
        candidate = (payload.get("candidates") or [{}])[0]
        text = "".join(p.get("text", "") for p in (candidate.get("content") or {}).get("parts") or []).strip()
        if not text:  # no answer, but the tokens were billed: hand them back for the usage log
            return Section("", [], usage=usage) if usage else None
        chunks = (candidate.get("groundingMetadata") or {}).get("groundingChunks") or []
        lines, sources = [text], []
        for i, chunk in enumerate((c.get("web") or {} for c in chunks[:8]), 1):
            if not chunk.get("uri"):
                continue
            ref = f"G{i}"
            lines.append(f"[{ref}] {chunk.get('title') or chunk['uri']} — {chunk['uri']}")
            sources.append({"type": "web", "ref": ref, "title": chunk.get("title") or chunk["uri"],
                            "url": chunk["uri"], "detail": "Google Search via Gemini", "live": True})
        section = Section(f"Live web answer (Gemini + Google Search, query: \"{query}\"; cite as [G1], [G2] ...)",
                          lines, sources, answer=text)
        self.cache.put(key, section)
        return replace(section, usage=usage)

    # ------------------------------------------------------------------ news

    def news(self, question: str, stop: set[str]) -> Section | None:
        terms = keywords(question, stop)
        key = "news:" + " ".join(t.lower() for t in terms)
        cached = self.cache.get(key, NEWS_CACHE)
        if cached is not None:
            return cached
        articles = []
        if self.newsapi_key:
            try:
                articles = self._newsapi(terms)
            except Exception as exc:
                logger.warning("NewsAPI.ai failed: %s", type(exc).__name__)
        providers = ["NewsAPI.ai"] if articles else []
        if len(articles) < 3:  # few or no title matches: fill up from Google News (free)
            try:
                seen = {a["title"].lower() for a in articles}
                extra = [a for a in self._google_news_rss(terms) if a["title"].lower() not in seen]
                if extra:
                    articles += extra
                    providers.append("Google News")
            except Exception as exc:
                logger.warning("Google News RSS failed: %s", type(exc).__name__)
        provider = " + ".join(providers)
        if not articles:
            return None
        about = " ".join(terms) or "top India headlines"
        lines, sources = [], []
        for i, a in enumerate(articles[:8], 1):
            ref = f"N{i}"
            lines.append(f"[{ref}] {a['date']} · {a['source']} · {a['title']} — {a['url']}"
                         + (f"\n    {a['summary']}" if a.get("summary") else ""))
            sources.append({"type": "web", "ref": ref, "title": a["title"], "url": a["url"],
                            "detail": f"{a['source']} · {a['date']}", "live": True})
        section = Section(f"Live news ({provider}, fetched now, about: {about}; cite as [N1], [N2] ...)",
                          lines, sources)
        self.cache.put(key, section)
        return section

    def _newsapi(self, terms: list[str]) -> list[dict]:
        since = (datetime.now(timezone.utc) - timedelta(days=7)).strftime("%Y-%m-%d")
        body = {"action": "getArticles", "lang": ["eng", "hin"], "articlesCount": 8, "resultType": "articles",
                "dataType": ["news"], "dateStart": since, "articlesSortBy": "date",
                "isDuplicateFilter": "skipDuplicates", "includeArticleBody": True, "articleBodyLen": 300,
                "apiKey": self.newsapi_key}
        if terms:  # words in the headline: body matches are mostly unrelated articles
            body.update(keyword=terms, keywordOper="and", keywordLoc="title")
        else:  # "aaj ki news": top Indian sources, newest first
            body.update(sourceLocationUri="http://en.wikipedia.org/wiki/India",
                        startSourceRankPercentile=0, endSourceRankPercentile=20)
        response = httpx.post("https://eventregistry.org/api/v1/article/getArticles", json=body,
                              timeout=self.timeout)
        response.raise_for_status()
        data = response.json()
        if data.get("error"):
            raise RuntimeError(str(data["error"])[:200])
        results = (data.get("articles") or {}).get("results") or []
        return [{"title": a.get("title") or "", "url": a.get("url") or "",
                 "source": (a.get("source") or {}).get("title") or "",
                 "date": (a.get("dateTime") or a.get("date") or "").replace("T", " ").replace("Z", " UTC"),
                 "summary": re.sub(r"\s+", " ", a.get("body") or "").strip()[:300]} for a in results]

    def _google_news_rss(self, terms: list[str]) -> list[dict]:
        params = {"hl": "en-IN", "gl": "IN", "ceid": "IN:en"}
        url = "https://news.google.com/rss"
        if terms:
            url += "/search"
            params["q"] = " ".join(terms) + " when:7d"
        response = httpx.get(url, params=params, timeout=self.timeout, follow_redirects=True)
        response.raise_for_status()
        out = []
        for item in ET.fromstring(response.content).iter("item"):
            title = item.findtext("title") or ""
            source = item.findtext("source") or ""
            if source and title.endswith(" - " + source):
                title = title[: -len(source) - 3]
            try:
                date = parsedate_to_datetime(item.findtext("pubDate") or "").strftime("%Y-%m-%d %H:%M UTC")
            except (TypeError, ValueError):
                date = ""
            if terms and not all(t.lower() in title.lower() for t in terms):
                continue  # Google matches words anywhere (even the source name "Courier Mail")
            out.append({"title": title, "url": item.findtext("link") or "", "source": source, "date": date})
            if len(out) == 8:
                break
        return out

    # ------------------------------------------------------------------ SerpApi

    def _serpapi(self, params: dict, ttl: int) -> dict:
        key = "serp:" + "&".join(f"{k}={v}" for k, v in sorted(params.items()))
        cached = self.cache.get(key, ttl)
        if cached is not None:
            return cached
        response = httpx.get("https://serpapi.com/search.json", params={**params, "api_key": self.serpapi_key},
                             timeout=max(self.timeout, 30.0))  # Trends queries often take 10-20 s
        data = response.json()
        if response.status_code != 200 or data.get("error"):
            raise RuntimeError(str(data.get("error") or response.status_code)[:200])
        self.cache.put(key, data)
        return data

    def google(self, question: str) -> Section | None:
        if not self.serpapi_key:
            return None
        query = clean_query(question)
        if not query:
            return None
        data = self._serpapi({"engine": "google", "q": query, "gl": "in", "hl": "en", "google_domain": "google.co.in"},
                             SEARCH_CACHE)
        lines, sources = [], []
        box = data.get("answer_box") or {}
        quick = box.get("answer") or box.get("result") or box.get("snippet") or ""
        if quick:
            lines.append(f"Google answer box: {box.get('title') or ''} {quick}".strip())
        graph = data.get("knowledge_graph") or {}
        if graph.get("description"):
            lines.append(f"Knowledge panel: {graph.get('title') or ''} — {graph['description']}")
        results = [*(data.get("top_stories") or [])[:3], *(data.get("organic_results") or [])[:6]]
        for i, item in enumerate(results, 1):
            ref = f"G{i}"
            link = item.get("link") or ""
            when = item.get("date") or ""
            lines.append(f"[{ref}] {item.get('title') or ''}{' (' + when + ')' if when else ''} — {link}"
                         + (f"\n    {item['snippet']}" if item.get("snippet") else ""))
            sources.append({"type": "web", "ref": ref, "title": item.get("title") or link, "url": link,
                            "detail": f"Google search · {item.get('source') or item.get('displayed_link') or ''}".strip(" ·"),
                            "live": True})
        if not lines:
            return None
        return Section(f"Live Google search results (SerpApi, query: \"{query}\"; cite as [G1], [G2] ...)",
                       lines, sources)

    def trends(self, question: str, stop: set[str]) -> Section | None:
        if not self.serpapi_key:
            return None
        text = clean_query(question)
        parts = [p for p in re.split(r"\s+(?:vs\.?|versus|or|ya|aur|and)\s+|,", text, flags=re.I) if p.strip()]
        terms = [" ".join(keywords(p, stop, 3)) for p in parts] if len(parts) > 1 else [" ".join(keywords(text, stop, 3))]
        terms = [t for t in terms if t][:5]
        if not terms:
            return self._trending_now()
        if all(set(t.lower().split()) <= GENERIC_TERMS for t in terms):
            terms = DEFAULT_COMPANIES  # "which shipping company is trending": compare the big couriers
        return self._interest(terms)

    def _interest(self, terms: list[str]) -> Section | None:
        data = self._serpapi({"engine": "google_trends", "q": ",".join(terms), "geo": "IN", "date": "today 1-m",
                              "data_type": "TIMESERIES"}, TRENDS_CACHE)
        timeline = (data.get("interest_over_time") or {}).get("timeline_data") or []
        if not timeline:
            return None
        lines = ["Google Trends interest over the last 30 days in India (0-100, 100 = peak popularity):",
                 "| Date | " + " | ".join(terms) + " |", "|---|" + "---|" * len(terms)]
        step = max(1, len(timeline) // 10)
        for point in timeline[::step] + ([timeline[-1]] if (len(timeline) - 1) % step else []):
            values = {v.get("query"): v.get("extracted_value") for v in point.get("values") or []}
            lines.append(f"| {point.get('date')} | " + " | ".join(str(values.get(t, "")) for t in terms) + " |")
        for t in terms:
            series = [next((v.get("extracted_value") for v in p.get("values") or [] if v.get("query") == t), 0) or 0
                      for p in timeline]
            if series:
                lines.append(f"{t}: average {sum(series) / len(series):.0f}, latest {series[-1]}, peak {max(series)}")
        url = "https://trends.google.com/trends/explore?geo=IN&date=today%201-m&q=" + ",".join(terms).replace(" ", "%20")
        return Section("Live Google Trends (SerpApi; cite as [T1])", lines,
                       [{"type": "web", "ref": "T1", "title": "Google Trends: " + ", ".join(terms), "url": url,
                         "detail": "Interest over the last 30 days, India", "live": True}])

    def _trending_now(self) -> Section | None:
        data = self._serpapi({"engine": "google_trends_trending_now", "geo": "IN", "hours": 24}, TRENDS_CACHE)
        items = data.get("trending_searches") or []
        if not items:
            return None
        lines = ["Trending searches in India in the last 24 hours:",
                 "| # | Search | Volume | Increase | Category |", "|---|---|---|---|---|"]
        for i, item in enumerate(items[:15], 1):
            cats = ", ".join(c.get("name", "") for c in item.get("categories") or [] if isinstance(c, dict))
            lines.append(f"| {i} | {item.get('query')} | {item.get('search_volume') or ''} | "
                         f"{item.get('increase_percentage') or ''}% | {cats} |")
        return Section("Live Google Trends (SerpApi; cite as [T1])", lines,
                       [{"type": "web", "ref": "T1", "title": "Google Trends: trending now in India",
                         "url": "https://trends.google.com/trending?geo=IN", "detail": "Last 24 hours", "live": True}])
