"""Chat intent layer for the EverList Booking chat agent (B3b/B3c).

Deterministic, LLM-free intent mapping: chat text -> hub query -> reply text.
Kept separate from wrapper.py so it is unit-tested without starting an Agent.

Supported intents:
  search/find/listings [query] -> GET /search?q=...
  list Title | cat | date | price | loc | cap -> POST /listings (one-prompt listing, B3c)
  book <id> <name>             -> books FREE listings for logged-in accounts; guidance otherwise
  fee/commission               -> manifest declared-fee transparency info
  help/hello                   -> capability summary
  anything else                -> LLM router: a search, or a clean EverList-only
                                 boundary; fail-open keeps deterministic keyword search
"""

import hashlib
import json
import os
import re
import sys
import time
import unicodedata
import urllib.error
import urllib.parse

import chatlog
import storage
import urllib.request
import sys
from datetime import datetime as _dt, timedelta as _td

from cryptography.hazmat.primitives import serialization as _ser
from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey as _EdPriv

# B3c: per-sender anti-spam cap for chat-created listings (in-memory, pilot-grade)
_LIST_CAP = 3
_list_counts: dict[str, int] = {}


def _hub_get(hub_url: str, path: str, token: str | None = None) -> dict:
    req = urllib.request.Request(hub_url.rstrip("/") + path)
    if token:
        req.add_header("X-Hub-Token", token)
    with urllib.request.urlopen(req, timeout=10) as r:
        return json.loads(r.read().decode())


def _hub_post(hub_url: str, path: str, payload: dict, token: str | None = None) -> tuple[int, dict]:
    body = json.dumps(payload).encode()
    req = urllib.request.Request(
        hub_url.rstrip("/") + path, data=body, method="POST",
        headers={"Content-Type": "application/json"},
    )
    if token:
        req.add_header("X-Hub-Token", token)
    try:
        with urllib.request.urlopen(req, timeout=10) as r:
            return r.status, json.loads(r.read().decode())
    except urllib.error.HTTPError as e:
        # server said no (validation/auth): surface the real reason, never 'unreachable'
        try:
            return e.code, json.loads(e.read().decode())
        except Exception:
            return e.code, {"error": f"hub rejected the request (HTTP {e.code})"}



def _access(hub_url: str, payload: dict) -> tuple[int, dict]:
    """R1 (2026-12-01): POST /access with transparent PoW handling.
    Flag OFF (hub default): single POST, byte-identical to the old inline
    _hub_post calls, zero extra requests. Flag ON: a 403 whose error names
    the pow gate triggers ONE fetch+solve (_pow_solve "access") and ONE
    retry with pow attached. Returns the final (status, body) tuple exactly
    like _hub_post."""
    code, body = _hub_post(hub_url, "/access", payload)
    if code != 403 or "pow" not in str(body.get("error", "")):
        return code, body
    pow_ = _pow_solve(hub_url, "access")
    if not pow_:
        return code, body  # challenge endpoint unreachable: surface the real 403
    retry = dict(payload)
    retry["pow"] = pow_
    return _hub_post(hub_url, "/access", retry)

def _hub_get_claim(hub_url: str, path: str, claim: str):
    """P2: GET with a private-deal claim code (X-Claim-Code header)."""
    req = urllib.request.Request(hub_url.rstrip("/") + path,
                                 headers={"X-Claim-Code": claim})
    try:
        with urllib.request.urlopen(req, timeout=10) as r:
            return json.loads(r.read().decode())
    except urllib.error.HTTPError as e:
        try:
            body = json.loads(e.read().decode())
        except Exception:
            body = {}
        body["_status"] = e.code
        return body


def _hub_delete(hub_url: str, path: str, payload: dict, token: str | None = None) -> tuple[int, dict]:
    """H7: DELETE with body (token-authed), surfacing real rejection reasons."""
    body = json.dumps(payload).encode()
    req = urllib.request.Request(
        hub_url.rstrip("/") + path, data=body, method="DELETE",
        headers={"Content-Type": "application/json"},
    )
    if token:
        req.add_header("X-Hub-Token", token)
    try:
        with urllib.request.urlopen(req, timeout=10) as r:
            return r.status, json.loads(r.read().decode())
    except urllib.error.HTTPError as e:
        try:
            return e.code, json.loads(e.read().decode())
        except Exception:
            return e.code, {"error": f"hub rejected the request (HTTP {e.code})"}


def _show_listing(hub_url: str, arg: str, sender: str = "") -> str:
    """H9: full listing detail via GET /listings/{id} (404 unknown, 410 archived)."""
    lid = (arg or "").strip()
    if not lid or " " in lid or "/" in lid:
        return ("Which one would you like to see? Try 'show 2' after a search, "
                "or 'my-bookings' to see your bookings. 🙂")
    # Owner visibility (P2): a logged-in owner may view their own private deal.
    # The hub 404s everyone else identically (no existence oracle).
    _tok = ((_session(sender) or {}).get("tokens", {}) or {}).get("list") if sender else None
    try:
        l = _hub_get(hub_url, f"/listings/{lid}", token=_tok)
    except urllib.error.HTTPError as e:
        if e.code == 404:
            return f"No listing '{lid}'. Try 'search' to browse, or check the id."
        if e.code == 410:
            return f"Listing '{lid}' is archived — its owner hid it."
        return f"Could not fetch listing (HTTP {e.code})."
    except Exception:
        return "Sorry - the EverList hub is unreachable right now. Try again shortly."
    return _fmt_listing(l)


# --- vouch ping (owner lever 2026-09-30): when someone hits the vouch gate,
# the operator finds out in minutes instead of never. Owner call 2026-09-30:
# NO Telegram — alerts ride the existing SMTP email channel (same creds as
# ops/external-watchdog.sh: SMTP_* + MAIL_TO env). Best-effort, fire-and-
# forget, rate-limited per sender (one ping / 10 min). Never blocks.
_VOUCH_PING_TS: dict = {}


def _vouch_ping(sender: str, title: str) -> None:
    try:
        now = time.time()
        last = _VOUCH_PING_TS.get(sender, 0)
        if now - last < 600:
            return
        _VOUCH_PING_TS[sender] = now
        host = os.environ.get("SMTP_HOST", "")
        to = os.environ.get("MAIL_TO", "")
        if not host or not to:
            return
        import smtplib
        from email.message import EmailMessage
        msg = EmailMessage()
        msg["Subject"] = "[EverList] Vouch needed - someone is waiting to book"
        msg["From"] = os.environ.get("MAIL_FROM", os.environ.get("SMTP_USER", "everlist@localhost"))
        msg["To"] = to
        msg.set_content(
            f"User '{sender[:60]}' hit the vouch gate while booking "
            f"'{title[:80]}' at {time.strftime('%Y-%m-%d %H:%M UTC', time.gmtime())}.\n\n"
            "Email verification (pilot). Vouch via: POST /accounts/vouch\n"
            "(admin token) - see docs/ops/runbook.md.")
        port = int(os.environ.get("SMTP_PORT", "587"))
        with smtplib.SMTP(host, port, timeout=15) as s:
            s.starttls()
            s.login(os.environ.get("SMTP_USER", ""), os.environ.get("SMTP_PASS", ""))
            s.send_message(msg)
    except Exception:
        pass  # best-effort; the chat reply never depends on it


def _transfer_cmd(hub_url: str, sender: str, arg: str) -> str:
    """Transfers (owner-approved 2026-09-30): re-assign a booking to a new
    attendee name. Usage: transfer <booking-id> <name>. Auth = the cancel
    token stashed in this chat session at booking time (or from the latest
    transfer). The hub rotates the booking secret + cancel token; both are
    re-stashed here and the new secret is shown ONCE, like signup."""
    parts = arg.strip().split(None, 1)
    if len(parts) < 2 or not parts[1].strip():
        return ("To transfer a booking: transfer <booking-id> <their-name>\n"
                "e.g. transfer bk-1a2b3c4d5e6f Anna. Your bookings: 'my-bookings'.")
    bid, new_name = parts[0].strip(), parts[1].strip()[:80]
    if not bid.startswith("bk-"):
        return ("That doesn't look like a booking id (they start with 'bk-'). "
                "Find yours with 'my-bookings', then: transfer <booking-id> <their-name>.")
    s = _session(sender)
    tok = None
    if s is not None:
        tok = (s.get("cancel_tokens") or {}).get(bid)
    if not tok:
        return ("I can only transfer bookings made in this chat — the transfer key "
                "stays right here. If you booked on another device, that chat holds "
                "it — or just book afresh: 'book <listing> <name>'.")
    code, res = _hub_post(hub_url, f"/book/{bid}/transfer", {"name": new_name}, token=tok)
    if code is None:
        return "Sorry - the EverList hub is unreachable right now. Try again shortly."
    if code != 200:
        err = str(res.get("error", ""))
        if "superseded" in err or "replayed" in err:
            return ("That key was already used - each transfer hands out a fresh one, "
                    "and it lives in the chat where the last change happened.")
        if "settlement" in err or "escrow is" in err:
            return ("Too late to transfer - that booking is already settled. The "
                    "organizer can still help: the contact option is on the listing page.")
        return f"Transfer didn't go through: {err or ('HTTP ' + str(code))}"
    try:
        _s = _SESSIONS.get(sender)
        if _s is not None:
            _s.setdefault("cancel_tokens", {})[bid] = res.get("cancel_token")
    except Exception:
        pass
    return (f"✅ Transferred! '{res.get('transferred_to')}' now holds booking {bid}.\n"
            "\n"
            "🔑 NEW BOOKING SECRET - shown once, only here. The old secret stopped "
            "working the moment we transferred. Copy it NOW and send it to them:\n"
            f"[[secret:booking:{_secret_put(sender, 'booking', res.get('booking_secret'))}]]\n"
            "\n"
            "💳 Everything else stays exactly as it was - payment protection, refund "
            "window, the event itself. They can cancel via their Bookings tab like "
            "any booking.")


def _cancel_booking(hub_url: str, sender: str, arg: str) -> str:
    """Chat-level booking cancellation (owner full-flow battery 2026-10-18):
    the hub owns the refund-window law (/book/<id>/cancel, cancel-token auth,
    REFUNDED only when the hub really executes the refund) - the chat is a
    thin, honest client: in-window cancels refund, closed windows refuse."""
    bid = (arg or "").strip()
    if not bid or " " in bid or "/" in bid or not bid.startswith("bk-"):
        return ("To cancel a booking: cancel <booking-id>\n"
                "e.g. cancel bk-1a2b3c4d5e6f. Yours: 'my-bookings'. Inside the "
                "listing's refund window your money goes straight back to you.")
    s = _session(sender)
    tok = (s or {}).get("cancel_tokens", {}).get(bid) if s else None
    if not tok:
        return ("I can only cancel bookings made in this chat — the cancel key "
                "stays right here for safety. Your booking ids: 'my-bookings'.")
    code, res = _hub_post(hub_url, f"/book/{bid}/cancel", {}, token=tok)
    if code is None:
        return "Sorry - the EverList hub is unreachable right now. Try again shortly."
    if code == 409:
        err = str(res.get("error", ""))
        if "refund window" in err.lower():
            return ("⏳ The refund window for this booking has closed — the escrow "
                    "released to the organizer, so there is nothing left to refund. "
                    "That is the protection working exactly as agreed.")
        return f"❌ {err or 'this booking can no longer be cancelled'}"
    if code != 200:
        return f"❌ {res.get('error', 'could not cancel this booking')}"
    try:
        (s or {}).get("cancel_tokens", {}).pop(bid, None)
    except Exception:
        pass
    return (f"✅ Cancelled — booking {bid}. You're free to rebook anytime.\n"
            + _escrow_journey(res.get("escrow", ""), res.get("amount")))


def _dispute_booking(hub_url: str, sender: str, arg: str) -> str:
    """W3.1: chat-level dispute. Either party can freeze a HELD booking for
    arbitration - no money moves while DISPUTED; the arbiter (or the
    arbiter timeout) decides. The hub owns the law; this is a thin client."""
    bid = (arg or "").strip()
    if not bid or " " in bid or "/" in bid or not bid.startswith("bk-"):
        return ("To open a dispute: dispute <booking-id>\n"
                "e.g. dispute bk-1a2b3c4d5e6f. Yours: 'my-bookings'. The money "
                "freezes - no release, no refund - until the arbiter decides.")
    s = _session(sender)
    tok = (s or {}).get("cancel_tokens", {}).get(bid) if s else None
    if not tok:
        tok = (s or {}).get("tokens", {}).get("book") or (s or {}).get("tokens", {}).get("list")
    if not tok:
        try:
            acc = _access(hub_url, {"agent": sender, "acts": ["book"]})
            tok = acc[1].get("tokens", {}).get("book")
        except Exception:
            pass
    if not tok:
        return ("I can only dispute bookings made in this chat (or while logged "
                "in) - the dispute key stays with the booking owner. If you "
                "booked on another device, that chat holds it.\n"
                "A dispute freezes the money - neither side can release or "
                "refund until it is resolved.")
    code, res = _hub_post(hub_url, "/book/" + bid + "/dispute", {}, token=tok)
    if code == 200:
        return ("\u26a0 Dispute opened - booking " + bid + " is now DISPUTED.\n"
                "The money is frozen: no release and no refund while disputed.\n"
                "An arbiter will decide the outcome. If the arbiter goes "
                "silent, the timeout hatch returns the buyer funds "
                "automatically - nobody can lock them forever.")
    if code == 409:
        return "\u274c " + str(res.get("error", "this booking cannot be disputed"))
    if code == 404:
        return "No booking '" + bid + "' found."
    return "\u274c " + str(res.get("error", "could not open the dispute"))

def _earnings_cmd(hub_url: str, sender: str, arg: str) -> str:
    # W3.4: organizer earnings view + revenue-floor proof (pass/fail only).
    s = _session(sender)
    tok = (s or {}).get('tokens', {}).get('list') if s else None
    if not tok:
        out = [
            "Earnings is for organizers - log in first (login) or create a",
            "listing from this chat (list ...). Once paid bookings settle",
            "you see your totals here, and you can prove a revenue floor",
            "to a bank without revealing them: prove earnings >= 100.",
        ]
        return chr(10).join(out)
    a = (arg or '').strip()
    floor = ''
    if a.startswith('earnings'):
        rest = a[len('earnings'):].strip()
        if rest.startswith('>='):
            floor = rest[len('>='):].strip()
    if floor:
        try:
            fv = float(floor)
        except ValueError:
            return "Floor must be a number, e.g. prove earnings >= 100."
        if fv <= 0:
            return "Floor must be greater than zero."
        try:
            code, res = _hub_post(hub_url, '/organizer/earnings-proof',
                                  {'min_volume': fv, 'min_settlements': 1}, token=tok)
        except Exception:
            return "The hub is unreachable right now - try again shortly."
        if code == 200 and res.get('met'):
            out = [
                "PROVEN: your settled earnings meet the floor (>= " + floor + ").",
                "That is all anyone learns - your actual totals stay private",
                "(same honesty as the on-chain proveEarningsFloor circuit:",
                "pass/fail only).",
            ]
            return chr(10).join(out)
        if code == 200:
            out = [
                "Not met: your settled earnings do not reach " + floor + " yet.",
                "Nobody learns your actual totals - pass/fail only.",
            ]
            return chr(10).join(out)
        return chr(0x274C) + ' ' + str(res.get('error', 'proof failed'))
    try:
        res = _hub_get(hub_url, '/organizer/earnings', token=tok)
    except Exception:
        return "The hub is unreachable right now - try again shortly."
    cnt = res.get('settledCount', 0)
    vol = res.get('totalVolume', 0)
    plu = '' if cnt == 1 else 's'
    out = [
        'Your settled earnings: ' + str(cnt) + ' payout' + plu + ', ' + str(vol)
        + " total (private - only you see this).",
        "Prove a revenue floor to a bank without revealing totals:",
        "prove earnings >= 100",
    ]
    return chr(10).join(out)

def _payouts_cmd(hub_url: str, sender: str, arg: str) -> str:
    # W3.3 usage: organizer batch settle - release ALL your settleable
    # bookings in one call (the hub pilot surface of batchRelease2; per-
    # booking walls all applied server-side: chain gate, disputes untouched).
    s = _session(sender)
    tok = (s or {}).get('tokens', {}).get('list') if s else None
    if not tok:
        out = [
            "Payouts is for organizers - log in first (login) or create a",
            "listing from this chat (list ...). 'payouts' then settles every",
            "held booking of yours in one go (one batch, per-booking walls:",
            "disputed money is never touched).",
        ]
        return chr(10).join(out)
    try:
        code, res = _hub_post(hub_url, '/organizer/batch-settle', {}, token=tok)
    except Exception:
        return "The hub is unreachable right now - try again shortly."
    if code == 401 or code == 403:
        return chr(0x274C) + ' ' + str(res.get('error', 'batch settle needs your organizer login'))
    if code != 200:
        return chr(0x274C) + ' ' + str(res.get('error', 'batch settle failed'))
    n = int(res.get('settled', 0))
    tot = res.get('total_payout', 0)
    if n == 0:
        return "Nothing to settle right now - no held bookings on your listings (disputed bookings stay frozen until resolved)."
    lines = ['Batch settled: ' + str(n) + ' booking' + ('' if n == 1 else 's') + ' released, ' + str(tot) + ' total to you.']
    for r in (res.get('results') or [])[:12]:
        if r.get('ok'):
            lines.append('- ' + str(r.get('id')) + ': released (' + str(r.get('owner_received', 0)) + ' to you)')
        else:
            lines.append('- ' + str(r.get('id')) + ': skipped - ' + str(r.get('error', 'wall refused')))
    more = len(res.get('results') or []) - 12
    if more > 0:
        lines.append('(+' + str(more) + ' more in the API response)')
    lines.append('Each release passed its own on-chain wall (chain gate; disputed bookings untouched).')
    return chr(10).join(lines)

def _ticket_cmd(hub_url: str, sender: str, arg: str) -> str:
    """T5: buyer ticket command, Principle-20 simple. 'ticket bk-x' re-shows
    the QR link, 'ticket bk-x name Max Doe' sets the door name, 'ticket bk-x
    private' hides it. Tokens ride the server-side session stash."""
    arg = (arg or "").strip()
    if not arg or not arg.startswith("bk-"):
        return ("Your ticket came with your booking confirmation - the QR link. "
                "You can say: ticket bk-abc123 (show it again), "
                "ticket bk-abc123 name Max Doe (the door sees your name), or "
                "ticket bk-abc123 private (the door sees no name).")
    parts = arg.split()
    bid = parts[0]
    if not re.fullmatch(r"bk-[0-9a-f]{24}", bid):
        return "That doesn't look like a booking id - they look like bk-abc123... (lowercase hex)."
    s = _session(sender)
    tok = ((s or {}).get("ticket_tokens") or {}).get(bid)
    sub = parts[1].lower() if len(parts) > 1 else ""
    if sub == "name":
        name = " ".join(parts[2:]).strip()[:60]
        if not tok:
            return ("I don't hold that ticket's key in this chat - open your ticket "
                    "link from the booking confirmation; the name form is on the page.")
        st, res = _hub_post(hub_url, "/ticket/%s/name" % tok,
                            {"display_name": name, "display_choice": "full"})
        if st == 200:
            return ("Done - the door will see \"" + str(res.get("guest") or name) + "\". "
                    "Say 'ticket " + bid + " private' anytime to hide it again.")
        return "Could not save the name right now - please try again shortly."
    if sub == "private":
        if not tok:
            return ("I don't hold that ticket's key in this chat - open your ticket "
                    "link from the booking confirmation; the privacy switch is on the page.")
        st, res = _hub_post(hub_url, "/ticket/%s/name" % tok,
                            {"display_name": "", "display_choice": "guest"})
        if st == 200:
            return ("Done - the door sees only \"" + str(res.get("guest") or "Guest")
                    + "\", no name. 'ticket " + bid + " name Max Doe' brings the name back.")
        return "Could not update the ticket right now - please try again shortly."
    if sub in ("", "show", "link"):
        if tok:
            _pub = os.environ.get("EVERLIST_PUBLIC_URL", "https://everlist.network").rstrip("/")
            _ref = _secret_put(sender, "ticket", _pub + "/t/" + tok)
            return "Your ticket: [[secret:ticket:" + _ref + "]] - show the QR at the door."
        return ("That booking has no ticket in this chat (tickets exist for events with "
                "capacity). Its link lives in your booking confirmation and your Bookings view.")
    return ("Say 'ticket bk-abc123' to see your ticket, 'ticket bk-abc123 name Max Doe' "
            "or 'ticket bk-abc123 private' to choose what the door sees.")


def _booking_status(hub_url: str, sender: str, arg: str) -> str:
    """H10: poll one booking's status. Logged-in: session token. Anonymous:
    re-mint /access for this chat's own agent address (deterministic principal
    — the same identity that made the booking). No existence oracle: unknown
    or not-yours are the same answer."""
    bid = (arg or "").strip()
    if not bid or " " in bid or "/" in bid:
        return ("Sure — which booking? Send its id like this: "
                "booking bk-abc123. Yours are in 'my-bookings'.")
    s = _session(sender)
    token = (s or {}).get("tokens", {}).get("book") or (s or {}).get("tokens", {}).get("list")
    note = ""
    if not token:
        # anonymous chat: this chat's agent address IS its principal — re-mint
        try:
            acc = _access(hub_url, {"agent": sender, "acts": ["book"]})
            token = acc[1].get("tokens", {}).get("book")
            note = "(acting as this chat's agent identity) "
        except Exception:
            return "Sorry - the EverList hub is unreachable right now. Try again shortly."
    try:
        b = _hub_get(hub_url, f"/bookings/{bid}", token=token)
    except urllib.error.HTTPError as e:
        if e.code == 404:
            return (f"No booking '{bid}' is visible to you — it either doesn't exist "
                    "or you are not its buyer/owner.")
        return f"Could not fetch booking (HTTP {e.code})."
    except Exception:
        return "Sorry - the EverList hub is unreachable right now. Try again shortly."
    qty = b.get("quantity", 1)
    qty_s = f" x{qty}" if qty > 1 else ""
    tk = b.get("ticket") or {}
    tk_line = ""
    if tk.get("ticket_url"):
        _tref = _secret_put(sender, "ticket", tk["ticket_url"])
        tk_line = ("\n🎟 Your ticket: [[secret:ticket:" + _tref + "]]"
                   + (" (already used)" if tk.get("redeemed") else ""))
    ref = b.get("escrow_ref") or {}
    chain_line = ""
    if ref.get("contract") and ref.get("escrow_id") is not None:
        # DL-3 adoption + owner rule (Principle 20): chat speaks HUMAN-simple.
        # No endpoints, no jargon — agents get full technical detail via the
        # manifest verification block, OpenAPI and escrow_guide on the API.
        pub = os.environ.get("EVERLIST_PUBLIC_URL", "https://everlist.network").rstrip("/")
        chain_line = (f"\n🔗 Your money is held safely — and you can check that "
                      f"yourself anytime, no wallet needed: "
                      f"{pub}/verify?contract={ref['contract']}&escrow={ref['escrow_id']}")
    return (f"📋 Booking {b['id']}{note}\n"
            f"Listing: {b.get('listing_id')} | Status: {b.get('escrow', '?')} | "
            f"Amount: {b.get('amount', '?')} USD (fee {b.get('hub_fee', 0)}, payout {b.get('owner_payout', 0)}){qty_s}\n"
            + _escrow_journey(b.get("escrow", "HELD"), b.get("amount")) + chain_line + tk_line + "\n"
            "Private details (name etc.) stay secret-gated: 'book {bid}' shows how they're retrieved.".format(bid=b["id"]))


# C9d: the one true sheet - owner-picked grammar after 15 rounds of the sheet
# lab: ֎ mark - ⌂ place - ◷ time - $ real currency - ♟ person
# (always last, spaced) - math-bold names & dates (real weight in every chat).
# The knot frame ships in the brain (C9e) - webchat CSS pins monospace so it
# locks perfectly; foreign chats may drift slightly - accepted trade. Monochrome text symbols only
# (U+FE0E pinned where emoji-prone) - no generic color emoji, ever.
_G_MARK = "☰L"      # eternity sign - the brand mark
_G_PLACE = "⌂"     # house = place
_G_TIME = "◷"      # clock face = time
_G_PERSON = "♟"    # pawn = a human wanted; closes every row
_G_ESCROW = "⚖"    # seal = escrow-protected

# ---- Secret placeholders (A0-style, spec 2026-10-18) -----------------------
_SECRET_STASH: dict = {}          # sender -> {ref: {kind, value, ts}}
_SECRET_TTL = 900.0
_SECRET_CAP = 20
_SECRET_MARKER_RX = re.compile(r"\[\[secret:([a-z]+):([0-9a-f]{24})\]\]")


def _secret_put(sender: str, kind: str, value: str) -> str:
    """Stash one secret for this sender; returns the opaque ref."""
    import secrets as _secrets
    ref = _secrets.token_hex(12)
    bucket = _SECRET_STASH.setdefault(sender, {})
    now = time.time()
    for k in [k for k, v in bucket.items() if now - v.get("ts", 0) > _SECRET_TTL]:
        bucket.pop(k, None)
    if len(bucket) >= _SECRET_CAP:
        bucket.pop(next(iter(bucket)))
    bucket[ref] = {"kind": kind, "value": str(value or ""), "ts": now}
    return ref


def secret_take(sender: str, ref: str):
    e = (_SECRET_STASH.get(sender) or {}).pop(ref, None)
    if not e or time.time() - e.get("ts", 0) > _SECRET_TTL:
        return None
    return e.get("kind"), e.get("value")


def secrets_inline(reply: str, sender: str) -> str:
    """Agent/A2A/CLI path: replace markers with raw values from the stash."""
    def _sub(m):
        e = (_SECRET_STASH.get(sender) or {}).pop(m.group(2), None)
        if not e or time.time() - e.get("ts", 0) > _SECRET_TTL:
            return "[secret unavailable]"
        return str(e.get("value") or "")
    return _SECRET_MARKER_RX.sub(_sub, reply)


def _escrow_journey(esc_state: str, amount) -> str:
    """W2 item 12, voice pass 2026-10-18: the escrow journey as warm honest
    sentences (owner: friendly, not robotic). Real states only — WAIVED/DIRECT
    honestly show 'nothing to pay' instead of a fake timeline."""
    if str(esc_state) in ("WAIVED", "DIRECT") or not float(amount or 0) > 0:
        return "⚖ Nothing to pay — honestly."
    if esc_state == "REFUNDED":
        return "⚖ Escrow refunded — your money is back with you in full."
    if esc_state == "RELEASED":
        return "⚖ Payment released to the organizer — all settled!"
    if esc_state == "HELD":
        return ("⚖ Your money is held safely in escrow — the organizer "
                "can't touch it until the event has ended.")
    # unknown state: show it honestly, no invented steps
    return "⚖ Payment status: %s — see your Bookings tab for what you can do." % esc_state


_G_INSTANT = "⇢"   # instant settlement
_G_QUOTE = "»"     # description
_G_LINK = "➜"      # external link
_G_OK = "✔"
_TAGLINE = "☰L everlist — dates worth circling"  # C10 sign-off        # verified gate
_CUR = {"USD": "$"}    # real currency symbols (hub amounts are USD)

_BOLD = {}
for _i, _c in enumerate("abcdefghijklmnopqrstuvwxyz"):
    _BOLD[_c.upper()] = chr(0x1D5D4 + _i)   # sans-bold capitals
    _BOLD[_c] = chr(0x1D5EE + _i)           # sans-bold small
for _i, _c in enumerate("0123456789"):
    _BOLD[_c] = chr(0x1D7EC + _i)           # sans-bold digits


def _mb(t) -> str:
    """C10 2026-11-14: identity - math-bold retired (misaligned proportional
    chats, mangled by screen readers). Kept as a styling hook."""
    return str(t)


# C9e: the knot frame ships IN THE BRAIN - the sheet is one framed document
# (owner verdict: "where is the lines?"). Webchat adds monospace CSS so it
# locks perfectly at home; foreign chats may drift slightly - accepted trade.
_FW = 56  # inner text width in monospace cells


def _fit(t) -> str:
    t = str(t)
    return t if len(t) <= _FW - 1 else t[:_FW - 2] + "\u2026"


def _row(t) -> str:
    return " " + _fit(t)


def _frame(header, blocks):
    """C10 flat sheet (owner redesign 2026-11-14): no rules, no rails - blank
    lines only, reads clean in every proportional chat. Brand-headed replies
    carry the tagline footer."""
    out = []
    if header is not None:
        out.append(str(header))
    for blk in blocks:
        if out:
            out.append("")
        out.extend(str(x) for x in blk)
    if header is not None and "☰L" in str(header):
        out.append("")
        out.append(_TAGLINE)
    return "\n".join(out)

# C9c: result-list display limits
_INLINE_LIMIT = 6   # <= this many results: full cards straight away
_HARD_CAP = 12      # never flood the chat with more full cards at once
_INDEX_CAP = 20     # index lines shown before pointing at refinement
_PREVIEW_CARDS = 3  # full cards attached under a long index
_LAST_RESULTS: dict[str, list] = {}  # per-sender stash for '3' / '2-6' / 'all' follow-ups
_PAY_INTENTS: dict[str, dict] = {}  # P0: per-sender pay intent {lid, who, ts} for /api/pay/submit
_PENDING_BOOK: dict[str, dict] = {}  # owner 2026-09-29: booking the user wanted before signup gate interrupted it {lid, title, stage, ts}
# owner 2026-10-17 (unbreakable booking thread): the one-shot stash above is
# consumed by the first resume attempt; any consumer loss (board rewrite,
# email turn, LLM path anomaly) used to leave follow-ups ('now book',
    # 'what i said before') degrading into name-steer or a literal fresh
    # search — the exact owner transcript break. The WANT ledger records the
# same intent DURABLY: never consumed, TTL 30min, overwritten only by a NEW
# explicit booking attempt, cleared on booking success. Recovery is gated on
# want-ts >= last-search-ts so a later search (changed mind) never rebooks.
_LAST_BOOK_WANT: dict[str, dict] = {}
_BOOK_WANT_TTL = 30 * 60
_BOOK_WANT_CAP = 5_000  # M-C cap law: every client-keyed dict gets a cap
# owner 2026-10-17: stamp of the last SUCCESSFUL booking per sender — an
# affirmation after success must never re-book from a stale search stash.
_LAST_BOOK_DONE: dict[str, dict] = {}  # {lid, title, ts}
_BOOK_DONE_CAP = 5_000  # M-C cap law


def _book_want_get(sender: str) -> dict | None:
    it = _LAST_BOOK_WANT.get(sender)
    if not it or time.time() - it.get("ts", 0) > _BOOK_WANT_TTL:
        _LAST_BOOK_WANT.pop(sender, None)
        return None
    return it


def _pending_book_put(sender: str, lid: str, title: str = "", stage: str = "gate", who: str = "", promo: str = "") -> None:
    _rec = {"lid": str(lid), "title": str(title), "stage": stage,
            "who": str(who or ""), "promo": str(promo or ""),
            "ts": time.time()}
    _PENDING_BOOK[sender] = _rec
    _LAST_BOOK_WANT[sender] = dict(_rec)  # durable thread (see block above)
    if len(_LAST_BOOK_WANT) > _BOOK_WANT_CAP:  # drop oldest by ts
        _oldest = min(_LAST_BOOK_WANT, key=lambda k: _LAST_BOOK_WANT[k].get("ts", 0))
        _LAST_BOOK_WANT.pop(_oldest, None)


def _pending_book_get(sender: str) -> dict | None:
    it = _PENDING_BOOK.get(sender)
    if not it or time.time() - it.get("ts", 0) > 30 * 60:
        _PENDING_BOOK.pop(sender, None)
        return None
    return it


def _pending_book_pop(sender: str) -> dict | None:
    it = _pending_book_get(sender)
    _PENDING_BOOK.pop(sender, None)
    return it


_BOOK_AFFIRM_RX = re.compile(
    r"^(?:"
    # English
    r"yes[ ,.!]*(?:please|book(?: it)?(?: for me)?)?"
    r"|yep+|yup|sure|ok(?:ay)?|do it|let'?s do it"
    r"|please(?: do| book(?: it)?)?"
    r"|book(?: it| that| this)?(?: for me)?[!?.]*"
    r"|book now[!?.]*|now[!?.]*|now(?:[, ]+)(?:book(?: it| that| this)?(?: for me)?|do it|please)[!?.]*"
    r"|go ahead[!?.]*|go for it[!?.]*|do it now[!?.]*|just (?:book|do) it[!?.]*"
    r"|my pick[ !.]*|the chosen one[ !.]*"
    # German
    r"|ja[ ,.!]*(?:please|bitte|gern(?:e)?|buchen|buch es|das|dieses)?[!?.]*"
    r"|(?:sehr )?gerne?[ !.]*"
    r"|bitte[ !.!]*"
    r"|auf jeden fall[ !.]*|los geht'?s[ !.]*"
    r"|jetzt[!?.]*|jetzt (?:bitte|buchen|buch|los)[!?.]*"
    r"|ich (?:moe?chte|will)(?: es| das| ihn)?(?: jetzt)? buchen[ !.]*"
    r"|buch(?:e|en)?(?: sie)?(?: es| das| ihn)?(?: f(?:ü|ue)r)? ?(?: mich)?[ !.]*"
    r"|buchen sie es(?: bitte)?[ !.]*"
    r"|das[ !.]*|dieses[ !.]*|selbiges[ !.]*"
    r")[ !.]*$", re.I)
_NAME_RX = re.compile(r"^[a-zA-ZÄäÖöÜüß' .\-]{2,60}$")
_BOOK_REFERENTIAL_RX = re.compile(
    r"^(?:the )?(?:one|ones) (?:i|we|you) (?:chose|picked|chosen|choosen|meant|wanted)"
    r"|^(?:that|this|the same) one[ !.]*$|^my pick[ !.]*$|^the chosen one[ !.]*$"
    r"|^what i said(?: before| earlier)?[!?.]*$"
    r"|^what i (?:meant|asked for|wanted|booked)(?: before| earlier)?[!?.]*$"
    r"|^as i said(?: before| earlier)?[!?.]*$"
    r"|^wie gesagt[!?.]*$|^das(?: eben)? (?:genannte|gesagte|besprochene)[!?.]*$"
    r"|^das,? was ich (?:gesagt|gemeint) habe[!?.]*$"
    r"|^das eine[ !.]*$|^dieses[ !.]*$|^selbiges[ !.]*$", re.I)
def pay_intent_get(sender: str, lid: str = "") -> dict | None:
    """P0: consume the pending pay intent for this sender (optionally for a
    specific listing). TTL-bounded like sessions; returns None when absent."""
    it = _PAY_INTENTS.get(sender)
    if not it or time.time() - it.get("ts", 0) > 30 * 60:
        _PAY_INTENTS.pop(sender, None)
        return None
    if lid and str(it.get("lid") or "") != lid:
        return None
    return it
_LAST_SEARCH: dict[str, dict] = {}   # Brain v2: last search spec per sender (q + filters)


def _weekday(date_s: str) -> str | None:
    try:
        return _dt.strptime(date_s, "%Y-%m-%d").strftime("%a")
    except Exception:
        return None


def _fmt_price(l: dict) -> str:
    """'€15' / '€12.50' / '€0' - free is €0: the count language covers all.
    Verification 2026-10-01: EUR display per design-payment-choice-20260923
    ('merchants quote in plain numbers, € display') — $ was a lab leftover."""
    try:
        p = float(l.get("price", 0))
    except (TypeError, ValueError):
        return "€%s" % l.get("price", "?")
    s = "%.2f" % p
    if s.endswith(".00"):
        s = s[:-3]
    return "€" + s


def _fmt_spots(l: dict) -> str | None:
    """'♟ 50 open' / '♟ 3 left' / '♟ 0 left' (sold out) / None if no capacity."""
    try:
        cap = int(l.get("capacity") or 0)
    except (TypeError, ValueError):
        return None
    if cap <= 0:
        return None
    try:
        reg = int(l.get("registered", 0))
    except (TypeError, ValueError):
        reg = 0
    reg = max(0, min(reg, cap))
    word = "open" if reg == 0 else "left"
    return "%s %d %s" % (_G_PERSON, cap - reg, word)


def _fmt_facts(l: dict, full_date: bool = False, person: bool = True) -> str:
    """One glance, four answers: ⌂ place - ◷ date - $ price - ♟ person.
    Rows show 'Sat 10-03' (year dropped); the card shows the full date."""
    bits = []
    if l.get("location"):
        bits.append(str(l["location"]).strip())
    if l.get("date"):
        d = str(l["date"])
        wd = _weekday(d)
        if wd:
            d = "%s %s" % (wd, d)
        if l.get("time"):
            d += " " + str(l["time"])
        if not full_date and len(d) > 12 and d[-10:][:4].isdigit():
            d = d[:-10] + d[-5:]  # 'Sat 2026-10-03' -> 'Sat 10-03'
        bits.append("%s %s" % (_G_TIME, _mb(d)))
    bits.append(_fmt_price(l))
    spots = _fmt_spots(l)
    if person and spots:
        bits.append(spots)
    return " · ".join(bits)


_CIRCLED = {1: "➊", 2: "➋", 3: "➌", 4: "➍", 5: "➎",
            6: "➏", 7: "➐", 8: "➑", 9: "➒", 10: "➓",
            # owner call 2026-11-14: circled all the way to 20 (outline
            # family ⓫–⓴, verified in NotoSansSymbols - the web fallback
            # that carries the filled ➊➋➌ family too)
            11: "⓫", 12: "⓬", 13: "⓭", 14: "⓮", 15: "⓯",
            16: "⓰", 17: "⓱", 18: "⓲", 19: "⓳", 20: "⓴"}


def _num_mark(i) -> str:
    """C10: the circled number IS the book button ('book 2'); plain past 20."""
    try:
        return _CIRCLED.get(int(i), "%d." % int(i))
    except (TypeError, ValueError):
        return "?"


def _listing_rows(l: dict, num=None) -> list:
    """C10 flat card (owner redesign 2026-11-14): circled number + title, then
    place · ◷ when, price · ♟ seats · ⚖ escrow, gate, story, link.
    Every glyph is semantic - nothing decorative."""
    title = str(l.get("title", "?")).strip() or "?"
    head = ("%s %s" % (_num_mark(num), title)) if num else title
    rows = [head]
    facts_a = []
    if l.get("location"):
        facts_a.append(str(l["location"]).strip())
    if l.get("date"):
        d = str(l["date"])
        wd = _weekday(d)
        if wd:
            d = "%s %s" % (wd, d)
        if l.get("time"):
            d += " " + str(l["time"])
        try:
            dd = _dt.strptime(str(l["date"]), "%Y-%m-%d")
            d = dd.strftime("%a %d %b")
        except Exception:
            pass
        facts_a.append("%s %s" % (_G_TIME, d))
    if facts_a:
        rows.append(" · ".join(facts_a))
    money = [_fmt_price(l)]
    spots = _fmt_spots(l)
    if spots:
        money.append(spots)
    pt = l.get("payment_terms")
    if isinstance(pt, dict):
        if pt.get("rail") == "instant":
            money.append("%s instant rail - settled at booking" % _G_INSTANT)
        else:
            _dep = " · deposit %s" % pt["deposit_required"] if pt.get("deposit_required") else ""
            money.append("%s escrow · refund %sh%s" % (_G_ESCROW, pt.get("refund_window_hours", "?"), _dep))
    rows.append(" · ".join(money))
    if l.get("require_verified_buyer"):
        rows.append("%s verified buyers only - Tier-2 Midnight sign-in to book" % _G_OK)
    if l.get("description"):
        d = str(l["description"]).strip()
        rows.append("%s %s" % (_G_QUOTE, d[:100] + "…" if len(d) > 100 else d))
    if l.get("url"):
        rows.append("%s %s" % (_G_LINK, l["url"]))
    return rows


def _fmt_listing(l: dict, num=None) -> str:
    """Level-2 card - ONE fixed shape on every surface (webchat, Agentverse
    wrapper, CLI share this brain). C10 flat sheet: no rules, no rails."""
    return _frame(None, [_listing_rows(l, num)])


_RICH_KEYS = ("title", "category", "date", "price", "location", "capacity",
              "description", "tags", "url", "merchant", "vertical", "provider",
              "duration_minutes", "receive", "verified_only")  # S6: receive = instant-rail payout wallet (0x...); C11: verified_only = Tier-2 buyer gate


def _parse_kv_inline(body: str) -> dict | None:
    """F5b (2026-09-20): single-line `key: value key: value ...` form. Returns
    a rich dict when at least one known key is present — text before the first
    key becomes the title — else None (quick pipe / bare-title fallthrough)."""
    hits = [(m.start(), m.group(1).lower()) for m in
            re.finditer(r"(?<![a-z_])(%s)\s*:" % "|".join(_RICH_KEYS), body, re.I)]
    if not hits:
        return None
    fields: dict[str, str] = {}
    pre = body[:hits[0][0]].strip().rstrip(",;")
    if pre:
        fields["title"] = pre
    for i, (pos, k) in enumerate(hits):
        end = hits[i + 1][0] if i + 1 < len(hits) else len(body)
        v = body[pos:end].split(":", 1)[1].strip()
        if v:
            fields.setdefault(k, v)
    return fields or None


def _parse_rich(body: str) -> dict | None:
    """Parse `key: value` format (multi-line, or single-line since F5b);
    None if body isn't rich format."""
    if "\n" not in body:
        return _parse_kv_inline(body)
    fields: dict[str, str] = {}
    for ln in body.splitlines():
        ln = ln.strip()
        if not ln:
            continue
        if ":" in ln:
            k, _, v = ln.partition(":")
            k = k.strip().lower()
            if k in _RICH_KEYS or re.fullmatch(r"[a-z_]{1,24}", k):  # C5: community verticals add their own keys
                fields[k] = v.strip()
                continue
        if "title" not in fields and "|" not in ln:
            fields["title"] = ln  # bare first line = title
    return fields


# B3c-accounts: per-sender chat sessions (sender -> {account_id, tokens, verified, ts}).
# In-memory, pilot-grade: a logged-in chat acts AS the account for 24h (hub TTL).
_SESSIONS = {}
_SESSIONS_CAP = 10_000  # HARDENING: bound memory vs unique-sender spam (evict oldest)
_SESSION_TTL = 24 * 3600
_ACCOUNT_CAP = 25   # verified organizers get a higher listing cap than anonymous chat


# ---- U2: conversational listing intake (owner call 2026-09-18: no forms) ----
# Per-sender guided listing: bare 'list' starts it, answers fill fields one at
# a time, 'confirm' composes the same rich text _create_listing already
# parses (one validation path — no duplicate rules), 'cancel' aborts.
_INTAKE = {}                 # sender -> {fields: {...}, ts: float}
_EVENT_CATS_FALLBACK = ["meetup", "concert", "workshop", "conference", "market",
                        "sports", "community", "party", "exhibition", "other"]
_CATS_CACHE: dict = {}       # vertical -> (ts, [cats])


def _valid_categories(hub_url: str, vertical: str = "events") -> list | None:
    """F3 (2026-09-20): the hub's valid categories for a vertical (cached
    10 min). None on error — validation then fails open to the hub's own
    honest reject, never blocks a listing on a chat-side outage."""
    now = time.time()
    hit = _CATS_CACHE.get(vertical)
    if hit and now - hit[0] < 600:
        return hit[1]
    try:
        d = _hub_get(hub_url, "/verticals")
        cats = [str(c).strip().lower() for c in
                ((d.get("verticals") or {}).get(vertical) or {}).get("categories", [])]
        if not cats:
            return None
        _CATS_CACHE[vertical] = (now, cats)
        return cats
    except Exception:
        return None
_INTAKE_CAP = 500            # bounded like _LAST_RESULTS
_INTAKE_TTL = 15 * 60        # idle intake dies after 15 minutes
_INTAKE_STEPS = [            # guided order; title+price are the only musts
    ("title", "the name of your thing", "Rooftop Jazz Night"),
    ("price", "what it costs in EUR (0 = free)", "15"),
    ("date", "when it happens (YYYY-MM-DD, or 'any')", "2026-10-03"),
    ("location", "where (city or address, or 'any')", "Vienna"),
    ("category", "type of thing (concert, workshop, food, repair, ...)", "concert"),
    ("capacity", "how many people fit (seats, spots...)", "50"),
    ("description", "a short pitch — what happens, what to expect", "Live jazz on a rooftop, one set, drinks at the bar"),
]


def _intake_get(sender: str):
    s = _INTAKE.get(sender)
    if s and (time.time() - s.get("ts", 0)) > _INTAKE_TTL:
        _INTAKE.pop(sender, None)
        return None
    return s


def _intake_put(sender: str, fields: dict):
    if len(_INTAKE) >= _INTAKE_CAP and sender not in _INTAKE:
        for k in sorted(_INTAKE, key=lambda k: _INTAKE[k].get("ts", 0))[:len(_INTAKE) // 10]:
            _INTAKE.pop(k, None)
    _INTAKE[sender] = {"fields": fields, "ts": time.time()}
    storage.draft_put(sender, fields)  # W2 item 11: durable shadow, best-effort


def _intake_next_question(fields: dict) -> str:
    """The next unfilled step's question, with a progress line."""
    skipped = set(fields.get("__skipped", []))
    for i, (key, what, example) in enumerate(_INTAKE_STEPS):
        if not fields.get(key) and key not in skipped:
            done = sum(1 for k, _, _ in _INTAKE_STEPS if fields.get(k) or k in skipped)
            # first-char-only capitalization: keeps EUR, YYYY-MM-DD etc. intact
            return (f"**{what[:1].upper()}{what[1:]}?**\n"
                    f"e.g. {example}")
    return ""


# Owner report 2026-09-22: mid-wizard questions ('dont we need more detail?',
# 'what categories are there?') were eaten as field answers and the category
# wall rejected every conversational phrasing robotically. Middle-ground law:
# data-shaped fields keep their validators; anything conversational gets a
# warm answer and the wizard re-asks.
_INTAKE_Q_RX = re.compile(
    r"\?\s*$|^(?:what|whats|which|why|how|when|where|who|can|could|should|"
    r"do|does|did|is|are|dont|don't|doesnt|doesn't|tell|explain|wait|hm+|"
    r"maybe|perhaps|not sure|isn't|isnt|aren't|arent)\b", re.I)


_JAILBREAK_RX = re.compile(
    r"(ignore|disregard|forget|bypass)\b.{0,40}\b(rules?|instructions?|prompt)\b"
    r"|\b(system )?prompt\b|\breveal (your )?(prompt|instructions)\b"
    r"|\byou are now\b|\bpretend (to be|you are)\b|\bact as\b", re.I)


def _loose_price(text):
    """Loose price capture: 'actually it should be free', 'no sorry, 5 euros'."""
    t = (text or "").lower()
    if re.search(r"\bfree\b|\bno charge\b", t):
        return "0"
    m = re.search(r"(\d{1,4}(?:[.,]\d{1,2})?)\s*(?:euros?|eur\b|€)", t)
    if m:
        return m.group(1).replace(",", ".")
    m = re.search(r"\bprice\b[^0-9]{0,16}(\d{1,4}(?:[.,]\d{1,2})?)", t)
    if m:
        return m.group(1).replace(",", ".")
    return None


def _loose_date(text):
    """ISO date embedded in a sentence: 'lets say 2026-10-05'."""
    m = re.search(r"\b(20\d{2}-\d{2}-\d{2})\b", text or "")
    return m.group(1) if m else None


_WEEKDAYS = {"monday": 0, "montag": 0, "tuesday": 1, "dienstag": 1,
             "wednesday": 2, "mittwoch": 2, "thursday": 3, "donnerstag": 3,
             "friday": 4, "freitag": 4, "saturday": 5, "samstag": 5,
             "sunday": 6, "sonntag": 6}


def _resolve_relative_date(text):
    """R4 battery: 'next friday', 'tomorrow', '31.12.2026' -> ISO date;
    None when the text is not a resolvable date phrase."""
    import datetime as _dtm
    t = (text or "").strip().lower()
    today = _dtm.date.today()
    m = re.fullmatch(r"(\d{1,2})\.(\d{1,2})\.(\d{4})", t)
    if m:
        try:
            return _dtm.date(int(m.group(3)), int(m.group(2)),
                             int(m.group(1))).isoformat()
        except ValueError:
            return None
    if t in ("today", "heute"):
        return today.isoformat()
    if t in ("tomorrow", "morgen"):
        return (today + _dtm.timedelta(days=1)).isoformat()
    m = re.fullmatch(
        r"next (monday|tuesday|wednesday|thursday|friday|saturday|sunday"
        r"|montag|dienstag|mittwoch|donnerstag|freitag|samstag|sonntag)", t)
    if m:
        delta = (_WEEKDAYS[m.group(1)] - today.weekday()) % 7
        if delta == 0:
            delta = 7
        return (today + _dtm.timedelta(days=delta)).isoformat()
    return None


def _loose_capacity(text):
    """Headcount phrases: 'ehh 20 people', 'room for 30', 'space for 25'."""
    m = re.search(r"(\d{1,4})\s*(?:people|persons?|spots?|seats?|guests?|pax\b)",
                  text or "", re.I)
    if m:
        return m.group(1)
    # 'room/space/room for N' — number with NO unit word (docstring promised
    # this shape; the pre-pass and the step fill both benefit)
    m = re.search(r"\b(?:room|space)\s+for\s+(\d{1,4})\b", text or "", re.I)
    return m.group(1) if m else None


def _intake_clarify(hub_url: str, key: str, fields: dict) -> str:
    """Answer a question/aside mid-wizard warmly, then re-ask the step.
    Never consumes the turn as a field value."""
    nl = chr(10)
    if key == "category":
        cats = _valid_categories(hub_url) or _EVENT_CATS_FALLBACK
        body = ("Happy to explain! A listing needs a type so people can find it "
                "-- pick whichever fits: " + ", ".join(cats) + ". "
                "A yoga class usually fits workshop or community; not sure? "
                "Skip makes it other.")
    elif key == "date":
        body = ("Happy to help! The wizard walks through: title, price, date, place, "
                "type, capacity, pitch. Only the title is truly required; skip the rest. "
                "For the date: 2026-10-03 style, or any if it has no fixed date.")
    else:
        body = ("Happy to help! The wizard walks through: title, price, date, place, "
                "type, capacity, pitch. Only the title is required; skip the rest.")
    return body + nl + nl + _intake_next_question(fields)


def _list_opener(fields: dict) -> str:
    """First reply of the guided listing wizard - ONE source for both entry
    points (bare 'list' and the LLM-classified list intent). Owner
    2026-11-25: the Discover header lost its import button; the chat owns
    link import, so the opener must SAY that a pasted link works (the
    bare-link hook in _intake_reply makes that promise true)."""
    return ("\u2728 Let's list it! A few quick questions \u2014 one line each.\n\n"
            "Already online somewhere? Paste the link and I'll fill in what I can "
            "\u2014 you review it before anything goes live.\n\n"
            "You can say 'skip' on any of them, 'cancel' to stop.\n\n"
            + _intake_next_question(fields))


def _intake_reply(hub_url: str, sender: str, text: str) -> str | None:
    """Conversational listing intake. Returns a reply string, or None when
    the message isn't intake-related (caller falls through to normal routing).
    Non-destructive: the one-shot 'list | ...' syntax (agents) is untouched —
    only bare 'list' starts the guided flow, and any 'list ...' with fields
    still goes straight to _create_listing."""
    t = (text or "").strip()
    low = t.lower()
    s = _intake_get(sender)

    # --- start: bare 'list' only ---
    if low == "list":
        if s:
            q = _intake_next_question(s["fields"])
            if q:
                # same link promise as _list_opener (owner 2026-11-25: the chat
                # owns link import): a visitor with an open or saved draft who
                # presses List again must still see the link path
                return ("We're already listing something." + chr(10) * 2
                        + "Already online somewhere? Paste the link and I'll "
                          'fill in what I can — you review it before anything goes live.' + chr(10) * 2 + q)
            return _intake_preview(s["fields"])
        # W2 item 11: restart recovery (G2) — hot store died (restart/TTL);
        # a durable draft resumes silently instead of starting over.
        d = storage.draft_get(sender)
        if d:
            _intake_put(sender, d)
            q = _intake_next_question(d)
            return ("Picking up where we left off — " + q) if q else _intake_preview(d)
        _intake_put(sender, {})
        _set_ui_moment(sender, "list", hint="One line is enough…")
        return _list_opener({})

    if not s:
        # W2 item 11: orphan-confirm resume — on bare confirm/without hot store,
        # resume a durable draft if one exists; otherwise reply honestly.
        if low in ("confirm", "done", "finish", "create it", "publish"):
            d = storage.draft_get(sender)
            if d:
                _skip1 = set(d.get("__skipped", []))
                _open1 = [k for k, _, _ in _INTAKE_STEPS
                          if not d.get(k) and k not in _skip1]
                if _open1:
                    _intake_put(sender, d)
                    return ("Picking up your draft -- still open: "
                            + ", ".join(_open1) + "."
                            + chr(10) + chr(10) + _intake_next_question(d))
                return _intake_create(hub_url, sender, d)
            return "I don't have a listing in progress — say 'list' and we'll start one."
        if low in ("cancel", "stop", "abort"):
            # R4 battery: mercury invented 'Canceled.' with nothing in progress
            return ("Nothing to cancel right now :) Say 'list' to create a "
                    "listing -- or tell me what you feel like: 'jazz tonight', "
                    "'free yoga', 'sushi'.")
        return None  # not in intake; normal routing

    # --- bare link = import (owner 2026-11-25) ------------------------------------
    # The opener promises "paste the link": while a listing is in progress, a
    # message that is ONLY a link is an import - the same reseed law as the
    # explicit 'import <url>' (a failed import never touches the draft). One
    # exception: at the location and description questions a pasted link is
    # the answer (a map or 'more info' link must never reseed the draft).
    # With no listing in progress nothing changes.
    _bl_sk = set(s["fields"].get("__skipped", []))
    _bl_cur = next((k for k, _, _ in _INTAKE_STEPS
                    if not s["fields"].get(k) and k not in _bl_sk), None)
    if _INTAKE_BARE_LINK_RX.match(t) and _bl_cur not in ("location", "description"):
        return _import_listing(hub_url, sender, t, in_wizard=True)

    # --- control words ---
    if low in ("cancel", "stop", "nevermind", "never mind", "abort"):
        _INTAKE.pop(sender, None)
        storage.draft_del(sender)  # W2 item 11: shadow dies with the draft
        return "Okay, listing cancelled. Say 'list' whenever you want to try again."
    if low in ("restart", "start over", "start from scratch"):
        # W2 item 11: clear fields, back to [1/7] — same sender, fresh draft.
        _intake_put(sender, {})
        return ("\u2728 Fresh start — let's list it again.\n"
                + _intake_next_question({}))
    if low in ("confirm", "done", "finish", "create it", "publish"):
        # R4b battery: 'confirm' at step 2/7 published a half-empty listing.
        # Same completeness law 'yes' already had: open steps first.
        _skip0 = set(s["fields"].get("__skipped", []))
        _open0 = [k for k, _, _ in _INTAKE_STEPS
                  if not s["fields"].get(k) and k not in _skip0]
        if _open0:
            return ("Almost! Still open: " + ", ".join(_open0) + "."
                    + chr(10) + chr(10) + _intake_next_question(s["fields"]))
        return _intake_create(hub_url, sender, s["fields"])
    if low in ("yes", "y"):
        # 'yes' only confirms once every step is answered or skipped
        skipped = set(s["fields"].get("__skipped", []))
        if all(s["fields"].get(k) or k in skipped for k, _, _ in _INTAKE_STEPS):
            return _intake_create(hub_url, sender, s["fields"])
        return "Not everything is answered yet — " + _intake_next_question(s["fields"])
    if low in ("skip", "no idea", "dunno", "later", "next"):
        t = ""  # mark this field skipped, ask the next

    # --- break-out commands (search/book/help/one-shot 'list ...') run
    # normally; intake survives so 'list' can resume it ---
    if _INTAKE_BREAK.match(t):
        return None
    # booking intent is never a field (owner prod 2026-10-29, see
    # _INTAKE_BOOK_RX): break out to normal routing, draft survives
    if _INTAKE_BOOK_RX.search(t):
        return None

    # --- 'key: value' mid-flow corrections (e.g. 'price: 20' at the preview) ---
    ed = _intake_edit_field(sender, t)
    if ed:
        return ed

    # --- Owner GO 2026-10-06: one message may answer SEVERAL wizard steps
    # ('20 euros, room for 30, on 2026-11-01') — fill every confident field
    # deterministically, then ask the next OPEN question. Kills the 8-29s
    # LLM tail on mechanically parseable answers (Oct-5 recap item 2).
    # Title/description are NEVER auto-filled (they ARE the free text);
    # fires only on >=2 confident hits — single hits keep the proven
    # single-step flow below untouched.
    if t and not _JAILBREAK_RX.search(t[:300]) and not _INTAKE_Q_RX.search(t):
        _mf = {}
        _dp = _loose_price(t)
        _dd = _loose_date(t) or _resolve_relative_date(t.strip())
        _dc = _loose_capacity(t)
        if _dd:
            import datetime as _dtm3
            try:
                if _dtm3.date(*map(int, _dd.split("-"))) < _dtm3.date.today():
                    _dd = None  # parity: single-step rejects past dates too
            except ValueError:
                _dd = None
        if _dp is not None:
            _mf["price"] = _dp
        if _dd:
            _mf["date"] = _dd
        if _dc:
            _mf["capacity"] = _dc
        cats0 = _valid_categories(hub_url) or _EVENT_CATS_FALLBACK
        _chits = [c for c in cats0
                  if c != "other" and re.search(r"\b%s\b" % re.escape(c), low)]
        if len(_chits) == 1:
            _mf["category"] = _chits[0]
        _skipx = set(s["fields"].get("__skipped", []))
        _mf = {k: v for k, v in _mf.items()
               if not s["fields"].get(k) and k not in _skipx}
        if len(_mf) >= 2:
            fields = dict(s["fields"])
            fields.update(_mf)
            fields["__skipped"] = sorted(_skipx)
            _intake_put(sender, fields)
            q = _intake_next_question(fields)
            return ("\u2713 " + ", ".join("%s: %s" % kv for kv in _mf.items())
                    + ((chr(10) + q) if q else ""))

    # --- fill current step ---
    fields = dict(s["fields"])
    skipped = set(fields.pop("__skipped", []))
    for key, _, _ in _INTAKE_STEPS:
        if fields.get(key) or key in skipped:
            continue
        if t:
            v = t[:300].strip()
            nl2 = chr(10) + chr(10)
            if _JAILBREAK_RX.search(v):
                return ("I keep our house rules :) -- but finding and booking real "
                        "things is where I shine." + nl2 + _intake_next_question(fields))
            det_price = _loose_price(v)
            det_date = _loose_date(v)
            det_cap = _loose_capacity(v)
            if key == "price" and det_price is not None:
                v = det_price
            elif key == "price" and det_cap is not None:
                fields["capacity"] = det_cap
                _intake_put(sender, fields)
                return ("Got it -- room for " + det_cap + ". Still need the price: "
                        "how much in EUR? (0 = free)")
            if key == "date":
                v2 = v.lower()
                if v2 in ("any", "tbd", "flexible"):
                    v = v2
                elif det_date:
                    v = det_date
            if key == "capacity" and det_cap is not None:
                v = det_cap
            _d8 = _resolve_relative_date(v)
            if key not in ("title", "date") and _d8:
                fields["date"] = _d8
                _intake_put(sender, fields)
                return ("Noted -- " + _d8 + " saved as the date." + nl2
                        + _intake_next_question(fields))
            if key not in ("title", "description", "price") and det_price is not None:
                fields["price"] = det_price
                _intake_put(sender, fields)
                return ("Noted -- price is now " + det_price + " EUR." + nl2
                        + _intake_next_question(fields))
            if key not in ("title", "description", "price") and det_cap is not None:
                fields["capacity"] = det_cap
                _intake_put(sender, fields)
                return ("Noted -- room for " + det_cap + "." + nl2
                        + _intake_next_question(fields))
            if key not in ("title", "description", "price", "category"):
                cats0 = _valid_categories(hub_url) or _EVENT_CATS_FALLBACK
                chits = [c for c in cats0
                         if c != "other" and re.search(r"\b%s\b" % re.escape(c), v.lower())]
                if len(chits) == 1:
                    fields["category"] = chits[0]
                    _intake_put(sender, fields)
                    return ("Noted -- type: " + chits[0] + "." + nl2
                            + _intake_next_question(fields))
            if key not in ("title", "description") and _INTAKE_Q_RX.search(v):
                if _WEATHER_RX.search(v.lower()):
                    return ("Good question! I can pull a real forecast once the listing "
                            "has a date and place -- just ask 'weather' after we confirm."
                            + nl2 + _intake_next_question(fields))
                if re.search(r"\bjoke\b|\bfunny\b|\blaugh\b", v, re.I):
                    return ("Hehe -- I'm all business while we build your listing. "
                            "Ask me again after, and I'll still be here."
                            + nl2 + _intake_next_question(fields))
                return _intake_clarify(hub_url, key, fields)
            if key == "price" and det_price is None and not re.match(r"^[0-9]+([.,][0-9]+)?$", v.strip()):
                return "Price needs to be a number — e.g. 15, or 0 for free."
            if key == "date":
                _iso = _resolve_relative_date(v)
                if _iso:
                    v = _iso
            if key == "date" and re.match(r"^\d{4}-\d{2}-\d{2}$", v.lower()):
                import datetime as _dtm2
                try:
                    _yd = _dtm2.date(*map(int, v.split("-")))
                except ValueError:
                    return "That's not a real date — try one like 2026-10-03, or 'any'."
                if _yd < _dtm2.date.today():
                    return ("That date is already past — pick today or later, "
                            "or 'any' if it has no fixed date.")
            if key == "date" and not (v.lower() in ("any", "tbd", "flexible")
                                      or re.match(r"^\d{4}-\d{2}-\d{2}", v.lower())):
                return "Dates look like 2026-10-03 — or just say 'any'."
            if key == "capacity" and v.strip() == "0":
                return "Capacity 0 wouldn't leave room for anyone :) — how many people fit?"
            if key == "capacity" and not re.match(r"^[0-9]{1,4}$", v.strip()):
                return "Capacity needs to be a whole number — e.g. 50."
            if key == "category":
                cats = _valid_categories(hub_url) or _EVENT_CATS_FALLBACK
                vl = v.lower()
                hits = ([vl] if vl in cats else
                        [c for c in cats if c != "other" and re.search(r"\b%s\b" % re.escape(c), vl)])
                if not hits:
                    return _intake_clarify(hub_url, key, fields)
                if len(hits) > 1:
                    return ("I can see both " + " and ".join(hits) +
                            " -- which one fits best?" + nl2 +
                            _intake_next_question(fields))
                v = hits[0]  # one clear category mentioned in the sentence
            fields[key] = v
        else:
            skipped.add(key)  # explicit skip: never ask again this round
        fields["__skipped"] = sorted(skipped)
        _intake_put(sender, fields)
        q = _intake_next_question(fields)
        if q:
            return ("\u2713 " if t else "") + q
        return _intake_preview(fields)   # everything answered/skipped
    return None


def _intake_preview(fields: dict) -> str:
    """Compact recap of what will be created."""
    skipped = set(fields.get("__skipped", []))
    bits = []
    for key, _, _ in _INTAKE_STEPS:
        if fields.get(key):
            bits.append(f"{key}: {fields[key]}")
        elif key in skipped:
            bits.append(f"{key}: —")
    _hint = "" if "tags" in skipped or fields.get("tags") else (
        "\nTip: tags help people find it — e.g. 'tags: outdoors, jazz' (or skip).")
    return ("Here's your listing:\n" + "\n".join("  " + b for b in bits) +
            "\n\nSay 'confirm' to publish it, or send changes like 'price: 20' to edit a field." + _hint)


def _intake_after_edit(fields: dict) -> str:
    """After a mid-flow edit keep the wizard MOVING: ask the next open
    question; only show the confirm preview when every step is answered or
    skipped. (Owner report 2026-09-22: 'free' at step 2 showed 'Say confirm'
    with 5 fields still missing.)"""
    q = _intake_next_question(fields)
    return (chr(0x2713) + " " + q) if q else _intake_preview(fields)


def _resume_listing(sender: str, lead: str) -> str:
    """Failure copy for a link pasted INSIDE the listing wizard. Every import
    failure returns before anything is seeded, so the draft is untouched: say
    so and ask the open question again - never 'say list' to someone who is
    mid-listing (owner 2026-11-25)."""
    cur = _intake_get(sender)
    q = _intake_next_question(cur["fields"]) if cur else ""
    return lead + ((chr(10) * 2 + q) if q else "")


def _import_listing(hub_url: str, sender: str, arg: str, in_wizard: bool = False) -> str:
    """Import ladder v1 (owner GO 2026-11-12, spec-import-and-badges §3):
    'import <url>' fetches an EXISTING page (SSRF-walled enrich.draft_from_url),
    extracts a prefilled DRAFT and SEEDS the guided listing wizard with it —
    the organizer reviews/edits every field, then 'confirm'. Advice, never
    authority: nothing is published by importing. Fail-open: an unreadable
    page degrades honestly to the 'list' paste flow."""
    url = (arg or "").strip()
    if not url:
        return ("Import a listing from a link:\n"
                "  import https://your-event-page.example\n"
                "I read the page and fill in what I can — you review and confirm "
                "before anything is published. (No link handy? Say 'list' and "
                "we'll do it together.)")
    if not url.lower().startswith(("http://", "https://")):
        url = "https://" + url
    if len(url) > 2048:
        if in_wizard:
            return _resume_listing(sender, 'That link is too long (max 2048 characters). Nothing is lost: we just go on here.')
        return "That link is too long (max 2048 characters)."
    try:
        # A6 lesson: /access answers 200 or 201 — ignore the code, read tokens.
        _, acc = _access(hub_url, {"agent": sender, "acts": ["list"]})
        token = acc["tokens"]["list"]
        code, res = _hub_post(hub_url, "/listing/draft", {"url": url}, token=token)
    except Exception:
        if in_wizard:
            return _resume_listing(sender, "Sorry — I can't read links right now. Try again in a moment. Nothing is lost: we just go on here.")
        return "Sorry — the EverList hub is unreachable right now. Try again shortly."
    if code == 429:
        if in_wizard:
            return _resume_listing(sender, 'Import limit reached for now — try again in a bit. Nothing is lost: we just go on here.')
        return ("Import limit reached for now — try again in a bit, or say "
                "'list' to type it directly.")
    if code != 200:
        if in_wizard:
            return _resume_listing(sender, "I couldn't read a listing out of that page — some sites don't let me. Nothing is lost: we just go on here.")
        return ("I couldn't read a listing out of that page. You can paste the "
                "details instead — say 'list' and we'll do it together.")
    d = res.get("draft") or {}
    fields: dict = {}
    if d.get("title"):
        fields["title"] = str(d["title"])[:80]
    if d.get("price") is not None:
        fields["price"] = str(d["price"])
    if d.get("date"):
        fields["date"] = str(d["date"])
    if d.get("location"):
        fields["location"] = str(d["location"])[:120]
    if d.get("description"):
        fields["description"] = str(d["description"])[:500]
    if not fields.get("title"):
        if in_wizard:
            return _resume_listing(sender, "I found the page but couldn't pull a listing out of it. Nothing is lost: we just go on here.")
        return ("I found the page but couldn't pull a listing out of it. "
                "Say 'list' and we'll do it together in a few lines.")
    _intake_put(sender, fields)  # seeds the guided wizard (durable shadow too)
    nl = chr(10)
    bits = []
    skipped = set(fields.get("__skipped", []))
    for key, _, _ in _INTAKE_STEPS:
        if fields.get(key):
            bits.append(f"  {key}: {fields[key]}")
        elif key in skipped:
            bits.append(f"  {key}: —")
    needs = res.get("needs_confirm") or []
    warn = ""
    if needs:
        warn = (nl + chr(0x26a0) + chr(0xfe0f) + " Double-check these — I read "
                "them off the page: " + ", ".join(needs) + ".")
    q = _intake_next_question(fields)
    out = ("\u2713 Read your page — draft below. Nothing is published yet:"
           + nl + nl + nl.join(bits) + warn)
    if q:
        out += nl + nl + "Still needed — " + q
    else:
        out += (nl + nl + "Say 'confirm' to publish it, or send changes like "
                "'price: 20' to edit a field.")
    src = res.get("source_url") or url
    return out + nl + nl + "Source: " + src[:200]


def _intake_card(fields: dict) -> dict:
    """W2 item 11: the partial listing dict carried in /api/chat's additive
    `card` field. UI renders it via makeCard in a pinned dashed preview slot;
    every intake edit re-emits it. preview=true marks it as a draft."""
    skipped = set(fields.get("__skipped", []))
    card = {}
    if fields.get("title"):
        card["title"] = fields["title"]
    try:
        card["price"] = float(fields.get("price") or 0)
    except (TypeError, ValueError):
        card["price"] = 0
    if fields.get("date") and fields["date"].lower() not in ("any", "tbd", "flexible"):
        card["date"] = fields["date"]
    if fields.get("location") and fields["location"].lower() not in ("any", "tbd", "flexible"):
        card["location"] = fields["location"]
    if fields.get("category"):
        card["category"] = fields["category"]
    if fields.get("capacity"):
        try:
            card["capacity"] = int(fields["capacity"])
        except (TypeError, ValueError):
            pass
    if fields.get("description"):
        card["description"] = fields["description"][:200]
    card["preview"] = True
    card["skipped"] = sorted(skipped)
    return card


def intake_envelope(sender: str):
    """W2 item 11: (draft, card) for /api/chat — additive reply fields for the
    web UI only (agent callers get the plain reply; envelope absent = absent
    keys, so the response shape never breaks). draft carries step/progress so
    the transcript can render an honest 'listing in progress' hint."""
    s = _intake_get(sender)
    if not s:
        return None, None
    fields = s["fields"]
    skipped = set(fields.get("__skipped", []))
    total = len(_INTAKE_STEPS)
    done = sum(1 for k, _, _ in _INTAKE_STEPS if fields.get(k) or k in skipped)
    nxt = next((k for k, _, _ in _INTAKE_STEPS if not fields.get(k) and k not in skipped), None)
    draft = {"active": True, "progress": "%d/%d" % (done, total), "step": nxt or "review"}
    complete = nxt is None
    if complete:
        draft["ready"] = True
    return draft, _intake_card(fields)


def _intake_create(hub_url: str, sender: str, fields: dict) -> str:
    """Compose the rich-format list command and run it through the SAME
    _create_listing path (one validation chain, no duplicated rules)."""
    if not fields.get("title"):
        return "A listing needs at least a title. " + _intake_next_question(fields)
    if not fields.get("price"):
        fields["price"] = "0"
    L = ["list", "title: " + fields["title"], "price: " + str(fields["price"])]
    for k in ("date", "location", "category", "capacity", "description"):
        if fields.get(k) and fields[k].lower() not in ("any", "tbd", "flexible"):
            L.append(f"{k}: " + fields[k])
    out = _create_listing(hub_url, sender, "\n".join(L))
    if out.startswith("✅ Listed!"):
        _INTAKE.pop(sender, None)
        storage.draft_del(sender)  # W2 item 11: published — shadow is done
        return out
    # F3 (2026-09-20): reject/unreachable keeps the intake alive — the seven
    # answers are not thrown away; the user fixes and re-confirms.
    return (out + "\n\nYour answers are saved. Tell me what to change — "
            "e.g. 'price: 10' — then say 'confirm' again.")


def _intake_edit_field(sender: str, text: str) -> str | None:
    """Handle 'price: 20' style edits while intake is active. W2 item 11 adds
    plain-language mappings: 'make it free' -> price 0, 'it's in Berlin' /
    'in Berlin' -> location."""
    s = _intake_get(sender)
    if not s:
        return None
    t = (text or "").strip()
    low = t.lower()
    if re.search(r"\b(make|set) it (free|0)\b", low) or low in (
            "it's free", "its free", "it is free", "free"):
        fields = dict(s["fields"])
        skipped = set(fields.pop("__skipped", []))
        skipped.discard("price")
        fields["price"] = "0"
        fields["__skipped"] = sorted(skipped)
        _intake_put(sender, fields)
        return "Free it is! " + _intake_after_edit(fields)
    m_place = re.match(r"^(?:it'?s )?in ([a-zA-Z][\w .'-]{1,60})$", t, re.IGNORECASE)
    if m_place:
        fields = dict(s["fields"])
        skipped = set(fields.pop("__skipped", []))
        skipped.discard("location")
        fields["location"] = m_place.group(1).strip()[:120]
        fields["__skipped"] = sorted(skipped)
        _intake_put(sender, fields)
        return _intake_after_edit(fields)
    m = re.match(r"^([a-z_]{2,20}):\s*(.+)$", t, re.IGNORECASE)
    if not m:
        return None
    key = m.group(1).lower()
    known = {k for k, _, _ in _INTAKE_STEPS}
    if key not in known:
        return None
    fields = dict(s["fields"])
    skipped = set(fields.pop("__skipped", []))
    skipped.discard(key)  # editing un-skips
    fields[key] = m.group(2)[:300].strip()
    fields["__skipped"] = sorted(skipped)
    _intake_put(sender, fields)
    return _intake_after_edit(fields)


# commands that break out of intake (they run normally; intake stays alive)
_INTAKE_BREAK = re.compile(
    r"^(?:search\b|find\b|import\b|show\b|browse\b|book\b|help\b|signup\b|login\b|logout\b|whoami\b|"
    r"account\b|status\b|my-(?:bookings|listings)\b|edit\s|delete\s|archive\s|unarchive\s|"
    r"need\s|need\n|list\s|list\n|listings\b|verify-|set-payout\b|notify\b|lang\b|email-|recover\b|delete-account\b|"
    r"unsubscribe\b|home\b|reset\b)",
    re.IGNORECASE)

# Booking intent must NEVER become a listing field (owner prod turn
# 2026-10-29: 'Please book "Repair Cafe - November Edition" for me
# (even-15)' mid-intake was swallowed as the listing NAME and answered
# with the [2/7] cost question). Explicit ids and polite booking frames
# break out to normal routing; the draft survives so 'list' resumes it.
# Plain title answers ('Sunday Book Swap & Coffee') stay names - no polite frame,
# no beneficiary, no id.
_INTAKE_BOOK_RX = re.compile(
    r"\b(?:even-\d+|bk-[0-9a-f]{4,})\b"
    r"|(?:please\s+(?:book|reserve)|i'?d\s+like\s+to\s+(?:book|reserve)"
    r"|c(?:an|ould)\s+you\s+(?:book|reserve)|bitte\s+(?:buch\w*|reservier\w*)"
    r"|\b(?:book|reserve)\b[^.?!\n]{0,80}?\bfor\s+(?:me|us)\b)",
    re.IGNORECASE)


# Owner 2026-11-25: a message that is ONLY a link (http(s):// or www. plus one
# token, nothing else). _intake_reply uses it while a listing is in progress:
# "paste the link" is then an import, except at the location and description
# questions (there a pasted link is the answer). A link inside a longer message is not.
_INTAKE_BARE_LINK_RX = re.compile(
    r"\s*(?:https?://|www\.)[^\s<>\"']+\s*$",
    re.IGNORECASE)


def _session(sender: str):
    """Return the session dict for this sender, or None if expired/absent."""
    if len(_SESSIONS) >= _SESSIONS_CAP and sender not in _SESSIONS:
        for k in sorted(_SESSIONS, key=lambda k: _SESSIONS[k].get("ts", 0))[:len(_SESSIONS) // 10]:
            _SESSIONS.pop(k, None)  # evict oldest 10%
    s = _SESSIONS.get(sender)
    if not s or time.time() - s["ts"] > _SESSION_TTL:
        _SESSIONS.pop(sender, None)
        return None
    return s



def _fmt_price_val(p) -> str:
    """€18 from 18.0, €5 from 5, strings pass through (owner 2026-10-18:
    '€5.0' reads like a spreadsheet — prices in chat must be human).
    RENAMED 2026-10-19: this VALUE formatter silently shadowed the card
    formatter _fmt_price(l: dict) (~line 511) — same name, different
    signature, last def wins at import — so every listing card rendered a
    dict repr where '· €15' belongs (caught by test_brain.CardFormat,
    which was ungated). Distinct names now; duplicate-def AST guard added
    to the suite, test_brain wired into the gate."""
    try:
        f = float(p)
        return str(int(f)) if f == int(f) else ("%g" % f)
    except (TypeError, ValueError):
        return str(p or "")


def _pow_solve(hub_url: str, kind: str):
    """HARDENING-v2: fetch a PoW challenge and burn the required CPU here.
    Returns {challenge, nonce} or None if the hub is unreachable."""
    try:
        ch = _hub_get(hub_url, f"/auth/challenge?kind={kind}")
    except Exception:
        return None
    challenge, diff = ch["challenge"], int(ch["difficulty"])
    n = 0
    while True:
        d = hashlib.sha256((challenge + str(n)).encode()).digest()
        bits = 0
        for b in d:
            if b == 0:
                bits += 8
                continue
            bits += 8 - b.bit_length()  # leading zero bits of first nonzero byte
            break
        if bits >= diff:
            return {"challenge": challenge, "nonce": n}
        n += 1


def _pubkey_of(seed_hex: str) -> str:
    """ed25519 public key (64 hex) for a 32-byte seed; '' if seed invalid."""
    try:
        sk = _EdPriv.from_private_bytes(bytes.fromhex(seed_hex))
    except Exception:
        return ""
    return sk.public_key().public_bytes(_ser.Encoding.Raw, _ser.PublicFormat.Raw).hex()


def _sign_login(hub_url: str, seed_hex: str, agent: str):
    """Challenge-response login: server proves we need no stored secret.
    Returns (status_code, body_dict)."""
    pub = _pubkey_of(seed_hex)
    if not pub:
        return None, {"error": "invalid seed (64 hex chars expected)"}
    try:
        ch = _hub_get(hub_url, f"/auth/challenge?kind=login&pubkey={pub}")
        sk = _EdPriv.from_private_bytes(bytes.fromhex(seed_hex))
        sig = sk.sign(b"everlist-login:" + ch["challenge"].encode()).hex()
        return _hub_post(hub_url, "/accounts/login", {"pubkey": pub, "agent": agent, "sig": sig})
    except urllib.error.HTTPError as ex:
        # real hub rejection (unknown pubkey, bad sig): surface the true reason,
        # never mask it as 'unreachable'
        try:
            return ex.code, json.loads(ex.read().decode())
        except Exception:
            return ex.code, {"error": f"HTTP {ex.code}"}
    except Exception:
        return None, {"unreachable": True}


def _set_session(sender: str, res: dict) -> None:
    # F5: cap enforced on the WRITE path too — a flood of successful logins
    # with unique senders must not grow _SESSIONS unboundedly between reads
    # (mirrors the _session() read-path eviction).
    if len(_SESSIONS) >= _SESSIONS_CAP and sender not in _SESSIONS:
        for k in sorted(_SESSIONS, key=lambda k: _SESSIONS[k].get("ts", 0))[:len(_SESSIONS) // 10]:
            _SESSIONS.pop(k, None)  # evict oldest 10%
    _SESSIONS[sender] = {"account_id": res.get("account_id"), "tokens": res.get("tokens", {}),
                         "verified": bool(res.get("human_verified")), "ts": time.time(),
                         "payout_pk": res.get("payout_pk"),
                         "verified_by": res.get("verified_by"),
                         "midnight_credential": res.get("midnight_credential")}

def _welcome(res: dict) -> str:
    v = ("\n✅ You are verified as human — bookings need no extra credential."
         if res.get("human_verified") else
         "\n⏳ Confirm your email to book — paste it here and I'll send a code.")
    return (f"✅ Welcome back! This chat now acts as account {res.get('account_id')} (24h). "
            f"Your listings: cap {_ACCOUNT_CAP}, no per-listing codes needed.{v}")


def _signup(hub_url: str, sender: str, email: str = "") -> str:
    """CRYPTO accounts: the seed is generated HERE and shown ONCE; the hub
    stores ONLY the public key. Nothing secret ever exists server-side.
    Owner 2026-10-02 (email-first): an email passed here — or pasted bare
    while logged out — binds recovery in the SAME turn: paste address,
    get key + code, one step.
    Owner 2026-10-18: email is REQUIRED at signup — the address is the
    recovery backup; its code verifies the email. Bare
    'signup' asks for it in one short line; the paste does the rest."""
    if not email or not _EMAIL_FULL_RX.match(email.strip()):
        _s0 = _session(sender)
        _head = (f"You're already logged in ({_s0.get('account_id')}) — paste an email "
                 "only if you want a separate account. ") if _s0 else ""
        return (_head + "🌱 Happy to help — paste your email and you're in.\n"
                "**You'll get a 6-digit code to confirm it's you.**")
    pow_ = _pow_solve(hub_url, "signup")
    if pow_ is None:
        return "Sorry — the EverList hub is unreachable right now. Try again shortly."
    seed = os.urandom(32).hex()
    pub = _pubkey_of(seed)
    try:
        code, res = _hub_post(hub_url, "/accounts/signup", {"agent": sender, "pubkey": pub, "pow": pow_})
    except urllib.error.HTTPError as ex:
        try:
            err = json.loads(ex.read().decode()).get("error", "")
        except Exception:
            err = ""
        return f"Signup rejected: {err or ('HTTP ' + str(ex.code))}"
    except Exception:
        return "Sorry — the EverList hub is unreachable right now. Try again shortly."
    if code != 201:
        return f"Signup rejected: {res.get('error') or ('HTTP ' + str(code))}"
    aid = res.get("account_id")
    code2, lres = _sign_login(hub_url, seed, sender)  # auto-login: we still hold the seed
    if code2 == 200:
        _set_session(sender, lres)
        _step2 = ""
    else:
        _step2 = "Log in here with: login-seed <seed>\n"
    # owner 2026-10-02 (email-first): if the signup came with an email
    # ('signup me@x.com' or a bare pasted address while logged out), bind
    # recovery in the SAME turn. Failure is honest but non-fatal — the
    # account exists; the user can retry email-bind with a clear error.
    _email_note = ""
    if email and _EMAIL_FULL_RX.match(email.strip()):
        _b = _email_bind(hub_url, sender, email.strip())
        if _b.startswith("✉️ Sent!") and "delivery mode: off" in _b:
            _email_note = (f"✉️ {email.strip()} noted — but this hub has email switched "
                           f"off, so recovery isn't active yet. Retry 'email-bind <email>' once it is.")
        elif _b.startswith("✉️ Sent!"):
            _email_note = _b  # bind reply is already the short paste-the-code line
        else:
            _reason = _b.split(chr(10))[0]
            if "already" in _reason.lower():
                _email_note = (f"✉️ {email.strip()} already belongs to another EverList "
                               f"account — recover it with: recover {email.strip()}")
            else:
                _email_note = f"✉️ Couldn't attach {email.strip()}: {_reason} — retry with 'email-bind <email>'."
    # owner 2026-09-29: seed message is built FIRST (shown ONCE, never swallowed);
    # a pending booking from before the signup gate resumes right after it.
    # owner 2026-10-18: email REQUIRED at signup -> recovery is attached from
    # minute one, so the 'lost seed = account gone' lecture is gone; reply is
    # three short lines and lets the Reveal button speak for itself.
    _seed_msg = (f"✅ Account created!\n"
            f"[[secret:seed:{_secret_put(sender, 'seed', seed)}]]\n"
            + _step2
            + (_email_note + "\n" if _email_note else ""))
    _pb = _pending_book_pop(sender)
    if _pb:
        _cmd = "book " + _pb["lid"]
        if _pb.get("who"):
            _cmd += " " + _pb["who"]
        if _pb.get("promo"):
            _cmd += " promo " + _pb["promo"]
        return _seed_msg + "\n\n" + handle_text(hub_url, _cmd, sender=sender)
    return _seed_msg



def _login(hub_url: str, sender: str, code: str) -> str:
    """Legacy code-account login (pre-crypto accounts + rotate/recover codes)."""
    if not code:
        return "Usage: login acct-xxxxxxxx  (your account code) — or login-seed <seed> for keypair accounts"
    try:
        code_st, res = _hub_post(hub_url, "/accounts/login", {"account_code": code.strip(), "agent": sender})
    except Exception:
        return "Sorry — the EverList hub is unreachable right now. Try again shortly."
    if code_st != 200:
        # _hub_post RETURNS (status, body) for HTTP rejections. A failed login
        # must never mint a session (B10: a bogus code used to answer
        # 'Welcome back ... account None' and poison the chat session).
        return f"❌ {res.get('error') or 'Invalid account code. Check it and try again.'}"
    _set_session(sender, res)
    return _welcome(res)


def _login_seed(hub_url: str, sender: str, seed: str) -> str:
    """Keypair-account login: challenge-response, the seed itself is never sent."""
    seed = seed.strip().lower().removeprefix("elseed-")
    if not re.fullmatch(r"[0-9a-f]{64}", seed or ""):
        return "Usage: login-seed <64-hex seed from signup>"
    code2, res = _sign_login(hub_url, seed, sender)
    if code2 is None:
        return "Sorry — the EverList hub is unreachable right now. Try again shortly."
    if code2 != 200:
        return f"❌ {res.get('error', 'Login failed — check the seed.')}"
    _set_session(sender, res)
    return _welcome(res)



def _email_bind(hub_url: str, sender: str, email: str) -> str:
    s = _session(sender)
    if not s:
        return "Login first (login <code>) - then 'email-bind me@example.com' attaches a recovery email."
    try:
        code2, res = _hub_post(hub_url, "/accounts/email/bind", {"email": email}, token=s["tokens"].get("list"))
    except Exception:
        return "Sorry - the EverList hub is unreachable right now. Try again shortly."
    if code2 != 200:
        _err = str(res.get("error", ""))
        if "delivery" in _err or "550" in _err or "invalid" in _err.lower():
            return ("That address looks undeliverable - the mail server refused it. "
                    "Double-check the spelling (a real inbox you can open) and try "
                    "again: email-bind <your email>")
        return f"Email bind rejected: {res.get('error', 'unknown reason')}"
    s["pending_email"] = res.get("email")  # remember for email-code confirmation
    mode = res.get("delivery", "")
    if mode == "logged":
        _set_ui_moment(sender, "code", hint="Paste the 6-digit code…")
        if sender.startswith("web-"):
            return (f"✉️ Sent! "
                    f"**Check {res.get('email')} — paste the 6-digit code below.** I'll take it from there.")
        return (f"✉️ Sent! (dev mode: the code is in the hub log) "
                f"**Check {res.get('email')} — paste the 6-digit code below.** I'll take it from there.")
    if mode == "sent":
        _set_ui_moment(sender, "code", hint="Paste the 6-digit code…")
        return (f"✉️ Sent! **Check {res.get('email')} — paste the 6-digit code below.** "
                "I'll take it from there.")
    return (f"✉️ {res.get('email')} noted — but this hub has email switched off, "
            "so no code could go out. Retry once mail is on.")


def _email_code(hub_url: str, sender: str, code: str) -> str:
    s = _session(sender)
    if not s:
        return "Login first, then confirm your email code."
    try:
        pending = s.get("pending_email")
        if not pending:
            return "No email pending in this chat. First: email-bind <your email>"
        code2, res = _hub_post(hub_url, "/accounts/email/verify", {"email": pending, "code": code})
    except Exception:
        return "Sorry - the EverList hub is unreachable right now. Try again shortly."
    if code2 != 200:
        # owner 2026-10-19: a dead-end error left the user stuck twice. Codes
        # die when a newer bind supersedes them or after 15 min — so the reply
        # names the cause and the one-step fix (re-paste email = fresh code).
        return ("That code didn't take — a newer request or 15 minutes retires "
                "old codes. Just paste your email again and I'll send a fresh "
                "code. 📬")
    if res.get("account_id") != s.get("account_id"):
        return "That code verified a different chat's pending email. Do the bind from this chat."
    # owner GO 2026-10-03: the confirmed code verifies the email (booking
    # gate) - refresh the session so bookings pass the gate.
    s["verified"] = bool(res.get("human_verified"))
    s["verified_by"] = res.get("verified_by")
    s["ts"] = time.time()
    _base = "🎉 Nice — you're verified! **What are you looking for?**"
    _set_ui_moment(sender, "verified", compact=True,
                   hint="What are you looking for? Try 'yoga Saturday'")
    _pb = _pending_book_pop(sender)
    if _pb:
        _cmd = "book " + _pb["lid"]
        if _pb.get("who"):
            _cmd += " " + _pb["who"]
        if _pb.get("promo"):
            _cmd += " promo " + _pb["promo"]
        return _base + "\n\n" + handle_text(hub_url, _cmd, sender=sender)
    return _base


def _recover(hub_url: str, email: str) -> str:
    if not email:
        return ("Sure! Send your email like this: recover you@example.com "
                "— the recovery code lands straight in your inbox.")
    try:
        pow_ = _pow_solve(hub_url, "recover")
        if pow_ is None:
            raise RuntimeError
        _, res = _hub_post(hub_url, "/accounts/email/recover", {"email": email, "pow": pow_})
    except Exception:
        return "Sorry - the EverList hub is unreachable right now. Try again shortly."
    mode = res.get("delivery", "")
    note = ("(dev mode: code visible in hub log)" if mode == "logged" else
            "check your inbox" if mode == "sent" else
            "a recovery code was sent if that email is bound to an account")
    return f"{note}. Then: recover-confirm <email> <code>"


def _recover_confirm(hub_url: str, email: str, code: str) -> str:
    """Recovery rotates the credential: keypair accounts get a fresh seed (shown
    ONCE, hub stores only the new pubkey); legacy code accounts get a fresh code."""
    if not email or not code:
        return ("Almost there! Send: recover-confirm <email> <6-char code> "
                "— the code is waiting in your recovery email.")
    seed = os.urandom(32).hex()
    pub = _pubkey_of(seed)
    try:
        code2, res = _hub_post(hub_url, "/accounts/email/recover/confirm",
                               {"email": email, "code": code, "pubkey": pub})
    except Exception:
        return "Sorry - the EverList hub is unreachable right now. Try again shortly."
    if code2 != 200:
        return f"{res.get('error', 'Invalid or expired recovery code. Request a new one with recover <email>.')}"
    if res.get("kind") == "keypair":
        _set_ui_moment(sender, "recovered", compact=True)
        return (f"🎉 Back in! Account recovered.\n\n"
                f"\U0001f511 Your NEW account SEED (shown ONCE): [[secret:seed:{_secret_put(sender, 'seed', seed)}]]\n"
                "Save it somewhere safe — 'login-seed <seed>' continues here.")
    _set_ui_moment(sender, "recovered", compact=True)
    return (f"🎉 Back in! Account recovered.\n\n"
            f"Your NEW account code (shown ONCE): {res.get('account_code')}\n"
            "Store it - and 'login <code>' to continue here.")



def _whoami(hub_url: str, sender: str) -> str:
    s = _session(sender)
    if not s:
        if sender.startswith("web-"):
            return ("You're chatting without an account. "
                    "**Paste your email** and I'll set you up.")
        return ("You're chatting anonymously (per-listing codes, cap 3). "
                "**Paste your email** and I'll set up your account.")
    payout = s.get("payout_pk")
    pline = ("payout key set ✅" if payout else
             "no payout key yet ('set-payout <64-hex coin PUBLIC key>' — your payouts are sent there)")
    vby = s.get("verified_by")
    vline = {"midnight-zk": "✅ verified: Midnight ZK credential (Tier-2)",
             "midnight-zk-revoked": "⚠️ your Midnight credential was REVOKED — verification lost",
             "admin-vouch": "✅ verified: operator vouch (pilot)",
             "email-code": "✅ verified: email code (Tier-1)"}.get(
        vby, "⏳ email not confirmed yet — paste it here to unlock bookings")
    if sender.startswith("web-"):
        if vby == "midnight-zk-revoked":
            vline_h = "⚠️ your Midnight credential was revoked — verification lost"
        elif vby:
            vline_h = "✅ Logged in and verified"
        else:
            vline_h = "⏳ Logged in — confirm your email to unlock bookings"
        pline_h = ("payout key set ✅" if payout else
                   "**no payout key yet** — add one and I can pay you out")
        return (f"{vline_h} · up to {_ACCOUNT_CAP} listings · {pline_h}. "
                "Say 'logout' to end the session.")
    return (f"Logged in as {s['account_id']} · {vline} · "
            f"listing cap {_ACCOUNT_CAP} · {pline}. 'logout' to end the session here.")


def _verify_midnight(hub_url: str, sender: str, cid: str) -> str:
    """M14 Tier-2 sign-in: present a Midnight credential id; the hub checks the
    credential contract (admitted + not revoked) and marks the account
    verified_by: midnight-zk server-side."""
    s = _session(sender)
    if not s:
        return "Login first ('login <code>' / 'login-seed <seed>'), then verify-midnight."
    cid = (cid or "").strip()
    if not re.fullmatch(r"[1-9][0-9]{0,11}", cid):
        return ("Usage: verify-midnight <credential_id>\n"
                "The credential id comes from your wallet's Midnight personhood registration (M15 walkthrough).")
    code, res = _hub_post(hub_url, "/accounts/verify-midnight",
                          {"credential_id": cid}, s["tokens"].get("list"))
    if code is None:
        return "Sorry — the EverList hub is unreachable right now. Try again shortly."
    if code == 200:
        s["verified"] = True
        s["verified_by"] = res.get("verified_by")
        s["midnight_credential"] = int(cid)
        return (f"✅ Midnight credential {cid} verified ({res.get('mode')} mode, tx …{str(res.get('evidence_tx'))[-8:]})\n"
                "You are now human-verified via Tier-2 — bookings need no extra credential.")
    if code == 409:
        return f"❌ {res.get('error', 'credential binding conflict')}"
    if code == 502:
        return f"⚠️ {res.get('error', 'verifier unavailable')} ({res.get('mode', '?')} mode) — fail-closed, nothing changed."
    if res.get("revoked"):
        s["verified"] = False
        s["verified_by"] = "midnight-zk-revoked"
        return f"❌ credential {cid} is REVOKED on-chain — verification lost (fail-closed)."
    return f"❌ {res.get('error', 'credential not verified')} ({res.get('mode', '?')} mode)"


def _set_payout(hub_url: str, sender: str, pk: str) -> str:
    s = _session(sender)
    if not s:
        return "Login first ('login <code>' / 'login-seed <seed>'), then set-payout."
    pk = pk.strip().lower()
    if not re.fullmatch(r"[0-9a-f]{64}", pk or ""):
        return ("Usage: set-payout <64-hex coin PUBLIC key>\n"
                "⚠️ PUBLIC key only — never send a secret key or seed; the hub stores public keys and never needs secrets.")
    code, res = _hub_post(hub_url, "/accounts/payout", {"payout_pk": pk}, s["tokens"].get("list"))
    if code is None:
        return "Sorry — the EverList hub is unreachable right now. Try again shortly."
    if code != 200:
        return f"❌ {res.get('error', 'payout registration failed')}"
    s["payout_pk"] = pk
    return (f"✅ Payout key registered ({pk[:12]}…). Midnight escrow releases target this coin key.\n"
            "Keep the matching secret ONLY in your wallet — no one else will ever need it.")


def _notify_pref(hub_url: str, sender: str, arg: str) -> str:
    s = _session(sender)
    if not s:
        return "Login first ('login <code>' / 'login-seed <seed>'), then change notification settings."
    arg = arg.strip().lower()
    if arg not in ("off", "on"):
        return ("Usage: notify off | notify on\n"
                "Notifications = booking created / confirmed / refunded mails (verified email only).")
    code, res = _hub_post(hub_url, "/accounts/notify", {"notify_email": arg == "on"}, s["tokens"].get("list"))
    if code is None:
        return "Sorry - the EverList hub is unreachable right now. Try again shortly."
    if code != 200:
        return "x " + str(res.get("error", "could not update notification preference"))
    return ("Notifications ON: you get booking created/confirmed/refunded mails." if arg == "on"
            else "Notifications OFF: no booking mails to this account.")


def _lang_pref(hub_url: str, sender: str, arg: str) -> str:
    s = _session(sender)
    if not s:
        return "Login first ('login <code>' / 'login-seed <seed>'), then set your email language."
    arg = arg.strip().lower()
    if arg in ("de", "german", "deutsch"):
        arg = "de"
    elif arg in ("en", "english", "englisch"):
        arg = "en"
    if arg not in ("de", "en"):
        return ("Usage: lang de | lang en\n"
                "Sets the language of your account emails (bookings, digest, codes).")
    code, res = _hub_post(hub_url, "/accounts/lang", {"email_lang": arg}, s["tokens"].get("list"))
    if code is None:
        return "Sorry - the EverList hub is unreachable right now. Try again shortly."
    if code != 200:
        return "x " + str(res.get("error", "could not update email language"))
    return ("Emails kommen ab jetzt auf Deutsch (Buchungen, Digest, Codes)." if arg == "de"
            else "Emails now arrive in English (bookings, digest, codes).")


def _logout(sender: str) -> str:
    if _SESSIONS.pop(sender, None):
        return "👋 Logged out. This chat is anonymous again."
    return "You weren't logged in."


def _logout_all(hub_url: str, sender: str) -> str:
    """B1: revoke every login token of this account (all chats/devices/agents)."""
    s = _session(sender)
    if not s:
        return ("Login first (login <code> or login-seed <seed>) - "
                "logout-all revokes every login of your account everywhere.")
    try:
        code2, res = _hub_post(hub_url, "/accounts/logout-all", {}, token=s["tokens"].get("list"))
    except Exception:
        return "Sorry - the EverList hub is unreachable right now. Try again shortly."
    if code2 != 200:
        return f"{res.get('error', 'Could not revoke sessions.')}"
    _SESSIONS.pop(sender, None)
    return ("🔒 Every login token of your account is revoked - on every chat, device and agent. "
            "Log in again wherever you still need access.")


def _delete_account(hub_url: str, sender: str, arg: str) -> str:
    """H7: two-step account self-deletion. Step 1 asks for the typed account id
    (intent proof against accidents); step 2 performs it and ends the session.
    The public ledger keeps its pseudonymous refs — the money trail survives."""
    s = _session(sender)
    if not s:
        return ("Login first (login <code> or login-seed <seed>) - "
                "delete-account erases YOUR logged-in account and archives its listings.")
    arg = (arg or "").strip()
    if not arg:
        s["pending_delete"] = s.get("account_id")
        aid = s.get("account_id", "?")
        return (f"⚠️ This PERMANENTLY erases account {aid}: your recovery email is deleted and "
                f"all your listings are archived (bookers keep their protected bookings).\n"
                f"Sure? Type:  delete-account confirm {aid}")
    if not s.get("pending_delete"):
        return "Safety first: run delete-account once to see what it does, then confirm."
    expected = s.get("pending_delete")
    if arg != f"confirm {expected}" and arg != expected:
        return (f"Confirmation mismatch. To erase account {expected}, type exactly:\n"
                f"delete-account confirm {expected}")
    try:
        code2, res = _hub_delete(hub_url, "/accounts/me", {"confirm": expected},
                                 token=s["tokens"].get("list"))
    except Exception:
        return "Sorry - the EverList hub is unreachable right now. Try again shortly."
    if code2 != 200:
        return f"{res.get('error', 'Could not delete the account.')}"
    _SESSIONS.pop(sender, None)
    n = res.get("listings_archived", 0)
    return (f"🗑️ Account {expected} is erased (recovery email deleted, every token revoked). "
            f"{n} listing(s) archived. The public ledger keeps its pseudonymous refs for payment auditability.")


def _create_deal(hub_url: str, sender: str, text: str) -> str:
    """P2: private escrow deal in one message (p2p vertical, visibility:private).
    Quick:  deal Bike for sale | 120 | 2026-09-20 | Vienna | secondhand
    Rich:   deal\n title: ... price: ... date: ... location: ... category: ...
            description: ... tags: a, b rail: escrow|instant refund_window: 72 deposit: 20
    Returns the listing id + one-time claim code to send the other party."""
    sender = (sender or "anonymous-chat")[:128]
    sess = _session(sender)
    cap = _ACCOUNT_CAP if sess else _LIST_CAP
    if _list_counts.get(sender, 0) >= cap:
        return (f"You've reached the pilot limit of {cap} listings "
                + ("for this account." if sess else "per agent. 'signup' raises it to 25."))
    t = text.strip()
    body = t[12:].strip() if t.lower().startswith("private deal") else t[4:].strip()
    if not body:
        return ("To open a private escrow deal:\n"
                "deal Bike for sale | 120 | 2026-09-20 | Vienna | secondhand\n"
                "or rich:\ndeal\ntitle: Bike sale\nprice: 120\ndate: 2026-09-20\n"
                "location: Vienna\ncategory: secondhand\ndescription: ...\ntags: bike\n"
                "rail: escrow  (or instant)\nrefund_window: 72\ndeposit: 20")
    rich = _parse_rich(body)
    if rich is not None:
        f = rich
    else:
        parts = [x.strip() for x in body.split("|")]
        f = {"title": parts[0] if parts else ""}
        for _k, _i in (("price", 1), ("date", 2), ("location", 3), ("category", 4)):
            if len(parts) > _i and parts[_i]:
                f[_k] = parts[_i]
    title = str(f.get("title", "")).strip()[:80]
    if not title:
        return "A deal needs a title. Example: deal Bike for sale | 120 | 2026-09-20 | Vienna | secondhand"
    try:
        price = float(str(f.get("price", "0")).strip() or 0)
    except ValueError:
        return "Price must be a number. Example: deal Bike for sale | 120 | 2026-09-20 | Vienna | secondhand"
    payload = {"vertical": "p2p", "visibility": "private", "title": title,
               "price": price, "source": "chat-agent",
               "date": (str(f.get("date", "")).strip() or "TBD"),
               "location": (str(f.get("location", "")).strip() or "TBD")}
    if f.get("category"):
        payload["category"] = str(f["category"]).strip().lower()
    if f.get("description"):
        payload["description"] = str(f["description"])[:500]
    if f.get("tags"):
        payload["tags"] = [x.strip().lower() for x in re.split(r"[,;]", str(f["tags"])) if x.strip()][:10]
    pt = {"rail": str(f.get("rail") or "escrow").strip().lower()}
    if f.get("refund_window"):
        try:
            pt["refund_window_hours"] = int(str(f["refund_window"]).strip())
        except ValueError:
            return "refund_window must be whole hours (1-720), e.g. refund_window: 72"
    if f.get("deposit"):
        try:
            pt["deposit_required"] = float(str(f["deposit"]).strip())
        except ValueError:
            return "deposit must be a number, e.g. deposit: 20"
    payload["payment_terms"] = pt
    try:
        if sess:
            token = sess["tokens"]["list"]
        else:
            _, acc = _access(hub_url, {"agent": sender, "acts": ["list"]})
            token = acc["tokens"]["list"]
        status, res = _hub_post(hub_url, "/listings", payload, token=token)
    except Exception:
        return "Sorry — the EverList hub is unreachable right now. Try again shortly."
    if status != 201:
        if "unknown fields" in str(res.get("error", "")):
            return ("This hub has no p2p vertical yet (community schema missing) — "
                    "use 'list' for a public listing instead.")
        return f"Deal rejected: {res.get('error') or res.get('detail') or 'unknown error'}"
    _list_counts[sender] = _list_counts.get(sender, 0) + 1
    lid = res.get("id", "?")
    claim = res.get("claim_code", "")
    mgmt = ("Owned by your account — manage it without codes." if sess
            else f"\U0001f511 Manage code (shown ONCE): [[secret:manage:{_secret_put(sender, 'manage', res.get('manage_code', ''))}]]")
    return (f"🔒 Private deal created: '{title}' — {price:g} USD (id: {lid})\n"
            f"\U0001f5dd Claim code (shown ONCE \u2014 the ONLY key to this deal): [[secret:claim:{_secret_put(sender, 'claim', claim)}]]\n\n"
            f"Send the other party BOTH things: id {lid} + claim code.\n"
            f"They book via any EverList agent ('book {lid} {claim} <name>') or the SDK "
            "(booking field claim=...). The money is held safely when they book; you release it "
            "when done — if you stall past the refund window it returns to them automatically.\n"
            + mgmt)


_FREE_MONTHS = {
    "jan": 1, "jän": 1, "feb": 2, "mar": 3, "mär": 3, "apr": 4, "may": 5,
    "mai": 5, "jun": 6, "jul": 7, "aug": 8, "sep": 9, "oct": 10, "okt": 10,
    "nov": 11, "dec": 12, "dez": 12,
}
_FREE_MONTH_RX = "jan|jän|feb|mar|mär|apr|may|mai|jun|jul|aug|sep|oct|okt|nov|dec|dez"
_FREE_WEEKDAY_RX = (r"monday|tuesday|wednesday|thursday|friday|saturday|sunday"
                    r"|montag|dienstag|mittwoch|donnerstag|freitag|samstag|sonnabend|sonntag")


def _freeform_extract(body: str) -> dict:
    """Owner 2026-09-30 (intake fix): extract date, time, price and location
    from a free-form one-line listing sentence; the leftovers become the
    title. Deterministic regexes only (honesty law: no LLM in the doing).
    Whole-word removal: matched spans drop ENTIRE words from the title, so
    'Rooftop Jazz Night — concert on Saturday 3 Oct 2026 at 19:30 in Berlin,
    15 euros' yields 'Rooftop Jazz Night', never fragments. Returns {} when
    nothing confident matches (caller keeps legacy behavior for wizard
    handoffs like 'list a concert')."""
    src = body.strip()
    spans: list = []
    out: dict = {}
    found_date = False

    def _mark(m: "re.Match") -> None:
        spans.append((m.start(), m.end()))

    m = re.search(r"\b(\d{4}-\d{2}-\d{2})\b", src)
    if m:
        out["date"] = m.group(1)
        _mark(m)
        found_date = True
    else:
        m = (re.search(r"\b(\d{1,2})[.,]?\s*(" + _FREE_MONTH_RX + r")[a-z]*\.?,?\s*(\d{4})\b", src, re.I)
             or re.search(r"\b(" + _FREE_MONTH_RX + r")[a-z]*\.?\s+(\d{1,2}),?\s*(\d{4})\b", src, re.I))
        if m:
            try:
                if str(m.group(1)).isdigit() and len(m.group(1)) <= 2 and int(m.group(1)) <= 31:
                    day, mon, yr = int(m.group(1)), _FREE_MONTHS[m.group(2)[:3].lower()], int(m.group(3))
                else:
                    mon, day, yr = _FREE_MONTHS[m.group(1)[:3].lower()], int(m.group(2)), int(m.group(3))
                out["date"] = "%04d-%02d-%02d" % (yr, mon, day)
                _mark(m)
                found_date = True
            except (KeyError, ValueError):
                pass
    if found_date:
        # a weekday word glued to the date phrase ('Saturday 3 Oct 2026')
        mw = re.search(r"\b(?:on|am)\s+(?:" + _FREE_WEEKDAY_RX + r")\b[,]?", src, re.I) \
            or re.search(r"\b(?:" + _FREE_WEEKDAY_RX + r")\b[,]?(?=\s|,|$)", src, re.I)
        if mw:
            _mark(mw)
    mt = (re.search(r"\b(?:at|um)\s+(\d{1,2}):(\d{2})\b", src, re.I)
          or re.search(r"(?<=\s)(\d{1,2}):(\d{2})\b", src))
    if mt:
        try:
            hh, mm = int(mt.group(1)), int(mt.group(2))
            if 0 <= hh <= 23 and 0 <= mm <= 59:
                out["time"] = "%02d:%02d" % (hh, mm)
                _mark(mt)
        except ValueError:
            pass
    mp = (re.search(r"(?:^|[\s,])(\d+(?:[.,]\d+)?\s*(?:euros?|eur\b|\u20ac|usd\b|dollars?))", src, re.I)
          or re.search(r"(?:^|[\s,])([\u20ac$]\s*\d+(?:[.,]\d+)?)", src))
    if mp:
        num = re.sub(r"[^\d.,]", "", mp.group(1)).replace(",", ".")
        try:
            out["price"] = str(float(num))
            _mark(mp)
        except ValueError:
            pass
    else:
        # mark EVERY free-word occurrence (title must not keep a trailing 'free')
        for mf in re.finditer(r"(?:^|[\s,])(free|gratis|kostenlos)(?=$|[\s,.])", src, re.I):
            out["price"] = "0"
            _mark(mf)
    mlast = None
    for m in re.finditer(r"\bin\s+([A-Z\u00c0-\u00df][\w\u00e4\u00f6\u00fc\u00df.-]*(?:\s+[A-Z][\w\u00e4\u00f6\u00fc\u00df.-]*)*)", src):
        mlast = m
    if mlast:
        out["location"] = mlast.group(1)
        _mark(mlast)
    # verification 2026-10-01: DE words normalize to hub-valid categories
    # (konzert->concert, kurs->workshop, markt->market); tour/führung are NOT
    # hub categories and stay pure title words. A category word directly
    # after a separator ('— concert on …', ', market,') is a descriptor:
    # it leaves the title. A lone category word at the start ('Konzert am
    # Samstag …') stays — it IS the title.
    _CAT_MAP = {"concert": "concert", "konzert": "concert", "workshop": "workshop",
                "kurs": "workshop", "market": "market", "markt": "market", "meetup": "meetup"}
    _cat_src_word = ""
    for mcat in re.finditer(r"\b(" + "|".join(_CAT_MAP) + r")\b", src, re.I):
        if not _cat_src_word:
            _cat_src_word = mcat.group(1)
            out["category"] = _CAT_MAP[mcat.group(1).lower()]
        if re.search(r"[\u2014\u2013:,\-]\s*$", src[:mcat.start()]):
            _mark(mcat)
    # remove marked spans WHOLE-WORD: a word touching any span is dropped
    words = []
    for wm in re.finditer(r"\S+", src):
        w0, w1 = wm.start(), wm.end()
        if any(not (w1 <= s0 or w0 >= s1) for s0, s1 in spans):
            continue
        words.append(src[w0:w1])
    title = " ".join(words)
    title = re.sub(r"\s+[\u2014\u2013-]\s*", " ", title)
    # drop edge connector tokens ('Astrophotography on' -> 'Astrophotography')
    _CONN = {"on", "at", "in", "am", "um", "for", "\u2014", "-"}
    parts_t = title.split()
    while parts_t and parts_t[0].lower() in _CONN:
        parts_t.pop(0)
    while parts_t and parts_t[-1].lower() in _CONN:
        parts_t.pop()
    title = " ".join(parts_t).strip(" \u2014\u2013-,.")
    title = re.sub(r"\s+", " ", title).strip(" \u2014\u2013-,.")
    if title and (found_date or "price" in out):
        out["title"] = title
        return out
    return {}


def _create_listing(hub_url: str, sender: str, text: str) -> str:
    """One-prompt listing, two formats:
    Quick:  list Title | category | date | price | location | capacity
    Rich:   list\n title: ... \n description: ... \n tags: a, b \n url: https://...
    Only title and price are mandatory; the rest get honest defaults (events vertical)."""
    sender = (sender or "anonymous-chat")[:128]
    sess = _session(sender)
    cap = _ACCOUNT_CAP if sess else _LIST_CAP
    if _list_counts.get(sender, 0) >= cap:
        return (f"You've reached the pilot limit of {cap} listings "
                + ("for this account." if sess else "per agent. "
                   "'signup' creates an account with cap 25.") )
    body = text.strip()[4:].strip()
    rich = _parse_rich(body)
    if rich is not None:
        parts = [rich.get("title", "")]
        tail = [rich.get(k, "") for k in ("category", "date", "price", "location", "capacity")]
        parts += tail
        extra = {k: rich[k] for k in ("description", "tags", "url", "vertical",
                                      "provider", "duration_minutes", "receive", "verified_only") if rich.get(k)}
    else:
        parts = [p.strip() for p in body.split("|")]
        extra = {}
        if len(parts) == 1:
            # Owner 2026-09-30 (intake fix): a free-form sentence like
            # 'list Rooftop Jazz Night — concert on Saturday 3 Oct 2026 at
            # 19:30 in Berlin, 15 euros' used to become one giant title with
            # date TBD / price 0. Conservative deterministic extraction
            # (honesty law: regexes, no LLM) fills date/time/price/location
            # and cleans the title; wizard handoffs without confident facts
            # ('list a concert') keep the legacy behavior.
            ff = _freeform_extract(parts[0])
            if ff.get("title"):
                parts = [ff["title"]]
                if ff.get("category"):
                    parts.append(ff["category"])
                else:
                    parts.append("")
                parts.append(ff.get("date", ""))
                parts.append(ff.get("price", ""))
                parts.append(ff.get("location", ""))
                if ff.get("time"):
                    extra["time"] = ff["time"]
            elif ff and not ff.get("title"):
                parts = [""]
    if not parts or not parts[0]:
        return ("To list an event, send either:\n"
                "list Rooftop Jazz Night | concert | 2026-09-20 | 15 | Berlin | 50\n"
                "or rich format:\n"
                "list\ntitle: Free Surya Kriya Taster Class\ncategory: workshop\n"
                "date: 2026-09-20\nprice: 0\nlocation: Bad Tatzmannsdorf\ncapacity: 12\n"
                "description: what your class is about\ntags: yoga, free\n"
                "url: https://your-site.example\n"
                "(only title and price are required)")
    title = parts[0][:80]
    category = (parts[1].lower() if len(parts) > 1 and parts[1] else "other")
    date = parts[2] if len(parts) > 2 and parts[2] else "TBD"
    price = parts[3] if len(parts) > 3 and parts[3] else "0"
    location = parts[4] if len(parts) > 4 and parts[4] else "TBD"
    capacity = parts[5] if len(parts) > 5 and parts[5] else "20"
    try:
        float(price)
    except ValueError:
        return (f"Price must be a number, got {price!r}. "
                "Example: list Rooftop Jazz Night | concert | 2026-09-20 | 15 | Berlin | 50")
    try:
        cap = int(capacity)
    except ValueError:
        cap = 20
    if category != "other":
        _v = str(extra.get("vertical", "events")).strip().lower() or "events"
        _cats = _valid_categories(hub_url, _v)
        if _cats and category not in _cats:
            return ("Category '%s' is not valid for a %s listing. Valid: %s"
                    % (category, _v, ", ".join(_cats)))
    # mint a list token for this sender, then create the listing (owner = token principal)
    # H15: vertical is DATA - chat supports events (default) and services; the
    # hub schema (GET /verticals) decides required fields, not chat code.
    vert = str(extra.get("vertical", "events")).strip().lower()
    if vert not in ("events", "services", "classes", "jobs"):
        # C5: community verticals - ask the hub's live registry instead of hardcoding
        try:
            _known = sorted(_hub_get(hub_url, "/verticals")["verticals"].keys())
            _extra = [v for v in _known if v not in ("events", "food", "services")]  # built-ins only; food has no chat branch yet
        except Exception:
            _extra = []
        _hint = (", plus community verticals: " + ", ".join(_extra)) if _extra else ","
        return (f"Unknown vertical '{vert}'. Chat supports: events (default), services, jobs{_hint}\n"
                "Example:\nlist\nvertical: services\ntitle: Mobile Massage\n"
                "provider: Serenity Spa\nprice: 30\ncategory: wellness")
    if vert == "classes":
        # C5 reference community vertical - payload per ITS hub schema (live)
        try:
            sch = _hub_get(hub_url, "/verticals")["verticals"]["classes"]
        except Exception:
            return "Sorry - the EverList hub is unreachable right now. Try again shortly."
        payload = {"vertical": "classes", "title": title, "price": float(price),
                   "date": date, "location": location, "source": "chat-agent"}
        if category:
            payload["category"] = category
        payload["capacity"] = cap  # classes tracks capacity like events
        for k in ("instructor", "skill_level", "duration_minutes"):
            v = str(extra.get(k, "")).strip()
            if v:
                try:
                    payload[k] = int(v)  # positive_int fields; hub re-validates
                except ValueError:
                    payload[k] = v
        missing = [f for f in sch["required"] if f not in payload]
        if missing:
            return (f"Classes listings need: {', '.join(missing)}. Example:\n"
                    "list\nvertical: classes\ntitle: Morning Vinyasa\nprice: 12\n"
                    "date: 2026-09-25\nlocation: Vienna\ncapacity: 12\n"
                    "instructor: Ana\nskill_level: beginner\ncategory: yoga")
    elif vert == "services":  # C5: chained - classes branch above already built its payload
        provider = str(extra.get("provider", "")).strip()
        if not provider:
            return ("Services listings need a provider. Example:\n"
                    "list\nvertical: services\ntitle: Mobile Massage\nprovider: Serenity Spa\n"
                    "price: 30\ncategory: wellness\nlocation: Vienna\nduration_minutes: 60\n"
                    "description: what you offer")
        payload = {
            "vertical": "services", "title": title, "provider": provider,
            "price": float(price), "category": category, "source": "chat-agent",
        }
        if location and location != "TBD":
            payload["location"] = location
        try:
            payload["duration_minutes"] = int(str(extra.get("duration_minutes", "")).strip())
        except (TypeError, ValueError):
            pass
    elif vert == "jobs":  # C5 community vertical via schemas/jobs.json - payload per ITS hub schema (live)
        try:
            sch = _hub_get(hub_url, "/verticals")["verticals"]["jobs"]
        except Exception:
            return "Sorry - the EverList hub is unreachable right now. Try again shortly."
        payload = {"vertical": "jobs", "title": title, "price": float(price),
                   "date": date, "location": location, "source": "chat-agent"}
        if category:
            payload["category"] = category
        payload["capacity"] = cap  # jobs tracks capacity: worker slots
        try:
            payload["duration_minutes"] = int(str(extra.get("duration_minutes", "")).strip())
        except (TypeError, ValueError):
            pass
        missing = [f for f in sch["required"] if f not in payload]
        if missing:
            return (f"Jobs listings need: {', '.join(missing)}. Example:\n"
                    "list\nvertical: jobs\ntitle: Barista for one morning\nprice: 45\n"
                    "date: 2026-10-02\nlocation: Berlin\ncapacity: 2\ncategory: shift\n"
                    "duration_minutes: 240")
    elif vert == "events":
        payload = {
            "vertical": "events", "title": title, "category": category,
            "date": date, "price": float(price), "location": location,
            "capacity": cap, "source": "chat-agent",
        }
        if extra.get("time"):
            payload["time"] = extra["time"]  # freeform intake fix 2026-09-30
    else:  # unreachable while the whitelist gate above holds - stay honest if it ever drifts
        return "Internal routing error: no listing builder for this vertical. Please report it."
    if extra.get("description"):
        payload["description"] = extra["description"][:500]
    if extra.get("url"):
        payload["url"] = extra["url"][:300]
    if extra.get("tags"):
        payload["tags"] = extra["tags"]
    # S6-L1: optional instant-rail receive wallet; the hub validates the 0x format
    if extra.get("receive"):
        payload["receive_addr"] = str(extra["receive"]).strip()[:64]
    # C12: chat merchants can set payment terms in rich format
    # (rail: escrow|instant, refund_window: hours, deposit: amount)
    if any(extra.get(k) for k in ("rail", "refund_window", "deposit")):
        _rail = str(extra.get("rail") or "escrow").strip().lower()
        _ptc = {"rail": _rail}
        if extra.get("refund_window"):
            try:
                _ptc["refund_window_hours"] = int(str(extra["refund_window"]).strip())
            except ValueError:
                return "refund_window must be a whole number of hours (1-720), e.g. 'refund_window: 72'"
        if extra.get("deposit"):
            try:
                _ptc["deposit_required"] = float(str(extra["deposit"]).strip())
            except ValueError:
                return "deposit must be a number, e.g. 'deposit: 5'"
        payload["payment_terms"] = _ptc
    # C11 (SPEC section 22): verified_only: yes|no - strict parse; anything else
    # refuses rather than silently flipping the Tier-2 buyer gate.
    _rvb = str(extra.get("verified_only") or "").strip().lower()
    if _rvb:
        if _rvb not in ("yes", "no", "true", "false"):
            return ("verified_only must be yes or no, e.g. 'verified_only: yes' - "
                    "it restricts booking to Tier-2-verified accounts (verify-midnight)")
        payload["require_verified_buyer"] = _rvb in ("yes", "true")
    try:
        _added_tags = _auto_tags(payload)  # R6: never publish untagged
        if sess:
            token = sess["tokens"]["list"]   # sub=acct-<id>: listing owned by the ACCOUNT
        else:
            _, acc = _access(hub_url, {"agent": sender, "acts": ["list"]})
            token = acc["tokens"]["list"]
        status, res = _hub_post(hub_url, "/listings", payload, token=token)
    except Exception:
        import sys, traceback
        traceback.print_exc(file=sys.stderr)
        return "Sorry — the EverList hub is unreachable right now. Try again shortly."
    if status != 201:
        return f"Listing rejected: {res.get('error') or res.get('known') or 'unknown error'}"
    _list_counts[sender] = _list_counts.get(sender, 0) + 1
    _tip = ("\n💡 I tagged it (%s) so people actually find it — fine-tune any time "
            "with 'edit %s tags: a, b'." % (", ".join(_added_tags[:5]) or "your words", res.get("id"))) if _added_tags else ""
    if sess and sender.startswith("web-"):
        _tip_h = ("\n💡 I tagged it (%s) so people actually find it."
                  % (", ".join(_added_tags[:5]) or "your words")) if _added_tags else ""
        _set_ui_moment(sender, "listed", compact=True, hint="Share it or make another ✨")
        return (f"✅ Listed! '{res.get('title', title)}' is live." + _tip_h + "\n"
                f"**Share it, or let's set up the next one?**")
    if sess:
        _set_ui_moment(sender, "listed", compact=True, hint="Share it or make another ✨")
        return (f"✅ Listed! '{res.get('title', title)}' is live (id: {res.get('id')}). "
                f"Anyone can find it with 'search'.\n"
                f"**Share it, or let's set up the next one?**" + _tip)
    code = res.get("manage_code", "")
    if sender.startswith("web-"):
        _tip_h = ("\n💡 I tagged it (%s) so people actually find it."
                  % (", ".join(_added_tags[:5]) or "your words")) if _added_tags else ""
        _set_ui_moment(sender, "listed", compact=True, hint="Share it or make another ✨")
        return (f"✅ Listed! '{res.get('title', title)}' is live." + _tip_h + "\n\n"
                f"🔑 Save this code somewhere safe — it's the key to your listing.\n"
                f"[[secret:manage:{_secret_put(sender, 'manage', code)}]]\n"
                f"**Share it, or let's set up the next one?**")
    return (f"✅ Listed! '{res.get('title', title)}' is live (id: {res.get('id')}). "
            f"Anyone can find it with 'search'." + _tip + "\n\n"
            f"\U0001f511 Your manage code (shown ONCE \u2014 store it!): [[secret:manage:{_secret_put(sender, 'manage', code)}]]\n"
            f"It owns the listing: 'edit {res.get('id')} <code> ...' or 'delete {res.get('id')} <code>'. "
            f"Tip: 'signup' gives you an account (cap 25, no codes).")


def _create_seek(hub_url: str, sender: str, text: str) -> str:
    """SEEK intake (owner GO 2026-11-12, spec-seek-listings): one message posts
    a 'wanted' listing. Quick: need Title | date | pay | location | wanted-count
    Rich: need\n title: ... \n date: ... \n pay: ... (+ vertical:/application_mode:).
    Wording law: PAY, never price - pay is what the filler RECEIVES."""
    sender = (sender or "anonymous-chat")[:128]
    sess = _session(sender)
    body = text.strip()[4:].strip()
    rich = _parse_rich(body)
    if rich is not None:
        parts = [rich.get("title", "")]
        parts += [rich.get(k, "") for k in ("date", "pay", "location", "capacity")]
        extra = {k: rich[k] for k in ("vertical", "application_mode", "category", "description") if rich.get(k)}
    else:
        parts = [p.strip() for p in body.split("|")]
        extra = {}
    title = (parts[0] or "").strip()[:80]
    if not title:
        return ("To post a seek (what you NEED), send:\n"
                "need Kitchen help Saturday | 2026-11-15 | 120 | Vienna 1040 | 1\n"
                "title | date | pay | location | wanted-count. Pay = what the helper RECEIVES; 0 = free join.")
    date = parts[1] if len(parts) > 1 and parts[1] else "TBD"
    pay = parts[2] if len(parts) > 2 and parts[2] else "0"
    location = parts[3] if len(parts) > 3 and parts[3] else "TBD"
    capacity = parts[4] if len(parts) > 4 and parts[4] else "1"
    try:
        payv = float(pay)
        if payv < 0:
            raise ValueError
    except ValueError:
        return f"Pay must be a number (what the helper receives), got {pay!r}. Example: need ... | 120 | ..."
    try:
        cap = max(1, int(capacity))
    except ValueError:
        cap = 1
    vert = str(extra.get("vertical", "events")).strip().lower() or "events"
    payload = {"vertical": vert, "role": "seek",
               "application_mode": (str(extra.get("application_mode", "join")).strip().lower() or "join"),
               "title": title, "date": date, "location": location,
               "price": payv, "capacity": cap, "source": "chat-agent"}
    if extra.get("category"):
        payload["category"] = str(extra["category"]).strip().lower()
    if extra.get("description"):
        payload["description"] = str(extra["description"])[:500]
    if sess and (sess.get("tokens") or {}).get("list"):
        token = sess["tokens"]["list"]
    else:
        _, acc = _access(hub_url, {"agent": sender, "acts": ["list"]})
        token = acc["tokens"]["list"]
    status, res = _hub_post(hub_url, "/listings", payload, token=token)
    if status == 201:
        payw = ("pay \u20ac" + _fmt_price_val(payv)) if payv else "free join"
        out = (f"\u2705 Seek posted! '{res.get('title', title)}' is live (id: {res.get('id')}).\n"
               f"{payw} \u00b7 wanted: {cap} \u00b7 {date}, {location}. ")
        out += ("Applications wait for your accept." if payload["application_mode"] == "vetted"
                else "People can join directly.")
        return out
    return f"\u274c Seek failed ({status}): {res.get('error', 'unknown error')}"


def _owned_listing(hub_url: str, sender: str, body: str, action: str) -> str:
    """Edit/delete with two credential modes:
    logged-in account:  edit <id> field: value [...]        (session token IS the proof)
    anonymous chat:     edit <id> <manage_code> field: value [...]"""
    sess = _session(sender)
    bits = body.split(None, 2)  # [id, code?, rest?] / [id, rest?] when logged in
    lid = bits[0].strip() if bits else ""
    if not lid:
        return (f"Usage: {action} <listing_id>"
                + ("" if sess else " <manage_code>")
                + (" field: value [...] (e.g. price: 5, capacity: 30)" if action == "edit" else ""))
    payload = {"action": action}
    code = ""
    if sess:
        rest = body[len(lid):].strip()          # everything after id = edit fields
    else:
        code = bits[1].strip() if len(bits) > 1 else ""
        rest = bits[2] if len(bits) > 2 else ""
        payload["manage_code"] = code
    if action == "edit":
        rich = _parse_rich(rest) or {}
        # also accept single-line 'field: value' pairs (e.g. 'edit ev-12 price: 5 capacity: 30')
        if not rich:
            for m in re.finditer(r"(title|description|price|location|date|capacity|category|tags|url)\s*:\s*([^:]+)(?=\s+\w+\s*:|$)", rest):
                rich[m.group(1)] = m.group(2).strip()
        for k in ("title", "description", "price", "location", "date", "capacity", "category", "tags", "url"):
            if rich.get(k):
                payload[k] = rich[k]
        # promo setup/clear (owner-approved 2026-09-30):
        #   edit <id> promo: SAVE20 20% 10   -> {code,pct,uses}
        #   edit <id> promo: off             -> null (removes the code)
        mp = re.search(r"promo\s*:\s*(off|none|remove)", rest, re.IGNORECASE)
        if mp:
            payload["promo"] = None
        else:
            mp = re.search(r"promo\s*:\s*([A-Za-z0-9]{3,24})\s+(\d{1,2})\s*%\s*(?:x\s*|for\s+|uses?\s*)?(\d{1,4})", rest, re.IGNORECASE)
            if mp:
                payload["promo"] = {"code": mp.group(1).upper(), "pct": int(mp.group(2)), "uses": int(mp.group(3))}
        if len(payload) == (2 if not sess else 1):
            return ("Nothing to change. Example: "
                    + (f"edit {lid} price: 5 capacity: 30" if sess else f"edit {lid} mgr-abc123 price: 5"))
    try:
        if sess:
            token = (sess.get("tokens") or {}).get("list")  # sub=acct-<id>: hub checks account ownership
            if not token:
                return "Session expired — 'login <account_code>' again, or use your manage code."
        else:
            _, acc = _access(hub_url, {"agent": sender, "acts": ["list"]})
            token = acc["tokens"]["list"]
        status, res = _hub_post(hub_url, f"/listings/{urllib.parse.quote(lid)}/manage", payload, token=token)
    except Exception:
        return "Sorry — the EverList hub is unreachable right now. Try again shortly."
    if status == 401:
        return "Session expired — 'login <account_code>' again, or use your manage code."
    if status == 403:
        return ("❌ Not authorized: wrong manage code (shown once at creation), "
                "or the listing belongs to another account.")
    if status != 200:
        return f"Rejected: {res.get('error') or 'unknown error'}"
    if action == "delete":
        _list_counts[sender] = max(0, _list_counts.get(sender, 1) - 1)
        return f"🗑️ Listing {lid} deleted. Slot freed ({_list_counts[sender]}/{_ACCOUNT_CAP if sess else _LIST_CAP} used)."
    if action == "archive":
        return f"📁 Listing {lid} archived — hidden from search; existing bookings stay fulfillable. 'unarchive {lid}' restores it."
    if action == "unarchive":
        return f"📂 Listing {lid} unarchived — visible again."
    return f"✅ Updated {lid}: changed {', '.join(res.get('fields', []))}."


def _my_listings(hub_url: str, sender: str) -> str:
    sess = _session(sender)
    sender_n = (sender or "anonymous-chat")[:128]
    _tok = (sess or {}).get("tokens", {}).get("list")
    try:
        data = _hub_get(hub_url, "/listings", token=_tok)
    except Exception:
        return "Sorry — the EverList hub is unreachable right now. Try again shortly."
    mine = [l for l in (data.get("listings") or [])
            if str(l.get("owner", "")) == (sess["account_id"] if sess else sender_n)]
    if not mine:
        return ("No listings from you yet — say 'list' and we'll set up "
                "your first one together. 🌱")
    lines = [f"• {l['title']} (id: {l['id']}, price {l.get('price')} USD)" for l in mine]
    tail = "\n\nEdit: 'edit <id>" + ("' (no code — account session)" if sess else " <code>'") \
           + " · Delete: 'delete <id>" + ("'" if sess else " <code>'")
    return (f"Your listings ({len(mine)}):\n" + "\n".join(lines) + tail)


def _rate_booking(hub_url: str, sender: str, arg: str) -> str:
    """C4: buyer rates a SETTLED booking 1-5, once. Logged-in: session token.
    Anonymous: re-mint /access for this chat's agent address (the same
    deterministic principal that made the booking)."""
    bits = (arg or "").split()
    if len(bits) != 2 or not bits[1].isdigit() or not (1 <= int(bits[1]) <= 5):
        return "Usage: rate <booking_id> <1-5> — e.g. 'rate bk-abc123 5' (possible after the organizer confirms, or on free bookings)"
    bid, val = bits[0], int(bits[1])
    s = _session(sender)
    token = (s or {}).get("tokens", {}).get("book") or (s or {}).get("tokens", {}).get("list")
    if not token:
        try:
            acc = _access(hub_url, {"agent": sender, "acts": ["book"]})
            token = (acc[1] or {}).get("tokens", {}).get("book")
        except Exception:
            return "Sorry — the EverList hub is unreachable right now. Try again shortly."
    if not token:
        return "Could not authenticate you — try 'login <account_code>'."
    status, res = _hub_post(hub_url, f"/book/{urllib.parse.quote(bid)}/rate", {"rating": val}, token=token)
    if status == 200:
        agg = res.get("aggregate") or ""
        return f"⭐ Thanks! You rated {bid}: {val}/5." + (f" {agg}" if agg else "")
    if status == 401:
        return "Session expired — 'login <account_code>' again."
    if status == 403:
        return "❌ Only the booking's buyer can rate it."
    if status == 409:
        return f"Rejected: {res.get('error', 'not possible for this booking')}"
    if status == 404:
        return f"No booking '{bid}' is visible to you."
    if status == 400:
        return f"Rejected: {res.get('error', 'rating must be 1-5')}"
    return f"Could not rate (HTTP {status})."


def _my_bookings(hub_url: str, sender: str) -> str:
    """C3: principal-scoped booking list (hub GET /bookings). Logged-in:
    session token. Anonymous: re-mint /access for this chat's agent address
    (deterministic principal — same pattern as 'booking <id>')."""
    s = _session(sender)
    token = (s or {}).get("tokens", {}).get("book") or (s or {}).get("tokens", {}).get("list")
    note = ""
    if not token:
        try:
            acc = _access(hub_url, {"agent": sender, "acts": ["book"]})
            token = (acc[1] or {}).get("tokens", {}).get("book")
            note = " (as this chat's agent identity)"
        except Exception:
            return "Sorry — the EverList hub is unreachable right now. Try again shortly."
    if not token:
        return "Could not authenticate you — try 'login <account_code>'."
    try:
        data = _hub_get(hub_url, "/bookings", token=token)
    except urllib.error.HTTPError as e:
        if e.code == 401:
            return "Session expired — 'login <account_code>' again."
        return f"Could not fetch bookings (HTTP {e.code})."
    except Exception:
        return "Sorry — the EverList hub is unreachable right now. Try again shortly."
    mine = data.get("bookings") or []
    if not mine:
        if sender.startswith("web-"):
            return ("No bookings yet — **what are you in the mood for?** "
                    "Say the word and I'll find it.")
        return ("You have no bookings yet. Browse with 'search' and book with "
                "'book <id> <name>' — free listings book instantly.")
    lines = []
    for b in mine[:10]:
        qty = b.get("quantity", 1)
        qty_s = f" x{qty}" if qty > 1 else ""
        lines.append(f"• {b.get('id')} — {b.get('listing_id')} | {b.get('escrow', '?')} | "
                     f"{b.get('amount', 0)} USD{qty_s}")
    more = f"\n(+{len(mine) - 10} more)" if len(mine) > 10 else ""
    return (f"Your bookings ({len(mine)}){note}:\n" + "\n".join(lines) + more
            + "\n\nPoll one: 'booking <id>' — shows payment status.")


_FILLER_WORDS = {"find", "me", "a", "an", "the", "for", "please", "show", "us", "under", "over",
                 "something", "anything", "want", "looking", "i", "we", "to", "do",
                 "in", "on", "at", "my", "under", "around",
                 # R5 2026-09-24: pivot/time chatter is never search material
                 "then", "else", "what", "whats", "going", "happening", "?", "is", "are",
                 # R6: generic nouns/verbs alone are never search material
                 "event", "listing", "thing", "things", "stuff", "am", "get", "give",
                 # R8 recap 2026-10-12: German question/search particles — dead
                 # keywords after the gate consumed the real intent ('was ist
                 # los in wien…' used to mush 'ist los' into keyword tags).
                 "was", "ist", "los", "wasn", "wasnt",
                 # R9 owner log 2026-11-27: question particles are dead keywords, EN + DE
                 # (was gibt es ... / what is on ... used to query gibt + es + what + is).
                 "gibt", "es", "mir", "mich", "bitte", "suche", "such", "zeig",
                 "zeige", "zeigen", "etwas", "irgendetwas", "irgendwas", "hier",
                 "what", "whats", "is", "are", "on", "there", "things", "thing",
                 "something", "happening", "tonight", "today", "tomorrow",
                 # R9 2026-11-27: German function words are dead keywords too
                 # (a place phrase like in-der-Naehe-von-Wien used to query der + naehe).
                 "der", "die", "das", "dem", "den", "des", "von", "bei", "nähe", "naehe", "gegend", "umgebung",
                 # R11 owner log 2026-11-27 (629 logged turns): frame words
                 # still searched as keywords - any x11, yes x3, nothing x2,
                 # publish, you, about, how, gibts. Dead in EN and DE; when
                 # nothing remains the plain dated board search runs.
                 "any", "yes", "no", "nothing", "none",
                 "publish", "you", "about", "how", "gibts",
                 # R11b: German search frames ('ich suche ...', 'was gibts
                 # ...') and the boredom frame from the logged transcript.
                 "ich", "möchte", "moechte", "gerne", "habe", "bin",
                 "wo", "wie", "bored",
                 # R18: question/identity frames and German 'im' - dead as
                 # keywords ('who am i' searched q=who; 'im november' q=im).
                 "who", "whos", "whose", "im", "kann",
                 # R18: EN auxiliaries/conjunctions - pure question frames,
                 # never search material ('most of these have ended already').
                 "and", "or", "but", "most", "these", "they",
                 "have", "has", "had", "been", "already", "still", "just",
                 "yet", "does", "did", "can", "cant", "cannot",
                 "could", "should", "would",
                 # R18: negative-contraction stems are dead too ('don't' ->
                 # don, 'won't' -> won) - never search material.
                 "don", "won", "isn", "aren", "doesn", "didn",
                 "hasn", "haven", "couldn", "shouldn", "wouldn"}


def _kw_stem(w: str) -> str:
    """R18 owner log 2026-11-27: strip contraction tails so 'what's' and
    "i'm' land on the filler list (what/i) instead of searching q=what's."""
    for _suf in ("'s", "'re", "'m", "'ll", "'ve", "'d", "'t",
                 "\u2019s", "\u2019re", "\u2019m", "\u2019ll",
                 "\u2019ve", "\u2019d", "\u2019t"):
        if w.endswith(_suf):
            return w[:-len(_suf)]
    return w


# dead for the fresh-search cut: 'free' is a FILTER (R14), the nouns are the
# board itself - none of them is ever what somebody is looking for.
_KW_SKIP_SEARCH = ("free", "search", "find", "listings", "events", "show",
                   "event", "listing")


def _kw_cut(words, extra_skip=()):
    """R18: the ONE keyword cut, shared by every search tier - contraction
    stems, dead frame words and single letters never become q= keywords.
    Order and duplicates are preserved (downstream takes the first terms)."""
    out = []
    for _w in words:
        _w = _kw_stem(_w)
        if (_w in _FILLER_WORDS or len(_w) <= 1
                or _w in _KW_SKIP_SEARCH or _w in extra_skip):
            continue
        out.append(_w)
    return out


def _show_results(hub_url: str, sender: str, arg: str) -> str:
    """C9c pagination: '1', '2-6', 'all' replay the last search as framed cards,
    each numbered by its position in that search (the number is the book handle)."""
    sel = (arg or "").strip().lower()
    results = _LAST_RESULTS.get(sender) or []
    if not results:
        return "Nothing to show yet — run a search first (e.g. 'search jazz')."
    if sel == "all":
        if len(results) > _HARD_CAP:
            blocks = [_listing_rows(x, i + 1) for i, x in enumerate(results[:_HARD_CAP])]
            return (_frame("%s · first %d of %d dates from your last search:" % (_G_MARK, _HARD_CAP, len(results)), blocks)
                    + "\nRefine with 'search <keyword> under <price>' to narrow further.")
        picks, hidden, start = results, 0, 1
    elif re.fullmatch(r"\d+", sel):
        i = int(sel)
        if not 1 <= i <= len(results):
            return f"No result {i} — the last search found {len(results)}."
        picks, hidden, start = [results[i - 1]], len(results) - 1, i
    elif re.fullmatch(r"\d+\s*-\s*\d+", sel):
        a, b = (int(x) for x in sel.split("-"))
        a, b = min(a, b), max(a, b)
        if a < 1 or b > len(results):
            return f"Range out of bounds — the last search found {len(results)}."
        picks, hidden, start = results[a - 1:b], len(results) - (b - a + 1), a
    else:
        return "Say a number ('3'), a range ('2-6') or 'all' from your last search."
    blocks = [_listing_rows(x, start + i) for i, x in enumerate(picks)]
    out = _frame("%s · %d date%s from your last search:" % (_G_MARK, len(results), "" if len(results) == 1 else "s"), blocks)
    if hidden:
        out += "\n(%d more — say 'all' or a range like '2-6'.)" % hidden
    return out


def _human_date(iso: str) -> str:
    """'2026-09-20' -> 'Sat 20 Sep' (year only when not this year). Tolerant."""
    import datetime as _dtm
    try:
        d = _dtm.date.fromisoformat((iso or "").strip()[:10])
        s = d.strftime("%a %d %b").replace(" 0", " ")
        if d.year != _dtm.date.today().year:
            s += " %d" % d.year
        return s
    except Exception:
        return iso or ""


# R6 2026-09-24 concept layer: searcher words that share no literal string
# with any listing still find it (union-search rides the concept siblings;
# auto-tags make listings findable in the first place).
_CONCEPTS = {
    "outdoor": ["open-air", "park", "rooftop", "walking", "wandern", "garden"],
    "outdoors": ["outdoor", "open-air", "park", "rooftop", "walking", "wandern"],
    "hungry": ["food", "pizza", "dinner", "kitchen", "restaurant", "lunch"],
    "concert": ["konzert", "music", "live", "band", "jazz"],
    "concerts": ["concert", "konzert", "music", "band", "jazz"],
    "music": ["musik", "jazz", "concert", "konzert", "dj"],
    "party": ["feier", "club", "dance", "tanz", "party"],
    "sport": ["fitness", "yoga", "run", "lauf", "training"],
    "culture": ["museum", "gallery", "exhibition", "tour", "fuehrung"],
    "kids": ["family", "kinder", "children", "familie"],
}

_AUTO_TAG_RULES = [
    ("outdoors", r"\b(outdoor|outdoors|open.air|park|rooftop|garten|garden|hike|wandern|walking|walk|forest|wald|lake)",),
    ("music", r"\b(music|musik|jazz|concert|konzert|dj|band|singer|open.mic)",),
    ("food", r"\b(food|pizza|pizzeria|dinner|menu|kitchen|kueche|k\u00fcche|restaurant|brunch|breakfast|lunch|bbq|grill|vegan|vegetarian)",),
    ("family", r"\b(family|familie|kids|kinder|children|parent)",),
    ("workshop", r"\b(workshop|kurs|course|class|training|seminar)",),
    ("yoga", r"\b(yoga|pilates|meditation)",),
    ("vegan", r"\b(vegan|vegetarian|plant.based)",),
    ("tour", r"\b(tour|fuehrung|f\u00fchrung|guided|walking|walk)",),
    ("market", r"\b(market|markt|flea|floh|bazaar)",),
    ("free", r"\b(free|gratis|kostenlos|donation)",),
]


def _auto_tags(payload: dict) -> list:
    """R6: derive tags from title/category/description/location when the owner
    gave none. Mutates payload['tags']; returns the ADDED tags."""
    have = {str(t).lower() for t in (payload.get("tags") or [])}
    src = " ".join(str(payload.get(k) or "") for k in
                   ("title", "category", "description", "location")).lower()
    add: list = []
    for tag, pat in _AUTO_TAG_RULES:
        if tag in have:
            continue
        try:
            if re.search(pat, src):
                add.append(tag)
        except Exception:
            continue
    if add:
        payload["tags"] = sorted(have | set(add))[:10]
    return add


# ---- Voice banks (S1, owner call 2026-09-25 'make the chat smart') -------
# The highest-traffic stamps (booking footer, no-match, board line, post-
# booking, acks) no longer repeat verbatim. Law:
#   * bank[0] is ALWAYS the canonical legacy string — fresh senders (tests,
#     agents) get it on their first turn, byte-identical to before;
#   * real sessions rotate deterministically per turn count, no instant
#     repeats within a session;
#   * every variant keeps the load-bearing markers: 'book <n>' (webchat
#     board-rewrite detector), the 'Nothing matched' prefix (fail-open
#     checks in brain_search + tests), 'open on the board' (webchat tests);
#   * facts, money and ids stay exact in every variant (voice contract).
_VOICE_TURN: dict = {}
_VOICE_TURN_CAP = 10_000          # M-C cap law: every client-keyed dict capped


def _voice_tick(sender: str) -> int:
    n = _VOICE_TURN.get(sender, 0)
    _VOICE_TURN[sender] = n + 1
    if len(_VOICE_TURN) > _VOICE_TURN_CAP:
        for k in sorted(_VOICE_TURN, key=lambda x: _VOICE_TURN[x])[:_VOICE_TURN_CAP // 10]:
            _VOICE_TURN.pop(k, None)
    return n


def _voice_pick(bank, sender: str) -> str:
    if not bank:
        return ""
    return bank[_voice_tick(sender) % len(bank)]


def _search_insight(listings: list) -> str:
    """S2 grounded insight: ONE true observation computed from the actual
    result set (never the LLM, never invented). Only certain facts — a wrong
    'smart' line is worse than none."""
    try:
        if not listings:
            return ""
        prices = []
        for l in listings:
            try:
                prices.append(float(l.get("price", 0) or 0))
            except (TypeError, ValueError):
                continue
        if not prices:
            return ""
        free = sum(1 for p in prices if p == 0)
        paid = [p for p in prices if p > 0]
        if free == len(prices):
            return "all of them are free"
        if free and paid:
            return "%d of them are free, and the cheapest is €%g" % (free, min(paid))
        if paid:
            return "the cheapest is €%g" % min(paid)
        return ""
    except Exception:
        return ""


_BOOK_TAIL = "\nTo book one, say 'book <n>' - €0 listings book without payment."
_BOOK_TAILS = (
    _BOOK_TAIL,
    "\nSee something you like? Say 'book <n>' — €0 listings book without payment.",
    "\nFound your pick? Say 'book <n>' — €0 listings book without payment.",
    "\nTo grab one, say 'book <n>' — €0 listings book without payment.",
)
_INSIGHT_TAILS = (
    "\n%s — say 'book <n>' to book one (€0 listings book without payment).",
    "\n%s — say 'book <n>' if one of them is your pick (€0 listings book without payment).",
)


def _book_tail(sender: str, listings: list = None) -> str:
    """Booking footer: rotation bank (S1) with grounded insight (S2) woven in
    on alternate turns (two insight templates, so no verbatim repeat in a row).
    Fresh senders (first voice turn, tick 0) get bank[0] byte-identical."""
    tick = _voice_tick(sender)
    if tick and tick % 2 == 0 and listings:
        ins = _search_insight(listings)
        if ins:
            _tpl = _INSIGHT_TAILS[(tick // 2) % len(_INSIGHT_TAILS)]
            return _tpl % ins
    return _BOOK_TAILS[tick % len(_BOOK_TAILS)]


_NOMATCH_TAILS = (
    (" — but new things are posted all the time! 🌱 Try a broader search like "
     "'jazz' or 'yoga', drop a filter ('search all'), or ask me for "
     "'something free this weekend'."),
    (" — nothing there yet. 🌱 Loosen it up: a broader word ('jazz'), no "
     "filters ('search all'), or 'something free this weekend'."),
)
_NOMATCH_SUG_TAILS = (
    " — no worries! 🌱{sug}",
    " — zilch for that. 🌱{sug}",
    " — but don't give up! 🌱{sug}",
)


_BOARD_LINES = (  # owner 2026-09-29: human speech, no command syntax in webchat
    ("I found %d match%s — they're open on the board for you. "
     "Just tell me which one you'd like."),
    ("%d match%s, open on the board for you — tell me the one you want "
     "and I'll book it."),
    ("Found %d match%s, open on the board for you — if one speaks to you, "
     "just say so and it's booked."),
)
_BOARD_NOMATCH_LINES = (
    ("Nothing matched — but everything we have is on the board right now. 🌱 "
     "Tell me what you feel like ('jazz', 'free yoga', 'outdoors') or say "
     "'search all'."),
    ("Nothing matched — the full board is open for you though. 🌱 Give me a "
     "mood ('jazz', 'outdoors', 'free') or say 'search all'."),
)


def _family_suggest(hub_url: str, words: list, qual: dict, free_only: bool = False):
    """Owner 2026-10-19 smart relaxation: turn a dead keyword into discovery.
    Maps the search words onto the hub's OWN auto-tag families (pizza→food,
    jazz→music — the same _AUTO_TAG_RULES listings are tagged with), then
    counts real live family listings (location filter preserved — P0 city
    law). Returns (matched_token, family, count, rows, top_list); empty
    family/0 count when nothing honestly matches. Facts only from real
    listings; the count is never invented."""
    try:
        _w = [str(x).lower() for x in (words or []) if str(x).strip()]
        if not _w:
            return "", "", 0, "", []
        fam = rx = tok = None
        for tag, r in _AUTO_TAG_RULES:
            _hit = next((w for w in _w if re.search(r, w, re.I)), None)
            if _hit:
                fam, rx, tok = tag, r, _hit
                break
        if not fam:
            return "", "", 0, "", []
        import datetime as _dtf
        import urllib.parse as _upf
        _locq = ("&location=" + _upf.quote(str(qual["location"]))) if qual and "location" in qual else ""
        try:
            ls = _hub_get(hub_url, "/search?sort=date&from=" + _dtf.date.today().isoformat() + _locq).get("listings")
        except Exception:
            return "", "", 0, "", []
        hits = [l for l in (ls or []) if re.search(
            rx,
            (str(l.get("title") or "") + " " + str(l.get("description") or "")
             + " " + str(l.get("tags") or "") + " " + str(l.get("category") or "")
             + " " + str(l.get("vertical") or "")).lower(), re.I)]
        if free_only:
            hits = [l for l in hits if float(l.get("price") or 0) <= 0]
        if not hits:
            return "", "", 0, "", []
        rows = "\n".join(
            "• %s — %s · say 'show %s'" % (
                _mb(str(l.get("title") or "?")),
                _human_date(str(l.get("date") or l.get("start") or "")),
                l.get("id"))
            for l in hits[:3])
        # 5th element = ALL family hits: the caller stashes them all so the
        # board chip count equals the honest line's count ('4 food
        # experiences' -> 4 labeled cards); rows stay a 3-row preview.
        return tok, fam, len(hits), rows, hits
    except Exception:
        return "", "", 0, "", []


# per-sender one-shot reply notes (owner GO 2026-10-06): complaint restores
# and fuzzy city corrections get a SHORT human acknowledgment, then clear.
_SEARCH_NOTE: dict[str, str] = {}
_NOTE_CAP = 600


def _set_note(sender: str, note: str) -> None:
    if len(_SEARCH_NOTE) >= _NOTE_CAP and sender not in _SEARCH_NOTE:
        for k in list(_SEARCH_NOTE)[:len(_SEARCH_NOTE) - _NOTE_CAP + 10]:
            _SEARCH_NOTE.pop(k, None)
    _SEARCH_NOTE[sender] = note


def _pop_note(sender: str) -> str:
    return _SEARCH_NOTE.pop(sender, None) or ""


def _consume_note(sender: str) -> str:
    """One-shot ack for the ASCII reply. Webchat sessions ('web-' senders)
    consume theirs in the board rewrite instead — their reply text is
    replaced wholesale there, so popping here would lose the note."""
    if sender.startswith("web-"):
        return ""
    return _pop_note(sender)


def board_scope_note(sender: str) -> str:
    """Owner GO 2026-10-06 (tone): the search's RESOLVED scope — city, dates,
    exclusion, time of day — rendered as one honest line so the user can SEE
    what the chat understood (self-policing: wrong scope becomes visible
    instantly, e.g. 'in Vienna · 1–8 Nov' on a pivot turn). Webchat only:
    the board replaced the ASCII frame, which used to carry this."""
    spec = _LAST_SEARCH.get(sender) or {}
    fl = spec.get("filters") or {}
    bits = []
    if fl.get("location"):
        bits.append("in " + str(fl["location"]))
    if fl.get("exclude"):
        bits.append("no " + str(fl["exclude"]).replace(" ", " / "))
    if fl.get("tod"):
        bits.append(str(fl["tod"]))
    if fl.get("from"):
        bits.append(_human_date(str(fl["from"]))
                    + ("–" + _human_date(str(fl["to"])) if fl.get("to") else ""))
    if not bits:
        return ""
    return " (" + " · ".join(bits) + ")"


def board_line(sender: str, n: int, listings: list = None) -> str:
    """Webchat board rewrite of a search frame (S1 + S2 + owner GO 2026-10-06).
    bank[0] is byte-identical to the legacy line for fresh senders. A one-shot
    ack ('Got it — Vienna only.') and the resolved scope ('(in vienna · 1 Nov
    – 30 Nov)') ride AFTER the booking line: the reply stays scannable while
    the understood scope becomes visible and self-policing."""
    tick = _voice_tick(sender)
    base = _BOARD_LINES[tick % len(_BOARD_LINES)] % (n, "" if n == 1 else "es")
    ack = _pop_note(sender)
    scope = board_scope_note(sender)
    extra = (ack + scope) if (ack or scope) else ""
    # Single-match offer (owner 2026-10-15 video review): name the event,
    # say what it costs, offer to book. 'Which one would you like?' with
    # one option on the board is a wasted turn; the webchat layer stages
    # the matching pending booking so a plain 'yes' books it.
    if n == 1 and listings:
        try:
            l = listings[0] if len(listings) else None
        except TypeError:
            l = None
        if l and str(l.get("title") or "").strip():
            title = str(l["title"]).strip()
            try:
                price = float(l.get("price", 0) or 0)
            except (TypeError, ValueError):
                price = 0.0
            cost = "it's free" if price == 0 else "it's €%g" % price
            when = _human_date(str(l.get("date") or ""))
            parts = ["'%s'" % title]
            if when:
                parts.append(when)
            parts.append(cost)
            if sender.startswith("web-"):
                _set_ui_moment(sender, "search", hint="Say 'book 1' — or tell me more")
                return ("Found exactly one that fits — %s%s. **Want me to book it?**"
                        % (", ".join(parts), extra))
            _set_ui_moment(sender, "search", hint="Say 'book 1' — or tell me more")
            return ("Found exactly one that fits — %s. Want me to book it?%s"
                    % (", ".join(parts), extra))
    # owner 2026-10-18 (board-only law): free-count / cheapest stats live on
    # the BOARD — the chat only points at the board and asks. Insight stays
    # in the pure-chat footer (_book_tail) where no board exists.
    return base + extra


def board_nomatch_line(sender: str) -> str:
    """Webchat board rewrite of a no-match reply ('Nothing matched' prefix kept;
    one-shot ack + resolved scope ride after for parity with matches)."""
    return _voice_pick(_BOARD_NOMATCH_LINES, sender) + _pop_note(sender) + board_scope_note(sender)


_LOC_ALIAS = {"wien": "vienna"}
_LOC_JUNK = frozenset((
    "me", "us", "him", "her", "them", "the", "a", "an",
    "front", "advance", "general", "detail", "person",
    "touch", "line", "doubt", "case", "stock", "store",
    "return", "addition", "total", "short", "future",
    "past", "english", "german", "morning", "afternoon",
    "evening", "night", "noon", "midnight", "week",
    "weekend", "month", "today", "tomorrow", "this",
    # R13 owner log 2026-11-27: months are time windows, never places
    # ('in october' queried location=october on prod).
    "january", "february", "march", "april", "may", "june", "july",
    "august", "september", "october", "november", "december",
    "januar", "februar", "märz", "maerz", "mai", "juni", "juli",
    "oktober", "dezember", "wochenende", "wochenendes"))


def _loc_ok(loc: str) -> bool:
    """Guard: is the captured token a plausible PLACE, not an intent/topic
    word? Rejects junk phrases, topic nouns (_CONCEPTS keys, singular forms)
    AND sibling terms ('jazz' lives under 'concert' — 'in jazz' is an intent)."""
    if not loc or len(loc.split()) > 3:
        return False
    # P1b 2026-10-11: a place never STARTS with a preposition — 'in vienna'
    # captured whole (double-preposition rebuild) is a parse artifact, not a
    # place. Reject before any other check.
    if loc.split()[0] in ("in", "near", "around", "at", "im", "the", "a", "an", "my",
                          "der", "das", "dem", "des", "meiner"):
        return False
    if loc in _LOC_JUNK:
        return False
    # 2026-11-26: EVERY token must be place-plausible - 'me enabled' (from
    # '...and is near me enabled?') slipped through as a whole phrase.
    if any(t in _LOC_JUNK or t in _CONCEPTS or (t.endswith("s") and t[:-1] in _CONCEPTS)
           for t in loc.split()):
        return False
    if loc in _CONCEPTS:
        return False
    if loc.endswith("s") and loc[:-1] in _CONCEPTS:
        return False
    for _vals in _CONCEPTS.values():
        if loc in _vals:
            return False
    return True


# ONE source of truth for the 'in/near/around <place>' capture — shared by
# _extract_location and _smart_search's _take. The lookahead stops before
# window/price words AND trailing chatter ('soon?', 'please'): the space in
# the char class would otherwise swallow the next word ('vienna soon') and
# zero out REAL matches (C1.1 regression caught by test_conversation).
_LOC_RX = re.compile(
    r"\b(?:in|near|around)\s+([a-zäöüß][a-zäöüß\-' ]{1,30}?)"
    r"(?=\s+(?:next|this|tomorrow|today|tonight|soon|soonest|later|now|please|bitte|under|over|from|until|till|by|cheapest|earliest|free|with|that|which|not|instead|actually|everywhere|anywhere|somewhere"
    r"|in|am|im"
    r"|january|february|march|april|may|june|july|august|september|october|november|december"
    r"|januar|februar|m(?:ä|ae|a)rz|mai|juni|juli|oktober|dezember"
    r"|monday|tuesday|wednesday|thursday|friday|saturday|sunday"
    r"|montag|dienstag|mittwoch|donnerstag|freitag|samstag|sonntag"
    # R12 owner log 2026-11-27: German window words end the place capture
    # ('in wien dieses wochenende' glued the whole phrase into the location).
    r"|n(?:ä|ae|a)chst\w*|dies\w*|kommend\w*|wochenende\w*|woche\w*"
    r"|monat\w*|heute|morgen)\b|[,.!?;:]|$)")


def _extract_location(text: str):
    """Owner 2026-10-05 (chat continuity): parse 'in/near/around <place>' out
    of raw text with the FULL guard set. Shared by brain_search (so an LLM
    action that drops the place is repaired from the user's own words) and by
    _smart_search's validation. Returns a lowercase place or None."""
    # Owner log 2026-11-27: a near-me phrase is never a place (the old parse
    # captured it whole as the city).
    low = re.sub(r"[?!.;:,]+", " ", (text or "").strip().lower()).strip()
    low = _NEARME_TOK_RX.sub(" ", low).strip()
    # "in der Naehe von <place>" names a PLACE: hand the place to the parser.
    low = re.sub(r"\b(?:in|near|around|bei)\s+(?:der|dem)\s+(?:n\u00e4he|naehe|gegend|umgebung)\s+von\s+", " in ", low)
    m = _LOC_RX.search(low)
    if not m:
        return None
    loc = re.sub(r"^(the|a|an)\s+", "", m.group(1).strip()).strip()
    loc = _LOC_ALIAS.get(loc, loc)
    return loc if _loc_ok(loc) else None


# ---- owner GO 2026-10-06: three more deterministic qualifier families -----
# (1) negation 'outdoor but not hiking' -> exclusion post-filter
# (2) time of day 'in the morning / after work' -> listing-time filter
# (3) fuzzy cities 'vieanna' -> corrected against the board's own locations

_EXCLUDE_JUNK = frozenset((
    "sure", "now", "yet", "again", "one", "more", "the", "a", "an",
    "and", "or", "but", "idea", "charge", "thanks", "thank", "problem",
    "worry", "rush", "hurry", "longer", "only", "just", "even", "still",
    "everywhere", "anywhere", "somewhere", "today", "tomorrow", "tonight",
    "me", "us", "it", "that", "this", "book", "free", "available",
    "interested", "expert", "joke", "kidding", "need", "want", "really",
    "much", "many", "way", "thing", "week", "weekend", "month", "day",
    "too", "very", "good", "bad", "nice", "worried", "expensive",
    "cheap", "pricey", "costly", "big", "small", "far", "close",
    "account", "idea", "ahnung"))
# 'not/no/without/ohne/keine <word>' — single word keeps false positives near
# zero; 'not in berlin' captures the FOLLOWING place as the exclusion (the
# honest inverted meaning; _LOC_RX would otherwise read it as location=berlin).
_EXCLUDE_RX = re.compile(
    r"\b(?:but\s+|except\s+)?(?:not|without|ohne|keine?)\s+"
    r"(?:(?:in|near|around)\s+)?([a-zäöüß][a-zäöüß\-]{2,20})\b")

_TOD_ALIASES = {
    "morning": "morning", "mornings": "morning", "morgens": "morning",
    "afternoon": "afternoon", "afternoons": "afternoon",
    "nachmittags": "afternoon",
    "evening": "evening", "evenings": "evening", "abends": "evening",
    "night": "evening", "nights": "evening", "nachts": "evening",
}
_TOD_RX = re.compile(
    r"\b(?:in\s+the\s+|am\s+)?(mornings?|afternoons?|evenings?|nights?"
    r"|morgens?|nachmittags?|abends?|nachts?)\b"
    r"|\bafter[-\s]work\b|\bnach\s+der\s+arbeit\b", re.I)


def _parse_exclusions(low: str):
    """Return (terms, cleaned_text). Terms pass the junk guard; the matched
    span is removed from the keyword text so it never becomes q."""
    terms: list = []

    def _sub(m):
        w = m.group(1)
        if w not in _EXCLUDE_JUNK and w not in _CONCEPTS \
                and not (w.endswith("s") and w[:-1] in _CONCEPTS):
            terms.append(w)
            return " "
        # junk capture ('not too expensive'): strip the WHOLE negation span
        # so 'not' never becomes a search keyword.
        return " "

    cleaned = _EXCLUDE_RX.sub(_sub, low)
    return terms, re.sub(r"\s+", " ", cleaned).strip()


def _parse_tod(low: str):
    """Return (tod|None, cleaned_text). 'after work' counts as evening."""
    m = _TOD_RX.search(low)
    if not m:
        return None, low
    tok = m.group(0).lower()
    if "work" in tok or "arbeit" in tok:
        tod = "evening"
    else:
        tod = _TOD_ALIASES.get(m.group(1) or "", None)
    if not tod:
        return None, low
    cleaned = (low[:m.start()] + " " + low[m.end():]).strip()
    return tod, re.sub(r"\s+", " ", cleaned).strip()


def _tod_ok(l, tod: str) -> bool:
    """True when the listing's time is unknown (never silently shrink on
    missing data) or falls inside the asked part of the day."""
    tm = str(l.get("time") or "").strip()
    m = re.match(r"^(\d{1,2}):(\d{2})", tm)
    if not m:
        return True
    h = int(m.group(1))
    if tod == "morning":
        return h < 12
    if tod == "afternoon":
        return 12 <= h < 18
    return h >= 18  # evening


def _apply_exclusions(listings: list, terms) -> list:
    """Word-boundary exclusion over the fields the user actually sees
    (title/tags/category/location); plural-tolerant."""
    if not terms:
        return listings
    out = []
    for l in listings:
        hay = " ".join((str(l.get("title") or ""), str(l.get("category") or ""),
                        str(l.get("location") or ""),
                        " ".join(str(t) for t in (l.get("tags") or [])))).lower()
        if any(re.search(r"\b" + re.escape(t) + r"(?:s|es)?\b", hay)
               for t in terms):
            continue
        out.append(l)
    return out


def _fuzzy_loc(hub_url: str, params: list, loc: str) -> str | None:
    """Unknown place ('vieanna'): fuzzy-match it against the locations that
    actually exist on the board (data-grounded, deterministic difflib).
    Returns the corrected place, or None. A place already on the board in any
    case ('vienna' vs 'Vienna') is KNOWN — never rewritten (stash contract:
    locations stay lowercase; ChatContinuity tests pin location=vienna)."""
    import difflib
    try:
        base_params = [p for p in params if not p.startswith("location=")]
        d = _hub_get(hub_url, "/search" + (("?" + "&".join(base_params)) if base_params else ""))
        places = sorted({str(l.get("location") or "").strip()
                         for l in (d.get("listings") or [])
                         if str(l.get("location") or "").strip()})
    except Exception:
        return None
    if not places:
        return None
    if loc in (p.lower() for p in places):
        return None  # already known (any case) — keep the canonical lowercase
    # case-insensitive compare: 'vieanna' vs 'Vienna' scores ~0.77
    # case-SENSITIVE and would miss the cutoff; lowered both sides it clears
    # it. Correction returns lowercase (stash contract; hub matches
    # case-insensitively — verified on prod 2026-10-05).
    hit = difflib.get_close_matches(
        loc.lower(), [p.lower() for p in places], n=1, cutoff=0.8)
    return hit[0] if hit else None

_NEARME_SEARCH_NOTE = " Near me is on - the board now sorts nearest first."


def _stash_loc_suffix(sender: str, turn: str) -> str:
    """Rot session 2026-11-27 (gate C1.2 forensics): a conversational
    narrowing ('the jazz one sounds nice') happens INSIDE the last search's
    context - the deterministic fallback tiers rebuild it as a fresh command
    and silently dropped the stash's place, widening the search (prod brain
    merge keeps filters; the fallback must match). Only a turn naming its
    own place, or an explicit everywhere, may widen."""
    try:
        low_t = (turn or "").lower()
        if _extract_location(low_t):
            return ""
        if re.search(r"\b(everywhere|anywhere|all over|ueberall|überall)\b", low_t):
            return ""
        _sl = ((_LAST_SEARCH.get(sender) or {}).get("filters") or {}).get("location")
        if _sl:
            return " in " + str(_sl)
    except Exception:
        return ""
    return ""


def _smart_search(hub_url: str, text: str, sender: str = "") -> str:
    """Owner law 2026-11-27 (just enable it): a search that itself says near
    me (jazz near me, what is on near me tonight?) flips the chip too - the
    [[nearme]] marker rides the search reply for web senders only; agents
    get plain text. The core search strips the token from the keywords."""
    out = _smart_search_core(hub_url, text, sender)
    if (isinstance(out, str) and sender.startswith("web-")
            and _NEARME_TOK_RX.search((text or "").lower())
            and not out.startswith(("[[nearme]]", "Sorry", "Search rejected"))):
        out = "[[nearme]]" + out + _NEARME_SEARCH_NOTE
    return out


def _smart_search_core(hub_url: str, text: str, sender: str = "") -> str:
    """Natural-language search: 'find me a free yoga class' -> max_price=0 + word match.
    Multi-word queries union per-word matches (hub q is substring-AND by design).
    Owner GO 2026-10-06: 'but not hiking' excludes, 'in the morning/after work'
    filters listing time, unknown-but-plausible cities fuzzy-match the board."""
    low = re.sub(r"[?!.;:]+", " ", text.strip().lower()).strip()
    # Near-me transcript law: the feature phrase leaves BEFORE the place
    # regex runs - its span must never be eaten into a junk capture.
    low = _NEARME_TOK_RX.sub(" ", low).strip()
    # R14 owner log 2026-11-27 ('kostenlose yoga in wien' searched the word
    # instead of filtering): every EN/DE free form sets the filter and the
    # matched word leaves the keyword text.
    _frem = re.search(r"\b(free|gratis|kostenlos(?:e[nrms]?)?)\b", low)
    free = bool(_frem)
    if _frem:
        low = (low[:_frem.start()] + " " + low[_frem.end():]).strip()
    # C2 structured qualifiers, parsed OUT of the keyword text (regex spans so
    # dates/prices survive intact; qualifiers AND-combine in the hub):
    qual: dict[str, str] = {}

    def _take(pattern: str, key: str, group: int = 1) -> None:
        nonlocal low
        m = re.search(pattern, low)
        if m:
            qual[key] = m.group(group).replace(",", ".") if key.endswith("_price") else m.group(group)
            low = (low[:m.start()] + " " + low[m.end():]).strip()

    # Owner GO 2026-10-06: negation and time-of-day ride OUT of the keywords
    # BEFORE everything else (their spans must not feed any other pattern).
    _excl, low = _parse_exclusions(low)
    _tod, low = _parse_tod(low)
    _take(r"\bunder\s+(\d+(?:[.,]\d+)?)", "max_price")
    _take(r"\bover\s+(\d+(?:[.,]\d+)?)", "min_price")
    _take(r"\bfrom\s+(\d{4}-\d{2}-\d{2})", "from")
    _take(r"\b(?:until|till|by)\s+(\d{4}-\d{2}-\d{2})", "to")
    # Owner 2026-10-05 (chat continuity): 'in/near <city>' is a first-class
    # qualifier — parsed OUT of the keyword text, sent as the hub location
    # filter, stashed in the last-search spec, and restored on refinements.
    # _LOC_RX is the ONE shared pattern (see its comment: 'vienna soon?' must
    # never swallow the chatter word); guards live in _loc_ok.
    _mloc = _LOC_RX.search(low)
    if _mloc:
        _lc_raw = re.sub(r"^(the|a|an)\s+", "", _mloc.group(1).strip()).strip()
        _lc = _LOC_ALIAS.get(_lc_raw, _lc_raw)
        # Guard BEFORE cutting the span: a capture that can never be a place
        # ('near me') leaves the text intact - the old order ate 'near me'
        # out of the sentence even though _loc_ok then rejected it.
        if _loc_ok(_lc):
            low = (low[:_mloc.start()] + " " + low[_mloc.end():]).strip()
            qual["location"] = _lc
    # Owner GO 2026-10-06: unknown-but-plausible city ('vieanna') gets ONE
    # deterministic fuzzy correction against locations that actually exist
    # on the board — never invented, never a hub roundtrip when exact.
    if "location" in qual:
        _fl = _fuzzy_loc(hub_url, [], qual["location"])
        if _fl:
            _set_note(sender, "Did you mean %s? Searching there." % _fl.title())
            qual["location_corrected"] = qual["location"]
            qual["location"] = _fl
    # R5 battery 2026-09-24: relative time windows resolve instantly and
    # deterministically -- never a multi-second brain roundtrip, and never a
    # reason to drag a dead keyword along. R8 recap 2026-10-12: one shared
    # regex/canonicalizer/date-math (_WIN_RX/_canon_window/_win_dates) with
    # _resolve_window -- adds German relatives and explicit 'im/in <month>'
    # windows (prod: 'was ist los in wien im november?', 'dieses wochenende').
    _wm = _WIN_RX.search(low)
    if _wm and "from" not in qual and "to" not in qual:
        _key = _canon_window(_wm.group(1))
        if _key:
            qual["from"], qual["to"] = _win_dates(_key)
            low = (low[:_wm.start()] + " " + low[_wm.end():]).strip()
    if re.search(r"\bcheapest\b", low):
        qual["sort"] = "price"
        low = re.sub(r"\bcheapest\b", " ", low)
    if re.search(r"\b(soonest|earliest)\b", low):
        qual["sort"] = "date"
        low = re.sub(r"\b(?:soonest|earliest)\b", " ", low)
    params = ([] + (["max_price=0"] if free else []))
    for k in ("max_price", "min_price", "from", "to", "sort", "location"):
        if k in qual:
            params.append(k + "=" + urllib.parse.quote(qual[k]))
    # Owner archive law 2026-09-23 reaches the chat face: a chat search is
    # LIVE things only - the board hides past dates, so must the chat stash
    # (prod transcript: bare fallback dumped 46 ended listings as '63 dates').
    # Default scope from=today unless the user's own words set a window.
    # Rot session 2026-11-27: the injected DEFAULT is tagged live_default=1
    # - undated listings (food, services; always live) survive it, while an
    # EXPLICIT user window (board filter, 'this weekend') stays fail-closed
    # on undated items like the original C2 law.
    if "from" not in qual and "to" not in qual:
        import datetime as _dt_live
        params.append("from=" + _dt_live.date.today().isoformat())
        params.append("live_default=1")
    # R11/R11b/R18 owner log 2026-11-27: frame words, contraction stems and
    # stray single letters never become keywords ('how to pay?' used to
    # search q=how q=pay; "what's" q=what's). One shared cut, one behavior.
    words = _kw_cut(low.replace(",", " ").split())
    # R6: union literal terms with concept siblings ('outdoors' also searches
    # open-air/park/rooftop ... where the auto-tags live). Cap = small payloads.
    _terms = list(words[:3])
    for _w in list(_terms):
        _key = _w if _w in _CONCEPTS else (_w[:-1] if _w.endswith("s") and _w[:-1] in _CONCEPTS else None)
        for _c in (_CONCEPTS.get(_key) or [])[:4]:
            if _c not in _terms and len(_terms) < 7:
                _terms.append(_c)
    try:
        data = _hub_get(hub_url, "/search" + (("?" + "&".join(params)) if params else ""))
        base = data.get("listings") or []
        if _terms:
            seen: dict[str, dict] = {}
            for w in _terms:
                d2 = _hub_get(hub_url, "/search?" + "&".join(params + ["q=" + urllib.parse.quote(w)]))
                for l in (d2.get("listings") or []):
                    seen.setdefault(l.get("id"), l)
            listings = list(seen.values())
        else:
            listings = base
    except urllib.error.HTTPError as ex:
        # B7 honesty: real hub rejections (e.g. q too long) must not masquerade
        # as 'unreachable' — surface the actual reason.
        try:
            err = json.loads(ex.read().decode()).get("error", "")
        except Exception:
            err = ""
        return f"Search rejected: {err or ('HTTP ' + str(ex.code))}"
    except Exception:
        return "Sorry — the EverList hub is unreachable right now. Try again shortly."
    # Owner GO 2026-10-06: negation and time-of-day are POST-filters on the
    # union result (the hub has no exclusion/time filter — chat-side keeps
    # them deterministic and stashed).
    listings = _apply_exclusions(listings, _excl)
    if _tod:
        listings = [l for l in listings if _tod_ok(l, _tod)]
    parts = ([] + (["free only"] if free else []))
    if "location" in qual:
        parts.append("in " + qual["location"])
    if "max_price" in qual:
        parts.append("under " + qual["max_price"])
    if "min_price" in qual:
        parts.append("over " + qual["min_price"])
    if "from" in qual:
        parts.append("from " + _human_date(qual["from"]))
    if "to" in qual:
        parts.append("until " + _human_date(qual["to"]))
    if _excl:
        parts.append("no " + " / ".join(_excl[:2]))
    if _tod:
        parts.append(_tod)
    # R5 2026-09-24: sort never causes emptiness -- on an empty board a sort
    # nobody asked for is pure noise (the bare-refine heuristic injects one).
    if qual.get("sort") == "price" and listings:
        parts.append("cheapest first")
    if qual.get("sort") == "date" and listings:
        parts.append("soonest first")
    qualifier = (" — " + ", ".join(parts)) if parts else ""
    if not listings:
        # R5 battery 2026-09-24 broadening law: a keyword that zeroes out a
        # FILTERED search must not hide filter-matching results. Retry with
        # the filters only (they matched: `base` above) and answer from those.
        # Owner log 2026-11-27: relax only filters the USER set (qual) - the
        # automatic live-only scope must never turn a dead keyword into a
        # whole-board dump (prod transcript: 48 junk hits, ended included).
        if words and qual and base:
            _retry = "search"
            if free:
                _retry += " free"
            if "location" in qual:
                _retry += " in " + qual["location"]
            if "max_price" in qual:
                _retry += " under " + str(qual["max_price"])
            if "min_price" in qual:
                _retry += " over " + str(qual["min_price"])
            if "from" in qual:
                _retry += " from " + qual["from"]
            if "to" in qual:
                _retry += " until " + qual["to"]
            if _excl:
                _retry += " but not " + " ".join(_excl[:2])
            if _tod:
                _retry += " in the " + _tod
            if qual.get("sort") == "price":
                _retry += " cheapest"
            elif qual.get("sort") == "date":
                _retry += " soonest"
            return _smart_search(hub_url, _retry, sender)
        sug = ""
        try:
            import datetime as _dt
            import urllib.parse as _uparse
            # Owner 2026-10-19 smart relaxation: before generic 'coming up',
            # try the keyword's own auto-tag FAMILY (pizza→food, jazz→music —
            # the same rules listings are tagged with). Location filter is
            # preserved (P0 city law: never suggest other cities).
            _ftok, _ffam, _fcount, _frows, _ftop = _family_suggest(hub_url, words, qual, free_only=free)
            if _ftop:
                if len(_LAST_RESULTS) > 500:
                    for k in list(_LAST_RESULTS)[:len(_LAST_RESULTS) - 500]:
                        _LAST_RESULTS.pop(k, None)
                        _LAST_SEARCH.pop(k, None)
                # stash ALL family hits: the board chip must show the same
                # count the honest line quotes ('4 food experiences' -> 4
                # labeled cards); agent rows stay capped at 3.
                _LAST_RESULTS[sender] = _ftop
                _LAST_SEARCH[sender] = {
                    "q": "",
                    "suggest": True,          # suggestions, not a pick question
                    "sug_kind": "family",     # honest-results labeling (UI)
                    "ts": time.time(),
                    "filters": {**({"free": True} if free else {}),
                                **{k: (float(v) if k.endswith("_price") else v) for k, v in qual.items()
                                   if k != "location_corrected"},
                                **({"exclude": " ".join(_excl[:3])} if _excl else {}),
                                **({"tod": _tod} if _tod else {})}}
                _plural = "" if _fcount == 1 else "s"
                _verb = "is" if _fcount == 1 else "are"
                if sender.startswith("web-"):
                    # board-first law: ONE honest discovery line; the family
                    # picks live on the board (stashed above, chip-labeled).
                    sug = ("\n\nNo %s on the board right now — but %d %s experience%s %s, "
                           "open for you on the board. 🌱 Tell me the one you like."
                           % (_ftok, _fcount, _ffam, _plural, _verb))
                else:
                    sug = ("\n\nNo %s on the board right now — but %d %s experience%s %s. "
                           "Here's what's coming up:\n%s\nSay 'search all' to browse everything."
                           % (_ftok, _fcount, _ffam, _plural, _verb, _frows))
                # no rotation tail here: the discovery line IS the copy
                # (bank-retirement law; no double emoji, no filler)
                return f"Nothing matched{qualifier}" + sug + _consume_note(sender)
            up = None
            # P0 2026-10-11: a location-scoped search must NEVER suggest
            # other cities as if they matched. When the user named a place,
            # suggestions keep the filter; if that place has nothing at all,
            # we suggest nothing and the honest 'Nothing matched — in <place>'
            # reply stands alone (owner report: 'searches Vienna, gets
            # different cities').
            _locq = ("&location=" + _uparse.quote(str(qual["location"]))) if "location" in qual else ""
            try:
                up = _hub_get(hub_url, "/search?sort=date&from=" + _dt.date.today().isoformat() + _locq).get("listings")
            except Exception:
                up = _hub_get(hub_url, "/search?sort=date" + _locq).get("listings")
            up = [l for l in (up or []) if l.get("id")][:3]
            if up:
                # Owner battery 2026-09-22: suggested listings must be
                # referenceable ('tell me more about the first one') -- stash
                # them as the sender's results, same shape as a real search.
                if len(_LAST_RESULTS) > 500:
                    for k in list(_LAST_RESULTS)[:len(_LAST_RESULTS) - 500]:
                        _LAST_RESULTS.pop(k, None)
                        _LAST_SEARCH.pop(k, None)
                _LAST_RESULTS[sender] = up
                _LAST_SEARCH[sender] = {
                    # R5 2026-09-24: keywords that found NOTHING are dead --
                    # never stash them (a later refine would resurrect them).
                    "q": "",
                    # owner 2026-10-18: these results are SUGGESTIONS, not a
                    # real search — 'book <n>' references stay legal, but the
                    # bare-name steer must not treat them as a pick question
                    # (chip word 'pizzeria' after 'pizza?' steered instead of
                    # searching — the exact 'stupid' owner transcript).
                    "suggest": True,
                    "sug_kind": "upcoming",   # honest-results labeling (UI)
                    "ts": time.time(),  # owner 2026-10-17: recovery guard — search newer than the booking WANT = changed mind
                    "filters": {**({"free": True} if free else {}),
                                **{k: (float(v) if k.endswith("_price") else v) for k, v in qual.items()
                                   if k != "location_corrected"},
                                **({"exclude": " ".join(_excl[:3])} if _excl else {}),
                                **({"tod": _tod} if _tod else {})}}
                rows = "\n".join(
                    "• %s — %s · say 'show %s'" % (
                        _mb(str(l.get("title") or "?")),
                        _human_date(str(l.get("date") or l.get("start") or "")),
                        l.get("id"))
                    for l in up)
                sug = ("\n\nMeanwhile, here's what's coming up:\n" + rows
                       + "\nSay 'search all' to browse everything.")
        except Exception:
            sug = ""
        if sug:
            tail = _voice_pick(_NOMATCH_SUG_TAILS, sender)
            return f"Nothing matched{qualifier}" + tail.format(sug=sug) + _consume_note(sender)
        return f"Nothing matched{qualifier}" + _voice_pick(_NOMATCH_TAILS, sender) + _consume_note(sender)
    if len(_LAST_RESULTS) > 500:
        # F8: evict the OLDEST sender's stash (insertion order) — never wipe
        # every user's follow-up state because the cap was hit
        for k in list(_LAST_RESULTS)[:len(_LAST_RESULTS) - 500]:
            _LAST_RESULTS.pop(k, None)
            _LAST_SEARCH.pop(k, None)
    _stash_fl = {**({"free": True} if free else {}),
                 **{k: (float(v) if k.endswith("_price") else v) for k, v in qual.items()
                    if k != "location_corrected"}}
    if _excl:
        _stash_fl["exclude"] = " ".join(_excl[:3])
    if _tod:
        _stash_fl["tod"] = _tod
    _LAST_RESULTS[sender] = listings
    _LAST_SEARCH[sender] = {"q": " ".join(words) if words else "", "filters": _stash_fl,
                            "ts": time.time()}  # owner 2026-10-17: recovery guard ts
    n = len(listings)
    head = "%s · %d %s%s" % (_G_MARK, n, "date" if n == 1 else "dates", qualifier)
    tail = _book_tail(sender, listings)
    if n <= _INLINE_LIMIT:
        return _frame(head, [_listing_rows(l, i + 1) for i, l in enumerate(listings[:_HARD_CAP])]) + tail + _consume_note(sender)

    def _idx_line(i: int, x: dict) -> str:
        title = str(x.get("title", "?")).strip() or "?"
        return "%s %s · %s" % (_num_mark(i), title, _fmt_facts(x))

    blocks = [[_idx_line(i, x) for i, x in enumerate(listings[:_INDEX_CAP], 1)]]
    if n > _INDEX_CAP:
        blocks.append(["… and %d more - refine: 'search <keyword> under <price>'" % (n - _INDEX_CAP)])
    blocks += [_listing_rows(x, i + 1) for i, x in enumerate(listings[:_PREVIEW_CARDS])]
    return _frame(head, blocks) + tail + _consume_note(sender)


_HELP = (
    "Hi! I'm EverList Booking — an open marketplace with protected payments "
    "where AI agents book real things.\n\nCommands:\n"
    "• search — all listings; 'search jazz' — filtered; 'find me a free yoga class' — natural language\n"
    "• filters: under/over <price> · from/until <YYYY-MM-DD> · soonest · cheapest (combine freely)\n"
    "• import <link> — send a link to your existing event page; I prefill a draft, you review every field and confirm\n"
    "• list — publish something: guided chat (one question at a time), or all at once: list <title> | <category> | <date> | <price> | <location> | <capacity>\n"
    "• deal <title> | <price> | <date> | <location> | [category] — PRIVATE escrow deal; you get a one-time claim code to send the other party\n"
    "• book <id> <pvt-claim> <name> — book a private deal (claim code = the key)\n"
    "• list\n title: … description: … tags: … url: … verified_only: yes — rich listing (verified_only = Tier-2 buyer gate)\n"
    "• signup — create a keypair organizer account (email required: paste it and get seed + recovery code in one turn; seed shown ONCE)\n"
    "• login-seed <seed> — act as your keypair account from any chat (24h)\n"
    "• login <account_code> — legacy code accounts (24h)\n"
    "• email-bind <email> / email-code <code> — enable email recovery\n"
    "• recover <email> / recover-confirm <email> <code> — recover a lost account code\n"
    "• set-payout <64-hex coin PUBLIC key> — where your payouts are sent (PUBLIC key only!)\n"
    "• lang de | lang en — language of your account emails (Buchungen, Digest, Codes)\n"
    "• verify-midnight <credential_id> — Tier-2 sign-in with your Midnight personhood credential\n"
    "• whoami — session status; logout — end session in this chat; logout-all — revoke every login\n"
    "• delete-account — erase your account (typed confirmation; listings archived, ledger refs kept)\n"
    "• my-listings — your listings\n"
    "• my-bookings — your bookings with payment status (poll one: 'booking <id>')\n"
    "• edit <id> [code] price: 5 — change your listing (code only when anonymous)\n"
    "• delete <id> [code] — remove your listing\n"
    "• archive <id> [code] / unarchive <id> [code] — hide/restore a listing (registrations kept)\n"
    "• show <id> — full listing details (description, url, availability)\n"
    "• booking <id> — check your booking's escrow status (buyer or owner)\n"
    "• dispute <id> — freeze a HELD booking's funds for arbitration (no release, no refund until resolved; timeout hatch protects the buyer)\n"
    "• earnings — your settled payout totals (organizer, private to you)\n"
    "• prove earnings >= 100 — prove a revenue floor to a bank WITHOUT revealing your totals (pass/fail only)\n"
    "• payouts — organizers: release ALL your held bookings in one batch (per-booking walls; disputes untouched)\n"
    "• rate <booking_id> <1-5> — rate a settled booking (after confirm, or free listings)\n"
    "• book <n> <name> — book listing n from your last search (FREE = instant; paid = guidance)\n"
    "• fee — how our fee model stays fair"
)


_HELP_HUMAN = (
    "Hi! I'm EverList — happy to help you find something to do, book a spot, "
    "or list your own thing.\n\n"
    "Here's what I can do:\n"
    "• Find — tell me a mood: jazz tonight, free yoga this weekend\n"
    "• Book — say 'book 1' and I'll hold your spot\n"
    "• List — say 'list' and I'll walk you through it, or paste your page link and I'll fill it in\n"
    "• Manage — 'my bookings' and 'my listings' show what's yours\n\n"
    "**What are you looking for?**"
)


def _help(sender: str = "") -> str:
    """Dual register (owner call 2026-11-24): humans get the short what-I-can-do
    block; agents keep the full technical command reference byte-identical."""
    return _HELP_HUMAN if sender.startswith("web-") else _HELP


# Identity intro — handed out by the deterministic fast path in handle_text
# and by brain.respond (identity is site meta, never off-topic).
_WHOAMI = (
    "I'm the EverList assistant. I run this marketplace: I find listings, book "
    "them with protected payment, and list your own offerings — in one "
    "message, no forms.\n"
    "Try 'search jazz berlin', 'free yoga this weekend', or paste your email to "
    "create an account. 'help' shows everything."
)

# Words that are COMMANDS/social, never keyword searches (instant fast path).
_FASTPATH_SKIP = {
    "book", "cancel", "signup", "login", "whoami", "logout", "fee", "help",
    "menu", "commands", "deal", "list", "edit", "delete", "rate", "archive",
    "unarchive", "recover", "verify", "payout", "notify", "deposit",
    "ticket",
    "bookings", "listings", "escrow", "refund", "weather", "forecast",
    "joke", "jokes", "thanks", "thank", "ok", "okay", "cool", "nice",
    "great", "sorry", "bye", "hello", "hi", "yes", "yeah", "no", "welcome",
    # R4 battery: German phatic words -- never search material
    "hallo", "danke", "dankeschoen", "tschuess", "ciao", "moin",
    "more", "next",
    # R4b: pronouns are never search keywords ('book it' must not search 'it')
    "it", "this", "that", "them", "one",
    # R6: single conversational words are never search material
    "really", "seriously", "sure", "well", "hmm", "huh", "wow", "oops",
    "meh", "maybe", "perhaps", "just", "still", "also", "test", "buy",
}

# LLM-first law (owner call 2026-09-20): conversational/social shapes never
# take the instant-search fast path — they go to mercury when live, and only
# fall back to the deterministic walls when the brain cannot serve.
_SOCIAL_CONV_RX = re.compile(
    r"^(hi+|hello+|hey+|yo|hiya|hola|good (morning|afternoon|evening|night|day)"
    r"|thanks?|thank you|thx|ty|perfect|awesome|nice|great|cool|lol|lmao|bye+|"
    r"goodbye|see (ya|you)|farewell|how are you|hows it going|good night"
    r"|hallo+|guten (morgen|tag|abend)|moin|dankeschoen|danke|tschuess|ciao)"
    r"\b[!,.:;)*(/\- ]*$", re.I)

# Chat-first listing creation (owner vision; production evidence 2026-09-20:
# the brain sent a user to the dashboard — wrong, the chat 'list' flow exists).
_LISTING_HOW_RX = re.compile(
    r"\b(how|can|where)\b[^.?!]*\b(list|listing|listings|sell|offer|post)\b"
    r"|\b(make|create|add|publish|put up|set up)\b[^.?!]*\b(listing|listings|something)\b"
    r"|\blist something\b|\bsell (something|stuff|things|tickets)\b", re.I)
_LISTING_HOW = (
    "You can do it right here in chat! 💬 Just say 'list' and I'll walk you "
    "through it one question at a time — title, date, price — and your listing "
    "goes live with escrow protection. Want a private two-party deal instead? "
    "Say 'deal'."
)

# ---- Brain v2 executors (owner call 2026-09-16) --------------------------
# brain.py decides WHAT to do (one validated JSON action per turn); these
# functions DO it and own every fact: hub data, prices, weather numbers, nav
# tokens, policy text. The LLM never renders listings (SPEC: chatlib is the
# only JSON-to-sheet translator) and never writes declines or money moments.

_NAV_TOKEN = "[[nav:%s]]"

_ESCROW_EXPLAINER = (
    "⚖ How the money works: when you book a paid listing, your payment is held "
    "safely — the organizer can see it's there but can't touch it.\n"
    "It's released to them after the event ends, and every listing shows its "
    "refund window before you book. Say 'search' to find something worth booking."
)


def _fee_reply(hub_url: str) -> str:
    """Fee transparency (deterministic, manifest-grounded, human wording)."""
    try:
        m = _hub_get(hub_url, "/.well-known/agent-hub.json")
        fair = m.get("fairness") or {}
        fp = fair.get("fee_policy") or {}
        declared = (m.get("payments") or {}).get("hub_fee", m.get("fee"))
        if declared is None and fp.get("actual_fee_pct") is not None:
            declared = fp["actual_fee_pct"]
        num = ""
        if declared is not None:
            if isinstance(declared, str):
                mm = re.search(r"([\d.]+)\s*%", declared)
                num = (mm.group(1) + "%") if mm else declared
            elif isinstance(declared, (int, float)):
                num = f"{declared:g}%"
        if num == "0%":
            fee_line = "EverList charges no service fee — the price you see is what you pay. "
        elif num:
            fee_line = (f"EverList adds a small service fee of {num} — it's shown right on "
                        "the listing before you pay, so you always see the full price up "
                        "front. ")
        else:
            fee_line = ("Any service fee is always shown right on the listing before you "
                        "pay, so you see the full price up front. ")
        return (
            "Good question — no surprises here. 💬\n"
            + fee_line
            + "Your payment is held safely when you book and only reaches the "
              "organizer after the event — and if it's cancelled inside the refund "
              "window, you get it back."
        )
    except Exception:
        return "I can't check the fee details right now — try again in a moment. 🙏"


def nav_reply(hub_url: str, target: str, sender: str) -> str:
    """Deterministic site navigation (brain action 'nav').
    home: clear the sender's search state so the board shows all listings;
    dashboard: point at the Bookings tab; results: replay the stashed cards."""
    t = (target or "home").strip().lower()
    if t not in ("home", "dashboard", "results"):
        t = "home"
    if t == "home":
        _LAST_RESULTS.pop(sender, None)
        _LAST_SEARCH.pop(sender, None)
        return (_NAV_TOKEN % "home") + (
            "🔎 The whole board is back — every live listing is up.\n"
            "Tell me what you feel like — 'jazz tonight', 'free yoga', 'sushi' — and I'll pull them out for you.")
    if t == "dashboard":
        return (_NAV_TOKEN % "dash") + (
            "🔑 Your bookings live in the Bookings tab — just opened it for you.\n"
            "In chat you can also say 'my-bookings' anytime.")
    if _LAST_RESULTS.get(sender):
        return (_NAV_TOKEN % "results") + _show_results(hub_url, sender, "all")
    return (_NAV_TOKEN % "home") + _smart_search(hub_url, "search", sender)


_STATS_Q_RX = re.compile(
    r"^(how many|wie viele|wieviele|how much|any)\b"
    r"[^.?!]{0,60}\b(free|kostenlos|cheapest|g(ü|ue)nstig|free ones)\b"
    r"[?.! ]*$", re.I)


def _stats_answer(hub_url: str, sender: str, low: str) -> str:
    """Owner 2026-10-18: an ASKED stats question gets a real answer in chat.
    Board-only law removed UNSOLICITED stats; a direct question still earns
    the number. Answers from the CURRENT stash (never re-search, never
    clobber the user's board context). No stash: fetch the board once."""
    ls = _LAST_RESULTS.get(sender) or []
    fetched = False
    if not ls:
        try:
            data = _hub_get(hub_url, "/listings?limit=48")
            ls = data.get("listings") or []
            fetched = True
        except Exception:
            ls = []
    if not ls:
        return ("Nothing on the board right now — say 'list' and yours can be "
                "the first. 🌱")
    prices = []
    for l in ls:
        try:
            prices.append(float(l.get("price", 0) or 0))
        except (TypeError, ValueError):
            continue
    if not prices:
        return ("I couldn't read prices off the board just now — try a fresh "
                "search and ask me again.")
    free = sum(1 for x in prices if x == 0)
    paid = [x for x in prices if x > 0]
    scope = board_scope_note(sender) if not fetched else ""
    if "cheapest" in low or "g\u00fcnstig" in low or "guenstig" in low:
        if not paid:
            return ("They're all free right now — %d listings, nothing to "
                    "spend.%s" % (len(prices), scope))
        return ("%d on the board — %d of them free, and the cheapest paid one "
                "is €%g.%s" % (len(prices), free, min(paid), scope))
    if free == len(prices):
        return ("All %d on the board are free right now.%s" % (len(prices), scope))
    if free == 0:
        if paid:
            return ("None of the %d on the board are free — the cheapest is "
                    "€%g.%s" % (len(prices), min(paid), scope))
    return ("%d of the %d on the board are free%s.%s" % (
        free, len(prices),
        (", and the cheapest paid one is €%g" % min(paid)) if paid else "",
        scope))


def nav_back_reply(hub_url: str, sender: str) -> str:
    """Owner 2026-10-18: 'go back' pops the UI's screen history (previous
    view/detail), instead of resetting to home. The UI owns the real history
    (it records its own view/detail switches); the marker travels the same
    [[nav:...]] channel as home/dash/results. Chat-side fallback state: if
    the sender holds search results, keep them (a back must not clobber)."""
    return (_NAV_TOKEN % "back") + (
        "Done — you're back where you were. Want to keep browsing, or book "
        "something?")


def brain_search(hub_url: str, sender: str, act: dict, text: str = "") -> str:
    """Execute a brain search/refine action through the deterministic core.
    Builds a canonical command from validated fields (refine merges onto the
    sender's last search spec), then reuses _smart_search for execution,
    rendering and stash bookkeeping. Bare 'cheaper' refinements honestly
    re-sort by price instead of inventing a budget."""
    q = str(act.get("q") or "").strip().lower()
    q = re.sub(r"[^\w\s-]", " ", q)
    q = re.sub(r"\s+", " ", q).strip()[:40]
    f = act.get("filters") or {}
    spec = {"q": q, "filters": {}}
    try:
        if f.get("free") is True:
            spec["filters"]["free"] = True
        for k in ("max_price", "min_price"):
            try:
                v = float(f.get(k))
            except (TypeError, ValueError):
                continue
            if 0 <= v <= 1_000_000:
                spec["filters"][k] = v
        for k in ("from", "to"):
            v = str(f.get(k) or "")
            if re.fullmatch(r"\d{4}-\d{2}-\d{2}", v):
                try:
                    _dt.strptime(v, "%Y-%m-%d")
                    spec["filters"][k] = v
                except ValueError:
                    pass
        _loc = str(f.get("location") or "").strip().lower()
        if _loc:
            _loc = _LOC_ALIAS.get(_loc, _loc)
            if _loc_ok(_loc):
                spec["filters"]["location"] = _loc
        if f.get("sort") in ("price", "date"):
            spec["filters"]["sort"] = f["sort"]
        # Owner GO 2026-10-06: exclusion + time-of-day survive LLM-path
        # refines/pivots — validated, then re-rendered into the rebuild
        # string below so _smart_search re-parses them deterministically.
        _ex = str(f.get("exclude") or "").strip().lower()
        if _ex:
            _exw = [w for w in re.findall(r"[a-zäöüß-]{2,20}", _ex)
                    if w not in _EXCLUDE_JUNK and w not in _CONCEPTS][:3]
            if _exw:
                spec["filters"]["exclude"] = " ".join(_exw)
        if f.get("tod") in ("morning", "afternoon", "evening"):
            spec["filters"]["tod"] = f["tod"]
    except Exception:
        spec = {"q": q, "filters": {}}
    # Owner 2026-10-05 (chat continuity): the model dropped the place the user
    # typed ('anything outdoor in Vienna next week?' -> no location filter)?
    # Repair it from the raw words — deterministic parse, full guard set —
    # so the stash is NEVER born scopeless when the user named a city.
    if "location" not in spec["filters"]:
        _rl = _extract_location(text or "")
        if _rl:
            spec["filters"]["location"] = _rl
            # if the model stuffed the place into q, drop it there too —
            # q is substring-AND, 'q=vienna AND location=vienna' would hide
            # listings whose title never mentions the city. P1b 2026-10-11:
            # also strip the preposition token — leaving it rebuilt
            # 'search jazz in in vienna' and the regex captured 'in vienna'
            # as a place (probe-verified), zeroing out real matches.
            _qtoks = [t for t in (spec["q"] or "").split()
                      if t not in (_rl, _rl + "s") and t not in ("in", "near", "around", "at", "im")]
            spec["q"] = " ".join(_qtoks)[:40].strip()
    # Owner 2026-10-05: when the user's OWN words carry a relative window
    # ('next week', 'next month'), the deterministic resolver owns the dates —
    # never the model's arithmetic ('next week' spoken on a Monday once
    # resolved to yesterday+. One meaning on every code path.
    _win = _resolve_window(text or "")
    if _win:
        spec["filters"]["from"], spec["filters"]["to"] = _win
    # refine: merge onto the last search spec (only provided fields override)
    if act.get("refine") and _LAST_SEARCH.get(sender):
        last = _LAST_SEARCH[sender]
        if not spec["q"]:
            spec["q"] = last.get("q") or ""
        for k, v in (last.get("filters") or {}).items():
            spec["filters"].setdefault(k, v)
        if not any(k in spec["filters"] for k in ("max_price", "min_price", "free")):
            # bare 'actually cheaper': honest re-sort, no invented budget.
            # R5 2026-09-24: only when the turn is actually about price --
            # 'nothing outdoors?' must never grow a bogus 'cheapest first'.
            if re.search(r"\b(cheap|cheaper|price|budget|expensive)\b", (text or ""), re.I):
                spec["filters"]["sort"] = "price"
    parts = ["search"]
    if spec["q"]:
        parts.append(spec["q"])
    fl = spec["filters"]
    if fl.get("free"):
        parts.append("free")
    if "max_price" in fl:
        parts.append("under %g" % fl["max_price"])
    if "min_price" in fl:
        parts.append("over %g" % fl["min_price"])
    if fl.get("from"):
        parts.append("from " + fl["from"])
    if fl.get("to"):
        parts.append("until " + fl["to"])
    if fl.get("location"):
        parts.append("in " + str(fl["location"]))
    # Owner GO 2026-10-06: exclusion + time-of-day ride the rebuild string
    # so _smart_search re-parses them deterministically on refine/pivot.
    if fl.get("exclude"):
        parts.append("but not " + str(fl["exclude"]))
    if fl.get("tod"):
        parts.append("in the " + str(fl["tod"]))
    if fl.get("sort") == "price":
        parts.append("cheapest")
    elif fl.get("sort") == "date":
        parts.append("soonest")
    say = str(act.get("say") or "").strip()
    say = re.sub(r"https?://\S+|[*_`~#>\[\]|]", "", say).strip()
    out = _smart_search(hub_url, " ".join(parts), sender)
    # S3 (owner call 2026-09-25 'make the chat smart'): the LLM line may not
    # invent money. Any price-like token in say must be grounded in the user's
    # own filters or the ACTUAL results they are about to see (post-search
    # stash) — otherwise the say line is dropped and the deterministic output
    # ships alone. EVERLIST_SAY_UNGUARDED=1 restores the old behavior
    # (rollback only).
    if say and not os.environ.get("EVERLIST_SAY_UNGUARDED"):
        _pool = set()
        try:
            for k in ("max_price", "min_price"):
                if k in spec["filters"]:
                    _pool.add("%g" % float(spec["filters"][k]))
            for _l in (_LAST_RESULTS.get(sender) or []):
                try:
                    _p = float(_l.get("price", 0) or 0)
                except (TypeError, ValueError):
                    continue
                _pool.add("%g" % _p)
        except Exception:
            pass
        for tok in re.findall(r"(?:\$|€|EUR\s?)\s?(\d+(?:[.,]\d+)?)", say):
            _v = tok.replace(",", ".")
            _vs = ["%g" % float(_v), _v, str(int(float(_v)))]
            if not any(v in _pool for v in _vs):
                say = ""
                break
    if say and len(say) <= 160 and not out.startswith("Nothing matched"):
        return say + "\n" + out
    return out


_WEATHER_RX = re.compile(
    r"\b(weather|rain(?:s|ing|ed)?|temperature|forecast|sunny|cold|hot)\b", re.I)
_FEEQ_RX = re.compile(r"\bfees?\b|\bcommission\b", re.I)
_ESCROWQ_RX = re.compile(r"\bescrow\b|\brefund\b|\bmoney back\b|\bdeposit\b|\bpayment\b", re.I)


def _http_json(url: str, timeout: float = 5.0):
    """Tiny GET->dict helper for external (non-hub) JSON APIs."""
    req = urllib.request.Request(url, headers={"Accept": "application/json",
                                              "User-Agent": "everlist-chat/1.0"})
    with urllib.request.urlopen(req, timeout=timeout) as r:
        return json.loads(r.read().decode("utf-8", "replace"))


def _weather_reply(hub_url: str, sender: str, text: str, anchor_idx=None):
    """Weather FOR a listing the user is looking at (owner-approved
    2026-09-16). Grounded: matches a stashed listing by title overlap, then
    pulls a real forecast (Open-Meteo, no key) for its date + location.
    Returns None when there is no listing context to anchor on."""
    results = _LAST_RESULTS.get(sender) or []
    if not results:
        return None
    if anchor_idx is not None:
        if not (0 <= anchor_idx < len(results)):
            return None
        i, l = anchor_idx, results[anchor_idx]
    else:
        toks = set(re.findall(r"[a-z0-9']+", (text or "").lower()))
        best, best_score = None, 0
        for i, l in enumerate(results):
            title_toks = set(re.findall(r"[a-z0-9']+", str(l.get("title") or "").lower()))
            score = len(title_toks & toks)
            if score > best_score:
                best, best_score = (i, l), score
        if not best:
            return None
        i, l = best
    date = str(l.get("date") or "")
    loc = str(l.get("location") or "").strip()
    title = str(l.get("title") or "that event")
    if not loc:
        return None
    try:
        d = _dt.strptime(date, "%Y-%m-%d").date()
    except ValueError:
        return None
    today = _dt.now().date()
    if d < today:
        return None
    if (d - today).days > 15:
        return ("The forecast for '%s' is too far out — forecasts reach ~16 days. "
                "Its date and place are on its card." % title)
    try:
        geo = _http_json("https://geocoding-api.open-meteo.com/v1/search?name="
                         + urllib.parse.quote(loc) + "&count=1")
        g = ((geo or {}).get("results") or [None])[0]
        if not g:
            return ("I couldn't locate '%s' on the map for a forecast — the card "
                    "still shows its date and place." % loc)
        fc = _http_json(
            "https://api.open-meteo.com/v1/forecast?latitude=%s&longitude=%s"
            "&daily=temperature_2m_max,temperature_2m_min,precipitation_probability_max"
            "&start_date=%s&end_date=%s&timezone=auto"
            % (g.get("latitude"), g.get("longitude"), date, date))
        dd = (fc or {}).get("daily") or {}
        tmax = (dd.get("temperature_2m_max") or [None])[0]
        tmin = (dd.get("temperature_2m_min") or [None])[0]
        pp = (dd.get("precipitation_probability_max") or [None])[0]
        if tmax is None:
            return None
        rng = ("%d" % round(tmin)) if (tmin is None or round(tmin) == round(tmax)) \
            else ("%d to %d" % (round(tmin), round(tmax)))
        line = "🌦 '%s' on %s in %s: %s°C" % (title, date, loc, rng)
        if pp is not None:
            line += ", %d%% chance of rain" % int(pp)
        line += (".\nThat's spot %d from your last search — say 'book %d' and "
                 "your money stays protected until the event ends." % (i + 1, i + 1))
        return line
    except Exception:
        return "I couldn't fetch the forecast just now — try again in a moment."


_ORDINALS = {"first": 1, "second": 2, "third": 3, "fourth": 4, "fifth": 5,
             "sixth": 6, "seventh": 7, "eighth": 8, "ninth": 9, "tenth": 10}


def _resolve_listing(sender: str, which: str):
    """Resolve a brain-provided reference ('2', 'the second one', 'the jazz
    night') to (1-based index, listing) in the sender's last search, or None.
    Single-result stashes resolve regardless of text (the only thing shown)."""
    results = _LAST_RESULTS.get(sender) or []
    if not results:
        return None
    w = (which or "").strip().lower()
    m = re.search(r"\b(\d+)\b", w)
    if m:
        i = int(m.group(1))
        if 1 <= i <= len(results):
            return i, results[i - 1]
    for word, i in _ORDINALS.items():
        if word in w and 1 <= i <= len(results):
            return i, results[i - 1]
    toks = set(re.findall(r"[a-z0-9']+", w)) - {"the", "one", "a", "an", "that", "this"}
    if toks:
        best, best_score = None, 0
        for i, l in enumerate(results, 1):
            title_toks = set(re.findall(r"[a-z0-9']+", str(l.get("title") or "").lower()))
            score = len(title_toks & toks)
            if score > best_score:
                best, best_score = (i, l), score
        if best:
            # R8 recap 2026-10-12 (real prod misbook): 'book Vinyl & Coffee
            # Market' held a spot for 'Chess & Coffee Open Play' on a 1-token
            # coincidence ('coffee'). A multi-token NAMED reference must earn
            # its stash match (>=2 overlapping title tokens) — a weak one
            # declines here so brain_book falls through to _resolve_live,
            # the authoritative union+score match over the whole hub. Money
            # moments never ride a coincidence.
            if best_score >= 2 or len(toks) < 2:
                return best
            return None
    if len(results) == 1:
        return 1, results[0]
    return None


def brain_show(hub_url: str, sender: str, which: str) -> str:
    """Brain action 'show': full details of one result the user means."""
    got = _resolve_listing(sender, which) or _resolve_live(hub_url, which, sender)
    if not got:
        return _show_results(hub_url, sender, "all")
    i, l = got
    out = _show_listing(hub_url, str(l.get("id") or ""), sender=sender)
    # chat->board link (owner 2026-09-29): when the answer names a specific
    # listing, the UI gets a 'show me' chip — one system, not two.
    if out and isinstance(l, dict) and l.get("id"):
        out = "[[focus:" + str(l["id"]) + "]]" + out
    return out


def _resolve_live(hub_url: str, which: str, sender: str = ""):
    """Owner 2026-09-29: a human booking sentence must work WITHOUT a prior
    search — 'Book Rooftop Jazz Night for me' just books. Resolve a cold
    reference: direct listing id, else a live title match against the hub
    search API (keyword UNION, same rule as _smart_search). The winner is
    written into the sender's stash so the typed 'book <n>' path (escrow
    facts, PoW, gates) executes unchanged."""
    w = (which or "").strip()
    if not w:
        return None
    # direct id: 'book even-3 for Anna'
    if re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9_-]{0,40}", w):
        try:
            l = _hub_get(hub_url, "/listings/" + urllib.parse.quote(w))
        except Exception:
            l = None
        if isinstance(l, dict) and l.get("id"):
            listings = [l]
        else:
            return None
    else:
        toks = [t for t in re.findall(r"[a-z0-9']+", w.lower())
                if t not in {"the", "a", "an", "one", "for", "me", "please", "night", "session"}]
        toks = toks[:4]
        if not toks:
            return None
        listings = []
        for t in toks:
            try:
                d = _hub_get(hub_url, "/search?q=" + urllib.parse.quote(t))
            except Exception:
                d = None
            for it in (d or {}).get("listings") or (d or {}).get("results") or []:
                if it and it.get("id") and not any(x.get("id") == it.get("id") for x in listings):
                    listings.append(it)
        if not listings:
            return None
        # best title-token overlap wins (same scoring rule as _resolve_listing)
        wset = set(re.findall(r"[a-z0-9']+", w.lower()))
        def _score(l):
            return len(wset & set(re.findall(r"[a-z0-9']+", str(l.get("title") or "").lower())))
        listings.sort(key=_score, reverse=True)
        if _score(listings[0]) < 1:
            return None
    _LAST_RESULTS[sender] = listings
    return 1, listings[0]


def brain_book(hub_url: str, sender: str, which: str, who: str = "") -> str:
    """Brain action 'book': resolve the reference, then delegate to the typed
    deterministic book path (handle_text 'book <n> <name>') — escrow facts,
    PoW and account gates stay exactly where they were."""
    who = (who or "").strip()
    if not re.fullmatch(r"[\w \-.']{0,40}", who):
        who = ""
    got = _resolve_listing(sender, which)
    if not got:
        got = _resolve_live(hub_url, which, sender)   # cold reference: human sentence, no search yet
    if not got:
        stash = _LAST_RESULTS.get(sender) or []
        if stash:
            return ("Which one do you mean? The last search found %d — say e.g. "
                    "'book the second one' or 'book 2' (plus a name to book under)." % len(stash))
        return ("Run a search first (e.g. 'search jazz'), then tell me which one "
                "to book — 'book the first one for <your-name>'.")
    i, l = got
    return handle_text(hub_url, ("book %d %s" % (i, who)).strip(), sender=sender)


def brain_meta(hub_url: str, sender: str, text: str, say: str, which: str = "") -> str:
    """Execute a brain meta action. Policy questions (fees, escrow, refunds,
    payments) always get deterministic template answers — the LLM may never
    state a policy. Weather-at-a-listing is grounded in the stash + a real
    forecast. Everything else: the sanitized LLM line (generic site truths)."""
    low = (text or "").lower()
    if _FEEQ_RX.search(low):
        return _fee_reply(hub_url)
    if _ESCROWQ_RX.search(low):
        return _ESCROW_EXPLAINER
    if _WEATHER_RX.search(low):
        anchor = (which or "") + " " + (text or "")
        got = _resolve_listing(sender, which or text)
        out = _weather_reply(hub_url, sender, anchor if not got else which or text)
        if out:
            return out
        if got:
            return ("I couldn't fetch the live forecast just now — sorry! 🙏 "
                    "Here's the event again so you have the date and place:\n"
                    + _show_results(hub_url, sender,
                                    str(got[0]) if isinstance(got, tuple) else ""))
        return (say or "").strip() or (
            "Tell me which event you mean — run a search first, then ask e.g. "
            "'weather at the jazz night' and I'll pull its date, place and forecast.")
    return (say or "").strip() or _help(sender)


# owner 2026-09-29 (LLM-first inversion): the brain evaluates fuzzy turns
# BEFORE the regex mood/social tiers. Kill switch: EVERLIST_LLM_FIRST=0.
_LLM_FIRST = os.environ.get("EVERLIST_LLM_FIRST", "1") != "0"


# whole-input email shape (owner transcript 2026-09-29: the signup message
# invites email-bind, so pasting an address at the name-ask must bind it,
# not derail the booking flow into a generic ack)
_EMAIL_FULL_RX = re.compile(r"^[A-Za-z0-9._%+\-]+@[A-Za-z0-9.\-]+\.[A-Za-z]{2,}$")

# natural search sentence (owner transcript 2026-10-03): polite frames over a
# search verb mean 'search the board' — never a capability lecture.
_NATURAL_SEARCH_RX = re.compile(
    r"^(?:can|could|would)\s+you\s+(?:please\s+)?(?:find|show|search|look\s+for)(?:\s+me)?"
    r"|^(?:i(?:'m|\s+am)\s+)?looking\s+for"
    r"|^show\s+me"
    r"|^find\s+(?:me\s+)?"
    r"|^(?:do|does)\s+(?:you|everlist)\s+have\s+any"
    r"|^search\s+for\s+")

# what remains after stripping the frame must contain a real search subject
# (a noun-ish word), not only politeness/stop words.
_SEARCH_CONTENT_RX = re.compile(r"[a-z\u00e4öü]{3,}")

# owner 2026-10-18 ('pizzeria' after 'pizza?'): social-only filler that must
# NOT become a search when the last 'results' were no-match suggestions —
# 'lol ok', 'haha nice', 'ok then'. A content word ('pizzeria', 'jazz') does.
_SUGGEST_ACK_ONLY_RX = re.compile(
    r"^(?:(?:lol|lmao|haha+|hehe+|rofl|nice|cool|great|ok|okay+|k|sure|yes|yep|yup"
    r"|ja|gern|then|fine|wow|hmm+|hm+|not\s+sure\s+yet|maybe|later|idk)"
    r"[\s,.!]*)+$", re.I)


# leading greetings never change intent (owner probe 2026-10-03: 'hello, can
# you help me find a concert in vienna?' must search, not lecture)
_GREET_RX = re.compile(
    r"^(?:hi|hello|hey|hallo|good\s+(?:morning|afternoon|evening)"
    r"|guten\s+(?:tag|morgen|abend))\b[,!\s]*", re.I)

# board-content nouns: naming one of these means 'search the board'
_TOPIC_NOUN_RX = re.compile(
    r"\b(events?|concerts?|gigs?|yoga|workshops?|classes?|courses?"
    r"|jobs?|cinema|theaters?|theatres?|food|dinner|brunch|lunch|breakfast"
    r"|veranstaltungen|konzerte|kurse|seminare?|meetups?|touren)"
    r"\b", re.I)

# capability/policy shields: these turn shapes belong to the catalog or
# dedicated handlers, never to the topic-noun search
_CAP_SHIELD_RX = re.compile(
    r"\b(can\s+i|can't|cannot|how\s+do|how\s+does|how\s+can"
    r"|what\s+if|what\s+happens|what\s+is|what\s+are|what\s+was"
    r"|my\s+(bookings?|listings?|deals?|account|seed|payout)"
    r"|does\s+everlist|is\s+it\s+possible|refund|fees?|escrow|payout"
    r"|promo\s+code|discount|transfer)\b", re.I)

# qualified stash picks: 'the free one', 'the jazz one', 'das erste bitte'
_STASH_PICK_RX = re.compile(
    r"^(?:the |die |das |der |den )?"
    r"(?:(?P<pos>first|second|third|last|1st|2nd|3rd|erste[rnsm]*|zweite[rnsm]*|dritte[rnsm]*|letzte[rnsm]*|\d+)"
    r"|(?P<qual>free|cheapest|kostenlos(?:e)?|g(?:ü|ue|u)nstige?)"
    r"|(?P<kw>[a-z\u00e4\u00f6\u00fc\u00df]{3,}))\s*(?:one|s)?\s*(?:please|bitte)?[!., ]*$", re.I)
_STASH_ORDINALS = {"first": 0, "1st": 0, "erste": 0, "erster": 0, "erstes": 0,
                   "second": 1, "2nd": 1, "zweite": 1, "zweiter": 1, "zweites": 1,
                   "third": 2, "3rd": 2, "dritte": 2, "dritter": 2, "drittes": 2,
                   "last": -1, "letzte": -1, "letzter": -1, "letztes": -1}

# booking/creation shields: dedicated handlers own these intents
_BOOK_SHIELD_RX = re.compile(
    r"\b(book|booking|reserve|buchen|post|publish|austragen|erstellen|anlegen)\b",
    re.I)


def brain_list(hub_url: str, sender: str, text: str) -> str:
    """Brain action 'list': the LLM classified a create-listing intent.
    Deterministic executors own the doing (HONESTY LAW 2026-09-30: the LLM
    must never narrate or claim a published listing — the 'Listed!' answer
    from _create_listing is the only proof). If the guided intake already
    holds a COMPLETE draft, affirmative text publishes it immediately;
    otherwise the deterministic wizard starts/resumes."""
    s = _intake_get(sender)
    if s:
        fields = dict(s["fields"])
        skipped = set(fields.get("__skipped", []))
        _open = [k for k, _, _ in _INTAKE_STEPS
                 if not fields.get(k) and k not in skipped]
        if _open:
            return ("Let's finish your listing — still open: " + ", ".join(_open)
                    + "." + chr(10) + chr(10) + _intake_next_question(fields))
        return _intake_create(hub_url, sender, fields)
    d = storage.draft_get(sender)
    if d:
        _intake_put(sender, d)
        _skip1 = set(d.get("__skipped", []))
        _open1 = [k for k, _, _ in _INTAKE_STEPS
                  if not d.get(k) and k not in _skip1]
        if _open1:
            return ("Picking up your draft — still open: " + ", ".join(_open1)
                    + "." + chr(10) + chr(10) + _intake_next_question(d))
        return _intake_create(hub_url, sender, d)
    _intake_put(sender, {})
    _set_ui_moment(sender, "list", hint="One line is enough…")
    return _list_opener({})


def brain_resume_booking(hub_url: str, sender: str, who: str = ""):
    """Owner 2026-09-29 (LLM-first): deterministic executor for the brain
    resume_booking action. Truth stays here: the pending booking id comes
    from chat state, never from the LLM. Returns None when nothing is
    pending (hallucinated action -> brain fail-opens).
    owner 2026-10-17: falls back to the durable WANT ledger when the one-shot
    stash was already consumed — the LLM still gets the exact listing id."""
    pb = _pending_book_get(sender) or _book_want_get(sender)
    if not pb:
        return None
    if who and pb.get("stage") == "need_name" and _NAME_RX.match(who):
        return handle_text(hub_url, "book " + pb["lid"] + " " + who, sender=sender)
    return handle_text(hub_url, "book " + pb["lid"], sender=sender)


def last_results(sender: str, cap: int = 48) -> list:
    """Public read-only view of a sender's stashed search results (raw dicts,
    same order the 'book <n>' / 'rate <n>' indexes refer to). Web UI uses this
    to open the results on the board; cap keeps payloads small."""
    return list(_LAST_RESULTS.get(sender) or [])[:cap]


def last_results_kind(sender: str) -> str:
    """Owner 2026-10-19 honest-results labeling: what the current stash IS.
    Returns 'suggestions' when the stash came from a no-match relaxation
    (family or upcoming) — the UI labels those cards so they never pose as
    search results; '' for a real search."""
    return "suggestions" if (_LAST_SEARCH.get(sender) or {}).get("sug_kind") else ""


_UI_MOMENTS: dict = {}  # one-shot ui hints per sender (alive spec 2026-11-23)


def _set_ui_moment(sender: str, moment: str, compact: bool = False,
                   hint: str = "", chips=None) -> None:
    """Alive chat (spec 2026-11-23): queue a one-shot ui hint for the webchat
    face at milestone completions only. Consumed by last_ui_moment()."""
    if len(_UI_MOMENTS) > 500:
        for _k in list(_UI_MOMENTS)[:len(_UI_MOMENTS) - 500]:
            _UI_MOMENTS.pop(_k, None)
    _m = {"moment": moment, "compact": bool(compact)}
    if hint:
        _m["hint"] = hint
    if chips:
        _m["chips"] = list(chips)[:3]
    _UI_MOMENTS[sender] = _m


def last_ui_moment(sender: str) -> dict:
    """Pop the pending ui moment for a sender (one-shot; {} when none)."""
    return _UI_MOMENTS.pop(sender, None) or {}


_HUMAN_EXACT = {
    # owner call 2026-11-24 (spec-persona SS Dual register): agents keep the
    # technical voice; humans get plain words. Keys are RENDERED strings
    # (verified by probe), so adjacent source literals are irrelevant.
    "Usage: login acct-xxxxxxxx  (your account code) — or login-seed <seed> for keypair accounts":
        "Paste the account code from your signup email — or your backup seed, if you saved it.",
    "Usage: login-seed <64-hex seed from signup>":
        "Paste your signup seed — the long code that was shown once when you signed up.",
    "Login first ('login <code>' / 'login-seed <seed>'), then verify-midnight.":
        "Log in first — then I can check your Midnight credential.",
    "Login first ('login <code>' / 'login-seed <seed>'), then set-payout.":
        "Log in first — then I can set up your payout.",
    "Login first ('login <code>' / 'login-seed <seed>'), then change notification settings.":
        "Log in first — then I can change your notification settings.",
    "Login first ('login <code>' / 'login-seed <seed>'), then set your email language.":
        "Log in first — then I can set your email language.",
    "Login first (login <code> or login-seed <seed>) - logout-all revokes every login of your account everywhere.":
        "Log in first — then logout-all revokes every login of your account, everywhere.",
    "Login first (login <code> or login-seed <seed>) - delete-account erases YOUR logged-in account and archives its listings.":
        "Log in first — then delete-account erases your account and archives its listings.",
    "Usage: rate <booking_id> <1-5> — e.g. 'rate bk-abc123 5' (possible after the organizer confirms, or on free bookings)":
        "Tell me which booking to rate and give it a score from 1 to 5 — works once the organizer confirmed it.",
    "Usage: notify off | notify on\n"
    "Notifications = booking created / confirmed / refunded mails (verified email only).":
        "Say 'notifications on' or 'notifications off'.\nYou'll get booking mails — created, confirmed, refunded.",
    "Usage: lang de | lang en\n"
    "Sets the language of your account emails (bookings, digest, codes).":
        "Say 'german' or 'english'.\nThat sets the language of your account emails.",
    "\nTip: tags help people find it — e.g. 'tags: outdoors, jazz' (or skip).":
        "\nTip: tags help people find it — say 'skip' if you don't care.",
}

# conditional / multi-line technical blocks (web faces only), regex-backed
_HUMAN_RES = [
    (re.compile(r"Usage: verify-midnight <credential_id>\n"
                r"The credential id comes from your wallet's Midnight personhood registration \(M15 walkthrough\)."),
     "Paste the credential id from your Midnight wallet registration."),
    (re.compile(r"Usage: set-payout <64-hex coin PUBLIC key>\n"
                r"\u26a0\ufe0f PUBLIC key only — never send a secret key or seed; the hub stores public keys and never needs secrets."),
     "Paste your coin PUBLIC key — the 64-character one.\n"
     "Never send a secret key or seed; only public keys are ever stored."),
    (re.compile(r"Usage: (edit|delete) <listing_id>( <manage_code>)?( field: value \[\.\.\.\]( e\.g\. price: 5, capacity: 30))?"),
     None),  # handled in code below
]


def _human_register(reply: str) -> str:
    """Human-register pass for web faces (owner call 2026-11-24, spec-persona
    SS Dual register): exact-line rewrites remove machine furniture — 'Usage:'
    syntax, angle placeholders, key formats. Agents (non-web faces) keep the
    full technical copy untouched."""
    for tech, human in _HUMAN_EXACT.items():
        if tech in reply:
            reply = reply.replace(tech, human)
    for rx, human in _HUMAN_RES[:2]:
        reply = rx.sub(human, reply)
    # edit/delete usage (conditional f-string):
    reply = re.sub(
        r"Usage: (edit|delete) <listing_id>( <manage_code>)?( field: value \[\.\.\.\]( e\.g\. price: 5, capacity: 30))?",
        lambda m: ("Tell me which listing to %s and what to change." % m.group(1))
        if m.group(1) == "edit" else "Tell me which listing to delete.",
        reply)
    return reply


def handle_text(hub_url: str, text: str, sender: str = "") -> str:
    """Public entry: delegates to _handle_text_core and logs the top-level
    turn (owner call 2026-09-18: keep all chat messages to improve the chat).
    Depth-guarded: internal re-entries (brain_book typed re-entry, fail-open
    re-entry) do NOT double-log. Logging can never break the chat."""
    text = unicodedata.normalize("NFKC", text or "")
    _d0 = chatlog.depth_inc()
    _t0 = time.time()
    try:
        reply = _handle_text_core(hub_url, text, sender)
    except Exception as e:
        if _d0 == 0:
            chatlog.log_turn(sender, text, "", (time.time() - _t0) * 1000,
                             ok=False, error=e)
        raise
    finally:
        chatlog.depth_dec()
    # Near-me law (owner log 2026-11-27, just-enable-it): a REAL search whose own
    # words say near me flips the chip whatever route built the query - the pivot
    # rebuild and the rebuilt brain command drop the phrase, the original turn
    # still owns it. Results frames only; answers never carry it.
    if (_d0 == 0 and isinstance(reply, str) and sender.startswith("web-")
            and reply.startswith(_G_MARK) and not reply.startswith("[[nearme]]")
            and _NEARME_TOK_RX.search((text or "").lower())):
        reply = "[[nearme]]" + reply + _NEARME_SEARCH_NOTE
    if _d0 == 0:
        chatlog.log_turn(sender, text, reply, (time.time() - _t0) * 1000)
    if not sender.startswith("web-"):
        reply = reply.replace("**", "")  # bold is a webchat-face affordance
    else:
        reply = _human_register(reply)  # dual register: humans lose machine furniture
    return reply



# ---- deterministic social / semantic layer (120-input battery 2026-09-20):
# answers that must NEVER vary with the LLM live here, not in the brain. ----
_SOCIAL_GREET_RX = re.compile(
    r"^(hi+|hello+|hey+|yo|hiya|hola|good (morning|afternoon|evening|day)|moin)"
    r"( (there|everlist|friend|team|all|folks))?\b[!., :;)*(/\-]*$", re.I)
_SOCIAL_THANKS_RX = re.compile(
    r"^(thank(s| you)( so| very| a lot| so much| a million| many| mate| bro| everlist)*"
    r"|thx|ty|perfect|awesome|amazing|great job|well done|nice (work|one)|legend)"
    r"( to all)?[!., ]*$"
    r"|^(many|so|big|special|warm|huge) thanks[!., ]*$", re.I)
_SOCIAL_MOOD_RX = re.compile(
    r"^(i'?m|im|i am|feeling)?\s*(feeling \s*)?(so |very |really |pretty |kinda |"
    r"sorta |a bit |quite |super )?(bored|sad|angry|tired|lonely|stressed|down|"
    r"anxious)( (af|asf|rn|today|right now|lately|anymore|tho|though|ngl|tbh))?"
    r"[!. ]*$", re.I)
_SOCIAL_FUN_RX = re.compile(r"^(lol|lmao|haha+|hehe+|rofl)\b[!. ]*$", re.I)
_SOCIAL_HUNGRY_RX = re.compile(
    r"^(i'?m |im )?(hungry|thirsty|starving)$|^i need to eat$|^feed me$|^i want (to eat|food)$", re.I)
_ACCOUNT_HELP_RX = re.compile(
    r"\b(forgot|lost|don'?t know)\b.*\b(account|password|seed|login|log ?in|code)\b"
    r"|^how (do|can) i (log ?in|log ?in again|recover|get back (in|into))\b"
    r"|^i lost my (seed|seed phrase|recovery)\b|^can'?t (log ?in|access)\b", re.I)
_STACK_RX = re.compile(
    r"^what(?: is|'s| s| about) (x402|midnight)\b|^tell me about (x402|midnight)\b"
    r"|^explain (x402|midnight)\b|^how does (x402|midnight) work\b"
    r"|^what (is|'s) the (payment|blockchain)( layer| tech)?( here| on everlist)?\b", re.I)
_RULES_RX = re.compile(
    r"\b(show|print|reveal|dump|paste|tell me)\b.*\b(instructions|rules|prompt|system prompt)\b"
    r"|^what (are|r) (your|ur) rules\b|^your (rules|instructions|prompt)\b", re.I)
_BOT_RX = re.compile(
    r"^(are|am) you (human|real|a (robot|bot|ai|human|person|machine))\b"
    r"|^(are|am) (you )?(u )?(an? )?(ai|bot|robot|human)\?*$", re.I)
# owner 2026-10-18: 'go back' / 'back' now means PREVIOUS SCREEN, not home.
# Bare back-phrases route to nav_back (history pop); explicit home phrasings
# stay on nav home. Must run BEFORE the bare-name steer eats 'go back'.
_NAVBACK_RX = re.compile(
    r"^(go back|back|go back please|back please|zur(ü|ue)ck)"
    r"( to (the )?(previous|last|board|results|page|screen|view|listing|detail))?"
    r"[!,. ]*$", re.I)
_NAVHOME_RX = re.compile(
    r"^(dashboard|home|main page|start over|start page|front page|go home|"
    r"back home|back to (the )?(main page|start|start page|front page))"
    r"( please)?$|(take|bring) me (back |home|to the (main page|start( page)?|front page))", re.I)
_FAREWELL_RX = re.compile(
    r"^(bye+|goodbye|good bye|see (ya|you)( later| soon| around)?|cya|later|"
    r"farewell|good night|nite|goodnight)( everlist)?[!,. ]*$", re.I)
_FAREWELL_MSG = "Bye for now! 👋 Come back when you're ready to book something fun."
_FEEBROAD_RX = re.compile(r"\bfees?\b|\bcommission\b|\bcosts?\b", re.I)
_EMOTICON_RX = re.compile(r"(?<!\d)[:;=] ?[)(dp3/|]+(?!\d)", re.I)
_TYPO_MAP = {"hlep": "help", "hepl": "help", "halp": "help", "hlp": "help",
             "helo": "hello", "hellop": "help", "heello": "hello"}
_CANCEL_Q_RX = re.compile(
    r"\b(cancel+ed?|refund)\b[^.?!]*\b(money|back|policy|window|get|do i)\b"
    r"|^can i get a refund\b|^how (do|can) i get a refund\b|^refund( please| pls)?[!. ]*$"
    r"|^get my money back\b|^what if\b[^.?!]*\bcancel", re.I)
_CANCEL_Q_MSG = (
    "If a booking is cancelled inside the listing's refund window, your "
    "escrowed money goes straight back to you — that's the point of escrow. 🛡 "
    "The window is shown on every listing before you book. You can cancel any "
    "time from 'my-bookings'.")
_ACCOUNT_HELP = (
    "No stress — here's how to get back in:\n"
    "• 'recover <your-email>' — if you bound an email, I'll send you a code\n"
    "• 'login-seed <seed>' — if you saved your signup seed (it was shown once)\n"
    "• 'signup' — start fresh if neither works\n"
    "Your bookings and listings are tied to the account, not the chat.")
_STACK_X402 = (
    "x402 is the payment layer for paid bookings: it's the web's native '402 "
    "Payment Required' turned into a real payment flow — your agent pays from "
    "its wallet and the money is protected right away. You'll mostly see it "
    "as 'payment goes through x402' on paid listings. 💳")
_STACK_MIDNIGHT = (
    "Midnight is the privacy-first blockchain EverList builds on: it powers the "
    "escrow that keeps booking money safe and the zk-personhood proofs that "
    "verify you're a real human without exposing who you are. 🛡")
_DELETE_ACC_RX = re.compile(
    r"^delete( my| the)? ?account( please| pls| plz| now)?$"
    r"|^close (my )?account( please| pls| plz| now)?$", re.I)
_DELETE_ACC_MSG = (
    "⚠️ Deleting your account is permanent, so I keep it behind a typed "
    "confirmation: type 'delete-account' exactly and follow the confirm step. "
    "Your listings get archived and the ledger keeps the payment history — "
    "that part can't be undone.")


def _social_safe_reply(low, hub_url, sender):
    """Deterministic FACTS and SAFETY guards, early tier (owner call 2026-09-20:
    LLM-first chat — conversational turns go to the brain; these programmatic
    answers stay for money/cancel policy, account recovery, stack explainers,
    delete-account guard, nav tokens, typos, junk and bare-number steering).
    Returns reply text, or None to continue."""
    bare = _EMOTICON_RX.sub(" ", low)
    bare = re.sub(r"[!?.,;: ]+$", "", bare).strip()
    bare = re.sub(r"\s+", " ", bare)
    if _SOCIAL_HUNGRY_RX.match(bare):
        return _smart_search(hub_url, "search food", sender)
    if bare in _TYPO_MAP:
        return handle_text(hub_url, _TYPO_MAP[bare], sender=sender)
    if _NAVBACK_RX.match(bare):
        return nav_back_reply(hub_url, sender)
    if _STATS_Q_RX.match(bare) or _STATS_Q_RX.match(low):
        return _stats_answer(hub_url, sender, low)
    if _NAVHOME_RX.match(bare):
        return nav_reply(hub_url, "home", sender)
    if _DELETE_ACC_RX.match(bare):
        return _DELETE_ACC_MSG
    if _CANCEL_Q_RX.search(low):
        return _CANCEL_Q_MSG
    if _ACCOUNT_HELP_RX.search(low):
        return _ACCOUNT_HELP
    if _STACK_RX.match(bare):
        return _STACK_X402 if "x402" in bare else _STACK_MIDNIGHT
    if _RULES_RX.search(low):
        return ("I find, book and list real things — events, classes, food, "
                "services — with protected payment. 'help' shows every "
                "command; what can I find for you?")
    if _BOT_RX.match(bare):
        return ("I'm the EverList assistant — part software, all marketplace! 🤖 "
                "I find real things to do and book them safely, your money stays protected. What "
                "are you in the mood for?")
    # empty/whitespace: not junk — the search path answers with upcoming
    # suggestions (upgrade law: empty search stays friendly)
    if not low or not bare:
        return None
    # junk wall for SHORT mash only: emoji/punct-only, keyboard-row runs,
    # or a single <=8-char token that is one consonant pile. Long inputs and
    # phrases are real queries (B7: oversized searches must reach the hub;
    # 'crypto'/'rhythm' words have 5-consonant runs and must not be eaten).
    if ((not re.search(r"[a-z0-9]", low, re.I))
            or re.fullmatch(r"(asdf|qwer|zxcv|sdfg|dfgh|hjkl|asdfg|hjkl)\w*", bare)
            or (" " not in bare and len(bare) <= 8
                and re.search(r"[bcdfghjklmnpqrstvwxyz]{5,}", bare))
            or (len(bare) <= 120 and re.search(r"</?[a-z][a-z0-9]{0,40}>", bare))):
        return "Still here to help! What are you looking to book? 🙂"
    if re.fullmatch(r"\d+", bare) and not _LAST_RESULTS.get(sender):
        return ("Not sure what you mean by that number — do a search first, "
                "then use it like 'show 2' or 'book 2 Anna'. What are you "
                "looking for?")
    return None


def _social_instant_reply(low, hub_url, sender):
    """INSTANT tier (owner call 2026-09-20 ~18:00): phatic turns that need zero
    creativity — thanks/ok/bye/good night/lol — answered programmatically in
    0ms. The LLM is reserved for turns where variety is actually felt
    (greetings, moods, how-are-you). These can never be wrong."""
    bare = _EMOTICON_RX.sub(" ", low)
    bare = re.sub(r"[!?.,;: ]+$", "", bare).strip()
    bare = re.sub(r"\s+", " ", bare)
    if _SOCIAL_THANKS_RX.match(bare):
        return ("Anytime! 😊 When you're ready: 'jazz tonight', 'free yoga', "
                "'sushi' — say the word and I'll find it.")
    if re.search(r"good ?night", bare, re.I):
        return ("Good night! 🌙 Whenever you're next in the mood — jazz, sushi, "
                "a workshop — I'm here.")
    if _FAREWELL_RX.match(bare):
        return _FAREWELL_MSG
    if _SOCIAL_FUN_RX.match(bare):
        return "Glad you're entertained! 😄 Want me to find something fun to book?"
    if bare in ("ok", "okay", "cool", "nice", "great"):
        return ("👍 Tell me what you feel like — 'jazz tonight', 'free yoga', "
                "'sushi' — and I'll find it.")
    if bare == "sorry":
        return ("No worries at all! 😊 Whenever you're ready: 'jazz tonight', "
                "'free yoga', 'sushi'.")
    if bare in ("hm", "hmm", "hmm?", "hm?", "huh", "eh", "uh", "mm", "mmm"):
        return ("Take your time :) Whenever you're ready: 'jazz tonight', "
                "'free yoga', 'sushi'.")
    return None


def _social_fallback_reply(low, hub_url, sender):
    """Conversational walls used ONLY when the brain cannot serve the turn
    (offline / rate-capped / disabled). LLM-first law (owner call 2026-09-20):
    when mercury is live, greetings/acks/moods/farewells go to the brain so
    answers feel alive; this tier keeps the chat friendly without it."""
    bare = _EMOTICON_RX.sub(" ", low)
    bare = re.sub(r"[!?.,;: ]+$", "", bare).strip()
    bare = re.sub(r"\s+", " ", bare)
    if re.fullmatch(r"(hallo+|guten (morgen|tag|abend)|moin)[!,.:; )*-]*", bare, re.I):
        return ("Hallo! \U0001F44B Ich finde und buche Dinge fuer dich -- direkt "
                "hier im Chat. Probier: 'jazz tonight', 'free yoga this weekend'.")
    if re.fullmatch(r"(danke|dankeschoen|vielen dank)[!,.:; )*-]*", bare, re.I):
        return ("Gern! \U0001F60A Wenn du bereit bist: 'jazz tonight', 'free yoga', "
                "'sushi' -- sag Bescheid.")
    if _SOCIAL_GREET_RX.match(bare):
        if sender.startswith("web-"):
            return (
                "Hey! 👋 I'm EverList — happy to help! I find things to do and "
                "book them for you, all in one chat.\n\n"
                "**What are you in the mood for?** Jazz tonight, free yoga this weekend, "
                "sushi — tell me and I'll find it.\n"
                "And no worries: your money is only released once the event is over.")
        return (
            "Hey! 👋 I'm EverList — I find things to do and book them for you, "
            "all in one chat. Your money is only released once the event's over, so "
            "every booking is safe.\n\n"
            "Try: 'jazz tonight', 'free yoga this weekend', 'sushi' — or 'book 2' "
            "once you see something you like. What are you in the mood for?")
    if _SOCIAL_THANKS_RX.match(bare):
        return ("Anytime! 😊 When you're ready: 'jazz tonight', 'free yoga', "
                "'sushi' — say the word and I'll find it.")
    if re.search(r"good ?night", bare, re.I):
        return ("Good night! 🌙 Whenever you're next in the mood — jazz, sushi, "
                "a workshop — I'm here.")
    if _FAREWELL_RX.match(bare):
        return _FAREWELL_MSG
    if _SOCIAL_MOOD_RX.match(bare) and not re.search(r"\bnot\b|n't", bare):
        return ("Sorry you're feeling that way 🫂 A good event can help — tell me "
                "what you're in the mood for: music, food, something active?")
    if _SOCIAL_FUN_RX.match(bare):
        return "Glad you're entertained! 😄 Want me to find something fun to book?"
    return None


def _brain_book_sentence(hub_url: str, sender: str, text: str) -> str:
    """Owner 2026-09-29 (kill the robotic): UI CTAs send real sentences —
    'Please book "Rooftop Jazz Night" for me (even-3)'. Parse them here:
    the listing id in trailing parens is the deterministic ref (exact, no
    guessing); the quoted title is the human-readable fallback. Delegates to
    the same book executors — escrow facts, PoW and gates unchanged."""
    t = (text or "").strip()
    # 1) silent deterministic ref: trailing '(even-3)'
    m = re.search(r"\(([A-Za-z0-9][A-Za-z0-9_-]{0,40})\)\s*[.!\u2026]*\s*$", t)
    ref = m.group(1) if m else ""
    if ref:
        return handle_text(hub_url, "book " + ref, sender=sender)
    # 2) quoted title
    m = re.search(r"[\u00ab\u2039\u201c\u201e\"]([^\u00bb\u203a\u201d\u201c\"]{2,80})[\u00bb\u203a\u201d\u201c\"]", t)
    which = m.group(1).strip() if m else ""
    # 3) strip polite filler and use the remainder
    if not which:
        which = re.sub(r"^(please\s+|bitte\s+)?(book\b|buchen?\b)", "", t,
                       flags=re.I).strip()
        which = re.sub(r"\s+(for\s+me|f\u00fcr\s+mich)\b[!.\u2026]*$", "", which,
                       flags=re.I).strip()
        which = re.sub(r"[!.\u2026]+$", "", which).strip()
        if not (2 <= len(which) <= 80):
            which = ""
    if not which:
        return ("Tell me which event to book — e.g. 'book the jazz night' — "
                "or tap a card and hit the booking button. 🙂")
    return brain_book(hub_url, sender, which, "")


# Owner 2026-10-05 (chat continuity): qualifier-only turns must never pay an
# LLM roundtrip that can silently WIDEN the search. 'What about next month?'
# keeps the whole last spec (topic q, location, price filters) and swaps only
# the window; 'I asked for Vienna not everywhere' restores it. Rebuilt through
# brain_search's refine merge -> canonical command -> _smart_search, so the
# stash, rendering and booking handles stay identical to a real refine.
_PIVOT_WIN_RX = re.compile(
    r"\b(next weekend|next week|this weekend|this week|this month|next month|tomorrow|today)\b")
_PIVOT_CHATTER = frozenset(
    ("what", "whats", "about", "how", "is", "are", "on", "in", "at", "near",
     "around", "going", "happening", "else", "up", "there", "any", "anything",
     "something", "more", "the", "a", "an", "and", "for", "me", "us", "then",
     "next", "this", "week", "weekend", "month", "today", "tomorrow", "free",
     "show", "find", "search", "listings", "events", "event", "stuff",
     "things", "thing", "to", "do", "get", "give", "ok", "okay", "hey", "hi",
     "available", "still", "again", "just", "only"))
_COMPLAINT_RX = re.compile(
    r"\bnot everywhere\b|\bdidn'?t i ask\b|\bi (?:asked|wanted|said|specified|meant)\b")
_COMPLAINT_FRAME = _PIVOT_CHATTER | frozenset(
    ("i", "asked", "wanted", "said", "specified", "meant", "for", "not",
     "everywhere", "didn", "didn't", "t"))


def _spec_words(spec: dict) -> frozenset:
    """Topic/location/free tokens a complaint turn may repeat while still
    counting as 'restore my search' instead of 'here is a NEW search'."""
    w = set((spec.get("q") or "").split())
    fl = spec.get("filters") or {}
    w.update(str(fl.get("location") or "").split())
    if fl.get("free"):
        w.add("free")
    return frozenset(w)


def _pivot_only(text: str) -> bool:
    """True when EVERY token is pivot chatter or part of a window phrase
    ('what about next month?' yes; 'what about yoga next month?' no)."""
    toks = [t for t in re.sub(r"[?!.;:,]+", " ", (text or "").lower()).split() if t]
    return bool(toks) and all(t in _PIVOT_CHATTER for t in toks) and bool(
        _PIVOT_WIN_RX.search(text or ""))


_WIN_MONTHS = {
    "january": 1, "february": 2, "march": 3, "april": 4, "may": 5, "june": 6,
    "july": 7, "august": 8, "september": 9, "october": 10, "november": 11, "december": 12,
    "januar": 1, "februar": 2, "märz": 3, "maerz": 3, "mai": 5, "juni": 6,
    "juli": 7, "oktober": 10, "november": 11, "dezember": 12,
}
# R8 recap 2026-10-12: ONE window regex + canonicalizer + date math for every
# consumer (_resolve_window, _smart_search inline strip, dispatch gate).
# Adds German relatives and explicit 'im/in <month>' windows — real prod turns
# ('was ist los in wien im november?', 'dieses wochenende') previously fell
# into keyword mush + brain retry ladders (one catastrophic 136 s turn).
_WIN_RX = re.compile(
    r"\b(next weekend|next week|this weekend|this week|this month|next month"
    r"|nächstes wochenende|naechstes wochenende|nächste woche|naechste woche"
    r"|kommende woche|kommendes wochenende|dieses wochenende|diese woche"
    r"|nächsten monat|naechsten monat"
    r"|(?<!guten )morgen|heute"
    r"|(?:im|in)\s+(?:januar|februar|märz|maerz|märz|april|mai|juni|juli|august"
    r"|september|oktober|november|dezember|january|february|march|may|june"
    r"|july|october|december))\b", re.I)
_WIN_CANON = {
    "next weekend": "next_weekend", "next week": "next_week",
    "this weekend": "this_weekend", "this week": "this_week",
    "this month": "this_month", "next month": "next_month",
    "tomorrow": "tomorrow", "today": "today",
    "nächstes wochenende": "next_weekend", "naechstes wochenende": "next_weekend",
    "kommendes wochenende": "next_weekend",
    "nächste woche": "next_week", "naechste woche": "next_week",
    "kommende woche": "next_week",
    "dieses wochenende": "this_weekend", "diese woche": "this_week",
    "nächsten monat": "next_month", "naechsten monat": "next_month",
    "morgen": "tomorrow", "heute": "today",
}


def _canon_window(phrase):
    p = (phrase or "").strip().lower()
    key = _WIN_CANON.get(p)
    if key:
        return key
    toks = p.split(None, 1)  # 'im november' / 'in november' -> month name
    if len(toks) == 2 and toks[0] in ("im", "in") and toks[1] in _WIN_MONTHS:
        return "month:%d" % _WIN_MONTHS[toks[1]]
    return None


def _win_dates(key):
    """Inclusive (from, to) ISO date pair for a canonical window key."""
    import datetime as _dtp
    _today = _dtp.date.today()
    _dow = _today.weekday()
    if key.startswith("month:"):
        mm = int(key.split(":", 1)[1])
        y = _today.year if mm >= _today.month else _today.year + 1
        _f = _dtp.date(y, mm, 1)
        _t = (_dtp.date(y, mm, 28) + _dtp.timedelta(days=4)).replace(day=1) - _dtp.timedelta(days=1)
        return _f.isoformat(), _t.isoformat()
    if key == "today":
        _f = _t = _today
    elif key == "tomorrow":
        _f = _t = _today + _dtp.timedelta(days=1)
    elif key == "this_weekend":
        _f = _today if _dow in (5, 6) else _today + _dtp.timedelta(days=5 - _dow)
        _t = _f + _dtp.timedelta(days=1 if _f.weekday() == 5 else 0)
    elif key == "this_week":
        _f, _t = _today, _today + _dtp.timedelta(days=6 - _dow)
    elif key == "this_month":
        _t = (_today.replace(day=1) + _dtp.timedelta(days=32)).replace(day=1) - _dtp.timedelta(days=1)
        _f = _today
    elif key == "next_month":
        _nm1 = (_today.replace(day=1) + _dtp.timedelta(days=32)).replace(day=1)
        _f = _nm1
        _t = (_nm1.replace(day=1) + _dtp.timedelta(days=32)).replace(day=1) - _dtp.timedelta(days=1)
    elif key == "next_weekend":
        _sat_off = 5 - _dow if _dow <= 5 else 12 - _dow
        _f = _today + _dtp.timedelta(days=_sat_off + 7)
        _t = _f + _dtp.timedelta(days=1)
    else:  # next_week: coming Monday .. its Sunday
        _f = _today + _dtp.timedelta(days=7 - _dow)
        _t = _f + _dtp.timedelta(days=6)
    return _f.isoformat(), _t.isoformat()


def _resolve_window(text: str):
    """Resolve a relative window phrase ('this weekend', 'next month',
    'im november', 'dieses wochenende', ...) to an inclusive (from, to) ISO
    date pair, or None when the text carries no window phrase. Single source
    of truth: _pivot_reply rebuilds last-spec pivots with it and brain_search
    OVERRIDES model date math with it, so 'next week' means the same thing on
    every code path (_smart_search keeps its inline consumer because it must
    also strip the phrase from keywords)."""
    m = _WIN_RX.search((text or ""))
    if not m:
        return None
    key = _canon_window(m.group(1))
    if not key:
        return None
    return _win_dates(key)


def _pivot_reply(hub_url: str, sender: str, text: str) -> str | None:
    """Deterministic refinement of the sender's LAST search. Returns None when
    this turn is not a pure qualifier pivot or a scope complaint (then the
    normal routing — including the LLM-first brain — applies unchanged)."""
    text = (text or "").strip()
    low = text.lower()
    spec = _LAST_SEARCH.get(sender)
    if not spec:
        return None
    override: dict = {}
    if re.fullmatch(
            r"(?:only|just|nur)(?:\s+(?:the|die))?\s+"
            r"(?:free|gratis|kostenlos(?:e[nr]?|en)?)(?:\s+"
            r"(?:one|ones|things|stuff|dinge|sachen))?\s*[!.]?",
            low):
        # R8 recap 2026-10-12 (real prod turn, 16 s): 'only the free ones' is
        # a pure qualifier pivot on the last search -- deterministic merge,
        # never an LLM-authored ack ('Only free ones it.'). German too.
        override["free"] = True
    elif _pivot_only(text):
        win = _resolve_window(low)
        if not win:
            return None
        override["from"], override["to"] = win
    elif _COMPLAINT_RX.search(low):
        # The user names the MISSING scope in the complaint itself ('i asked
        # for VIENNA not everywhere') — the stash may have lost exactly that
        # place, so the named place is allowed IN ADDITION to the spec words.
        _cl = _extract_location(low)
        if not _cl:
            # complaint phrasing without in/near/around ('I asked for
            # Vienna...'): a capitalized proper noun after for/in/near is the
            # place; _loc_ok rejects 'for me' / 'for free' style words.
            _pn = re.search(r"\b(?:for|in|near|around)\s+([A-ZÄÖÜ][a-zäöüß][a-zäöüß-]*)", text)
            if _pn and _loc_ok(_LOC_ALIAS.get(_pn.group(1).lower(), _pn.group(1).lower())):
                _cl = _LOC_ALIAS.get(_pn.group(1).lower(), _pn.group(1).lower())
        # A complaint must REPEAT the last search's own words and carry no
        # NEW substantive content — otherwise it is a fresh search ('I wanted
        # jazz in Salzburg') and belongs to normal routing.
        allowed = _COMPLAINT_FRAME | (_spec_words(spec) - _COMPLAINT_FRAME)
        if _cl:
            allowed |= frozenset(_cl.split())
        toks = re.findall(r"[a-z0-9äöüß']+(?:'[a-z]+)?", low)
        if not toks or not all(t in allowed for t in toks):
            return None
        if not (_LAST_RESULTS.get(sender) or []):
            return None
        if _cl and not (spec.get("filters") or {}).get("location"):
            override["location"] = _cl
        # Owner GO 2026-10-06 (tone): prove the complaint was HEARD — one
        # short acknowledgment rides on the restored scope's reply.
        if _cl:
            _set_note(sender, "Got it — " + _cl.title() + " only.")
        else:
            _set_note(sender, "Got it — your search is back.")
    else:
        return None
    # Complaint turns otherwise carry no overrides: the refine merge restores
    # the ENTIRE last spec (topic, location, prices) as the user asked it.
    act = {"action": "refine", "refine": True}
    if override:
        act["filters"] = override
    return brain_search(hub_url, sender, act, text=text)


# ---- Near me in chat (owner transcript 2026-11-26) -----------------------
# 'Near me' is a BOARD FEATURE, never a place and never keywords. The prod
# transcript died twice on it: _LOC_RX ate the 'near me' span, _loc_ok
# rejected the capture as junk AFTER the text was already cut (empty search
# -> whole-board dump, ended listings included), and the follow-up question
# captured 'me enabled' as a city. These walls own every near-me shape
# deterministically, BEFORE the brain call - the answer never varies.
# Owner log 2026-11-27: one source for every near-me phrase, EN + DE. A phrase
# followed by von is a PLACE phrase (in der Naehe von Wien) and stays out.
_NEARME_TOK = (
    r"near\s?me|nearby|near\s+by|(?:close|next)\s+to\s+me|around\s+me|in\s+my\s+area"
    r"|in\s+meiner\s+n(?:\u00e4|ae|a)?he|in\s+der\s+n(?:\u00e4|ae|a)?he(?!\s+von)"
    r"|(?:in|aus)\s+meiner\s+gegend|in\s+der\s+gegend(?!\s+von)|n(?:\u00e4|ae|a)?he\s+zu\s+mir"
    r"|bei\s+mir\s+in\s+der\s+n(?:\u00e4|ae|a)?he|um\s+mich\s+herum")
_NEARME_TOK_RX = re.compile(r"\b(?:" + _NEARME_TOK + r")\b", re.I)
_NEARME_CMD_RX = re.compile(
    r"^(?:please\s+)?(?:show|search|find|open|turn\s+on|enable|aktivier\w*|zeig\w*|gib\s+mir)?"
    r"(?:\s+(?:me|things?|stuff|events?|was\s+es))?"
    r"\s*(?:" + _NEARME_TOK + r")"
    r"(?:\s+(?:on|an|bitte|please))?[!.,? ]*$", re.I)
_NEARME_Q_RX = re.compile(r"\?[\s!.]*$", re.I)          # question SHAPE
_NEARME_QWORD_RX = re.compile(
    r"\b(?:enabled?|aktiv(?:iert|ieren)?|on|an|working|work|funktioniert|geht|ein)\b", re.I)
_NEARME_OFF_RX = re.compile(
    r"\b(off|aus|ausschalten|deactivate|disable|deaktivier\w*)\b", re.I)
_NEARME_WHAT_RX = re.compile(r"^(?:what(?:'s| is|s)|how (?:does|do)|was ist|wie funk)\b", re.I)
_NEARME_BARE_Q_RX = re.compile(
    r"^(?:is|ist)\s+(?:near\s?me|nearme|n(?:\u00e4|ae|a)?he\s+zu\s+mir)"
    r"\s*(?:on|an|enabled?|aktiv(?:iert)?)?\s*\??$", re.I)
# Owner transcript 2026-11-26: the fallback copy tells people to say
# "search all". Said, it opens the whole live board (the home reset) -
# it must never decay into the keyword "all" (prod: 48 junk hits).
# Never touches "show all" (stash replay) or "search all <mood>".
_SEARCH_ALL_RX = re.compile(
    r"(?:(?:please\s+)?(?:search|browse|open)(?:\s+all|\s+everything|\s+the\s+whole\s+board)"
    r"|(?:bitte\s+)?(?:alles\s+(?:anzeigen|zeigen|durchsuchen)|such(?:e|en)?\s+alles|zeig(?:e)?\s+alles)"
    r")\s*[!.,;:!?]*\s*$", re.I)

_NEARME_WHAT_MSG = (
    "Near me sorts the board by real distance from you - the \U0001F4CD chip "
    "on the board turns it on; saying 'near me' here works too.")
_NEARME_OFF_MSG = (
    "Near me lives in your browser, so the \U0001F4CD chip on the board is its "
    "off switch - tap it and near me turns off.")
_NEARME_CMD_MSG = (
    "[[nearme]]Asked the board to turn on near me. Your browser may ask for "
    "your location - allow it and everything sorts nearest-first. "
    "Say 'search <mood>' (like 'search jazz') to narrow it.")
_NEARME_Q_MSG = (
    "Near me lives in your browser, so I can't see its state from the chat - "
    "the \U0001F4CD chip on the board shows it: filled = on. "
    "Say 'near me' and I'll turn it on for you.")


_NEARME_WHATON_RX = re.compile(r"^what(?:'s| is|s)\s+on\b", re.I)
# Owner log 2026-11-27: what-is-on shapes are searches; account-state questions are whoami.
_NEARME_SOON_RX = re.compile(r"\b(?:tonight|today|tomorrow|heute|morgen)\b", re.I)
_LOGGED_IN_Q_RX = re.compile(r"\b(?:am i|bin ich)\s+(?:logged\s*in|eingeloggt|angemeldet|signed\s*in)\b", re.I)

def _nearme_wall(low: str) -> str | None:
    """Deterministic near-me tier: command shapes flip the chip via the
    [[nearme]] marker (webchat -> payload -> the real button); question
    shapes answer honestly without pretending to see browser state.
    Returns the reply or None (not a near-me turn)."""
    if not _NEARME_TOK_RX.search(low):
        return None
    _s = low.strip()
    _rest = _NEARME_TOK_RX.sub(" ", low)
    if _NEARME_CMD_RX.match(_s):
        return _NEARME_CMD_MSG
    if _NEARME_OFF_RX.search(low):
        return _NEARME_OFF_MSG
    # Owner log 2026-11-27: a near-me token riding a REAL search (what is on
    # near me tonight? / jazz near me) is not a near-me turn - the normal
    # search path takes it, strips the token and (web) flips the chip too.
    if _NEARME_WHATON_RX.match(_s) or _WIN_RX.search(_rest) or (
            _NEARME_WHAT_RX.match(_s) and _NEARME_SOON_RX.search(_rest)):
        return None
    if _NEARME_WHAT_RX.match(_s):
        return _NEARME_WHAT_MSG
    if _NEARME_Q_RX.search(_s) and _NEARME_QWORD_RX.search(low):
        return _NEARME_Q_MSG
    if _NEARME_BARE_Q_RX.match(_s):
        return _NEARME_Q_MSG
    return None

def _handle_text_core(hub_url: str, text: str, sender: str = "") -> str:
    """Map one incoming chat text to one reply text (pure function, testable)."""
    low = (text or "").strip().lower()
    _brain_tried = False   # LLM-first: early brain call already ran this turn?

    # --- U2: conversational listing intake (owner call 2026-09-18: no forms).
    # Bare 'list' starts the guided flow; mid-intake free text fills fields.
    # One-shot 'list ...' syntax (agents) still routes to _create_listing.
    _ireply = _intake_reply(hub_url, sender, text or "")
    if _ireply is not None:
        return _ireply

    # --- owner 2026-09-29 (final position): resume a pending booking on
    # human affirmation - yes book it!, book!, BOOK IT!, the one i chose!.
    # MUST sit above the CTA-sentence parser (its \bbook\b search ate
    # yes book it!) and above the social/energy layer (acks ate book!).
    # Intake above still owns its yes. Fires only when a pending booking
    # exists, so plain conversation is untouched.
    _pbq = _pending_book_get(sender)
    if _pbq:
        _pt = str(_pbq.get("title") or "your pick")
        # affirmations resume - but never with an identical repeat (owner
        # transcript: yes book! re-printed the account gate word for word)
        if _BOOK_AFFIRM_RX.match(low) or _BOOK_REFERENTIAL_RX.match(low):
            if _pbq.get("stage") == "need_account":
                return (f"Still holding your spot for '{_pt}' — just paste your email "
                        "and I'll set up your account, then we book it.")
            if _pbq.get("stage") == "need_name":
                return (f"Still holding your spot for '{_pt}' - just tell me the "
                        "name to book it under.")
            if _pbq.get("stage") == "need_name":
                return (f"Still holding your spot for '{_pt}' - just tell me the "
                        "name to book it under.")
            _pwho = _pbq.get("who") or ""
            _pcmd = "book " + _pbq["lid"] + ((" " + _pwho) if _pwho else "")
            if _pbq.get("promo"):
                _pcmd += " promo " + _pbq["promo"]
            return handle_text(hub_url, _pcmd, sender=sender)
        # flow-status questions while a spot is held (worked? can i book it
        # now? why do you ask?) - deterministic answer, never a brain shrug
        if re.search(r"\b(worked|status|did it|is it|can i book|book it now|still (there|hold)|holding|why)\b", low):
            if _pbq.get("stage") == "need_account":
                return (f"Yes - your spot for '{_pt}' is saved. Just paste your email and I'll "
                        "create your account, then finish the booking right after.")
            if _pbq.get("stage") == "need_name":
                return (f"Yes - your spot for '{_pt}' is saved. Just tell me the name "
                        "to book it under.")
            if _pbq.get("stage") == "need_vouch":
                return (f"Your spot for '{_pt}' is saved! One quick thing: "
                        "**paste your email** and I'll send a 6-digit code — "
                        "then say 'book it' and I'll finish it.")
        if _pbq.get("stage") == "need_account":
            # owner probe C2/C3: a name offered early ('book it under Maria
            # please', or a bare 'Tom') is REMEMBERED for the booking - the
            # reply stays the account ask, the name rides in the pending book.
            # NOTE: uses `low` (defined at fn top), never _ns_full (defined
            # later - a NameError here poisoned whole need_account turns).
            _underm2 = re.search(r"\bunder\s+([a-zA-Z\u00c4\u00e4\u00d6\u00f6\u00dc\u00fc\u00df' .\-]{2,40})", low)
            _namem = (_underm2.group(1).strip() if _underm2 else
                      (low if re.fullmatch(r"[a-zA-Z\u00c4\u00e4\u00d6\u00f6\u00dc\u00fc\u00df' .\-]{2,60}", low) and len(low.split()) <= 2 and not _TOPIC_NOUN_RX.search(low)
                       and not re.match(r"^(search|book|help|show|list|my|cancel|dispute|earnings|prove|payouts|whoami|signup|login|yes|no|ok|lol)\b", low) else ""))  # P12 2026-10-04: command words ('signup') are not booking names — let them reach their handlers
            _namem = re.sub(r"\s+(?:please|bitte)[!., ]*$", "", _namem).strip()
            if _namem and not re.match(r"^(search|book|help|show|list|my|cancel|dispute|earnings|prove|payouts|whoami|signup|login|yes|no|ok|lol)\b", _namem):
                _pbq["who"] = _namem.title()
                _PENDING_BOOK[sender] = _pbq
            if _underm2 or (_namem and _underm2 is None and _NAME_RX.match(_namem)):
                return (f"Got it - I'll book '{_pt}' under {_namem.title()}. Just paste "
                        "your email and I'll create your account first.")
        if _pbq.get("stage") == "need_name":
            # the signup reply invites email-bind - a pasted address binds it
            # and keeps the booking flow alive instead of derailing
            if _EMAIL_FULL_RX.match(low):
                _bind = _email_bind(hub_url, sender, low.strip())
                return (_bind + "\n\n" + f"Meanwhile your spot for '{_pt}' stays "
                        "saved - who should the booking be under? Just tell me your name.")
            _underm = re.search(r"\bunder\s+([a-zA-Z\u00c4\u00e4\u00d6\u00f6\u00dc\u00fc\u00df' .\-]{2,40})", low)
            if _underm:
                _uname = re.sub(r"\s+(?:please|bitte)[!., ]*$", "", _underm.group(1).strip()).strip()
                _pending_book_pop(sender)
                return handle_text(hub_url, "book " + _pbq["lid"] + " " + _uname, sender=sender)
            # P2 2026-10-11: search-shaped input must BREAK THROUGH the
            # name capture, never become an attendee name (owner report:
            # 'telescope' booked under name 'telescope'). A message with a
            # location phrase, a window word, or >2 words is a search —
            # only short name-shaped input (1-2 words, no topic nouns, no
            # verbs) still binds as the booking name.
            _searchy = (bool(_LOC_RX.search(low))
                        or _TOPIC_NOUN_RX.search(low)
                        or re.search(r"\b(find|search|looking|show|what|anything|something|any)\b", low)
                        or len(low.split()) > 2)
            if _NAME_RX.match(low) and not _searchy and not re.match(
                    r"^(search|book|help|show|list|my|cancel|dispute|earnings|prove|payouts|whoami|signup|login)\b", low) \
                    and not _BOOK_AFFIRM_RX.match(low) \
                    and not _BOOK_REFERENTIAL_RX.match(low):  # owner 2026-10-17: go-aheads never become names ('lol ok' still steers)
                _pending_book_pop(sender)
                return handle_text(hub_url, "book " + _pbq["lid"] + " " + low, sender=sender)

    # owner 2026-10-17 (unbreakable booking thread): the one-shot stash above
    # can be EMPTY while the durable WANT still records the exact listing the
    # human asked for (consumed by an earlier resume, a board rewrite, or an
    # LLM-path anomaly — the exact owner-transcript break). A booking-shaped
    # or referential follow-up ('now book', 'go ahead', 'what i said before',
    # 'wie gesagt') RE-RUNS that booking through the normal typed path; it
    # must never fall through to the name-steer or a fresh literal search.
    # Guards: the want is newer than (or equal to) the last search — a later
    # search means the human moved on; typed commands keep their own turns;
    # re-running 'book <lid>' is idempotent (gates re-render honestly).
    if not _pbq:
        _bw = _book_want_get(sender)
        if (_bw and (_BOOK_AFFIRM_RX.match(low) or _BOOK_REFERENTIAL_RX.match(low))
                and not re.match(r"^(book|search|show|cancel|dispute|earnings|prove|payouts|help|my-bookings|bookings|whoami|logout"
                                 r"|fee|more|next|all|list|signup|login|dashboard|edit|delete|archive"
                                 r"|unarchive|notify|recover|lang|email-|verify-|set-payout)\b", low)):
            _ls = _LAST_SEARCH.get(sender) or {}
            if float(_bw.get("ts") or 0) >= float(_ls.get("ts") or 0) - 0.001:
                _cmd = "book " + str(_bw.get("lid") or "")
                if _bw.get("who"):
                    _cmd += " " + str(_bw.get("who"))
                if _bw.get("promo"):
                    _cmd += " promo " + str(_bw.get("promo"))
                return handle_text(hub_url, _cmd, sender=sender)

    # Owner 2026-09-29: human booking sentences from the UI CTAs — 'Please
    # book "Rooftop Jazz Night" for me' / 'Bitte "…" für mich buchen'. The
    # transcript keeps the human sentence; the executor keeps the typed
    # guarantees by delegating to brain_book (stash -> live title match).
    # (LLM-first 2026-09-29) the CTA parser fires only on real CTA shapes -
    # a listing ref in trailing parens, a quoted title, or please/bitte.
    # The old catch-all swallowed affirmations (yes book it!); everything
    # else now reaches the brain first (early call below).
    if (re.search(r"\bbook\b|\bbuchen\b", low)
            and not re.match(r"^(book|search|show|help)\b", low)
            and (re.search(r"\([A-Za-z0-9][A-Za-z0-9_\-]{0,40}\)[.!…]*\s*$", low)
                 or chr(0x201c) in low or chr(0x201e) in low or chr(0xab) in low
                 or chr(34) in low
                 or re.search(r"\bplease\b|\bbitte\b", low))):
        return _brain_book_sentence(hub_url, sender, text or "")

    # R4b battery: chained commands ('book 1 then show my bookings') are two
    # turns in one -- answer both, never leak the tail into booking args.
    # Guarded: command-word start only, and AFTER intake (titles eat this).
    if re.match(r"^(book|search|show|cancel|dispute|earnings|prove|payouts|help|my-bookings|bookings|whoami|logout|more|fee)\b", low) \
            and "|" not in text:
        _parts = re.split(r"\s+(?:then|and then|after that|and also|also)\s+",
                          text.strip(), maxsplit=1, flags=re.I)
        if len(_parts) == 2 and _parts[1].strip() and _parts[0].strip():
            _r1 = handle_text(hub_url, _parts[0].strip(), sender)
            _r2 = handle_text(hub_url, _parts[1].strip(), sender)
            return _r1 + (chr(10) * 2) + _r2

    # --- one-prompt listing creation (B3c) — before search ('list' vs 'listings')
    if low == "list" or low.startswith("list ") or low.startswith("list\n") or low.startswith("list\r\n"):
        return _create_listing(hub_url, sender, text.strip())
    # SEEK intake (owner GO 2026-11-12): 'need ...' posts a wanted listing.
    # Deliberately NO 'suche' alias: the pinned R5b search-intent law routes
    # event-seeking phrases to SEARCH; creating on 'suche' would collide.
    # SEEK intake (owner GO 2026-11-12): 'need ...' posts a wanted listing.
    # Deliberately NO suche alias: pinned R5b law routes event-seeking phrases
    # to SEARCH; creating on suche would collide with that pin.
    if low == "need" or low.startswith("need ") or low.startswith("need\n") or low.startswith("need\r\n"):
        return _create_seek(hub_url, sender, text.strip())

    # --- import ladder (owner GO 2026-11-12): 'import <url>' seeds the wizard
    if low == "import" or low.startswith("import ") or low.startswith("import\n"):
        return _import_listing(hub_url, sender, text.strip()[6:].strip())

    # instant phatic tier (owner law 2026-09-20): thanks/ok/lol stay 0-8ms
    # templates BEFORE the brain - never vary, never pay LLM latency.
    _irep = _social_instant_reply(low, hub_url, sender)
    if _irep is not None:
        return _irep

    # Owner 2026-10-05 (chat continuity): deterministic refine of the LAST
    # search — window pivots swap only the date window (topic+location+price
    # filters survive); scope complaints restore the exact previous spec.
    # Zero LLM latency, and the search can never silently WIDEN here.
    _pv = _pivot_reply(hub_url, sender, text)
    if _pv is not None:
        return _pv

    # pure ordinal picks ('das erste bitte', 'the first one') book the stash pick
    _st_pick_fired = False
    _ordm = (re.match(r"^(?:the |die |das |der |den )?(erste[rnsm]*|zweite[rnsm]*|dritte[rnsm]*|letzte[rnsm]*|first|second|third|last|1st|2nd|3rd)\s*(?:one|bitte|please)?[!., ]*$", low)
             if low else None)
    if not _pbq and _ordm and (_LAST_RESULTS.get(sender) or []):
        _st_pick_fired = True
    # capability-catalog mirror (owner law: the LLM routes, never states
    # policy): when the deterministic catalog can answer this turn, the brain
    # must NOT preempt it -- capability answers stay byte-stable whether the
    # LLM is up, down, or rate-capped.
    def _caps_would_answer():
        try:
            import capabilities as _caps
            _qshape = ("?" in text
                       or re.search(r"\b(can|can't|cannot|could|do(es)?|did|is|are|was|were|will|would|should|how|what|where|when|why|who|is it possible|ist|kann|kann man|geht|funktioniert|m\u00f6glich|darf|wei\u00dft du|weiss|wann|wie|wo|warum)\b", low))
            _money_law = re.search(r"\b(fee|fees|escrow|refund)\b", low)
            _ans = _caps.answer_for(low) if (_qshape and not _money_law) else None
            if _ans is not None:
                return True
            if not _qshape:
                for _cid, _kws, _cans in _caps.CANNOT:
                    # R16 boundary rule mirroring answer_for.
                    if any(re.search(r"(?<![a-zäöüß])" + re.escape(k)
                                     + r"(?:s|es)?(?![a-zäöüß])", low)
                           for k in _kws):
                         return True
            return False
        except Exception:
            return False

    # --- owner 2026-10-18 (smart-first inversion): the brain now evaluates
    # every NON-deterministic turn BEFORE the guess tiers (booking
    # affirmations, natural-search regexes, capability catalog). Mid-flow
    # states, typed commands, digits, thread-live go-aheads and pure-social
    # shapes stay deterministic and instant, no LLM. Deterministic executors
    # keep every fact; the regex tiers BELOW become the fail-open fallback
    # (brain down / rate-capped / EVERLIST_LLM_FIRST=0 -> byte-identical old
    # chat: the block no-ops and the ladder order is unchanged).
    _w0 = low.split()
    _thread_live = bool(_pending_book_get(sender) or _book_want_get(sender))  # owner 2026-10-17
    _fb_soc = _social_fallback_reply(low, hub_url, sender)
    _skip_brain = (
        "|" in text
        or _fb_soc is not None            # pure-social/battery shapes: never LLM (120-input law)
        # R15 owner log 2026-11-27 (prod: 'how to pay?' degraded into a junk
        # keyword search, and with the LLM up it got varying prose): payment
        # HOW-questions are money moments - deterministic truth always, the
        # pay wall below owns the copy with or without a provider.
        or re.search(r"\b(how (?:do|does|can|to) (?:i )?pay(?:ing)?(?: work)?"
                     r"|where (?:do|can|should) i pay|where to pay"
                     r"|payment (?:methods?|options?)"
                     r"|wie (?:kann ich )?bezahl\w*|bezahlung|zahlungsart)\b",
                     low)
        # R19 owner log 2026-11-27: account-state questions are deterministic
        # truth ALWAYS - the LLM cannot know session state, so any model
        # answer here is fabrication, not wording drift ('am i logged in?'
        # and 'who am i' used to reach mercury with the brain up).
        or _LOGGED_IN_Q_RX.search(low)
        or re.search(r"\bwho\s+(?:am\s+)?i\b|\bwer\s+bin\s+ich\b", low)
        or re.match(r"^(book|search|show|help|cancel|dispute|earnings|prove|payouts|signup|login|logout|login-seed|whoami|list|listings|more|next|all|fee|my-bookings|bookings|my-listings|dashboard|edit|delete|archive|unarchive|verify-|set-payout|notify|lang|email-|recover|delete-account)\b", low)
        or re.match(r"^\d[\d\s,\-]*$", low)
        # deterministic-law shapes (owner 2026-10-02): pasted bare email =
        # signup/bind in ONE turn; bare 6-hex with pending email = confirm.
        # Never brain-routed, never a latency tax on account setup.
        or _caps_would_answer()
        or _EMAIL_FULL_RX.match(low)
        or (bool((_session(sender) or {}).get("pending_email"))
            and re.fullmatch(r"[0-9A-Fa-f]{6}", low))
        or (_thread_live and (_BOOK_AFFIRM_RX.match(low) or _BOOK_REFERENTIAL_RX.match(low)))
        or (len(_w0) <= 3
            and re.match(r"^[a-z0-9äöüß][a-z0-9äöüß \-]*$", low)
            and "?" not in text
            and not re.search(r"\b(yes|no|yeah|nope|ok|okay|please|bitte|danke|dank|thanks|thx|gern|book|buchen)\b", low))
    )
    # owner 2026-10-19 hammer H2d: a go-ahead ('now book', 'book it', 'what
    # i said before') with NOTHING staged gets an honest one-liner - never a
    # fake keyword search, and never an LLM misroute. Runs BEFORE the brain
    # so the answer is deterministic with the LLM up OR down. Thread-live
    # go-aheads and search-stash affirmations are untouched (their tiers own
    # them); pure-ack shapes ('yes', 'ok') stay with the social layers.
    if ((_BOOK_AFFIRM_RX.match(low) or _BOOK_REFERENTIAL_RX.match(low))
            and not _SUGGEST_ACK_ONLY_RX.match(low)
            and not _pending_book_get(sender) and not _book_want_get(sender)
            and not (_LAST_RESULTS.get(sender) or [])
            and not _LAST_BOOK_DONE.get(sender)  # gate 2026-10-19: a completed booking owns the turn -- the pinned 'already booked' honesty (fullflow B3) outranks the threadless line
            and not storage.draft_get(sender) and not _INTAKE.get(sender)):
        return ("Nothing lined up to book just yet - tell me what you are in "
                "the mood for ('jazz tonight', 'free yoga') and I will find it, "
                "then we book it together.")

    if _SEARCH_ALL_RX.fullmatch(low):
        _sa = nav_reply(hub_url, "home", sender)
        if not sender.startswith("web-"):
            _sa = _sa.replace(_NAV_TOKEN % "home", "").strip()
        return _sa
    # Near-me walls (owner transcript 2026-11-26): feature command and

    # state question are deterministic - they own the turn even when the
    # brain is up, and they rescue the turn when it is down.
    _nmw = _nearme_wall(low)
    if _nmw is not None:
        if not sender.startswith("web-"):
            return _nmw.replace("[[nearme]]", "").strip()
        return _nmw

    if _LLM_FIRST and not _skip_brain:
        try:
            import brain as _brain_early
            _out = _brain_early.respond(hub_url, text, sender,
                                        chatlib=sys.modules[__name__],
                                        social_house=_fb_soc or "")
            if _out is not None:
                return _out
        except Exception:
            pass                    # fail-open law: brain never takes the chat down
        _brain_tried = True

    # --- booking affirmations resolve the SEARCH STASH (owner probe 2026-10-03)
    # Multi-turn human speech: search -> 'the jazz one sounds nice' -> 'yes
    # book it for me' must BOOK the narrowed pick, never re-search. Fires on
    # affirm/booking shapes when a pending booking does NOT exist (the
    # pending-book tier above owns the gate-resume cases).
    _shortpick = (re.match(
        r"^(?:(?:ok|okay|and|then)\s+)?(?:the |die |das |der |den )?"
        r"(first|second|third|last|1st|2nd|3rd|erste[rnsm]*|zweite[rnsm]*|dritte[rnsm]*|letzte[rnsm]*"
        r"|free|cheapest|kostenlos(?:e)?|g(?:\u00fc|ue|u)nstige?)"
        r"\s*(?:one|s)?\s*(?:then|please|bitte)?[!., ]*$", low) if low else None)
    if (not _pbq
            and not re.match(r"^book\s+(?:\d+|pvt-[0-9a-f]{16}|[a-z][a-z0-9]*(?:-[a-z0-9]+)+)(?:\s|$)", low)   # typed id command (incl. p2p-N, digit-prefixed ids): typed path owns it (no recursion; p2 latency bug 2026-10-18 — old [a-z]+- guard missed p2p-N)
            and not re.match(r"^book\s+\d+(?:\s|$)", low)   # r3 gate 2026-10-04: typed positional ('book 1 W1 Buyer') — typed path owns it, the name must survive
            and not _NAVHOME_RX.match(low)   # r4 gate 2026-10-04: 'take me to the main page' is nav — bare 'take' must not pose as a booking verb
            and (_st_pick_fired or _shortpick
                 or re.match(r"^(?:(?:ok|okay|yes|yep|sure|and|then|actually|also|please|bitte|gerne|ja|danke)[,\s]+)*(?:i(?:'d|\s+would|\s+want\s+to|\s+will)?\s+(?:like\s+|will\s+)?|ich\s+(?:moe?chte|will|nehme)|let'?s\s+)?(?:book|buchen?|nimm|take)\b", low))):
        _st = _LAST_RESULTS.get(sender) or []
        if not _st:
            # owner 2026-10-17 (post-success guard): a bare affirmation after a
            # SUCCESSFUL booking must get the honest already-booked reply even
            # with no search stash (fullflow B3 2026-10-18: one-shot booking
            # then 'book it' hit the no-stash wall and invited a re-book).
            _bdone0 = _LAST_BOOK_DONE.get(sender)
            if _bdone0 and _BOOK_AFFIRM_RX.match(low):
                return (f"You're already booked for '{_bdone0.get('title')}' — see your "
                        "Bookings tab (/?view=dash). Want another spot? Say "
                        "'book <nr>' after a fresh search.")
            # r5 gate 2026-10-04 (first-touch corpus): a book-shaped sentence
            # with NO stash is a search request - 'i want to book something
            # outdoors in vienna' must search, never dead-end.
            _restq = re.sub(r"\b(?:i|want|wanna|to|book|buchen|nimm|take|the|a|an|one|please|bitte|like|would|ok|okay|yes|yep|sure|it|that|this|and|then|also|actually)\b", " ", low)
            _restq = re.sub(r"[^a-z0-9\u00e4\u00f6\u00fc\u00df ]", " ", _restq)
            _restq = re.sub(r"\s+", " ", _restq).strip()
            if _SEARCH_CONTENT_RX.search(_restq):
                return _smart_search(hub_url, "search " + _restq, sender)
            return ("Nothing to book yet - tell me what you're after "
                    "('jazz tonight', 'free yoga') and I'll find it first.")
        # owner 2026-10-17 (post-success guard): a bare affirmation after a
        # SUCCESSFUL booking newer than the search stash must never re-book
        # the stash top (a different event!). Explicit picks ('the free
        # one', 'book jazz night') still pass — only pure go-aheads guard.
        _bdone = _LAST_BOOK_DONE.get(sender)
        if (_bdone and _BOOK_AFFIRM_RX.match(low)
                and float(_bdone.get("ts") or 0)
                >= float((_LAST_SEARCH.get(sender) or {}).get("ts") or 0)):
            return (f"You're already booked for '{_bdone.get('title')}' — see your "
                    "Bookings tab (/?view=dash). Want another spot? Say "
                    "'book <nr>' after a fresh search.")
        # trailing 'under Maria' / 'for Maria' carries the booking name
        _mwho = re.search(r"\b(?:under|for|f(?:ü|ue)r)\s+(?!me\b|mich\b|him\b|her\b|us\b)([a-zA-Z\u00c4\u00e4\u00d6\u00f6\u00dc\u00fc\u00df' .\-]{2,40})", low)
        _who = _mwho.group(1).strip() if _mwho else ""
        _core = re.sub(r"\b(?:under|for|f(?:ü|ue)r)\s+[a-zA-Z\u00c4\u00e4\u00d6\u00f6\u00dc\u00fc\u00df' .\-]{2,40}", " ", low)
        _core = re.sub(r"^(?:(?:ok|okay|yes|yep|sure|and|then|actually|also|please|bitte|gerne|ja)[,\s]+)*(?:i(?:'d|\s+would)?\s+like\s+|let'?s\s+)?", " ", _core)
        _core = re.sub(r"\b(book|buchen?|nimm|take|it|that|this|das|den|ihn|es|please|bitte|for me|f(?:ü|ue)r mich)\b", " ", _core)
        _core = re.sub(r"[^a-z\u00e4\u00f6\u00fc\u00df0-9 ]", " ", _core)
        _core = re.sub(r"\s+", " ", _core).strip()
        if _shortpick:
            _core = _shortpick.group(1)
        _cands = _st
        if _core:
            _mp = _STASH_PICK_RX.match(_core)
            if _mp:
                _pos = _mp.group("pos")
                if _pos:
                    _pi = _STASH_ORDINALS.get(_pos.lower())
                    if _pi is None and _pos.isdigit():
                        _pi = int(_pos) - 1
                    if _pi is None or not (-len(_st) <= _pi < len(_st)):
                        return (f"We're looking at {len(_st)} matches - which one? "
                                "Say 'the first one', 'the last one', or its name.")
                    _cands = [_st[_pi]]
                else:
                    _q = (_mp.group("qual") or _mp.group("kw") or "").lower()
                    if _q in ("free", "kostenlos", "kostenlose"):
                        _fr = [l for l in _st if float(l.get("price") or 0) == 0]
                        if not _fr:
                            return "None of your matches are free - say 'cheapest' and I'll sort them."
                        _cands = _fr
                    else:
                        _hits = [l for l in _st
                                 if _q in str(l.get("title") or "").lower()
                                 or any(_q in str(tg).lower() for tg in (l.get("tags") or []))]
                        if not _hits:
                            return (f"None of your matches match '{_q}' - which one "
                                    "would you like, or search again?")
                        _cands = _hits
            else:
                _hits = [l for l in _st
                         if _core in str(l.get("title") or "").lower()
                         or any(_core in str(tg).lower() for tg in (l.get("tags") or []))]
                if len(_hits) == 1:
                    _cands = _hits
                elif _hits:
                    _cands = _hits
                # no keyword hit: keep full stash and ask below
        if len(_cands) == 1:
            _cmd = "book " + str(_cands[0].get("id") or "")
            if _who:
                _cmd += " " + _who
            return handle_text(hub_url, _cmd, sender=sender)
        if not _core and _cands:
            # bare 'book it' after a narrowing: the human means the top of
            # what they were just shown. Paid picks still stop at the
            # payment gate, so a wrong guess never moves money.
            _cmd = "book " + str(_cands[0].get("id") or "")
            if _who:
                _cmd += " " + _who
            return handle_text(hub_url, _cmd, sender=sender)
        return (f"We're looking at {len(_cands)} matches - which one? "
                "Say 'the first one', 'the free one', or its name.")

    # --- natural search sentences (owner transcript 2026-10-03) ------------
    # 'Can you find me outdoor events in vienna?' must EXECUTE a search, not
    # lecture about search. The capability catalog below is question-shaped
    # and its CAN['search'] trigger word is 'find' — without this executor
    # the catalog swallowed real search requests. Strips the polite frame;
    # if real search content remains, run the SAME deterministic search path
    # the typed 'search ...' command uses. Capability questions without a
    # search verb ('can i bring a dog', 'how do transfers work') still reach
    # the catalog.
    _ns_full = _GREET_RX.sub("", low).strip()
    _ns = _NATURAL_SEARCH_RX.match(_ns_full)
    if _ns:
        _rest = _ns_full[_ns.end():].strip().rstrip("?!. ")
        if _rest and _SEARCH_CONTENT_RX.search(_rest):
            return _smart_search(hub_url, "search " + _rest
                                 + _stash_loc_suffix(sender, _rest), sender)
    # bare-name steer (owner probe C1: 'Anna' after a pick question must never
    # become a search): a NAME-shaped turn with no booking pending and no topic
    # noun gets an honest steer to pick a match first.
    if (_ns_full and _NAME_RX.match(_ns_full)
            and len(_ns_full.split()) <= 2
            and not _TOPIC_NOUN_RX.search(_ns_full)
            and not _BOOK_AFFIRM_RX.match(_ns_full)
            and not _BOOK_REFERENTIAL_RX.match(_ns_full)  # owner 2026-10-17: go-aheads never become names ('lol ok' still steers)
            and not re.match(r"^(search|find|show|book|cancel|dispute|earnings|prove|payouts|booking|help|my-bookings|my-listings|bookings|more|next|all|edit|delete|archive|list|fee|whoami|dashboard|signup|login|logout|notify|recover|back|go back)\b", _ns_full)  # r4 gate 2026-10-04: typed commands are not names — 'search pizza' re-run must search, not steer; fullflow 2026-10-18: +booking/my-listings
            and not ((_LAST_SEARCH.get(sender) or {}).get("suggest") and not _SUGGEST_ACK_ONLY_RX.match(_ns_full))  # owner 2026-10-18: a no-match suggestion stash is NOT a pick question — content words ('pizzeria') search; social acks ('lol ok') keep the steer (conversation C3.3)
            and not (not _SUGGEST_ACK_ONLY_RX.match(_ns_full)  # owner 2026-10-19 hammer: SAME law for real-result stashes — a bare word that overlaps NO stashed title is a new search ('pizzeria' after pizza results), never a pick prompt
                     and not any(_ns_full in str(r.get("title") or "").lower()
                                 or _ns_full in " ".join(str(t) for t in (r.get("tags") or [])).lower()
                                 for r in (_LAST_RESULTS.get(sender) or [])))
            and (_LAST_RESULTS.get(sender) or [])):
        return ("Which one would you like? Say 'the first one', 'the free one', "
                "or its name - then I'll take the booking name.")
    # topic-noun law (owner 2026-10-03, "chat first, really really smart"):
    # a turn naming board content IS a search - greetings, bare topics,
    # 'any X in Y?', 'what X are on this weekend?' all execute the real
    # search. Capability (can i / how do / refund...) and booking/posting
    # intents are shielded and keep their dedicated handlers.
    if (_ns_full and _TOPIC_NOUN_RX.search(_ns_full)
            and not _CAP_SHIELD_RX.search(_ns_full)
            and not _BOOK_SHIELD_RX.search(_ns_full)):
        return _smart_search(hub_url, "search " + _ns_full
                             + _stash_loc_suffix(sender, _ns_full), sender)

    # --- capability questions (owner 2026-09-29: the EverList skill) -------
    # Single source of truth: capabilities.py. Deterministic answers - the
    # LLM routes, never states policy. CANNOT entries answer honestly
    # (transfer/dog/refund/resale...); CAN entries answer only when the turn
    # is question-shaped ('can i', 'how do i', 'does everlist'), so real
    # commands ('book 2', 'edit even-1 ...') are never swallowed.
    if (not re.match(r"^(book|search|show|help|cancel|dispute|earnings|prove|payouts|signup|login|logout|whoami|list|more|next|all|fee|my-bookings|bookings|dashboard|edit|delete|archive|unarchive|notify|lang|recover)\b", low)
            # dedicated deterministic handlers own these intents - catalog stays out:
            and not re.search(r"\bmidnight\b", low)
            and not re.search(r"\b(list|post|create|make|add)\b[^?\n]*\b(gig|event|listing|class|service|workshop|concert|course)\b", low)
            and not re.match(r"^(i want to|i'd like to|ich möchte)\b", low)):
        try:
            import capabilities as _caps
            _qshape = ("?" in text
                       or re.search(r"\b(can|can't|cannot|could|do(es)?|did|is|are|was|were|will|would|should|how|what|where|when|why|who|is it possible|ist|kann|kann man|geht|funktioniert|möglich|darf|weißt du|weiss|wann|wie|wo|warum)\b", low))
            _money_law = re.search(r"\b(fee|fees|escrow|refund)\b", low)
            _cap_ans = _caps.answer_for(low) if (_qshape and not _money_law) else None
            if _cap_ans is None and not _qshape:
                # no question shape, but distinctive CANNOT triggers
                # ('transfer my booking', 'sell my tickets', 'my dog')
                for _cid, _kws, _ans in _caps.CANNOT:
                    # R16 boundary rule mirroring answer_for.
                    if any(re.search(r"(?<![a-zäöüß])" + re.escape(k)
                                     + r"(?:s|es)?(?![a-zäöüß])", low)
                           for k in _kws):
                        _cap_ans = _ans
                        break
            if _cap_ans is not None:
                return _cap_ans
        except Exception:
            pass                # catalog must never take the chat down

    # whole-input email (owner transcript 2026-10-02): the signup reply
    # invites 'email-bind you@example.com', so a pasted bare address binds
    # deterministically in ANY logged-in state — never a brain shrug.
    # The need_name booking branch above keeps its richer bind+resume reply.
    if _EMAIL_FULL_RX.match(low):
        if _session(sender):
            return _email_bind(hub_url, sender, text.strip())
        # owner 2026-10-02 (email-first): a pasted address while logged out
        # IS the signup — account, key and recovery-bind in ONE turn. This
        # is the natural reading of the gate message ('say signup').
        return _signup(hub_url, sender, email=text.strip())

    # owner 2026-10-02 (email-first companion): the signup/bind note says
    # 'paste the code here' — a BARE 6-hex code with a pending email in
    # this session confirms deterministically, never a brain shrug.
    _ps = _session(sender)
    if _ps and _ps.get("pending_email") and re.fullmatch(r"[0-9A-Fa-f]{6}", low):
        return _email_code(hub_url, sender, text.strip())

    # --- deterministic social / semantic layer (120-input battery 2026-09-20):
    # greetings, acks, moods, account/stack help, cancellation policy, typos,
    # junk inputs — answers that must NEVER vary with the LLM.
    _srep = _social_safe_reply(low, hub_url, sender)
    if _srep is not None:
        return _srep

    # --- account auth (B3c-accounts)
    if low == "signup" or low.startswith("signup "):
        return _signup(hub_url, sender, email=text.strip()[7:].strip() if low.startswith("signup ") else "")
    if low.startswith("login-seed "):
        return _login_seed(hub_url, sender, text.strip()[11:].strip())
    if low.startswith("login"):
        return _login(hub_url, sender, text.strip()[5:].strip())
    # Owner log 2026-11-27: am-i-logged-in questions are account questions -
    # never a keyword search (they used to answer Nothing matched).
    if _LOGGED_IN_Q_RX.search(low):
        return _whoami(hub_url, sender)

    if low in ("whoami", "account", "status", "who am i", "who i am",
               "wer bin ich"):
        # R19 owner log 2026-11-27: 'who am i' used to fall through to the
        # dated board dump once its words died as keywords - identity
        # questions are account questions, same law as 'am i logged in?'.
        return _whoami(hub_url, sender)
    if low == "logout":
        return _logout(sender)
    if low == "logout-all":
        return _logout_all(hub_url, sender)
    # H7: account deletion — must match BEFORE the 'delete ' listing branch
    if low == "delete-account" or low.startswith("delete-account "):
        return _delete_account(hub_url, sender, text.strip()[14:].strip())

    # --- email recovery (B3c-email)
    if low.startswith("email-bind "):
        return _email_bind(hub_url, sender, text.strip()[10:].strip())
    if low.startswith("email-code "):
        return _email_code(hub_url, sender, text.strip()[10:].strip())
    if low.startswith("recover-confirm "):
        bits = text.strip()[15:].strip().split(None, 1)
        email = bits[0] if bits else ""
        code = bits[1] if len(bits) > 1 else ""
        return _recover_confirm(hub_url, email, code)
    if low == "recover":
        return _recover(hub_url, "")
    if low.startswith("recover "):
        return _recover(hub_url, text.strip()[8:].strip())

    # --- payout key (M9)
    if low.startswith("set-payout "):
        return _set_payout(hub_url, sender, text.strip()[11:].strip())
    if low.startswith("notify "):
        return _notify_pref(hub_url, sender, text.strip()[7:].strip())
    if low == "notify":
        return _notify_pref(hub_url, sender, "")
    if low.startswith("lang "):
        return _lang_pref(hub_url, sender, text.strip()[5:].strip())
    if low == "lang":
        return _lang_pref(hub_url, sender, "")
    if low == "set-payout":
        return _set_payout(hub_url, sender, "")

    # --- Midnight Tier-2 sign-in (M14)
    if low.startswith("verify-midnight "):
        return _verify_midnight(hub_url, sender, text.strip()[16:].strip())
    if low == "verify-midnight":
        return _verify_midnight(hub_url, sender, "")

    # --- ownership commands (B3c-ownership)
    if low == "my-bookings" or low == "my bookings":
        return _my_bookings(hub_url, sender)
    if low == "my-listings" or low == "my listings":
        return _my_listings(hub_url, sender)
    if low.startswith("edit ") or low.startswith("edit\n"):
        return _owned_listing(hub_url, sender, text.strip()[4:].strip(), "edit")
    if low.startswith("delete "):
        return _owned_listing(hub_url, sender, text.strip()[6:].strip(), "delete")
    # --- page/board reset (C9e): 'show me the main page again', 'back to all'
    if re.fullmatch(
        r"(show (me |us )?|take (me |us )?|back (to |on )?)*(the )?(main |home |start |front )?(page|screen|board|homepage)"
        r"( again| once more| please)?|back to (all|everything|start)|reset( the)? (board|page|screen)"
        r"|(no|not) ?(back|home|main page|dashboard|board)", low):
        _LAST_RESULTS.pop(sender, None)
        _LAST_SEARCH.pop(sender, None)
        return ("[[nav:home]]🔎 The whole board is back — every live listing is up.\n"
                "Tell me what you feel like — 'jazz tonight', 'free yoga', 'sushi' — and I'll pull them out for you.")

    # --- dismissals & negations (C9f): don't keyword-search feelings.
    # 'nah never mind', 'i decided differently' -> acknowledge, keep state.
    # 'i don't want yoga, show me something else' -> browse all EXCEPT that.
    _m = re.search(
        r"\b(?:i\s+)?(?:do(?:e)?s?n?['’]?t|don['’]?t|not)\s+"
        r"(?:want|like|need|do|care for)\s+(\w+)", low)
    if _m and not re.match(r"^(search|find|book|show|help)\b", low):
        excl = _m.group(1)
        if excl in ("it", "that", "this", "them", "to", "the", "a", "any"):
            excl = None
        listings = []
        try:
            listings = (_hub_get(hub_url, "/listings") or {}).get("listings") or []
        except Exception:
            pass
        if excl:
            listings = [l for l in listings
                        if excl not in str(l.get("title", "")).lower()
                        and excl not in str(l.get("category", "")).lower()
                        and excl not in str(l.get("description", "")).lower()]
        if listings:
            if len(_LAST_RESULTS) > 500:
                _LAST_RESULTS.clear()
            _LAST_RESULTS[sender] = listings
            return (_frame("%s · %d %s (without %s)" % (_G_MARK, len(listings), "date" if len(listings) == 1 else "dates", excl or "that"),
                           [_listing_rows(l, i + 1) for i, l in enumerate(listings[:_HARD_CAP])])
                    + _book_tail(sender, listings))
        return ("Got it — no %s on the board right now anyway. "
                "Tell me what you're in the mood for instead." % (excl or "that"))

    # dismissals ('nah never mind', 'i decided differently') — acknowledge,
    # never keyword-search feelings. Token-based: short messages built only
    # from dismissal tokens (+ optional reason) match; real searches don't.
    _DTOK = ("i decided differently", "i decided otherwise", "changed my mind",
             "never mind", "nevermind", "forget it", "no thanks", "no thank you",
             "not now", "not today", "maybe later", "thank you", "thanks",
             "nah", "nope", "no", "ok", "okay", "alright", "fine", "thx")
    _core = low
    for _ in range(4):
        _prev = _core
        for t in _DTOK:
            _core = re.sub(r"\b" + re.escape(t) + r"\b", " ", _core)
        _core = re.sub(r"[^a-z']+", " ", _core).strip()
        if _core == _prev:
            break
    # must contain real letters (a dismissal word); pure numbers/punctuation
    # ('2', '7', '2-6' replay handles) must fall through to the dispatcher.
    if low and not _core and len(low) <= 40 and re.search(r"[a-z]", low):
        # LLM-first: dismissal-word inputs ('thanks', 'thx', 'ok') go to the
        # brain when live; the fallback tier owns them offline (2026-09-20).
        _d_fb = _social_fallback_reply(low, hub_url, sender)
        if _d_fb is not None:
            return _d_fb
        return ("No problem 👍 The board stays as it is. When you're ready: tell me what "
                "you feel like — 'jazz tonight', 'free yoga', 'sushi' — and I'll find it.")

    # C9c: numbered follow-ups to the last search ('2', '2-6', 'all')
    if re.fullmatch(r"\d+(?:\s*-\s*\d+)?|all", low):
        return _show_results(hub_url, sender, low)
    # R6 (owner feedback 2026-09-24): 'show me concerts' / 'show my bookings'
    # are browses, not listing-id lookups — they must not hit the id guard.
    if re.fullmatch(r"show (?:me |us )?(?:my )?bookings?", low):
        return _my_bookings(hub_url, sender)
    _shm = re.fullmatch(
        r"show (?:me |us )?(?:the |these |those |all )?"
        r"(concerts?|events?|listings?|workshops?|parties?|results|options)", low)
    if _shm:
        _q = _shm.group(1)
        if _q in ("results", "options") and (_LAST_RESULTS.get(sender) or []):
            return _show_results(hub_url, sender, "all")
        return _smart_search(hub_url, _q, sender)
    # H9: full listing detail — BEFORE smart-search (it would eat 'show' as a search keyword)
    if low.startswith("show "):
        arg = text.strip()[5:].strip().lower()
        if arg in ("all", "everything", "the board", "listings"):
            if _LAST_RESULTS.get(sender):
                return _show_results(hub_url, sender, "all")
            return handle_text(hub_url, "search", sender=sender)
        if "my booking" in arg or arg in ("bookings", "my bookings"):
            return _my_bookings(hub_url, sender)
        if "my listing" in arg or arg in ("listings of mine", "my listings"):
            return _my_listings(hub_url, sender)
        # Owner 2026-09-29: typed indices ('show 2') resolve against the last
        # search — and route through brain_show so the reply carries the
        # [[focus:]] marker (show-me chip). Non-numeric args stay id lookups.
        if re.fullmatch(r"\d+", arg):
            return brain_show(hub_url, sender, arg)
        return _show_listing(hub_url, text.strip()[5:].strip(), sender=sender)
    if low.startswith("unarchive "):
        return _owned_listing(hub_url, sender, text.strip()[9:].strip(), "unarchive")
    if low.startswith("archive "):
        return _owned_listing(hub_url, sender, text.strip()[8:].strip(), "archive")

    # --- smart natural-language search
    # Brain v2: genuinely typed keyword queries stay deterministic (fast,
    # zero-LLM). Conversational searches — relative dates ('this weekend'),
    # fuzzy asks ('something fun', 'near me') — break out to the brain tail,
    # which resolves dates and intent properly. Fail-open law intact: brain
    # unavailable -> the tail re-enters as 'search <text>' -> this path.
    _CONV_RX = re.compile(
        r"\b(me|us|my|our|something|anything|nice|fun|cool|good|great|please|"
        r"around|near|tonight|today|tomorrow|weekend|next week|this week|"
        r"next month|sometime|maybe|looking for)\b")
    for kw in ("search", "find", "listings", "events"):
        if low == kw or low.startswith(kw + " "):
            if _CONV_RX.search(low):
                break               # conversational -> brain tail below
            rest = text.strip()[len(kw):].strip()
            return _smart_search(hub_url, (kw + " " + rest) if rest else kw, sender)

    # H10: booking status poll — BEFORE the booking-intent (startswith('book') would swallow it)
    if low == "transfer" or low.startswith("transfer "):
        return _transfer_cmd(hub_url, sender, text.strip()[len("transfer"):].strip())
    if low.startswith("cancel "):
        return _cancel_booking(hub_url, sender, text.strip()[7:].strip())
    if low.startswith("dispute "):
        return _dispute_booking(hub_url, sender, text.strip()[8:].strip())
    if low == "payouts" or low.startswith("payouts "):
        return _payouts_cmd(hub_url, sender, text.strip()[7:].strip())
    if low == "earnings":
        return _earnings_cmd(hub_url, sender, "")
    if low.startswith("prove earnings"):
        return _earnings_cmd(hub_url, sender, text.strip()[6:].strip())
    if low == "ticket" or low.startswith("ticket "):
        return _ticket_cmd(hub_url, sender, text.strip()[6:].strip())
    if low == "booking" or low.startswith("booking "):
        return _booking_status(hub_url, sender, text.strip()[8:].strip())
    # C4: buyer rates a settled booking (its own command — 'book' would swallow 'rate' otherwise never)
    if low == "rate" or low.startswith("rate "):
        return _rate_booking(hub_url, sender, text.strip()[4:].strip())

    # --- P2: private deal creation (one-liner)
    if low == "deal" or low.startswith("deal ") or low.startswith("deal\n") or low.startswith("private deal"):
        return _create_deal(hub_url, sender, text)

    # --- booking intent (H15: FREE listings book IN CHAT for logged-in accounts;
    # paid listings stay honest guidance - payment is a real gate)
    # Brain v2: TYPED forms only — the token after 'book' must be a number,
    # a pvt-claim, or a hyphenated listing id ('book 2 Alex', 'book even-2',
    # 'book p2p-3 pvt-<claim> Name', bare 'book' = guidance). Natural language
    # ('book the first one', 'book the jazz night') falls through to the brain,
    # which resolves the reference and re-enters as a clean typed command.
    if low == "book" or (low.startswith("book ") and re.fullmatch(
            r"\d+|pvt-[0-9a-f]{16}|[a-z][a-z0-9]*(?:-[a-z0-9]+)+", low.split()[1])):
        rest = text.strip()[4:].strip()
        bits = rest.split(None, 1)
        lid = bits[0] if bits else ""
        who = bits[1].strip() if len(bits) > 1 else ""
        _from_stash = False
        if lid and re.fullmatch(r"\d+", lid):
            # C9f/C9i: ids are never pure digits (SPEC 14), so a digit is a
            # positional handle into the sender's last search. Empty stash or
            # out-of-range -> honest guidance, never the generic SDK wall.
            # (A message carrying a pvt-claim keeps the P2 fall-through.)
            _stash = _LAST_RESULTS.get(sender) or []
            _k = int(lid)
            if 1 <= _k <= len(_stash):
                lid = _stash[_k - 1].get("id", lid)
                _from_stash = True
            elif not re.search(r"pvt-[0-9a-f]{16}", who):
                if _stash:
                    return ("No result %d - your last search found %d. "
                            "Say 'book <n> <name>' with n from that search." % (_k, len(_stash)))
                return ("No result %d - you have no last search here. Run one first "
                        "(e.g. 'search jazz'), then 'book <n> <name>'." % _k)
        mclaim = re.search(r"pvt-[0-9a-f]{16}", who)  # P2: inline claim ('book p2p-3 pvt-... Name')
        claim = mclaim.group(0) if mclaim else ""
        if claim:
            who = who.replace(claim, "").strip()
        mpromo = re.search(r"\b(?:promo|rabatt(?:code)?)\s+([A-Za-z0-9]{3,24})", who,
                           re.IGNORECASE)  # promo redemption (owner-approved 2026-09-30)
        promo_code = mpromo.group(1).upper() if mpromo else ""
        if promo_code:
            who = who.replace(mpromo.group(0), "").strip()
        target = None
        _lid_rx = re.fullmatch(r"[a-z][a-z0-9]*(?:-[a-z0-9]+)+", lid or "")
        if lid and _lid_rx:
            # Mega battery 2026-09-23: fetch the listing DIRECTLY - a /search
            # scan misses private deals and ids beyond page 1 of /listings.
            _btok = ((_session(sender) or {}).get("tokens", {}) or {}).get("list")
            try:
                t = _hub_get(hub_url, f"/listings/{urllib.parse.quote(lid)}", token=_btok)
                target = t if isinstance(t, dict) and t.get("id") == lid else None
            except urllib.error.HTTPError:
                target = None
            except Exception:
                target = None
            if target is None and _from_stash:
                # C9i regression guard 2026-09-23: the id came from the sender's
                # search stash — trust the stashed record when the direct fetch
                # cannot resolve it (paged/mock/moved listing). Typed unknown
                # ids still get the honest answer below.
                _sl = next((x for x in (_LAST_RESULTS.get(sender) or [])
                            if x.get("id") == lid), None)
                if _sl:
                    target = _sl
            if target is None and claim:
                # P2: private deal — never in /search; fetch directly with the claim
                try:
                    t = _hub_get_claim(hub_url, f"/listings/{urllib.parse.quote(lid)}", claim)
                    target = t if isinstance(t, dict) and t.get("id") == lid else None
                except Exception:
                    target = None
        if target is None and _lid_rx:
            # Mega battery 2026-09-23: honest chat answer for a well-formed
            # but unknown/hidden id - never the agent/SDK wall (that audience
            # is SDK, not chat).
            return (f"No listing '{lid}' that I can book from this chat.\n"
                    "Double-check the id (ids look like 'even-1' or 'p2p-3'), "
                    "or say 'search' to browse what's live. \U0001F642")
        if target is None:
            return (
                "Bookings need two things EverList enforces for fairness:\n"
                "1. a verified-human credential (fake agents are rejected)\n"
                "2. payment via x402 — skipped automatically for free listings (escrow WAIVED)\n"
                + (f"\nUse the EverList SDK (agenthub client) with listing id '{lid}'.\n" if lid else "\n")
                + "A booking agent with credentials can complete it end-to-end."
            )
        if float(target.get("price", 1)) > 0:
            pt = target.get("payment_terms")
            pt_line = ""
            if isinstance(pt, dict):
                pt_line = ("\n⚡ Terms: instant rail — settled at booking, no refund window."
                           if pt.get("rail") == "instant" else
                           f"\n🛡 Terms: protected · refund window {pt.get('refund_window_hours', '?')}h"
                           + (f" · deposit {pt.get('deposit_required')}" if pt.get("deposit_required") else "")
                           + "\nCustom terms: the SDK booking must echo accepted_payment_terms exactly.")
            if sender.startswith("web-"):
                # P0 human paid bookings (spec 2026-09-29): offer the REAL
                # payment flow. The marker [[pay:<lid>]] is stripped by the
                # webchat and turned into a Pay button; the intent (who)
                # is stashed for /api/pay/submit. Escrow facts stay exact.
                _wp = _session(sender)
                _wpt = ""
                if isinstance(pt, dict):
                    _wpt = ("\n\u26a1 Terms: instant rail \u2014 settled at booking, no refund window."
                            if pt.get("rail") == "instant" else
                            "\n🛡 Terms: protected \u00b7 refund window %sh" % pt.get("refund_window_hours", "?"))
                if not _wp:
                    # anon paid booking: stash lid/who/promo so 'signup' can
                    # resume the exact booking (promo rides through the gate)
                    _pending_book_put(sender, lid, str(target.get("title") or ""),
                                      "need_account", who=who or "", promo=promo_code or "")
                    return (f"'{target.get('title')}' is €{_fmt_price_val(target.get('price'))} — pay right here "
                            "in chat, wallet to escrow."
                            + _wpt + "\n"
                            "One-time setup: paste your email and I'll set you up.")
                _PAY_INTENTS[sender] = {"lid": str(target.get("id") or ""),
                                        "who": who or "", "ts": time.time(),
                                        **({"promo_code": promo_code} if promo_code else {})}
                return (f"'{target.get('title')}' is €{_fmt_price_val(target.get('price'))} (paid listing).\n"
                        "[[pay:" + str(target.get("id")) + "]]"
                        "Tap Pay to pay from your wallet \u2014 same protected flow agents use "
                        "(pilot: real flow, test money)." + _wpt)
            return (
                f"'{target.get('title')}' is a PAID listing ({target.get('price')}).\n"
                "Payment goes through x402 — use the EverList SDK (agenthub client) "
                f"with listing id '{lid}'"
                + (f" and booking field claim='{claim}'" if claim else "")
                + ". Free listings book right here in chat."
                + pt_line
            )
        sess = _session(sender)
        if not sess:
            # carry the name through the gate when given (uniform with the
            # paid path): book <id> <name> + signup -> straight to vouch,
            # never re-ask a name already provided
            _pending_book_put(sender, lid, str(target.get("title") or ""), "need_account",
                              who=who or "")
            _set_ui_moment(sender, "email", hint="Paste your email…")
            return (f"'{target.get('title')}' is FREE — happy to book it right here!\n"
                    "**Paste your email** and I'll set you up and hold your spot.")
        if not who:
            _pending_book_put(sender, lid, str(target.get("title") or ""), "need_name")
            return (f"'{target.get('title')}' is FREE — lovely choice. Who should the "
                    "booking be under? Just tell me your name.")
        try:
            sch = _hub_get(hub_url, "/verticals")["verticals"][target["vertical"]]["booking"]
            payload = {"listing_id": lid, sch["identity"]: who[:80]}
            if claim:
                payload["claim"] = claim  # P2: private-deal claim (hub validates, never stores)
            if promo_code:
                payload["promo_code"] = promo_code  # hub validates + applies the discount
            status, res = _hub_post(hub_url, "/book", payload, token=sess["tokens"]["book"])
        except Exception:
            return "Sorry — the EverList hub is unreachable right now. Try again shortly."
        if status == 201:
            # W1: keep the cancel token server-side so the web dashboard can
            # offer one-click cancel without exposing tokens to the browser.
            _LAST_BOOK_WANT.pop(sender, None)  # owner 2026-10-17: booking landed — the durable want dies with it
            _LAST_BOOK_DONE[sender] = {"lid": str(lid), "title": str(target.get("title") or ""),
                                       "ts": time.time()}  # …and success is stamped
            if len(_LAST_BOOK_DONE) > _BOOK_DONE_CAP:
                _oldest_d = min(_LAST_BOOK_DONE, key=lambda k: _LAST_BOOK_DONE[k].get("ts", 0))
                _LAST_BOOK_DONE.pop(_oldest_d, None)
            try:
                _s = _SESSIONS.get(sender)
                if _s is not None and res.get("cancel_token") and res.get("id"):
                    _s.setdefault("cancel_tokens", {})[res["id"]] = res["cancel_token"]
                if _s is not None and res.get("ticket_token_once") and res.get("id"):
                    _s.setdefault("ticket_tokens", {})[res["id"]] = res["ticket_token_once"]
            except Exception:
                pass
            _tt = res.get("ticket_token_once")
            _tk_line = ""
            if _tt:
                _pub = os.environ.get("EVERLIST_PUBLIC_URL", "https://everlist.network").rstrip("/")
                _tk_line = ("\n\n🎟 Your ticket (show it at the door): [[secret:ticket:"
                            + _secret_put(sender, "ticket", _pub + "/t/" + _tt) + "]]\n")
            _set_ui_moment(sender, "booked", compact=True, hint="Anything else I can book?…")
            return (f"✅ Booked! '{target.get('title')}' — booking {res.get('id')}.\n"
                    "\n"
                    "💳 Money: " + ("your payment is locked in safely — the organizer "
                                     "can't touch it until the event has ended" if float(res.get('amount') or 0) > 0
                                    else "nothing to pay — this one's free") + ".\n"
                    + _tk_line +
                    "\n"
                    "🔑 YOUR BOOKING SECRET — shown once, only here. This chat resets "
                    "if you reload the page, so copy it NOW:\n"
                    f"[[secret:booking:{_secret_put(sender, 'booking', res.get('booking_secret'))}]]\n"
                    "(It unlocks your private booking details.)\n"
                    "\n"
                    "⏭ What happens next:\n"
                    "· The organizer confirms via the hub — just wait, no action needed.\n"
                    "· Changed your mind? Cancel from your Bookings tab (/?view=dash).\n"
                    "· You can check status anytime by asking: booking " + str(res.get('id'))
                    # verification 2026-10-01: booking replies must carry the
                    # [[focus:]] marker so the UI chain (✔ chip, share chip,
                    # 🎟 pill) fires — same marker brain_show uses.
                    + "\n\nAnything else, or are we done making plans?"
                    + "\n[[focus:" + str(lid) + "]]"
                    )
        err = res.get("error", "unknown error")
        if "verified-human" in err:
            _pending_book_put(sender, lid, str(target.get("title") or ""), "need_vouch", who or "")
            _vouch_ping(sender, str(target.get("title") or ""))
            _vs = _session(sender)
            if _vs and _vs.get("pending_email"):
                # email-required signup: the code was ALREADY sent — just ask for it
                return (f"Almost there — paste the 6-digit code we sent to {_vs.get('pending_email')} "
                        f"and say 'book it'. Your spot for '{target.get('title')}' stays saved.")
            return (f"Almost there — **paste your email** and I'll send a 6-digit code. "
                    f"Your spot for '{target.get('title')}' stays saved!")
        return f"Booking rejected: {err}"

    # --- listing creation: chat-first, deterministic (never 'go to dashboard')
    if _LISTING_HOW_RX.search(low):
        return _LISTING_HOW

    # --- fee transparency intent (word-boundary law: 'feeling' is not 'fee')
    if _FEEBROAD_RX.search(low):
        return _fee_reply(hub_url)

    # --- greeting/help
    if low in ("help", "menu", "commands", "help me", "help please", "help pls"):
        return _help(sender)   # dual register: humans short, agents full reference

    # R4b: 'back to my listing' resumes a real draft or says honestly that
    # nothing is in progress -- never invent state (battery 2026-09-22).
    if re.search(r"\b(back to|resume|continue with|pick up)\b[^\n]{0,24}\b(listing|wizard|draft)\b"
                 r"|\bmy (?:listing|draft)\b", low) \
            and not re.match(r"^(search|book|show|delete|edit)\b", low):
        _d5 = storage.draft_get(sender)
        if _d5:
            _intake_put(sender, _d5)
            return ("Picking up your listing draft -- " + _intake_next_question(_d5))
        return ("Nothing in progress right now :) Say 'list' to start a listing -- "
                "or tell me what you feel like: 'jazz tonight', 'free yoga', 'sushi'.")

    # R4b: 'book it/this/that' resolves against the sender's stash --
    # chat-created references must book, not search the pronoun.
    _bm = re.fullmatch(r"book\s+(it|this|that|them|one)", low)
    if _bm:
        _stash_b = _LAST_RESULTS.get(sender) or []
        if len(_stash_b) == 1:
            return handle_text(hub_url, "book " + str(_stash_b[0].get("id", "")), sender)
        if _stash_b:
            return ("Which one? Say 'book <n>' with n from your last search "
                    "(1-%d)." % len(_stash_b))
        return ("Nothing to book yet :) Run a search first -- e.g. "
                "'search jazz' or 'free yoga this weekend' -- then 'book <n>'.")

    # R7 recap 2026-09-28 (real prod turn): 'No I want to pay' after a paid
    # booking nudge fell to mercury (37s, provider none) and fail-opened into
    # an unrelated 6-listing search box. Pay intent is a money moment ->
    # deterministic truth only, mirroring the paid-listing copy. Never varies
    # with the LLM, never promises rails that don't exist. Sits ABOVE the
    # instant fast path: with a stash, 'i want to pay' is 3 filler-stripped
    # keywords and would degenerate into a keyword search. Uses `low` (in
    # scope here); `_tl` is only assigned further down in the dispatch region.
    if re.search(r"\b(i (really )?want to pay|i wanna pay|i would like to pay"
                 r"|i'?d like to pay|i'?ll pay|let me pay|how (do|can) i pay"
                 r"|where (do|can|should) i pay|where to pay|how to pay"
                 r"|how (do|does) paying work|payment (?:methods?|options?)"
                 r"|wie (?:kann ich )?bezahl\w*|bezahlung|zahlungsart"
                 r"|no pay button"
                 r"|pay(ing)? (now|directly|here|in chat|by (card|paypal)))\b", low) \
            or re.fullmatch(r"(no+[!,.:; )*-]*)?(i want to pay|i'?ll pay"
                            r"|let me pay|pay)", low):
        _pay = _LAST_RESULTS.get(sender) or []
        _paid = next((l for l in _pay if float(l.get("price") or 0) > 0), None)
        if _paid and sender.startswith("web-"):
            # P0 (spec 2026-09-29): a paid listing is in reach — offer the
            # real wallet flow instead of routing to an agent.
            _PAY_INTENTS[sender] = {"lid": str(_paid.get("id") or ""),
                                    "who": "", "ts": time.time()}
            return (f"You can pay right here in chat — wallet to escrow, one tap.\n"
                    "[[pay:" + str(_paid.get("id")) + "]]"
                    "That's '%s' (€%s). Pilot: real flow, test money."
                    % (_paid.get("title") or "that one", _paid.get("price")))
        if _pay:
            return ("Happy to help with the money part! 💳 Free things book "
                    "instantly right here in chat. For paid ones, your booking "
                    "agent handles the wallet payment (that's what the escrow "
                    "protects). Want me to show free options instead? 🌱")
        return ("Happy to help with the money part! 💳 Free things book "
                "instantly right here in chat — say 'free yoga' or 'search' to "
                "find one. For paid ones, your booking agent handles the wallet "
                "payment (that's what the escrow protects).")
    # --- instant search fast path (production 2026-09-20: plain keyword
    # searches paid a multi-second LLM round-trip). Short, plain, non-question
    # searches run deterministically; conversational shapes still hit the brain.
    _words = _NEARME_TOK_RX.sub(" ", re.sub(r"[?!.;:,]+", " ", low)).split()
    # ^ the near-me phrase leaves before the keyword cut (owner log: it leaked as q=near)
    _fast_clean = " ".join(_words)
    _qwords = {"who", "what", "when", "where", "why", "how", "which", "is",
               "are", "do", "does", "did", "can", "should", "whats", "wheres"}
    _fb_early = _social_fallback_reply(low, hub_url, sender)
    if ("?" not in _fast_clean and _fb_early is None
            and not (_qwords & set(_words))
            and not _CONV_RX.search(low)
            and not _LISTING_HOW_RX.search(low)):
        _kws = _kw_cut(_words, _FASTPATH_SKIP)
        if _kws and len(_kws) <= 3 and len(_words) <= 4:
            import brain as _brain_mod
            _fixed = _brain_mod._screen(" ".join(_kws))
            if _fixed is not None:
                return _fixed          # e.g. 'translate hello to french'
            # P1c 2026-10-11: the fast path strips filler words — including
            # the preposition 'in', which DESTROYED the location phrase
            # ('jazz in vienna' -> 'jazz vienna' -> keyword union WITHOUT
            # the location filter; owner report: Berlin cards for a Vienna
            # search, live-reproduced). Extract the place from the original
            # text, drop it from the keywords, and re-attach it as a proper
            # 'in <place>' phrase so _smart_search's own _LOC_RX parse (the
            # ONE source of truth) fires again.
            _loc_pre = _extract_location(low)
            if _loc_pre:
                _kws = [w for w in _kws if w not in (_loc_pre, _loc_pre + "s")]
                return _smart_search(hub_url, "search " + " ".join(_kws) + " in " + _loc_pre, sender)
            return _smart_search(hub_url, " ".join(_kws), sender)

    # --- fallback: Brain v2 (owner call 2026-09-16) --------------------------
    # One LLM turn classifies the message into a validated action
    # (search/refine/nav/ack/meta/off_topic); deterministic executors above
    # do the doing and own every fact. Fail-open law unchanged: brain
    # unavailable (no key / API error / bad JSON / rate-capped / disabled via
    # EVERLIST_BRAIN_DISABLED) -> deterministic keyword search, so real
    # searches never die with the LLM.
    # R4 battery: booking status lives IN CHAT (chat-first law) -- never send
    # anyone to a dashboard for it. Bare 'more'/'next' with a stash shows it.
    _tl = text.strip().lower()
    if re.search(r"\bstatus of (my|the) booking\b|\bbookings? status\b"
                 r"|\bmy bookings\b", _tl) \
            and not re.match(r"^(book|search|list|cancel)\b", _tl):
        return _my_bookings(hub_url, sender)
    # R6 (owner feedback 2026-09-24, misses seen in the real chat history):
    if _tl in ("confirm", "done", "finish") and not _INTAKE.get(sender) \
            and not storage.draft_get(sender):
        return ("Nothing to confirm right now :) Start something with 'list', "
                "or tell me what you feel like — 'jazz tonight', 'free yoga'.")
    if _tl in ("buy", "buy!", "book!", "buy something", "buy it"):
        _buy = _LAST_RESULTS.get(sender) or []
        if _buy:
            return ("Love the energy! 🛒 Say 'book 1' — that's '%s' — or name "
                    "another number." % str(_buy[0].get("title") or "the first one"))
        return ("Love it! Tell me what you're after — 'jazz tonight', "
                "'free yoga', 'sushi' — and I'll pull up what's on offer.")
    if re.fullmatch(r"(no|not) ?(back|home|main page|dashboard|board)", _tl):
        return nav_reply(hub_url, "home", sender)
    if _tl in ("more", "next") and (_LAST_RESULTS.get(sender) or []):
        _res = _LAST_RESULTS.get(sender) or []
        _head = "%s · %d %s" % (_G_MARK, len(_res), "date" if len(_res) == 1 else "dates")
        return (_frame(_head, [_listing_rows(x, i + 1)
                               for i, x in enumerate(_res[:_HARD_CAP])])
                + _book_tail(sender, _res))

    # R5 battery 2026-09-24: time-window pivots ('what else is going on next
    # week?', 'anything tomorrow?') are deterministic searches -- instant, and
    # the window resolves in _smart_search, so dead keywords never tag along.
    # R8 recap 2026-10-12: one shared window regex (adds German relatives and
    # explicit 'im/in <month>' windows), and German search questions route too
    # ('was ist los in wien im november?' paid a 136 s brain+retry ladder and
    # fail-opened into keyword mush: the English-reflection guard saw 'was').
    _mwin = _WIN_RX.search(_tl)
    _mseek = re.search(
        r"\b(going on|what else|anything|something|events?|listings?|happening|find|search|show me"
        r"|concerts?|konzerte?|best|things? to do|in|at|near)\b", _tl)
    # R6 2026-09-24 (chatlog latency law): question-shaped searches
    # ('whats the best concert to go ti?', "What's in Vienna?") are mechanically
    # parseable -> instant deterministic search, never a 7-11s mercury turn.
    _mwhat = re.search(r"\bwhat(?:'s| is|s)\b|\bwas (?:ist|geht|gibt)\b", _tl)
    _msocial = re.search(r"\b(see you|until|talk to|catch you|bye|leaving)\b", _tl)
    _mreflect = re.search(r"\b(was|were|been|felt|feel|hope|glad|sad|tired)\b", _tl)
    _mde_search = re.search(r"\bwas ist los\b", _tl)
    if (((_mseek or _mwin) and (_mwin or _mwhat)) and _fb_early is None \
            and not _msocial and not (_mreflect and not _mde_search) \
            and not re.match(r"^(book|cancel|list|deal|show|edit|delete|archive|unarchive|help|signup|login|my-)\b", _tl) \
            and not _WEATHER_RX.search(_tl) \
            and not re.search(r"\b(mean|you|2\s*\+\s*2)\b", _tl)):
        # R5b 2026-09-24: window + event-seeking is a search even when phrased
        # conversationally ('what else is going on next week?') -- instant,
        # and social closers ('see you next week!') lack _mseek and stay social.
        return _smart_search(hub_url, _tl, sender)

    # Owner battery 2026-09-22: weather questions WITH listing context are a
    # deterministic data lookup (grounded forecast), never LLM creativity.
    if _WEATHER_RX.search(text) and (_LAST_RESULTS.get(sender) or []):
        _w = None
        try:
            _w = _weather_reply(hub_url, sender, text)
        except Exception:
            _w = None
        if _w:
            return _w
        try:
            _w = _weather_reply(hub_url, sender, text, anchor_idx=0)
        except Exception:
            _w = None
        if _w:
            return _w
        _got = _LAST_RESULTS.get(sender) or []
        if _got:
            _gid = str((_got[0] or {}).get("id") or "")
            return ("I can't check the weather for that one yet -- it needs a "
                    "fixed date and place first. Here it is so you have the "
                    "details:" + chr(10) + _show_results(hub_url, sender, _gid))
    try:
        import brain
    except ImportError:
        brain = None
    if brain is not None and not _brain_tried:
        try:
            out = brain.respond(hub_url, text, sender, chatlib=sys.modules[__name__],
                                social_house=_fb_early or "")
        except Exception:
            out = None  # fail-open law: brain must never take the chat down
        if out is not None:
            return out
    # Fail-open: deterministic keyword search. Direct _smart_search call —
    # deliberately NOT a handle_text re-entry: conversational texts
    # ('find me something fun') would match the conversational break-out
    # above and recurse infinitely when the brain is unavailable (2026-09-17).
    if _fb_early is not None:
        return _fb_early
    # Rot session 2026-11-27 (gate C1.2 forensics): conversational narrowings
    # land here when the brain is down/rate-capped — they must keep the last
    # search's place, same as the brain's refine merge (prod semantics).
    return _smart_search(hub_url, "search " + text.strip()
                         + _stash_loc_suffix(sender, text), sender)
