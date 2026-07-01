"""Transparency label generation (planning.md §4).

Three variants, selected by the scoring result. The AI variant is hedged and
always carries the appeal pointer, reflecting that a false positive (branding a
human's work as AI) is the costlier error on a writing platform.

  A = high-confidence AI     (classification likely_ai)
  B = high-confidence human   (classification likely_human)
  C = uncertain               (classification uncertain, or low confidence)
"""

# Below this confidence, even a likely_ai/likely_human result is presented as
# uncertain — the label must reflect genuine uncertainty, not a binary flip.
CONFIDENCE_FLOOR = 0.35


def make_label(classification, confidence):
    """Return {'variant': 'A'|'B'|'C', 'text': str} for the reader-facing label."""
    conf_pct = round(confidence * 100)

    # Low confidence always reads as uncertain regardless of which side it leans.
    if confidence < CONFIDENCE_FLOOR or classification == "uncertain":
        return {
            "variant": "C",
            "text": (
                "❓ Attribution uncertain. Our analysis couldn't confidently "
                "determine whether this text was written by a human or AI "
                f"(confidence: low, {conf_pct}%). We're showing this honestly "
                "rather than guessing. No attribution claim is being made."
            ),
        }

    if classification == "likely_ai":
        return {
            "variant": "A",
            "text": (
                "⚠️ Likely AI-generated. Our analysis suggests this text was "
                "probably created with the help of AI writing tools "
                f"(confidence: high, {conf_pct}%). This is an automated estimate, "
                "not a certainty. If you're the creator and disagree, you can "
                "appeal this label."
            ),
        }

    if classification == "likely_human":
        return {
            "variant": "B",
            "text": (
                "✅ Likely human-written. Our analysis found no strong signs of "
                f"AI generation in this text (confidence: high, {conf_pct}%). "
                "This is an automated estimate, not a guarantee."
            ),
        }

    # Fallback safety net — should not be reached.
    return {
        "variant": "C",
        "text": (
            "❓ Attribution uncertain. No attribution claim is being made "
            f"(confidence: {conf_pct}%)."
        ),
    }
