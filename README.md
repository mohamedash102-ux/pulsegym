# PulseGym booking engine (CS track)

A booking API that never overbooks a class, keeps a fair waitlist, ignores double taps,
and never leaves a half-finished booking. Python + FastAPI + SQLite, about 300 lines in one file (`app.py`).

## Run it

```bash
docker compose up --build        # API on http://localhost:8080
python3 check.py                 # the official check (needs the app running)
python3 tests/test_api.py        # my own tests: hundreds of requests at the same moment
```

## Design

| Rule | How it is done |
| --- | --- |
| Never overbook | Every request runs in **one transaction while holding one lock**. Requests are handled one at a time, so no two requests can read the same "free spots" number. |
| Waitlist, first come first served | Each booking row gets an increasing id when the app accepts it. Waitlist order is simply "lowest id first". |
| Positions stay clean | A position is **calculated** (how many waiting entries are ahead) and never stored, so it cannot get gaps or duplicates. |
| Skip ineligible members | When a booked spot is cancelled, the app walks the waitlist in order: expired members become `skipped`, the first active member becomes `booked`. All inside the cancel transaction. |
| Idempotency | The first response is saved in an `idempotency` table **in the same transaction** as the booking. The same key again returns that exact saved body with `200`. |
| All or nothing | Any error rolls the whole transaction back. A cancel and its promotion are one transaction, so there is no state in between. |

## How I prevented race conditions

Three layers, from strongest to last-resort:

1. **A single lock** (`LOCK` in `app.py`) around `BEGIN IMMEDIATE ... COMMIT`. The check "is there a free spot?" and the write "book it" happen inside the same locked block, so nobody can slip in between them.
2. **SQLite `BEGIN IMMEDIATE`** takes the database write lock up front, so the transaction is also safe if something else ever touches the file.
3. **A unique index** (`one_active_entry_per_member`) makes it impossible, even by a bug, for one member to hold two active entries in the same class.

The app runs with **one worker process** on purpose, because the lock lives in that process. One process is plenty for a 3,000-member gym: each request is a few small queries.

## Edge cases I handled

- Same `Idempotency-Key` sent 60 times at once: exactly one booking, 59 identical replays (tested).
- Same member, 40 different keys at once: one booking, 39 `409 already_booked` (tested).
- The same booking cancelled 30 times at once: one `200`, 29 `409`, only one promotion (tested).
- Everyone on the waitlist has expired: they are all marked `skipped` and the spot stays free.
- Cancelling a waitlist entry closes the gap, and nobody is promoted.
- A member who cancelled or was skipped can book the same class again.
- An idempotent replay is answered even if the membership expired in the meantime, because it is a replay, not a new booking.
- Bad JSON, wrong types, capacity below 1, invalid dates: `400 invalid_request` in the same error shape as everything else.

## What I would improve with more time

- **Postgres instead of SQLite**, using `SELECT ... FOR UPDATE` on the class row. Then several app instances could run, and only bookings for the *same class* would wait for each other (my single lock makes all classes wait for each other).
- Expire old idempotency keys after about 24 hours so the table does not grow forever.
- Refuse bookings for classes that already started (the spec does not ask for it, so I did not add it).
- Return a clear error when the same key is reused for a different class or member.
- Notify the member when they are promoted from the waitlist.

# How I used AI tools

I used Claude (Anthropic) to help write the code, the tests and this README. I gave it the brief, `API-SPEC.md` and `check.py` so it wrote against the real spec and not from guesses. What I checked myself:

- I ran `check.py`: 19 out of 19 checks pass.
- I ran my own tests (`tests/test_api.py`), which send 300 to 800 requests at the same moment and check the final state of the class.
- I read the code for the booking and cancel logic and can explain every step.
