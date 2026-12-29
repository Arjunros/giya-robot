"""Talk to Giya through the phone's microphone (v1.4.2, as Lisa and Ben).

The app records a question on the phone and sends it to

    POST /voice/ask

Giya transcribes it with the same Whisper model as her own microphone,
answers exactly as a spoken question (her own facts - version, battery ... -,
then the Q&A store, then the AI), says the
answer on her own speaker with the usual eyes, and returns the text so the app
can show it:

    {"status": "ok", "question": "...", "answer": "...", "source": "local"|"ai"|"none"}

What the app may send (all accepted; the log line shows which one it used):
    multipart/form-data   an audio file in any field (audio, file, voice, ...)
    audio/* or application/octet-stream body   the raw recording
    JSON {"audio": "<base64>", "format": "m4a"}  a base64 recording
    JSON {"text": "..."} (or "question")         already transcribed on the phone
Formats: wav, m4a/aac, mp3, ogg/opus, webm, 3gp - Whisper's decoder (PyAV,
installed with faster-whisper) reads them all, no conversion needed.

No control session is needed: asking a question moves nothing, the same as the
app's Q&A pages. One question at a time; a second one while Giya is answering
gets 409 "busy".
"""
import base64
import os
import sys
import threading
import time
import uuid

from flask import Blueprint, jsonify, request

voice_bp = Blueprint("voice_ask", __name__)

MAX_BYTES = 10 * 1024 * 1024        # ~10 MB: minutes of compressed speech
FILLER_AFTER_S = 1.2                # say "Let me think about that." if AI is slower
AI_WAIT_S = 20
NO_QUESTION_REPLY = "I did not catch that."
FILLER = "Let me think about that."
NO_INTERNET_REPLY = "Sorry, I could not connect to the internet to answer that."

_busy = threading.Lock()
_EXT = {"audio/wav": "wav", "audio/x-wav": "wav", "audio/wave": "wav",
        "audio/mp4": "m4a", "audio/m4a": "m4a", "audio/x-m4a": "m4a",
        "audio/aac": "aac", "audio/mpeg": "mp3", "audio/mp3": "mp3",
        "audio/ogg": "ogg", "audio/opus": "ogg", "audio/webm": "webm",
        "audio/3gpp": "3gp", "video/mp4": "m4a", "video/3gpp": "3gp"}


def _main():
    """main.py runs as __main__ (importing "main" again would reload Whisper)."""
    return sys.modules.get("__main__")


def _speak(text):
    m = _main()
    fn = getattr(m, "speak", None)
    if fn is None:
        from audio_utils import speak as fn
    fn(text)


def _eye(state):
    try:
        from eyes import set_state
        set_state(state)
    except Exception:
        pass


def _save_audio(data, ext):
    path = f"/tmp/voice_ask_{uuid.uuid4().hex[:8]}.{ext or 'bin'}"
    with open(path, "wb") as f:
        f.write(data)
    return path


def _read_request():
    """(text or None, audio path or None, description for the log)."""
    ctype = (request.content_type or "").split(";")[0].strip().lower()
    if request.files:
        field, fs = next(iter(request.files.items()))
        data = fs.read(MAX_BYTES + 1)
        name = fs.filename or ""
        ext = (os.path.splitext(name)[1].lstrip(".").lower()
               or _EXT.get((fs.mimetype or "").lower(), "bin"))
        return None, (data, ext), f"multipart field '{field}' {name or '-'} " \
                                  f"({fs.mimetype}, {len(data) // 1024} KB)"
    if ctype.startswith("audio/") or ctype.startswith("video/") \
            or ctype == "application/octet-stream":
        data = request.get_data(cache=False)[:MAX_BYTES + 1]
        return None, (data, _EXT.get(ctype, "bin")), \
            f"raw body {ctype} ({len(data) // 1024} KB)"
    body = request.get_json(silent=True)
    if isinstance(body, dict):
        text = body.get("text") or body.get("question") or body.get("query")
        if isinstance(text, str) and text.strip():
            return text.strip(), None, "JSON text"
        b64 = body.get("audio") or body.get("data") or body.get("file")
        if isinstance(b64, str) and b64:
            if "," in b64[:100]:                   # data:audio/m4a;base64,....
                head, b64 = b64.split(",", 1)
                fmt = head.split(";")[0].split(":")[-1].lower()
            else:
                fmt = str(body.get("format") or body.get("mime") or "")
            try:
                data = base64.b64decode(b64, validate=False)
            except Exception:
                return None, None, "JSON audio that is not valid base64"
            ext = _EXT.get(fmt, fmt.split("/")[-1] or "bin")
            return None, (data, ext), f"JSON base64 audio {fmt or '?'} " \
                                      f"({len(data) // 1024} KB)"
    form_text = request.form.get("text") or request.form.get("question")
    if form_text:
        return form_text.strip(), None, "form text"
    return None, None, f"nothing usable (content-type {ctype or 'none'})"


def _transcribe(path):
    m = _main()
    fn = getattr(m, "transcribe", None)
    if fn is not None:
        return fn(path)                 # same model and cleanup as the robot's mic
    try:                                # fallback: no main module (tests, tools)
        from faster_whisper import WhisperModel
        segs, _ = WhisperModel("base", device="cpu", compute_type="int8").transcribe(
            path, language="en", beam_size=5, vad_filter=True)
        return " ".join(s.text for s in segs).strip().lower()
    finally:
        try:
            os.remove(path)
        except OSError:
            pass


def _in_background(fn, filler):
    """Run fn; say filler on Giya if it takes longer than FILLER_AFTER_S.
    Returns (value, ok)."""
    result = {}

    def run():
        try:
            result["value"] = fn()
            v = result["value"]
            text = v[0] if isinstance(v, tuple) else v
            if isinstance(text, str) and text.strip():
                try:
                    from audio_utils import prepare_speech
                    prepare_speech(text)
                except Exception:
                    pass
        except Exception as e:
            result["error"] = e
            print(f"[VOICE] request failed: {e}")

    t = threading.Thread(target=run, name="voice-ai", daemon=True)
    t.start()
    t.join(FILLER_AFTER_S)
    if t.is_alive():
        _speak(filler)
        t.join(AI_WAIT_S)
    return result.get("value"), not t.is_alive() and "error" not in result


def _answer(question):
    """(answer text, source) - the same order as Giya's own microphone:
    her own facts (version, battery, temperature, time ...), the Q&A store,
    then ChatGPT (if enabled)."""
    from qa_store import find_answer
    from settings import load_settings
    try:
        import robot_facts
        own = robot_facts.answer(question)
        if own:
            return own, "robot"
    except Exception as e:
        print(f"[FACTS] {e}")
    local = find_answer(question)
    if local:
        return local, "local"
    s = load_settings()
    lang = s.get("language", "en")
    _eye("thinking")
    if not s.get("chatgpt_enabled", True):
        return ("I don't know that one, and A I chat is turned off. "
                "You can enable it from the Speech A I page."), "none"
    import ai_fallback
    answer, ok = _in_background(
        lambda: ai_fallback.ask_gpt(question, language=lang), FILLER)
    if answer:
        return answer, "ai"
    return NO_INTERNET_REPLY, "none"


@voice_bp.route("/voice/ask", methods=["POST"])
def voice_ask():
    t0 = time.monotonic()
    handed_off = False
    if not _busy.acquire(blocking=False):
        return jsonify({"status": "error", "message": "busy",
                        "detail": "Giya is still answering the last question"}), 409
    try:
        text, audio, how = _read_request()
        print(f"[VOICE] /voice/ask from {request.remote_addr}: {how}")
        if audio is not None:
            data, ext = audio
            if len(data) > MAX_BYTES:
                return jsonify({"status": "error", "message": "audio too large"}), 413
            if len(data) < 200:
                return jsonify({"status": "error", "message": "audio empty"}), 400
            _eye("listening")
            text = _transcribe(_save_audio(data, ext))
        elif text is None:
            return jsonify({"status": "error",
                            "message": "send an audio file, a raw audio body, "
                                       "JSON {audio: base64} or JSON {text}"}), 400
        question = (text or "").strip()
        print(f"[VOICE] question {question!r} "
              f"(stt {time.monotonic() - t0:.2f}s)")
        if not question:
            _eye("speaking")
            _speak(NO_QUESTION_REPLY)
            _eye("idle")
            return jsonify({"status": "ok", "question": "", "answer": NO_QUESTION_REPLY,
                            "source": "none"}), 200
        answer, source = _answer(question)
        print(f"[VOICE] answer ({source}) after {time.monotonic() - t0:.2f}s")
        # The app gets the text now; Giya says it on her speaker afterwards
        # (a long answer would otherwise run past the app's request timeout).
        # The next question waits until she has finished speaking.
        def say():
            try:
                _eye("speaking")
                _speak(answer)
            finally:
                _eye("idle")
                _busy.release()
        threading.Thread(target=say, name="voice-say", daemon=True).start()
        handed_off = True
        return jsonify({"status": "ok", "question": question, "answer": answer,
                        "source": source}), 200
    except Exception as e:
        print(f"[VOICE] error: {e}")
        _eye("idle")
        return jsonify({"status": "error", "message": str(e)}), 500
    finally:
        if not handed_off:
            _busy.release()
