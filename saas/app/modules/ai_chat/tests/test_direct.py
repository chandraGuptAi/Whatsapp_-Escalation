"""Answers the database gives without AI, and which downloads an answer offers."""
from __future__ import annotations

from datetime import date, datetime, timezone

import pytest

from app.modules.ai_chat import direct

NOW = datetime(2026, 11, 27, 10, 0, tzinfo=timezone.utc)   # Fri 27 Nov 2026, 3:30 PM IST


@pytest.mark.parametrize("question, day", [
    ("kitne group hai jisme ajj msg aya hai", date(2026, 11, 27)),
    ("aaj kitne message aaye", date(2026, 11, 27)),
    ("26 nov 2026 ko kitne message aye the and group count", date(2026, 11, 26)),
    ("26th November ko kitne groups me message aaya", date(2026, 11, 26)),
    ("how many messages on Nov 25?", date(2026, 11, 25)),
    ("kal kitne msg aaye the", date(2026, 11, 26)),
    ("parso kitne groups me message aaya", date(2026, 11, 25)),
    ("24/11 ko kitne message", date(2026, 11, 24)),
    ("total messages on 2026-11-20", date(2026, 11, 20)),
    ("how many messages on 20 dec", date(2025, 12, 20)),        # a future date means last year
])
def test_simple_day_counts_are_answered_without_ai(question, day):
    assert direct.day_count_question(question, NOW) == day


@pytest.mark.parametrize("question", [
    "Summarise today's escalations across all groups",          # not a count
    "aaj kitne urgent escalations pending hai",                  # needs reading the messages
    "kal kitne NDR reattempt requests aaye",
    "Which team replies slowest?",
    "kitne group hai",                                           # no day
    "AWB 9123456789 ka status kya hai",
    "26 nov ko kya issues aaye the aur kitne pending hai",
])
def test_other_questions_go_to_the_ai(question):
    assert direct.day_count_question(question, NOW) is None


def test_count_answer_is_worded_like_the_question_with_a_late_sync_note():
    counted = direct.DayCount(day=date(2026, 11, 26), messages=518, groups=99, received=600, scope_groups=374,
                              top=[("Delhivery Escalations", 80), ("Blue Dart Ops", 40)])
    text = direct.render_day_count("26 nov ko kitne message aye the", counted, NOW)
    assert "**Thu 26 Nov 2026** ko **518 messages** aaye, **99 groups** me (kul 374 groups me se)." in text
    assert "| Delhivery Escalations | 80 |" in text and "| Baaki 97 groups | 398 |" in text
    assert "82 pehle ke din" in text
    english = direct.render_day_count("how many messages on 26 nov", counted, NOW)
    assert english.startswith("On **Thu 26 Nov 2026**, **518 messages** were sent in **99 groups**")


def test_empty_today_says_so_and_shows_the_latest_message():
    counted = direct.DayCount(day=date(2026, 11, 27), messages=0, groups=0, received=8936, scope_groups=374, top=[],
                              last_message_at=datetime(2026, 11, 26, 12, 0, tzinfo=timezone.utc))
    text = direct.render_day_count("aaj kitne group me msg aaya", counted, NOW)
    assert "kisi bhi group me message nahi aaya" in text
    assert "8,936 messages receive kiye" in text and "Aakhri message: 26 Nov 05:30 PM." in text


def test_groups_are_found_by_their_distinctive_words():
    from app.modules.ai_chat.retrieval import named_groups

    groups = ["Healthbridge Lifescience 🤝🤝 Bigship 🚚", "Bigship 🤝 Nutrakem", "Plant-bigship",
              "KAM (FitTrip + Bigship)", "Bigship X MOQMART"]
    find = lambda q: named_groups(groups, q, lambda g: g)
    assert find("Healthbridge Lifescience 🤝🤝 Bigship 🚚 create a today report of this group") == [groups[0]]
    assert find("healthbridge lifescience ki report") == [groups[0]]
    assert find("nutrakem me kya pending hai") == [groups[1]]
    assert find("moqmart group summary") == [groups[4]]
    assert find("Summarise today's escalations across all groups") == []      # "bigship"/"group" alone match none
    assert find("plant me kitne message") == [groups[2]]                      # "Plant-bigship" by its one real word
    assert find("fit trip ka status") == []                                   # "FitTrip" is one word in the name


@pytest.mark.parametrize("question, mode, formats", [
    ("Summarise today's escalations", "answer", []),
    ("kitne group me aaj message aaya", "answer", []),
    ("weekly report banao", "answer", ["xlsx", "pdf", "docx"]),
    ("Draft a weekly escalation report", "report", ["xlsx", "pdf", "docx"]),
    ("report banao aur pdf me do", "answer", ["pdf"]),
    ("NDR list excel me chahiye", "answer", ["xlsx"]),
    ("word aur pdf dono do", "report", ["pdf", "docx"]),
])
def test_downloads_only_when_asked(question, mode, formats):
    assert direct.requested_exports(question, mode) == formats
