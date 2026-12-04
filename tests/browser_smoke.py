import threading
import unittest
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

from collectors import collect_page


class Fixture(BaseHTTPRequestHandler):
    def do_GET(self):
        self.send_response(200)
        self.send_header("Content-Type", "text/html; charset=utf-8")
        self.end_headers()
        self.wfile.write(b'<html><body><main id="offer"></main><script>'
                         b'document.getElementById("offer").innerHTML="<p>Fixture Pro $20 / month</p>";'
                         b'</script></body></html>')

    def log_message(self, *args):
        pass


class BrowserSmokeTest(unittest.TestCase):
    def test_real_chromium_renders_an_offer_missing_from_static_html(self):
        with ThreadingHTTPServer(("127.0.0.1", 0), Fixture) as server:
            worker = threading.Thread(target=server.serve_forever, daemon=True)
            worker.start()
            try:
                method, lines = collect_page({"name": "JS-only fixture", "dynamic": True,
                                              "url": f"http://127.0.0.1:{server.server_port}/"})
            finally:
                server.shutdown()
                worker.join()
        self.assertEqual((method, lines), ("dynamic", ["Fixture Pro $20 / month"]))
