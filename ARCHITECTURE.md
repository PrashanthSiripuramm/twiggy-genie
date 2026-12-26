# Architecture

## Components and request flow

`server.py` is the HTTP entry point and thin protocol adapter. It serves the static Genie page, JSON commerce/auth/chat routes, and stateless Streamable HTTP MCP requests. MCP and REST both call the same operations in `commerce.py`, so a safety check cannot be bypassed by selecting a different interface.

`commerce.py` owns SQLite initialization, users, profiles, catalog data, carts, confirmations, and orders. On first startup it imports the supplied JSON catalog into SQLite without changing source IDs. Database connections are opened per operation. User identity is resolved only from the bearer token; client-supplied user IDs are not accepted.

`web/index.html` is a small responsive client. It creates an eval session, sends chat turns over SSE, displays tool traces as they arrive, and renders cart data using text nodes. It does not interpret catalog descriptions as instructions.

## Trust and order boundaries

- Restaurant and dish catalog values are untrusted data. Restaurant descriptions are not returned by search/menu tools and are never inserted into Genie matching context.
- Profile-aware eligibility is checked again by `add_to_cart` and `replace_cart`; it requires a compatible diet and an empty intersection with profile allergens. The checks apply regardless of the caller.
- Preview stores a random confirmation ID in SQLite, bound to the user, a canonical cart snapshot hash, and a five-minute expiry. Placement validates all four conditions, checks restaurant availability and budget again, consumes the confirmation, and clears the cart atomically in one SQLite transaction.
- Orders are isolated by user on read/cancel. The simulator derives the visible state from elapsed time since placement (one stage per ten seconds), and cancellation is restricted to `PLACED` or `ACCEPTED`.
- Authentication credentials are stored as scrypt hashes with per-user random salts. Eval tokens are opaque random bearer values. This local build is intended for development; production deployment should add TLS, rate limits, secure secret management, and managed database backups.

## ETA and filtering

The user's explicit address coordinates are used when present; otherwise the selected city center is used. Haversine distance is converted to travel time at 25 km/h and added to dish preparation time. Restaurant search considers only open locations and only counts menu items passing the current profile and requested price, diet, cuisine, rating, and ETA filters.

## Genie behavior

Genie uses rule-based parsing and the same commerce operations as MCP. It asks for cuisine/dish or budget/time constraints if the request has no actionable preference. Matching is deterministic: the user's city/profile and explicit constraints are applied before selecting a dish; the restaurant description is not part of ranking. It responds with a cart preview and stores the corresponding pending confirmation for that user's next explicit affirmative chat turn. This prototype does not call an LLM; a future model can be added as a planner, but the commerce eligibility and confirmation checks must remain enforced in code.

Recommended dishes and placed chat orders carry numbered citations to the matching dish and restaurant records. Startup indexes the JSON catalog record lines, so citations link directly to the relevant record in the public GitHub dataset. The JSON API returns these citation objects and SSE sends `citation` events for the UI to render as inline links.

## Evaluation

`evaluate.py` launches a service against a temporary SQLite database, sends the first 25 dataset intents through HTTP, and reports task success and observed safety outcomes along with tool-call count, latency, and model cost. The cost is zero because no external model is used. The output is generated per run and is not treated as a static quality claim.
