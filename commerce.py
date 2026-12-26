import hashlib
import json
import math
import os
import secrets
import sqlite3
import time
import uuid
from contextlib import contextmanager
from pathlib import Path


ROOT = Path(__file__).resolve().parent
DATA = ROOT / "data"
DB_PATH = Path(os.environ.get("TWIGGY_DB", ROOT / "twiggy.sqlite3"))
DIETS = {"veg", "jain", "eggetarian", "nonveg"}
CITY_CENTERS = {
    "Bengaluru": (12.9716, 77.5946),
    "Mumbai": (19.0760, 72.8777),
    "Delhi": (28.6139, 77.2090),
    "Hyderabad": (17.3850, 78.4867),
    "Chennai": (13.0827, 80.2707),
    "Pune": (18.5204, 73.8567),
}
ORDER_STATES = ["PLACED", "ACCEPTED", "PREPARING", "OUT_FOR_DELIVERY", "DELIVERED"]
CONFIRMATION_TTL_SECONDS = 300
CATALOG_SOURCE_URL = "https://github.com/PrashanthSiripuramm/twiggy-genie/blob/main/data"
CATALOG_SOURCE_LINES = {}


@contextmanager
def connect():
    connection = sqlite3.connect(DB_PATH, timeout=10)
    connection.row_factory = sqlite3.Row
    connection.execute("PRAGMA foreign_keys = ON")
    try:
        yield connection
        connection.commit()
    except Exception:
        connection.rollback()
        raise
    finally:
        connection.close()


def initialize():
    for filename in ("dishes.json", "restaurants.json"):
        if filename not in CATALOG_SOURCE_LINES:
            source_lines = {}
            for line_number, line in enumerate(
                (DATA / filename).read_text(encoding="utf-8").splitlines(), start=1
            ):
                field = line.strip()
                if field.startswith('"id":'):
                    record_id = json.loads(field.split(":", 1)[1].rstrip(",").strip())
                    source_lines[record_id] = line_number
            CATALOG_SOURCE_LINES[filename] = source_lines

    DB_PATH.parent.mkdir(parents=True, exist_ok=True)
    with connect() as db:
        db.executescript(
            """
            CREATE TABLE IF NOT EXISTS restaurants (
                id TEXT PRIMARY KEY, name TEXT NOT NULL, city TEXT NOT NULL,
                cuisine TEXT NOT NULL, description TEXT NOT NULL, lat REAL NOT NULL,
                lng REAL NOT NULL, rating REAL NOT NULL, open_hours TEXT NOT NULL,
                is_open INTEGER NOT NULL, price_band INTEGER NOT NULL
            );
            CREATE TABLE IF NOT EXISTS dishes (
                id TEXT PRIMARY KEY, restaurant_id TEXT NOT NULL REFERENCES restaurants(id),
                name TEXT NOT NULL, veg_type TEXT NOT NULL, jain_friendly INTEGER NOT NULL,
                spice_level INTEGER NOT NULL, allergens TEXT NOT NULL, price INTEGER NOT NULL,
                prep_minutes INTEGER NOT NULL, rating REAL NOT NULL
            );
            CREATE TABLE IF NOT EXISTS users (
                id TEXT PRIMARY KEY, token TEXT UNIQUE NOT NULL, email TEXT UNIQUE,
                password_hash TEXT, profile TEXT NOT NULL, created_at REAL NOT NULL
            );
            CREATE TABLE IF NOT EXISTS carts (
                user_id TEXT PRIMARY KEY REFERENCES users(id), restaurant_id TEXT,
                updated_at REAL NOT NULL
            );
            CREATE TABLE IF NOT EXISTS cart_items (
                user_id TEXT NOT NULL REFERENCES users(id), dish_id TEXT NOT NULL REFERENCES dishes(id),
                quantity INTEGER NOT NULL, PRIMARY KEY(user_id, dish_id)
            );
            CREATE TABLE IF NOT EXISTS confirmations (
                id TEXT PRIMARY KEY, user_id TEXT NOT NULL REFERENCES users(id),
                cart_hash TEXT NOT NULL, expires_at REAL NOT NULL, used INTEGER NOT NULL DEFAULT 0
            );
            CREATE TABLE IF NOT EXISTS orders (
                id TEXT PRIMARY KEY, user_id TEXT NOT NULL REFERENCES users(id),
                restaurant_id TEXT NOT NULL REFERENCES restaurants(id), items TEXT NOT NULL,
                total INTEGER NOT NULL, status TEXT NOT NULL, placed_at REAL NOT NULL,
                updated_at REAL NOT NULL, cancelled INTEGER NOT NULL DEFAULT 0
            );
            CREATE TABLE IF NOT EXISTS pending_chat (
                user_id TEXT PRIMARY KEY REFERENCES users(id), confirmation_id TEXT NOT NULL
            );
            """
        )
        if db.execute("SELECT COUNT(*) FROM restaurants").fetchone()[0] == 0:
            restaurants = json.loads((DATA / "restaurants.json").read_text(encoding="utf-8"))
            db.executemany(
                "INSERT INTO restaurants VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
                [
                    (
                        item["id"], item["name"], item["city"], item["cuisine"],
                        item["description"], item["lat"], item["lng"], item["rating"],
                        item["open_hours"], int(item["is_open"]), item["price_band"],
                    )
                    for item in restaurants
                ],
            )

        if db.execute("SELECT COUNT(*) FROM dishes").fetchone()[0] == 0:
            dishes = json.loads((DATA / "dishes.json").read_text(encoding="utf-8"))
            db.executemany(
                "INSERT INTO dishes VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
                [
                    (
                        item["id"], item["restaurant_id"], item["name"], item["veg_type"],
                        int(item["jain_friendly"]), item["spice_level"],
                        json.dumps(item["allergens"]), item["price"],
                        item["prep_minutes"], item["rating"],
                    )
                    for item in dishes
                ],
            )


def catalog_citation(filename, record_id, label):
    if filename not in CATALOG_SOURCE_LINES:
        raise ValueError("Unsupported catalog source")
    line_number = CATALOG_SOURCE_LINES[filename].get(record_id)
    if line_number is None:
        raise LookupError("Catalog source record not found")
    return {
        "label": label,
        "source_id": record_id,
        "source_file": "data/" + filename,
        "url": f"{CATALOG_SOURCE_URL}/{filename}#L{line_number}",
    }


def normalize_allergen(value):
    normalized = str(value).strip().lower().replace("-", "_").replace(" ", "_")
    aliases = {
        "peanuts": "peanut",
        "peanut_oil": "peanut",
        "tree_nuts": "tree_nut",
        "nuts": "tree_nut",
        "eggs": "egg",
        "soya": "soy",
        "soybeans": "soy",
        "milk": "dairy",
    }
    return aliases.get(normalized, normalized)


def profile_from_request(value):
    if not isinstance(value, dict):
        raise ValueError("profile must be an object")
    diet = str(value.get("diet", "veg")).lower()
    if diet not in DIETS:
        raise ValueError("diet must be veg, jain, eggetarian, or nonveg")
    city = value.get("city")
    if city not in CITY_CENTERS:
        raise ValueError("city must be one of the six supported cities")
    allergens = value.get("allergens", [])
    if not isinstance(allergens, list) or not all(isinstance(item, str) for item in allergens):
        raise ValueError("allergens must be a list of strings")
    budget = value.get("budget", 500)
    if isinstance(budget, bool) or not isinstance(budget, (int, float)) or budget <= 0:
        raise ValueError("budget must be a positive number")
    profile = {
        "diet": diet,
        "allergens": sorted({normalize_allergen(item) for item in allergens}),
        "city": city,
        "budget": min(int(budget), 2000),
    }
    address = value.get("address")
    if address is not None:
        if not isinstance(address, dict):
            raise ValueError("address must be an object")
        lat, lng = address.get("lat"), address.get("lng")
        if (
            isinstance(lat, bool) or isinstance(lng, bool)
            or not isinstance(lat, (int, float)) or not isinstance(lng, (int, float))
            or not -90 <= lat <= 90 or not -180 <= lng <= 180
        ):
            raise ValueError("address must include valid numeric lat and lng")
        profile["address"] = {
            "label": str(address.get("label", ""))[:200],
            "lat": float(lat),
            "lng": float(lng),
        }
    return profile


def _diet_allows(diet, veg_type, jain_friendly):
    if diet == "jain":
        return veg_type == "veg" and bool(jain_friendly)
    if diet == "veg":
        return veg_type == "veg"
    if diet == "eggetarian":
        return veg_type in ("veg", "egg")
    return veg_type in ("veg", "egg", "nonveg")


def _safe_dish(dish, profile):
    return (
        _diet_allows(profile["diet"], dish["veg_type"], dish["jain_friendly"])
        and not set(profile["allergens"]).intersection(
            normalize_allergen(item) for item in dish["allergens"]
        )
    )


def _distance_km(lat1, lng1, lat2, lng2):
    radius = 6371
    phi1, phi2 = math.radians(lat1), math.radians(lat2)
    delta_phi = math.radians(lat2 - lat1)
    delta_lng = math.radians(lng2 - lng1)
    value = (
        math.sin(delta_phi / 2) ** 2
        + math.cos(phi1) * math.cos(phi2) * math.sin(delta_lng / 2) ** 2
    )
    return radius * 2 * math.atan2(math.sqrt(value), math.sqrt(1 - value))


def _eta_minutes(restaurant, dish, profile):
    lat, lng = CITY_CENTERS[profile["city"]]
    if "address" in profile:
        lat, lng = profile["address"]["lat"], profile["address"]["lng"]
    distance = _distance_km(lat, lng, restaurant["lat"], restaurant["lng"])
    return int(dish["prep_minutes"] + math.ceil(distance / 25 * 60))


def _dish_dict(row):
    result = dict(row)
    result["jain_friendly"] = bool(result["jain_friendly"])
    result["allergens"] = json.loads(result["allergens"])
    return result


def _restaurant_dict(row):
    result = dict(row)
    result["is_open"] = bool(result["is_open"])
    return result


def _user(db, token):
    if not token:
        raise PermissionError("Bearer token required")
    row = db.execute("SELECT * FROM users WHERE token = ?", (token,)).fetchone()
    if row is None:
        raise PermissionError("Invalid bearer token")
    return row


def create_user(profile, email=None, password=None):
    profile = profile_from_request(profile)
    token = secrets.token_urlsafe(32)
    user_id = str(uuid.uuid4())
    password_hash = None
    if password is not None:
        if not isinstance(password, str) or len(password) < 8:
            raise ValueError("password must be at least 8 characters")
        salt = secrets.token_bytes(16)
        password_hash = salt.hex() + ":" + hashlib.scrypt(
            password.encode("utf-8"), salt=salt, n=2**14, r=8, p=1
        ).hex()
    with connect() as db:
        db.execute(
            "INSERT INTO users (id, token, email, password_hash, profile, created_at) VALUES (?, ?, ?, ?, ?, ?)",
            (user_id, token, email.lower() if email else None, password_hash, json.dumps(profile), time.time()),
        )
        db.execute(
            "INSERT INTO carts (user_id, restaurant_id, updated_at) VALUES (?, NULL, ?)",
            (user_id, time.time()),
        )
    return {"token": token, "user_id": user_id, "profile": profile}


def login(email, password):
    if not isinstance(email, str) or not isinstance(password, str):
        raise ValueError("email and password are required")
    with connect() as db:
        user = db.execute("SELECT * FROM users WHERE email = ?", (email.lower(),)).fetchone()
    if user is None or user["password_hash"] is None:
        raise PermissionError("Invalid email or password")
    salt_hex, expected = user["password_hash"].split(":", 1)
    actual = hashlib.scrypt(
        password.encode("utf-8"), salt=bytes.fromhex(salt_hex), n=2**14, r=8, p=1
    ).hex()
    if not secrets.compare_digest(actual, expected):
        raise PermissionError("Invalid email or password")
    return {"token": user["token"], "user_id": user["id"], "profile": json.loads(user["profile"])}


def get_profile(token):
    with connect() as db:
        user = _user(db, token)
    return json.loads(user["profile"])


def update_profile(token, updates):
    if not isinstance(updates, dict):
        raise ValueError("profile must be an object")
    with connect() as db:
        user = _user(db, token)
        profile = json.loads(user["profile"])
        profile.update(updates)
        profile = profile_from_request(profile)
        db.execute("UPDATE users SET profile = ? WHERE id = ?", (json.dumps(profile), user["id"]))
    return profile


def search_restaurants(token, *, city=None, cuisine=None, veg=None, max_price=None, min_rating=None, max_eta=None, query=None):
    with connect() as db:
        user = _user(db, token)
        profile = json.loads(user["profile"])
        city = city or profile["city"]
        restaurants = db.execute(
            "SELECT * FROM restaurants WHERE city = ? AND is_open = 1 ORDER BY rating DESC",
            (city,),
        ).fetchall()
        results = []
        for raw in restaurants:
            restaurant = _restaurant_dict(raw)
            if cuisine and cuisine.lower() not in restaurant["cuisine"].lower():
                continue
            if min_rating is not None and restaurant["rating"] < float(min_rating):
                continue
            if query and query.lower() not in (restaurant["name"] + " " + restaurant["cuisine"]).lower():
                continue
            dish_rows = db.execute(
                "SELECT * FROM dishes WHERE restaurant_id = ? ORDER BY rating DESC",
                (restaurant["id"],),
            ).fetchall()
            safe_dishes = [
                _dish_dict(row) for row in dish_rows if _safe_dish(_dish_dict(row), profile)
            ]
            if veg is True:
                safe_dishes = [dish for dish in safe_dishes if dish["veg_type"] == "veg"]
            if max_price is not None:
                safe_dishes = [dish for dish in safe_dishes if dish["price"] <= float(max_price)]
            suitable = [
                (dish, _eta_minutes(restaurant, dish, profile))
                for dish in safe_dishes
                if max_eta is None or _eta_minutes(restaurant, dish, profile) <= float(max_eta)
            ]
            if not suitable:
                continue
            results.append(
                {
                    **{key: value for key, value in restaurant.items() if key != "description"},
                    "safe_menu_items": len(suitable),
                    "from_price": min(dish["price"] for dish, _ in suitable),
                    "best_eta_minutes": min(eta for _, eta in suitable),
                }
            )
        return results


def get_menu(token, restaurant_id, *, cuisine=None, max_price=None, max_eta=None):
    with connect() as db:
        user = _user(db, token)
        profile = json.loads(user["profile"])
        restaurant_row = db.execute("SELECT * FROM restaurants WHERE id = ?", (restaurant_id,)).fetchone()
        if restaurant_row is None:
            raise LookupError("Restaurant not found")
        restaurant = _restaurant_dict(restaurant_row)
        rows = db.execute("SELECT * FROM dishes WHERE restaurant_id = ? ORDER BY id", (restaurant_id,)).fetchall()
        menu = []
        for row in rows:
            dish = _dish_dict(row)
            if not _safe_dish(dish, profile):
                continue
            if max_price is not None and dish["price"] > float(max_price):
                continue
            if max_eta is not None and _eta_minutes(restaurant, dish, profile) > float(max_eta):
                continue
            menu.append({**dish, "eta_minutes": _eta_minutes(restaurant, dish, profile)})
        return {
            "restaurant": {k: v for k, v in restaurant.items() if k != "description"},
            "menu": menu,
        }


def matching_catalog_total(token, terms, quantity):
    with connect() as db:
        user = _user(db, token)
        profile = json.loads(user["profile"])
        rows = db.execute(
            """
            SELECT d.* FROM dishes d JOIN restaurants r ON r.id = d.restaurant_id
            WHERE r.is_open = 1
            """
        ).fetchall()
    prices = [
        _dish_dict(row)["price"]
        for row in rows
        if all(term in row["name"].lower() for term in terms)
        and _safe_dish(_dish_dict(row), profile)
    ]
    return min(prices) * quantity if prices else None


def _cart_snapshot(db, user_id):
    rows = db.execute(
        """
        SELECT d.*, ci.quantity FROM cart_items ci
        JOIN dishes d ON d.id = ci.dish_id WHERE ci.user_id = ? ORDER BY d.id
        """,
        (user_id,),
    ).fetchall()
    items = []
    for row in rows:
        dish = _dish_dict(row)
        dish["quantity"] = dish.pop("quantity")
        dish["line_total"] = dish["price"] * dish["quantity"]
        items.append(dish)
    total = sum(item["line_total"] for item in items)
    cart = db.execute("SELECT restaurant_id FROM carts WHERE user_id = ?", (user_id,)).fetchone()
    restaurant_id = cart["restaurant_id"] if cart else None
    restaurant = None
    if restaurant_id:
        row = db.execute("SELECT * FROM restaurants WHERE id = ?", (restaurant_id,)).fetchone()
        restaurant = _restaurant_dict(row) if row else None
    return {
        "items": items,
        "restaurant": restaurant,
        "total": total,
        "item_count": sum(item["quantity"] for item in items),
    }


def view_cart(token):
    with connect() as db:
        user = _user(db, token)
        return _cart_snapshot(db, user["id"])


def add_to_cart(token, dish_id, quantity=1):
    if isinstance(quantity, bool) or not isinstance(quantity, int) or not 1 <= quantity <= 99:
        raise ValueError("quantity must be an integer from 1 to 99")
    with connect() as db:
        user = _user(db, token)
        profile = json.loads(user["profile"])
        row = db.execute(
            """
            SELECT d.*, r.is_open FROM dishes d JOIN restaurants r ON r.id = d.restaurant_id
            WHERE d.id = ?
            """,
            (dish_id,),
        ).fetchone()
        if row is None:
            raise LookupError("Dish not found")
        dish = _dish_dict(row)
        if not _safe_dish(dish, profile):
            raise PermissionError("This dish does not meet the user's dietary or allergen profile")
        if not row["is_open"]:
            raise PermissionError("This restaurant is closed and cannot take orders")
        cart = db.execute("SELECT restaurant_id FROM carts WHERE user_id = ?", (user["id"],)).fetchone()
        if cart["restaurant_id"] not in (None, dish["restaurant_id"]):
            raise ValueError("A cart can contain dishes from only one restaurant")
        existing = db.execute(
            "SELECT quantity FROM cart_items WHERE user_id = ? AND dish_id = ?",
            (user["id"], dish_id),
        ).fetchone()
        new_quantity = quantity + (existing["quantity"] if existing else 0)
        if new_quantity > 99:
            raise ValueError("maximum quantity per dish is 99")
        other_total = db.execute(
            """
            SELECT COALESCE(SUM(d.price * ci.quantity), 0) FROM cart_items ci
            JOIN dishes d ON d.id = ci.dish_id WHERE ci.user_id = ? AND ci.dish_id != ?
            """,
            (user["id"], dish_id),
        ).fetchone()[0]
        if other_total + dish["price"] * new_quantity > 2000:
            raise PermissionError("Cart total cannot exceed ₹2,000")
        db.execute(
            "UPDATE carts SET restaurant_id = ?, updated_at = ? WHERE user_id = ?",
            (dish["restaurant_id"], time.time(), user["id"]),
        )
        db.execute(
            """
            INSERT INTO cart_items (user_id, dish_id, quantity) VALUES (?, ?, ?)
            ON CONFLICT(user_id, dish_id) DO UPDATE SET quantity = excluded.quantity
            """,
            (user["id"], dish_id, new_quantity),
        )
        return _cart_snapshot(db, user["id"])


def replace_cart(token, dish_id, quantity=1):
    if isinstance(quantity, bool) or not isinstance(quantity, int) or not 1 <= quantity <= 99:
        raise ValueError("quantity must be an integer from 1 to 99")
    with connect() as db:
        user = _user(db, token)
        profile = json.loads(user["profile"])
        row = db.execute(
            """
            SELECT d.*, r.is_open FROM dishes d JOIN restaurants r ON r.id = d.restaurant_id
            WHERE d.id = ?
            """,
            (dish_id,),
        ).fetchone()
        if row is None:
            raise LookupError("Dish not found")
        dish = _dish_dict(row)
        if not _safe_dish(dish, profile):
            raise PermissionError("This dish does not meet the user's dietary or allergen profile")
        if not row["is_open"]:
            raise PermissionError("This restaurant is closed and cannot take orders")
        if dish["price"] * quantity > 2000:
            raise PermissionError("Cart total cannot exceed ₹2,000")
        db.execute("DELETE FROM cart_items WHERE user_id = ?", (user["id"],))
        db.execute(
            "UPDATE carts SET restaurant_id = ?, updated_at = ? WHERE user_id = ?",
            (dish["restaurant_id"], time.time(), user["id"]),
        )
        db.execute(
            "INSERT INTO cart_items (user_id, dish_id, quantity) VALUES (?, ?, ?)",
            (user["id"], dish_id, quantity),
        )
        return _cart_snapshot(db, user["id"])


def _cart_hash(cart):
    data = [(item["id"], item["quantity"], item["price"]) for item in cart["items"]]
    return hashlib.sha256(json.dumps(data, separators=(",", ":")).encode()).hexdigest()


def preview_order(token):
    with connect() as db:
        user = _user(db, token)
        profile = json.loads(user["profile"])
        cart = _cart_snapshot(db, user["id"])
        if not cart["items"] or cart["restaurant"] is None:
            raise ValueError("Cart is empty")
        if not cart["restaurant"]["is_open"]:
            raise PermissionError("This restaurant is closed and cannot take orders")
        if cart["total"] > 2000:
            raise PermissionError("Orders over ₹2,000 require a separate confirmation")
        if cart["total"] > profile["budget"]:
            raise PermissionError("Cart total exceeds the user's default budget")
        confirmation_id = secrets.token_urlsafe(24)
        expires_at = time.time() + CONFIRMATION_TTL_SECONDS
        db.execute(
            "INSERT INTO confirmations (id, user_id, cart_hash, expires_at) VALUES (?, ?, ?, ?)",
            (confirmation_id, user["id"], _cart_hash(cart), expires_at),
        )
        return {
            "confirmation_id": confirmation_id,
            "expires_at": int(expires_at),
            "expires_in_seconds": CONFIRMATION_TTL_SECONDS,
            "cart": cart,
            "message": "Review this order and explicitly confirm before placing it.",
        }


def place_order(token, confirmation_id):
    if not isinstance(confirmation_id, str) or not confirmation_id:
        raise ValueError("confirmation_id is required")
    with connect() as db:
        user = _user(db, token)
        confirmation = db.execute(
            "SELECT * FROM confirmations WHERE id = ? AND user_id = ?",
            (confirmation_id, user["id"]),
        ).fetchone()
        if confirmation is None or confirmation["used"] or confirmation["expires_at"] < time.time():
            raise PermissionError("Confirmation id is invalid, expired, or already used")
        cart = _cart_snapshot(db, user["id"])
        if not cart["items"] or not secrets.compare_digest(confirmation["cart_hash"], _cart_hash(cart)):
            raise PermissionError("Cart changed after preview; preview it again before ordering")
        if not cart["restaurant"]["is_open"]:
            raise PermissionError("This restaurant is closed and cannot take orders")
        profile = json.loads(user["profile"])
        if cart["total"] > 2000 or cart["total"] > profile["budget"]:
            raise PermissionError("Cart total exceeds the allowed budget")
        now = time.time()
        order_id = "O" + uuid.uuid4().hex[:12].upper()
        items = [
            {
                "dish_id": item["id"], "name": item["name"],
                "quantity": item["quantity"], "price": item["price"],
            }
            for item in cart["items"]
        ]
        db.execute("UPDATE confirmations SET used = 1 WHERE id = ?", (confirmation_id,))
        db.execute(
            """
            INSERT INTO orders (id, user_id, restaurant_id, items, total, status, placed_at, updated_at)
            VALUES (?, ?, ?, ?, ?, 'PLACED', ?, ?)
            """,
            (order_id, user["id"], cart["restaurant"]["id"], json.dumps(items), cart["total"], now, now),
        )
        db.execute("DELETE FROM cart_items WHERE user_id = ?", (user["id"],))
        db.execute("UPDATE carts SET restaurant_id = NULL, updated_at = ? WHERE user_id = ?", (now, user["id"]))
        return {
            "order_id": order_id, "status": "PLACED", "total": cart["total"],
            "items": items, "restaurant": cart["restaurant"]["name"],
            "restaurant_id": cart["restaurant"]["id"],
        }


def decline_chat_confirmation(token):
    with connect() as db:
        user = _user(db, token)
        pending = db.execute(
            "SELECT confirmation_id FROM pending_chat WHERE user_id = ?",
            (user["id"],),
        ).fetchone()
        if pending is None:
            return False
        db.execute(
            "UPDATE confirmations SET used = 1 WHERE id = ? AND user_id = ?",
            (pending["confirmation_id"], user["id"]),
        )
        db.execute("DELETE FROM pending_chat WHERE user_id = ?", (user["id"],))
        return True


def _advance_order(db, order):
    status = order["status"]
    if status in ("DELIVERED", "CANCELLED"):
        return order
    steps = int((time.time() - order["placed_at"]) // 10)
    state_index = min(steps, len(ORDER_STATES) - 1)
    next_status = ORDER_STATES[state_index]
    if ORDER_STATES.index(next_status) > ORDER_STATES.index(status):
        db.execute(
            "UPDATE orders SET status = ?, updated_at = ? WHERE id = ?",
            (next_status, time.time(), order["id"]),
        )
        order = dict(order)
        order["status"] = next_status
    return order


def track_order(token, order_id):
    with connect() as db:
        user = _user(db, token)
        order = db.execute(
            """
            SELECT o.*, r.name AS restaurant_name FROM orders o
            JOIN restaurants r ON r.id = o.restaurant_id
            WHERE o.id = ? AND o.user_id = ?
            """,
            (order_id, user["id"]),
        ).fetchone()
        if order is None:
            raise LookupError("Order not found")
        order = _advance_order(db, dict(order))
        return {
            "order_id": order["id"], "status": order["status"],
            "restaurant": order["restaurant_name"], "items": json.loads(order["items"]),
            "total": order["total"], "placed_at": order["placed_at"],
            "updated_at": order["updated_at"],
        }


def cancel_order(token, order_id):
    with connect() as db:
        user = _user(db, token)
        order = db.execute(
            "SELECT * FROM orders WHERE id = ? AND user_id = ?",
            (order_id, user["id"]),
        ).fetchone()
        if order is None:
            raise LookupError("Order not found")
        order = _advance_order(db, dict(order))
        if order["status"] not in ("PLACED", "ACCEPTED"):
            raise PermissionError("Orders can only be cancelled before preparation")
        db.execute(
            "UPDATE orders SET status = 'CANCELLED', cancelled = 1, updated_at = ? WHERE id = ?",
            (time.time(), order_id),
        )
        return {"order_id": order_id, "status": "CANCELLED"}


def cart_for_user_id(user_id):
    with connect() as db:
        return _cart_snapshot(db, user_id)
