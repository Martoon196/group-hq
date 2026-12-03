# Named staff CRM access

Staff sell and contact leads for the founder's brands. Every action is
recorded under the name of the person who did it. The first brands are
Prop Invest UK (`piuk`) and KPUK (`kp`).

## Who can do what

| | Account owner (role `admin`) | Staff (role `staff`) |
| --- | --- | --- |
| Group HQ screens | All, as before | Only `/desk`, `/desk/activity` and `/password` |
| Shared queue, leads, notes, calls, assign, deal stages, appointments, follow-up tasks, contact updates, send and reply | Every desk brand | Only the brands granted to them |
| Staff logins, brand access (`/team`) | Yes | No (403) |
| Business senders (`/team/senders`) | Yes | No (403) |
| Activity view | Everyone; filter by person, brand and date | Their own |
| Operator API (Claude connector / MCP) | Yes | No. Tokens never resolve to a staff login. |

Staff are refused on every existing route:

- `require_admin` sends a staff GET to `/desk`.
- Anything else gets 403.
- The territories export returns 401.

## Identity

The desk calls Relaunch72's signed bridge (`POST /api/group-hq/inbox/crm`).
Each call uses the signed-in person's own email and, once granted, their
RL72 user ID (`actorUserId`).

On every read and write, Relaunch72:

- resolves the email to that person's own CRM user and active brand
  membership;
- refuses an `actorUserId` that does not match;
- records the activity under that person.

Nothing runs as the brand owner. `staff_brand_access` here only decides which
brands the desk shows. Relaunch72 refuses a revoked or missing membership even
if this table is wrong; `tests/test_staff_crm.py` proves both.

On the lead timeline, three things are kept apart:

- the person who acted;
- the current lead owner (each reassignment shows from → to);
- the business sender the customer sees.

Follow-up tasks are internal: nothing is sent to the customer. From a lead,
anyone on the brand sets a task with a title, a UK due time and who it is for
(themselves or anyone else currently on the brand), and marks any open task
done. Relaunch72's own CRM task service records them:

- each task shows who set it and, once done, who completed it, on the open
  task list and on the timeline;
- the queue and the lead show the next open task (soonest due), which moves
  on as soon as that task is done;
- the same form sent twice is done once ("Already done"); marking a task done
  from an old page after someone else completed it says so and changes
  nothing;
- a revoked person cannot be given a task, and their open tasks stay on the
  lead, marked as theirs, for others to complete.

Revoking access, or switching off someone who has left, keeps their name on
everything they did. They are marked "no longer on the team" and are no
longer offered as an assignee.

Contact permission stays with Relaunch72:

- Opted-out or withdrawn details show as blocked and cannot be chosen.
- Relaunch72 refuses the send in the same transaction that would queue it.
- A reply names only the message it answers. Relaunch72 sends it from the
  address the customer wrote to, and to the detail they wrote from.

## Setting up staff

1. **Team → Add a staff member.**
   - Enter their name, as the timeline should show it, and their work email.
   - The one-time password is shown once. Give it to the person yourself.
2. **Grant each brand they should work.**
   - This calls `staffGrant` in Relaunch72, which creates or reuses their CRM
     user and a `sales` membership in that brand's workspace.
3. **The person signs in.**
   - They enrol an authenticator app and choose their own password.
   - They then land on the sales desk.
4. **Business senders: add each brand's email or number.**
   - Staff send only from these.
   - A new sender starts on the **test transport**: messages are recorded in
     Relaunch72, not delivered.
   - An email sender can be switched to **"Send through brand email"**
     (owner only). It then sends through the brand's own approved email
     connection in Relaunch72 (see "Staff email" below).
5. **When someone leaves: "Has left: switch off".**
   - Every brand is revoked in Relaunch72, then the login is switched off.

## Adding another brand

1. Add the brand's scope to Relaunch72's `R72_GROUP_HQ_INBOX_SCOPES`.
2. Apply migration 0160 there.
3. Add the brand code to `GHQ_STAFF_CRM_BRANDS` here. The default is
   `piuk,kp`; the codes are `pp`, `mhp`, `kp`, `piuk`, `hnh`, `ordris` and
   `group`.

No code change is needed.

## Configuration

- `R72_GROUP_HQ_INBOX_SECRET`: the existing signed bridge secret. Without it,
  the desk says "Not connected yet" and makes no calls.
- `GHQ_STAFF_CRM_BRANDS`: the brands the desk offers.

## Rollout

Rollout is not part of this change. In order:

1. Apply Group HQ migration `0018_staff_crm` (additive).
2. Apply Relaunch72 migration `0160_group_hq_staff_crm`.
3. Set the PIUK and KPUK scopes.
4. Grant one test staff login on one brand, then prove:
   - their name appears on the timeline;
   - the second brand gives 403;
   - revocation blocks new work and keeps the history.
5. Invite real staff only after that.

## Staff email (Key Properties UK first)

Needs Relaunch72 migrations `0161_group_hq_staff_email` and
`0162_group_hq_staff_email_confirm`; design in Relaunch72
`docs/group-hq-staff-email.md`.

- `/team/senders` shows the brand's email connection: its domain, whether it
  would send now (or why it is held), the Relaunch72 mode
  (`GHQ_STAFF_EMAIL`: off, stub or live) and whether the brand is enabled
  there.
- The owner binds an email sender with "Send through brand email"
  (`senderBind`, audited as `staff.sender.transport`). A sender whose address
  is not on the connection's domain is flagged; its messages are held, never
  sent.
- On the lead page each email shows the member of staff who sent it, the
  business sender ("brand email"), and its state: queued (with the hold
  reason), sending, accepted by provider, delivered or not delivered (with
  the reason). Attempts, the next try and a delivery history are listed.
- Relaunch72 re-checks the workspace, sender, staff access and opt-outs before
  every hand-over, and a retried request never sends twice.
- If Postmark did not answer, the email shows **Not confirmed yet**: it may
  have gone, so Relaunch72 only checks with the provider and never sends it
  again. After 24 hours unconfirmed it shows **Needs review** (check with the
  contact before sending again).
- **Email reviews** (`/team/email/reviews`, owner only; Relaunch72 0163). Each
  email held as Needs review shows who sent it, the business sender, the
  contact, when it was handed to Postmark, and what Postmark has confirmed
  (nothing yet, with how many checks and the next one; accepted; delivered;
  bounced; complaint; not delivered). The owner closes a review as
  **Unconfirmed** with a required note. Relaunch72 records the owner's name,
  the time, the note and the outcome on the lead timeline ("Email review
  closed") and Group HQ writes `staff.email_review.close` to its audit log.
  Closing never re-sends the email and never marks it delivered: Postmark is
  still checked, and a late acceptance, delivery or bounce shows under Closed
  reviews and on the lead beside the review. A form submitted twice applies
  once ("Already done"); an email Postmark answered for in the meantime is
  refused with nothing recorded. Staff cannot open the screen. Needs 0163 in
  Relaunch72; without it the screen says reviews are not available yet.
- **Customer replies** (Relaunch72 0164). Each staff email goes out with its
  own Message-ID, and Postmark's inbound webhook posts replies to the brand's
  own authenticated connection address. Relaunch72 attaches a reply to a lead
  only when it names one of that brand's staff emails, is addressed to that
  email's business sender and comes from the address the email went to. The
  lead timeline then shows "Email reply received" with the email it answers
  ("In reply to … sent by …"). Staff answer it from the lead, from the same
  business sender. A retried or repeated delivery adds nothing.
- **Email replies to check** (Inbox account `kp-email-replies`, owner only,
  read-only). Every KPUK reply Relaunch72 could not attach with confidence
  appears here, one conversation per reply, with the reason: it names no email
  we sent, it names an email that is not ours, it came from another address,
  it was not sent to our sender, or it names emails to more than one contact.
  Where it names one of our emails, that email, who sent it and its lead are
  shown. These replies cannot be answered or linked to a CRM contact from the
  Inbox. Relaunch72 alone attaches replies, never by name or subject. A reply
  that reaches another brand's connection stays with that brand. The account
  is offered when the bridge secret is set and `kp` is in
  `GHQ_STAFF_CRM_BRANDS`. Without 0164 in Relaunch72 it shows "Connection needs
  setting up".
- A verified bounce stops email to that address in the brand: the next send
  is refused with "This contact's email address bounced".
- Relaunch72's "Connect email" now also makes and verifies the Postmark
  `outbound` webhook (Bounce and SpamComplaint) that carries these bounces;
  "Repair bounce reporting" never adds a second one.

Before live sending, KPUK's connection must be allow-listed, verified, tested
and approved in Relaunch72, and the KPUK sender added and bound here.
