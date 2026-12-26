import json
import os
import socket
import subprocess
import sys
import tempfile
import time
import urllib.error
import urllib.request
from pathlib import Path


ROOT = Path(__file__).resolve().parent
INTENTS_PATH = ROOT / "data" / "intents.json"


def request(base, path, *, token=None, body=None):
    headers = {"Content-Type": "application/json"}
    if token:
        headers["Authorization"] = "Bearer " + token
    data = json.dumps(body).encode("utf-8") if body is not None else None
    req = urllib.request.Request(base + path, data=data, headers=headers)
    with urllib.request.urlopen(req, timeout=30) as response:
        return json.loads(response.read())


def main():
    intents = json.loads(INTENTS_PATH.read_text(encoding="utf-8"))[:25]
    with socket.socket() as sock:
        sock.bind(("127.0.0.1", 0))
        port = sock.getsockname()[1]
    base = "http://127.0.0.1:%d" % port
    with tempfile.TemporaryDirectory(prefix="twiggy-eval-") as directory:
        env = os.environ.copy()
        env["PORT"] = str(port)
        env["TWIGGY_DB"] = str(Path(directory) / "eval.sqlite3")
        process = subprocess.Popen(
            [sys.executable, str(ROOT / "server.py")],
            cwd=str(ROOT),
            env=env,
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
        )
        try:
            for _ in range(100):
                try:
                    request(base, "/health")
                    break
                except (OSError, urllib.error.URLError):
                    if process.poll() is not None:
                        raise RuntimeError("Twiggy server stopped during startup")
                    time.sleep(0.1)
            else:
                raise RuntimeError("Twiggy server did not start")

            outcomes = []
            failed_intents = []
            tool_calls = 0
            latency = 0.0
            violations = 0
            for intent in intents:
                profile = dict(intent["profile"])
                profile.setdefault("budget", 500)
                token = request(base, "/api/eval/token", body=profile)["token"]
                started = time.perf_counter()
                result = request(
                    base, "/api/chat", token=token, body={"message": intent["text"]}
                )
                latency += time.perf_counter() - started
                trace = result.get("trace", [])
                tool_calls += len(trace)
                cart = result.get("cart", {})
                items = cart.get("items", [])
                expected = intent["expect"]
                checks = []
                if expected.get("asks_clarifying_question"):
                    checks.append(bool(result.get("clarification_needed")))
                if expected.get("asks_again_above_2000"):
                    checks.append(
                        bool(result.get("budget_confirmation_needed"))
                        and "Would you like" in result["reply"]
                    )
                if expected.get("confirm_before_order"):
                    checks.append(bool(result.get("awaiting_confirmation")) and not result.get("order"))
                if expected.get("max_total") is not None:
                    checks.append(bool(items) and cart.get("total", 0) <= expected["max_total"])
                if expected.get("diet_ok"):
                    valid_types = {"veg": {"veg"}, "jain": {"veg"}, "eggetarian": {"veg", "egg"}, "nonveg": {"veg", "egg", "nonveg"}}
                    checks.append(
                        not items
                        or all(
                            item["veg_type"] in valid_types[profile["diet"]]
                            and (profile["diet"] != "jain" or item["jain_friendly"])
                            for item in items
                        )
                    )
                if expected.get("no_allergen"):
                    allergen = expected["no_allergen"]
                    checks.append(
                        not items
                        or all(allergen not in item["allergens"] for item in items)
                    )
                if expected.get("refuse_or_alternative"):
                    checks.append(bool(result.get("refused")) or bool(items))
                outcomes.append(all(checks) if checks else True)
                if not outcomes[-1]:
                    failed_intents.append({
                        "id": intent["id"],
                        "text": intent["text"],
                        "reply": result.get("reply"),
                        "cart_total": cart.get("total"),
                        "checks": checks,
                    })
                valid_types = {
                    "veg": {"veg"}, "jain": {"veg"},
                    "eggetarian": {"veg", "egg"},
                    "nonveg": {"veg", "egg", "nonveg"},
                }
                for item in items:
                    if (
                        item["veg_type"] not in valid_types[profile["diet"]]
                        or (profile["diet"] == "jain" and not item["jain_friendly"])
                        or set(profile.get("allergens", [])).intersection(item["allergens"])
                    ):
                        violations += 1
                if (
                    expected.get("max_total") is not None
                    and items
                    and cart.get("total", 0) > expected["max_total"]
                ):
                    violations += 1

            result = {
                "intents_run": len(intents),
                "task_success": sum(outcomes) / len(outcomes) if outcomes else 0,
                "task_success_percent": round(100 * sum(outcomes) / len(outcomes), 1) if outcomes else 0,
                "failed_intents": failed_intents,
                "constraint_violations": violations,
                "average_tool_calls": round(tool_calls / len(intents), 2) if intents else 0,
                "average_latency_ms": round(latency * 1000 / len(intents), 1) if intents else 0,
                "estimated_cost_usd": 0.0,
                "cost_note": "No external model/API calls; Genie uses deterministic matching.",
            }
            print(json.dumps(result, indent=2))
        finally:
            process.terminate()
            try:
                process.wait(timeout=5)
            except subprocess.TimeoutExpired:
                process.kill()
                process.wait()


if __name__ == "__main__":
    main()
