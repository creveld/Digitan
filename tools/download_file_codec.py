"""Offline decoder for verified native song-download encryption metadata.

No network or server imports. Accept canonical AES-128-GCM metadata only;
native clients additionally truncate/zero-extend decoded nonce/tag to 12 bytes.
Output is published only after authentication, size and both MD5 checks pass.
"""
import argparse
import base64
import binascii
import hashlib
import json
from pathlib import Path

from cryptography.exceptions import InvalidTag
from cryptography.hazmat.primitives.ciphers import Cipher, algorithms, modes


class DownloadCodecError(ValueError):
    pass


def parse_key(value):
    if not isinstance(value, str) or len(value.split('|')) != 3:
        raise DownloadCodecError('Expected three Base64 key components')
    try:
        key, nonce, tag = (base64.b64decode(part, validate=True) for part in value.split('|'))
    except (ValueError, binascii.Error):
        raise DownloadCodecError('Invalid Base64 key component') from None
    if (len(key), len(nonce), len(tag)) != (16, 12, 12):
        raise DownloadCodecError('Expected 16-byte key, 12-byte nonce and 12-byte tag')
    return key, nonce, tag


def _size(row, field):
    value = row.get(field)
    if type(value) is not int or not 0 <= value < 2 ** 64:
        raise DownloadCodecError(f'Invalid {field}')
    return value


def _check_hash(raw, row, field):
    expected = row.get(field)
    if not isinstance(expected, str) or expected != hashlib.md5(raw).hexdigest():
        raise DownloadCodecError(f'Mismatch: {field}')


def decrypt_file(ciphertext, row):
    if not isinstance(row, dict):
        raise DownloadCodecError('Expected one encryption_metadata row')
    original_size = _size(row, 'original_file_size')
    encrypted_size = _size(row, 'encrypted_file_size')
    if original_size != encrypted_size:
        raise DownloadCodecError('Unequal original/encrypted sizes are not verified')
    if len(ciphertext) != encrypted_size:
        raise DownloadCodecError('Mismatch: encrypted_file_size')
    _check_hash(ciphertext, row, 'encrypted_file_hash')
    key, nonce, tag = parse_key(row.get('key'))
    decryptor = Cipher(algorithms.AES(key), modes.GCM(nonce, tag, min_tag_length=12)).decryptor()
    try:
        plaintext = decryptor.update(ciphertext) + decryptor.finalize()
    except InvalidTag:
        raise DownloadCodecError('GCM authentication failed') from None
    if len(plaintext) != original_size:
        raise DownloadCodecError('Mismatch: original_file_size')
    _check_hash(plaintext, row, 'original_file_hash')
    return plaintext


def decode_paths(ciphertext_path, metadata_path, output_path):
    row = json.loads(Path(metadata_path).read_text(encoding='utf-8'))
    plaintext = decrypt_file(Path(ciphertext_path).read_bytes(), row)
    with Path(output_path).open('xb') as stream:
        stream.write(plaintext)
    return len(plaintext)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('ciphertext', type=Path)
    parser.add_argument('metadata', type=Path, help='JSON file containing one encryption_metadata row')
    parser.add_argument('output', type=Path)
    args = parser.parse_args()
    try:
        size = decode_paths(args.ciphertext, args.metadata, args.output)
    except (DownloadCodecError, OSError, json.JSONDecodeError) as error:
        parser.exit(1, f'{error}\n')
    print(f'Verified {size} plaintext bytes; output: {args.output.resolve()}')


if __name__ == '__main__':
    main()
