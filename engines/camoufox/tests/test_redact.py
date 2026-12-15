import unittest

from sidecar.redact import redact


class RedactTest(unittest.TestCase):
    URL = "http://user:s3cr3t@proxy.internal:3128"

    def test_removes_url_user_and_password(self) -> None:
        for text in (
            f"failed {self.URL}",
            "login user:s3cr3t bad",
            "pw s3cr3t",
            "connect http://x:y@h/",
        ):
            out = redact(text, self.URL)
            self.assertNotIn("s3cr3t", out)
            self.assertNotIn("x:y@", out)

    def test_removes_percent_decoded_forms(self) -> None:
        url = "http://u:p%40ss@h:1"
        self.assertNotIn("p@ss", redact("bad p@ss here", url))

    def test_plain_text_is_unchanged(self) -> None:
        self.assertEqual(
            redact("net::ERR_TIMED_OUT at http://a.test/", self.URL),
            "net::ERR_TIMED_OUT at http://a.test/",
        )
