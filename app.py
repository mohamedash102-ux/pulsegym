"""PulseGym booking API.

Design in one paragraph: every request that touches data runs inside ONE
transaction, and all transactions run one after another (a single lock).
So two requests can never read the same "free spots" number at the same time.
Details are in README.md.
"""
import json
import os
import re
import sqlite3
import threading
import time
from contextlib import contextmanager
from datetime import datetime, timezone

from fastapi import FastAPI, Request, Response
from fastapi.responses import JSONResponse
from starlette.exceptions import HTTPException as StarletteHTTPException

DB_PATH = os.environ.get("DB_PATH", "/tmp/pulsegym.db")

SCHEMA = """
CREATE TABLE IF NOT EXISTS members (
    id TEXT PRIMARY KEY,
    name TEXT NOT NULL,
    membership_expires_at TEXT NOT NULL,   -- exactly what the client sent
    expires_ts REAL NOT NULL               -- same moment as a number, for comparing
);
CREATE TABLE IF NOT EXISTS classes (
    id TEXT PRIMARY KEY,
    name TEXT NOT NULL,
    capacity INTEGER NOT NULL CHECK (capacity >= 1),
    starts_at TEXT NOT NULL
);
-- The row id is the arrival order. Rows are never deleted, so ids only grow.
-- That makes "first come, first served" simply "lowest id first".
CREATE TABLE IF NOT EXISTS bookings (
    id INTEGER PRIMARY KEY,
    class_id TEXT NOT NULL REFERENCES classes(id),
    member_id TEXT NOT NULL REFERENCES members(id),
    status TEXT NOT NULL CHECK (status IN ('booked','waitlisted','cancelled','skipped'))
);
CREATE INDEX IF NOT EXISTS idx_bookings_class ON bookings(class_id, status, id);
-- Safety net in the database itself: a member can never hold two active
-- entries (booked or waitlisted) in the same class.
CREATE UNIQUE INDEX IF NOT EXISTS one_active_entry_per_member
    ON bookings(class_id, member_id) WHERE status IN ('booked','waitlisted');
CREATE TABLE IF NOT EXISTS idempotency (
    key TEXT PRIMARY KEY,
    body TEXT NOT NULL                     -- the exact first response
);
"""

# autocommit mode: we start and finish transactions ourselves (see transaction()).
conn = sqlite3.connect(DB_PATH, check_same_thread=False, isolation_level=None)
conn.row_factory = sqlite3.Row
conn.execute("PRAGMA journal_mode=WAL")
conn.execute("PRAGMA synchronous=NORMAL")
conn.executescript(SCHEMA)

LOCK = threading.Lock()

app = FastAPI(docs_url=None, redoc_url=None, openapi_url=None)


# ----------------------------------------------------------------- helpers --

class ApiError(Exception):
    def __init__(self, status, code, message):
        self.status, self.code, self.message = status, code, message


def bad(message):
    return ApiError(400, "invalid_request", message)


def error_response(status, code, message):
    return JSONResponse({"error": {"code": code, "message": message}}, status_code=status)


@contextmanager
def transaction():
    """One request = one lock + one transaction.

    Lock      -> requests run one at a time, so no two can read the same count.
    Rollback  -> if anything fails half way, nothing is saved (all or nothing).
    """
    with LOCK:
        conn.execute("BEGIN IMMEDIATE")
        try:
            yield
        except BaseException:
            conn.execute("ROLLBACK")
            raise
        else:
            conn.execute("COMMIT")


async def read_json(request: Request):
    try:
        body = await request.json()
    except Exception:
        raise bad("Body must be valid JSON")
    if not isinstance(body, dict):
        raise bad("Body must be a JSON object")
    return body


def need_str(body, field):
    value = body.get(field)
    if not isinstance(value, str) or not value.strip():
        raise bad(f"'{field}' is required and must be a non-empty string")
    return value


def need_time(body, field):
    """Returns (original text, unix timestamp). Accepts ISO 8601, 'Z' = UTC."""
    value = body.get(field)
    if not isinstance(value, str):
        raise bad(f"'{field}' is required and must be an ISO 8601 timestamp")
    text = value.strip()
    if text[-1:] in ("Z", "z"):
        text = text[:-1] + "+00:00"
    try:
        moment = datetime.fromisoformat(text)
    except ValueError:
        raise bad(f"'{field}' is not a valid ISO 8601 timestamp")
    if moment.tzinfo is None:
        moment = moment.replace(tzinfo=timezone.utc)
    return value, moment.timestamp()


def member_json(row):
    return {"id": row["id"], "name": row["name"],
            "membership_expires_at": row["membership_expires_at"]}


def class_json(row):
    return {"id": row["id"], "name": row["name"],
            "capacity": row["capacity"], "starts_at": row["starts_at"]}


def booking_ref(row_id):
    return f"b-{row_id}"


def find_booking(booking_id):
    match = re.fullmatch(r"b-(\d{1,18})", booking_id)
    row = None
    if match:
        row = conn.execute("SELECT * FROM bookings WHERE id=?", (int(match.group(1)),)).fetchone()
    if row is None:
        raise ApiError(404, "booking_not_found", f"Booking {booking_id} does not exist")
    return row


def waitlist_position(class_id, row_id):
    """Position = how many waiting entries are ahead of you (+1). Always 1,2,3...
    because it is calculated, never stored, so it can't drift."""
    return conn.execute(
        "SELECT COUNT(*) FROM bookings WHERE class_id=? AND status='waitlisted' AND id<=?",
        (class_id, row_id)).fetchone()[0]


def promote_next(class_id):
    """A spot just opened. Walk the waitlist in order: skip expired members,
    give the spot to the first member whose membership is still active."""
    now = time.time()
    waiting = conn.execute(
        """SELECT b.id AS id, m.expires_ts AS expires_ts
           FROM bookings b JOIN members m ON m.id = b.member_id
           WHERE b.class_id=? AND b.status='waitlisted'
           ORDER BY b.id""", (class_id,)).fetchall()
    for entry in waiting:
        if entry["expires_ts"] > now:
            conn.execute("UPDATE bookings SET status='booked' WHERE id=?", (entry["id"],))
            return booking_ref(entry["id"])
        conn.execute("UPDATE bookings SET status='skipped' WHERE id=?", (entry["id"],))
    return None


# ---------------------------------------------------------- error handlers --

@app.exception_handler(ApiError)
async def on_api_error(request, exc):
    return error_response(exc.status, exc.code, exc.message)


@app.exception_handler(StarletteHTTPException)
async def on_http_error(request, exc):
    code = {404: "not_found", 405: "method_not_allowed"}.get(exc.status_code, "http_error")
    return error_response(exc.status_code, code, str(exc.detail))


@app.exception_handler(Exception)
async def on_unexpected(request, exc):
    return error_response(500, "internal_error", "Something went wrong")


# --------------------------------------------------------------- endpoints --

@app.get("/health")
async def health():
    return {"status": "ok"}


@app.post("/admin/reset")
async def reset():
    with transaction():
        for table in ("idempotency", "bookings", "classes", "members"):
            conn.execute(f"DELETE FROM {table}")
    return Response(status_code=204)


@app.post("/members")
async def create_member(request: Request):
    body = await read_json(request)
    member_id = need_str(body, "id")
    name = need_str(body, "name")
    expires_at, expires_ts = need_time(body, "membership_expires_at")
    with transaction():
        if conn.execute("SELECT 1 FROM members WHERE id=?", (member_id,)).fetchone():
            raise ApiError(409, "member_exists", f"Member {member_id} already exists")
        conn.execute("INSERT INTO members VALUES (?,?,?,?)", (member_id, name, expires_at, expires_ts))
    return JSONResponse({"id": member_id, "name": name, "membership_expires_at": expires_at}, status_code=201)


@app.patch("/members/{member_id}")
async def update_member(member_id: str, request: Request):
    body = await read_json(request)
    expires_at, expires_ts = need_time(body, "membership_expires_at")
    with transaction():
        row = conn.execute("SELECT * FROM members WHERE id=?", (member_id,)).fetchone()
        if row is None:
            raise ApiError(404, "member_not_found", f"Member {member_id} does not exist")
        conn.execute("UPDATE members SET membership_expires_at=?, expires_ts=? WHERE id=?",
                     (expires_at, expires_ts, member_id))
    return {"id": row["id"], "name": row["name"], "membership_expires_at": expires_at}


@app.post("/classes")
async def create_class(request: Request):
    body = await read_json(request)
    class_id = need_str(body, "id")
    name = need_str(body, "name")
    starts_at, _ = need_time(body, "starts_at")
    capacity = body.get("capacity")
    if not isinstance(capacity, int) or isinstance(capacity, bool) or capacity < 1:
        raise bad("'capacity' must be a whole number, 1 or more")
    with transaction():
        if conn.execute("SELECT 1 FROM classes WHERE id=?", (class_id,)).fetchone():
            raise ApiError(409, "class_exists", f"Class {class_id} already exists")
        conn.execute("INSERT INTO classes VALUES (?,?,?,?)", (class_id, name, capacity, starts_at))
    return JSONResponse({"id": class_id, "name": name, "capacity": capacity, "starts_at": starts_at},
                        status_code=201)


@app.post("/classes/{class_id}/bookings")
async def book_class(class_id: str, request: Request):
    key = (request.headers.get("Idempotency-Key") or "").strip()
    if not key:
        raise bad("Idempotency-Key header is required")
    body = await read_json(request)
    member_id = need_str(body, "member_id")

    with transaction():
        # 1) Double tap? Same key -> give back the first answer, create nothing.
        seen = conn.execute("SELECT body FROM idempotency WHERE key=?", (key,)).fetchone()
        if seen:
            return Response(content=seen["body"], status_code=200, media_type="application/json")

        # 2) Is the request allowed?
        cls = conn.execute("SELECT * FROM classes WHERE id=?", (class_id,)).fetchone()
        if cls is None:
            raise ApiError(404, "class_not_found", f"Class {class_id} does not exist")
        member = conn.execute("SELECT * FROM members WHERE id=?", (member_id,)).fetchone()
        if member is None:
            raise ApiError(404, "member_not_found", f"Member {member_id} does not exist")
        if member["expires_ts"] <= time.time():
            raise ApiError(403, "membership_inactive", f"Membership of {member_id} is not active")
        if conn.execute(
                "SELECT 1 FROM bookings WHERE class_id=? AND member_id=? AND status IN ('booked','waitlisted')",
                (class_id, member_id)).fetchone():
            raise ApiError(409, "already_booked", f"{member_id} already has an active entry in {class_id}")

        # 3) Free spot -> booked. Full -> waitlist. (Safe: nobody else runs now.)
        booked_count = conn.execute(
            "SELECT COUNT(*) FROM bookings WHERE class_id=? AND status='booked'", (class_id,)).fetchone()[0]
        status = "booked" if booked_count < cls["capacity"] else "waitlisted"
        row_id = conn.execute(
            "INSERT INTO bookings (class_id, member_id, status) VALUES (?,?,?)",
            (class_id, member_id, status)).lastrowid

        result = {"booking_id": booking_ref(row_id), "class_id": class_id,
                  "member_id": member_id, "status": status}
        if status == "waitlisted":
            result["waitlist_position"] = waitlist_position(class_id, row_id)

        # 4) Remember the answer, in the same transaction as the booking.
        text = json.dumps(result)
        conn.execute("INSERT INTO idempotency VALUES (?,?)", (key, text))
    return Response(content=text, status_code=201, media_type="application/json")


@app.delete("/bookings/{booking_id}")
async def cancel_booking(booking_id: str):
    with transaction():
        row = find_booking(booking_id)
        if row["status"] == "cancelled":
            raise ApiError(409, "already_cancelled", f"Booking {booking_id} is already cancelled")
        if row["status"] == "skipped":
            raise ApiError(409, "already_cancelled", f"Booking {booking_id} was skipped and is no longer active")
        conn.execute("UPDATE bookings SET status='cancelled' WHERE id=?", (row["id"],))
        promoted = promote_next(row["class_id"]) if row["status"] == "booked" else None
    return {"booking_id": booking_id, "status": "cancelled", "promoted_booking_id": promoted}


@app.get("/classes/{class_id}")
async def get_class(class_id: str):
    with transaction():
        cls = conn.execute("SELECT * FROM classes WHERE id=?", (class_id,)).fetchone()
        if cls is None:
            raise ApiError(404, "class_not_found", f"Class {class_id} does not exist")
        booked = conn.execute(
            "SELECT member_id FROM bookings WHERE class_id=? AND status='booked' ORDER BY id",
            (class_id,)).fetchall()
        waiting = conn.execute(
            "SELECT id, member_id FROM bookings WHERE class_id=? AND status='waitlisted' ORDER BY id",
            (class_id,)).fetchall()
    return {
        "id": cls["id"], "name": cls["name"], "capacity": cls["capacity"],
        "booked_count": len(booked),
        "booked_member_ids": [r["member_id"] for r in booked],
        "waitlist": [{"booking_id": booking_ref(r["id"]), "member_id": r["member_id"], "position": i}
                     for i, r in enumerate(waiting, start=1)],
    }


@app.get("/bookings/{booking_id}")
async def get_booking(booking_id: str):
    with transaction():
        row = find_booking(booking_id)
        position = waitlist_position(row["class_id"], row["id"]) if row["status"] == "waitlisted" else None
    return {"booking_id": booking_id, "class_id": row["class_id"], "member_id": row["member_id"],
            "status": row["status"], "waitlist_position": position}
