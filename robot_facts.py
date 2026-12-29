"""
robot_facts.py - questions Giya answers herself, at once, from her own data
(v1.4.0). No ChatGPT, no internet, no waiting - and always the real value:

  "what's your version" / "which version are you"      -> the installed release
  "what's your battery" / "battery percentage"         -> from the ESP32
  "what's your temperature" / "are you hot"            -> from the ESP32
  "what time is it" / "what's the time"                -> the Pi's clock
  "what's the date" / "what day is it today"           -> the Pi's clock
  "what's your name" / "who are you"                   -> the name from the app
  "how much AI credit is left" / "when does my plan end" -> the AI plan (v1.4.4)
  "what's your IP address" / "which WiFi are you on"   -> the network (v1.4.4)
  "how long have you been on"                          -> uptime (v1.4.4)
  "what can you do"                                    -> her features (v1.4.4)

answer(question) returns the sentence to say, or None (= not one of these;
the saved Q&A and ChatGPT answer it as before).
"""
import datetime
import os
import re
import subprocess
import time

BASE_DIR = os.path.dirname(os.path.abspath(__file__))

_VERSION = re.compile(r"\b(version|software|firmware|update(?:d)?)\b")
_BATTERY = re.compile(r"\b(battery|batteries|charge|charging|power level)\b")
_TEMP = re.compile(r"\b(temperature|temp|how hot|are you hot|too hot)\b")
_TIME = re.compile(r"\b(what(?:'s| is)? (?:the )?time|time is it|current time|tell me the time)\b")
_DATE = re.compile(r"\b(date|what day|which day|today's day|day is it|day today)\b")
_NAME = re.compile(r"\b(your name|who are you|what are you called|introduce yourself)\b")
_CREDIT = re.compile(r"\b(credit|credits|balance|recharge|subscription|ai plan|my plan|the plan|your plan|plan end|plan expire|plan valid)\b")
_IP = re.compile(r"\b(ip|ip address|i p address|address)\b")
_WIFI = re.compile(r"\b(wifi|wi fi|wireless|network|internet connection|connected to)\b")
_UPTIME = re.compile(r"\b(how long have you been (?:on|running|awake|working)|uptime|since when are you on|when did you (?:start|turn on|switch on))\b")
_ABILITIES = re.compile(r"\b(what can you do|what do you do|your features|what are your features|how can you help|what all can you do|your abilities)\b")
_ASK = re.compile(r"\b(what|whats|what's|which|how|when|tell|say|is|are|do|does|will|much|many|current|check|level|percent|percentage)\b")


def _norm(q):
    q = (q or "").lower().replace("’", "'")
    q = re.sub(r"[^a-z0-9' ]+", " ", q)
    return " ".join(q.split())


def robot_name():
    try:
        from settings import load_settings
        return str(load_settings().get("robot_name", "")).strip()[:30] or "Giya"
    except Exception:
        return "Giya"


def version():
    """'1.4.0' from the release tag this code is on, or None."""
    try:
        r = subprocess.run(["git", "-C", BASE_DIR, "describe", "--tags", "--abbrev=0"],
                           capture_output=True, text=True, timeout=3)
        tag = r.stdout.strip()
        if r.returncode == 0 and tag:
            return tag[1:] if tag.startswith("v") else tag
    except Exception:
        pass
    return None


def _spell_version(v):
    # "1.4.0" -> "1 point 4 point 0" so Piper does not read "one point four zero"
    return " point ".join(v.split("."))


def _power():
    try:
        import server
        return server.power_fields()
    except Exception:
        return {}


_SELF = re.compile(r"\b(your|you|yours|robot)\b")


def _about_me(q):
    """'your battery' / 'battery percentage' - not 'temperature in Chennai'."""
    return bool(_SELF.search(q)) or len(q.split()) <= 3


def answer(question):
    q = _norm(question)
    if not q or not _ASK.search(q) and len(q.split()) > 3:
        return None
    name = robot_name()

    if _BATTERY.search(q) and _about_me(q):
        p = _power()
        if p.get("battery_known"):
            low = " That is low, please charge me soon." if p.get("battery_low") else ""
            return f"My battery is at {int(p['battery'])} percent.{low}"
        return "I cannot read my battery level right now."

    if _TEMP.search(q) and _about_me(q):
        p = _power()
        if p.get("temperature_known"):
            t = round(float(p["temperature"]))
            hot = " That is too hot, please let me cool down." if p.get("temp_alert") else ""
            return f"My temperature is {t} degrees Celsius.{hot}"
        return "I cannot read my temperature right now."

    if _VERSION.search(q) and _about_me(q):
        v = version()
        if v:
            return f"I am running version {_spell_version(v)}."
        return "I cannot read my version right now."

    if (_CREDIT.search(q) and (_about_me(q) or re.search(r"\b(my|our) plan\b", q))
            or re.search(r"\b(ai|a i) (credit|plan|balance)\b", q)):
        return _credit_answer(q)

    if _UPTIME.search(q):
        return _uptime_answer()

    if _IP.search(q) and _about_me(q) and not _WIFI.search(q):
        return _ip_answer()

    if _WIFI.search(q) and _about_me(q):
        return _wifi_answer()

    if _ABILITIES.search(q):
        return (f"I can answer your questions, tell you about myself, move my arms, "
                f"drive around, avoid obstacles, and welcome people who come near me. "
                f"You can talk to me by saying {name}, or from the mobile app.")

    if _TIME.search(q):
        now = datetime.datetime.now()
        return f"It is {now.strftime('%I:%M %p').lstrip('0')}."

    if _DATE.search(q):
        now = datetime.datetime.now()
        return f"Today is {now.strftime('%A')}, {now.day} {now.strftime('%B %Y')}."

    if _NAME.search(q):
        return f"My name is {name}. I am a robot here to help you."

    return None


# ── v1.4.4: AI plan, network, uptime ─────────────────────────────────
def _credit_answer(q):
    try:
        import ai_credit
        st = ai_credit.status()
    except Exception as e:
        print(f"[FACTS] ai plan: {e}")
        return "I cannot read my A I plan right now."
    reason = st.get("reason")
    if reason == "no_plan":
        return "There is no A I plan on me yet. You can recharge it from the mobile app."
    until = st.get("valid_until") or 0
    end = datetime.datetime.fromtimestamp(until) if until else None
    end_txt = f"{end.day} {end.strftime('%B')}" if end else "an unknown date"
    if reason == "expired":
        return f"My A I plan ended on {end_txt}. Please recharge it from the mobile app."
    pct = st.get("remaining_pct", 0)
    if reason == "credit_used_up":
        return f"My A I credit is used up. The plan runs until {end_txt}; please recharge from the app."
    days = max(0, int(round((until - time.time()) / 86400.0))) if until else 0
    if re.search(r"\b(end|expire|valid|until|when|last|days)\b", q):
        return (f"My A I plan is valid until {end_txt}, that is {days} more days, "
                f"with {round(pct)} percent of the credit left.")
    return (f"I have {round(pct)} percent of my A I credit left, "
            f"and the plan is valid until {end_txt}.")


def _addresses():
    """{'wlan0': '172.20.10.10', 'wlan1': '192.168.4.1', ...} (IPv4)."""
    out = {}
    try:
        r = subprocess.run(["ip", "-4", "-o", "addr", "show"], capture_output=True,
                           text=True, timeout=3)
        for line in r.stdout.splitlines():
            parts = line.split()
            if len(parts) >= 4 and parts[1] != "lo":
                out[parts[1]] = parts[3].split("/")[0]
    except Exception:
        pass
    return out


def _say_ip(ip):
    # "172.20.10.10" -> "172 dot 20 dot 10 dot 10", so it is read digit groups
    return " dot ".join(ip.split("."))


def _ip_answer():
    addrs = _addresses()
    if not addrs:
        return "I am not connected to any network right now."
    parts = []
    if "wlan0" in addrs:
        parts.append(f"on the internet WiFi my address is {_say_ip(addrs['wlan0'])}")
    if "wlan1" in addrs:
        parts.append(f"on my own hotspot it is {_say_ip(addrs['wlan1'])}")
    for dev, ip in addrs.items():
        if dev not in ("wlan0", "wlan1"):
            parts.append(f"on {dev} it is {_say_ip(ip)}")
    text = ", and ".join(parts)
    return text[0].upper() + text[1:] + "."


def _ssid(dev):
    for cmd in (["iwgetid", dev, "-r"],
                ["nmcli", "-t", "-f", "active,ssid", "dev", "wifi"]):
        try:
            r = subprocess.run(cmd, capture_output=True, text=True, timeout=3)
        except Exception:
            continue
        if r.returncode != 0:
            continue
        if cmd[0] == "iwgetid":
            if r.stdout.strip():
                return r.stdout.strip()
        else:
            for line in r.stdout.splitlines():
                if line.startswith("yes:"):
                    return line[4:].strip() or None
    return None


def _wifi_answer():
    ssid = _ssid("wlan0")
    addrs = _addresses()
    if ssid:
        ip = addrs.get("wlan0")
        tail = f", and my address there is {_say_ip(ip)}" if ip else ""
        return f"I am connected to the WiFi network {ssid}{tail}."
    return "I am not connected to an internet WiFi right now, only to my own hotspot."


def _uptime_answer():
    try:
        with open("/proc/uptime") as f:
            secs = int(float(f.read().split()[0]))
    except Exception:
        return "I cannot tell how long I have been on."
    h, m = secs // 3600, (secs % 3600) // 60
    if h >= 24:
        d = h // 24
        return f"I have been on for {d} day{'s' if d != 1 else ''} and {h % 24} hours."
    if h:
        return f"I have been on for {h} hour{'s' if h != 1 else ''} and {m} minutes."
    return f"I have been on for {max(1, m)} minute{'s' if m != 1 else ''}."
