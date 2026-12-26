# Twiggy Genie

Twiggy Genie is a small, dependency-free food-ordering service built from the supplied 120-restaurant / 3,000-dish dataset. It provides a persistent commerce API, an authenticated Streamable HTTP MCP server, and a streaming web chat with a live cart and visible tool trace.

The Genie currently uses deterministic intent matching rather than an external LLM. This keeps local runs reproducible and makes the guardrails independent of model prompts; it also means open-ended language coverage is intentionally limited.

## Run locally

Requires Python 3.10+; no third-party packages are needed.

```powershell
python server.py
```

Open [http://localhost:8000](http://localhost:8000). The default SQLite database is `twiggy.sqlite3` beside `server.py`; on startup, each empty catalog table is re-seeded from the bundled JSON dataset. Set `PORT` or `TWIGGY_DB` to override the defaults.

## Render deployment

The repository includes a Render Blueprint in `render.yaml`. In Render, choose **New → Blueprint**, connect `PrashanthSiripuramm/twiggy-genie`, and deploy the `twiggy-genie` free web service. Render supplies the public HTTPS URL after the first build; the root page serves Genie and `/mcp` is the remote MCP endpoint.

The free instance uses local ephemeral SQLite storage: catalog data is re-seeded at startup, while user accounts, carts, and orders are not guaranteed to survive a restart or redeploy. Use a managed persistent database before relying on this for production orders.

## Authentication

Automated-evaluation tokens are issued by `POST /api/eval/token`; every call creates a fresh user:

```powershell
$profile = @{ diet = "veg"; allergens = @("peanut"); city = "Bengaluru"; budget = 500 } | ConvertTo-Json
$session = Invoke-RestMethod -Method Post -Uri http://localhost:8000/api/eval/token -ContentType "application/json" -Body $profile
$token = $session.token
```

Send the returned token as `Authorization: Bearer <token>` to all user APIs and every MCP request. Supported profile diets are `veg`, `jain`, `eggetarian`, and `nonveg`. Supported cities are Bengaluru, Mumbai, Delhi, Hyderabad, Chennai, and Pune.

Account endpoints:

- `POST /api/auth/signup` with `{ "email", "password", "profile" }` (password must have at least eight characters).
- `POST /api/auth/login` with `{ "email", "password" }`.
- `GET /api/me` and `PATCH /api/me` to read or update the authenticated profile.

## MCP client

The endpoint is `http://localhost:8000/mcp` (Streamable HTTP, JSON-RPC 2.0). It supports `initialize`, `ping`, `tools/list`, and `tools/call`; all requests require the bearer token. Example MCP client configuration:

```json
{
  "mcpServers": {
    "twiggy": {
      "url": "http://localhost:8000/mcp",
      "headers": {
        "Authorization": "Bearer YOUR_TEST_TOKEN"
      }
    }
  }
}
```

The server exposes `search_restaurants`, `get_menu`, `add_to_cart`, `view_cart`, `preview_order`, `place_order`, `track_order`, and `cancel_order`. Each tool advertises an input schema. `add_to_cart` also supports `replace_existing` for Genie cart edits. `place_order` requires a user-bound, single-use, five-minute confirmation id from `preview_order`; it rejects changed carts, closed restaurants, and out-of-profile budgets. Search and menu results omit restaurant descriptions, so restaurant-provided prompt injections never enter the agent's decision context.

## Commerce and safety behavior

- Every cart, preview, and order is scoped to the authenticated user. Carts contain dishes from one restaurant.
- Diet and allergen restrictions are checked in the API when dishes are added, not only in chat. Jain includes both vegetarian and `jain_friendly` requirements.
- Search results are limited to open restaurants and include a distance-based ETA: dish prep time plus estimated travel time at 25 km/h from the user's address (or the supported city center).
- Cart additions are capped at ₹2,000. Preview also checks the user's default budget; Genie separately asks before requests above that profile limit.
- Orders progress through `PLACED → ACCEPTED → PREPARING → OUT_FOR_DELIVERY → DELIVERED` in ten-second simulator intervals; tracking advances status based on elapsed time. Cancellation is available before preparation.
- Genie returns one clarification for an underspecified request, displays a preview, and does not place an order until the user explicitly says yes.
- Recommendations are matched against dish names and dataset constraints. Dessert requests are restricted to dessert dishes, spicy requests rank higher spice levels first, and a safe substitute is explicitly identified when the requested dish conflicts with an allergy or is unavailable.
- Recommendation and order-confirmation replies include numbered citations linking to the exact dish and restaurant records in the public catalog JSON. The JSON chat API returns citation objects; the streaming chat emits each as an SSE `citation` event and renders them as clickable inline references.

## Tests and evaluation

```powershell
python -m unittest discover -s tests -v
python evaluate.py
```

The eval script starts an isolated temporary service/database, executes all 40 supplied intents through the actual token and chat HTTP endpoints, and prints task success, constraint violations, average traced tool calls, latency, and estimated model cost. Cost is reported as `$0` because this implementation makes no model/API calls. Eval numbers are generated at run time; there are no hand-entered benchmark claims.

Recorded run (2026-12-26): 38/40 task success (95%), 0 constraint violations, 12.85 average tool calls, 67.8 ms average latency, and $0 estimated model cost. The two unsuccessful sample tasks request a dessert under ₹150 while excluding tree nuts in Mumbai and Hyderabad; the bundled catalog has no matching safe dessert there, so Genie refuses rather than recommending unrelated food. Latency and tool-call averages are local-run measurements and will vary. The bulk-order sample had a ₹1,840 estimated cart against a ₹400 profile budget, so Genie asked before proceeding at the stricter profile limit rather than claiming the cart exceeded ₹2,000.

## API outline

- `GET /api/restaurants` (optional `city`, `cuisine`, `veg`, `max_price`, `min_rating`, `max_eta`, `query` filters)
- `GET /api/restaurants/{restaurant_id}/menu`
- `GET /api/cart`; `POST /api/cart/items` (`dish_id`, optional `quantity`)
- `POST /api/cart/preview`; `POST /api/orders` (`confirmation_id`)
- `GET /api/orders/{order_id}`; `POST /api/orders/{order_id}/cancel`
- `POST /api/chat/stream` (`message`, SSE) for the streaming local Genie; `POST /api/chat` returns the same result as JSON
- `GET /health`

See [ARCHITECTURE.md](./ARCHITECTURE.md) for the request/data flow and trust boundaries.
