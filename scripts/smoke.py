"""Exercise the actual HTTP service in the isolated lab, including persistence."""
import json
import os
import secrets
import sys
from pathlib import Path

import httpx

if os.environ.get("PANEL_LAB") != "1":
    raise SystemExit("Run via scripts/check.sh inside the disposable CPU lab")

data = Path("/data")
ticket = data / "lab-test.json"
client = httpx.Client(base_url="http://127.0.0.1:8000", timeout=60)


def expect(response, status=200):
    if response.status_code != status:
        raise RuntimeError(f"{response.request.method} {response.request.url.path}: "
                           f"expected {status}, received {response.status_code}")
    return response


def check(ok, label):
    if not ok:
        raise RuntimeError(label)
    print("PASS:", label)


def completion(headers):
    return client.post("/v1/completions", headers=headers, json={
        "model": "stories", "prompt": "Once upon a time", "temperature": 0, "max_tokens": 12,
    })


expect(client.get("/healthz"))
expect(client.get("/"))
expect(client.get("/app.js"))
expect(client.get("/api/state"), 401)
expect(client.get("/v1/models"), 401)
password = (data / "initial_admin_password.txt").read_text().strip()
expect(client.post("/api/login", json={"password": password}))
state = expect(client.get("/api/state?view=models")).json()
check(state["lab"], "CPU lab enabled")
expect(client.post("/api/models/stories/config", json={}), 403)
check(state["engine_ok"] and any(m["id"] == "stories" for m in state["models"]), "router and preset")
if sys.argv[1] == "before":
    if ticket.exists():
        raise SystemExit("Interrupted test. Recreate only the lab volume before retrying.")
    key = expect(client.post("/api/keys", json={"name": "lab-" + secrets.token_hex(4),
                                               "daily_limit": 1})).json()
    with os.fdopen(os.open(ticket, os.O_CREAT | os.O_EXCL | os.O_WRONLY, 0o600), "w") as f:
        json.dump({"id": key["entry"]["id"], "key": key["key"]}, f)
    headers = {"Authorization": "Bearer " + key["key"]}
    models = expect(client.get("/v1/models", headers=headers)).json()["data"]
    check(any(m["id"] == "stories" for m in models), "model discovery via /v1")
    result = expect(completion(headers)).json()
    check(bool(result["choices"][0]["text"]), "real CPU completion")
    check(int(expect(completion(headers), 429).headers["Retry-After"]) > 0, "quota and retry delay")
elif sys.argv[1] == "after":
    key = json.loads(ticket.read_text())
    headers = {"Authorization": "Bearer " + key["key"]}
    expect(completion(headers), 429)
    state = expect(client.get("/api/state?view=keys")).json()
    row = state["usage"]["keys"][key["id"]]
    check(row["requests"] == 1 and row["output"] > 0 and row["errors"] == 0,
          "token counters and quota survived container replacement")
    expect(client.delete("/api/keys/" + key["id"]))
    expect(client.get("/v1/models", headers=headers), 401)
    ticket.unlink()
else:
    raise SystemExit("Unknown phase")
