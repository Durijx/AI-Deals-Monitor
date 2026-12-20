"""OpenRouter model prices and explicit offers are independent sources."""
import json
import re
from decimal import Decimal, InvalidOperation

from collectors import SourceError, fetch_bytes
from deals import Evidence, PROMO, fingerprint, normalize


MODEL_ID = re.compile(r"~?[\w.-]+/[\w.:-]+")
FIELDS = {
    "prompt", "completion", "request", "image", "image_token", "image_output",
    "audio", "audio_output", "input_audio_cache", "web_search", "internal_reasoning",
    "input_cache_read", "input_cache_write", "input_cache_write_1h", "video",
}
BASE = {"prompt", "completion"}
PAGE = "https://openrouter.ai/models"


def decimal_string(raw):
    if not isinstance(raw, (str, int, Decimal)) or isinstance(raw, bool):
        raise ValueError("missing price")
    value = Decimal(raw)
    if not value.is_finite() or value < 0 or not -40 <= value.adjusted() <= 12:
        raise ValueError("unknown or variable price")
    if not value:
        return "0"
    whole, _, fraction = format(value, "f").partition(".")
    return (whole + "." + fraction.rstrip("0")).rstrip(".")


def rates_for(model):
    pricing = model.get("pricing")
    if not isinstance(pricing, dict) or not BASE <= pricing.keys():
        raise ValueError("incomplete pricing")
    rates = {k: decimal_string(pricing[k]) for k in FIELDS & pricing.keys()}
    complete = not (pricing.keys() - FIELDS - {"overrides"})
    tiers = pricing.get("overrides", [])
    if not isinstance(tiers, list):
        raise ValueError("invalid pricing tiers")
    for tier in tiers:
        if not isinstance(tier, dict) or type(tier.get("min_prompt_tokens")) is not int:
            complete = False
            continue
        if tier.keys() - FIELDS - {"min_prompt_tokens"}:
            complete = False
            continue
        for field in FIELDS & tier.keys():
            key = f"{field}@{tier['min_prompt_tokens']}"
            if key in rates:
                raise ValueError("duplicate tier")
            rates[key] = decimal_string(tier[field])

    # Media models can have zero token prices and separate per-second charges.
    outputs = (model.get("architecture") or {}).get("output_modalities", [])
    explicit = model["id"].endswith(":free")
    text = outputs == ["text"] and not model["id"].startswith("openrouter/")
    if not any(value != "0" for value in rates.values()) and not (complete and (explicit or text)):
        raise ValueError("unconfirmed zero pricing")
    return rates


def collect_prices(source):
    raw = fetch_bytes(source["url"], source["params"], "application/json", max_bytes=16_000_000)
    payload = json.loads(raw, parse_float=Decimal)
    rows = payload.get("data") if isinstance(payload, dict) else None
    if not isinstance(rows, list) or not rows:
        raise SourceError("missing OpenRouter catalog")
    prices = {}
    seen = set()
    for row in rows:
        model_id = row.get("id") if isinstance(row, dict) else None
        if not isinstance(model_id, str) or not MODEL_ID.fullmatch(model_id):
            continue
        if model_id in seen:
            raise SourceError("duplicate OpenRouter model ID")
        seen.add(model_id)
        try:
            prices[model_id] = rates_for(row)
        except (ValueError, InvalidOperation, AttributeError):
            # Leave the last valid price intact for unsupported and variable-rate models.
            continue
    if not prices:
        raise SourceError("no valid OpenRouter prices")
    if len(rows) != len(prices):
        print(f"OpenRouter skipped {len(rows) - len(prices)} unsupported or incomplete prices")
    return prices


def merge_prices(previous, current):
    # Missing models and optional price fields may return in a later response.
    merged = dict(previous or {})
    for model_id, rates in current.items():
        merged[model_id] = {**merged.get(model_id, {}), **rates}
    return merged


def price_changes(previous, current):
    if previous is None:
        return []
    changes = []
    for model_id, rates in sorted(current.items()):
        old = previous.get(model_id)
        url = f"https://openrouter.ai/{model_id}"
        if all(value == "0" for value in rates.values()):
            if old and any(k not in rates and v != "0" for k, v in old.items()):
                # An omitted billable add-on is not proof of a free model.
                continue
            if old is None or any(value != "0" for value in old.values()):
                status = "新增免费模型" if old is None else "模型转免费"
                changes.append(Evidence(
                    "OpenRouter", "official", url, f"{status} · {model_id}", "openrouter_free",
                    price_key=fingerprint("openrouter", model_id, "free", "0")))
            continue
        if old is None:
            continue
        for key in sorted(old.keys() & rates.keys()):
            before, after = old[key], rates[key]
            if Decimal(after) >= Decimal(before):
                continue
            field, _, threshold = key.partition("@")
            tier = f"（输入 ≥ {threshold} tokens）" if threshold else ""
            # Speech and image units vary. Do not label all API prices as USD/token.
            label = f"{model_id} · {field}{tier} 单项费率（美元/API 计费单位）"
            changes.append(Evidence(
                "OpenRouter", "official", url, f"{label} ${after}",
                previous=f"{label} ${before}",
                price_key=fingerprint("openrouter", model_id, key, before, after)))
    return changes


# Only explicit promotions may enter via HTML. Never compare price cards as text.
USAGE = re.compile(r"\b\d[\d,.]*\s*[KMBT]?\s+(?:tokens|characters)\b", re.I)
RANK = re.compile(r"(?:\b[A-Za-z]+ )?\(#\d+\)")
PUBLISHED = re.compile(r"\bby ([\w-]+) [A-Z][a-z]{2,8} \d{1,2}, \d{4}\b", re.I)


def offer_lines(lines):
    offers = {}
    for line in lines:
        promo = PROMO.search(line)
        if not promo:
            continue
        # A discount badge can precede the usage counter, e.g. "50% off 501B tokens".
        # In this layout the model and badge alone identify the offer.
        usage = USAGE.search(line)
        if (usage and usage.start() > promo.end() and not line[promo.end():usage.start()].strip()
                and (PUBLISHED.search(line) or RANK.search(line))):
            clean = line[:promo.end()]
        else:
            # Retain quantities in the offer itself (e.g. free credits for 1M tokens).
            prefix, terms = line[:promo.start()], line[promo.start():]
            clean = PUBLISHED.sub(r"by \1", RANK.sub("", USAGE.sub("", prefix, count=1) + terms))
        clean = " ".join(clean.split())
        offers[normalize(clean)] = Evidence("OpenRouter", "official", PAGE, clean)
    return offers
