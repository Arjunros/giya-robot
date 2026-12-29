import hashlib
import os
import select
import shutil
import subprocess
import threading
import time
import wave

BASE_DIR    = os.path.dirname(os.path.abspath(__file__))
RECORD_PATH = "/tmp/recorded.wav"      # what the caller gets: 16k mono
RAW_PATH    = "/tmp/raw_recorded.wav"  # only used by the INMP441 path
VOICES_DIR  = os.path.join(BASE_DIR, "voices")
def _find_piper():
    # os.path.join() is always truthy, so the old `or` chain never reached
    # /usr/local/bin. Check each candidate actually exists and is executable.
    for p in (shutil.which("piper"),
              "/usr/local/bin/piper",
              os.path.join(BASE_DIR, "venv", "bin", "piper"),
              os.path.join(BASE_DIR, "piper", "piper")):
        if p and os.path.isfile(p) and os.access(p, os.X_OK):
            return p
    return "piper"

PIPER_BIN   = _find_piper()

# MICROPHONE
#
# Giya has three capture devices once the speaker dongle is plugged in, and
# only two of them are microphones:
#
#   card 3  snd_rpi_googlevoicehat      INMP441      <- fallback
#   card 4  Device [USB Composite Dev]  4c4a:4155    <- wireless lav, priority
#   card ?  USB PnP Sound Device        08bb:2902    <- SPEAKER dongle
#
# The dongle appears under `arecord -l` because the PCM2902 chip has a capture
# side, with nothing plugged into it. The previous code's fallback matched the
# bare keyword "USB", which would select it � and Giya would record silence
# while every log line looked healthy. It is blocked by USB ID below.
#
# THE FORMATS ARE NOT THE SAME, and this is the part that cannot be shared:
#
#   INMP441  is an I2S mic behind the voiceHAT overlay. It presents as
#            2-channel S32_LE at 48 kHz and nothing else, opened on raw `hw:`.
#            Its audio has to be sox'd down to 16 kHz mono afterwards, and
#            `remix 1` picks the single channel that actually carries the mic.
#
#   Lav      is an ordinary USB audio device. It gives 1-channel S16_LE
#            directly and needs no conversion at all � asking it for S32_LE
#            stereo would simply fail.
#
# So each mic carries its own arecord arguments. Both paths finish at
# RECORD_PATH so nothing downstream has to know which mic was used.

MIC_PREFERENCE = [
    {
        "label":   "Wireless lav",
        "usb_id":  "4c4a:4155",
        "keyword": None,
        "device":  "plughw",          # plug layer handles any rate mismatch
        "args":    ['-c', '1', '-r', '48000', '-f', 'S16_LE'],
        "convert": False,             # already usable as-is
    },
    {
        "label":   "INMP441",
        "usb_id":  None,
        "keyword": "googlevoice",
        "device":  "hw",              # I2S: exact format, no plug layer
        "args":    ['-c', '2', '-r', '48000', '-f', 'S32_LE'],
        "convert": True,              # needs the sox step below
    },
]

MIC_BLOCKLIST = {"08bb:2902"}         # the speaker dongle's capture side
SPEAKER_USB_ID = "08bb:2902"

MIC_RETEST_SEC = 30.0

_mic = None                            # (device_string, preference dict)
_mic_failed = {}
_speaker_device = None


def _usb_ids():
    """{card number: 'vendor:product'} for every USB sound card."""
    import glob
    out = {}
    for path in glob.glob('/proc/asound/card*/usbid'):
        try:
            card = int(os.path.basename(os.path.dirname(path))
                       .replace('card', ''))
            with open(path) as f:
                out[card] = f.read().strip().lower()
        except Exception:
            continue
    return out


def _cards(mode='capture'):
    cmd = ['arecord', '-l'] if mode == 'capture' else ['aplay', '-l']
    try:
        out = subprocess.run(cmd, capture_output=True, text=True,
                             timeout=5).stdout
    except Exception as e:
        print(f"[AUDIO] {cmd[0]} -l failed: {e}")
        return []
    rows = []
    for line in out.splitlines():
        if not line.lower().startswith('card '):
            continue
        try:
            rows.append((int(line.split(':')[0][5:].strip()), line))
        except ValueError:
            continue
    return rows


def get_card_number(keyword, mode='capture'):
    """Kept for compatibility with anything else that imports it."""
    for card, line in _cards(mode):
        if keyword.lower() in line.lower():
            return card
    return None


def _mic_works(device, pref):
    """Prove the device captures IN ITS OWN FORMAT before committing.

    Testing with generic parameters would pass on a device that then fails
    under the real ones, so the test uses exactly the arguments the recording
    will use.

    A wireless mic that is switched off, flat, or out of range still
    enumerates as a USB device — matching alone will happily choose a dead
    mic, and the only symptom is silence.

    timeout matters: a dongle that has lost its transmitter can open fine and
    then block forever instead of returning frames, which looks like the whole
    robot hanging.
    """
    try:
        r = subprocess.run(
            ['arecord', '-D', device, '-d', '1'] + pref["args"]
            + ['/tmp/mic_test.wav'],
            capture_output=True, timeout=6)
        return r.returncode == 0
    except subprocess.TimeoutExpired:
        print(f"[MIC] {device} opened but never returned audio")
        return False
    except Exception as e:
        print(f"[MIC] {device} test error: {e}")
        return False


def _pick_mic(refresh=False):
    """Returns (device_string, preference_dict) or (None, None)."""
    global _mic
    if refresh:
        _mic = None
        _mic_failed.clear()

    rows = _cards('capture')
    if not rows:
        return _mic if _mic else (None, None)

    ids = _usb_ids()
    now = time.monotonic()

    for pref in MIC_PREFERENCE:
        for card, line in rows:
            usb = ids.get(card, "")
            if usb in MIC_BLOCKLIST:
                continue
            if pref["usb_id"]:
                if usb != pref["usb_id"]:
                    continue
            elif pref["keyword"] not in line.lower():
                continue

            device = f"{pref['device']}:{card},0"

            if _mic and _mic[0] == device:
                return _mic                       # already proven

            failed_at = _mic_failed.get(device)
            if failed_at and now - failed_at < MIC_RETEST_SEC:
                continue

            if _mic_works(device, pref):
                _mic_failed.pop(device, None)
                print(f"[MIC] Using {pref['label']} on card {card}"
                      + (f" ({usb})" if usb else ""))
                _mic = (device, pref)
                return _mic

            _mic_failed[device] = now
            print(f"[MIC] {pref['label']} on card {card} present but not "
                  f"capturing — retrying in {MIC_RETEST_SEC:.0f}s")

    if _mic:
        return _mic                               # keep the last known-good
    print("[MIC] No working microphone found")
    return (None, None)


def get_mic_device(refresh=False):
    """ALSA device string for the chosen mic, e.g. 'plughw:4,0'."""
    device, _ = _pick_mic(refresh)
    return device or "plughw:0,0"


def get_mic_card():
    """Kept for compatibility — returns just the card number."""
    device, _ = _pick_mic()
    if not device:
        return None
    try:
        return int(device.split(':')[1].split(',')[0])
    except Exception:
        return None


# ═══════════════════════════════════════════════════════════════════════
# SPEAKER
# ═══════════════════════════════════════════════════════════════════════

def get_speaker_device(refresh=False):
    global _speaker_device
    if _speaker_device and not refresh:
        return _speaker_device

    rows = _cards('playback')
    ids = _usb_ids()

    for card, line in rows:                        # exact ID first
        if ids.get(card, "") == SPEAKER_USB_ID:
            print(f"[SPEAKER] USB dongle on card {card}")
            _speaker_device = f"plughw:{card},0"
            return _speaker_device

    for card, line in rows:                        # any USB audio that is not
        low = line.lower()                         # the lav
        if ids.get(card, "") == "4c4a:4155":
            continue
        if 'usb pnp' in low or 'usb audio' in low:
            print(f"[SPEAKER] USB audio on card {card}")
            _speaker_device = f"plughw:{card},0"
            return _speaker_device

    for card, line in rows:                        # voiceHAT has its own amp
        if 'googlevoice' in line.lower():
            print(f"[SPEAKER] voiceHAT amp on card {card}")
            _speaker_device = f"plughw:{card},0"
            return _speaker_device

    print("[SPEAKER] No amplifier found — expect silence")
    _speaker_device = "plughw:0,0"
    return _speaker_device


def get_speaker_card():
    """Kept for compatibility — returns just the card number."""
    dev = get_speaker_device()
    try:
        return int(dev.split(':')[1].split(',')[0])
    except Exception:
        return None


# ═══════════════════════════════════════════════════════════════════════
# RECORDING
# ═══════════════════════════════════════════════════════════════════════

def _record(duration):
    device, pref = _pick_mic()
    if not device:
        time.sleep(1)
        return None

    print(f"[MIC] Recording {duration}s from {pref['label']} ({device})...")
    target = RAW_PATH if pref["convert"] else RECORD_PATH
    try:
        cmd = (['arecord', '-D', device] + pref["args"]
               + ['-d', str(duration), target])
        # timeout: -d alone does not protect against a wedged USB device.
        r = subprocess.run(cmd, capture_output=True, timeout=duration + 10)
        if r.returncode != 0:
            print(f"[MIC] arecord error: {r.stderr.decode(errors='replace')}")
            _pick_mic(refresh=True)      # the mic may have been unplugged
            time.sleep(1)
            return None

        if pref["convert"]:
            # INMP441 only: 48k stereo S32 -> 16k mono. `remix 1` takes the
            # single channel that carries the mic; the other is silent.
            c = subprocess.run(
                ['sox', RAW_PATH, '-r', '16000', '-b', '16', '-c', '1',
                 RECORD_PATH, 'remix', '1'],
                capture_output=True, timeout=30)
            if c.returncode != 0:
                print(f"[MIC] Sox error: {c.stderr.decode(errors='replace')}")
                return None

        print(f"[MIC] Saved -> {RECORD_PATH}")
        return RECORD_PATH

    except subprocess.TimeoutExpired:
        print("[MIC] arecord hung — re-detecting")
        _pick_mic(refresh=True)
        return None
    except Exception as e:
        print(f"[MIC] Exception: {e}")
        return None


def record_audio(duration=3):
    # 3 seconds for wake word detection
    return _record(duration)


# ═══════════════════════════════════════════════════════════════════════
# FAST_SPEECH_V1 - LISTENING THAT FOLLOWS THE SPEAKER (ported from Lisa)
#
# The old loop recorded fixed 3 s clips. "Giya" said across the edge of two
# clips was cut in half and never matched, and while Whisper worked on one
# clip nothing was recorded. Now:
#
#   record_utterance()  waits for someone to start talking and records until
#                       they pause: the whole sentence, name included, in one
#                       clip. Silence produces no clip and costs no Whisper.
#   record_question()   the question after "Yes?" stops when the speaker
#                       stops (was always 5 s).
#
# Only the wireless lav streams (16-bit mono, what the detector reads). The
# INMP441 needs a format conversion first and keeps the old fixed clips.
# settings.json "listen_mode": "fixed" brings the old clips back for every
# mic, read on each listen, no restart.
#
# Speech = 30 ms frame energy >= max(-50 dBFS, noise floor + 12 dB). The
# floor is the 20th percentile of frame levels and freezes once speech is
# confirmed, so a long sentence cannot raise it and cut itself off.
# arecord never outlives a call: a leftover one would hold the lav and the
# next recording would fall back to the INMP441. _stop_arecord() runs on
# every path.
# ═══════════════════════════════════════════════════════════════════════
def listen_mode():
    try:
        from settings import load_settings
        return str(load_settings().get("listen_mode", "vad")).lower()
    except Exception:
        return "vad"


WAKE_VAD_MIN_S     = 0.5    # an utterance is at least this long
WAKE_VAD_SILENCE_S = 0.7    # a pause this long ends it        (Lisa v-sir)
WAKE_VAD_IDLE_S    = 8.0    # nobody spoke for this long: restart the recorder
WAKE_VAD_SPEECH_S  = 3.0    # longest wake utterance, from speech start - unless
                            # the name was heard, then it is a question
WAKE_VAD_MAX_S     = 11.0   # idle wait + longest utterance (hard cap)
Q_VAD_MIN_S, Q_VAD_SILENCE_S, Q_VAD_NO_SPEECH_S, Q_VAD_MAX_S = 1.0, 0.7, 5.0, 10.0

# v1.4.0 - Lisa's (sir's) endpointer, tested on her INMP441:
#  - level = frame RMS after removing DC (the INMP441 sits ~-240 counts DC)
#  - the first VAD_IGNORE_S are not judged (INMP441 start-up pop, ~0.6 s)
#  - noise floor: the value saved from this mic's last recording; with none,
#    measured over VAD_CALIB_S (median), never above VAD_FLOOR_MAX_DB
#  - then it follows the room while nobody talks and Giya is silent: down
#    fast, up slowly; frozen once speech starts
#  - silence before VAD_PREROLL_S ahead of the speech is not sent to Whisper
VAD_RATE         = 48000
VAD_FRAME_MS     = 30
VAD_MIN_S        = 1.0
VAD_SILENCE_S    = 0.7
VAD_NO_SPEECH_S  = 5.0
VAD_MAX_S        = 10.0
VAD_STALL_S      = 2.0     # no bytes at all from arecord (silence is bytes)
VAD_DEADLINE_S   = 2.0     # wall clock past max_s -> give up (see below)
VAD_ONSET_FRAMES = 3       # consecutive loud frames that confirm speech
VAD_THRESH_MIN_DB = -58.0  # threshold never below this (wireless lav)
VAD_FLOOR_MIN_DB = -70.0   # floor never below this 
VAD_DIGITAL_SILENCE_DB = -100.0   # exact zeros: a gated mic, not the room
VAD_MARGIN_DB    = 12.0
VAD_IGNORE_S     = 0.6     # start-up pop: not judged, not used for the floor
VAD_CALIB_S      = 0.3     # floor measured here when none is saved
VAD_FLOOR_MAX_DB = -35.0   # floor never above this
VAD_FLOOR_DEFAULT_DB = -55.0
VAD_FLOOR_DOWN   = 0.3     # per quiet frame, toward a quieter room (fast)
VAD_FLOOR_UP     = 0.01    # per quiet frame, toward a louder room (~3 s)
VAD_FLOOR_WIN    = 10      # quiet frames in the median the floor follows
VAD_PREROLL_S    = 0.5     # audio kept before speech starts

_saved_floor = {}          # mic device -> last noise floor (dB)
last_capture = {"reason": None}   # how the last VAD recording ended


class _Endpointer:
    """Decides where an utterance ends. Fed raw S16_LE mono bytes; keeps all."""

    def __init__(self, min_s, silence_s, no_speech_s, max_s, rate=VAD_RATE,
                 saved_floor=None, speech_max_s=None):
        import numpy
        self.np = numpy
        self.min_s, self.silence_s = min_s, silence_s
        self.no_speech_s, self.max_s = no_speech_s, max_s
        self.speech_max_s = speech_max_s
        self.rate = rate
        self.frame_s = VAD_FRAME_MS / 1000
        self.frame_bytes = rate * VAD_FRAME_MS // 1000 * 2
        self.ignore = round(VAD_IGNORE_S / self.frame_s)
        self.calib_n = round(VAD_CALIB_S / self.frame_s)
        self.audio = bytearray()
        self.pos = 0
        self.frames = 0
        self.saved_floor = saved_floor
        self.calib = []
        self.calib_db = None
        self.quiet = []
        if saved_floor is not None and saved_floor < VAD_FLOOR_MIN_DB - 5:
            saved_floor = None                  # from a muted/gated stretch - measure again
        if saved_floor is not None:
            self.floor = max(VAD_FLOOR_MIN_DB, min(saved_floor, VAD_FLOOR_MAX_DB))
            self.floor_src = "saved"
        else:
            self.floor = None
            self.floor_src = "calib"
        self.start_floor = self.floor
        self.threshold = self._thr()
        self.run = 0
        self.speech = False
        self.speech_start = None
        self.speech_end = None
        self.reason = None
        self.stop_at = None

    def _thr(self):
        if self.floor is None:
            return VAD_THRESH_MIN_DB
        return max(VAD_THRESH_MIN_DB, self.floor + VAD_MARGIN_DB)

    @property
    def seconds(self):
        return len(self.audio) // 2 / self.rate

    def feed(self, chunk):
        """Add bytes; True once a stop reason is decided."""
        self.audio += chunk
        while (self.reason is None
               and len(self.audio) - self.pos >= self.frame_bytes):
            frame = self.audio[self.pos:self.pos + self.frame_bytes]
            self.pos += self.frame_bytes
            self._frame(bytes(frame))
        return self.reason is not None

    def _level(self, frame):
        np = self.np
        x = np.frombuffer(frame, dtype='<i2').astype(np.float64)
        rms = float(np.std(x)) / 32768.0           # DC offset removed
        return 20.0 * float(np.log10(max(rms, 1e-10)))

    def _end_calibration(self):
        cal = float(self.np.median(self.calib))
        self.calib_db = cal
        if cal > VAD_FLOOR_MAX_DB:
            self.floor, self.floor_src = VAD_FLOOR_DEFAULT_DB, "default"
        else:
            self.floor = max(VAD_FLOOR_MIN_DB, cal)
        self.start_floor = self.floor
        self.threshold = self._thr()

    def _follow_room(self, db):
        """Slow floor tracking while nobody talks and Giya is silent."""
        if self.speech or self.run or _speak_lock.locked():
            return
        self.quiet.append(db)
        if len(self.quiet) > VAD_FLOOR_WIN:
            self.quiet.pop(0)
        obs = float(self.np.median(self.quiet))
        k = VAD_FLOOR_DOWN if obs < self.floor else VAD_FLOOR_UP
        self.floor = max(VAD_FLOOR_MIN_DB,
                         min(VAD_FLOOR_MAX_DB, self.floor + (obs - self.floor) * k))
        self.threshold = self._thr()

    def _frame(self, frame):
        db = self._level(frame)
        index = self.frames
        self.frames += 1
        t = self.frames * self.frame_s

        judged = index >= self.ignore
        digital_silence = db < VAD_DIGITAL_SILENCE_DB   # the wireless lav sends zeros when quiet
        if judged and self.floor is None and digital_silence:
            judged = False                           # tells nothing about the room
        elif judged and self.floor is None and db < VAD_THRESH_MIN_DB + VAD_MARGIN_DB:
            self.calib.append(db)                    # no saved floor yet: quiet
            judged = False                           # frames measure the room
            if len(self.calib) >= self.calib_n:
                self._end_calibration()
        # (a loud frame before calibration (> -46 dB) is judged against VAD_THRESH_MIN_DB,
        #  so speech right at the start - or after a gated mic's zeros - counts)
        elif (judged and self.saved_floor is not None
              and len(self.calib) < self.calib_n):
            self.calib.append(db)                    # only logged
            if len(self.calib) == self.calib_n:
                self.calib_db = float(self.np.median(self.calib))

        if judged:
            if db >= self.threshold:
                self.run += 1
                self.speech_end = t
                if self.run >= VAD_ONSET_FRAMES and not self.speech:
                    self.speech = True
                    self.speech_start = t - self.run * self.frame_s
            else:
                self.run = 0
                if self.floor is not None and not digital_silence:
                    self._follow_room(db)

        if (self.speech and t >= self.min_s
                and t - self.speech_end >= self.silence_s):
            self.reason = "silence"
        elif t >= self.max_s:
            self.reason = "max"
        elif (self.speech and self.speech_max_s
              and t - self.speech_start >= self.speech_max_s):
            self.reason = "max"
        elif not self.speech and t >= self.no_speech_s and self.run == 0:
            self.reason = "no_speech"
        if self.reason:
            self.stop_at = t



class _S32StereoToS16Mono:
    """v1.4.3 (from Ben): INMP441 stream (48 kHz, 2 ch, S32_LE; the mic is on
    the first channel) -> 48 kHz mono S16_LE, the same as sox 'remix 1' +
    '-b 16', but on the fly - so the pause detection works on the INMP441
    too, not only on the wireless lav (it used fixed 3 s clips)."""

    def __init__(self):
        import numpy
        self.np = numpy
        self.rest = b""

    def __call__(self, chunk):
        data = self.rest + chunk
        n = len(data) // 8 * 8
        self.rest = data[n:]
        if not n:
            return b""
        left = self.np.frombuffer(data[:n], dtype="<i4")[0::2]
        return (left >> 16).astype("<i2").tobytes()


def _read_until_endpoint(proc, ep, conv=None):
    """'done', 'stall', 'eof' or 'deadline'. max_s counts audio received; the
    real-time deadline guarantees a return from a device that trickles."""
    fd = proc.stdout.fileno()
    deadline = time.monotonic() + ep.max_s + VAD_DEADLINE_S
    while True:
        left = deadline - time.monotonic()
        if left <= 0:
            return "deadline"
        ready, _, _ = select.select([fd], [], [], min(VAD_STALL_S, left))
        if not ready:
            return "deadline" if time.monotonic() >= deadline else "stall"
        chunk = os.read(fd, 65536)
        if not chunk:
            return "eof"
        if conv is not None:
            chunk = conv(chunk)
        if ep.feed(chunk):
            return "done"


def _stop_arecord(proc):
    """Terminate, kill if needed, and reap. Returns its stderr (bytes)."""
    if proc is None:
        return b""
    err = b""
    try:
        if proc.poll() is None:
            proc.terminate()
        if proc.stdout:
            proc.stdout.close()
        try:
            proc.wait(timeout=1)
        except subprocess.TimeoutExpired:
            proc.kill()
            proc.wait(timeout=5)
    except Exception as e:
        print(f"[MIC] arecord cleanup: {e}")
        try:
            proc.kill()
            proc.wait(timeout=5)
        except Exception:
            pass
    try:
        if proc.stderr:
            if proc.returncode is not None:
                err = proc.stderr.read() or b""
            proc.stderr.close()
    except Exception:
        pass
    return err


def _record_until_silence(min_s, silence_s, no_speech_s, max_s,
                          kind="question", skip_silent=False,
                          speech_max_s=None):
    """Stream the lav and stop at a pause. RECORD_PATH, or None (nobody
    spoke with skip_silent, or the mic failed)."""
    mic_dev, pref = _pick_mic()
    if not mic_dev:
        time.sleep(2)
        _pick_mic(refresh=True)
        return None
    rec_cmd = ['arecord', '-D', mic_dev] + pref["args"] + ['-t', 'raw']
    if not skip_silent:
        print(f"[MIC] Recording {kind} (until pause) from {pref['label']} ({mic_dev})...")
    ep = proc = None
    outcome = "error"
    t_rec = time.monotonic()
    last_capture["reason"] = None
    try:
        ep = _Endpointer(min_s, silence_s, no_speech_s, max_s,
                         saved_floor=_saved_floor.get(mic_dev),
                         speech_max_s=speech_max_s)
        conv = _S32StereoToS16Mono() if pref["convert"] else None
        proc = subprocess.Popen(rec_cmd, stdout=subprocess.PIPE,
                                stderr=subprocess.PIPE, bufsize=0)
        outcome = _read_until_endpoint(proc, ep, conv)
    except Exception as e:
        print(f"[MIC] Exception: {e}")
    finally:
        err = _stop_arecord(proc)
        if ep is not None:
            last_capture["reason"] = ep.reason
            if ep.floor is not None:
                _saved_floor[mic_dev] = ep.floor       # next recording starts here
        if ep is not None and not (skip_silent and ep.reason == "no_speech"):
            start = f"{ep.speech_start:.2f}s" if ep.speech else "n/a"
            end = f"{ep.speech_end:.2f}s" if ep.speech else "n/a"
            db = lambda v: f"{v:.1f}dB" if v is not None else "n/a"
            print(f"[LAT] capture {kind} {time.monotonic() - t_rec:.2f}s audio "
                  f"{ep.seconds:.2f}s stop {ep.reason or outcome} speech {start}-{end} "
                  f"floor {db(ep.start_floor)}->{db(ep.floor)} ({ep.floor_src}) "
                  f"threshold {ep.threshold:.1f}dB")
    if outcome in ("stall", "deadline", "eof"):
        print(f"[MIC] recording failed ({outcome}) "
              f"{err.decode(errors='replace').strip()[-160:]} - re-detecting")
        _pick_mic(refresh=True)
        time.sleep(1)
        return None
    if outcome != "done" or (skip_silent and ep.reason == "no_speech"):
        return None
    try:
        with open(RECORD_PATH, 'wb') as f, wave.open(f, 'wb') as w:
            w.setnchannels(1)
            w.setsampwidth(2)
            w.setframerate(VAD_RATE)
            first = 0
            if ep.speech:                # drop silence before the pre-roll
                first = max(0, int((ep.speech_start - VAD_PREROLL_S)
                                   * VAD_RATE)) * 2
            w.writeframes(bytes(ep.audio[first:len(ep.audio) // 2 * 2]))
    except Exception as e:
        print(f"[MIC] Exception: {e}")
        return None
    return RECORD_PATH


def _vad_usable():
    if listen_mode() == "fixed":
        return False
    _, pref = _pick_mic()
    return bool(pref)            # v1.4.3: lav and INMP441 (converted on the fly)


def record_utterance():
    """Wait for speech and record until a pause (lav). Old 3 s clip
    otherwise. None = nobody spoke, or no mic."""
    if not _vad_usable():
        return record_audio(duration=3)
    return _record_until_silence(WAKE_VAD_MIN_S, WAKE_VAD_SILENCE_S,
                                 WAKE_VAD_IDLE_S, WAKE_VAD_MAX_S,
                                 kind="wake", skip_silent=True,
                                 speech_max_s=WAKE_VAD_SPEECH_S)


def record_question():
    """The question after "Yes?": until the speaker stops (lav), else 5 s."""
    if not _vad_usable():
        return _record(5)
    return _record_until_silence(Q_VAD_MIN_S, Q_VAD_SILENCE_S,
                                 Q_VAD_NO_SPEECH_S, Q_VAD_MAX_S)


# ═══════════════════════════════════════════════════════════════════════
# TTS
# ═══════════════════════════════════════════════════════════════════════

def _voice_model():
    """A voice that exists on disk, or None. Falls back to the other voice
    rather than going silent: if only one .onnx is installed, selecting the
    missing one would otherwise produce a mute robot."""
    try:
        from settings import load_settings
        voice = load_settings().get('voice', 'female')
    except Exception:
        voice = 'female'
    voice_map = {
        'female': os.path.join(VOICES_DIR, 'en_US-amy-medium.onnx'),
        'male':   os.path.join(VOICES_DIR, 'en_US-ryan-medium.onnx'),
    }
    model = voice_map.get(voice, voice_map['female'])
    if os.path.isfile(model):
        return model
    for name, path in voice_map.items():
        if os.path.isfile(path):
            print(f"[TTS] '{voice}' voice missing, using '{name}'")
            return path
    print(f"[TTS] No voice models in {VOICES_DIR}")
    return None


# ═══════════════════════════════════════════════════════════════════════
# VOLUME + ONE VOICE AT A TIME
#
# speak() is called from several threads (listening loop, welcome greeting,
# app-connected and WiFi announcements). Two aplay processes on the same
# plughw device do not mix - the second fails with "device busy" and that
# sentence is lost. _speak_lock makes them take turns.
#
# speak(text, volume=20) plays ONE sentence at 20 % and then puts the mixer
# back to the volume saved from the app. The lock is held across the whole
# set-speak-restore, so no other sentence can slip in and play at 20 %.
# ═══════════════════════════════════════════════════════════════════════
_speak_lock = threading.Lock()
_last_spoke = 0.0          # monotonic time the last sentence finished
_MIXER_CONTROLS = ('Speaker', 'PCM', 'Master', 'Headphone')


def set_volume(percent):
    """Set playback volume on whichever card is the speaker. True on success."""
    try:
        percent = max(0, min(100, int(float(percent))))
    except (TypeError, ValueError):
        print(f"[VOLUME] ignoring non-numeric value {percent!r}")
        return False
    try:
        card = get_speaker_device().split(':')[1].split(',')[0]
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
    print(f"[VOLUME] no usable playback control on card {card} - check: "
          f"amixer -c {card} scontrols")
    return False


def _saved_volume():
    try:
        from settings import load_settings
        return load_settings().get('volume', 80)
    except Exception:
        return 80


# ── Stop talking (app stop button, /estop) - as Lisa (sir) ─────────
# stop_speaking() kills the sentence playing now. speech_stopped_since(t)
# lets qa_mode skip the rest of its answer (filler -> GPT answer) too.
_play_lock = threading.Lock()
_playing = {"proc": None}
_stop = {"gen": 0, "at": 0.0}


def stop_speaking(source="stop"):
    """End the sentence playing now. True if something was playing."""
    with _play_lock:
        _stop["gen"] += 1
        _stop["at"] = time.monotonic()
        proc = _playing["proc"]
    if proc is not None and proc.poll() is None:
        try:
            proc.kill()
        except Exception:
            pass
        print(f"[TTS] stopped talking ({source})")
        return True
    return False


def speech_stopped_since(t):
    """True if stop_speaking() was called after monotonic time t."""
    return _stop["at"] > t


def _aplay(spk, path, timeout=60):
    """aplay that the stop button can end. CompletedProcess-like result."""
    gen = _stop["gen"]
    proc = subprocess.Popen(['aplay', '-q', '-D', spk, path],
                            stdout=subprocess.DEVNULL, stderr=subprocess.PIPE)
    with _play_lock:
        _playing["proc"] = proc
    try:
        _, err = proc.communicate(timeout=timeout)
    except subprocess.TimeoutExpired:
        proc.kill()
        proc.communicate()
        raise
    finally:
        with _play_lock:
            _playing["proc"] = None
    rc = 0 if _stop["gen"] != gen else proc.returncode     # stopped = not an error
    return subprocess.CompletedProcess(proc.args, rc, b"", err or b"")


def speak(text: str, volume=None):
    """Speak text. volume=N plays this one sentence at N %, then restores."""
    if not text or not str(text).strip():
        return
    global _last_spoke
    with _speak_lock:
        try:
            if volume is None:
                _speak(text)
                return
            set_volume(volume)
            try:
                _speak(text)
            finally:
                set_volume(_saved_volume())
        finally:
            _last_spoke = time.monotonic()


def spoke_since(t):
    """True if Giya was talking at any point after monotonic time t.

    The listening loop uses this to throw away recordings that caught her own
    voice - e.g. a welcome speech "Hello, I am Giya" played from another
    thread would otherwise wake her up.
    """
    return _speak_lock.locked() or _last_spoke > t


# ═══════════════════════════════════════════════════════════════════════
# FAST_SPEECH_V1 - FASTER VOICE (ported from Ben)
#
# The piper CLI reloads the 63 MB voice for every sentence: about 1-2 s of
# silence before each word Giya says. Now the voice is loaded once and kept:
#   - fixed phrases ("Yes?", "Let me think about that." ...) are made at
#     start-up and play at once;
#   - a ChatGPT answer is turned into audio while it is still being waited
#     for (prepare_speech), so it plays the moment it is ready.
# Any failure (piper Python package missing, a bad voice) falls back to the
# old CLI path below, so Giya never goes silent because of this.
# ═══════════════════════════════════════════════════════════════════════
PIPER_PERSISTENT = True
TTS_CACHE_DIR = "/tmp/giya_tts"
TTS_WAV = os.path.join(TTS_CACHE_DIR, "say.wav")
_piper_lock = threading.Lock()
_cache_lock = threading.Lock()
_piper = {"model": None, "voice": None, "failed_at": None}
_fixed_phrases = set()
_ready_wav = {}          # (model, text) -> wav path, fixed phrases
_prepared_wav = {}       # (model, text) -> wav path, used once


def _load_voice(model):
    with _piper_lock:
        if _piper["model"] == model:
            return _piper["voice"]
        failed = _piper["failed_at"]
        if not PIPER_PERSISTENT or not model or not os.path.isfile(model) or \
                (failed is not None and time.monotonic() - failed < 300):
            return None
        t0 = time.monotonic()
        try:
            from piper import PiperVoice
            v = PiperVoice.load(model)
        except Exception as e:
            _piper["failed_at"] = time.monotonic()
            print(f"[TTS] persistent voice not available ({e}) - using piper CLI")
            return None
        _piper.update(model=model, voice=v)
        print(f"[LAT] tts_load {time.monotonic() - t0:.2f}s {os.path.basename(model)}")
        return v


def _synth_wav(model, text, path):
    """Persistent voice -> wav file at path. True on success."""
    v = _load_voice(model)
    if v is None:
        return False
    t0 = time.monotonic()
    os.makedirs(os.path.dirname(path), exist_ok=True)
    tmp = path + ".tmp"
    try:
        with _piper_lock:
            try:                                   # piper-tts >= 1.3
                chunks = [c.audio_int16_bytes for c in v.synthesize(text)]
                rate = v.config.sample_rate
                with wave.open(tmp, "wb") as w:
                    w.setnchannels(1)
                    w.setsampwidth(2)
                    w.setframerate(rate)
                    w.writeframes(b"".join(chunks))
            except (TypeError, AttributeError):      # older piper writes a wav
                with wave.open(tmp, "wb") as w:
                    v.synthesize(text, w)
        os.replace(tmp, path)
        print(f"[LAT] tts_synth {time.monotonic() - t0:.2f}s chars {len(text)}")
        return True
    except Exception as e:
        print(f"[TTS] persistent synthesis failed ({e}) - using piper CLI")
        try:
            os.remove(tmp)
        except OSError:
            pass
        return False


def _wav_name(model, text, kind):
    h = hashlib.sha1(f"{model}|{text}".encode()).hexdigest()[:16]
    return os.path.join(TTS_CACHE_DIR, f"{kind}-{h}.wav")


def _fast_wav(model, text):
    """A ready wav for text (cached phrase, prepared answer, or made now with
    the persistent voice), or None to use the old CLI path."""
    key = (model, text)
    with _cache_lock:
        path = _ready_wav.get(key) or _prepared_wav.pop(key, None)
    if path and os.path.exists(path):
        return path
    if text in _fixed_phrases:
        path = _wav_name(model, text, "phrase")
        if _synth_wav(model, text, path):
            with _cache_lock:
                _ready_wav[key] = path
            return path
        return None
    return TTS_WAV if _synth_wav(model, text, TTS_WAV) else None


def warm_tts(phrases=()):
    """Load the voice and make the fixed phrases now (start-up thread)."""
    _fixed_phrases.update(p for p in phrases if p and str(p).strip())
    model = _voice_model()
    for text in sorted(_fixed_phrases):
        _fast_wav(model, text)
    print(f"[TTS] {len(_ready_wav)} phrases ready "
          f"({'persistent voice' if _piper['voice'] else 'piper CLI'})")


def prepare_speech(text):
    """Make text's audio now (never plays), so speak(text) starts at once."""
    if not text or not str(text).strip():
        return False
    model = _voice_model()
    path = _wav_name(model, text, "prep")
    if _synth_wav(model, text, path):
        with _cache_lock:
            _prepared_wav.clear()
            _prepared_wav[(model, text)] = path
        return True
    return False


def _speak(text: str):
    model = _voice_model()
    if not model:
        return

    fast = _fast_wav(model, text)
    if fast:
        spk = get_speaker_device()
        try:
            a = _aplay(spk, fast)
            if a.returncode == 0:
                return
            print(f"[TTS] aplay error: "
                  f"{a.stderr.decode(errors='replace').strip()[-200:]}")
            get_speaker_device(refresh=True)
        except subprocess.TimeoutExpired:
            print("[TTS] timed out")
            return
        except Exception as e:
            print(f"[TTS] Error: {e} - trying the piper CLI")
    _speak_cli(text, model)


def _speak_cli(text, model):

    raw_path = '/tmp/tts_raw.pcm'
    wav_path = '/tmp/tts_out.wav'
    spk = get_speaker_device()
    print(f"[TTS] Speaking on {spk}")

    try:
        # Text goes to piper's STDIN, not into the shell command.
        #
        # The previous version built  echo "{text}" | piper ...  inside
        # bash -c. Any answer containing a double quote breaks the command,
        # and one containing ; or $(...) executes it. GPT answers contain
        # quotes routinely, so this was a live problem.
        with open(raw_path, 'wb') as out:
            p = subprocess.run(
                [PIPER_BIN, '--model', model, '--output_raw'],
                input=text.encode(), stdout=out,
                stderr=subprocess.PIPE, timeout=60)
        if p.returncode != 0 or os.path.getsize(raw_path) < 512:
            err = p.stderr.decode(errors='replace').strip()[-200:]
            print(f"[TTS] Piper error: {err}")
            return

        c = subprocess.run(
            ['sox', '-t', 'raw', '-r', '22050', '-e', 'signed-integer',
             '-b', '16', '-c', '1', raw_path,
             '-r', '44100', '-e', 'signed-integer', '-b', '16', '-c', '2',
             wav_path],
            capture_output=True, timeout=30)
        if c.returncode != 0:
            print(f"[TTS] Sox error: {c.stderr.decode(errors='replace')}")
            return

        a = _aplay(spk, wav_path)
        if a.returncode != 0:
            print(f"[TTS] aplay error: "
                  f"{a.stderr.decode(errors='replace').strip()[-200:]}")
            # Card numbers shuffle on replug — re-detect for the next call.
            get_speaker_device(refresh=True)

    except subprocess.TimeoutExpired:
        print("[TTS] timed out")
    except Exception as e:
        print(f"[TTS] Error: {e}")


if __name__ == "__main__":
    # python3 audio_utils.py — shows the choices, records, then speaks
    print("capture devices:")
    ids = _usb_ids()
    for card, line in _cards('capture'):
        usb = ids.get(card, "-")
        tag = "   BLOCKED (speaker dongle)" if usb in MIC_BLOCKLIST else ""
        print(f"   card {card}  {usb:12} "
              f"{line.split(':',1)[1].strip()[:42]}{tag}")
    print()
    dev, pref = _pick_mic()
    print("mic:    ", dev, f"({pref['label']})" if pref else "")
    print("speaker:", get_speaker_device())
    print()
    if record_audio(3):
        print("recording OK")
    speak("Hello, I am Giya. Microphone and speaker are working.")
