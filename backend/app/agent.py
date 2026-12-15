"""Agent loop: LLM <-> tools.

Planned flow:
  1. Send the project description plus the tool definitions (tools.py) to the model.
  2. If the model asks to use a tool, run it against the catalog and send the result back.
  3. Repeat until the model calls submit_design, or settings.agent_max_iterations is hit.
  4. (Phase 2) Run the verifier on the submitted design; send failures back and loop.
"""

from app.catalog import Catalog
from app.models import Design, DesignRequest


def run_design(request: DesignRequest, catalog: Catalog) -> Design:
    raise NotImplementedError("agent loop not built yet")
