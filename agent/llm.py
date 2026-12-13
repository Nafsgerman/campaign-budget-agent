"""Minimal Anthropic Messages API client (stdlib only) with disk cache,
retry, JSON extraction and token accounting."""
from __future__ import annotations

import hashlib
import json
import os
import re
import threading
import time
import urllib.error
import urllib.request
from pathlib import Path

API_URL = os.environ.get("ANTHROPIC_BASE_URL", "https://api.anthropic.com") + "/v1/messages"
CACHE_DIR = Path(os.environ.get("LLM_CACHE_DIR", Path(__file__).resolve().parents[1] / ".cache" / "llm"))

# USD per million tokens (input, output). Override via env if pricing differs.
PRICES = {
    "claude-haiku-4-5": (1.0, 5.0),
    "claude-sonnet-4-5": (3.0, 15.0),
    "claude-sonnet-4-6": (3.0, 15.0),
    "claude-opus-4-5": (5.0, 25.0),
}


class Usage:
    def __init__(self):
        self.lock = threading.Lock()
        self.by_model = {}

    def add(self, model, inp, out, cached):
        with self.lock:
            m = self.by_model.setdefault(model, {"calls": 0, "cache_hits": 0, "input_tokens": 0, "output_tokens": 0})
            m["calls"] += 1
            m["cache_hits"] += int(cached)
            m["input_tokens"] += inp
            m["output_tokens"] += out


USAGE = Usage()


def enabled() -> bool:
    return bool(os.environ.get("ANTHROPIC_API_KEY")) and os.environ.get("NO_LLM") != "1"


def _post(payload):
    req = urllib.request.Request(
        API_URL,
        data=json.dumps(payload).encode(),
        headers={
            "x-api-key": os.environ["ANTHROPIC_API_KEY"],
            "anthropic-version": "2023-06-01",
            "content-type": "application/json",
        },
    )
    with urllib.request.urlopen(req, timeout=180) as r:
        return json.loads(r.read())


def call(model: str, system: str, content, max_tokens=2500, temperature=0.0):
    """content: str or list of Anthropic content blocks. Returns (text, usage_dict)."""
    payload = {
        "model": model,
        "max_tokens": max_tokens,
        "system": system,
        "messages": [{"role": "user", "content": content}],
    }
    if model.startswith(("claude-haiku-4", "claude-sonnet-4", "claude-opus-4")):
        payload["temperature"] = temperature
    key = hashlib.sha256(json.dumps(payload, sort_keys=True).encode()).hexdigest()
    CACHE_DIR.mkdir(parents=True, exist_ok=True)
    cp = CACHE_DIR / f"{key}.json"
    if cp.exists():
        data = json.loads(cp.read_text())
        u = data.get("usage", {})
        USAGE.add(model, u.get("input_tokens", 0), u.get("output_tokens", 0), True)
        return data["text"], u
    last = None
    for attempt in range(6):
        try:
            resp = _post(payload)
            text = "".join(b.get("text", "") for b in resp.get("content", []) if b.get("type") == "text")
            u = resp.get("usage", {})
            cp.write_text(json.dumps({"text": text, "usage": u}))
            USAGE.add(model, u.get("input_tokens", 0), u.get("output_tokens", 0), False)
            return text, u
        except urllib.error.HTTPError as e:
            last = f"HTTP {e.code}: {e.read()[:300]!r}"
            if e.code in (400, 401, 403, 404):
                break
        except Exception as e:  # network hiccup
            last = repr(e)
        time.sleep(2 ** attempt)
    raise RuntimeError(f"LLM call failed: {last}")


def parse_json(text: str):
    m = re.search(r"```(?:json)?\s*(.*?)```", text, re.S)
    body = m.group(1) if m else text
    start = min([i for i in (body.find("{"), body.find("[")) if i >= 0], default=0)
    body = body[start:]
    try:
        return json.loads(body)
    except json.JSONDecodeError:
        end = max(body.rfind("}"), body.rfind("]"))
        return json.loads(body[: end + 1])
