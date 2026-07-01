"""Detection signals for Provenance Guard.

Signal 1 — Stylometric heuristics (pure Python, deterministic).

Measures the structural "shape" of prose. AI text tends to be uniform
(evenly-sized sentences), lightly punctuated, and heavy on formulaic transition
/ hedging phrases that LLMs overuse. We convert these into a single
ai_likelihood in [0, 1] (higher = more AI-like) from three sub-signals:

  1. AI-marker phrase density  (strongest; catches "furthermore", "it is
     important to note", "stakeholders", "transformative", etc.)
  2. Sentence-length burstiness (low variance -> AI-uniform)
  3. Punctuation density        (sparse -> AI-uniform)

Type-token ratio is still reported as a feature but is NOT scored: on short
texts it is dominated by length (few words repeat), so it is an unreliable
human/AI discriminator.

Blind spot: this signal is content-blind. Deliberately plain/uniform human
writing (technical docs, repetitive poetry) can look "AI," and short texts give
too little data for burstiness to be stable. That is why confidence is not
decided here.
"""

import json
import os
import re
import statistics


# Formulaic transitions, hedges, and buzzwords that LLM prose overuses.
AI_MARKER_PHRASES = [
    "it is important to note", "it is worth noting", "it is essential",
    "essential to consider", "equally essential", "important to consider",
    "furthermore", "moreover", "in conclusion", "as a result",
    "plays a crucial role", "play a crucial role", "crucial role",
    "wide range of", "various sectors", "in today's world", "in the realm of",
    "transformative", "paradigm", "stakeholders", "leverage", "delve",
    "underscore", "pivotal", "robust", "seamless", "foster", "navigate",
    "landscape", "numerous", "responsible deployment", "collaborate",
    "ethical implications", "ensure", "notably", "significantly",
]


def _ai_marker_density(text):
    """Fraction-ish AI-marker signal: count of formulaic phrases, saturating."""
    lowered = text.lower()
    count = sum(lowered.count(phrase) for phrase in AI_MARKER_PHRASES)
    words = len(_tokenize_words(text)) or 1
    # Normalize per 100 words so short and long texts are comparable, then
    # saturate: ~3 markers per 100 words already reads as strongly AI.
    per_100 = count / words * 100
    return _clamp(per_100 / 3.0), count


def _split_sentences(text):
    # Split on sentence-ending punctuation followed by whitespace.
    parts = re.split(r"[.!?]+\s+", text.strip())
    return [p for p in parts if p.strip()]


def _tokenize_words(text):
    return re.findall(r"[A-Za-z']+", text.lower())


def stylometry_signal(text):
    """Return {'ai_likelihood': float in [0,1], 'features': {...}}."""
    words = _tokenize_words(text)
    sentences = _split_sentences(text)

    word_count = len(words)
    sentence_count = len(sentences)

    # Words per sentence, used for mean length and burstiness.
    words_per_sentence = [len(_tokenize_words(s)) for s in sentences]
    words_per_sentence = [n for n in words_per_sentence if n > 0]

    mean_sentence_length = (
        statistics.mean(words_per_sentence) if words_per_sentence else 0.0
    )
    # Burstiness: std-dev of sentence length. Human writing varies more.
    sentence_length_stdev = (
        statistics.pstdev(words_per_sentence) if len(words_per_sentence) > 1 else 0.0
    )
    # Type-token ratio: vocabulary diversity.
    type_token_ratio = (len(set(words)) / word_count) if word_count else 0.0
    # Punctuation density: punctuation marks per word.
    punctuation_count = len(re.findall(r"[,.;:!?—\-()\"']", text))
    punctuation_density = (punctuation_count / word_count) if word_count else 0.0

    marker_score, marker_count = _ai_marker_density(text)

    features = {
        "word_count": word_count,
        "sentence_count": sentence_count,
        "mean_sentence_length": round(mean_sentence_length, 3),
        "sentence_length_stdev": round(sentence_length_stdev, 3),
        "type_token_ratio": round(type_token_ratio, 3),
        "punctuation_density": round(punctuation_density, 3),
        "ai_marker_count": marker_count,
    }

    ai_likelihood = _score_features(sentence_length_stdev, punctuation_density, marker_score)

    return {"ai_likelihood": round(ai_likelihood, 3), "features": features}


def _score_features(sentence_length_stdev, punctuation_density, marker_score):
    """Map structural features to an AI-likelihood in [0, 1].

    Each sub-signal is in [0, 1] where higher means more AI-like. The AI-marker
    phrase signal is weighted most because it is the most direct structural tell;
    burstiness and punctuation are weaker, noisier supports (especially on short
    text). Weights are heuristic and tunable against a labeled corpus.
    """
    # Formulaic phrasing / buzzwords: the strongest structural tell.
    marker_ai = marker_score

    # Low sentence-length variance -> more AI-like. Human prose commonly has a
    # std-dev of several words; near-zero variance is a strong AI/uniform tell.
    burstiness_ai = _clamp(1.0 - (sentence_length_stdev / 8.0))

    # Sparse punctuation trends AI-uniform; richer punctuation trends human.
    punctuation_ai = _clamp(1.0 - (punctuation_density / 0.2))

    return _clamp(0.60 * marker_ai + 0.25 * burstiness_ai + 0.15 * punctuation_ai)


def _clamp(value, low=0.0, high=1.0):
    return max(low, min(high, value))


# ---------------------------------------------------------------------------
# Signal 2 — LLM classification via Groq (semantic).
#
# Asks a model to judge, holistically, whether the text reads as human- or
# AI-written and to return a JSON ai_likelihood in [0, 1] plus a one-line
# rationale. Captures semantic/stylistic tells the structural signal can't see.
#
# Blind spot: non-deterministic and can be confidently wrong; biased toward
# reading formal/encyclopedic human prose as "AI"; costs a network call and can
# fail. On any failure we return available=False so scoring can degrade to
# stylometry alone (with capped confidence).
# ---------------------------------------------------------------------------

GROQ_MODEL = os.environ.get("GROQ_MODEL", "llama-3.3-70b-versatile")

_LLM_PROMPT = (
    "You are a forensic text-attribution analyst. Judge whether the TEXT below "
    "was written by a human or generated by an AI language model. Consider "
    "semantic coherence, generic phrasing, over-even structure, and lack of "
    "lived specificity. Respond with ONLY a JSON object of the form "
    '{{"ai_likelihood": <number 0..1>, "rationale": "<one short sentence>"}} '
    "where 0 means definitely human and 1 means definitely AI.\n\nTEXT:\n{text}"
)


def llm_signal(text):
    """Return {'ai_likelihood': float|None, 'rationale': str, 'available': bool}."""
    api_key = os.environ.get("GROQ_API_KEY")
    if not api_key:
        return {"ai_likelihood": None, "rationale": "GROQ_API_KEY not set.", "available": False}

    try:
        from groq import Groq

        client = Groq(api_key=api_key)
        completion = client.chat.completions.create(
            model=GROQ_MODEL,
            messages=[{"role": "user", "content": _LLM_PROMPT.format(text=text)}],
            temperature=0.0,
            response_format={"type": "json_object"},
        )
        raw = completion.choices[0].message.content
        data = json.loads(raw)
        likelihood = _clamp(float(data["ai_likelihood"]))
        rationale = str(data.get("rationale", "")).strip()
        return {"ai_likelihood": round(likelihood, 3), "rationale": rationale, "available": True}
    except Exception as exc:  # network/parse/key errors -> graceful degrade
        return {"ai_likelihood": None, "rationale": f"LLM unavailable: {exc}", "available": False}
