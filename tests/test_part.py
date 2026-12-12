# -*- coding: utf-8 -*-
"""Part 契约测试。

A2A v1.0 相对 v0.3 最关键的破坏性变更就在 Part：成员**必须互斥**
（text/raw/url/data 四选一），并且禁掉 `kind` 判别符。

为什么要为「四选一」写一整组测试：宽松解析器会让实现方在开发阶段
一路绿灯，等到跨厂商联调才炸 —— 而那时已经定位不到是哪一层塞了
两个成员。所以这里的每条违反都必须当场报错。
"""

from __future__ import annotations

import base64
import os
import sys
import unittest

_ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
if _ROOT not in sys.path:
    sys.path.insert(0, _ROOT)

from tasklane.contract import Part, SpecError  # noqa: E402
from tasklane.contract.part import (  # noqa: E402
    CONTENT_MEMBERS,
    b64_decode,
    b64_encode,
    part_size_bytes,
    part_text,
    validate_part,
)
from tests.helpers import assert_raises_code  # noqa: E402


class MutualExclusionTests(unittest.TestCase):
    def test_content_members_exactly_four(self) -> None:
        self.assertEqual(CONTENT_MEMBERS, frozenset({"text", "raw", "url", "data"}))

    def test_single_member_ok(self) -> None:
        validate_part(Part(text="你好"))
        validate_part(Part(data={"score": 95}))
        validate_part(Part(url="https://example.com/a.json"))
        validate_part(Part(raw=b64_encode(b"\x00\x01"), media_type="application/octet-stream"))

    def test_two_members_rejected(self) -> None:
        # 同时给 text 和 data 是最常见的误用：作者想「给人看摘要，给机器看结构」。
        # v1.0 不允许，只能拆成两个 Part。
        with assert_raises_code(SpecError, "PART_CONTRACT"):
            validate_part(Part(text="摘要", data={"score": 95}))

    def test_zero_members_rejected(self) -> None:
        with assert_raises_code(SpecError, "PART_CONTRACT"):
            validate_part(Part(), )

    def test_kind_discriminator_rejected(self) -> None:
        # v0.3 的 {"kind": "text", "text": "..."} 在 v1.0 里必须报错。
        with assert_raises_code(SpecError, "PART_CONTRACT"):
            Part.from_dict({"kind": "text", "text": "hello"})


class UrlValidationTests(unittest.TestCase):
    def test_relative_url_rejected(self) -> None:
        # Part.url 会被客户端直接拼去请求，相对路径会打到客户端自己的地址上。
        with assert_raises_code(SpecError, "PART_CONTRACT"):
            validate_part(Part(url="/files/a.json"))
        with assert_raises_code(SpecError, "PART_CONTRACT"):
            validate_part(Part(url="a.json"))

    def test_non_http_scheme_rejected(self) -> None:
        # file:// 和 javascript: 都在这里被挡住 —— 它们是 SSRF / XSS 的入口。
        for bad in ("file:///etc/passwd", "javascript:alert(1)", "ftp://x/y"):
            with assert_raises_code(SpecError, "PART_CONTRACT"):
                validate_part(Part(url=bad))

    def test_https_with_port_ok(self) -> None:
        validate_part(Part(url="https://example.com:8443/a?b=1"))


class Base64Tests(unittest.TestCase):
    def test_empty_raw_rejected(self) -> None:
        with assert_raises_code(SpecError, "PART_CONTRACT"):
            validate_part(Part(raw=""))

    def test_bad_base64_rejected(self) -> None:
        with assert_raises_code(SpecError, "PART_CONTRACT"):
            validate_part(Part(raw="not!base64@@"))

    def test_round_trip(self) -> None:
        blob = bytes(range(256))
        self.assertEqual(b64_decode(b64_encode(blob)), blob)

    def test_utf8_text_in_raw(self) -> None:
        # 中文经 base64 往返不能变。
        text = "任务编排 · tasklane"
        self.assertEqual(
            b64_decode(b64_encode(text.encode("utf-8"))).decode("utf-8"), text
        )


class DataValidationTests(unittest.TestCase):
    def test_data_must_be_dict(self) -> None:
        # list / str 都不行：Part.data 语义是「结构化对象」，
        # 放开 list 会让消费端无法区分「一条数据」和「一组数据」。
        with assert_raises_code(SpecError, "PART_CONTRACT"):
            validate_part(Part(data=["a", "b"]))  # type: ignore[arg-type]

    def test_text_must_be_str(self) -> None:
        with assert_raises_code(SpecError, "PART_CONTRACT"):
            validate_part(Part(text=123))  # type: ignore[arg-type]


class FactoryTests(unittest.TestCase):
    def test_text_part(self) -> None:
        p = Part.text_part("hello")
        self.assertEqual(p.text, "hello")
        validate_part(p)

    def test_json_part(self) -> None:
        p = Part.json_part({"a": 1})
        self.assertEqual(p.data, {"a": 1})
        validate_part(p)

    def test_url_part(self) -> None:
        p = Part.url_part("https://example.com/x")
        self.assertEqual(p.url, "https://example.com/x")

    def test_raw_part(self) -> None:
        p = Part.raw_part(b"abc", media_type="text/plain")
        self.assertEqual(b64_decode(p.raw), b"abc")
        self.assertEqual(p.media_type, "text/plain")


class SerializationTests(unittest.TestCase):
    def test_dict_round_trip(self) -> None:
        for p in (Part.text_part("x"), Part.json_part({"k": [1, 2]}),
                  Part.url_part("https://e.com/p")):
            back = Part.from_dict(p.to_dict())
            self.assertEqual(back.text, p.text)
            self.assertEqual(back.data, p.data)
            self.assertEqual(back.url, p.url)

    def test_size_estimate_orders_correctly(self) -> None:
        small = Part.text_part("a")
        big = Part.text_part("a" * 1000)
        self.assertLess(part_size_bytes(small), part_size_bytes(big))

    def test_part_text_readable(self) -> None:
        self.assertEqual(part_text(Part.text_part("hi")), "hi")
        self.assertIn("score", part_text(Part.json_part({"score": 1})))
        self.assertIn("binary", part_text(Part.raw_part(b"xy")))
        self.assertIn("https", part_text(Part.url_part("https://e.com/p")))


if __name__ == "__main__":
    unittest.main(verbosity=2)
