"""Confidence scoring for Provenance Guard (planning.md §3).

Combines the two signal scores into one calibrated result:

  - combined_likelihood: weighted blend of stylometry + LLM ai_likelihoods.
  - confidence: distance from the uncertain middle (0.5), in [0, 1], reduced by
    a disagreement penalty when the two signals diverge.
  - classification: three-way, with a deliberately HIGHER bar for calling
    something AI than human (false positives are costlier on a writing platform).

Thresholds (on combined_likelihood):
  >= 0.75  -> likely_ai
  0.40..0.75 -> uncertain
  < 0.40   -> likely_human
"""

# The semantic (LLM) signal is the more reliable judge; stylometry is a noisier
# structural support, so it carries less weight in the blend.
STYLOMETRY_WEIGHT = 0.35
LLM_WEIGHT = 0.65

AI_THRESHOLD = 0.75       # high bar: strong, agreeing evidence to call AI
HUMAN_THRESHOLD = 0.40    # easier to reach: protect the human creator

# When the LLM is unavailable we run on one signal; never claim high confidence.
SINGLE_SIGNAL_CONFIDENCE_CAP = 0.5


def score(stylometry, llm):
    """Combine signal dicts into the final scoring result.

    stylometry: {'ai_likelihood': float, ...}
    llm:        {'ai_likelihood': float|None, 'available': bool, ...}
    """
    s = stylometry["ai_likelihood"]
    llm_available = llm.get("available") and llm.get("ai_likelihood") is not None

    if llm_available:
        l = llm["ai_likelihood"]
        combined = STYLOMETRY_WEIGHT * s + LLM_WEIGHT * l
        disagreement = abs(s - l)
    else:
        # Degrade gracefully to stylometry alone.
        combined = s
        disagreement = 0.0

    # Confidence = how far from the "can't tell" midpoint, scaled to [0, 1].
    base_confidence = abs(combined - 0.5) * 2.0
    # Signal disagreement is genuine uncertainty: pull confidence down.
    confidence = base_confidence * (1.0 - disagreement)

    if not llm_available:
        confidence = min(confidence, SINGLE_SIGNAL_CONFIDENCE_CAP)

    confidence = _clamp(confidence)

    if combined >= AI_THRESHOLD:
        classification = "likely_ai"
    elif combined < HUMAN_THRESHOLD:
        classification = "likely_human"
    else:
        classification = "uncertain"

    # Strong disagreement should never be reported as a confident verdict.
    if disagreement >= 0.4 and classification != "uncertain":
        classification = "uncertain"

    return {
        "classification": classification,
        "confidence": round(confidence, 3),
        "combined_likelihood": round(combined, 3),
        "disagreement": round(disagreement, 3),
        "llm_available": bool(llm_available),
    }


def _clamp(value, low=0.0, high=1.0):
    return max(low, min(high, value))
