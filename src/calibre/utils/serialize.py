#!/usr/bin/env python
# License: GPLv3 Copyright: 2017, Kovid Goyal <kovid at kovidgoyal.net>

from functools import partial
from typing import TYPE_CHECKING, Any, NoReturn, cast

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


def reject_metadata(x: object, for_json: bool) -> NoReturn:
    raise ValueError('Book metadata records are not accepted here')


# Used when records from an untrusted source are not expected, as converting a
# record to text evaluates the templates in it
decoders_without_metadata = tuple(reject_metadata if d is decode_metadata else d for d in decoders)


def json_decoder(obj: dict[str, Any], allow_metadata: bool = True) -> Any:  # ruff: ignore[any-type]
    typ = obj.get(CANARY)
    if typ is None:
        return obj
    return (decoders if allow_metadata else decoders_without_metadata)[typ](obj['v'], True)


def msgpack_decoder(code: int, data: bytes, allow_metadata: bool = True) -> Any:  # ruff: ignore[any-type]
    table = decoders if allow_metadata else decoders_without_metadata
    return table[code](msgpack_loads(data, allow_metadata=allow_metadata), False)


def msgpack_loads(dump: Buffer | str, use_list: bool = True, allow_metadata: bool = True) -> Any:  # ruff: ignore[any-type]
    # use_list controls whether msgpack arrays are unpacked as lists or tuples
    import msgpack

    ext_hook = partial(msgpack_decoder, allow_metadata=allow_metadata)
    return msgpack.unpackb(dump, ext_hook=ext_hook, raw=False, use_list=use_list, strict_map_key=False)


def json_loads(data: str | bytes | bytearray, allow_metadata: bool = True) -> Any:  # ruff: ignore[any-type]
    import json

    return json.loads(data, object_hook=partial(json_decoder, allow_metadata=allow_metadata))


def pickle_dumps(data: object) -> bytes:
    import pickle

    return pickle.dumps(data, -1)


def pickle_loads(dump: Buffer) -> Any:  # ruff: ignore[any-type]
    import pickle

    return pickle.loads(dump, encoding='utf-8')  # nosec: only used for calibre's own serialized data
