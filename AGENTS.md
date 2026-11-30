# Barque Agent Contract

Barque is a single-process Python/Flask + SQLite + Waitress subscription reminder app with server-rendered Jinja2 pages and minimal ES module interactivity.

## Architecture & Module Boundaries

- **`app/main.py`**: Startup, logging (suppresses `httpx`/`httpcore` INFO logs so Bark keys are never logged), Waitress server, and graceful shutdown (`scheduler.stop()`, `server.close()`, `database.close()`).
- **`app/config.py`**: Frozen dataclasses (`AppConfig`, `SubscriptionConfig`, `Config`) and strict payload validators.
- **`app/database.py`**: SQLite (WAL) persistence with thread-local persistent connections (`weakref.finalize`), write-through single-snapshot cache (`_Snapshot`, `data_version`), optimistic `revision` locking for subscription edits, and lease-based notification deduplication.
- **`app/exchange.py`**: Currency catalog (`app/currencies.json`), `RateStatus`, `convert_to_cny`, and daily Frankfurter v1 sync (`ExchangeService`).
- **`app/subscriptions.py`**: Pure billing-cycle arithmetic (`add_cycles`, `next_renewal_date`), canonical `CycleState` (`normal` / `soon` / `urgent` / `paid`), dashboard assembly, lightweight `summarize_dashboard`, and `toggle_subscription_renewal`.
- **`app/scheduler.py`**: Single background thread (`CHECK_INTERVAL_SECONDS = 300`, woken on settings/subscription mutations) synchronizing rates, pruning expired cycle state, and delivering due Bark notifications.
- **`app/auth.py`**: Startup-hashed `BARQUE_PASSWORD`, in-memory hash check outside DB write locks, sliding-window rate limit, and bounded in-memory session cache backed by SQLite `sessions`.
- **`app/web.py`**: Thin HTTP layer, same-origin CSRF checks (`X-Barque-Request: 1` + JSON + `Sec-Fetch-Site`), public `/health`, fragment `ETag`/`304`, per-ETag home render/gzip cache, and strict `Cache-Control: no-store` + security headers.

## Non-Negotiable Invariants

- **Single source of truth**: Subscription lifecycle state is `CycleState` (`cycle_state`). Do not reintroduce parallel status enums or duplicate state logic in templates/JS.
- **Explicit observable DOM states**: Maintain `data-auth-state`, `data-form-state`, `data-dashboard-state`, `data-sync-state`, `data-cycle-state`, `data-rate-status`, and `aria-busy` rather than implicit UI state.
- **No browser persistence for secrets/drafts**: Never write settings (especially `notify_url`) or form drafts to `localStorage`/`sessionStorage`.
- **Vendor assets untouched**: Never modify `app/static/vendor/basecoat-1.1.0.min.css` or `.gz`.
- **Deterministic static build**: After any edit to `app/client/app.{js,css}`, run `tools/prepare_assets.py` and keep `app/static/app.{js,css}*` in sync.
- **No external runtime dependencies added lightly**: `requirements.txt` contains only runtime dependencies (`python-dateutil` is intentionally absent).

## Verification Requirements

Every code or asset change must pass with zero failures, zero skips, and zero `ResourceWarning`s:

```sh
.venv/bin/python -W error::ResourceWarning -m unittest discover -s tests -v
.venv/bin/python -W error::ResourceWarning -m tests.browser -v
.venv/bin/python tools/prepare_assets.py --check
.venv/bin/ruff check app tests tools
.venv/bin/ruff format --check app tests tools
```
