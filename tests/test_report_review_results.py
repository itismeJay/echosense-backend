"""Teacher review results in /reports/summary and the PDF/Excel exports, and the
export filename header exposed to browsers."""

from io import BytesIO

import pytest
from openpyxl import load_workbook

from app.database import AsyncSessionLocal
from tests.conftest import auth_headers
from tests.test_multi_room_management import rooms  # noqa: F401
from tests.test_report_summary import EXPORT, NOV, SUMMARY, _alert, _at, _pdf_text

OUTCOMES = ("confirmed", "false_alert", "joking", "misheard", "not_reviewed", "reviewed")


@pytest.fixture
async def reviewed(rooms):  # noqa: F811
    a, a101, a102, b, b201 = (rooms[k] for k in ("alpha", "a101", "a102", "beta", "b201"))
    rows = [
        # A101: 2 confirmed, 1 false alert, 1 joking, 1 misheard, 2 not reviewed.
        *[(a, a101, "confirmed_bullying")] * 2,
        (a, a101, "false_alert"),
        (a, a101, "joking_banter"),
        (a, a101, "misheard"),
        *[(a, a101, None)] * 2,
        # A102: 1 false alert. Beta: 3 false alerts (never in Alpha's reports).
        (a, a102, "false_alert"),
        *[(b, b201, "false_alert")] * 3,
    ]
    async with AsyncSessionLocal() as session:
        session.add_all(
            _alert(school, room, "HIGH", _at(5), review_outcome=outcome)
            for school, room, outcome in rows
        )
        # Outside the period: not counted.
        session.add(_alert(a, a101, "HIGH", _at(5).replace(month=10), review_outcome="misheard"))
        await session.commit()
    return rooms


def _counts(body):
    return tuple(body["review_results"][key] for key in OUTCOMES)


@pytest.mark.asyncio
async def test_review_results_are_counted_and_scoped(client, reviewed):
    teacher = await client.get(SUMMARY, params=NOV, headers=auth_headers(reviewed["alpha_staff"]))
    counselor = await client.get(
        SUMMARY, params=NOV, headers=auth_headers(reviewed["alpha_counselor"])
    )
    one_room = await client.get(
        SUMMARY,
        params={**NOV, "classroom_id": str(reviewed["a102"])},
        headers=auth_headers(reviewed["alpha_counselor"]),
    )
    beta = await client.get(SUMMARY, params=NOV, headers=auth_headers(reviewed["beta_admin"]))

    assert teacher.status_code == 200, teacher.text
    assert _counts(teacher.json()) == (2, 1, 1, 1, 2, 5)
    assert teacher.json()["review_results"]["false_alert_rate"] == 0.4  # (1 + 1) / 5
    assert _counts(counselor.json()) == (2, 2, 1, 1, 2, 6)
    assert counselor.json()["review_results"]["false_alert_rate"] == 0.5  # (2 + 1) / 6
    assert _counts(one_room.json()) == (0, 1, 0, 0, 0, 1)
    assert one_room.json()["review_results"]["false_alert_rate"] == 1.0
    assert _counts(beta.json()) == (0, 3, 0, 0, 0, 3)


@pytest.mark.asyncio
async def test_rate_is_null_when_nothing_was_reviewed(client, rooms):  # noqa: F811
    response = await client.get(SUMMARY, params=NOV, headers=auth_headers(rooms["alpha_staff"]))

    assert response.json()["review_results"] == {
        "confirmed": 0,
        "false_alert": 0,
        "joking": 0,
        "misheard": 0,
        "not_reviewed": 0,
        "reviewed": 0,
        "false_alert_rate": None,
    }


@pytest.mark.asyncio
async def test_exports_include_review_results(client, reviewed):
    headers = auth_headers(reviewed["alpha_staff"])
    pdf = await client.get(EXPORT, params={**NOV, "format": "pdf"}, headers=headers)
    xlsx = await client.get(EXPORT, params={**NOV, "format": "xlsx"}, headers=headers)

    text = _pdf_text(pdf.content)
    assert "Teacher review results" in text
    assert "False-alert rate" in text and "40.0%" in text
    summary = {
        row[0]: row[1]
        for row in load_workbook(BytesIO(xlsx.content))["Summary"].iter_rows(values_only=True)
    }
    assert summary["Review: Confirmed"] == 2
    assert summary["Review: False alert"] == 1
    assert summary["Review: Joking"] == 1
    assert summary["Review: Misheard"] == 1
    assert summary["Review: Not reviewed"] == 2
    assert summary["Review: Reviewed"] == 5
    assert summary["Review: False-alert rate"] == "40.0%"


@pytest.mark.asyncio
async def test_content_disposition_is_exposed_to_browsers(client, rooms):  # noqa: F811
    response = await client.get(
        EXPORT,
        params={**NOV, "format": "pdf"},
        headers={
            **auth_headers(rooms["alpha_staff"]),
            "Origin": "https://echosense-frontend.vercel.app",
        },
    )

    assert response.status_code == 200
    assert "content-disposition" in response.headers["access-control-expose-headers"].lower()
