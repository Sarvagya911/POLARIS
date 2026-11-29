# POLARIS — Autonomous Polar Expedition Logistics & Asset Command

POLARIS is an asynchronous multi-agent command and logistics platform for coordinating polar research station resupply, geospatial corridor routing, cold-chain inventory management, and Search & Rescue (SAR) emergency dispatch.

## Architecture

- **4-Pass Multi-Agent Pipeline (`app/agents/`)**
  - **`ExpeditionPlannerAgent`** — Computes lowest-risk multi-leg Antarctic corridors via `NetworkX`, queries live Open-Meteo polar weather (with deterministic telemetry fallback), retrieves Polar SOP constraints via RAG, and runs an independent LLM route assessment.
  - **`InventoryAgent`** — Runs concurrently with `ExpeditionPlannerAgent` to audit shared SQLite station stock against thresholds, locate surplus hubs, execute authorized cargo transfers, and produce a cold-chain logistics plan.
  - **`EmergencyCoordinatorAgent`** — Evaluates peer agent findings alongside whiteout/weather hazards, stages 72-hour survival reserves, and dispatches SAR/medevac response plans.
  - **`CommanderSynthesizer`** — Synthesizes all three specialist reports into a grounded operational order verified against live database state and SOP citations.
- **Orchestration & Tooling (`app/agents/kernel_adapter.py`)**
  - Semantic Kernel-style `@kernel_function` plugin registry (`SemanticKernelRegistry`) paired with AutoGen-style `ConversableAgent` and `GroupChatLog` inter-agent messaging.
  - Real-time WebSocket event streaming (`/ws/events`) for live mission status and agent communication traces.
- **RAG & Grounding Guardrails (`app/rag/`, `app/core/validation.py`)**
  - TF-IDF + n-gram retriever over Polar Operations Manuals (`SOP-001`–`SOP-005`) with source citations.
  - Post-generation hallucination detection verifying referenced station IDs, stock quantities, and citations against the live SQLite state.
- **Security, RBAC & Observability (`app/core/security.py`, `app/core/telemetry.py`)**
  - Signed HMAC-SHA256 bearer tokens with 4-role RBAC (`commander`, `logistics_officer`, `field_researcher`, `auditor`).
  - Prompt-injection, secret-exfiltration, and SQL/shell injection screening (`inspect_prompt_safety`).
  - Structured JSON telemetry (`/api/telemetry`) and immutable SQLite audit trail (`/api/audit`).
- **Command UI (`app/static/`)**
  - Interactive South Polar azimuthal SVG operations map (`65°S–90°S`), one-click scenario presets, live 3-agent reasoning cards, stock threshold bars, and audit/telemetry console.

## Quick Start

1. **Configure Environment (works offline out-of-the-box if no API key is set):**
   ```powershell
   copy .env.example .env
   ```
   Supported OpenAI-compatible providers via `.env`:
   - **Groq (Recommended):** `LLM_PROVIDER=groq`, `LLM_BASE_URL=https://api.groq.com/openai/v1`, `LLM_MODEL=llama-3.3-70b-versatile`
   - **xAI Grok:** `LLM_PROVIDER=xai`, `LLM_BASE_URL=https://api.x.ai/v1`, `LLM_MODEL=grok-2-latest`
   - **OpenAI / Ollama / Offline:** set `LLM_PROVIDER` accordingly.

2. **Install Dependencies & Start Server:**
   ```powershell
   pip install -r requirements.txt
   python -m uvicorn app.main:app --reload --port 8000
   ```
   Open [http://127.0.0.1:8000](http://127.0.0.1:8000) for the **POLARIS Command Console** (or `/docs` for OpenAPI/Swagger).

3. **Run Automated Tests:**
   ```powershell
   python -m unittest discover -s tests -v
   ```

4. **Docker Deployment:**
   ```powershell
   docker compose up --build
   ```
