"""Estimate USD cost from token usage when providers report cost=0."""

from __future__ import annotations

from decimal import Decimal
from functools import lru_cache
import json
import math
from pathlib import Path

_DEFAULT = (1.0, 3.0)  # generic fallback when model unknown


@lru_cache(maxsize=1)
def _catalog() -> tuple[dict, dict]:
    snapshot = json.loads(Path(__file__).with_name("pricing_catalog.json").read_text(encoding="utf-8"))
    fx = snapshot["fx"]
    rates, sources = {}, {}
    for group in snapshot["providers"]:
        currency = group["currency"]
        divisor = Decimal(str(fx["cny_per_usd"])) if currency == "CNY" else Decimal(1)
        for model, (inp, out, *tier) in group["models"].items():
            key = model.lower()
            if key in rates:
                raise ValueError(f"duplicate builtin price: {model}")
            rates[key] = {field: float(round(Decimal(str(value)) / divisor, 8))
                          for field, value in (("input", inp), ("output", out))}
            sources[key] = {
                "model": model, "provider": group["name"], "url": group["url"],
                "verified_on": group.get("verified_on", snapshot["verified_on"]), "region": group["region"],
                "tier": tier[0] if tier else group["tier"], "currency": currency,
                "input": inp, "output": out,
            }
            if currency == "CNY":
                sources[key]["fx"] = fx
    return rates, sources


def get_builtin_pricing() -> dict:
    """Return the verified snapshot as USD per million tokens."""
    return {model: rates.copy() for model, rates in _catalog()[0].items()}


def get_pricing_sources() -> dict:
    return _catalog()[1]


def normalize_user_pricing(raw: dict, *, strict: bool = True) -> dict:
    """Normalize the supported JSON formats for either settings write route."""
    if not isinstance(raw, dict):
        raise ValueError("pricing must be an object")
    cleaned = {}
    for model, value in raw.items():
        if not isinstance(model, str):
            if strict:
                raise ValueError("model names must be strings")
            continue
        key = model.strip().lower()
        try:
            if not key or key in cleaned:
                raise ValueError
            if isinstance(value, dict):
                inp = value.get("input", value.get("prompt", value.get("in")))
                out = value.get("output", value.get("completion", value.get("out")))
            elif isinstance(value, (tuple, list)) and len(value) == 2:
                inp, out = value
            else:
                raise ValueError
            if not all(isinstance(n, (int, float, str)) and not isinstance(n, bool) for n in (inp, out)):
                raise ValueError
            inp, out = float(inp), float(out)
            if not all(math.isfinite(n) and n >= 0 for n in (inp, out)):
                raise ValueError
            cleaned[key] = {"input": inp, "output": out}
        except (ValueError, TypeError, OverflowError):
            if strict:
                raise ValueError(f"invalid or duplicate price for model: {model[:100]}") from None
    return cleaned


def get_user_pricing() -> dict:
    """User overrides from settings.pricing: {model: {input, output}}."""
    try:
        from core.data import get_settings
        return normalize_user_pricing(get_settings().get("pricing") or {}, strict=False)
    except Exception:
        return {}


def get_pricing_table() -> dict:
    """Merged pricing: builtin + user overrides (user wins)."""
    merged = get_builtin_pricing()
    merged.update(get_user_pricing())
    return merged


def get_model_price(model: str) -> dict:
    """Return per-1M-token USD rates for a model.

    {input, output, blended, known} where ``blended`` is a single comparable
    number (input + 3*output)/4 (output-heavy weighting, closer to real cost).
    ``known`` is False when the model fell back to the generic default.
    """
    rates = _lookup_rates(model)
    inp, out = rates or _DEFAULT
    return {
        "input": round(float(inp), 6),
        "output": round(float(out), 6),
        "blended": round((float(inp) + 3.0 * float(out)) / 4.0, 6),
        "known": rates is not None,
    }


_RATES_CACHE = None  # type: Optional[dict]
_RATES_CACHE_TS = 0.0


def clear_pricing_cache() -> None:
    global _RATES_CACHE, _RATES_CACHE_TS
    _RATES_CACHE = None
    _RATES_CACHE_TS = 0.0


def _rates_table(force: bool = False):
    """Cached (input, output) USD/1M rates. Avoid re-reading data.json per record."""
    global _RATES_CACHE, _RATES_CACHE_TS
    import time
    now = time.time()
    # TTL cache: settings rarely change; do not load multi-MB data.json every estimate
    if not force and _RATES_CACHE is not None and (now - _RATES_CACHE_TS) < 30.0:
        return _RATES_CACHE
    table = {}
    for k, v in get_pricing_table().items():
        table[str(k).strip().lower()] = (float(v["input"]), float(v["output"]))
    _RATES_CACHE = table
    _RATES_CACHE_TS = now
    return table


def _lookup_rates(model: str):
    table = _rates_table()
    return table.get(matching_price_key(model, table))


def matching_price_key(model: str, table: dict) -> str | None:
    """Identify the rate used by the estimator, excluding its generic fallback."""
    mid = (model or "").strip().lower()
    if not mid:
        return None
    bare = mid.rsplit("/", 1)[-1]
    if mid in table:
        return mid
    if bare in table:
        return bare
    return max((k for k in table if bare.startswith(k)), key=len, default=None)


def estimate_cost(
    model: str = "",
    prompt_tokens: int = 0,
    completion_tokens: int = 0,
    total_tokens: int = 0,
) -> float:
    """Estimate USD cost from token counts. Returns 0 if no tokens."""
    pin = int(prompt_tokens or 0)
    pout = int(completion_tokens or 0)
    total = int(total_tokens or 0)
    if pin <= 0 and pout <= 0:
        if total <= 0:
            return 0.0
        # unknown split → treat as all input-ish
        pin, pout = total, 0
    inp_rate, out_rate = _lookup_rates(model) or _DEFAULT
    cost = (pin / 1_000_000.0) * inp_rate + (pout / 1_000_000.0) * out_rate
    return round(cost, 6)


def resolve_record_cost(record: dict) -> float:
    """Prefer reported cost; fall back to estimate when missing/zero."""
    if not isinstance(record, dict):
        return 0.0
    try:
        reported = float(record.get("cost") or 0)
    except (TypeError, ValueError):
        reported = 0.0
    if reported > 0:
        return round(reported, 6)
    return estimate_cost(
        str(record.get("model") or ""),
        int(record.get("prompt_tokens") or 0),
        int(record.get("completion_tokens") or 0),
        int(record.get("total_tokens") or 0),
    )


def fill_missing_costs(records: list) -> int:
    """Estimate cost for records with missing/zero cost. Returns number estimated."""
    if not records:
        return 0
    _rates_table()  # warm cache once
    n = 0
    for r in records:
        if not isinstance(r, dict):
            continue
        # Codex estimates are intentionally partial. The generic fallback uses
        # all input tokens and would price an all-cache record at standard rates.
        if r.get("_cost_reported") or r.get("source") == "codex_cli":
            continue
        try:
            if float(r.get("cost") or 0) > 0:
                continue
        except (TypeError, ValueError):
            pass
        r["cost"] = resolve_record_cost(r)
        r["_cost_estimated"] = bool(
            int(r.get("prompt_tokens") or 0)
            or int(r.get("completion_tokens") or 0)
            or int(r.get("total_tokens") or 0)
        )
        n += 1
    return n
