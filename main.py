"""Hands this entry's bind receipt to the grader: checks PREDICTED.json, then writes the same bytes out.

Nothing trades here. The bot is `python -m bot`, run by its owner outside the sandbox.
"""
import json
import os
import sys

NAME = "PREDICTED.json"
MAX_BYTES = 16_384  # the race refuses a larger file


def fault(raw: bytes) -> str:
    """Why `raw` cannot be a bind file, or an empty string when it can."""
    if len(raw) > MAX_BYTES:
        return f"larger than {MAX_BYTES} bytes"
    try:
        doc = json.loads(raw.decode("utf-8"))
    except ValueError:  # covers bad UTF-8 and bad JSON
        return "not UTF-8 JSON"
    if not isinstance(doc, dict):
        return "not a JSON object"
    if not (isinstance(doc.get("handle"), str) and doc["handle"]):
        return "no handle"
    if not (isinstance(doc.get("order"), dict) and doc["order"]):
        return "no order"
    receipt = doc.get("receipt")
    if not (isinstance(receipt, dict) and isinstance(receipt.get("signature"), str) and receipt["signature"]):
        return "no receipt.signature"
    return ""


def hand_over(source_dir: str, target_dir: str) -> None:
    with open(os.path.join(source_dir, NAME), "rb") as fh:
        raw = fh.read()
    problem = fault(raw)
    if problem:
        raise ValueError(f"{NAME}: {problem}")
    os.makedirs(target_dir, exist_ok=True)
    with open(os.path.join(target_dir, NAME), "wb") as fh:
        fh.write(raw)


if __name__ == "__main__":
    try:
        hand_over(os.environ.get("MAKEFUN_BOT_DIR") or "/bot", os.environ.get("MAKEFUN_OUTPUT_DIR") or "/output")
    except (OSError, ValueError) as exc:
        sys.exit(f"slack-tide: {exc}")
