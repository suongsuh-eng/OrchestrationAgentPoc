"""
engine/agents/mock_agent.py

Mock autonomous agent for the AUTONOMOUS_AGENT node type.

In production this would be a full LlmAgent backed by Gemini. For the POC,
it provides a deterministic stub that simulates fraud-detection analysis
without requiring a live GOOGLE_API_KEY, enabling zero-config local testing.

The ``get_fraud_detection_agent()`` factory returns either:
  - A real LlmAgent (when GOOGLE_API_KEY is set), or
  - A MockFraudDetectionAgent (when API key is absent / mock mode enabled).
"""

import json
import logging
import os
from typing import Any, AsyncIterator

log = logging.getLogger(__name__)


# ---------------------------------------------------------------------------
# Deterministic mock output
# ---------------------------------------------------------------------------

MOCK_FRAUD_ANALYSIS = {
    "risk_score": 0.72,
    "risk_level": "HIGH",
    "flags": [
        "Transaction amount exceeds typical threshold for account age",
        "Velocity anomaly: 3 transactions in the last 10 minutes",
        "Recipient account flagged in previous fraud reports",
    ],
    "recommendation": "MANUAL_REVIEW",
}


# ---------------------------------------------------------------------------
# Mock agent class (no ADK / Gemini dependency)
# ---------------------------------------------------------------------------

class MockFraudDetectionAgent:
    """
    Deterministic stub that mimics the interface of an ADK LlmAgent runner.

    Returns a fixed HIGH-RISK result that forces the workflow into the
    HUMAN_IN_THE_LOOP branch — ideal for demonstrating the full flow.
    """

    name = "fraud_detection_agent"

    async def run(self, context: dict[str, Any]) -> dict[str, Any]:
        """
        Simulate fraud analysis.

        Args:
            context: The current workflow session state dict.

        Returns:
            A fraud analysis result dict.
        """
        amount = context.get("amount", 0)
        log.info(
            "[MockFraudAgent] Analyzing transaction: amount=%.2f", amount
        )

        # Simulate latency for realism
        import asyncio
        await asyncio.sleep(0.1)

        result = dict(MOCK_FRAUD_ANALYSIS)
        result["analyzed_amount"] = amount
        log.info(
            "[MockFraudAgent] Analysis complete: risk=%s, recommendation=%s",
            result["risk_level"],
            result["recommendation"],
        )
        return result


# ---------------------------------------------------------------------------
# Real ADK agent (requires GOOGLE_API_KEY)
# ---------------------------------------------------------------------------

def _build_real_fraud_agent(instruction: str):
    """
    Build a live LlmAgent backed by Gemini.
    Only called when GOOGLE_API_KEY is available.
    """
    from google.adk.agents import LlmAgent

    return LlmAgent(
        name="fraud_detection_agent",
        model=os.getenv("GEMINI_MODEL", "gemini-2.0-flash"),
        instruction=instruction,
    )


# ---------------------------------------------------------------------------
# Factory
# ---------------------------------------------------------------------------

def get_fraud_detection_agent(instruction: str | None = None):
    """
    Return the appropriate fraud detection agent based on environment.

    - If ``GOOGLE_API_KEY`` is set and ``MOCK_AGENTS=true`` is NOT set,
      returns a real LlmAgent.
    - Otherwise returns MockFraudDetectionAgent.

    Args:
        instruction: Optional system instruction override for the real agent.
    """
    use_mock = (
        not os.getenv("GOOGLE_API_KEY")
        or os.getenv("MOCK_AGENTS", "false").lower() == "true"
    )

    if use_mock:
        log.info(
            "[AgentFactory] MOCK mode active (no GOOGLE_API_KEY or MOCK_AGENTS=true). "
            "Using MockFraudDetectionAgent."
        )
        return MockFraudDetectionAgent()

    effective_instruction = instruction or (
        "You are a financial fraud detection specialist. "
        "Analyze the provided payment context and return a JSON object with: "
        "risk_score (float), risk_level (LOW/MEDIUM/HIGH), flags (list), "
        "recommendation (AUTO_APPROVE | MANUAL_REVIEW | REJECT)."
    )
    log.info("[AgentFactory] Building real LlmAgent with Gemini.")
    return _build_real_fraud_agent(effective_instruction)
