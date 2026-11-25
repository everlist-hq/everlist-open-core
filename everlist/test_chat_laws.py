#!/usr/bin/env python3
"""Chat copy laws pinned as tests (spec-chat-ux-text + spec-chat-alive,
2026-11-23). Owner walkthrough: no 'human check', no syntax parentheticals,
no acct-IDs in success lines, bold renderer + code box present, ui moments
wired end-to-end, composer states cover the code flow."""
import pathlib
import sys
import time

import chatlib

HUB = pathlib.Path(__file__).resolve().parent
FAILS = []


def check(name, cond, detail=""):
    print(("PASS " if cond else "FAIL ") + name + ("  | " + detail if detail and not cond else ""))
    if not cond:
        FAILS.append(name)


def src(name):
    return (HUB / name).read_text(encoding="utf-8")


chat = src("chatlib.py")
appjs = src("static/app.js")
webc = src("webchat.py")

# vocabulary law: gate names never surface
check("no 'human check' in chat copy", "human check" not in chat)
check("no '(Or: signup' syntax parenthetical", "(Or: signup" not in chat)
check("no acct-id in the signup success line", "Account created ({aid})" not in chat)

# persona bar lines exist
check("verified milestone uses the persona line", "you're verified!" in chat)
check("verified carries the proactive hand-back", "What are you looking for?" in chat)
check("booked carries the warm hand-back", "or are we done making plans?" in chat)
check("signup prompt is short + warm", "paste your email and you're in" in chat)
check("wizard has no machine step counter", "[{done + 1}/" not in chat)
check("wizard has no syntax parenthetical", "(example:" not in chat and "or 'skip', 'cancel'" not in chat)

# alive channel wired end-to-end
check("chatlib emits ui moments", "_set_ui_moment(sender" in chat and "def last_ui_moment" in chat)
check("webchat passes ui through", "last_ui_moment(" in webc and 'payload["ui"]' in webc)
check("app.js consumes ui moments", "handleUiMoment" in appjs and "data.ui" in appjs)

# emphasis renderer: escape-first, then tags only
check("renderRich escapes before tagging",
      "bubble.textContent = text;" in appjs
      and appjs.index("bubble.textContent = text;") < appjs.index("<strong>"))
check("no markdown beyond bold+code", "<li>" not in appjs and "<a href" not in appjs)

# code-entry box
check("code box exists", "codecell" in appjs)
check("code box paste-aware", 'getData("text")' in appjs)
check("code box sends via text path", "send(code)" in appjs)
check("codebox styled", ".codecell" in src("static/style.css"))

# composer states
check("composer paste-code state", "Paste the 6-digit code" in appjs)
check("send clears the one-turn override", "uiover" in appjs)

# non-web faces never see bold markers
check("bold stripped for non-web faces", 'reply.replace("**", "")' in chat)

# dual register (owner call 2026-11-24): agents keep the technical voice,
# humans never see machine furniture.
check("register seam wired", "_human_register(reply)" in chat)
check("agent keeps usage syntax", "Usage: rate <booking_id>" in chatlib.handle_text(str(HUB), "rate", "laws-agent-x"))
_r = chatlib.handle_text(str(HUB), "rate", "web-laws-x")
check("human loses usage syntax", "Usage:" not in _r and "Tell me which booking to rate" in _r, _r[:90])
_r = chatlib.handle_text(str(HUB), "login", "web-laws-x")
check("human loses acct-id syntax", "acct-" not in _r and "signup email" in _r, _r[:90])
_h = chatlib._human_register("Usage: set-payout <64-hex coin PUBLIC key>\n\u26a0\ufe0f PUBLIC key only \u2014 never send a secret key or seed; the hub stores public keys and never needs secrets.")
check("human payout key line", "PUBLIC key" in _h and "Usage:" not in _h, _h[:90])
_h = chatlib._human_register("Usage: notify off | notify on\nNotifications = booking created / confirmed / refunded mails (verified email only).")
check("human notify line", "notifications on" in _h and "Usage:" not in _h, _h[:90])

# 2026-11-25 alignment pass (owner: "verify all places are adjusted")
# help: humans get the short block, agents keep the full reference
_h = chatlib.handle_text(str(HUB), "help", "web-laws-help")
check("human help is short", _h.count("\n") <= 10 and "Usage:" not in _h, _h[:90])
check("human help has no key syntax", "<64-hex" not in _h and "login-seed" not in _h)
check("human help ends with the open door", "**What are you looking for?**" in _h)
_a = chatlib.handle_text(str(HUB), "help", "laws-agent-help")
check("agent help keeps full reference", "login-seed <seed>" in _a and "set-payout <64-hex" in _a, _a[:90])

# whoami: no acct-id, no tier names, no raw key syntax for humans
chatlib._SESSIONS["web-laws-who"] = {"ts": time.time() + 9999, "account_id": "acct-deadbeef",
                                    "verified_by": "email-code", "payout_pk": None, "tokens": {}}
_w = chatlib._whoami(str(HUB), "web-laws-who")
check("human whoami hides acct-id and tiers", "acct-" not in _w and "Tier-" not in _w and "<64-hex" not in _w, _w[:90])
check("human whoami nudges payout", "pay you out" in _w)
_w = chatlib._whoami(str(HUB), "web-laws-anon")
check("human anon whoami has no cap", "cap 3" not in _w and "**Paste your email**" in _w, _w[:90])

# greeting: want first, safety second, one bold
_g = chatlib.handle_text(str(HUB), "hi", "web-laws-greet")
check("human greeting asks first", "**What are you in the mood for?**" in _g, _g[:90])
check("human greeting one bold", _g.count("**") == 2)

# composer moments at the silent points
check("composer hint on email ask", '_set_ui_moment(sender, "email", hint="Paste your email' in chat)
check("composer hint on list start", '_set_ui_moment(sender, "list", hint="One line is enough' in chat)
check("composer hint on search hit", '_set_ui_moment(sender, "search", hint="Say ' in chat)

# leftovers: no machine furniture in human success lines
_mb = chat[chat.index('def _my_bookings('):chat.index('def ', chat.index('def _my_bookings(') + 1)]
check("human my-bookings has no book syntax",
      "**what are you in the mood for?**" in _mb
      and "**what are you in the mood for?**" in _mb.split('if sender.startswith("web-"):')[1].split('return ("You have no bookings')[0])
check("listed human line drops the id", "is live (id: " not in chat.split('if sess and sender.startswith("web-"):')[1].split("if sess:")[0])
_anon = chat[chat.index('code = res.get("manage_code", "")'):]
_web_block, _agent_part = _anon.split('\n    return (f"✅ Listed!', 1)
check("anon listed keeps the manage widget",
      "[[secret:manage:" in _web_block and "is live (id: " not in _web_block, _web_block[-120:])
check("anon listed agent line keeps the id",
      "is live (id: " in _agent_part[:200])
check("dev-mode parenthetical still exists for agents",
      "(dev mode: the code is in the hub log)" in chat)
check("dev-mode parenthetical is behind a web guard",
      'if sender.startswith("web-"):' in chat[chat.index('if mode == "logged":'):chat.index('if mode == "sent":')])


# owner 2026-11-25: the Discover header lost its import button - the chat owns
# link import, so the wizard opener must SAY it and a bare pasted link must work.
check("list opener promises the link path (both entry points share one opener)",
      "Paste the link" in chat and "def _list_opener(fields: dict) -> str:" in chat
      and chat.count("return _list_opener({})") == 2)
check("bare link = import only while a listing is in progress; location + description questions excluded",
      'if _INTAKE_BARE_LINK_RX.match(t) and _bl_cur not in ("location", "description"):' in chat
      and 'def _own_site_link' not in chat)
check("human help describes the link path inside the list flow (no cold import promised)",
      "paste your page link and I'll fill it in" in chat)
_op = chatlib._list_opener({})
check("web list opener: link path named, one bold, one emoji, no syntax parenthetical",
      "Paste the link" in _op and _op.count("**") == 2 and _op.count(chr(0x2728)) == 1
      and "(example:" not in _op)

check("in-listing link import failures re-ask the open question (never 'say list' mid-listing)",
      "def _import_listing(hub_url: str, sender: str, arg: str, in_wizard: bool = False) -> str:" in chat
      and chat.count("if in_wizard:") == 5 and "def _resume_listing(sender: str, lead: str) -> str:" in chat
      and "return _import_listing(hub_url, sender, t, in_wizard=True)" in chat)

print()
if FAILS:
    print("%d FAILED" % len(FAILS))
    sys.exit(1)
print("all chat-copy laws pinned and green")
