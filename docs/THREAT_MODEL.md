# SHADOW Threat Model (Section 15 & Section 23)

## 1. In-Scope Threats (Mitigated, Not Eliminated)

- **Local malware reading Credential Manager:** Mitigated by Windows DPAPI user binding (`keyring` -> Windows Credential Manager `SHADOW_API_KEYS` / `SHADOW_INTERNAL`); NOT fully preventable against same-user malware.
- **Prompt injection via screen vision, files, or web content:** Mitigated by `wrap_untrusted_content()` tagging, `SYSTEM_PROMPT.md` instructions, 10-check `PlanReviewer` validation, and the 6-gate tool validation pipeline.
- **Malicious Python packages:** Mitigated by explicit allowlist in [`config/packages.json`](file:///c:/Shadow/config/packages.json) verified with `--require-hashes` and `.venv` isolation.
- **`.env` tampering or accidental key commit:** Credential Manager (DPAPI) is authoritative; `.env` keys are imported once and cleared (zero `.env` writeback on rotation). `.env` is ignored in `.gitignore`.
- **Localhost session hijacking / CSRF:** Mitigated by `127.0.0.1`-only binding, `HttpOnly; SameSite=Strict` signed session cookies, strict `Host` & `Origin` checks, and WebSocket close `4401` on unauthorized frames.
- **Symlink / junction escape from approved roots:** Mitigated by Windows `FILE_ATTRIBUTE_REPARSE_POINT` / symlink detection + canonical `is_relative_to()` revalidation immediately prior to file ops and cleanup deletions.
- **Tampered ledger / protected source files:** [`SecurityLedger`](file:///c:/Shadow/backend/security/security_ledger.py) is **tamper-evident** (HMAC-SHA256 hash chain + SHA-256 baseline in `database/meta.json`), locking Level 2/3 actions on mismatch. Detection, not prevention against same-user DB/DPAPI access.
- **Storage-fill local DoS surface (Section 23):** Unbounded logs, screenshots, caches, task diffs, `.tmp/` artifacts, or skill installs could exhaust an 8 GB / 128 GB SSD target PC. Mitigated by hard category and total footprint caps (`StorageManager`: 5 GB default total, 80% `STORAGE_WARN`, 100% hard-block on non-essential writes + `STORAGE_FULL_WARN` block, per-skill 1 GB limit, and automated daily retention jobs while preserving ledger & active tasks).

## 2. Out-of-Scope Threats (Documented Honestly)

- Kernel-level rootkits, hardware keyloggers, or arbitrary memory scrapers running under the same Windows user account.
- Remote network attackers (SHADOW binds strictly to `127.0.0.1:8765` with zero external listeners, no port forwarding, and zero CDN runtime dependencies).
- Physical access attacks against an unlocked/unattended Windows session or cold-boot / offline disk extraction.
