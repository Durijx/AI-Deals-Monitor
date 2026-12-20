import argparse
import json
import os
from datetime import datetime, timezone
from pathlib import Path

from collectors import SourceError, collect_feed, collect_page
from deals import State, page_changes
from openrouter import collect_prices, merge_prices, offer_lines, price_changes
from reporting import BATCH_SIZE, analyze, fallback, is_discount_evidence, render_digest, send_digest


ROOT = Path(__file__).resolve().parent
STATE = ROOT / "data/state.json"
SOURCES = ROOT / "sources.json"


def run(sources, state_path, *, now=None, dry_run=False, test_email=False, discounts_only=False, preview_dir=None):
    now = now or datetime.now(timezone.utc)
    state = State.load(state_path)
    changes = []
    successes = 0
    for source in sources:
        name, url = source["name"], source["url"]
        try:
            kind = source.get("kind", "html")
            if kind == "openrouter":
                previous = state.snapshots.get(url)
                prices = collect_prices(source)
                changes.extend(price_changes(previous, prices))
                state.snapshots[url] = merge_prices(previous, prices)
                method, count = kind, len(prices)
            elif kind == "openrouter_offers":
                method, lines = collect_page(source)
                current = offer_lines(lines)
                previous = offer_lines(state.snapshots.get(url, []))
                changes.extend(current[key] for key in sorted(current.keys() - previous.keys()))
                state.snapshots[url] = [current[key].title for key in sorted(current)]
                count = len(current)
            elif kind == "html":
                method, lines = collect_page(source)
                changes.extend(page_changes(source, state.snapshots.get(url), lines))
                state.snapshots[url] = lines
                count = len(lines)
            else:
                evidence = collect_feed(source, now)
                changes.extend(evidence)
                method, count = source["kind"], len(evidence)
            successes += 1
            print(f"{name} OK {method} {count}")
        except Exception as error:
            reason = str(error) if isinstance(error, SourceError) else type(error).__name__
            print(f"{name} FAILED {reason}")

    if discounts_only:
        changes = [entry for entry in changes if is_discount_evidence(entry)]
    state.enqueue(changes, now.date())
    eligible = state.pending
    if discounts_only:
        eligible, other = [], []
        for item in state.pending:
            queue = eligible if any(is_discount_evidence(entry) for entry in item.evidence) else other
            queue.append(item)
        state.pending = eligible + other
    batch = eligible[:BATCH_SIZE]
    deferred = len(eligible) - len(batch)
    print(f"Sources {successes}/{len(sources)}; distinct pending {len(state.pending)}; batch {len(batch)}")
    if dry_run:
        plain, html = render_digest(batch, [fallback(item) for item in batch], 0, successes, len(sources), deferred)
        if preview_dir is not None:
            preview_dir.mkdir(parents=True, exist_ok=True)
            (preview_dir / "digest.html").write_text(html, encoding="utf-8")
            (preview_dir / "digest.txt").write_text(plain, encoding="utf-8")
        return 0 if successes else 1

    # Save the queue before calling external services so a failed delivery can be retried.
    state.save(state_path)
    if batch or test_email:
        if not all(os.getenv(name) for name in ("SMTP_USER", "SMTP_PASSWORD", "MAIL_TO")):
            print("SMTP configuration missing; pending candidates retained")
            return 1
        results, ai_count = analyze(batch)
        print(f"DeepSeek structured items {ai_count}/{len(batch)}")
        plain, html = render_digest(batch, results, ai_count, successes, len(sources), deferred)
        try:
            send_digest(plain, html, batch)
        except Exception as error:
            print(f"SMTP delivery failed: {type(error).__name__}; pending candidates retained")
            return 1
        if batch:
            state.acknowledge(len(batch), now.date())
            state.save(state_path)
        print(f"SMTP accepted digest for {len(batch)} candidates")
    return 0 if successes else 1


def main():
    parser = argparse.ArgumentParser(description="Monitor public AI offers and pricing")
    parser.add_argument("--dry-run", action="store_true", help="Collect and render without DeepSeek, SMTP or state writes")
    parser.add_argument("--preview-dir", type=Path, help="Save HTML and plain-text previews during a dry run")
    args = parser.parse_args()
    if args.preview_dir is not None and not args.dry_run:
        parser.error("--preview-dir requires --dry-run")
    sources = json.loads(SOURCES.read_text(encoding="utf-8"))
    return run(sources, STATE, dry_run=args.dry_run, test_email=os.getenv("TEST_EMAIL") == "true",
               discounts_only=os.getenv("DISCOUNTS_ONLY") == "true", preview_dir=args.preview_dir)


if __name__ == "__main__":
    raise SystemExit(main())
