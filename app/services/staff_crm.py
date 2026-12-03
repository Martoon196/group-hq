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
                "hnh": "Hello New Home", "ordris": "Ordris", "group": "Group"}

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
    "email_bounced": "This contact's email address bounced, so email to it is stopped. Nothing was sent.",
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
    "staff_email_unavailable": "Staff email is not available in this brand's CRM yet (Relaunch72 migration 0161).",
    "review_closed": "This email's review was already closed. Its record is shown under Closed reviews.",
    "review_not_open": ("This email no longer needs review: Postmark has answered for it, or it is not held for review. "
                        "Nothing was recorded. Refresh to see what Postmark confirmed."),
}

# Why a staff email is waiting or did not go (Relaunch72 0161 hold and failure codes), as a sentence.
EMAIL_REASONS = {
    "sending_off": "staff email is not switched on yet; it stays queued",
    "brand_not_enabled": "staff email is not switched on for this brand",
    "not_connected": "the brand's email connection is not connected",
    "not_live": "the brand's email connection is not sending yet",
    "not_allowed": "the founder has switched this brand's email off",
    "not_approved": "the brand's email has not been approved for live sending",
    "needs_test": "the brand's email connection needs a passed test",
    "needs_footer": "the brand's email connection needs its business name and address",
    "owner_paused": "the brand's email is paused",
    "paused": "the brand's email is paused by sender protection",
    "account_held": "email sending is held for the account",
    "off": "the brand's email protection is off",
    "sample_wait": "the first emails are being checked before more go",
    "sample_held": "the first emails are held for review",
    "cap": "the brand's sending limit for now is reached",
    "daily_cap": "the brand's daily sending limit is reached",
    "hourly_cap": "the brand's hourly sending limit is reached",
    "test_limit": "the test-email limit for this hour is reached",
    "switched_off_here": "stored email connections are switched off on this server",
    "unreadable": "the brand's email connection could not be opened",
    "unavailable": "the brand's email settings could not be read",
    "sender_not_on_connection": "the sender address is not on the brand's approved email domain",
    "test_mode_recipient": "the brand's email is in test mode, so only its test addresses receive email",
    "protection_unavailable": "sender protection could not be checked",
    "connection_unavailable": "the provider cannot be asked yet",
    "provider_unavailable": "the provider could not be reached",
    "retry_scheduled": "the provider was busy; it will try again automatically",
    "outcome_unknown": "the provider did not answer; it may already have gone, so it is only checked with the provider, never sent again",
    "confirming": "the provider has not confirmed it yet. It may already have gone, so it is checked with the provider and never sent again automatically",
    "needs_review": "the provider has not confirmed it for 24 hours. It may have been sent: check with the contact before sending again. It is never re-sent automatically",
    "not_found": "not in the provider's records yet",
    "lease_expired": "the sending worker stopped before the provider answered",
    "lease_lost": "another worker took it over; nothing was sent from here",
    "email_bounced": "the contact's email address bounced",
    "soft_bounce": "the receiving server could not take it (temporary failure)",
    "spam_complaint": "the contact reported it as spam; email to them is stopped",
    "unsubscribed": "the contact unsubscribed at the provider; email to them is stopped",
    "staff_email_unavailable": "staff email is not available in this brand's CRM yet",
    "opted_out": "the contact opted out",
    "permission_withdrawn": "the contact withdrew permission",
    "contact_archived": "the contact is archived",
    "point_removed": "the contact detail was removed",
    "channel_mismatch": "the sender cannot reach that contact detail",
    "sender_unavailable": "the sender was switched off",
    "sender_changed": "the sender's sending route changed after it was queued",
    "staff_access_revoked": "the person who sent it no longer has access",
    "workspace_inactive": "the brand's CRM is not active",
    "expired": "it waited more than 72 hours",
    "gave_up": "the provider kept failing after 5 attempts",
    "inactive_recipient": "the recipient's address is inactive at the provider",
    "invalid_address": "the recipient's address is not valid",
    "sender_refused": "the provider refused the sender",
    "reserved_address": "the address is a reserved test address",
    "bounced": "the email bounced",
    "hard_bounce": "the email bounced",
}
EMAIL_STATUS = {"queued": "Queued", "dispatching": "Sending", "unconfirmed": "Not confirmed yet", "provider_accepted": "Accepted by provider", "delivered": "Delivered",
                "test_delivered": "Recorded (test)", "failed": "Not delivered", "received": "Received"}
EMAIL_EVENTS = {"claimed": "Looked up the last attempt", "held": "Held", "provider_accepted": "Accepted by provider",
                "reconciled": "Found at the provider", "retry_scheduled": "Will retry", "outcome_unknown": "No answer from provider",
                "failed": "Not sent", "delivered": "Delivered", "bounced": "Bounced", "looked_up": "Checked with the provider",
                "review_needed": "Needs review", "complained": "Contact stopped email",
                "review_closed": "Review closed by the owner (unconfirmed)"}
# What Postmark has confirmed about an email held for review (Relaunch72 0163 `provider.confirmed`). An empty look-up is
# not evidence either way, so "none" never reads as sent or as not sent.
PROVIDER_CONFIRMED = {"none": "Nothing confirmed by Postmark yet", "accepted": "Accepted by Postmark",
                      "delivered": "Delivered (Postmark recorded the delivery)", "bounced": "Bounced (reported by Postmark)",
                      "complained": "Accepted by Postmark; the contact then reported it as spam",
                      "failed": "Not delivered"}
REVIEW_OUTCOMES = {"unconfirmed": "Unconfirmed"}


def email_reason(code: str | None) -> str:
    return EMAIL_REASONS.get(code or "", (code or "").replace("_", " "))


def send_outcome(result: dict) -> tuple[str, str]:
    """('ok' | 'err', sentence) for what happened to a staff message just sent."""
    status, code = result.get("status"), result.get("code")
    if status == "test_delivered":
        return "ok", "Message recorded from the business sender (test transport)."
    if status in ("provider_accepted", "delivered"):
        return "ok", f"Email handed to the provider from {result.get('senderAddress')}. Its delivery shows on the timeline."
    if status == "failed":
        return "err", f"Not sent: {email_reason(code)}. It shows on the timeline as not delivered."
    if status in ("dispatching", "unconfirmed"):
        return "ok", ("Sent to the provider, which did not answer. It may already have gone, so it is checked with the provider "
                      "and never sent again automatically. Its state shows on the timeline.")
    if code:
        return "ok", f"Saved and queued: {email_reason(code)}. It goes automatically when that clears."
    return "ok", "Saved and queued."


class StaffCrmRefused(Exception):
    """Relaunch72 said no, or could not be reached. .code is its refusal code ('unavailable' when there was no answer)."""

    def __init__(self, code: str, status: int = 0):
        self.code, self.status = code, status
        super().__init__(MESSAGES.get(code, "The CRM did not confirm that. Nothing was changed; try again."))


def staff_brands() -> list[str]:
    """The brands the sales desk offers, in the configured order."""
    return [b for b in config.GHQ_STAFF_CRM_BRANDS if b in BRAND_LABELS]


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
