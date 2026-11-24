#!/usr/bin/env python3
"""Chat copy laws pinned as tests (spec-chat-ux-text + spec-chat-alive,
2026-11-23). Owner walkthrough: no 'human check', no syntax parentheticals,
no acct-IDs in success lines, bold renderer + code box present, ui moments
wired end-to-end, composer states cover the code flow."""
import pathlib
import sys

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

print()
if FAILS:
    print("%d FAILED" % len(FAILS))
    sys.exit(1)
print("all chat-copy laws pinned and green")
