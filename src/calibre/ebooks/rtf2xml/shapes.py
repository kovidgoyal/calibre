# License: GPLv3 Copyright: 2027, Kovid Goyal <kovid at kovidgoyal.net>

import re

# Floating pictures and text boxes are shapes:
# {\shp{\*\shpinst ...{\sp{\sn pib}{\sv {\pict ...}}}{\shptxt ...}}{\shprslt ...}}
# The \*\shpinst group is ignored when parsing, and the \shprslt group, which is
# a fallback for old software, is optional and when present has a lower quality
# copy of the picture or a drawing object that is also ignored.


SHAPE_WORDS = frozenset({'\\shp', '\\shpgrp'})
RASTER_BLIPS = frozenset({'\\jpegblip', '\\pngblip'})
# Marks the group of the text of a shape, to be moved out of the anchor paragraph
TEXT_BOX = '\\calibretxbx'

PARAGRAPH_ENDS = frozenset({'\\par', '\\cell', '\\sect'})
# Groups whose paragraphs are separate from those of the surrounding text
SEPARATE_TEXT = frozenset({'\\*', '\\footnote', '\\header', '\\headerl', '\\headerr', '\\headerf', '\\footer', '\\footerl', '\\footerr', '\\footerf', TEXT_BOX})
# Control words that produce output
CONTENT_WORDS = re.compile(r'\\(mshex0[0-9a-fA-F]{2}|pict|tab|line|chftn|emdash|endash|bullet|[lr]quote|[lr]dblquote|ob|cb|backslash|[~_-])$')
# Control words for formatting, which has to be restored after a text box
FORMATTING_WORDS = re.compile(
    r'\\(q[lcrjd]|[lr]i|[lr]in|fi|s[ab]|sl|slmult|s|ls|ilvl|intbl|itap|t[xql][a-z]*|brdr[a-z]*|shading|c[bf]pat|keepn?|'
    r'(no)?widctlpar|rtlpar|ltrpar|pagebb|outlinelevel|fs?|b|i|ul[a-z]*|strike|striked|cf|cb|highlight|caps|scaps|v|'
    r'super|sub|nosupersub|lang)(-?\d+)? ?$'
)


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


def is_group_of(tokens: list[str], start: int, *words: str) -> bool:
    """Whether the group starting at start begins with the specified words"""
    head = tokens[start : start + len(words) + 1]
    return len(head) > len(words) and head[0] == '\\{' and all(x.rstrip() == w for x, w in zip(head[1:], words))


def prefer_shppict(tokens: list[str]) -> list[str]:
    """
    Pictures are written as {\\*\\shppict ...}, optionally followed by a copy for
    old software, usually of lower quality, as {\\nonshppict ...}. The former
    would be ignored because of the \\*, so remove it and the copy.
    """
    ans: list[str] = []
    done = 0
    for i in range(len(tokens)):
        if i < done or not is_group_of(tokens, i, '\\*', '\\shppict'):
            continue
        end = group_end(tokens, i)
        has_copy = is_group_of(tokens, end, '\\nonshppict')
        # Metafiles may not be renderable, so prefer the copy for them
        if has_copy and not any(x.rstrip() in RASTER_BLIPS for x in tokens[i:end]):
            continue
        ans += tokens[done : i + 1]
        ans += tokens[i + 2 : end]
        done = group_end(tokens, end) if has_copy else end
    ans += tokens[done:]
    return ans


def is_content(token: str) -> bool:
    if token.startswith('\\'):
        return CONTENT_WORDS.match(token.rstrip()) is not None
    return bool(token.strip())


def pictures_for_shape(shape: list[str]) -> list[str]:
    """The tokens to replace the group of a shape with, empty to leave it unchanged"""
    pictures: list[str] = []
    text_boxes: list[str] = []
    all_raster, has_fallback_picture, in_pib, in_fallback = True, False, False, False
    i = 0
    while i < len(shape):
        word = shape[i].rstrip()
        if word == '\\sn':
            in_pib = shape[i + 1 : i + 2] == ['pib']
        elif word == '\\shprslt':
            in_fallback = True
        elif word == '\\shptxt':
            # the group starts at the bracket before this control word
            end = group_end(shape, i - 1)
            text = extract_shapes(shape[i + 1 : end - 1])
            if any(map(is_content, text)):
                text_boxes += ['\\{', TEXT_BOX, *text, '\\}']
            i = end
            continue
        elif word == '\\pict':
            if in_pib:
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
    if not text_boxes and not all_raster and has_fallback_picture:
        return []
    return pictures + text_boxes


def extract_shapes(tokens: list[str]) -> list[str]:
    """Replace shapes with the pictures and text they contain"""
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
            if replacement := pictures_for_shape(ans[shape_start:]):
                ans[shape_start:] = replacement
            shape_start = -1
    return ans


class Text:
    """A run of paragraphs, such as the body, a footnote or a text box"""

    def __init__(self, start: int, depth: int) -> None:
        self.start, self.depth = start, depth
        self.has_content = False  # whether the current paragraph has any
        self.formatting: list[str] = []
        self.text_boxes: list[list[str]] = []

    def text_box_tokens(self) -> list[str]:
        """The paragraphs of the pending text boxes, without the end of the last one"""
        ans: list[str] = []
        in_table = any(x.rstrip() == '\\intbl' for x in self.formatting)
        for box in self.text_boxes:
            if ans or self.has_content:
                ans.append('\\par')
            ans += ['\\{', '\\pard']
            if in_table:
                ans.append('\\intbl')
            for token in box:
                word = token.rstrip()
                if in_table:
                    # Tables cannot be nested in the cell the box is anchored in
                    if word == '\\cell':
                        token = '\\par'
                    elif word in ('\\row', '\\trowd') or word.startswith('\\cellx'):
                        continue
                ans.append(token)
                if in_table and word == '\\pard':
                    ans.append('\\intbl')
            ans.append('\\}')
        self.text_boxes = []
        return ans


def remove_last_paragraph_end(tokens: list[str]) -> list[str]:
    for i in range(len(tokens) - 1, -1, -1):
        if tokens[i].rstrip() == '\\par':
            return tokens[:i] + tokens[i + 1 :]
        if is_content(tokens[i]):
            break
    return tokens


def place_text_boxes(tokens: list[str]) -> list[str]:
    """Move the text of text boxes after the paragraphs they are anchored in"""
    ans: list[str] = []
    texts = [Text(0, 0)]
    # the formatting in effect outside every open group
    groups: list[tuple[list[str], int]] = []
    for i, token in enumerate(tokens):
        text = texts[-1]
        word = token.rstrip()
        if word == '\\{':
            groups.append((text.formatting, len(text.formatting)))
            if i + 1 < len(tokens) and tokens[i + 1].rstrip() in SEPARATE_TEXT:
                texts.append(Text(len(ans), len(groups)))
        elif word == '\\}':
            if text.depth and text.depth == len(groups):
                if text.text_boxes:
                    ans += text.text_box_tokens()
                texts.pop()
                if ans[text.start + 1].rstrip() == TEXT_BOX:
                    texts[-1].text_boxes.append(remove_last_paragraph_end(ans[text.start + 2 :]))
                    del ans[text.start :]
                    groups.pop()
                    continue
            elif not text.depth and len(groups) == 1 and text.text_boxes:
                # the end of the document
                ans += text.text_box_tokens()
            if groups:
                formatting, size = groups.pop()
                if text is texts[-1]:
                    del formatting[size:]
                    text.formatting = formatting
        elif word in PARAGRAPH_ENDS:
            if text.text_boxes:
                ans += text.text_box_tokens()
                ans += [token, '\\pard', *text.formatting]
                text.has_content = False
                continue
            text.has_content = False
        elif word == '\\pard':
            text.formatting = []
            text.has_content = False
        elif FORMATTING_WORDS.match(word):
            text.formatting.append(token)
        elif is_content(token):
            text.has_content = True
        ans.append(token)
    return ans


def process_shapes_and_pictures(tokens: list[str]) -> list[str]:
    tokens = extract_shapes(prefer_shppict(tokens))
    if TEXT_BOX in tokens:
        tokens = place_text_boxes(tokens)
    return tokens
