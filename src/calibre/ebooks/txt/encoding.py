#!/usr/bin/env python
# License: GPLv3 Copyright: 2009, John Schember <john@nachtimwald.com>

# Detection and decoding of the text encoding of TXT files

import codecs

BIG5_EXTENSIONS_ERROR_HANDLER = 'calibre-big5-extensions'


def big5_extensions_error_handler(exc: UnicodeError) -> tuple[str, int]:
    # uchardet reports Big5 for text that uses common Big5 extensions, such as
    # Windows CP950 (e.g. 裏 and €) or Big5-HKSCS. Decode only the byte pairs that
    # strict Big5 rejects, preferring HKSCS then CP950, which is how the WHATWG
    # Big5 decoder used by browsers handles them. Valid Big5 bytes keep their
    # existing Python big5 mappings.
    if not isinstance(exc, UnicodeDecodeError):
        raise exc
    pair = exc.object[exc.start : exc.start + 2]
    if len(pair) == 2:
        for codec in ('big5hkscs', 'cp950'):
            try:
                return pair.decode(codec), exc.start + 2
            except UnicodeDecodeError:
                continue
    return '\ufffd', exc.end


def is_probably_utf8(raw: bytes) -> bool:
    # Text in other encodings is very unlikely to contain many more valid UTF-8
    # sequences than invalid bytes, so this allows for a little damage. An
    # incomplete sequence at the end, as in a truncated file, is not output by the
    # incremental decoder.
    text = codecs.getincrementaldecoder('utf-8')('surrogateescape').decode(raw)
    valid_text = text.encode('utf-8', 'ignore')  # drops the invalid bytes
    num_invalid = len(text) - len(valid_text.decode('utf-8'))
    num_valid = len(valid_text.decode('utf-8')) - len(valid_text.decode('ascii', 'ignore'))
    return num_valid > 0 and num_valid >= 4 * num_invalid


def detect_txt_encoding(raw: bytes) -> str:
    from calibre.ebooks.chardet import detect

    # uchardet often detects UTF-8 text with only a few non-ASCII characters as
    # a single byte encoding
    if not raw.isascii() and is_probably_utf8(raw):
        return 'utf-8'
    enc = detect(raw[:4096])['encoding']
    if enc and enc.lower().replace('_', '-').strip() in (
        'gb2312',
        'chinese',
        'csiso58gb231280',
        'euc-cn',
        'euccn',
        'eucgb2312-cn',
        'gb2312-1980',
        'gb2312-80',
        'iso-ir-58',
    ):
        # Microsoft Word exports to HTML with encoding incorrectly set to
        # gb2312 instead of gbk. gbk is a superset of gb2312, anyway.
        enc = 'gbk'
    return enc


def decode_txt(raw: bytes, encoding: str, autodetected: bool = False) -> str:
    # Remove BOM from start of txt as its presence can confuse markdown
    if codecs.lookup(encoding).name.startswith(('utf-16', 'utf-32')):
        # The UTF-16 and UTF-32 decoders need the BOM to detect the byte order
        return raw.decode(encoding, 'replace').removeprefix('\ufeff')
    for bom in (
        codecs.BOM_UTF32_LE,
        codecs.BOM_UTF32_BE,
        codecs.BOM_UTF16_LE,
        codecs.BOM_UTF16_BE,
        codecs.BOM_UTF8,
    ):
        if raw.startswith(bom):
            raw = raw[len(bom) :]
            break
    errors = 'replace'
    if autodetected and codecs.lookup(encoding).name == 'big5':
        try:
            codecs.lookup_error(BIG5_EXTENSIONS_ERROR_HANDLER)
        except LookupError:
            codecs.register_error(BIG5_EXTENSIONS_ERROR_HANDLER, big5_extensions_error_handler)
        errors = BIG5_EXTENSIONS_ERROR_HANDLER
    return raw.decode(encoding, errors)
