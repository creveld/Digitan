import base64
import hashlib
import json
import tempfile
import unittest
from pathlib import Path

from cryptography.hazmat.primitives.ciphers import Cipher, algorithms, modes

from tools.download_file_codec import DownloadCodecError, decode_paths, decrypt_file, parse_key


def metadata(plaintext, ciphertext, key, nonce, tag):
    return {'file_name': '2.aff', 'original_file_size': len(plaintext),
            'encrypted_file_size': len(ciphertext),
            'original_file_hash': hashlib.md5(plaintext).hexdigest(),
            'encrypted_file_hash': hashlib.md5(ciphertext).hexdigest(),
            'key': '|'.join(base64.b64encode(value).decode() for value in (key, nonce, tag))}


class DownloadFileCodecTests(unittest.TestCase):
    def fixture(self, plaintext=b'fixture-chart\n'):
        key = bytes(range(16))
        nonce = bytes(range(12))
        encryptor = Cipher(algorithms.AES(key), modes.GCM(nonce)).encryptor()
        ciphertext = encryptor.update(plaintext) + encryptor.finalize()
        return ciphertext, metadata(plaintext, ciphertext, key, nonce, encryptor.tag[:12])

    def test_independent_nist_gcm_vector_with_truncated_96_bit_tag(self):
        plaintext = bytes(16)
        ciphertext = bytes.fromhex('0388dace60b6a392f328c2b971b2fe78')
        tag = bytes.fromhex('ab6e47d42cec13bdf53a67b2')
        row = metadata(plaintext, ciphertext, bytes(16), bytes(12), tag)
        self.assertEqual(decrypt_file(ciphertext, row), plaintext)

    def test_empty_short_and_large_files_keep_exact_bytes(self):
        for plaintext in (b'', b'x', bytes(range(256)) * 39):
            with self.subTest(size=len(plaintext)):
                ciphertext, row = self.fixture(plaintext)
                self.assertEqual(decrypt_file(ciphertext, row), plaintext)

    def test_changed_key_nonce_tag_or_ciphertext_fails_authentication(self):
        ciphertext, row = self.fixture()
        parts = list(parse_key(row['key']))
        for index in range(3):
            changed = parts.copy()
            changed[index] = bytes([changed[index][0] ^ 1]) + changed[index][1:]
            damaged = {**row, 'key': '|'.join(base64.b64encode(value).decode() for value in changed)}
            with self.subTest(component=index), self.assertRaisesRegex(DownloadCodecError, 'authentication'):
                decrypt_file(ciphertext, damaged)
        changed_ciphertext = bytes([ciphertext[0] ^ 1]) + ciphertext[1:]
        damaged = {**row, 'encrypted_file_hash': hashlib.md5(changed_ciphertext).hexdigest()}
        with self.assertRaisesRegex(DownloadCodecError, 'authentication'):
            decrypt_file(changed_ciphertext, damaged)

    def test_hash_and_size_mismatches_rejected(self):
        ciphertext, row = self.fixture()
        for field, value in (('encrypted_file_hash', '0' * 32), ('original_file_hash', '0' * 32),
                             ('encrypted_file_size', -1), ('original_file_size', True),
                             ('original_file_size', 2 ** 64), ('encrypted_file_size', len(ciphertext) + 1),
                             ('original_file_size', len(ciphertext) + 1)):
            with self.subTest(field=field, value=value), self.assertRaises(DownloadCodecError):
                decrypt_file(ciphertext, {**row, field: value})
        for field in ('encrypted_file_hash', 'original_file_hash'):
            with self.subTest(uppercase=field), self.assertRaises(DownloadCodecError):
                decrypt_file(ciphertext, {**row, field: row[field].upper()})

    def test_key_parser_requires_canonical_sizes_and_three_components(self):
        ciphertext, row = self.fixture()
        for value in (None, '', 'a|b', row['key'] + '|extra', row['key'].replace('|', '!|', 1)):
            with self.subTest(value=value), self.assertRaises(DownloadCodecError):
                decrypt_file(ciphertext, {**row, 'key': value})
        parts = list(parse_key(row['key']))
        for index in range(3):
            for length in (0, len(parts[index]) - 1, len(parts[index]) + 1):
                changed = parts.copy()
                changed[index] = bytes(length)
                value = '|'.join(base64.b64encode(part).decode() for part in changed)
                with self.subTest(component=index, length=length), self.assertRaises(DownloadCodecError):
                    parse_key(value)

    def test_failed_verification_creates_no_output_and_preserves_existing_file(self):
        ciphertext, row = self.fixture()
        with tempfile.TemporaryDirectory() as folder:
            root = Path(folder)
            source, spec, output = root / 'chart.pre', root / 'metadata.json', root / 'chart.aff'
            source.write_bytes(ciphertext)
            spec.write_text(json.dumps({**row, 'original_file_hash': '0' * 32}), encoding='utf-8')
            with self.assertRaises(DownloadCodecError):
                decode_paths(source, spec, output)
            self.assertFalse(output.exists())
            output.write_bytes(b'existing')
            spec.write_text(json.dumps(row), encoding='utf-8')
            with self.assertRaises(FileExistsError):
                decode_paths(source, spec, output)
            self.assertEqual(output.read_bytes(), b'existing')

    def test_success_uses_explicit_output_path_only(self):
        plaintext = b'fixture-chart\n'
        ciphertext, row = self.fixture(plaintext)
        with tempfile.TemporaryDirectory() as folder:
            root = Path(folder)
            source, spec, output = root / 'chart.pre', root / 'metadata.json', root / 'chosen.aff'
            source.write_bytes(ciphertext)
            spec.write_text(json.dumps({**row, 'file_name': '../metadata.json'}), encoding='utf-8')
            self.assertEqual(decode_paths(source, spec, output), len(plaintext))
            self.assertEqual(output.read_bytes(), plaintext)
            self.assertTrue(spec.exists())


if __name__ == '__main__':
    unittest.main()
