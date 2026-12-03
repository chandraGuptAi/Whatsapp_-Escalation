"""AI chat live data: weather (Open-Meteo), news, Google search and trends routing; the 0-token weather answer
and the weather section added to the AI prompt. The Open-Meteo API is faked (no network)."""
from __future__ import annotations

from app.modules.ai_chat import erp_service, live

from .test_ai_chat import fake_provider, wait
from .test_core import client, ingest  # noqa: F401  (fixture re-export)

PLACES = {"mumbai": {"name": "Mumbai", "admin1": "Maharashtra", "country": "India", "country_code": "IN",
                     "feature_code": "PPLA", "latitude": 19.07, "longitude": 72.88},
          "new delhi": {"name": "New Delhi", "admin1": "Delhi", "country": "India", "country_code": "IN",
                        "feature_code": "PPLC", "latitude": 28.61, "longitude": 77.21}}


class FakeClient(live.Client):
    def __init__(self):
        super().__init__()
        self.geocoded = []

    def geocode(self, name):
        self.geocoded.append(name)
        return PLACES.get(name.lower())

    def forecast(self, lat, lon):
        return {"current": {"temperature_2m": 30.1, "apparent_temperature": 33.0, "relative_humidity_2m": 70,
                            "precipitation": 1.2, "weather_code": 63, "wind_speed_10m": 12.0},
                "daily": {"time": ["2026-12-01", "2026-12-02", "2026-12-03"], "weather_code": [63, 3, 0],
                          "temperature_2m_min": [24, 23, 22], "temperature_2m_max": [31, 32, 33],
                          "precipitation_probability_max": [80, 20, 0], "precipitation_sum": [12.5, 0.4, 0]}}


def test_detects_weather_questions_and_places():
    assert live.is_weather_question("delhi me aaj baarish hogi kya")
    assert live.is_weather_question("weather in Pune tomorrow")
    assert not live.is_weather_question("AWB 12345678 ka status kya hai?")
    assert not live.needs_ai("mumbai ka mausam kaisa hai")
    assert live.needs_ai("mumbai me baarish se delay escalations badhi kya")
    assert live.place_candidates("kal Bangalore me temperature kitna rahega") == ["Bengaluru"]
    assert live.place_candidates("weather in New York tomorrow")[0] == "New York"
    assert live.place_candidates("aaj mausam kaisa hai") == []


def test_fetch_uses_default_place_and_asked_day():
    fake = FakeClient()
    w = live.fetch_weather("kal mausam kaisa rahega", fake, "New Delhi")
    assert w.place.startswith("New Delhi") and w.day_index == 1
    text = live.render_answer("kal mausam kaisa rahega", w)
    assert "**Kal:** Overcast" in text and "[W1]" in text


def test_weather_only_question_needs_no_ai_call(client, monkeypatch):
    r = client.app.state.runtime
    sent = []
    fake_provider(r, sent)
    monkeypatch.setitem(erp_service._weather_clients, r.settings.open_meteo_api_key, FakeClient())
    chat = client.post("/ai-chat/conversations", json={"scope": {"days": 7}}).json()
    asked = client.post(f"/ai-chat/conversations/{chat['id']}/messages",
                        json={"content": "mumbai me aaj baarish hogi kya?"}).json()
    answer = wait(client, asked["answer"]["id"])
    assert answer["status"] == "complete" and not sent
    assert "Mumbai, Maharashtra" in answer["content"] and "Baarish ki achhi sambhavna hai" in answer["content"]
    assert answer["sources"][0]["ref"] == "W1"


def test_weather_with_escalation_question_goes_to_ai_with_weather(client, monkeypatch):
    ingest(client)
    r = client.app.state.runtime
    sent = []
    fake_provider(r, sent)
    monkeypatch.setitem(erp_service._weather_clients, r.settings.open_meteo_api_key, FakeClient())
    chat = client.post("/ai-chat/conversations", json={"scope": {"groupIds": ["test@g.us"], "days": 7}}).json()
    asked = client.post(f"/ai-chat/conversations/{chat['id']}/messages",
                        json={"content": "Mumbai me baarish se delay escalations badhi kya?"}).json()
    answer = wait(client, asked["answer"]["id"])
    assert answer["status"] == "complete" and len(sent) == 1
    assert "## Live weather (Open-Meteo" in sent[0][1] and "Mumbai, Maharashtra" in sent[0][1]
    assert any(s["ref"] == "W1" for s in answer["sources"])


def test_weather_failure_falls_back_to_normal_answer(client, monkeypatch):
    ingest(client)
    r = client.app.state.runtime
    sent = []
    fake_provider(r, sent)

    class Broken(FakeClient):
        def forecast(self, lat, lon):
            raise TimeoutError

    monkeypatch.setitem(erp_service._weather_clients, r.settings.open_meteo_api_key, Broken())
    chat = client.post("/ai-chat/conversations", json={"scope": {"groupIds": ["test@g.us"], "days": 7}}).json()
    asked = client.post(f"/ai-chat/conversations/{chat['id']}/messages",
                        json={"content": "Mumbai me baarish se delay escalations badhi kya?"}).json()
    answer = wait(client, asked["answer"]["id"])
    assert answer["status"] == "complete" and len(sent) == 1 and "Live weather" not in sent[0][1]


# ------------------------------------------------------------------ news / Google search / trends

class FakeWeb(live.Web):
    def __init__(self):
        super().__init__("news-key", "serp-key")
        self.calls = []

    def news(self, question, stop):
        self.calls.append(("news", question))
        return live.Section("Live news (fake; cite as [N1], [N2] ...)",
                            ["[N1] 2026-12-01 · ET · Delhivery wins arbitration — https://example.com/a",
                             "[N2] 2026-11-30 · Mint · Something else — https://example.com/b"],
                            [{"type": "web", "ref": "N1", "title": "Delhivery wins arbitration",
                              "url": "https://example.com/a", "live": True},
                             {"type": "web", "ref": "N2", "title": "Something else", "url": "https://example.com/b",
                              "live": True}])

    def google(self, question):
        self.calls.append(("google", question))
        return None

    def trends(self, question, stop):
        self.calls.append(("trends", question))
        return None


def test_routes_questions_to_live_sources():
    cases = {"aaj ki top news batao": {"news"}, "Delhivery ke baare me news": {"news"},
             "gold price today": {"search"}, "google pe search karo Shiprocket funding": {"search"},
             "google trends Delhivery vs Shiprocket": {"trends"}, "aaj kya trending hai": {"trends"},
             "AWB 12345678 ka status kya hai?": set(), "latest escalations batao": set(),
             "escalation trend kya hai is hafte": set(), "AWB 12345678 search karo": set(),
             "hamare groups pe courier strike ki news ka asar": {"news"}}
    for question, expected in cases.items():
        assert live.intents(question, live.needs_data(question)) == expected, question


def test_search_query_never_carries_private_values():
    from app.modules.ai_chat import web
    assert web.clean_query("call 9876543210 about AWB 12345678 x@y.com courier") == "call about AWB courier"
    assert web.keywords("hamare groups pe courier strike ki news ka asar", live.STOP) == ["courier", "strike"]


def test_live_sources_follow_citations():
    data = live.Live(sections=[FakeWeb().news("x", live.STOP)])
    assert [s["ref"] for s in data.sources("Delhivery won [N1].")] == ["N1"]
    assert [s["ref"] for s in data.sources("no citations")] == ["N1", "N2"]


def test_news_question_is_answered_from_live_data_without_whatsapp_context(client, monkeypatch):
    ingest(client)
    r = client.app.state.runtime
    sent = []

    def generate(system, user, meta):
        sent.append(user)
        from app.core.ai.erp_provider import request_options
        request_options.get()["usage"] = dict(input_tokens=900, output_tokens=100, estimated_cost_usd=0.0005,
                                              model_name="fake-model")
        return "Delhivery ne arbitration jeeta [N1]: [Delhivery wins arbitration](https://example.com/a)"
    r.provider.generate = generate
    fake = FakeWeb()
    monkeypatch.setitem(erp_service._webs, (r.settings.newsapi_key, r.settings.serpapi_key), fake)
    chat = client.post("/ai-chat/conversations", json={"scope": {"groupIds": ["test@g.us"], "days": 7}}).json()
    asked = client.post(f"/ai-chat/conversations/{chat['id']}/messages",
                        json={"content": "Delhivery ke baare me latest news batao"}).json()
    answer = wait(client, asked["answer"]["id"])
    assert answer["status"] == "complete" and fake.calls == [("news", "Delhivery ke baare me latest news batao")]
    assert "Live news" in sent[0] and "Database statistics" not in sent[0]   # no WhatsApp data sent
    assert [s["ref"] for s in answer["sources"]] == ["N1"]


def test_escalation_question_does_not_search_the_web(client, monkeypatch):
    ingest(client)
    r = client.app.state.runtime
    sent = []
    fake_provider(r, sent)
    fake = FakeWeb()
    monkeypatch.setitem(erp_service._webs, (r.settings.newsapi_key, r.settings.serpapi_key), fake)
    chat = client.post("/ai-chat/conversations", json={"scope": {"groupIds": ["test@g.us"], "days": 7}}).json()
    asked = client.post(f"/ai-chat/conversations/{chat['id']}/messages",
                        json={"content": "AWB 12345678 search karo, latest status?"}).json()
    assert wait(client, asked["answer"]["id"])["status"] == "complete"
    assert fake.calls == [] and "Live" not in sent[0][1]


# ------------------------------------------------------------------ Gemini + Google Search grounding

class _Resp:
    def __init__(self, data):
        self._data = data

    def raise_for_status(self):
        pass

    def json(self):
        return self._data


def test_gemini_grounding_is_primary_and_sends_only_the_clean_query(monkeypatch):
    from app.modules.ai_chat import web as web_module
    sent = {}

    def post(url, json=None, headers=None, timeout=None):
        sent["body"] = json
        return _Resp({"candidates": [{"content": {"parts": [{"text": "Gold is Rs 75,000 per 10g."}]},
                                      "groundingMetadata": {"groundingChunks": [
                                          {"web": {"uri": "https://example.com/gold", "title": "Gold rate"}}]}}]})

    monkeypatch.setattr(web_module.httpx, "post", post)
    w = live.Web(gemini_key="k", gemini_model="gemini-x")
    data = live.gather("gold price today 9876543210", {"search"}, None, w)
    assert "Gold is Rs 75,000" in data.prompt() and [s["ref"] for s in data.sources("")] == ["G1"]
    assert "9876543210" not in str(sent["body"]) and sent["body"]["tools"] == [{"google_search": {}}]


def test_gemini_failure_falls_back_to_legacy_sources(monkeypatch):
    class Fallback(FakeWeb):
        gemini_key = "k"

        def grounded(self, question):
            raise RuntimeError("boom")

    data = live.gather("aaj ki top news batao", {"news"}, None, Fallback())
    assert [s["ref"] for s in data.sources("")] == ["N1", "N2"]
