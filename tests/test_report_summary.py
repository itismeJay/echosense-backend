"""GET /reports/summary and /reports/export (C5)."""

import json
from datetime import date, datetime, timedelta, timezone
from io import BytesIO
from zoneinfo import ZoneInfo

import pytest
from openpyxl import load_workbook
from pypdf import PdfReader

from app.database import AsyncSessionLocal
from app.models.alert import Alert
from app.services.report_summary import date_range_label, resolve_report_period
from tests.conftest import auth_headers
from tests.test_multi_room_management import rooms  # noqa: F401

SUMMARY = "/reports/summary"
EXPORT = "/reports/export"
NOV = {"period": "monthly", "from": "2026-11-01"}


def _alert(school, room, severity, when, *, words=(), cats=(), **extra):
    alert = Alert(
        school_id=school,
        classroom_id=room,
        severity=severity,
        confidence=0.9,
        duration=1.0,
        language="ceb",
        detected_words=json.dumps(list(words)),
        categories=json.dumps(list(cats)),
        transcribed_text="SECRET TRANSCRIPT Juan",
        **extra,
    )
    alert.created_at = when
    return alert


def _at(day, hour=3):
    return datetime(2026, 11, day, hour, tzinfo=timezone.utc)


@pytest.fixture
async def seeded(rooms):  # noqa: F811
    a, a101, a102, b, b201 = (
        rooms["alpha"],
        rooms["a101"],
        rooms["a102"],
        rooms["beta"],
        rooms["b201"],
    )
    async with AsyncSessionLocal() as session:
        session.add_all(
            [
                # A101, Nov 2 (Mon) and Nov 3: 2 HIGH, 1 MEDIUM, 1 LOW
                _alert(a, a101, "HIGH", _at(2), words=["yawa"], cats=["insult"], status="reviewed"),
                _alert(
                    a,
                    a101,
                    "HIGH",
                    _at(3),
                    words=["yawa", "buang"],
                    cats=["insult"],
                    action_needed=True,
                ),
                _alert(a, a101, "MEDIUM", _at(3), words=["buang"], cats=["teasing"]),
                _alert(a, a101, "LOW", _at(20), words=["gago"]),
                _alert(a, a101, "HIGH", _at(3), words=["yawa"], needs_review=True),
                # October (previous period for the monthly report): 1 LOW
                _alert(a, a101, "LOW", datetime(2026, 10, 15, tzinfo=timezone.utc)),
                # A102: 3 HIGH in November
                *[_alert(a, a102, "HIGH", _at(10), words=["bogo"]) for _ in range(3)],
                # School beta
                _alert(b, b201, "HIGH", _at(3), words=["pisti"]),
            ]
        )
        await session.commit()
    return rooms


MANILA = ZoneInfo("Asia/Manila")


def test_period_resolution_and_labels():
    today = date(2026, 11, 22)
    daily = resolve_report_period("daily", None, None, MANILA, today)
    assert daily.start == datetime(2026, 11, 21, 16, tzinfo=timezone.utc)  # Manila midnight
    assert (daily.start.date(), daily.end.date()) == (today, today)
    weekly = resolve_report_period("weekly", None, None, MANILA, today)  # Sunday
    assert (weekly.start.date(), weekly.end.date()) == (date(2026, 11, 16), today)
    monthly = resolve_report_period("monthly", "2026-11-14", None, MANILA, today)
    assert (monthly.start.date(), monthly.end.date()) == (date(2026, 11, 1), date(2026, 11, 30))
    feb = resolve_report_period("monthly", None, "2028-02-03", MANILA, today)
    assert feb.end.date() == date(2028, 2, 29)
    assert date_range_label(date(2026, 11, 1), date(2026, 11, 30)) == "Nov 1-30, 2026"
    assert date_range_label(date(2026, 11, 22), date(2026, 11, 22)) == "Nov 22, 2026"
    assert date_range_label(date(2026, 10, 28), date(2026, 11, 3)) == "Oct 28 - Nov 3, 2026"


@pytest.mark.asyncio
async def test_teacher_monthly_report_matches_alerts(client, seeded):
    response = await client.get(SUMMARY, params=NOV, headers=auth_headers(seeded["alpha_staff"]))
    assert response.status_code == 200, response.text
    body = response.json()
    assert body["title"] == "EchoSense Report: Classroom A101, Nov 1-30, 2026"
    assert body["summary_line"] == "2 HIGH, 1 MEDIUM, 1 LOW"
    assert (body["audience"], body["scope"]) == ("teacher", "room")
    totals = body["totals"]
    assert (totals["high"], totals["medium"], totals["low"], totals["total"]) == (2, 1, 1, 4)
    assert (totals["action_needed"], totals["acknowledged"], totals["open"]) == (1, 1, 3)
    assert totals["score"] == 9
    assert totals["risk_level"] == "action_needed"  # an action_needed alert
    assert totals["trend"]["previous_score"] == 1
    assert [(w["word"], w["count"]) for w in body["top_words"]] == [
        ("buang", 2),
        ("yawa", 2),
        ("gago", 1),
    ]
    assert body["categories"] == {"insult": 2, "teasing": 1}
    assert body["trend_granularity"] == "week"
    assert [b["label"] for b in body["trend"]][:2] == ["Nov 1-7, 2026", "Nov 8-14, 2026"]
    assert sum(b["total"] for b in body["trend"]) == 4
    assert body["trend"][0]["high"] == 2
    assert body["per_room"] is None
    assert "SECRET" not in response.text and "Juan" not in response.text


@pytest.mark.asyncio
async def test_counselor_report_is_whole_school_with_ranked_rooms(client, seeded):
    response = await client.get(
        SUMMARY, params=NOV, headers=auth_headers(seeded["alpha_counselor"])
    )
    body = response.json()
    assert (body["audience"], body["scope"]) == ("school", "school")
    assert body["title"] == "EchoSense Report: School Alpha (all classrooms), Nov 1-30, 2026"
    assert body["summary_line"] == "5 HIGH, 1 MEDIUM, 1 LOW"
    assert [r["classroom_name"] for r in body["per_room"]] == ["Classroom A101", "Classroom A102"]
    assert [r["level"] for r in body["per_room"]] == ["action_needed", "normal"]
    assert body["per_room"][1]["score"] == 9
    assert body["rooms_by_level"] == {"action_needed": 1, "watch": 0, "normal": 1}
    assert "pisti" not in response.text  # other school


@pytest.mark.asyncio
async def test_each_period(client, seeded):
    headers = auth_headers(seeded["alpha_admin"])
    daily = await client.get(
        SUMMARY, params={"period": "daily", "from": "2026-11-03"}, headers=headers
    )
    assert daily.json()["summary_line"] == "1 HIGH, 1 MEDIUM, 0 LOW"
    assert len(daily.json()["trend"]) == 1
    weekly = await client.get(
        SUMMARY, params={"period": "weekly", "to": "2026-11-04"}, headers=headers
    )
    assert weekly.json()["summary_line"] == "2 HIGH, 1 MEDIUM, 0 LOW"
    assert weekly.json()["trend_granularity"] == "day"
    assert [b["label"] for b in weekly.json()["trend"]][0] == "Nov 2, 2026"
    assert len(weekly.json()["trend"]) == 7
    custom = await client.get(
        SUMMARY,
        params={"period": "custom", "from": "2026-11-09", "to": "2026-11-20"},
        headers=headers,
    )
    assert custom.json()["summary_line"] == "3 HIGH, 0 MEDIUM, 1 LOW"
    assert len(custom.json()["trend"]) == 12
    missing = await client.get(SUMMARY, params={"period": "custom"}, headers=headers)
    bad = await client.get(SUMMARY, params={"period": "yearly"}, headers=headers)
    assert (missing.status_code, bad.status_code) == (422, 422)
    default = await client.get(SUMMARY, headers=headers)
    assert default.status_code == 200 and default.json()["period"] == "weekly"


@pytest.mark.asyncio
async def test_scoping(client, seeded):
    staff = auth_headers(seeded["alpha_staff"])
    other_room = await client.get(
        SUMMARY, params={"classroom_id": str(seeded["a102"])}, headers=staff
    )
    assert other_room.status_code in (403, 404)
    counselor = auth_headers(seeded["alpha_counselor"])
    other_school_room = await client.get(
        SUMMARY, params={"classroom_id": str(seeded["b201"])}, headers=counselor
    )
    other_school = await client.get(
        SUMMARY, params={"school_id": str(seeded["beta"])}, headers=counselor
    )
    assert (other_school_room.status_code, other_school.status_code) == (403, 403)
    export = await client.get(
        EXPORT, params={"classroom_id": str(seeded["b201"]), "format": "pdf"}, headers=counselor
    )
    assert export.status_code == 403
    one_room = await client.get(
        SUMMARY, params={**NOV, "classroom_id": str(seeded["a102"])}, headers=counselor
    )
    assert one_room.json()["summary_line"] == "3 HIGH, 0 MEDIUM, 0 LOW"
    assert one_room.json()["title"].startswith("EchoSense Report: Classroom A102,")


@pytest.mark.asyncio
async def test_pdf_export(client, seeded):
    response = await client.get(
        EXPORT, params={**NOV, "format": "pdf"}, headers=auth_headers(seeded["alpha_staff"])
    )
    assert response.status_code == 200, response.text
    assert response.headers["content-type"] == "application/pdf"
    assert "attachment" in response.headers["content-disposition"]
    assert (
        "echosense-report-classroom-a101-2026-11-01-to-2026-11-30.pdf"
        in (response.headers["content-disposition"])
    )
    assert response.content.startswith(b"%PDF")
    text = _pdf_text(response.content)
    assert "EchoSense Report: Classroom A101, Nov 1-30, 2026" in text
    assert "2 HIGH, 1 MEDIUM, 1 LOW" in text
    assert "Action needed" in text
    assert "SECRET" not in text


@pytest.mark.asyncio
async def test_xlsx_export_teacher_and_counselor(client, seeded):
    teacher = await client.get(
        EXPORT, params={**NOV, "format": "xlsx"}, headers=auth_headers(seeded["alpha_staff"])
    )
    assert teacher.status_code == 200
    book = load_workbook(BytesIO(teacher.content))
    assert book.sheetnames == ["Summary", "Per week", "Top words"]
    summary = {row[0]: row[1] for row in book["Summary"].iter_rows(values_only=True)}
    assert (summary["HIGH"], summary["MEDIUM"], summary["LOW"]) == (2, 1, 1)
    assert summary["Summary"] == "2 HIGH, 1 MEDIUM, 1 LOW"

    counselor = await client.get(
        EXPORT,
        params={"period": "weekly", "from": "2026-11-02", "format": "xlsx"},
        headers=auth_headers(seeded["alpha_counselor"]),
    )
    book = load_workbook(BytesIO(counselor.content))
    assert book.sheetnames == ["Summary", "Per day", "Top words", "Per room"]
    rooms_sheet = list(book["Per room"].iter_rows(values_only=True))
    assert [row[0] for row in rooms_sheet[1:]] == ["Classroom A101", "Classroom A102"]
    bad = await client.get(
        EXPORT, params={"format": "docx"}, headers=auth_headers(seeded["alpha_counselor"])
    )
    assert bad.status_code == 422


def _pdf_text(content: bytes) -> str:
    reader = PdfReader(BytesIO(content))
    return " ".join(page.extract_text() for page in reader.pages)


async def _add(alert):
    async with AsyncSessionLocal() as session:
        session.add(alert)
        await session.commit()


@pytest.mark.asyncio
async def test_days_follow_manila_time(client, rooms):  # noqa: F811
    # 07:00 Manila on Nov 3 is 23:00 UTC on Nov 2.
    seven_am = datetime(2026, 11, 3, 7, tzinfo=MANILA)
    await _add(_alert(rooms["alpha"], rooms["a101"], "HIGH", seven_am, words=["yawa"]))
    headers = auth_headers(rooms["alpha_counselor"])

    nov3 = await client.get(
        SUMMARY, params={"period": "daily", "from": "2026-11-03"}, headers=headers
    )
    nov2 = await client.get(
        SUMMARY, params={"period": "daily", "from": "2026-11-02"}, headers=headers
    )
    assert nov3.json()["summary_line"] == "1 HIGH, 0 MEDIUM, 0 LOW"
    assert nov3.json()["timezone"] == "Asia/Manila"
    assert nov3.json()["from"].startswith("2026-11-03T00:00:00+08:00")
    assert nov2.json()["summary_line"] == "0 HIGH, 0 MEDIUM, 0 LOW"

    week = await client.get(
        SUMMARY, params={"period": "weekly", "from": "2026-11-03"}, headers=headers
    )
    assert [b["total"] for b in week.json()["trend"]][:3] == [0, 1, 0]  # Mon 2, Tue 3, Wed 4
    assert week.json()["trend"][1]["label"] == "Nov 3, 2026"

    risk = await client.get(
        "/alerts/analytics/room-risk",
        params={"from": "2026-11-03", "to": "2026-11-03"},
        headers=headers,
    )
    assert risk.json()["timezone"] == "Asia/Manila"
    assert {r["classroom_name"]: r["high"] for r in risk.json()["rooms"]}["Classroom A101"] == 1

    words = await client.get(
        "/alerts/analytics/top-words",
        params={"from": "2026-11-03", "to": "2026-11-03"},
        headers=headers,
    )
    assert words.json()["total_alerts"] == 1
    before = await client.get(
        "/alerts/analytics/top-words",
        params={"from": "2026-11-02", "to": "2026-11-02"},
        headers=headers,
    )
    assert before.json()["total_alerts"] == 0


@pytest.mark.asyncio
async def test_stored_school_timezone_wins(client, rooms):  # noqa: F811
    seven_am = datetime(2026, 11, 3, 7, tzinfo=MANILA)  # Nov 2, 23:00 UTC
    await _add(_alert(rooms["alpha"], rooms["a101"], "HIGH", seven_am))
    admin = auth_headers(rooms["alpha_admin"])
    hours = {"enabled": False, "weekdays": [1], "start": "07:00", "end": "17:00", "timezone": "UTC"}
    changed = await client.patch("/school-settings", json={"school_hours": hours}, headers=admin)
    assert changed.status_code == 200
    nov2 = await client.get(
        SUMMARY, params={"period": "daily", "from": "2026-11-02"}, headers=admin
    )
    assert nov2.json()["timezone"] == "UTC"
    assert nov2.json()["summary_line"] == "1 HIGH, 0 MEDIUM, 0 LOW"


@pytest.mark.asyncio
async def test_today_summary_uses_manila_day(client, rooms):  # noqa: F811
    today = datetime.now(MANILA).date()
    just_after_midnight = datetime.combine(today, datetime.min.time(), tzinfo=MANILA) + timedelta(
        minutes=30
    )  # still "yesterday" in UTC
    await _add(_alert(rooms["alpha"], rooms["a101"], "HIGH", just_after_midnight))
    await _add(
        _alert(rooms["alpha"], rooms["a101"], "LOW", just_after_midnight - timedelta(hours=1))
    )
    response = await client.get(
        "/alerts/analytics/summary", headers=auth_headers(rooms["alpha_counselor"])
    )
    assert response.json()["today"]["total"] == 1
    assert response.json()["today"]["high"] == 1


def test_category_labels_from_severity_evidence():
    from app.services.word_counts import alert_categories, category_label, count_categories

    evidence = {
        "level": "HIGH",
        "reasons": ["term_category:direct_harassment"],
        "term_categories": {
            "direct_harassment": ["bogo ka"],
            "severe_direct_harassment": ["patyon"],
            "threat_like_phrase": ["patyon tika"],
        },
    }
    a = Alert(categories=None, severity_evidence=evidence)
    b = Alert(categories=json.dumps(["vulgar_insult", "shaming"]), severity_evidence=None)
    assert alert_categories(a) == ["harassment", "threat"]
    assert count_categories([a, b]) == {
        "harassment": 1,
        "insult": 1,
        "shaming": 1,
        "threat": 1,
    }
    assert category_label("self_harm_directive") == "self-harm"
    assert category_label("slur_or_extortion") == "slur"
    assert category_label("extortion") == "extortion"
    assert category_label("low_risk_monitored_term") == "profanity"
    assert category_label("name_calling_phrase") == "name calling"


@pytest.mark.asyncio
async def test_categories_from_evidence_in_summary_and_exports(client, rooms):  # noqa: F811
    evidence = {
        "level": "HIGH",
        "reasons": ["term_category:threat_like_phrase"],
        "term_categories": {"threat_like_phrase": ["patyon tika"], "direct_harassment": ["bogo"]},
    }
    await _add(_alert(rooms["alpha"], rooms["a101"], "HIGH", _at(4), severity_evidence=evidence))
    headers = auth_headers(rooms["alpha_counselor"])
    body = (await client.get(SUMMARY, params=NOV, headers=headers)).json()
    assert body["categories"] == {"harassment": 1, "threat": 1}

    pdf = await client.get(EXPORT, params={**NOV, "format": "pdf"}, headers=headers)
    text = _pdf_text(pdf.content)
    assert "No categories recorded" not in text
    assert "threat" in text and "harassment" in text

    xlsx = await client.get(EXPORT, params={**NOV, "format": "xlsx"}, headers=headers)
    rows = {
        r[0]: r[1]
        for r in load_workbook(BytesIO(xlsx.content))["Summary"].iter_rows(values_only=True)
    }
    assert rows["Category: threat"] == 1 and rows["Category: harassment"] == 1
