# POLARIS — Polar Expedition Logistics & Asset Command

POLARIS is an asynchronous multi-agent Antarctic expedition command and logistics platform. Operators describe a mission in plain language; five specialist agents collaborate through a stateful orchestrator with real tools, safety review, bounded revisions, and human approval gating before any stock transfer or simulated emergency dispatch is executed.

## Architecture

- **Five Specialist Agents (`app/agents/specialized_agents.py`, `app/agents/base.py`)**
  1. **`ExpeditionPlannerAgent`** — Computes safest/shortest Antarctic corridors via `NetworkX`, evaluates alternative routes, estimates distance + 25% fuel reserve, and checks helipad readiness.
  2. **`WeatherRiskAgent`** — Queries live Open-Meteo polar weather (with explicit `LIVE` vs `FALLBACK` source labeling and observation timestamps), forecast windows, and route-leg risk scores.
  3. **`InventoryAgent`** — Audits station stock, detects low-stock items, locates surplus hubs, and builds read-only transfer proposals (`PROPOSED`) before human approval.
  4. **`EmergencyCoordinatorAgent`** — Classifies emergencies, finds the nearest response hub, checks hub readiness, and prepares simulated medevac/rescue plans (explicitly reporting not applicable for routine missions).
  5. **`SafetyComplianceAgent`** — Independently validates route risk, fuel margins, resource constraints, and Polar SOPs, returning `PASS`, `NEEDS_REVISION`, or `BLOCKED`.
- **Orchestrator & Mission State Machine (`app/agents/orchestrator.py`, `app/domain/models.py`)**
  - Explicit lifecycle: `DRAFT → VALIDATING → ASSESSING → SAFETY_REVIEW → NEEDS_REVISION (bounded) → AWAITING_APPROVAL → EXECUTING → COMPLETED` (plus `BLOCKED`, `FAILED`, `PARTIAL`, `CANCELLED`).
  - Parallel execution of independent route & inventory checks, dependency handoffs to weather/emergency/safety, bounded revision rounds, and persistent SQLite mission/event/approval state (`app/db/state_store.py`).
  - Uses custom lightweight registry/log adapters in `app/agents/kernel_adapter.py` (no external `semantic-kernel` or `pyautogen` runtime dependency required).
- **Tool Ecosystem (`app/tools/`) — 20+ Typed Tools**
  - **Geospatial & Weather (`mapping_api.py`):** `get_station_details`, `validate_route_connectivity`, `compute_optimal_route`, `find_alternative_routes`, `estimate_distance_and_fuel`, `fetch_polar_weather`, `get_forecast`, `score_route_weather_risk`.
  - **Inventory (`inventory_tools.py`):** `inspect_station_inventory`, `list_low_stock`, `find_surplus_source`, `calculate_resupply`, `propose_transfer`, `execute_stock_transfer` (transactional + idempotent `action_id`).
  - **Emergency (`emergency_tools.py`):** `classify_incident`, `find_nearest_response_hub`, `check_response_resources`, `triage_and_log_emergency` (simulated).
  - **Safety & RAG (`safety_tools.py`):** `search_sops`, `validate_route_risk`, `validate_fuel_margin`, `validate_resource_constraints`, `check_user_permission`, `validate_plan`.
- **Security, RBAC & Grounding (`app/core/`)**
  - Server-side HMAC-SHA256 bearer auth with 5 RBAC roles (`admin`, `commander`, `logistics_officer`, `field_researcher`, `auditor`), prompt-injection guardrails, payload-hash-bound `ApprovalRecord` gating, authenticated WebSockets, and structured + prose grounding validation.
- **Operations, Forecasting & Simulation (Phases 2–6)**
  - **Incident Lifecycle & Mission Reports:** `PATCH /api/incidents/{id}/status` (`OPEN → ACKNOWLEDGED → RESPONDING → RESOLVED`), searchable/filterable mission history (`GET /api/missions`), and printable HTML/PDF reports (`GET /api/missions/{id}/report.html`).
  - **Interactive Map & Dashboard:** Attention Required triage strip, guided 3-step mission intake, and togglable map layers (`Stations`, `Routes`, `Weather`, `Alerts`, `Shortages`).
  - **Realism & Forecasting:** Vehicle-mode routing (`overland_tracked`, `air_helicopter`, `fixed_wing`, `heavy_airlift`, `icebreaker_sea`) with helipad/wind restrictions, 24h & 72h weather forecast windows (`GET /api/weather/{station_id}?hours=72`), and burn-rate stock shortage prediction (`days_remaining`).
  - **Digital Twin & Simulation Mode:** Station Digital Twin (`GET /api/stations/{id}/twin`), non-persistent transfer impact simulator (`POST /api/simulate/transfer`), and mission dry-run simulation mode (`dry_run: true`).

## Quick Start

1. **Configure Environment (works offline if `LLM_API_KEY` is empty):**
   ```powershell
   copy .env.example .env
   ```
   Supported OpenAI-compatible providers: `groq`, `xai`, `openai`, `ollama`, `offline`.

2. **Install Dependencies & Start Server:**
   ```powershell
   pip install -r requirements.txt
   python -m uvicorn app.main:app --reload --port 8000
   ```
   Open [http://127.0.0.1:8000](http://127.0.0.1:8000) (or `/docs` for OpenAPI).

3. **Run All Automated Tests:**
   ```powershell
   python -m unittest discover -s tests -v
   ```

## Demo Walkthrough

1. Click **Start Demo (Sign In)** in the top bar.
2. **Scenario A — Routine Medical Resupply:** Select **Bharati Station → Maitri Station**, `Medical Trauma Kits` (`2`), and click **Plan & send now**. Five specialists run, Safety passes, and an **Approve & Execute** panel appears before stock is mutated.
3. **Scenario B — Severe Weather Revision/Block:** Click **Storm Rescue** (`Depot 7`) and run. Safety flags severe whiteout, triggers a revision check, and blocks unsafe execution.
4. **Scenario C — Emergency Rescue:** Enable **Urgent rescue / storm alert** to `Maitri Station` and run; `EmergencyCoordinator` proposes a simulated medevac plan gated by human approval.

## Docker Deployment
```powershell
docker compose up --build
```
