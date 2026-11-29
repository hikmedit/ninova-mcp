import unittest
from email import message_from_bytes

from ninova_mcp.itumail import (
    decode_imap_utf7,
    decode_mime_words,
    encode_imap_utf7,
    extract_body,
    imap_date,
    iter_attachments,
    parse_list_line,
)
from ninova_mcp.server import LOCAL_TOOL_NAMES, REMOTE_TOOL_NAMES

MULTIPART = b"""From: =?UTF-8?B?w5Zncm5jaQ==?= <ogr@itu.edu.tr>
Subject: =?UTF-8?Q?=C3=96dev_teslimi?=
Date: Sat, 28 Nov 2026 21:00:50 +0300
MIME-Version: 1.0
Content-Type: multipart/mixed; boundary="b1"

--b1
Content-Type: text/html; charset=UTF-8

<html><head><style>p{}</style></head><body><p>Merhaba,</p><p>&Ouml;dev <b>yar\xc4\xb1n</b>.</p></body></html>
--b1
Content-Type: application/pdf; name="hw.pdf"
Content-Disposition: attachment; filename="hw.pdf"
Content-Transfer-Encoding: base64

JVBERi0=
--b1--
"""


class ItuMailHelperTests(unittest.TestCase):
    def test_decode_mime_words(self) -> None:
        self.assertEqual(decode_mime_words("=?UTF-8?Q?=C3=96dev_teslimi?="), "Ödev teslimi")
        self.assertEqual(decode_mime_words(None), "")

    def test_imap_date(self) -> None:
        self.assertEqual(imap_date("2026-11-05"), "05-Nov-2026")

    def test_utf7_round_trip(self) -> None:
        for name in ("INBOX", "Gönderilmiş Öğeler", "A&B"):
            self.assertEqual(decode_imap_utf7(encode_imap_utf7(name)), name)
        self.assertEqual(decode_imap_utf7("G&APY-nderilen"), "Gönderilen")

    def test_parse_list_line(self) -> None:
        parsed = parse_list_line(b'(\\HasNoChildren \\UnMarked) "." "Junk E-mail"')
        self.assertEqual(parsed["name"], "Junk E-mail")
        self.assertIn("\\UnMarked", parsed["flags"])
        self.assertEqual(parse_list_line(b'(\\HasNoChildren) "." INBOX')["name"], "INBOX")

    def test_body_and_attachments(self) -> None:
        message = message_from_bytes(MULTIPART)
        body, source = extract_body(message)
        self.assertEqual(source, "text/html")
        self.assertIn("Merhaba,", body)
        self.assertIn("Ödev yarın.", body)
        self.assertNotIn("p{}", body)
        attachments = list(iter_attachments(message))
        self.assertEqual(len(attachments), 1)
        self.assertEqual(attachments[0][1].get_filename(), "hw.pdf")

    def test_attachment_download_not_remote(self) -> None:
        self.assertIn("itumail_download_attachment", LOCAL_TOOL_NAMES)
        self.assertNotIn("itumail_download_attachment", REMOTE_TOOL_NAMES)
        self.assertIn("itumail_list_messages", REMOTE_TOOL_NAMES)


if __name__ == "__main__":
    unittest.main()
