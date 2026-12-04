# Room risk (C3)

`GET /alerts/analytics/room-risk?classroom_id=&from=&to=` (admin, counselor, teacher;
super admins add `school_id=`).

## Formula

- Period: `from`..`to` (ISO date or datetime in the school's time zone, else Asia/Manila;
  a bare `to` date means the end of that day). The response includes `timezone`.
  Default: the last 7 days up to now. `from` must be before `to`.
- Counted: every alert in the period except `needs_review` ones.
- **Score = HIGH x 3 + MEDIUM x 2 + LOW x 1.**
- Thresholds are saved per school as points **per 7 days** (defaults: Watch 10, Action
  needed 25) and scaled to the period length: `threshold x period_days / 7`
  (e.g. 30 days: Watch 42.86, Action needed 107.14). Returned per room as
  `watch_threshold` / `action_threshold`.
- Level:
  - `action_needed` ("Action needed"): score >= action threshold, **or** any alert in the
    period was flagged `action_needed` by the edge (threat, self-harm, repeated HIGH);
  - `watch` ("Watch"): score >= watch threshold;
  - `normal` ("Normal"): otherwise.
- Trend: the same score over the previous period of the same length, ending where this one
  starts. `change = score - previous_score`; `change_percent` is null when the previous
  score is 0; `direction` is `up`, `down` or `same`.

Rooms are ranked: Action needed, then Watch, then Normal; higher score first within a level.
Inactive rooms appear only if they had alerts in either period.

## Scoping

Teacher: only assigned rooms (`classroom_id` of another room: 403). Admin/counselor: every
room in their school (another school's room or `school_id`: 403). Never across schools.

## Thresholds

`GET /school-settings` returns `risk_thresholds: {watch, action_needed}`.
`PATCH /school-settings` with `{"risk_thresholds": {"watch": 10, "action_needed": 25}}`:
admins (with any other setting) and counselors (only this field; anything else is 403).
`action_needed` must be greater than `watch` (422). Audit-logged as `UPDATE_SCHOOL_SETTINGS`.
Migration: `20261204_0027_add_room_risk_thresholds`.

## Response

```json
{
  "from": "...", "to": "...", "previous_from": "...", "previous_to": "...",
  "period_days": 7.0,
  "weights": {"HIGH": 3, "MEDIUM": 2, "LOW": 1},
  "thresholds": {"watch": 10, "action_needed": 25, "per_days": 7},
  "rooms": [{
    "classroom_id": "...", "classroom_name": "Classroom 2", "school_id": "...",
    "low": 1, "medium": 1, "high": 2, "total": 4,
    "action_needed": 0, "acknowledged": 1, "open": 3,
    "score": 9, "level": "normal", "level_label": "Normal",
    "watch_threshold": 10.0, "action_threshold": 25.0,
    "trend": {"previous_score": 3, "change": 6, "change_percent": 200.0, "direction": "up"}
  }]
}
```
`thresholds` is null only for a super admin looking across all schools.
