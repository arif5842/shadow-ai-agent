# SHADOW Storage & Retention Architecture (Section 23)

Managed by [`StorageManager`](file:///c:/Shadow/backend/memory/storage_manager.py) to prevent unchecked disk growth on 8 GB RAM / 128 GB SSD Windows desktop targets.

## 1. What SHADOW Stores & Hard Limits

| Category | Location / Table | Default Cap | Behavior When Over Cap |
| :--- | :--- | :--- | :--- |
| **Total SHADOW Footprint** | `database/`, `logs/`, `backups/`, `workspace/skills/`, `workspace/screenshots/`, `workspace/.tmp/`, cache | **5 GB** | Warn at **80%** (`STORAGE_WARN` WS + HUD banner); block non-essential writes at **100%** + log `STORAGE_FULL_WARN` |
| **Conversations DB** | SQLite `conversations` | **500 MB** | Auto-summarize every 20 turns; prune oldest raw turns |
| **Task States & Diffs** | SQLite `tasks`, `task_file_diffs` | **500 MB** | Keep active tasks always; prune inactive `task_file_diffs` > 30 days |
| **Security Ledger** | SQLite `ledger_blocks` | **No cap** | Append-only (~10 KB per 10,000 blocks). **NEVER pruned or wiped.** |
| **Logs** | `logs/shadow.log*` | **25 MB** (`5 MB x 5`) | Rotating file handler (Section 10) |
| **Pre-Promote Backups** | `backups/<ts>/pre_promote/` | **Last 5** | Oldest pre_promote snapshots pruned safely |
| **Autosave Backups** | `backups/autosave/<ts>/` | **200 MB** / Last 3 | Oldest autosave directories pruned |
| **Screenshots** | `workspace/screenshots/` | **200 MB** | Oldest captures pruned over cap; manual clear via command/HUD |
| **Task Temp Files** | `workspace/.tmp/<task_id>/` | Bounded | Auto-deleted once task is no longer active |
| **Response Cache** | SQLite `response_cache` | **100 MB** | Expired entries (`> 24h`) + oldest entries above 100 MB pruned |
| **Installed Skills** | `workspace/skills/<name>/` | **1 GB per skill** | Skill installs exceeding 1 GB rejected |
| **Ollama Model Cache** | `%OLLAMA_MODELS%` / `~/.ollama/models` | User-managed | Size displayed read-only in HUD; **never deleted** by SHADOW |

## 2. Retention Schedule & Commands

Retention jobs run automatically **once at startup**, **every 24 hours** via the `StorageManager` asyncio scheduler, and on manual triggers:

- `Shadow, storage dikhao` -> Category breakdown (`GET /api/storage`)
- `Shadow, cleanup karo` -> Run all safe retention prunes (`POST /api/cleanup` with `target="all"`)
- `Shadow, purani chat clear karo` -> Prune raw `conversations` > 30d & excess `summaries` (> 90d beyond top 1000)
- `Shadow, backups clear karo` -> Keep last 5 `pre_promote` + 3 `autosave` backups
- `Shadow, screenshots clear karo` -> Delete files inside `workspace/screenshots/`
- `Shadow, sab kuch clear karo` -> Level 3 full wipe (`POST /api/cleanup/wipe`, requires typing exact **`CONFIRM WIPE`** in HUD)

## 3. Never-Delete Protections

Automatic retention AND Level 3 `"CONFIRM WIPE"` **never** delete:
1. Security ledger (`ledger_blocks`, `cloud_upload_logs`)
2. Active task state rows and `task_file_diffs` (`PENDING`, `RUNNING`, `PAUSED`, `AWAITING_CONFIRM`, `CONFLICT_PAUSED`)
3. Protected source files defined in `PROTECTED_FILES` (`database/meta.json` baseline)
4. Installed skills under `workspace/skills/` (nor `skills_registry`)
5. Configuration (`config/`), Credential Manager secrets, or any user files outside `workspace/`

All ledger audit events (`STORAGE_FULL_WARN`, `CLEANUP_RUN`) record counts and byte sizes only — **never** file contents.
