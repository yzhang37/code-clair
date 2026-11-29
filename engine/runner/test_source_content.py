"""test_source_content.py 核对明确编码与未审核字节的边界，不从成功解码推断模型已经理解。"""

import codecs
import unittest

from source_content import decode_source


class SourceContentTests(unittest.TestCase):
    def test_utf8_text_and_bom_remain_exact(self):
        for text in ("", "value = '中文'\r\n", "\ufeffvalue = 1\n"):
            with self.subTest(text=text):
                self.assertEqual(decode_source(text.encode("utf-8")), (text, "utf-8"))

    def test_explicit_utf16_and_utf32_bom_select_the_encoding(self):
        text = "说明接手方负责后，再说明。\r\n"
        encodings = (("utf-16-le", codecs.BOM_UTF16_LE, "utf-16"),
                     ("utf-16-be", codecs.BOM_UTF16_BE, "utf-16"),
                     ("utf-32-le", codecs.BOM_UTF32_LE, "utf-32"),
                     ("utf-32-be", codecs.BOM_UTF32_BE, "utf-32"))
        for codec, marker, expected in encodings:
            with self.subTest(codec=codec):
                self.assertEqual(decode_source(marker + text.encode(codec)), (text, expected))

    def test_unknown_encoding_binary_and_damaged_bom_do_not_become_text(self):
        samples = ("中文".encode("gbk"), b"\xff", b"\xef\xbb", b"\x00binary", b"\xca\xfe\xba\xbe",
                   b"\xff\xfe\x00\xd8", b"\xff\xfeA", b"\xff\xfe\x00\x00\x00\x00\x11\x00",
                   "text".encode("utf-16-le"), "text".encode("utf-32-be"))
        for raw in samples:
            with self.subTest(raw=raw):
                self.assertEqual(decode_source(raw), (None, "binary_or_non_utf8"))

    def test_decoded_nul_is_not_hidden_by_a_supported_bom(self):
        for encoding in ("utf-8", "utf-16", "utf-32"):
            with self.subTest(encoding=encoding):
                self.assertEqual(decode_source("a\0b".encode(encoding)), (None, "binary_or_non_utf8"))

    def test_partial_prefix_validation_does_not_claim_a_complete_decode(self):
        samples = ("中".encode("utf-8")[:-1],
                   codecs.BOM_UTF16_LE + "中".encode("utf-16-le")[:-1],
                   codecs.BOM_UTF32_BE + "中".encode("utf-32-be")[:-1])
        for raw in samples:
            with self.subTest(raw=raw):
                self.assertIsNotNone(decode_source(raw, final=False)[0])
                self.assertEqual(decode_source(raw), (None, "binary_or_non_utf8"))


if __name__ == "__main__":
    unittest.main()
