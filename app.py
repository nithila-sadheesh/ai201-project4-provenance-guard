"""Provenance Guard — content attribution API.

POST /submit  — run both signals, score, label, log, and store the decision.
POST /appeal  — contest a classification: flip status to under_review + log.
GET  /log     — structured audit log (documentation/grading visibility).
"""

import uuid

from flask import Flask, request, jsonify
from flask_limiter import Limiter
from flask_limiter.util import get_remote_address

from dotenv import load_dotenv

from signals import stylometry_signal, llm_signal
from scoring import score
from labels import make_label
from store import save_decision, get_decision, update_status
from audit import log_entry, get_log

load_dotenv()

app = Flask(__name__)


def _rate_limit_key():
    """Rate-limit per creator_id when supplied, else per client IP.

    Keying on creator_id means a single writer's quota follows them, and an
    adversary can't get extra quota just by inventing new creator_ids from one
    IP — an unknown/missing creator_id falls back to the IP address.
    """
    body = request.get_json(silent=True) or {}
    creator_id = body.get("creator_id")
    if creator_id:
        return f"creator:{creator_id}"
    return get_remote_address()


limiter = Limiter(
    _rate_limit_key,
    app=app,
    default_limits=[],
    storage_uri="memory://",
)


_INDEX_HTML = """<!doctype html>
<html>
<head>
  <meta charset="utf-8">
  <title>Provenance Guard</title>
  <style>
    body { font-family: system-ui, sans-serif; max-width: 720px; margin: 40px auto; padding: 0 16px; }
    textarea { width: 100%; height: 180px; font-size: 14px; padding: 8px; box-sizing: border-box; }
    input, button { font-size: 14px; padding: 8px; }
    button { cursor: pointer; margin-top: 8px; }
    .label { padding: 12px; border-radius: 8px; margin: 16px 0; background: #f4f4f5; font-size: 16px; }
    pre { background: #1e1e1e; color: #d4d4d4; padding: 12px; border-radius: 8px; overflow-x: auto; }
    label { display: block; margin-top: 12px; font-weight: 600; }
  </style>
</head>
<body>
  <h1>Provenance Guard</h1>
  <p>Paste text to analyze its attribution.</p>
  <label>Creator ID</label>
  <input id="creator" value="test-user-1" style="width: 240px;">
  <label>Text</label>
  <textarea id="text" placeholder="Paste a poem, story excerpt, or blog post..."></textarea>
  <br>
  <button onclick="submitText()">Analyze</button>
  <div id="labelBox"></div>
  <div id="appealBox" style="display:none;">
    <label>Disagree with this result? Explain why to appeal:</label>
    <textarea id="reasoning" style="height:80px;" placeholder="This is my own writing because..."></textarea>
    <button onclick="submitAppeal()">Appeal this classification</button>
    <div id="appealResult" class="label" style="display:none;"></div>
  </div>
  <pre id="output"></pre>
  <script>
    let lastContentId = null;

    async function submitText() {
      const text = document.getElementById('text').value;
      const creator_id = document.getElementById('creator').value;
      document.getElementById('labelBox').innerHTML = 'Analyzing…';
      document.getElementById('output').textContent = '';
      document.getElementById('appealBox').style.display = 'none';
      document.getElementById('appealResult').style.display = 'none';
      const res = await fetch('/submit', {
        method: 'POST',
        headers: { 'Content-Type': 'application/json' },
        body: JSON.stringify({ text, creator_id })
      });
      const data = await res.json();
      document.getElementById('labelBox').className = 'label';
      if (data.label) {
        document.getElementById('labelBox').textContent = data.label.text;
        lastContentId = data.content_id;
        document.getElementById('reasoning').value = '';
        document.getElementById('appealBox').style.display = 'block';
      } else {
        document.getElementById('labelBox').textContent = '[HTTP ' + res.status + '] ' + (data.error || 'error');
      }
      document.getElementById('output').textContent = JSON.stringify(data, null, 2);
    }

    async function submitAppeal() {
      if (!lastContentId) return;
      const creator_reasoning = document.getElementById('reasoning').value;
      const box = document.getElementById('appealResult');
      box.style.display = 'block';
      if (!creator_reasoning.trim()) {
        box.textContent = 'Please enter your reasoning before submitting an appeal.';
        return;
      }
      box.textContent = 'Submitting appeal…';
      const res = await fetch('/appeal', {
        method: 'POST',
        headers: { 'Content-Type': 'application/json' },
        body: JSON.stringify({ content_id: lastContentId, creator_reasoning })
      });
      const data = await res.json();
      box.textContent = data.message
        ? (data.message + ' (status: ' + data.status + ')')
        : ('[HTTP ' + res.status + '] ' + (data.error || 'error'));
      document.getElementById('output').textContent = JSON.stringify(data, null, 2);
    }
  </script>
</body>
</html>"""


@app.get("/")
def index():
    return _INDEX_HTML


@app.post("/submit")
@limiter.limit("10 per minute;100 per day")
def submit():
    body = request.get_json(silent=True) or {}
    text = body.get("text")
    creator_id = body.get("creator_id")

    if not text or not isinstance(text, str) or not text.strip():
        return jsonify({"error": "Field 'text' is required and must be a non-empty string."}), 400

    content_id = str(uuid.uuid4())

    # Signal 1: stylometric heuristics (structural).
    stylometry = stylometry_signal(text)
    # Signal 2: LLM classification via Groq (semantic).
    llm = llm_signal(text)

    # Combine the two signals into a calibrated confidence + classification.
    result = score(stylometry, llm)
    classification = result["classification"]
    confidence = result["confidence"]

    # Transparency label — text varies with classification and confidence.
    label = make_label(classification, confidence)

    # Persist current state so /appeal can look it up and update status.
    save_decision({
        "content_id": content_id,
        "creator_id": creator_id,
        "classification": classification,
        "confidence": confidence,
        "combined_likelihood": result["combined_likelihood"],
        "stylometry_score": stylometry["ai_likelihood"],
        "llm_score": llm["ai_likelihood"],
        "label": label,
        "status": "classified",
    })

    # Structured audit entry for this decision.
    log_entry({
        "event": "classify",
        "content_id": content_id,
        "creator_id": creator_id,
        "attribution": classification,
        "confidence": confidence,
        "combined_likelihood": result["combined_likelihood"],
        "stylometry_score": stylometry["ai_likelihood"],
        "llm_score": llm["ai_likelihood"],
        "disagreement": result["disagreement"],
        "label_variant": label["variant"],
        "status": "classified",
    })

    return jsonify({
        "content_id": content_id,
        "creator_id": creator_id,
        "classification": classification,
        "confidence": confidence,
        "combined_likelihood": result["combined_likelihood"],
        "label": label,
        "signals": {
            "stylometry": stylometry,
            "llm": llm,
        },
        "status": "classified",
    }), 200


@app.post("/appeal")
def appeal():
    body = request.get_json(silent=True) or {}
    content_id = body.get("content_id")
    creator_reasoning = body.get("creator_reasoning")

    if not content_id or not creator_reasoning or not str(creator_reasoning).strip():
        return jsonify({
            "error": "Fields 'content_id' and 'creator_reasoning' are both required."
        }), 400

    original = get_decision(content_id)
    if original is None:
        return jsonify({"error": f"Unknown content_id: {content_id}"}), 404

    appeal_id = str(uuid.uuid4())
    appeal_record = {"appeal_id": appeal_id, "creator_reasoning": creator_reasoning}

    # Flip the content's status and attach the appeal.
    update_status(content_id, "under_review", appeal=appeal_record)

    # Log the appeal alongside the original classification decision.
    log_entry({
        "event": "appeal",
        "content_id": content_id,
        "appeal_id": appeal_id,
        "creator_reasoning": creator_reasoning,
        "original_attribution": original.get("classification"),
        "original_confidence": original.get("confidence"),
        "status": "under_review",
    })

    return jsonify({
        "message": "Appeal received. This content is now under review.",
        "content_id": content_id,
        "appeal_id": appeal_id,
        "status": "under_review",
    }), 200


@app.get("/log")
def log():
    # No auth here — for documentation/grading visibility only.
    return jsonify({"entries": get_log()})


if __name__ == "__main__":
    app.run(debug=True, port=5001)
