"""UX-4a: review system backend — text on rate, photos, replies, reports, admin hide.

  rate text:      non-string/whitespace/>500 handling, has_text flag
  photo:          buyer-only, settlement-gated, requires rating, magic-byte
                  sniff (SVG refused), size cap, re-upload replaces
  reviews list:   public /listings/{id}/reviews — limit clamp, offset,
                  paid/free channel separation, weighted sort, anon-ref shape,
                  zero principal leakage (generic grep over live payloads),
                  hidden entries excluded, empty note
  reply:          owning acct- token or list token + manage_code (first-match
                  law like /listings/{id}/image), 1..500 chars, update replaces
  report:         owner-only, idempotent per booking, review_flags append
  admin hide:     ADMIN_KEY constant-time compare, exclude/restore visibility,
                  stored aggregates NEVER recomputed (S6 law)
Run: python test_reviews_ux4.py
"""
import atexit
import base64
import hashlib
import json
import os
import socket
import struct
import subprocess
import sys
import tempfile
import time
import urllib.error
import urllib.request
import zlib

HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, HERE)
sys.path.insert(0, os.path.join(HERE, "sdk"))
RESULTS = []


def check(name, cond, detail=""):
    RESULTS.append((name, bool(cond)))
    print(("PASS" if cond else "FAIL"), name, ("" if cond else detail))


def free_port():
    s = socket.socket(); s.bind(("127.0.0.1", 0)); p = s.getsockname()[1]; s.close(); return p


def _kill(p):
    if p:
        p.terminate()
        try: p.wait(timeout=5)
        except Exception: p.kill()


_ACTIVE = []
atexit.register(lambda: [_kill(p) for p in _ACTIVE])


def wait_ready(port, timeout=15):
    end = time.time() + timeout
    while time.time() < end:
        try:
            with socket.create_connection(("127.0.0.1", port), timeout=0.5): return True
        except OSError: time.sleep(0.2)
    return False


def req(method, path, body=None, headers=None, base=None):
    h = {"Content-Type": "application/json"}
    h.update(headers or {})
    r = urllib.request.Request((base or HUB) + path,
                               data=(json.dumps(body).encode() if body is not None else None),
                               method=method, headers=h)
    try:
        with urllib.request.urlopen(r, timeout=15) as resp:
            return resp.status, json.loads(resp.read().decode())
    except urllib.error.HTTPError as e:
        try: return e.code, json.loads(e.read().decode())
        except Exception: return e.code, {}
    except Exception:
        return -1, {}


def spawn():
    port = free_port()
    tmp = tempfile.mkdtemp(prefix="hub-ux4-")
    env = {**os.environ, "HUB_STATE_FILE": os.path.join(tmp, "state.json"),
           "HUB_POW_SIGNUP_BITS": "8", "PYTHONUNBUFFERED": "1"}
    logf = open(os.path.join(tmp, "hub.log"), "w")
    p = subprocess.Popen([sys.executable, os.path.join(HERE, "app.py"), str(port)],
                         stdout=logf, stderr=subprocess.STDOUT, env=env)
    _ACTIVE.append(p)
    assert wait_ready(port), "hub did not start"
    return f"http://127.0.0.1:{port}", p, logf


HUB, _p, _log = spawn()
ADMIN = "dev-admin-key-change-me"  # documented dev default (HUB_ADMIN_KEY env)


def tok(agent, act):
    st, res = req("POST", "/access", {"agent": agent, "acts": [act]})
    assert st in (200, 201), f"access failed: {st} {res}"
    return res["tokens"][act]


def book(buyer_tok, lid, name, quantity=1):
    st, res = req("POST", "/book", {"listing_id": lid, "attendee": name,
                                    "human_verified": True, "quantity": quantity},
                  headers={"X-Hub-Token": buyer_tok})
    assert st == 201, f"book failed: {st} {res}"
    return res["id"]


def confirm(bid):
    st, res = req("POST", "/admin/tokens", {"act": "confirm", "booking_id": bid},
                  headers={"X-Hub-Token": ADMIN})
    assert st in (200, 201), f"confirm-token mint failed: {st} {res}"
    st, res2 = req("POST", f"/book/{bid}/confirm", {}, headers={"X-Hub-Token": res["token"]})
    assert st == 200, f"confirm failed: {st} {res2}"


def mklisting(owner_tok, title, price, recv=None, capacity=100):
    body = {"vertical": "events", "title": title, "category": "party",
            "date": "2026-12-05", "price": price, "location": "Vienna",
            "capacity": capacity}
    if recv:
        body["receive_addr"] = recv
    st, res = req("POST", "/listings", body, headers={"X-Hub-Token": owner_tok})
    assert st == 201, f"listing failed: {st} {res}"
    return res["id"], res.get("manage_code", "")


def png_data_url(color):
    # minimal valid 1x1 RGB PNG (magic-byte sniff passes)
    def chunk(typ, data):
        c = struct.pack(">I", len(data)) + typ + data
        return c + struct.pack(">I", zlib.crc32(typ + data) & 0xffffffff)
    ihdr = struct.pack(">IIBBBBB", 1, 1, 8, 2, 0, 0, 0)
    idat = zlib.compress(b"\x00" + bytes([color, color, color]))
    blob = (b"\x89PNG\r\n\x1a\n" + chunk(b"IHDR", ihdr)
            + chunk(b"IDAT", idat) + chunk(b"IEND", b""))
    return "data:image/png;base64," + base64.b64encode(blob).decode()


ALLOWED_ENTRY_KEYS = {"ref", "rating", "rated_at", "text", "photo", "reply", "reply_at", "weight"}


def entries_ok(entries, label):
    for e in entries:
        extra = set(e.keys()) - ALLOWED_ENTRY_KEYS
        check(f"{label}: entry keys clean (anon-ref law)", not extra, f"extra keys {extra}")


def no_leak(payload, banned, label):
    s = json.dumps(payload)
    hits = [b for b in banned if b in s]
    check(f"{label}: zero principal/identity leakage", not hits, f"banned strings present: {hits}")


# ---- setup tokens + listings
OWN = tok("ux4-owner", "list")
A = tok("ux4-buyer-a", "book")
B = tok("ux4-buyer-b", "book")

LID, MC = mklisting(OWN, "UX4 Gala", 5, recv="0x" + "a" * 40)
FREE_LID, FREE_MC = mklisting(OWN, "UX4 Free Class", 0)
EMPTY_LID, _ = mklisting(OWN, "UX4 Empty", 3)
W_LID, W_MC = mklisting(OWN, "UX4 Weights", 1)  # qty scales amount -> weight 50 vs 1

BANNED = ["ux4-owner", "ux4-buyer-a", "ux4-buyer-b", "ux4-acct",
          "0x" + "a" * 40, "booked_by", "payment_payer", "manage_code",
          "AliceUX4", "BobUX4"]

# ---- rate text validation
BK_TXT = book(A, LID, "AliceUX4")
confirm(BK_TXT)

st, res = req("POST", f"/book/{BK_TXT}/rate", {"rating": 5, "text": 123},
              headers={"X-Hub-Token": A})
check("UX4 rate text non-string -> 400", st == 400, f"{st} {res}")
st, res = req("POST", f"/book/{BK_TXT}/rate", {"rating": 5, "text": "x" * 501},
              headers={"X-Hub-Token": A})
check("UX4 rate text >500 -> 400", st == 400, f"{st} {res}")
st, res = req("POST", f"/book/{BK_TXT}/rate", {"rating": 5, "text": "   \t "},
              headers={"X-Hub-Token": A})
check("UX4 rate whitespace text -> treated as no text",
      st == 200 and res.get("has_text") is False, f"{st} {res}")

# once-only still holds after the text extension (C4 law untouched)
st, res = req("POST", f"/book/{BK_TXT}/rate", {"rating": 4, "text": "hi"},
              headers={"X-Hub-Token": A})
check("UX4 second rating still 409 (C4 untouched)", st == 409, f"{st} {res}")

BK_TXT2 = book(B, LID, "BobUX4")
confirm(BK_TXT2)
st, res = req("POST", f"/book/{BK_TXT2}/rate", {"rating": 4, "text": "  Solid gala, would repeat.  "},
              headers={"X-Hub-Token": B})
check("UX4 rate with text -> 200 has_text true, trimmed",
      st == 200 and res.get("has_text") is True, f"{st} {res}")

# ---- reviews list: shape, channel separation, anon ref, leak check
st, rv = req("GET", f"/listings/{LID}/reviews")
check("UX4 reviews list 200 with paid/free/totals",
      st == 200 and rv.get("ok") is True and "paid" in rv and "free" in rv
      and "totals" in rv, f"{st} {rv}")
# precise pins:
refs = [e["ref"] for e in rv["paid"] + rv["free"]]
expected = {"anon-" + hashlib.sha256(bid.encode()).hexdigest()[:8]
            for bid in (BK_TXT, BK_TXT2)}
check("UX4 anon-ref shape matches sha256(booking_id)[:8]", expected <= set(refs),
      f"{refs} vs {expected}")
texts = [e.get("text") for e in rv["paid"] + rv["free"]]
check("UX4 review text stored and trimmed", "Solid gala, would repeat." in texts, str(texts))
entries_ok(rv["paid"] + rv["free"], "listings reviews")
no_leak(rv, BANNED, "reviews payload")

# public listing projection leaks nothing new
st, pub = req("GET", f"/listings/{LID}")
check("UX4 public listing has no review fields",
      st == 200 and not any(k in pub for k in
          ("review_text", "review_photo", "review_reply", "review_hidden",
           "review_reported", "review_flags", "reviews")), f"{st} {list(pub.keys())}")
no_leak(pub, ["review_text", "review_photo", "review_reply"], "pub listing")

# ---- photo flow
BK_P = book(A, LID, "PhotoGuy")
confirm(BK_P)

st, res = req("POST", f"/book/{BK_P}/review/photo", {"data_url": png_data_url(10)},
              headers={"X-Hub-Token": A})
check("UX4 photo before rating -> 409", st == 409, f"{st} {res}")

st, res = req("POST", f"/book/{BK_P}/rate", {"rating": 5}, headers={"X-Hub-Token": A})
check("UX4 rate for photo setup -> 200", st == 200, f"{st} {res}")

st, res = req("POST", f"/book/{BK_P}/review/photo", {"data_url": png_data_url(10)},
              headers={"X-Hub-Token": B})
check("UX4 photo by non-buyer -> 403", st == 403, f"{st} {res}")
st, res = req("POST", f"/book/{BK_P}/review/photo", {}, headers={"X-Hub-Token": A})
check("UX4 photo missing data_url -> 400", st == 400, f"{st} {res}")
st, res = req("POST", f"/book/{BK_P}/review/photo",
              {"data_url": "data:image/svg+xml;base64," + base64.b64encode(b"<svg/>").decode()},
              headers={"X-Hub-Token": A})
check("UX4 photo SVG refused -> 400", st == 400, f"{st} {res}")
st, res = req("POST", f"/book/{BK_P}/review/photo",
              {"data_url": "data:image/png;base64," + base64.b64encode(b"\x89PNG\r\n\x1a\n" + b"0" * (5 * 1024 * 1024)).decode()},
              headers={"X-Hub-Token": A})
check("UX4 photo oversized (>5MB decoded) -> 400", st == 400, f"{st} {res}")

st, res = req("POST", f"/book/{BK_P}/review/photo", {"data_url": png_data_url(10)},
              headers={"X-Hub-Token": A})
check("UX4 photo valid png -> 200 stored", st == 200 and res.get("photo", "").startswith("data:image/png"),
      f"{st} {res}")
st, res = req("POST", f"/book/{BK_P}/review/photo", {"data_url": png_data_url(200)},
              headers={"X-Hub-Token": A})
check("UX4 photo re-upload replaces -> 200", st == 200 and "base64," in res.get("photo", ""),
      f"{st} {res}")

st, rv2 = req("GET", f"/listings/{LID}/reviews")
photos = [e["photo"] for e in rv2["paid"] + rv2["free"] if "photo" in e]
check("UX4 photo appears in public reviews list", len(photos) == 1 and "base64," in photos[0],
      f"{len(photos)} photos")
no_leak(rv2, BANNED, "reviews payload (photo)")

# ---- free-channel separation (S6-L2)
FBK1 = book(A, FREE_LID, "FreeFan1")
st, res = req("POST", f"/book/{FBK1}/rate", {"rating": 4, "text": "free class was lovely"},
              headers={"X-Hub-Token": A})
check("UX4 free booking rate with text -> 200", st == 200, f"{st} {res}")
time.sleep(0.05)
FBK2 = book(B, FREE_LID, "FreeFan2")
st, res = req("POST", f"/book/{FBK2}/rate", {"rating": 2}, headers={"X-Hub-Token": B})
check("UX4 second free rate -> 200", st == 200, f"{st} {res}")

st, rvf = req("GET", f"/listings/{FREE_LID}/reviews")
check("UX4 free text review ONLY in free channel",
      any(e.get("text") == "free class was lovely" for e in rvf["free"])
      and not any("text" in e for e in rvf["paid"]), f"{rvf}")
check("UX4 free sort by rated_at desc (latest first)",
      [e["ref"] for e in rvf["free"]]
      == ["anon-" + hashlib.sha256(FBK2.encode()).hexdigest()[:8],
          "anon-" + hashlib.sha256(FBK1.encode()).hexdigest()[:8]], str(rvf["free"]))
check("UX4 free entries carry no weight key", all("weight" not in e for e in rvf["free"]), "")
entries_ok(rvf["paid"] + rvf["free"], "free listing reviews")
no_leak(rvf, BANNED, "free reviews payload")

# ---- weighted paid sort (same listing, qty scales amount -> weight)
WK50 = book(A, W_LID, "WhaleUX4", quantity=50)
WK1 = book(B, W_LID, "MinnowUX4", quantity=1)
confirm(WK50)
confirm(WK1)
st, res = req("POST", f"/book/{WK1}/rate", {"rating": 4}, headers={"X-Hub-Token": B})
check("UX4 weight setup: small rate 200", st == 200, f"{st} {res}")
time.sleep(0.05)
st, res = req("POST", f"/book/{WK50}/rate", {"rating": 5}, headers={"X-Hub-Token": A})
check("UX4 weight setup: big rate 200", st == 200, f"{st} {res}")
st, rww = req("GET", f"/listings/{W_LID}/reviews")
wp = rww["paid"]
check("UX4 paid sorted weight desc then rated_at desc",
      len(wp) == 2 and wp[0]["weight"] >= wp[1]["weight"]
      and wp[0]["ref"] == "anon-" + hashlib.sha256(WK50.encode()).hexdigest()[:8],
      str([(e["ref"], e.get("weight")) for e in wp]))
check("UX4 paid entries carry weight, free never", all("weight" in e for e in wp), "")
entries_ok(wp, "weighted reviews")
no_leak(rww, BANNED, "weighted reviews payload")

# ---- list contract: clamp + offset + empty
st, rvc = req("GET", f"/listings/{FREE_LID}/reviews?limit=0")
check("UX4 limit=0 clamps to 1 entry per channel",
      st == 200 and len(rvf["free"]) >= 1 and len(rvc["free"]) == 1, f"{st} {rvc}")
st, rvo = req("GET", f"/listings/{FREE_LID}/reviews?limit=999&offset=1")
check("UX4 limit cap + offset works (older entry served)",
      st == 200 and len(rvo["free"]) == 1
      and rvo["free"][0]["ref"] == "anon-" + hashlib.sha256(FBK1.encode()).hexdigest()[:8],
      str(rvo["free"]))
st, rve = req("GET", f"/listings/{EMPTY_LID}/reviews")
check("UX4 empty listing -> ok note no reviews yet",
      st == 200 and rve.get("ok") is True and rve["paid"] == [] and rve["free"] == []
      and rve.get("note") == "no reviews yet", f"{st} {rve}")
st, rvn = req("GET", "/listings/no-such-listing/reviews")
check("UX4 unknown listing -> 404", st == 404, f"{st} {rvn}")

# ---- reply auth (manage_code branch + acct- owner branch)
BK_R = book(A, LID, "ReplyGuy")
confirm(BK_R)
st, res = req("POST", f"/book/{BK_R}/rate", {"rating": 3}, headers={"X-Hub-Token": A})
check("UX4 reply setup rate -> 200", st == 200, f"{st} {res}")

st, res = req("POST", f"/book/{BK_R}/reply", {"text": "thanks!", "manage_code": "wrong-code"},
              headers={"X-Hub-Token": OWN})
check("UX4 reply wrong manage_code -> 403", st == 403, f"{st} {res}")
st, res = req("POST", f"/book/{BK_R}/reply", {"text": "", "manage_code": MC},
              headers={"X-Hub-Token": OWN})
check("UX4 reply empty text -> 400", st == 400, f"{st} {res}")
st, res = req("POST", f"/book/{BK_R}/reply", {"text": "x" * 501, "manage_code": MC},
              headers={"X-Hub-Token": OWN})
check("UX4 reply >500 -> 400", st == 400, f"{st} {res}")
st, res = req("POST", f"/book/{BK_R}/reply", {"text": "Thanks for coming!", "manage_code": MC},
              headers={"X-Hub-Token": OWN})
check("UX4 reply good manage_code -> 200", st == 200 and res.get("reply") == "Thanks for coming!",
      f"{st} {res}")
st, rvr = req("GET", f"/listings/{LID}/reviews")
rre = next((e for e in rvr["paid"] + rvr["free"]
            if e["ref"] == "anon-" + hashlib.sha256(BK_R.encode()).hexdigest()[:8]), {})
check("UX4 reply visible in public review entry",
      rre.get("reply") == "Thanks for coming!" and "reply_at" in rre, str(rre))
st, res = req("POST", f"/book/{BK_R}/reply", {"text": "Updated reply!", "manage_code": MC},
              headers={"X-Hub-Token": OWN})
check("UX4 reply update replaces -> 200", st == 200 and res.get("reply") == "Updated reply!", f"{st} {res}")

# acct- owner branch via sdk (ed25519 challenge-response)
from agenthub.client import AgentHub, HubError  # noqa: E402
hub = AgentHub(HUB)
acct = hub.signup_keypair("ux4-acct-owner")
st, lres = hub._request("POST", "/listings",
                        {"vertical": "events", "title": "UX4 Acct Gala", "category": "party",
                         "date": "2026-12-06", "price": 2, "location": "Vienna", "capacity": 10},
                        token=hub._tokens.get("list"))
assert st == 201, f"acct listing failed: {st} {lres}"
LID_ACCT, MC_ACCT = lres["id"], lres["manage_code"]
BK_A = book(A, LID_ACCT, "AcctBuyer")
confirm(BK_A)
st, res = req("POST", f"/book/{BK_A}/rate", {"rating": 5, "text": "great acct gala"},
              headers={"X-Hub-Token": A})
check("UX4 acct listing rate -> 200", st == 200, f"{st} {res}")
st, res = req("POST", f"/book/{BK_A}/reply", {"text": "owner says hi"},
              headers={"X-Hub-Token": tok("ux4-not-owner", "book")})
check("UX4 reply non-owner token -> 403", st in (401, 403), f"{st} {res}")
st, res = hub._request("POST", f"/book/{BK_A}/reply", {"text": "owner says hi"},
                       token=hub._tokens.get("list"))
check("UX4 reply owning acct- token -> 200", st == 200 and res.get("reply") == "owner says hi",
      f"{st} {res}")

# ---- report (owner-only, idempotent, review_flags append)
st, res = req("POST", f"/book/{BK_A}/review/report", {"reason": "suspicious review"},
              headers={"X-Hub-Token": tok("ux4-not-owner", "book")})
check("UX4 report by non-owner -> 403", st in (401, 403), f"{st} {res}")
st, res = hub._request("POST", f"/book/{BK_A}/review/report", {"reason": "suspicious review"},
                       token=hub._tokens.get("list"))
check("UX4 report by owner -> 200", st == 200 and res.get("reported") is True, f"{st} {res}")
st, res2 = hub._request("POST", f"/book/{BK_A}/review/report", {"reason": "suspicious review"},
                        token=hub._tokens.get("list"))
check("UX4 report idempotent (no duplicate)", st == 200 and "already reported" in res2.get("note", ""),
      f"{st} {res2}")
try:
    st, res3 = hub._request("POST", f"/book/{BK_A}/review/report", {"reason": "x" * 201},
                            token=hub._tokens.get("list"))
    got = (st, res3)
except HubError as e:
    got = (e.status, e.body)
check("UX4 report reason >200 -> 400", got[0] == 400, f"{got}")

# ---- admin hide: excludes from public list, aggregates untouched
st, pre = req("GET", f"/listings/{W_LID}")
_sum, _cnt = pre.get("rating_sum"), pre.get("rating_count")
st, res = req("POST", "/admin/review/hide", {"booking_id": WK50, "hide": True},
              headers={"X-Hub-Token": "wrong-key"})
check("UX4 admin hide wrong key -> 403", st == 403, f"{st} {res}")
st, res = req("POST", "/admin/review/hide", {"booking_id": WK50, "hide": "yes"},
              headers={"X-Hub-Token": ADMIN})
check("UX4 admin hide non-bool -> 400", st == 400, f"{st} {res}")
st, res = req("POST", "/admin/review/hide", {"booking_id": WK50, "hide": True},
              headers={"X-Hub-Token": ADMIN})
check("UX4 admin hide -> 200", st == 200 and res.get("hidden") is True, f"{st} {res}")
st, rwh = req("GET", f"/listings/{W_LID}/reviews")
check("UX4 hidden review excluded from public list",
      "anon-" + hashlib.sha256(WK50.encode()).hexdigest()[:8]
      not in [e["ref"] for e in rwh["paid"] + rwh["free"]], str(rwh))
st, post = req("GET", f"/listings/{W_LID}")
check("UX4 aggregates NEVER recomputed on hide (S6 law)",
      post.get("rating_sum") == _sum and post.get("rating_count") == _cnt,
      f"sum {_sum}->{post.get('rating_sum')} count {_cnt}->{post.get('rating_count')}")
st, res = req("POST", "/admin/review/hide", {"booking_id": WK50, "hide": False},
              headers={"X-Hub-Token": ADMIN})
check("UX4 admin unhide -> 200", st == 200 and res.get("hidden") is False, f"{st} {res}")
st, rwh2 = req("GET", f"/listings/{W_LID}/reviews")
check("UX4 unhide restores the entry",
      "anon-" + hashlib.sha256(WK50.encode()).hexdigest()[:8]
      in [e["ref"] for e in rwh2["paid"]], str(rwh2))

# ---- OpenAPI documents the new operations
st, api = req("GET", "/openapi.json")
paths = api.get("paths", {})
for p in ("/book/{id}/review/photo", "/book/{id}/reply", "/book/{id}/review/report",
          "/listings/{id}/reviews", "/admin/review/hide"):
    check(f"UX4 OpenAPI documents {p}", st == 200 and p in paths, str(list(paths))[:200])

print(f"\n=== UX-4a reviews: {sum(1 for _, ok in RESULTS if ok)}/{len(RESULTS)} passed ===")
fails = [n for n, ok in RESULTS if not ok]
if fails:
    print("FAILED:", fails)
    sys.exit(1)
print("UX4_REVIEWS_PASSED")
