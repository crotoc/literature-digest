import io
import os

import pytest

from caps.sealedstream import (
    NotSealed,
    SealedStreamCorrupt,
    SealReader,
    SealWriter,
    WeakPassphrase,
    WrongPassphrase,
)
from caps.sealedstream.contract import CHUNK_SIZE

PASS = "correct horse battery"


def _seal(data: bytes, passphrase: str = PASS, step: int = 100_000) -> bytes:
    out = io.BytesIO()
    with SealWriter(out, passphrase) as writer:
        for i in range(0, len(data), step):
            writer.write(data[i:i + step])
    return out.getvalue()


@pytest.mark.parametrize("size", [0, 1, CHUNK_SIZE - 1, CHUNK_SIZE, CHUNK_SIZE + 1, 3 * CHUNK_SIZE + 5])
def test_roundtrip_at_chunk_boundaries(size):
    data = os.urandom(size)
    assert SealReader(io.BytesIO(_seal(data)), PASS).read() == data


def test_reads_in_small_pieces_like_tarfile_does():
    data = os.urandom(CHUNK_SIZE + 123)
    reader = SealReader(io.BytesIO(_seal(data)), PASS)
    got = b""
    while piece := reader.read(10_240):
        got += piece
    assert got == data


def test_ciphertext_does_not_contain_plaintext_and_differs_each_time():
    data = b"SECRET-API-KEY-sk-123456" * 100
    sealed = _seal(data)
    assert b"SECRET-API-KEY" not in sealed and sealed != _seal(data)


def test_wrong_passphrase_is_reported_distinctly():
    with pytest.raises(WrongPassphrase):
        SealReader(io.BytesIO(_seal(b"hello")), "another passphrase!")


def test_short_passphrase_is_refused_for_writing():
    with pytest.raises(WeakPassphrase):
        SealWriter(io.BytesIO(), "short")


def test_not_a_sealed_file():
    with pytest.raises(NotSealed):
        SealReader(io.BytesIO(b"PK\x03\x04 just a zip"), PASS)


def test_truncation_is_detected_even_on_a_chunk_boundary():
    sealed = _seal(os.urandom(2 * CHUNK_SIZE + 10))
    first_two_chunks = sealed[: len(sealed) - (5 + 10 + 16)]      # 去掉最后一块
    with pytest.raises(SealedStreamCorrupt):
        SealReader(io.BytesIO(first_two_chunks), PASS).read()


def test_bit_flip_and_trailing_garbage_are_detected():
    sealed = bytearray(_seal(os.urandom(2 * CHUNK_SIZE)))
    flipped = bytearray(sealed)
    flipped[-20] ^= 1                         # 落在第二块里（第一块坏了会被当成口令错）
    with pytest.raises(SealedStreamCorrupt):
        SealReader(io.BytesIO(bytes(flipped)), PASS).read()
    with pytest.raises(SealedStreamCorrupt):
        SealReader(io.BytesIO(bytes(sealed) + b"x"), PASS).read()


def test_chunks_cannot_be_reordered():
    sealed = _seal(os.urandom(2 * CHUNK_SIZE + 10))
    header, body = sealed[:31], sealed[31:]
    size = 5 + CHUNK_SIZE + 16
    swapped = header + body[size:2 * size] + body[:size] + body[2 * size:]
    with pytest.raises((WrongPassphrase, SealedStreamCorrupt)):
        SealReader(io.BytesIO(swapped), PASS).read()
