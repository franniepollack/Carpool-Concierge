"""
CarpoolSync Production Backend API (FastAPI + PostgreSQL + Twilio + Resend + Google Maps)
-----------------------------------------------------------------------------------------
Environment Variables:
  DATABASE_URL          PostgreSQL connection string (e.g. Supabase pooler URL)
  SUPABASE_JWT_SECRET   Optional HS256 JWT secret for Bearer token auth (falls back to x-member-id header in dev)
  GOOGLE_MAPS_API_KEY   Optional Google Maps Routes API key for traffic-aware stop ordering & ETAs
  TWILIO_ACCOUNT_SID    Optional Twilio Account SID for SMS reminders & group broadcasts
  TWILIO_AUTH_TOKEN     Optional Twilio Auth Token
  TWILIO_FROM_NUMBER    Optional Twilio E.164 sender number (e.g. +15551234567)
  RESEND_API_KEY        Optional Resend API key for email reminders & group broadcasts
  RESEND_FROM_EMAIL     Optional sender email (default: CarpoolSync <noreply@carpoolsync.app>)

Run locally:
  pip install fastapi uvicorn psycopg[binary] psycopg_pool httpx pydantic[email] pyjwt
  uvicorn carpoolsync_api:app --reload
"""

import os
from contextlib import contextmanager
from datetime import date, datetime, time, timedelta
from typing import Any, Dict, List, Literal, Optional
from uuid import UUID, uuid4

import httpx
import jwt
from fastapi import Depends, FastAPI, Header, HTTPException, status
from fastapi.middleware.cors import CORSMiddleware
from psycopg.rows import dict_row
from psycopg_pool import ConnectionPool
from pydantic import BaseModel, EmailStr, Field

# ---------------------------------------------------------------------------
# Configuration & Database Pool
# ---------------------------------------------------------------------------

DATABASE_URL = os.getenv("DATABASE_URL", "postgresql://postgres:postgres@localhost:5432/carpoolsync")
SUPABASE_JWT_SECRET = os.getenv("SUPABASE_JWT_SECRET")
GOOGLE_MAPS_API_KEY = os.getenv("GOOGLE_MAPS_API_KEY")
TWILIO_ACCOUNT_SID = os.getenv("TWILIO_ACCOUNT_SID")
TWILIO_AUTH_TOKEN = os.getenv("TWILIO_AUTH_TOKEN")
TWILIO_FROM_NUMBER = os.getenv("TWILIO_FROM_NUMBER")
RESEND_API_KEY = os.getenv("RESEND_API_KEY")
RESEND_FROM_EMAIL = os.getenv("RESEND_FROM_EMAIL", "CarpoolSync <noreply@carpoolsync.app>")
CRON_SECRET = os.getenv("CRON_SECRET")

pool = ConnectionPool(conninfo=DATABASE_URL, min_size=1, max_size=10, open=False)

app = FastAPI(title="CarpoolSync API", version="2.0.0")
app.add_middleware(
    CORSMiddleware,
    allow_origins=["*"],
    allow_credentials=True,
    allow_methods=["*"],
    allow_headers=["*"],
)


@app.on_event("startup")
def on_startup() -> None:
    pool.open()


@app.on_event("shutdown")
def on_shutdown() -> None:
    pool.close()


@contextmanager
def get_db():
    with pool.connection() as conn:
        with conn.cursor(row_factory=dict_row) as cur:
            yield conn, cur


# ---------------------------------------------------------------------------
# Pydantic Schemas
# ---------------------------------------------------------------------------

AccessRole = Literal["set_availability", "view_only"]
ReminderChannel = Literal["sms", "email", "both", "none"]
LegType = Literal["drop_off", "pick_up"]


class MemberCreate(BaseModel):
    full_name: str
    role_label: str = "Parent"
    phone: Optional[str] = None
    email: Optional[EmailStr] = None
    access_role: AccessRole = "set_availability"
    can_message: bool = False
    reminder_channel: ReminderChannel = "sms"


class MemberUpdate(BaseModel):
    access_role: Optional[AccessRole] = None
    can_message: Optional[bool] = None
    reminder_channel: Optional[ReminderChannel] = None
    phone: Optional[str] = None
    email: Optional[EmailStr] = None


class MemberOut(MemberCreate):
    id: UUID
    household_id: UUID
    group_id: UUID


class HouseholdCreate(BaseModel):
    name: str
    address: str
    kids: List[str]
    passenger_seats: int = Field(default=4, ge=1, le=12)


class HouseholdOut(HouseholdCreate):
    id: UUID
    group_id: UUID
    drives_completed: int = 0
    rides_received: int = 0
    members: List[MemberOut] = []


class CategoryCreate(BaseModel):
    name: str
    color: str = "blue"
    arrival_buffer_min: int = Field(default=15, ge=0, le=120)
    pickup_buffer_min: int = Field(default=10, ge=0, le=120)


class CategoryOut(CategoryCreate):
    id: UUID
    group_id: UUID


class EventCreate(BaseModel):
    category_id: UUID
    title: str
    event_date: date
    start_time: time
    end_time: time
    venue_name: str
    venue_address: Optional[str] = None


class EventOut(EventCreate):
    id: UUID
    group_id: UUID


class PreferenceUpdate(BaseModel):
    attending: bool = True
    drop_off_rank: int = Field(default=2, ge=0, le=3)
    pick_up_rank: int = Field(default=2, ge=0, le=3)


class RouteStopOut(BaseModel):
    stop_order: int
    label: str
    address: Optional[str]
    estimated_time: str
    is_venue: bool = False


class LegAssignmentOut(BaseModel):
    leg: LegType
    status: Literal["assigned", "gap", "empty"]
    driver_household_id: Optional[UUID] = None
    driver_member_id: Optional[UUID] = None
    driver_name: Optional[str] = None
    total_kids: int
    seats_covered: int
    stops: List[RouteStopOut] = []


class EventAssignmentOut(BaseModel):
    event_id: UUID
    drop_off: LegAssignmentOut
    pick_up: LegAssignmentOut


class GroupMessageCreate(BaseModel):
    body: str = Field(..., min_length=1, max_length=2000)


class DeliverySummaryOut(BaseModel):
    sms_sent: int
    email_sent: int
    skipped_off: int


class GroupMessageOut(BaseModel):
    id: UUID
    group_id: UUID
    sender_member_id: Optional[UUID]
    sender_name: str
    message_type: Literal["broadcast", "reminder"]
    body: str
    created_at: datetime
    delivery_summary: DeliverySummaryOut


# ---------------------------------------------------------------------------
# Auth & Permission Dependencies
# ---------------------------------------------------------------------------

def get_current_member(
    authorization: Optional[str] = Header(default=None),
    x_member_id: Optional[UUID] = Header(default=None, description="Dev fallback member UUID"),
) -> Dict[str, Any]:
    with get_db() as (_, cur):
        if authorization and authorization.startswith("Bearer ") and SUPABASE_JWT_SECRET:
            token = authorization.split(" ", 1)[1]
            try:
                claims = jwt.decode(token, SUPABASE_JWT_SECRET, algorithms=["HS256"], options={"verify_aud": False})
                auth_uid = claims.get("sub")
            except jwt.PyJWTError as exc:
                raise HTTPException(status_code=status.HTTP_401_UNAUTHORIZED, detail="Invalid JWT token.") from exc
            cur.execute("SELECT * FROM members WHERE auth_user_id = %s", (auth_uid,))
            member = cur.fetchone()
        elif x_member_id:
            cur.execute("SELECT * FROM members WHERE id = %s", (x_member_id,))
            member = cur.fetchone()
        else:
            raise HTTPException(status_code=status.HTTP_401_UNAUTHORIZED, detail="Missing authentication credentials.")

    if not member:
        raise HTTPException(status_code=status.HTTP_401_UNAUTHORIZED, detail="Member not found.")
    return member


def require_set_availability(member: Dict[str, Any] = Depends(get_current_member)) -> Dict[str, Any]:
    if member["access_role"] != "set_availability":
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN,
            detail="View-only members cannot modify availability, schedules, or assignments.",
        )
    return member


def require_messaging_permission(member: Dict[str, Any] = Depends(get_current_member)) -> Dict[str, Any]:
    if not member["can_message"]:
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN,
            detail="You do not have permission to send messages to the whole group.",
        )
    return member




@app.get("/groups/{group_id}/bootstrap")
def bootstrap_group(group_id: UUID, _: Dict[str, Any] = Depends(get_current_member)):
    with get_db() as (_, cur):
        cur.execute("SELECT * FROM groups WHERE id = %s", (group_id,))
        grp = cur.fetchone()
        if not grp:
            raise HTTPException(status_code=404, detail="Group not found.")

        cur.execute("SELECT * FROM households WHERE group_id = %s ORDER BY created_at", (group_id,))
        hhs = cur.fetchall()
        cur.execute("SELECT * FROM members WHERE group_id = %s ORDER BY created_at", (group_id,))
        members = cur.fetchall()
        cur.execute("SELECT * FROM categories WHERE group_id = %s ORDER BY name", (group_id,))
        categories = cur.fetchall()
        cur.execute("SELECT * FROM events WHERE group_id = %s ORDER BY event_date, start_time", (group_id,))
        events = cur.fetchall()
        cur.execute(
            """
            SELECT lp.* FROM leg_preferences lp
            JOIN events e ON e.id = lp.event_id
            WHERE e.group_id = %s
            """,
            (group_id,),
        )
        prefs = cur.fetchall()
        cur.execute(
            """
            SELECT gm.*, m.full_name AS sender_name, m.role_label AS sender_role,
                   COUNT(*) FILTER (WHERE md.channel = 'sms' AND md.status = 'sent') AS sms_sent,
                   COUNT(*) FILTER (WHERE md.channel = 'email' AND md.status = 'sent') AS email_sent
            FROM group_messages gm
            LEFT JOIN members m ON m.id = gm.sender_member_id
            LEFT JOIN message_deliveries md ON md.message_id = gm.id
            WHERE gm.group_id = %s
            GROUP BY gm.id, m.full_name, m.role_label
            ORDER BY gm.created_at DESC
            LIMIT 50
            """,
            (group_id,),
        )
        messages = cur.fetchall()

    members_by_hh: Dict[UUID, List[Dict[str, Any]]] = {}
    for m in members:
        members_by_hh.setdefault(m["household_id"], []).append(m)

    return {
        "group": grp,
        "households": [{**h, "members": members_by_hh.get(h["id"], [])} for h in hhs],
        "categories": categories,
        "events": [
            {
                **e,
                "event_date": e["event_date"].isoformat(),
                "start_time": e["start_time"].strftime("%H:%M"),
                "end_time": e["end_time"].strftime("%H:%M"),
            }
            for e in events
        ],
        "preferences": prefs,
        "messages": [
            {
                "id": msg["id"],
                "sender_name": msg["sender_name"] or "CarpoolSync Auto-Reminder",
                "sender_role": msg["sender_role"] or "System",
                "created_at": msg["created_at"].isoformat(),
                "body": msg["body"],
                "sms_sent": msg["sms_sent"],
                "email_sent": msg["email_sent"],
            }
            for msg in messages
        ],
    }

# ---------------------------------------------------------------------------
# Households & Multi-Driver Members
# ---------------------------------------------------------------------------

@app.post("/groups/{group_id}/households", response_model=HouseholdOut, status_code=201)
def create_household(group_id: UUID, payload: HouseholdCreate, _: Dict[str, Any] = Depends(require_set_availability)):
    with get_db() as (conn, cur):
        cur.execute(
            """
            INSERT INTO households (group_id, name, address, kids, passenger_seats)
            VALUES (%s, %s, %s, %s, %s)
            RETURNING *
            """,
            (group_id, payload.name, payload.address, payload.kids, payload.passenger_seats),
        )
        hh = cur.fetchone()
        conn.commit()
    return {**hh, "members": []}


@app.get("/groups/{group_id}/households", response_model=List[HouseholdOut])
def list_households(group_id: UUID, _: Dict[str, Any] = Depends(get_current_member)):
    with get_db() as (_, cur):
        cur.execute("SELECT * FROM households WHERE group_id = %s ORDER BY created_at", (group_id,))
        hhs = cur.fetchall()
        cur.execute("SELECT * FROM members WHERE group_id = %s ORDER BY created_at", (group_id,))
        members = cur.fetchall()

    members_by_hh: Dict[UUID, List[Dict[str, Any]]] = {}
    for m in members:
        members_by_hh.setdefault(m["household_id"], []).append(m)
    return [{**h, "members": members_by_hh.get(h["id"], [])} for h in hhs]


@app.post("/households/{household_id}/members", response_model=MemberOut, status_code=201)
def add_household_member(household_id: UUID, payload: MemberCreate, _: Dict[str, Any] = Depends(require_set_availability)):
    with get_db() as (conn, cur):
        cur.execute("SELECT group_id FROM households WHERE id = %s", (household_id,))
        hh = cur.fetchone()
        if not hh:
            raise HTTPException(status_code=404, detail="Household not found.")
        cur.execute(
            """
            INSERT INTO members (household_id, group_id, full_name, role_label, phone, email, access_role, can_message, reminder_channel)
            VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s)
            RETURNING *
            """,
            (
                household_id,
                hh["group_id"],
                payload.full_name,
                payload.role_label,
                payload.phone,
                payload.email,
                payload.access_role,
                payload.can_message,
                payload.reminder_channel,
            ),
        )
        mem = cur.fetchone()
        conn.commit()
    return mem


@app.patch("/members/{member_id}", response_model=MemberOut)
def update_member_permissions(member_id: UUID, payload: MemberUpdate, _: Dict[str, Any] = Depends(require_set_availability)):
    updates = payload.model_dump(exclude_unset=True)
    if not updates:
        raise HTTPException(status_code=400, detail="No fields provided to update.")

    set_clauses = ", ".join(f"{col} = %s" for col in updates.keys())
    values = list(updates.values()) + [member_id]
    with get_db() as (conn, cur):
        cur.execute(f"UPDATE members SET {set_clauses} WHERE id = %s RETURNING *", values)
        mem = cur.fetchone()
        if not mem:
            raise HTTPException(status_code=404, detail="Member not found.")
        conn.commit()
    return mem


# ---------------------------------------------------------------------------
# Categories, Events & 0-3 Preferences
# ---------------------------------------------------------------------------

@app.post("/groups/{group_id}/categories", response_model=CategoryOut, status_code=201)
def create_category(group_id: UUID, payload: CategoryCreate, _: Dict[str, Any] = Depends(require_set_availability)):
    with get_db() as (conn, cur):
        cur.execute(
            """
            INSERT INTO categories (group_id, name, color, arrival_buffer_min, pickup_buffer_min)
            VALUES (%s, %s, %s, %s, %s)
            RETURNING *
            """,
            (group_id, payload.name, payload.color, payload.arrival_buffer_min, payload.pickup_buffer_min),
        )
        cat = cur.fetchone()
        conn.commit()
    return cat


@app.post("/groups/{group_id}/events", response_model=EventOut, status_code=201)
def create_event(group_id: UUID, payload: EventCreate, _: Dict[str, Any] = Depends(require_set_availability)):
    if payload.end_time <= payload.start_time:
        raise HTTPException(status_code=400, detail="end_time must be after start_time.")
    with get_db() as (conn, cur):
        cur.execute(
            """
            INSERT INTO events (group_id, category_id, title, event_date, start_time, end_time, venue_name, venue_address)
            VALUES (%s, %s, %s, %s, %s, %s, %s, %s)
            RETURNING *
            """,
            (
                group_id,
                payload.category_id,
                payload.title,
                payload.event_date,
                payload.start_time,
                payload.end_time,
                payload.venue_name,
                payload.venue_address,
            ),
        )
        ev = cur.fetchone()
        conn.commit()
    return ev


@app.put("/events/{event_id}/preferences/{household_id}")
def upsert_leg_preference(
    event_id: UUID,
    household_id: UUID,
    payload: PreferenceUpdate,
    member: Dict[str, Any] = Depends(require_set_availability),
):
    with get_db() as (conn, cur):
        cur.execute(
            """
            INSERT INTO leg_preferences (event_id, household_id, attending, drop_off_rank, pick_up_rank, updated_by_member_id)
            VALUES (%s, %s, %s, %s, %s, %s)
            ON CONFLICT (event_id, household_id)
            DO UPDATE SET
              attending = EXCLUDED.attending,
              drop_off_rank = EXCLUDED.drop_off_rank,
              pick_up_rank = EXCLUDED.pick_up_rank,
              updated_by_member_id = EXCLUDED.updated_by_member_id,
              updated_at = NOW()
            RETURNING *
            """,
            (event_id, household_id, payload.attending, payload.drop_off_rank, payload.pick_up_rank, member["id"]),
        )
        pref = cur.fetchone()
        conn.commit()
    return pref


# ---------------------------------------------------------------------------
# Google Maps Routes API Helper + Two-Stage 0-3 Solver
# ---------------------------------------------------------------------------

def _shift_time(base_date: date, base_time: time, delta_minutes: int) -> time:
    return (datetime.combine(base_date, base_time) + timedelta(minutes=delta_minutes)).time()


def _format_time(t: time) -> str:
    return t.strftime("%I:%M %p").lstrip("0")


def _compute_route_leg_minutes(origin: str, intermediates: List[str], destination: str) -> List[int]:
    """
    Calls Google Maps Routes API v2 for traffic-aware segment durations (in minutes).
    Falls back to a 6-minute-per-stop heuristic if GOOGLE_MAPS_API_KEY is unset or fails.
    """
    if not GOOGLE_MAPS_API_KEY:
        return [6] * (len(intermediates) + 1)

    headers = {
        "Content-Type": "application/json",
        "X-Goog-Api-Key": GOOGLE_MAPS_API_KEY,
        "X-Goog-FieldMask": "routes.legs.duration",
    }
    body = {
        "origin": {"address": origin},
        "destination": {"address": destination},
        "intermediates": [{"address": addr} for addr in intermediates],
        "travelMode": "DRIVE",
        "routingPreference": "TRAFFIC_AWARE",
    }
    try:
        resp = httpx.post("https://routes.googleapis.com/directions/v2:computeRoutes", json=body, headers=headers, timeout=8.0)
        resp.raise_for_status()
        legs = resp.json()["routes"][0]["legs"]
        return [max(2, round(int(leg["duration"].rstrip("s")) / 60)) for leg in legs]
    except Exception:
        return [6] * (len(intermediates) + 1)


@app.post("/groups/{group_id}/solve", response_model=List[EventAssignmentOut])
def solve_group_routes(group_id: UUID, _: Dict[str, Any] = Depends(require_set_availability)):
    with get_db() as (conn, cur):
        cur.execute("SELECT * FROM households WHERE group_id = %s", (group_id,))
        hhs = cur.fetchall()
        cur.execute("SELECT * FROM members WHERE group_id = %s", (group_id,))
        all_members = cur.fetchall()
        cur.execute(
            """
            SELECT e.*, c.arrival_buffer_min, c.pickup_buffer_min
            FROM events e
            JOIN categories c ON c.id = e.category_id
            WHERE e.group_id = %s
            ORDER BY e.event_date, e.start_time
            """,
            (group_id,),
        )
        events = cur.fetchall()
        cur.execute(
            """
            SELECT lp.* FROM leg_preferences lp
            JOIN events e ON e.id = lp.event_id
            WHERE e.group_id = %s
            """,
            (group_id,),
        )
        pref_rows = cur.fetchall()

        prefs = {(r["event_id"], r["household_id"]): r for r in pref_rows}
        members_by_hh: Dict[UUID, List[Dict[str, Any]]] = {}
        for m in all_members:
            members_by_hh.setdefault(m["household_id"], []).append(m)

        results: List[EventAssignmentOut] = []
        DWELL_MIN = 3

        for ev in events:
            cur.execute("DELETE FROM assignments WHERE event_id = %s", (ev["id"],))
            attending_hhs = [
                h for h in hhs
                if prefs.get((ev["id"], h["id"]), {"attending": True})["attending"]
            ]
            total_kids = sum(len(h["kids"]) for h in attending_hhs)

            def assign_leg(leg: LegType, excluded_hh_ids: set) -> LegAssignmentOut:
                if total_kids == 0:
                    return LegAssignmentOut(leg=leg, status="empty", total_kids=0, seats_covered=0)

                rank_key = "drop_off_rank" if leg == "drop_off" else "pick_up_rank"
                scored = []
                for h in hhs:
                    if h["id"] in excluded_hh_ids:
                        continue
                    rank = prefs.get((ev["id"], h["id"]), {rank_key: 2})[rank_key]
                    if rank == 0:
                        continue
                    base = 15 if rank == 3 else (10 if rank == 2 else -50)
                    fairness = (h["rides_received"] - h["drives_completed"]) * 4
                    scored.append((base + fairness, h))

                scored.sort(key=lambda item: item[0], reverse=True)
                if not scored:
                    return LegAssignmentOut(leg=leg, status="gap", total_kids=total_kids, seats_covered=0)

                _, primary_hh = scored[0]
                seats_covered = primary_hh["passenger_seats"]
                hh_mems = members_by_hh.get(primary_hh["id"], [])
                driver = next((m for m in hh_mems if m["access_role"] == "set_availability"), hh_mems[0] if hh_mems else None)
                status_val: Literal["assigned", "gap"] = "gap" if seats_covered < total_kids else "assigned"

                other_attending = [h for h in attending_hhs if h["id"] != primary_hh["id"]]
                venue_addr = ev.get("venue_address") or ev["venue_name"]
                stops_raw: List[Dict[str, Any]] = []

                if leg == "drop_off":
                    durations = _compute_route_leg_minutes(primary_hh["address"], [h["address"] for h in other_attending], venue_addr)
                    offset = -ev["arrival_buffer_min"]
                    stops_raw.append({"label": f"{ev['venue_name']} (Arrival)", "address": venue_addr, "hh_id": None, "time": _shift_time(ev["event_date"], ev["start_time"], offset), "is_venue": True})
                    offset -= durations[-1]
                    for idx, h in enumerate(reversed(other_attending)):
                        stops_raw.insert(0, {"label": f"Pick up {', '.join(h['kids'])}", "address": h["address"], "hh_id": h["id"], "time": _shift_time(ev["event_date"], ev["start_time"], offset), "is_venue": False})
                        seg_idx = len(other_attending) - 1 - idx
                        offset -= (durations[seg_idx] + DWELL_MIN)
                    stops_raw.insert(0, {"label": f"Depart {primary_hh['name']}", "address": primary_hh["address"], "hh_id": primary_hh["id"], "time": _shift_time(ev["event_date"], ev["start_time"], offset), "is_venue": False})
                else:
                    durations = _compute_route_leg_minutes(venue_addr, [h["address"] for h in other_attending], primary_hh["address"])
                    offset = ev["pickup_buffer_min"]
                    stops_raw.append({"label": f"{ev['venue_name']} (Depart)", "address": venue_addr, "hh_id": None, "time": _shift_time(ev["event_date"], ev["end_time"], offset), "is_venue": True})
                    offset += durations[0]
                    for idx, h in enumerate(other_attending):
                        stops_raw.append({"label": f"Drop off {', '.join(h['kids'])}", "address": h["address"], "hh_id": h["id"], "time": _shift_time(ev["event_date"], ev["end_time"], offset), "is_venue": False})
                        offset += durations[idx + 1] + DWELL_MIN
                    stops_raw.append({"label": f"Arrive {primary_hh['name']}", "address": primary_hh["address"], "hh_id": primary_hh["id"], "time": _shift_time(ev["event_date"], ev["end_time"], offset), "is_venue": False})

                cur.execute(
                    """
                    INSERT INTO assignments (event_id, leg, driver_household_id, driver_member_id, status, total_kids, seats_covered)
                    VALUES (%s, %s, %s, %s, %s, %s, %s)
                    RETURNING id
                    """,
                    (ev["id"], leg, primary_hh["id"], driver["id"] if driver else None, status_val, total_kids, seats_covered),
                )
                assignment_id = cur.fetchone()["id"]

                stops_out: List[RouteStopOut] = []
                for idx, st in enumerate(stops_raw, start=1):
                    cur.execute(
                        """
                        INSERT INTO route_stops (assignment_id, stop_order, household_id, label, address, estimated_time, is_venue)
                        VALUES (%s, %s, %s, %s, %s, %s, %s)
                        """,
                        (assignment_id, idx, st["hh_id"], st["label"], st["address"], st["time"], st["is_venue"]),
                    )
                    stops_out.append(
                        RouteStopOut(
                            stop_order=idx,
                            label=st["label"],
                            address=st["address"],
                            estimated_time=_format_time(st["time"]),
                            is_venue=st["is_venue"],
                        )
                    )

                return LegAssignmentOut(
                    leg=leg,
                    status=status_val,
                    driver_household_id=primary_hh["id"],
                    driver_member_id=driver["id"] if driver else None,
                    driver_name=driver["full_name"] if driver else primary_hh["name"],
                    total_kids=total_kids,
                    seats_covered=seats_covered,
                    stops=stops_out,
                )

            drop_off = assign_leg("drop_off", set())
            excluded = set()
            if drop_off.driver_household_id:
                p = prefs.get((ev["id"], drop_off.driver_household_id), {"drop_off_rank": 2, "pick_up_rank": 2})
                if p["drop_off_rank"] == 2 and p["pick_up_rank"] == 2:
                    excluded.add(drop_off.driver_household_id)
            pick_up = assign_leg("pick_up", excluded)

            results.append(EventAssignmentOut(event_id=ev["id"], drop_off=drop_off, pick_up=pick_up))

        conn.commit()
    return results


# ---------------------------------------------------------------------------
# Twilio SMS & Resend Email Delivery
# ---------------------------------------------------------------------------

def _send_sms(to_phone: str, body: str) -> Optional[str]:
    if not (TWILIO_ACCOUNT_SID and TWILIO_AUTH_TOKEN and TWILIO_FROM_NUMBER):
        return None
    url = f"https://api.twilio.com/2010-04-01/Accounts/{TWILIO_ACCOUNT_SID}/Messages.json"
    resp = httpx.post(
        url,
        data={"From": TWILIO_FROM_NUMBER, "To": to_phone, "Body": body},
        auth=(TWILIO_ACCOUNT_SID, TWILIO_AUTH_TOKEN),
        timeout=8.0,
    )
    resp.raise_for_status()
    return resp.json().get("sid")


def _send_email(to_email: str, subject: str, body: str) -> Optional[str]:
    if not RESEND_API_KEY:
        return None
    resp = httpx.post(
        "https://api.resend.com/emails",
        headers={"Authorization": f"Bearer {RESEND_API_KEY}", "Content-Type": "application/json"},
        json={"from": RESEND_FROM_EMAIL, "to": [to_email], "subject": subject, "text": body},
        timeout=8.0,
    )
    resp.raise_for_status()
    return resp.json().get("id")


def _dispatch_to_group(
    group_id: UUID,
    body: str,
    subject: str,
    sender: Optional[Dict[str, Any]],
    msg_type: Literal["broadcast", "reminder"],
) -> GroupMessageOut:
    with get_db() as (conn, cur):
        cur.execute("SELECT * FROM members WHERE group_id = %s", (group_id,))
        members = cur.fetchall()
        cur.execute(
            """
            INSERT INTO group_messages (group_id, sender_member_id, message_type, body)
            VALUES (%s, %s, %s, %s)
            RETURNING id, created_at
            """,
            (group_id, sender["id"] if sender else None, msg_type, body),
        )
        msg_row = cur.fetchone()

        sms_sent = 0
        email_sent = 0
        skipped_off = 0

        for m in members:
            ch = m["reminder_channel"]
            if ch == "none":
                skipped_off += 1
                continue

            if ch in ("sms", "both") and m.get("phone"):
                status_str = "sent"
                provider_id = None
                try:
                    provider_id = _send_sms(m["phone"], body)
                    sms_sent += 1
                except Exception:
                    status_str = "failed"
                cur.execute(
                    """
                    INSERT INTO message_deliveries (message_id, recipient_member_id, channel, status, provider_message_id, sent_at)
                    VALUES (%s, %s, 'sms', %s, %s, NOW())
                    """,
                    (msg_row["id"], m["id"], status_str, provider_id),
                )

            if ch in ("email", "both") and m.get("email"):
                status_str = "sent"
                provider_id = None
                try:
                    provider_id = _send_email(m["email"], subject, body)
                    email_sent += 1
                except Exception:
                    status_str = "failed"
                cur.execute(
                    """
                    INSERT INTO message_deliveries (message_id, recipient_member_id, channel, status, provider_message_id, sent_at)
                    VALUES (%s, %s, 'email', %s, %s, NOW())
                    """,
                    (msg_row["id"], m["id"], status_str, provider_id),
                )

        conn.commit()

    return GroupMessageOut(
        id=msg_row["id"],
        group_id=group_id,
        sender_member_id=sender["id"] if sender else None,
        sender_name=sender["full_name"] if sender else "CarpoolSync Auto-Reminder",
        message_type=msg_type,
        body=body,
        created_at=msg_row["created_at"],
        delivery_summary=DeliverySummaryOut(sms_sent=sms_sent, email_sent=email_sent, skipped_off=skipped_off),
    )


@app.post("/groups/{group_id}/messages", response_model=GroupMessageOut, status_code=201)
def send_group_message(
    group_id: UUID,
    payload: GroupMessageCreate,
    sender: Dict[str, Any] = Depends(require_messaging_permission),
):
    if sender["group_id"] != group_id:
        raise HTTPException(status_code=403, detail="Sender does not belong to this carpool group.")
    return _dispatch_to_group(group_id, payload.body, f"CarpoolSync update from {sender['full_name']}", sender, "broadcast")


@app.post("/events/{event_id}/reminders", response_model=GroupMessageOut, status_code=201)
def send_event_reminders(event_id: UUID, _: Dict[str, Any] = Depends(require_set_availability)):
    with get_db() as (_, cur):
        cur.execute("SELECT * FROM events WHERE id = %s", (event_id,))
        ev = cur.fetchone()
    if not ev:
        raise HTTPException(status_code=404, detail="Event not found.")
    body = f"Reminder for {ev['title']} on {ev['event_date']} at {ev['venue_name']} ({_format_time(ev['start_time'])}). Check CarpoolSync for your stop ETA."
    return _dispatch_to_group(ev["group_id"], body, f"CarpoolSync Reminder: {ev['title']}", None, "reminder")


class GroupCreateRequest(BaseModel):
    name: str = Field(..., min_length=2, max_length=120)
    season_label: Optional[str] = None
    invite_code: Optional[str] = Field(default=None, max_length=32)
    household_name: str = Field(..., min_length=2, max_length=120)
    address: str = Field(..., min_length=2, max_length=240)
    kids: List[str] = Field(default_factory=list)
    passenger_seats: int = Field(default=4, ge=1, le=12)
    full_name: str = Field(..., min_length=2, max_length=120)
    email: Optional[EmailStr] = None
    phone: Optional[str] = None
    reminder_channel: ReminderChannel = "both"


class GroupCreateResponse(BaseModel):
    group_id: UUID
    group_name: str
    invite_code: str
    household_id: UUID
    member_id: UUID
    full_name: str


@app.post("/groups", response_model=GroupCreateResponse, status_code=201)
def create_group(payload: GroupCreateRequest):
    raw_code = (payload.invite_code or "").strip().upper()
    with get_db() as (conn, cur):
        if raw_code:
            cur.execute("SELECT id FROM groups WHERE upper(invite_code) = %s", (raw_code,))
            if cur.fetchone():
                raise HTTPException(status_code=409, detail="That invite code is already taken. Try another.")
            cur.execute(
                """
                INSERT INTO groups (name, season_label, invite_code)
                VALUES (%s, %s, %s)
                RETURNING id, name, invite_code
                """,
                (payload.name.strip(), payload.season_label, raw_code),
            )
        else:
            cur.execute(
                """
                INSERT INTO groups (name, season_label)
                VALUES (%s, %s)
                RETURNING id, name, invite_code
                """,
                (payload.name.strip(), payload.season_label),
            )
        grp = cur.fetchone()

        # Seed default categories so new groups can immediately add events
        cur.execute(
            """
            INSERT INTO categories (group_id, name, color, arrival_buffer_min, pickup_buffer_min)
            VALUES
              (%s, 'Practice', 'blue', 10, 5),
              (%s, 'Game', 'emerald', 25, 10)
            """,
            (grp["id"], grp["id"]),
        )

        cur.execute(
            """
            INSERT INTO households (group_id, name, address, kids, passenger_seats)
            VALUES (%s, %s, %s, %s, %s)
            RETURNING id
            """,
            (grp["id"], payload.household_name.strip(), payload.address.strip(), payload.kids, payload.passenger_seats),
        )
        hh = cur.fetchone()

        cur.execute(
            """
            INSERT INTO members (
              household_id, group_id, full_name, role_label, phone, email,
              access_role, can_message, reminder_channel
            )
            VALUES (%s, %s, %s, 'Parent', %s, %s, 'set_availability', TRUE, %s)
            RETURNING id, full_name
            """,
            (hh["id"], grp["id"], payload.full_name.strip(), payload.phone, payload.email, payload.reminder_channel),
        )
        mem = cur.fetchone()
        conn.commit()

    return GroupCreateResponse(
        group_id=grp["id"],
        group_name=grp["name"],
        invite_code=grp["invite_code"],
        household_id=hh["id"],
        member_id=mem["id"],
        full_name=mem["full_name"],
    )


@app.delete("/groups/{group_id}")
def delete_group(group_id: UUID, member: Dict[str, Any] = Depends(require_set_availability)):
    if member["group_id"] != group_id:
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN,
            detail="You can only delete a carpool group you belong to.",
        )
    with get_db() as (conn, cur):
        cur.execute("DELETE FROM groups WHERE id = %s RETURNING id, name", (group_id,))
        deleted = cur.fetchone()
        if not deleted:
            raise HTTPException(status_code=404, detail="Group not found.")
        conn.commit()
    return {"deleted": True, "group_id": str(deleted["id"]), "name": deleted["name"]}


class InviteJoinRequest(BaseModel):
    invite_code: str = Field(..., min_length=3, max_length=32)
    contact: str = Field(..., description="Member email address or phone number")


class InviteJoinResponse(BaseModel):
    group_id: UUID
    group_name: str
    member_id: UUID
    full_name: str
    access_role: AccessRole
    can_message: bool


@app.post("/auth/join", response_model=InviteJoinResponse)
def join_with_invite_code(payload: InviteJoinRequest):
    code = payload.invite_code.strip().upper()
    contact = payload.contact.strip().lower()
    with get_db() as (_, cur):
        cur.execute("SELECT id, name FROM groups WHERE upper(invite_code) = %s", (code,))
        grp = cur.fetchone()
        if not grp:
            raise HTTPException(status_code=404, detail="Invalid invite code.")
        cur.execute(
            """
            SELECT * FROM members
            WHERE group_id = %s
              AND (lower(coalesce(email, '')) = %s OR regexp_replace(coalesce(phone, ''), '[^0-9+]', '', 'g') = regexp_replace(%s, '[^0-9+]', '', 'g'))
            LIMIT 1
            """,
            (grp["id"], contact, contact),
        )
        mem = cur.fetchone()
        if not mem:
            raise HTTPException(status_code=404, detail="No member found with that email or phone in this group.")

    return InviteJoinResponse(
        group_id=grp["id"],
        group_name=grp["name"],
        member_id=mem["id"],
        full_name=mem["full_name"],
        access_role=mem["access_role"],
        can_message=mem["can_message"],
    )


@app.post("/cron/send-upcoming-reminders")
def cron_send_upcoming_reminders(x_cron_secret: Optional[str] = Header(default=None)):
    if CRON_SECRET and x_cron_secret != CRON_SECRET:
        raise HTTPException(status_code=status.HTTP_403_FORBIDDEN, detail="Invalid cron secret.")

    now = datetime.now()
    dispatched = []
    with get_db() as (conn, cur):
        cur.execute(
            """
            SELECT * FROM events
            WHERE (reminder_24h_sent = FALSE OR reminder_2h_sent = FALSE)
              AND event_date >= CURRENT_DATE - INTERVAL '1 day'
              AND event_date <= CURRENT_DATE + INTERVAL '2 days'
            """
        )
        events = cur.fetchall()

        for ev in events:
            ev_dt = datetime.combine(ev["event_date"], ev["start_time"])
            hours_until = (ev_dt - now).total_seconds() / 3600.0

            if not ev["reminder_24h_sent"] and 2.0 < hours_until <= 24.0:
                body = f"24-Hour Reminder: {ev['title']} tomorrow at {ev['venue_name']} ({_format_time(ev['start_time'])}). Check CarpoolSync for your pickup ETA."
                _dispatch_to_group(ev["group_id"], body, f"Tomorrow: {ev['title']}", None, "reminder")
                cur.execute("UPDATE events SET reminder_24h_sent = TRUE WHERE id = %s", (ev["id"],))
                dispatched.append({"event_id": str(ev["id"]), "window": "24h"})

            if not ev["reminder_2h_sent"] and 0.0 < hours_until <= 2.0:
                body = f"2-Hour Reminder: {ev['title']} starts soon at {_format_time(ev['start_time'])} ({ev['venue_name']})."
                _dispatch_to_group(ev["group_id"], body, f"Starting Soon: {ev['title']}", None, "reminder")
                cur.execute("UPDATE events SET reminder_2h_sent = TRUE WHERE id = %s", (ev["id"],))
                dispatched.append({"event_id": str(ev["id"]), "window": "2h"})

        conn.commit()
    return {"checked": len(events), "dispatched": dispatched}
