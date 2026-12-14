# Phase 4 Manual Test — Group Swarm 3 GB Guard & File Conflict HALT

## Prerequisites
- Start SHADOW via `.\Start_Shadow.bat` and open `http://127.0.0.1:8765`.

## Steps
1. **Memory Purge & Group Mode Toggle**
   - Send: `Shadow, meri memory clear karo` -> **Expected:** Memory tables cleared while audit ledger stays intact.
   - Send: `Shadow, group mode band karo` -> **Expected:** SHADOW switches to Chain Mode.
2. **Group Swarm 3 GB RAM Guard**
   - Check free RAM in the **PC Monitor** tab.
   - If available RAM `< 3 GB`: trigger a heavy creation request -> **Expected:** Stays in Chain Mode cleanly with low-RAM notice.
   - If available RAM `>= 3 GB` (and cloud/Ollama configured): send `"Shadow, group mode mein kaam karo"` -> **Expected:** Planner DAG is recorded in SQLite `tasks.swarm_graph_json` and roles run sequentially.
3. **File Conflict HALT**
   - Trigger two concurrent tasks or swarm roles targeting the same file in `workspace/`.
   - **Expected:** Both operations HALT immediately (`PAUSED`), `FILE_CONFLICT_HALT` is logged, and no silent last-writer-wins overwrite occurs until you explicitly pick `task_a`, `task_b`, or `cancel_both` via `/api/tasks/conflicts/{conflict_id}/resolve`.
4. **Shutdown**
   - Run `.\Stop_Shadow.bat`.
