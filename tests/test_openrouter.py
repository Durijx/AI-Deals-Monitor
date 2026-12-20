import json
import os
import tempfile
import unittest
from datetime import date
from pathlib import Path
from unittest.mock import patch

import monitor
import openrouter as router
from collectors import SourceError
from deals import State
from reporting import fallback, is_discount_evidence


SOURCES = json.loads(monitor.SOURCES.read_text(encoding="utf-8"))
API = next(s for s in SOURCES if s.get("kind") == "openrouter")
OFFERS = next(s for s in SOURCES if s.get("kind") == "openrouter_offers")


def row(model="acme/test", prompt="1", completion="2", output="text", **fees):
    return {"id": model, "architecture": {"output_modalities": [output]},
            "pricing": {"prompt": prompt, "completion": completion, **fees}}


def catalog(*rows):
    with patch("openrouter.fetch_bytes", return_value=json.dumps({"data": rows}).encode()) as fetch:
        prices = router.collect_prices(API)
        assert fetch.call_args.args[1] == {"output_modalities": "all"}
        return prices


class PriceTest(unittest.TestCase):
    def test_audio_usage_rank_date_order_and_name_are_ignored(self):
        rows = [row("bytedance-seed/seed-audio-1-5", "0", "0.0025", "speech"),
                row("fish-audio/s3-pro:free", 0, 0, "speech"),
                row("qwen/qwen-audio-3.1-tts-flash", "0.00000023", "0.00000187", "speech")]
        before = catalog(*(dict(r, tokens=t) for r, t in zip(rows, ["478K", "20.2M", "9.92M"])))
        after = catalog(*reversed([dict(r, tokens=t, rank=3, created=44, name="renamed")
                                   for r, t in zip(rows, ["490K", "20.3M", "9.93M"])]))
        self.assertEqual(len(after), 3)
        self.assertEqual(router.price_changes(None, after), [])
        self.assertEqual(router.price_changes(before, after), [])
        self.assertEqual(router.offer_lines(["S3 Pro (free) 20.3M tokens $0/M", "FLUX $0.0075/ima"]), {})

    def test_decimal_equivalence_and_component_decrease(self):
        old = catalog(row(prompt="0.0000010", completion="2"))
        new = catalog(row(prompt="1e-6", completion="1"))
        change, = router.price_changes(old, new)
        self.assertIn("completion", change.title)
        self.assertTrue(is_discount_evidence(change))
        self.assertEqual(router.price_changes(new, old), [])
        repeat, = router.price_changes(catalog(row(prompt="8", completion=2)), catalog(row(prompt="8", completion="1.00")))
        self.assertEqual(change.keys(), repeat.keys())
        other, = router.price_changes(catalog(row("acme/other")), catalog(row("acme/other", completion=1)))
        self.assertNotEqual(change.keys(), other.keys())

    def test_mixed_rates_and_tiers(self):
        old = catalog(row(overrides=[{"min_prompt_tokens": 100, "prompt":"3"}], input_cache_read="0.1"))
        new = catalog(row(prompt="5", overrides=[{"prompt":"2", "min_prompt_tokens":100}], input_cache_read="0.02"))
        changes = router.price_changes(old, new)
        self.assertEqual(len(changes), 2)
        self.assertTrue(all(is_discount_evidence(c) for c in changes))
        self.assertTrue(any("100 tokens" in c.title for c in changes))
        self.assertTrue(any("input_cache_read" in c.title for c in changes))

    def test_media_extras_and_ambiguous_zero_are_not_free(self):
        prices = catalog(row("v/image", 0, 0, "image", image_output="0.000003"),
                         row("v/movie", 0, 0, "video"), row("v/paid", 0, 0, request=1),
                         row("v/other", 0, 0, new_charge=1), row("v/router", -1, -1))
        self.assertEqual(set(prices), {"v/image", "v/paid"})
        self.assertFalse(router.price_changes({}, prices))
        self.assertFalse(router.price_changes(prices, catalog(row("v/paid", 0, 0))))
        lower = catalog(row("v/image", 0, 0, "image", image_output="0.000002"))
        change, = router.price_changes(prices, lower)
        self.assertIn("image_output", change.title)

    def test_missing_prices_cannot_erase_a_paid_baseline(self):
        old = catalog(row(prompt=0, completion=0, request="0.5"))
        missing = catalog(row(prompt=0, completion=0))
        self.assertFalse(router.price_changes(old, missing))
        self.assertEqual(router.merge_prices(old, missing), old)
        self.assertEqual(router.merge_prices(old, {}), old)
        new = catalog(row(prompt=0, completion=0, request="0.25"))
        change, = router.price_changes(router.merge_prices(old, missing), new)
        self.assertIn("request", change.title)

    def test_new_free_and_becomes_free_only_once(self):
        original = catalog(row())
        new = catalog(row(prompt=0, completion=0), row("fish-audio/s3-pro:free", 0, 0, "speech"),
                      row("~recursive/flint-latest:free", 0, 0), row("v/paid"))
        changes = router.price_changes(original, new)
        self.assertEqual(len(changes), 3)
        self.assertTrue(all(is_discount_evidence(c) for c in changes))
        state = State()
        state.enqueue(changes, date.today())
        self.assertTrue(all(fallback(c).new_price == "$0" for c in state.pending))
        state.acknowledge(3, date.today())
        state.enqueue(changes, date.today())
        self.assertFalse(state.pending)
        self.assertFalse(router.price_changes(new, new))

    def test_empty_corrupt_duplicate_and_incomplete(self):
        for rows in [[], [row(), row()], [row(prompt=None)], [row(prompt="NaN")],
                     [row(completion="Infinity")], [{"id":"test/a","pricing":{"prompt":0}}]]:
            with self.subTest(rows=rows), self.assertRaises(SourceError):
                catalog(*rows)

    def test_badge_before_usage_survives_card_churn(self):
        old = "Mistral 5 Flash 50% off 501B tokens Programming (#34) by mistralai Dec 17, 2026 $0.084/M"
        new = "Mistral 5 Flash 50% off 520B tokens New rank (#2) by mistralai Dec 18, 2026 $0.084/M"
        self.assertEqual(router.offer_lines([old]), router.offer_lines([new]))
        self.assertEqual(list(router.offer_lines([old])), ["mistral 5 flash 50% off"])
        self.assertNotEqual(router.offer_lines([old]), router.offer_lines([new.replace("50%", "20%")]))
        self.assertIn("1m tokens", next(iter(router.offer_lines(["Free API credits for 1M tokens"]))))

    def test_offer_survives_but_metadata_does_not(self):
        old = "Model 1.1M tokens Finance (#5) 25% off by acme Nov 2, 2026"
        new = "Model 1.2M tokens Coding (#2) 25% off by acme Dec 4, 2026"
        self.assertEqual(router.offer_lines([old]), router.offer_lines([new]))
        self.assertNotEqual(router.offer_lines([old]), router.offer_lines([new.replace("25%", "50%")]))
        self.assertTrue(is_discount_evidence(next(iter(router.offer_lines([new]).values()))))


@patch.dict(os.environ, {"SMTP_USER":"test", "SMTP_PASSWORD":"test", "MAIL_TO":"test"}, clear=True)
class IntegrationTest(unittest.TestCase):
    def setUp(self):
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.path = Path(directory.name) / "state.json"

    @patch("monitor.send_digest")
    @patch("monitor.collect_prices")
    def test_nightly_retry_and_reappearance(self, collect, send):
        old = catalog(row(), row("fish-audio/s3-pro:free", 0, 0, "speech"))
        new = catalog(row(completion=1), row("other/free:free", 0, 0))
        collect.side_effect = [old, new, new, {**new, "fish-audio/s3-pro:free": old["fish-audio/s3-pro:free"]}]
        send.side_effect = [TimeoutError, None]
        def run():
            return monitor.run([API], self.path, discounts_only=True)
        self.assertEqual(run(), 0)
        send.assert_not_called()
        self.assertEqual(run(), 1)
        self.assertEqual(len(State.load(self.path).pending), 2)
        self.assertEqual(run(), 0)
        self.assertEqual(run(), 0)
        self.assertEqual(send.call_count, 2)
        self.assertIn("50%", send.call_args.args[0])
        self.assertIn("新增免费模型", send.call_args.args[0])
        self.assertFalse(State.load(self.path).pending)

    @patch("monitor.send_digest")
    @patch("monitor.collect_page")
    @patch("monitor.collect_prices", side_effect=SourceError("unavailable"))
    def test_api_failure_preserves_prices_and_independent_offers(self, collect, page, send):
        old = catalog(row())
        State(snapshots={API["url"]:old, OFFERS["url"]:["Model 478K tokens $0.15/minute"]}).save(self.path)
        page.return_value = ("static", ["Model 490K tokens $0.15/minute", "Free API credits"])
        for _ in range(2):
            self.assertEqual(monitor.run([API, OFFERS], self.path, discounts_only=True), 0)
        send.assert_called_once()
        self.assertEqual(State.load(self.path).snapshots[API["url"]], old)
        self.assertFalse(State.load(self.path).pending)

    @patch("monitor.send_digest")
    @patch("monitor.analyze")
    @patch("monitor.collect_prices")
    def test_preview_is_read_only(self, collect, analyze, send):
        State(snapshots={API["url"]:catalog(row())}).save(self.path)
        before = self.path.read_bytes()
        collect.return_value = catalog(row(completion="1"))
        self.assertEqual(monitor.run([API], self.path, dry_run=True, discounts_only=True), 0)
        self.assertEqual(before, self.path.read_bytes())
        analyze.assert_not_called()
        send.assert_not_called()
