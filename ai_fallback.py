from openai import OpenAI
from settings import load_settings
import json, os

BASE_DIR = os.path.dirname(os.path.abspath(__file__))
AI_CONFIG = os.path.join(BASE_DIR, "ai_config.json")


def get_api_key() -> str:
    # The app saves the key via POST /settings/apikey into ai_config.json;
    # this used to be ignored (key was hardcoded to ""), so ChatGPT never worked.
    try:
        with open(AI_CONFIG) as f:
            key = json.load(f).get("openai_key", "").strip()
            if key:
                return key
    except Exception:
        pass
    return os.environ.get("OPENAI_API_KEY", "").strip()


def get_client():
    key = get_api_key()
    if not key:
        raise RuntimeError("No OpenAI API key set (save one from the app)")
    return OpenAI(api_key=key)

def ask_gpt(question: str, language: str = "en") -> str:
    try:
        client = get_client()
        s = load_settings()
        model = s.get("ai_model", "gpt-5.4-nano")

        if language == "ta":
            system_prompt = "நீங்கள் ஒரு உதவியாளர். தமிழில் மட்டும் பதில் சொல்லுங்கள். சுருக்கமாக இரண்டு வாக்கியங்களில் பதில் சொல்லுங்கள்."
        else:
            system_prompt = "You are a helpful assistant. Keep answers short and clear, maximum 2 sentences. No bullet points."

        print(f"[GPT] Asking {model}: {question}")

        response = client.chat.completions.create(
            model=model,
            messages=[
                {"role": "system", "content": system_prompt},
                {"role": "user",   "content": question}
            ],
            max_completion_tokens=100
        )

        answer = response.choices[0].message.content.strip()
        print(f"[GPT] Answer: {answer}")
        return answer

    except Exception as e:
        print(f"[GPT] Error: {e}")
        return "Sorry, I could not connect to the internet to answer that."
