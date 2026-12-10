"""Live data for AI chat: weather from Open-Meteo (https://open-meteo.com), and the question router
for news / Google search / Google Trends (fetched in web.py).

A weather question ("delhi me aaj baarish hogi?", "weather in Pune tomorrow") is detected here, the
place is found with the Open-Meteo geocoding API and the current weather plus a 3-day forecast is
fetched. A question only about weather is answered from a template (no AI call, 0 tokens); a question
that also asks about the escalation data gets the weather as an extra prompt section, cited as [W1].

Only the place name leaves the service: never message text, names or AWBs.
The free API needs no key (non-commercial use); set OPEN_METEO_API_KEY to use the paid
customer-api endpoints.
"""
from __future__ import annotations

import logging
import re
import unicodedata
import threading
import time
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass, field

import httpx

from .web import Section, Web

logger = logging.getLogger("escalation_analyst.ai_chat.live")

WEATHER = re.compile(
    r"\b(weather|mausam|mausum|mosam|baarish|barish|barsat|rain\w*|temperature|tapman|garmi|"
    r"sardi|thand|thandi|forecast|humidity|humid|aandhi|andhi|storm\w*|cyclone|toofan|tufan|fog\w*|kohra|"
    r"dhund|snow\w*|barf|sunny|dhoop|monsoon|heatwave)\b", re.I)
# The question also asks about the escalation data: the AI must combine both.
ESCALATION = re.compile(
    r"\b(escalat\w*|group|groups|grp|awb|awbs|shipment\w*|pickup\w*|delivery|deliveries|delay\w*|ndr|rto|"
    r"cod|seller\w*|courier\w*|message\w*|msg\w*|complain\w*|issue\w*|pending|report|impact|affect\w*|asar)\b",
    re.I)
NEWS = re.compile(r"\b(news|khabar\w*|khabre\w*|samachar|headlines?|breaking|akhbar)\b", re.I)
TRENDS = re.compile(r"\b(trend|trends|trending|viral)\b", re.I)
SEARCH = re.compile(
    r"\b(google|search|internet|web|online|price|prices|keemat|kimat|daam|sensex|nifty|share price|stock price|"
    r"exchange rate|petrol|diesel|gold|silver|sona|chandi|score|latest)\b", re.I)
# Words that ask about the user's own WhatsApp data. With them, the web is used only when asked by name.
DATA = re.compile(
    r"\b(escalat\w*|group|groups|grp|awb|awbs|ndr|rto|seller\w*|message\w*|msg\w*|complain\w*|pending|"
    r"report|hamare|hamari|humare|humari|apne|apni|our)\b", re.I)
EXPLICIT_WEB = re.compile(r"\b(google|internet|web|online|news|khabar\w*|khabre\w*)\b", re.I)
TOMORROW = re.compile(r"\b(kal|kl|kall|tomorrow|tmrw|tomorow)\b", re.I)
DAY_AFTER = re.compile(r"\b(parso|parson|day after tomorrow)\b", re.I)
HINGLISH = re.compile(r"\b(kya|kaisa|kaisi|hai|hoga|hogi|me|mein|ka|ki|ke|aaj|kal|batao|mausam|baarish|barish)\b",
                      re.I)
# Words that are never the place name.
STOP = set("""
a an the is are was were be will would can could should do does did what whats what's how hows how's which
when where who why today tomorrow now right currently current please tell me show give about of in at for
on to and or with this that it there here my our your week weekend morning evening night tonight day days
next forecast weather temperature temp rain raining rainy rains humidity humid wind windy storm storms
stormy cyclone fog foggy snow snowing sunny hot cold heat heatwave monsoon like going expected chance any
aaj kal parso parson abhi abhi-abhi kya kaisa kaisi kaise kitna kitni kitne hai hain hoga hogi honge tha thi
the me mein mai main ka ki ke ko se par pe aur ya bhi batao bata bataye bataiye dikhao check karo kar
mausam mausum mosam baarish barish barsat tapman garmi sardi thand thandi aandhi andhi toofan tufan kohra
dhund barf hawa dhoop lu wala wali wale raha rahi rahe ho hua hui sakti sakta skti skta chalegi chalega
hogaa abhi-tak tak din raat subah shaam rahega rahegi rahenge chal chalo dekho jaankari
aj ajj aaj aajj aaja kl kall kaal parsoo parsu abi abhee kia kya kyaa h hy hain hei mausm mosum wether whether
""".split()) | {"?"}
WMO = {0: "Clear sky", 1: "Mainly clear", 2: "Partly cloudy", 3: "Overcast", 45: "Fog", 48: "Freezing fog",
       51: "Light drizzle", 53: "Drizzle", 55: "Heavy drizzle", 56: "Freezing drizzle", 57: "Freezing drizzle",
       61: "Light rain", 63: "Rain", 65: "Heavy rain", 66: "Freezing rain", 67: "Freezing rain",
       71: "Light snow", 73: "Snow", 75: "Heavy snow", 77: "Snow grains", 80: "Light showers", 81: "Showers",
       82: "Violent showers", 85: "Snow showers", 86: "Heavy snow showers", 95: "Thunderstorm",
       96: "Thunderstorm with hail", 99: "Thunderstorm with heavy hail"}
# Old or common names that the geocoder does not map to the Indian city.
ALIASES = {"bangalore": "Bengaluru", "bombay": "Mumbai", "calcutta": "Kolkata", "madras": "Chennai",
           "gurgaon": "Gurugram", "poona": "Pune", "baroda": "Vadodara", "mysore": "Mysuru",
           "trivandrum": "Thiruvananthapuram", "cochin": "Kochi", "banaras": "Varanasi", "benaras": "Varanasi",
           "allahabad": "Prayagraj", "vizag": "Visakhapatnam", "pondicherry": "Puducherry",
           "mangalore": "Mangaluru", "ncr": "New Delhi", "dilli": "Delhi", "bengaluru": "Bengaluru"}
MAX_GEOCODE = 3  # geocoding calls per question
CACHE_SECONDS = 900
TIMEOUT = 8.0


@dataclass
class Weather:
    place: str
    latitude: float
    longitude: float
    current: dict
    daily: list[dict] = field(default_factory=list)
    day_index: int = 0  # 0 today, 1 tomorrow, 2 day after (what the question asked about)

    def source(self) -> dict:
        return {"type": "web", "ref": "W1", "title": f"Open-Meteo weather: {self.place}",
                "url": f"https://open-meteo.com/en/docs#latitude={self.latitude}&longitude={self.longitude}",
                "detail": "Current weather and 3-day forecast (live)", "live": True}

    def prompt_section(self) -> str:
        c = self.current
        lines = [f"## Live weather (Open-Meteo, fetched now; cite as [W1]): {self.place}",
                 f"Now: {_desc(c.get('weather_code'))}, {c.get('temperature_2m')}°C (feels like "
                 f"{c.get('apparent_temperature')}°C), humidity {c.get('relative_humidity_2m')}%, "
                 f"rain {c.get('precipitation')} mm, wind {c.get('wind_speed_10m')} km/h",
                 "| Date | Weather | Min °C | Max °C | Rain chance % | Rain mm |", "|---|---|---|---|---|---|"]
        lines += [f"| {d['date']} | {_desc(d['code'])} | {d['min']} | {d['max']} | {d['rain_chance']} | {d['rain_mm']} |"
                  for d in self.daily]
        return "\n".join(lines)


def _desc(code) -> str:
    return WMO.get(int(code), "Unknown") if code is not None else "Unknown"


class Client:
    """Open-Meteo calls with a small in-memory cache (the same city is asked about many times)."""

    def __init__(self, api_key: str = "", timeout: float = TIMEOUT):
        self.api_key = api_key
        self.timeout = timeout
        self._cache: dict[str, tuple[float, object]] = {}
        self._lock = threading.Lock()

    def _get(self, url: str, params: dict) -> dict:
        if self.api_key:
            url = url.replace("://api.open-meteo.com", "://customer-api.open-meteo.com") \
                     .replace("://geocoding-api.open-meteo.com", "://customer-geocoding-api.open-meteo.com")
            params = {**params, "apikey": self.api_key}
        key = url + "?" + "&".join(f"{k}={v}" for k, v in sorted(params.items()))
        with self._lock:
            hit = self._cache.get(key)
            if hit and time.monotonic() - hit[0] < CACHE_SECONDS:
                return hit[1]
        response = httpx.get(url, params=params, timeout=self.timeout)
        response.raise_for_status()
        data = response.json()
        with self._lock:
            if len(self._cache) > 500:
                self._cache.clear()
            self._cache[key] = (time.monotonic(), data)
        return data

    def geocode(self, name: str) -> dict | None:
        data = self._get("https://geocoding-api.open-meteo.com/v1/search",
                         {"name": name, "count": 10, "language": "en", "format": "json"})
        places = [p for p in data.get("results") or [] if str(p.get("feature_code", "")).startswith("PPL")]
        if not places:
            return None
        # The geocoder also matches name prefixes ("ajj" -> "Ajjai"): a place named exactly like the word wins,
        # then India.
        exact = [p for p in places if same_name(p.get("name", ""), name)]
        pool = exact or places
        return next((p for p in pool if p.get("country_code") == "IN"), pool[0])

    def forecast(self, lat: float, lon: float) -> dict:
        return self._get("https://api.open-meteo.com/v1/forecast", {
            "latitude": lat, "longitude": lon, "timezone": "Asia/Kolkata", "forecast_days": 3,
            "current": "temperature_2m,apparent_temperature,relative_humidity_2m,precipitation,weather_code,"
                       "wind_speed_10m",
            "daily": "weather_code,temperature_2m_max,temperature_2m_min,precipitation_probability_max,"
                     "precipitation_sum"})


def is_weather_question(question: str) -> bool:
    return bool(WEATHER.search(question))


def needs_data(question: str) -> bool:
    """The question is (also) about the user's WhatsApp escalation data."""
    return bool(DATA.search(question)) or len(question.split()) > 25


def needs_ai(question: str) -> bool:
    """Weather plus logistics words or escalation data: let the AI combine them (no template answer)."""
    return bool(ESCALATION.search(question)) or needs_data(question)


def same_name(place: str, word: str) -> bool:
    """'Ajjāi' vs 'ajj': names compared without accents and case."""
    def plain(text: str) -> str:
        return "".join(c for c in unicodedata.normalize("NFKD", text) if not unicodedata.combining(c)).lower().strip()
    return plain(place) == plain(word)


def place_candidates(question: str) -> list[str]:
    """Words left after removing question and weather words, longest phrases first ("new delhi", "delhi")."""
    words = [w for w in re.findall(r"[a-zA-Z][a-zA-Z.\-]*", question)
             if w.lower() not in STOP and len(w) > 1 and not ESCALATION.fullmatch(w) and not WEATHER.fullmatch(w)]
    words = [ALIASES.get(w.lower(), w) for w in words]
    candidates: list[str] = []
    for size in (2, 1):
        for i in range(len(words) - size + 1):
            phrase = " ".join(words[i:i + size])
            if phrase.lower() not in {c.lower() for c in candidates}:
                candidates.append(phrase)
    return candidates[:6]


def fetch_weather(question: str, client: Client, default_place: str = "") -> Weather | None:
    place = None
    for candidate in place_candidates(question)[:MAX_GEOCODE]:
        found = client.geocode(candidate)
        if found and same_name(found.get("name", ""), candidate):
            place = found  # exact name: take it
            break
        place = place or found  # only a prefix match ("ajj" -> "Ajjai"): keep looking for an exact one
    if place is None and default_place:
        place = client.geocode(default_place)
    if place is None:
        return None
    data = client.forecast(place["latitude"], place["longitude"])
    d = data.get("daily") or {}
    daily = [{"date": day, "code": d["weather_code"][i], "min": d["temperature_2m_min"][i],
              "max": d["temperature_2m_max"][i], "rain_chance": d["precipitation_probability_max"][i],
              "rain_mm": d["precipitation_sum"][i]} for i, day in enumerate(d.get("time") or [])]
    name = ", ".join(x for x in (place.get("name"), place.get("admin1"), place.get("country")) if x)
    index = 2 if DAY_AFTER.search(question) else 1 if TOMORROW.search(question) else 0
    return Weather(name, place["latitude"], place["longitude"], data.get("current") or {}, daily,
                   min(index, max(len(daily) - 1, 0)))


def render_answer(question: str, w: Weather) -> str:
    """The reply for a question only about weather (no AI call)."""
    hindi = bool(HINGLISH.search(question))
    c = w.current
    day = w.daily[w.day_index] if w.daily else None
    labels = (["Aaj", "Kal", "Parso"] if hindi else ["Today", "Tomorrow", "Day after tomorrow"])
    lines = [f"### {w.place}"]
    if w.day_index == 0:
        lines.append((f"**Abhi:** {_desc(c.get('weather_code'))}, **{c.get('temperature_2m')}°C** "
                      f"(mehsoos {c.get('apparent_temperature')}°C), humidity {c.get('relative_humidity_2m')}%, "
                      f"hawa {c.get('wind_speed_10m')} km/h.") if hindi else
                     (f"**Now:** {_desc(c.get('weather_code'))}, **{c.get('temperature_2m')}°C** "
                      f"(feels like {c.get('apparent_temperature')}°C), humidity {c.get('relative_humidity_2m')}%, "
                      f"wind {c.get('wind_speed_10m')} km/h."))
    if day:
        rain = day["rain_chance"] or 0
        if hindi:
            verdict = ("Baarish ki achhi sambhavna hai" if rain >= 60 else "Baarish ho sakti hai" if rain >= 30
                       else "Baarish ki sambhavna kam hai")
            lines.append(f"**{labels[w.day_index]}:** {_desc(day['code'])}, {day['min']}–{day['max']}°C. "
                         f"{verdict} ({rain}%, {day['rain_mm']} mm).")
        else:
            verdict = ("Rain is likely" if rain >= 60 else "Rain is possible" if rain >= 30 else "Rain is unlikely")
            lines.append(f"**{labels[w.day_index]}:** {_desc(day['code'])}, {day['min']}–{day['max']}°C. "
                         f"{verdict} ({rain}%, {day['rain_mm']} mm).")
    lines += ["", "| Date | Weather | Min °C | Max °C | Rain chance | Rain |", "|---|---|---|---|---|---|"]
    lines += [f"| {d['date']} | {_desc(d['code'])} | {d['min']} | {d['max']} | {d['rain_chance']}% | {d['rain_mm']} mm |"
              for d in w.daily]
    return "\n".join(lines)


# ------------------------------------------------------------------ router


@dataclass
class Live:
    weather: Weather | None = None
    sections: list[Section] = field(default_factory=list)
    usage: list[dict] = field(default_factory=list)  # paid AI calls made while gathering (Gemini search)

    def __bool__(self) -> bool:
        return self.weather is not None or bool(self.sections)

    def prompt(self) -> str:
        parts = [self.weather.prompt_section()] if self.weather else []
        return "\n\n".join(parts + [s.text() for s in self.sections])

    def clean(self, reply: str) -> str:
        """The reply without live citations ([W1], [N2], [G1], [T1]) or links to the live items: web and
        weather sources are not shown to the user."""
        for source in (x for s in self.sections for x in s.sources):
            url = source.get("url")
            if url:
                reply = re.sub(r"\[([^\]]+)\]\(" + re.escape(url) + r"\)", r"\1", reply)
        reply = re.sub(r"[ \t]*\[[WNGT]\d+\](?:(?:,[ \t]*)?\[[WNGT]\d+\])*", "", reply)
        return re.sub(r"[ \t]+([.,;:!?])", r"\1", reply).strip()

    def sources(self, reply: str) -> list[dict]:
        """Live sources the reply cites; all of them when it cites none (they were its basis)."""
        every = ([self.weather.source()] if self.weather else []) + [x for s in self.sections for x in s.sources]
        cited = set(re.findall(r"\[([WNGT]\d+)\]", reply))
        chosen = [x for x in every if x["ref"] in cited]
        return chosen or every


def intents(question: str, data: bool) -> set[str]:
    found = set()
    if WEATHER.search(question):
        found.add("weather")
    if NEWS.search(question):
        found.add("news")
    elif TRENDS.search(question):
        found.add("trends")
    elif SEARCH.search(question) and "weather" not in found:
        found.add("search")
    if data:  # about our own data: no web unless asked by name ("google karo", "news")
        if not EXPLICIT_WEB.search(question):
            found -= {"news", "search"}
        if not re.search(r"\bgoogle trends?\b", question, re.I):
            found.discard("trends")
    return found


def gather(question: str, wanted: set[str], weather_client: Client | None, web: Web | None,
           default_place: str = "") -> Live:
    """Fetch every live source the question asks for, in parallel; a failing source is skipped."""
    jobs = {}
    if "weather" in wanted and weather_client is not None:
        jobs["weather"] = lambda: fetch_weather(question, weather_client, default_place)
    spent: list[dict] = []
    if web is not None:
        legacy = {}
        if "news" in wanted:
            legacy["news"] = lambda: web.news(question, STOP)
        if "trends" in wanted:
            legacy["trends"] = lambda: web.trends(question, STOP)
        if "search" in wanted:
            legacy["search"] = lambda: web.google(question)
        if "trends" in legacy and getattr(web, "gemini_key", ""):
            # Google Trends numbers exist only in SerpApi; Gemini cannot see them, so never let it replace them.
            jobs["trends"] = legacy.pop("trends")  # no Gemini fallback: it would invent a "trend"
        if legacy and getattr(web, "gemini_key", ""):
            def grounded_or_legacy() -> list:
                """Gemini + Google Search first; NewsAPI / SerpApi / Google News when it fails or is empty."""
                try:
                    section = web.grounded(question)
                    if section is not None and getattr(section, "usage", None):
                        spent.append(section.usage)
                    if section is not None and (section.answer or section.lines):
                        return [section]
                except Exception as exc:
                    logger.warning("Gemini grounding failed: %s: %s", type(exc).__name__, str(exc)[:200])
                out = []
                for name, job in legacy.items():
                    try:
                        value = job()
                    except Exception as exc:
                        logger.warning("Live %s failed: %s: %s", name, type(exc).__name__, str(exc)[:200])
                        continue
                    if value is not None:
                        out.append(value)
                return out
            jobs["web"] = grounded_or_legacy
        else:
            jobs.update(legacy)
    live = Live()
    if not jobs:
        return live
    with ThreadPoolExecutor(max_workers=len(jobs)) as pool:
        futures = {name: pool.submit(job) for name, job in jobs.items()}
    for name, future in futures.items():
        try:
            value = future.result()
        except Exception as exc:  # live data is extra: never fail the answer because of it
            logger.warning("Live %s failed: %s: %s", name, type(exc).__name__, str(exc)[:200])
            continue
        if value is None:
            continue
        if name == "weather":
            live.weather = value
        elif isinstance(value, list):
            live.sections.extend(value)
        else:
            live.sections.append(value)
    live.usage = spent
    return live
