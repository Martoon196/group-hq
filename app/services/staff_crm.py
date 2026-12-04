"""The sales desk's calls to Relaunch72's named-staff CRM actions (docs/staff-crm.md).

Every call is signed with the person's own Group HQ email. Relaunch72 resolves that email to the person's own RL72
user, checks their active membership of the brand's workspace and records every action under them, never under the
brand owner. When this Group HQ already knows the person's RL72 user ID (from a grant), it is sent as actorUserId and
Relaunch72 refuses the call if it resolves anyone else.

Writes carry a commandKey made when the form was drawn, so a double submit or a retry after a timeout applies once.
"""
from __future__ import annotations

import re
import uuid
from datetime import datetime, timedelta, timezone

import httpx
from sqlalchemy import select
from sqlalchemy.orm import Session

from .. import config
from ..models import StaffBrandAccess, User, utcnow
from .inbox_crm import signed_post

BRAND_LABELS = {"piuk": "Prop Invest UK", "kp": "KPUK", "pp": "Property Predator", "mhp": "Martin Howard Property",
                "hnh": "Hello New Home", "ordris": "Ordris", "group": "Group", "hto": "Help the Orphans"}

# Set by tests to an httpx.MockTransport; None in production (the real network).
TRANSPORT = None

CALL_OUTCOMES = {"connected": "Spoke to them", "no_answer": "No answer", "voicemail": "Left a voicemail",
                 "callback_requested": "Asked for a call back", "wrong_number": "Wrong number", "not_interested": "Not interested"}

# Relaunch72's refusal codes, as a sentence the person can act on. Anything else is a generic failure.
MESSAGES = {
    "forbidden_scope": "You do not have access to this brand's CRM. Ask the account owner.",
    "owner_only": "Only the account owner can do that.",
    "actor_mismatch": "Your Group HQ login does not match your CRM user. Ask the account owner to check your access.",
    "opted_out": "This contact has opted out of that channel. Nothing was sent.",
    "permission_withdrawn": "This contact has withdrawn permission for that channel. Nothing was sent.",
    "contact_archived": "This contact is archived. Nothing was sent.",
    "point_removed": "That contact detail has been removed. Nothing was sent.",
    "channel_mismatch": "That sender cannot reach that contact detail. Choose a matching sender.",
    "sender_mismatch": "A reply goes from the business address the customer wrote to. Nothing was sent.",
    "point_mismatch": "A reply goes to the contact detail the customer wrote from. Nothing was sent.",
    "sender_unavailable": "That sender is switched off. Choose another.",
    "assignee_unavailable": "That person no longer has access to this brand.",
    "task_not_found": "That task is not on this lead in this brand's CRM.",
    "task_closed": "That task was already completed. Refresh to see who completed it.",
    "contact_not_found": "That lead is not in this brand's CRM.",
    "not_found": "That record was not found in this brand's CRM.",
    "stale_record": "Someone changed this deal a moment ago. Refresh and try again.",
    "request_conflict": "That form was already used for something else. Refresh and try again.",
    "request_in_progress": "That action is still being processed. Refresh in a moment.",
    "invalid_state": "That change is not allowed from the deal's current state.",
    "invalid_contact_point": "Enter an email address, or a phone number in international format such as +447700900123.",
    "invalid_sender": "Enter a sender email address, or a phone number in international format such as +447700900123.",
    "invalid_request": "Some details were missing or not in the expected format. Nothing was changed.",
    "reply_unavailable": "That message cannot be replied to from here.",
    "already_assigned": "That lead is already assigned to that person.",
    "own_access": "You cannot change your own access.",
    "not_staff_membership": "That person has a different role in this brand's CRM; change it in Relaunch72.",
    "user_not_active": "That person's CRM user is not active. Check it in Relaunch72.",
    "already_in_use": "That is already in use.",
    "staff_unavailable": "The staff CRM is not switched on for this brand yet.",
}


class StaffCrmRefused(Exception):
    """Relaunch72 said no, or could not be reached. .code is its refusal code ('unavailable' when there was no answer)."""

    def __init__(self, code: str, status: int = 0):
        self.code, self.status = code, status
        super().__init__(MESSAGES.get(code, "The CRM did not confirm that. Nothing was changed; try again."))


def staff_brands() -> list[str]:
    """The brands the sales desk offers, in the configured order."""
    configured_brands = (*config.GHQ_STAFF_CRM_BRANDS, *config.GHQ_STAFF_CRM_ADDITIONAL_BRANDS)
    if config.GHQ_STAFF_CRM_HTO_ENABLED:
        configured_brands = (*configured_brands, "hto")
    return list(dict.fromkeys(brand for brand in configured_brands if brand in BRAND_LABELS))


def label(brand: str) -> str:
    return BRAND_LABELS.get(brand, brand)


def configured() -> bool:
    return 32 <= len(config.R72_GROUP_HQ_INBOX_SECRET) <= 256


def access_rows(db: Session, user: User, *, active_only: bool = True) -> list[StaffBrandAccess]:
    q = select(StaffBrandAccess).where(StaffBrandAccess.user_id == user.id)
    if active_only:
        q = q.where(StaffBrandAccess.revoked_at.is_(None))
    return list(db.scalars(q.order_by(StaffBrandAccess.brand)))


def brands_for(db: Session, user: User) -> list[str]:
    """Admins see every desk brand. Staff see the brands granted to them and still offered."""
    offered = staff_brands()
    if user.is_admin:
        return offered
    granted = {row.brand for row in access_rows(db, user)}
    return [b for b in offered if b in granted]


def rl72_user_id(db: Session, user: User, brand: str) -> str | None:
    row = db.scalar(select(StaffBrandAccess).where(StaffBrandAccess.user_id == user.id, StaffBrandAccess.brand == brand,
                                                   StaffBrandAccess.revoked_at.is_(None)))
    return row.rl72_user_id if row else None


def new_key() -> str:
    return str(uuid.uuid4())


_CODE = re.compile(r"[a-z_]{1,60}")


def call(user: User, brand: str, action: str, *, actor_user_id: str | None = None, **payload) -> dict:
    """One staff action as `user`. Returns Relaunch72's answer for this brand, or raises StaffCrmRefused."""
    if brand not in staff_brands():
        raise StaffCrmRefused("forbidden_scope", 403)
    if not configured():
        raise StaffCrmRefused("staff_unavailable", 503)
    value = {k: v for k, v in payload.items() if v is not None}
    value.update({"brand": brand, "action": action, "actorEmail": user.email, "requestId": str(uuid.uuid4())})
    if actor_user_id:
        value["actorUserId"] = actor_user_id
    try:
        response = signed_post(value, transport=TRANSPORT, timeout=15)
    except httpx.HTTPError:
        raise StaffCrmRefused("unavailable") from None
    if response.status_code != 200:
        try:
            code = response.json().get("error")
        except (ValueError, AttributeError):
            code = None
        raise StaffCrmRefused(code if isinstance(code, str) and _CODE.fullmatch(code) else "unavailable", response.status_code)
    try:
        if len(response.content) > 2_097_152:
            raise ValueError()
        result = response.json()
        if not isinstance(result, dict) or result.get("brand") != brand:
            raise ValueError()
        uuid.UUID(str(result["workspaceId"]))
    except (ValueError, KeyError, TypeError):
        raise StaffCrmRefused("unavailable") from None
    return result


def parse_day(value: str | None, default: datetime) -> datetime:
    try:
        return datetime.strptime((value or "").strip(), "%Y-%m-%d").replace(tzinfo=timezone.utc)
    except ValueError:
        return default


def report_window(start: str | None, end: str | None) -> tuple[datetime, datetime]:
    """[from, to) for the activity view: whole UTC days, the last 30 by default, at most 366 days."""
    today = utcnow().replace(hour=0, minute=0, second=0, microsecond=0, tzinfo=timezone.utc)
    end_day = parse_day(end, today)
    start_day = parse_day(start, end_day - timedelta(days=29))
    if start_day > end_day:
        start_day, end_day = end_day, start_day
    if end_day - start_day > timedelta(days=365):
        start_day = end_day - timedelta(days=365)
    return start_day, end_day + timedelta(days=1)


TOTAL_KEYS = ("outreach", "calls", "messages", "appointments", "dealsProgressed", "salesClosed", "notes", "assignments",
              "tasksCreated", "tasksCompleted")


def merge_totals(per_brand: dict[str, dict]) -> list[dict]:
    """Totals per person across brands, keyed by RL72 user ID (one person has one RL72 user in every workspace)."""
    people: dict[str, dict] = {}
    for brand, result in per_brand.items():
        for row in result.get("totals", []):
            actor = row.get("actor") or {}
            key = str(actor.get("userId"))
            entry = people.setdefault(key, {"actor": actor, "brands": [], **{k: 0 for k in TOTAL_KEYS}})
            entry["brands"].append(brand)
            for k in TOTAL_KEYS:
                entry[k] += int(row.get(k) or 0)
    return sorted(people.values(), key=lambda e: (-e["outreach"], -e["salesClosed"], str(e["actor"].get("name"))))
