"""Offline tests. Never print pairing codes or include them in failure messages."""

import base64
import json
import os
import unittest
from unittest.mock import patch

from bridge import key as link_key
from bridge.key import decode_code, new_code, protect, unprotect


class PairingCodeTests(unittest.TestCase):
    def test_generator_and_whitespace(self):
        a, b = new_code(), new_code()
        self.assertTrue(a.startswith("PB1-") and len(a) == 47)
        self.assertTrue(len(decode_code(a)) == 32)
        self.assertTrue(decode_code(" \n\t" + a + "  ") == decode_code(a))
        self.assertTrue(decode_code(a) != decode_code(b))

    def test_urlsafe_and_canonical(self):
        raw = bytes([251, 255] * 16)
        with patch.object(link_key.secrets, "token_bytes", return_value=raw):
            code = new_code()
        self.assertTrue("_" in code and "-" in code[4:] and "=" not in code)
        self.assertTrue(decode_code(code) == raw)
        noncanonical = "PB1-" + "A" * 42 + "B"
        with self.assertRaises(ValueError):
            decode_code(noncanonical)

    def test_invalid_code(self):
        code = new_code()
        for bad in (
            None,
            b"PB1-",
            "",
            code[:-1],
            code + "=",
            code.lower()[:4] + code[4:],
            code[:4] + "/" + code[5:],
            code[:4] + "+" + code[5:],
            code[:4] + "\n" + code[5:],
        ):
            with self.assertRaises(ValueError) as caught:
                protect(bad)
            self.assertFalse(code[5:] in str(caught.exception))

    def test_invalid_blob(self):
        for bad in (None, 42, "", "!!!", "中文", "AB==", "x" * 17000, new_code()):
            with self.assertRaises(ValueError):
                unprotect(bad)

    def test_no_fallback(self):
        with patch.object(link_key.os, "name", "posix"):
            with self.assertRaises(RuntimeError):
                protect(new_code())
            with self.assertRaises(RuntimeError):
                unprotect("YWJj")

    @unittest.skipUnless(os.name == "nt", "Requires Windows DPAPI")
    def test_windows_current_user(self):
        code = new_code()
        blob = protect(code)
        self.assertTrue(blob.isascii() and code not in blob)
        value = json.loads(json.dumps({"pair": blob}))["pair"]
        self.assertTrue(unprotect(value) == code)
        damaged = bytearray(base64.b64decode(value, validate=True))
        damaged[-1] ^= 1
        with self.assertRaises((ValueError, RuntimeError)) as caught:
            unprotect(base64.b64encode(damaged).decode("ascii"))
        self.assertFalse(code in str(caught.exception))

    @unittest.skipUnless(os.name == "nt", "Requires Windows DPAPI")
    def test_reject_unrelated_protected_data(self):
        unrelated = link_key._dpapi(b"x" * (len(link_key._TAG) + 32), decrypt=False)
        with self.assertRaises(ValueError):
            unprotect(base64.b64encode(unrelated).decode("ascii"))
