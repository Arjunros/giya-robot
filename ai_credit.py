"""
ai_credit.py - monthly ChatGPT credit for the robot (Hutark AI plan).

How it works
  * The customer pays on Hutark's payment page (https://api.hutark.com/recharge)
    or in the app. Hutark's server confirms the payment and issues a RECHARGE
    CODE signed with Hutark's private key. The robot fetches it by itself
    (ai_sync.py); the app can also pass it in (POST /ai_plan/recharge).
  * The robot checks the signature with Hutark's PUBLIC key
    (hutark_ai_pubkey.txt). Nobody without Hutark's private key can make a
    valid code, and every code names one robot_id and can be used once.
  * A recharge gives credit_inr rupees for `days` days (30), starting now.
    If the current plan is still running, its unused credit is added on top
    (the robot fetches codes by itself, so two payments close together must
    not cancel each other out).
  * Every ChatGPT answer is charged at its real OpenAI cost (tokens x price,
    converted to rupees). The prices and the USD->INR rate come INSIDE the
    signed code, so Hutark sets them centrally and they cannot be edited on
    the robot.
  * ChatGPT stops when the credit is used up or the 30 days are over.
    Saved Q&A answers, commands and movement are not affected.

State: ai_credit.json next to this file (atomic writes, survives power cuts).
"""
import base64
import json
import os
import secrets
import threading
import time

BASE_DIR = os.path.dirname(os.path.abspath(__file__))
STATE_FILE = os.path.join(BASE_DIR, "ai_credit.json")
PUBKEY_FILE = os.path.join(BASE_DIR, "hutark_ai_pubkey.txt")

CODE_PREFIX = "HTK1."
CODE_MAX_AGE_DAYS = 7          # a code must be used within 7 days of issue
LOW_CREDIT_FRACTION = 0.10     # "low" below 10 % of the recharge ...
LOW_DAYS = 3                   # ... or with 3 days or less left
KEEP_RECHARGE_IDS = 200

# USD per 1M tokens: [input, cached input, output]. Used only until the first
# recharge brings Hutark's own table. Source: OpenAI model page, Nov 2026.
DEFAULT_PRICES = {
    "gpt-5.4-nano": [0.20, 0.02, 1.25],
    "default":      [1.25, 0.125, 10.00],   # unknown model: charge safely high
}
DEFAULT_INR_PER_USD = 90.0

_lock = threading.RLock()     # re-entrant: apply_code() calls status()


# ── storage ────────────────────────────────────────────────────────────
def _empty():
    return {"credit_inr": 0.0, "used_inr": 0.0, "valid_from": 0, "valid_until": 0,
            "recharge_id": None, "recharge_ids": [], "prices": DEFAULT_PRICES,
            "inr_per_usd": DEFAULT_INR_PER_USD, "last_time": 0, "answers": 0}


def _load():
    try:
        with open(STATE_FILE) as f:
            s = json.load(f)
        if isinstance(s, dict):
            base = _empty()
            base.update(s)
            return base
    except (OSError, ValueError):
        pass
    return _empty()


def _save(s):
    s.pop("_dirty", None)
    tmp = STATE_FILE + ".tmp"
    with open(tmp, "w") as f:
        json.dump(s, f, indent=1)
        f.flush()
        os.fsync(f.fileno())
    os.replace(tmp, STATE_FILE)


def _now(s):
    """Wall clock, but never earlier than the latest time already seen, so
    setting the clock back cannot stretch a plan."""
    t = time.time()
    last = s.get("last_time", 0)
    if t > last:
        if t - last > 3600:
            s["_dirty"] = True          # status() saves it, at most hourly
        s["last_time"] = t
    return max(t, s.get("last_time", 0))


# ── signature check (Ed25519) ──────────────────────────────────────────
def _b64d(x):
    return base64.urlsafe_b64decode(x + "=" * (-len(x) % 4))


def _pubkey():
    try:
        with open(PUBKEY_FILE) as f:
            k = bytes.fromhex(f.read().strip())
        return k if len(k) == 32 else None
    except (OSError, ValueError):
        return None


def _verify(pub, msg, sig):
    try:
        from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PublicKey
        from cryptography.exceptions import InvalidSignature
        try:
            Ed25519PublicKey.from_public_bytes(pub).verify(sig, msg)
            return True
        except InvalidSignature:
            return False
    except ImportError:
        return _ed25519_verify_pure(pub, msg, sig)


# Pure-Python Ed25519 verify (RFC 8032), used only if the `cryptography`
# package is not installed. Slow (~50 ms) but correct; codes are rare.
def _ed25519_verify_pure(pub, msg, sig):
    import hashlib
    if len(sig) != 64 or len(pub) != 32:
        return False
    p = 2 ** 255 - 19
    q = 2 ** 252 + 27742317777372353535851937790883648493
    d = -121665 * pow(121666, p - 2, p) % p
    I = pow(2, (p - 1) // 4, p)

    def inv(x): return pow(x, p - 2, p)

    def add(P, Q):
        x1, y1, z1, t1 = P; x2, y2, z2, t2 = Q
        A = (y1 - x1) * (y2 - x2) % p; B = (y1 + x1) * (y2 + x2) % p
        C = 2 * t1 * t2 * d % p; D = 2 * z1 * z2 % p
        E, F, G, H = B - A, D - C, D + C, B + A
        return (E * F % p, G * H % p, F * G % p, E * H % p)

    def mul(s, P):
        Q = (0, 1, 1, 0)
        while s:
            if s & 1: Q = add(Q, P)
            P = add(P, P); s >>= 1
        return Q

    def eq(P, Q):
        return ((P[0] * Q[2] - Q[0] * P[2]) % p == 0 and
                (P[1] * Q[2] - Q[1] * P[2]) % p == 0)

    def decompress(b):
        y = int.from_bytes(b, "little"); sign = y >> 255; y &= (1 << 255) - 1
        if y >= p: return None
        x2 = (y * y - 1) * inv(d * y * y + 1) % p
        x = pow(x2, (p + 3) // 8, p)
        if (x * x - x2) % p: x = x * I % p
        if (x * x - x2) % p: return None
        if x == 0 and sign: return None
        if (x & 1) != sign: x = p - x
        return (x, y, 1, x * y % p)

    gy = 4 * inv(5) % p
    G = decompress(gy.to_bytes(32, "little"))
    A = decompress(pub); R = decompress(sig[:32])
    if A is None or R is None: return False
    s = int.from_bytes(sig[32:], "little")
    if s >= q: return False
    h = int.from_bytes(hashlib.sha512(sig[:32] + pub + msg).digest(), "little") % q
    return eq(mul(s, G), add(R, mul(h, A)))


def _robot_id():
    try:
        from identity import load_identity
        return (load_identity() or {}).get("robot_id")
    except Exception:
        return None


# ── public API ─────────────────────────────────────────────────────────
def status():
    """Plan state for the app and /status."""
    with _lock:
        s = _load()
        now = _now(s)
        credit, used = float(s["credit_inr"]), float(s["used_inr"])
        remaining = max(0.0, credit - used)
        days_left = max(0.0, (s["valid_until"] - now) / 86400.0)
        expired = s["valid_until"] <= now
        active = (not expired) and remaining > 0
        if s.get("_dirty"):
            try:
                _save(s)
            except OSError:
                pass
        if not s["recharge_id"]:
            reason = "no_plan"
        elif expired:
            reason = "expired"
        elif remaining <= 0:
            reason = "credit_used_up"
        else:
            reason = "ok"
        return {
            "active": active,
            "reason": reason,
            "credit_inr": round(credit, 2),
            "used_inr": round(used, 2),
            "remaining_inr": round(remaining, 2),
            "remaining_pct": round(100.0 * remaining / credit, 1) if credit else 0.0,
            "valid_until": int(s["valid_until"]),
            "days_left": round(days_left, 1),
            "low": active and (remaining < credit * LOW_CREDIT_FRACTION
                               or days_left <= LOW_DAYS),
            "answers": int(s.get("answers", 0)),
            "recharge_id": s.get("recharge_id"),       # the plan running now
            "robot_id": _robot_id(),
        }


def can_use():
    st = status()
    return st["active"], st["reason"]


def blocked_message(reason, language="en"):
    if language == "ta":
        return ("என் AI திட்டம் முடிந்துவிட்டது. ஹுடார்க் இணையதளத்தில் அல்லது ஆப்பில் ரீசார்ஜ் செய்யவும்."
                if reason != "no_plan" else
                "AI பதில்களுக்கு ஹுடார்க் இணையதளத்தில் அல்லது ஆப்பில் ரீசார்ஜ் செய்யவும்.")
    where = "Please recharge on the Hutark website or in the app."
    if reason == "credit_used_up":
        return "My AI credit for this month is used up. " + where
    if reason == "expired":
        return "My AI plan has expired. " + where
    return "My AI plan is not active. " + where


def charge(model, usage):
    """Charge one ChatGPT answer. usage = response.usage from OpenAI.
    Returns the cost in rupees."""
    def g(obj, name, default=0):
        v = getattr(obj, name, None) if not isinstance(obj, dict) else obj.get(name)
        return default if v is None else v

    prompt = int(g(usage, "prompt_tokens"))
    completion = int(g(usage, "completion_tokens"))     # includes reasoning
    details = g(usage, "prompt_tokens_details", None)
    cached = int(g(details, "cached_tokens")) if details is not None else 0
    cached = min(cached, prompt)

    with _lock:
        s = _load()
        prices = s.get("prices") or DEFAULT_PRICES
        pin, pcached, pout = (prices.get(model) or prices.get("default")
                              or DEFAULT_PRICES["default"])
        usd = ((prompt - cached) * pin + cached * pcached + completion * pout) / 1e6
        inr = usd * float(s.get("inr_per_usd") or DEFAULT_INR_PER_USD)
        s["used_inr"] = float(s["used_inr"]) + inr
        s["answers"] = int(s.get("answers", 0)) + 1
        _now(s)
        _save(s)
    print(f"[AI PLAN] {model}: {prompt}+{completion} tokens = Rs {inr:.4f} "
          f"(used Rs {s['used_inr']:.2f} of {s['credit_inr']:.2f})")
    return inr


def apply_code(code):
    """Check a recharge code and start the new plan.
    Returns (ok, message, status())."""
    code = (code or "").strip()
    if not code.startswith(CODE_PREFIX) or code.count(".") != 2:
        return False, "invalid_code", status()
    _, body, sig = code.split(".")
    pub = _pubkey()
    if pub is None:
        return False, "robot_not_configured_no_public_key", status()
    try:
        ok = _verify(pub, (CODE_PREFIX + body).encode(), _b64d(sig))
        payload = json.loads(_b64d(body))
    except Exception:
        return False, "invalid_code", status()
    if not ok:
        return False, "invalid_signature", status()

    rid = _robot_id()
    if not rid:
        return False, "robot_has_no_identity", status()
    if payload.get("robot_id") != rid:
        return False, "code_is_for_another_robot", status()
    try:
        recharge_id = str(payload["recharge_id"])
        credit = float(payload["credit_inr"])
        days = float(payload.get("days", 30))
        issued = float(payload["issued_at"])
    except (KeyError, TypeError, ValueError):
        return False, "invalid_code", status()
    if credit <= 0 or not 0 < days <= 366:
        return False, "invalid_code", status()

    with _lock:
        s = _load()
        if recharge_id in s["recharge_ids"]:
            return False, "code_already_used", status()
        # Age is checked against the real clock. The signed issued_at is a
        # trusted time: it also resets "latest time seen", so a clock that
        # once jumped far ahead can't make every new code look too old.
        real = time.time()
        if issued > real + 86400:
            return False, "robot_clock_wrong", status()
        if real - issued > CODE_MAX_AGE_DAYS * 86400:
            return False, "code_too_old", status()
        now = max(real, issued)
        s["last_time"] = now

        carry = 0.0
        if s["recharge_id"] and s["valid_until"] > now:      # plan still running
            carry = max(0.0, float(s["credit_inr"]) - float(s["used_inr"]))
        s.update({
            "credit_inr": round(credit + carry, 4),
            "used_inr": 0.0,
            "valid_from": now,
            "valid_until": now + days * 86400,
            "recharge_id": recharge_id,
            "answers": 0,
        })
        s["recharge_ids"] = (s["recharge_ids"] + [recharge_id])[-KEEP_RECHARGE_IDS:]
        if isinstance(payload.get("prices"), dict):
            s["prices"] = payload["prices"]
        if payload.get("inr_per_usd"):
            s["inr_per_usd"] = float(payload["inr_per_usd"])
        _save(s)
    print(f"[AI PLAN] recharged {recharge_id}: Rs {credit:.2f} for {days:g} days"
          + (f" (+ Rs {carry:.2f} unused credit carried over)" if carry else ""))
    return True, "recharged", status()


if __name__ == "__main__":
    import sys
    if len(sys.argv) > 2 and sys.argv[1] == "recharge":
        print(apply_code(sys.argv[2]))
    else:
        print(json.dumps(status(), indent=1))
