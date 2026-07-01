# Provenance Guard

A content-attribution service for a writing platform. It accepts a piece of
text, estimates whether it reads as **AI-generated** or **human-written**,
returns a **calibrated confidence score** and a **plain-language transparency
label**, records every decision in a **structured audit log**, and gives
creators a path to **appeal**.

**Design stance:** perfect AI detection is an unsolved problem, so this system is
built to *acknowledge uncertainty honestly* rather than fake certainty. On a
writing platform, a **false positive (branding a human's work as AI) is more
damaging than a false negative**, so the scoring, thresholds, and label wording
are deliberately biased toward protecting the human creator and toward saying
"we're not sure" when the signals disagree.

---

## Quick start

```bash
python3 -m venv .venv && source .venv/bin/activate
pip install -r requirements.txt
echo "GROQ_API_KEY=your_key_here" > .env
python3 app.py            # serves on http://localhost:5001
```

> **Port note:** macOS reserves port 5000 for AirPlay Receiver, so this app runs
> on **5001**. Override with `PORT=8080 python3 app.py` if needed.

Open **http://localhost:5001/** for a browser form (type text → Analyze → see the
label → optionally Appeal), or use the API directly.

### Endpoints
| Method | Path | Purpose |
|---|---|---|
| `GET`  | `/`       | Browser UI for submitting text and appealing. |
| `POST` | `/submit` | Analyze text → classification, confidence, label. Rate-limited. |
| `POST` | `/appeal` | Contest a classification → status `under_review`. |
| `GET`  | `/log`    | Structured audit log (JSON). |

---

## Architecture overview — the path of one submission

```
        raw text
Client ───────────► [Rate Limiter] ──pass──► POST /submit
                                                  │ raw text
                          ┌───────────────────────┼───────────────────────┐
                          ▼                                                ▼
              Signal 1: Stylometry (Python)               Signal 2: LLM / Groq (semantic)
              ai_likelihood 0–1 + features                ai_likelihood 0–1 + rationale
                          └───────────────────────┬───────────────────────┘
                                                  ▼
                                    Confidence Scorer  (blend + disagreement penalty)
                                    combined_likelihood, confidence, classification
                                                  ▼
                                    Label Generator  (variant A / B / C)
                                                  ▼
                    ┌─────────────┬───────────────┴───────────────┐
                    ▼             ▼                                ▼
              Content Store   Audit Log (JSONL)          JSON response → Client
              (current state) (append-only history)      {classification, confidence,
                                                           label, signals}
```

A submission passes the **rate limiter**, then runs through **two independent
signals** (structural stylometry + a semantic LLM judgment). The **confidence
scorer** blends them, penalizing disagreement so borderline cases stay
uncertain. The **label generator** turns the result into one of three
plain-language labels. The decision is written to the **content store** (current
state, so appeals can find it) and the **audit log** (append-only history), then
returned to the client.

**Appeal flow:** `POST /appeal` looks up the `content_id` in the content store,
appends the creator's reasoning, flips **status → `under_review`**, writes an
`appeal` audit entry, and confirms — with **no automated re-classification**.

**Files:** `app.py` (routes + UI), `signals.py` (both signals), `scoring.py`
(blend/confidence), `labels.py` (three variants), `store.py` (current state),
`audit.py` (log).

---

## Detection signals

The pipeline uses **two genuinely independent signals** — one measures
*structure*, one measures *meaning*. Their independence is the point: when they
**agree** we can be confident; when they **disagree**, that disagreement is
itself evidence of uncertainty and is surfaced rather than hidden.

### Signal 1 — Stylometric heuristics (structural, `signals.py`)
Pure-Python, deterministic. It scores three sub-features into one
`ai_likelihood ∈ [0,1]`:

- **AI-marker phrase density (weight 0.60)** — counts formulaic transitions,
  hedges, and buzzwords that LLM prose overuses (*"it is important to note,"
  "furthermore," "stakeholders," "transformative," "ethical implications,"
  "responsible deployment"…*), normalized per 100 words and saturating.
- **Sentence-length burstiness (0.25)** — std-dev of words per sentence. Human
  writing is *bursty* (short sentences next to long ones); AI trends uniform.
- **Punctuation density (0.15)** — marks per word; sparse, regular punctuation
  trends AI-uniform.

**Why chosen:** these are cheap, transparent, deterministic, and require no
network. The AI-marker component in particular captures a *concrete, defensible*
tell — LLMs really do overproduce a recognizable set of connective phrases — and
it's the sub-feature that does most of the discriminating work.

**Why not type-token ratio (a metric we removed from scoring):** we still report
TTR as a feature, but it is **not scored**. On short texts TTR is dominated by
length (few words get a chance to repeat), so it's an unreliable human/AI
discriminator — in early testing it wrongly pushed a clearly-AI paragraph toward
"human" purely because the text was short. That's a signal blind spot we chose to
stop trusting.

**What it misses:** it is **content-blind**. Deliberately plain, uniform human
writing (technical docs, a minimalist or heavily-repetitive poem) can look "AI,"
and a savvy user can dodge it by avoiding the marker phrases. Burstiness is also
unstable on very short text (too few sentences to estimate variance).

### Signal 2 — LLM classification via Groq (semantic, `signals.py`)
Sends the text to a Groq-hosted model (`llama-3.3-70b-versatile`, temperature 0,
JSON-mode) asking for `{ai_likelihood, rationale}`. Captures holistic semantic
and stylistic coherence — generic phrasing, over-even structure, lack of lived
specificity — that raw counts can't see.

**Why chosen:** it reads *meaning*, which is exactly the axis stylometry is blind
to. Pairing a structural and a semantic judge makes the combination more
informative than either alone, and gives us a principled basis for "uncertain"
(the two disagree).

**What it misses:** it is **non-deterministic and can be confidently wrong**; it
has no ground truth and may fabricate a rationale. It is biased toward reading
formal/encyclopedic *human* prose as "AI." It also costs a network call and can
fail — on any error the signal returns `available: false` and scoring degrades to
stylometry alone with **capped confidence**.

**If deploying for real:** we'd calibrate both signals against a large labeled
corpus (human vs. AI, across genres), replace the hand-tuned marker list and
weights with learned coefficients, add a perplexity/DetectGPT-style third signal,
run the LLM judge with self-consistency (multiple samples), and log outcomes from
the appeal queue to continuously re-tune — treating every upheld appeal as a
labeled false positive.

---

## Confidence scoring

**Design-first, not implementation-first.** We decided what the number should
*mean to a user* before choosing a formula: **0.5 means "the system genuinely
cannot tell,"** and near-0.5 results are given the benefit of the doubt (mapped
to the *uncertain* label). We then engineered the math to produce that.

**How the signals combine (`scoring.py`):**

1. **Blend:** `combined_likelihood = 0.35 · stylometry + 0.65 · llm`. The
   semantic signal leads because it's the more reliable judge; stylometry is a
   noisier structural support. (This weighting was tuned — see AI usage §2.)
2. **Confidence = distance from the 0.5 midpoint**, scaled to `[0,1]`:
   `|combined − 0.5| · 2`. A result near 0 or 1 is confident; near 0.5 is not.
3. **Disagreement penalty:** confidence is multiplied by `(1 − |stylometry −
   llm|)`. Genuine signal disagreement *lowers* confidence — this is what makes
   0.51 and 0.95 mean different things instead of a binary flip at 0.5.
4. **Three-way thresholds with the false-positive asymmetry:**
   `combined ≥ 0.75 → likely_ai`, `combined < 0.40 → likely_human`, else
   `uncertain`. The AI bar (0.75) is **deliberately higher** than the human bar
   (0.40) because wrongly accusing a human is the costlier error. Strong
   disagreement (`≥ 0.40`) also forces `uncertain` outright.
5. **Single-signal cap:** if Groq is down, we never report confidence above 0.5.

**How we validated it's meaningful:** we ran clearly-AI, clearly-human, and
borderline texts through the pipeline and confirmed (a) the confidence value
*varies widely* across cases rather than sitting near a constant, (b) clearer
cases score nearer the extremes, and (c) signal disagreement collapses confidence
toward zero. The four entries in the audit log below demonstrate this spread.

### Two example submissions (actual scores from the audit log)

**High-confidence case — clearly human writing**
```
classification:      likely_human
confidence:          0.604
combined_likelihood: 0.173
stylometry_score:    0.122     llm_score: 0.20     disagreement: 0.078
```
Both signals agree the text is human and sit far from 0.5, so confidence is high.

**Lower-confidence case — formal human writing that "looks" AI to one signal**
```
classification:      uncertain
confidence:          0.069
combined_likelihood: 0.588
stylometry_score:    0.193     llm_score: 0.80     disagreement: 0.607
```
Here the two signals **strongly disagree** (0.19 vs 0.80). The disagreement
penalty crushes confidence to 0.069 and the result is reported as **uncertain** —
exactly the honest answer. Confidence `0.604` vs `0.069` on real inputs shows the
score produces meaningful variation, not a constant.

---

## Transparency label

Three variants, selected by classification **and** confidence. The exact
displayed text (`{pct}` is the confidence as a percentage):

**Variant A — High-confidence AI** (`likely_ai`)
> ⚠️ Likely AI-generated. Our analysis suggests this text was probably created
> with the help of AI writing tools (confidence: high, {pct}%). This is an
> automated estimate, not a certainty. If you're the creator and disagree, you
> can appeal this label.

**Variant B — High-confidence human** (`likely_human`)
> ✅ Likely human-written. Our analysis found no strong signs of AI generation in
> this text (confidence: high, {pct}%). This is an automated estimate, not a
> guarantee.

**Variant C — Uncertain** (`uncertain`, or any result below the confidence floor)
> ❓ Attribution uncertain. Our analysis couldn't confidently determine whether
> this text was written by a human or AI (confidence: low, {pct}%). We're showing
> this honestly rather than guessing. No attribution claim is being made.

**Confidence floor:** even a `likely_ai`/`likely_human` result **displays as
Variant C** if confidence is below `0.35`. This prevents a low-confidence lean
from being shown to a reader as a confident accusation — the label must reflect
genuine uncertainty, not flip binary at a threshold. (In the audit log, the
fourth entry classifies as `likely_human` but has `label_variant: C` for exactly
this reason: confidence `0.284` is below the floor.)

---

## Rate limiting

`/submit` is limited via **Flask-Limiter** to:

```
10 per minute ; 100 per day
```

keyed by **`creator_id` when supplied, falling back to client IP**.

**Reasoning for these specific numbers:**
- **10/minute** — a real writer submits a *handful* of pieces per session while
  editing and resubmitting; they never legitimately need 10+ analyses in 60
  seconds. This comfortably covers genuine use while stopping a script from
  hammering the endpoint. It also bounds cost: **every `/submit` triggers a paid
  Groq call**, so allowing bursts is directly expensive.
- **100/day** — bounds sustained abuse and total Groq spend per identity, while
  sitting far above any single creator's realistic daily output.
- **Keying on `creator_id` (not just IP)** — a writer's quota follows their
  identity, and an adversary can't multiply their quota just by rotating
  `creator_id` values, because anonymous/missing IDs collapse back to the IP.

**Evidence (12 rapid requests, 10/min limit):**
```
200
200
200
200
200
200
200
200
200
200
429
429
```
The first 10 succeed; requests 11–12 return `429 Too Many Requests`.

---

## Audit log

Every decision (and every appeal) appends one structured JSON line to
`audit_log.jsonl`, surfaced via `GET /log`. Below are the four classification
entries — each carries **both individual signal scores** alongside the combined
confidence — followed by an **appeal** entry logged against entry #3.

| # | content (type) | attribution | confidence | stylometry | llm | disagreement | label |
|---|---|---|---|---|---|---|---|
| 1 | Fully AI-generated | `likely_ai` | 0.528 | 0.743 | 0.80 | 0.057 | A |
| 2 | Fully human-written | `likely_human` | 0.604 | 0.122 | 0.20 | 0.078 | B |
| 3 | Formal human (looks AI) | `uncertain` | 0.069 | 0.193 | 0.80 | 0.607 | C |
| 4 | Lightly-edited AI | `likely_human` | 0.284 | 0.129 | 0.40 | 0.271 | C |

Reading the spread:
- **#1 (AI)** — both signals high and agree → confident AI.
- **#2 (human)** — both low and agree → confident human.
- **#3 (formal human)** — stylometry says human, the LLM is fooled by the formal
  tone and says AI; large disagreement → **uncertain** (the system correctly
  refuses to accuse). This is the false-positive protection working.
- **#4 (lightly-edited AI)** — genuinely middling; leans human but confidence
  0.284 is below the floor, so it displays as **uncertain (Variant C)**.

**Appeal on entry #3** — the creator contested the `uncertain` result. The
appeal is logged *alongside* the original classification (same `content_id`),
and the content's status becomes `under_review`:
```json
{
  "timestamp": "2026-07-01T05:35:55.592Z",
  "event": "appeal",
  "content_id": "94199641-...",
  "appeal_id": "47120889-...",
  "creator_reasoning": "I wrote this myself. I am a non-native English speaker...",
  "original_attribution": "uncertain",
  "original_confidence": 0.069,
  "status": "under_review"
}
```

Raw entry shape:
```json
{
  "timestamp": "2026-07-01T05:22:27.793Z",
  "event": "classify",
  "content_id": "385df7b2-...",
  "creator_id": "test-user-1",
  "attribution": "likely_ai",
  "confidence": 0.528,
  "combined_likelihood": 0.78,
  "stylometry_score": 0.743,
  "llm_score": 0.8,
  "disagreement": 0.057,
  "label_variant": "A",
  "status": "classified"
}
```

---

## Appeals workflow

- **Who:** the creator (any caller holding the `content_id`; in production this
  would be auth-gated to the owner).
- **Input:** `content_id` + `creator_reasoning`.
- **On receipt:** look up the original decision (`404` if unknown), append the
  reasoning, set **status → `under_review`**, write an `appeal` audit entry
  (recording the original attribution + confidence), and return confirmation. No
  automated re-classification — a human reviewer works the queue via `GET /log`.

```bash
curl -s -X POST http://localhost:5001/appeal \
  -H "Content-Type: application/json" \
  -d '{"content_id":"<id>","creator_reasoning":"This is my own writing."}'
```

---

## Known limitations

- **Formal / encyclopedic human writing is the biggest failure mode.** Tied
  directly to our signals: the stylometry AI-marker list flags exactly the
  connective phrasing (*"furthermore," "it is important to note,"
  "stakeholders"*) that appears naturally in formal human essays, and the LLM
  judge is independently biased toward reading neutral, well-structured prose as
  AI. When *both* signals lean the same wrong way, the disagreement penalty won't
  save it and a careful human writer could be labeled AI. Our high AI threshold
  and the appeal path are the mitigations, not immunity.
- **Repetitive, simple-vocabulary poetry** scores as AI on stylometry (low
  burstiness) even though the uniformity is a deliberate human craft choice.
- **Very short texts** give burstiness too little data, so results lean on the
  LLM alone and confidence is (correctly) low.
- **Adversarial evasion:** a user who avoids marker phrases and varies sentence
  length can suppress the stylometry signal by construction.

---

## Spec reflection

**One way the spec helped:** its insistence that "confidence is a *design
decision* before a technical one" changed the order I worked in. Instead of
building signals and reading off whatever number fell out, I first decided that
**0.5 must mean "genuinely can't tell"** and that a false positive is the costly
error — and *then* engineered the disagreement penalty, the confidence floor, and
the asymmetric thresholds to deliver that. The result is a score whose meaning I
can defend, rather than an arbitrary output.

**One way the implementation diverged:** planning.md originally specified a
**50/50 blend** of the two signals and a stylometry model that scored **type-token
ratio**. Testing broke both assumptions. A clearly-AI paragraph came back
`uncertain` because (a) TTR was high on the short text and wrongly pulled
stylometry toward "human," and (b) the 50/50 blend let that bad stylometry score
drag down a correct LLM judgment. I diverged by **removing TTR from scoring**,
**adding an AI-marker-phrase feature**, and **re-weighting the blend to 0.35/0.65**
in the LLM's favor. The divergence was evidence-driven: the original spec
over-trusted a noisy structural metric.

---

## AI usage

**Instance 1 — Signal-1 redesign after a misclassification.** I directed the AI
to diagnose why a clearly-AI paragraph ("*Artificial intelligence represents a
transformative paradigm shift…*") was being classified `uncertain`. It traced the
failure to the type-token-ratio sub-feature (high TTR on short text → wrongly
"human," `stylometry_score 0.324`) and proposed replacing it with an AI-marker
phrase-density feature. I accepted the direction but **revised the specifics**:
I had it normalize marker counts *per 100 words* (so short and long texts are
comparable) with a saturating cap, and I set the internal weights myself
(marker 0.60 / burstiness 0.25 / punctuation 0.15). Result: the same text now
scores `stylometry 0.743` and classifies `likely_ai`.

**Instance 2 — Blend weight and confidence semantics.** I directed the AI to
implement the combined-confidence logic from my planning doc. Its first pass used
a plain **50/50 average** of the two signals. I **overrode** that: because the
LLM is the more reliable judge and stylometry is noisier, I changed the blend to
**0.35/0.65** and added a **disagreement penalty** and a **confidence floor** so
that low-confidence leans render as *uncertain* rather than as confident
accusations. I also overrode the label wording to be **hedged on the AI side**
and to always carry the appeal pointer, reflecting the false-positive asymmetry
that the AI's first draft didn't account for.
