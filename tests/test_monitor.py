import json
import os
import tempfile
import unittest
from datetime import datetime, timezone
from pathlib import Path
from unittest.mock import Mock, patch

import collectors
import monitor
import reporting
from deals import Candidate, Evidence, State, canonical_url, page_changes


NOW = datetime(2026, 12, 5, 2, tzinfo=timezone.utc)
PAGE = {"name": "Vendor", "url": "https://example.com/pricing", "dynamic": True}
CREDS = {"SMTP_USER": "sender@example.com", "SMTP_PASSWORD": "fixture", "MAIL_TO": "reader@example.com"}


def article(title="50% off Example Pro", url="https://example.com/offer", kind="official"):
    return Evidence(kind, kind, url, title, article=True)


def fake_page(status, lines=(), headings=()):
    def select(selector):
        return [Mock(get_all_text=Mock(return_value=line)) for line in (headings if selector == "title, h1" else lines)]

    return Mock(status=status, css=select)


def response(items):
    return Mock(json=Mock(return_value={"choices": [{"finish_reason": "stop", "message": {
        "content": json.dumps({"items": items})}}]}))


class CollectorsTest(unittest.TestCase):
    def test_static_short_circuits_renderer(self):
        renderer = Mock()
        self.assertEqual(collectors.collect_page(PAGE, static=Mock(return_value=fake_page(200, ["Pro $20/month"])),
                                                 render=renderer), ("static", ["Pro $20/month"]))
        renderer.assert_not_called()

    def test_empty_static_uses_opt_in_renderer(self):
        static = Mock(return_value=fake_page(200, ["Loading"]))
        renderer = Mock(return_value=fake_page(200, ["Pro $20/month"]))
        self.assertEqual(collectors.collect_page(PAGE, static=static, render=renderer)[0], "dynamic")
        renderer.assert_called_once_with(PAGE["url"])
        with self.assertRaises(collectors.NoContent):
            collectors.collect_page(dict(PAGE, dynamic=False), static=static, render=renderer)

    def test_access_denials_do_not_trigger_browser(self):
        renderer = Mock()
        for page in (fake_page(403), fake_page(429), fake_page(200, headings=["Verify you are human"])):
            static = Mock(return_value=page)
            with self.assertRaises(collectors.SourceError):
                collectors.collect_page(PAGE, static=static, render=renderer)
            static.assert_called_once()
        renderer.assert_not_called()

    @patch("collectors.time.sleep")
    def test_transient_failure_retried_once(self, sleep):
        static = Mock(side_effect=[fake_page(503), fake_page(200, ["Pro $20/month"])])
        self.assertEqual(collectors.collect_page(PAGE, static=static)[0], "static")
        self.assertEqual(static.call_count, 2)
        sleep.assert_called_once_with(1)

    def test_rss_limits_age_and_filters_invalid_links(self):
        recent = "Fri, 04 Dec 2026 10:00:00 GMT"
        old = "Wed, 04 Nov 2026 10:00:00 GMT"
        tags = [("50% off Pro", "/social-offer", recent), ("free credits", "/old", old),
                ("free credits", "javascript:alert(1)", recent), ("release notes", "/notes", recent)]
        xml = "<rss><channel>" + "".join(f"<item><title>{title}</title><link>{link}</link>"
                                        f"<pubDate>{date}</pubDate></item>" for title, link, date in tags) + "</channel></rss>"
        source = dict(PAGE, kind="rss", type="official")
        items = collectors.collect_feed(source, NOW, fetch=Mock(return_value=xml.encode()))
        self.assertEqual([(item.title, item.url) for item in items], [("50% off Pro", "https://example.com/social-offer")])

    def test_atom_and_malformed_feed(self):
        atom = b'<feed xmlns="http://www.w3.org/2005/Atom"><entry><title>Free credits</title><link href="/offer"/>' \
               b'<updated>2026-12-04T10:00:00Z</updated></entry></feed>'
        source = dict(PAGE, kind="rss", type="community")
        self.assertEqual(collectors.collect_feed(source, NOW, fetch=Mock(return_value=atom))[0].source_type, "community")
        with self.assertRaises(collectors.SourceError):
            collectors.rss_entries(b"<!DOCTYPE rss><rss/>")

    def test_public_api_parsers(self):
        hn = dict(PAGE, kind="hn", type="community", params={"tags": "story"})
        dev = dict(PAGE, kind="dev", type="community", params={"tag": "llm"})
        published = "2026-12-04T10:00:00Z"
        hit = {"objectID": "123", "title": "Free API credits", "created_at": published}
        fetch = Mock(return_value=json.dumps({"hits": [hit]}).encode())
        items = collectors.collect_feed(hn, NOW, fetch=fetch)
        self.assertEqual(items[0].url, "https://news.ycombinator.com/item?id=123")
        self.assertIn("numericFilters", fetch.call_args.kwargs["params"])
        fetch.return_value = json.dumps([{"title": "Free credits", "published_timestamp": published,
                                          "canonical_url": "https://example.com/offer", "url": "https://dev.to/test/offer"}])
        items = collectors.collect_feed(dev, NOW, fetch=fetch)
        self.assertEqual(items[0].discussion_url, "https://dev.to/test/offer")
        self.assertEqual(fetch.call_args.kwargs["accept"], "application/vnd.forem.api-v1+json")


class StateTest(unittest.TestCase):
    def test_legacy_baseline_loads_and_round_trips(self):
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "state.json"
            path.write_text(json.dumps({PAGE["url"]: ["Pro $20/月"]}), encoding="utf-8")
            state = State.load(path)
            self.assertEqual(state.snapshots, {PAGE["url"]: ["Pro $20/月"]})
            state.enqueue([article()], NOW.date())
            state.save(path)
            self.assertEqual(State.load(path), state)

    def test_cross_source_dedup_and_repeat_after_delivery(self):
        state = State()
        source = article(url="https://www.example.com/offer/?utm_source=one&plan=pro#details")
        community = article("A new offer", "http://example.com/offer?plan=pro&gclid=x", "community")
        self.assertEqual(canonical_url(source.url), canonical_url(community.url))
        state.enqueue([source, community], NOW.date())
        self.assertEqual(len(state.pending), 1)
        self.assertEqual(len(state.pending[0].evidence), 2)
        state.acknowledge(1, NOW.date())
        state.enqueue([community, article(url="https://example.com/new")], NOW.date())
        self.assertEqual(state.pending, [])

    def test_bridge_merges_pending_groups_without_starvation(self):
        state = State()
        a = article("Free credits A", "https://example.com/a")
        b = article("Free credits B", "https://example.com/b")
        c = article("Free credits C", "https://example.com/c")
        state.enqueue([a, b, c], NOW.date())
        state.enqueue([article(a.title, b.url)], NOW.date())
        self.assertIn(a, state.pending[0].evidence)
        self.assertIn(b, state.pending[0].evidence)
        self.assertEqual(state.pending[1].evidence, [c])

    def test_same_price_text_for_different_products_is_distinct(self):
        state = State()
        another = dict(PAGE, url="https://another.example/pricing")
        state.enqueue(page_changes(PAGE, [], ["$20"]) + page_changes(another, [], ["$20"]), NOW.date())
        self.assertEqual(len(state.pending), 2)

    def test_price_pairing_and_discount(self):
        entries = page_changes(PAGE, ["Pro $20/month", "Starter $10/month"], ["Pro $10/month", "Starter $10/month"])
        self.assertEqual(len(entries), 1)
        result = reporting.fallback(Candidate(entries[0].keys(), entries))
        self.assertEqual((result.category, result.tier), ("price_change", "high"))
        self.assertTrue(result.discount.startswith("50%"))
        self.assertEqual(reporting.paired_prices(Evidence("Vendor", "official", PAGE["url"], "Pro €10/month",
                                                         previous="Pro $20/month"))[2], "")

    def test_first_snapshot_only_reports_offers(self):
        entries = page_changes(PAGE, None, ["Pro $20/month", "Free API credits"])
        self.assertEqual([entry.title for entry in entries], ["Free API credits"])
        self.assertEqual(page_changes(PAGE, ["Ｐｒｏ $20/month"], ["Pro  $20/month"]), [])

    def test_new_pricing_document_only_seeds_its_initial_baseline(self):
        source = dict(PAGE, baseline_only=True)
        self.assertEqual(page_changes(source, None, ["Free API credits"]), [])
        self.assertEqual(len(page_changes(source, ["Pro $20/month"], ["Pro $10/month"])), 1)


class ReportingTest(unittest.TestCase):
    def setUp(self):
        self.item = article()
        self.batch = [Candidate(self.item.keys(), [self.item])]

    @patch.dict(os.environ, {"DEEPSEEK_API_KEY": "fixture", "DEEPSEEK_MODEL": "specified"})
    def test_structured_analysis_and_field_validation(self):
        post = Mock(return_value=response([{"id": 1, "category": "promotion", "region": " US ",
                                            "expires_on": "2026-12-20", "eligibility": ["wrong"]}]))
        results, count = reporting.analyze(self.batch, post=post)
        self.assertEqual(count, 1)
        self.assertEqual((results[0].region, results[0].expires_on, results[0].eligibility), ("US", "2026-12-20", ""))
        self.assertEqual(post.call_args.kwargs["json"]["model"], "specified")
        self.assertEqual(post.call_args.kwargs["json"]["response_format"], {"type": "json_object"})

    @patch.dict(os.environ, {"DEEPSEEK_API_KEY": "fixture"})
    def test_duplicate_ids_and_unavailable_api_fall_back(self):
        duplicated = {"id": 1, "category": "regular_plan"}
        for post in (Mock(return_value=response([duplicated, duplicated])), Mock(side_effect=TimeoutError)):
            results, count = reporting.analyze(self.batch, post=post)
            self.assertEqual(count, 0)
            self.assertEqual(results[0].category, "promotion")

    def test_no_model_call_on_empty_batch(self):
        post = Mock()
        self.assertEqual(reporting.analyze([], post=post), ([], 0))
        post.assert_not_called()

    @patch.dict(os.environ, CREDS)
    @patch("reporting.smtplib.SMTP_SSL")
    def test_message_alternatives_and_escaping(self, smtp):
        evil = article('<img src="x"> 50% off', "javascript:alert(1)", "community")
        batch = [Candidate(evil.keys(), [evil])]
        plain, html = reporting.render_digest(batch, [reporting.fallback(batch[0])], 0, 1, 1)
        self.assertIn("&lt;img", html)
        self.assertNotIn("javascript:", html)
        self.assertIn("社区线索", plain)
        server = smtp.return_value.__enter__.return_value
        server.send_message.return_value = {}
        reporting.send_digest(plain, html, batch)
        message = server.send_message.call_args.args[0]
        self.assertEqual([part.get_content_type() for part in message.iter_parts()], ["text/plain", "text/html"])
        self.assertEqual(message["To"], CREDS["MAIL_TO"])
        self.assertIn("@ai-deals-monitor.github", message["Message-ID"])


class MonitorTest(unittest.TestCase):
    @patch.dict(os.environ, CREDS)
    @patch("monitor.analyze", side_effect=lambda items: ([reporting.fallback(item) for item in items], 0))
    @patch("monitor.send_digest", side_effect=[TimeoutError, None])
    @patch("monitor.collect_page", return_value=("static", ["Free API credits"]))
    def test_failed_delivery_retries_after_snapshot_has_advanced(self, collect, send, analyze):
        with tempfile.TemporaryDirectory() as tmp:
            state = Path(tmp) / "state.json"
            self.assertEqual(monitor.run([PAGE], state, now=NOW), 1)
            self.assertEqual(len(State.load(state).pending), 1)
            self.assertEqual(monitor.run([PAGE], state, now=NOW), 0)
            self.assertEqual(len(State.load(state).pending), 0)
            self.assertEqual(monitor.run([PAGE], state, now=NOW), 0)
            self.assertEqual((send.call_count, analyze.call_count), (2, 2))

    @patch("monitor.collect_page", return_value=("static", ["Free API credits"]))
    @patch("monitor.send_digest")
    @patch("monitor.analyze")
    def test_dry_run_writes_only_previews(self, analyze, send, collect):
        with tempfile.TemporaryDirectory() as tmp:
            directory = Path(tmp)
            state = directory / "state.json"
            self.assertEqual(monitor.run([PAGE], state, now=NOW, dry_run=True, test_email=True, preview_dir=directory), 0)
            self.assertFalse(state.exists())
            self.assertTrue((directory / "digest.html").exists())
            self.assertTrue((directory / "digest.txt").exists())
        analyze.assert_not_called()
        send.assert_not_called()

    @patch("monitor.collect_page", side_effect=collectors.HTTPError(403))
    def test_total_source_failure_preserves_the_baseline(self, collect):
        with tempfile.TemporaryDirectory() as tmp:
            state = Path(tmp) / "state.json"
            baseline = {PAGE["url"]: ["Pro $20/month"]}
            State(snapshots=baseline).save(state)
            self.assertEqual(monitor.run([PAGE], state, now=NOW), 1)
            self.assertEqual(State.load(state).snapshots, baseline)

    @patch("monitor.collect_page", return_value=("static", ["Pro $30/month", "Coupon has expired"]))
    @patch("monitor.send_digest")
    @patch("monitor.analyze")
    def test_nightly_price_increase_and_expired_coupon_stay_silent(self, analyze, send, collect):
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "state.json"
            State(snapshots={PAGE["url"]: ["Pro $20/month"]}).save(path)
            self.assertEqual(monitor.run([PAGE], path, now=NOW, discounts_only=True), 0)
            self.assertIn("Pro $30/month", State.load(path).snapshots[PAGE["url"]])
        send.assert_not_called()
        analyze.assert_not_called()

    @patch.dict(os.environ, CREDS, clear=True)
    @patch("monitor.send_digest")
    @patch("monitor.collect_page", return_value=("static", ["Pro $10/month"]))
    def test_nightly_sends_price_drop_and_keeps_other_queued_items(self, collect, send):
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "state.json"
            other = Evidence("Vendor", "official", PAGE["url"], "Enterprise $100", detail="added")
            state = State(snapshots={PAGE["url"]: ["Pro $20/month"]})
            state.enqueue([other], NOW.date())
            state.save(path)
            self.assertEqual(monitor.run([PAGE], path, now=NOW, discounts_only=True), 0)
            self.assertEqual(monitor.run([PAGE], path, now=NOW, discounts_only=True), 0)
            self.assertEqual([item.evidence for item in State.load(path).pending], [[other]])
        send.assert_called_once()
        self.assertIn("50%", send.call_args.args[0])
