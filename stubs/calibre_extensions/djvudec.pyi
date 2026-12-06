from collections.abc import Buffer, Sequence

def render_page(
    width: int,
    height: int,
    gamma_table: Buffer | None,
    sjbz: Buffer | None,
    djbz: Buffer | None,
    bg44_chunks: Sequence[Buffer],
    fg44_chunks: Sequence[Buffer],
    palette_colors: Buffer | None,
    palette_index: Buffer | None,
    /,
) -> bytes: ...
def decode_jb2(sjbz: Buffer, djbz: Buffer | None = None, /) -> tuple[int, int, bytes]: ...
def decode_iw44(chunks: Sequence[Buffer], /) -> tuple[int, int, bytes]: ...
