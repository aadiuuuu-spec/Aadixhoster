# ˹ᴧᴧᴅɪ ꭙ ʜᴏsᴛ˼

## Identity
- Owner: @Chocopie_paglu
- Updates: https://t.me/Aadixbots

## Deployment (provider-independent)
Set the following environment variables on your hosting provider:

### Required
- `BOT_TOKEN` — a fresh token from @BotFather. Never reuse a token that was exposed in an old source/archive.
- `OWNER_ID` — your numeric Telegram user ID.
- `SUPPORT_GROUP_ID` — the support group's numeric chat ID (usually starts with `-100`) or public `@username`. The bot must be a member/admin and able to call `getChatMember`.
- `SUPPORT_GROUP_URL` — public group URL or invite link shown to users who have not joined.

### Optional
- `ADMIN_ID` — optional operational admin ID; defaults to OWNER_ID. Admins cannot approve/reject projects.
- `YOUR_USERNAME` — owner username, default `@Chocopie_paglu`.
- `UPDATES_CHANNEL` — updates channel, default `@Aadixbots`.
- `DATA_DIR` — persistent writable directory on your provider. Mount persistent storage here to retain database and uploaded files across redeploys.
- `PORT` — supplied automatically by many PaaS providers.
- `GITHUB_TOKEN` — optional fine-grained GitHub token with Contents read/write access to the private backup repository.
- `GITHUB_REPOSITORY` — optional private repository in `owner/repo` format for backup and file browsing.
- `ADMIN_TOTP_SECRET` — optional Base32 secret for TOTP protection of owner-only add-on commands. If unset, those commands retain owner-ID authorization only.
- `CLOUDFLARED_BIN` — optional path to an installed `cloudflared` executable. If omitted, the bot looks for `cloudflared` on `PATH`; the bot does not download or execute an unverified binary.

## Deploy
- Use Python **3.12** (recommended) or another Python version supported by all listed packages.
- Install dependencies: `python -m pip install --upgrade pip` then `python -m pip install -r requirements.txt`.
- Start command: `python hostbotcode.py`.
- The `requirements.txt` contains the bot's own Python runtime dependencies: `pyTelegramBotAPI`, `Flask`, `psutil`, and `requests`. The remaining imports are from Python's standard library.
- If your hosting panel has separate build and start commands, use `python -m pip install -r requirements.txt` as the build/install command and `python hostbotcode.py` as the start command.
- Run exactly one polling instance. Multiple replicas using the same bot token will conflict.
- Configure the platform healthcheck path as `/health/ready`. `/health/live` checks only that the HTTP process responds; `/health/ready` returns success only after startup completes and the persistent SQLite database can be queried. The HTTP server binds only to the provider-injected `PORT` (it does not silently switch to an unreachable fallback port).
- Uploaded Python projects install their own `requirements.txt` into a project-local `.venv`; this keeps their Python packages separate from the host bot and from other projects. The project is launched with that virtualenv's interpreter.
- The installer upgrades pip/setuptools/wheel inside the project virtualenv, prefers binary wheels, and has a targeted PyOpenSSL retry for legacy build hooks that fail with `No module named OpenSSL`.
- Missing Python modules detected during the startup check are installed into that same project's virtualenv (not the host bot's global Python).
- Uploaded projects may have their own `requirements.txt` or Node packages; those are separate project dependencies, not dependencies of this hosting bot. Node.js/npm must be available on the host for uploaded JavaScript projects and npm installs.
- A project virtualenv isolates Python packages only. It is NOT a security sandbox: uploaded code can still access the host OS permissions, filesystem, and network. Do not expose public arbitrary-code execution on a shared bot host; use isolated container/VM workers with resource and network restrictions before enabling public hosting.

## Implemented in this update
- Support-group membership is checked before uploads and on project start/restart. The check uses Telegram membership status; pressing the verification button alone does not grant access.
- Non-owner accounts are limited to **5 projects total**, counting approved projects and pending submissions. Custom limits cannot raise this cap.
- Owner's user list displays per-user total project count, pending count and running count.
- Project approval/rejection buttons are owner-only.
- `DATA_DIR` makes persistent storage configurable across hosting providers.
- Bot token and owner ID no longer have hardcoded fallback credentials.

## Button-driven admin dashboard

Open `/adminpanel` to use the AadiXHost Control Center. The dashboard is split into role-based sections; it is not a dump of every command into one help message.

- **Admins:** Users & Access, Projects & Reviews, Bot Operations, and the basic statistics they are authorized to view.
- **Owner only:** user/project approval queues, wallet adjustments and ledger history, payment review, analytics and host monitoring, diagnostics, audit log, global themes, feature flags, plan assignment, scheduled broadcasts, webhooks, GitHub backups, CSV exports, coupons, support tickets, Cloudflare tunnels, message templates and cleanup.
- Mutating actions use owner-checked callbacks. Financial changes are written to the wallet ledger; wallet debits cannot make a balance negative. Payment approvals update the subscription and payment record together. Cleanup has a preview and a separate confirmation button.
- Dashboard lists include action buttons where supported, plus a Dashboard Home route. Parameterized actions ask for the required values in a follow-up prompt and support `/cancel`.
- Project review buttons use short-lived callback tokens to stay within Telegram's callback-data size limit.

The dashboard is an additional UI for existing commands and database features; it does not replace the underlying command handlers. GitHub backup still requires `GITHUB_TOKEN` and `GITHUB_REPOSITORY`; Cloudflare tunnel start still requires `cloudflared` installed on the host. Telegram button visibility is not a substitute for server-side authorization: owner-only actions check the numeric `OWNER_ID` when handling callbacks.

## Two-stage owner approval workflow
- New and existing user accounts are stored in `user_access_approvals` with `pending`, `approved` or `rejected` status. Existing accounts are seeded as pending on first migration, so the owner must explicitly review them.
- New and existing projects are stored separately in `project_access_approvals`. Existing projects are seeded as pending on migration; each project must be approved independently.
- Users can submit projects before account approval (upload-first). Uploading never grants execution permission.
- Owner-only `/userqueue`, `/userapprove USER_ID`, `/userreject USER_ID [reason]` and `/useraccess USER_ID` manage account access. Rejecting an account immediately stops all tracked projects for that user. The owner also receives a user notification on first registration.
- Existing `/pending_files` reviews new `.py`, `.js` and `.zip` submissions. The owner must approve the user first, then approve each uploaded project. If the user is pending/rejected, project approval is refused and the pending upload is retained.
- Owner-only `/projectqueue` displays saved projects awaiting review with approve/reject buttons, including projects migrated from older versions. New `.py`, `.js` and `.zip` uploads are reviewed through the existing pending-file buttons. Project approval is available only after that project's user is approved.
- Both `start` and `restart` callbacks and the Python/Node process launch functions independently check both approval records. Unknown or missing approval rows fail closed (pending). Rejecting a user stops their tracked projects; rejecting a saved project blocks future starts/restarts and stops its tracked process.
- Approval state is stored in the same persistent SQLite database and survives restarts. The owner account itself is trusted and bypasses the two checks.

## Important remaining limitations — do not treat as production-secure multi-tenant hosting
- Uploaded Python/JavaScript code is launched as a child process in the same service environment. It is not sandboxed. Public arbitrary code execution can expose service credentials, files, network access and resources. Use isolated containers/VMs and a worker control plane with resource/network restrictions before opening public hosting.
- Membership is checked at upload/start/restart time; already-running projects are not automatically stopped if a user later leaves the support group.
- The approval workflow is a control-plane gate, not a code sandbox or a malware guarantee. Static scans can miss malicious behavior.

Do not deploy as an unrestricted public execution service until execution isolation is implemented.

## Uploaded project dependency troubleshooting
- Uploaded projects install their own `requirements.txt` inside a persistent project-local `.venv`; this is separate from this host bot's `requirements.txt` and global Python packages.
- The installer prefers wheels and handles the specific legacy `No module named OpenSSL` build-hook failure with a PyOpenSSL bootstrap inside the project venv, then retries without build isolation.
- Missing imports detected at startup are installed into the same project venv. Failed installs preserve diagnostic output for the owner.
- If a dependency is pinned to a release that does not support the server's Python version, update that dependency in the uploaded project's own `requirements.txt`; no generic installer can make an incompatible package compatible.
- `Active Accounts: 0` is separate from pip installation: it means the hosted bot has no logged-in sessions in its own session store yet.

## Additive tools from the feature branch

The optional command tools are registered at startup without replacing the existing hosting menus or project controls:

- `/ticket your issue` — create a support ticket.
- `/tickets`, `/ticketreply ID message`, `/ticketclose ID` — owner ticket queue and replies.
- `/coupon_create CODE DAYS [MAX_USES] [YYYY-MM-DD]`, `/coupons`, `/coupon_delete CODE` and `/redeem CODE` — create, list, expire, delete and redeem subscription-extension coupons.
- `/schedule YYYY-MM-DD HH:MM | message` and `/schedule_list` — schedule a broadcast to registered active users (server local time).
- `/webhook_add https://public-host/path` and `/webhook_test` — register and test HTTPS webhook endpoints. Private/local destinations are rejected.
- `/auditx` — review add-on audit events.
- `/statsx` — extended user, project, ticket and scheduler counts.
- `/backupx` — send an SQLite backup of the main bot database to the owner.
- `/githubstatus`, `/githubbackup` — check the configured private GitHub repository and upload a timestamped SQLite backup.
- `/githubfiles [path]`, `/githubdownload path/to/file` — browse and download files from the configured private repository.
- `/scanproject PROJECT_NAME` — run a read-only static scan on your own approved project; owner can use `/scanproject USER_ID PROJECT_NAME`.
- `/admin2fa CODE`, `/admin2fa_status`, `/admin2fa_logout` — optionally unlock/lock owner-only add-on commands with a six-digit authenticator code; sessions expire after 10 minutes.
- `/tunnel_start PROJECT_NAME PORT`, `/tunnel_stop PROJECT_NAME`, `/tunnels` — start/stop/view a Cloudflare Quick Tunnel for a running project. The requested port must be listening in that project process tree; the owner can stop a user tunnel with `/tunnel_stop USER_ID PROJECT_NAME`.
- `/plansx`, `/plan_set USER_ID PLAN [DAYS]`, `/plan_extend USER_ID DAYS`, `/plan_clear USER_ID`, `/plan_status [USER_ID]` — manage Free, Starter, Basic, Pro, Enterprise and Lifetime entitlements. The existing five-project cap for non-owners is deliberately unchanged.
- `/analyticsx [DAYS]`, `/monitorx`, `/exportx users|projects|payments|audit` — admin analytics, host resource monitoring and CSV exports.
- `/processx PROJECT_NAME` (owner: `/processx USER_ID PROJECT_NAME`) — inspect a running project process. `/diagnosticsx` runs database/runtime checks, `/diskx` reports disk usage, `/revenuex` summarizes approved/pending payments and wallet activity, and `/expiringx [DAYS]` lists upcoming plan expiries.
- `/featuresx`, `/feature_set KEY on|off` — manage feature flags, including tunnels, scanner, GitHub backup, scheduled broadcasts, webhooks, payments, tickets, referrals and coupons.
- `/theme`, `/theme_set NAME` — choose a personal or global add-on panel theme (`midnight`, `ocean`, `forest`, `rose`, `mono`). This styles add-on responses; it does not replace the existing AadiXHost UI.
- `/template_list`, `/template_set KEY TEXT` — edit supported notification templates; `/janitorx` previews cleanup and `/janitorx run` removes only old audit rows, expired coupons and old closed tickets.
- `/webhooks`, `/webhook_delete ID` — list and remove webhook endpoints.
- `/schedule_cancel ID` — cancel a pending scheduled broadcast.
- `/referral` — create a referral link; a new referred user rewards the referrer with 7 subscription days.
- `/wallet`, `/wallethistory` — view wallet balance and transactions; owner can use `/walletcredit USER_ID AMOUNT [reason]` and `/walletdebit USER_ID AMOUNT [reason]`.
- `/payrequest DAYS AMOUNT METHOD TRANSACTION_REFERENCE` and `/paymentstatus` — submit a manual payment reference and check its status. Owner reviews with `/payments`, `/paymentapprove ID`, or `/paymentreject ID [reason]`.

GitHub backup requires a private repository and environment-only token; tokens are never entered in Telegram chat or saved in the bot database. The referral reward is granted only when a genuinely new account starts with a referral link. The project scanner reads Python/JavaScript source only, skips symlinks and dependency folders, never executes project code, and is a best-effort static check—not a sandbox or guarantee of safety.\n\nThe advanced module uses the existing SQLite database and existing project process registry. Cloudflare Quick Tunnels are ephemeral and require `cloudflared` installed on the host; they do not create named, persistent Cloudflare account tunnels. Tunnels are stopped when the bot process exits. The tunnel port must be owned by the project process tree.\n\nAdd-on tables are created in the existing SQLite database (without replacing existing tables), so the normal database backup includes tickets, coupons, payment requests, wallet ledger, referrals, schedules, webhooks and audit records. These commands are additive and do not change the current menu layout.

