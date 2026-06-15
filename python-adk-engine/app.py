"""
app.py

FastAPI application for the ADK 2.0 Workflow Orchestration Engine.

Lifecycle:
  On startup  →  initializes SQLite :memory: DB, runs DDL migrations, seeds data.
  On shutdown →  closes the SQLite connection.

Endpoints:
  POST /workflows/execute/{workflow_id}
    Fetches workflow definition from SQLite, compiles the ADK graph,
    and begins execution. Returns immediately with session_id.
    If a HUMAN_IN_THE_LOOP node is reached, returns HTTP 202 with
    session_id so the client can call /resume.

  POST /workflows/resume/{session_id}
    Accepts the human reviewer's decision, restores the serialized
    session context from SQLite, and continues execution.

  GET /workflows/{workflow_id}
    Returns the workflow definition stored in SQLite.

  GET /sessions/{session_id}
    Returns the current session state from SQLite.

  GET /healthz
    Health check endpoint.
"""

import asyncio
import json
import logging
import os
from contextlib import asynccontextmanager
from typing import Any, Dict, Optional

from fastapi import Depends, FastAPI, HTTPException, status
from fastapi.responses import JSONResponse
from pydantic import BaseModel

from database.connection import close_db, get_db, init_db
from database.models import bootstrap
from engine.runner import HumanInterruptException, WorkflowNotFoundException, WorkflowRunner
from engine.schema import WorkflowDefinition

import sqlite3

# ---------------------------------------------------------------------------
# Logging
# ---------------------------------------------------------------------------
logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s | %(levelname)-8s | %(name)s | %(message)s",
)
log = logging.getLogger(__name__)


# ---------------------------------------------------------------------------
# FastAPI Lifespan — DB init on startup, cleanup on shutdown
# ---------------------------------------------------------------------------

@asynccontextmanager
async def lifespan(app: FastAPI):
    """Application lifecycle manager."""
    # --- Startup ---
    log.info("[Lifespan] Initializing in-memory SQLite database...")
    conn = init_db()
    bootstrap(conn)
    log.info("[Lifespan] Database ready. Seeded workflow: wf-payment-processing-v1")
    log.info("[Lifespan] ADK Orchestration Engine started. 🚀")

    yield  # App runs here

    # --- Shutdown ---
    log.info("[Lifespan] Shutting down. Closing SQLite connection...")
    close_db()


# ---------------------------------------------------------------------------
# FastAPI app
# ---------------------------------------------------------------------------

app = FastAPI(
    title="ADK 2.0 Workflow Orchestration Engine",
    description=(
        "Definition-driven workflow engine that compiles JSON topologies into "
        "Google ADK 2.0 execution graphs. Supports DETERMINISTIC_FUNCTION, "
        "AUTONOMOUS_AGENT, and HUMAN_IN_THE_LOOP node types."
    ),
    version="1.0.0",
    lifespan=lifespan,
    docs_url="/docs",
    redoc_url="/redoc",
)


# ---------------------------------------------------------------------------
# Request / Response models
# ---------------------------------------------------------------------------

class ExecuteRequest(BaseModel):
    """Request body for POST /workflows/execute/{workflow_id}."""
    payload: Dict[str, Any] = {}

    model_config = {
        "json_schema_extra": {
            "example": {
                "payload": {
                    "amount": 9500.00,
                    "account_id": "ACC-US-78234",
                    "currency": "USD",
                    "merchant": "INTL-VENDOR-XYZ"
                }
            }
        }
    }


class ResumeRequest(BaseModel):
    """Request body for POST /workflows/resume/{session_id}."""
    decision: str
    notes: Optional[str] = None

    model_config = {
        "json_schema_extra": {
            "example": {
                "decision": "APPROVE",
                "notes": "Transaction verified with merchant. Legitimate purchase."
            }
        }
    }


# ---------------------------------------------------------------------------
# Endpoints
# ---------------------------------------------------------------------------

@app.get("/healthz", tags=["System"])
def health_check():
    """Health check. Returns 200 OK when the service is running."""
    return {"status": "ok", "service": "adk-orchestration-engine"}


@app.get("/workflows/{workflow_id}", tags=["Workflows"])
def get_workflow(
    workflow_id: str,
    db: sqlite3.Connection = Depends(get_db),
):
    """
    Retrieve a workflow definition by ID.

    Returns the raw JSON topology stored in SQLite.
    """
    row = db.execute(
        "SELECT * FROM workflow_definitions WHERE workflow_id = ?",
        (workflow_id,)
    ).fetchone()

    if not row:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail=f"Workflow '{workflow_id}' not found.",
        )

    return {
        "workflow_id": row["workflow_id"],
        "name": row["name"],
        "topology": json.loads(row["topology"]),
        "created_at": row["created_at"],
    }


@app.post("/workflows/execute/{workflow_id}", tags=["Execution"])
async def execute_workflow(
    workflow_id: str,
    request: ExecuteRequest,
    db: sqlite3.Connection = Depends(get_db),
):
    """
    Execute a workflow by ID.

    Fetches the JSON topology from SQLite, compiles the ADK agent graph,
    and begins execution with the provided payload.

    Responses:
    - **200 OK**: Workflow completed synchronously.
    - **202 Accepted**: Workflow paused at a HUMAN_IN_THE_LOOP node.
      Use `session_id` to call `/workflows/resume/{session_id}`.
    - **404 Not Found**: Workflow ID not found.
    - **422 Unprocessable Entity**: Invalid topology JSON.
    - **500 Internal Server Error**: Engine execution error.
    """
    log.info("[API] Execute request: workflow_id=%s, payload=%s", workflow_id, request.payload)

    # Load workflow definition from SQLite
    row = db.execute(
        "SELECT * FROM workflow_definitions WHERE workflow_id = ?",
        (workflow_id,)
    ).fetchone()

    if not row:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail=f"Workflow '{workflow_id}' not found. "
                   f"Try 'wf-payment-processing-v1' (seeded on startup).",
        )

    # Parse the JSON topology into our schema
    try:
        workflow_def = WorkflowDefinition.from_json(row["topology"])
    except Exception as e:
        log.error("[API] Failed to parse workflow topology: %s", e)
        raise HTTPException(
            status_code=status.HTTP_422_UNPROCESSABLE_ENTITY,
            detail=f"Invalid workflow topology JSON: {e}",
        )

    # Execute the workflow
    runner = WorkflowRunner(db=db)
    try:
        result = await runner.execute(
            workflow_def=workflow_def,
            input_payload=request.payload,
        )
        log.info("[API] Workflow completed: %s", result)
        return JSONResponse(
            status_code=status.HTTP_200_OK,
            content={
                "status": "COMPLETED",
                "workflow_id": workflow_id,
                "result": result,
            },
        )

    except HumanInterruptException as e:
        # Workflow paused at HUMAN_IN_THE_LOOP node
        log.info(
            "[API] Workflow paused at HUMAN_IN_THE_LOOP. session_id=%s, node=%s",
            e.session_id,
            e.node_id,
        )
        # Load the human prompt from the paused node config
        node = workflow_def.topology.get_node(e.node_id)
        human_prompt = (
            node.config.agent_instruction
            if node and node.config.agent_instruction
            else "Please review and provide your decision: APPROVE or REJECT."
        )

        return JSONResponse(
            status_code=status.HTTP_202_ACCEPTED,
            content={
                "status": "WAITING_HUMAN",
                "workflow_id": workflow_id,
                "session_id": e.session_id,
                "paused_at_node": e.node_id,
                "human_prompt": human_prompt,
                "resume_url": f"/workflows/resume/{e.session_id}",
                "resume_instructions": (
                    f'POST /workflows/resume/{e.session_id} '
                    f'with body: {{"decision": "APPROVE", "notes": "your notes"}}'
                ),
            },
        )

    except Exception as e:
        log.error("[API] Workflow execution failed: %s", e, exc_info=True)
        raise HTTPException(
            status_code=status.HTTP_500_INTERNAL_SERVER_ERROR,
            detail=f"Workflow execution failed: {str(e)}",
        )


@app.post("/workflows/resume/{session_id}", tags=["Execution"])
async def resume_workflow(
    session_id: str,
    request: ResumeRequest,
    db: sqlite3.Connection = Depends(get_db),
):
    """
    Resume a paused HUMAN_IN_THE_LOOP workflow.

    Loads the serialized session context from SQLite, injects the human
    reviewer's decision, and continues execution from the next node.

    Responses:
    - **200 OK**: Workflow resumed and completed.
    - **202 Accepted**: Resumed but paused again at another HUMAN_IN_THE_LOOP node.
    - **400 Bad Request**: Session is not in PAUSED state.
    - **404 Not Found**: Session ID not found.
    - **500 Internal Server Error**: Resumption error.
    """
    log.info(
        "[API] Resume request: session_id=%s, decision=%s",
        session_id,
        request.decision,
    )

    runner = WorkflowRunner(db=db)
    try:
        result = await runner.resume(
            session_id=session_id,
            human_response={
                "decision": request.decision.upper(),
                "notes": request.notes or "",
            },
        )
        log.info("[API] Workflow resumed and completed: session_id=%s", session_id)
        return JSONResponse(
            status_code=status.HTTP_200_OK,
            content={
                "status": "COMPLETED",
                "session_id": session_id,
                "human_decision": request.decision.upper(),
                "result": result,
            },
        )

    except HumanInterruptException as e:
        # Paused again at a subsequent HUMAN_IN_THE_LOOP node
        return JSONResponse(
            status_code=status.HTTP_202_ACCEPTED,
            content={
                "status": "WAITING_HUMAN",
                "session_id": e.session_id,
                "paused_at_node": e.node_id,
                "resume_url": f"/workflows/resume/{e.session_id}",
            },
        )

    except WorkflowNotFoundException as e:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail=str(e),
        )

    except ValueError as e:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail=str(e),
        )

    except Exception as e:
        log.error("[API] Resume failed: %s", e, exc_info=True)
        raise HTTPException(
            status_code=status.HTTP_500_INTERNAL_SERVER_ERROR,
            detail=f"Resume failed: {str(e)}",
        )


@app.get("/sessions/{session_id}", tags=["Sessions"])
def get_session(
    session_id: str,
    db: sqlite3.Connection = Depends(get_db),
):
    """
    Retrieve the current state of a workflow session.

    Returns the session status, current node, and full context snapshot.
    """
    row = db.execute(
        "SELECT * FROM workflow_sessions WHERE session_id = ?",
        (session_id,)
    ).fetchone()

    if not row:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail=f"Session '{session_id}' not found.",
        )

    context_snapshot = None
    if row["context_snapshot"]:
        try:
            context_snapshot = json.loads(row["context_snapshot"])
        except json.JSONDecodeError:
            context_snapshot = row["context_snapshot"]

    return {
        "session_id": row["session_id"],
        "workflow_id": row["workflow_id"],
        "status": row["status"],
        "current_node_id": row["current_node_id"],
        "human_prompt": row["human_prompt"],
        "human_response": row["human_response"],
        "context_snapshot": context_snapshot,
        "created_at": row["created_at"],
        "updated_at": row["updated_at"],
    }


@app.get("/sessions", tags=["Sessions"])
def list_sessions(
    workflow_id: Optional[str] = None,
    status_filter: Optional[str] = None,
    db: sqlite3.Connection = Depends(get_db),
):
    """
    List all workflow sessions.

    Optional query params:
    - `workflow_id`: filter by workflow
    - `status_filter`: filter by status (RUNNING, PAUSED, COMPLETED, FAILED)
    """
    query = "SELECT session_id, workflow_id, status, current_node_id, created_at, updated_at FROM workflow_sessions"
    params = []
    conditions = []

    if workflow_id:
        conditions.append("workflow_id = ?")
        params.append(workflow_id)
    if status_filter:
        conditions.append("status = ?")
        params.append(status_filter.upper())

    if conditions:
        query += " WHERE " + " AND ".join(conditions)
    query += " ORDER BY created_at DESC"

    rows = db.execute(query, params).fetchall()
    return {
        "count": len(rows),
        "sessions": [
            {
                "session_id": r["session_id"],
                "workflow_id": r["workflow_id"],
                "status": r["status"],
                "current_node_id": r["current_node_id"],
                "created_at": r["created_at"],
                "updated_at": r["updated_at"],
            }
            for r in rows
        ],
    }


# ---------------------------------------------------------------------------
# Entry point for direct python execution
# ---------------------------------------------------------------------------

if __name__ == "__main__":
    import uvicorn
    uvicorn.run(
        "app:app",
        host="0.0.0.0",
        port=int(os.getenv("PORT", "8000")),
        reload=bool(os.getenv("RELOAD", "true")),
        log_level="info",
    )
