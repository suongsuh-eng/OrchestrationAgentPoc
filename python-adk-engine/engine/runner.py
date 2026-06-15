"""
engine/runner.py

WorkflowRunner — native Google ADK 2.0 graph workflow execution engine.

Handles execute (from scratch) and resume (human-in-the-loop completion)
by compiling definitions to google.adk.workflow.Workflow and running them
natively using google.adk.runners.Runner.

Maintains SQLite tracking records in workflow_sessions table for auditing
and state queries.
"""

from __future__ import annotations

import json
import logging
import uuid
from datetime import datetime, timezone
from typing import Any, Dict, Optional

from google.adk.runners import Runner
from google.adk.sessions import InMemorySessionService
from google.genai import types

from engine.factory import WorkflowFactory
from engine.schema import WorkflowDefinition

log = logging.getLogger(__name__)


# ---------------------------------------------------------------------------
# Singleton session service — persists ADK event streams for resume
# ---------------------------------------------------------------------------

SESSION_SERVICE = InMemorySessionService()


# ---------------------------------------------------------------------------
# Custom exceptions
# ---------------------------------------------------------------------------

class HumanInterruptException(Exception):
    """Raised when a HUMAN_IN_THE_LOOP node suspends execution."""
    def __init__(self, session_id: str, node_id: str, context: dict):
        super().__init__(f"Workflow paused at node '{node_id}'. Session: {session_id}")
        self.session_id = session_id
        self.node_id    = node_id
        self.context    = context


class WorkflowNotFoundException(Exception):
    """Raised when a session or workflow definition is not found in SQLite."""


# ---------------------------------------------------------------------------
# WorkflowRunner
# ---------------------------------------------------------------------------

class WorkflowRunner:
    """
    Executes a Workflow using the native Google ADK 2.0 Runner.
    """

    def __init__(self, db) -> None:
        self.db = db

    # ======================================================================
    # Public: execute a workflow from scratch
    # ======================================================================

    async def execute(
        self,
        workflow_def: WorkflowDefinition,
        input_payload: Dict[str, Any],
    ) -> Dict[str, Any]:
        """
        Execute a workflow from the beginning.
        """
        session_id = str(uuid.uuid4())
        log.info(
            "[Runner] Starting execution: workflow='%s', session_id=%s",
            workflow_def.name,
            session_id,
        )

        # 1. Create SQLite state session record
        self._create_session(session_id, workflow_def.workflow_id, input_payload)

        # 2. Compile native ADK Workflow graph
        factory = WorkflowFactory(workflow_def)
        workflow = factory.compile()

        # 3. Create native ADK session
        session = await SESSION_SERVICE.create_session(
            app_name="adk-engine",
            user_id="system",
            session_id=session_id
        )

        # 4. Instantiate the ADK Runner
        runner = Runner(
            node=workflow,
            app_name="adk-engine",
            session_service=SESSION_SERVICE
        )

        # 5. Build trigger message containing input_payload as JSON string
        msg = types.Content(
            role="user",
            parts=[types.Part(text=json.dumps(input_payload))]
        )

        # 6. Execute loop en-route
        interrupted = False
        paused_node_id = None

        try:
            async for event in runner.run_async(
                user_id="system",
                session_id=session.id,
                new_message=msg
            ):
                # Check for RequestInput interrupt signal
                if event.content and event.content.parts:
                    for part in event.content.parts:
                        if part.function_call and part.function_call.name == "adk_request_input":
                            interrupted = True
                            paused_node_id = (part.function_call.args or {}).get("interruptId") or part.function_call.id
                            log.info("[Runner] Encountered HITL RequestInput: id=%s", paused_node_id)
        except Exception as e:
            log.error("[Runner] ADK execution error: %s", e, exc_info=True)
            self._update_session_status(session_id, "FAILED", {"error": str(e)})
            raise e

        # 7. Collect output context dictionary from session events
        context = await self._reconstruct_context(session_id, input_payload, workflow_def.workflow_id)

        if interrupted:
            if not paused_node_id:
                raise ValueError("Workflow was interrupted but no paused node ID was found.")
            self._pause_session(session_id, paused_node_id, context)
            raise HumanInterruptException(
                session_id=session_id,
                node_id=paused_node_id,
                context=context
            )

        self._mark_completed(session_id, context)
        return context

    # ======================================================================
    # Public: resume a paused workflow
    # ======================================================================

    async def resume(
        self,
        session_id: str,
        human_response: Dict[str, Any],
    ) -> Dict[str, Any]:
        """
        Resume a paused workflow.
        """
        log.info("[Runner] Resuming session_id=%s with response=%s", session_id, human_response)

        # 1. Load session from SQLite
        session_row = self._load_session(session_id)
        if not session_row:
            raise WorkflowNotFoundException(f"Session not found: {session_id}")

        if session_row["status"] != "PAUSED":
            raise ValueError(
                f"Session {session_id} is not PAUSED (status={session_row['status']}). "
                "Cannot resume."
            )

        paused_node_id = session_row["current_node_id"]
        workflow_id    = session_row["workflow_id"]

        # 2. Re-load workflow definition
        wf_row = self._load_workflow(workflow_id)
        if not wf_row:
            raise WorkflowNotFoundException(f"Workflow not found: {workflow_id}")

        workflow_def = WorkflowDefinition.from_json(wf_row["topology"])

        # 3. Re-compile native ADK Workflow graph
        factory = WorkflowFactory(workflow_def)
        workflow = factory.compile()

        # 4. Instantiate Runner
        runner = Runner(
            node=workflow,
            app_name="adk-engine",
            session_service=SESSION_SERVICE
        )

        # 5. Build FunctionResponse message to feed back into the suspended node
        resume_msg = types.Content(
            role="user",
            parts=[
                types.Part(
                    function_response=types.FunctionResponse(
                        name=paused_node_id,
                        id=paused_node_id,
                        response=human_response
                    )
                )
            ]
        )

        # 6. Resume execution
        self._update_session_status(session_id, "RUNNING", json.loads(session_row["context_snapshot"]))

        interrupted = False
        new_paused_node_id = None

        try:
            async for event in runner.run_async(
                user_id="system",
                session_id=session_id,
                new_message=resume_msg
            ):
                # Check for subsequent RequestInput interrupt
                if event.content and event.content.parts:
                    for part in event.content.parts:
                        if part.function_call and part.function_call.name == "adk_request_input":
                            interrupted = True
                            new_paused_node_id = (part.function_call.args or {}).get("interruptId") or part.function_call.id
                            log.info("[Runner] Encountered subsequent HITL RequestInput: id=%s", new_paused_node_id)
        except Exception as e:
            log.error("[Runner] ADK resume execution error: %s", e, exc_info=True)
            self._update_session_status(session_id, "FAILED", {"error": str(e)})
            raise e

        # 7. Collect output context dictionary from session events
        # We start with the snapshot context dictionary stored in SQLite
        initial_context = json.loads(session_row["context_snapshot"])
        initial_context["human_response"] = human_response
        initial_context["human_decision"] = human_response.get("decision", "UNKNOWN")
        context = await self._reconstruct_context(session_id, initial_context, workflow_def.workflow_id)

        if interrupted:
            if not new_paused_node_id:
                raise ValueError("Workflow was interrupted but no paused node ID was found.")
            self._pause_session(session_id, new_paused_node_id, context)
            raise HumanInterruptException(
                session_id=session_id,
                node_id=new_paused_node_id,
                context=context
            )

        self._mark_completed(session_id, context)
        return context

    # ======================================================================
    # Private: Reconstruct Context dictionary from ADK Session Events
    # ======================================================================

    async def _reconstruct_context(
        self,
        session_id: str,
        initial_payload: dict,
        workflow_id: str
    ) -> dict:
        """
        Scan all completed node events in the ADK Session history
        and aggregate their outputs into the context dictionary.
        """
        context = dict(initial_payload)
        session = await SESSION_SERVICE.get_session(app_name="adk-engine", session_id=session_id, user_id="system")
        if not session:
            return context

        for event in session.events:
            if getattr(event, "output", None) is not None:
                if event.node_info and event.node_info.path:
                    # Extract the node name from path: e.g. "wf_id@1/node_name@1" -> "node_name"
                    node_name = event.node_info.path.split("/")[-1].split("@")[0]
                    # We avoid overwriting specific node outputs with the root Workflow's final output
                    if node_name != workflow_id:
                        context[node_name] = event.output

        return context

    # ======================================================================
    # Private: SQLite state management
    # ======================================================================

    def _create_session(
        self, session_id: str, workflow_id: str, context: dict
    ) -> None:
        now = datetime.now(timezone.utc).isoformat()
        self.db.execute(
            """
            INSERT INTO workflow_sessions
                (session_id, workflow_id, status, context_snapshot, created_at, updated_at)
            VALUES (?, ?, 'RUNNING', ?, ?, ?)
            """,
            (session_id, workflow_id, json.dumps(context), now, now),
        )
        self.db.commit()

    def _pause_session(
        self, session_id: str, node_id: str, context: dict
    ) -> None:
        """Mark the session as PAUSED and snapshot the current context."""
        self.db.execute(
            """
            UPDATE workflow_sessions
            SET status='PAUSED',
                current_node_id=?,
                context_snapshot=?,
                updated_at=?
            WHERE session_id=?
            """,
            (
                node_id,
                json.dumps(context),
                datetime.now(timezone.utc).isoformat(),
                session_id,
            ),
        )
        self.db.commit()
        log.info("[Runner] Session %s PAUSED at node '%s'", session_id, node_id)

    def _update_session_status(
        self, session_id: str, status: str, context: dict
    ) -> None:
        self.db.execute(
            """
            UPDATE workflow_sessions
            SET status=?, context_snapshot=?, updated_at=?
            WHERE session_id=?
            """,
            (
                status,
                json.dumps(context),
                datetime.now(timezone.utc).isoformat(),
                session_id,
            ),
        )
        self.db.commit()

    def _mark_completed(
        self, session_id: str, result: dict
    ) -> None:
        self.db.execute(
            """
            UPDATE workflow_sessions
            SET status='COMPLETED',
                context_snapshot=?,
                updated_at=?
            WHERE session_id=?
            """,
            (
                json.dumps(result),
                datetime.now(timezone.utc).isoformat(),
                session_id,
            ),
        )
        self.db.commit()
        log.info("[Runner] Session %s COMPLETED", session_id)

    def _load_session(self, session_id: str) -> Optional[dict]:
        row = self.db.execute(
            "SELECT * FROM workflow_sessions WHERE session_id=?",
            (session_id,)
        ).fetchone()
        return dict(row) if row else None

    def _load_workflow(self, workflow_id: str) -> Optional[dict]:
        row = self.db.execute(
            "SELECT * FROM workflow_definitions WHERE workflow_id=?",
            (workflow_id,)
        ).fetchone()
        return dict(row) if row else None
