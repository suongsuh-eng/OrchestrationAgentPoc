"""
engine/factory.py

WorkflowFactory — compiles a WorkflowDefinition into a native Google ADK 2.0
execution graph (google.adk.workflow.Workflow).

Each JSON node type maps to an ADK node:
  - DETERMINISTIC_FUNCTION -> wrapped FunctionNode (@node)
  - AUTONOMOUS_AGENT       -> dynamic runner node that invokes LlmAgent or Mock
  - HUMAN_IN_THE_LOOP      -> function node yielding RequestInput (HITL pause)
"""

from __future__ import annotations

import json
import logging
from typing import Any, Callable, Dict, List, Optional

from google.adk.workflow import Workflow, Edge, START, node as google_node
from google.adk.events import RequestInput

from engine.schema import Node, NodeType, Topology, WorkflowDefinition
from engine.agents.mock_agent import get_fraud_detection_agent, MockFraudDetectionAgent

log = logging.getLogger(__name__)


# ---------------------------------------------------------------------------
# Helper: Parse incoming node input
# ---------------------------------------------------------------------------

def parse_input(node_input: Any) -> dict:
    """
    Standardize the input parameter passed to a node.
    - If it is already a dictionary, return it.
    - If it is a google.genai Content object, unpack its text parts and parse JSON.
    - If it is a JSON string, parse it.
    """
    if isinstance(node_input, dict):
        return node_input
    if hasattr(node_input, "parts") and node_input.parts:
        text = node_input.parts[0].text
        try:
            return json.loads(text)
        except Exception:
            return {"text": text}
    if isinstance(node_input, str):
        try:
            return json.loads(node_input)
        except Exception:
            return {"text": node_input}
    return {}


# ---------------------------------------------------------------------------
# Deterministic function registry
# ---------------------------------------------------------------------------

def validate_payment_fn(context: dict) -> dict:
    """
    DETERMINISTIC_FUNCTION: Validate incoming payment request.
    """
    amount = context.get("amount", 0)
    account_id = context.get("account_id", "")
    HARD_LIMIT = 1_000_000

    errors = []
    if not account_id:
        errors.append("Missing account_id")
    if amount <= 0:
        errors.append("Amount must be positive")
    if amount > HARD_LIMIT:
        errors.append(f"Amount ${amount:,.2f} exceeds hard limit ${HARD_LIMIT:,.2f}")

    if errors:
        log.info("[validate_payment_fn] INVALID: %s", errors)
        return {"status": "INVALID", "errors": errors}

    log.info("[validate_payment_fn] VALID: amount=%.2f, account=%s", amount, account_id)
    return {"status": "VALID", "amount": amount, "account_id": account_id}


FUNCTION_REGISTRY: dict[str, Callable[[dict], dict]] = {
    "validate_payment_fn": validate_payment_fn,
}


# ---------------------------------------------------------------------------
# WorkflowFactory
# ---------------------------------------------------------------------------

class WorkflowFactory:
    """
    Compiles a WorkflowDefinition into a native Google ADK Workflow graph.
    """

    def __init__(self, workflow_def: WorkflowDefinition) -> None:
        self.workflow_def = workflow_def
        self.topology: Topology = workflow_def.topology

    def compile(self) -> Workflow:
        """
        Compile the workflow definition into a native Workflow graph.
        """
        log.info("[Factory] Compiling workflow='%s'", self.workflow_def.name)

        # 1. Compile all node instances
        node_instances = {}
        for node in self.topology.nodes:
            node_instances[node.node_id] = self._compile_node(node)

        # 2. Build edges
        compiled_edges = []
        for edge in self.topology.edges:
            # Transitions to virtual terminal node "END" are handled implicitly by ADK
            if edge.to == "END":
                continue

            # Resolve from_node
            if edge.from_ == "START":
                from_node = START
            else:
                from_node = node_instances.get(edge.from_)

            # Resolve to_node
            to_node = node_instances.get(edge.to)

            if not from_node or not to_node:
                log.warning("[Factory] Edge from '%s' to '%s' ignored (node not found)", edge.from_, edge.to)
                continue

            compiled_edges.append(
                Edge(from_node=from_node, to_node=to_node, route=edge.condition)
            )

        # 3. Instantiate and return the ADK Workflow
        import re
        clean_name = re.sub(r"[^a-zA-Z0-9_]", "_", self.workflow_def.workflow_id)
        if not clean_name[0].isalpha() and clean_name[0] != "_":
            clean_name = "_" + clean_name

        workflow = Workflow(
            name=clean_name,
            edges=compiled_edges
        )
        return workflow

    def _compile_node(self, node: Node) -> Any:
        """Dispatch compilation based on node type."""
        compilers = {
            NodeType.DETERMINISTIC_FUNCTION: self._compile_deterministic,
            NodeType.AUTONOMOUS_AGENT:       self._compile_autonomous,
            NodeType.HUMAN_IN_THE_LOOP:      self._compile_human_task,
        }
        compiler = compilers.get(node.type)
        if compiler is None:
            raise ValueError(f"Unknown node type: {node.type}")
        return compiler(node)

    # ------------------------------------------------------------------
    # Node Compilers
    # ------------------------------------------------------------------

    def _compile_deterministic(self, node: Node) -> Any:
        """Compile DETERMINISTIC_FUNCTION -> wrapping callable as a Node."""
        fn_name = node.config.target_function
        if not fn_name:
            raise ValueError(f"Deterministic node '{node.node_id}' missing target_function.")

        fn = FUNCTION_REGISTRY.get(fn_name)
        if fn is None:
            raise ValueError(f"Function '{fn_name}' not found in registry.")

        @google_node(name=node.node_id)
        def deterministic_wrapper(ctx, node_input):
            parsed = parse_input(node_input)
            output = fn(parsed)
            # Route based on status code (VALID/INVALID/SUCCESS)
            ctx.route = output.get("status", "SUCCESS")
            return output

        return deterministic_wrapper

    def _compile_autonomous(self, node: Node) -> Any:
        """Compile AUTONOMOUS_AGENT -> runs Mock Agent or real LlmAgent dynamically."""
        instruction = node.config.agent_instruction
        node_id = node.node_id

        @google_node(name=node_id)
        async def agent_wrapper(ctx, node_input):
            parsed = parse_input(node_input)
            agent = get_fraud_detection_agent(instruction)

            if isinstance(agent, MockFraudDetectionAgent):
                # Call mock directly
                output = await agent.run(parsed)
            else:
                # Run real LlmAgent dynamically under the parent Context
                prompt = f"Analyze transaction context: {json.dumps(parsed)}"
                output_str = await ctx.run_node(agent, prompt)
                
                try:
                    output = json.loads(output_str)
                except Exception:
                    output = {"raw_output": output_str}
                    upper = str(output_str).upper()
                    if "MANUAL_REVIEW" in upper:
                        output["recommendation"] = "MANUAL_REVIEW"
                    elif "AUTO_APPROVE" in upper:
                        output["recommendation"] = "AUTO_APPROVE"
                    elif "REJECT" in upper:
                        output["recommendation"] = "REJECT"
                    else:
                        output["recommendation"] = "AUTO_APPROVE"

            ctx.route = output.get("recommendation", "AUTO_APPROVE")
            return output

        return agent_wrapper

    def _compile_human_task(self, node: Node) -> Any:
        """Compile HUMAN_IN_THE_LOOP -> yields RequestInput to trigger HITL interrupt."""
        instruction = node.config.agent_instruction or "Please review and approve."
        node_id = node.node_id

        @google_node(name=node_id)
        def human_wrapper(ctx, node_input):
            parsed = parse_input(node_input)
            return RequestInput(
                message=instruction,
                interrupt_id=node_id,
                payload=parsed,
                response_schema=None
            )

        return human_wrapper
