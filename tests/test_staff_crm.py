"""Named staff CRM access (docs/staff-crm.md), through the real Group HQ screens.

Relaunch72 is replaced by FakeRelaunch72: an httpx transport that checks the bridge signature and, like the real 0160
bridge, resolves the signed actorEmail to that person's own CRM user and active brand membership on every call. The
real database rules are proven in Relaunch72's own test (test/db/group-hq-staff-crm.integration.test.ts); this file
proves Group HQ sends each person's own identity, keeps staff to the desk and their granted brands, and shows the
named history. Synthetic people and leads only.
"""
from __future__ import annotations

import hashlib
import hmac
import json
import re
import uuid

import httpx
import pyotp
import pytest
from sqlalchemy import select

from app import config
from app.models import AuditLog, StaffBrandAccess, User
from app.services import staff_crm
from app.services.inbox_crm import PATH
from app.services.staff_crm import StaffCrmRefused
from tests.conftest import ADMIN_EMAIL, TEST_TOTP_SECRET, forget_last_code, login, session

SECRET = "staff-desk-test-credential-" * 2
ALICE = ("alice.staff@example.test", "Alice Staff", "KZXW6YTBOI4XG2LUMVZWC3TBNVSXI5DF")
BOB = ("bob.staff@example.test", "Bob Staff", "MFRGGZDFMZTWQ2LKNNWG23TPOBYXE43U")
NEW_PASSWORD = "a-staff-chosen-password-1"


class FakeRelaunch72:
    """The staff half of Relaunch72's signed bridge, in memory, for brands piuk and kp."""

    def __init__(self):
        self.workspaces = {"piuk": str(uuid.uuid4()), "kp": str(uuid.uuid4())}
        self.owner = {"userId": str(uuid.uuid4()), "name": "Founder"}
        self.users: dict[str, dict] = {}            # email -> {userId, name}
        self.members = {b: {} for b in self.workspaces}   # brand -> userId -> status
        self.contacts = {b: {} for b in self.workspaces}
        self.senders = {b: [] for b in self.workspaces}
        self.receipts: dict[tuple, dict] = {}
        self.stage_ids = {name: str(uuid.uuid4()) for name in ("New", "Qualified", "Won")}
        self.stage_names = {v: k for k, v in self.stage_ids.items()}
        self.calls: list[dict] = []
        self.delivered: list[dict] = []
        # What Relaunch72 0161 reports for a send from a sender bound to the brand's email connection (first in, first out).
        self.email_outcomes: list[dict] = []
        # Customer email replies each brand's Postmark connection received (0164), oldest first.
        self.email_replies: dict[str, list[dict]] = {}

    # -- fixtures -------------------------------------------------------------------------------------------------
    def lead(self, brand, name, *, email_consent="granted"):
        cid = str(uuid.uuid4())
        self.contacts[brand][cid] = {"id": cid, "name": name, "owner": None, "timeline": [], "messages": [], "tasks": [],
            "points": [{"id": str(uuid.uuid4()), "kind": "email", "value": f"{name.split()[0].lower()}@example.test", "consent": email_consent},
                       {"id": str(uuid.uuid4()), "kind": "phone", "value": "+447700900123", "consent": "granted"}],
            "opportunity": {"id": str(uuid.uuid4()), "status": "open", "stage": "New", "rowVersion": 1, "pipelineId": "p"}}
        return cid

    def task(self, brand, cid, title, due, *, assignee=None, created_by=None):
        """A task as Relaunch72 holds it; created_by None is a task written before the desk (no creating activity)."""
        t = {"id": str(uuid.uuid4()), "title": title, "dueAt": due, "assignee": assignee or self.owner["userId"], "status": "open",
             "rowVersion": 1, "createdBy": created_by, "completedBy": None}
        self.contacts[brand][cid]["tasks"].append(t)
        return t["id"]

    def _task_view(self, t, brand):
        person = lambda uid: self._person(uid, brand) if uid else None
        return {"id": t["id"], "title": t["title"], "description": None, "dueAt": t["dueAt"], "status": t["status"], "rowVersion": t["rowVersion"],
                "assignee": person(t["assignee"]), "createdBy": person(t["createdBy"]), "createdAt": None,
                "completedBy": person(t["completedBy"]), "completedAt": None}

    def _open_tasks(self, c):
        return sorted((t for t in c["tasks"] if t["status"] == "open"), key=lambda t: t["dueAt"])

    def inbound(self, brand, cid, sender_address, body):
        c = self.contacts[brand][cid]
        sender = next(s for s in self.senders[brand] if s["address"] == sender_address)
        message = {"id": str(uuid.uuid4()), "direction": "inbound", "channel": sender["channel"], "body": body, "subject": "Question",
                   "sender": dict(sender), "pointId": c["points"][0]["id"], "at": "2026-12-01T10:00:00Z", "status": "received"}
        c["messages"].append(message)
        c["timeline"].insert(0, self._event("crm.message.received", "Inbound message", None, sender=sender,
                                            delivery={"status": "received"}, shown={"kind": "webhook", "name": "Customer (inbound)"}))
        return message["id"]

    # -- the bridge -----------------------------------------------------------------------------------------------
    def __call__(self, request: httpx.Request) -> httpx.Response:
        stamp, body = request.headers["X-GHQ-Timestamp"], request.content
        expected = hmac.new(SECRET.encode(), f"{stamp}\nPOST\n{PATH}\n".encode() + body, hashlib.sha256).hexdigest()
        if request.url.path != PATH or not hmac.compare_digest(expected, request.headers["X-GHQ-Signature"]):
            return httpx.Response(401, json={"error": "unauthorised"})
        data = json.loads(body)
        self.calls.append(data)
        brand = data["brand"]
        if brand not in self.workspaces:
            return httpx.Response(403, json={"error": "forbidden_scope"})
        actor = self._actor(brand, data["actorEmail"])
        if actor is None:
            return httpx.Response(403, json={"error": "forbidden_scope"})
        if data.get("actorUserId") and data["actorUserId"] != actor["userId"]:
            return httpx.Response(409, json={"error": "actor_mismatch"})
        try:
            result = getattr(self, data["action"])(brand, actor, data)
        except Refusal as refusal:
            return httpx.Response(refusal.status, json={"error": refusal.code})
        return httpx.Response(200, json={"brand": brand, "workspaceId": self.workspaces[brand], **result})

    def _actor(self, brand, email):
        user = self.users.get(email)
        if user and self.members[brand].get(user["userId"]) == "active":
            return {**user, "canManage": False}
        if email == ADMIN_EMAIL:
            return {**self.owner, "canManage": True}
        return None

    def _person(self, user_id, brand="piuk"):
        if user_id == self.owner["userId"]:
            return {"userId": user_id, "name": "Founder", "status": "active"}
        user = next((u for u in self.users.values() if u["userId"] == user_id), None)
        if user is None:
            return None
        return {"userId": user_id, "name": user["name"], "status": self.members[brand].get(user_id, "revoked")}

    def _event(self, kind, subject, actor, *, shown=None, **extra):
        return {"id": str(uuid.uuid4()), "type": kind, "channel": "crm", "at": "2026-12-02T09:00:00Z", "subject": subject, "body": None,
                "actor": shown or self._person(actor["userId"]), "actorUserId": actor["userId"] if actor else None,
                "sender": None, "delivery": None, "owner": None, "details": {}, **extra}

    def _once(self, brand, actor, data, apply):
        key = (brand, actor["userId"], data["commandKey"])
        if key in self.receipts:
            return {**self.receipts[key], "disposition": "replayed"}
        self.receipts[key] = apply()
        return {**self.receipts[key], "disposition": "applied"}

    def _contact(self, brand, data):
        contact = self.contacts[brand].get(data.get("contactId"))
        if contact is None:
            raise Refusal(404, "contact_not_found")
        return contact

    def _require_manager(self, actor):
        if not actor["canManage"]:
            raise Refusal(403, "owner_only")

    # -- actions --------------------------------------------------------------------------------------------------
    def staffQueue(self, brand, actor, data):
        rows = [c for c in self.contacts[brand].values() if data.get("view", "all") == "all"
                or (data["view"] == "mine" and c["owner"] == actor["userId"]) or (data["view"] == "unassigned" and c["owner"] is None)]
        return {"view": data.get("view", "all"), "nextOffset": None, "leads": [{"id": c["id"], "name": c["name"], "source": "synthetic",
                "lifecycle": "lead", "owner": self._person(c["owner"], brand) if c["owner"] else None, "updatedAt": None,
                "nextTaskAt": (self._open_tasks(c) or [{}])[0].get("dueAt"),
                "nextTask": ({"id": n["id"], "title": n["title"], "dueAt": n["dueAt"], "assignee": self._person(n["assignee"], brand)}
                             if (n := (self._open_tasks(c) or [None])[0]) else None),
                "lastActivityAt": None, "opportunity": {"id": c["opportunity"]["id"], "status": c["opportunity"]["status"],
                "stage": c["opportunity"]["stage"], "valueMinor": 0}} for c in rows]}

    def staffLead(self, brand, actor, data):
        c = self._contact(brand, data)
        def blocked(point, channel):
            if (channel == "email") != (point["kind"] == "email"):
                return "channel_mismatch"
            return "opted_out" if point["consent"] == "opted_out" else None
        members = [self._person(uid, brand) for uid, status in self.members[brand].items() if status == "active"] + [self._person(self.owner["userId"])]
        o = c["opportunity"]
        return {"actor": {"userId": actor["userId"], "name": actor["name"]},
                "contact": {"id": c["id"], "name": c["name"], "company": None, "lifecycle": "lead", "source": "synthetic",
                            "owner": self._person(c["owner"], brand) if c["owner"] else None, "rowVersion": 1, "createdAt": None},
                "points": [{**p, "isPrimary": i == 0, "blocked": {ch: blocked(p, ch) for ch in ("email", "sms", "whatsapp")}}
                           for i, p in enumerate(c["points"])],
                "opportunities": [{"id": o["id"], "name": "Deal", "status": o["status"], "pipelineId": "p", "stageId": self.stage_ids[o["stage"]],
                                   "stage": o["stage"], "rowVersion": o["rowVersion"], "valueMinor": 0, "currency": "GBP", "owner": None}],
                "stages": [{"id": self.stage_ids[s], "pipelineId": "p", "name": s, "position": i, "type": "won" if s == "Won" else "open"}
                           for i, s in enumerate(("New", "Qualified", "Won"))],
                "tasks": [self._task_view(t, brand) for t in self._open_tasks(c)],
                "nextTask": self._task_view(self._open_tasks(c)[0], brand) if self._open_tasks(c) else None,
                "timeline": [{**e, **({"actor": self._person(e["actorUserId"], brand)} if e.get("actorUserId") else {}),
                              "task": next((self._task_view(t, brand) for t in c["tasks"] if t["id"] == e.get("taskId")), None)}
                             for e in c["timeline"]],
                "messages": [{**m, "queuedBy": None, "inReplyTo": None} for m in c["messages"]],
                "members": members, "senders": [s for s in self.senders[brand] if s["status"] == "active"]}

    def staffNote(self, brand, actor, data):
        c = self._contact(brand, data)
        def apply():
            c["timeline"].insert(0, self._event("crm.note.added", "Note", actor, body=data["body"]))
            return {"contactId": c["id"]}
        return self._once(brand, actor, data, apply)

    def staffCall(self, brand, actor, data):
        c = self._contact(brand, data)
        def apply():
            c["timeline"].insert(0, self._event("crm.call.logged", "Call", actor, details={"outcome": data["outcome"]}))
            return {"contactId": c["id"]}
        return self._once(brand, actor, data, apply)

    def staffAssign(self, brand, actor, data):
        c = self._contact(brand, data)
        target = data.get("ownerUserId")
        if target and self.members[brand].get(target) != "active" and target != self.owner["userId"]:
            raise Refusal(409, "assignee_unavailable")
        def apply():
            before = c["owner"]
            c["owner"] = target
            c["timeline"].insert(0, self._event("crm.contact.assigned", f"Assigned to {self._person(target)['name']}" if target else "Unassigned",
                                                actor, owner={"from": self._person(before) if before else None,
                                                              "to": self._person(target) if target else None}))
            return {"contactId": c["id"], "ownerUserId": target}
        return self._once(brand, actor, data, apply)

    def staffMoveStage(self, brand, actor, data):
        c = self._contact(brand, data)
        o = c["opportunity"]
        if data["expectedRowVersion"] != o["rowVersion"]:
            raise Refusal(409, "stale_record")
        def apply():
            before, o["stage"], o["rowVersion"] = o["stage"], self.stage_names[data["stageId"]], o["rowVersion"] + 1
            o["status"] = "won" if o["stage"] == "Won" else "open"
            c["timeline"].insert(0, self._event("crm.opportunity.stage_changed", f"{before} → {o['stage']}", actor,
                                                details={"status": o["status"]}))
            return {"opportunityId": o["id"]}
        return self._once(brand, actor, data, apply)

    def staffAppointment(self, brand, actor, data):
        c = self._contact(brand, data)
        def apply():
            c["timeline"].insert(0, self._event("crm.appointment.booked", "Appointment", actor,
                                                details={"startsAt": data["startsAt"], "location": data["location"]}))
            return {"contactId": c["id"]}
        return self._once(brand, actor, data, apply)

    def staffCreateTask(self, brand, actor, data):
        c = self._contact(brand, data)
        if not str(data.get("title") or "").strip() or not str(data.get("dueAt") or "").endswith("+00:00"):
            raise Refusal(400, "invalid_request")
        assignee = data.get("assigneeUserId") or actor["userId"]
        if self.members[brand].get(assignee) != "active" and assignee != self.owner["userId"]:
            raise Refusal(409, "assignee_unavailable")
        def apply():
            task_id = self.task(brand, c["id"], data["title"], data["dueAt"], assignee=assignee, created_by=actor["userId"])
            c["timeline"].insert(0, self._event("crm.task.created", "Task created", actor, body=data.get("description"), taskId=task_id,
                                                details={"title": data["title"], "dueAt": data["dueAt"]}))
            return {"contactId": c["id"], "taskId": task_id, "rowVersion": 1}
        return self._once(brand, actor, data, apply)

    def staffCompleteTask(self, brand, actor, data):
        c = self._contact(brand, data)
        t = next((t for t in c["tasks"] if t["id"] == data.get("taskId")), None)
        if t is None:
            raise Refusal(404, "task_not_found")
        if (brand, actor["userId"], data["commandKey"]) not in self.receipts:
            if t["status"] != "open":
                raise Refusal(409, "task_closed")
            if data["expectedRowVersion"] != t["rowVersion"]:
                raise Refusal(409, "stale_record")
        def apply():
            t["status"], t["completedBy"], t["rowVersion"] = "completed", actor["userId"], t["rowVersion"] + 1
            c["timeline"].insert(0, self._event("crm.task.completed", "Task completed", actor, taskId=t["id"]))
            return {"contactId": c["id"], "taskId": t["id"], "rowVersion": t["rowVersion"]}
        return self._once(brand, actor, data, apply)

    def staffSend(self, brand, actor, data):
        c = self._contact(brand, data)
        if data.get("inReplyToMessageId"):
            inbound = next((m for m in c["messages"] if m["id"] == data["inReplyToMessageId"] and m["direction"] == "inbound"), None)
            if inbound is None:
                raise Refusal(404, "not_found")
            sender = inbound["sender"]
            point = next(p for p in c["points"] if p["id"] == inbound["pointId"])
            if data.get("senderId") and data["senderId"] != sender["id"]:
                raise Refusal(409, "sender_mismatch")
        else:
            sender = next((s for s in self.senders[brand] if s["id"] == data.get("senderId") and s["status"] == "active"), None)
            point = next((p for p in c["points"] if p["id"] == data.get("pointId")), None)
            if sender is None:
                raise Refusal(409, "sender_unavailable")
            if point is None:
                raise Refusal(404, "not_found")
        if point["consent"] in ("opted_out", "email_bounced"):
            raise Refusal(409, point["consent"])
        def apply():
            message_id = str(uuid.uuid4())
            outcome = {"status": "test_delivered"}
            if sender["transport"] == "postmark_connection":
                outcome = self.email_outcomes.pop(0) if self.email_outcomes else {"status": "provider_accepted"}
            if outcome["status"] in ("test_delivered", "provider_accepted"):
                self.delivered.append({"from": sender["address"], "to": point["value"], "body": data["body"], "by": actor["name"]})
            c["messages"].append({"id": message_id, "direction": "outbound", "channel": sender["channel"], "body": data["body"],
                                  "subject": data.get("subject"), "sender": dict(sender), "pointId": point["id"],
                                  "at": "2026-12-02T09:05:00Z", "status": outcome["status"]})
            delivery = {"messageId": message_id, "status": outcome["status"]}
            if sender["transport"] == "postmark_connection":
                delivery.update({"attempts": 1, "holdReason": outcome.get("hold", outcome.get("code")) if outcome["status"] in ("queued", "unconfirmed") else None,
                                 "failureCode": outcome.get("code") if outcome["status"] == "failed" else None, "nextAttemptAt": None,
                                 "events": [{"attempt": 1, "kind": "provider_accepted", "code": None, "at": "2026-12-02T09:05:01Z"}]
                                 if outcome["status"] == "provider_accepted" else []})
            c["timeline"].insert(0, self._event("crm.message.queued", data.get("subject") or "Message", actor, body=data["body"],
                                                sender={k: sender[k] for k in ("id", "label", "address", "transport")},
                                                delivery=delivery))
            return {"contactId": c["id"], "messageId": message_id, "senderAddress": sender["address"], "senderTransport": sender["transport"],
                    "status": outcome["status"], "code": outcome.get("code")}
        return self._once(brand, actor, data, apply)

    def staffActivity(self, brand, actor, data):
        who = data.get("staffUserId") if actor["canManage"] else actor["userId"]
        totals, items = {}, []
        for c in self.contacts[brand].values():
            for e in c["timeline"]:
                if not e.get("actorUserId") or (who and e["actorUserId"] != who):
                    continue
                bucket = totals.setdefault(e["actorUserId"], {k: 0 for k in staff_crm.TOTAL_KEYS})
                category = {"crm.message.queued": "messages", "crm.call.logged": "calls", "crm.note.added": "notes",
                            "crm.contact.assigned": "assignments", "crm.appointment.booked": "appointments",
                            "crm.task.created": "tasksCreated", "crm.task.completed": "tasksCompleted"}.get(e["type"])
                if e["type"] == "crm.opportunity.stage_changed":
                    category = "salesClosed" if e["details"].get("status") == "won" else "dealsProgressed"
                if category in ("messages", "calls"):
                    bucket["outreach"] += 1
                bucket[category] += 1
                items.append({"id": e["id"], "at": e["at"], "category": category, "type": e["type"], "subject": e["subject"],
                              "contact": {"id": c["id"], "name": c["name"]}, "actor": e["actor"]})
        return {"from": data["from"], "to": data["to"], "staffUserId": who, "truncated": False, "items": items,
                "totals": [{"actor": self._person(uid), **counts} for uid, counts in totals.items()]}

    def staffGrant(self, brand, actor, data):
        self._require_manager(actor)
        user = self.users.setdefault(data["email"], {"userId": str(uuid.uuid4()), "name": data.get("displayName") or data["email"]})
        self.members[brand][user["userId"]] = "active"
        return {"userId": user["userId"], "status": "active", "changed": True}

    def staffRevoke(self, brand, actor, data):
        self._require_manager(actor)
        user = self.users.get(data["email"])
        if user is None or user["userId"] not in self.members[brand]:
            raise Refusal(404, "not_found")
        self.members[brand][user["userId"]] = "revoked"
        return {"userId": user["userId"], "status": "revoked", "changed": True}

    def staffSenders(self, brand, actor, data):
        return {"senders": [s for s in self.senders[brand] if actor["canManage"] or s["status"] == "active"]}

    def senderSave(self, brand, actor, data):
        self._require_manager(actor)
        sender = {"id": str(uuid.uuid4()), "channel": data["channel"], "label": data["label"], "address": data["address"],
                  "transport": "test", "status": "active"}
        self.senders[brand].append(sender)
        return {"senderId": sender["id"]}

    def senderBind(self, brand, actor, data):
        self._require_manager(actor)
        sender = next((s for s in self.senders[brand] if s["id"] == data["senderId"]), None)
        if sender is None:
            raise Refusal(404, "not_found")
        if data["transport"] == "postmark_connection" and sender["channel"] != "email":
            raise Refusal(400, "invalid_sender")
        sender["transport"] = data["transport"]
        return {"senderId": sender["id"], "transport": sender["transport"]}

    def staffEmailStatus(self, brand, actor, data):
        self._require_manager(actor)
        connected = brand == "kp"
        return {"mode": "stub", "brandEnabled": connected,
                "connection": {"status": "verified", "mode": "live", "domain": "kpuk.example", "fromAddress": "hello@kpuk.example",
                               "sending": "live", "holdReason": None} if connected
                else {"status": "none", "mode": "off", "domain": None, "fromAddress": None, "sending": "held", "holdReason": "not_connected"},
                "senders": [{**s, "onConnectionDomain": connected and s["address"].endswith("@kpuk.example")}
                            for s in self.senders[brand] if s["channel"] == "email"]}

    # -- owner review of emails Postmark has not confirmed (Relaunch72 0163) -------------------------------------------
    def _held_emails(self, brand):
        """Each staff email on a lead's timeline with its delivery: (contact, timeline item, delivery)."""
        for c in self.contacts[brand].values():
            for item in c["timeline"]:
                if item["type"] == "crm.message.queued" and item.get("delivery") and "attempts" in item["delivery"]:
                    yield c, item, item["delivery"]

    @staticmethod
    def _evidence(d):
        """What Postmark has confirmed, as 0163 reports it from 0162's own records: never 'delivered' without a delivery."""
        events = d.get("events") or []
        looked = [e for e in events if e["kind"] in ("looked_up", "review_needed")]
        base = {"lookups": d.get("lookups", 0), "lastLookedAt": looked[-1]["at"] if looked else None, "nextLookupAt": d.get("nextAttemptAt")}
        last = lambda kind: next((e for e in reversed(events) if e["kind"] == kind), None)
        if d["status"] == "delivered" and last("delivered"):
            return {**base, "confirmed": "delivered", "at": last("delivered")["at"], "code": None}
        if d["status"] == "failed" and last("bounced"):
            return {**base, "confirmed": "bounced", "at": last("bounced")["at"], "code": d.get("failureCode")}
        if d["status"] == "provider_accepted":
            found = last("reconciled") or last("provider_accepted")
            return {**base, "confirmed": "accepted", "at": found["at"] if found else None, "code": None}
        return {**base, "confirmed": "none", "at": None, "code": None}

    def _review_item(self, brand, c, item, d):
        point = c["points"][0]
        return {"messageId": d["messageId"], "contact": {"id": c["id"], "name": c["name"]}, "to": point["value"],
                "sender": {"label": item["sender"]["label"], "address": item["sender"]["address"]}, "subject": item["subject"],
                "sentBy": item["actor"], "queuedAt": item["at"], "attemptedAt": "2026-12-02T09:05:01Z", "status": d["status"],
                "holdReason": d.get("holdReason"), "attempts": d.get("attempts", 1), "lookups": d.get("lookups", 0),
                "provider": self._evidence(d), "events": d.get("events") or [], "review": d.get("review")}

    def staffEmailReviews(self, brand, actor, data):
        self._require_manager(actor)
        held = [self._review_item(brand, c, item, d) for c, item, d in self._held_emails(brand)]
        return {"open": [r for r in held if r["review"] is None and r["status"] == "unconfirmed" and r["holdReason"] == "needs_review"],
                "closed": [r for r in held if r["review"] is not None]}

    def staffEmailReviewClose(self, brand, actor, data):
        self._require_manager(actor)
        if data.get("outcome") != "unconfirmed" or not (data.get("reason") or "").strip():
            raise Refusal(400, "invalid_request")
        key = (brand, actor["userId"], data["commandKey"])
        payload = (data["messageId"], data["outcome"], data["reason"])
        if key in self.receipts:
            if self.receipts[key].get("_payload") != payload:
                raise Refusal(409, "request_conflict")
            return {k: v for k, v in self.receipts[key].items() if k != "_payload"} | {"disposition": "replayed"}
        found = next(((c, item, d) for c, item, d in self._held_emails(brand) if d["messageId"] == data["messageId"]), None)
        if found is None:
            raise Refusal(404, "not_found")
        c, item, d = found
        if d.get("review"):
            raise Refusal(409, "review_closed")
        if d["status"] != "unconfirmed" or d.get("holdReason") != "needs_review":
            raise Refusal(409, "review_not_open")
        closed_at = "2026-12-03T12:00:00Z"
        activity = self._event("crm.message.review_closed", "Email review closed: unconfirmed", actor, body=data["reason"],
                               sender=item["sender"], delivery=d)
        d["review"] = {"outcome": "unconfirmed", "reason": data["reason"], "closedBy": self._person(actor["userId"]),
                       "closedAt": closed_at, "activityId": activity["id"], "messageStatusAtClose": d["status"],
                       "lookupsAtClose": d.get("lookups", 0)}
        d["events"].append({"attempt": 0, "kind": "review_closed", "code": None, "at": closed_at})
        c["timeline"].insert(0, activity)
        result = {"messageId": d["messageId"], "reviewId": str(uuid.uuid4()), "activityId": activity["id"], "closedAt": closed_at,
                  "messageStatus": d["status"], "outcome": "unconfirmed"}
        self.receipts[key] = {**result, "_payload": payload}
        return {**result, "disposition": "applied"}

    # -- customer email replies (Relaunch72 0164) --------------------------------------------------------------------
    def email_reply(self, brand, *, provider_id, rfc_id, sender, to, refs, body, subject="Re: Your viewing", name="Synthetic Customer"):
        """Postmark's inbound webhook reaching `brand`'s own connection. The 0164 rules, simplified: attached to a lead only
        through a reference to one of this brand's handed-over staff emails, addressed to its sender, from the address it
        went to; each provider message and Message-ID recorded once. The real rules are proven in Relaunch72's
        test/db/group-hq-staff-email-replies.integration.test.ts."""
        for row in self.email_replies.setdefault(brand, []):
            if row["_provider"] == provider_id or (rfc_id and row["_rfc"] == rfc_id):
                return {"outcome": row["outcome"], "reason": row["reason"], "replayed": True}
        sent = {}
        for c in self.contacts[brand].values():
            for m in c["messages"]:
                if m["direction"] == "outbound" and m["channel"] == "email" and m["sender"]["transport"] == "postmark_connection" \
                        and m["status"] in ("provider_accepted", "unconfirmed", "delivered", "failed"):
                    sent[f"ghq-{m['id']}@{m['sender']['address'].split('@')[1]}"] = (c, m)
        named = [sent[r] for r in refs if r in sent]
        c = m = None
        if not refs:
            reason = "no_reference"
        elif not named:
            reason = "unknown_reference"
        elif len({c["id"] for c, _ in named}) > 1:
            reason = "ambiguous"
        else:
            c, m = named[0]
            point = next(p for p in c["points"] if p["id"] == m["pointId"])
            reason = ("recipient_mismatch" if m["sender"]["address"] not in to else
                      "sender_mismatch" if sender != point["value"] else None)
        item = next((i for i in c["timeline"] if (i.get("delivery") or {}).get("messageId") == m["id"]), None) if m else None
        replied = {"messageId": m["id"], "contact": {"id": c["id"], "name": c["name"]}, "subject": m["subject"], "at": m["at"],
                   "sentBy": item["actor"] if item else None,
                   "sender": {"label": m["sender"]["label"], "address": m["sender"]["address"]}} if m else None
        row = {"_provider": provider_id, "_rfc": rfc_id, "id": str(uuid.uuid4()), "outcome": "unmatched" if reason else "matched",
               "reason": reason, "from": {"address": sender, "name": name}, "to": sorted(to), "subject": subject, "body": body,
               "attachments": 0, "receivedAt": "2026-12-03T10:00:00Z", "recordedAt": "2026-12-03T10:00:01Z",
               "contact": None, "messageId": None, "repliedTo": replied}
        if reason is None:
            inbound = {"id": str(uuid.uuid4()), "direction": "inbound", "channel": "email", "body": body, "subject": subject,
                       "sender": dict(m["sender"]), "pointId": m["pointId"], "at": "2026-12-03T10:00:00Z", "status": "received"}
            c["messages"].append(inbound)
            c["timeline"].insert(0, self._event("crm.message.received", f"Email reply received at {m['sender']['label']}", None,
                                                body=body, sender={k: m["sender"][k] for k in ("id", "label", "address", "transport")},
                                                delivery={"status": "received"}, shown={"kind": "webhook", "name": "Customer (email reply)"},
                                                replyTo={k: replied[k] for k in ("messageId", "subject", "at", "sentBy")}))
            row.update(contact={"id": c["id"], "name": c["name"]}, messageId=inbound["id"])
        self.email_replies[brand].append(row)
        return {"outcome": row["outcome"], "reason": reason, "replayed": False}

    def staffEmailInbound(self, brand, actor, data):
        self._require_manager(actor)
        outcome = data.get("outcome", "unmatched")
        if outcome not in ("unmatched", "matched"):
            raise Refusal(400, "invalid_request")
        rows = [{k: v for k, v in r.items() if not k.startswith("_")} for r in reversed(self.email_replies.get(brand, []))]
        return {"outcome": outcome, "replies": [r for r in rows if r["outcome"] == outcome]}

    def senderSetStatus(self, brand, actor, data):
        self._require_manager(actor)
        for s in self.senders[brand]:
            if s["id"] == data["senderId"]:
                s["status"] = data["status"]
        return {"senderId": data["senderId"], "status": data["status"]}


class Refusal(Exception):
    def __init__(self, status, code):
        super().__init__(code)
        self.status, self.code = status, code


@pytest.fixture
def rl72(monkeypatch):
    fake = FakeRelaunch72()
    monkeypatch.setattr(config, "R72_GROUP_HQ_INBOX_SECRET", SECRET)
    monkeypatch.setattr(config, "GHQ_STAFF_CRM_BRANDS", ("piuk", "kp"))
    monkeypatch.setattr(staff_crm, "TRANSPORT", httpx.MockTransport(fake))
    return fake


def _form_key(html: str, action: str) -> str:
    """The commandKey drawn into the form posting to `action`."""
    form = html[html.index(f'action="{action}"'):]
    return re.search(r'name="key" value="([^"]+)"', form).group(1)


def _create_staff(admin, person) -> tuple[int, str]:
    email, name, _ = person
    r = admin.post("/team", data={"email": email, "name": name})
    assert r.status_code == 200 and "data-one-time-password" in r.text and "Cache-Control" in r.headers
    password = re.search(r"One-time password: <code>([^<]+)</code>", r.text).group(1)
    with session() as db:
        user = db.scalar(select(User).where(User.email == email))
        assert user.role == "staff" and user.must_change_password and user.display_name == name
        assert password not in user.password_hash
        return user.id, password


def _staff_client(person, password):
    """Sign in with the one-time password, enrol the authenticator and choose a password, as a new starter would."""
    from fastapi.testclient import TestClient
    from app.main import app
    email, _, secret = person
    c = TestClient(app, follow_redirects=False)
    r = c.post("/login", data={"email": email, "password": password})
    assert r.headers["location"] == "/login/code"
    assert c.get("/login/code").status_code == 200          # enrolment page: offers a pending secret
    with session() as db:                                    # the test stands in for the phone: adopt a known secret
        user = db.scalar(select(User).where(User.email == email))
        user.totp_pending_secret = secret
        db.commit()
    r = c.post("/login/code", data={"code": pyotp.TOTP(secret).now()})
    assert r.status_code == 303
    r = c.get("/desk")
    assert r.status_code == 303 and r.headers["location"] == "/password?first=1"
    page = c.get("/password?first=1")
    assert "Choose your password" in page.text and "/password/keep" not in page.text
    r = c.post("/password", data={"current_password": password, "new_password": NEW_PASSWORD, "confirm_password": NEW_PASSWORD})
    assert r.status_code == 303 and r.headers["location"].startswith("/desk")
    return c


def _sign_in_again(person):
    from fastapi.testclient import TestClient
    from app.main import app
    email, _, secret = person
    c = TestClient(app, follow_redirects=False)
    forget_last_code(email)
    login(c, email, NEW_PASSWORD, secret)
    return c


@pytest.fixture
def team(admin_client, rl72):
    """Alice on Prop Invest UK and KPUK, Bob on Prop Invest UK only, two senders, one synthetic lead."""
    alice_id, alice_pw = _create_staff(admin_client, ALICE)
    bob_id, bob_pw = _create_staff(admin_client, BOB)
    for user_id, brand in ((alice_id, "piuk"), (alice_id, "kp"), (bob_id, "piuk")):
        r = admin_client.post(f"/team/{user_id}/grant", data={"brand": brand})
        assert r.status_code == 303 and "err=" not in r.headers["location"], r.headers["location"]
    for label, address in (("Prop Invest UK", "hello@propinvest.example"), ("Prop Invest UK deals", "deals@propinvest.example")):
        r = admin_client.post("/team/senders", data={"brand": "piuk", "channel": "email", "sender_label": label, "address": address})
        assert "ok=" in r.headers["location"]
    lead = rl72.lead("piuk", "Synthetic Lead")
    alice, bob = _staff_client(ALICE, alice_pw), _staff_client(BOB, bob_pw)
    return {"alice": alice, "bob": bob, "alice_id": alice_id, "bob_id": bob_id, "lead": lead}


def _rl72_id(user_id, brand):
    with session() as db:
        return db.scalar(select(StaffBrandAccess.rl72_user_id).where(StaffBrandAccess.user_id == user_id, StaffBrandAccess.brand == brand))


# ---- access ------------------------------------------------------------------------------------------------------
def test_staff_reach_only_the_desk_and_their_password(team):
    alice = team["alice"]
    for path in ("/", "/people", "/mentees", "/crm", "/inbox", "/settings", "/team", "/team/senders", "/overview", "/operator/connections"):
        r = alice.get(path)
        assert r.status_code in (303, 404), path
        if r.status_code == 303:
            assert r.headers["location"] == "/desk", path
    assert alice.post("/people/new", data={"email": "x@example.test"}).status_code in (403, 404, 405)
    assert alice.post("/team", data={"email": "mallory@example.test", "name": "Mallory"}).status_code == 403
    assert alice.post(f"/team/{team['bob_id']}/grant", data={"brand": "kp"}).status_code == 403
    assert alice.post("/team/senders", data={"brand": "piuk", "channel": "email", "sender_label": "x", "address": "x@example.test"}).status_code == 403
    desk = alice.get("/desk")
    assert desk.status_code == 200 and "Prop Invest UK" in desk.text and "KPUK" in desk.text
    assert 'href="/people"' not in desk.text and 'aria-label="Sales desk"' in desk.text
    assert alice.get("/password").status_code == 200
    assert alice.get("/api/territories.json").status_code == 401


def test_staff_never_act_through_the_operator_api(team):
    from app.services import operator_oauth_store
    with session() as db:
        assert operator_oauth_store._active_user(db, team["alice_id"]) is None
        admin = db.scalar(select(User).where(User.email == ADMIN_EMAIL))
        assert operator_oauth_store._active_user(db, admin.id) is not None


def test_grants_resolve_each_person_to_their_own_crm_user_and_the_founder_manages(team, rl72):
    alice_piuk, alice_kp, bob_piuk = _rl72_id(team["alice_id"], "piuk"), _rl72_id(team["alice_id"], "kp"), _rl72_id(team["bob_id"], "piuk")
    assert alice_piuk == alice_kp == rl72.users[ALICE[0]]["userId"]
    assert bob_piuk == rl72.users[BOB[0]]["userId"] and bob_piuk != alice_piuk
    grants = [c for c in rl72.calls if c["action"] == "staffGrant"]
    assert len(grants) == 3 and all(c["actorEmail"] == ADMIN_EMAIL for c in grants)
    assert {(c["email"], c["brand"], c["displayName"]) for c in grants} == {
        (ALICE[0], "piuk", "Alice Staff"), (ALICE[0], "kp", "Alice Staff"), (BOB[0], "piuk", "Bob Staff")}
    with session() as db:
        actions = {row.action for row in db.scalars(select(AuditLog))}
    assert {"staff.create", "staff.grant", "staff.sender.save"} <= actions


# ---- two people on one lead ---------------------------------------------------------------------------------------
def test_two_staff_work_one_lead_under_their_own_names(team, rl72):
    alice, bob, lead = team["alice"], team["bob"], team["lead"]
    path = f"/desk/piuk/leads/{lead}"
    queue = alice.get("/desk/piuk?view=unassigned")
    assert queue.status_code == 200 and "Synthetic Lead" in queue.text

    page = alice.get(path).text
    assert "You are working as <strong data-actor>Alice Staff</strong>" in page
    key = _form_key(page, f"{path}/note")
    assert "ok=" in alice.post(f"{path}/note", data={"body": "Interested in a buy-to-let in Leeds.", "key": key}).headers["location"]
    replay = alice.post(f"{path}/note", data={"body": "Interested in a buy-to-let in Leeds.", "key": key})
    assert "Already+done" in replay.headers["location"]
    alice.post(f"{path}/call", data={"outcome": "connected", "notes": "Booked a viewing call", "key": _form_key(page, f"{path}/call")})
    alice_rl72 = _rl72_id(team["alice_id"], "piuk")
    alice.post(f"{path}/assign", data={"owner": alice_rl72, "key": _form_key(page, f"{path}/assign")})
    hello = next(s for s in rl72.senders["piuk"] if s["address"] == "hello@propinvest.example")
    email_point = rl72.contacts["piuk"][lead]["points"][0]
    r = alice.post(f"{path}/send", data={"route": f"{email_point['id']}:{hello['id']}", "subject": "Your enquiry",
                                         "body": "Thanks for getting in touch.", "key": _form_key(page, f"{path}/send")})
    assert "ok=" in r.headers["location"]

    inbound = rl72.inbound("piuk", lead, "deals@propinvest.example", "Can we talk numbers?")
    page = bob.get(path).text
    assert "You are working as <strong data-actor>Bob Staff</strong>" in page
    bob_rl72 = _rl72_id(team["bob_id"], "piuk")
    r = bob.post(f"{path}/assign", data={"owner": bob_rl72, "key": _form_key(page, f"{path}/assign")})
    assert "ok=" in r.headers["location"]
    r = bob.post(f"{path}/reply", data={"message": inbound, "subject": "Re: Question", "body": "Yes, here are the numbers.",
                                        "key": _form_key(page, f"{path}/reply")})
    assert "ok=" in r.headers["location"], r.headers["location"]
    opportunity = rl72.contacts["piuk"][lead]["opportunity"]
    for stage in ("Qualified", "Won"):
        page = bob.get(path).text
        r = bob.post(f"{path}/stage", data={"opportunity": opportunity["id"], "stage": rl72.stage_ids[stage], "version": str(opportunity["rowVersion"]),
                                            "key": _form_key(page, f"{path}/stage")})
        assert "ok=" in r.headers["location"]
    bob.post(f"{path}/appointment", data={"starts": "2026-12-09T14:30", "minutes": "45", "location": "Video call",
                                          "key": _form_key(page, f"{path}/appointment")})

    # Every call carried the acting person's own email and CRM user; none ran as the founder.
    work = [c for c in rl72.calls if c["action"].startswith("staff") and c["action"] not in ("staffGrant", "staffRevoke")]
    assert {(c["actorEmail"], c.get("actorUserId")) for c in work} == {(ALICE[0], alice_rl72), (BOB[0], bob_rl72)}
    # The reply named only the message it answers; the business sender came from the inbound, not the form.
    reply = next(c for c in rl72.calls if c["action"] == "staffSend" and c.get("inReplyToMessageId"))
    assert "senderId" not in reply and "pointId" not in reply
    assert rl72.delivered == [
        {"from": "hello@propinvest.example", "to": "synthetic@example.test", "body": "Thanks for getting in touch.", "by": "Alice Staff"},
        {"from": "deals@propinvest.example", "to": "synthetic@example.test", "body": "Yes, here are the numbers.", "by": "Bob Staff"}]

    page = alice.get(path).text
    by = re.findall(r"<span data-by>([^<]+)</span>", page)
    assert by.count("Alice Staff") == 4 and by.count("Bob Staff") == 5 and "Customer (inbound)" in by
    assert "Owner: unassigned → Alice Staff" in page and "Owner: Alice Staff → Bob Staff" in page
    assert "Customer sees: Prop Invest UK &lt;hello@propinvest.example&gt;" in page
    assert "Customer sees: Prop Invest UK deals &lt;deals@propinvest.example&gt;" in page
    assert "Owner: <strong data-owner>Bob Staff</strong>" in page


def test_opted_out_details_cannot_be_chosen_and_are_refused(team, rl72):
    alice = team["alice"]
    lead = rl72.lead("piuk", "Optout Person", email_consent="opted_out")
    path = f"/desk/piuk/leads/{lead}"
    page = alice.get(path).text
    assert "email: opted out" in page and "blocked, opted out" in page and " disabled>" in page
    hello = rl72.senders["piuk"][0]
    point = rl72.contacts["piuk"][lead]["points"][0]
    r = alice.post(f"{path}/send", data={"route": f"{point['id']}:{hello['id']}", "body": "Hi", "key": _form_key(page, f"{path}/send")})
    assert "opted+out" in r.headers["location"] and rl72.delivered == []


def test_disabled_sender_is_not_offered(team, rl72, admin_client):
    hello = rl72.senders["piuk"][0]
    r = admin_client.post(f"/team/senders/{hello['id']}/status", data={"brand": "piuk", "status": "disabled"})
    assert "ok=" in r.headers["location"]
    page = team["alice"].get(f"/desk/piuk/leads/{team['lead']}").text
    assert hello["address"] not in page and "deals@propinvest.example" in page


# ---- brand scope and revocation -----------------------------------------------------------------------------------
def test_staff_are_blocked_from_brands_they_were_not_granted(team, rl72):
    bob = team["bob"]
    kp_lead = rl72.lead("kp", "Kp Lead")
    assert bob.get("/desk/kp").status_code == 403
    assert bob.get(f"/desk/kp/leads/{kp_lead}").status_code == 403
    assert bob.post(f"/desk/kp/leads/{kp_lead}/note", data={"body": "x", "key": "k" * 20}).status_code == 403
    assert "KPUK" not in bob.get("/desk/piuk").text.split("<main")[1].split("Shared queue")[0]
    # And Relaunch72 refuses on its own, even if Group HQ's list were wrong.
    with session() as db, pytest.raises(staff_crm.StaffCrmRefused) as refused:
        staff_crm.call(db.get(User, team["bob_id"]), "kp", "staffLead", contactId=kp_lead)
    assert refused.value.code == "forbidden_scope"
    assert team["alice"].get(f"/desk/kp/leads/{kp_lead}").status_code == 200


def test_a_forged_crm_identity_is_refused(team, rl72):
    with session() as db:
        alice = db.get(User, team["alice_id"])
        with pytest.raises(staff_crm.StaffCrmRefused) as refused:
            staff_crm.call(alice, "piuk", "staffQueue", actor_user_id=_rl72_id(team["bob_id"], "piuk"))
    assert refused.value.code == "actor_mismatch"


def test_revocation_blocks_new_work_and_keeps_past_activity(team, rl72, admin_client):
    alice, bob, lead = team["alice"], team["bob"], team["lead"]
    path = f"/desk/piuk/leads/{lead}"
    page = alice.get(path).text
    alice.post(f"{path}/note", data={"body": "Before I left", "key": _form_key(page, f"{path}/note")})
    stale_key = _form_key(page, f"{path}/call")

    r = admin_client.post(f"/team/{team['alice_id']}/revoke", data={"brand": "piuk"})
    assert "ok=" in r.headers["location"]
    with session() as db:
        row = db.scalar(select(StaffBrandAccess).where(StaffBrandAccess.user_id == team["alice_id"], StaffBrandAccess.brand == "piuk"))
        assert row.revoked_at is not None and row.rl72_user_id
    assert alice.get(path).status_code == 403
    assert alice.post(f"{path}/call", data={"outcome": "connected", "key": stale_key}).status_code == 403
    assert alice.get("/desk/kp").status_code == 200              # her other brand is untouched

    # Relaunch72 refuses as well, whatever Group HQ believes: put the local row back and try again.
    with session() as db:
        row = db.scalar(select(StaffBrandAccess).where(StaffBrandAccess.user_id == team["alice_id"], StaffBrandAccess.brand == "piuk"))
        row.revoked_at = row.revoked_by_id = None
        db.commit()
    r = alice.post(f"{path}/call", data={"outcome": "connected", "key": stale_key})
    assert "access+to+this+brand" in r.headers["location"]
    assert not any(e["type"] == "crm.call.logged" for e in rl72.contacts["piuk"][lead]["timeline"])

    page = bob.get(path).text
    assert "Before I left" in page and "Alice Staff</span> <span class=\"status status-revoked\">no longer on the team" in page
    assert f'value="{_rl72_id(team["alice_id"], "piuk")}"' not in page.split('id="owner"')[1].split("</select>")[0]


def test_someone_leaving_is_switched_off_everywhere(team, rl72, admin_client):
    r = admin_client.post(f"/team/{team['alice_id']}/disable")
    assert "ok=" in r.headers["location"]
    alice_rl72 = rl72.users[ALICE[0]]["userId"]
    assert rl72.members["piuk"][alice_rl72] == rl72.members["kp"][alice_rl72] == "revoked"
    assert team["alice"].get("/desk").status_code == 303           # the session is no longer accepted
    team_page = admin_client.get("/team").text
    assert "Switch back on" in team_page and "revoked" in team_page


# ---- reporting ----------------------------------------------------------------------------------------------------
def _work(team, rl72):
    alice, bob, lead = team["alice"], team["bob"], team["lead"]
    path = f"/desk/piuk/leads/{lead}"
    page = alice.get(path).text
    alice.post(f"{path}/call", data={"outcome": "no_answer", "key": _form_key(page, f"{path}/call")})
    alice.post(f"{path}/send", data={"route": f"{rl72.contacts['piuk'][lead]['points'][0]['id']}:{rl72.senders['piuk'][0]['id']}",
                                     "body": "Hello", "key": _form_key(page, f"{path}/send")})
    page = bob.get(path).text
    opportunity = rl72.contacts["piuk"][lead]["opportunity"]
    bob.post(f"{path}/stage", data={"opportunity": opportunity["id"], "stage": rl72.stage_ids["Won"], "version": "1", "key": _form_key(page, f"{path}/stage")})
    bob.post(f"{path}/appointment", data={"starts": "2026-12-09T10:00", "location": "Office", "key": _form_key(page, f"{path}/appointment")})


def test_owner_filters_activity_by_staff_brand_and_date(team, rl72, admin_client):
    _work(team, rl72)
    r = admin_client.get("/desk/activity?from=2026-12-01&to=2026-12-02")
    assert r.status_code == 200
    rows = dict(re.findall(r'<tr data-person="([^"]+)">(.*?)</tr>', r.text, re.S))
    assert set(rows) == {"Alice Staff", "Bob Staff"}
    numbers = lambda html: [int(n) for n in re.findall(r"<td>(\d+)</td>", html)]
    assert numbers(rows["Alice Staff"]) == [2, 1, 1, 0, 0, 0, 0, 0, 0, 0]
    assert numbers(rows["Bob Staff"]) == [0, 0, 0, 1, 0, 1, 0, 0, 0, 0]
    calls = [c for c in rl72.calls if c["action"] == "staffActivity"]
    assert {c["brand"] for c in calls} == {"piuk", "kp"} and all(c["actorEmail"] == ADMIN_EMAIL for c in calls)
    assert calls[-1]["from"].startswith("2026-12-01T00:00:00") and calls[-1]["to"].startswith("2026-12-03T00:00:00")

    r = admin_client.get(f"/desk/activity?staff={team['bob_id']}&brand=piuk&from=2026-12-01&to=2026-12-02")
    rows = dict(re.findall(r'<tr data-person="([^"]+)">(.*?)</tr>', r.text, re.S))
    assert set(rows) == {"Bob Staff"}
    last = rl72.calls[-1]
    assert last["brand"] == "piuk" and last["staffUserId"] == _rl72_id(team["bob_id"], "piuk")
    # Bob was never granted KPUK, so there is nothing to ask KPUK about him.
    assert not any(c["action"] == "staffActivity" and c["brand"] == "kp" and c.get("staffUserId") for c in rl72.calls)


def test_staff_see_only_their_own_activity(team, rl72):
    _work(team, rl72)
    r = team["bob"].get("/desk/activity")
    assert r.status_code == 200 and "My activity" in r.text and 'name="staff"' not in r.text
    rows = dict(re.findall(r'<tr data-person="([^"]+)">(.*?)</tr>', r.text, re.S))
    assert set(rows) == {"Bob Staff"}
    bob_calls = [c for c in rl72.calls if c["action"] == "staffActivity" and c["actorEmail"] == BOB[0]]
    assert [c["brand"] for c in bob_calls] == ["piuk"] and all(c.get("actorUserId") for c in bob_calls)


def test_founder_still_reaches_everything_and_desk_without_connection(admin_client, monkeypatch):
    monkeypatch.setattr(config, "R72_GROUP_HQ_INBOX_SECRET", "")
    assert admin_client.get("/").status_code == 200
    page = admin_client.get("/desk")
    assert page.status_code == 200 and "Not connected yet" in page.text
    assert admin_client.get("/team").status_code == 200
    with session() as db:
        assert db.scalar(select(User).where(User.email == ADMIN_EMAIL)).role == "admin"
    assert TEST_TOTP_SECRET


# ---- KPUK staff email (Relaunch72 0161) ------------------------------------------------------------------------------
def test_kpuk_staff_email_from_the_approved_sender_shows_who_sent_it_and_each_delivery_state(team, rl72, admin_client):
    for label_, channel, address in (("Key Properties UK", "email", "hello@kpuk.example"), ("KPUK Sales", "email", "sales@other.example"),
                                     ("KPUK SMS", "sms", "+447700900555")):
        assert "ok=" in admin_client.post("/team/senders", data={"brand": "kp", "channel": channel, "sender_label": label_,
                                                                "address": address}).headers["location"]
    hello, sales, sms = rl72.senders["kp"]
    page = admin_client.get("/team/senders?brand=kp").text
    assert "data-email-status" in page and "Domain <strong>kpuk.example</strong>" in page and "sending (live)" in page
    # Only the owner binds a sender to the brand's email connection, and only an email sender.
    assert team["alice"].post(f"/team/senders/{hello['id']}/transport", data={"brand": "kp", "transport": "postmark_connection"}).status_code == 403
    r = admin_client.post(f"/team/senders/{sms['id']}/transport", data={"brand": "kp", "transport": "postmark_connection"})
    assert "Only+an+email+sender" in r.headers["location"] and sms["transport"] == "test"
    for sender in (hello, sales):
        r = admin_client.post(f"/team/senders/{sender['id']}/transport", data={"brand": "kp", "transport": "postmark_connection"})
        assert "ok=" in r.headers["location"] and sender["transport"] == "postmark_connection"
    page = admin_client.get("/team/senders?brand=kp").text
    assert page.count("Brand email connection") == 2 and "not on the connection's domain" in page
    bind = [c for c in rl72.calls if c["action"] == "senderBind"]
    assert bind and all(c["actorEmail"] != ALICE[0] for c in bind)
    # Prop Invest UK has no connection: shown as held, never as sending.
    assert "has no email connection yet" in admin_client.get("/team/senders?brand=piuk").text

    lead = rl72.lead("kp", "Kpuk Lead")
    alice, path = team["alice"], f"/desk/kp/leads/{lead}"
    point = rl72.contacts["kp"][lead]["points"][0]
    page = alice.get(path).text
    r = alice.post(f"{path}/send", data={"route": f"{point['id']}:{hello['id']}", "subject": "Your viewing", "body": "Viewing times attached.",
                                         "key": _form_key(page, f"{path}/send")})
    assert "Email+handed+to+the+provider+from+hello%40kpuk.example" in r.headers["location"]
    send = [c for c in rl72.calls if c["action"] == "staffSend"][-1]
    assert (send["actorEmail"], send.get("actorUserId")) == (ALICE[0], _rl72_id(team["alice_id"], "kp"))
    # A sender off the approved domain waits; an opt-out found at dispatch is reported as not sent.
    rl72.email_outcomes.extend([{"status": "queued", "code": "sender_not_on_connection"}, {"status": "failed", "code": "opted_out"}])
    page = alice.get(path).text
    r = alice.post(f"{path}/send", data={"route": f"{point['id']}:{sales['id']}", "body": "From sales", "key": _form_key(page, f"{path}/send")})
    assert "Saved+and+queued" in r.headers["location"] and "approved+email+domain" in r.headers["location"]
    page = alice.get(path).text
    r = alice.post(f"{path}/send", data={"route": f"{point['id']}:{hello['id']}", "body": "Again", "key": _form_key(page, f"{path}/send")})
    assert "err=Not+sent" in r.headers["location"] and "opted+out" in r.headers["location"]
    # Later the accepted email bounces (as Relaunch72 reports it on the next read).
    accepted = rl72.contacts["kp"][lead]["timeline"][-1]["delivery"]
    accepted.update({"status": "failed", "failureCode": "hard_bounce", "events": accepted["events"] + [
        {"attempt": 1, "kind": "bounced", "code": "hard_bounce", "at": "2026-12-02T09:20:00Z"}]})

    page = alice.get(path).text
    states = re.findall(r'data-delivery="([a-z_]+)"', page)
    assert states == ["failed", "queued", "failed"]
    assert "waiting: the sender address is not on the brand&#39;s approved email domain" in page
    assert "Not delivered</span>: the contact opted out" in page and "Not delivered</span>: the email bounced" in page
    assert 'data-delivery-event="provider_accepted"' in page and 'data-delivery-event="bounced"' in page
    assert "Customer sees: Key Properties UK &lt;hello@kpuk.example&gt; · brand email" in page
    by = re.findall(r"<span data-by>([^<]+)</span>", page)
    assert by.count("Alice Staff") == 3
    # Bob was never given KPUK: he cannot open the lead or send from its senders.
    assert team["bob"].get(path).status_code in (303, 403)


def test_kpuk_email_the_provider_may_have_is_shown_as_not_confirmed_then_needs_review_and_a_bounced_address_is_refused(team, rl72, admin_client):
    admin_client.post("/team/senders", data={"brand": "kp", "channel": "email", "sender_label": "Key Properties UK", "address": "hello@kpuk.example"})
    hello = rl72.senders["kp"][0]
    admin_client.post(f"/team/senders/{hello['id']}/transport", data={"brand": "kp", "transport": "postmark_connection"})
    lead = rl72.lead("kp", "Unconfirmed Lead")
    alice, path = team["alice"], f"/desk/kp/leads/{lead}"
    point = rl72.contacts["kp"][lead]["points"][0]
    # Postmark did not answer: the flash says it may have gone and will not be sent again.
    rl72.email_outcomes.append({"status": "unconfirmed", "code": "outcome_unknown", "hold": "confirming"})
    page = alice.get(path).text
    r = alice.post(f"{path}/send", data={"route": f"{point['id']}:{hello['id']}", "body": "Viewing times", "key": _form_key(page, f"{path}/send")})
    assert "may+already+have+gone" in r.headers["location"] and "never+sent+again" in r.headers["location"]
    delivery = rl72.contacts["kp"][lead]["timeline"][0]["delivery"]
    page = alice.get(path).text
    assert 'data-delivery="unconfirmed"' in page and "Not confirmed yet" in page and "never sent again automatically" in page
    assert "data-review" not in page
    # 24 hours on, Relaunch72 holds it for review (still checked, never re-sent).
    delivery.update({"holdReason": "needs_review", "nextAttemptAt": "2026-12-03T15:00:00Z", "events": [
        {"attempt": 1, "kind": "outcome_unknown", "code": None, "at": "2026-12-02T09:05:01Z"},
        {"attempt": 1, "kind": "looked_up", "code": "not_found", "at": "2026-12-02T09:07:01Z"},
        {"attempt": 1, "kind": "review_needed", "code": "not_found", "at": "2026-12-03T09:05:01Z"}]})
    page = alice.get(path).text
    assert "data-review" in page and "check with the contact before sending again" in page
    assert "next check with the provider" in page
    assert 'data-delivery-event="looked_up"' in page and 'data-delivery-event="review_needed"' in page and "Checked with the provider" in page
    # A verified bounce stopped this address in Relaunch72: the next send is refused with the reason.
    point["consent"] = "email_bounced"
    r = alice.post(f"{path}/send", data={"route": f"{point['id']}:{hello['id']}", "body": "Again", "key": _form_key(page, f"{path}/send")})
    assert "email+address+bounced" in r.headers["location"]
    assert len([m for m in rl72.contacts["kp"][lead]["messages"]]) == 1


def test_kpuk_desk_works_existing_contacts_with_messaging_off(team, rl72, admin_client):
    """KPUK has no business sender, so nothing can be sent: the desk still works the brand's existing contacts, under each
    person's name, and revoking Alice blocks her new work while her history stays named for Bob."""
    alice, bob = team["alice"], team["bob"]
    r = admin_client.post(f"/team/{team['bob_id']}/grant", data={"brand": "kp"})
    assert "err=" not in r.headers["location"]
    # Existing KPUK contacts, from before any staff login: a founder-owned landlord with the founder's own note, and an
    # unassigned enquiry.
    landlord, tenant = rl72.lead("kp", "Existing Landlord"), rl72.lead("kp", "Existing Tenant")
    rl72.contacts["kp"][landlord]["owner"] = rl72.owner["userId"]
    rl72.contacts["kp"][landlord]["timeline"].append(rl72._event("crm.note.added", "Note", rl72.owner, body="Owns three flats in Leeds"))
    assert rl72.senders["kp"] == []
    path = f"/desk/kp/leads/{landlord}"

    queue = bob.get("/desk/kp").text
    assert "Existing Landlord" in queue and "Existing Tenant" in queue
    unassigned = bob.get("/desk/kp?view=unassigned").text
    assert "Existing Tenant" in unassigned and "Existing Landlord" not in unassigned
    page = alice.get(path).text
    assert "Owner: <strong data-owner>Founder</strong>" in page and "Owns three flats in Leeds" in page
    assert re.findall(r"<span data-by>([^<]+)</span>", page) == ["Founder"]
    # Messaging off: no send form at all, only the explanation.
    assert f'action="{path}/send"' not in page and "No business sender matches this lead" in page

    alice_kp, bob_kp = _rl72_id(team["alice_id"], "kp"), _rl72_id(team["bob_id"], "kp")
    for action, data in (("note", {"body": "Wants a fully managed service"}), ("call", {"outcome": "no_answer"}),
                         ("assign", {"owner": alice_kp})):
        page = alice.get(path).text
        r = alice.post(f"{path}/{action}", data={**data, "key": _form_key(page, f"{path}/{action}")})
        assert "ok=" in r.headers["location"], (action, r.headers["location"])
    opportunity = rl72.contacts["kp"][landlord]["opportunity"]
    bob_before = bob.get(path).text                  # Bob opens the lead before Alice moves the deal
    page = alice.get(path).text
    stale = str(opportunity["rowVersion"])
    r = alice.post(f"{path}/stage", data={"opportunity": opportunity["id"], "stage": rl72.stage_ids["Qualified"], "version": stale,
                                          "key": _form_key(page, f"{path}/stage")})
    assert "ok=" in r.headers["location"]
    # Bob, from a page read before Alice's move, cannot overwrite it.
    r = bob.post(f"{path}/stage", data={"opportunity": opportunity["id"], "stage": rl72.stage_ids["Won"], "version": stale,
                                        "key": _form_key(bob_before, f"{path}/stage")})
    assert "changed+this+deal" in r.headers["location"] and opportunity["stage"] == "Qualified"
    assert [c for c in rl72.calls if c["action"] == "staffMoveStage"][-1]["actorEmail"] == BOB[0]   # refused by Relaunch72 as stale
    page = alice.get(f"/desk/kp/leads/{tenant}").text
    alice.post(f"/desk/kp/leads/{tenant}/assign", data={"owner": alice_kp, "key": _form_key(page, f"/desk/kp/leads/{tenant}/assign")})

    for action, data in (("assign", {"owner": bob_kp}), ("call", {"outcome": "connected", "notes": "Agreed fees"}), ("note", {"body": "Offer at asking"})):
        page = bob.get(path).text
        r = bob.post(f"{path}/{action}", data={**data, "key": _form_key(page, f"{path}/{action}")})
        assert "ok=" in r.headers["location"], (action, r.headers["location"])
    page = bob.get(path).text
    r = bob.post(f"{path}/stage", data={"opportunity": opportunity["id"], "stage": rl72.stage_ids["Won"], "version": str(opportunity["rowVersion"]),
                                        "key": _form_key(page, f"{path}/stage")})
    assert "ok=" in r.headers["location"]

    page = bob.get(path).text
    by = re.findall(r"<span data-by>([^<]+)</span>", page)
    assert by.count("Alice Staff") == 4 and by.count("Bob Staff") == 4 and by.count("Founder") == 1
    assert "Owner: Founder → Alice Staff" in page and "Owner: Alice Staff → Bob Staff" in page
    assert "Owner: <strong data-owner>Bob Staff</strong>" in page
    work = [c for c in rl72.calls if c["brand"] == "kp" and c["action"] not in ("staffGrant", "staffRevoke")]
    assert {(c["actorEmail"], c.get("actorUserId")) for c in work if c["actorEmail"] != ADMIN_EMAIL} == {(ALICE[0], alice_kp), (BOB[0], bob_kp)}

    # Revoke Alice on KPUK while she still owns the tenant.
    stale_key = _form_key(alice.get(f"/desk/kp/leads/{tenant}").text, f"/desk/kp/leads/{tenant}/note")
    assert "ok=" in admin_client.post(f"/team/{team['alice_id']}/revoke", data={"brand": "kp"}).headers["location"]
    assert alice.get("/desk/kp").status_code == 403 and alice.get(path).status_code == 403
    assert alice.post(f"/desk/kp/leads/{tenant}/note", data={"body": "after", "key": stale_key}).status_code == 403
    assert alice.post(f"{path}/call", data={"outcome": "connected", "key": "k" * 24}).status_code == 403
    assert alice.get("/desk/piuk").status_code == 200
    page = bob.get(path).text
    assert "Wants a fully managed service" in page
    assert page.count('Alice Staff</span> <span class="status status-revoked">no longer on the team') == 4
    assert f'value="{alice_kp}"' not in page.split('id="owner"')[1].split("</select>")[0]
    tenant_page = bob.get(f"/desk/kp/leads/{tenant}").text
    assert "Owner: <strong data-owner>Alice Staff (left)</strong>" in tenant_page
    r = bob.post(f"/desk/kp/leads/{tenant}/assign", data={"owner": bob_kp, "key": _form_key(tenant_page, f"/desk/kp/leads/{tenant}/assign")})
    assert "ok=" in r.headers["location"]

    # Nothing was sent from KPUK, and nothing tried to.
    assert rl72.delivered == [] and not any(c["action"] == "staffSend" for c in rl72.calls)


def test_kpuk_follow_up_tasks_named_with_next_task_and_messaging_off(team, rl72, admin_client):
    """KPUK, no business sender: Alice sets a follow-up for Bob from an existing lead, Bob completes it, and the desk's
    next task moves on. Who set and who completed each task is on the lead; duplicates, other brands and revocation hold."""
    alice, bob = team["alice"], team["bob"]
    landlord, tenant = rl72.lead("kp", "Existing Landlord"), rl72.lead("kp", "Existing Tenant")
    piuk_lead = team["lead"]
    founder_task = rl72.task("kp", landlord, "Send the landlord pack", "2026-12-12T10:00:00+00:00")
    piuk_task = rl72.task("piuk", piuk_lead, "PIUK follow-up", "2026-12-09T10:00:00+00:00")
    path = f"/desk/kp/leads/{landlord}"
    assert rl72.senders["kp"] == []

    # Bob is on PIUK only so far: the KPUK lead and its task forms are not his.
    assert bob.get(path).status_code == 403
    assert bob.post(f"{path}/task", data={"title": "x", "due": "2026-12-10T09:00", "key": "k" * 24}).status_code == 403
    assert bob.post(f"{path}/tasks/{founder_task}/complete", data={"version": "1", "key": "k" * 24}).status_code == 403
    assert "err=" not in admin_client.post(f"/team/{team['bob_id']}/grant", data={"brand": "kp"}).headers["location"]
    alice_kp, bob_kp = _rl72_id(team["alice_id"], "kp"), _rl72_id(team["bob_id"], "kp")

    # Before any desk task, the founder's existing task is next, with no recorded setter.
    assert "Send the landlord pack" in bob.get("/desk/kp").text
    page = alice.get(path).text
    assert re.search(r"<p data-next-task>Next: <strong>Send the landlord pack</strong>", page) and "Set before the desk" in page
    assert f'action="{path}/send"' not in page

    # Missing title or due time: refused here, nothing reaches Relaunch72.
    calls = len(rl72.calls)
    for data, message in (({"title": " ", "due": "2026-12-10T17:30"}, "Say+what"), ({"title": "Call back", "due": "tomorrow"}, "Choose+when")):
        r = alice.post(f"{path}/task", data={**data, "key": _form_key(page, f"{path}/task")})
        assert message in r.headers["location"]
    assert len(rl72.calls) == calls

    # Alice sets a follow-up for Bob, due before the founder's. UK time is sent as UTC (GMT in December).
    form = {"title": "Call back about the managed service", "due": "2026-12-10T17:30", "assignee": bob_kp,
            "notes": "Landlord asked for a call after 5pm", "key": _form_key(page, f"{path}/task")}
    r = alice.post(f"{path}/task", data=form)
    assert "ok=Follow-up+task+added" in r.headers["location"]
    sent = rl72.calls[-1]
    assert (sent["action"], sent["actorEmail"], sent["actorUserId"], sent["dueAt"], sent["assigneeUserId"]) == \
        ("staffCreateTask", ALICE[0], alice_kp, "2026-12-10T17:30:00+00:00", bob_kp)
    # The same form sent again (a double click or a refresh) is done once.
    r = alice.post(f"{path}/task", data=form)
    assert "Already+done" in r.headers["location"]
    assert len(rl72.contacts["kp"][landlord]["tasks"]) == 2
    follow_up = next(t for t in rl72.contacts["kp"][landlord]["tasks"] if t["createdBy"] == alice_kp)
    # A PIUK-only person cannot be given a KPUK task.
    rl72.members["kp"].pop(rl72.users[BOB[0]]["userId"])
    r = alice.post(f"{path}/task", data={"title": "x", "due": "2026-12-11T09:00", "assignee": bob_kp, "key": _form_key(alice.get(path).text, f"{path}/task")})
    assert "no+longer+has+access" in r.headers["location"]
    rl72.members["kp"][rl72.users[BOB[0]]["userId"]] = "active"

    # The queue and the lead now show Alice's follow-up for Bob as next, with who set it; the timeline names Alice.
    queue = bob.get("/desk/kp").text
    row = queue.split("Existing Landlord")[1].split("</tr>")[0]
    assert "Call back about the managed service" in row and "10 Dec 2026 17:30" in row and "Bob Staff" in row
    bob_page = bob.get(path).text
    assert re.search(r"<p data-next-task>Next: <strong>Call back about the managed service</strong> · 10 Dec 2026 17:30 · Bob Staff", bob_page)
    item = bob_page.split('data-event="crm.task.created"')[1].split("</li>")[0]
    assert "<span data-by>Alice Staff</span>" in item and "for Bob Staff" in item and "set by <span data-task-created-by>Alice Staff" in item
    assert "Landlord asked for a call after 5pm" in item
    alice_old_page = alice.get(path).text          # Alice keeps an old copy of the page open

    # Cross-brand: the KPUK task through the PIUK desk, and PIUK's task through KPUK's lead, are refused.
    r = alice.post(f"/desk/piuk/leads/{landlord}/tasks/{follow_up['id']}/complete", data={"version": "1", "key": "k" * 24})
    assert "not+in+this+brand" in r.headers["location"] and follow_up["status"] == "open"
    r = alice.post(f"{path}/tasks/{piuk_task}/complete", data={"version": "1", "key": "k" * 24})
    assert "not+on+this+lead" in r.headers["location"]

    # Bob marks it done; a double click is done once; Alice's later click from her old page says it was already done.
    done = f"{path}/tasks/{follow_up['id']}/complete"
    done_form = {"version": "1", "key": _form_key(bob_page, done)}
    assert "ok=Task+completed" in bob.post(done, data=done_form).headers["location"]
    assert "Already+done" in bob.post(done, data=done_form).headers["location"]
    r = alice.post(done, data={"version": "1", "key": _form_key(alice_old_page, done)})
    assert "already+completed" in r.headers["location"]
    assert (follow_up["status"], follow_up["completedBy"]) == ("completed", bob_kp)

    # The desk after the next task is completed: the founder's task is next again, in the queue and on the lead.
    queue = alice.get("/desk/kp").text
    assert "Send the landlord pack" in queue.split("Existing Landlord")[1].split("</tr>")[0]
    page = alice.get(path).text
    assert re.search(r"<p data-next-task>Next: <strong>Send the landlord pack</strong>", page)
    assert f'data-task="{follow_up["id"]}"' not in page
    item = page.split('data-event="crm.task.completed"')[1].split("</li>")[0]
    assert "<span data-by>Bob Staff</span>" in item and "set by <span data-task-created-by>Alice Staff" in item \
        and "completed by <span data-task-completed-by>Bob Staff" in item
    # A stale version of an open task is a task message, not a deal one.
    r = alice.post(f"{path}/tasks/{founder_task}/complete", data={"version": "7", "key": _form_key(page, f"{path}/tasks/{founder_task}/complete")})
    assert "changed+this+task" in r.headers["location"]
    page = alice.get(path).text
    assert "ok=" in alice.post(f"{path}/tasks/{founder_task}/complete",
                               data={"version": "1", "key": _form_key(page, f"{path}/tasks/{founder_task}/complete")}).headers["location"]
    assert '<p class="muted" data-next-task>No open tasks.</p>' in alice.get(path).text
    assert '<span class="muted">None</span></td>' in alice.get("/desk/kp").text.split("Existing Landlord")[1].split("</tr>")[0]

    # Revocation: Alice sets herself a task on the tenant, then loses KPUK.
    tpath = f"/desk/kp/leads/{tenant}"
    r = alice.post(f"{tpath}/task", data={"title": "Ask for references", "due": "2026-12-11T09:00", "key": _form_key(alice.get(tpath).text, f"{tpath}/task")})
    assert "ok=" in r.headers["location"] and rl72.calls[-1].get("assigneeUserId") is None    # "Me": Relaunch72 assigns the setter
    stale_key = _form_key(alice.get(tpath).text, f"{tpath}/task")
    assert "ok=" in admin_client.post(f"/team/{team['alice_id']}/revoke", data={"brand": "kp"}).headers["location"]
    assert alice.post(f"{tpath}/task", data={"title": "after", "due": "2026-12-11T09:00", "key": stale_key}).status_code == 403
    tenant_task = rl72.contacts["kp"][tenant]["tasks"][0]
    assert alice.post(f"{tpath}/tasks/{tenant_task['id']}/complete", data={"version": "1", "key": "k" * 24}).status_code == 403
    page = bob.get(tpath).text
    assert f'value="{alice_kp}"' not in page.split('id="task-assignee"')[1].split("</select>")[0]
    r = bob.post(f"{tpath}/task", data={"title": "x", "due": "2026-12-11T09:00", "assignee": alice_kp, "key": _form_key(page, f"{tpath}/task")})
    assert "no+longer+has+access" in r.headers["location"]
    task_row = page.split(f'data-task="{tenant_task["id"]}"')[1].split("</li>")[0]
    assert 'for Alice Staff <span class="status status-revoked">left</span>' in task_row and "Set by <span data-task-created-by>Alice Staff" in task_row
    r = bob.post(f"{tpath}/tasks/{tenant_task['id']}/complete", data={"version": "1", "key": _form_key(page, f"{tpath}/tasks/{tenant_task['id']}/complete")})
    assert "ok=Task+completed" in r.headers["location"]
    page = admin_client.get(tpath).text
    item = page.split('data-event="crm.task.completed"')[1].split("</li>")[0]
    assert "<span data-by>Bob Staff</span>" in item and "set by <span data-task-created-by>Alice Staff" in item
    assert 'Alice Staff</span> <span class="status status-revoked">no longer on the team' in page

    # Activity totals count tasks per person; nothing was sent from KPUK, and nothing tried to.
    activity = admin_client.get("/desk/activity?brand=kp&from=2026-12-01&to=2026-12-03").text
    assert "<th>Tasks set</th><th>Tasks done</th>" in activity
    report = staff_crm.merge_totals({"kp": rl72.staffActivity("kp", {**rl72.owner, "canManage": True}, {"from": "", "to": ""})})
    totals = {p["actor"]["name"]: (p["tasksCreated"], p["tasksCompleted"]) for p in report}
    assert totals == {"Alice Staff": (2, 1), "Bob Staff": (0, 2)}
    assert rl72.delivered == [] and not any(c["action"] == "staffSend" for c in rl72.calls)


def test_owner_reviews_emails_postmark_has_not_confirmed_without_resending_or_claiming_delivery(team, rl72, admin_client):
    """Relaunch72 0163 through the owner screen: who sent it, when it was attempted, what Postmark confirmed; the owner closes
    a review as Unconfirmed with a note; staff and other brands are refused; duplicates apply once; late Postmark answers
    show beside the review; nothing is ever re-sent or shown as delivered without Postmark's record. Synthetic data only."""
    admin_client.post("/team/senders", data={"brand": "kp", "channel": "email", "sender_label": "Key Properties UK", "address": "hello@kpuk.example"})
    hello = rl72.senders["kp"][0]
    admin_client.post(f"/team/senders/{hello['id']}/transport", data={"brand": "kp", "transport": "postmark_connection"})
    alice = team["alice"]
    held = {}
    for name in ("Lost Lead", "Later Found", "Later Bounced", "Found First"):
        lead = rl72.lead("kp", name)
        path, point = f"/desk/kp/leads/{lead}", rl72.contacts["kp"][lead]["points"][0]
        rl72.email_outcomes.append({"status": "unconfirmed", "code": "outcome_unknown", "hold": "confirming"})
        page = alice.get(path).text
        alice.post(f"{path}/send", data={"route": f"{point['id']}:{hello['id']}", "subject": f"Viewing for {name}", "body": "Viewing times",
                                         "key": _form_key(page, f"{path}/send")})
        d = rl72.contacts["kp"][lead]["timeline"][0]["delivery"]
        # 24 hours on, 0162 holds it for review: three empty look-ups, still checked every 6 hours.
        d.update({"holdReason": "needs_review", "lookups": 3, "nextAttemptAt": "2026-12-03T15:05:01Z", "events": [
            {"attempt": 1, "kind": "outcome_unknown", "code": None, "at": "2026-12-02T09:05:01Z"},
            {"attempt": 1, "kind": "looked_up", "code": "not_found", "at": "2026-12-02T09:07:01Z"},
            {"attempt": 1, "kind": "review_needed", "code": "not_found", "at": "2026-12-03T09:05:01Z"}]})
        held[name] = {"lead": lead, "path": path, "delivery": d, "id": d["messageId"]}
    sends = len([c for c in rl72.calls if c["action"] == "staffSend"])
    assert sends == 4 and rl72.delivered == []

    def audits():
        with session() as db:
            return [row for row in db.scalars(select(AuditLog).where(AuditLog.action == "staff.email_review.close"))]

    # Staff cannot open the screen or close a review; the bridge refuses staff as well.
    assert alice.get("/team/email/reviews?brand=kp").status_code in (303, 403)
    lost = held["Lost Lead"]
    assert alice.post(f"/team/email/reviews/{lost['id']}/close", data={"brand": "kp", "outcome": "unconfirmed", "reason": "x",
                                                                      "key": "staffkey-123456"}).status_code == 403
    assert all(c["action"] != "staffEmailReviewClose" for c in rl72.calls)
    with pytest.raises(StaffCrmRefused) as refused:
        with session() as db:
            staff_crm.call(db.scalar(select(User).where(User.email == ALICE[0])), "kp", "staffEmailReviews")
    assert refused.value.code == "owner_only"

    # The owner's screen: who sent it, when it was attempted, what Postmark has confirmed.
    page = admin_client.get("/team/email/reviews?brand=kp")
    assert page.status_code == 200 and page.headers["Cache-Control"] == "no-store"
    text = page.text
    assert text.count("data-review-open=") == 4 and "data-review-closed=" not in text
    assert text.count('<td data-sent-by>Alice Staff') == 4 and "From Key Properties UK &lt;hello@kpuk.example&gt;" in text
    assert "02 Dec 2026 09:05" in text and text.count('data-confirmed="none"') == 4
    assert "Nothing confirmed by Postmark yet" in text and "Checked with Postmark 3 times" in text and "next check 03 Dec 2026 15:05" in text
    assert 'data-confirmed="delivered"' not in text and 'data-confirmed="accepted"' not in text
    assert "never sent again automatically" in text

    # Another brand: Prop Invest UK has nothing to review, and a KPUK email cannot be closed through it.
    assert "data-review-open=" not in admin_client.get("/team/email/reviews?brand=piuk").text
    r = admin_client.post(f"/team/email/reviews/{lost['id']}/close", data={"brand": "piuk", "outcome": "unconfirmed", "reason": "Wrong brand",
                                                                          "key": staff_crm.new_key()})
    assert "err=" in r.headers["location"] and "not+found" in r.headers["location"]
    assert admin_client.post(f"/team/email/reviews/{lost['id']}/close", data={"brand": "elsewhere", "outcome": "unconfirmed",
                                                                             "reason": "x", "key": staff_crm.new_key()}).headers["location"].count("err=") == 1

    # Only "Unconfirmed", and only with a note: refused here before Relaunch72 is asked.
    before = len(rl72.calls)
    for form in ({"outcome": "delivered", "reason": "They got it"}, {"outcome": "unconfirmed", "reason": "   "}):
        r = admin_client.post(f"/team/email/reviews/{lost['id']}/close", data={"brand": "kp", "key": staff_crm.new_key(), **form})
        assert "err=" in r.headers["location"]
    assert len(rl72.calls) == before and lost["delivery"].get("review") is None

    # Close one review, from the form as drawn.
    key = _form_key(text, f"/team/email/reviews/{lost['id']}/close")
    note = "Phoned the contact on 3 Dec: they have not seen the email. Will resend by hand from the desk if they ask."
    r = admin_client.post(f"/team/email/reviews/{lost['id']}/close", data={"brand": "kp", "outcome": "unconfirmed", "reason": note, "key": key})
    assert "ok=Review+closed+as+Unconfirmed" in r.headers["location"] and "not+sent+again" in r.headers["location"]
    close = [c for c in rl72.calls if c["action"] == "staffEmailReviewClose" and c["brand"] == "kp"]
    assert len(close) == 1 and close[0]["actorEmail"] == ADMIN_EMAIL and close[0]["outcome"] == "unconfirmed" and close[0]["reason"] == note
    rows = audits()
    assert len(rows) == 1 and rows[0].entity == "brand:kp" and rows[0].actor == ADMIN_EMAIL
    assert note in json.dumps(rows[0].after) and lost["id"] in json.dumps(rows[0].after)
    # The email itself is untouched: still unconfirmed and held, never marked delivered or re-sent.
    assert (lost["delivery"]["status"], lost["delivery"]["holdReason"]) == ("unconfirmed", "needs_review")

    # Duplicates: the same form again applies once; the same key with another note is refused; a fresh close is refused.
    r = admin_client.post(f"/team/email/reviews/{lost['id']}/close", data={"brand": "kp", "outcome": "unconfirmed", "reason": note, "key": key})
    assert "Already+done" in r.headers["location"] and len(audits()) == 1
    r = admin_client.post(f"/team/email/reviews/{lost['id']}/close", data={"brand": "kp", "outcome": "unconfirmed", "reason": "Different", "key": key})
    assert "already+used" in r.headers["location"] and len(audits()) == 1
    r = admin_client.post(f"/team/email/reviews/{lost['id']}/close", data={"brand": "kp", "outcome": "unconfirmed", "reason": "Again", "key": staff_crm.new_key()})
    assert "already+closed" in r.headers["location"] and len(audits()) == 1
    assert lost["delivery"]["review"]["reason"] == note

    # The lead timeline, as staff see it: who closed it, when, the outcome and the note; never "Delivered".
    page = alice.get(lost["path"]).text
    assert page.count('data-event="crm.message.review_closed"') == 1 and "Email review closed" in page
    review_item = page.split('data-event="crm.message.review_closed"')[1].split("</li>")[0]
    assert "<span data-by>Founder</span>" in review_item and note in review_item and "03 Dec 2026 12:00" in review_item
    assert "data-reviewed" in page and "Review closed: Unconfirmed" in page and "Reviewed by <span data-review-by>Founder</span>" in page
    assert 'data-delivery="delivered"' not in page and "Delivered</span>" not in page and 'data-delivery-event="review_closed"' in page

    # Late Postmark answers. Found First is found before its review is closed: nothing to review, nothing recorded.
    first = held["Found First"]
    first["delivery"].update({"status": "provider_accepted", "holdReason": None, "nextAttemptAt": None})
    first["delivery"]["events"].append({"attempt": 1, "kind": "reconciled", "code": None, "at": "2026-12-03T11:00:00Z"})
    page = admin_client.get("/team/email/reviews?brand=kp").text
    assert page.count("data-review-open=") == 2
    r = admin_client.post(f"/team/email/reviews/{first['id']}/close", data={"brand": "kp", "outcome": "unconfirmed", "reason": "Too late",
                                                                            "key": staff_crm.new_key()})
    assert "no+longer+needs+review" in r.headers["location"] and len(audits()) == 1 and "review" not in first["delivery"]

    # Later Found and Later Bounced are closed first, then Postmark answers: delivered and bounced show beside the review.
    for name in ("Later Found", "Later Bounced"):
        item = held[name]
        r = admin_client.post(f"/team/email/reviews/{item['id']}/close", data={"brand": "kp", "outcome": "unconfirmed",
                                                                              "reason": f"No reply from {name}", "key": _form_key(page, f"/team/email/reviews/{item['id']}/close")})
        assert "ok=" in r.headers["location"]
    found, bounced = held["Later Found"]["delivery"], held["Later Bounced"]["delivery"]
    found.update({"status": "delivered", "holdReason": None, "nextAttemptAt": None})
    found["events"] += [{"attempt": 1, "kind": "reconciled", "code": None, "at": "2026-12-03T18:00:00Z"},
                        {"attempt": 1, "kind": "delivered", "code": None, "at": "2026-12-03T18:00:05Z"}]
    bounced.update({"status": "failed", "holdReason": None, "failureCode": "hard_bounce", "nextAttemptAt": None})
    bounced["events"].append({"attempt": 1, "kind": "bounced", "code": "hard_bounce", "at": "2026-12-03T19:00:00Z"})
    page = admin_client.get("/team/email/reviews?brand=kp").text
    assert "data-review-open=" not in page and page.count("data-review-closed=") == 3
    closed = {mid: page.split(f'data-review-closed="{mid}"')[1].split("</tr>")[0] for mid in (lost["id"], held["Later Found"]["id"], held["Later Bounced"]["id"])}
    assert 'data-confirmed="none"' in closed[lost["id"]] and "data-late-evidence" not in closed[lost["id"]]
    assert note in closed[lost["id"]] and "closed by <span data-closed-by>Founder</span>" in closed[lost["id"]]
    assert 'data-confirmed="delivered"' in closed[held["Later Found"]["id"]] and "03 Dec 2026 18:00" in closed[held["Later Found"]["id"]]
    assert "data-late-evidence" in closed[held["Later Found"]["id"]] and "No reply from Later Found" in closed[held["Later Found"]["id"]]
    assert 'data-confirmed="bounced"' in closed[held["Later Bounced"]["id"]] and "the email bounced" in closed[held["Later Bounced"]["id"]]
    # On the lead the late delivery shows as Postmark recorded it, with the review still on record.
    page = alice.get(held["Later Found"]["path"]).text
    assert 'data-delivery="delivered"' in page and "Reviewed by <span data-review-by>Founder</span>" in page and "data-reviewed" not in page
    assert len(audits()) == 3

    # Nothing was ever re-sent: four sends from the desk, none by a review, and no delivery recorded by the transport.
    assert len([c for c in rl72.calls if c["action"] == "staffSend"]) == sends and rl72.delivered == []
    assert all(len([m for m in rl72.contacts["kp"][h["lead"]]["messages"]]) == 1 for h in held.values())


def test_kpuk_customer_email_replies_reach_the_right_lead_and_unmatched_replies_stay_in_the_inbox(team, rl72, admin_client):
    """Relaunch72 0164 through Group HQ: a reply naming a KPUK staff email, sent to its sender from the address it went to,
    is on that lead's timeline (who sent the email it answers) and can be answered from the same sender; a retried
    delivery adds nothing; a reply Relaunch72 cannot match is shown, with the reason, only in the owner's Inbox, read-only
    and never linked by hand; a reply received by another brand stays with that brand. Synthetic data only; nothing is
    sent to a real customer."""
    from urllib.parse import unquote
    admin_client.post("/team/senders", data={"brand": "kp", "channel": "email", "sender_label": "Key Properties UK", "address": "hello@kpuk.example"})
    hello = rl72.senders["kp"][0]
    admin_client.post(f"/team/senders/{hello['id']}/transport", data={"brand": "kp", "transport": "postmark_connection"})
    alice = team["alice"]
    sent = {}
    for name, subject in (("Reply Lead", "Your viewing"), ("Other Lead", "Your offer")):
        lead = rl72.lead("kp", name)
        path, point = f"/desk/kp/leads/{lead}", rl72.contacts["kp"][lead]["points"][0]
        page = alice.get(path).text
        alice.post(f"{path}/send", data={"route": f"{point['id']}:{hello['id']}", "subject": subject, "body": "Details inside.",
                                         "key": _form_key(page, f"{path}/send")})
        message = rl72.contacts["kp"][lead]["messages"][-1]
        sent[name] = {"lead": lead, "path": path, "address": point["value"], "ref": f"ghq-{message['id']}@kpuk.example"}
    reply_lead, other = sent["Reply Lead"], sent["Other Lead"]
    # Prop Invest UK's own brand email, for the other-brand case.
    admin_client.post("/team/senders", data={"brand": "piuk", "channel": "email", "sender_label": "PIUK", "address": "hello@piuk.example"})
    received = lambda path: re.findall(r'data-event="crm\.message\.received"', alice.get(path).text)

    # 1. Matched: on Reply Lead's timeline, beside the email it answers and who sent it.
    first = {"provider_id": str(uuid.uuid4()), "rfc_id": "<reply-1@mail.example.test>", "sender": reply_lead["address"],
             "to": ["hello@kpuk.example"], "refs": [reply_lead["ref"]], "body": "Tuesday at 10 works for me."}
    assert rl72.email_reply("kp", **first) == {"outcome": "matched", "reason": None, "replayed": False}
    page = alice.get(reply_lead["path"]).text
    assert len(received(reply_lead["path"])) == 1 and received(other["path"]) == []
    assert "Email reply received at Key Properties UK" in page and "Tuesday at 10 works for me." in page
    assert "In reply to “Your viewing” sent by <span data-reply-to-by>Alice Staff</span>" in page
    assert "Customer sees: Key Properties UK &lt;hello@kpuk.example&gt; · brand email" in page
    # Answered from the lead, from the business sender the customer wrote to, subject not doubled.
    assert 'value="Re: Your viewing"' in page and "Re: Re:" not in page
    inbound = rl72.contacts["kp"][reply_lead["lead"]]["messages"][-1]["id"]
    r = alice.post(f"{reply_lead['path']}/reply", data={"message": inbound, "subject": "Re: Your viewing", "body": "See you then.",
                                                       "key": _form_key(page, f"{reply_lead['path']}/reply")})
    assert r.status_code == 303 and "err=" not in r.headers["location"], r.headers["location"]
    answer = [c for c in rl72.calls if c["action"] == "staffSend"][-1]
    assert answer["inReplyToMessageId"] == inbound and "senderId" not in answer and answer["actorEmail"] == ALICE[0]
    assert rl72.delivered[-1]["from"] == "hello@kpuk.example" and rl72.delivered[-1]["to"] == reply_lead["address"]

    # 2. Duplicate delivery: Postmark retrying the same message, or the same email again under a new provider id.
    assert rl72.email_reply("kp", **first)["replayed"] is True
    assert rl72.email_reply("kp", **{**first, "provider_id": str(uuid.uuid4())})["replayed"] is True
    assert len(received(reply_lead["path"])) == 1 and len(rl72.email_replies["kp"]) == 1

    # 3. Not matched with confidence: never on a lead, kept for the owner with the reason.
    cases = {
        "no_reference": {"sender": reply_lead["address"], "to": ["hello@kpuk.example"], "refs": [], "body": "Unthreaded question"},
        "unknown_reference": {"sender": reply_lead["address"], "to": ["hello@kpuk.example"], "refs": ["made-up@kpuk.example"], "body": "Forged thread"},
        "sender_mismatch": {"sender": "someone.else@example.test", "to": ["hello@kpuk.example"], "refs": [reply_lead["ref"]], "body": "Forwarded on"},
        "recipient_mismatch": {"sender": reply_lead["address"], "to": ["sales@kpuk.example"], "refs": [reply_lead["ref"]], "body": "Wrong mailbox"},
        "ambiguous": {"sender": reply_lead["address"], "to": ["hello@kpuk.example"], "refs": [reply_lead["ref"], other["ref"]], "body": "Two threads"},
    }
    for reason, case in cases.items():
        assert rl72.email_reply("kp", provider_id=str(uuid.uuid4()), rfc_id=f"<{reason}@mail.example.test>", **case) == {
            "outcome": "unmatched", "reason": reason, "replayed": False}
    assert len(received(reply_lead["path"])) == 1 and received(other["path"]) == []

    # 4. Another brand: a reply to the KPUK email that reaches Prop Invest UK's connection is that brand's, unmatched there.
    assert rl72.email_reply("piuk", provider_id=str(uuid.uuid4()), rfc_id="<other-brand@mail.example.test>", sender=reply_lead["address"],
                            to=["hello@piuk.example"], refs=[reply_lead["ref"]], body="Sent to the wrong brand")["reason"] == "unknown_reference"
    assert len(received(reply_lead["path"])) == 1

    # The owner's Inbox: one read-only conversation per unmatched KPUK reply, nothing from the other brand or the matched one.
    page = admin_client.get("/inbox?account=kp-email-replies")
    assert page.status_code == 200, page.text
    tickets = [unquote(t) for t in re.findall(r'href="/inbox\?account=kp-email-replies&amp;thread=([^"]+)"', page.text)]
    assert len(tickets) == 5
    assert "Sent to the wrong brand" not in page.text and "Tuesday at 10" not in page.text
    assert "Key Properties UK · Email replies to check" in page.text
    seen = {}
    for ticket in tickets:
        view = admin_client.get("/inbox", params={"account": "kp-email-replies", "thread": ticket})
        assert view.status_code == 200
        reason = re.search(r'data-email-reason="([a-z_]+)"', view.text).group(1)
        seen[reason] = view.text
        assert cases[reason]["body"] in view.text
        assert 'action="/inbox/reply"' not in view.text and 'action="/inbox/crm"' not in view.text
        assert "cannot be answered from the Inbox" in view.text
    assert set(seen) == set(cases)
    assert "It came from a different address" in seen["sender_mismatch"] and "someone.else@example.test" in seen["sender_mismatch"]
    assert "It names our email “Your viewing” sent by Alice Staff" in seen["sender_mismatch"]
    assert f'href="/desk/kp/leads/{reply_lead["lead"]}"' in seen["recipient_mismatch"]
    assert "It does not name any email we sent" in seen["no_reference"] and "data-email-names" not in seen["no_reference"]
    # The Inbox's CRM link is refused for these replies, even posted directly: only Relaunch72 attaches a reply to a lead.
    r = admin_client.post("/inbox/crm", data={"thread_ticket": tickets[0], "brand": "kp", "display_name": "Anyone"})
    assert r.status_code == 409 and all(c["action"] not in ("link", "create") for c in rl72.calls)
    reads = [c for c in rl72.calls if c["action"] == "staffEmailInbound"]
    assert reads and all(c["brand"] == "kp" and c["actorEmail"] == ADMIN_EMAIL and c["outcome"] == "unmatched" for c in reads)

    # Staff never see the list: no Inbox, and the bridge refuses them as well.
    assert alice.get("/inbox?account=kp-email-replies").status_code in (303, 403)
    with pytest.raises(StaffCrmRefused) as refused:
        with session() as db:
            staff_crm.call(db.scalar(select(User).where(User.email == ALICE[0])), "kp", "staffEmailInbound")
    assert refused.value.code == "owner_only"
    # A Relaunch72 without 0164 yet: the Inbox says the account needs setting up and shows no replies; nothing breaks.
    def not_yet(brand, actor, data):
        raise Refusal(400, "invalid_action")
    rl72.staffEmailInbound = not_yet
    page = admin_client.get("/inbox?account=kp-email-replies").text
    assert "<strong>Key Properties UK · Email replies to check:</strong>\nConnection needs setting up." in page
    assert "kp-email-replies&amp;thread=" not in page
    # An answer that claims a reply is attached to a lead is not shown as unmatched: the account reports it as unreadable.
    def attached(brand, actor, data):
        return {"outcome": "unmatched", "replies": [{**r, "outcome": "unmatched"} for r in
                [{k: v for k, v in row.items() if not k.startswith("_")} for row in rl72.email_replies["kp"]] if r["contact"]]}
    rl72.staffEmailInbound = attached
    page = admin_client.get("/inbox?account=kp-email-replies").text
    assert "The channel returned an unreadable response." in page and "Tuesday at 10" not in page
    # Nothing in this test reached a real address: the only deliveries are the fake's synthetic ones.
    assert all(d["to"].endswith("@example.test") for d in rl72.delivered)
