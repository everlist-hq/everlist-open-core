#!/usr/bin/env python3
"""Alive presence tips (docs/spec-alive-presence-2026-11-26.md) - law pins.
Offline suite: parses the shipped sources, no hub, no network.
Pins the owner laws (2026-11-26): warm not pushy, relevant or silent,
on-device only, never fake; mobile = tiny translucent bubble fully at the
bottom, never focuses (no keyboard), tap opens the chat."""
import os
import py_compile
import re
import subprocess
import sys

FAILS = []


def check(name, cond, detail=""):
    print(("PASS  " if cond else "FAIL  ") + name + (("  -- " + str(detail)) if (detail and not cond) else ""))
    if not cond:
        FAILS.append(name)


HERE = os.path.dirname(os.path.abspath(__file__))


def rd(p):
    with open(os.path.join(HERE, p), encoding="utf-8") as f:
        return f.read()


pres = rd("static/presence.js")
css = rd("static/style.css")
pages = rd("pages.py")
idx = rd("static/index.html")
idxde = rd("static/index-de.html")
pdl = rd("pages_dl.py")
wc = rd("webchat.py")
tsig = rd("test_signature_2026.py")
ttk = rd("test_tickets.py")

# ---- 1. catalogue laws: every situation speaks EN + DE, lines stay short ----
cat_src = pres[pres.index("var CAT = {"):]
cat_src = cat_src[:cat_src.index("\n  };")]
sits = re.findall(r"(\w+):\s*\{\s*en:\s*\[(.*?)\]\s*,\s*de:\s*\[(.*?)\]", cat_src, re.S)
check("catalogue has 11 situations", len(sits) == 11, [s[0] for s in sits])
for key, en_blk, de_blk in sits:
    en = re.findall(r'"((?:[^"\\]|\\.)*)"', en_blk)
    de = re.findall(r'"((?:[^"\\]|\\.)*)"', de_blk)
    check("sit %s: >=1 EN + >=1 DE" % key, en and de)
    longest = max([len(x) for x in en + de] or [0])
    check("sit %s: lines <= 96 raw chars (copy law: short)" % key, longest <= 96, longest)

# ---- 2. emoji ban in premade lines (persona: words carry the warmth) ----
banned = [c for c in pres if 0x2600 <= ord(c) <= 0x27BF or ord(c) >= 0x1F000]
check("no emoji anywhere in presence.js", not banned, banned[:3])

# ---- 3. caps law (spec section 5) ----
for pin in ("GAP = 45000", "PER_PAGE = 3", "PER_SESSION = 5", "SHOW_MS = 9000",
            "DISMISS_QUIET = 90000"):
    check("cap pinned: %s" % pin, pin in pres)

# ---- 4. privacy law: the engine makes ZERO network calls ----
for tok in ("fetch(", "XMLHttpRequest", "sendBeacon", "new Image(", "WebSocket"):
    check("no network token: %s" % tok, tok not in pres)

# ---- 5. keyboard law: showing a tip NEVER focuses anything ----
check("presence.js never calls .focus(", ".focus(" not in pres)
check("tip is a polite status region (no focus steal)", '"role", "status"' in pres)
check("typing guard: inputs block tips", "isContentEditable" in pres and "INPUT" in pres)

# ---- 6. a11y + dismissal ----
check("close button present", "ptip-x" in pres and "aria-label" in pres)
check("Escape closes the tip first", "escFirst" in pres)

# ---- 7. money-step silence: blocklist + structural (detail/booking never load it) ----
check("money-path blocklist", "ledger|dashboard|bookings?|tickets?|pay|checkout|refund" in pres)
check("presence.js loaded exactly once in pages.py (_page_head only)", pages.count("presence.js") == 1, pages.count("presence.js"))
ph_start = pages.index("def _page_head")
ph_end = pages.index("def _site_nav")
tag_at = pages.index("presence.js")
check("the one presence tag lives inside _page_head", ph_start < tag_at < ph_end)

# ---- 8. wiring + asset-version parity ----
V = "v=20261126b"
check("home shell loads presence.js", idx.count("presence.js?" + V) == 1)
check("DE shell loads presence.js", idxde.count("presence.js?" + V) == 1)
check("shell tag sits after polish.js", idx.index("presence.js") > idx.index("polish.js"))
vers = set(re.findall(r"v=(2026\d{4}[a-z])", pages + idx + idxde + pdl + wc))
check("asset version parity: only 20261126b", vers == {"20261126b"}, vers)
check("pages_dl busts assets but never loads presence.js",
      "style.css?v=" + V[2:] in pdl and "presence.js" not in pdl)
check("test_signature pin bumped", V in tsig)
check("test_tickets pin bumped", V in ttk)

# ---- 9. fee honesty: the fee tip only fires where data-fee really exists ----
check("pages.py has the data-fee hook", pages.count("data-fee") == 1)
check("presence.js triggers on [data-fee]", "[data-fee]" in pres)

# ---- 10. mobile law: tiny translucent bubble fully at the bottom ----
check(".ptip translucent dark", "rgba(33, 47, 55, 0.86)" in css)
check(".ptip translucent light theme", "rgba(255, 255, 255, 0.88)" in css)
check(".ptip frosted (backdrop-filter)", "backdrop-filter" in css)
check(".ptip sits at the bottom with safe-area",
      re.search(r"\.ptip \{[^}]*safe-area-inset-bottom", css, re.S) is not None)
mm = re.search(r"@media \(max-width: 639px\) \{[^@]*?\.ptip \{", css, re.S)
check("mobile block shrinks .ptip", mm is not None)
check("mobile font stays small (12.5px)", re.search(r"@media \(max-width: 639px\)[^@]*?font-size: 12\.5px", css, re.S) is not None)

# ---- 11. DE du-register spot checks (owner confirmed du) ----
for s in ("Ich helfe gerne", "Klappt etwas nicht", "Frag mich einfach"):
    check("DE du-register line: %s" % s, s in pres)

# ---- 12. shipped files stay syntactically valid ----
py_compile.compile(os.path.join(HERE, "pages.py"), doraise=True)
check("pages.py compiles", True)
for js in ("static/presence.js", "static/app.js"):
    r = subprocess.run(["node", "--check", os.path.join(HERE, js)], capture_output=True)
    check("%s passes node --check" % js, r.returncode == 0, r.stderr.decode()[:200])

print()
if FAILS:
    print("PRESENCE FAILED: %d" % len(FAILS))
    sys.exit(1)
print("PRESENCE_ALL_PASSED (%s)" % "laws pinned")
