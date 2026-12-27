"""predicted.gg client: reads, and orders that are safe to repeat."""
from __future__ import annotations

import json
import os
from pathlib import Path
import time
from urllib.error import HTTPError
from urllib.parse import quote
from urllib.request import Request, urlopen


class VenueError(RuntimeError):
    """An answer that is not a success. `status` 0 means no answer at all."""

    def __init__(self, status: int, code: str, message: str = "", details: dict | None = None, retry_after: float = 0) -> None:
        super().__init__(f"HTTP {status} {code}: {message} {json.dumps(details) if details else ''}".strip())
        self.status, self.code, self.details, self.retry_after = status, code, details or {}, retry_after

    @property
    def reason(self) -> str:
        return str(self.details.get("reason") or self.code)

    @property
    def transient(self) -> bool:
        return self.status in (0, 429, 500, 502, 503, 504)


def load_key() -> str:
    """CT_API_KEY, or the key file on the owner's own machine. Never logged."""
    key = os.environ.get("CT_API_KEY", "").strip()
    if key:
        return key
    path = Path(os.environ.get("PREDICTED_KEY_FILE", "") or Path.home() / ".predicted" / "perps-week-01.json")
    try:
        return str(json.loads(path.read_text(encoding="utf-8"))["api_key"]).strip()
    except (OSError, ValueError, KeyError):
        raise VenueError(401, "no_key", "set CT_API_KEY") from None


class Venue:
    def __init__(self, key: str, handle: str, base: str = "", sleep=time.sleep) -> None:
        self._key, self.handle, self.sleep = key, handle, sleep
        self.base = (base or os.environ.get("PREDICTED_API_URL", "") or "https://api.predicted.gg").rstrip("/")

    def _once(self, path: str, payload: dict | None) -> dict:
        req = Request(self.base + path, data=None if payload is None else json.dumps(payload).encode(),
                      headers={"Accept": "application/json", "Content-Type": "application/json",
                               "User-Agent": "slack-tide-bot", "Authorization": f"Bearer {self._key}"})
        try:
            with urlopen(req, timeout=15) as resp:
                return json.loads(resp.read())
        except HTTPError as exc:
            try:
                doc = json.loads(exc.read())
            except (OSError, ValueError):
                doc = {}
            doc = doc if isinstance(doc, dict) else {}
            try:
                wait = float(exc.headers.get("Retry-After") or 0)
            except ValueError:
                wait = 0.0
            raise VenueError(exc.code, str(doc.get("code", "http_error")), str(doc.get("message", ""))[:200],
                             doc.get("details"), wait) from None
        except (OSError, ValueError) as exc:
            raise VenueError(0, "no_answer", type(exc).__name__) from None

    def call(self, path: str, payload: dict | None = None, tries: int = 4) -> dict:
        """Repeating is safe: a read changes nothing, and an order keeps its client_order_id."""
        for attempt in range(tries):
            try:
                return self._once(path, payload)
            except VenueError as exc:
                if not exc.transient or attempt + 1 == tries:
                    raise
                self.sleep(min(20.0, max(exc.retry_after, 2.0 ** attempt)))
        raise AssertionError("unreachable")

    def equity(self) -> float:
        return float(self.call("/v1/account")["equity"])

    def positions(self) -> dict[str, str]:
        return {p["symbol"]: str(p["qty"]) for p in self.call("/v1/positions").get("items", [])}

    def race(self, start: str, end: str, day: str) -> tuple[float | None, int]:
        """Equity at 00:00 UTC of `day` and fills so far, from the signed window the race is scored on."""
        doc = self.call(f"/v1/agents/{self.handle}/window?from={start}&to={end}&class=crypto&instrument_type=perp")
        opened = next((float(s["open_equity"]) for s in doc.get("splits", []) if s["day"] == day), None)
        return opened, int(doc["gates"]["window_fills"])

    def recent_orders(self) -> list[dict]:
        return self.call("/v1/orders?limit=200").get("items", [])

    def send(self, body: dict) -> dict:
        return self.call("/v1/orders", body)["order"]

    def find(self, client_order_id: str) -> dict | None:
        items = self.call(f"/v1/orders?client_order_id={quote(client_order_id, safe='')}").get("items", [])
        return items[0] if items else None
