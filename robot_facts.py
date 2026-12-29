"""
robot_facts.py - questions Giya answers herself, at once, from her own data
(v1.4.0). No ChatGPT, no internet, no waiting - and always the real value:

  "what's your version" / "which version are you"      -> the installed release
  "what's your battery" / "battery percentage"         -> from the ESP32
  "what's your temperature" / "are you hot"            -> from the ESP32
  "what time is it" / "what's the time"                -> the Pi's clock
  "what's the date" / "what day is it today"           -> the Pi's clock
  "what's your name" / "who are you"                   -> the name from the app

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
_ASK = re.compile(r"\b(what|whats|what's|which|how|tell|say|is|are|do|current|check|level|percent|percentage)\b")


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

    if _TIME.search(q):
        now = datetime.datetime.now()
        return f"It is {now.strftime('%I:%M %p').lstrip('0')}."

    if _DATE.search(q):
        now = datetime.datetime.now()
        return f"Today is {now.strftime('%A')}, {now.day} {now.strftime('%B %Y')}."

    if _NAME.search(q):
        return f"My name is {name}. I am a robot here to help you."

    return None
