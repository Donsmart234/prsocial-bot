# PR.SOCIAL owner bot

Private, owner-only Telegram bot + Mini App for the PR.SOCIAL Worker API: earnings dashboard, Instagram accounts
(logins and sessions encrypted at rest), a conservative worker (follow/like with the assigned account, report,
strict retry_after handling), and a Settings screen to swap the API key.

Env: TELEGRAM_BOT_TOKEN, PRSOCIAL_API_KEY, SUPABASE_URL, SUPABASE_SERVICE_KEY (optional: MASTER_KEY, IG_PROXY).
Run tests: `python tests/test_core.py Run tests: `python tests/test_core.py`.Run tests: `python tests/test_core.py`. python tests/test_status.py`.

Worker status (Mini App Home card, /status, Status button): Awake · working / waiting for orders, Pacing (countdown), Sleeping · wakes HH:00, Paused (with resume time), Off. Owner gets ☀️/🌙 wake/sleep pings and a first-task-of-the-day ping. Render logs: lines tagged STATE / STEP / ACTIVITY. Owner diagnostic: GET /diag with header X-Diag-Token (sha256 in main.py).
