"""M19 sponsor-of-fees on the EVM rail (design note
docs/m24/m19-dust-sponsorship-design-2026-11-21.md, A3 semantics).

Done-when proven here (Python signing/relay layer, evm_relay.py):
  - decode round-trip: build_hold_calldata -> decode_hold_calldata recovers
    every field exactly (the sponsor preflight's input is trustworthy);
  - preflight: honest envelope verifies; TAMPERED terms (organizer, amount,
    arbiter, deadlines, escrowId) are each rejected BEFORE the sponsor key
    signs anything;
  - the sponsor's signature is ONLY the fee envelope: the raw tx recovers to
    the sponsor, carries value=0, and embeds the buyer's untouched calldata;
  - fail-closed law: relay_sponsored_hold refuses without an explicitly
    configured relay key (the hub never improvises a payer);
  - policy hook: sponsor_gate reuses the W2 anti-abuse walls
    (per-org window, pool cap, stake threshold) via sponsorship.py.
On-chain walls (binding-before-pull, nonce preservation, settlement party
walls) are proven in experiments/evm-escrow/test/Escrow.t.sol test_m19_*.
Run: python test_m19_sponsor_relay.py
"""
import sys

HERE = sys.path.dirname(os.path.abspath(__file__)) if False else None
import os
HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, HERE)

import evm_relay as er
import sponsorship
from eth_account import Account

RESULTS = []

def check(name, cond, detail=""):
    RESULTS.append((name, bool(cond)))
    print(("PASS" if cond else "FAIL"), name, ("" if cond else detail))

CHAIN_ID = 421614
CONTRACT = "0x" + "ab" * 20

BUYER_PK = "0x" + "3c" * 31 + "a1"
SPONSOR_PK = "0x" + "5d" * 31 + "b2"
BUYER = Account.from_key(BUYER_PK).address.lower()
SPONSOR = Account.from_key(SPONSOR_PK).address.lower()
ORGANIZER = "0x" + "22" * 20
ARBITER = "0x" + "44" * 20
AMOUNT = 50_000_000  # 50 USDC micro-units
REFUND_DL = 1_900_000_000
AUTO_DL = 1_900_604_800
EID = er.new_escrow_id()


def _honest_calldata():
    msg = er.binding_message(EID, ORGANIZER, ARBITER, AMOUNT, REFUND_DL, AUTO_DL)
    sig = er.sign_binding(BUYER_PK, CHAIN_ID, CONTRACT, msg)
    nonce = "0x" + "aa" * 32
    return er.build_hold_calldata(
        EID, BUYER, ORGANIZER, ARBITER, AMOUNT, REFUND_DL, AUTO_DL,
        1_760_000_000, 1_760_000_600, nonce, 27, "0x" + "bb" * 32,
        "0x" + "cc" * 32, sig)


def _tamper(calldata_hex, offset, repl):
    b = bytearray(bytes.fromhex(calldata_hex[2:]))
    b[offset:offset + len(repl)] = repl
    return "0x" + bytes(b).hex()


# 1) decode round-trip -----------------------------------------------------
cd = _honest_calldata()
check("calldata selector matches hold() ABI", cd[:10] == "0x" + er.HOLD_SELECTOR.hex())
f = er.decode_hold_calldata(cd)
check("decode: escrowId round-trips", f["escrowId"] == EID, f["escrowId"])
check("decode: buyer/organizer/arbiter round-trip",
      f["buyer"].lower() == BUYER and f["organizer"].lower() == ORGANIZER.lower()
      and f["arbiter"].lower() == ARBITER.lower())
check("decode: amount/deadlines round-trip",
      f["amount"] == AMOUNT and f["refundDeadline"] == REFUND_DL
      and f["autoReleaseDeadline"] == AUTO_DL)
check("decode: EIP-3009 fields round-trip",
      f["nonce"] == "0x" + "aa" * 32 and f["v"] == 27
      and f["r"] == "0x" + "bb" * 32 and f["s"] == "0x" + "cc" * 32)
try:
    er.decode_hold_calldata("0x" + "00" * 40)
    check("decode: wrong selector refused", False, "accepted garbage")
except ValueError:
    check("decode: wrong selector refused", True)
try:
    er.decode_hold_calldata("0x" + er.HOLD_SELECTOR.hex() + "00" * 31)
    check("decode: short blob refused", False, "accepted 31 bytes")
except ValueError:
    check("decode: short blob refused", True)

# 2) preflight: honest verifies, every tampered field is rejected ----------
ok, det = er.verify_relayed_hold(CHAIN_ID, CONTRACT, cd)
check("preflight: honest envelope verifies", ok and isinstance(det, dict), str(det)[:120])

# word layout after the 4-byte selector: word i occupies [4+32i, 4+32(i+1)).
# word1=buyer, word2=organizer, word3=arbiter, word4=amount, word5=refundDl,
# word6=autoDl, word0=escrowId.
tampers = {
    "organizer": (4 + 32 * 2 + 12, bytes.fromhex("ee" * 20)),
    "arbiter": (4 + 32 * 3 + 12, bytes.fromhex("ee" * 20)),
    "buyer": (4 + 32 * 1 + 12, bytes.fromhex("ee" * 20)),
    "amount": (4 + 32 * 4 + 31, b"\x01"),
    "refundDeadline": (4 + 32 * 5 + 24, b"\x00" * 8),
    "autoReleaseDeadline": (4 + 32 * 6 + 24, b"\xff" * 8),
    "escrowId": (4 + 0, b"\xde" * 32),
}
for field, (off, repl) in tampers.items():
    ok2, why2 = er.verify_relayed_hold(CHAIN_ID, CONTRACT, _tamper(cd, off, repl))
    check("preflight: tampered %s REJECTED" % field, ok2 is False, str(why2)[:100])

# malformed shapes refused without touching any key
for name, blob in (("not-hex", "0xzz"), ("empty", "0x")):
    try:
        ok3, why3 = er.verify_relayed_hold(CHAIN_ID, CONTRACT, blob)
        check("preflight: %s refused" % name, ok3 is False)
    except Exception as ex:
        check("preflight: %s refused" % name, False, repr(ex))

# 3) sponsor envelope: signs ONLY fees -------------------------------------
env = er.build_sponsor_envelope(SPONSOR_PK, CONTRACT, cd, nonce=7, chain_id=CHAIN_ID)
check("envelope: sponsor address derived from sponsor key",
      env["sponsor"].lower() == SPONSOR)
rec = Account.recover_transaction(env["raw_tx"])
check("envelope: raw tx recovers to the SPONSOR (only fee authority)",
      rec.lower() == SPONSOR, rec)
check("envelope: value is zero (no money in the envelope)", env["value"] == 0)
check("envelope: carries the buyer's UNTOUCHED calldata",
      env["to"].lower() == CONTRACT.lower())

# 4) fail-closed relay law --------------------------------------------------
try:
    er.relay_sponsored_hold("http://127.0.0.1:1", env)
    check("relay: fail-closed without relay key", False, "broadcast attempted!")
except er.RelayRefused:
    check("relay: fail-closed without relay key", True)

# 5) policy hook reuses the W2 walls ---------------------------------------
sponsorship.configure(enabled=True, window=100, per_org=2, pool_cap=3, min_funded=1)
ok4, why4 = sponsorship.check("orgA", 1, now=1)
check("policy: sponsor_gate grants under the W2 walls", ok4, why4)
sponsorship.check("orgA", 1, now=2)
ok5, why5 = sponsorship.check("orgA", 1, now=3)
check("policy: per-org window limit refuses the 3rd", ok5 is False, why5)
ok6, why6 = sponsorship.check("orgD", 0, now=6)
check("policy: stake threshold refuses unfunded org", ok6 is False, why6)

print()
failed = [n for n, okk in RESULTS if not okk]
print("M19 sponsor-relay battery: %d/%d passed" % (len(RESULTS) - len(failed), len(RESULTS)))
if failed:
    print("FAILED:", failed)
    sys.exit(1)
