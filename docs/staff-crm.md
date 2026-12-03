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
   - This release supports the **test transport only**. Messages are recorded
     in Relaunch72, not delivered.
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
- `GHQ_STAFF_CRM_ADDITIONAL_BRANDS`: extra verified brands to append to the desk's list. Staff still require a grant for each brand.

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
