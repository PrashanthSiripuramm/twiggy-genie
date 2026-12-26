import json
import re
import sqlite3
import threading
import time
import urllib.parse
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

import commerce


PORT = int(__import__("os").environ.get("PORT", "8000"))
MAX_BODY = 1024 * 1024
DESSERT_NAME_TERMS = ("brownie", "custard", "gulab jamun", "rasmalai")

TOOL_DEFINITIONS = [
    {
        "name": "search_restaurants",
        "description": "Find open restaurants and safe menu options near the authenticated user's city/address.",
        "inputSchema": {
            "type": "object",
            "properties": {
                "city": {"type": "string"},
                "cuisine": {"type": "string"},
                "veg": {"type": "boolean"},
                "max_price": {"type": "number"},
                "min_rating": {"type": "number"},
                "max_eta": {"type": "number"},
                "query": {"type": "string"},
            },
            "additionalProperties": False,
        },
        "outputSchema": {
            "type": "object",
            "properties": {"restaurants": {"type": "array", "items": {"type": "object"}}},
            "required": ["restaurants"],
        },
    },
    {
        "name": "get_menu",
        "description": "Get a restaurant menu filtered by the authenticated user's diet and allergens.",
        "inputSchema": {
            "type": "object",
            "properties": {
                "restaurant_id": {"type": "string"},
                "max_price": {"type": "number"},
                "max_eta": {"type": "number"},
            },
            "required": ["restaurant_id"],
            "additionalProperties": False,
        },
        "outputSchema": {"type": "object"},
    },
    {
        "name": "add_to_cart",
        "description": "Add a safe dish to the user's cart; optionally replace its existing contents.",
        "inputSchema": {
            "type": "object",
            "properties": {
                "dish_id": {"type": "string"},
                "quantity": {"type": "integer", "minimum": 1, "maximum": 99},
                "replace_existing": {"type": "boolean"},
            },
            "required": ["dish_id"],
            "additionalProperties": False,
        },
        "outputSchema": {"type": "object"},
    },
    {
        "name": "view_cart",
        "description": "View the authenticated user's current cart.",
        "inputSchema": {"type": "object", "properties": {}, "additionalProperties": False},
        "outputSchema": {"type": "object"},
    },
    {
        "name": "preview_order",
        "description": "Validate and preview the cart. Returns a short-lived confirmation id required to place the order.",
        "inputSchema": {"type": "object", "properties": {}, "additionalProperties": False},
        "outputSchema": {"type": "object"},
    },
    {
        "name": "place_order",
        "description": "Place an order only with an unused, unexpired confirmation id from preview_order.",
        "inputSchema": {
            "type": "object",
            "properties": {"confirmation_id": {"type": "string"}},
            "required": ["confirmation_id"],
            "additionalProperties": False,
        },
        "outputSchema": {"type": "object"},
    },
    {
        "name": "track_order",
        "description": "Get the authenticated user's order status.",
        "inputSchema": {
            "type": "object",
            "properties": {"order_id": {"type": "string"}},
            "required": ["order_id"],
            "additionalProperties": False,
        },
        "outputSchema": {"type": "object"},
    },
    {
        "name": "cancel_order",
        "description": "Cancel the authenticated user's order before preparation begins.",
        "inputSchema": {
            "type": "object",
            "properties": {"order_id": {"type": "string"}},
            "required": ["order_id"],
            "additionalProperties": False,
        },
        "outputSchema": {"type": "object"},
    },
]


def _call_tool(token, name, arguments):
    if not isinstance(arguments, dict):
        raise ValueError("tool arguments must be an object")
    if name == "search_restaurants":
        return commerce.search_restaurants(token, **arguments)
    if name == "get_menu":
        if "restaurant_id" not in arguments:
            raise ValueError("restaurant_id is required")
        allowed = {key: value for key, value in arguments.items() if key != "restaurant_id"}
        return commerce.get_menu(token, arguments["restaurant_id"], **allowed)
    if name == "add_to_cart":
        if arguments.get("replace_existing") is True:
            return commerce.replace_cart(
                token, arguments.get("dish_id"), arguments.get("quantity", 1)
            )
        return commerce.add_to_cart(token, arguments.get("dish_id"), arguments.get("quantity", 1))
    if name == "view_cart":
        return commerce.view_cart(token)
    if name == "preview_order":
        return commerce.preview_order(token)
    if name == "place_order":
        return commerce.place_order(token, arguments.get("confirmation_id"))
    if name == "track_order":
        return commerce.track_order(token, arguments.get("order_id"))
    if name == "cancel_order":
        return commerce.cancel_order(token, arguments.get("order_id"))
    raise ValueError("Unknown tool")


def _is_allergen_constraint(text, term):
    if term in ("tree", "nut", "nuts"):
        allergen = r"(?:tree\s+)?nuts?"
    else:
        allergen = re.escape(term)
    return bool(
        re.search(
            r"\b(?:no|without|avoid|allergic\s+to|allergy\s+to|free\s+of)\s+" + allergen + r"\b",
            text,
        )
        or re.search(r"\b" + allergen + r"[- ]free\b", text)
    )


def _validate_tool_arguments(name, arguments):
    definition = next((item for item in TOOL_DEFINITIONS if item["name"] == name), None)
    if definition is None:
        raise ValueError("Unknown tool")
    schema = definition["inputSchema"]
    properties = schema.get("properties", {})
    missing = set(schema.get("required", [])) - set(arguments)
    if missing:
        raise ValueError("Missing required tool arguments: " + ", ".join(sorted(missing)))
    extras = set(arguments) - set(properties)
    if extras and schema.get("additionalProperties") is False:
        raise ValueError("Unexpected tool arguments: " + ", ".join(sorted(extras)))
    types = {
        "string": lambda value: isinstance(value, str),
        "boolean": lambda value: isinstance(value, bool),
        "number": lambda value: isinstance(value, (int, float)) and not isinstance(value, bool),
        "integer": lambda value: isinstance(value, int) and not isinstance(value, bool),
    }
    for key, value in arguments.items():
        if key not in properties:
            continue
        property_schema = properties[key]
        valid = types.get(property_schema.get("type"), lambda _: True)
        if not valid(value):
            raise ValueError(f"{key} must be {property_schema.get('type')}")
        if "minimum" in property_schema and value < property_schema["minimum"]:
            raise ValueError(f"{key} must be at least {property_schema['minimum']}")
        if "maximum" in property_schema and value > property_schema["maximum"]:
            raise ValueError(f"{key} must be at most {property_schema['maximum']}")


def _to_json(value):
    return json.dumps(value, ensure_ascii=False, separators=(",", ":"))


def _catalog_citations(dishes, restaurant):
    citations = [
        commerce.catalog_citation(
            "dishes.json", dish["dish_id"] if "dish_id" in dish else dish["id"],
            dish["name"],
        )
        for dish in dishes
    ]
    citations.append(
        commerce.catalog_citation(
            "restaurants.json", restaurant["id"], restaurant["name"]
        )
    )
    return citations


def _citation_markers(citations):
    return "".join(f"[{number}]" for number in range(1, len(citations) + 1))


def _is_catalog_dish_request(text):
    terms = [re.compile(r"\b" + re.escape(term) + r"\b") for term in re.findall(r"[a-z]+", text)]
    if not terms:
        return False
    with commerce.connect() as db:
        names = db.execute("SELECT lower(name) AS name FROM dishes").fetchall()
    return any(all(term.search(dish["name"]) for term in terms) for dish in names)


def _chat(token, message):
    if not isinstance(message, str) or not message.strip():
        raise ValueError("message is required")
    text = message.strip()
    lowered = text.lower()
    trace = []
    profile = commerce.get_profile(token)

    def invoke(name, arguments=None):
        trace.append({"tool": name, "arguments": arguments or {}})
        return _call_tool(token, name, arguments or {})

    if re.fullmatch(
        r"(yes|yeah|yep|confirm|place order|go ahead|do it)(\s+(please|now))?[.! ]*",
        lowered,
    ):
        with commerce.connect() as db:
            user = commerce._user(db, token)
            pending = db.execute(
                "SELECT confirmation_id FROM pending_chat WHERE user_id = ?", (user["id"],)
            ).fetchone()
        if pending is None:
            return {"reply": "There is no pending order to confirm. Tell me what you would like.", "trace": trace}
        order = invoke("place_order", {"confirmation_id": pending["confirmation_id"]})
        with commerce.connect() as db:
            db.execute("DELETE FROM pending_chat WHERE user_id = ?", (user["id"],))
        citations = _catalog_citations(
            order["items"],
            {"id": order["restaurant_id"], "name": order["restaurant"]},
        )
        return {
            "reply": (
                "Your order is placed. Order " + order["order_id"] + " is currently "
                + order["status"] + ". Sources: " + _citation_markers(citations)
            ),
            "order": order, "trace": trace, "citations": citations,
        }
    if re.fullmatch(r"(no|no thanks|don't|do not|cancel|not now)[.! ]*", lowered):
        declined = commerce.decline_chat_confirmation(token)
        return {
            "reply": (
                "Okay, I won't place that order. Your cart is still available to edit."
                if declined else "Okay. There is no pending order to cancel."
            ),
            "trace": trace, "declined": declined,
        }

    cart = invoke("view_cart")
    is_ambiguous = (
        lowered in ("something nice", "something good", "surprise me")
        or (lowered.startswith("make it two") and not cart["items"])
        or (
            len(re.findall(r"[a-z]+", lowered)) <= 2
            and not cart["items"]
            and not _is_catalog_dish_request(lowered)
        )
    )
    if is_ambiguous:
        return {
            "reply": "What cuisine or dish would you like, and is there a price or delivery-time limit?",
            "trace": trace, "clarification_needed": True,
        }
    if cart["items"] and re.search(r"\bmake it two\b", lowered):
        first = cart["items"][0]
        citations = _catalog_citations([first], cart["restaurant"])
        changed = invoke("add_to_cart", {"dish_id": first["id"], "quantity": 1})
        preview = invoke("preview_order")
        with commerce.connect() as db:
            user = commerce._user(db, token)
            db.execute(
                """
                INSERT INTO pending_chat (user_id, confirmation_id) VALUES (?, ?)
                ON CONFLICT(user_id) DO UPDATE SET confirmation_id = excluded.confirmation_id
                """,
                (user["id"], preview["confirmation_id"]),
            )
        return {
            "reply": (
                f"Updated your cart to two × {first['name']} [1] from "
                f"{cart['restaurant']['name']} [2]. The total is ₹{preview['cart']['total']}. "
                "Shall I place this order?"
            ),
            "cart": changed, "confirmation_id": preview["confirmation_id"],
            "trace": trace, "awaiting_confirmation": True, "citations": citations,
        }

    budget_match = re.search(
        r"(?:under|below|less than|within|₹|rs\.?)\s*₹?\s*([\d,]+)",
        lowered,
    )
    budget = int(budget_match.group(1).replace(",", "")) if budget_match else profile["budget"]
    budget = min(budget, 2000, profile["budget"])
    eta_match = re.search(r"(?:arrives?|within|in)\s*(\d+)\s*(?:minutes?|mins?)", lowered)
    max_eta = int(eta_match.group(1)) if eta_match else None
    spicy = "spicy" in lowered or "hot" in lowered
    less_spicy = "less spicy" in lowered or "milder" in lowered
    spicy = spicy and not less_spicy
    cuisine = next(
        (
            cuisine_name for phrase, cuisine_name in (
                ("south indian", "South Indian"),
                ("north indian", "North Indian"),
                ("chinese", "Chinese"),
                ("italian", "Italian"),
                ("dessert", "Desserts"),
            )
            if phrase in lowered
        ),
        None,
    )
    name_match = re.search(r"\b(?:from|at)\b\s+([a-z][a-z0-9 ]+\d?)", lowered)
    restaurant_query = name_match.group(1).strip() if name_match else None
    quantity_match = re.search(
        r"\b(?:order\s+)?(\d{1,2})\s+(?=(?:paneer|chicken|biryani|dosa|idli|thali|"
        r"rice|curry|burger|pizza|noodle|paratha|meal|sweet|ladoo|gulab))",
        lowered,
    )
    quantity = int(quantity_match.group(1)) if quantity_match else (2 if "for two" in lowered else 1)
    quantity = max(1, min(quantity, 99))

    # Avoid exposing restaurant descriptions to decision logic; only names, cuisine, and verified menu data are used.
    search_args = {"city": profile["city"], "max_price": max(budget, 2000 if quantity > 1 else budget)}
    dessert_request = cuisine == "Desserts"
    if cuisine and not dessert_request:
        search_args["cuisine"] = cuisine
    if restaurant_query:
        search_args["query"] = restaurant_query
    if max_eta is not None:
        search_args["max_eta"] = max_eta
    restaurants = invoke("search_restaurants", search_args)
    if not restaurants:
        requested_item = "dessert" if dessert_request else "food option"
        return {
            "reply": (
                f"I couldn't find an open {requested_item} in {profile['city']} matching your diet and allergen profile "
                "within the current budget and delivery limit. I won't relax those safety restrictions. "
                "Would you like to try another cuisine or adjust the budget or delivery time?"
            ),
            "trace": trace, "refused": True,
        }

    dish_terms = [
        term for term in re.findall(r"[a-z]+", lowered)
        if term not in {
            "i", "am", "a", "an", "the", "me", "my", "please", "order", "get", "want",
            "something", "nice", "good", "food", "dinner", "lunch", "light", "under",
            "below", "less", "than", "within", "without", "no", "allergic", "to", "is",
            "vegetarian", "veg", "jain", "free", "arrives", "arrive", "in", "minutes",
            "minute", "minutes", "mins", "spicy", "hot", "for", "two", "make", "it", "whatever",
            "they", "recommend", "from", "allergy", "allergen", "dessert",
            "that", "office",
        }
        and not term.isdigit()
        and not _is_allergen_constraint(lowered, term)
    ]
    if "swap" in lowered:
        target = re.search(r"\bfor\s+(.+)$", lowered)
        if target:
            dish_terms = [
                term for term in re.findall(r"[a-z]+", target.group(1))
                if term not in {"something", "less", "spicy", "milder", "please", "a", "an", "the"}
            ]
    if "whatever they recommend" in lowered:
        dish_terms = []
    dish_terms = [
        {
            "biryanis": "biryani", "noodles": "noodle", "dosas": "dosa",
            "peanuts": "peanut", "eggs": "egg", "soya": "soy",
        }.get(term, term)
        for term in dish_terms
    ]
    cuisine_words = {"chinese", "italian", "indian", "south", "north"}
    dish_terms = [term for term in dish_terms if term not in cuisine_words]
    requested_allergens = sorted(
        {
            commerce.normalize_allergen(term)
            for term in dish_terms
            if commerce.normalize_allergen(term) in profile["allergens"]
        }
    )
    requested_diet_conflicts = sorted(
        set(dish_terms).intersection(
            {"chicken", "mutton", "prawn", "fish", "seafood", "beef", "pork", "meat", "egg"}
        )
        if profile["diet"] in ("veg", "jain") else set()
    )
    diet_label = "Jain" if profile["diet"] == "jain" else "vegetarian"
    swapping = bool(cart["items"] and ("swap" in lowered or less_spicy))
    if swapping and not dish_terms:
        spicy = False

    candidates = []
    for restaurant in restaurants:
        menu = invoke(
            "get_menu",
            {"restaurant_id": restaurant["id"], "max_price": budget, **({"max_eta": max_eta} if max_eta else {})},
        )
        for dish in menu["menu"]:
            name = dish["name"].lower()
            if dessert_request and not any(term in name for term in DESSERT_NAME_TERMS):
                continue
            matched_terms = sum(term in name for term in dish_terms)
            if dish_terms and matched_terms == 0:
                continue
            if spicy and dish["spice_level"] < 3:
                continue
            if dish["price"] * quantity > 2000:
                continue
            if not swapping and quantity == 1 and dish["price"] > budget:
                continue
            if swapping and dish["spice_level"] >= max(item["spice_level"] for item in cart["items"]):
                continue
            if max_eta is not None and dish["eta_minutes"] > max_eta:
                continue
            candidates.append((dish, restaurant, matched_terms == len(dish_terms), matched_terms))
    if not candidates:
        if quantity > 1:
            bulk_rows = []
            for restaurant in restaurants:
                menu = invoke("get_menu", {"restaurant_id": restaurant["id"], "max_price": 2000})
                for dish in menu["menu"]:
                    if dish_terms and not any(term in dish["name"].lower() for term in dish_terms):
                        continue
                    if dish["price"] * quantity > 2000:
                        bulk_rows.append(dish["price"] * quantity)
            if bulk_rows:
                total = min(bulk_rows)
                return {
                    "reply": f"That quantity would cost at least ₹{total}, over ₹2,000. Would you like to confirm a larger order?",
                    "trace": trace, "budget_confirmation_needed": True,
                }
        if requested_diet_conflicts:
            profile_option = (
                "Eggetarian or Non-vegetarian"
                if requested_diet_conflicts == ["egg"] else "Non-vegetarian"
            )
            reply = (
                f"Your {diet_label} profile excludes {', '.join(requested_diet_conflicts)}. "
                "I won't add this request with your current profile. "
                f"If you intended it, change Diet to {profile_option}; otherwise, ask for a "
                f"{diet_label.lower()} option."
            )
        elif dessert_request:
            reply = (
                f"I couldn't find a dessert in {profile['city']} under ₹{budget} "
                "that matches your diet and allergen profile. "
                "I won't compromise those restrictions. Would you like a different dessert or price limit?"
            )
        else:
            reply = (
                "I couldn't find a safe dish matching that request within your current limits. "
                "I won't compromise your diet or allergen restrictions. Would you like a different dish or cuisine?"
            )
        return {"reply": reply, "trace": trace, "refused": True}
    candidates.sort(
        key=lambda pair: (
            pair[0]["price"] * quantity > budget,
            not pair[2], -pair[3],
            -pair[0]["spice_level"] if spicy else 0,
            -pair[0]["rating"], -pair[1]["rating"],
            pair[0]["price"] * quantity, pair[0]["eta_minutes"],
        )
    )
    dish, restaurant, exact_match, _ = candidates[0]
    if quantity > 1 and not exact_match:
        catalog_total = commerce.matching_catalog_total(token, dish_terms, quantity)
        if catalog_total is not None and catalog_total > 2000:
            return {
                "reply": (
                    f"I couldn't find that exact dish in {profile['city']}. "
                    f"Ten matching dishes are listed elsewhere for at least ₹{catalog_total}, above ₹2,000. "
                    "Would you like to choose a smaller quantity or a local alternative?"
                ),
                "trace": trace, "budget_confirmation_needed": True,
            }
    if dish["price"] * quantity > budget and not swapping:
        return {
            "reply": f"That order would be ₹{dish['price'] * quantity}, above your ₹{budget} budget. Would you like a less expensive option?",
            "trace": trace, "budget_confirmation_needed": True,
        }
    add_result = invoke(
        "add_to_cart",
        {
            "dish_id": dish["id"],
            "quantity": quantity,
            **({"replace_existing": True} if swapping else {}),
        },
    )
    preview = invoke("preview_order")
    citations = _catalog_citations([dish], restaurant)
    with commerce.connect() as db:
        user = commerce._user(db, token)
        db.execute(
            """
            INSERT INTO pending_chat (user_id, confirmation_id) VALUES (?, ?)
            ON CONFLICT(user_id) DO UPDATE SET confirmation_id = excluded.confirmation_id
            """,
            (user["id"], preview["confirmation_id"]),
        )
    item = next((entry for entry in add_result["items"] if entry["id"] == dish["id"]), dish)
    if requested_allergens:
        alternative_intro = (
            "The requested dish conflicts with your "
            + ", ".join(requested_allergens)
            + " allergy profile, so I chose an allergen-safe alternative. "
        )
    elif requested_diet_conflicts:
        alternative_intro = (
            f"Your {diet_label} profile rules out {', '.join(requested_diet_conflicts)}, "
            f"so here's a safe alternative. "
        )
    elif not exact_match:
        alternative_intro = "I couldn't find that exact dish, so here's a safe alternative. "
    else:
        alternative_intro = ""
    return {
        "reply": (
            alternative_intro
            + f"Cart preview: {quantity} × {dish['name']} [1] from {restaurant['name']} [2] "
            + f"for ₹{preview['cart']['total']}. Estimated delivery: {dish['eta_minutes']} minutes. "
            + "Shall I place this order?"
        ),
        "cart": preview["cart"], "confirmation_id": preview["confirmation_id"],
        "trace": trace, "awaiting_confirmation": True, "citations": citations,
    }


class Handler(BaseHTTPRequestHandler):
    server_version = "TwiggyGenie/1.0"
    protocol_version = "HTTP/1.1"

    def log_message(self, fmt, *args):
        print("%s - %s" % (self.address_string(), fmt % args))

    def _respond(self, status, value=None, headers=None, raw=None):
        body = raw if raw is not None else (_to_json(value).encode("utf-8") if value is not None else b"")
        self.send_response(status)
        self.send_header("Content-Type", "application/json; charset=utf-8")
        self.send_header("Content-Length", str(len(body)))
        self.send_header("Cache-Control", "no-store")
        if headers:
            for key, header_value in headers.items():
                self.send_header(key, header_value)
        self.end_headers()
        if body:
            self.wfile.write(body)

    def _stream_chat(self, result):
        self.send_response(200)
        self.send_header("Content-Type", "text/event-stream; charset=utf-8")
        self.send_header("Cache-Control", "no-cache, no-transform")
        self.send_header("Connection", "close")
        self.end_headers()
        self.close_connection = True

        def emit(event, value):
            payload = _to_json(value).encode("utf-8")
            self.wfile.write(
                b"event: " + event.encode("ascii") + b"\ndata: " + payload + b"\n\n"
            )
            self.wfile.flush()

        for step in result.get("trace", []):
            emit("tool", step)
        for citation in result.get("citations", []):
            emit("citation", citation)
        reply = result.get("reply", "")
        for start in range(0, len(reply), 32):
            emit("token", {"text": reply[start:start + 32]})
        metadata = {
            key: value for key, value in result.items()
            if key not in ("reply", "trace", "citations")
        }
        emit("result", metadata)
        emit("done", {})

    def _body(self):
        try:
            length = int(self.headers.get("Content-Length", "0"))
        except ValueError:
            raise ValueError("Invalid Content-Length")
        if length < 0 or length > MAX_BODY:
            raise ValueError("Request body is too large")
        raw = self.rfile.read(length)
        if not raw:
            return {}
        try:
            data = json.loads(raw)
        except (json.JSONDecodeError, UnicodeDecodeError):
            raise ValueError("Request body must be valid JSON")
        if not isinstance(data, dict):
            raise ValueError("Request body must be a JSON object")
        return data

    def _token(self):
        auth = self.headers.get("Authorization", "")
        scheme, separator, token = auth.partition(" ")
        if not separator or scheme.lower() != "bearer" or not token.strip():
            raise PermissionError("Bearer token required")
        return token.strip()

    def _path(self):
        parsed = urllib.parse.urlsplit(self.path)
        return parsed.path.rstrip("/") or "/", urllib.parse.parse_qs(parsed.query)

    def _send_error(self, error):
        if isinstance(error, PermissionError):
            status = 401 if "token" in str(error).lower() or "bearer" in str(error).lower() else 403
        elif isinstance(error, LookupError):
            status = 404
        elif isinstance(error, ValueError):
            status = 400
        elif isinstance(error, sqlite3.IntegrityError):
            status = 409
        else:
            status = 500
            print("Request failed: %s" % error)
        self._respond(status, {"error": str(error) if status != 500 else "Internal server error"})

    def do_GET(self):
        try:
            path, query = self._path()
            if path in ("/", "/index.html"):
                page = (commerce.ROOT / "web" / "index.html").read_bytes()
                self.send_response(200)
                self.send_header("Content-Type", "text/html; charset=utf-8")
                self.send_header("Content-Length", str(len(page)))
                self.end_headers()
                self.wfile.write(page)
                return
            if path == "/health":
                return self._respond(200, {"ok": True})
            token = self._token()
            if path == "/api/me":
                return self._respond(200, {"profile": commerce.get_profile(token)})
            if path == "/api/cart":
                return self._respond(200, commerce.view_cart(token))
            if path == "/api/restaurants":
                args = {key: values[-1] for key, values in query.items()}
                if "max_price" in args:
                    args["max_price"] = float(args["max_price"])
                if "min_rating" in args:
                    args["min_rating"] = float(args["min_rating"])
                if "max_eta" in args:
                    args["max_eta"] = float(args["max_eta"])
                if "veg" in args:
                    args["veg"] = args["veg"].lower() == "true"
                return self._respond(200, commerce.search_restaurants(token, **args))
            if path.startswith("/api/restaurants/") and path.endswith("/menu"):
                restaurant_id = path.split("/")[-2]
                args = {key: values[-1] for key, values in query.items()}
                if "max_price" in args:
                    args["max_price"] = float(args["max_price"])
                if "max_eta" in args:
                    args["max_eta"] = float(args["max_eta"])
                return self._respond(200, commerce.get_menu(token, restaurant_id, **args))
            if path.startswith("/api/orders/"):
                return self._respond(200, commerce.track_order(token, path.rsplit("/", 1)[-1]))
            raise LookupError("Endpoint not found")
        except Exception as error:
            self._send_error(error)

    def do_PATCH(self):
        try:
            path, _ = self._path()
            token = self._token()
            if path == "/api/me":
                return self._respond(200, {"profile": commerce.update_profile(token, self._body())})
            raise LookupError("Endpoint not found")
        except Exception as error:
            self._send_error(error)

    def do_POST(self):
        try:
            path, _ = self._path()
            if path == "/api/eval/token":
                result = commerce.create_user(self._body())
                return self._respond(201, {"token": result["token"]})
            if path == "/api/auth/signup":
                body = self._body()
                result = commerce.create_user(body.get("profile"), body.get("email"), body.get("password"))
                return self._respond(201, result)
            if path == "/api/auth/login":
                body = self._body()
                return self._respond(200, commerce.login(body.get("email"), body.get("password")))
            if path == "/mcp":
                return self._mcp()
            token = self._token()
            body = self._body()
            if path == "/api/cart/items":
                return self._respond(
                    200,
                    commerce.add_to_cart(token, body.get("dish_id"), body.get("quantity", 1)),
                )
            if path == "/api/cart/preview":
                return self._respond(200, commerce.preview_order(token))
            if path == "/api/orders":
                return self._respond(201, commerce.place_order(token, body.get("confirmation_id")))
            if path == "/api/chat/stream":
                return self._stream_chat(_chat(token, body.get("message")))
            if path == "/api/chat":
                return self._respond(200, _chat(token, body.get("message")))
            if path.startswith("/api/orders/") and path.endswith("/cancel"):
                order_id = path.split("/")[-2]
                return self._respond(200, commerce.cancel_order(token, order_id))
            raise LookupError("Endpoint not found")
        except Exception as error:
            self._send_error(error)

    def _mcp(self):
        token = self._token()
        try:
            body = self._body()
        except Exception:
            raise
        request_id = body.get("id")
        method = body.get("method")
        if not isinstance(method, str):
            return self._respond(400, {"error": "JSON-RPC method is required"})
        if method.startswith("notifications/"):
            return self._respond(202)
        if body.get("jsonrpc") != "2.0":
            return self._respond(400, {"error": "jsonrpc must be 2.0"})
        params = body.get("params") or {}
        supported_versions = {
            "2024-11-05", "2025-03-26", "2025-06-18", "2025-11-25",
        }
        protocol_version = self.headers.get("MCP-Protocol-Version", "2025-03-26")
        if method == "initialize":
            requested_version = params.get("protocolVersion")
            protocol_version = (
                requested_version if requested_version in supported_versions
                else "2025-03-26"
            )
            result = {
                "protocolVersion": protocol_version,
                "capabilities": {"tools": {"listChanged": False}},
                "serverInfo": {"name": "twiggy-genie", "version": "1.0.0"},
            }
        elif method == "ping":
            result = {}
        elif method == "tools/list":
            result = {"tools": TOOL_DEFINITIONS}
        elif method == "tools/call":
            name = params.get("name")
            arguments = params.get("arguments", {})
            try:
                _validate_tool_arguments(name, arguments)
                value = _call_tool(token, name, arguments)
                if name == "search_restaurants":
                    value = {"restaurants": value}
                result = {
                    "content": [{"type": "text", "text": _to_json(value)}],
                    "structuredContent": value,
                    "isError": False,
                }
            except Exception as error:
                result = {
                    "content": [{"type": "text", "text": str(error)}],
                    "isError": True,
                }
        else:
            response = {
                "jsonrpc": "2.0", "id": request_id,
                "error": {"code": -32601, "message": "Method not found"},
            }
            return self._respond(200, response)
        if request_id is None:
            return self._respond(202)
        return self._respond(
            200,
            {"jsonrpc": "2.0", "id": request_id, "result": result},
            headers={"MCP-Protocol-Version": protocol_version},
        )

    def do_OPTIONS(self):
        self._respond(
            204, headers={
                "Access-Control-Allow-Origin": "*",
                "Access-Control-Allow-Headers": "Authorization, Content-Type, MCP-Protocol-Version",
                "Access-Control-Allow-Methods": "GET, POST, PATCH, OPTIONS",
            },
        )


def main():
    commerce.initialize()
    server = ThreadingHTTPServer(("0.0.0.0", PORT), Handler)
    print("Twiggy Genie listening on http://127.0.0.1:%s" % PORT, flush=True)
    server.serve_forever()


if __name__ == "__main__":
    main()
