# Wallet-Based Per-Minute Session Billing (Django + DRF)

Prepaid wallet, mock recharge with idempotent webhook, a consultation-session state machine, and per-minute billing that auto-ends a session when the wallet can't cover the next minute.

> **AI disclosure:** this project was built with the help of an AI assistant (Claude). I reviewed the code, the design and the tests, and I'm ready to walk through any part of it.

## Setup

```bash
python -m venv .venv && source .venv/bin/activate
pip install -r requirements.txt
python manage.py migrate
python manage.py runserver
```

Uses SQLite by default. For PostgreSQL set env vars before `migrate`:

```bash
export POSTGRES_DB=wallet POSTGRES_USER=postgres POSTGRES_PASSWORD=postgres POSTGRES_HOST=localhost
```

## Run tests

```bash
python manage.py test        # 35 tests, ~0.5s
```

The six required scenarios are in `core/tests.py::RequiredScenarios` (`test_1` ... `test_6`), plus extra edge cases in `ExtraRules`.

## Periodic billing

Billing is a plain synchronous operation. Trigger it either way (both are idempotent):

- API: `POST /api/sessions/<id>/bill/`
- Cron / loop: `python manage.py bill_active_sessions` (e.g. every minute)

## API

Auth: `Authorization: Token <token>` (from register/login). Roles: `USER`, `PROVIDER`.

| Method & path | Who | What |
|---|---|---|
| `POST /api/auth/register/` `{username,password,role,per_minute_rate?}` | anyone | create account + wallet, returns token |
| `POST /api/auth/login/` `{username,password}` | anyone | returns token |
| `GET /api/wallet/` | any | balance + recent ledger entries |
| `POST /api/wallet/recharge/` `{amount}` | any | create `pending` recharge, returns `reference` |
| `POST /api/wallet/recharge/callback/` `{reference,status}` + header `X-Webhook-Secret: mock-secret` | gateway | mock webhook (`success` / `failed`), idempotent |
| `POST /api/sessions/` `{topic?}` | USER | create session (`unassigned`) |
| `GET /api/sessions/`, `GET /api/sessions/<id>/` | participants | list / detail |
| `POST /api/sessions/<id>/assign/` `{provider_id}` | USER (owner) | `unassigned → assigned` |
| `POST /api/sessions/<id>/accept/` | PROVIDER (assigned) | `assigned → accepted_by_provider` |
| `POST /api/sessions/<id>/start/` | USER (owner) | `accepted_by_provider → in_progress` |
| `POST /api/sessions/<id>/end/` | USER or PROVIDER | `in_progress → completed` |
| `POST /api/sessions/<id>/cancel/` | participants | before start → `cancelled` |
| `POST /api/sessions/<id>/bill/` | participants | bill all minutes now due |

Errors: invalid transitions / insufficient balance return **HTTP 400** with `{"error": "...", "code": "..."}`.

Quick walkthrough (curl):

```bash
# register
curl -sX POST localhost:8000/api/auth/register/ -H 'Content-Type: application/json' -d '{"username":"alice","password":"secret12","role":"USER"}'
curl -sX POST localhost:8000/api/auth/register/ -H 'Content-Type: application/json' -d '{"username":"bob","password":"secret12","role":"PROVIDER","per_minute_rate":"50"}'
# recharge + mock callback
curl -sX POST localhost:8000/api/wallet/recharge/ -H "Authorization: Token $UT" -H 'Content-Type: application/json' -d '{"amount":"500"}'
curl -sX POST localhost:8000/api/wallet/recharge/callback/ -H 'X-Webhook-Secret: mock-secret' -H 'Content-Type: application/json' -d '{"reference":"rch_...","status":"success"}'
# session flow: create -> assign -> accept -> start -> bill -> end
```

## State diagram

```mermaid
stateDiagram-v2
    [*] --> unassigned: user creates
    unassigned --> assigned: user assigns provider
    assigned --> accepted_by_provider: provider accepts
    accepted_by_provider --> in_progress: user starts (balance >= 5 x rate)
    in_progress --> completed: user ends
    in_progress --> completed: provider ends
    in_progress --> completed: system ends (insufficient balance)
    unassigned --> cancelled
    assigned --> cancelled
    accepted_by_provider --> cancelled
    completed --> [*]
    cancelled --> [*]
```

## ER diagram

```mermaid
erDiagram
    USER ||--|| PROFILE : has
    USER ||--|| WALLET : owns
    USER ||--o{ RECHARGE_TRANSACTION : initiates
    USER ||--o{ SESSION : "books (user)"
    USER ||--o{ SESSION : "serves (provider)"
    WALLET ||--o{ WALLET_ENTRY : ledger
    RECHARGE_TRANSACTION ||--o| WALLET_ENTRY : "credited by (1 max)"
    SESSION ||--o{ WALLET_ENTRY : "debited by (1 per minute)"
    WALLET { decimal balance "CHECK >= 0" }
    SESSION { string status
              decimal per_minute_cost
              int billed_minutes
              decimal total_billed
              int talk_seconds
              string ended_by
              string end_reason }
    RECHARGE_TRANSACTION { string reference UK
                           decimal amount
                           string status }
    WALLET_ENTRY { string entry_type
                   decimal amount
                   int minute_index "UK(session, minute_index)" }
```

## Key implementation decisions

1. **Billing model: prepaid, rounded up per minute.** Minute *k* is owed the moment it begins, so the first minute is charged at start, and a 3-minute session costs 3 x rate (₹150 at ₹50/min). This matches the spec example: if the next minute can't be paid, the session ends *before* it begins, so the user never gets unpaid talk time. A partial minute is billed as a full minute.
2. **Idempotent billing, three layers.** (a) `session.billed_minutes` is a cursor, billing only charges minutes between the cursor and what is due; (b) the session row is locked (`select_for_update`) so concurrent triggers serialise; (c) a DB unique constraint on `(session, minute_index)` in the ledger makes a double charge impossible even if the code is wrong. Calling `/bill/` 100 times is safe, and a long gap between calls is caught up minute by minute.
3. **Idempotent recharge.** The callback locks the transaction row; a repeated `success` is a no-op (`credited_now: false`). Each recharge can have at most one ledger credit (`OneToOne`). A `failed → success` (or reverse) flip is rejected with 400 because final states are terminal.
4. **Wallet never negative.** Checked in code before every debit, and enforced by a DB `CHECK (balance >= 0)`. Balance changes always happen under a row lock and always write a ledger entry (append-only audit trail, `balance_after`).
5. **Insufficient balance mid-session.** `ended_by = system`, `end_reason = insufficient_balance` (shown as `system : Insufficient Balance`), status `completed`, wallet untouched, `talk_seconds` persisted as the time until the unaffordable minute would have started. If a user/provider hits *end* after the wallet already ran dry, they get the system-ended session back instead of a misleading error.
6. **Rate frozen at start.** `per_minute_cost` is copied from the provider's rate when the session starts and never read from the provider again.
7. **One active session per user.** Checked in the start transition, backed by a partial unique index (`status = in_progress`) so a race can't create two.
8. **State machine in one place.** All transitions live in `core/services.py`; each transition re-checks the status *under a row lock*, so invalid or racing requests return 400. Roles: wrong role -> 403; non-participants get 404 (no existence leak).
9. **Testability.** The app reads time through a single `services.now()`; tests patch it to simulate minutes passing, no sleeping.
10. **Webhook auth.** The mock callback is protected by a shared secret header (`X-Webhook-Secret`), like a real gateway signature would be.

Simplifications (out of scope per the brief): no background workers (cron/management command instead), no real gateway, single currency, no admin/UI. Sessions are assigned by the user to a chosen provider; auto-matching would be a small addition in `assign_session`.

## Layout

```
config/            settings, urls
core/models.py     Profile, Wallet, RechargeTransaction, Session, WalletEntry
core/services.py   state machine, billing, recharge (all business logic)
core/views.py      thin DRF views
core/tests.py      required + extra tests
core/management/commands/bill_active_sessions.py
```
