# License: GPLv3 Copyright: 2027, Kovid Goyal <kovid at kovidgoyal.net>

# Floating pictures are stored in shapes, as the value of the pib property:
# {\shp{\*\shpinst ...{\sp{\sn pib}{\sv {\pict ...}}}}{\shprslt ...}}
# The \*\shpinst group is ignored when parsing, and the \shprslt group, which is
# a fallback for old software, is optional and when present has a lower quality
# copy of the picture.

SHAPE_WORDS = frozenset({'\\shp', '\\shpgrp'})
RASTER_BLIPS = frozenset({'\\jpegblip', '\\pngblip'})


def group_end(tokens: list[str], start: int) -> int:
    """The index after the closing bracket of the group that starts at start"""
    depth = 0
    for i in range(start, len(tokens)):
        if tokens[i] == '\\{':
            depth += 1
        elif tokens[i] == '\\}':
            depth -= 1
            if not depth:
                return i + 1
    return len(tokens)


def pictures_for_shape(shape: list[str]) -> list[str]:
    """The tokens to replace the group of a shape with, empty to leave it unchanged"""
    pictures: list[str] = []
    all_raster, has_fallback_picture, in_pib, in_fallback = True, False, False, False
    i = 0
    while i < len(shape):
        word = shape[i].rstrip()
        if word == '\\sn':
            in_pib = shape[i + 1 : i + 2] == ['pib']
        elif word == '\\shprslt':
            in_fallback = True
        elif word == '\\pict':
            if in_pib:
                # the pict group starts at the bracket before this control word
                end = group_end(shape, i - 1)
                picture = shape[i - 1 : end]
                pictures += picture
                all_raster = all_raster and any(x.rstrip() in RASTER_BLIPS for x in picture)
                in_pib = False
                i = end
                continue
            has_fallback_picture = has_fallback_picture or in_fallback
        i += 1
    # Metafiles may not be renderable, so prefer the fallback for them
    return pictures if all_raster or not has_fallback_picture else []


def extract_shape_pictures(tokens: list[str]) -> list[str]:
    """Replace shapes that contain pictures with the pictures"""
    ans: list[str] = []
    starts: list[int] = []
    shape_start = -1  # position of the outermost open shape group
    for token in tokens:
        if token == '\\{':
            starts.append(len(ans))
        elif shape_start < 0 and starts and starts[-1] == len(ans) - 1 and token.rstrip() in SHAPE_WORDS:
            shape_start = starts[-1]
        ans.append(token)
        if token == '\\}' and starts and starts.pop() == shape_start:
            if pictures := pictures_for_shape(ans[shape_start:]):
                ans[shape_start:] = pictures
            shape_start = -1
    return ans
