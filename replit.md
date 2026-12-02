# Telegram Channel Copier

Copies new posts from several public Telegram channels to one destination, using an inline-button menu to manage channels and removing each source's identity before publishing.

## Run & Operate

- `pnpm --filter @workspace/api-server run dev` — run the API server (port 5000)
- `python main.py` — run the Telegram channel copier (port from `PORT`, default `8080`)
- `python -m unittest discover -s tests -v` — run Python unit tests
- `pnpm run typecheck` — full typecheck across all packages
- `pnpm run build` — typecheck + build all packages
- `pnpm --filter @workspace/api-spec run codegen` — regenerate API hooks and Zod schemas from the OpenAPI spec
- `pnpm --filter @workspace/db run push` — push DB schema changes (dev only)
- Required bot env: `BOT_TOKEN`, `DATABASE_URL`; choose the destination and source list from the private-chat button menu

## Stack

- Python 3.11+, aiohttp, asyncpg, HTTPX, BeautifulSoup, lxml
- pnpm workspaces, Node.js 24, TypeScript 5.9 (shared workspace services)
- API: Express 5
- DB: PostgreSQL + Drizzle ORM
- Validation: Zod (`zod/v4`), `drizzle-zod`
- API codegen: Orval (from OpenAPI spec)
- Build: esbuild (CJS bundle)

## Where things live

- `main.py` — multi-source scraper, cleanup, Bot API publishing, database cursors, and `/health`
- `telegram_admin.py` — private inline-button menu and admin-only channel management
- `tests/test_main.py` — cleanup and public-preview parser tests
- `requirements.txt` — Python runtime dependencies
- `.env.example` and `README.md` — runtime configuration and deployment instructions

## Architecture decisions

- Posts are sent as new Bot API messages, not forwards, so Telegram adds no “Forwarded from” header.
- The initial source message ID is stored without copying the existing backlog.
- The health handler returns a response without querying PostgreSQL.
- The destination and source list are managed through private-chat inline buttons; the bot verifies destination-admin and posting permissions.
- PostgreSQL and Telegram cannot share a transaction; a crash after posting but before saving the cursor can retry that single post.

## Product

The bot polls multiple public channels, removes each source's visible identity and related promotion, applies optional keyword filtering, and republishes new text/photo/video posts to one destination channel.

## User preferences

_Populate as you build — explicit user instructions worth remembering across sessions._

## Gotchas

_Populate as you build — sharp edges, "always run X before Y" rules._

## Pointers

- See the `pnpm-workspace` skill for workspace structure, TypeScript setup, and package details
