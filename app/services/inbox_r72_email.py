"""KPUK customer email replies that Relaunch72 could not attach to a lead (Relaunch72 0164), as a read-only Inbox account.

Relaunch72 attaches a reply to a lead only when it names one of the brand's own staff emails, is addressed to that
email's business sender and comes from the address the email went to. A matched reply goes straight onto the lead's
timeline on the sales desk. Every other reply is kept by Relaunch72 with the reason it was not attached, and read here,
one conversation per reply, so the owner can see it in the Inbox. Nothing here sends, links or attaches: the reply is
answered from the lead's page on the sales desk, and the Inbox's own CRM link and reply controls are not offered.

The list is the brand owner's (staffEmailInbound is owner-only in Relaunch72), so the Inbox reads it as the signed-in
admin and Relaunch72 refuses anyone else.
"""
import uuid
from types import SimpleNamespace

from .. import config
from .inbox_providers import Account, InboxError, clean

BRAND = "kp"
ACCOUNT_KEY = "kp-email-replies"
ACCOUNT_ID = "kp-unmatched-email-replies"

# Why Relaunch72 did not attach a reply (0164 reasons), as a sentence for the owner.
REASONS = {
    "no_reference": "It does not name any email we sent, so it could be about anything.",
    "unknown_reference": "The email it names is not one of this brand's staff emails that was handed to Postmark.",
    "sender_mismatch": "It came from a different address from the one our email went to.",
    "recipient_mismatch": "It was not addressed to the business sender that sent our email.",
    "ambiguous": "It names emails sent to more than one contact.",
    "contact_unavailable": "The contact or their email address has since been removed or archived.",
}


def account():
    """The Inbox account, when the sales desk can reach this brand's Relaunch72 CRM; otherwise none."""
    from . import staff_crm
    if not staff_crm.configured() or BRAND not in staff_crm.staff_brands():
        return None
    return Account(key=ACCOUNT_KEY, brand=BRAND, channel="email", label="Key Properties UK · Email replies to check",
                   provider="r72_email", account_id=ACCOUNT_ID, token=config.R72_GROUP_HQ_INBOX_SECRET, can_reply=False)


def native_id(value):
    try:
        if not isinstance(value, str) or str(uuid.UUID(value)) != value:
            raise ValueError()
    except ValueError:
        raise InboxError("invalid_provider_response") from None
    return value


def _address(value):
    text = clean(value, 320) if isinstance(value, str) else None
    if not text or "@" not in text:
        raise InboxError("invalid_provider_response")
    return text.lower()


def _person(value):
    return {"name": clean(value.get("name"), 200)} if isinstance(value, dict) and value.get("name") else None


def _contact(value):
    if not isinstance(value, dict):
        return None
    return {"id": native_id(value.get("id")), "name": clean(value.get("name"), 200) if value.get("name") else None}


class EmailRepliesReader:
    def __init__(self, connection, actor_email):
        self.connection = connection
        self.actor = SimpleNamespace(email=actor_email)

    def replies(self):
        """Relaunch72's unmatched replies for this brand, newest first, checked field by field."""
        from .staff_crm import StaffCrmRefused, call
        if self.connection.provider != "r72_email" or self.connection.account_id != ACCOUNT_ID:
            raise InboxError("unbound_target")
        try:
            result = call(self.actor, BRAND, "staffEmailInbound", outcome="unmatched")
        except StaffCrmRefused as refused:
            if refused.code in ("invalid_action", "invalid_request", "staff_unavailable", "staff_email_unavailable"):
                raise InboxError("setup_needed") from None
            if refused.code in ("owner_only", "forbidden_scope", "actor_mismatch"):
                raise InboxError("permission_needed") from None
            raise InboxError("provider_unavailable") from None
        rows = result.get("replies")
        if result.get("outcome") != "unmatched" or not isinstance(rows, list) or len(rows) > 500:
            raise InboxError("invalid_provider_response")
        replies = []
        for r in rows:
            if not isinstance(r, dict) or r.get("outcome") != "unmatched" or r.get("messageId") or r.get("contact"):
                raise InboxError("invalid_provider_response")
            sender = r.get("from") if isinstance(r.get("from"), dict) else {}
            replied = r.get("repliedTo") if isinstance(r.get("repliedTo"), dict) else None
            to = r.get("to") if isinstance(r.get("to"), list) else []
            replies.append({
                "id": native_id(r.get("id")), "reason": r.get("reason") if r.get("reason") in REASONS else None,
                "reason_text": REASONS.get(r.get("reason"), "Relaunch72 could not tell which lead it belongs to."),
                "from": _address(sender.get("address")), "from_name": clean(sender.get("name"), 200) if sender.get("name") else None,
                "to": [clean(a, 320) for a in to[:50] if isinstance(a, str)],
                "subject": clean(r.get("subject"), 300) if r.get("subject") else None,
                "body": clean(r.get("body"), 10000) if isinstance(r.get("body"), str) else "",
                "attachments": r.get("attachments") if isinstance(r.get("attachments"), int) else 0,
                "received_at": clean(r.get("receivedAt"), 100), "recorded_at": clean(r.get("recordedAt"), 100),
                "replied_to": None if replied is None else {
                    "message_id": native_id(replied.get("messageId")), "contact": _contact(replied.get("contact")),
                    "subject": clean(replied.get("subject"), 300) if replied.get("subject") else None,
                    "at": clean(replied.get("at"), 100) if replied.get("at") else None, "sent_by": _person(replied.get("sentBy")),
                    "sender": {"label": clean((replied.get("sender") or {}).get("label"), 200) if (replied.get("sender") or {}).get("label") else None,
                               "address": clean((replied.get("sender") or {}).get("address"), 320) if (replied.get("sender") or {}).get("address") else None}},
            })
        return replies

    def conversations(self):
        threads = [{"id": r["id"], "participant_id": r["from"],
                    "name": f"{r['from_name']} <{r['from']}>" if r["from_name"] else r["from"],
                    "preview": (r["subject"] or "(no subject)") + " · " + r["reason_text"],
                    "updated_at": r["received_at"], "unread": None} for r in self.replies()]
        return threads, False

    def reply(self, thread_id, participant_id):
        """One unmatched reply, by its Relaunch72 id, still from the same address it was listed with."""
        native_id(thread_id)
        found = next((r for r in self.replies() if r["id"] == thread_id), None)
        if found is None or found["from"] != participant_id:
            raise InboxError("unbound_target")
        return found

    def messages(self, thread_id, participant_id, cursor=None):
        return [message(self.reply(thread_id, participant_id))], None


def message(r):
    """The reply as the Inbox shows a received message. It cannot be answered from the Inbox."""
    return {"id": r["id"], "direction": "incoming", "body": r["body"], "reply_state": None, "can_reply": False,
            "contact_id": None, "name": r["from_name"] or r["from"], "occurred_at": r["received_at"], "subject": r["subject"]}
