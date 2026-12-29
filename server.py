from functools import wraps
from flask import Flask, request, jsonify, render_template
from qa_store import add_qa, load_qa, save_qa
from face_utils import register_face, list_faces, delete_face
from werkzeug.utils import secure_filename
from settings import load_settings, save_settings
from flask_cors import CORS
from identity import load_identity
import control_session
import os, threading, serial, serial.tools.list_ports, json, time, subprocess
import ai_credit

# ── Q&A id mapping ─────────────────────────────────────────
# The new app addresses Q&A entries by id, but qa_store.json is keyed by
# question text and find_answer() depends on that. So the ids live here
# instead, and qa_store.json is left in exactly the shape main.py expects.
QA_IDS_FILE = os.path.join(os.path.dirname(os.path.abspath(__file__)),
                           "qa_ids.json")


def _load_qa_ids():
    try:
        with open(QA_IDS_FILE) as f:
            d = json.load(f)
            return {str(k): str(v) for k, v in d.items()}
    except Exception:
        return {}


def _save_qa_ids(ids):
    tmp = QA_IDS_FILE + ".tmp"
    with open(tmp, "w") as f:
        json.dump(ids, f, indent=2)
    os.replace(tmp, QA_IDS_FILE)      # atomic: a crash cannot truncate it


# ── Pose Storage ───────────────────────────────────────────
POSES_FILE = "poses.json"

def load_poses():
    if os.path.exists(POSES_FILE):
        with open(POSES_FILE, 'r') as f:
            return json.load(f)
    return {}

def save_poses(poses):
    with open(POSES_FILE, 'w') as f:
        json.dump(poses, f, indent=2)

# ── Flask App ──────────────────────────────────────────────
app = Flask(__name__, template_folder='templates')
CORS(app)

UPLOAD_FOLDER = "faces"
os.makedirs(UPLOAD_FOLDER, exist_ok=True)

# ── Face Model Init ────────────────────────────────────────
try:
    from face_utils import app as face_app
    print("[FACE] Model initialized")
except Exception as e:
    print(f"[WARNING] Face model init failed: {e}")

# ── ESP32 Serial ───────────────────────────────────────────
try:
    esp32 = serial.Serial('/dev/ttyAMA0', 115200, timeout=1)
    print(f"[ESP32] Connected on /dev/ttyAMA0")
except Exception as e:
    esp32 = None
    print(f"[ESP32] Not connected: {e}")

def reconnect_esp32():
    global esp32
    try:
        if esp32: esp32.close()
        esp32 = serial.Serial('/dev/ttyAMA0', 115200, timeout=1)
        print(f"[ESP32] Reconnected on /dev/ttyAMA0")
        return True
    except:
        esp32 = None
        return False

_esp_lock = threading.Lock()


def send_to_esp32(command: str, quiet: bool = False):
    """Write one line to the ESP32.

    Serialised with a lock, because several threads now write to this port:
    the movement keepalive, the loop sequencer, the ESP32 reader's reconnect
    and every Flask request thread. Two interleaved writes produce a corrupted
    line that the firmware discards — and nothing reports it.

    quiet suppresses the log line. The keepalive sends three commands a second
    while a button is held, which would otherwise bury everything else in the
    journal.
    """
    global esp32
    with _esp_lock:
        try:
            if esp32 and esp32.is_open:
                esp32.write((command + '\n').encode())
                if not quiet:
                    print(f"[ESP32] Sent: {command}")
            else:
                print(f"[ESP32] Reconnecting...")
                if reconnect_esp32():
                    esp32.write((command + '\n').encode())
        except Exception as e:
            print(f"[ESP32] Error: {e}")
            reconnect_esp32()


# ══════════════════════════════════════════════════════════════════════
# VOLUME
#
# The app sends the slider as a QUERY PARAMETER on a GET to /settings:
#
#     GET /settings?robot=giya&tier=max&volume=66&session_id=...   200
#
# That route used to ignore request.args entirely and just return the stored
# settings, so the robot answered 200, the app believed the volume was set,
# and nothing happened — the same silent-success failure as the
# /obstacle_avoidance 404.
#
# And even once the value is stored, nothing in audio_utils.py touches the
# ALSA mixer, so aplay would still play at whatever level the card booted at.
# Storing it is only half the job; this applies it.
#
# The card is resolved through get_speaker_device() rather than hardcoded,
# because card numbers shuffle between boots on this robot — the same reason
# the shutdown .wav was playing into the wrong device.
# ══════════════════════════════════════════════════════════════════════

# Control name differs per card: the PCM2902 USB dongle usually exposes
# 'Speaker' or 'PCM', the voiceHAT 'Master'. First one that exists wins.
_MIXER_CONTROLS = ('Speaker', 'PCM', 'Master', 'Headphone')


def apply_volume(percent):
    """Set playback volume on whichever card is actually the speaker."""
    try:
        percent = max(0, min(100, int(float(percent))))
    except (TypeError, ValueError):
        print(f"[VOLUME] ignoring non-numeric value {percent!r}")
        return False

    try:
        from audio_utils import get_speaker_device
        dev = get_speaker_device()
        card = dev.split(':')[1].split(',')[0]
    except Exception as e:
        print(f"[VOLUME] could not resolve the speaker card: {e}")
        return False

    for control in _MIXER_CONTROLS:
        try:
            r = subprocess.run(['amixer', '-c', card, 'sset', control,
                                f'{percent}%', 'unmute'],
                               capture_output=True, timeout=5)
        except Exception as e:
            print(f"[VOLUME] amixer failed: {e}")
            return False
        if r.returncode == 0:
            print(f"[VOLUME] card {card} {control} -> {percent}%")
            return True

    # Worth saying loudly rather than failing quietly: some cheap PCM2902
    # dongles expose only a CAPTURE control and no playback control at all,
    # in which case amixer cannot help and a softvol plugin in ~/.asoundrc is
    # the only route.
    print(f"[VOLUME] no usable playback control on card {card} — check: "
          f"amixer -c {card} scontrols")
    return False


# ── Speak Welcome ──────────────────────────────────────────
def speak_welcome():
    from audio_utils import speak
    try:
        from eyes import set_state
        set_state("person")
        time.sleep(1)
        set_state("speaking")
    except: pass
    s = load_settings()
    welcome = s.get('welcome_speech', 'Hello welcome!')
    speak(welcome)
    try:
        from eyes import set_state
        set_state("idle")
    except: pass
    send_to_esp32("RESUME")
    print("[ESP32] Resume sent after welcome")

# ── Battery + temperature from the ESP32 (firmware v2, as the demo Lisa) ──
# BAT:<pct>:<volts> and TEMP:<c> every 5 s, BAT_LOW / BAT_OK, TEMP_ALERT /
# TEMP_OK, TEMP_SENSOR / BAT_SENSOR FAULT|OK. Older than POWER_STALE_S = unknown.
POWER_STALE_S = 30
power_state = {"battery": None, "battery_volts": None, "battery_at": 0,
               "battery_low": False, "temperature": None, "temperature_at": 0,
               "temp_alert": False}


def _speak_async(text):
    def run():
        try:
            from audio_utils import speak
            speak(text)
        except Exception as e:
            print(f"[POWER] could not speak: {e}")
    threading.Thread(target=run, daemon=True).start()


def esp_power_line(line):
    """True if the line was a battery / temperature report (handled here)."""
    p = power_state
    try:
        if line.startswith("BAT:"):
            parts = line[4:].split(":")
            p["battery"] = max(0, min(100, int(parts[0])))
            p["battery_volts"] = float(parts[1]) if len(parts) > 1 else None
            p["battery_at"] = time.time()
        elif line.startswith("BAT_LOW:"):
            if not p["battery_low"]:
                print(f"[POWER] battery low: {line[8:]} %")
                _speak_async("My battery is low. Please charge me soon.")
            p["battery_low"] = True
        elif line.startswith("BAT_OK:"):
            p["battery_low"] = False
        elif line.startswith("BAT_SENSOR:FAULT"):
            p["battery_at"] = 0
        elif line.startswith("TEMP:"):
            p["temperature"] = round(float(line[5:].split()[0]), 1)
            p["temperature_at"] = time.time()
        elif line.startswith("TEMP_ALERT:"):
            p["temperature"] = round(float(line[11:].split()[0]), 1)
            p["temperature_at"] = time.time()
            if not p["temp_alert"]:
                print(f"[POWER] HIGH TEMPERATURE {p['temperature']} C")
                _speak_async("I am getting too hot. Please let me cool down.")
            p["temp_alert"] = True
        elif line.startswith("TEMP_OK:"):
            p["temp_alert"] = False
        elif line.startswith("TEMP_SENSOR:FAULT"):
            p["temperature_at"] = 0
        elif not line.startswith(("TEMP_SENSOR:", "BAT_SENSOR:")):
            return False
        return True
    except (ValueError, IndexError):
        return True


def power_fields():
    now = time.time()
    p = power_state
    batt_ok = p["battery"] is not None and now - p["battery_at"] < POWER_STALE_S
    temp_ok = p["temperature"] is not None and now - p["temperature_at"] < POWER_STALE_S
    return {"battery": p["battery"] if batt_ok else 100,
            "battery_known": bool(batt_ok),
            "battery_volts": p["battery_volts"] if batt_ok else None,
            "battery_low": bool(p["battery_low"]),
            "temperature": p["temperature"] if temp_ok else None,
            "temperature_known": bool(temp_ok),
            "temp_alert": bool(p["temp_alert"])}


# ── Shared Shutdown ────────────────────────────────────────
def do_shutdown(reason_line=""):
    """reason_line: the ESP32's SHUTDOWN line. SHUTDOWN:TEMP:<c> /
    SHUTDOWN:BATTERY:<pct> = a safety shutdown: Giya says why first."""
    print(f"[SHUTDOWN] Step 1 - starting {reason_line}")
    try:
        from eyes import set_state
        set_state("obstacle")
    except: pass
    print("[SHUTDOWN] Step 2 - stopping motors")
    try:
        send_to_esp32("MOVE:stop")
        time.sleep(1)
    except: pass
    print("[SHUTDOWN] Step 3 - homing")
    try:
        send_to_esp32("HOME")
        time.sleep(2)
    except: pass
    print("[SHUTDOWN] Step 4 - playing audio")
    if "BATTERY" in reason_line or "TEMP" in reason_line:
        try:
            from audio_utils import speak
            speak("My battery is empty. Shutting down." if "BATTERY" in reason_line
                  else "I am too hot. Shutting down to cool down.")
        except Exception as e:
            print(f"[SHUTDOWN] could not say why: {e}")
    try:
        shutdown_wav = os.path.join(os.path.dirname(os.path.abspath(__file__)),
                                    "shutdown.wav")
        if os.path.exists(shutdown_wav):
            # Was hardcoded to plughw:2,0. The speaker is on card 3 on this
            # robot, and card numbers shuffle between boots anyway  so the
            # goodbye was playing into whatever happened to be card 2.
            from audio_utils import get_speaker_device
            subprocess.run(['aplay', '-q', '-D', get_speaker_device(),
                            shutdown_wav], timeout=8, capture_output=True)
        print("[SHUTDOWN] Step 4 done - audio played")
    except Exception as e:
        print(f"[SHUTDOWN] Step 4 error: {e}")
    print("[SHUTDOWN] Step 5 - sending LATCH:OFF")
    send_to_esp32("LATCH:OFF")

    # Step 6: call shutdown DIRECTLY.
    #
    # The old version did:
    #     subprocess.Popen(["bash","-c","sleep 2 && sudo /sbin/shutdown -h now"])
    #     os._exit(0)
    # which looks safer but is not. os._exit kills this process, systemd then
    # tears down the whole cgroup by default, and the "sleep 2" child dies
    # before it ever runs. The journal showed the result: "Deactivated
    # successfully" followed by "Scheduled restart job"  the service just
    # came back while the ESP32 cut power 15 seconds later on a running
    # machine. That is an unclean power-off on every button press.
    #
    # `shutdown -h now` hands off to systemd and returns immediately, so this
    # does not block either.
    print("[SHUTDOWN] Step 6 - poweroff")
    subprocess.run(["sudo", "/sbin/shutdown", "-h", "now"])

# ── ESP32 Reader ───────────────────────────────────────────
hardware_enabled = True

def esp32_reader():
    print("[ESP32] Starting reader thread")
    last_data = time.time()
    while True:
        try:
            if esp32 and esp32.is_open:
                if esp32.in_waiting:
                    line = esp32.readline().decode('utf-8', errors='ignore').strip()
                    if not line:
                        continue
                    last_data = time.time()
                    if esp_power_line(line):          # BAT / TEMP: every 5 s, quiet
                        if not line.startswith(("BAT:", "TEMP:")):
                            print(f"[ESP32] << {line}")
                        continue
                    print(f"[ESP32] << {line}")
                    if line.startswith("PERSON_DETECTED:"):
                        dist = line.split(":")[1]
                        print(f"[ESP32] Person at {dist}cm")
                        # v1.4.0: the AUD switch decides the welcome, not OA
                        if globals().get("aud_enabled", True):
                            threading.Thread(target=speak_welcome, daemon=True).start()
                        else:
                            print("[AUD] welcome speech is off")
                    elif line.startswith("OBSTACLE:"):
                        print(f"[ESP32] Obstacle detected")
                        if hardware_enabled:
                            try:
                                from eyes import set_state
                                set_state("obstacle")
                            except: pass
                    elif line.endswith("ready.") or line.endswith("ready"):
                        # the ESP32 (re)started with its defaults: send ours
                        threading.Timer(1.0, send_ranges).start()
                    elif line.startswith("CLEAR:"):
                        print(f"[ESP32] Clear")
                        try:
                            from eyes import set_state
                            set_state("forward")
                        except: pass

                    # ── BUTTON SHUTDOWN FROM ESP32 ─────────────
                    elif line.startswith("SHUTDOWN"):
                        print(f"[ESP32] Shutdown from the ESP32: {line}")
                        threading.Thread(target=do_shutdown, args=(line,),
                                         daemon=True).start()

                    elif any(x in line for x in ["ready","READY","Giya","BLOCKED","LATCH","HW:"]):
                        print(f"[ESP32] {line}")

                if time.time() - last_data > 120:
                    print("[ESP32] No data 120s — reconnecting...")
                    reconnect_esp32()
                    last_data = time.time()
        except Exception as e:
            print(f"[ESP32] Reader error: {e}")
            reconnect_esp32()
            last_data = time.time()
        time.sleep(0.05)

esp32_reader_thread = threading.Thread(target=esp32_reader, daemon=True)
esp32_reader_thread.start()

# ── Mega Serial ────────────────────────────────────────────
try:
    mega = serial.Serial('/dev/mega', 9600, timeout=1)
    print(f"[MEGA] Connected on /dev/mega")
except Exception as e:
    mega = None
    print(f"[MEGA] Not connected: {e}")

def reconnect_mega():
    global mega
    try:
        if mega: mega.close()
        mega = serial.Serial('/dev/mega', 9600, timeout=1)
        print(f"[MEGA] Reconnected on /dev/mega")
        return True
    except:
        mega = None
        return False

def send_to_mega(command: str):
    global mega
    try:
        if mega and mega.is_open:
            mega.write((command + '\n').encode())
            print(f"[MEGA] Sent: {command}")
        else:
            print(f"[MEGA] Reconnecting...")
            if reconnect_mega():
                mega.write((command + '\n').encode())
    except Exception as e:
        print(f"[MEGA] Error: {e}")
        reconnect_mega()

# ── Loop Control ───────────────────────────────────────────
loop_running = False
loop_thread  = None

def run_loop():
    global loop_running
    poses = load_poses()
    if not poses:
        print("[LOOP] No poses saved")
        return
    print(f"[LOOP] Starting with {len(poses)} poses")
    while loop_running:
        for pos_num in sorted(poses.keys(), key=int):
            if not loop_running:
                break
            pose   = poses[pos_num]
            hand   = pose.get('hand', 'left')
            servos = pose.get('servos', {})
            print(f"[LOOP] Playing pose {pos_num} hand={hand}")
            for part, value in servos.items():
                send_to_esp32(f"POS:{part}:{value}:{hand}")
                time.sleep(0.05)
            time.sleep(1)
    print("[LOOP] Stopped")

# ── Dashboard ──────────────────────────────────────────────
@app.route('/')
def index():
    return render_template('index.html')


# ══════════════════════════════════════════════════════════════════════
# CONTROL SESSION  (protocol v1)
#
# One controller at a time, enforced locally with no cloud dependency. The
# session lives in memory in control_session.py; a restart clears it, which is
# deliberate — a crash can never leave the robot falsely locked.
#
# STRICT from the start on Giya, unlike Luna. Luna has an on-robot touchscreen
# that calls these routes directly and sends no session_id, so it needed a
# loopback exemption and a permissive transition period. Giya has no display:
# the phone app is the only client, and it already implements
# acquire/heartbeat, so the single-controller guarantee can hold properly from
# day one.
#
# If anything else is ever pointed at this robot — a joystick script, a test
# tool — it will need a session too, or it gets 423.
# ══════════════════════════════════════════════════════════════════════

def require_control_session(f):
    @wraps(f)
    def wrapper(*args, **kwargs):
        # settings.json "require_control_session": false turns the lock off
        # completely. The current app only half-implements sessions: it sends
        # session_id on /status but not on /obstacle_avoidance and friends.
        if not load_settings().get("require_control_session", True):
            return f(*args, **kwargs)
        session = control_session.get_active_session()
        if session is None:
            return jsonify({"status": "error",
                            "message": "no_active_control_session"}), 423
        body = request.get_json(silent=True) or {}
        provided = (request.values.get('session_id')
                    or body.get('session_id'))
        if provided != session['session_id']:
            return jsonify({"status": "error",
                            "message": "invalid_or_foreign_session"}), 423
        return f(*args, **kwargs)
    return wrapper


@app.route('/control/acquire', methods=['POST', 'GET'])
def control_acquire():
    body = request.get_json(silent=True) or {}
    app_id = (request.args.get('app_id') or body.get('app_id') or '').strip().lower()
    client_id = (request.args.get('client_id') or body.get('client_id') or '').strip()

    if not app_id or not client_id:
        return jsonify({"status": "error",
                        "message": "app_id and client_id are required"}), 400

    # The app-to-robot check, which is the point of the protocol: a Luna or
    # Cabi app can never take control of a Giya unit.
    identity = load_identity()
    robot_type = (identity or {}).get('robot_type', '').strip().lower()
    if robot_type and app_id != robot_type:
        print(f"[CONTROL] rejected — app_id '{app_id}' != robot_type "
              f"'{robot_type}'")
        return jsonify({"status": "error",
                        "message": "app_identity_mismatch"}), 403

    ok, session = control_session.acquire(app_id, client_id)
    if not ok:
        return jsonify({"status": "error", "message": "robot_busy"}), 409

    print(f"[CONTROL] acquired — client={client_id} app={app_id} "
          f"session={session['session_id']}")
    return jsonify({
        "status": "ok",
        "session_id": session['session_id'],
        "timeout_seconds": control_session.CONTROL_SESSION_TIMEOUT_SECONDS
    }), 200


@app.route('/control/heartbeat', methods=['POST', 'GET'])
def control_heartbeat():
    body = request.get_json(silent=True) or {}
    session_id = request.values.get('session_id') or body.get('session_id')
    if not session_id or not control_session.heartbeat(session_id):
        # The session is gone. Almost always one of two things: the robot
        # restarted (sessions live in memory and are deliberately cleared, so
        # a crash can never leave the robot falsely locked), or the app went
        # quiet for longer than the timeout.
        #
        # Either way the app must call /control/acquire again. Saying so
        # explicitly, because an app that simply keeps retrying the heartbeat
        # stays locked out of every control route until it is restarted — and
        # from the outside that looks like the robot ignoring it.
        return jsonify({"status": "error", "message": "invalid_session",
                        "action": "reacquire",
                        "hint": "call /control/acquire to get a new "
                                "session_id"}), 423
    return jsonify({"status": "ok",
                    "timeout_seconds":
                        control_session.CONTROL_SESSION_TIMEOUT_SECONDS}), 200


@app.route('/control/release', methods=['POST', 'GET'])
def control_release():
    body = request.get_json(silent=True) or {}
    session_id = request.values.get('session_id') or body.get('session_id')
    if not session_id or not control_session.release(session_id):
        return jsonify({"status": "error", "message": "invalid_session"}), 423
    print(f"[CONTROL] released — session={session_id}")
    return jsonify({"status": "ok"}), 200


# ── Health ─────────────────────────────────────────────────
@app.route('/ping', methods=['GET'])
def ping():
    return jsonify({"status": "ok", "message": "Pi is alive"})

@app.route('/status', methods=['GET'])
def status():
    response = {
        "status": "ok",
        **power_fields(),        # firmware v2: real battery % + temperature
        "wifi": True,
        # Was hardcoded True. Now reports whether the serial port is actually
        # open, so an unplugged ESP32 shows as disconnected instead of the app
        # believing everything is fine.
        "connected": bool(esp32 and getattr(esp32, "is_open", False)),
    }

    # Control-session state. Booleans and counters only — the session_id is a
    # bearer token, and anyone able to read /status on the shared Wi-Fi could
    # otherwise capture it and impersonate the controller. It is returned
    # exactly once, to the client that just succeeded at /control/acquire.
    active = control_session.get_active_session()
    response["controller_active"] = active is not None
    response["obstacle_avoidance"] = hardware_enabled
    response["aud"] = aud_enabled
    response["obstacle_range"] = obstacle_range_cm
    response["speech_range"] = speech_range_cm
    response.update({k: v for k, v in app_actions.items() if v is not None})
    response["session_expires_in"] = control_session.time_remaining()
    try:
        _plan = ai_credit.status()
        response.update({
            "ai_plan_active": _plan["active"],
            "ai_plan_reason": _plan["reason"],
            "ai_credit_remaining_inr": _plan["remaining_inr"],
            "ai_credit_remaining_pct": _plan["remaining_pct"],
            "ai_plan_days_left": _plan["days_left"],
            "ai_plan_low": _plan["low"],
        })
    except Exception as e:
        print(f"[AI PLAN] status: {e}")

    # Factory identity, merged from robot_identity.json. Omitted ENTIRELY when
    # the file is absent — never a placeholder — so the app cannot mistake an
    # unconfigured unit for an identified one.
    identity = load_identity()
    if identity:
        response.update(identity)
    return jsonify(response), 200

# ── Q&A ────────────────────────────────────────────────────
@app.route('/qa/add', methods=['POST'])
def add():
    """Add, update or delete Q&A entries.

    Accepts BOTH app formats:
        old app : [{"question": ..., "answer": ...}]
        new app : [{"id": "3", "q": ..., "a": ...}]
    and in the new one an entry whose q and a are both empty means "delete the
    entry with this id". Without that, deleting an answer in the app appeared
    to work while the answer stayed on the robot — worse than an error,
    because the customer believes they removed something they have not.

    ── WHY THE IDS LIVE IN A SEPARATE FILE ─────────────────────────────
    qa_store.json is FLAT:  {"who are you": "I am Giya"}

    and find_answer() depends on that shape completely — it does
    `spoken in qa` and then iterates expecting each value to be the answer
    STRING. Storing {id: {q, a}} instead would make every answer unfindable,
    and any entry that did match would hand a dict to speak().

    So the answers stay exactly as they are, and the id-to-question mapping
    the app needs is kept alongside in qa_ids.json. A delete looks the id up
    there to find which question to remove.
    """
    try:
        data = request.json
        items = data if isinstance(data, list) else [data]
        # Log what arrived. A delete that silently does nothing is impossible
        # to diagnose otherwise — the endpoint returns 200 either way.
        print(f"[QA] request: {json.dumps(data)[:400]}")

        qa = load_qa()                      # {question: answer}, flat
        ids = _load_qa_ids()                # {id: question}
        added = deleted = 0

        for item in items:
            if not isinstance(item, dict):
                continue
            qid = str(item.get('id', '')).strip()
            q = str(item.get('question', item.get('q', ''))).strip().lower()
            a = str(item.get('answer',   item.get('a', ''))).strip()

            # ── deletion ────────────────────────────────────────────
            # An entry with NO ANSWER is a deletion, whether or not the
            # question text came with it. The previous version required BOTH
            # to be empty, so {"id":"1","q":"hi","a":""} — which is what the
            # app sends when you clear a row — fell through to the
            # `if not q or not a: continue` below and did nothing at all.
            #
            # An entry with no answer is useless anyway: find_answer would
            # return an empty string and the robot would say nothing.
            if not a:
                target = None
                # Prefer the id map, since the question text may have been
                # edited since it was saved.
                if qid:
                    target = ids.pop(qid, None)
                # Fall back to the question text. Entries saved before the id
                # map existed have no mapping, so an id-only delete would find
                # nothing — which is the likely reason deletes appeared to be
                # ignored on a store that predates this code.
                if (not target or target not in qa) and q:
                    target = q if q in qa else None
                if target and target in qa:
                    del qa[target]
                    deleted += 1
                    print(f"[QA] deleted {target!r}")
                else:
                    print(f"[QA] nothing to delete for id={qid!r} q={q!r} "
                          f"— not in the store")
                continue

            if not q:
                continue

            # An id whose question has been EDITED: drop the old question, or
            # the store keeps both the old and new wording and the robot
            # answers whichever it matches first.
            if qid:
                prev = ids.get(qid)
                if prev and prev != q and prev in qa:
                    del qa[prev]
                ids[qid] = q

            qa[q] = a
            added += 1

        save_qa(qa)
        _save_qa_ids(ids)
        print(f"[QA] {added} added or updated, {deleted} deleted, "
              f"{len(qa)} total")
        return jsonify({"status": "ok", "added": added,
                        "deleted": deleted}), 200
    except Exception as e:
        print(f"[QA] Error: {e}")
        return jsonify({"status": "error", "message": str(e)}), 500

@app.route('/qa/list', methods=['GET'])
def list_qa():
    try:
        return jsonify(load_qa())
    except Exception as e:
        return jsonify({"status": "error", "message": str(e)}), 500

@app.route('/qa/delete', methods=['POST'])
def delete():
    try:
        q = request.json.get('question','').lower().strip()
        qa = load_qa()
        if q in qa:
            del qa[q]
            save_qa(qa)
            return jsonify({"status": "ok", "message": f"Deleted: {q}"})
        return jsonify({"status": "error", "message": "Question not found"}), 404
    except Exception as e:
        return jsonify({"status": "error", "message": str(e)}), 500

@app.route('/qa/update', methods=['POST'])
def update_qa():
    try:
        data         = request.json
        old_question = data.get('old_question','').strip().lower()
        new_question = data.get('new_question','').strip().lower()
        new_answer   = data.get('new_answer','').strip()
        if not old_question or not new_question or not new_answer:
            return jsonify({"status": "error", "message": "old_question, new_question and new_answer required"}), 400
        qa = load_qa()
        if old_question in qa:
            del qa[old_question]
        qa[new_question] = new_answer
        save_qa(qa)
        print(f"[QA] Updated: '{old_question}' -> '{new_question}'")
        return jsonify({"status": "ok", "message": "Q&A updated"})
    except Exception as e:
        return jsonify({"status": "error", "message": str(e)}), 500

@app.route('/qa/test-voice', methods=['POST'])
def test_voice():
    from audio_utils import speak
    s = load_settings()
    lang = s.get('language', 'en')
    if lang == 'ta':
        threading.Thread(target=speak, args=("வணக்கம், நான் உங்கள் உதவியாளர்",)).start()
    else:
        threading.Thread(target=speak, args=("Hello, I am your Pi assistant",)).start()
    return jsonify({"status": "ok"})

# ── Face ───────────────────────────────────────────────────
@app.route('/face/add', methods=['POST'])
def face_add():
    try:
        name     = request.form.get('name', '').strip()
        greeting = request.form.get('greeting', '').strip()
        file     = request.files.get('image')
        if not name or not greeting or not file:
            return jsonify({"status": "error", "message": "name, greeting and image required"}), 400
        filename = secure_filename(f"{name}.jpg")
        path     = os.path.join(UPLOAD_FOLDER, filename)
        file.save(path)
        success = register_face(name, greeting, path)
        if success:
            return jsonify({"status": "ok", "message": f"{name} registered"})
        return jsonify({"status": "error", "message": "No face found in image"}), 400
    except Exception as e:
        return jsonify({"status": "error", "message": str(e)}), 500

@app.route('/face/list', methods=['GET'])
def face_list():
    try:
        return jsonify(list_faces())
    except Exception as e:
        return jsonify({"status": "error", "message": str(e)}), 500

@app.route('/face/delete', methods=['POST'])
def face_delete():
    try:
        name = request.json.get('name', '').strip()
        if delete_face(name):
            return jsonify({"status": "ok", "message": f"Deleted {name}"})
        return jsonify({"status": "error", "message": "Not found"}), 404
    except Exception as e:
        return jsonify({"status": "error", "message": str(e)}), 500

@app.route('/upload_faces', methods=['POST'])
def handle_upload_faces():
    """Faces from the NEW app: a JSON list, images as base64 data URLs.

        [{"id": "1", "face": "data:image/jpeg;base64,...", "speech": "Hi Ravi"}]

    A completely different shape from /upload-face below, which expects a
    multipart form with an actual file. The two apps disagree, so both are
    supported rather than one being broken.

    An entry with face and speech BOTH empty means delete that face — the same
    convention the new app uses for Q&A.
    """
    try:
        import base64
        data = request.get_json(silent=True)
        if not isinstance(data, list):
            return jsonify({"status": "error",
                            "message": "expected a JSON list"}), 400

        saved = deleted = failed = 0
        for item in data:
            if not isinstance(item, dict):
                continue
            fid = str(item.get('id', '')).strip()
            b64 = item.get('face', '') or ''
            speech = str(item.get('speech', '')).strip()
            if not fid:
                continue

            face_name = f"Face_{fid}"

            if not b64 and not speech:
                try:
                    delete_face(face_name)
                    deleted += 1
                except Exception as e:
                    print(f"[FACE] could not delete {face_name}: {e}")
                continue

            if not b64:
                # Greeting changed but no new photo. Re-registering without an
                # image would fail, so keep the existing embedding and only
                # update the words — if the store supports it.
                print(f"[FACE] {face_name}: speech only, no new image")
                continue

            try:
                if ',' in b64:
                    b64 = b64.split(',', 1)[1]
                img = base64.b64decode(b64)
                path = os.path.join(UPLOAD_FOLDER,
                                    secure_filename(f"{face_name}.jpg"))
                with open(path, 'wb') as f:
                    f.write(img)
                # register_face runs the detector: it returns False when there
                # is no face in the picture, which is worth reporting rather
                # than counting as success. A silently unregistered face looks
                # like recognition being broken later.
                if register_face(face_name, speech or face_name, path):
                    saved += 1
                    print(f"[FACE] registered {face_name}")
                else:
                    failed += 1
                    print(f"[FACE] {face_name}: no face found in the image")
            except Exception as e:
                failed += 1
                print(f"[FACE] {face_name}: {e}")

        return jsonify({"status": "ok", "saved": saved,
                        "deleted": deleted, "failed": failed}), 200
    except Exception as e:
        print(f"[FACE] Error: {e}")
        return jsonify({"status": "error", "message": str(e)}), 500


@app.route('/upload-face', methods=['POST'])
def handle_upload_face():
    try:
        face_index = request.form.get('faceIndex', '0')
        speech     = request.form.get('speech', '').strip()
        file       = request.files.get('image')
        if not file:
            return jsonify({"status": "error", "message": "No image file provided"}), 400
        if not speech:
            return jsonify({"status": "error", "message": "No greeting text provided"}), 400
        allowed = {'jpg', 'jpeg', 'png'}
        if not any(file.filename.lower().endswith(f'.{ext}') for ext in allowed):
            return jsonify({"status": "error", "message": "Only JPG, JPEG, PNG supported"}), 400
        face_name = f"Face_{face_index}"
        path = os.path.join(UPLOAD_FOLDER, secure_filename(f"{face_name}.jpg"))
        file.save(path)
        success = register_face(face_name, speech, path)
        if success:
            print(f"[FACE] Registered Face {face_index}")
            return jsonify({"status": "ok", "message": f"Face {face_index} registered"}), 200
        return jsonify({"status": "error", "message": "No face detected in image"}), 400
    except Exception as e:
        print(f"[FACE] Error: {e}")
        return jsonify({"status": "error", "message": str(e)}), 500

# ── Settings ───────────────────────────────────────────────
# ══════════════════════════════════════════════════════════════════════
# NETWORK LAYOUT
#   internal WiFi  (NET_IFACE, wlan0) = INTERNET, joins whatever the app sends
#   USB dongle     (AP_IFACE,  wlan1) = HOTSPOT the phone app connects through
# Both can be overridden in the service file. The hotspot is never touched by
# the internet-WiFi code below, so the phone stays connected while it works.
# ══════════════════════════════════════════════════════════════════════
NET_IFACE = os.environ.get("NET_IFACE", "wlan0")
AP_IFACE = os.environ.get("AP_IFACE") or (
    "wlan1" if os.path.exists("/sys/class/net/wlan1") else "wlan0")
ANNOUNCE_VOLUME = 20            # % for the spoken status announcements


def _nm(*args, timeout=40):
    return subprocess.run(["sudo", "nmcli", *args], capture_output=True,
                          text=True, timeout=timeout)


def _announce(text):
    """Speak a status line at ANNOUNCE_VOLUME, then back to normal volume."""
    try:
        from audio_utils import speak
        speak(text, volume=ANNOUNCE_VOLUME)
    except Exception as e:
        print(f"[ANNOUNCE] {e}")


# ══════════════════════════════════════════════════════════════════════
# APP CONNECTED -> eyes blue + "App connection successful" at 20 %
#
# "Connected" = the app holds the control session (/control/acquire).
# "Disconnected" = its heartbeats stopped for 15 s and the session expired.
# A watcher checks once a second. A short WiFi blip does NOT repeat the
# announcement: the same app re-acquires inside the 15 s and the session
# never ends. A robot restart clears sessions, so the first connect after
# power-on is announced.
# ══════════════════════════════════════════════════════════════════════
def _app_link_watcher():
    was = False
    while True:
        now = control_session.get_active_session() is not None
        if now != was:
            try:
                from eyes import set_app_connected
                set_app_connected(now)
            except Exception as e:
                print(f"[EYES] {e}")
            if now:
                print("[APP] connected")
                threading.Thread(target=_announce,
                                 args=("App connection successful",),
                                 daemon=True).start()
            else:
                print("[APP] disconnected")
            was = now
        time.sleep(1)


# ══════════════════════════════════════════════════════════════════════
# INTERNET WIFI FROM THE APP
#
# The app sends  GET /settings?wifi_ssid=<name>&wifi_password=<pass>&session_id=…
# Both were ignored before: the app showed success and nothing happened.
#
# Joins that network on NET_IFACE (internal WiFi). On success Giya says
# "Connected to <name>"; on failure "Could not connect to <name>" and the
# previous internet WiFi is brought back. Runs in the background - joining
# takes up to ~30 s and the app must get its reply first.
#
# Needs the app's control session, or anyone on the hotspot could repoint the
# robot's internet. Never touches hotspot (AP-mode) connections.
# ══════════════════════════════════════════════════════════════════════
_wifi_lock = threading.Lock()


def _active_conn(iface):
    out = _nm("-t", "-f", "NAME,DEVICE", "connection", "show", "--active").stdout
    for line in out.splitlines():
        name, _, dev = line.rpartition(":")
        if dev == iface:
            return name.replace("\\:", ":")
    return None


def _client_conns_for(ssid):
    """Saved non-hotspot WiFi connections whose SSID is ssid."""
    found = []
    out = _nm("-t", "-f", "NAME,TYPE", "connection", "show").stdout
    for line in out.splitlines():
        name, _, ctype = line.rpartition(":")
        name = name.replace("\\:", ":")
        if ctype not in ("802-11-wireless", "wifi"):
            continue
        g = _nm("-g", "802-11-wireless.ssid,802-11-wireless.mode",
                "connection", "show", name).stdout.split("\n")
        if len(g) >= 2 and g[0].strip() == ssid and g[1].strip() != "ap":
            found.append(name)
    return found


def _join_internet_wifi(ssid, password):
    with _wifi_lock:
        prev = _active_conn(NET_IFACE)
        print(f"[WIFI] joining '{ssid}' on {NET_IFACE} (was: {prev})")
        existing = _client_conns_for(ssid)
        created = False
        if existing:
            conn = existing[0]
            _nm("connection", "modify", conn, "wifi-sec.key-mgmt", "wpa-psk",
                "wifi-sec.psk", password, "connection.interface-name", NET_IFACE)
            r = _nm("connection", "up", conn)
        else:
            _nm("device", "wifi", "rescan", "ifname", NET_IFACE, timeout=15)
            r = _nm("device", "wifi", "connect", ssid, "password", password,
                    "ifname", NET_IFACE)
            conn = _active_conn(NET_IFACE)
            created = True

        if r.returncode == 0 and _active_conn(NET_IFACE):
            conn = _active_conn(NET_IFACE)
            # Prefer this network at the next boot over older saved ones.
            _nm("connection", "modify", conn, "connection.autoconnect", "yes",
                "connection.autoconnect-priority", "50")
            print(f"[WIFI] connected to '{ssid}' ({conn})")
            _announce(f"Connected to {ssid}")
            try:                            # a recharge may be waiting
                import ai_sync
                ai_sync.poke()
            except Exception as e:
                print(f"[AI SYNC] {e}")
            return

        err = (r.stderr or r.stdout).strip()[-200:]
        print(f"[WIFI] could not join '{ssid}': {err}")
        if created:
            for c in _client_conns_for(ssid):       # don't keep a broken profile
                if c != prev:
                    _nm("connection", "delete", c)
        if prev:
            _nm("connection", "up", prev)
            print(f"[WIFI] back on '{prev}'")
            _announce(f"Could not connect to {ssid}. Going back to the previous WiFi.")
        else:
            _announce(f"Could not connect to {ssid}.")


def request_internet_wifi(ssid, password, session_id):
    """Validate and start joining in the background. Returns (ok, state)."""
    active = control_session.get_active_session()
    if not active or session_id != active["session_id"]:
        return False, "no_control_session"
    ssid = (ssid or "").strip()          # "Arjun " from the app -> "Arjun"
    password = password or ""
    if not 1 <= len(ssid.encode()) <= 32:
        return False, "wifi_ssid must be 1-32 characters"
    if not 8 <= len(password) <= 63:
        return False, "wifi_password must be 8-63 characters"
    if NET_IFACE == AP_IFACE:
        return False, f"{NET_IFACE} is the hotspot - internet WiFi needs another adapter"
    if _wifi_lock.locked():
        return True, "busy"
    threading.Thread(target=_join_internet_wifi, args=(ssid, password),
                     daemon=True).start()
    return True, "connecting"


# ══════════════════════════════════════════════════════════════════════
# HOTSPOT NAME / PASSWORD FROM THE APP
#
# GET /settings?ap_ssid=<name>&ap_password=<pass>&session_id=...
# POST /hotspot {"ssid", "password", "session_id"}
# Renames the AP-mode connection on AP_IFACE (and optionally changes its
# password), then restarts it. The phone loses the hotspot, so the change runs
# 2 s after the reply. If the new hotspot does not come up, the old name and
# password are put back. Needs the app's control session.
# ══════════════════════════════════════════════════════════════════════
_ap_lock = threading.Lock()


def _hotspot_conn():
    """(uuid, ssid) of the hotspot connection on AP_IFACE, or (None, None)."""
    best = None
    out = _nm("-t", "-f", "UUID,TYPE,DEVICE", "connection", "show").stdout
    for line in out.splitlines():
        parts = line.split(":")
        if len(parts) < 3 or parts[1] not in ("802-11-wireless", "wifi"):
            continue
        uuid, dev = parts[0], parts[2]
        g = _nm("-g", "802-11-wireless.mode,connection.interface-name,"
                "802-11-wireless.ssid", "connection", "show", uuid).stdout.split("\n")
        if len(g) < 3 or g[0].strip() != "ap":
            continue
        rank = (dev == AP_IFACE, g[1].strip() == AP_IFACE)   # active one first
        if best is None or rank > best[0]:
            best = (rank, uuid, g[2].strip())
    return (best[1], best[2]) if best else (None, None)


def _change_hotspot(ssid, password):
    with _ap_lock:
        time.sleep(2)                    # the app gets its reply before the drop
        uuid, old_ssid = _hotspot_conn()
        if not uuid:
            print("[HOTSPOT] no hotspot connection found")
            _announce("Could not change the hotspot.")
            return
        old_psk = _nm("-s", "-g", "802-11-wireless-security.psk",
                      "connection", "show", uuid).stdout.strip()
        print(f"[HOTSPOT] '{old_ssid}' -> '{ssid}'"
              + (" (new password)" if password else ""))
        args = ["connection", "modify", uuid,
                "802-11-wireless.ssid", ssid, "connection.id", ssid]
        if password:
            args += ["wifi-sec.key-mgmt", "wpa-psk", "wifi-sec.psk", password]
        r = _nm(*args)
        if r.returncode == 0:
            r = _nm("connection", "up", uuid)
        if r.returncode == 0:
            print(f"[HOTSPOT] now '{ssid}'")
            _announce(f"Hotspot name changed to {ssid}. Please reconnect.")
            return

        print(f"[HOTSPOT] failed: {(r.stderr or r.stdout).strip()[-200:]} - restoring")
        back = ["connection", "modify", uuid,
                "802-11-wireless.ssid", old_ssid, "connection.id", old_ssid]
        if password and old_psk:
            back += ["wifi-sec.psk", old_psk]
        _nm(*back)
        _nm("connection", "up", uuid)
        _announce(f"Could not change the hotspot. It is still {old_ssid}.")


def request_hotspot_change(ssid, password, session_id):
    """Validate and start the change in the background. Returns (ok, state)."""
    active = control_session.get_active_session()
    if not active or session_id != active["session_id"]:
        return False, "no_control_session"
    ssid = (ssid or "").strip()
    password = password or ""
    if not 1 <= len(ssid.encode()) <= 32:
        return False, "ap_ssid must be 1-32 characters"
    if password and not (8 <= len(password) <= 63 and password.isascii()
                         and password.isprintable()):
        return False, "ap_password must be 8-63 characters"
    if _ap_lock.locked():
        return True, "busy"
    threading.Thread(target=_change_hotspot, args=(ssid, password),
                     daemon=True).start()
    return True, "changing"


@app.route('/hotspot', methods=['POST'])
def change_hotspot():
    body = request.get_json(silent=True) or {}
    ok, state = request_hotspot_change(
        body.get("ssid") or request.values.get("ap_ssid"),
        body.get("password") or request.values.get("ap_password"),
        body.get("session_id") or request.values.get("session_id"))
    if not ok:
        code = 423 if state == "no_control_session" else 400
        return jsonify({"status": "error", "message": state}), code
    return jsonify({"status": "ok", "hotspot": state,
                    "message": "The hotspot restarts in 2 s - reconnect to the new name."})


@app.route('/settings', methods=['GET'])
def get_settings():
    """Return the stored settings — and apply any setting passed as a query
    parameter on the way through.

    The app drives the volume slider with a GET to this route, with the value
    in the query string. This route used to ignore request.args entirely, so
    every slider movement got a 200 and changed nothing. See apply_volume().
    """
    wifi_state = None
    ssid = request.args.get('wifi_ssid')
    if ssid is not None:
        ok, wifi_state = request_internet_wifi(ssid, request.args.get('wifi_password'),
                                               request.args.get('session_id'))
        if not ok:
            code = 423 if wifi_state == "no_control_session" else 400
            return jsonify({"status": "error", "message": wifi_state}), code

    vol = request.args.get('volume')
    if vol is not None:
        try:
            save_settings({"volume": max(0, min(100, int(float(vol))))})
        except (TypeError, ValueError):
            print(f"[VOLUME] bad volume parameter {vol!r}")
        apply_volume(vol)
    hotspot_state = None
    ap_ssid = request.args.get('ap_ssid')
    if ap_ssid is not None:
        ok, hotspot_state = request_hotspot_change(
            ap_ssid, request.args.get('ap_password'), request.args.get('session_id'))
        if not ok:
            code = 423 if hotspot_state == "no_control_session" else 400
            return jsonify({"status": "error", "message": hotspot_state}), code

    out = load_settings()
    if wifi_state:
        out = dict(out, wifi=wifi_state)
    if hotspot_state:
        out = dict(out, hotspot=hotspot_state)
    return jsonify(out)

# ══════════════════════════════════════════════════════════════════════
# AI PLAN (monthly ChatGPT credit) - see ai_credit.py and ai_sync.py
#
# Codes are signed by Hutark's server and checked here with Hutark's public
# key, so these routes need no control session. Normally nobody calls
# /ai_plan/recharge: the robot fetches its own codes (ai_sync.py).
# ══════════════════════════════════════════════════════════════════════
def _ai_plan_recharged():
    threading.Thread(target=_announce,
                     args=("Thank you. My AI plan is recharged.",),
                     daemon=True).start()


@app.route('/ai_plan', methods=['GET'])
def ai_plan_status():
    return jsonify(dict(ai_credit.status(), status="ok"))


@app.route('/ai_plan/recharge', methods=['POST'])
def ai_plan_recharge():
    body = request.get_json(silent=True) or {}
    code = body.get("code") if isinstance(body, dict) else None
    code = code if isinstance(code, str) else ""
    ok, message, st = ai_credit.apply_code(code)
    if ok:
        _ai_plan_recharged()
    if ok or message == "code_already_used":
        import ai_sync                      # tell the server, in the background
        ai_sync.report_applied_async(code)
    return jsonify(dict(st, status="ok" if ok else "error", message=message)), \
        (200 if ok else 400)


@app.route('/ai_plan/sync', methods=['POST'])
def ai_plan_sync():
    """Check Hutark's server for paid recharges now (instead of waiting for
    the next background check). Safe to call any time."""
    import ai_sync
    result = ai_sync.sync_now()
    return jsonify(dict(result, plan=ai_credit.status())), \
        (200 if result["ok"] else 502)


@app.route('/settings', methods=['POST'])
def update_settings():
    try:
        data = request.json
        s = save_settings(data)
        # Storing the value is not enough on its own: nothing else in the
        # codebase touches the mixer, so without this the slider would still
        # be decorative.
        if isinstance(data, dict) and 'volume' in data:
            apply_volume(data['volume'])
        return jsonify({"status": "ok", "settings": s})
    except Exception as e:
        return jsonify({"status": "error", "message": str(e)}), 500

@app.route('/settings/apikey', methods=['POST'])
def set_apikey():
    try:
        key = request.json.get('api_key', '').strip()
        if not key:
            return jsonify({"status": "error", "message": "Empty key"}), 400
        with open("ai_config.json", "w") as f:
            json.dump({"openai_key": key}, f)
        return jsonify({"status": "ok", "message": "API key saved"})
    except Exception as e:
        return jsonify({"status": "error", "message": str(e)}), 500

# ── Save Audio ─────────────────────────────────────────────
@app.route('/save-audio', methods=['GET', 'POST'])
def save_audio():
    """Robot name and greeting, and optionally a full Q&A replacement.

    ── DATA LOSS FIXED HERE ────────────────────────────────────────────
    This used to do, unconditionally:

        qa_list = data.get('qa', [])
        ...build new_qa from it...
        save_qa(new_qa)

    The NEW app does not send a 'qa' field — it saves Q&A separately through
    /qa/add. So qa_list came back empty, new_qa was {}, and save_qa({}) WIPED
    EVERY SAVED Q&A. Silently: the endpoint returned 200 and logged "Replaced
    with 0 Q&As". Changing the robot's name would have erased its entire
    knowledge base.

    Now the Q&A store is only touched when a 'qa' field is actually PRESENT.
    An absent field means "not my business", which is different from an empty
    list meaning "delete everything" — and only the old app ever meant the
    latter.

    Also accepts GET, because the new app uses query parameters.
    """
    try:
        if request.method == 'POST':
            data = request.get_json(silent=True) or {}
            if not data:
                data = request.args.to_dict()
        else:
            data = request.args.to_dict()

        robot_name     = str(data.get('robotName', '')).strip()
        welcome_speech = str(data.get('welcomeSpeech', '')).strip()

        updates = {}
        if robot_name:
            updates["robot_name"] = robot_name
        if welcome_speech:
            updates["welcome_speech"] = welcome_speech
        if updates:
            save_settings(updates)

        # ONLY when the field is present. See the note above.
        if 'qa' in data and isinstance(data.get('qa'), list):
            new_qa = {}
            for item in data['qa']:
                q = str(item.get('question', item.get('q', ''))).strip().lower()
                a = str(item.get('answer',   item.get('a', ''))).strip()
                if q and a:
                    new_qa[q] = a
            # FLAT {question: answer}, matching what find_answer() reads.
            save_qa(new_qa)
            # The id map has to go with it, or deletes afterwards would look
            # up ids pointing at questions that no longer exist.
            _save_qa_ids({})
            print(f"[AUDIO] replaced the Q&A store with {len(new_qa)} entries")
        else:
            print("[AUDIO] no 'qa' field — Q&A store left alone")

        print(f"[AUDIO] name={robot_name!r} welcome={welcome_speech!r}")
        return jsonify({"status": "ok"}), 200
    except Exception as e:
        print(f"[AUDIO] Error: {e}")
        return jsonify({"error": str(e)}), 400

# ── Volume (explicit route) ────────────────────────────────
@app.route('/volume', methods=['GET', 'POST'])
def handle_volume():
    """A route of its own, in case the app is ever pointed at one.

    Deliberately NOT behind @require_control_session: volume is not a motion
    command, and locking it would mean the robot could not be quietened
    without first acquiring control.
    """
    body = request.get_json(silent=True) or {}
    value = (request.args.get('value') or request.args.get('volume')
             or body.get('value') or body.get('volume'))
    if value is None:
        return jsonify({"status": "ok",
                        "volume": load_settings().get('volume')}), 200
    try:
        value = max(0, min(100, int(float(value))))
    except (TypeError, ValueError):
        return jsonify({"status": "error",
                        "message": "volume must be a number"}), 400
    save_settings({"volume": value})
    ok = apply_volume(value)
    return jsonify({"status": "ok", "volume": value, "applied": ok}), 200

# ── Hardware Toggle ────────────────────────────────────────
def set_obstacle_avoidance(enabled, source="app"):
    """Shared by the app route and the gamepad (main.py)."""
    global hardware_enabled
    changed = bool(enabled) != hardware_enabled
    hardware_enabled = bool(enabled)
    print(f"[HARDWARE] {'Enabled' if hardware_enabled else 'Disabled'} "
          f"(from {source}){'' if changed else ' - no change'}")
    send_to_esp32(f"HARDWARE:{'ON' if hardware_enabled else 'OFF'}")
    # v1.4.1: announce only a real change. The app also re-sends the OA
    # state along with other switches (AUD), and Giya kept saying
    # "Obstacle avoidance on" when only the welcome speech was switched.
    if changed:
        _announce_switch("Obstacle avoidance " + ("on" if hardware_enabled else "off"))
    return hardware_enabled


def _announce_switch(text):
    try:
        import joystick_actions
        joystick_actions._say(text)
    except Exception as _je:
        print(f"[HARDWARE] announce failed: {_je}")


# ── AUD (welcome speech) + ranges from the app (v1.4.0, as Lisa) ────
# Two switches, as on Lisa:
#   OA  (/hardware, /obstacle_avoidance)  stop before something in front
#   AUD (/aud?value=on|off)               say the welcome speech when a person
#                                         comes close  - each works on its own
# and two sliders:
#   /obstacle_range?value=<cm>   stop when closer than this  (firmware OBST:)
#   /speech_range?value=<cm>     greet when closer than this (firmware DETECT:)
# Saved in settings.json and sent to the ESP32 at start-up and whenever it
# resets (firmware v2; older firmware ignores them).
RANGE_MIN_CM, RANGE_MAX_CM = 10, 300


def _load_pref(key, default):
    try:
        return load_settings().get(key, default)
    except Exception:
        return default


def _clamp_cm(v, default):
    try:
        return max(RANGE_MIN_CM, min(RANGE_MAX_CM, int(float(v))))
    except (TypeError, ValueError):
        return default


aud_enabled = bool(_load_pref("aud_enabled", True))
obstacle_range_cm = _clamp_cm(_load_pref("obstacle_range_cm", 50), 50)
speech_range_cm = _clamp_cm(_load_pref("speech_range_cm", 150), 150)
_pref_timer = None


def send_ranges():
    send_to_esp32(f"OBST:{obstacle_range_cm}")
    send_to_esp32(f"DETECT:{speech_range_cm}")
    send_to_esp32(f"AUD:{'ON' if aud_enabled else 'OFF'}")


threading.Timer(3.5, send_ranges).start()


def _save_prefs_soon():
    """A dragged slider sends many values: save 1 s after the last one."""
    global _pref_timer
    if _pref_timer:
        _pref_timer.cancel()

    def save():
        try:
            save_settings({"aud_enabled": aud_enabled,
                           "obstacle_range_cm": obstacle_range_cm,
                           "speech_range_cm": speech_range_cm})
        except Exception as e:
            print(f"[RANGE] could not save: {e}")
    _pref_timer = threading.Timer(1.0, save)
    _pref_timer.daemon = True
    _pref_timer.start()


@app.route('/aud', methods=['GET'])
@app.route('/audience', methods=['GET'])
@require_control_session
def handle_aud():
    global aud_enabled
    before = aud_enabled
    v = (request.args.get('value') or request.args.get('state') or '').strip().lower()
    if v in ('on', 'up', '1', 'true', 'yes'):
        aud_enabled = True
    elif v in ('off', 'down', '0', 'false', 'no'):
        aud_enabled = False
    else:                                   # no value: toggle
        aud_enabled = not aud_enabled
    if aud_enabled != before:               # v1.4.1: say what really changed
        _announce_switch("Welcome speech " + ("on" if aud_enabled else "off"))
    send_to_esp32(f"AUD:{'ON' if aud_enabled else 'OFF'}")
    _save_prefs_soon()
    print(f"[AUD] welcome speech when a person comes: {'ON' if aud_enabled else 'OFF'}")
    return jsonify({"status": "ok", "command": "aud",
                    "value": "on" if aud_enabled else "off", "aud": aud_enabled}), 200


def _range_request(kind):
    global obstacle_range_cm, speech_range_cm
    raw = (request.args.get('value') or request.args.get('cm')
           or request.args.get('range') or '').strip()
    try:
        cm = max(RANGE_MIN_CM, min(RANGE_MAX_CM, int(round(float(raw)))))
    except ValueError:
        return jsonify({"status": "error",
                        "message": f"value must be cm ({RANGE_MIN_CM}-{RANGE_MAX_CM})"}), 400
    if kind == "obstacle":
        obstacle_range_cm = cm
        send_to_esp32(f"OBST:{cm}")
    else:
        speech_range_cm = cm
        send_to_esp32(f"DETECT:{cm}")
    _save_prefs_soon()
    print(f"[RANGE] {kind} {cm} cm")
    return jsonify({"status": "ok", f"{kind}_range": cm,
                    "obstacle_range": obstacle_range_cm,
                    "speech_range": speech_range_cm}), 200


@app.route('/obstacle_range', methods=['GET'])
@require_control_session
def handle_obstacle_range():
    return _range_request("obstacle")


@app.route('/speech_range', methods=['GET'])
@app.route('/speech_distance', methods=['GET'])
@app.route('/greeting_range', methods=['GET'])
@app.route('/greet_range', methods=['GET'])
@app.route('/detect_range', methods=['GET'])
@app.route('/person_range', methods=['GET'])
@app.route('/aud_range', methods=['GET'])
@require_control_session
def handle_speech_range():
    return _range_request("speech")


@app.route('/hardware', methods=['GET'])
@app.route('/obstacle_avoidance', methods=['GET'])
@require_control_session
def handle_hardware():
    """Obstacle avoidance on or off.

    TWO paths and TWO parameter names, because the apps disagree:

        old app : /hardware?state=on|off
        new app : /obstacle_avoidance?value=up|down

    The new app was getting a 404 on every toggle — the switch moved in the
    UI and nothing reached the robot. "up" means enabled, matching the
    slider-style control the app uses.
    """
    raw = (request.args.get('state')
           or request.args.get('value')
           or 'on').strip().lower()
    set_obstacle_avoidance(raw in ('on', 'up', 'true', 'yes', '1', 'enabled'),
                           source=repr(raw))
    return jsonify({"status": "ok", "hardware": hardware_enabled,
                    "obstacle_avoidance": hardware_enabled}), 200


# ══════════════════════════════════════════════════════════════════════
# MOVEMENT KEEPALIVE
#
# One /move per button press is not enough to hold the robot moving. Two
# possibilities, and the keepalive is right for both:
#
#   IF THE FIRMWARE HAS A WATCHDOG — Ben's and Luna's do:
#       if (millis() - lastCmdTime > 500 && robotMoving) stopMotors();
#   then the motors stop half a second after the last command, however long
#   the button is held. That watchdog should STAY: it is the only thing that
#   halts the robot if this Pi dies mid-drive. What it needs is feeding.
#
#   IF THE FIRMWARE HAS NO WATCHDOG, one MOVE:forward makes the robot drive
#   until something else stops it — so a lost release event, a closed app or a
#   dropped WiFi connection means it keeps going. Then the hold timeout below
#   is the only stop that exists, which makes it more important, not less.
#
# Check which you have:  grep -n lastCmdTime <your>.ino
#
# ─── THE TRADE-OFF, MEASURED ON LUNA ────────────────────────────────────
#   HOLD = 8s   app sends once, held 5s ......  5.0s  correct
#               app dies mid-press ...........  8.0s  runaway
#               client repeats 1s, dies ...... 11.0s  runaway, and WORSE
#   HOLD = 2s   app sends once, held 5s ......  2.0s  CUT OFF after 2s
#               client repeats 1s, held 5s ...  5.0s  correct
#
# A client that repeats makes a crash last LONGER at a long timeout, because
# every repeat pushes the deadline out again. So a short timeout only works
# once EVERY client repeats.
#
# Keep 8.0 while the app sends one request per press. Drop to 2.0 only after
# the app repeats every second — otherwise the D-pad dies after two seconds
# and it looks like this change broke it.
# ══════════════════════════════════════════════════════════════════════
MOVE_KEEPALIVE_SEC = 0.3      # must be comfortably under the firmware's 0.5s
MOVE_HOLD_TIMEOUT  = 8.0      # see above before changing

_move_dir      = "stop"
_move_deadline = 0.0
_move_lock     = threading.Lock()


def stop_movement():
    """Clear the keepalive and stop. Used by shutdown and restart.

    Clearing the direction BEFORE sending the stop matters: otherwise the
    keepalive thread resends the old direction 300ms later and the robot
    carries on after being told to stop.
    """
    global _move_dir
    with _move_lock:
        _move_dir = "stop"
    send_to_esp32("MOVE:stop")


def _move_keepalive():
    global _move_dir
    while True:
        time.sleep(MOVE_KEEPALIVE_SEC)
        with _move_lock:
            d, deadline = _move_dir, _move_deadline
        if d == "stop":
            continue                       # idle: no serial traffic at all
        if time.time() > deadline:
            with _move_lock:
                _move_dir = "stop"
            print(f"[MOVE] no refresh for {MOVE_HOLD_TIMEOUT:.0f}s — stopping")
            send_to_esp32("MOVE:stop")
            continue
        send_to_esp32(f"MOVE:{d}", quiet=True)


# ── Movement ───────────────────────────────────────────────
@app.route('/move', methods=['GET'])
@require_control_session
def handle_move():
    global _move_dir, _move_deadline
    direction = request.args.get('dir', 'stop')
    # The app says 'back'; the firmware expects 'backward'. Harmless if this
    # firmware accepts either, and necessary if it does not.
    if direction == 'back':
        direction = 'backward'

    with _move_lock:
        changed = (direction != _move_dir)
        _move_dir = direction
        _move_deadline = time.time() + MOVE_HOLD_TIMEOUT

    # Sent at once, so the robot reacts on the press rather than on the next
    # keepalive tick up to 300ms later.
    send_to_esp32(f"MOVE:{direction}", quiet=not changed)
    if changed:
        print(f"[MOVE] {direction}")
    return "OK", 200

@app.route('/speed', methods=['GET'])
@require_control_session
def handle_speed():
    value = request.args.get('value', '50')
    print(f"[SIGNAL] SPEED: {value}")
    send_to_esp32(f"SPEED:{value}")
    return "OK", 200

@app.route('/topspeed', methods=['GET'])
@require_control_session
def handle_topspeed():
    value = request.args.get('value', '50')
    print(f"[SIGNAL] TOPSPEED: {value}")
    send_to_esp32(f"TOPSPEED:{value}")
    return "OK", 200

# ── Position ───────────────────────────────────────────────
@app.route('/position', methods=['GET'])
@require_control_session
def handle_position():
    part  = request.args.get('part', '')
    value = request.args.get('value', '1000')
    hand  = request.args.get('hand', 'left')
    print(f"[SIGNAL] POSITION: {part} -> {value} ({hand})")
    send_to_esp32(f"POS:{part}:{value}:{hand}")
    return "OK", 200

@app.route('/hand', methods=['GET'])
@require_control_session
def handle_hand():
    value = request.args.get('value', 'left')
    print(f"[SIGNAL] HAND: {value}")
    send_to_esp32(f"HAND:{value}")
    return "OK", 200

@app.route('/home', methods=['GET'])
@require_control_session
def handle_home():
    print("[SIGNAL] HOME")
    send_to_esp32("HOME")
    return "OK", 200

@app.route('/save_pose', methods=['GET'])
@require_control_session
def handle_save_pose():
    pos  = request.args.get('pos', '')
    hand = request.args.get('hand', 'left')
    parts = ['headLR','headUD','lateral','shoulder','forearm','elbow','wrist','fingers']
    pose_data = {'hand': hand, 'servos': {}}
    for part in parts:
        val = request.args.get(part)
        if val is not None:
            pose_data['servos'][part] = int(val)
    poses = load_poses()
    poses[str(pos)] = pose_data
    save_poses(poses)
    print(f"[POSE] Saved pose {pos}: {pose_data}")
    send_to_esp32(f"SAVE_POSE:{pos}")
    return "OK", 200

# ── Eyes ───────────────────────────────────────────────────
@app.route('/eyes1', methods=['GET'])
@app.route('/eyes2', methods=['GET'])
@app.route('/eyes3', methods=['GET'])
@require_control_session
def handle_eyes():
    eye = request.path[-1]
    print(f"[SIGNAL] EYES: {eye}")
    send_to_esp32(f"EYES:{eye}")
    try:
        from eyes import set_state
        set_state(f"eyes{eye}")
    except Exception as e:
        print(f"[EYES] Error: {e}")
    return "OK", 200

# ══════════════════════════════════════════════════════════════════════
# EYE COLOUR SLIDER
#   GET /eyes/color?r=92&g=0&b=255&session_id=...
# The slider fires many requests a second while it moves. The LEDs change on
# every one; the colour is SAVED only once the slider has been still for a
# second, so dragging it does not hammer the SD card with writes.
# ══════════════════════════════════════════════════════════════════════
_color_save_timer = None
_color_save_lock = threading.Lock()


def _save_eye_color(rgb):
    try:
        save_settings({"eye_color": list(rgb)})
        print(f"[EYES] colour saved {rgb}")
    except Exception as e:
        print(f"[EYES] could not save colour: {e}")


@app.route('/eyes/color', methods=['GET', 'POST'])
@require_control_session
def handle_eye_color():
    global _color_save_timer
    body = request.get_json(silent=True) or {}
    try:
        r, g, b = (int(float(request.args.get(k, body.get(k))))
                   for k in ("r", "g", "b"))
    except (TypeError, ValueError):
        return jsonify({"status": "error",
                        "message": "r, g and b must be numbers 0-255"}), 400
    try:
        from eyes import set_color
        rgb = set_color(r, g, b)
    except Exception as e:
        print(f"[EYES] Error: {e}")
        return jsonify({"status": "error", "message": str(e)}), 500
    with _color_save_lock:
        if _color_save_timer:
            _color_save_timer.cancel()
        _color_save_timer = threading.Timer(1.0, _save_eye_color, args=(rgb,))
        _color_save_timer.daemon = True
        _color_save_timer.start()
    return jsonify({"status": "ok", "color": list(rgb)}), 200


@app.route('/mode1', methods=['GET'])
@app.route('/mode2', methods=['GET'])
@app.route('/mode3', methods=['GET'])
@require_control_session
def handle_mode():
    mode  = request.path[-1]
    value = request.args.get('value', 'A')
    print(f"[SIGNAL] MODE {mode}: {value}")
    send_to_esp32(f"MODE:{mode}:{value}")
    return "OK", 200

# ── Loop ───────────────────────────────────────────────────
@app.route('/loop_start', methods=['GET'])
@require_control_session
def handle_loop_start():
    global loop_running, loop_thread
    print("[SIGNAL] LOOP: START")
    loop_running = True
    loop_thread  = threading.Thread(target=run_loop, daemon=True)
    loop_thread.start()
    send_to_esp32("LOOP:START")
    return "OK", 200

@app.route('/loop_stop', methods=['GET'])
@require_control_session
def handle_loop_stop():
    global loop_running
    print("[SIGNAL] LOOP: STOP")
    loop_running = False
    send_to_esp32("LOOP:STOP")
    return "OK", 200

# ── Stop button (v1.4.0, as Lisa): wheels, pose loop AND talking ────
@app.route('/estop', methods=['GET'])
@app.route('/stop_speaking', methods=['GET'])
@require_control_session
def handle_estop():
    global loop_running
    print(f"[STOP] {request.path} from the app")
    loop_running = False
    send_to_esp32("MOVE:stop")
    stopped = False
    try:
        from audio_utils import stop_speaking
        stopped = stop_speaking("app-estop")
    except Exception as e:
        print(f"[STOP] could not stop speech: {e}")
    return jsonify({"status": "ok", "message": "emergency_stop", "base": "stopped",
                    "speech_stopped": stopped}), 200


@app.route('/loop_undo', methods=['GET'])
@require_control_session
def handle_loop_undo():
    print("[SIGNAL] LOOP: UNDO")
    poses = load_poses()
    if poses:
        last_key = str(max(poses.keys(), key=int))
        del poses[last_key]
        save_poses(poses)
        print(f"[LOOP] Deleted pose {last_key}")
    send_to_esp32("LOOP:UNDO")
    return "OK", 200

@app.route('/loop_delete', methods=['GET'])
@require_control_session
def handle_loop_delete():
    print("[SIGNAL] LOOP: DELETE ALL")
    save_poses({})
    send_to_esp32("LOOP:DELETE")
    return "OK", 200

@app.route('/select_model', methods=['GET'])
@require_control_session
def handle_select_model():
    name = request.args.get('name', 'None')
    print(f"[SIGNAL] MODEL: {name}")
    send_to_esp32(f"MODEL:{name}")
    return "OK", 200

# ── Shutdown ───────────────────────────────────────────────
@app.route('/shutdown', methods=['GET'])
@require_control_session
def handle_shutdown():
    threading.Thread(target=do_shutdown, daemon=True).start()
    return jsonify({"status": "ok", "message": "Shutting down..."}), 200

@app.route('/restart', methods=['GET'])
@require_control_session
def handle_restart():
    def do_restart():
        try:
            from eyes import set_state
            set_state("obstacle")
        except: pass
        stop_movement()
        send_to_esp32("HOME")
        time.sleep(5)
        # Call reboot DIRECTLY.
        #
        # The Popen("sleep 2 && reboot") + os._exit(0) pattern that was here
        # does not work under systemd: os._exit kills this process, systemd
        # tears down the whole cgroup, and the scheduled child dies before it
        # runs. Confirmed on this robot's journal — "Deactivated successfully"
        # followed by "Scheduled restart job" — so the service simply came back
        # and the Pi never rebooted.
        subprocess.run(["sudo", "/sbin/reboot"])
    threading.Thread(target=do_restart, daemon=True).start()
    return jsonify({"status": "ok", "message": "Restarting..."}), 200

# ── App actions: Mode / Run / Loop ─────────────────────────
# The app's control screen sends
#     /mode?value=Mode 1   /run?value=Run 2   /loop?value=Loop 3
# These used to 404. Each is forwarded to the ESP32 as MODE:<n>, RUN:<n>,
# LOOP:<n> and remembered so /status can report it. What each number should
# actually DO goes in ACTION_HANDLERS below (empty = forward only).
import re
app_actions = {"mode": None, "run": None, "loop": None}

# (kind, number) -> function to run on the Pi. Example:
#     ("loop", 1): lambda: handle_loop_start(),
ACTION_HANDLERS = {}


def run_app_action(kind, n, source="app"):
    """Shared by the app route and the gamepad (main.py)."""
    app_actions[kind] = n
    print(f"[ACTION] {kind.upper()} {n} (from {source})")
    send_to_esp32(f"{kind.upper()}:{n}")
    handler = ACTION_HANDLERS.get((kind, n))
    if handler:
        threading.Thread(target=handler, daemon=True).start()


@app.route('/mode', methods=['GET'])
@app.route('/run', methods=['GET'])
@app.route('/loop', methods=['GET'])
@require_control_session
def handle_app_action():
    kind = request.path.strip('/')
    raw = request.args.get('value', '')
    m = re.search(r'(\d+)', raw)
    if not m:
        return jsonify({"status": "error",
                        "message": f"no number in value {raw!r}"}), 400
    run_app_action(kind, int(m.group(1)), source=repr(raw))
    return jsonify({"status": "ok", kind: int(m.group(1))}), 200


@app.errorhandler(404)
def _log_unknown_route(e):
    """Log every request to a path that does not exist.

    Worth having permanently. On Luna, four features were silently broken
    because the app called an endpoint the server had never implemented —
    /fingers, /hardware, /upload-face and /topspeed all returned 404 with
    nothing in the log, and each was found only when somebody noticed a
    control did nothing. This turns that class of problem into one grep.
    """
    q = ("?" + request.query_string.decode()) if request.query_string else ""
    print(f"[404] {request.method} {request.path}{q}  from {request.remote_addr}"
          f"  <- the app wants an endpoint that does not exist")
    return jsonify({"status": "error", "message": "unknown endpoint",
                    "path": request.path}), 404


# ── Start ──────────────────────────────────────────────────
def start_server():
    threading.Thread(target=_move_keepalive, daemon=True).start()
    threading.Thread(target=_app_link_watcher, daemon=True).start()
    try:
        import ai_sync                      # fetch paid AI-plan recharges
        ai_sync.start(on_recharged=_ai_plan_recharged)
    except Exception as e:
        print(f"[AI SYNC] not started: {e}")
    print(f"[MOVE] keepalive {MOVE_KEEPALIVE_SEC}s, "
          f"hold timeout {MOVE_HOLD_TIMEOUT}s")

    # Re-apply the saved volume at boot. ALSA mixer levels are not persisted
    # by this robot, so without this the slider's effect lasts only until the
    # next restart and the customer has to set it again every time.
    try:
        apply_volume(load_settings().get('volume', 80))
    except Exception as e:
        print(f"[VOLUME] could not apply saved volume at boot: {e}")

    try:
        # threaded=True matters: without it Flask serves one request at a
        # time, so a slow /position or /status call can delay the button
        # RELEASE event — and the robot keeps driving until the hold timeout.
        app.run(host='0.0.0.0', port=5000, debug=False, threaded=True)
    except OSError as e:
        # Do not carry on half-dead. Letting this bubble out of the thread
        # means the robot prints "Server started on port 5000" while serving
        # nothing, and the app is simply unreachable with one line in the log.
        print(f"[HTTP] *** CANNOT BIND PORT 5000: {e} ***")
        print("[HTTP] The app will NOT work. Find the process:")
        print("[HTTP]     sudo lsof -i :5000")
        os._exit(1)          # let systemd restart us rather than run broken

# ── ChatGPT on / off from the app (v1.4.3, as Lisa and Ben) ─────────
@app.route('/online_chat', methods=['GET'])
def handle_online_chat():
    enabled = (request.args.get('enabled') or request.args.get('value') or 'false').lower()
    on = enabled in ('true', '1', 'on', 'yes', 'up')
    save_settings({'chatgpt_enabled': on})
    print(f"[AI] online chat (ChatGPT) {'ON' if on else 'OFF'} from the app")
    return jsonify({"status": "ok", "enabled": "true" if on else "false"}), 200


# ── Talk to Giya from the phone (v1.4.2) - see voice_ask.py ─────────
from voice_ask import voice_bp
app.register_blueprint(voice_bp)

if __name__ == '__main__':
    start_server()