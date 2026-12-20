import hashlib
import json
import os
import re
import tempfile
import unicodedata
from collections import defaultdict
from dataclasses import asdict, dataclass, field
from datetime import date, timedelta
from urllib.parse import parse_qsl, urlencode, urlsplit, urlunsplit


PROMO = re.compile(
    r"\b(?:discount(?:s|ed)?|promotions?|limited[ -]time|free\s+(?:API\s+)?(?:credits?|trial|"
    r"subscription|membership)|(?:API|sign[ -]?up) credits?|price (?:cut|reduction|drop)|"
    r"\d+(?:\.\d+)?\s*%\s*off|promo code|coupon)\b|优惠|折扣|赠送|降价|免费额度|限时|优惠码",
    re.I,
)
PRICE = re.compile(
    r"(?:US\$|[$€£¥￥])\s*\d+(?:,\d{3})*(?:\.\d+)?|"
    r"\d+(?:,\d{3})*(?:\.\d+)?\s*(?:USD\b|EUR\b|CNY\b|元)", re.I,
)
TRACKING = {"fbclid", "gclid", "dclid", "msclkid", "mc_cid", "mc_eid"}
HISTORY_DAYS = 180
HISTORY_LIMIT = 12_000


def normalize(text):
    text = unicodedata.normalize("NFKC", text)
    text = "".join(char for char in text if unicodedata.category(char) != "Cf")
    return " ".join(text.casefold().split())


def valid_url(url):
    if not isinstance(url, str) or re.search(r"[\s\\\x00-\x1f\x7f]", url):
        return False
    try:
        parts = urlsplit(url)
        parts.port
        return parts.scheme in {"http", "https"} and bool(parts.hostname) and parts.username is None
    except ValueError:
        return False


def canonical_url(url):
    if not valid_url(url):
        return ""
    parts = urlsplit(url)
    query = [(k, v) for k, v in parse_qsl(parts.query, keep_blank_values=True)
             if not (k.lower().startswith("utm_") or k.lower() in TRACKING)]
    port = parts.port
    netloc = parts.netloc.lower() if port not in {80, 443} else parts.netloc.rsplit(":", 1)[0].lower()
    return urlunsplit(("", netloc.removeprefix("www."), parts.path.rstrip("/"), urlencode(sorted(query)), ""))


def fingerprint(*parts):
    value = json.dumps(parts, ensure_ascii=False, separators=(",", ":"))
    return hashlib.sha256(value.encode("utf-8")).hexdigest()


@dataclass(frozen=True)
class Evidence:
    source: str
    source_type: str
    url: str
    title: str
    detail: str = ""
    previous: str = ""
    article: bool = False
    discussion_url: str = ""
    price_key: str = ""

    def keys(self):
        if self.price_key:
            return {self.price_key}
        title = normalize(self.title).strip(".!?。！？")
        if self.article:
            return {fingerprint("article", canonical_url(self.url)), fingerprint("headline", title)}
        if self.detail in {"added", "removed"}:
            return {fingerprint(self.detail, canonical_url(self.url), title)}
        if self.previous:
            return {fingerprint("changed", canonical_url(self.url), normalize(self.previous), title)}
        return {fingerprint("headline", title)}


@dataclass
class Candidate:
    keys: set[str]
    evidence: list[Evidence]


@dataclass
class State:
    snapshots: dict = field(default_factory=dict)
    delivered: dict = field(default_factory=dict)
    pending: list[Candidate] = field(default_factory=list)

    @classmethod
    def load(cls, path):
        if not path.exists():
            return cls()
        raw = json.loads(path.read_text(encoding="utf-8"))
        if isinstance(raw, dict) and "version" not in raw and all(
            isinstance(lines, list) and all(isinstance(line, str) for line in lines)
            for lines in raw.values()
        ):
            return cls(snapshots=raw)
        if not isinstance(raw, dict) or raw.get("version") != 2:
            raise ValueError("Unrecognized monitor state format")
        pending = [Candidate(set(item["keys"]), [Evidence(**entry) for entry in item["evidence"]])
                   for item in raw["pending"]]
        return cls(raw["snapshots"], raw["delivered"], pending)

    def save(self, path):
        raw = {
            "version": 2,
            "snapshots": self.snapshots,
            "delivered": self.delivered,
            "pending": [{"keys": sorted(item.keys), "evidence": [asdict(entry) for entry in item.evidence]}
                        for item in self.pending],
        }
        path.parent.mkdir(parents=True, exist_ok=True)
        temp = tempfile.NamedTemporaryFile(mode="w", encoding="utf-8", newline="\n", dir=path.parent, delete=False)
        try:
            with temp:
                json.dump(raw, temp, ensure_ascii=False, indent=2, sort_keys=True)
                temp.write("\n")
            os.replace(temp.name, path)
        finally:
            if os.path.exists(temp.name):
                os.unlink(temp.name)

    def enqueue(self, evidence, today: date):
        cutoff = (today - timedelta(days=HISTORY_DAYS)).isoformat()
        self.delivered = {key: sent for key, sent in self.delivered.items() if sent >= cutoff}
        groups = []
        positions = []
        by_key = {}
        for item in self.pending + [Candidate(entry.keys(), [entry]) for entry in evidence]:
            keys, entries = set(item.keys), list(item.evidence)
            matches = sorted({by_key[key] for key in keys if key in by_key})
            for index in matches:
                old = groups[index]
                keys.update(old.keys)
                entries.extend(old.evidence)
                groups[index] = None
            index = len(groups)
            groups.append(Candidate(keys, list(dict.fromkeys(entries))))
            positions.append(min((positions[match] for match in matches), default=index))
            by_key.update(dict.fromkeys(keys, index))
        self.pending = []
        for _, group in sorted(zip(positions, groups), key=lambda pair: pair[0]):
            if group is None:
                continue
            sent = max((self.delivered.get(key, "") for key in group.keys), default="")
            if sent:
                self.delivered.update(dict.fromkeys(group.keys, sent))
            else:
                self.pending.append(group)
        self.prune()

    def acknowledge(self, count, today: date):
        for item in self.pending[:count]:
            self.delivered.update(dict.fromkeys(item.keys, today.isoformat()))
        del self.pending[:count]
        self.prune()

    def prune(self):
        if len(self.delivered) > HISTORY_LIMIT:
            recent = sorted(self.delivered, key=lambda key: (self.delivered[key], key))[-HISTORY_LIMIT:]
            self.delivered = {key: self.delivered[key] for key in recent}


def page_changes(source, previous, current):
    if previous is None and source.get("baseline_only"):
        return []
    new = {normalize(line): line for line in current}
    old = {normalize(line): line for line in (previous or [])}
    added = {key: new[key] for key in new.keys() - old.keys()}
    removed = {key: old[key] for key in old.keys() - new.keys()}

    def by_price_template(lines):
        groups = defaultdict(list)
        for key in lines:
            template = PRICE.sub("{price}", key)
            if template != key and re.search(r"[a-z\u3400-\u9fff]{2}", template.replace("{price}", "")):
                groups[template].append(key)
        return groups

    def entry(line, before="", detail=""):
        return Evidence(source["name"], "official", source["url"], line, detail, before)

    pairs = []
    if previous is not None:
        old_prices, new_prices = by_price_template(old), by_price_template(new)
        for template in sorted(old_prices.keys() & new_prices.keys()):
            if len(old_prices[template]) == len(new_prices[template]) == 1:
                before, after = old_prices[template][0], new_prices[template][0]
                if before in removed and after in added:
                    pairs.append(entry(added.pop(after), removed.pop(before)))
    offers = [entry(line) for _, line in sorted(added.items()) if PROMO.search(line)]
    # An isolated price or removal is evidence of a page change, not a calculated discount.
    price_updates = [entry(line, detail="added") for _, line in sorted(added.items())
                     if previous is not None and not PROMO.search(line) and PRICE.search(line)]
    removals = [entry(line, detail="removed") for _, line in sorted(removed.items())
                if PRICE.search(line) or PROMO.search(line)]
    return pairs + offers + price_updates + removals
