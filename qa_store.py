import json, os, re, difflib

QA_FILE = "qa_store.json"

def load_qa():
    if os.path.exists(QA_FILE):
        with open(QA_FILE, "r") as f:
            return json.load(f)
    return {}

def save_qa(qa_dict):
    with open(QA_FILE, "w") as f:
        json.dump(qa_dict, f, indent=2)

def add_qa(question: str, answer: str):
    qa = load_qa()
    qa[question.lower().strip()] = answer
    save_qa(qa)
    print(f"[QA] Stored: Q='{question}' A='{answer}'")

QA_MATCH_MIN = 0.85   # how alike the whole question must be (0-1)


def _norm(text: str) -> str:
    """Lower case, words only: "What is your friend name ?" -> "what is your friend name"."""
    return " ".join(re.findall(r"[a-z0-9']+", (text or "").lower()))


def find_answer(spoken_text: str) -> str | None:
    """Saved answer only when the WHOLE question matches (or almost:
    "what are you do" ~ "what are you doing"). The old "saved question
    anywhere inside" test answered "chief minister..." with the answer of
    "hi" (c-HI-ef) and every "tell me about..." with "tell me"; those now go
    to GPT."""
    qa = load_qa()
    spoken = _norm(spoken_text)
    if not spoken:
        return None
    best, best_ratio = None, 0.0
    for q, a in qa.items():
        saved = _norm(q)
        if saved == spoken:
            return a
        ratio = difflib.SequenceMatcher(None, saved, spoken).ratio()
        if ratio > best_ratio:
            best, best_ratio = a, ratio
    return best if best_ratio >= QA_MATCH_MIN else None
