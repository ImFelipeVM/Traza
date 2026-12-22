"""Operator code keys, encryption and digests: unit tests, no database."""

import base64
import os
import unittest
from unittest.mock import patch
from uuid import uuid4

from fastapi.testclient import TestClient

from tests import _code_keys
from tests._code_keys import random_key_entry

from app.core import operator_codes as codes
from app.services.operators import validate_new_pin


def entry(key_id: str, raw: bytes) -> str:
    return f"{key_id}:{base64.urlsafe_b64encode(raw).decode()}"


class OperatorCodeKeyTests(unittest.TestCase):
    def tearDown(self) -> None:
        _code_keys.install_random_keys()

    def keys_with(self, enc: str | None, index: str | None):
        env = {k: v for k, v in (("TRAZA_CODE_ENC_KEYS", enc), ("TRAZA_CODE_INDEX_KEYS", index)) if v is not None}
        with patch.dict(os.environ, env, clear=False):
            for name in ("TRAZA_CODE_ENC_KEYS", "TRAZA_CODE_INDEX_KEYS"):
                if name not in env:
                    os.environ.pop(name, None)
            return codes.load_code_keys()

    def test_missing_or_malformed_keys_are_refused_without_echoing_them(self) -> None:
        good = random_key_entry("k1")
        secret = base64.urlsafe_b64encode(b"s" * 31).decode()
        bad = {
            "missing encryption": (None, good),
            "missing index": (good, None),
            "empty": ("  ", good),
            "no id": (secret, good),
            "31 bytes": (f"k1:{secret}", good),
            "not base64": ("k1:****", good),
            "duplicate id": (f"{good},{good}", good),
            "bad id": (entry("bad id!", b"k" * 32), good),
        }
        for name, (enc, index) in bad.items():
            with self.subTest(name), self.assertRaises(codes.CodeKeyError) as caught:
                self.keys_with(enc, index)
            self.assertNotIn(secret, str(caught.exception))
        parsed = self.keys_with(f"{good},{random_key_entry('k0')}", random_key_entry('i1'))
        self.assertEqual((parsed.encryption.active_id, list(parsed.encryption.keys)), ("k1", ["k1", "k0"]))

    def test_weak_or_shared_keys_and_loose_base64_are_refused(self) -> None:
        good, other = random_key_entry("k1"), random_key_entry("x1")
        key = base64.urlsafe_b64encode(b"k" * 32).decode()
        weak = {
            "all zeros": (entry("k1", bytes(32)), other),
            "one repeated byte": (entry("k1", b"a" * 32), other),
            "same key in both sets": (good, good.replace("k1:", "x1:")),
            "same key twice in a set": (f"{good},{good.replace('k1:', 'k2:')}", other),
            "junk suffix": (f"k1:{key}!!", other),
            "inner junk": (f"k1:{key[:10]}*{key[10:]}", other),
            "standard alphabet": ("k1:" + base64.b64encode(bytes([251, 255]) * 16).decode(), other),
        }
        for name, (enc, index) in weak.items():
            with self.subTest(name), self.assertRaises(codes.CodeKeyError) as caught:
                self.keys_with(enc, index)
            self.assertNotIn(key, str(caught.exception))
        self.keys_with(good, other)  # unpadded and padded forms of a good key still load
        self.keys_with(good + "=", other)

    def test_the_application_refuses_to_start_without_keys(self) -> None:
        from app.main import app

        with patch.dict(os.environ, {}, clear=False):
            os.environ.pop("TRAZA_CODE_ENC_KEYS", None)
            codes.reset_code_keys_cache()
            with self.assertRaises(codes.CodeKeyError):
                with TestClient(app):
                    pass
        _code_keys.install_random_keys()
        # The data check needs a database; here only the key check is under test.
        with patch("app.main.verify_stored_codes"), TestClient(app):
            pass

    def test_encryption_is_randomized_and_bound_to_its_factory_and_operator(self) -> None:
        factory, operator = uuid4(), uuid4()
        first = codes.encrypt_code(factory, operator, "01234567")
        second = codes.encrypt_code(factory, operator, "01234567")
        self.assertNotEqual(first[1], second[1])  # same code, different nonce, different bytes
        self.assertNotIn(b"01234567", first[1])
        self.assertEqual(codes.decrypt_code(factory, operator, *first), "01234567")
        for other_factory, other_operator in ((uuid4(), operator), (factory, uuid4())):
            with self.assertRaises(codes.CodeKeyError):  # a ciphertext moved to another row
                codes.decrypt_code(other_factory, other_operator, *first)
        tampered = bytearray(first[1])
        tampered[-1] ^= 1
        with self.assertRaises(codes.CodeKeyError):
            codes.decrypt_code(factory, operator, first[0], bytes(tampered))
        with self.assertRaises(codes.CodeKeyError):
            codes.decrypt_code(factory, operator, "unknown", first[1])

    def test_digests_are_keyed_per_factory_and_independent_of_the_encryption_key(self) -> None:
        a, b = uuid4(), uuid4()
        self.assertEqual(codes.code_index(a, "12345678"), codes.code_index(a, " 12345678 "))
        self.assertNotEqual(codes.code_index(a, "12345678")[1], codes.code_index(b, "12345678")[1])
        self.assertNotEqual(codes.code_index(a, "12345678")[1], codes.code_index(a, "12345679")[1])
        self.assertNotEqual(codes.unknown_code_fingerprint(a, "12345678"), codes.code_index(a, "12345678")[1].hex())
        # With two index keys both digests are candidates, the active one first.
        both = f"{random_key_entry('x2')},{random_key_entry('x1')}"
        with patch.dict(os.environ, {"TRAZA_CODE_INDEX_KEYS": both}):
            codes.reset_code_keys_cache()
            self.assertEqual([key for key, _ in codes.candidate_code_indexes(a, "1")], ["x2", "x1"])

    def test_generated_codes_have_eight_digits(self) -> None:
        generated = {codes.generate_operator_code() for _ in range(200)}
        self.assertTrue(all(len(code) == 8 and code.isdigit() for code in generated))
        self.assertGreater(len(generated), 190)


class NewPinRuleTests(unittest.TestCase):
    def test_easy_pins_are_refused(self) -> None:
        for pin in ("1234", "1111", "0000", "4321", "0123", "3210", "1212", "7777", "6969", "2580", "1004"):
            with self.subTest(pin=pin), self.assertRaisesRegex(ValueError, "easy to guess"):
                validate_new_pin(pin, pin)

    def test_shape_and_confirmation_are_checked(self) -> None:
        for pin, confirmation, message in (
            ("482", "482", "four digits"), ("48271", "48271", "four digits"),
            ("48a7", "48a7", "four digits"), ("٤٨٢٧", "٤٨٢٧", "four digits"),
            ("4827", "4828", "confirmation"),
        ):
            with self.subTest(pin=pin), self.assertRaisesRegex(ValueError, message):
                validate_new_pin(pin, confirmation)
        validate_new_pin("4827", "4827")
        validate_new_pin("7351", "7351")


if __name__ == "__main__":
    unittest.main()
