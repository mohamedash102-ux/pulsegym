#!/usr/bin/env python3
"""My own tests: they fire MANY requests at the same moment.

Run the app first (docker compose up --build), then:
    python3 tests/test_api.py [base_url]
Needs only Python 3.8+, no extra packages.
"""
import json
import sys
import urllib.error
import urllib.request
import uuid
from concurrent.futures import ThreadPoolExecutor

BASE = (sys.argv[1] if len(sys.argv) > 1 else "http://localhost:8080").rstrip("/")
FUTURE = "2099-12-31T23:59:59Z"
PAST = "2000-01-01T00:00:00Z"
STARTS = "2099-12-05T07:00:00Z"


def call(method, path, body=None, key=None):
    data = json.dumps(body).encode() if body is not None else None
    req = urllib.request.Request(BASE + path, data=data, method=method)
    req.add_header("Content-Type", "application/json")
    if key:
        req.add_header("Idempotency-Key", key)
    try:
        with urllib.request.urlopen(req, timeout=60) as r:
            raw = r.read()
            return r.status, (json.loads(raw) if raw else None)
    except urllib.error.HTTPError as e:
        raw = e.read()
        return e.code, (json.loads(raw) if raw else None)


def book(class_id, member_id, key=None):
    return call("POST", f"/classes/{class_id}/bookings", {"member_id": member_id}, key or str(uuid.uuid4()))


def run_parallel(fn, items, workers=150):
    with ThreadPoolExecutor(max_workers=workers) as pool:
        return list(pool.map(fn, items))


def setup(class_id, capacity, members):
    call("POST", "/classes", {"id": class_id, "name": class_id, "capacity": capacity, "starts_at": STARTS})
    for m in members:
        call("POST", "/members", {"id": m, "name": m, "membership_expires_at": FUTURE})


def assert_clean_waitlist(cls):
    positions = [w["position"] for w in cls["waitlist"]]
    assert positions == list(range(1, len(positions) + 1)), "waitlist positions have gaps or duplicates"


def test_never_overbooks():
    """300 members hit a class with 20 spots at the same moment."""
    members = [f"race-{i}" for i in range(300)]
    setup("race", 20, members)
    results = run_parallel(lambda m: book("race", m), members)
    assert all(s == 201 for s, _ in results), "every request should be accepted (booked or waitlisted)"
    booked = [b for _, b in results if b["status"] == "booked"]
    assert len(booked) == 20, f"expected 20 booked, got {len(booked)}"
    _, cls = call("GET", "/classes/race")
    assert cls["booked_count"] == 20 and len(set(cls["booked_member_ids"])) == 20
    assert len(cls["waitlist"]) == 280
    assert_clean_waitlist(cls)
    # the position each member was told must match the final order
    told = {b["member_id"]: b["waitlist_position"] for _, b in results if b["status"] == "waitlisted"}
    assert sorted(told.values()) == list(range(1, 281)), "two members were given the same position"


def test_same_key_at_the_same_moment_books_once():
    setup("dbl", 5, ["dbl-m"])
    key = "same-key-for-everyone"
    results = run_parallel(lambda _: book("dbl", "dbl-m", key), range(60))
    codes = sorted(s for s, _ in results)
    assert codes.count(201) == 1 and codes.count(200) == 59, codes
    assert len({json.dumps(b, sort_keys=True) for _, b in results}) == 1, "bodies must be identical"
    _, cls = call("GET", "/classes/dbl")
    assert cls["booked_count"] == 1


def test_same_member_different_keys_books_once():
    setup("dup", 5, ["dup-m"])
    results = run_parallel(lambda _: book("dup", "dup-m"), range(40))
    codes = [s for s, _ in results]
    assert codes.count(201) == 1 and codes.count(409) == 39, codes
    _, cls = call("GET", "/classes/dup")
    assert cls["booked_count"] == 1


def test_cancel_and_promote_under_load():
    """Cancel 10 booked members at once: exactly 10 get promoted, still never overbooked."""
    members = [f"cp-{i}" for i in range(60)]
    setup("cp", 20, members)
    results = [book("cp", m) for m in members]  # sequential, so we know the order
    booked_ids = [b["booking_id"] for _, b in results if b["status"] == "booked"]
    assert len(booked_ids) == 20
    cancels = run_parallel(lambda bid: call("DELETE", f"/bookings/{bid}"), booked_ids[:10])
    assert all(s == 200 for s, _ in cancels)
    promoted = [c["promoted_booking_id"] for _, c in cancels]
    assert None not in promoted and len(set(promoted)) == 10, "each cancel must promote a different member"
    _, cls = call("GET", "/classes/cp")
    assert cls["booked_count"] == 20 and len(cls["waitlist"]) == 30
    assert_clean_waitlist(cls)
    # the 10 promoted are exactly the first 10 on the waitlist (first come, first served)
    first_ten = [b["booking_id"] for _, b in results if b["status"] == "waitlisted"][:10]
    assert sorted(promoted) == sorted(first_ten)


def test_cancel_same_booking_at_once_promotes_once():
    members = [f"cs-{i}" for i in range(5)]
    setup("cs", 2, members)
    results = [book("cs", m) for m in members]
    target = results[0][1]["booking_id"]
    out = run_parallel(lambda _: call("DELETE", f"/bookings/{target}"), range(30))
    codes = [s for s, _ in out]
    assert codes.count(200) == 1 and codes.count(409) == 29, codes
    _, cls = call("GET", "/classes/cs")
    assert cls["booked_count"] == 2 and len(cls["waitlist"]) == 2


def test_expired_members_are_skipped():
    members = ["sk-a", "sk-b", "sk-c", "sk-d"]
    setup("sk", 1, members)
    results = [book("sk", m) for m in members]
    call("PATCH", "/members/sk-b", {"membership_expires_at": PAST})
    call("PATCH", "/members/sk-c", {"membership_expires_at": PAST})
    _, cancel = call("DELETE", f"/bookings/{results[0][1]['booking_id']}")
    assert cancel["promoted_booking_id"] == results[3][1]["booking_id"], cancel
    assert call("GET", f"/bookings/{results[1][1]['booking_id']}")[1]["status"] == "skipped"
    assert call("GET", f"/bookings/{results[2][1]['booking_id']}")[1]["status"] == "skipped"
    _, cls = call("GET", "/classes/sk")
    assert cls["booked_member_ids"] == ["sk-d"] and cls["waitlist"] == []


def test_everyone_on_waitlist_expired_leaves_spot_free():
    setup("free", 1, ["fr-a", "fr-b"])
    a = book("free", "fr-a")[1]
    book("free", "fr-b")
    call("PATCH", "/members/fr-b", {"membership_expires_at": PAST})
    _, cancel = call("DELETE", f"/bookings/{a['booking_id']}")
    assert cancel["promoted_booking_id"] is None
    _, cls = call("GET", "/classes/free")
    assert cls["booked_count"] == 0 and cls["waitlist"] == []


def test_cancel_waitlist_entry_closes_the_gap():
    members = [f"wl-{i}" for i in range(5)]
    setup("wl", 1, members)
    results = [book("wl", m) for m in members]
    _, out = call("DELETE", f"/bookings/{results[2][1]['booking_id']}")  # waitlist position 2
    assert out["promoted_booking_id"] is None
    _, cls = call("GET", "/classes/wl")
    assert [w["member_id"] for w in cls["waitlist"]] == ["wl-1", "wl-3", "wl-4"]
    assert_clean_waitlist(cls)


def test_rebook_after_cancel_and_bad_input():
    setup("re", 2, ["re-a"])
    first = book("re", "re-a")[1]
    call("DELETE", f"/bookings/{first['booking_id']}")
    s, again = book("re", "re-a")
    assert s == 201 and again["status"] == "booked" and again["booking_id"] != first["booking_id"]
    assert call("POST", "/classes", {"id": "bad", "name": "x", "capacity": 0, "starts_at": STARTS})[0] == 400
    assert call("POST", "/members", {"id": "bad", "name": "x", "membership_expires_at": "nope"})[0] == 400
    assert call("POST", "/classes/re/bookings", {"member_id": "re-a"}, "k")[0] == 409
    assert call("GET", "/bookings/not-a-booking")[0] == 404


def main():
    call("POST", "/admin/reset")
    tests = [v for k, v in sorted(globals().items()) if k.startswith("test_")]
    failed = 0
    for test in tests:
        try:
            test()
            print(f"  PASS  {test.__name__}")
        except AssertionError as e:
            failed += 1
            print(f"  FAIL  {test.__name__}   -> {e}")
    print(f"\n{len(tests) - failed}/{len(tests)} tests passed.")
    sys.exit(1 if failed else 0)


if __name__ == "__main__":
    main()
