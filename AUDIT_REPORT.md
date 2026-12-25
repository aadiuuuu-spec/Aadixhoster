# AADI X HOST — Engineering Audit
Date: 24 December 2026

## Executive assessment

The project has a useful feature foundation (Telegram menu, file upload flow, Python/Node process controls, SQLite metadata, logs, restart guard, owner/admin controls, and owner project-review buttons). It is **not production-ready for public multi-user hosting** yet. Python syntax compilation is not a runtime, integration, or security test.

## Critical findings

### 1. Untrusted code runs inside the bot service (critical)
`run_script()` / `run_js_script()` launch uploaded projects with `subprocess.Popen` on the same Railway service/container as the Telegram bot. A user project can potentially access the same filesystem, network, CPU/memory, and process permissions available to that service. A clean environment and regex pattern scan are not a sandbox. Pattern scans can miss obfuscated or indirect behavior and can flag harmless code.

**Required architecture:** keep the Telegram control plane separate from execution. Run each approved project in an isolated container/VM or sandbox worker with a non-root user, read-only base filesystem, per-project writable directory, CPU/RAM/PID/time/disk quotas, network policy, syscall restrictions, no bot token/database/volume mounts, and explicit stop/kill lifecycle. Docker seccomp is one layer, not a complete sandbox.

### 2. Approval is not the only gate today
The owner-only callback routing is present for approve/reject actions. However, `process_approve_file()` and `process_approve_zip()` first call `has_access(user_id)` and refuse approval unless the user was separately granted hosting access (e.g. `/allow USER_ID LIMIT`). This creates two separate approvals: account access and project approval. If the intended workflow is "owner approves each uploaded project", the approval action should be the single clear gate, with quota/access policy applied consistently.

### 3. Telegram callback payload can exceed the API limit
Approval callback data embeds user ID and project name (`approve_file_<uid>_<project>`). Project names can be up to 40 characters. Telegram limits `callback_data` to 1–64 bytes. Long names can therefore produce invalid buttons. Replace embedded names with short opaque request IDs and resolve them from SQLite.

### 4. ZIP processing needs stronger archive controls
ZIPs are accepted up to 20 MB and then extracted. The current flow does not show enforced limits for total uncompressed bytes, file count, compression ratio, nesting depth, symlinks, or extraction time. Add archive preflight validation, reject path traversal/absolute paths/symlinks, enforce quotas, and extract into a fresh project directory only after validation. Re-scan and validate the exact extracted main file before approval/start.

### 5. ZIP approval removes pending state before processing completes
The ZIP approval callback removes the pending record and then starts extraction in a background thread. If extraction, dependency installation, or launch fails, the request may no longer be available for retry/review. Use explicit states (`pending_review`, `approved`, `installing`, `running`, `failed`, `rejected`) and only finalize transitions after successful steps.

### 6. Owner-wide controls need consistent authorization
Start/stop/restart/delete/logs callbacks check the project owner or `admin_ids`; owner is included in `admin_ids`, which provides owner-wide control. Keep this centralized in one authorization function and add audit logging for every privileged action. Review all direct message handlers and callback handlers, not only inline-button routes.

### 7. Duplicate function definitions create override risk
The source defines several functions more than once (`get_user_file_limit`, `get_user_file_count`, `_logic_updates_channel`, `_logic_upload_file`, `_logic_check_files`, `_logic_contact_owner`, `_logic_help`). In Python, later definitions silently replace earlier ones. Consolidate each function into one implementation and split the large file into modules.

### 8. Runtime and deployment reliability
- The Flask `/` endpoint returns a static success string; it does not prove Telegram polling, SQLite, or worker execution is healthy. Add `/health/live` and `/health/ready` with real dependency checks.
- Add graceful SIGTERM handling and a controlled shutdown sequence for child workers.
- Ensure one bot polling instance only; multiple replicas can conflict on Telegram long polling.
- Use a Railway Volume mounted at `/data` with `DATA_DIR=/data`; verify all persisted paths (SQLite, uploads, pending uploads, logs) resolve beneath it.
- Add backup/restore procedures and database migrations.
- Keep the service bound to Railway's injected `PORT`.

### 9. Operational controls to add
- Project review queue with compact IDs, project summary, archive inventory, scanner findings, file hashes, uploader ID, timestamp, and reviewer.
- Approval/rejection reason and user notification.
- Per-user project quotas plus per-project CPU/RAM/runtime/disk limits.
- Dependency allowlist or controlled package installation; package installation must not happen in the bot process with broad privileges.
- Log rotation, structured logs, error redaction, retention policy, and downloadable logs.
- Rate limits for uploads, callbacks, restarts, broadcasts, and package installs.
- Project versioning/rollback, backup export, and owner emergency "stop all".
- Admin audit trail and confirmation for destructive actions.
- Tests for access control, callback limits, ZIP attacks, restart behavior, persistence, and concurrent uploads.

## Recommended professional architecture

1. **Telegram control plane:** menus, user access, owner approval, quotas, audit log.
2. **Database:** PostgreSQL for multi-user production, or SQLite only for a single-instance small deployment with reliable volume and backups.
3. **Artifact storage:** separate persistent object/file storage with per-project ownership and checksums.
4. **Execution workers:** isolated per-project containers/VMs, never child processes in the bot service.
5. **Worker API/queue:** authenticated job queue for start/stop/restart/build/log actions.
6. **Observability:** readiness/liveness, structured logs, metrics, crash alerts, usage accounting.

## Current configuration identity
- Brand: `˹ᴧᴧᴅɪ ꭙ ʜᴏsᴛ˼`
- Owner username: `@Chocopie_paglu`
- Updates channel: `https://t.me/Aadixbots`

## Validation performed
- Inspected the uploaded ZIP contents and the 4,800+ line Python source.
- Parsed the source with Python AST and ran Python bytecode compilation successfully.
- Checked configured branding, token/owner defaults, approval callback routing, process-control handlers, ZIP processing, and Railway configuration.
- **Not performed:** live Telegram interaction, Railway deployment, database migration test, real upload/ZIP exploit tests, dependency installation test, or isolated worker execution test.

## Deployment references
- Railway healthchecks: https://docs.railway.com/deployments/healthchecks
- Railway volumes: https://docs.railway.com/volumes
- Telegram Bot API callback data (1–64 bytes): https://core.telegram.org/bots/api
- Docker seccomp: https://docs.docker.com/engine/security/seccomp
