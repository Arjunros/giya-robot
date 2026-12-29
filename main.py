import time, os, threading, struct, subprocess, re, difflib
from server import start_server, send_to_esp32
import server
from settings import load_settings
from audio_utils import (record_audio, speak, spoke_since, record_utterance,
                         record_question, warm_tts, prepare_speech,
                         speech_stopped_since)
import audio_utils
from qa_store import find_answer, save_qa
from face_utils import scan_face_from_camera

# ── Shutdown flag ──────────────────────────────────────────
shutdown_in_progress = False

# ── Joystick config ────────────────────────────────────────
JOYSTICK_DEV = "/dev/input/js0"
DEADZONE     = 5000
EVENT_SIZE   = 8
EVENT_FMT    = "IhBB"

joy_axis     = [0] * 8
joy_buttons  = [0] * 15
joy_dir      = "stop"
joy_speed    = 70

# Gamepad action buttons. Override in settings.json, e.g.
#   "joy_buttons": {"obstacle": 4, "mode": 5, "run": 10, "loop": 11}
# Find your pad's numbers with:  jstest /dev/input/js0
# Each press of mode/run/loop cycles 1 -> 2 -> 3 -> 1.
JOY_ACTION_DEFAULTS = {"obstacle": 4, "mode": 5, "run": 10, "loop": 11}
JOY_ACTION_COUNT    = 3


def _joy_action_map():
    m = dict(JOY_ACTION_DEFAULTS)
    try:
        m.update({k: int(v) for k, v in
                  (load_settings().get("joy_buttons") or {}).items()})
    except Exception as e:
        print(f"[JOY] bad joy_buttons in settings.json: {e}")
    return {btn: action for action, btn in m.items()}


def _say(text):
    threading.Thread(target=speak, args=(text,), daemon=True).start()


def joy_action(action):
    if action == "obstacle":
        on = server.set_obstacle_avoidance(not server.hardware_enabled,
                                           source="gamepad")
        _say(f"Obstacle avoidance {'on' if on else 'off'}")
    elif action in ("mode", "run", "loop"):
        cur = server.app_actions.get(action) or 0
        n = cur % JOY_ACTION_COUNT + 1
        server.run_app_action(action, n, source="gamepad")
        _say(f"{action} {n}")

# ── Factory defaults ───────────────────────────────────────
FACTORY_ROBOT_NAME = "Giya"
FACTORY_WIFI_SSID  = "GiyaRobot"
FACTORY_WIFI_PASS  = "giya1234"
FACTORY_IP         = "192.168.4.1"

# ══════════════════════════════════════════════════════════════════════
# WAKE WORD
#
# Whisper does not know the word "Giya" exists, so it reaches for the nearest
# English word it does know. The journal shows the spread: 'gia' one time,
# 'yeah' another. The real fix is the initial_prompt in whisper_worker.py,
# which puts the name in the decoder's hypothesis space; this list is the
# safety net under it.
#
# TWO TIERS, deliberately:
#
#   WAKE_WORDS        matched anywhere in the utterance, on word boundaries.
#   WAKE_WORDS_ALONE  matched ONLY when it is the entire utterance.
#
# The second tier exists because the most common mistranscriptions of "Giya"
# are also ordinary English words. "yeah" inside a sentence is somebody in the
# room agreeing with something, not a summons — putting it in the first tier
# would have Giya interrupt every conversation held near her. As the whole
# utterance, after a 3-second recording, it is almost certainly aimed at her.
#
# "ga" is in NEITHER list. Matching is by word boundary now, but "ga" is still
# a real word-sized fragment in plenty of speech, and it was firing on
# "again", "garden" and "regard" back when matching was a bare substring test.
# ══════════════════════════════════════════════════════════════════════
WAKE_WORDS = [
    "giya", "geya", "gia", "gya", "gea", "giyah", "guia",
    "jiya", "jia", "jeya", "gaia", "giyya", "geeya", "giyaa",
    "hey giya", "hi giya", "ok giya", "okay giya",
    "giya please", "please giya", "dear giya",
]

WAKE_WORDS_ALONE = {"yeah", "yea", "ya", "yah", "gear", "kia", "kiya",
                    "hiya", "gaya", "diya", "dia", "geer"}

# ── Sound-alike matching ──────────────────────────────────────────────
# Whisper spells the same "Giya" a dozen ways: giya, geeya, jiyah, guia,
# giyya... Listing every one is a losing game, so any single word with the
# SHAPE  g/j + i/e sound + optional y + a  counts as the name:
#
#     giya geya gia gya jiya jia jeya giyah giyya geeya guia jiyaa ...
#
# It does NOT match "ga", "gaya", "idea", "via", "again", "garden": the
# middle i/e/y sound is required and the word must be exactly this shape.
_NAME_SHAPE = re.compile(
    r'^(?:g|j|gh|gu)(?:(?:i|e|ee|ie|ii|ea|ei)y*|y+)(?:a|aa|ah|aah)$')

# Word-boundary matching. The old version used `w in text`, so a single-syllable
# variant like "gia" matched inside "Nigeria" or "logical". Requiring whole
# words removes a whole class of false triggers at no cost.
_WAKE_RE = re.compile(
    r'\b(' + '|'.join(re.escape(w) for w in sorted(WAKE_WORDS, key=len,
                                                   reverse=True)) + r')\b')


def _extra_wake_words():
    """Spellings added in settings.json -> "wake_words_extra": [...]
    Read each time, so adding one needs no restart."""
    try:
        from settings import load_settings
        return {str(w).strip().lower()
                for w in load_settings().get("wake_words_extra", []) if w}
    except Exception:
        return set()


# ── Custom robot name (v1.4.0, as Lisa - sir) ──────────────
# The app saves the name the user typed (settings.json "robot_name"); it is
# used until it is changed, no restart. The robot then also wakes for that
# name and "hey <name>"; the Giya words above keep working. Names under 3
# letters are not used as a wake word ("Hi", "Ok" would wake her all the time).
CUSTOM_NAME_MIN_LETTERS = 3

# Wake check on long room talk (TV, people): the recording hit its 3 s speech
# limit. Only the first WAKE_CHECK_S (0.5 s pre-roll + ~2 s of speech) is
# checked for the name, so Whisper is not busy (and Giya deaf) for seconds.
WAKE_CHECK_S = 2.5


def robot_name() -> str:
    """The name as the user typed it, or FACTORY_ROBOT_NAME."""
    try:
        name = str(load_settings().get("robot_name", "")).strip()
    except Exception:
        name = ""
    return name[:30] or FACTORY_ROBOT_NAME


def _name_re():
    """Regex for the custom name as whole words, or None."""
    words = re.findall(r"[a-z0-9']+", robot_name().lower())
    if not words or len("".join(words)) < CUSTOM_NAME_MIN_LETTERS:
        return None
    return re.compile(r"\b(?:(?:hey|hi|ok|okay) )?"
                      + r" ".join(re.escape(w) for w in words) + r"\b")


def _name_hint() -> str:
    """"Giya" plus the name from the app, for Whisper's hotwords."""
    name = robot_name()
    return "Giya" if name.lower() == "giya" else f"Giya, {name}"


def is_wake_word(text: str) -> bool:
    t = (text or "").lower().strip()
    if not t:
        return False
    if _WAKE_RE.search(t):
        return True
    name_re = _name_re()
    if name_re and name_re.search(" ".join(re.findall(r"[a-z0-9']+", t))):
        return True
    words = re.findall(r"[a-z]+", t)
    if any(_NAME_SHAPE.match(w) for w in words):
        return True
    extra = _extra_wake_words()
    if extra and (set(words) & extra or any(e in t for e in extra if " " in e)):
        return True
    # Single-word utterances only — see the note above.
    return len(words) == 1 and words[0] in WAKE_WORDS_ALONE


# FAST_SPEECH_V1 - one breath: "Giya, what time is it?" -> the question part.
def question_in(text: str) -> str:
    """The words around the name, if they make a question (3+ words);
    otherwise "" (the name alone, "hey Giya", "Giya please" ...)."""
    t = (text or "").lower().strip()
    name_re = _name_re()
    named = name_re.search(" ".join(re.findall(r"[a-z0-9']+", t))) if name_re else None
    m = _WAKE_RE.search(t)
    if named and not m:
        t = " ".join(re.findall(r"[a-z0-9']+", t))
        rest = t[:named.start()] + " " + t[named.end():]
    elif m:
        rest = t[:m.start()] + " " + t[m.end():]
    else:
        rest = " ".join(w for w in t.split()
                        if not _NAME_SHAPE.match(re.sub(r"[^a-z]", "", w)))
    words = [w for w in rest.split()
             if w not in ("hey", "hi", "hello", "ok", "okay", "please", "dear")]
    return " ".join(words) if len(words) >= 3 else ""


def log_near_miss(text: str):
    """Print words that SOUND close to Giya but did not wake her.

    After testing, run:   journalctl -u piassistant | grep "near miss"
    If a word there is what Whisper wrote when you said "Giya", add it to
    "wake_words_extra" in settings.json. No code change, no restart.
    """
    for w in re.findall(r"[a-z]+", (text or "").lower()):
        if len(w) < 3:
            continue
        r = difflib.SequenceMatcher(None, w, "giya").ratio()
        if r >= 0.6:
            print(f"[WAKE] near miss: {w!r} in {text!r} (similarity {r:.2f})")


# Whisper's stock inventions on silence. Without this, "you" or "thank you"
# from an empty room reaches the "hi" branch below and Giya announces
# "Please look at the camera" to nobody.
#
# "yeah" is NOT in this set any more. It was in both this set and the wake
# list, and is_noise() ran FIRST in the listening loop — so a bare "yeah" was
# discarded as a hallucination before the wake check ever saw it, and never
# appeared in the journal at all. That is why 'gia' woke her and 'yeah' never
# did. The loop below now checks the wake word first, which is the ordering
# this set always assumed.
_NOISE = {"", ".", "you", "thank you", "thanks", "okay", "ok", "oh", "hmm",
          "uh", "um", "bye", "hello", "hi", "so", "the",
          "thanks for watching", "subs by", "subscribe"}


def is_noise(text: str) -> bool:
    t = (text or "").strip().lower().rstrip(".!?,")
    return t in _NOISE


# ── Eye helper ─────────────────────────────────────────────
def set_eye(state):
    try:
        from eyes import set_state
        set_state(state)
    except: pass


# ══════════════════════════════════════════════════════════════════════
# SPEECH TO TEXT
#
# The model is loaded ONCE, at first use, and reused.
#
# The previous version forked a fresh process and reloaded Whisper for every
# single utterance. On a Pi 5 that load is the 15-second gap that showed up in
# the log between "[MIC] Saved" and the next "[MIC] Recording":
#
#     11:32:53  Recording 3s
#     11:32:56  Saved
#     11:33:11  Heard: ''        <- 15 seconds later
#     11:33:11  Recording 3s
#
# So Giya was listening for 3 seconds out of every 18 — about 17% of the time.
# Anything said in the other 15 seconds was never recorded at all. The mic, the
# gain and the model were all fine; the robot simply was not listening when
# people spoke.
#
# The fork was presumably there to isolate a ctranslate2 crash. That is a real
# risk, but paying 15 seconds per utterance to avoid it makes the robot
# unusable — and a crash would now be visible in the log rather than silent.
# ══════════════════════════════════════════════════════════════════════

# The model lives in a SEPARATE, LONG-LIVED process — see whisper_worker.py.
#
# This robot segfaults inside faster-whisper: SIGSEGV in native code, which no
# try/except can catch. The original code forked a child per utterance and so
# never saw it — the child crashed, the parent got "" back, and the symptom
# was "[STT] Heard: ''" every time with a 15-second delay. Those were one
# cause: the delay was the model reloading on each fork, the empty results
# were the crash.
#
# Neither of the obvious structures works. Fork-per-utterance isolates the
# crash but reloads the model constantly; running in-process keeps the model
# warm but one crash kills the service. A persistent worker does both.


def transcribe(wav_path: str, max_s=None) -> str:
    """max_s: only the first max_s seconds (long room talk, v1.4.0)."""
    if not wav_path or not os.path.exists(wav_path):
        return ""
    if shutdown_in_progress:
        try: os.remove(wav_path)
        except: pass
        return ""
    from whisper_worker import transcribe as _t
    t0 = time.monotonic()
    text = _t(wav_path, hotwords=_name_hint(), max_s=max_s)
    print(f"[LAT] stt {time.monotonic() - t0:.2f}s"
          + (f" (first {max_s}s only)" if max_s else ""))
    return text


# ── Q&A mode ───────────────────────────────────────────────
# FAST_SPEECH_V1: the ChatGPT request starts at once in the background and
# its answer is turned into audio while it is waited for. "Let me think about
# that." is only said when the answer takes longer than FILLER_AFTER_S.
FILLER_AFTER_S    = 1.2
ANSWER_WAIT_S     = 20
FILLER            = "Let me think about that."
NO_QUESTION_REPLY = "I did not catch that."
NO_INTERNET_REPLY = "Sorry, I could not connect to the internet to answer that."
FIXED_PHRASES = ("Yes?", FILLER, NO_QUESTION_REPLY, NO_INTERNET_REPLY,
                 "Please look at the camera",
                 "Hello, I am Giya, your robot assistant.")


def _ask_in_background(ask_gpt, question):
    result, cancel = {}, threading.Event()

    def run():
        try:
            result["answer"] = ask_gpt(question, language="en")
        except Exception as e:
            print(f"[GPT] worker error: {e}")
            return
        if not cancel.is_set():
            try:
                prepare_speech(result["answer"])
            except Exception as e:
                print(f"[TTS] prepare error: {e}")

    t = threading.Thread(target=run, name="gpt-request", daemon=True)
    t.start()
    return t, result, cancel


def qa_mode(question=None):
    """question given = asked in the same breath as the name: no "Yes?"."""
    from ai_fallback import ask_gpt
    t0 = time.monotonic()

    # App stop button (/estop) during this turn: stop talking, say nothing more.
    def stopped():
        if speech_stopped_since(t0):
            print("[QA] stopped from the app - rest of the answer skipped")
            set_eye("idle")
            return True
        return False

    print("[MODE] Q&A mode activated" + (" (one breath)" if question else ""))
    if not question:
        set_eye("wake")
        speak("Yes?")
        if stopped():
            return
        set_eye("listening")
        wav_q = record_question()
        question = transcribe(wav_q)
    print(f"[QUESTION] {question!r}")
    if not question or is_noise(question):
        set_eye("speaking")
        speak(NO_QUESTION_REPLY)
        set_eye("idle")
        return
    if "who am i" in question:
        face_mode()
        return
    if stopped():
        return
    # v1.4.0: her own version, battery, temperature, the time and date -
    # answered at once from her own data, never guessed by ChatGPT.
    try:
        import robot_facts
        own = robot_facts.answer(question)
    except Exception as e:
        print(f"[FACTS] {e}")
        own = None
    if own:
        print(f"[QA] answered from Giya's own data: {own!r}")
        set_eye("speaking")
        speak(own)
        print(f"[LAT] qa total {time.monotonic() - t0:.2f}s")
        set_eye("idle")
        return
    answer = find_answer(question)
    if answer:
        print("[QA] Found in local store")
        set_eye("speaking")
        speak(answer)
    else:
        if not load_settings().get("chatgpt_enabled", True):   # v1.4.3: app switch
            print("[QA] not found locally and online chat is off")
            set_eye("speaking")
            speak("I don't know that one, and A I chat is turned off. "
                  "You can enable it from the Speech A I page.")
            set_eye("idle")
            return
        print("[QA] Not found locally - asking GPT...")
        set_eye("thinking")
        t, result, cancel = _ask_in_background(ask_gpt, question)
        t.join(FILLER_AFTER_S)            # a quick answer needs no filler
        if t.is_alive() and not stopped():
            speak(FILLER)
            if not speech_stopped_since(t0):
                t.join(ANSWER_WAIT_S)
        cancel.set()                      # a late answer is not voiced
        if stopped():
            return
        answer = result.get("answer") or NO_INTERNET_REPLY
        set_eye("speaking")
        speak(answer)
    print(f"[LAT] qa total {time.monotonic() - t0:.2f}s")
    set_eye("idle")


# ── Face mode ──────────────────────────────────────────────
def face_mode():
    print("[MODE] Face detection mode activated")
    set_eye("face")
    speak("Please look at the camera")
    try:
        name, greeting = scan_face_from_camera(timeout=7)
        if name:
            set_eye("speaking")
            speak(f"Hello {name}, {greeting}")
        else:
            set_eye("speaking")
            speak("Sorry, I do not recognize you")
    except Exception as e:
        print(f"[FACE] Error: {e}")
    set_eye("idle")


# ── Shutdown ───────────────────────────────────────────────
def do_shutdown():
    global shutdown_in_progress
    shutdown_in_progress = True
    print("[SHUTDOWN] Starting safe shutdown")
    time.sleep(0.5)
    try:
        set_eye("obstacle")
    except: pass
    try:
        speak("Shutting down. Goodbye!")
    except Exception as e:
        print(f"[SHUTDOWN] Speak error: {e}")
    try:
        send_to_esp32("MOVE:stop")
        time.sleep(1)
    except Exception as e:
        print(f"[SHUTDOWN] Stop error: {e}")
    try:
        send_to_esp32("HOME")
        time.sleep(2)
    except Exception as e:
        print(f"[SHUTDOWN] Home error: {e}")
    try:
        send_to_esp32("LATCH:OFF")
        print("[SHUTDOWN] LATCH:OFF sent - ESP32 cuts power in 15s")
        time.sleep(1)
    except Exception as e:
        print(f"[SHUTDOWN] Latch error: {e}")

    try:
        import whisper_worker
        whisper_worker.stop()
    except Exception:
        pass

    print("[SHUTDOWN] Executing poweroff")
    # Call shutdown DIRECTLY.
    #
    # The previous version did:
    #     subprocess.Popen(["bash","-c","sleep 2 && sudo /sbin/shutdown -h now"])
    #     os._exit(0)
    # That does not work under systemd. os._exit kills this process, systemd
    # then tears down the whole cgroup by default, and the "sleep 2" child dies
    # before it ever runs. The journal showed exactly that: "Deactivated
    # successfully" followed by "Scheduled restart job"  the service simply
    # came back, while the ESP32 cut power 15 seconds later on a machine that
    # had never shut down. Every button press was a hard power cut.
    #
    # `shutdown -h now` hands off to systemd and returns immediately, so this
    # does not block the caller either.
    subprocess.run(["sudo", "/sbin/shutdown", "-h", "now"])


# ── Factory Reset ──────────────────────────────────────────
def do_factory_reset():
    print("[FACTORY] Resetting to factory defaults...")
    set_eye("thinking")
    try:
        speak("Resetting to factory settings. Please wait.")
    except: pass

    from settings import save_settings
    save_settings({
        "robot_name":      FACTORY_ROBOT_NAME,
        "welcome_speech":  f"Hello, I am {FACTORY_ROBOT_NAME}, your robot assistant",
        "language":        "en",
        "voice":           "female",
        "volume":          80,
        "chatgpt_enabled": True
    })
    print("[FACTORY] settings.json reset")

    save_qa({})
    print("[FACTORY] qa_store.json cleared")

    # Hotspot connections only. It used to delete EVERY WiFi connection -
    # including the internet one on the internal WiFi - and rebuild the
    # hotspot on wlan0, undoing the internet/hotspot split.
    ap_iface = os.environ.get("AP_IFACE") or (
        "wlan1" if os.path.exists("/sys/class/net/wlan1") else "wlan0")
    try:
        result = subprocess.run(
            ['sudo', 'nmcli', '-t', '-f', 'NAME,TYPE', 'connection', 'show'],
            capture_output=True, text=True
        )
        for line in result.stdout.splitlines():
            conn_name, _, ctype = line.rpartition(':')
            if ctype not in ('802-11-wireless', 'wifi'):
                continue
            mode = subprocess.run(
                ['sudo', 'nmcli', '-g', '802-11-wireless.mode',
                 'connection', 'show', conn_name],
                capture_output=True, text=True).stdout.strip()
            if mode == 'ap' or conn_name == FACTORY_WIFI_SSID:
                print(f"[FACTORY] Deleting hotspot connection: {conn_name}")
                subprocess.run(
                    ['sudo', 'nmcli', 'connection', 'delete', conn_name],
                    capture_output=True
                )
        subprocess.run([
            'sudo', 'nmcli', 'connection', 'add',
            'type', 'wifi',
            'ifname', ap_iface,
            'con-name', FACTORY_WIFI_SSID,
            'autoconnect', 'yes',
            'ssid', FACTORY_WIFI_SSID,
            '802-11-wireless.mode', 'ap',
            '802-11-wireless.band', 'bg',
            '802-11-wireless.powersave', '2',
            'ipv4.method', 'shared',
            'ipv4.addresses', f'{FACTORY_IP}/24',
            'wifi-sec.key-mgmt', 'wpa-psk',
            'wifi-sec.psk', FACTORY_WIFI_PASS
        ], capture_output=True)
        subprocess.run([
            'sudo', 'nmcli', 'connection', 'modify',
            FACTORY_WIFI_SSID,
            'connection.autoconnect-priority', '100'
        ], capture_output=True)
        subprocess.run(
            ['sudo', 'nmcli', 'connection', 'up', FACTORY_WIFI_SSID],
            capture_output=True
        )
        print(f"[FACTORY] WiFi -> '{FACTORY_WIFI_SSID}' / '{FACTORY_WIFI_PASS}' @ {FACTORY_IP} on {ap_iface}")
    except Exception as e:
        print(f"[FACTORY] WiFi reset error: {e}")

    set_eye("idle")
    try:
        speak(f"Factory reset complete. Connect to WiFi {FACTORY_WIFI_SSID} with password {FACTORY_WIFI_PASS}.")
    except: pass

    print("[FACTORY] Done - restarting service")
    time.sleep(3)
    subprocess.run(['sudo', 'systemctl', 'restart', 'piassistant'])


# ── Joystick ───────────────────────────────────────────────
def get_direction():
    y = joy_axis[1]
    x = joy_axis[2]
    if abs(y) >= DEADZONE and abs(y) >= abs(x):
        return "forward" if y < -DEADZONE else "backward"
    if abs(x) >= DEADZONE:
        return "left" if x < -DEADZONE else "right"
    return "stop"


def joystick_loop():
    global joy_dir, joy_speed
    last_servo_time = 0
    headLR_pos  = 1000
    latL_pos    = 1000
    latR_pos    = 1000

    def axis_to_servo(val):
        return int((val + 32767) / 65534 * 2000)

    def keepalive():
        while True:
            time.sleep(0.3)
            if joy_dir and joy_dir != "stop":
                send_to_esp32(f"MOVE:{joy_dir}")
    threading.Thread(target=keepalive, daemon=True).start()

    while True:
        try:
            js = open(JOYSTICK_DEV, "rb")
            print("[JOY] Joystick connected")
            send_to_esp32(f"SPEED:{joy_speed}")

            while True:
                event = js.read(EVENT_SIZE)
                if not event:
                    break
                t, value, etype, number = struct.unpack(EVENT_FMT, event)
                if etype & 0x80:
                    continue

                if etype == 2:
                    # joystick_actions hook: stick use while 1/3 held
                    try:
                        import joystick_actions
                        joystick_actions.axis(number, value)
                    except Exception:
                        pass
                    if number < len(joy_axis):
                        joy_axis[number] = value

                    if number in [1, 2]:
                        if not joy_buttons[14] and not joy_buttons[13] and not joy_buttons[1] and not joy_buttons[3]:
                            new_dir = get_direction()
                            if new_dir != joy_dir:
                                joy_dir = new_dir
                                send_to_esp32(f"MOVE:{joy_dir}")
                                print(f"[JOY] {joy_dir}")
                                set_eye(joy_dir if joy_dir != "stop" else "idle")

                    if time.time() - last_servo_time > 0.05:
                        if joy_buttons[14] and number == 3 and abs(value) > DEADZONE:
                            latR_pos = max(0, min(2000, axis_to_servo(value)))
                            send_to_esp32(f"POS:elbow:{latR_pos}:right")
                            last_servo_time = time.time()

                        elif joy_buttons[13] and number == 1 and abs(value) > DEADZONE:
                            latL_pos = max(0, min(2000, axis_to_servo(value)))
                            send_to_esp32(f"POS:elbow:{latL_pos}:left")
                            last_servo_time = time.time()

                        elif joy_buttons[1] and number == 3 and abs(value) > DEADZONE:
                            pos = max(0, min(2000, axis_to_servo(value)))
                            latL_pos = latR_pos = pos
                            send_to_esp32(f"POS:elbow:{pos}:both")
                            last_servo_time = time.time()

                        elif joy_buttons[3] and number == 1 and abs(value) > DEADZONE:
                            headLR_pos = max(0, min(2000, axis_to_servo(value)))
                            send_to_esp32(f"POS:headLR:{headLR_pos}:left")
                            last_servo_time = time.time()

                elif etype == 1:
                    # joystick_actions hook: buttons 4/3/0/1 (obstacle, mode, run, loop)
                    try:
                        import joystick_actions
                        if joystick_actions.handle(number, value):
                            continue
                    except Exception as _je:
                        print(f"[JOY] action error: {_je}")
                    if number < len(joy_buttons):
                        joy_buttons[number] = value

                    if value == 1:
                        action = _joy_action_map().get(number)
                        if action:
                            joy_action(action)
                        elif number == 0:
                            joy_dir = "stop"
                            send_to_esp32("MOVE:stop")
                            set_eye("idle")
                            print("[JOY] stop")

                        elif number == 7:
                            joy_speed = min(100, joy_speed + 10)
                            send_to_esp32(f"SPEED:{joy_speed}")
                            print(f"[JOY] Speed: {joy_speed}%")

                        elif number == 6:
                            joy_speed = max(10, joy_speed - 10)
                            send_to_esp32(f"SPEED:{joy_speed}")
                            print(f"[JOY] Speed: {joy_speed}%")

                        elif number == 8:
                            headLR_pos = latL_pos = latR_pos = 1000
                            send_to_esp32("HOME")
                            print("[JOY] Servos homed")

                        elif number == 9:
                            joy_dir = "stop"
                            headLR_pos = latL_pos = latR_pos = 1000
                            send_to_esp32("MOVE:stop")
                            send_to_esp32("HOME")
                            set_eye("idle")
                            print("[JOY] Full stop + home")

                    if value == 0 and number in [13, 14, 1, 2]:
                        joy_dir = "stop"
                        send_to_esp32("MOVE:stop")
                        set_eye("idle")

            js.close()
            print("[JOY] Joystick disconnected - retrying in 3s...")

        except FileNotFoundError:
            pass
        except Exception as e:
            print(f"[JOY] Error: {e}")
        time.sleep(3)


# ── Voice listening loop ───────────────────────────────────
def listening_loop():
    # Start the speech worker BEFORE the first recording, so the load time is
    # not paid on top of the first utterance — the very first thing anybody
    # says to the robot is otherwise the one thing it misses.
    try:
        import whisper_worker
        whisper_worker.start()
    except Exception as e:
        print(f"[STT] worker could not start: {e}")

    print("[MAIN] Giya ready. Listening for wake word...")
    set_eye("speaking")
    speak(f"Hello, I am {robot_name()}, your robot assistant.")
    # Say so once if an over-the-air update was just installed (ota_announce.py).
    try:
        from ota_announce import say_if_updated
        say_if_updated(speak)
    except Exception as e:
        print(f"[OTA] announce: {e}")
    set_eye("idle")

    # The speech worker was already started above, so the model is warm.

    while True:
        if shutdown_in_progress:
            print("[MAIN] Shutdown in progress - stopping listening loop")
            break

        rec_started = time.monotonic()
        wav = record_utterance()      # FAST_SPEECH_V1: whole utterance

        if shutdown_in_progress:
            print("[MAIN] Shutdown in progress - skipping transcribe")
            try: os.remove(wav)
            except: pass
            break

        if wav is None:
            # Nobody spoke, or no mic (the recorder already backs off then).
            time.sleep(0.05)
            continue

        # Hit the 3 s speech limit = long room talk: check only its start.
        long_talk = audio_utils.last_capture.get("reason") == "max"
        text = transcribe(wav, WAKE_CHECK_S if long_talk else None)

        if shutdown_in_progress:
            break

        if not text:
            time.sleep(0.1)
            continue

        # Log EVERYTHING that came back, including what will be discarded as
        # noise a moment later. This is how you find out what Whisper actually
        # produces when somebody says "Giya" — grep the journal for [STT] and
        # add the real variants to WAKE_WORDS rather than guessing at them.
        print(f"[STT] Heard: {text!r}")

        # The wake check runs FIRST, before is_noise(). Several plausible
        # mistranscriptions of the name are also words Whisper hallucinates on
        # silence, and whichever check runs first wins. Missing a wake word is
        # the worse failure: the robot looks broken. A stray wake is one
        # unnecessary "Yes?".
        # Giya was talking while this was recorded (welcome greeting, app
        # announcement...). The mic heard HER - including her own name in
        # "Hello, I am Giya" - so the recording is not a person speaking.
        if spoke_since(rec_started):
            print("[STT] ignored - recorded while Giya was speaking")
            continue

        if is_wake_word(text):
            print(f"[MAIN] Wake word detected in: {text!r}")
            # Cut by the 3 s wake limit: the question after "Giya" may be
            # half a sentence - say "Yes?" and listen to it whole instead.
            if long_talk:
                qa_mode(None)
            else:
                qa_mode(question_in(text) or None)
        elif is_noise(text):
            time.sleep(0.1)
            continue
        elif re.search(r'\b(hi|hello)\s+giya\b', text) or "who am i" in text:
            # Was: `"hi" in text.split() or text.startswith("hi")`. Whisper
            # emits a bare "Hi." on silence, so face mode fired at random and
            # Giya told an empty room to look at the camera.
            print("[MAIN] Face mode trigger!")
            face_mode()
        else:
            log_near_miss(text)

        time.sleep(0.1)


# ── Entry point ────────────────────────────────────────────
if __name__ == "__main__":
    # multiprocessing.set_start_method('fork') removed with the worker.
    # Nothing forks now, and fork() after native libraries are loaded is
    # unpredictable anyway.

    server_thread = threading.Thread(target=start_server, daemon=True)
    server_thread.start()
    print("[HTTP] Server started on port 5000")
    time.sleep(1)

    joy_thread = threading.Thread(target=joystick_loop, daemon=True)
    joy_thread.start()
    print("[JOY] Joystick thread started")

    try:
        from eyes import start_eyes
        start_eyes()
        print("[EYES] Started")
    except Exception as e:
        print(f"[EYES] Not started: {e}")

    # FAST_SPEECH_V1: load the voice and make the fixed phrases now, and
    # import the OpenAI client before the first question rather than on it.
    threading.Thread(target=warm_tts, args=(FIXED_PHRASES,),
                     name="tts-warm", daemon=True).start()
    try:
        import ai_fallback
    except Exception as e:
        print(f"[GPT] import failed: {e}")

    try:
        listening_loop()
    except KeyboardInterrupt:
        try:
            from eyes import stop_eyes
            stop_eyes()
        except: pass
        send_to_esp32("MOVE:stop")
        print("\n[MAIN] Stopped.")