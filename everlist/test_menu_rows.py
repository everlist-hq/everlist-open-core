#!/usr/bin/env python3
"""EL-UX13A (owner 2026-11-30, backlog UX-13a): declarative command-menu row
model — structural laws pinned on static/app.js source.

(a) every row `sends` starts with a command that exists in chatlib._HELP
    (or is a registered filter word: under/over/from/until/soonest/cheapest)
(b) every row carries EN **and** DE labels
(c) row ids are unique
(d) no menu command string is duplicated outside the declarative table
    (no payload-producer, no bare send("cmd") outside the MENU_ROWS block)
(e) UX-13b role laws: when.role ∈ {any, anon, sellerish, buyerish};
    sellerish rows = my-listings/earnings/payouts/set-payout, buyerish rows
    = my-bookings/rate; every role-gated sends command exists in
    chatlib._HELP; menuRowsFor filters through menuRoleVisible (ROLE hint
    from /api/dashboard, anon fallback on fetch failure)

Static/source-level by design (repo convention, cf. test_chat_laws.py):
the browser behaviour is proven separately by real-browser QA.
"""
import io, os, re, sys

HERE = os.path.dirname(os.path.abspath(__file__))


def rd(p):
    return io.open(os.path.join(HERE, p), encoding="utf-8").read()


PASS = 0
FAIL = 0


def check(name, cond):
    global PASS, FAIL
    if cond:
        PASS += 1
        print("  ok  %s" % name)
    else:
        FAIL += 1
        print("FAIL  %s" % name)


js = rd("static/app.js")
chat = rd("chatlib.py")

# ---- isolate the declarative table block ----
check("MENU_ROWS table exists", "const MENU_ROWS = [" in js)
check("MENU_GROUPS group registry exists", "const MENU_GROUPS = [" in js)
a = js.index("const MENU_ROWS = [")
b = js.index("\n];", a)
table = js[a:b]

# ---- parse rows (generator shape: id/group/icon/kind[/action], label{en,de},
#      [sub{en,de},] [sends|sends{en,de}|none], kw, when{page,role}) ----
rows = re.findall(
    r'\{ id: "([^"]+)", group: "([^"]+)", icon: "([^"]+)", kind: "(focus|fill|run|action)"'
    r'(?:, action: "([^"]+)")?',
    table,
)
ids = [r[0] for r in rows]

# (c) ids unique
check("row ids unique (%d rows)" % len(ids), len(ids) == len(set(ids)) and len(ids) >= 25)

# every row carries a when{page,role} clause (role field reserved for UX-13b)
when_clauses = re.findall(r'when: \{ page: "(any|listing|search)", role: "([^"]+)" \}', table)
check("every row declares when.page + when.role", len(when_clauses) == len(ids))
check("when.page vocabulary is any|listing|search",
      all(p in ("any", "listing", "search") for p, _ in when_clauses))
# UX-13b (owner 2026-11-30): role vocabulary + per-row gating assignments
ROLE_VALUES = ("any", "anon", "sellerish", "buyerish")
check("when.role vocabulary is any|anon|sellerish|buyerish",
      all(ro in ROLE_VALUES for _, ro in when_clauses))
role_by_id = {r[0]: ro for r, (_, ro) in zip(rows, when_clauses)}
check("sellerish rows gated: my-listings, earnings, payouts, set-payout",
      all(role_by_id.get(i) == "sellerish"
          for i in ("my-listings", "earnings", "payouts", "set-payout")))
check("buyerish rows gated: my-bookings, rate",
      all(role_by_id.get(i) == "buyerish" for i in ("my-bookings", "rate")))

# (b) EN + DE labels on every row
labels = re.findall(r'label: \{ en: "([^"]+)", de: "([^"]+)" \}', table)
check("every row has EN and DE label", len(labels) == len(ids) and all(en and de for en, de in labels))
subs = re.findall(r'sub: \{ en: "([^"]+)", de: "([^"]+)" \}', table)
check("every sub line is bilingual", len(subs) == len(re.findall(r"sub: \{", table)))

# group ids referenced by rows all exist in the MENU_GROUPS registry
grp_ids = re.findall(r'\{ id: "(start|discover|sell|account|protection)", title:', js[js.index("const MENU_GROUPS = ["):])
row_groups = {r[1] for r in rows}
check("row groups all exist in MENU_GROUPS registry", row_groups.issubset(set(grp_ids)))

# (a) every sends first token is a _HELP command or a filter word
FILTER_WORDS = {"under", "over", "from", "until", "soonest", "cheapest"}
sends_vals = re.findall(r'sends: "([^"]+)"', table) + re.findall(r'sends: \{ en: "([^"]+)"', table)
check("every run/fill row carries sends",
      len(sends_vals) == len([r for r in rows if r[3] in ("run", "fill")]))

def first_token(v):
    v = re.sub(r"\{id\}", " ", v)          # runtime placeholder
    v = re.sub(r"\u27e8[^\u27e9]*\u27e9", " ", v)  # ⟨argument⟩ fill spans
    return v.strip().split(" ")[0] if v.strip() else ""

HELP_TEXT = ""
m = re.search(r"_HELP = \(", chat)
if m:
    HELP_TEXT = chat[m.start():chat.index("_HELP_HUMAN", m.start())]
# chatlib's canonical command-word registry (_FASTPATH_SKIP) — 'help' is a
# routed command (chatlib: 'if low in ("help", "menu", ...)') whose name does
# not appear inside the _HELP prose itself; the registry is the honest source.
m2 = re.search(r"_FASTPATH_SKIP = \{([^}]*)\}", chat, re.S)
FASTPATH = set(re.findall(r'"([a-z-]+)"', m2.group(1))) if m2 else set()
tokens = sorted({first_token(v) for v in sends_vals})
bad = [t for t in tokens if t not in FILTER_WORDS and t not in HELP_TEXT and t not in FASTPATH]
check("sends tokens all in _HELP/_FASTPATH_SKIP or filter words", not bad)
if bad:
    print("      offending tokens: %s" % bad)
check("page rows exist for listing and search states",
      'when: { page: "listing"' in table and 'when: { page: "search"' in table)

# UX-13b wiring laws: ROLE hint + single filter point + anon fallback
ROLE_CMDS = ("my-listings", "earnings", "payouts", "set-payout", "my-bookings", "rate")
role_tokens = {first_token(v) for v in sends_vals}
missing = [t for t in ROLE_CMDS if t not in role_tokens]
unpinned = [t for t in ROLE_CMDS if t not in HELP_TEXT and t not in FASTPATH]
check("every role-gated sends command exists and is _HELP-pinned",
      not missing and not unpinned)
if missing or unpinned:
    print("      role command gaps: missing=%s unpinned=%s" % (missing, unpinned))
check("ROLE hint resolved from the dashboard projection (one place)",
      "sellerish:" in js and "buyerish:" in js and 'fetch("/api/dashboard"' in js)
check("fetch failure / pre-load falls back to anon-shaped ROLE",
      len(re.findall(r"ROLE = \{ anon: true, sellerish: false, buyerish: false, has_payout: false \}", js)) >= 2)
check("menuRowsFor filters through menuRoleVisible (single role point)",
      "function menuRoleVisible(" in js
      and re.search(r"function menuRowsFor\(page\) \{[\s\S]*?menuRoleVisible\(r\)", js) is not None)
check("anon sessions see no role rows",
      "if (ROLE.anon) return false;" in js)
check("set-payout hides while a payout address exists",
      re.search(r'r\.id !== "set-payout" \|\| !ROLE\.has_payout', js) is not None)

# (d) no menu command string duplicated outside the table
outside = js[:a] + js[b:]
dups = []
for v in set(sends_vals):
    if 'payload: () => "' + v + '"' in outside:
        dups.append("payload: " + v)
    if 'send("' + v + '")' in outside:
        dups.append("send: " + v)
check("no menu command duplicated outside the table", not dups)
if dups:
    print("      offenders: %s" % dups)
check("post button sources its command from the table",
      "MENU_ROWS.find((r) => r.id === \"list\")" in js)

# table is THE source: renderer consumes rows via the adapter
check("renderer consumes the table via menuRowData", "function menuRowData(" in js
      and "menuRowsFor(" in js and "menuRowData(r)" in js)

# page-aware wiring: menu rebuilds on open-state change (live, no reload)
check("menuSyncPageState called from open/close/render paths",
      js.count("menuSyncPageState();") >= 4 and "function menuSyncPageState(" in js)
check("menu triggers exempt from outside-click (listing rows reachable on touch)",
      '#hero-menu, #dock-menu, .menuback' in js)

# chat-first law: action rows exist and both surface a transcript line
check("action rows keep the chat as the ledger (addMsg line)",
      "menuRunAction(" in js and 'addMsg("agent"' in js[js.index("function menuRunAction("):][:900])

# asset-bump law: shells carry a fresh app.js tag; every emitter pair agrees
# (expected version derived from test_presence.py's parity constant — no
# hardcoded sentinel, the check survives future bumps)
idx, idx_de = rd("static/index.html"), rd("static/index-de.html")
m1 = re.search(r'app\.js\?v=([0-9a-z]+)"', idx)
m2 = re.search(r'app\.js\?v=([0-9a-z]+)"', idx_de)
mv = re.search(r'V = "v=([0-9a-z]+)"', rd("test_presence.py"))
check("app.js tag bumped in BOTH shells, identical, at parity version",
      m1 and m2 and mv and m1.group(1) == m2.group(1) == mv.group(1))

print("\n%d passed, %d failed" % (PASS, FAIL))
sys.exit(1 if FAIL else 0)
