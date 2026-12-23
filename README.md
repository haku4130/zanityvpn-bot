# ZanityVPN bot

Telegram bot of [ZanityVPN](https://zanityvpn.com): registration, trial, plan purchase and renewal, balance top-ups,
referrals, support tickets and an admin area, plus the HTTP API behind the web cabinet. It provisions users in a
[Remnawave](https://github.com/remnawave/backend) panel.

**This is a fork.** The base is [Bedolaga Bot](https://github.com/BEDOLAGA-DEV/remnawave-bedolaga-telegram-bot) by
Fr1ngg and its contributors, version **5.3.0**
([`64beb370`](https://github.com/BEDOLAGA-DEV/remnawave-bedolaga-telegram-bot/commit/64beb370e6d69b23d3b651f91033f3b72e9e1f56)).
Most of the code here is theirs. The first commit is an untouched snapshot of that version; every later commit is work
by [Andrey Osipov](https://github.com/haku4130), so `git diff <first commit>..HEAD` shows exactly what the fork changes.

It is a sanitized edition of the private repository. Deployment files and operational details are left out, add-on
prices, ids and test data are sample values, and the history was rebuilt by topic. The full history of the bot and
cabinet forks together is 180+ own commits.

The original project README (features, payment providers, setup) is in
[docs/UPSTREAM_README.md](docs/UPSTREAM_README.md).

## What the fork adds

### Interface themed for Telegram Premium

- **Outgoing-request middleware.** Icons and button colours are applied in an aiogram session middleware instead of
  hundreds of call sites, which keeps upstream merges small. If Telegram rejects a styled request, it is resent once
  without styling. [`premium_theme.py`](app/middlewares/premium_theme.py)
- **Fork text layer.** Russian and English texts live in [`app/localization/fork`](app/localization/fork) and are merged
  over the upstream locales, with `{e:name}` markers resolved from one emoji catalogue. With the theme off, upstream
  texts are used unchanged.
- **Reworked screens.** Onboarding with a one-tap trial, main menu with a single highlighted action that depends on the
  user's state, subscription, purchase, renewal, balance, devices, referrals, tickets and notifications.
- **Animated banner** with automatic fallback to the static logo, and a persistent "Main menu" reply button.
- **Screen preview.** [`preview_screens.py`](scripts/preview_screens.py) builds the real screens on fake data and sends
  them to one chat, so a visual change can be reviewed before release.

### Paid add-on with its own traffic allowance

A subscription can get an extra location with a separate price, period and GB limit
([`app/services/location_addon`](app/services/location_addon)).

- Purchase, GB top-ups, auto-renewal, admin grant and revoke, in the bot and in the cabinet API.
- Balance is charged under row locks, so a repeated tap does not charge twice.
- Usage is read from the panel per node. At the limit only the add-on is switched off; the subscription keeps working.
- When the subscription lapses, the add-on pauses and keeps the remaining days and GB, then resumes on renewal.
- If the balance is short, the purchase is saved and completed after the top-up.

### Server cost tracking

When an admin moves a server's next billing date forward in the panel, the bot records the payment, converts the
currency at the central bank rate for that date and posts a message with undo and correct buttons. A partial unique
index prevents recording the same payment twice. [`app/services/infra_billing`](app/services/infra_billing)

### Payment and reliability fixes

- RollyPay: provider limits are checked on every amount input path.
- Extra devices are priced by days for the chosen period; slots already included in the plan are free.
- A returning user keeps the balance they had before deleting the account.
- Short node disconnects that recover within the same window no longer alert admins.
- Admin notifications are retried on network errors.

### Merged upstream

| Repository | Pull request |
| --- | --- |
| Bot | [#3190](https://github.com/BEDOLAGA-DEV/remnawave-bedolaga-telegram-bot/pull/3190) email delivery of support replies to users without Telegram |
| Bot | [#3193](https://github.com/BEDOLAGA-DEV/remnawave-bedolaga-telegram-bot/pull/3193) system error log with delivery status |
| Bot | [#3194](https://github.com/BEDOLAGA-DEV/remnawave-bedolaga-telegram-bot/pull/3194) retry queue for outgoing email |
| Cabinet | [#558](https://github.com/BEDOLAGA-DEV/bedolaga-cabinet/pull/558) link from a ticket to the user's profile |
| Cabinet | [#565](https://github.com/BEDOLAGA-DEV/bedolaga-cabinet/pull/565) system errors page |

The bot pull requests are already part of the 5.3.0 snapshot.

## Architecture

```mermaid
flowchart LR
    TG[Telegram] <--> MW[Session and update middlewares]
    MW <--> H[Handlers and keyboards]
    WEB[Web cabinet] <--> API[FastAPI: cabinet API, webhooks]
    PAY[Payment providers] --> API
    H --> S[Services]
    API --> S
    BG[Background services] --> S
    S --> DB[(PostgreSQL)]
    S --> R[(Redis)]
    S <--> P[Remnawave panel API]
```

| Path | Contents |
| --- | --- |
| `app/handlers`, `app/keyboards` | Telegram screens |
| `app/cabinet`, `app/webapi`, `app/webserver` | cabinet API, admin API, webhooks |
| `app/services` | purchases, payments, notifications, panel sync, background jobs |
| `app/database`, `migrations` | SQLAlchemy models, queries, Alembic (fork files are `z*.py`) |
| `app/external` | Remnawave and payment provider clients |

Python 3.14, aiogram 3, FastAPI, SQLAlchemy 2 (async), PostgreSQL, Redis.

## Running locally

You need Docker, a test bot token from [@BotFather](https://t.me/BotFather) and your numeric Telegram id. Do not use a
production bot or database.

```bash
cp .env.example .env
```

Set in `.env`:

```ini
BOT_TOKEN=<test bot token>
ADMIN_IDS=<your telegram id>
REMNAWAVE_API_URL=<test panel URL>
REMNAWAVE_API_KEY=<test panel key>
PREMIUM_THEME_ENABLED=true
```

```bash
docker compose up -d --build
```

Migrations run at startup. Creating real subscriptions needs a Remnawave panel. To look at the screens without a panel
or a database, start a chat with your test bot and send yourself the preview:

```bash
uv sync --group dev
uv run python -m scripts.preview_screens --to <your telegram id> --lang en
```

Animated icons are shown only if the account that owns the bot has Telegram Premium; otherwise the bot falls back to
regular emoji. The add-on is off until `LOCATION_ADDON_ENABLED`, `LOCATION_ADDON_SQUAD_UUID` and
`LOCATION_ADDON_NODE_UUID` are set.

## Tests

```bash
uv sync --group dev
uv run ruff check .
uv run ruff format --check .
uv run pytest -m "not postgres"
```

Locking, constraint and migration tests need a real PostgreSQL:

```bash
make pg-test-up
make test-postgres
make pg-test-down
```

CI runs the linter, both test groups and a dependency audit. Nothing is built, published or deployed from this
repository.

## License

MIT with the Commons Clause, © Fr1ngg, unchanged from upstream: see [LICENSE](LICENSE). The Commons Clause does not
allow selling the software, so this is source-available code rather than an OSI-approved open source license.
