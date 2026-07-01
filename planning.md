# Provenance Guard — Planning

A content-attribution service for a writing platform. It accepts a piece of
text, estimates whether it reads as **AI-generated** or **human-written**,
returns a calibrated confidence score and a plain-language transparency label,
logs every decision to an audit trail, and gives creators a path to appeal.

**Design stance:** Perfect AI detection is an unsolved problem. This system is
built to *acknowledge uncertainty honestly* rather than to pretend certainty.
On a writing platform a **false positive (labeling a human's work as AI) is more
damaging than a false negative**, so the scoring and label design are
deliberately biased toward protecting the human creator and toward saying "we're
not sure" when the signals disagree.

---

## 1. Architecture Narrative — the path of one piece of text

A single submission travels through these components, in order:

1. **Client / Reader-facing UI** — a creator pastes text and calls
   `POST /submit`. The raw text is the only required input.

2. **Rate Limiter** (`flask-limiter`, in front of `/submit`) — checks the
   caller's identity (IP, and creator id when present) against a fixed window.
   If the caller is under the limit the request proceeds; if not, it is rejected
   with `429` before any expensive work happens. This both protects the Groq
   budget and blocks adversarial flooding.

3. **Submission Endpoint** (`POST /submit`, Flask) — validates the payload
   (non-empty text, minimum length), assigns a `content_id`, and orchestrates
   the pipeline. It is the only component that talks to all the others.

4. **Signal 1 — Stylometric Heuristics** (pure Python) — receives the raw text,
   computes structural statistics (sentence-length variance, type-token ratio,
   punctuation density, mean sentence length), and emits a single
   `ai_likelihood` score in **0–1** plus the underlying features. No network
   call; fast and deterministic.

5. **Signal 2 — LLM Classification** (Groq) — receives the raw text and a
   constrained prompt asking the model to judge human-vs-AI and return a JSON
   `ai_likelihood` (0–1) with a one-line rationale. Captures holistic
   semantic/stylistic coherence the heuristics can't see. If Groq is
   unavailable, the pipeline degrades gracefully (see Edge Cases).

6. **Confidence Scorer** (pure Python) — combines the two signal scores into one
   **combined AI-likelihood**, then converts that into a **confidence** value and
   a three-way classification (`likely_ai` / `uncertain` / `likely_human`). This
   is where the false-positive asymmetry is encoded.

7. **Label Generator** (pure Python) — maps the classification + confidence to
   one of three plain-language transparency-label variants and the exact display
   text shown to readers.

8. **Audit Log** (structured store, append-only JSON lines) — records the
   decision: `content_id`, timestamp, truncated text hash, each signal's output,
   combined score, confidence, classification, label text, and status. Appeals
   later append to the same record's history.

9. **Response** — the endpoint returns `{ content_id, classification,
   confidence, label, signals }` to the client, which renders the label.

**Appeal path:** a creator who disagrees calls `POST /appeal` with their
`content_id` and reasoning. The **Appeals Handler** looks up the original
decision, appends the appeal (reasoning + timestamp) to that record, flips the
content's **status to `under_review`**, writes an audit entry, and returns
confirmation. No automated re-classification occurs — a human reviewer works the
queue via `GET /log`.

---

## 2. Detection Signals (decided before any code)

Two signals, chosen because they are **genuinely independent**: one measures
*structure*, one measures *meaning*. Their disagreement is itself information and
drives the uncertain band.

### Signal 1 — Stylometric Heuristics (structural)
- **What it measures:** statistical shape of the prose, computed in pure Python:
  - *Sentence-length variance / burstiness* — std-dev of words per sentence.
  - *Type-token ratio (TTR)* — unique words ÷ total words (vocabulary diversity).
  - *Punctuation density* — punctuation marks ÷ words.
  - *Mean sentence length.*
- **Why it differs between human and AI:** AI text tends to be **uniform** —
  evenly sized sentences, smooth and "average" vocabulary, regular punctuation.
  Human writing is **burstier**: short punchy sentences next to long ones,
  idiosyncratic word choices, irregular rhythm. Low variance + mid-range TTR
  trends AI; high variance + extreme TTR trends human.
- **Output:** `ai_likelihood` in 0–1 (higher = more AI-like), plus the raw
  feature dict. Deterministic.
- **Blind spot:** It is purely structural and *content-blind*. A human writing
  in a deliberately plain, uniform style (technical docs, a children's story, a
  minimalist poem with repetition) looks statistically "AI." Conversely, an AI
  explicitly prompted to vary sentence length can mimic burstiness. Short texts
  (a few sentences) give it too little data to be stable.

### Signal 2 — LLM Classification via Groq (semantic)
- **What it measures:** a holistic judgment of whether the text *reads* as
  human or AI — semantic coherence, topic handling, the presence of clichéd
  "AI voice," hedging, and overly balanced structure that statistics miss.
- **Why it differs between human and AI:** an LLM has seen vast amounts of both
  and can recognize tells that aren't reducible to counts — generic transitions,
  suspiciously even-handed conclusions, lack of lived specificity.
- **Output:** parsed JSON `{ ai_likelihood: 0–1, rationale: string }`.
- **Blind spot:** It is **non-deterministic** and can be **confidently wrong**;
  it has no ground truth and may hallucinate a rationale. It is biased by topic
  (formal/encyclopedic human writing reads "AI" to it) and can be gamed by
  adversarial prompting in the text itself. It also costs a network call and can
  fail/time out.

**Why the pair is strong:** structure and meaning are orthogonal. When both
agree we can be confident; when they **disagree**, that genuinely signals
uncertainty, which is exactly what we want surfaced rather than hidden.

### Combining them into one confidence score
- Each signal yields `ai_likelihood ∈ [0,1]`.
- **Combined likelihood** = weighted blend, default `0.5 * stylometry + 0.5 * llm`
  (weights documented so they can be tuned). When the LLM is unavailable, fall
  back to stylometry alone but **cap confidence** (we never claim high confidence
  on one signal).
- **Agreement penalty (uncertainty):** if the two signals disagree strongly
  (`|stylometry − llm|` large), confidence is reduced — disagreement pushes the
  result toward the uncertain band regardless of the average.

---

## 3. Uncertainty Representation

**Decision-first:** we decide what the number means to a user, then engineer it.

- **What 0.5 means:** "The system genuinely cannot tell." It is not a coin-flip
  verdict — it maps to the **uncertain** label and the content is given the
  benefit of the doubt. 0.6 means "leaning one way but far from sure — treat as
  uncertain." Only scores well clear of the middle produce a confident verdict.

- **`confidence`** is reported as *distance from the uncertain middle*, in
  `[0,1]`: a combined likelihood near 0 or near 1 yields high confidence; near
  0.5 yields low confidence. So 0.95 and 0.51 produce *meaningfully different*
  labels — a hard requirement.

- **Thresholds (encode the false-positive asymmetry):**
  - `combined_likelihood ≥ 0.75` → **likely_ai**
  - `0.40 ≤ combined_likelihood < 0.75` → **uncertain**
  - `combined_likelihood < 0.40` → **likely_human**

  The AI threshold (0.75) is deliberately **higher and harder to reach** than the
  human threshold, and the uncertain band is **wider on the AI side**. We require
  strong, agreeing evidence before we will tell a reader something is AI, because
  wrongly branding a human's work is the costliest error. When signals disagree,
  the agreement penalty drags borderline-AI results back into `uncertain`.

- **How we test that scores are meaningful:** run a small labeled corpus —
  clearly human samples (personal essays, varied poetry) and clearly AI samples
  (raw model output) — and confirm (a) human samples land in `likely_human`,
  (b) AI samples land in `likely_ai`, (c) mixed/edited samples land in
  `uncertain`, and (d) confidence is monotonic — clearer cases score nearer the
  extremes. This is documented in the README.

---

## 4. Transparency Label Variants (final, written before UI)

Three variants. Plain language, no jargon, confidence made meaningful to a
non-technical reader, and the AI variant is hedged to respect the asymmetry.

**A. High-confidence AI** (`likely_ai`, high confidence)
> ⚠️ **Likely AI-generated.** Our analysis suggests this text was probably
> created with the help of AI writing tools (confidence: high). This is an
> automated estimate, not a certainty. If you're the creator and disagree, you
> can appeal this label.

**B. High-confidence Human** (`likely_human`, high confidence)
> ✅ **Likely human-written.** Our analysis found no strong signs of AI
> generation in this text (confidence: high). This is an automated estimate, not
> a guarantee.

**C. Uncertain** (`uncertain`, low/medium confidence)
> ❓ **Attribution uncertain.** Our analysis couldn't confidently determine
> whether this text was written by a human or AI. We're showing this honestly
> rather than guessing. No attribution claim is being made.

The displayed text also includes the numeric `confidence` so "high" is backed by
a value. The AI label always carries the appeal pointer.

---

## 5. Appeals Workflow

- **Who can appeal:** the content's creator (any caller who holds the
  `content_id`; on a real platform this would be auth-gated to the owner).
- **What they provide:** `content_id` and free-text `reasoning` (why they believe
  the classification is wrong). Optional contact field.
- **What the system does on receipt:**
  1. Look up the original decision by `content_id` (404 if unknown).
  2. Append the appeal — reasoning + timestamp — to that record's history.
  3. Set the content **status → `under_review`**.
  4. Write a structured **audit entry** (`event: appeal`).
  5. Return confirmation `{ content_id, status: under_review, appeal_id }`.
  6. **No automated re-classification.**
- **What a human reviewer sees** (via `GET /log`): the original text reference,
  both signal outputs, combined score, confidence, the label that was shown, the
  creator's reasoning, and the `under_review` status — everything needed to make
  a human call.

---

## 6. Anticipated Edge Cases (specific)

1. **Repetitive / simple-vocabulary poetry.** A poem built on refrain and a
   small word set produces low sentence-length variance and low TTR — the
   stylometry signal reads it as AI even though it's a deliberate human craft
   choice. Mitigation: the LLM signal should recognize poetic intent, and the
   disagreement between the two pushes the result to **uncertain** rather than a
   false AI verdict.

2. **Very short submissions (1–3 sentences).** There isn't enough text for
   variance/TTR to be statistically meaningful, so stylometry is noisy. Mitigation:
   enforce a minimum length, and below a soft threshold cap confidence so the
   system returns **uncertain** instead of a confident label.

3. **Human-written formal/technical prose** (documentation, encyclopedic style)
   reads "AI" to both signals because it's intentionally uniform and neutral —
   the highest false-positive risk. The high AI threshold + appeal path are the
   defense.

4. **AI text lightly human-edited** (the common real case) sits genuinely in the
   middle — correctly lands in **uncertain**, which is the honest answer.

---

## API Surface (the contract)

### `POST /submit`
Accepts a piece of text for attribution analysis. Rate-limited.
- **Request:** `{ "text": "<string, required, min length enforced>",
  "creator_id": "<optional string>" }`
- **Response 200:**
  ```json
  {
    "content_id": "uuid",
    "classification": "likely_ai | uncertain | likely_human",
    "confidence": 0.0,
    "label": { "variant": "A|B|C", "text": "..." },
    "signals": {
      "stylometry": { "ai_likelihood": 0.0, "features": { } },
      "llm":        { "ai_likelihood": 0.0, "rationale": "..." }
    },
    "status": "classified"
  }
  ```
- **Errors:** `400` empty/too-short text; `429` rate limit exceeded.

### `POST /appeal`
Lets a creator contest a classification.
- **Request:** `{ "content_id": "uuid", "reasoning": "<string, required>",
  "contact": "<optional>" }`
- **Response 200:** `{ "content_id": "uuid", "status": "under_review",
  "appeal_id": "uuid" }`
- **Errors:** `400` missing fields; `404` unknown `content_id`.

### `GET /log`
Returns the structured audit log (the reviewer/queue view).
- **Response 200:** `{ "entries": [ { audit entry }, ... ] }`
- Each entry: `event` (`classify` | `appeal`), `content_id`, `timestamp`,
  `text_hash`, `signals`, `combined_likelihood`, `confidence`,
  `classification`, `label_variant`, `status`, and `appeal` (when present).

---

## Architecture

### Submission flow
```
        raw text
Client ───────────► [Rate Limiter] ──pass──► POST /submit
                                                  │ raw text
                                                  ▼
                                    ┌─────────────────────────────┐
                                    │ Signal 1: Stylometry (Py)   │
                                    └─────────────┬───────────────┘
                                                  │ ai_likelihood(0–1)+features
                              raw text            ▼
                                    ┌─────────────────────────────┐
                                    │ Signal 2: LLM / Groq        │
                                    └─────────────┬───────────────┘
                                                  │ ai_likelihood(0–1)+rationale
                                                  ▼
                                    ┌─────────────────────────────┐
                                    │ Confidence Scorer           │
                                    │ blend + disagreement penalty│
                                    └─────────────┬───────────────┘
                              combined_likelihood, confidence, classification
                                                  ▼
                                    ┌─────────────────────────────┐
                                    │ Label Generator (A/B/C)     │
                                    └─────────────┬───────────────┘
                                                  │ label text + all above
                          ┌───────────────────────┼───────────────────────┐
                          ▼                                                ▼
                ┌──────────────────┐                          { content_id, class,
                │ Audit Log (JSONL)│◄──── event: classify      confidence, label,
                └──────────────────┘                            signals } ──► Client
```

### Appeal flow
```
Creator ──{content_id, reasoning}──► POST /appeal
                                          │
                                          ▼
                               look up original decision (by content_id)
                                          │ append reasoning + timestamp
                                          ▼
                               status ──► "under_review"
                                          │
                                          ▼
                          ┌──────────────────┐    event: appeal
                          │ Audit Log (JSONL)│◄──── (reasoning, status)
                          └──────────────────┘
                                          │
                                          ▼
                         { content_id, status: under_review, appeal_id } ──► Creator
```

**Narrative.** *Submission:* `POST /submit` passes the rate limiter, runs the
text through the structural and semantic signals, blends them into a confidence
score (penalizing disagreement so borderline cases stay uncertain), generates one
of three plain-language labels, writes a `classify` audit entry, and returns the
result. *Appeal:* `POST /appeal` looks up the original decision by `content_id`,
records the creator's reasoning, flips status to `under_review`, writes an
`appeal` audit entry, and confirms — with no automated re-classification.

---

## AI Tool Plan

### M3 — Submission endpoint + first signal
- **Spec sections provided to the AI tool:** §2 (Detection Signals — Signal 1),
  the API Surface contract for `/submit`, and the Architecture diagram.
- **Ask it to generate:** a Flask app skeleton (`app.py`) with a `POST /submit`
  route returning the contract shape, plus the `stylometry_signal(text)` function
  that computes the features and returns `ai_likelihood`.
- **Verify:** call `stylometry_signal()` directly on a few clearly-human and
  clearly-AI samples *before wiring it into the endpoint*; confirm AI-uniform
  text scores higher and varied human text scores lower. Then hit `/submit` and
  confirm the JSON shape.

### M4 — Second signal + confidence scoring
- **Spec sections provided:** §2 (Signal 2), §3 (Uncertainty Representation —
  thresholds, asymmetry, disagreement penalty), and the diagram.
- **Ask it to generate:** the `llm_signal(text)` function (Groq call + strict
  JSON parse with a fallback) and the `score(stylometry, llm)` function
  implementing the blend, disagreement penalty, confidence, and three-way
  thresholds.
- **Verify:** run the labeled mini-corpus and check scores **vary meaningfully** —
  clearly-AI → `likely_ai` with high confidence, clearly-human → `likely_human`,
  edited/mixed → `uncertain`; confirm 0.51-type and 0.95-type cases get different
  labels and that signal disagreement lands in `uncertain`.

### M5 — Production layer (labels, appeals, audit, rate limit)
- **Spec sections provided:** §4 (Label Variants — exact text), §5 (Appeals
  Workflow), the API Surface for `/appeal` and `/log`, and the diagram.
- **Ask it to generate:** the `make_label(classification, confidence)` generator
  returning the exact A/B/C text, the `POST /appeal` endpoint (lookup → append →
  status `under_review` → audit), the `GET /log` reader, and the `flask-limiter`
  config on `/submit`.
- **Verify:** craft inputs that reach **all three** label variants; submit then
  appeal one item and confirm its status flips to `under_review` and an `appeal`
  audit entry appears in `GET /log`; exceed the rate limit and confirm `429`.

---

## Rate Limiting (reasoning, finalized in README)
Realistic creator behavior on a writing platform is a *handful* of submissions
per session, not hundreds. Planned limits: a modest **per-minute** cap to stop
burst flooding and a **daily** cap per identity to bound abuse and Groq cost,
keyed by creator id where available and IP otherwise. Exact numbers and the
adversarial-flooding reasoning are documented in the README.
