# ADK 2.0 Definition-Driven Workflow Orchestration Engine

A **zero-dependency**, locally executable Proof of Concept (POC) for a definition-driven workflow engine built in Python using the [Google Agent Development Kit (ADK) 2.0](https://google.github.io/adk-docs/).

The engine reads a JSON workflow topology from an in-memory SQLite database and dynamically compiles it into a native ADK execution graph, blending **deterministic functions**, **autonomous LLM agents**, and **human-in-the-loop checkpoints** in a single unified runtime.

---

## Architecture

```
python-adk-engine/
├── app.py                        # FastAPI server (lifespan, endpoints)
├── requirements.txt
├── database/
│   ├── connection.py             # In-memory SQLite singleton
│   └── models.py                 # DDL + seed data bootstrap
└── engine/
    ├── schema.py                 # Pydantic models (JSON Schema Contract)
    ├── factory.py                # WorkflowFactory: compiles JSON topology into native Workflow graph
    ├── runner.py                 # WorkflowRunner: executes Workflow using native ADK Runner + InMemorySessionService
    └── agents/
        └── mock_agent.py         # MockFraudDetectionAgent (stub) + real LlmAgent factory
```

### Node Type → ADK Mapping

| JSON Node Type | ADK Runtime Component | Behavior |
|---|---|---|
| `DETERMINISTIC_FUNCTION` | Wrapped function node (`@node`) | Synchronous function call, no LLM |
| `AUTONOMOUS_AGENT` | Dynamic runner node + `LlmAgent` | Async agent execution |
| `HUMAN_IN_THE_LOOP` | `google.adk.events.RequestInput` | Suspends execution, awaits human input |

### Human-in-the-Loop Protocol

```
POST /execute  →  [DETERMINISTIC] →  [AUTONOMOUS_AGENT] →  [HUMAN_IN_THE_LOOP]
                                                                        │
                                                              serialize state to SQLite
                                                              return HTTP 202 + session_id
                                                                        │
                                               Human reviews  │  POST /resume/{session_id}
                                                                        │
                                                              load state from SQLite
                                                              inject human_response
                                                              continue DAG → COMPLETED
```

---

## Prerequisites

- Python 3.11+
- pip
- No Docker, no PostgreSQL, no external services required

**Optional** (for real Gemini AI instead of mock agents):
- A `GOOGLE_API_KEY` from [Google AI Studio](https://aistudio.google.com/app/apikey)

---

## Installation

### 1. Navigate to the module

```bash
cd OrchestrationAgentPoc/python-adk-engine
```

### 2. Create and activate a virtual environment

```bash
python3 -m venv .venv
source .venv/bin/activate      # macOS / Linux
# .venv\Scripts\activate       # Windows
```

### 3. Install dependencies

```bash
pip install -r requirements.txt
```

Full dependency list:

```
google-adk>=1.0.0      # Google Agent Development Kit 2.0
google-genai>=1.0.0    # Content/Part types for ADK messages
fastapi>=0.111.0       # Web framework
uvicorn[standard]>=0.29.0  # ASGI server
pydantic>=2.7.0        # Data validation
# sqlite3 is Python stdlib — no install needed
```

---

## Running the Server

### Option A: Mock mode (no API key needed)

The engine automatically detects when `GOOGLE_API_KEY` is absent and switches to `MockFraudDetectionAgent` — a deterministic stub that always returns `HIGH_RISK / MANUAL_REVIEW`, forcing the workflow into the `HUMAN_IN_THE_LOOP` branch.

```bash
uvicorn app:app --reload --port 8000
```

You should see:
```
INFO | Lifespan | Initializing in-memory SQLite database...
INFO | Lifespan | Database ready. Seeded workflow: wf-payment-processing-v1
INFO | Lifespan | ADK Orchestration Engine started. 🚀
INFO | Uvicorn running on http://127.0.0.1:8000
```

### Option B: Live Gemini mode

```bash
export GOOGLE_API_KEY="your-gemini-api-key-here"
uvicorn app:app --reload --port 8000
```

### Option C: Direct Python execution

```bash
python app.py
```

---

## API Reference

Interactive docs: http://127.0.0.1:8000/docs
ReDoc: http://127.0.0.1:8000/redoc

| Method | Path | Description |
|---|---|---|
| `GET` | `/healthz` | Health check |
| `GET` | `/workflows/{workflow_id}` | Inspect a workflow definition |
| `POST` | `/workflows/execute/{workflow_id}` | Execute a workflow |
| `POST` | `/workflows/resume/{session_id}` | Resume a paused human task |
| `GET` | `/sessions/{session_id}` | Inspect a session |
| `GET` | `/sessions` | List all sessions |

---

## Full Verification Walkthrough

> All commands assume the server is running at `http://localhost:8000`.

### Step 0 — Verify the server is healthy

```bash
curl -s http://localhost:8000/healthz | python3 -m json.tool
```

Expected output:
```json
{
    "status": "ok",
    "service": "adk-orchestration-engine"
}
```

---

### Step 1 — Inspect the seeded workflow definition

```bash
curl -s http://localhost:8000/workflows/wf-payment-processing-v1 | python3 -m json.tool
```

Expected output (truncated):
```json
{
    "workflow_id": "wf-payment-processing-v1",
    "name": "Payment Processing Workflow",
    "topology": {
        "nodes": [
            { "node_id": "validate_payment",  "type": "DETERMINISTIC_FUNCTION" },
            { "node_id": "fraud_detection",    "type": "AUTONOMOUS_AGENT" },
            { "node_id": "manual_approval",    "type": "HUMAN_IN_THE_LOOP" }
        ],
        "edges": [ ... ]
    }
}
```

---

### Step 2 — Execute the workflow (triggers all three node types)

```bash
curl -s -X POST http://localhost:8000/workflows/execute/wf-payment-processing-v1 \
  -H "Content-Type: application/json" \
  -d '{
    "payload": {
      "amount": 9500.00,
      "account_id": "ACC-US-78234",
      "currency": "USD",
      "merchant": "INTL-VENDOR-XYZ"
    }
  }' | python3 -m json.tool
```

**Expected response (HTTP 202 — paused at HUMAN_IN_THE_LOOP):**
```json
{
    "status": "WAITING_HUMAN",
    "workflow_id": "wf-payment-processing-v1",
    "session_id": "<uuid-session-id>",
    "paused_at_node": "manual_approval",
    "human_prompt": "This step requires human review. Present the fraud detection results...",
    "resume_url": "/workflows/resume/<uuid-session-id>",
    "resume_instructions": "POST /workflows/resume/<uuid-session-id> with body: {\"decision\": \"APPROVE\"}"
}
```

> **Copy the `session_id` from this response** — you'll need it in Step 4.

---

### Step 3 — Observe the paused session state

Replace `<SESSION_ID>` with the value from Step 2.

```bash
SESSION_ID="<paste-your-session-id-here>"

curl -s http://localhost:8000/sessions/$SESSION_ID | python3 -m json.tool
```

Expected output:
```json
{
    "session_id": "<SESSION_ID>",
    "workflow_id": "wf-payment-processing-v1",
    "status": "PAUSED",
    "current_node_id": "manual_approval",
    "context_snapshot": {
        "amount": 9500.0,
        "account_id": "ACC-US-78234",
        "validate_payment": { "status": "VALID", ... },
        "fraud_detection": {
            "risk_score": 0.72,
            "risk_level": "HIGH",
            "flags": ["Transaction amount exceeds typical threshold..."],
            "recommendation": "MANUAL_REVIEW"
        }
    }
}
```

---

### Step 4 — Resume with human APPROVE decision

```bash
curl -s -X POST http://localhost:8000/workflows/resume/$SESSION_ID \
  -H "Content-Type: application/json" \
  -d '{
    "decision": "APPROVE",
    "notes": "Verified with merchant. Transaction is legitimate. Account history reviewed."
  }' | python3 -m json.tool
```

**Expected response (HTTP 200 — COMPLETED):**
```json
{
  "status": "COMPLETED",
  "session_id": "<SESSION_ID>",
  "human_decision": "APPROVE",
  "result": {
    "amount": 9500.0,
    "account_id": "ACC-US-78234",
    "validate_payment": {
      "status": "VALID",
      "amount": 9500.0,
      "account_id": "ACC-US-78234"
    },
    "fraud_detection": {
      "risk_score": 0.72,
      "risk_level": "HIGH",
      "flags": [
        "Transaction amount exceeds typical threshold for account age"
      ],
      "recommendation": "MANUAL_REVIEW",
      "analyzed_amount": 9500.0
    },
    "human_response": {
      "decision": "APPROVE",
      "notes": "Verified with merchant. Transaction is legitimate. Account history reviewed."
    },
    "human_decision": "APPROVE"
  }
}
```

---

### Step 5 — Alternative: REJECT path

Repeat Step 2 to get a new session, then:

```bash
NEW_SESSION_ID="<new-session-id>"

curl -s -X POST http://localhost:8000/workflows/resume/$NEW_SESSION_ID \
  -H "Content-Type: application/json" \
  -d '{
    "decision": "REJECT",
    "notes": "Multiple fraud flags confirmed. Escalating to fraud team."
  }' | python3 -m json.tool
```

---

### Step 6 — Test the INVALID payment path (triggers early exit)

```bash
curl -s -X POST http://localhost:8000/workflows/execute/wf-payment-processing-v1 \
  -H "Content-Type: application/json" \
  -d '{
    "payload": {
      "amount": -500,
      "account_id": ""
    }
  }' | python3 -m json.tool
```

**Expected response (HTTP 200 — COMPLETED immediately, no agent/human steps):**
```json
{
  "status": "COMPLETED",
  "workflow_id": "wf-payment-processing-v1",
  "result": {
    "amount": -500,
    "account_id": "",
    "validate_payment": {
      "status": "INVALID",
      "errors": [
        "Missing account_id",
        "Amount must be positive"
      ]
    }
  }
}
```

---

### Step 7 — List all sessions

```bash
curl -s "http://localhost:8000/sessions?status_filter=PAUSED" | python3 -m json.tool
```

---

## JSON Schema Contract

All workflow definitions stored in SQLite MUST conform to this schema:

```json
{
  "workflow_id": "string",
  "name": "string",
  "topology": {
    "nodes": [
      {
        "node_id": "string",
        "type": "DETERMINISTIC_FUNCTION | AUTONOMOUS_AGENT | HUMAN_IN_THE_LOOP",
        "config": {
          "target_function": "string (required for DETERMINISTIC_FUNCTION)",
          "agent_instruction": "string (optional, for AUTONOMOUS_AGENT / HUMAN_IN_THE_LOOP)"
        }
      }
    ],
    "edges": [
      { 
        "from": "string (use 'START' for entry, 'END' for terminal)", 
        "to": "string", 
        "condition": "string (optional — matches node output status/recommendation)"
      }
    ]
  }
}
```

### Adding Custom Functions

Register new deterministic functions in `engine/factory.py`:

```python
def my_custom_fn(context: dict) -> dict:
    """My custom deterministic step."""
    return {"status": "SUCCESS", "result": "done"}

FUNCTION_REGISTRY["my_custom_fn"] = my_custom_fn
```

Then reference it in a workflow definition:
```json
{
  "node_id": "my_step",
  "type": "DETERMINISTIC_FUNCTION",
  "config": { "target_function": "my_custom_fn" }
}
```

---

## Environment Variables

| Variable | Default | Description |
|---|---|---|
| `GOOGLE_API_KEY` | *(none)* | Gemini API key. If absent, mock agents are used automatically. |
| `GEMINI_MODEL` | `gemini-2.0-flash` | Gemini model to use for real LlmAgent. |
| `MOCK_AGENTS` | `false` | Force mock mode even when API key is present. |
| `PORT` | `8000` | Server port (when using `python app.py`). |

---

## Running Tests

```bash
# Install dev dependencies
pip install pytest pytest-asyncio httpx

# Run tests (from python-adk-engine/ directory)
pytest -v
```

---

## Troubleshooting

**`ModuleNotFoundError: No module named 'google.adk'`**
```bash
pip install google-adk
```

**`RuntimeError: Database not initialized`**
The FastAPI lifespan hook hasn't run. Make sure you start with `uvicorn app:app` (not a raw Python script).

**`Session not found`**
The in-memory SQLite database is reset on every server restart. Sessions do not survive process restarts by design (POC). For production, use a persistent SQLite file or PostgreSQL.

**Gemini API errors**
Set `MOCK_AGENTS=true` to bypass real AI calls:
```bash
export MOCK_AGENTS=true
uvicorn app:app --reload
```
