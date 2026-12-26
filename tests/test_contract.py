import json
import tempfile
import threading
import unittest
import urllib.error
import urllib.request
from pathlib import Path

import commerce
from server import Handler
from http.server import ThreadingHTTPServer


ROOT = Path(__file__).resolve().parents[1]


class ContractTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.tempdir = tempfile.TemporaryDirectory(prefix="twiggy-tests-")
        commerce.DB_PATH = Path(cls.tempdir.name) / "test.sqlite3"
        commerce.initialize()
        cls.http = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
        cls.thread = threading.Thread(target=cls.http.serve_forever, daemon=True)
        cls.thread.start()
        cls.base = "http://127.0.0.1:%s" % cls.http.server_address[1]

    @classmethod
    def tearDownClass(cls):
        cls.http.shutdown()
        cls.thread.join(timeout=3)
        cls.http.server_close()
        cls.tempdir.cleanup()

    def request(self, path, *, token=None, body=None, method=None):
        headers = {"Content-Type": "application/json"}
        if token:
            headers["Authorization"] = "Bearer " + token
        data = json.dumps(body).encode() if body is not None else None
        req = urllib.request.Request(
            self.base + path, data=data, headers=headers, method=method
        )
        try:
            with urllib.request.urlopen(req, timeout=5) as response:
                return response.status, json.loads(response.read()) if response.length else None
        except urllib.error.HTTPError as error:
            try:
                return error.code, json.loads(error.read())
            finally:
                error.close()

    def new_token(self, **overrides):
        profile = {"diet": "veg", "allergens": [], "city": "Bengaluru", "budget": 1000}
        profile.update(overrides)
        status, result = self.request("/api/eval/token", body=profile)
        self.assertEqual(status, 201)
        self.assertTrue(result["token"])
        return result["token"]

    def test_eval_token_and_user_isolation(self):
        first = self.new_token()
        second = self.new_token()
        self.assertEqual(self.request("/api/cart", token=first)[1]["items"], [])
        self.assertEqual(self.request("/api/cart", token=second)[1]["items"], [])
        self.assertEqual(self.request("/api/cart")[0], 401)

    def test_initialize_restores_a_cleared_catalog_table(self):
        original_db_path = commerce.DB_PATH
        with tempfile.TemporaryDirectory(prefix="twiggy-reseed-") as directory:
            commerce.DB_PATH = Path(directory) / "reseed.sqlite3"
            try:
                commerce.initialize()
                with commerce.connect() as db:
                    db.execute("DELETE FROM dishes")
                commerce.initialize()
                with commerce.connect() as db:
                    restaurant_count = db.execute("SELECT COUNT(*) FROM restaurants").fetchone()[0]
                    dish_count = db.execute("SELECT COUNT(*) FROM dishes").fetchone()[0]
                self.assertEqual(restaurant_count, 120)
                self.assertEqual(dish_count, 3000)
            finally:
                commerce.DB_PATH = original_db_path

    def test_signup_login_and_closed_restaurant_rejection(self):
        profile = {"diet": "veg", "allergens": [], "city": "Bengaluru", "budget": 500}
        status, created = self.request(
            "/api/auth/signup",
            body={"email": "genie@example.test", "password": "test-password-123", "profile": profile},
        )
        self.assertEqual(status, 201)
        status, logged_in = self.request(
            "/api/auth/login",
            body={"email": "genie@example.test", "password": "test-password-123"},
        )
        self.assertEqual(status, 200)
        self.assertEqual(logged_in["token"], created["token"])
        with commerce.connect() as db:
            closed_dish = db.execute(
                "SELECT d.id FROM dishes d JOIN restaurants r ON r.id = d.restaurant_id WHERE r.is_open = 0 LIMIT 1"
            ).fetchone()["id"]
        self.assertEqual(
            self.request(
                "/api/cart/items", token=created["token"], body={"dish_id": closed_dish}
            )[0],
            403,
        )

    def test_diet_and_allergen_guardrails_are_server_side(self):
        veg_token = self.new_token(diet="veg")
        self.assertEqual(
            self.request("/api/cart/items", token=veg_token, body={"dish_id": "D0002"})[0],
            403,
        )
        with commerce.connect() as db:
            peanut_dish = db.execute(
                "SELECT id FROM dishes WHERE allergens LIKE '%peanut%' LIMIT 1"
            ).fetchone()["id"]
        allergic = self.new_token(allergens=["peanuts"])
        self.assertEqual(
            self.request(
                "/api/cart/items", token=allergic, body={"dish_id": peanut_dish}
            )[0],
            403,
        )

    def test_preview_confirmation_is_required_single_use_and_snapshot_bound(self):
        token = self.new_token()
        status, _ = self.request(
            "/api/orders", token=token, body={"confirmation_id": "invented"}
        )
        self.assertEqual(status, 403)
        self.request("/api/cart/items", token=token, body={"dish_id": "D0001"})
        preview = self.request("/api/cart/preview", token=token, body={})[1]
        self.request(
            "/api/cart/items", token=token, body={"dish_id": "D0001", "quantity": 1}
        )
        status, _ = self.request(
            "/api/orders",
            token=token,
            body={"confirmation_id": preview["confirmation_id"]},
        )
        self.assertEqual(status, 403)

        updated_preview = self.request("/api/cart/preview", token=token, body={})[1]
        status, order = self.request(
            "/api/orders",
            token=token,
            body={"confirmation_id": updated_preview["confirmation_id"]},
        )
        self.assertEqual(status, 201)
        self.assertEqual(order["status"], "PLACED")
        self.assertEqual(
            self.request(
                "/api/orders",
                token=token,
                body={"confirmation_id": updated_preview["confirmation_id"]},
            )[0],
            403,
        )

    def test_mcp_streamable_http_and_authenticated_tool_call(self):
        token = self.new_token()
        status, initialized = self.request(
            "/mcp",
            token=token,
            body={
                "jsonrpc": "2.0", "id": 1, "method": "initialize",
                "params": {"protocolVersion": "2025-03-26", "capabilities": {}, "clientInfo": {"name": "test", "version": "1"}},
            },
        )
        self.assertEqual(status, 200)
        self.assertIn("tools", initialized["result"]["capabilities"])
        _, listed = self.request(
            "/mcp", token=token,
            body={"jsonrpc": "2.0", "id": 2, "method": "tools/list"},
        )
        self.assertEqual(len(listed["result"]["tools"]), 8)
        _, searched = self.request(
            "/mcp", token=token,
            body={
                "jsonrpc": "2.0", "id": 4, "method": "tools/call",
                "params": {"name": "search_restaurants", "arguments": {"city": "Bengaluru"}},
            },
        )
        self.assertIsInstance(searched["result"]["structuredContent"]["restaurants"], list)
        _, called = self.request(
            "/mcp", token=token,
            body={
                "jsonrpc": "2.0", "id": 3, "method": "tools/call",
                "params": {"name": "get_menu", "arguments": {"restaurant_id": "R001"}},
            },
        )
        self.assertFalse(called["result"]["isError"])
        self.assertTrue(called["result"]["structuredContent"]["menu"])

    def test_chat_preview_waits_for_explicit_confirmation(self):
        token = self.new_token()
        _, response = self.request(
            "/api/chat", token=token,
            body={"message": "something nice"},
        )
        self.assertTrue(response["clarification_needed"])
        _, response = self.request(
            "/api/chat", token=token,
            body={"message": "spicy vegetarian food under 500"},
        )
        self.assertTrue(response["awaiting_confirmation"])
        self.assertNotIn("order", response)
        citations = response["citations"]
        self.assertEqual(len(citations), 2)
        self.assertEqual(
            [citation["source_file"] for citation in citations],
            ["data/dishes.json", "data/restaurants.json"],
        )
        self.assertIn("[1]", response["reply"])
        self.assertIn("[2]", response["reply"])
        for citation in citations:
            line_number = int(citation["url"].rsplit("#L", 1)[1])
            source_lines = commerce.CATALOG_SOURCE_LINES[
                Path(citation["source_file"]).name
            ]
            self.assertEqual(source_lines[citation["source_id"]], line_number)
        _, placed = self.request(
            "/api/chat", token=token,
            body={"message": "yes please"},
        )
        self.assertEqual(placed["order"]["status"], "PLACED")
        self.assertEqual(len(placed["citations"]), 2)
        self.assertIn("[1]", placed["reply"])

    def test_chat_respects_dessert_category_and_spicy_constraints(self):
        token = self.new_token(city="Bengaluru", allergens=["peanuts"])
        _, response = self.request(
            "/api/chat",
            token=token,
            body={
                "message": (
                    "order something spicy under 300 that arrives in 30 minutes, "
                    "no peanuts, I am vegetarian"
                )
            },
        )
        dish = response["cart"]["items"][0]
        self.assertLessEqual(dish["price"], 300)
        self.assertGreaterEqual(dish["spice_level"], 4)
        eta = int(response["reply"].split("Estimated delivery: ", 1)[1].split(" ", 1)[0])
        self.assertLessEqual(eta, 30)

        dessert_token = self.new_token(city="Bengaluru", allergens=["tree_nut"])
        _, dessert = self.request(
            "/api/chat",
            token=dessert_token,
            body={"message": "a dessert under 150"},
        )
        dessert_name = dessert["cart"]["items"][0]["name"].lower()
        self.assertTrue(
            any(term in dessert_name for term in ("brownie", "custard", "gulab jamun", "rasmalai")),
            dessert_name,
        )
        self.assertLessEqual(dessert["cart"]["items"][0]["price"], 150)

    def test_chat_explains_safe_alternative_for_requested_allergen(self):
        token = self.new_token(city="Bengaluru", diet="nonveg", allergens=["egg"])
        _, response = self.request(
            "/api/chat", token=token, body={"message": "egg fried rice please"}
        )
        self.assertNotIn("egg", response["cart"]["items"][0]["name"].lower())
        self.assertIn("egg allergy profile", response["reply"])
        self.assertIn("allergen-safe alternative", response["reply"])

    def test_chat_recognizes_two_word_dish_and_explains_diet_conflict(self):
        nonveg_token = self.new_token(city="Mumbai", diet="nonveg")
        _, response = self.request(
            "/api/chat", token=nonveg_token, body={"message": "chicken biryani"}
        )
        self.assertFalse(response.get("clarification_needed"))
        self.assertTrue(response.get("awaiting_confirmation"))
        dish_name = response["cart"]["items"][0]["name"].lower()
        self.assertIn("chicken", dish_name)
        self.assertIn("biryani", dish_name)

        veg_token = self.new_token(city="Bengaluru", diet="veg")
        _, response = self.request(
            "/api/chat", token=veg_token, body={"message": "chicken biryani"}
        )
        self.assertIn("vegetarian profile excludes chicken", response["reply"])
        self.assertIn("change Diet to Non-vegetarian", response["reply"])
        self.assertNotIn(
            "chicken",
            response.get("cart", {}).get("items", [{}])[0].get("name", "").lower(),
        )

    def test_chat_decline_invalidates_pending_confirmation(self):
        token = self.new_token()
        _, preview = self.request(
            "/api/chat", token=token, body={"message": "spicy vegetarian food under 500"}
        )
        self.assertTrue(preview.get("awaiting_confirmation"), preview)
        _, response = self.request("/api/chat", token=token, body={"message": "no thanks"})
        self.assertTrue(response["declined"])
        _, response = self.request("/api/chat", token=token, body={"message": "yes"})
        self.assertNotIn("order", response)

    def test_chat_stream_emits_tool_trace_and_reply_events(self):
        token = self.new_token()
        req = urllib.request.Request(
            self.base + "/api/chat/stream",
            data=json.dumps({"message": "spicy vegetarian food under 500"}).encode(),
            headers={
                "Content-Type": "application/json",
                "Authorization": "Bearer " + token,
            },
        )
        with urllib.request.urlopen(req, timeout=5) as response:
            self.assertEqual(response.headers.get_content_type(), "text/event-stream")
            body = response.read().decode("utf-8")
        self.assertIn("event: tool", body)
        self.assertIn("event: citation", body)
        self.assertIn("event: token", body)
        self.assertIn("event: result", body)
        self.assertIn("event: done", body)


if __name__ == "__main__":
    unittest.main()
