/*
 * content.cpp
 * Copyright (C) 2026 Kovid Goyal <kovid at kovidgoyal.net>
 *
 * Distributed under terms of the GPL3 license.
 */

// Statistics about what the content streams of pages draw, read without
// rendering them or decoding any images, used to find the scanned pages of
// searchable PDFs made by OCR programs, which have invisible text over them.

#include "global.h"
#include <algorithm>
#include <array>
#include <cctype>
#include <string>
#include <unordered_map>
#include <vector>

using namespace pdf;

namespace {

// A PDF transformation matrix [a b c d e f]
typedef std::array<double, 6> TransformMatrix;

// The matrix that applies m and then n
static TransformMatrix
concat(const TransformMatrix &m, const TransformMatrix &n) {
    return {
        m[0] * n[0] + m[1] * n[2],
        m[0] * n[1] + m[1] * n[3],
        m[2] * n[0] + m[3] * n[2],
        m[2] * n[1] + m[3] * n[3],
        m[4] * n[0] + m[5] * n[2] + n[4],
        m[4] * n[1] + m[5] * n[3] + n[5]};
}

struct GraphicsState {
    TransformMatrix ctm = {1, 0, 0, 1, 0, 0};
    // The text rendering mode, set by Tr, 3 and 7 draw nothing
    int64_t render_mode = 0;
    // The number of bytes per character code of the current font, 2 for the
    // composite (Type0) fonts that OCR programs use
    unsigned bytes_per_code = 1;
    // Whether pdftohtml shows the text of the current font as bold or italic
    bool styled = false;
};

struct PageStats {
    size_t visible_chars = 0, invisible_chars = 0;
    // The invisible characters in a font that pdftohtml shows as bold or
    // italic, so that the slow pass that finds those styles can be skipped
    // for PDFs, such as those of Tesseract, whose invisible text has none
    size_t styled_invisible_chars = 0;
    // The sum of the areas of the images drawn, in the units of the page
    double image_area = 0;
};

// What the content streams need to know about a font
struct FontInfo {
    unsigned bytes_per_code = 1;
    bool styled = false;
};

static bool
name_is_styled(const PdfDictionary &font) {
    const PdfObject *base_font = font.FindKey("BaseFont");
    if (!base_font || !base_font->IsName()) return false;
    std::string name(base_font->GetName().GetString());
    std::transform(name.begin(), name.end(), name.begin(), [](unsigned char c) { return static_cast<char>(std::tolower(c)); });
    return name.find("bold") != std::string::npos || name.find("italic") != std::string::npos || name.find("oblique") != std::string::npos;
}

static bool
descriptor_is_styled(const PdfDictionary &font) {
    const PdfObject *descriptor_obj = font.FindKey("FontDescriptor");
    const PdfDictionary *descriptor;
    if (!descriptor_obj || !descriptor_obj->TryGetDictionary(descriptor)) return false;
    // The Italic and ForceBold flags
    int64_t val;
    const PdfObject *flags = descriptor->FindKey("Flags");
    if (flags && flags->TryGetNumber(val) && (val & ((1 << 6) | (1 << 18)))) return true;
    const PdfObject *weight = descriptor->FindKey("FontWeight");
    // poppler reads the weight as any number, such as 700.0
    double weight_val;
    return weight && weight->TryGetReal(weight_val) && weight_val >= 700;
}

static bool
font_is_styled(const PdfDictionary &font) {
    // As pdftohtml decides it, in HtmlFont of poppler, from the flags and the
    // weight of the descriptor of the font, and the name of the font. A
    // composite font has its descriptor in its descendant font.
    if (name_is_styled(font) || descriptor_is_styled(font)) return true;
    const PdfObject *descendants_obj = font.FindKey("DescendantFonts");
    const PdfArray *descendants;
    if (!descendants_obj || !descendants_obj->TryGetArray(descendants)) return false;
    for (const PdfObject *descendant_obj : descendants->GetIndirectIterator()) {
        const PdfDictionary *descendant;
        if (descendant_obj && descendant_obj->TryGetDictionary(descendant) && (name_is_styled(*descendant) || descriptor_is_styled(*descendant))) return true;
    }
    return false;
}

class FontCache {
    // The FontInfo of the fonts, by their dictionaries, as OCR programs can
    // select the font of each word
    std::unordered_map<const PdfDictionary *, FontInfo> cache;

  public:
    FontInfo
    get(const PdfDictionary *resources, const PdfName &name) {
        if (!resources) return {};
        const PdfObject *fonts_obj = resources->FindKey("Font");
        const PdfDictionary *fonts;
        if (!fonts_obj || !fonts_obj->TryGetDictionary(fonts)) return {};
        const PdfObject *font_obj = fonts->FindKey(name.GetString());
        const PdfDictionary *font;
        if (!font_obj || !font_obj->TryGetDictionary(font)) return {};
        auto it = cache.find(font);
        if (it != cache.end()) return it->second;
        FontInfo ans;
        const PdfObject *subtype = font->FindKey("Subtype");
        if (subtype && subtype->IsName() && subtype->GetName() == "Type0") ans.bytes_per_code = 2;
        ans.styled = font_is_styled(*font);
        cache[font] = ans;
        return ans;
    }
};

static size_t
string_chars(const PdfVariant &var, unsigned bytes_per_code) {
    if (var.IsString()) return var.GetString().GetRawData().size() / bytes_per_code;
    if (!var.IsArray()) return 0;
    size_t ans = 0;
    for (const auto &item : var.GetArray()) {
        if (item.IsString()) ans += item.GetString().GetRawData().size() / bytes_per_code;
    }
    return ans;
}

static double
area(const TransformMatrix &m) {
    // The area of the unit square, in which images are drawn, transformed by m
    double ans = m[0] * m[3] - m[1] * m[2];
    return ans < 0 ? -ans : ans;
}

static PageStats
page_stats(const PdfPage &page, FontCache &fonts) {
    PageStats ans;
    std::vector<GraphicsState> states(1);
    std::vector<const PdfDictionary *> resources;
    const PdfResources *page_resources = static_cast<const PdfCanvas &>(page).GetResources();
    resources.push_back(page_resources ? &page_resources->GetDictionary() : nullptr);
    PdfContentReaderArgs args;
    args.Flags = PdfContentReaderFlags::SkipFetchInlineImages;
    PdfContentStreamReader reader(page, args);
    PdfContent content;
    while (reader.TryReadNext(content)) {
        GraphicsState &state = states.back();
        const PdfVariantStack &stack = content->Stack;
        switch (content.GetType()) {
            case PdfContentType::Operator:
                switch (content->Operator) {
                    case PdfOperator::q: states.push_back(state); break;
                    case PdfOperator::Q:
                        if (states.size() > 1) states.pop_back();
                        break;
                    case PdfOperator::cm:
                        if (stack.GetSize() >= 6) {
                            TransformMatrix m;
                            bool ok = true;
                            for (unsigned i = 0; i < 6; i++) {
                                // The operands are numbered from the last one
                                double val;
                                if (stack[5 - i].TryGetReal(val)) m[i] = val;
                                else ok = false;
                            }
                            if (ok) state.ctm = concat(m, state.ctm);
                        }
                        break;
                    case PdfOperator::Tr:
                        if (stack.GetSize() >= 1) {
                            int64_t mode;
                            if (stack[0].TryGetNumber(mode)) state.render_mode = mode;
                        }
                        break;
                    case PdfOperator::Tf:
                        if (stack.GetSize() >= 2 && stack[1].IsName()) {
                            FontInfo info = fonts.get(resources.back(), stack[1].GetName());
                            state.bytes_per_code = info.bytes_per_code;
                            state.styled = info.styled;
                        }
                        break;
                    case PdfOperator::Tj:
                    case PdfOperator::TJ:
                    case PdfOperator::Quote:
                    case PdfOperator::DoubleQuote:
                        if (stack.GetSize() >= 1) {
                            size_t n = string_chars(stack[0], state.bytes_per_code);
                            if (state.render_mode == 3 || state.render_mode == 7) {
                                ans.invisible_chars += n;
                                if (state.styled) ans.styled_invisible_chars += n;
                            } else ans.visible_chars += n;
                        }
                        break;
                    default: break;
                }
                break;
            case PdfContentType::ImageDictionary: ans.image_area += area(state.ctm); break;
            case PdfContentType::DoXObject:
                if (content->XObject && content->XObject->GetType() == PdfXObjectType::Image) ans.image_area += area(state.ctm);
                break;
            case PdfContentType::BeginFormXObject: {
                // A form is drawn as if surrounded by q and Q, with its matrix
                // concatenated to the current one, and has its own resources
                GraphicsState form_state = state;
                const PdfXObjectForm *form = content->XObject ? dynamic_cast<const PdfXObjectForm *>(content->XObject.get()) : nullptr;
                const PdfDictionary *form_resources = resources.back();
                if (form) {
                    double m[6];
                    form->GetMatrix().ToArray(m);
                    form_state.ctm = concat({m[0], m[1], m[2], m[3], m[4], m[5]}, state.ctm);
                    if (form->GetResources()) form_resources = &form->GetResources()->GetDictionary();
                }
                states.push_back(form_state);
                resources.push_back(form_resources);
                break;
            }
            case PdfContentType::EndFormXObject:
                if (states.size() > 1) states.pop_back();
                if (resources.size() > 1) resources.pop_back();
                break;
            default: break;
        }
    }
    return ans;
}

static PyObject *
page_content_stats(PDFDoc *self, PyObject *args) {
    const PdfPageCollection &pages = self->doc->GetPages();
    unsigned count = pages.GetCount();
    pyunique_ptr ans(PyList_New(count));
    if (!ans) return NULL;
    FontCache fonts;
    for (unsigned i = 0; i < count; i++) {
        PyObject *item;
        try {
            const PdfPage &page = pages.GetPageAt(i);
            PageStats stats = page_stats(page, fonts);
            Rect rect = page.GetRect();
            double page_area = rect.Width * rect.Height;
            item = Py_BuildValue(
                "nndn",
                (Py_ssize_t)stats.visible_chars,
                (Py_ssize_t)stats.invisible_chars,
                page_area > 0 ? stats.image_area / page_area : 0.0,
                (Py_ssize_t)stats.styled_invisible_chars);
        } catch (const PdfError &) {
            // The page cannot be read, which the caller treats as not known
            item = Py_NewRef(Py_None);
        }
        if (!item) return NULL;
        PyList_SET_ITEM(ans.get(), i, item);
    }
    return ans.release();
}

} // namespace

PYWRAP(page_content_stats)
