"""
engine/schema.py

Pydantic models that enforce the JSON Schema Contract — the single source of
truth for all workflow topology definitions stored in the SQLite database.

Schema structure::

    WorkflowDefinition
    └── topology: Topology
        ├── nodes: List[Node]
        │   └── node_id, type (NodeType enum), config: NodeConfig
        └── edges: List[Edge]
            └── from_, to, condition (optional)
"""

from __future__ import annotations

from enum import Enum
from typing import List, Optional

from pydantic import BaseModel, Field


# ---------------------------------------------------------------------------
# Enums
# ---------------------------------------------------------------------------

class NodeType(str, Enum):
    """The three executable node types supported by the orchestration engine."""
    DETERMINISTIC_FUNCTION = "DETERMINISTIC_FUNCTION"
    AUTONOMOUS_AGENT       = "AUTONOMOUS_AGENT"
    HUMAN_IN_THE_LOOP      = "HUMAN_IN_THE_LOOP"


# ---------------------------------------------------------------------------
# Node config
# ---------------------------------------------------------------------------

class NodeConfig(BaseModel):
    """
    Polymorphic node configuration.

    - ``target_function``: Name of the Python function to call for
      DETERMINISTIC_FUNCTION nodes. The engine resolves this from a
      registered function registry.
    - ``agent_instruction``: System prompt / instruction string injected into
      the LlmAgent for AUTONOMOUS_AGENT and HUMAN_IN_THE_LOOP nodes.
    """
    target_function: Optional[str] = None
    agent_instruction: Optional[str] = None

    model_config = {"extra": "allow"}  # forward-compatible with future fields


# ---------------------------------------------------------------------------
# Node
# ---------------------------------------------------------------------------

class Node(BaseModel):
    """A single executable step in the workflow DAG."""
    node_id: str = Field(..., description="Unique identifier for this node within the workflow.")
    type: NodeType = Field(..., description="Execution strategy for this node.")
    config: NodeConfig = Field(default_factory=NodeConfig)


# ---------------------------------------------------------------------------
# Edge
# ---------------------------------------------------------------------------

class Edge(BaseModel):
    """
    A directed edge in the workflow DAG.

    Special node IDs:
      - ``START`` — virtual entry point (no associated execution)
      - ``END``   — virtual terminal node (execution stops here)
    """
    from_: str = Field(..., alias="from", description="Source node ID.")
    to:    str = Field(..., description="Destination node ID.")
    condition: Optional[str] = Field(
        None,
        description=(
            "Optional condition string that must match the source node's output "
            "for this edge to be traversed. If None, the edge is unconditional."
        )
    )

    model_config = {"populate_by_name": True}


# ---------------------------------------------------------------------------
# Topology
# ---------------------------------------------------------------------------

class Topology(BaseModel):
    """The full DAG definition: nodes + edges."""
    nodes: List[Node] = Field(..., min_length=1)
    edges: List[Edge] = Field(..., min_length=1)

    def get_node(self, node_id: str) -> Optional[Node]:
        """Lookup a node by its ID. Returns None if not found."""
        return next((n for n in self.nodes if n.node_id == node_id), None)

    def get_successors(self, node_id: str) -> List[Edge]:
        """Return all outbound edges from a given node."""
        return [e for e in self.edges if e.from_ == node_id]

    def entry_node_id(self) -> Optional[str]:
        """
        Return the node_id of the first real node after the virtual START node.
        """
        for edge in self.edges:
            if edge.from_ == "START":
                return edge.to
        return None


# ---------------------------------------------------------------------------
# Root: WorkflowDefinition
# ---------------------------------------------------------------------------

class WorkflowDefinition(BaseModel):
    """
    Root model for a complete workflow definition.
    Deserialised from the ``topology`` JSON column in ``workflow_definitions``.
    """
    workflow_id: str
    name: str
    topology: Topology

    @classmethod
    def from_json(cls, raw_json: str) -> "WorkflowDefinition":
        """Parse a raw JSON string (as stored in SQLite) into a WorkflowDefinition."""
        import json
        data = json.loads(raw_json)
        return cls.model_validate(data)
