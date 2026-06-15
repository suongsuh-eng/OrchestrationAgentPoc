"""
database/models.py

DDL schema creation and seed data insertion for the in-memory SQLite store.

Tables:
  workflow_definitions  — Stores JSON workflow topology configurations.
  workflow_sessions     — Persists serialized ADK session state for
                          human-in-the-loop pause/resume.

Seed data:
  A single 3-node "Payment Processing" workflow with one node of each type:
    1. DETERMINISTIC_FUNCTION  — validate_payment
    2. AUTONOMOUS_AGENT        — fraud_detection_agent
    3. HUMAN_IN_THE_LOOP       — manual_approval
"""

import json
import logging
import sqlite3
from datetime import datetime, timezone

log = logging.getLogger(__name__)

# ---------------------------------------------------------------------------
# DDL
# ---------------------------------------------------------------------------

CREATE_WORKFLOW_DEFINITIONS = """
CREATE TABLE IF NOT EXISTS workflow_definitions (
    workflow_id   TEXT PRIMARY KEY,
    name          TEXT NOT NULL,
    topology      TEXT NOT NULL,           -- JSON text blob
    created_at    TEXT NOT NULL DEFAULT (datetime('now'))
);
"""

CREATE_WORKFLOW_SESSIONS = """
CREATE TABLE IF NOT EXISTS workflow_sessions (
    session_id        TEXT PRIMARY KEY,
    workflow_id       TEXT NOT NULL,
    status            TEXT NOT NULL DEFAULT 'RUNNING',   -- RUNNING | PAUSED | COMPLETED | FAILED
    current_node_id   TEXT,                              -- Node that triggered the pause
    context_snapshot  TEXT,                              -- JSON: serialized state dict
    human_prompt      TEXT,                              -- Question/prompt shown to human reviewer
    human_response    TEXT,                              -- Set when /resume is called
    created_at        TEXT NOT NULL DEFAULT (datetime('now')),
    updated_at        TEXT NOT NULL DEFAULT (datetime('now')),
    FOREIGN KEY (workflow_id) REFERENCES workflow_definitions(workflow_id)
);
"""

# ---------------------------------------------------------------------------
# Seed workflow: Payment Processing (Level-2 Hybrid)
# Matches the JSON Schema Contract exactly.
# ---------------------------------------------------------------------------

SEED_WORKFLOW_ID = "wf-payment-processing-v1"

SEED_TOPOLOGY = {
    "workflow_id": SEED_WORKFLOW_ID,
    "name": "Payment Processing Workflow",
    "topology": {
        "nodes": [
            {
                "node_id": "validate_payment",
                "type": "DETERMINISTIC_FUNCTION",
                "config": {
                    "target_function": "validate_payment_fn"
                }
            },
            {
                "node_id": "fraud_detection",
                "type": "AUTONOMOUS_AGENT",
                "config": {
                    "agent_instruction": (
                        "You are a financial fraud detection specialist. "
                        "Analyze the provided payment details from session context. "
                        "Return a JSON object with fields: "
                        "'risk_score' (float 0.0-1.0), "
                        "'risk_level' ('LOW' | 'MEDIUM' | 'HIGH'), "
                        "'flags' (list of string reasons), "
                        "'recommendation' ('AUTO_APPROVE' | 'MANUAL_REVIEW' | 'REJECT'). "
                        "Base your analysis on the transaction amount, account age, and velocity."
                    )
                }
            },
            {
                "node_id": "manual_approval",
                "type": "HUMAN_IN_THE_LOOP",
                "config": {
                    "agent_instruction": (
                        "This step requires human review. "
                        "Present the fraud detection results to a compliance officer "
                        "and wait for an APPROVE or REJECT decision."
                    )
                }
            }
        ],
        "edges": [
            {
                "from": "START",
                "to": "validate_payment"
            },
            {
                "from": "validate_payment",
                "to": "fraud_detection",
                "condition": "VALID"
            },
            {
                "from": "validate_payment",
                "to": "END",
                "condition": "INVALID"
            },
            {
                "from": "fraud_detection",
                "to": "manual_approval",
                "condition": "MANUAL_REVIEW"
            },
            {
                "from": "fraud_detection",
                "to": "END",
                "condition": "AUTO_APPROVE"
            },
            {
                "from": "fraud_detection",
                "to": "END",
                "condition": "REJECT"
            },
            {
                "from": "manual_approval",
                "to": "END"
            }
        ]
    }
}


# ---------------------------------------------------------------------------
# Public API
# ---------------------------------------------------------------------------

def run_migrations(conn: sqlite3.Connection) -> None:
    """
    Create all tables. Safe to call on an already-migrated database
    (CREATE IF NOT EXISTS).
    """
    cursor = conn.cursor()
    cursor.execute(CREATE_WORKFLOW_DEFINITIONS)
    cursor.execute(CREATE_WORKFLOW_SESSIONS)
    conn.commit()
    log.info("[DB] Migrations applied: workflow_definitions, workflow_sessions")


def seed_data(conn: sqlite3.Connection) -> None:
    """
    Insert the seed workflow definition.
    Uses INSERT OR IGNORE so re-running on an existing DB is safe.
    """
    cursor = conn.cursor()
    cursor.execute(
        """
        INSERT OR IGNORE INTO workflow_definitions (workflow_id, name, topology, created_at)
        VALUES (?, ?, ?, ?)
        """,
        (
            SEED_WORKFLOW_ID,
            SEED_TOPOLOGY["name"],
            json.dumps(SEED_TOPOLOGY),
            datetime.now(timezone.utc).isoformat(),
        ),
    )
    conn.commit()
    log.info(
        "[DB] Seed data inserted: workflow_id=%s, name='%s'",
        SEED_WORKFLOW_ID,
        SEED_TOPOLOGY["name"],
    )


def bootstrap(conn: sqlite3.Connection) -> None:
    """
    Convenience method: run migrations then seed.
    Called from the FastAPI lifespan startup hook.
    """
    run_migrations(conn)
    seed_data(conn)
    log.info("[DB] Bootstrap complete. In-memory SQLite is ready.")
