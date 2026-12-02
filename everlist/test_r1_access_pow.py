#!/usr/bin/env python3
"""R1 suite (EL-R1-20261201): flag-gated PoW on POST /access (HUB_ACCESS_POW, default OFF).
Two isolated hubs: flag ON (HUB_ACCESS_POW=1, 8-bit access PoW) and flag OFF baseline.
Laws pinned:
  - flag ON: no pow -> 403 (error names the pow gate); solved challenge -> 201;
    replayed challenge -> 403 (single-use); challenge kind=access served; note honest.
  - flag OFF: 201 without pow — byte-identical regression law (no gate, honest note).
  - chatlib flows obtain tokens on a flag-ON hub (book + list), zero EXTRA requests
    when OFF (exactly one POST; ON: exactly two — 403 then solved retry).
  - Tier-1 law: account holders (signup/login) are NEVER PoW-gated on /access —
    login works unchanged on the flag-ON hub and its tokens work.
  - OpenAPI contract reflects the gate (validated against the live flag-ON hub).
Run: venv/bin/python test_r1_access_pow.py
"""
import atexit
import json
import os
import socket
import subprocess
import sys
import tempfile
import time
import urllib.error
import urllib.request

HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, HERE)
import chatlib  # noqa: E402

RESULTS = []


def check(name, cond, detail=""):
    RESULTS.append((name, bool(cond)))
    print(("PASS" if cond else "FAIL"), name, detail)


def free_port():
    s = socket.socket()
    s.bind(("127.0.0.1", 0))
    p = s.getsockname()[1]
    s.close()
    return p


def wait_ready(port, timeout=15):
    end = time.time() + timeout
    while time.time() < end:
        try:
            with socket.create_connection(("127.0.0.1", port), timeout=0.5):
                return True
        except OSError:
            time.sleep(0.2)
    return False


_ACTIVE = []
atexit.register(lambda: [_kill(p) for p in _ACTIVE])


def _kill(p):
    if p:
        p.terminate()
        try:
            p.wait(timeout=5)
        except Exception:
            p.kill()


def spawn_hub(tag, extra_env):
    port = free_port()
    tmp = tempfile.mkdtemp(prefix=f"hub-r1-{tag}-")
    state = os.path.join(tmp, "state.json")
    logf = open(os.path.join(tmp, "hub.log"), "w")
    env = {**os.environ, "HUB_STATE_FILE": state, "PYTHONUNBUFFERED": "1", **extra_env}
    proc = subprocess.Popen([sys.executable, os.path.join(HERE, "app.py"), str(port)],
                            stdout=logf, stderr=subprocess.STDOUT, env=env)
    assert wait_ready(port), f"hub-{tag} did not come up"
    _ACTIVE.append(proc)
    return f"http://127.0.0.1:{port}", proc, logf


def req(method, path, body=None, headers=None):
    r = urllib.request.Request(BASE_ON + path, method=method,
                               data=json.dumps(body).encode() if body is not None else None,
                               headers={"Content-Type": "application/json", **(headers or {})})
    try:
        with urllib.request.urlopen(r, timeout=10) as resp:
            return resp.status, json.loads(resp.read().decode())
    except urllib.error.HTTPError as e:
        try:
            return e.code, json.loads(e.read().decode())
        except Exception:
            return e.code, {}


# ============ hub instances ============
# ON hub: 8-bit access PoW (fast solves); signup lowered equally for the login proof
BASE_ON, PROC_ON, LOGF_ON = spawn_hub("on", {"HUB_ACCESS_POW": "1",
                                             "HUB_POW_ACCESS_BITS": "8",
                                             "HUB_POW_SIGNUP_BITS": "8"})
BASE_OFF, PROC_OFF, LOGF_OFF = spawn_hub("off", {})  # regression baseline: flag unset

print("== section 1: flag ON — gate behaviour on POST /access ==")
st, r = req("POST", "/access", {"agent": "r1-probe", "acts": ["book"]})
check("no pow -> 403", st == 403, f"got {st} {r}")
check("403 error names the pow gate", "pow" in str(r.get("error", "")), str(r.get("error"))[:80])
check("403 hint points at kind=access",
      "kind=access" in str(r.get("hint", "")), str(r.get("hint", ""))[:80])

st, ch = req("GET", "/auth/challenge?kind=access")
check("challenge kind=access accepted", st == 200 and ch.get("challenge"), f"got {st}")
check("access difficulty = HUB_POW_ACCESS_BITS (8 here)", ch.get("difficulty") == 8, str(ch.get("difficulty")))

pw = chatlib._pow_solve(BASE_ON, "access")
check("solver returns a solution", bool(pw and pw.get("nonce") is not None))
st, ok = req("POST", "/access", {"agent": "r1-probe", "acts": ["book"], "pow": pw})
check("solved pow -> 201 + book token", st == 201 and ok.get("tokens", {}).get("book"), f"got {st}")
check("note honest under flag ON (gate stated)",
      "PoW-gated" in ok.get("note", "") or "PoW-gated" in str(ok.get("note", "")),
      str(ok.get("note", ""))[:100])

st, r2 = req("POST", "/access", {"agent": "r1-probe2", "acts": ["book"], "pow": pw})
check("replayed challenge -> 403 (single-use)", st == 403, f"got {st} {r2}")
check("replay error says already used", "already used" in str(r2.get("error", "")), str(r2.get("error", ""))[:60])

st, bad = req("POST", "/access", {"agent": "r1-probe3", "acts": ["book"],
                                  "pow": {"challenge": "deadbeef", "nonce": 1}})
check("forged challenge -> 403", st == 403, f"got {st}")

st, lst = req("POST", "/access", {"agent": "r1-probe", "acts": ["list"]})
check("list act also gated (no pow -> 403)", st == 403, f"got {st}")

# minted token actually authorizes (proof it is a real capability, not a stub)
st, bk = req("GET", "/bookings", headers={"X-Hub-Token": ok["tokens"]["book"]})
check("minted book token authorizes GET /bookings", st == 200, f"got {st}")

print("== section 2: Tier-1 law — account holders never gated ==")
st, a = req("POST", "/accounts/signup", {"agent": "r1-acct", "pow": chatlib._pow_solve(BASE_ON, "signup")})
check("signup 201 on flag-ON hub (its own PoW, unchanged)", st == 201, f"got {st}")
st, l = req("POST", "/accounts/login", {"account_code": a.get("account_code", ""), "agent": "r1-acct"})
check("account login 200 with NO /access pow (Tier-1 law)",
      st == 200 and l.get("tokens", {}).get("book"), f"got {st}")
st, abk = req("GET", "/bookings", headers={"X-Hub-Token": l.get("tokens", {}).get("book", "")})
check("account book token works on flag-ON hub", st == 200, f"got {st}")

print("== section 3: chatlib _access paths (hub-side client) ==")
calls = []
_orig_post = chatlib._hub_post


def _counting_post(hub_url, path, payload, token=None):
    if path == "/access":
        calls.append((path, dict(payload)))
    return _orig_post(hub_url, path, payload, token=token)


chatlib._hub_post = _counting_post
try:
    # flag ON: helper transparently solves and retries; flow still obtains a token
    reply_on = chatlib.handle_text(BASE_ON, "my-bookings", "r1-chat-on")
    n_on = len([c for c in calls if c[0] == "/access"])
    check("chatlib flow succeeds on flag-ON hub (token minted)",
          "no bookings yet" in reply_on.lower(), reply_on[:80])
    check("flag ON: exactly 2 /access POSTs (403 + solved retry)", n_on == 2, f"got {n_on}")
    calls.clear()

    # flag OFF: zero extra requests — exactly one POST, no challenge fetch
    reply_off = chatlib.handle_text(BASE_OFF, "my-bookings", "r1-chat-off")
    n_off = len([c for c in calls if c[0] == "/access"])
    check("chatlib flow succeeds on flag-OFF hub",
          "no bookings yet" in reply_off.lower(), reply_off[:80])
    check("flag OFF: exactly 1 /access POST (byte-identical law)", n_off == 1, f"got {n_off}")

    # direct helper check, flag ON: book act
    calls.clear()
    code, acc = chatlib._access(BASE_ON, {"agent": "r1-direct-book", "acts": ["book"]})
    check("_access helper: book token on flag-ON hub", code == 201 and acc.get("tokens", {}).get("book"), f"got {code}")
    code2, acc2 = chatlib._access(BASE_ON, {"agent": "r1-direct-list", "acts": ["list"]})
    check("_access helper: list token on flag-ON hub", code2 == 201 and acc2.get("tokens", {}).get("list"), f"got {code2}")
finally:
    chatlib._hub_post = _orig_post

print("== section 4: flag OFF regression law (default = today's behaviour) ==")

def req_off(method, path, body=None, headers=None):
    r = urllib.request.Request(BASE_OFF + path, method=method,
                               data=json.dumps(body).encode() if body is not None else None,
                               headers={"Content-Type": "application/json", **(headers or {})})
    try:
        with urllib.request.urlopen(r, timeout=10) as resp:
            return resp.status, json.loads(resp.read().decode())
    except urllib.error.HTTPError as e:
        try:
            return e.code, json.loads(e.read().decode())
        except Exception:
            return e.code, {}

st, body = req_off("POST", "/access", {"agent": "r1-off", "acts": ["book"]})
check("flag OFF: 201 without pow", st == 201 and body.get("tokens", {}).get("book"), f"got {st}")
check("flag OFF: note honest (open bootstrap stated)",
      "open bootstrap" in body.get("note", ""), str(body.get("note", ""))[:100])
_st, _offspec = req_off("GET", "/openapi.json")
_desc = _offspec.get("paths", {}).get("/access", {}).get("post", {}).get("description", "")
check("OpenAPI (flag OFF live) documents the flag", "HUB_ACCESS_POW" in _desc, _desc[:90])

print("== section 5: OpenAPI contract on flag-ON hub ==")
st, spec = req("GET", "/openapi.json")
check("openapi.json served", st == 200)
op = spec.get("paths", {}).get("/access", {}).get("post", {})
desc = op.get("description", "")
check("OpenAPI /access mentions HUB_ACCESS_POW", "HUB_ACCESS_POW" in desc, desc[:90])
check("OpenAPI /access documents pow field", "pow" in desc and "challenge" in desc, desc[:120])
check("OpenAPI /access documents 403", "403" in desc, desc[:120])
chal = spec.get("paths", {}).get("/auth/challenge", {}).get("get", {})
check("OpenAPI /auth/challenge lists kind=access",
      "kind=access" in chal.get("description", ""), chal.get("description", "")[:90])

# ============ cleanup + verdict ============
_kill(PROC_ON)
_kill(PROC_OFF)
_ACTIVE.clear()
LOGF_ON.close()
LOGF_OFF.close()

fails = [n for n, ok2 in RESULTS if not ok2]
print(f"\n=== r1-access-pow: {len(RESULTS) - len(fails)}/{len(RESULTS)} passed ===")
if fails:
    print("FAILED:", fails)
sys.exit(1 if fails else 0)
