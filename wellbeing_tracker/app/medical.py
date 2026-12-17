"""Medical: your health issues, things to bring up with a doctor, visits, vaccinations, records
(a glasses prescription, blood type) and procedures. Each is an item of one kind, optionally on a
part of the body. Only the person who added an item can see it.

Every field but the title is optional, so a quick note ("ask about my knee") is enough.
"""

from __future__ import annotations

import json
from datetime import date, datetime, timezone

from .db import NotFound
from .trackers import ValidationError

# kind -> the statuses it can have (first is the default). Kinds with no statuses have none.
KINDS: dict[str, list[str]] = {
    "issue": ["active", "managed", "resolved"],    # a condition, injury or symptom
    "ask": ["open", "done"],                       # something to bring up with a professional
    "visit": [],                                   # an appointment, past or coming up
    "vaccination": [],
    "allergy": ["active", "resolved"],
    "procedure": [],                               # an operation, scan or treatment
    "test": [],                                    # a test result
    "record": [],                                  # anything to keep: glasses prescription, blood type
}

# Parts of the body you can pin an item to. "-l" and "-r" are your own left and right.
SIDED = ["eye", "ear", "shoulder", "upper-arm", "elbow", "forearm", "hand", "hip", "thigh", "knee", "lower-leg",
         "foot", "chest-side", "buttock"]
REGIONS: set[str] = {
    "head", "face", "mouth", "nose", "neck", "throat", "chest", "heart", "abdomen", "pelvis",
    "upper-back", "lower-back", "mind", "skin", "whole-body",
} | {f"{part}-{side}" for part in SIDED for side in "lr"}

# Extra details each kind keeps (all short text unless listed below).
DETAILS: dict[str, set[str]] = {
    "issue": {"severity", "diagnosed_by", "meds"},
    "ask": {"about", "answer"},
    "visit": {"where", "time", "outcome"},
    "vaccination": {"dose_no", "batch", "where"},
    "allergy": {"reaction", "severity"},
    "procedure": {"where", "outcome"},
    "test": {"result", "range", "where"},
    "record": {"template", "rows", "glasses"},
}
GLASSES_KEYS = {f"{eye}_{k}" for eye in ("r", "l") for k in ("sph", "cyl", "axis", "add", "prism")} | {"pd", "type"}

FIELDS = ("kind", "title", "status", "region", "start_day", "end_day", "due_day", "who", "notes", "details", "pinned")


def _text(value, label: str, limit: int, required: bool = False) -> str | None:
    text = str(value).strip() if value not in (None, "") else ""
    if required and not text:
        raise ValidationError(f"{label} is needed")
    if len(text) > limit:
        raise ValidationError(f"{label} is too long (up to {limit} characters)")
    return text or None


def _day(value, label: str) -> str | None:
    if value in (None, ""):
        return None
    try:
        return date.fromisoformat(str(value)).isoformat()
    except ValueError:
        raise ValidationError(f"{label} must be a date") from None


def _details(kind: str, raw) -> dict:
    if raw in (None, ""):
        return {}
    if not isinstance(raw, dict):
        raise ValidationError("Details must be a set of fields")
    out: dict = {}
    for key, value in raw.items():
        if key not in DETAILS[kind] or value in (None, "", [], {}):
            continue
        if key == "meds":
            if not isinstance(value, list) or not all(isinstance(v, int) for v in value):
                raise ValidationError("Medications must be a list")
            out[key] = value[:20]
        elif key == "about":
            if not isinstance(value, int):
                raise ValidationError("About must be one of your health issues")
            out[key] = value
        elif key == "rows":
            if not isinstance(value, list):
                raise ValidationError("Rows must be a list")
            rows = []
            for r in value[:40]:
                if not isinstance(r, dict):
                    continue
                label = _text(r.get("label"), "A row's name", 60)
                val = _text(r.get("value"), "A row's value", 200)
                if label or val:
                    rows.append({"label": label or "", "value": val or ""})
            if rows:
                out[key] = rows
        elif key == "glasses":
            if not isinstance(value, dict):
                raise ValidationError("The prescription must be a set of fields")
            g = {k: _text(v, "A prescription value", 20) for k, v in value.items() if k in GLASSES_KEYS}
            g = {k: v for k, v in g.items() if v}
            if g:
                out[key] = g
        else:
            out[key] = _text(value, key.replace("_", " ").capitalize(), 400)
    return out


def normalise(data: dict, current: dict | None = None) -> dict:
    merged = {k: (current or {}).get(k) for k in FIELDS}
    merged.update({k: v for k, v in data.items() if k in FIELDS})
    kind = merged.get("kind")
    if kind not in KINDS:
        raise ValidationError("Choose what kind of item this is")
    statuses = KINDS[kind]
    status = merged.get("status") or (statuses[0] if statuses else None)
    if statuses and status not in statuses:
        raise ValidationError("Choose a status")
    if not statuses:
        status = None
    region = merged.get("region") or None
    if region is not None and region not in REGIONS:
        raise ValidationError("Choose a part of the body")
    out = {
        "kind": kind,
        "title": _text(merged.get("title"), "A name", 120, required=True),
        "status": status,
        "region": region,
        "start_day": _day(merged.get("start_day"), "The date"),
        "end_day": _day(merged.get("end_day"), "The end date"),
        "due_day": _day(merged.get("due_day"), "The due date"),
        "who": _text(merged.get("who"), "Who", 80),
        "notes": _text(merged.get("notes"), "Notes", 4000),
        "details": _details(kind, merged.get("details")),
        "pinned": bool(merged.get("pinned")),
    }
    if out["start_day"] and out["end_day"] and out["end_day"] < out["start_day"]:
        raise ValidationError("The end date is before the start")
    return out


def _now() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="seconds")


def _row(r) -> dict:
    d = dict(r)
    d["details"] = json.loads(d["details"] or "{}")
    d["pinned"] = bool(d["pinned"])
    return d


def list_items(conn, user_id: str) -> list[dict]:
    rows = conn.execute("SELECT * FROM medical_items WHERE user_id = ? ORDER BY id", (user_id,)).fetchall()
    return [_row(r) for r in rows]


def get_item(conn, user_id: str, item_id: int) -> dict:
    r = conn.execute("SELECT * FROM medical_items WHERE id = ? AND user_id = ?", (item_id, user_id)).fetchone()
    if not r:
        raise NotFound("No such item")
    return _row(r)


def _check_links(conn, user_id: str, item: dict) -> None:
    about = item["details"].get("about")
    if about is not None:
        r = conn.execute("SELECT kind FROM medical_items WHERE id = ? AND user_id = ?", (about, user_id)).fetchone()
        if not r or r["kind"] != "issue":
            raise ValidationError("About must be one of your health issues")
    meds = item["details"].get("meds")
    if meds:
        found = {r["id"] for r in conn.execute(
            f"SELECT id FROM trackers WHERE user_id = ? AND kind = 'medication' AND id IN ({','.join('?' * len(meds))})",
            (user_id, *meds))}
        if set(meds) - found:
            raise ValidationError("Choose from your medications")


def create(conn, user_id: str, data: dict) -> dict:
    item = normalise(data)
    _check_links(conn, user_id, item)
    now = _now()
    cur = conn.execute(
        "INSERT INTO medical_items (user_id, kind, title, status, region, start_day, end_day, due_day, who, notes, "
        "details, pinned, created_at, updated_at) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
        (user_id, item["kind"], item["title"], item["status"], item["region"], item["start_day"], item["end_day"],
         item["due_day"], item["who"], item["notes"], json.dumps(item["details"]), int(item["pinned"]), now, now),
    )
    return get_item(conn, user_id, cur.lastrowid)


def update(conn, user_id: str, item_id: int, data: dict) -> dict:
    current = get_item(conn, user_id, item_id)
    if "kind" in data and data["kind"] != current["kind"]:
        # changing kind keeps only the details the new kind understands, and its own statuses
        if current["status"] not in KINDS.get(data["kind"], []):
            current["status"] = None
    item = normalise(data, current)
    _check_links(conn, user_id, item)
    conn.execute(
        "UPDATE medical_items SET kind = ?, title = ?, status = ?, region = ?, start_day = ?, end_day = ?, due_day = ?, "
        "who = ?, notes = ?, details = ?, pinned = ?, updated_at = ? WHERE id = ? AND user_id = ?",
        (item["kind"], item["title"], item["status"], item["region"], item["start_day"], item["end_day"],
         item["due_day"], item["who"], item["notes"], json.dumps(item["details"]), int(item["pinned"]), _now(),
         item_id, user_id),
    )
    return get_item(conn, user_id, item_id)


def delete(conn, user_id: str, item_id: int) -> dict:
    item = get_item(conn, user_id, item_id)
    conn.execute("DELETE FROM medical_items WHERE id = ? AND user_id = ?", (item_id, user_id))
    # anything that was "about" it stays, just no longer linked
    for r in conn.execute("SELECT id, details FROM medical_items WHERE user_id = ? AND kind = 'ask'", (user_id,)):
        d = json.loads(r["details"] or "{}")
        if d.get("about") == item_id:
            d.pop("about")
            conn.execute("UPDATE medical_items SET details = ? WHERE id = ?", (json.dumps(d), r["id"]))
    return item
