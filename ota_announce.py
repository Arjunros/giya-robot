"""
ota_announce.py - Giya says when she has been updated over the air.

The OTA updater (/usr/local/lib/robot-ota/ota_update.py) leaves a note in
/var/lib/robot-ota/announce.json just before it restarts the robot. At start-up
main.py calls say_if_updated(speak); each note is spoken once (its id is
remembered in .ota_announced next to this file, which git ignores).
"""
import json
import os

NOTE = os.environ.get("OTA_ANNOUNCE_FILE", "/var/lib/robot-ota/announce.json")
SEEN = os.path.join(os.path.dirname(os.path.abspath(__file__)), ".ota_announced")


def _spoken(tag):
    """'v1.0.2' -> '1.0.2' (read out as 'one point zero point two')."""
    return (tag or "")[1:] if (tag or "").startswith("v") else (tag or "")


def say_if_updated(speak):
    try:
        with open(NOTE) as f:
            note = json.load(f)
    except (OSError, ValueError):
        return
    try:
        with open(SEEN) as f:
            if f.read().strip() == note.get("id"):
                return
    except OSError:
        pass

    if note.get("result") == "updated":
        msg = f"I have been updated to version {_spoken(note.get('version'))}."
    elif note.get("result") == "rolled_back":
        msg = (f"An update to version {_spoken(note.get('target'))} failed, "
               f"so I am back on version {_spoken(note.get('version'))}."
               if note.get("version") else
               f"An update to version {_spoken(note.get('target'))} failed, "
               "so I went back to my previous version.")
    else:
        return
    print(f"[OTA] {msg}")
    try:
        with open(SEEN, "w") as f:
            f.write(note.get("id", ""))
    except OSError as e:
        print(f"[OTA] could not remember the announcement: {e}")
    speak(msg)
