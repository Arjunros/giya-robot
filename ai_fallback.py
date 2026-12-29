"""
ai_fallback.py - ChatGPT answers, limited by the monthly AI plan (ai_credit.py).

The OpenAI key is never in this file (the repo is public). It comes from:
  1. OPENAI_API_KEY in the environment, or
  2. ai_config.json {"openai_key": "..."} next to this file
     (written by the app's /settings/apikey; ignored by git).
"""
from openai import OpenAI
from settings import load_settings
import json, os, threading, time

import ai_credit

# One client for the whole run: a fresh one per question also meant a fresh
# TCP + TLS connection per question. Bounded so a request cannot hang: the
# SDK default is 600 s with 2 retries. Worst case 9 + ~1 s backoff + 9 s ends
# before main.GPT_WAIT_SEC (20 s) gives up, and the retry still covers a
# keep-alive connection the server had already closed.
GPT_TIMEOUT_S   = 9.0
GPT_CONNECT_S   = 4.0
GPT_MAX_RETRIES = 1
WARM_TIMEOUT_S  = 4.0

_client = None
_client_lock = threading.Lock()

import json as _json, os as _os


def _api_key():
    k = _os.environ.get("OPENAI_API_KEY", "").strip()
    if k:
        return k
    try:
        with open(_os.path.join(_os.path.dirname(_os.path.abspath(__file__)),
                               "ai_config.json")) as f:
            return _json.load(f).get("openai_key", "").strip()
    except (OSError, ValueError):
        return ""


def get_client():
    global _client
    with _client_lock:
        if _client is None:
            _client = _new_client()
        return _client

def _new_client():
    import httpx
    key = _api_key()   # OPENAI_API_KEY or ai_config.json (never in git)
    return OpenAI(api_key=key,
                  timeout=httpx.Timeout(GPT_TIMEOUT_S, connect=GPT_CONNECT_S),
                  max_retries=GPT_MAX_RETRIES)

def warm_up():
    """Open the HTTPS connection in the background while Whisper runs, so
    the question does not pay for it. A read-only model lookup; any failure
    is only logged - ask_gpt behaves exactly as without it."""
    def run():
        t0 = time.monotonic()
        try:
            model = load_settings().get("ai_model", "gpt-5.4-nano")
            get_client().with_options(timeout=WARM_TIMEOUT_S,
                                      max_retries=0).models.retrieve(model)
            print(f"[LAT] gpt_warm {time.monotonic() - t0:.2f}s")
        except Exception as e:
            print(f"[LAT] gpt_warm failed after {time.monotonic() - t0:.2f}s: {e}")
    threading.Thread(target=run, name="gpt-warm", daemon=True).start()

def ask_gpt(question: str, language: str = "en") -> str:
    t0 = time.monotonic()
    try:
        ok, reason = ai_credit.can_use()
    except Exception as e:                  # a broken plan file must not crash
        ok, reason = False, "no_plan"
        print(f"[AI PLAN] status failed: {e}")
    if not ok:
        print(f"[AI PLAN] ChatGPT blocked: {reason}")
        return ai_credit.blocked_message(reason, language)
    try:
        client = get_client()
        s = load_settings()
        model = s.get("ai_model", "gpt-5.4-nano")

        # The name the user gave the robot in the app (settings "robot_name").
        name = str(s.get("robot_name", "")).strip()[:30] or "Giya"
        if language == "ta":
            system_prompt = ("நீங்கள் ஒரு உதவியாளர். தமிழில் மட்டும் பதில் சொல்லுங்கள். சுருக்கமாக இரண்டு வாக்கியங்களில் பதில் சொல்லுங்கள்."
                             f" உங்கள் பெயர் {name}. நீங்கள் உதவி செய்யும் ஒரு நட்பான ரோபோ. கேள்விக்கு நேரடியாக பதில் சொல்லுங்கள்; உங்கள் பெயரை கேட்டால் மட்டும் உங்களை அறிமுகப்படுத்துங்கள். பயனர் மீண்டும் பதில் சொல்ல முடியாது, அதனால் திருப்பி கேள்வி கேட்காதீர்கள்; பொதுவான கேள்விக்கு முக்கியமான தகவல்களை சுருக்கமாக சொல்லுங்கள். எந்த நிறுவனத்தின் பெயரையும் சொல்ல வேண்டாம்.")
        else:
            system_prompt = ("You are a helpful assistant. Keep answers short and clear, maximum 2 sentences. No bullet points."
                             f" Your name is {name}. You are a friendly robot assistant here to help."
                             " Answer the question directly. Do NOT introduce yourself or say your name"
                             " in normal answers. Only when asked your name, who you are, or how you are:"
                             " say your name, that you are a robot here to help, and ask how you can help."
                             " This is a one-time question: the user cannot reply, so never ask the user a"
                             " question back and never ask for more details. If the question is general,"
                             " like 'tell about Chennai', give the most useful short facts about it."
                             " Never say you are ChatGPT or an AI model, and never name any company.")

        print(f"[GPT] Asking {model}: {question}")

        t_req = time.monotonic()
        print(f"[LAT] gpt_setup {t_req - t0:.2f}s")
        response = client.chat.completions.create(
            model=model,
            messages=[
                {"role": "system", "content": system_prompt},
                {"role": "user",   "content": question}
            ],
            max_completion_tokens=100
        )

        print(f"[LAT] gpt_request {time.monotonic() - t_req:.2f}s")
        try:
            ai_credit.charge(model, response.usage)
        except Exception as e:                       # never lose the answer
            print(f"[AI PLAN] could not record the cost: {e}")
        answer = (response.choices[0].message.content or "").strip()
        print(f"[GPT] Answer: {answer}")
        return answer or "Sorry, I don't have an answer for that."

    except Exception as e:
        print(f"[LAT] gpt_failed after {time.monotonic() - t0:.2f}s")
        print(f"[GPT] Error: {e}")
        return "Sorry, I could not connect to the internet to answer that."
