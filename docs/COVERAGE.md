# SHADOW Unit Test Coverage Report

Measured on 2026-12-14 using Python 3.15 stdlib `trace.Trace` against AST executable statement lines across `backend/`, `config/`, `server.py`, and `setup.py` while executing `tests/unit/` (`59 passed` under line tracing; `test_fast_path_intent_matching_and_latency` took `242.304 ms` solely under `trace` overhead vs `1.632 ms` normal execution; standalone clean `pytest` without `trace` verifies `60 passed`). Note: `pytest-cov` is not installed in `.venv`.

| Module | Statements | Executed | Coverage |
| :--- | :---: | :---: | :---: |
| `backend/ai/adapters.py` | 317 | 81 | 25.6% |
| `backend/ai/brain.py` | 320 | 251 | 78.4% |
| `backend/ai/budget.py` | 151 | 137 | 90.7% |
| `backend/ai/ollama_manager.py` | 153 | 68 | 44.4% |
| `backend/ai/plan_reviewer.py` | 372 | 305 | 82.0% |
| `backend/ai/prompts.py` | 43 | 41 | 95.3% |
| `backend/ai/tool_schema.py` | 113 | 96 | 85.0% |
| `backend/api/routes.py` | 794 | 158 | 19.9% |
| `backend/api/websocket.py` | 234 | 28 | 12.0% |
| `backend/automation/mock_controller.py` | 36 | 27 | 75.0% |
| `backend/automation/office_tools.py` | 55 | 36 | 65.5% |
| `backend/automation/pc_controller.py` | 497 | 258 | 51.9% |
| `backend/automation/screen_vision.py` | 123 | 93 | 75.6% |
| `backend/memory/database.py` | 30 | 28 | 93.3% |
| `backend/memory/memory_manager.py` | 83 | 73 | 88.0% |
| `backend/memory/storage_manager.py` | 435 | 347 | 79.8% |
| `backend/memory/supabase_sync.py` | 79 | 65 | 82.3% |
| `backend/orchestrator/fast_path.py` | 126 | 87 | 69.0% |
| `backend/orchestrator/skill_manager.py` | 463 | 337 | 72.8% |
| `backend/orchestrator/task_manager.py` | 318 | 265 | 83.3% |
| `backend/orchestrator/task_state_manager.py` | 230 | 202 | 87.8% |
| `backend/orchestrator/tool_registry.py` | 178 | 144 | 80.9% |
| `backend/recovery/logger.py` | 43 | 41 | 95.3% |
| `backend/recovery/recovery_manager.py` | 73 | 56 | 76.7% |
| `backend/recovery/self_evolution_manager.py` | 262 | 215 | 82.1% |
| `backend/security/key_manager.py` | 129 | 89 | 69.0% |
| `backend/security/security_ledger.py` | 197 | 178 | 90.4% |
| `backend/security/security_manager.py` | 91 | 77 | 84.6% |
| `backend/voice/voice_engine.py` | 384 | 216 | 56.2% |
| `config/config_manager.py` | 98 | 84 | 85.7% |
| `server.py` | 252 | 92 | 36.5% |
| `setup.py` | 170 | 0 | 0.0% |
| **TOTAL** | **6849** | **4175** | **61.0%** |
