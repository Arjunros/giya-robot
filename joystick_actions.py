"""
joystick_actions.py - Giya's extra joystick buttons, with spoken announcements.

    Button 4   obstacle avoidance ON <-> OFF   "Obstacle avoidance on / off"
    Button 3   Mode 1 -> 2 -> 3 -> 1 ...       "Mode 1" ...
    Button 0   Run  1 -> 2 -> 3 -> 1 ...       "Run 1" ...
    Button 1   Loop 1 -> 2 -> 3 -> 1 ...       "Loop 1" ...

They send exactly what the app's buttons send to the ESP32 (HARDWARE:ON/OFF,
MODE:n, RUN:n, LOOP:n).

Buttons 1 and 3 still work as before when HELD with the stick (elbow / head):
a quick TAP does Loop / Mode, a hold that moves the stick does not. Button 0
used to be STOP; stopping is now button 9 (stop + home), which is unchanged.

main.py calls handle() for every button event and axis() for every stick
event. handle() returning True means "done - skip the old handling".
"""
import threading
import time

# ── CHANGE THE BUTTONS HERE ──────────────────────────────────────────────
# Button numbers as the joystick reports them. To find a button's number:
#     sudo systemctl stop piassistant ; jstest /dev/input/js0
# press the button, see which "Buttons" entry turns "on", then Ctrl+C and
#     sudo systemctl start piassistant
OBSTACLE_BTN = 4            # obstacle avoidance on / off
MODE_BTN     = 3            # Mode 1 -> 2 -> 3
RUN_BTN      = 0            # Run  1 -> 2 -> 3
LOOP_BTN     = 1            # Loop 1 -> 2 -> 3
# Buttons main.py uses as HOLD + stick (1 = elbows, 3 = head, 13/14 = one
# elbow). On these, a quick TAP does the action and a hold with the stick
# still moves the arm/head. Don't put STOP (9) or speed (6/7) here.
HOLD_BUTTONS = {1, 3, 13, 14}
# ─────────────────────────────────────────────────────────────────────────

CYCLE_BTNS = {MODE_BTN: "MODE", RUN_BTN: "RUN", LOOP_BTN: "LOOP"}
TAP_MAX_SEC = 0.6           # longer than this is a hold, not a tap
STICK_DEADZONE = 5000       # same as main.py
CYCLE_MAX = 3

_counters = {"MODE": 0, "RUN": 0, "LOOP": 0}
_pressed_at = {}
_stick_used = {}


def _say(text):
    """Announce like the app does: quietly, without blocking the joystick."""
    def run():
        try:
            import server
            if hasattr(server, "_announce"):
                server._announce(text)
                return
        except Exception:
            pass
        try:
            from audio_utils import speak
            speak(text)
        except Exception as e:
            print(f"[JOY] announce failed: {e}")
    threading.Thread(target=run, daemon=True).start()


def _send(cmd):
    try:
        from server import send_to_esp32
        send_to_esp32(cmd)
    except Exception as e:
        print(f"[JOY] could not send {cmd}: {e}")


def toggle_obstacle():
    import server
    server.hardware_enabled = not getattr(server, "hardware_enabled", True)
    on = server.hardware_enabled
    print(f"[JOY] obstacle avoidance {'ON' if on else 'OFF'}")
    _send(f"HARDWARE:{'ON' if on else 'OFF'}")
    _say(f"Obstacle avoidance {'on' if on else 'off'}")


def cycle(kind):
    _counters[kind] = _counters[kind] % CYCLE_MAX + 1
    n = _counters[kind]
    print(f"[JOY] {kind} {n}")
    _send(f"{kind}:{n}")
    _say(f"{kind.capitalize()} {n}")


def axis(number, value):
    """Every stick event. Marks held buttons 1/3 as used for arm/head moves."""
    if abs(value) > STICK_DEADZONE:
        for b in list(_pressed_at):
            if b in HOLD_BUTTONS:
                _stick_used[b] = True


def handle(number, value):
    """Every button event (value 1 = pressed, 0 = released).
    True = handled here, skip main.py's old handling of this event."""
    if number == OBSTACLE_BTN:
        if value == 1:
            toggle_obstacle()
        return True

    if number not in CYCLE_BTNS:
        return False                     # not ours: main.py handles it as before

    if number not in HOLD_BUTTONS:       # plain button: act on press
        if value == 1:
            cycle(CYCLE_BTNS[number])
        return True

    if True:                             # hold button: tap = action, hold = arm/head
        if value == 1:
            _pressed_at[number] = time.monotonic()
            _stick_used[number] = False
        else:
            t = _pressed_at.pop(number, None)
            used = _stick_used.pop(number, False)
            if t is not None and not used and time.monotonic() - t <= TAP_MAX_SEC:
                cycle(CYCLE_BTNS[number])
        return False                     # keep the hold-to-move behaviour

    return False
