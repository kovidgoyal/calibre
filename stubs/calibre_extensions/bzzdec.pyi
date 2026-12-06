from collections.abc import Buffer

def decompress(bytestring: bytes, /) -> bytes:
    "decompress(bytestring) -> decompressed bytestring\n\nDecompress a BZZ compressed byte string."
    pass

def decode(data: Buffer, max_size: int, /) -> bytes:
    "decode(data, max_size) -> bytes\n\nDecode BZZ data, raising ValueError if it is corrupt or decodes to more than max_size bytes."
    pass
