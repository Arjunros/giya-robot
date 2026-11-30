"""
ai_sync.py - the robot fetches its own AI-plan recharges from Hutark's server.

Customers pay on https://api.hutark.com/recharge (from any phone or computer,
anywhere) or in the app. Either way the server issues a signed recharge code
for this robot_id. This module asks the server for those codes and applies
them, so nobody has to carry the code to the robot:

    POST /ai-plan/checkin {robot_id, plan, version}
                                          codes paid for but not applied yet;
                                          also reports this robot's plan usage
                                          (credit, used, answers, days left) and
                                          software version for Hutark's admin
                                          dashboard. Older servers: GET
                                          /ai-plan/pending?robot_id=<id>.
    POST /ai-plan/applied {recharge_id}   done (the payment page then shows
                                          "robot recharged")

The server is NOT trusted for the code itself: every code still goes through
ai_credit.apply_code(), which checks Hutark's signature, the robot_id, the age
and that it was never used. A code that fails is never applied.

How often: every 60 s while there is no usable plan (or it is running low -
that is when someone is paying), every 5 min otherwise, with jitter. Network
errors back off up to 15 min. One small HTTPS request. Sent: the robot_id,
its plan numbers (no questions, answers or audio - only counts and rupees),
the software version and, after applying, the recharge_id.

Set HUTARK_AI_SERVER to point at another server (testing).
"""
import base64
import json
import os
import random
import subprocess
import threading
import time
import urllib.error
import urllib.parse
import urllib.request

SERVER = os.environ.get("HUTARK_AI_SERVER", "https://api.hutark.com").rstrip("/")
FIRST_DELAY_S = 20            # let Wi-Fi come up after boot
INTERVAL_NEEDS_PLAN_S = 60
INTERVAL_ACTIVE_S = 300
BACKOFF_MIN_S = 30
BACKOFF_MAX_S = 900
TIMEOUT_S = 10

# Robot-side problems that can be fixed (clock, key file, identity): keep the
# code and try again later. Anything else means the code can never work here.
RETRY_LATER = {"robot_clock_wrong", "robot_not_configured_no_public_key",
               "robot_has_no_identity"}

_sync_lock = threading.Lock()     # one check at a time (background + /ai_plan/sync)
_rejected = set()                 # recharge_ids this robot refused for good
_started = False
_wake = threading.Event()
_last_error = None
_version = None
_checkin_supported = True         # False after an older server answered 404


# Written by the OTA updater: robot-ota on Giya, lisa-ota on Lisa.
OTA_NOTES = ("/var/lib/robot-ota/announce.json", "/var/lib/lisa-ota/announce.json")


def software_version():
    """The release this robot runs (OTA checks out tags like v1.0.7)."""
    global _version
    if _version is None:
        _version = _git_version() or _ota_version() or "unknown"
    return _version


def _git_version():
    # The service runs as root but the code folder belongs to the robot's
    # user, and git refuses to read a folder owned by someone else
    # ("dubious ownership") unless it is marked safe - for this command only.
    repo = os.path.dirname(os.path.abspath(__file__))
    try:
        r = subprocess.run(["git", "-c", f"safe.directory={repo}", "describe",
                            "--tags", "--always", "--dirty"],
                           cwd=repo, capture_output=True, text=True, timeout=5)
        return r.stdout.strip()[:40] if r.returncode == 0 else None
    except Exception:
        return None


def _ota_version():
    """The version the OTA updater last installed (fallback)."""
    for path in OTA_NOTES:
        try:
            with open(path) as f:
                note = json.load(f)
            v = note.get("version") if note.get("result") == "updated" else None
            return str(v)[:40] if v else None
        except (OSError, ValueError, AttributeError):
            continue
    return None


def _log(msg):
    print(f"[AI SYNC] {msg}")


def _request(method, path, body=None):
    data = json.dumps(body).encode() if body is not None else None
    req = urllib.request.Request(
        SERVER + path, data=data, method=method,
        headers={"Content-Type": "application/json", "User-Agent": "hutark-robot/1"})
    with urllib.request.urlopen(req, timeout=TIMEOUT_S) as r:
        raw = r.read()
    return json.loads(raw) if raw else None


def recharge_id_of(code):
    """recharge_id inside a code (no signature check - use only after
    ai_credit.apply_code accepted the code)."""
    try:
        body = code.strip().split(".")[1]
        return str(json.loads(base64.urlsafe_b64decode(body + "=" * (-len(body) % 4)))
                   ["recharge_id"])
    except Exception:
        return None


def _report_applied(recharge_id):
    if recharge_id:
        _request("POST", "/ai-plan/applied", {"recharge_id": recharge_id})


def report_applied_async(code):
    """For a code applied by hand / by the app: tell the server, best effort.
    If it fails, the next background check reports it (code_already_used)."""
    rid = recharge_id_of(code)

    def run():
        try:
            _report_applied(rid)
        except Exception as e:
            _log(f"could not report {rid} as applied: {e}")
    threading.Thread(target=run, name="ai-sync-report", daemon=True).start()


def sync_once(on_recharged=None):
    """One check. Returns {"applied": n, "pending": n}. Raises on network or
    server errors (urllib.error.URLError / HTTPError, ValueError)."""
    import ai_credit
    with _sync_lock:
        plan = ai_credit.status()
        robot_id = plan.get("robot_id")
        if not robot_id:
            raise RuntimeError("no robot identity (robot_identity.json)")
        pending = _fetch_pending(robot_id, plan)
        if not isinstance(pending, list):
            raise ValueError("unexpected answer from the server")
        items = [p for p in pending if isinstance(p, dict)
                 and isinstance(p.get("code"), str)
                 and isinstance(p.get("recharge_id"), str)
                 and p["recharge_id"] not in _rejected]
        items.sort(key=lambda p: p.get("created") or 0)
        applied = 0
        for item in items:
            rid = item["recharge_id"]
            ok, message, _ = ai_credit.apply_code(item["code"])
            if ok or message == "code_already_used":
                if ok:
                    applied += 1
                    _log(f"recharge {rid} applied")
                    if on_recharged:
                        try:
                            on_recharged()
                        except Exception as e:
                            _log(f"announce failed: {e}")
                # A failure here is fine: next time the code comes back,
                # answers code_already_used, and is reported again.
                _report_applied(rid)
            elif message in RETRY_LATER:
                _log(f"recharge {rid} waiting: {message}")
            else:
                _rejected.add(rid)
                _log(f"recharge {rid} REJECTED by the robot: {message} "
                     f"- contact Hutark support")
        return {"applied": applied, "pending": len(items)}


def _fetch_pending(robot_id, plan):
    """Check in (report usage + get pending codes); fall back to the plain
    /pending request on a server that does not know /checkin yet."""
    global _checkin_supported
    if _checkin_supported:
        try:
            return _request("POST", "/ai-plan/checkin",
                            {"robot_id": robot_id, "plan": plan,
                             "version": software_version()})
        except urllib.error.HTTPError as e:
            if e.code not in (404, 405):
                raise
            _checkin_supported = False
            _log("server has no /ai-plan/checkin - using /ai-plan/pending")
    return _request("GET", "/ai-plan/pending?robot_id="
                    + urllib.parse.quote(robot_id, safe=""))


def sync_now(on_recharged=None):
    """For /ai_plan/sync: never raises."""
    try:
        r = sync_once(on_recharged)
        return dict(r, ok=True)
    except Exception as e:
        return {"ok": False, "error": _describe(e), "applied": 0}


def _describe(e):
    if isinstance(e, urllib.error.HTTPError):
        return f"server answered HTTP {e.code}"
    if isinstance(e, urllib.error.URLError):
        return f"cannot reach {SERVER} ({e.reason})"
    return str(e) or type(e).__name__


def next_interval():
    try:
        import ai_credit
        st = ai_credit.status()
        if st["active"] and not st["low"]:
            return INTERVAL_ACTIVE_S
    except Exception:
        pass
    return INTERVAL_NEEDS_PLAN_S


def _loop(on_recharged):
    global _last_error
    _wake.wait(FIRST_DELAY_S)
    backoff = 0
    while True:
        _wake.clear()
        try:
            sync_once(on_recharged)
            if _last_error:
                _log("server reachable again")
            _last_error, backoff = None, 0
            delay = next_interval()
        except urllib.error.HTTPError as e:
            if e.code == 429:
                try:
                    delay = max(30, int(e.headers.get("Retry-After") or 60))
                except ValueError:
                    delay = 60
            else:
                backoff = min(BACKOFF_MAX_S, max(BACKOFF_MIN_S, backoff * 2))
                delay = backoff
            err = _describe(e)
            if err != _last_error:
                _log(f"check failed: {err} - retrying in {delay}s")
            _last_error = err
        except Exception as e:
            backoff = min(BACKOFF_MAX_S, max(BACKOFF_MIN_S, backoff * 2))
            delay = backoff
            err = _describe(e)
            if err != _last_error:             # don't flood the log while offline
                _log(f"check failed: {err} - retrying in {delay}s")
            _last_error = err
        _wake.wait(delay * random.uniform(0.8, 1.2))


def poke():
    """Check soon (e.g. the robot just got internet)."""
    _wake.set()


def start(on_recharged=None):
    """Start the background checker once. Safe to call twice."""
    global _started
    if _started:
        return
    _started = True
    threading.Thread(target=_loop, args=(on_recharged,), name="ai-sync",
                     daemon=True).start()
    _log(f"checking {SERVER} for paid recharges")
