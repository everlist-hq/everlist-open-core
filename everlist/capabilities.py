"""EverList capability skill - the single source of truth for what EverList
can and cannot do, served DETERMINISTICALLY (owner law 2026-09-29: the LLM
never states policy or invents features; it routes to these answers).

Structure:
  CAN      - real capabilities, each with the standard how-to line
  CANNOT   - honest standard answers (admit -> why -> nearest real alternative)
  SUMMARY  - compact catalog injected into the brain's system prompt
  unknown() - the honest fallback line for anything not in the catalog

Every entry must stay true to the actual command surface in chatlib.py;
new capability added later = one entry here (brain, chat, docs all read it).
"""

import os
import re
HUB_BRAND = os.environ.get("HUB_BRAND", "EverList")  # independence law 2026-11-21

# ---------------------------------------------------------------- CAN ----
# (id, trigger-keywords, standard answer)
CAN = [
    ("overview",
     ("what can you do", "what do you do", "what is everlist",
      "was kannst du", "was machst du", "wer bist du"),
     "I find things to book (events, classes, services - anything with a date "
     "where a human is needed) and I post your own listings. Just tell me what "
     "you're after ('jazz tonight', 'free yoga this weekend') - or say 'list' "
     "to post yours. Bookings pay through escrow: your money stays protected "
     "until the event has ended."),
    ("search",
     ("find", "search", "looking for", "events", "gigs", "jobs", "shows"),
     "Search is what I do best: tell me what you're after ('jazz tonight', "
     "'free yoga this weekend') and the board fills up. Say 'book 1' on any "
     "result."),
    ("categories",
     ("what categories", "categories", "kategorien"),
     "The events board runs these categories: meetup, concert, workshop, "
     "conference, market, sports, community, party, exhibition. Organizers "
     "pick the closest fit when listing ('other' exists too) - tell me what "
     "you feel like and I'll search across all of them."),
    ("promo_discount",
     ("discount code", "promo code", "promo", "rabatt", "discount",
      "gutschein"),
     "Yes - organizers set promo codes on their listings "
     "(edit <id> promo: CODE 20% 10 uses), and you redeem at booking: "
     "book <n> <name> promo CODE. The discount applies before payment, so "
     "fees and escrow follow the reduced price. Ask the organizer for "
     "their code."),
    ("transfer_booking",
     ("transfer my booking", "transfer booking", "give my booking",
      "change name on booking", "umbuchen", "transfers work",
      "transfer work", "how do transfers"),
     "Transfers work right in chat: 'transfer <booking-id> <their-name>' "
     "hands the booking to them - the old key stops working, a new one is "
     "shown once. Everything else (payment protection, refund window) stays "
     "the same. Find the id with 'my-bookings'."),
    ("book",
     ("book", "reserve", "signup spot"),
     "Booking works right in chat: pick one from the board ('book 2') or say "
     "'book <listing> <your-name>'. Paid ones settle through escrow - your "
     "money stays locked safely until the event has ended."),
    ("my_bookings",
     ("my bookings", "my booking", "bookings", "where did i book"),
     "'my-bookings' shows everything you've booked - ids, dates, escrow "
     "state."),
    ("list_create",
     ("list", "post", "sell", "offer", "organize", "host"),
     "Posting is a chat flow: say 'list' and we'll build it together (or "
     "'list <title>, price <n>, date <date>, location <city>'). Your listing "
     "is live in seconds; edit/delete/archive anytime."),
    ("list_manage",
     ("edit", "delete", "archive", "unarchive", "change price", "update"),
     "You manage your listings right here: 'edit <id> price: 5', 'delete "
     "<id>', 'archive <id>' (hides it, bookings stay valid), 'unarchive <id>'. "
     "'my-listings' shows what's yours."),
    ("account",
     ("account", "signup", "register", "login", "logout", "password"),
     "Accounts live in the chat: 'signup' creates one (no email forms), "
     "'login <code>' returns to it on any device, 'logout' ends the session. "
     "First bookings verify your email by code - just paste your address."),
    ("escrow",
     ("escrow", "protected", "safe", "scam", "trust"),
     "Protected payment is the point of EverList: your money sits in escrow "
     "until the event has ended - the organizer can't touch it before, and "
     "it auto-refunds if the event doesn't happen."),
    ("fees",
     ("fee", "fees", "cost", "price of everlist", "commission"),
     "Simple fee model: listing and searching are free; bookings carry a flat "
     "fee shown upfront - no surprises."),
    ("notify",
     ("notify", "notification", "email me", "newsletter"),
     "'notify on' emails you about activity on your listings and bookings; "
     "'notify off' stops it."),
    ("rate",
     ("rate", "review", "feedback"),
     "After an event you can rate it ('rate <booking>') - honest reviews keep "
     "the marketplace healthy."),
    ("payout",
     ("payout", "get paid", "money out", "withdraw"),
     "Organizers receive money to a coin key you set once: 'set-payout "
     "<key>'. Payouts then go straight to that key."),
    ("deals",
     ("private deal", "deal", "negotiate"),
     "Organizers can run private deals for special prices or groups - ask me "
     "about the private-deal flow and I'll walk you through it."),
    ("language",
     ("language", "german", "deutsch", "english", "sprache"),
     "'lang de' or 'lang en' - the chat and the site speak both."),
]

# ------------------------------------------------------------- CANNOT ----
# (id, trigger-keywords, standard honest answer: admit -> why -> alternative)
CANNOT = [
    ("pets",
     ("dog", "pets", "cat", "animals allowed", "haustier", "hund"),
     "That's each organizer's house rule, not a marketplace rule - it's "
     "usually in the listing description. If it isn't stated, the contact "
     "option on the listing page is the way to ask."),
    ("refund_self",
     ("refund me", "get my money back", "r\u00fcckerstattung", "money back"),
     "Refunds follow the escrow: if the event doesn't happen, protected "
     "bookings auto-refund. If you cancel yourself, the organizer's policy "
     "applies - your booking shows it: 'booking <id>'."),
    ("reschedule",
     ("reschedule", "move my booking", "different date", "verschieben"),
     "I can't move a booking yet - but rebooking is instant: 'book <n>' for "
     "the other date."),
    ("direct_payment",
     ("pay directly", "pay cash", "paypal", "cash to organizer", "bar zahlen"),
     "No - payment always runs through escrow; that's what makes the "
     "protection work. Direct deals void your protection."),
    ("resale",
     ("sell my tickets", "resell", "weiterverkaufen", "tickets verkaufen"),
     "Resale isn't built yet. You can edit or delete your own listing and "
     "post a fresh one ('edit <id> ...')."),
]

UNKNOWN_LINE = (
    f"That's not something {HUB_BRAND} does (yet) - here's what I can do: "
    "search and book listings, post and manage your own, accounts, escrow "
    "payments, notifications and more ('help' for the full list)."
)


def summary() -> str:
    """Compact capability summary for the brain's system prompt (routing)."""
    can = ", ".join(c[0] for c in CAN)
    cannot = ", ".join(c[0] for c in CANNOT)
    return (
        "CAPABILITY CATALOG (ground truth - never claim anything beyond it):\n"
        "CAN: " + can + ".\n"
        "CANNOT (answer honestly, offer the alternative if the user asks): "
        + cannot + "."
    )


def answer_for(text: str):
    """Deterministic lookup: returns the standard answer for a capability
    question, or None. CAN entries win only for meta-style questions (the
    chat tiers handle searches/bookings before this ever runs)."""
    low = (text or "").lower()
    best = None
    best_len = 0

    def _hit(k):
        # R16 owner log 2026-11-27: word boundaries, never substrings ('cat'
        # matched inside "what categories are there?" -> pets answer). A
        # trailing plural/inflection still hits ('bookings' -> 'booking').
        return bool(re.search(r"(?<![a-zäöüß])" + re.escape(k)
                             + r"(?:s|es)?(?![a-zäöüß])", low))

    for _cid, kws, ans in CANNOT:
        for k in kws:
            if _hit(k) and len(k) > best_len:
                best, best_len = ans, len(k)
    if best:
        return best
    for _cid, kws, ans in CAN:
        for k in kws:
            if _hit(k) and len(k) > best_len:
                best, best_len = ans, len(k)
    return best
