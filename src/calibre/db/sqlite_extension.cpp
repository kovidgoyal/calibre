/*
 * sqlite_extension.cpp
 * Copyright (C) 2021 Kovid Goyal <kovid at kovidgoyal.net>
 *
 * Distributed under terms of the GPL3 license.
 */

#define PY_SSIZE_T_CLEAN
#define UNICODE
#include <Python.h>
#include <stdlib.h>
#include <algorithm>
#include <map>
#include <string>
#include <vector>
#include <unordered_map>
#include <mutex>
#include <cstring>
#include <sqlite3ext.h>
#include <unicode/unistr.h>
#include <unicode/uchar.h>
#include <unicode/translit.h>
#include <unicode/errorcode.h>
#include <unicode/brkiter.h>
#include <unicode/uscript.h>
#if __has_include(<libstemmer.h>)
#include <libstemmer.h>
#else
#include <libstemmer/libstemmer.h>
#endif
#include "../utils/cpp_binding.h"
SQLITE_EXTENSION_INIT1

typedef int (*token_callback_func)(void *, int, const char *, int, int, int);


// Converting SQLITE text to ICU strings {{{
// UTF-8 decode taken from: https://bjoern.hoehrmann.de/utf-8/decoder/dfa/

static const uint8_t utf8_data[] = {
    0,   0,   0,   0,   0,   0,   0,   0,   0,   0,   0,   0,   0,   0,   0,   0,   0, 0, 0, 0, 0, 0, 0, 0, 0, 0, 0, 0, 0, 0, 0, 0, // 00..1f
    0,   0,   0,   0,   0,   0,   0,   0,   0,   0,   0,   0,   0,   0,   0,   0,   0, 0, 0, 0, 0, 0, 0, 0, 0, 0, 0, 0, 0, 0, 0, 0, // 20..3f
    0,   0,   0,   0,   0,   0,   0,   0,   0,   0,   0,   0,   0,   0,   0,   0,   0, 0, 0, 0, 0, 0, 0, 0, 0, 0, 0, 0, 0, 0, 0, 0, // 40..5f
    0,   0,   0,   0,   0,   0,   0,   0,   0,   0,   0,   0,   0,   0,   0,   0,   0, 0, 0, 0, 0, 0, 0, 0, 0, 0, 0, 0, 0, 0, 0, 0, // 60..7f
    1,   1,   1,   1,   1,   1,   1,   1,   1,   1,   1,   1,   1,   1,   1,   1,   9, 9, 9, 9, 9, 9, 9, 9, 9, 9, 9, 9, 9, 9, 9, 9, // 80..9f
    7,   7,   7,   7,   7,   7,   7,   7,   7,   7,   7,   7,   7,   7,   7,   7,   7, 7, 7, 7, 7, 7, 7, 7, 7, 7, 7, 7, 7, 7, 7, 7, // a0..bf
    8,   8,   2,   2,   2,   2,   2,   2,   2,   2,   2,   2,   2,   2,   2,   2,   2, 2, 2, 2, 2, 2, 2, 2, 2, 2, 2, 2, 2, 2, 2, 2, // c0..df
    0xa, 0x3, 0x3, 0x3, 0x3, 0x3, 0x3, 0x3, 0x3, 0x3, 0x3, 0x3, 0x3, 0x4, 0x3, 0x3,                                                 // e0..ef
    0xb, 0x6, 0x6, 0x6, 0x5, 0x8, 0x8, 0x8, 0x8, 0x8, 0x8, 0x8, 0x8, 0x8, 0x8, 0x8,                                                 // f0..ff
    0x0, 0x1, 0x2, 0x3, 0x5, 0x8, 0x7, 0x1, 0x1, 0x1, 0x4, 0x6, 0x1, 0x1, 0x1, 0x1,                                                 // s0..s0
    1,   1,   1,   1,   1,   1,   1,   1,   1,   1,   1,   1,   1,   1,   1,   1,   1, 0, 1, 1, 1, 1, 1, 0, 1, 0, 1, 1, 1, 1, 1, 1, // s1..s2
    1,   2,   1,   1,   1,   1,   1,   2,   1,   2,   1,   1,   1,   1,   1,   1,   1, 1, 1, 1, 1, 1, 1, 2, 1, 1, 1, 1, 1, 1, 1, 1, // s3..s4
    1,   2,   1,   1,   1,   1,   1,   1,   1,   2,   1,   1,   1,   1,   1,   1,   1, 1, 1, 1, 1, 1, 1, 3, 1, 3, 1, 1, 1, 1, 1, 1, // s5..s6
    1,   3,   1,   1,   1,   1,   1,   3,   1,   3,   1,   1,   1,   1,   1,   1,   1, 3, 1, 1, 1, 1, 1, 1, 1, 1, 1, 1, 1, 1, 1, 1, // s7..s8
};


// The decoder has more states than these two, so the type cannot be an enum
typedef uint8_t UTF8State;
static const UTF8State UTF8_ACCEPT = 0, UTF8_REJECT = 1;

uint32_t
decode_utf8(UTF8State *state, uint32_t *codep, uint8_t byte) {
    uint32_t type = utf8_data[byte];

    *codep = (*state != UTF8_ACCEPT) ? (byte & 0x3fu) | (*codep << 6) : (0xff >> type) & (byte);

    *state = utf8_data[256 + *state * 16 + type];
    return *state;
}


static void
populate_icu_string(const char *text, int text_sz, icu::UnicodeString &str, std::vector<int> &byte_offsets) {
    UTF8State state = UTF8_ACCEPT, prev = UTF8_ACCEPT;
    uint32_t codep = 0;
    for (int i = 0, pos = 0; i < text_sz; i++) {
        switch (decode_utf8(&state, &codep, text[i])) {
            case UTF8_ACCEPT: {
                size_t sz = str.length();
                str.append((UChar32)codep);
                sz = str.length() - sz;
                for (size_t x = 0; x < sz; x++) byte_offsets.push_back(pos);
                pos = i + 1;
            } break;
            case UTF8_REJECT:
                state = UTF8_ACCEPT;
                if (prev != UTF8_ACCEPT && i > 0) i--;
                break;
        }
        prev = state;
    }
    byte_offsets.push_back(text_sz);
}
// }}}

static char ui_language[16] = {'e', 'n', 0};
static std::mutex global_mutex;

class IteratorDescription {
  public:
    const char *language;
    UScriptCode script;
};

class Stemmer {
  private:
    struct sb_stemmer *handle;
    char lang_name[32];

  public:
    Stemmer() : handle(NULL), lang_name() {}
    Stemmer(const char *lang) {
        size_t len = strlen(lang);
        for (size_t i = 0; i < sizeof(lang_name) - 1 && i < len; i++) {
            lang_name[i] = lang[i];
            if ('A' <= lang_name[i] && lang_name[i] <= 'Z') lang_name[i] += 'a' - 'A';
        }
        lang_name[std::min(len, sizeof(lang_name) - 1)] = 0;
        handle = sb_stemmer_new(lang_name, NULL);
    }
    const char *
    language_name() const {
        return lang_name;
    }

    ~Stemmer() {
        if (handle) {
            sb_stemmer_delete(handle);
            handle = NULL;
        }
    }

    const char *
    stem(const char *token, size_t token_sz, int *sz) {
        const char *ans = NULL;
        *sz = 0;
        if (handle) {
            ans = reinterpret_cast<const char *>(sb_stemmer_stem(handle, reinterpret_cast<const sb_symbol *>(token), (int)token_sz));
            if (ans) *sz = sb_stemmer_length(handle);
        }
        return ans;
    }

    explicit
    operator bool() const noexcept {
        return handle != NULL;
    }
};

typedef std::unique_ptr<icu::BreakIterator> BreakIterator;
typedef std::unique_ptr<Stemmer> StemmerPtr;
static const std::string empty_string("");

class Tokenizer {
  private:
    bool remove_diacritics, stem_words;
    std::unique_ptr<icu::Transliterator> diacritics_remover;
    std::vector<int> byte_offsets;
    std::string token_buf, current_ui_language;
    token_callback_func current_callback;
    void *current_callback_ctx;
    std::unordered_map<std::string, BreakIterator> iterators;
    std::unordered_map<std::string, StemmerPtr> stemmers;

    bool
    is_token_char(UChar32 ch) const {
        switch (u_charType(ch)) {
            case U_UPPERCASE_LETTER:
            case U_LOWERCASE_LETTER:
            case U_TITLECASE_LETTER:
            case U_MODIFIER_LETTER:
            case U_OTHER_LETTER:
            case U_DECIMAL_DIGIT_NUMBER:
            case U_LETTER_NUMBER:
            case U_OTHER_NUMBER:
            case U_CURRENCY_SYMBOL:
            case U_OTHER_SYMBOL:
            case U_PRIVATE_USE_CHAR: return true;
            default: break; ;
        }
        return false;
    }

    int
    send_token(const icu::UnicodeString &token, int32_t start_offset, int32_t end_offset, StemmerPtr &stemmer, int flags = 0) {
        token_buf.clear();
        token_buf.reserve(4 * token.length());
        token.toUTF8String(token_buf);
        const char *root = token_buf.c_str();
        int sz = (int)token_buf.size();
        if (stem_words && stemmer->operator bool()) {
            root = stemmer->stem(root, sz, &sz);
            if (!root) {
                root = token_buf.c_str();
                sz = (int)token_buf.size();
            }
        }
        return current_callback(current_callback_ctx, flags, root, (int)sz, byte_offsets.at(start_offset), byte_offsets.at(end_offset));
    }

    const char *
    iterator_language_for_script(UScriptCode script) const {
        switch (script) {
            default: return "";
            case USCRIPT_THAI:
            case USCRIPT_LAO: return "th_TH";
            case USCRIPT_KHMER: return "km_KH";
            case USCRIPT_MYANMAR: return "my_MM";
            case USCRIPT_HIRAGANA:
            case USCRIPT_KATAKANA: return "ja_JP";
            case USCRIPT_HANGUL: return "ko_KR";
            case USCRIPT_HAN:
            case USCRIPT_SIMPLIFIED_HAN:
            case USCRIPT_TRADITIONAL_HAN:
            case USCRIPT_HAN_WITH_BOPOMOFO: return "zh";
        }
    }

    bool
    at_script_boundary(IteratorDescription &current, UChar32 next_codepoint) const {
        icu::ErrorCode err;
        UScriptCode script = uscript_getScript(next_codepoint, err);
        if (script == USCRIPT_COMMON || script == USCRIPT_INVALID_CODE || script == USCRIPT_INHERITED || current.script == script) return false;
        const char *lang = iterator_language_for_script(script);
        if (strcmp(current.language, lang) == 0) return false;
        current.script = script;
        current.language = lang;
        return true;
    }

    void
    ensure_basic_iterator(void) {
        std::lock_guard<std::mutex> lock(global_mutex);
        if (current_ui_language != ui_language || iterators.find(empty_string) == iterators.end()) {
            current_ui_language.clear();
            current_ui_language = ui_language;
            icu::ErrorCode status;
            if (current_ui_language.empty()) {
                iterators[empty_string] = BreakIterator(icu::BreakIterator::createWordInstance(icu::Locale::getDefault(), status));
            } else {
                ensure_lang_iterator(ui_language);
            }
        }
    }

    BreakIterator &
    ensure_lang_iterator(const char *lang = "") {
        auto ans = iterators.find(lang);
        if (ans == iterators.end()) {
            icu::ErrorCode status;
            iterators[lang] = BreakIterator(icu::BreakIterator::createWordInstance(icu::Locale::createCanonical(lang), status));
            if (status.isFailure()) { iterators[lang] = BreakIterator(icu::BreakIterator::createWordInstance(icu::Locale::getDefault(), status)); }
            ans = iterators.find(lang);
        }
        return ans->second;
    }

    StemmerPtr &
    ensure_stemmer(const char *lang = "") {
        if (!lang[0]) lang = current_ui_language.c_str();
        auto ans = stemmers.find(lang);
        if (ans == stemmers.end()) {
            stemmers[lang] = stem_words ? std::make_unique<Stemmer>(lang) : std::make_unique<Stemmer>();
            ans = stemmers.find(lang);
        }
        return ans->second;
    }

    int
    tokenize_script_block(
        const icu::UnicodeString &str,
        int32_t block_start,
        int32_t block_limit,
        bool for_query_or_aux,
        bool offsets_only,
        token_callback_func callback,
        void *callback_ctx,
        BreakIterator &word_iterator,
        StemmerPtr &stemmer) {
        word_iterator->setText(str.tempSubStringBetween(block_start, block_limit));
        int32_t token_start_pos = word_iterator->first() + block_start, token_end_pos;
        int rc = SQLITE_OK;
        do {
            token_end_pos = word_iterator->next();
            if (token_end_pos == icu::BreakIterator::DONE) token_end_pos = block_limit;
            else token_end_pos += block_start;
            if (token_end_pos > token_start_pos) {
                bool is_token = false;
                for (int32_t pos = token_start_pos; !is_token && pos < token_end_pos; pos = str.moveIndex32(pos, 1)) {
                    if (is_token_char(str.char32At(pos))) is_token = true;
                }
                if (is_token) {
                    if (offsets_only) {
                        rc = callback(callback_ctx, 0, "", 0, byte_offsets.at(token_start_pos), byte_offsets.at(token_end_pos));
                        if (rc != SQLITE_OK) return rc;
                        token_start_pos = token_end_pos;
                        continue;
                    }
                    icu::UnicodeString token(str, token_start_pos, token_end_pos - token_start_pos);
                    token.foldCase();
                    if ((rc = send_token(token, token_start_pos, token_end_pos, stemmer)) != SQLITE_OK) return rc;
                    if (!for_query_or_aux && remove_diacritics) {
                        icu::UnicodeString tt(str, token_start_pos, token_end_pos - token_start_pos);
                        diacritics_remover->transliterate(tt);
                        tt.foldCase();
                        if (tt != token) {
                            if ((rc = send_token(tt, token_start_pos, token_end_pos, stemmer, FTS5_TOKEN_COLOCATED)) != SQLITE_OK) return rc;
                        }
                    }
                }
            }
            token_start_pos = token_end_pos;
        } while (token_end_pos < block_limit);
        return rc;
    }

  public:
    int constructor_error;

    Tokenizer(const char **args, int nargs, bool stem_words = false)
        : remove_diacritics(true), stem_words(stem_words), diacritics_remover(), byte_offsets(), token_buf(), current_ui_language(""), current_callback(NULL),
          current_callback_ctx(NULL), iterators(), stemmers(),

          constructor_error(SQLITE_OK) {
        for (int i = 0; i < nargs; i++) {
            if (strcmp(args[i], "remove_diacritics") == 0) {
                i++;
                if (i < nargs && strcmp(args[i], "0") == 0) remove_diacritics = false;
            } else if (strcmp(args[i], "stem_words") == 0) {
                i++;
                if (i < nargs && strcmp(args[i], "0") == 0) stem_words = false;
                else stem_words = true;
            }
        }
        if (remove_diacritics) {
            icu::ErrorCode status;
            diacritics_remover.reset(icu::Transliterator::createInstance("NFD; [:M:] Remove; NFC", UTRANS_FORWARD, status));
            if (status.isFailure()) {
                fprintf(stderr, "Failed to create ICU transliterator to remove diacritics with error: %s\n", status.errorName());
                constructor_error = SQLITE_INTERNAL;
                diacritics_remover.reset(NULL);
                remove_diacritics = false;
            }
        }
        std::lock_guard<std::mutex> lock(global_mutex);
        current_ui_language = ui_language;
    }

    int
    tokenize(void *callback_ctx, int flags, const char *text, int text_sz, token_callback_func callback) {
        ensure_basic_iterator();
        current_callback = callback;
        current_callback_ctx = callback_ctx;
        icu::UnicodeString str(text_sz, 0, 0);
        byte_offsets.clear();
        byte_offsets.reserve(text_sz + 8);
        populate_icu_string(text, text_sz, str, byte_offsets);
        int32_t offset = str.getChar32Start(0);
        int rc = SQLITE_OK;
        const bool for_query_or_aux = (flags & (FTS5_TOKENIZE_QUERY | FTS5_TOKENIZE_AUX)) != 0;
        // Auxiliary functions such as snippet() and highlight() only use the
        // positions of the tokens, so do not waste time producing their text
        const bool offsets_only = (flags & FTS5_TOKENIZE_AUX) != 0;
        IteratorDescription state;
        state.language = "";
        state.script = USCRIPT_COMMON;
        int32_t start_script_block_at = offset;
        auto word_iterator = std::ref(ensure_lang_iterator(state.language));
        auto stemmer = std::ref(ensure_stemmer(state.language));
        while (offset < str.length()) {
            UChar32 ch = str.char32At(offset);
            if (at_script_boundary(state, ch)) {
                if (offset > start_script_block_at) {
                    if ((rc = tokenize_script_block(
                             str, start_script_block_at, offset, for_query_or_aux, offsets_only, callback, callback_ctx, word_iterator, stemmer)) != SQLITE_OK)
                        return rc;
                }
                start_script_block_at = offset;
                word_iterator = ensure_lang_iterator(state.language);
                stemmer = ensure_stemmer(state.language);
            }
            offset = str.moveIndex32(offset, 1);
        }
        if (offset > start_script_block_at) {
            rc = tokenize_script_block(str, start_script_block_at, offset, for_query_or_aux, offsets_only, callback, callback_ctx, word_iterator, stemmer);
        }
        return rc;
    }
};

// Snippets {{{
// The calibre_snippets() auxiliary function returns several snippets from a
// document as a JSON array of strings, where SQLite's snippet() function
// returns only one. The first is the snippet snippet() returns, the others are
// centered on the earliest matches it does not contain, without overlapping.
// Its arguments are those of snippet() followed by the maximum number of
// snippets. The document is tokenized only once. The choice of the first
// snippet and the highlighting are ported from snippet() and highlight() in
// SQLite's ext/fts5/fts5_aux.c, which is in the public domain.

// The offset and size are in tokens
struct PhraseInstance {
    int phrase, offset, size;
};
// Inclusive token positions, or for TokenSpan, the byte offsets of a token
struct TokenRange {
    int start, end;
};
typedef TokenRange TokenSpan;

struct DocumentTokens {
    const char *text;
    std::vector<TokenSpan> tokens;
    std::vector<int> sentence_starts;
};

static int
collect_tokens(void *ctx, int flags, const char *token, int token_sz, int start, int end) {
    (void)token;
    (void)token_sz;
    if (flags & FTS5_TOKEN_COLOCATED) return SQLITE_OK;
    DocumentTokens *d = reinterpret_cast<DocumentTokens *>(ctx);
    try {
        const int pos = static_cast<int>(d->tokens.size());
        if (pos > 0) {
            // A token preceded by whitespace after a full stop or colon starts a sentence, as in snippet()
            int i;
            char c = 0;
            for (i = start - 1; i >= 0; i--) {
                c = d->text[i];
                if (c != ' ' && c != '\t' && c != '\n' && c != '\r') break;
            }
            if (i != start - 1 && (c == '.' || c == ':')) d->sentence_starts.push_back(pos);
        } else d->sentence_starts.push_back(0);
        d->tokens.push_back({start, end});
    } catch (std::bad_alloc const &) { return SQLITE_NOMEM; }
    return SQLITE_OK;
}

class SnippetMaker {
    const std::vector<PhraseInstance> &instances; // in the order of xInst(), which is by offset
    const bool sorted;
    const int num_phrases, doc_size, num_tokens;
    const DocumentTokens &doc;
    const int doc_len;
    const std::string open, close, ellipsis;
    std::vector<TokenRange> coalesced; // overlapping phrase instances are highlighted as one

    size_t
    first_instance_at_or_after(int offset) const {
        if (!sorted) return 0;
        return std::lower_bound(instances.begin(), instances.end(), offset, [](const PhraseInstance &x, int o) { return x.offset < o; }) - instances.begin();
    }

  public:
    SnippetMaker(
        const std::vector<PhraseInstance> &instances,
        int num_phrases,
        int doc_size,
        int num_tokens,
        const DocumentTokens &doc,
        int doc_len,
        const char *open,
        const char *close,
        const char *ellipsis)
        : instances(instances),
          sorted(std::is_sorted(instances.begin(), instances.end(), [](const PhraseInstance &a, const PhraseInstance &b) { return a.offset < b.offset; })),
          num_phrases(num_phrases), doc_size(doc_size), num_tokens(num_tokens), doc(doc), doc_len(doc_len), open(open), close(close), ellipsis(ellipsis),
          coalesced() {
        for (const auto &x : instances) {
            const int end = x.offset + x.size - 1;
            if (coalesced.size() && x.offset <= coalesced.back().end) coalesced.back().end = std::max(coalesced.back().end, end);
            else coalesced.push_back({x.offset, end});
        }
    }

    // The score of the snippet starting at pos and, if adjusted is not NULL,
    // the start that centers its matches, as fts5SnippetScore() computes them
    int
    score(int pos, int *adjusted) const {
        std::vector<bool> seen(num_phrases);
        int ans = 0, first = -1, last = 0;
        const long long end = static_cast<long long>(pos) + num_tokens;
        for (size_t i = first_instance_at_or_after(pos); i < instances.size(); i++) {
            const PhraseInstance &x = instances[i];
            if (x.offset >= pos && x.offset < end) {
                ans += seen[x.phrase] ? 1 : 1000;
                seen[x.phrase] = true;
                if (first < 0) first = x.offset;
                last = x.offset + x.size;
            } else if (sorted && x.offset >= end) break;
        }
        if (adjusted) {
            long long adj = first - (num_tokens - (last - first)) / 2;
            if (adj + num_tokens > doc_size) adj = doc_size - num_tokens;
            if (adj < 0) adj = 0;
            *adjusted = static_cast<int>(adj);
        }
        return ans;
    }

    // The first token of the snippet snippet() returns
    int
    best_start() const {
        int best_score = 0, ans = 0;
        const std::vector<int> &ss = doc.sentence_starts;
        // Only a strictly higher score replaces the best one, so a start that
        // has already been scored is skipped. There is an instance per phrase
        // for each match, so this matters for queries with many phrases.
        int scored_offset = -1;
        size_t scored_sentence = SIZE_MAX;
        for (const auto &x : instances) {
            if (x.offset == scored_offset) continue;
            scored_offset = x.offset;
            int adjusted, s = score(x.offset, &adjusted);
            if (s > best_score) {
                best_score = s;
                ans = adjusted;
            }
            if (ss.size() && doc_size > num_tokens) {
                // The start of the sentence containing this match
                size_t jj = std::upper_bound(ss.begin(), ss.end(), x.offset) - ss.begin();
                jj = jj ? jj - 1 : 0;
                if (ss[jj] < x.offset && jj != scored_sentence) {
                    scored_sentence = jj;
                    s = score(ss[jj], NULL) + (ss[jj] == 0 ? 120 : 100);
                    if (s > best_score) {
                        best_score = s;
                        ans = ss[jj];
                    }
                }
            }
        }
        return ans;
    }

    // The text of the tokens from range_start to range_end with matches highlighted, as fts5HighlightCb() produces it
    std::string
    text(int range_start, int range_end) const {
        std::string ans;
        if (range_start > 0) ans += ellipsis;
        size_t ci =
            std::lower_bound(coalesced.begin(), coalesced.end(), range_start, [](const TokenRange &x, int o) { return x.start < o; }) - coalesced.begin();
        int offset = 0;
        bool is_open = false;
        auto append = [&](int start, int end) { ans.append(doc.text + start, end - start); };
        const int stop = std::min(range_end, static_cast<int>(doc.tokens.size()) - 1);
        for (int pos = range_start; pos <= stop; pos++) {
            const TokenSpan &t = doc.tokens[pos];
            int cstart = ci < coalesced.size() ? coalesced[ci].start : -1, cend = ci < coalesced.size() ? coalesced[ci].end : -1;
            if (range_start && pos == range_start) offset = t.start;
            if (is_open && (pos <= cstart || cstart < 0) && t.start > offset) {
                ans += close;
                is_open = false;
            }
            if (pos == cstart && !is_open) {
                append(offset, t.start);
                ans += open;
                offset = t.start;
                is_open = true;
            }
            if (pos == cend) {
                if (!is_open) {
                    ans += open;
                    is_open = true;
                }
                append(offset, t.end);
                offset = t.end;
                ci++;
                cstart = ci < coalesced.size() ? coalesced[ci].start : -1;
            }
            if (pos == range_end) {
                if (is_open) {
                    if (cstart >= 0 && pos >= cstart) {
                        append(offset, t.end);
                        offset = t.end;
                    }
                    ans += close;
                    is_open = false;
                }
                append(offset, t.end);
                offset = t.end;
            }
        }
        if (is_open) ans += close;
        if (range_end >= doc_size - 1) append(offset, doc_len);
        else ans += ellipsis;
        return ans;
    }

    std::vector<std::string>
    snippets(int max_snippets) const {
        std::vector<std::string> ans;
        const int first = best_start();
        // The token ranges of the snippets so far, which do not overlap, as start to end
        std::map<int, int> taken{{first, first + num_tokens - 1}};
        ans.push_back(text(first, first + num_tokens - 1));
        const int last_token = static_cast<int>(doc.tokens.size()) - 1;
        for (const auto &c : coalesced) {
            if (static_cast<int>(ans.size()) >= max_snippets) break;
            // Only the ranges on either side of the match need to be checked
            int lo = 0, hi = last_token;
            const auto next = taken.upper_bound(c.end);
            if (next != taken.end()) hi = std::min(hi, next->first - 1);
            if (next != taken.begin()) {
                const int prev_end = std::prev(next)->second;
                if (prev_end >= c.start) continue;
                lo = prev_end + 1;
            }
            // Center the snippet on the match, within the tokens no other snippet has
            int begin = c.start - std::max(0, num_tokens - (c.end - c.start + 1)) / 2;
            int end = begin + num_tokens - 1;
            if (end > hi) {
                begin -= end - hi;
                end = hi;
            }
            if (begin < lo) {
                begin = lo;
                end = std::min(hi, begin + num_tokens - 1);
            }
            taken.emplace(begin, end);
            std::string s = text(begin, end);
            // The same passage can occur more than once in a document
            if (std::find(ans.begin(), ans.end(), s) == ans.end()) ans.push_back(std::move(s));
        }
        return ans;
    }
};

static void
append_json_string(std::string &out, const std::string &s) {
    static const char hex[] = "0123456789abcdef";
    out += '"';
    for (const unsigned char c : s) {
        if (c == '"' || c == '\\') {
            out += '\\';
            out += static_cast<char>(c);
        } else if (c < 0x20) {
            out += "\\u00";
            out += hex[c >> 4];
            out += hex[c & 0xf];
        } else out += static_cast<char>(c);
    }
    out += '"';
}

static void
calibre_snippets(const Fts5ExtensionApi *api, Fts5Context *fts, sqlite3_context *ctx, int num_args, sqlite3_value **args) {
    if (num_args != 6) {
        sqlite3_result_error(ctx, "wrong number of arguments to function calibre_snippets()", -1);
        return;
    }
    const int col = sqlite3_value_int(args[0]);
    auto text_arg = [&](int i) {
        const char *ans = reinterpret_cast<const char *>(sqlite3_value_text(args[i]));
        return ans ? ans : "";
    };
    const int num_tokens = static_cast<int>(std::min(std::max(sqlite3_value_int64(args[4]), static_cast<sqlite3_int64>(0)), static_cast<sqlite3_int64>(64)));
    const int max_snippets = std::max(1, sqlite3_value_int(args[5]));
    try {
        int rc, num_instances, doc_len, doc_size;
        DocumentTokens doc{};
        if ((rc = api->xColumnText(fts, col, &doc.text, &doc_len)) != SQLITE_OK || (rc = api->xColumnSize(fts, col, &doc_size)) != SQLITE_OK ||
            (rc = api->xInstCount(fts, &num_instances)) != SQLITE_OK) {
            sqlite3_result_error_code(ctx, rc);
            return;
        }
        if (!doc.text) {
            sqlite3_result_text(ctx, "[]", -1, SQLITE_STATIC);
            return;
        }
        std::vector<PhraseInstance> instances;
        for (int i = 0; i < num_instances; i++) {
            int phrase, icol, offset;
            if ((rc = api->xInst(fts, i, &phrase, &icol, &offset)) != SQLITE_OK) {
                sqlite3_result_error_code(ctx, rc);
                return;
            }
            if (icol != col) continue;
            if (offset > doc_size) {
                sqlite3_result_error_code(ctx, SQLITE_CORRUPT_VTAB);
                return;
            }
            instances.push_back({phrase, offset, api->xPhraseSize(fts, phrase)});
        }
        if ((rc = api->xTokenize(fts, doc.text, doc_len, &doc, collect_tokens)) != SQLITE_OK) {
            sqlite3_result_error_code(ctx, rc);
            return;
        }
        SnippetMaker maker(instances, api->xPhraseCount(fts), doc_size, num_tokens, doc, doc_len, text_arg(1), text_arg(2), text_arg(3));
        std::string ans = "[";
        for (const auto &s : maker.snippets(max_snippets)) {
            if (ans.size() > 1) ans += ',';
            append_json_string(ans, s);
        }
        ans += ']';
        sqlite3_result_text64(ctx, ans.c_str(), ans.size(), SQLITE_TRANSIENT, SQLITE_UTF8);
    } catch (std::bad_alloc const &) { sqlite3_result_error_nomem(ctx); } catch (...) {
        sqlite3_result_error(ctx, "unknown error in calibre_snippets()", -1);
    }
}
// }}}

// boilerplate {{{
static int
fts5_api_from_db(sqlite3 *db, fts5_api **ppApi) {
    sqlite3_stmt *pStmt = 0;
    *ppApi = 0;
    int rc = sqlite3_prepare(db, "SELECT fts5(?1)", -1, &pStmt, 0);
    if (rc == SQLITE_OK) {
        sqlite3_bind_pointer(pStmt, 1, reinterpret_cast<void *>(ppApi), "fts5_api_ptr", 0);
        (void)sqlite3_step(pStmt);
        rc = sqlite3_finalize(pStmt);
    }
    return rc;
}

static int
_tok_create(void *sqlite3, const char **azArg, int nArg, Fts5Tokenizer **ppOut, bool stem_words = false) {
    int rc = SQLITE_OK;
    try {
        Tokenizer *p = new Tokenizer(azArg, nArg, stem_words);
        if (p->constructor_error != SQLITE_OK) {
            rc = p->constructor_error;
            delete p;
        } else {
            *ppOut = reinterpret_cast<Fts5Tokenizer *>(p);
        }
    } catch (std::bad_alloc const &) { return SQLITE_NOMEM; } catch (...) {
        return SQLITE_ERROR;
    }
    return rc;
}

static int
tok_create(void *sqlite3, const char **azArg, int nArg, Fts5Tokenizer **ppOut) {
    return _tok_create(sqlite3, azArg, nArg, ppOut);
}

static int
tok_create_with_stemming(void *sqlite3, const char **azArg, int nArg, Fts5Tokenizer **ppOut) {
    return _tok_create(sqlite3, azArg, nArg, ppOut, true);
}

static int
tok_tokenize(Fts5Tokenizer *tokenizer_ptr, void *callback_ctx, int flags, const char *text, int text_sz, token_callback_func callback) {
    Tokenizer *p = reinterpret_cast<Tokenizer *>(tokenizer_ptr);
    try {
        return p->tokenize(callback_ctx, flags, text, text_sz, callback);
    } catch (std::bad_alloc const &) { return SQLITE_NOMEM; } catch (...) {
        return SQLITE_ERROR;
    }
}

static void
tok_delete(Fts5Tokenizer *p) {
    Tokenizer *t = reinterpret_cast<Tokenizer *>(p);
    delete t;
}

extern "C" {
#ifdef _MSC_VER
#define MYEXPORT __declspec(dllexport)
#else
#define MYEXPORT __attribute__((visibility("default")))
#endif

MYEXPORT int
calibre_sqlite_extension_init(sqlite3 *db, char **pzErrMsg, const sqlite3_api_routines *pApi) {
    SQLITE_EXTENSION_INIT2(pApi);
    fts5_api *fts5api = NULL;
    int rc = fts5_api_from_db(db, &fts5api);
    // SQLite calls sqlite3_free() on the error message
    if (rc != SQLITE_OK) {
        *pzErrMsg = sqlite3_mprintf("Failed to get FTS 5 API with error: %s", sqlite3_errmsg(db));
        return rc;
    }
    if (!fts5api || fts5api->iVersion < 2) {
        *pzErrMsg = sqlite3_mprintf("FTS 5 iVersion too old or NULL pointer");
        return SQLITE_ERROR;
    }
    fts5_tokenizer tok = {tok_create, tok_delete, tok_tokenize};
    fts5api->xCreateTokenizer(fts5api, "unicode61", reinterpret_cast<void *>(fts5api), &tok, NULL);
    fts5api->xCreateTokenizer(fts5api, "calibre", reinterpret_cast<void *>(fts5api), &tok, NULL);
    fts5_tokenizer tok2 = {tok_create_with_stemming, tok_delete, tok_tokenize};
    fts5api->xCreateTokenizer(fts5api, "porter", reinterpret_cast<void *>(fts5api), &tok2, NULL);
    rc = fts5api->xCreateFunction(fts5api, "calibre_snippets", NULL, calibre_snippets, NULL);
    if (rc != SQLITE_OK) {
        *pzErrMsg = sqlite3_mprintf("Failed to create the calibre_snippets() function");
        return rc;
    }
    return SQLITE_OK;
}

MYEXPORT int
sqlite3_sqliteextension_init(sqlite3 *db, char **pzErrMsg, const sqlite3_api_routines *pApi) {
    return calibre_sqlite_extension_init(db, pzErrMsg, pApi);
}
}

static PyObject *
get_locales_for_break_iteration(PyObject *self, PyObject *args) {
    std::unique_ptr<icu::StringEnumeration> locs(icu::BreakIterator::getAvailableLocales());
    icu::ErrorCode status;
    pyobject_raii ans(PyList_New(0));
    if (ans) {
        const icu::UnicodeString *item;
        while ((item = locs->snext(status))) {
            std::string name;
            item->toUTF8String(name);
            pyobject_raii pn(PyUnicode_FromString(name.c_str()));
            if (pn) PyList_Append(ans.ptr(), pn.ptr());
        }
        if (status.isFailure()) {
            PyErr_Format(PyExc_RuntimeError, "Failed to iterate over locales with error: %s", status.errorName());
            return NULL;
        }
    }
    return ans.detach();
}

static PyObject *
set_ui_language(PyObject *self, PyObject *args) {
    std::lock_guard<std::mutex> lock(global_mutex);
    const char *val;
    if (!PyArg_ParseTuple(args, "s", &val)) return NULL;
    strncpy(ui_language, val, sizeof(ui_language) - 1);
    Py_RETURN_NONE;
}

static int
py_callback(void *ctx, int flags, const char *text, int text_length, int start_offset, int end_offset) {
    PyObject *ans = reinterpret_cast<PyObject *>(ctx);
    Py_ssize_t psz = text_length;
    pyobject_raii item(Py_BuildValue("{ss# si si si}", "text", text, psz, "start", start_offset, "end", end_offset, "flags", flags));
    if (item) PyList_Append(ans, item.ptr());
    return SQLITE_OK;
}

static PyObject *
tokenize(PyObject *self, PyObject *args) {
    const char *text;
    Py_ssize_t text_length, remove_diacritics = 1, flags = FTS5_TOKENIZE_DOCUMENT;
    if (!PyArg_ParseTuple(args, "s#|pi", &text, &text_length, &remove_diacritics, &flags)) return NULL;
    const char *targs[2] = {"remove_diacritics", "2"};
    if (!remove_diacritics) targs[1] = "0";
    pyobject_raii ans(PyList_New(0));
    if (!ans) return NULL;
    try {
        Tokenizer t(targs, sizeof(targs) / sizeof(targs[0]));
        t.tokenize(ans.ptr(), flags, text, text_length, py_callback);
    } catch (std::bad_alloc const &) { return PyErr_NoMemory(); } catch (std::exception const &e) {
        PyErr_SetString(PyExc_RuntimeError, e.what());
        return NULL;
    }
    return ans.detach();
}

static PyObject *
stem(PyObject *self, PyObject *args) {
    const char *text, *lang = "en";
    Py_ssize_t text_length;
    if (!PyArg_ParseTuple(args, "s#|s", &text, &text_length, &lang)) return NULL;
    Stemmer s(lang);
    if (!s) {
        PyErr_SetString(PyExc_ValueError, "No stemmer for the specified language");
        return NULL;
    }
    int sz;
    const char *result = s.stem(text, text_length, &sz);
    Py_ssize_t a = sz;
    if (!result) return PyErr_NoMemory();
    return Py_BuildValue("s#", result, a);
}

static PyMethodDef methods[] = {
    {"get_locales_for_break_iteration", get_locales_for_break_iteration, METH_NOARGS, "Get list of available locales for break iteration"},
    {"set_ui_language", set_ui_language, METH_VARARGS, "Set the current UI language"},
    {"tokenize", tokenize, METH_VARARGS, "Tokenize a string, useful for testing"},
    {"stem", stem, METH_VARARGS, "Stem a word in the specified language, defaulting to English"},
    {NULL, NULL, 0, NULL}};

static int
exec_module(PyObject *mod) {
    if (PyModule_AddIntMacro(mod, FTS5_TOKENIZE_QUERY) != 0) return 1;
    if (PyModule_AddIntMacro(mod, FTS5_TOKENIZE_DOCUMENT) != 0) return 1;
    if (PyModule_AddIntMacro(mod, FTS5_TOKENIZE_PREFIX) != 0) return 1;
    if (PyModule_AddIntMacro(mod, FTS5_TOKENIZE_AUX) != 0) return 1;
    if (PyModule_AddIntMacro(mod, FTS5_TOKEN_COLOCATED) != 0) return 1;
    return 0;
}

static PyModuleDef_Slot slots[] = {{Py_mod_exec, (void *)exec_module}, {0, NULL}};

static struct PyModuleDef module_def = {PyModuleDef_HEAD_INIT};

extern "C" {
CALIBRE_MODINIT_FUNC
PyInit_sqlite_extension(void) {
    module_def.m_name = "sqlite_extension";
    module_def.m_doc = "Implement ICU based tokenizer for FTS5";
    module_def.m_methods = methods;
    module_def.m_slots = slots;
    return PyModuleDef_Init(&module_def);
}
} // }}}
