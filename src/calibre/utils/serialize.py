#!/usr/bin/env python
# License: GPLv3 Copyright: 2017, Kovid Goyal <kovid at kovidgoyal.net>

from functools import partial
from typing import TYPE_CHECKING, Any, cast

MSGPACK_MIME = 'application/x-msgpack'
CANARY = 'jPoAv3zOyHvQ5JFNYg4hJ9'

if TYPE_CHECKING:
    from collections.abc import Buffer, Callable
    from datetime import datetime

    import msgpack

    from calibre.db.categories import Tag
    from calibre.ebooks.metadata.book.base import Metadata
    from calibre.library.field_metadata import FieldMetadata, SerializedFieldMetadata


def encoded(typ: int, data: object, ExtType: type[msgpack.ExtType] | None) -> dict[str, object] | msgpack.ExtType:
    if ExtType is None:
        return {CANARY: typ, 'v': data}
    return ExtType(typ, msgpack_dumps(data))


def create_encoder(for_json: bool = False) -> Callable[[object], object]:
    from datetime import datetime

    ExtType = None
    if not for_json:
        import msgpack

        ExtType = msgpack.ExtType

    def encoder(obj: object) -> object:
        if isinstance(obj, datetime):
            return encoded(0, str(obj.isoformat()), ExtType)
        if isinstance(obj, (set, frozenset)):
            return encoded(1, tuple(obj), ExtType)
        if getattr(obj, '__calibre_serializable__', False):
            from calibre.db.categories import Tag
            from calibre.ebooks.metadata.book.base import Metadata
            from calibre.library.field_metadata import FieldMetadata, fm_as_dict

            if isinstance(obj, Metadata):
                from calibre.ebooks.metadata.book.serialize import metadata_as_dict

                return encoded(2, metadata_as_dict(obj, encode_cover_data=for_json), ExtType)
            elif isinstance(obj, FieldMetadata):
                return encoded(3, fm_as_dict(obj), ExtType)
            elif isinstance(obj, Tag):
                return encoded(4, obj.as_dict(), ExtType)
        if for_json and isinstance(obj, bytes):
            return obj.decode('utf-8')
        raise TypeError(f'Cannot serialize objects of type {type(obj)}')

    return encoder


def msgpack_dumps(obj: object) -> bytes:
    import msgpack

    return msgpack.packb(obj, default=create_encoder(), use_bin_type=True)


def json_dumps(data: object, **kw: Any) -> bytes:  # ruff: ignore[any-type]
    import json

    kw['default'] = create_encoder(for_json=True)
    kw['ensure_ascii'] = False
    ans = json.dumps(data, **kw)
    if not isinstance(ans, bytes):
        ans = ans.encode('utf-8')
    return ans


def decode_metadata(x: dict[str, Any], for_json: bool) -> Metadata:
    from calibre.ebooks.metadata.book.serialize import metadata_from_dict
    from polyglot.binary import from_base64_bytes

    obj = metadata_from_dict(x)
    if for_json and obj.cover_data[1]:
        obj.cover_data = obj.cover_data[0], from_base64_bytes(obj.cover_data[1])
    return obj


def decode_metadata_as_dict(x: dict[str, Any], for_json: bool) -> dict[str, Any]:
    from polyglot.binary import from_base64_bytes

    if for_json and x.get('cover_data') and x['cover_data'][1]:
        x['cover_data'] = x['cover_data'][0], from_base64_bytes(x['cover_data'][1])
    return x


def decode_field_metadata(x: dict[str, Any], for_json: bool) -> FieldMetadata:
    from calibre.library.field_metadata import fm_from_dict

    return fm_from_dict(cast('SerializedFieldMetadata', x))


def decode_category_tag(x: dict[str, Any], for_json: bool) -> Tag:
    from calibre.db.categories import Tag

    return Tag.from_dict(x)


def decode_datetime(x: str, fj: bool) -> datetime:
    from calibre.utils.iso8601 import parse_iso8601

    return parse_iso8601(x, assume_utc=True)


decoders = (decode_datetime, lambda x, fj: set(x), decode_metadata, decode_field_metadata, decode_category_tag)


# Used for untrusted data, such as requests to the Content server, where records
# are converted to Metadata objects only where they are expected, see
# metadata_from_client()
decoders_without_records = tuple(decode_metadata_as_dict if d is decode_metadata else d for d in decoders)


def json_decoder(obj: dict[str, Any], decode_records: bool = True) -> Any:  # ruff: ignore[any-type]
    typ = obj.get(CANARY)
    if typ is None:
        return obj
    return (decoders if decode_records else decoders_without_records)[typ](obj['v'], True)


def msgpack_decoder(code: int, data: bytes, decode_records: bool = True) -> Any:  # ruff: ignore[any-type]
    table = decoders if decode_records else decoders_without_records
    return table[code](msgpack_loads(data, decode_records=decode_records), False)


def msgpack_loads(dump: Buffer | str, use_list: bool = True, decode_records: bool = True) -> Any:  # ruff: ignore[any-type]
    # use_list controls whether msgpack arrays are unpacked as lists or tuples
    import msgpack

    ext_hook = partial(msgpack_decoder, decode_records=decode_records)
    return msgpack.unpackb(dump, ext_hook=ext_hook, raw=False, use_list=use_list, strict_map_key=False)


def json_loads(data: str | bytes | bytearray, decode_records: bool = True) -> Any:  # ruff: ignore[any-type]
    import json

    return json.loads(data, object_hook=partial(json_decoder, decode_records=decode_records))


def pickle_dumps(data: object) -> bytes:
    import pickle

    return pickle.dumps(data, -1)


def pickle_loads(dump: Buffer) -> Any:  # ruff: ignore[any-type]
    import pickle

    return pickle.loads(dump, encoding='utf-8')  # nosec: only used for calibre's own serialized data
