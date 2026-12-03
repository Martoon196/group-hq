"""Named staff CRM access (docs/staff-crm.md).

/desk             the sales desk: each granted brand's shared queue, a lead page with its named timeline and every
                  day-to-day action (note, call, assign, stage, appointment, follow-up task, contact update, send or reply).
/desk/activity    outreach, appointments, deal progress and closed sales by person, brand and date. Staff see their own.
/team             the account owner's screen: staff logins, brand access (granted and revoked in Relaunch72) and the
                  business senders each brand's staff may send from.

Every CRM read and write goes to Relaunch72 as the signed-in person (app.services.staff_crm). Relaunch72 checks that
person's own active membership of the brand on every call; the brand list kept here only decides what to show.
"""
from __future__ import annotations

import re
from datetime import datetime, timedelta, timezone
from urllib.parse import urlencode
from zoneinfo import ZoneInfo

from fastapi import APIRouter, Depends, Form, HTTPException, Request
from fastapi.responses import HTMLResponse
from sqlalchemy import func, select
from sqlalchemy.orm import Session

from ..auth import check_origin, generate_password, hash_password, require_admin, require_user
from ..db import get_db
from ..models import StaffBrandAccess, User, utcnow
from ..services import staff_crm
from ..services.audit import audit
from ..services.keys import normalise_email
from ..services.staff_crm import CALL_OUTCOMES, StaffCrmRefused, label
from ..templating import go, render

router = APIRouter(dependencies=[Depends(check_origin)])
LONDON = ZoneInfo("Europe/London")
UUID = re.compile(r"^[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}$")
EMAIL = re.compile(r"^[^\s@<>]+@[^\s@<>]+\.[^\s@<>]+$")
VIEWS = {"all": "Shared queue", "mine": "Assigned to me", "unassigned": "Unassigned"}
ACTIVITY_LABELS = {
    "crm.note.added": "Note", "crm.call.logged": "Call", "crm.contact.assigned": "Reassigned",
    "crm.opportunity.stage_changed": "Deal stage", "crm.appointment.booked": "Appointment booked",
    "crm.contact.updated": "Contact updated", "crm.message.queued": "Message sent", "crm.message.received": "Message received",
    "crm.task.created": "Task created", "crm.task.completed": "Task completed",
    "crm.message.review_closed": "Email review closed",
}
# A task's own wording for refusals Relaunch72 shares with deals.
TASK_REFUSALS = {"stale_record": "Someone changed this task a moment ago. Refresh and try again.",
                 "invalid_state": "That task is no longer open. Refresh to see its current state."}


def _no_store(response):
    response.headers["Cache-Control"] = "no-store"
    return response


def _desk_brand(db: Session, user: User, brand: str) -> str:
    """The brand, if this login may work it here. Relaunch72 checks the membership again on the call itself."""
    if brand not in staff_crm.brands_for(db, user):
        raise HTTPException(status_code=403, detail="You do not have access to this brand.")
    return brand


def _actor_id(db: Session, user: User, brand: str) -> str | None:
    return None if user.is_admin else staff_crm.rl72_user_id(db, user, brand)


def _uuid(value: str) -> str:
    value = (value or "").strip().lower()
    if not UUID.fullmatch(value):
        raise HTTPException(status_code=400, detail="That record reference is not valid.")
    return value


def _lead_path(brand: str, contact_id: str) -> str:
    return f"/desk/{brand}/leads/{contact_id}"


# ---- the sales desk ----------------------------------------------------------------------------------------------
@router.get("/desk", response_class=HTMLResponse)
def desk_home(request: Request, db: Session = Depends(get_db), user: User = Depends(require_user)):
    brands = staff_crm.brands_for(db, user)
    if len(brands) == 1 and not user.is_admin and not request.query_params.get("ok") and not request.query_params.get("err"):
        return go(f"/desk/{brands[0]}")
    return _no_store(render(request, "desk_home.html", {"user": user, "section": "desk", "brands": brands, "label": label,
                                                         "configured": staff_crm.configured()}))


@router.get("/desk/activity", response_class=HTMLResponse)
def desk_activity(request: Request, db: Session = Depends(get_db), user: User = Depends(require_user)):
    q = request.query_params
    allowed = staff_crm.brands_for(db, user)
    brand = q.get("brand", "")
    brands = [brand] if brand in allowed else allowed
    start, end = staff_crm.report_window(q.get("from"), q.get("to"))
    staff = _staff_people(db) if user.is_admin else []
    who_id = q.get("staff", "") if user.is_admin else ""
    who = next((p for p in staff if str(p["user"].id) == who_id), None)
    per_brand, problems, items = {}, [], []
    for b in brands:
        rl72_id = None
        if who is not None:
            rl72_id = who["rl72"].get(b)
            if not rl72_id:
                continue        # never granted this brand, so no activity there
        try:
            result = staff_crm.call(user, b, "staffActivity", actor_user_id=_actor_id(db, user, b),
                                    **{"from": start.isoformat(), "to": end.isoformat(), "staffUserId": rl72_id})
        except StaffCrmRefused as refused:
            problems.append(f"{label(b)}: {refused}")
            continue
        per_brand[b] = result
        for item in result.get("items", []):
            items.append({**item, "brand": b})
    items.sort(key=lambda i: str(i.get("at") or ""), reverse=True)
    brand_totals = {b: _sum(r.get("totals", [])) for b, r in per_brand.items()}
    ctx = {"user": user, "section": "desk_activity" if not user.is_admin else "desk", "brands": allowed, "brand": brand if brand in allowed else "",
           "label": label, "staff": staff, "who": who, "start": start.strftime("%Y-%m-%d"),
           "end": (end - timedelta(days=1)).strftime("%Y-%m-%d"),
           "people": staff_crm.merge_totals(per_brand), "brand_totals": brand_totals, "items": items[:300],
           "truncated": len(items) > 300 or any(r.get("truncated") for r in per_brand.values()), "problems": problems,
           "activity_label": ACTIVITY_LABELS, "when": _when}
    return _no_store(render(request, "desk_activity.html", ctx))


def _sum(rows: list[dict]) -> dict:
    return {k: sum(int(r.get(k) or 0) for r in rows) for k in staff_crm.TOTAL_KEYS}


@router.get("/desk/{brand}", response_class=HTMLResponse)
def desk_queue(brand: str, request: Request, db: Session = Depends(get_db), user: User = Depends(require_user)):
    brand = _desk_brand(db, user, brand)
    view = request.query_params.get("view", "all")
    view = view if view in VIEWS else "all"
    try:
        offset = max(0, min(100000, int(request.query_params.get("offset", "0"))))
    except ValueError:
        offset = 0
    page, problem = None, ""
    try:
        page = staff_crm.call(user, brand, "staffQueue", actor_user_id=_actor_id(db, user, brand), view=view, limit=50, offset=offset)
    except StaffCrmRefused as refused:
        problem = str(refused)
    return _no_store(render(request, "desk_queue.html", {"user": user, "section": "desk", "brand": brand, "label": label,
        "brands": staff_crm.brands_for(db, user), "views": VIEWS, "view": view, "page": page, "problem": problem,
        "offset": offset, "when": _when}))


@router.get("/desk/{brand}/leads/{contact_id}", response_class=HTMLResponse)
def desk_lead(brand: str, contact_id: str, request: Request, db: Session = Depends(get_db), user: User = Depends(require_user)):
    brand = _desk_brand(db, user, brand)
    contact_id = _uuid(contact_id)
    try:
        lead = staff_crm.call(user, brand, "staffLead", actor_user_id=_actor_id(db, user, brand), contactId=contact_id)
    except StaffCrmRefused as refused:
        if refused.status in (403, 404):
            raise HTTPException(status_code=refused.status, detail=str(refused)) from None
        return _no_store(render(request, "desk_lead.html", {"user": user, "section": "desk", "brand": brand, "label": label,
                                                            "lead": None, "problem": str(refused)}, 503))
    senders = [s for s in lead.get("senders", []) if s.get("status") == "active"]
    sendable = []
    for point in lead.get("points", []):
        for sender in senders:
            channel = sender["channel"]
            fits = (channel == "email" and point["kind"] == "email") or (channel in ("sms", "whatsapp") and point["kind"] in ("phone", "whatsapp"))
            if fits:
                sendable.append({"point": point, "sender": sender, "blocked": (point.get("blocked") or {}).get(channel)})
    inbound = [m for m in lead.get("messages", []) if m.get("direction") == "inbound"]
    ctx = {"user": user, "section": "desk", "brand": brand, "label": label, "lead": lead, "problem": "",
           "sendable": sendable, "inbound": inbound, "outcomes": CALL_OUTCOMES, "activity_label": ACTIVITY_LABELS,
           "stage_names": {s["id"]: s["name"] for s in lead.get("stages", [])}, "when": _when,
           "keys": {name: staff_crm.new_key() for name in ("note", "call", "assign", "stage", "appointment", "task", "done", "contact", "send", "reply")}}
    ctx.update({"email_status": staff_crm.EMAIL_STATUS, "email_events": staff_crm.EMAIL_EVENTS, "reason": staff_crm.email_reason})
    return _no_store(render(request, "desk_lead.html", ctx))


def _act(db: Session, user: User, brand: str, contact_id: str, action: str, ok: str, refusals: dict | None = None, **payload):
    """Run one lead action and come back to the lead with its outcome."""
    brand = _desk_brand(db, user, brand)
    contact_id = _uuid(contact_id)
    try:
        result = staff_crm.call(user, brand, action, actor_user_id=_actor_id(db, user, brand), contactId=contact_id, **payload)
    except StaffCrmRefused as refused:
        return go(_lead_path(brand, contact_id), err=(refusals or {}).get(refused.code, str(refused)))
    if result.get("disposition") == "replayed":
        ok = "Already done: that form had been submitted before, so nothing was repeated."
    elif action == "staffSend":
        kind, sentence = staff_crm.send_outcome(result)
        return go(_lead_path(brand, contact_id), **{kind: sentence})
    return go(_lead_path(brand, contact_id), ok=ok)


def _key(value: str) -> str:
    value = (value or "").strip()
    if not re.fullmatch(r"[A-Za-z0-9_-]{8,100}", value):
        raise HTTPException(status_code=400, detail="This form has expired. Refresh the page and try again.")
    return value


def _text(value: str, limit: int) -> str:
    return (value or "").strip()[:limit]


@router.post("/desk/{brand}/leads/{contact_id}/note")
def lead_note(brand: str, contact_id: str, body: str = Form(""), key: str = Form(""), db: Session = Depends(get_db),
              user: User = Depends(require_user)):
    if not body.strip():
        return go(_lead_path(brand, contact_id), err="Write the note first.")
    return _act(db, user, brand, contact_id, "staffNote", "Note added.", body=_text(body, 5000), commandKey=_key(key))


@router.post("/desk/{brand}/leads/{contact_id}/call")
def lead_call(brand: str, contact_id: str, outcome: str = Form(""), notes: str = Form(""), minutes: str = Form(""),
              direction: str = Form("outbound"), key: str = Form(""), db: Session = Depends(get_db), user: User = Depends(require_user)):
    if outcome not in CALL_OUTCOMES:
        return go(_lead_path(brand, contact_id), err="Choose how the call went.")
    duration = int(minutes) if minutes.strip().isdigit() and 0 <= int(minutes) <= 600 else None
    return _act(db, user, brand, contact_id, "staffCall", "Call logged.", outcome=outcome, notes=_text(notes, 5000) or None,
                durationMinutes=duration, direction="inbound" if direction == "inbound" else "outbound", commandKey=_key(key))


@router.post("/desk/{brand}/leads/{contact_id}/assign")
def lead_assign(brand: str, contact_id: str, owner: str = Form(""), key: str = Form(""), db: Session = Depends(get_db),
                user: User = Depends(require_user)):
    target = _uuid(owner) if owner else None
    return _act(db, user, brand, contact_id, "staffAssign", "Lead reassigned." if target else "Lead unassigned.",
                ownerUserId=target, commandKey=_key(key))


@router.post("/desk/{brand}/leads/{contact_id}/stage")
def lead_stage(brand: str, contact_id: str, opportunity: str = Form(""), stage: str = Form(""), version: str = Form(""),
               note: str = Form(""), key: str = Form(""), db: Session = Depends(get_db), user: User = Depends(require_user)):
    if not version.isdigit():
        return go(_lead_path(brand, contact_id), err="Refresh the page and try again.")
    return _act(db, user, brand, contact_id, "staffMoveStage", "Deal moved.", opportunityId=_uuid(opportunity), stageId=_uuid(stage),
                expectedRowVersion=int(version), note=_text(note, 2000) or None, commandKey=_key(key))


@router.post("/desk/{brand}/leads/{contact_id}/appointment")
def lead_appointment(brand: str, contact_id: str, starts: str = Form(""), minutes: str = Form("30"), location: str = Form(""),
                     notes: str = Form(""), assignee: str = Form(""), key: str = Form(""), db: Session = Depends(get_db),
                     user: User = Depends(require_user)):
    try:
        local = datetime.strptime(starts.strip(), "%Y-%m-%dT%H:%M").replace(tzinfo=LONDON)
    except ValueError:
        return go(_lead_path(brand, contact_id), err="Choose the appointment's date and time.")
    if not location.strip():
        return go(_lead_path(brand, contact_id), err="Say where the appointment is: an address, phone or video link.")
    duration = int(minutes) if minutes.strip().isdigit() and 5 <= int(minutes) <= 480 else 30
    return _act(db, user, brand, contact_id, "staffAppointment", "Appointment booked.",
                startsAt=local.astimezone(timezone.utc).isoformat(), durationMinutes=duration, location=_text(location, 200),
                notes=_text(notes, 2000) or None, assigneeUserId=_uuid(assignee) if assignee else None, commandKey=_key(key))


@router.post("/desk/{brand}/leads/{contact_id}/task")
def lead_task(brand: str, contact_id: str, title: str = Form(""), due: str = Form(""), assignee: str = Form(""), notes: str = Form(""),
              key: str = Form(""), db: Session = Depends(get_db), user: User = Depends(require_user)):
    """An internal follow-up on this lead: nothing is sent to the customer. Relaunch72 records who set it."""
    if not title.strip():
        return go(_lead_path(brand, contact_id), err="Say what the follow-up is.")
    try:
        local = datetime.strptime(due.strip(), "%Y-%m-%dT%H:%M").replace(tzinfo=LONDON)
    except ValueError:
        return go(_lead_path(brand, contact_id), err="Choose when the follow-up is due.")
    return _act(db, user, brand, contact_id, "staffCreateTask", "Follow-up task added.", title=_text(title, 240),
                dueAt=local.astimezone(timezone.utc).isoformat(), assigneeUserId=_uuid(assignee) if assignee else None,
                description=_text(notes, 2000) or None, commandKey=_key(key))


@router.post("/desk/{brand}/leads/{contact_id}/tasks/{task_id}/complete")
def lead_task_complete(brand: str, contact_id: str, task_id: str, version: str = Form(""), key: str = Form(""),
                       db: Session = Depends(get_db), user: User = Depends(require_user)):
    if not version.isdigit():
        return go(_lead_path(brand, contact_id), err="Refresh the page and try again.")
    return _act(db, user, brand, contact_id, "staffCompleteTask", "Task completed.", refusals=TASK_REFUSALS, taskId=_uuid(task_id),
                expectedRowVersion=int(version), commandKey=_key(key))


@router.post("/desk/{brand}/leads/{contact_id}/contact")
def lead_contact(brand: str, contact_id: str, name: str = Form(""), company: str = Form(""), point_kind: str = Form(""),
                 point_value: str = Form(""), key: str = Form(""), db: Session = Depends(get_db), user: User = Depends(require_user)):
    add = None
    if point_value.strip():
        if point_kind not in ("email", "phone"):
            return go(_lead_path(brand, contact_id), err="Choose whether the new detail is an email or a phone number.")
        add = {"kind": point_kind, "value": _text(point_value, 320)}
    if not name.strip() and not company.strip() and add is None:
        return go(_lead_path(brand, contact_id), err="Nothing to update.")
    return _act(db, user, brand, contact_id, "staffUpdateContact", "Contact updated.", displayName=_text(name, 200) or None,
                companyName=_text(company, 200) or None, addPoint=add, commandKey=_key(key))


@router.post("/desk/{brand}/leads/{contact_id}/send")
def lead_send(brand: str, contact_id: str, route: str = Form(""), subject: str = Form(""), body: str = Form(""),
              key: str = Form(""), db: Session = Depends(get_db), user: User = Depends(require_user)):
    point, _, sender = route.partition(":")
    if not body.strip():
        return go(_lead_path(brand, contact_id), err="Write the message first.")
    return _act(db, user, brand, contact_id, "staffSend", "Message sent from the business sender.", pointId=_uuid(point),
                senderId=_uuid(sender), subject=_text(subject, 300) or None, body=_text(body, 10000), commandKey=_key(key))


@router.post("/desk/{brand}/leads/{contact_id}/reply")
def lead_reply(brand: str, contact_id: str, message: str = Form(""), subject: str = Form(""), body: str = Form(""),
               key: str = Form(""), db: Session = Depends(get_db), user: User = Depends(require_user)):
    """A reply names only the message it answers: Relaunch72 sends it from the business address the customer wrote to."""
    if not body.strip():
        return go(_lead_path(brand, contact_id), err="Write the reply first.")
    return _act(db, user, brand, contact_id, "staffSend", "Reply sent from the address the customer wrote to.",
                inReplyToMessageId=_uuid(message), subject=_text(subject, 300) or None, body=_text(body, 10000), commandKey=_key(key))


def _when(value) -> str:
    """An ISO time from Relaunch72 in UK time."""
    if not value:
        return ""
    try:
        moment = datetime.fromisoformat(str(value).replace("Z", "+00:00"))
    except ValueError:
        return ""
    return moment.astimezone(LONDON).strftime("%d %b %Y %H:%M")


# ---- the account owner's team screen -----------------------------------------------------------------------------
def _staff_people(db: Session) -> list[dict]:
    users = list(db.scalars(select(User).where(User.role == "staff").order_by(func.lower(User.email))))
    rows = list(db.scalars(select(StaffBrandAccess).where(StaffBrandAccess.user_id.in_([u.id for u in users])))) if users else []
    out = []
    for u in users:
        mine = [r for r in rows if r.user_id == u.id]
        out.append({"user": u, "access": {r.brand: r for r in mine},
                    "rl72": {r.brand: r.rl72_user_id for r in mine if r.rl72_user_id}})
    return out


def _team_ctx(request: Request, db: Session, user: User, **extra) -> dict:
    return {"user": user, "section": "team", "people": _staff_people(db), "brands": staff_crm.staff_brands(), "label": label,
            "configured": staff_crm.configured(), **extra}


@router.get("/team", response_class=HTMLResponse)
def team(request: Request, db: Session = Depends(get_db), user: User = Depends(require_admin)):
    return _no_store(render(request, "team.html", _team_ctx(request, db, user)))


@router.post("/team", response_class=HTMLResponse)
def team_create(request: Request, email: str = Form(""), name: str = Form(""), db: Session = Depends(get_db),
                user: User = Depends(require_admin)):
    email = normalise_email(email)
    name = _text(name, 120)
    if not email or not EMAIL.fullmatch(email) or len(email) > 254:
        return render(request, "team.html", _team_ctx(request, db, user, error="Enter the person's work email address."), 400)
    if not name:
        return render(request, "team.html", _team_ctx(request, db, user, error="Enter the person's name as customers and the team should see it."), 400)
    if db.scalar(select(User).where(func.lower(User.email) == email)):
        return render(request, "team.html", _team_ctx(request, db, user, error="That email already has a Group HQ login."), 409)
    password = generate_password(16)
    person = User(email=email, display_name=name, role="staff", password_hash=hash_password(password), is_active=True,
                  must_change_password=True)
    db.add(person)
    db.flush()
    audit(db, user, "staff.create", f"user:{person.id}", after={"email": email, "name": name})
    db.commit()
    # Shown once, on this response only; never stored in clear or put in a URL.
    return _no_store(render(request, "team.html", _team_ctx(request, db, user, created={"email": email, "name": name, "password": password})))


def _person(db: Session, user_id: int) -> User:
    person = db.get(User, user_id)
    if person is None or person.role != "staff":
        raise HTTPException(status_code=404, detail="No such staff login.")
    return person


@router.post("/team/{user_id}/grant")
def team_grant(user_id: int, brand: str = Form(""), db: Session = Depends(get_db), user: User = Depends(require_admin)):
    person = _person(db, user_id)
    if brand not in staff_crm.staff_brands():
        return go("/team", err="Choose a brand.")
    if not person.is_active:
        return go("/team", err="Turn this login back on before granting access.")
    try:
        result = staff_crm.call(user, brand, "staffGrant", email=person.email, displayName=person.display_name)
    except StaffCrmRefused as refused:
        return go("/team", err=f"{label(brand)}: {refused}")
    rl72_id = str(result.get("userId") or "").lower()
    row = db.scalar(select(StaffBrandAccess).where(StaffBrandAccess.user_id == person.id, StaffBrandAccess.brand == brand))
    if row is None:
        row = StaffBrandAccess(user_id=person.id, brand=brand)
        db.add(row)
    row.rl72_user_id = rl72_id if UUID.fullmatch(rl72_id) else None
    row.granted_by_id, row.granted_at, row.revoked_by_id, row.revoked_at = user.id, utcnow(), None, None
    audit(db, user, "staff.grant", f"user:{person.id}", after={"brand": brand, "rl72UserId": row.rl72_user_id})
    db.commit()
    return go("/team", ok=f"{person.name} can now work {label(brand)} leads.")


def _revoke(db: Session, admin: User, person: User, brand: str) -> str:
    """Revoke in Relaunch72 first; the local row follows only when Relaunch72 confirmed. '' on success."""
    try:
        staff_crm.call(admin, brand, "staffRevoke", email=person.email)
    except StaffCrmRefused as refused:
        return f"{label(brand)}: {refused}"
    row = db.scalar(select(StaffBrandAccess).where(StaffBrandAccess.user_id == person.id, StaffBrandAccess.brand == brand))
    if row is not None and row.revoked_at is None:
        row.revoked_at, row.revoked_by_id = utcnow(), admin.id
    audit(db, admin, "staff.revoke", f"user:{person.id}", after={"brand": brand})
    return ""


@router.post("/team/{user_id}/revoke")
def team_revoke(user_id: int, brand: str = Form(""), db: Session = Depends(get_db), user: User = Depends(require_admin)):
    person = _person(db, user_id)
    if brand not in staff_crm.staff_brands():
        return go("/team", err="Choose a brand.")
    problem = _revoke(db, user, person, brand)
    db.commit()
    if problem:
        return go("/team", err=problem)
    return go("/team", ok=f"{person.name} can no longer work {label(brand)} leads. Their past activity stays on each lead.")


@router.post("/team/{user_id}/disable")
def team_disable(user_id: int, db: Session = Depends(get_db), user: User = Depends(require_admin)):
    """Someone leaves: every brand is revoked in Relaunch72, then the login is switched off. History keeps their name."""
    person = _person(db, user_id)
    problems = [p for row in staff_crm.access_rows(db, person) if (p := _revoke(db, user, person, row.brand))]
    person.is_active = False
    audit(db, user, "staff.disable", f"user:{person.id}")
    db.commit()
    if problems:
        return go("/team", err="Login switched off, but " + "; ".join(problems) + " Try revoking again.")
    return go("/team", ok=f"{person.name}'s login is off and their brand access revoked. Their past activity stays on each lead.")


@router.post("/team/{user_id}/enable")
def team_enable(user_id: int, db: Session = Depends(get_db), user: User = Depends(require_admin)):
    person = _person(db, user_id)
    person.is_active = True
    audit(db, user, "staff.enable", f"user:{person.id}")
    db.commit()
    return go("/team", ok=f"{person.name}'s login is back on. Grant the brands they should work.")


@router.post("/team/{user_id}/reset", response_class=HTMLResponse)
def team_reset(user_id: int, request: Request, db: Session = Depends(get_db), user: User = Depends(require_admin)):
    """A new one-time password and a fresh authenticator enrolment, e.g. for a lost phone. Signs them out everywhere."""
    person = _person(db, user_id)
    password = generate_password(16)
    person.password_hash = hash_password(password)
    person.must_change_password = True
    person.totp_secret = person.totp_last_used = person.totp_pending_secret = person.totp_pending_at = None
    audit(db, user, "staff.reset", f"user:{person.id}")
    db.commit()
    return _no_store(render(request, "team.html", _team_ctx(request, db, user,
                     created={"email": person.email, "name": person.name, "password": password, "reset": True})))


# ---- owner review of emails Postmark has not confirmed (Relaunch72 0163) ----------------------------------------------
@router.get("/team/email/reviews", response_class=HTMLResponse)
def email_reviews(request: Request, db: Session = Depends(get_db), user: User = Depends(require_admin)):
    """Each staff email held as "Needs review": who sent it, when it was handed to Postmark and what Postmark has confirmed.

    Closing a review records the owner's reason beside the email. It never re-sends the email and never marks it delivered:
    Relaunch72 keeps checking with Postmark, and anything Postmark confirms later shows here and on the lead.
    """
    brands = staff_crm.staff_brands()
    brand = request.query_params.get("brand") or (brands[0] if brands else "")
    if brand not in brands:
        raise HTTPException(status_code=400, detail="Choose a brand.")
    reviews, problem = {"open": [], "closed": []}, ""
    try:
        answer = staff_crm.call(user, brand, "staffEmailReviews")
        reviews = {"open": answer.get("open") or [], "closed": answer.get("closed") or []}
    except StaffCrmRefused as refused:
        problem = "Email reviews are not available in this brand's CRM yet (Relaunch72 migration 0163)." \
            if refused.code in ("invalid_action", "staff_email_unavailable") else str(refused)
    ctx = {"user": user, "section": "team", "brand": brand, "brands": brands, "label": label, "reviews": reviews, "problem": problem,
           "when": _when, "reason": staff_crm.email_reason, "email_status": staff_crm.EMAIL_STATUS,
           "email_events": staff_crm.EMAIL_EVENTS, "confirmed": staff_crm.PROVIDER_CONFIRMED,
           "outcomes": staff_crm.REVIEW_OUTCOMES, "keys": {item["messageId"]: staff_crm.new_key() for item in reviews["open"]}}
    return _no_store(render(request, "team_email_reviews.html", ctx))


@router.post("/team/email/reviews/{message_id}/close")
def email_review_close(message_id: str, brand: str = Form(""), outcome: str = Form(""), reason: str = Form(""), key: str = Form(""),
                       db: Session = Depends(get_db), user: User = Depends(require_admin)):
    """Close one review as "Unconfirmed" with the owner's note. Relaunch72 records it on the lead; the email is untouched."""
    back = "/team/email/reviews?" + urlencode({"brand": brand})
    if brand not in staff_crm.staff_brands():
        return go(back, err="Choose a brand.")
    message_id = _uuid(message_id)
    if outcome not in staff_crm.REVIEW_OUTCOMES:
        return go(back, err="An email Postmark has not confirmed can only be closed as Unconfirmed.")
    note = _text(reason, 2000)
    if not note:
        return go(back, err="Write what you found out (for example, what the contact said) before closing the review.")
    command_key = _key(key)
    try:
        result = staff_crm.call(user, brand, "staffEmailReviewClose", messageId=message_id, outcome=outcome, reason=note,
                                commandKey=command_key)
    except StaffCrmRefused as refused:
        return go(back, err=str(refused))
    if result.get("disposition") == "replayed":
        return go(back, ok="Already done: that form had been submitted before, so nothing was repeated.")
    audit(db, user, "staff.email_review.close", f"brand:{brand}",
          after={"messageId": message_id, "outcome": outcome, "reason": note, "reviewId": result.get("reviewId"),
                 "activityId": result.get("activityId"), "messageStatus": result.get("messageStatus")})
    db.commit()
    return go(back, ok="Review closed as Unconfirmed and recorded on the lead's timeline. The email was not sent again; "
                       "Postmark is still checked and anything it confirms later shows here.")


# ---- business senders ---------------------------------------------------------------------------------------------
@router.get("/team/senders", response_class=HTMLResponse)
def senders(request: Request, db: Session = Depends(get_db), user: User = Depends(require_admin)):
    brands = staff_crm.staff_brands()
    brand = request.query_params.get("brand") or (brands[0] if brands else "")
    if brand not in brands:
        raise HTTPException(status_code=400, detail="Choose a brand.")
    rows, problem = [], ""
    try:
        rows = staff_crm.call(user, brand, "staffSenders").get("senders", [])
    except StaffCrmRefused as refused:
        problem = str(refused)
    # Whether this brand's own email connection would send now (Relaunch72 0161). Absent: the test transport only.
    email = None
    if not problem:
        try:
            email = staff_crm.call(user, brand, "staffEmailStatus")
        except StaffCrmRefused:
            email = None
    on_domain = {s["id"]: s.get("onConnectionDomain") for s in (email or {}).get("senders", [])}
    return _no_store(render(request, "team_senders.html", {"user": user, "section": "team", "brand": brand, "brands": brands,
                                                            "label": label, "senders": rows, "problem": problem, "email": email,
                                                            "on_domain": on_domain, "reason": staff_crm.email_reason}))


@router.post("/team/senders")
def sender_save(brand: str = Form(""), channel: str = Form(""), sender_label: str = Form(""), address: str = Form(""),
                db: Session = Depends(get_db), user: User = Depends(require_admin)):
    back = "/team/senders?" + urlencode({"brand": brand})
    if brand not in staff_crm.staff_brands() or channel not in ("email", "sms", "whatsapp"):
        return go(back, err="Choose a brand and a channel.")
    if not sender_label.strip() or not address.strip():
        return go(back, err="Give the sender the name customers see and its address or number.")
    try:
        staff_crm.call(user, brand, "senderSave", channel=channel, label=_text(sender_label, 120), address=_text(address, 320))
    except StaffCrmRefused as refused:
        return go(back, err=str(refused))
    audit(db, user, "staff.sender.save", f"brand:{brand}", after={"channel": channel, "label": sender_label, "address": address})
    db.commit()
    return go(back, ok="Sender saved. Staff can send from it now.")


@router.post("/team/senders/{sender_id}/status")
def sender_status(sender_id: str, brand: str = Form(""), status: str = Form(""), db: Session = Depends(get_db),
                  user: User = Depends(require_admin)):
    back = "/team/senders?" + urlencode({"brand": brand})
    if brand not in staff_crm.staff_brands() or status not in ("active", "disabled"):
        return go(back, err="Choose a brand and a status.")
    try:
        staff_crm.call(user, brand, "senderSetStatus", senderId=_uuid(sender_id), status=status)
    except StaffCrmRefused as refused:
        return go(back, err=str(refused))
    audit(db, user, "staff.sender.status", f"brand:{brand}", after={"senderId": sender_id, "status": status})
    db.commit()
    return go(back, ok="Sender switched on." if status == "active" else "Sender switched off. Staff can no longer send from it.")


@router.post("/team/senders/{sender_id}/transport")
def sender_transport(sender_id: str, brand: str = Form(""), transport: str = Form(""), db: Session = Depends(get_db),
                     user: User = Depends(require_admin)):
    """Send this email sender through the brand's own approved email connection, or back to the test transport."""
    back = "/team/senders?" + urlencode({"brand": brand})
    if brand not in staff_crm.staff_brands() or transport not in ("test", "postmark_connection"):
        return go(back, err="Choose a brand and how the sender sends.")
    try:
        staff_crm.call(user, brand, "senderBind", senderId=_uuid(sender_id), transport=transport)
    except StaffCrmRefused as refused:
        return go(back, err=str(refused) if refused.code != "invalid_sender" else "Only an email sender can use the brand's email connection.")
    audit(db, user, "staff.sender.transport", f"brand:{brand}", after={"senderId": sender_id, "transport": transport})
    db.commit()
    return go(back, ok="Sender now sends through the brand's email connection, when that connection is approved and sending."
              if transport == "postmark_connection" else "Sender is back on the test transport.")
