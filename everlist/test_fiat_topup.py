"""Fiat on-ramp seam (provider-agnostic) - spec 2026-11-21 IMPLEMENTED proof.
Done-when (docs/legal/fiat-seam-provider-agnostic-2026-11-21.md):
  create: mode=topup session carries deposit address + EXACT amount + asset +
    expiry; honest refusals (no HUB_TOPUP_ASSET -> 503; free listing -> 409).
  watcher: exact-amount HELD deposit on the PINNED contract -> proven (a);
    wrong amount -> watching amount_mismatch (b); session TTL expiry -> 410 (c).
  landing: proven deposit -> checkout verify rides escrow_ref through the
n    SAME booking-engine walls (F2c organizer binding, S1 dedupe, exact
    amount) -> 201 with escrow_ref recorded + escrow_organizer server-derived
    (d); a proven-but-wrong-organizer deposit -> 409 F2c (same walls law).
  webhooks: provider claim WITHOUT chain proof lands NOTHING - hint recorded,
    status stays watching, verify refuses, no booking (e).
Chain side = fixture JSON-RPC server (escrows(bytes32) 9-word struct +
Held lifecycle logs, E9 conventions; plus topic0-only scans for the watcher).
Run: python test_fiat_topup.py
"""
import hashlib
import json
import os
import re
import socket
import subprocess
import sys
import tempfile
import threading
import time
import urllib.error
import urllib.request
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, HERE)

RESULTS = []

def check(name, cond, detail=""):
    RESULTS.append((name, bool(cond)))
    print(("PASS" if cond else "FAIL"), name, ("" if cond else detail))

def free_port():
    s = socket.socket(); s.bind(("127.0.0.1", 0)); p = s.getsockname()[1]; s.close(); return p

TMP = tempfile.mkdtemp(prefix="hub-fiat-")
PYEXE = sys.executable
PIN = "0x" + "ab" * 20          # pinned escrow contract (fixture) = deposit address
ASSET = "0x" + "ee" * 20        # hub-pinned rail asset (HUB_TOPUP_ASSET)
ORG = "0x" + "22" * 20          # listing receive_addr / matching organizer word
EVIL_ORG = "0x" + "99" * 20     # attacker organizer (F2c wall)
SELECTOR = "2d83549c"           # escrows(bytes32)
HELD_TOPIC = "0x0c90ebc3b5432d9d194c40bee33cc9c11d0d1ed317d52df44bc438860d95c90d"
NOW = int(time.time())
CHAIN = {}

def eid(n):
    return "0x" + ("%064d" % n)

def set_chain(n, state=1, amount_micro=50000000, deadline=None, organizer_word=None):
    CHAIN[eid(n)[2:]] = {"state": state, "amount": amount_micro,
                         "deadline": NOW + 86400 if deadline is None else deadline,
                         "block": len(CHAIN) + 1,
                         "organizer_word": organizer_word or ("0" * 24 + "22" * 20)}

def struct_hex(st):
    w = ["0" * 24 + "11" * 20,                       # buyer
         st.get("organizer_word", "0" * 24 + "22" * 20),  # organizer (F2c)
         "0" * 64,                                    # arbiter (F2b off)
         "%064x" % st["amount"], "%064x" % st["deadline"],
         "%064x" % (st["deadline"] + 604800), "%064x" % st["state"],
         "0" * 64, "0" * 64]
    return "0x" + "".join(w)

def held_log(slot, st):
    return {"blockNumber": "%064x" % st["block"], "topics": [HELD_TOPIC, "0x" + slot],
            "transactionHash": "0x" + "bb" * 32, "data": "0x"}

class ChainHandler(BaseHTTPRequestHandler):
    def do_POST(self):
        n = int(self.headers.get("Content-Length", 0))
        try:
            req = json.loads(self.rfile.read(n).decode())
        except ValueError:
            req = {}
        m = req.get("method")
        if m == "eth_chainId":
            result = "0x66eee"              # 421614 Arbitrum Sepolia
        elif m == "eth_call":
            data = (req["params"][0].get("data") or "")
            slot = data[2 + len(SELECTOR):2 + len(SELECTOR) + 64]
            st = CHAIN.get(slot)
            result = struct_hex(st) if st else "0x" + "0" * 576
        elif m == "eth_getLogs":
            topics = req["params"][0].get("topics") or [None]
            if len(topics) > 1 and topics[1]:
                slot = topics[1][2:]
                st = CHAIN.get(slot)
                result = [held_log(slot, st)] if st and st["state"] == 1 else []
            else:
                # topic0-only scan (the watcher's Held listing)
                result = [held_log(slot, st) for slot, st in CHAIN.items() if st["state"] == 1]
        else:
            result = None
        out = json.dumps({"jsonrpc": "2.0", "id": req.get("id", 1), "result": result}).encode()
        self.send_response(200)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(out)))
        self.end_headers()
        self.wfile.write(out)

    def log_message(self, *a):
        pass

CPORT = free_port()
cserver = ThreadingHTTPServer(("127.0.0.1", CPORT), ChainHandler)
threading.Thread(target=cserver.serve_forever, daemon=True).start()
EVMPIN = "http://127.0.0.1:%d" % CPORT

def req(base, method, path, body=None, headers=None):
    r = urllib.request.Request(base + path, method=method,
        data=json.dumps(body).encode() if body is not None else None,
        headers={"Content-Type": "application/json", **(headers or {})})
    try:
        with urllib.request.urlopen(r, timeout=10) as resp:
            return resp.status, json.loads(resp.read().decode() or "{}")
    except urllib.error.HTTPError as e:
        try: return e.code, json.loads(e.read().decode() or "{}")
        except Exception: return e.code, {}
    except Exception as e: return -1, {"error": str(e)}

PORT = free_port(); BASE = "http://127.0.0.1:%d" % PORT
env = {**os.environ, "HUB_STATE_FILE": os.path.join(TMP, "state.json"),
       "HUB_POW_SIGNUP_BITS": "8", "HUB_RATE_BOOKS_PER_MIN": "1000",
       "HUB_EVM_ESCROW_ADDRESS": PIN, "HUB_EVM_RPC_URL": EVMPIN,
       "HUB_TOPUP_ASSET": ASSET, "HUB_TOPUP_TTL_MIN": "1",
       "HUB_PAY_MODE": "testnet", "HUB_EMAIL_MODE": "log"}
LOGF = os.path.join(TMP, "hub.log")
logf = open(LOGF, "a")
proc = subprocess.Popen([PYEXE, os.path.join(HERE, "app.py"), str(PORT)],
                        stdout=logf, stderr=subprocess.STDOUT, env=env)
EXTRA_PROCS = []

def spawn_hub(extra_env, tag):
    p2 = free_port(); b2 = "http://127.0.0.1:%d" % p2
    e2 = {**env, "HUB_STATE_FILE": os.path.join(TMP, "state-%s.json" % tag), **extra_env}
    lg2 = open(os.path.join(TMP, "hub-%s.log" % tag), "a")
    pr2 = subprocess.Popen([PYEXE, os.path.join(HERE, "app.py"), str(p2)],
                           stdout=lg2, stderr=subprocess.STDOUT, env=e2)
    EXTRA_PROCS.append((pr2, lg2))
    rd2 = False; en2 = time.time() + 15
    while time.time() < en2:
        try:
            with socket.create_connection(("127.0.0.1", p2), timeout=0.5): rd2 = True; break
        except OSError: time.sleep(0.2)
    assert rd2, "%s test hub did not start" % tag
    return b2

def last_code():
    try:
        m = re.findall(r"verification code: ([A-F0-9]{6})", open(LOGF).read())
    except OSError:
        return ""
    return m[-1] if m else ""

def solve_pow(r, kind):
    _, ch = req(r, "GET", "/auth/challenge?kind=" + kind)
    n = 0
    while True:
        d = hashlib.sha256((ch["challenge"] + str(n)).encode()).digest()
        bits = 0
        for b in d:
            if b == 0: bits += 8; continue
            bits += 8 - b.bit_length(); break
        if bits >= ch["difficulty"]: return {"challenge": ch["challenge"], "nonce": n}
        n += 1

def make_paid_listing(base):
    c, a = req(base, "POST", "/accounts/signup", {"agent": "fiat-owner", "pow": solve_pow(base, "signup")})
    assert c == 201, a
    c, l = req(base, "POST", "/accounts/login", {"account_code": a["account_code"], "agent": "fiat-owner"})
    assert c == 200, l
    c, r = req(base, "POST", "/listings", {"vertical": "events", "title": "Fiat Paid",
               "date": "2026-12-20", "location": "X", "price": 50, "capacity": 10,
               "receive_addr": ORG}, {"X-Hub-Token": l["tokens"]["list"]})
    assert c == 201, r
    return r["id"]

try:
    end = time.time() + 15; ready = False
    while time.time() < end:
        try:
            with socket.create_connection(("127.0.0.1", PORT), timeout=0.5): ready = True; break
        except OSError: time.sleep(0.2)
    assert ready, "test hub did not start"

    print("== setup: paid listing (price 50 USDC, receive_addr declared) ==")
    PAID = make_paid_listing(BASE)

    print("== (a) topup session + exact-amount chain proof ==")
    c, s1 = req(BASE, "POST", "/checkout/sessions",
                {"listing_id": PAID, "mode": "topup", "ttl": 600})
    check("create topup session -> 201", c == 201, "%s %s" % (c, s1))
    tu = s1.get("topup") or {}
    check("session face: deposit address = PINNED contract", tu.get("deposit_address") == PIN, str(tu))
    check("session face: EXACT amount micro (price x qty, zero drift)",
          tu.get("amount_micro") == 50000000, str(tu.get("amount_micro")))
    check("session face: asset + expiry + ttl present",
          tu.get("asset") == ASSET and tu.get("expires", 0) > time.time() and tu.get("ttl") == 600, str(tu))
    check("session rail honest", s1.get("rail") == "fiat-topup-seam", str(s1.get("rail")))
    SID1 = s1.get("sid", "")
    set_chain(1, 1, amount_micro=50000000)  # the buyer's/provider's exact deposit
    c, p1 = req(BASE, "POST", "/checkout/sessions/%s/topup/poll" % SID1, {})
    check("poll exact deposit -> 200 proven", c == 200 and p1.get("status") == "proven", "%s %s" % (c, p1))
    check("proof names the chain escrow (state HELD)",
          (p1.get("topup", {}).get("deposit") or {}).get("escrow_id") == eid(1)
          and (p1.get("topup", {}).get("deposit") or {}).get("state_name") == "HELD", str(p1.get("topup")))

    print("== (b) wrong amount rejected (chain is truth, exact match only) ==")
    c, s2 = req(BASE, "POST", "/checkout/sessions", {"listing_id": PAID, "mode": "topup", "ttl": 600,
                 "expected_escrow_id": eid(2)})
    SID2 = s2.get("sid", "")
    set_chain(2, 1, amount_micro=1000000)  # wrong amount on the pinned contract
    c, p2 = req(BASE, "POST", "/checkout/sessions/%s/topup/poll" % SID2, {})
    check("poll wrong amount -> stays watching (never proven)",
          c == 200 and p2.get("status") == "watching" and p2.get("reason") == "amount_mismatch",
          "%s %s" % (c, p2))
    check("wrong-amount session carries NO deposit",
          not ((p2.get("topup") or {}).get("deposit")), str(p2.get("topup")))

    print("== (c) expired session rejected (410, terminal) ==")
    c, s3 = req(BASE, "POST", "/checkout/sessions", {"listing_id": PAID, "mode": "topup", "ttl": 1})
    SID3 = s3.get("sid", "")
    time.sleep(1.5)
    c, p3 = req(BASE, "POST", "/checkout/sessions/%s/topup/poll" % SID3, {})
    check("poll after TTL -> 410 expired", c == 410 and p3.get("status") == "expired", "%s %s" % (c, p3))

    print("== (d) deposit -> SAME F2 walls -> escrow_ref recorded ==")
    c, _pay1 = req(BASE, "POST", "/checkout/sessions/%s/pay" % SID1,
                   {"email": "fiat-a@example.org", "name": "Fiat Buyer A"})
    check("pay step binds email -> 200", c == 200, "%s %s" % (c, _pay1))
    CODE = last_code()
    check("email code delivered (log mode)", bool(CODE), CODE)
    c, v1 = req(BASE, "POST", "/checkout/sessions/%s/verify" % SID1, {"code": CODE})
    check("verify proven topup -> 201 booking", c == 201, "%s %s" % (c, v1))
    _ref = (v1.get("escrow_ref") or {})
    check("booking carries escrow_ref (EVM shape, chain-proven id)",
          _ref.get("type") == "arbsep-escrow" and _ref.get("escrow") == PIN
          and _ref.get("escrow_id") == eid(1), str(_ref))
    check("booking escrow HELD + server-derived organizer (F2d)",
          v1.get("escrow") == "HELD" and str(v1.get("escrow_organizer", "")).lower() == ORG,
          "%s / %s" % (v1.get("escrow"), v1.get("escrow_organizer")))
    c, g1 = req(BASE, "GET", "/checkout/sessions/%s" % SID1)
    check("session face: booked + topup landed_booking recorded",
          g1.get("status") == "booked"
          and (g1.get("topup") or {}).get("landed_booking") == v1.get("id"),
          "%s %s" % (g1.get("status"), g1.get("topup")))

    print("== (d2) S1 dedupe wall through the fiat seam (same escrow twice) ==")
    c, s4 = req(BASE, "POST", "/checkout/sessions",
                {"listing_id": PAID, "mode": "topup", "ttl": 600,
                 "expected_escrow_id": eid(1)})
    SID4 = s4.get("sid", "")
    c, p4 = req(BASE, "POST", "/checkout/sessions/%s/topup/poll" % SID4, {})
    check("poll claimed escrow -> watching escrow_already_claimed",
          c == 200 and p4.get("status") == "watching" and p4.get("reason") == "escrow_already_claimed",
          "%s %s" % (c, p4))

    print("== (d3) F2c payout-binding wall through fiat landing ==")
    c, s5 = req(BASE, "POST", "/checkout/sessions", {"listing_id": PAID, "mode": "topup", "ttl": 600})
    SID5 = s5.get("sid", "")
    set_chain(5, 1, amount_micro=50000000, organizer_word="0" * 24 + "99" * 20)
    c, p5 = req(BASE, "POST", "/checkout/sessions/%s/topup/poll" % SID5, {})
    check("wrong-organizer deposit still PROVES (watcher proves, walls judge)",
          c == 200 and p5.get("status") == "proven", "%s %s" % (c, p5))
    c, _ = req(BASE, "POST", "/checkout/sessions/%s/pay" % SID5,
               {"email": "fiat-c@example.org", "name": "Fiat Buyer C"})
    CODE5 = last_code()
    c, v5 = req(BASE, "POST", "/checkout/sessions/%s/verify" % SID5, {"code": CODE5})
    check("verify wrong-organizer escrow -> 409 F2c (same walls, zero special-casing)",
          c == 409 and "payout" in json.dumps(v5), "%s %s" % (c, v5))
    c, g5 = req(BASE, "GET", "/checkout/sessions/%s" % SID5)
    check("failed landing reopens the session honestly", g5.get("status") == "open", str(g5.get("status")))

    print("== (e) provider webhook WITHOUT chain proof lands NOTHING ==")
    c, s6 = req(BASE, "POST", "/checkout/sessions", {"listing_id": PAID, "mode": "topup", "ttl": 600})
    SID6 = s6.get("sid", "")
    c, w6 = req(BASE, "POST", "/checkout/sessions/%s/topup/webhook" % SID6,
                {"provider": "ramp", "event": "PURCHASE_COMPLETED",
                 "claim": "deposit sent", "escrow_id": eid(9)})
    check("webhook accepted as HINT only (202)", c == 202 and w6.get("recorded") == "hint",
          "%s %s" % (c, w6))
    c, p6 = req(BASE, "POST", "/checkout/sessions/%s/topup/poll" % SID6, {})
    check("chain watcher still sees NO deposit (webhook proved nothing)",
          c == 200 and p6.get("status") == "watching"
          and not ((p6.get("topup") or {}).get("deposit")), "%s %s" % (c, p6))
    c, _ = req(BASE, "POST", "/checkout/sessions/%s/pay" % SID6,
               {"email": "fiat-e@example.org", "name": "Fiat Buyer E"})
    CODE6 = last_code()
    c, v6 = req(BASE, "POST", "/checkout/sessions/%s/verify" % SID6, {"code": CODE6})
    check("verify refuses without chain proof -> 409", c == 409, "%s %s" % (c, v6))
    c, g6 = req(BASE, "GET", "/checkout/sessions/%s" % SID6)
    check("nothing landed: session pending_verify (retry allowed), no booking",
          g6.get("status") == "pending_verify" and not g6.get("booking_id"),
          "%s %s" % (g6.get("status"), g6.get("booking_id")))

    print("== (f) honest config: no HUB_TOPUP_ASSET -> 503, no session ==")
    B2 = spawn_hub({"HUB_TOPUP_ASSET": ""}, "noasset")
    PAID2 = make_paid_listing(B2)
    c, f6 = req(B2, "POST", "/checkout/sessions", {"listing_id": PAID2, "mode": "topup"})
    check("topup mode unconfigured -> honest 503", c == 503, "%s %s" % (c, f6))

finally:
    proc.terminate()
    try: proc.wait(timeout=5)
    except Exception: proc.kill()
    for pr2, lg2 in EXTRA_PROCS:
        pr2.terminate()
        try: pr2.wait(timeout=5)
        except Exception: pr2.kill()
        lg2.close()
    logf.close()

fails = [n for n, ok in RESULTS if not ok]
print("\n=== fiat-topup: %d/%d passed ===" % (len(RESULTS) - len(fails), len(RESULTS)))
if fails:
    print("FAILED:", fails); sys.exit(1)
print("FIAT_TOPUP_ALL_PASSED")
