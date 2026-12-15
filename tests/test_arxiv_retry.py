import datetime as dt
from email.message import Message
from email.utils import formatdate
import io
import json
from pathlib import Path
import sys
import tempfile
import unittest
from unittest.mock import patch
from urllib.error import HTTPError

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "scripts"))
import update


EMPTY_FEED = (
    b'<feed xmlns="http://www.w3.org/2005/Atom" '
    b'xmlns:os="http://a9.com/-/spec/opensearch/1.1/">'
    b'<os:totalResults>0</os:totalResults></feed>'
)


def http_error(code, retry_after=None):
    headers = Message()
    if retry_after is not None:
        headers["Retry-After"] = retry_after
    return HTTPError("https://export.arxiv.org/api/query", code, "test", headers, io.BytesIO())


class ArxivRetryTests(unittest.TestCase):
    def setUp(self):
        self.client = update.ArxivClient({})
        self.now = 0.0
        self.sleep = self.enterContext(patch.object(update.time, "sleep", side_effect=self.advance))
        self.enterContext(patch.object(update.time, "monotonic", side_effect=lambda: self.now))
        self.request = self.enterContext(patch.object(update, "urlopen"))

    def advance(self, delay):
        self.now += delay

    def test_429_retries_same_request_and_keeps_rate_limit_for_next_page(self):
        self.request.side_effect = [http_error(429), io.BytesIO(EMPTY_FEED), io.BytesIO(EMPTY_FEED)]
        self.assertEqual(self.client.fetch({"start": 0}), ([], 0))
        self.assertEqual(self.request.call_args_list[0], self.request.call_args_list[1])
        self.assertEqual(self.client.fetch({"start": 100}), ([], 0))
        self.assertEqual([call.args for call in self.sleep.call_args_list], [(10,), (3.1,)])

    def test_retry_after_seconds_is_respected(self):
        self.request.side_effect = [http_error(429, "35"), io.BytesIO(EMPTY_FEED)]
        self.assertEqual(self.client.fetch({}), ([], 0))
        self.sleep.assert_called_once_with(35)

    def test_retry_after_http_date_is_respected(self):
        epoch = 1_787_000_000
        self.request.side_effect = [http_error(429, formatdate(epoch + 25, usegmt=True)), io.BytesIO(EMPTY_FEED)]
        with patch.object(update.time, "time", return_value=epoch):
            self.assertEqual(self.client.fetch({}), ([], 0))
        self.sleep.assert_called_once_with(25)

    def test_excessive_retry_after_fails_instead_of_retrying_early(self):
        self.request.side_effect = http_error(429, "300")
        with self.assertRaises(HTTPError):
            self.client.fetch({})
        self.request.assert_called_once()
        self.sleep.assert_not_called()

    def test_other_http_errors_do_not_retry(self):
        self.request.side_effect = http_error(403)
        with self.assertRaises(HTTPError) as error:
            self.client.fetch({})
        self.assertEqual(error.exception.code, 403)
        self.request.assert_called_once()
        self.sleep.assert_not_called()

    def test_exhausted_retries_preserve_last_success_and_candidate_data(self):
        self.request.side_effect = [http_error(429, "invalid") for _ in range(4)]
        with tempfile.TemporaryDirectory() as temp:
            root = Path(temp)
            data = root / "data"
            data.mkdir()
            (root / "config.json").write_text('{"arxiv": {"query": "robot"}}', encoding="utf-8")
            status_path = data / "update-status.json"
            last_success = "2026-12-14T00:00:00Z"
            status_path.write_text(json.dumps({"lastSuccess": last_success}), encoding="utf-8")
            candidates_path = data / "candidates.json"
            original_candidates = b'[]\n'
            candidates_path.write_bytes(original_candidates)

            self.assertFalse(update.run_update(root, self.client, dt.datetime(2026, 12, 15, tzinfo=dt.timezone.utc)))
            status = json.loads(status_path.read_text(encoding="utf-8"))
            self.assertEqual(status["mode"], "error")
            self.assertEqual(status["lastSuccess"], last_success)
            self.assertIn("429", status["error"])
            self.assertEqual(candidates_path.read_bytes(), original_candidates)
        self.assertEqual(self.request.call_count, 4)
        self.assertEqual([call.args for call in self.sleep.call_args_list], [(10,), (20,), (40,)])


if __name__ == "__main__":
    unittest.main()
