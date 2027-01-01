#!/usr/bin/env python
# License: GPLv3 Copyright: 2027, Kovid Goyal <kovid at kovidgoyal.net>

# Verification of JSON Web Tokens signed with RS256, that is, RSASSA-PKCS1-v1_5
# using SHA-256. Only verification is implemented, and that involves only public
# data, so there is no need for the arithmetic to be constant time.

import binascii
import json
import re
from base64 import urlsafe_b64decode
from hashlib import sha256
from typing import TYPE_CHECKING, NamedTuple

if TYPE_CHECKING:
    from collections.abc import Iterable, Mapping
    from unittest.suite import TestSuite

MIN_KEY_BITS = 2048
MAX_KEY_BITS = 8192  # limit the time malicious keys can consume
MAX_TOKEN_SIZE = 64 * 1024
# DER encoding of the DigestInfo header for SHA-256, see RFC 8017 section 9.2
SHA256_DIGEST_INFO = bytes.fromhex('3031300d060960864801650304020105000420')


class InvalidToken(ValueError):
    pass


class UnknownSigningKey(InvalidToken):
    pass


def b64url_decode(text: str) -> bytes:
    # The decoder in the standard library ignores invalid characters, which
    # are not allowed in tokens, see RFC 7515 section 2
    if re.fullmatch(r'[A-Za-z0-9_-]*', text) is None:
        raise InvalidToken('Invalid character in base64url encoded data')
    try:
        return urlsafe_b64decode(text + '=' * (-len(text) % 4))
    except binascii.Error as e:
        raise InvalidToken(f'Invalid base64url encoded data: {e}') from e


def decode_json_object(text: str) -> dict[str, object]:
    try:
        ans = json.loads(b64url_decode(text))
    except InvalidToken:
        raise
    except (ValueError, RecursionError) as e:
        raise InvalidToken(f'Invalid JSON in token: {e}') from e
    if not isinstance(ans, dict):
        raise InvalidToken('The JSON in the token is not an object')
    return ans


class RSAPublicKey(NamedTuple):
    modulus: int
    exponent: int
    key_id: str = ''

    @classmethod
    def from_jwk(cls, jwk: Mapping[str, object]) -> RSAPublicKey:
        # See RFC 7518 section 6.3.1
        n, e, kid = jwk.get('n'), jwk.get('e'), jwk.get('kid', '')
        if jwk.get('kty') != 'RSA' or not isinstance(n, str) or not isinstance(e, str) or not isinstance(kid, str):
            raise ValueError('Not a valid RSA public key')
        ans = cls(int.from_bytes(b64url_decode(n)), int.from_bytes(b64url_decode(e)), kid)
        if not MIN_KEY_BITS <= ans.modulus.bit_length() <= MAX_KEY_BITS:
            raise ValueError(f'RSA public key has unacceptable size: {ans.modulus.bit_length()} bits')
        if ans.modulus % 2 == 0 or ans.exponent % 2 == 0 or not 3 <= ans.exponent < 2**32:
            raise ValueError('RSA public key has invalid parameters')
        return ans

    def is_valid_signature(self, signature: bytes, message: bytes) -> bool:
        # See RFC 8017 section 8.2.2. The expected padded message is
        # constructed and compared as a whole, rather than parsing the padding
        # in the signature, as the latter is prone to signature forgery.
        size = (self.modulus.bit_length() + 7) // 8
        s = int.from_bytes(signature)
        if len(signature) != size or s >= self.modulus:
            return False
        digest_info = SHA256_DIGEST_INFO + sha256(message).digest()
        expected = b'\x00\x01' + b'\xff' * (size - len(digest_info) - 3) + b'\x00' + digest_info
        return pow(s, self.exponent, self.modulus).to_bytes(size) == expected


def signing_keys_from_jwks(jwks: Mapping[str, object]) -> tuple[RSAPublicKey, ...]:
    # Key sets can contain keys for other algorithms and purposes, these are
    # ignored, as required by RFC 7517 section 5
    entries = jwks.get('keys')
    if not isinstance(entries, list):
        raise TypeError('Not a valid JSON Web Key Set')
    ans = []
    for jwk in entries:
        if isinstance(jwk, dict) and jwk.get('kty') == 'RSA' and jwk.get('use', 'sig') == 'sig' and jwk.get('alg', 'RS256') == 'RS256':
            try:
                ans.append(RSAPublicKey.from_jwk(jwk))
            except ValueError:
                continue  # an unusable key must not prevent use of the others
    return tuple(ans)


def verified_claims(token: str, keys: Iterable[RSAPublicKey]) -> dict[str, object]:
    # Return the claims in the token after verifying its signature. Note that
    # the claims themselves, such as expiry and audience, are not checked.
    if len(token) > MAX_TOKEN_SIZE:
        raise InvalidToken('The token is too large')
    parts = token.split('.')
    if len(parts) != 3:
        raise InvalidToken('The token is not a signed JSON Web Token')
    header = decode_json_object(parts[0])
    # The algorithm must never be chosen based on the token
    if header.get('alg') != 'RS256':
        raise InvalidToken(f'The token is not signed with RS256 but: {header.get("alg")!r}')
    if 'crit' in header:
        raise InvalidToken('The token uses unsupported critical extensions')
    keys = tuple(keys)
    if (kid := header.get('kid')) is None:
        if len(keys) != 1:
            raise UnknownSigningKey('The token does not specify which key it was signed with')
    else:
        keys = tuple(k for k in keys if k.key_id == kid)
        if not keys:
            raise UnknownSigningKey(f'The token is signed with an unknown key: {kid!r}')
    signature, message = b64url_decode(parts[2]), f'{parts[0]}.{parts[1]}'.encode('ascii', 'replace')
    if not any(k.is_valid_signature(signature, message) for k in keys):
        raise InvalidToken('The token has an invalid signature')
    return decode_json_object(parts[1])


# Tests {{{
# The example key and token from RFC 7515 appendix A.2
TEST_MODULUS = (
    'ofgWCuLjybRlzo0tZWJjNiuSfb4p4fAkd_wWJcyQoTbji9k0l8W26mPddxHmfHQp-Vaw-4qPCJrcS2mJPMEzP1Pt0Bm4d4QlL-yR'
    'T-SFd2lZS-pCgNMsD1W_YpRPEwOWvG6b32690r2jZ47soMZo9wGzjb_7OMg0LOL-bSf63kpaSHSXndS5z5rexMdbBYUsLA9e-KXB'
    'dQOS-UTo7WTBEMa2R2CapHg665xsmtdVMTBQY4uDZlxvb3qCo5ZwKh9kG4LT6_I5IhlJH7aGhyxXFvUK-DWNmoudF8NAco9_h9ia'
    'GNj8q2ethFkMLs91kzk2PAcDTW9gb54h4FRWyuXpoQ'
)
TEST_PRIVATE_EXPONENT = (
    'Eq5xpGnNCivDflJsRQBXHx1hdR1k6Ulwe2JZD50LpXyWPEAeP88vLNO97IjlA7_GQ5sLKMgvfTeXZx9SE-7YwVol2NXOoAJe46su'
    'i395IW_GO-pWJ1O0BkTGoVEn2bKVRUCgu-GjBVaYLU6f3l9kJfFNS3E0QbVdxzubSu3Mkqzjkn439X0M_V51gfpRLI9JYanrC4D4'
    'qAdGcopV_0ZHHzQlBjudU2QvXt4ehNYTCBr6XCLQUShb1juUO1ZdiYoFaFQT5Tw8bGUl_x_jTj3ccPDVZFD9pIuhLhBOneufuBiB'
    '4cS98l2SR_RQyGWSeWjnczT0QU91p1DhOVRuOopznQ'
)
TEST_TOKEN = (
    'eyJhbGciOiJSUzI1NiJ9.eyJpc3MiOiJqb2UiLA0KICJleHAiOjEzMDA4MTkzODAsDQogImh0dHA6Ly9leGFtcGxlLmNvbS9pc19'
    'yb290Ijp0cnVlfQ.cC4hiUPoj9Eetdgtv3hF80EGrhuB__dzERat0XF9g2VtQgr9PJbu3XOiZj5RZmh7AAuHIm4Bh-0Qc_lF5YKt'
    '_O8W2Fp5jujGbds9uJdbF9CUAr7t1dnZcAcQjbKBYNX4BAynRFdiuB--f_nZLgrnbyTyWzO75vRK5h6xBArLIARNPvkSjtQBMHlb'
    '1L07Qe7K0GarZRmB_eSN9383LcOLn6_dO--xi12jzDwusC-eOkHWEsqtFZESc6BfI7noOPqvhJ1phCnvWh6IeYI2w9QOYEUipUTI'
    '8np6LbgGY9Fs98rqVt5AXLIhWkWywlVmtVrBp0igcN_IoypGlUPQGe77Rw'
)


def b64url_encode(data: bytes) -> str:
    from base64 import urlsafe_b64encode

    return urlsafe_b64encode(data).rstrip(b'=').decode('ascii')


def raw_sign_for_test(padded_message: bytes) -> bytes:
    n, d = (int.from_bytes(b64url_decode(x)) for x in (TEST_MODULUS, TEST_PRIVATE_EXPONENT))
    return pow(int.from_bytes(padded_message), d, n).to_bytes(256)


def sign_token_for_test(claims: Mapping[str, object], **header: object) -> str:
    message = '.'.join(b64url_encode(json.dumps(x).encode()) for x in ({'alg': 'RS256'} | header, claims))
    digest_info = SHA256_DIGEST_INFO + sha256(message.encode()).digest()
    return f'{message}.{b64url_encode(raw_sign_for_test(b"\x00\x01" + b"\xff" * (253 - len(digest_info)) + b"\x00" + digest_info))}'


def jwk_for_test(**kw: object) -> dict[str, object]:
    return {'kty': 'RSA', 'n': TEST_MODULUS, 'e': 'AQAB'} | kw


def find_tests() -> TestSuite:
    import unittest

    class TestRS256(unittest.TestCase):
        ae = unittest.TestCase.assertEqual

        def test_ai_rs256_rfc_example(self) -> None:
            key = RSAPublicKey.from_jwk(jwk_for_test())
            self.ae(verified_claims(TEST_TOKEN, (key,)), {'iss': 'joe', 'exp': 1300819380, 'http://example.com/is_root': True})
            header, payload, signature = TEST_TOKEN.split('.')
            sig = b64url_decode(signature)
            forged_payload = b64url_encode(b'{"iss":"eve"}')
            for bad in (
                f'{header}.{forged_payload}.{signature}',
                f'{header}.{payload}.',
                f'{header}.{payload}.{b64url_encode(sig[:-1])}',
                f'{header}.{payload}.{b64url_encode(b"\0" + sig)}',
                f'{header}.{payload}.{b64url_encode(sig[:-1] + bytes((sig[-1] ^ 1,)))}',
                # same signature value modulo n, fits in the same number of bytes or is too large
                f'{header}.{payload}.{b64url_encode((int.from_bytes(sig) + key.modulus).to_bytes(257))}',
                f'{header}.{payload}.{signature}!',
                f'{header}.{payload}',
                f'{TEST_TOKEN}.x',
                '',
                'é.é.é',
            ):
                with self.subTest(bad=bad), self.assertRaises(InvalidToken):
                    verified_claims(bad, (key,))

        def test_ai_rs256_padding(self) -> None:
            key = RSAPublicKey.from_jwk(jwk_for_test())
            msg = b'message'
            di = SHA256_DIGEST_INFO + sha256(msg).digest()
            self.assertTrue(key.is_valid_signature(raw_sign_for_test(b'\0\1' + b'\xff' * (253 - len(di)) + b'\0' + di), msg))
            for name, em in {
                'trailing garbage': b'\0\1' + b'\xff' * 8 + b'\0' + di + b'x' * (245 - len(di)),
                'wrong block type': b'\0\2' + b'\xff' * (253 - len(di)) + b'\0' + di,
                'bad padding byte': b'\0\1\xfe' + b'\xff' * (252 - len(di)) + b'\0' + di,
                'no digest info': b'\0\1' + b'\xff' * (253 - 32) + b'\0' + di[-32:],
            }.items():
                with self.subTest(name):
                    self.ae(len(em), 256)
                    self.assertFalse(key.is_valid_signature(raw_sign_for_test(em), msg))

        def test_ai_rs256_headers_and_keys(self) -> None:
            good = jwk_for_test(kid='a', use='sig', alg='RS256')
            keys = signing_keys_from_jwks({
                'keys': [
                    {'kty': 'EC', 'kid': 'ec'},
                    jwk_for_test(kid='enc', use='enc'),
                    jwk_for_test(kid='ps', alg='PS256'),
                    jwk_for_test(kid='small', n=b64url_encode(b'\xff' * 128)),
                    jwk_for_test(kid='one', e='AQ'),
                    jwk_for_test(kid='broken', n=1),
                    'junk',
                    good,
                ]
            })
            self.ae([k.key_id for k in keys], ['a'])
            self.ae(verified_claims(sign_token_for_test({'x': 1}, kid='a'), keys), {'x': 1})
            self.ae(verified_claims(sign_token_for_test({'x': 1}), keys), {'x': 1})
            with self.assertRaises(UnknownSigningKey):
                verified_claims(sign_token_for_test({'x': 1}, kid='b'), keys)
            with self.assertRaises(UnknownSigningKey):
                verified_claims(sign_token_for_test({'x': 1}), keys * 2)
            for header in ({'alg': 'none'}, {'alg': 'HS256'}, {'alg': 'rs256'}, {'alg': None}, {'crit': ['exp']}):
                with self.subTest(header=header), self.assertRaises(InvalidToken):
                    verified_claims(sign_token_for_test({'x': 1}, **header), keys)
            self.assertRaises(TypeError, signing_keys_from_jwks, {})

    return unittest.defaultTestLoader.loadTestsFromTestCase(TestRS256)


# }}}
