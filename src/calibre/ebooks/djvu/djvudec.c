/*
 * djvudec.c
 * License: GPLv3 Copyright: 2026, Olga Bulat
 *
 * Decoders for the image layers of DjVu pages, and the compositing of a page
 * from them: JB2 bitonal masks and IW44 wavelet images, both coded with the
 * ZP adaptive binary arithmetic coder. Written from the DjVu v3 specification
 * (LizardTech, November 2005), ported from go-djvu by the same author. Where
 * DjVuLibre departs from the specification, this follows DjVuLibre, as
 * found by comparing with the output of ddjvu.
 */

#define PY_SSIZE_T_CLEAN
#include <Python.h>
#include <stdarg.h>
#include <stdint.h>
#include <stdio.h>
#include <stdlib.h>
#include <string.h>

#define MAX_JB2 262142
#define MAX_IMAGE_PIXELS (1 << 26)
/* The largest page rendered: 134 megapixels, 400MB as RGB, A2 at 400 dpi is 62 */
#define MAX_RENDER_PIXELS (1 << 27)
#define MIN(a, b) ((a) < (b) ? (a) : (b))
#define MAX(a, b) ((a) > (b) ? (a) : (b))
/* Signed arithmetic that wraps, as corrupt data can push the coder's
 * registers past their range */
#define WRAP(x) ((int32_t)(uint32_t)(x))

typedef struct {
    char msg[256];
    int nomem;
} Error;

static int
fail(Error *e, const char *fmt, ...) {
    if (!e->msg[0] && !e->nomem) {
        va_list ap;
        va_start(ap, fmt);
        vsnprintf(e->msg, sizeof e->msg, fmt, ap);
        va_end(ap);
    }
    return -1;
}

static int
nomem(Error *e) {
    e->nomem = 1;
    return -1;
}

/* The ZP coder {{{ */

typedef struct {
    uint16_t delta; /* how much an MPS shrinks the interval */
    uint16_t theta; /* the threshold above which an MPS moves the state */
    uint8_t mps;    /* the next state after an MPS that moves it */
    uint8_t lps;    /* the next state after an LPS */
} ZPState;

static const ZPState zp_table[256] = {
    {0x8000, 0x0000, 84, 145},  {0x8000, 0x0000, 3, 4},     {0x8000, 0x0000, 4, 3},     {0x6BBD, 0x10A5, 5, 1},     {0x6BBD, 0x10A5, 6, 2},
    {0x5D45, 0x1F28, 7, 3},     {0x5D45, 0x1F28, 8, 4},     {0x51B9, 0x2BD3, 9, 5},     {0x51B9, 0x2BD3, 10, 6},    {0x4813, 0x36E3, 11, 7},
    {0x4813, 0x36E3, 12, 8},    {0x3FD5, 0x408C, 13, 9},    {0x3FD5, 0x408C, 14, 10},   {0x38B1, 0x48FD, 15, 11},   {0x38B1, 0x48FD, 16, 12},
    {0x3275, 0x505D, 17, 13},   {0x3275, 0x505D, 18, 14},   {0x2CFD, 0x56D0, 19, 15},   {0x2CFD, 0x56D0, 20, 16},   {0x2825, 0x5C71, 21, 17},
    {0x2825, 0x5C71, 22, 18},   {0x23AB, 0x615B, 23, 19},   {0x23AB, 0x615B, 24, 20},   {0x1F87, 0x65A5, 25, 21},   {0x1F87, 0x65A5, 26, 22},
    {0x1BBB, 0x6962, 27, 23},   {0x1BBB, 0x6962, 28, 24},   {0x1845, 0x6CA2, 29, 25},   {0x1845, 0x6CA2, 30, 26},   {0x1523, 0x6F74, 31, 27},
    {0x1523, 0x6F74, 32, 28},   {0x1253, 0x71E6, 33, 29},   {0x1253, 0x71E6, 34, 30},   {0x0FCF, 0x7404, 35, 31},   {0x0FCF, 0x7404, 36, 32},
    {0x0D95, 0x75D6, 37, 33},   {0x0D95, 0x75D6, 38, 34},   {0x0B9D, 0x7768, 39, 35},   {0x0B9D, 0x7768, 40, 36},   {0x09E3, 0x78C2, 41, 37},
    {0x09E3, 0x78C2, 42, 38},   {0x0861, 0x79EA, 43, 39},   {0x0861, 0x79EA, 44, 40},   {0x0711, 0x7AE7, 45, 41},   {0x0711, 0x7AE7, 46, 42},
    {0x05F1, 0x7BBE, 47, 43},   {0x05F1, 0x7BBE, 48, 44},   {0x04F9, 0x7C75, 49, 45},   {0x04F9, 0x7C75, 50, 46},   {0x0425, 0x7D0F, 51, 47},
    {0x0425, 0x7D0F, 52, 48},   {0x0371, 0x7D91, 53, 49},   {0x0371, 0x7D91, 54, 50},   {0x02D9, 0x7DFE, 55, 51},   {0x02D9, 0x7DFE, 56, 52},
    {0x0259, 0x7E5A, 57, 53},   {0x0259, 0x7E5A, 58, 54},   {0x01ED, 0x7EA6, 59, 55},   {0x01ED, 0x7EA6, 60, 56},   {0x0193, 0x7EE6, 61, 57},
    {0x0193, 0x7EE6, 62, 58},   {0x0149, 0x7F1A, 63, 59},   {0x0149, 0x7F1A, 64, 60},   {0x010B, 0x7F45, 65, 61},   {0x010B, 0x7F45, 66, 62},
    {0x00D5, 0x7F6B, 67, 63},   {0x00D5, 0x7F6B, 68, 64},   {0x00A5, 0x7F8D, 69, 65},   {0x00A5, 0x7F8D, 70, 66},   {0x007B, 0x7FAA, 71, 67},
    {0x007B, 0x7FAA, 72, 68},   {0x0057, 0x7FC3, 73, 69},   {0x0057, 0x7FC3, 74, 70},   {0x003B, 0x7FD7, 75, 71},   {0x003B, 0x7FD7, 76, 72},
    {0x0023, 0x7FE7, 77, 73},   {0x0023, 0x7FE7, 78, 74},   {0x0013, 0x7FF2, 79, 75},   {0x0013, 0x7FF2, 80, 76},   {0x0007, 0x7FFA, 81, 77},
    {0x0007, 0x7FFA, 82, 78},   {0x0001, 0x7FFF, 81, 79},   {0x0001, 0x7FFF, 82, 80},   {0x5695, 0x0000, 9, 85},    {0x24EE, 0x0000, 86, 226},
    {0x8000, 0x0000, 5, 6},     {0x0D30, 0x0000, 88, 176},  {0x481A, 0x0000, 89, 143},  {0x0481, 0x0000, 90, 138},  {0x3579, 0x0000, 91, 141},
    {0x017A, 0x0000, 92, 112},  {0x24EF, 0x0000, 93, 135},  {0x007B, 0x0000, 94, 104},  {0x1978, 0x0000, 95, 133},  {0x0028, 0x0000, 96, 100},
    {0x10CA, 0x0000, 97, 129},  {0x000D, 0x0000, 82, 98},   {0x0B5D, 0x0000, 99, 127},  {0x0034, 0x0000, 76, 72},   {0x078A, 0x0000, 101, 125},
    {0x00A0, 0x0000, 70, 102},  {0x050F, 0x0000, 103, 123}, {0x0117, 0x0000, 66, 60},   {0x0358, 0x0000, 105, 121}, {0x01EA, 0x0000, 106, 110},
    {0x0234, 0x0000, 107, 119}, {0x0144, 0x0000, 66, 108},  {0x0173, 0x0000, 109, 117}, {0x0234, 0x0000, 60, 54},   {0x00F5, 0x0000, 111, 115},
    {0x0353, 0x0000, 56, 48},   {0x00A1, 0x0000, 69, 113},  {0x05C5, 0x0000, 114, 134}, {0x011A, 0x0000, 65, 59},   {0x03CF, 0x0000, 116, 132},
    {0x01AA, 0x0000, 61, 55},   {0x0285, 0x0000, 118, 130}, {0x0286, 0x0000, 57, 51},   {0x01AB, 0x0000, 120, 128}, {0x03D3, 0x0000, 53, 47},
    {0x011A, 0x0000, 122, 126}, {0x05C5, 0x0000, 49, 41},   {0x00BA, 0x0000, 124, 62},  {0x08AD, 0x0000, 43, 37},   {0x007A, 0x0000, 72, 66},
    {0x0CCC, 0x0000, 39, 31},   {0x01EB, 0x0000, 60, 54},   {0x1302, 0x0000, 33, 25},   {0x02E6, 0x0000, 56, 50},   {0x1B81, 0x0000, 29, 131},
    {0x045E, 0x0000, 52, 46},   {0x24EF, 0x0000, 23, 17},   {0x0690, 0x0000, 48, 40},   {0x2865, 0x0000, 23, 15},   {0x09DE, 0x0000, 42, 136},
    {0x3987, 0x0000, 137, 7},   {0x0DC8, 0x0000, 38, 32},   {0x2C99, 0x0000, 21, 139},  {0x10CA, 0x0000, 140, 172}, {0x3B5F, 0x0000, 15, 9},
    {0x0B5D, 0x0000, 142, 170}, {0x5695, 0x0000, 9, 85},    {0x078A, 0x0000, 144, 168}, {0x8000, 0x0000, 141, 248}, {0x050F, 0x0000, 146, 166},
    {0x24EE, 0x0000, 147, 247}, {0x0358, 0x0000, 148, 164}, {0x0D30, 0x0000, 149, 197}, {0x0234, 0x0000, 150, 162}, {0x0481, 0x0000, 151, 95},
    {0x0173, 0x0000, 152, 160}, {0x017A, 0x0000, 153, 173}, {0x00F5, 0x0000, 154, 158}, {0x007B, 0x0000, 155, 165}, {0x00A1, 0x0000, 70, 156},
    {0x0028, 0x0000, 157, 161}, {0x011A, 0x0000, 66, 60},   {0x000D, 0x0000, 81, 159},  {0x01AA, 0x0000, 62, 56},   {0x0034, 0x0000, 75, 71},
    {0x0286, 0x0000, 58, 52},   {0x00A0, 0x0000, 69, 163},  {0x03D3, 0x0000, 54, 48},   {0x0117, 0x0000, 65, 59},   {0x05C5, 0x0000, 50, 42},
    {0x01EA, 0x0000, 167, 171}, {0x08AD, 0x0000, 44, 38},   {0x0144, 0x0000, 65, 169},  {0x0CCC, 0x0000, 40, 32},   {0x0234, 0x0000, 59, 53},
    {0x1302, 0x0000, 34, 26},   {0x0353, 0x0000, 55, 47},   {0x1B81, 0x0000, 30, 174},  {0x05C5, 0x0000, 175, 193}, {0x24EF, 0x0000, 24, 18},
    {0x03CF, 0x0000, 177, 191}, {0x2B74, 0x0000, 178, 222}, {0x0285, 0x0000, 179, 189}, {0x201D, 0x0000, 180, 218}, {0x01AB, 0x0000, 181, 187},
    {0x1715, 0x0000, 182, 216}, {0x011A, 0x0000, 183, 185}, {0x0FB7, 0x0000, 184, 214}, {0x00BA, 0x0000, 69, 61},   {0x0A67, 0x0000, 186, 212},
    {0x01EB, 0x0000, 59, 53},   {0x06E7, 0x0000, 188, 210}, {0x02E6, 0x0000, 55, 49},   {0x0496, 0x0000, 190, 208}, {0x045E, 0x0000, 51, 45},
    {0x030D, 0x0000, 192, 206}, {0x0690, 0x0000, 47, 39},   {0x0206, 0x0000, 194, 204}, {0x09DE, 0x0000, 41, 195},  {0x0155, 0x0000, 196, 202},
    {0x0DC8, 0x0000, 37, 31},   {0x00E1, 0x0000, 198, 200}, {0x2B74, 0x0000, 199, 243}, {0x0094, 0x0000, 72, 64},   {0x201D, 0x0000, 201, 239},
    {0x0188, 0x0000, 62, 56},   {0x1715, 0x0000, 203, 237}, {0x0252, 0x0000, 58, 52},   {0x0FB7, 0x0000, 205, 235}, {0x0383, 0x0000, 54, 48},
    {0x0A67, 0x0000, 207, 233}, {0x0547, 0x0000, 50, 44},   {0x06E7, 0x0000, 209, 231}, {0x07E2, 0x0000, 46, 38},   {0x0496, 0x0000, 211, 229},
    {0x0BC0, 0x0000, 40, 34},   {0x030D, 0x0000, 213, 227}, {0x1178, 0x0000, 36, 28},   {0x0206, 0x0000, 215, 225}, {0x19DA, 0x0000, 30, 22},
    {0x0155, 0x0000, 217, 223}, {0x24EF, 0x0000, 26, 16},   {0x00E1, 0x0000, 219, 221}, {0x320E, 0x0000, 20, 220},  {0x0094, 0x0000, 71, 63},
    {0x432A, 0x0000, 14, 8},    {0x0188, 0x0000, 61, 55},   {0x447D, 0x0000, 14, 224},  {0x0252, 0x0000, 57, 51},   {0x5ECE, 0x0000, 8, 2},
    {0x0383, 0x0000, 53, 47},   {0x8000, 0x0000, 228, 87},  {0x0547, 0x0000, 49, 43},   {0x481A, 0x0000, 230, 246}, {0x07E2, 0x0000, 45, 37},
    {0x3579, 0x0000, 232, 244}, {0x0BC0, 0x0000, 39, 33},   {0x24EF, 0x0000, 234, 238}, {0x1178, 0x0000, 35, 27},   {0x1978, 0x0000, 138, 236},
    {0x19DA, 0x0000, 29, 21},   {0x2865, 0x0000, 24, 16},   {0x24EF, 0x0000, 25, 15},   {0x3987, 0x0000, 240, 8},   {0x320E, 0x0000, 19, 241},
    {0x2C99, 0x0000, 22, 242},  {0x432A, 0x0000, 13, 7},    {0x3B5F, 0x0000, 16, 10},   {0x447D, 0x0000, 13, 245},  {0x5695, 0x0000, 10, 2},
    {0x5ECE, 0x0000, 7, 1},     {0x8000, 0x0000, 244, 83},  {0x8000, 0x0000, 249, 250}, {0x5695, 0x0000, 10, 2},    {0x481A, 0x0000, 89, 143},
    {0x481A, 0x0000, 230, 246},
};

typedef struct {
    int32_t a, c;
    const uint8_t *data;
    size_t len, pos;
    unsigned int byte;
    int bits; /* bits of byte not yet used */
    int past; /* bits read past the end of data */
} ZP;

static inline int32_t
zp_bit(ZP *z) {
    if (!z->bits) {
        if (z->pos >= z->len) {
            z->past++;
            return 1;
        }
        z->byte = z->data[z->pos++];
        z->bits = 8;
    }
    z->bits--;
    return (z->byte >> z->bits) & 1;
}

static void
zp_init(ZP *z, const uint8_t *data, size_t len) {
    memset(z, 0, sizeof *z);
    z->data = data;
    z->len = len;
    for (int i = 0; i < 16; i++) z->c = WRAP((uint32_t)z->c << 1) | zp_bit(z);
}

/* The bits a decoder may read past the end of its data: a few for the
 * coder's lookahead, beyond which the data is corrupt, as reading 1s past
 * the end can go on decoding without limit */
#define ZP_MAX_PAST 1024

static inline int
zp_exhausted(const ZP *z) {
    return z->past > ZP_MAX_PAST;
}

static inline void
zp_renormalize(ZP *z) {
    while (z->a >= 0x8000) {
        z->a = WRAP(2u * (uint32_t)z->a - 0x10000u);
        z->c = WRAP(2u * (uint32_t)z->c - 0x10000u + (uint32_t)zp_bit(z));
    }
}

static inline int
zp_decode(ZP *z, uint8_t *k) {
    const ZPState *s = &zp_table[*k];
    int32_t zz = z->a + s->delta;
    int32_t d = 0x6000 + ((zz + z->a) >> 2);
    int b;
    if (zz > d) zz = d;
    /* The MPS takes [Z, 0x10000), Z included, though the spec's Figure 1
     * has C > Z */
    if (z->c >= zz) {
        b = *k & 1;
        /* An MPS adapts the state only when it also renormalizes the
         * interval, which the spec's Figure 1 leaves out */
        if (z->a >= s->theta && zz >= 0x8000) *k = s->mps;
        z->a = zz;
    } else {
        b = 1 - (*k & 1);
        z->a = WRAP((uint32_t)z->a + 0x10000u - (uint32_t)zz);
        z->c = WRAP((uint32_t)z->c + 0x10000u - (uint32_t)zz);
        *k = s->lps;
    }
    zp_renormalize(z);
    return b;
}

/* A decision without a context, as IW44 codes signs and refinements */
static inline int
zp_decode_pass_iw(ZP *z) {
    int32_t zz = 0x8000 + ((3 * z->a) >> 3);
    int b = 0;
    if (z->c >= zz) {
        z->a = zz;
    } else {
        b = 1;
        z->a = WRAP((uint32_t)z->a + 0x10000u - (uint32_t)zz);
        z->c = WRAP((uint32_t)z->c + 0x10000u - (uint32_t)zz);
    }
    zp_renormalize(z);
    return b;
}
/* }}} */

/* Bitmaps {{{ */

/* A bilevel image, its rows top first, one byte per pixel: 1 for black */
typedef struct {
    int w, h;
    uint8_t *pix;
} Bitmap;

/* Owns every bitmap of a page, as shapes are shared between the
 * dictionary, the library and the blits */
typedef struct {
    Bitmap **items;
    size_t n, cap;
    size_t bytes; /* that all the bitmaps take */
} Pool;

/* The memory all the bitmaps of a page may take: its image and symbols. Each
 * is at most MAX_IMAGE_PIXELS, but corrupt data can make any number of them,
 * such as millions of empty symbols, so each also counts what it takes
 * beyond its pixels: its struct, the pointers to it and the overhead of
 * their allocations. */
#define MAX_POOL_BYTES ((size_t)2 * MAX_IMAGE_PIXELS)
#define BITMAP_OVERHEAD 128

static Bitmap *
bitmap_new(Pool *pool, int w, int h, Error *e) {
    Bitmap *b;
    size_t size = MAX((size_t)w * (size_t)h, 1);
    /* The rows count too, as decoding a bitmap goes through them even
     * when it is 0 pixels wide */
    size_t cost = size + (size_t)h + BITMAP_OVERHEAD;
    if (cost > MAX_POOL_BYTES - pool->bytes) {
        fail(e, "JB2 bitmaps taking more than %zu MB", MAX_POOL_BYTES >> 20);
        return NULL;
    }
    if (pool->n == pool->cap) {
        size_t cap = pool->cap ? 2 * pool->cap : 256;
        Bitmap **items = realloc(pool->items, cap * sizeof *items);
        if (!items) {
            nomem(e);
            return NULL;
        }
        pool->items = items;
        pool->cap = cap;
    }
    b = calloc(1, sizeof *b);
    if (!b) {
        nomem(e);
        return NULL;
    }
    b->pix = calloc(size, 1);
    if (!b->pix) {
        free(b);
        nomem(e);
        return NULL;
    }
    pool->bytes += cost;
    b->w = w;
    b->h = h;
    pool->items[pool->n++] = b;
    return b;
}

static void
pool_free(Pool *pool) {
    for (size_t i = 0; i < pool->n; i++) {
        free(pool->items[i]->pix);
        free(pool->items[i]);
    }
    free(pool->items);
    memset(pool, 0, sizeof *pool);
}

static inline int
at(const Bitmap *b, int x, int y) {
    if (x < 0 || y < 0 || x >= b->w || y >= b->h) return 0;
    return b->pix[(size_t)y * b->w + x];
}

static int
check_size(int w, int h, Error *e) {
    if (w < 0 || h < 0 || (int64_t)w * h > MAX_IMAGE_PIXELS) return fail(e, "JB2 bitmap of %dx%d", w, h);
    return 0;
}

/* b without its blank edge rows and columns (spec 11.5.10) */
static Bitmap *
trim(Pool *pool, const Bitmap *b, Error *e) {
    int x0 = b->w, y0 = b->h, x1 = -1, y1 = -1;
    Bitmap *t;
    if (!b->w || !b->h) return bitmap_new(pool, 0, 0, e);
    for (int y = 0; y < b->h; y++) {
        const uint8_t *row = b->pix + (size_t)y * b->w;
        for (int x = 0; x < b->w; x++) {
            if (row[x]) {
                x0 = MIN(x0, x);
                x1 = MAX(x1, x);
                y0 = MIN(y0, y);
                y1 = MAX(y1, y);
            }
        }
    }
    if (x1 < 0) return bitmap_new(pool, 0, 0, e);
    t = bitmap_new(pool, x1 - x0 + 1, y1 - y0 + 1, e);
    if (!t) return NULL;
    for (int y = 0; y < t->h; y++) memcpy(t->pix + (size_t)y * t->w, b->pix + (size_t)(y0 + y) * b->w + x0, t->w);
    return t;
}
/* }}} */

/* JB2 {{{ */

enum {
    JB2_START,
    JB2_NEW_IMAGE_LIBRARY,
    JB2_NEW_LIBRARY,
    JB2_NEW_IMAGE,
    JB2_REFINE_IMAGE_LIBRARY,
    JB2_REFINE_LIBRARY,
    JB2_REFINE_IMAGE,
    JB2_COPY_IMAGE,
    JB2_NON_SYMBOL,
    JB2_DICT_OR_RESET,
    JB2_COMMENT,
    JB2_END,
};

/* The integer contexts (spec 11.2.4, Table 7) */
enum {
    NUM_RECORD_TYPE,
    NUM_IMAGE_SIZE,
    NUM_MATCH_INDEX,
    NUM_SYMBOL_WIDTH,
    NUM_SYMBOL_HEIGHT,
    NUM_WIDTH_DIFF,
    NUM_HEIGHT_DIFF,
    NUM_COLUMN,
    NUM_ROW,
    NUM_SAME_LINE_COLUMN,
    NUM_SAME_LINE_ROW,
    NUM_NEW_LINE_COLUMN,
    NUM_NEW_LINE_ROW,
    NUM_COMMENT_LENGTH,
    NUM_COMMENT_OCTET,
    NUM_DICT_SIZE,
    NUM_CONTEXTS
};

/* A node of an integer context's decision tree (spec 11.2.2), made as
 * decoding first reaches it. Nodes are indices into JB2.nodes, the roots
 * the first NUM_CONTEXTS, so 0 is never a child and means none. */
typedef struct {
    uint8_t ctx;
    uint32_t kids[2];
} NumNode;

/* One shape of a JB2 image, its top left at x, y in the image */
typedef struct {
    const Bitmap *shape;
    int x, y;
} Blit;

typedef struct {
    ZP zp;
    NumNode *nodes;
    size_t nnodes, capnodes;
    uint8_t refine, offset;
    uint8_t direct[1024], refined[2048];
    /* the symbols, trimmed */
    const Bitmap **library;
    size_t nlib, caplib;
    Bitmap *image;
    Blit *blits;
    size_t nblits, capblits;
    /* the pixels of the blits within the image, plus BLIT_COST each */
    uint64_t blit_area;
    /* the records and comment octets decoded */
    uint32_t work;
    /* The current text line, in the spec's coordinates: columns from the
     * left, rows from 1 at the bottom */
    int line_left, line_bottom, prev_right;
    int bottoms[4], nbottoms;
    Pool *pool;
    Error *err;
} JB2;

static int
jb2_reset_nums(JB2 *d) {
    if (d->capnodes < NUM_CONTEXTS) {
        NumNode *nodes = realloc(d->nodes, 4096 * sizeof *nodes);
        if (!nodes) return nomem(d->err);
        d->nodes = nodes;
        d->capnodes = 4096;
    }
    memset(d->nodes, 0, NUM_CONTEXTS * sizeof *d->nodes);
    d->nnodes = NUM_CONTEXTS;
    return 0;
}

static void
jb2_free(JB2 *d) {
    free(d->nodes);
    free(d->library);
    free(d->blits);
}

/* The nodes of the decision trees of the integer contexts, 12MB: a page's
 * numbers make thousands, but corrupt data can make one for each decision */
#define MAX_JB2_NODES (1u << 20)

static int
jb2_kid(JB2 *d, uint32_t *node, int b) {
    uint32_t k = d->nodes[*node].kids[b];
    if (!k) {
        if (d->nnodes >= MAX_JB2_NODES) return fail(d->err, "JB2 numbers of more than %u decisions", MAX_JB2_NODES);
        if (d->nnodes == d->capnodes) {
            NumNode *nodes = realloc(d->nodes, 2 * d->capnodes * sizeof *nodes);
            if (!nodes) return nomem(d->err);
            d->nodes = nodes;
            d->capnodes *= 2;
        }
        k = (uint32_t)d->nnodes++;
        memset(&d->nodes[k], 0, sizeof d->nodes[k]);
        d->nodes[*node].kids[b] = k;
    }
    *node = k;
    return 0;
}

/* Decodes an integer in [low, high] with integer context c (spec 11.2.5).
 * Decisions that the range settles are not coded, but the tree still
 * descends through them. */
static int
jb2_num(JB2 *d, int c, int low, int high, int *out) {
    uint32_t node = (uint32_t)c;
    int neg, vmin, vmax;
    if (low > high) return fail(d->err, "JB2 number range [%d, %d]", low, high);
    if (low == high) {
        *out = low;
        return 0;
    }
    /* Phase 1: the sign; a 0 means negative */
    neg = high < 0;
    if (low < 0 && high >= 0) neg = zp_decode(&d->zp, &d->nodes[node].ctx) == 0;
    if (jb2_kid(d, &node, neg ? 0 : 1)) return -1;
    /* v is |n| for n >= 0 and |n|-1 for n < 0 */
    vmin = MAX(low, 0);
    vmax = high;
    if (neg) {
        vmin = -MIN(high, -1) - 1;
        vmax = -low - 1;
    }
    /* Phase 2: which of the ranges 0, 1-2, 3-6, 7-14, ... v is in. The
     * spec's text says a 1 means v is in the range; it is a 0 that does. */
    for (int k = 0; k <= 18; k++) {
        int lo = (1 << k) - 1, hi = (1 << (k + 1)) - 2, in;
        if (hi < vmin) in = 0;
        else if (hi >= vmax) in = 1;
        else in = 1 - zp_decode(&d->zp, &d->nodes[node].ctx);
        if (jb2_kid(d, &node, in)) return -1;
        if (!in) continue;
        /* Phase 3: v's bits within the range, most significant first */
        while (lo < hi) {
            int mid = (lo + hi) / 2, bit;
            if (mid < vmin) bit = 1;
            else if (mid + 1 > vmax) bit = 0;
            else bit = zp_decode(&d->zp, &d->nodes[node].ctx);
            if (jb2_kid(d, &node, bit)) return -1;
            if (bit) lo = mid + 1;
            else hi = mid;
        }
        *out = neg ? -lo - 1 : lo;
        return 0;
    }
    return fail(d->err, "JB2 number out of range");
}

/* Decodes a w x h bitmap pixel by pixel (spec 11.5.9, Figure 2) */
static Bitmap *
jb2_direct(JB2 *d, int w, int h) {
    Bitmap *b = bitmap_new(d->pool, w, h, d->err);
    if (!b || !w) return b;
    for (int y = 0; y < h; y++) {
        if (zp_exhausted(&d->zp)) {
            fail(d->err, "JB2 data ends inside a %dx%d bitmap", w, h);
            return NULL;
        }
        for (int x = 0; x < w; x++) {
            int cx = at(b, x - 1, y - 2) << 9 | at(b, x, y - 2) << 8 | at(b, x + 1, y - 2) << 7 | at(b, x - 2, y - 1) << 6 | at(b, x - 1, y - 1) << 5 |
                     at(b, x, y - 1) << 4 | at(b, x + 1, y - 1) << 3 | at(b, x + 2, y - 1) << 2 | at(b, x - 2, y) << 1 | at(b, x - 1, y);
            b->pix[(size_t)y * w + x] = (uint8_t)zp_decode(&d->zp, &d->direct[cx]);
        }
    }
    return b;
}

/* Decodes a w x h bitmap refining ref (spec 11.5.10, Figure 3). The two
 * are aligned on their centers: the left of two central columns, the lower
 * of two central rows. */
static Bitmap *
jb2_refined(JB2 *d, int w, int h, const Bitmap *ref) {
    Bitmap *b = bitmap_new(d->pool, w, h, d->err);
    int dx = (ref->w - 1) / 2 - (w - 1) / 2, dy = ref->h / 2 - h / 2;
    if (!b || !w) return b;
    for (int y = 0; y < h; y++) {
        if (zp_exhausted(&d->zp)) {
            fail(d->err, "JB2 data ends inside a %dx%d bitmap", w, h);
            return NULL;
        }
        for (int x = 0; x < w; x++) {
            int rx = x + dx, ry = y + dy;
            int cx = at(b, x - 1, y - 1) << 10 | at(b, x, y - 1) << 9 | at(b, x + 1, y - 1) << 8 | at(b, x - 1, y) << 7 | at(ref, rx, ry - 1) << 6 |
                     at(ref, rx - 1, ry) << 5 | at(ref, rx, ry) << 4 | at(ref, rx + 1, ry) << 3 | at(ref, rx - 1, ry + 1) << 2 | at(ref, rx, ry + 1) << 1 |
                     at(ref, rx + 1, ry + 1);
            b->pix[(size_t)y * w + x] = (uint8_t)zp_decode(&d->zp, &d->refined[cx]);
        }
    }
    return b;
}

/* What blits may cost, in pixels, on top of the area of the image they
 * cover: copying a symbol takes only a few bits, so corrupt data can blit
 * the same large one, or many off the image, without end */
#define BLIT_COST 64
#define MAX_BLIT_AREA(img) (16 * (uint64_t)(img)->w * (img)->h + ((uint64_t)1 << 24))
/* The blits of an image, 32MB here and in paint_blits: a page has tens of
 * thousands */
#define MAX_JB2_BLITS (1u << 20)

/* ORs b into the image with its top left at column col, row top, in the
 * spec's coordinates */
static int
jb2_place(JB2 *d, const Bitmap *b, int col, int top) {
    Bitmap *img = d->image;
    int x0 = col - 1, y0 = img->h - top;
    /* the rows and columns of b within the image */
    int xs = MAX(0, -x0), xe = MIN(b->w, img->w - x0), ys = MAX(0, -y0), ye = MIN(b->h, img->h - y0);
    d->blit_area += BLIT_COST + (xs < xe && ys < ye ? (uint64_t)(xe - xs) * (ye - ys) : 0);
    if (d->blit_area > MAX_BLIT_AREA(img)) return fail(d->err, "JB2 symbols covering more than %llu pixels", (unsigned long long)MAX_BLIT_AREA(img));
    if (d->nblits >= MAX_JB2_BLITS) return fail(d->err, "JB2 image of more than %u symbols", MAX_JB2_BLITS);
    if (d->nblits == d->capblits) {
        size_t cap = d->capblits ? 2 * d->capblits : 1024;
        Blit *blits = realloc(d->blits, cap * sizeof *blits);
        if (!blits) return nomem(d->err);
        d->blits = blits;
        d->capblits = cap;
    }
    d->blits[d->nblits++] = (Blit){b, x0, y0};
    for (int y = ys; y < ye; y++) {
        const uint8_t *src = b->pix + (size_t)y * b->w;
        uint8_t *dst = img->pix + (size_t)(y0 + y) * img->w;
        for (int x = xs; x < xe; x++)
            if (src[x]) dst[x0 + x] = 1;
    }
    return 0;
}

static int
median3(int a, int b, int c) {
    return MAX(MIN(a, b), MIN(MAX(a, b), c));
}

/* Positions further than this from the page are corrupt data, which would
 * otherwise overflow as offsets add up symbol after symbol */
#define MAX_POSITION (1 << 28)

static int
position(JB2 *d, int64_t v, int *out) {
    if (v < -MAX_POSITION || v > MAX_POSITION) return fail(d->err, "JB2 symbol placed at %lld, out of range", (long long)v);
    *out = (int)v;
    return 0;
}

/* Decodes where a w x h symbol goes, relative to the text line
 * (spec 11.5.8), as its left column and top row */
static int
jb2_location(JB2 *d, int w, int h, int *col, int *top) {
    int dx, dy;
    if (zp_decode(&d->zp, &d->offset)) {
        /* The first symbol of a new line, placed from the first of the
         * line before */
        if (jb2_num(d, NUM_NEW_LINE_COLUMN, -MAX_JB2, MAX_JB2, &dx)) return -1;
        if (jb2_num(d, NUM_NEW_LINE_ROW, -MAX_JB2, MAX_JB2, &dy)) return -1;
        if (position(d, (int64_t)d->line_left + dx, col) || position(d, (int64_t)d->line_bottom + dy, top)) return -1;
        d->line_left = *col;
        if (position(d, (int64_t)*top - h + 1, &d->line_bottom)) return -1;
        d->bottoms[0] = d->line_bottom;
        d->nbottoms = 1;
    } else {
        /* The next symbol on the line, placed from the previous one and the
         * line's baseline */
        int baseline = d->line_bottom, bottom;
        if (jb2_num(d, NUM_SAME_LINE_COLUMN, -MAX_JB2, MAX_JB2, &dx)) return -1;
        if (jb2_num(d, NUM_SAME_LINE_ROW, -MAX_JB2, MAX_JB2, &dy)) return -1;
        if (d->nbottoms >= 3) {
            int n = d->nbottoms;
            baseline = median3(d->bottoms[n - 3], d->bottoms[n - 2], d->bottoms[n - 1]);
            memmove(d->bottoms, d->bottoms + n - 3, 3 * sizeof *d->bottoms);
            d->nbottoms = 3;
        }
        if (position(d, (int64_t)d->prev_right + dx, col) || position(d, (int64_t)baseline + dy, &bottom)) return -1;
        if (position(d, (int64_t)bottom + h - 1, top)) return -1;
        d->bottoms[d->nbottoms++] = bottom;
    }
    return position(d, (int64_t)*col + w - 1, &d->prev_right);
}

static int
jb2_add_to_library(JB2 *d, const Bitmap *b) {
    if (d->nlib == d->caplib) {
        size_t cap = d->caplib ? 2 * d->caplib : 1024;
        const Bitmap **lib = realloc(d->library, cap * sizeof *lib);
        if (!lib) return nomem(d->err);
        d->library = lib;
        d->caplib = cap;
    }
    d->library[d->nlib++] = b;
    return 0;
}

/* Decodes a record of a symbol (spec 11.4.2-11.4.9) */
static int
jb2_symbol(JB2 *d, int t) {
    const Bitmap *b;
    int w, h;
    switch (t) {
        case JB2_NEW_IMAGE_LIBRARY:
        case JB2_NEW_LIBRARY:
        case JB2_NEW_IMAGE:
        case JB2_NON_SYMBOL:
            if (jb2_num(d, NUM_SYMBOL_WIDTH, 0, MAX_JB2, &w)) return -1;
            if (jb2_num(d, NUM_SYMBOL_HEIGHT, 0, MAX_JB2, &h)) return -1;
            if (check_size(w, h, d->err)) return -1;
            if (!(b = jb2_direct(d, w, h))) return -1;
            break;
        default: {
            /* matched symbols */
            int i, dw, dh;
            const Bitmap *ref;
            if (!d->nlib) return fail(d->err, "JB2 match with an empty library");
            if (jb2_num(d, NUM_MATCH_INDEX, 0, (int)d->nlib - 1, &i)) return -1;
            ref = d->library[i];
            if (t == JB2_COPY_IMAGE) {
                b = ref;
                break;
            }
            if (jb2_num(d, NUM_WIDTH_DIFF, -MAX_JB2 - 1, MAX_JB2, &dw)) return -1;
            if (jb2_num(d, NUM_HEIGHT_DIFF, -MAX_JB2 - 1, MAX_JB2, &dh)) return -1;
            w = ref->w + dw;
            h = ref->h + dh;
            if (check_size(w, h, d->err)) return -1;
            if (!(b = jb2_refined(d, w, h, ref))) return -1;
        }
    }
    switch (t) {
        case JB2_NEW_IMAGE_LIBRARY:
        case JB2_NEW_IMAGE:
        case JB2_REFINE_IMAGE_LIBRARY:
        case JB2_REFINE_IMAGE:
        case JB2_COPY_IMAGE: {
            int col, top;
            if (jb2_location(d, b->w, b->h, &col, &top)) return -1;
            if (jb2_place(d, b, col, top)) return -1;
            break;
        }
        case JB2_NON_SYMBOL: {
            int col, top;
            if (jb2_num(d, NUM_COLUMN, 1, MAX(1, d->image->w), &col)) return -1;
            if (jb2_num(d, NUM_ROW, 1, MAX(1, d->image->h), &top)) return -1;
            if (jb2_place(d, b, col, top)) return -1;
            break;
        }
    }
    switch (t) {
        case JB2_NEW_IMAGE_LIBRARY:
        case JB2_NEW_LIBRARY:
        case JB2_REFINE_IMAGE_LIBRARY:
        case JB2_REFINE_LIBRARY: {
            Bitmap *tb = trim(d->pool, b, d->err);
            if (!tb || jb2_add_to_library(d, tb)) return -1;
        }
    }
    return 0;
}

/* Decodes a JB2 image (an Sjbz chunk) or, with is_dict, a shared
 * dictionary (a Djbz chunk), with dict the symbols of the dictionary it
 * names, if any */
/* The records and comment octets a JB2 stream may have. A page has a record
 * for each of its symbols, tens of thousands at most, but once the coder
 * has adapted, a record without a symbol takes a fraction of a bit: 546
 * bytes made 20 million comments. */
#define MAX_JB2_WORK (1u << 23)

static int
jb2_work(JB2 *d, uint32_t n) {
    if (n > MAX_JB2_WORK - d->work) return fail(d->err, "JB2 data of more than %u records", MAX_JB2_WORK);
    d->work += n;
    return 0;
}

static int
jb2_run(JB2 *d, const uint8_t *data, size_t len, const Bitmap **dict, size_t ndict, int is_dict) {
    /* the shared symbols the image inherits, -1 until a record says */
    int started = 0, inherited = -1;
    zp_init(&d->zp, data, len);
    if (jb2_reset_nums(d)) return -1;
    for (;;) {
        int t;
        if (zp_exhausted(&d->zp)) return fail(d->err, "JB2 data ends without an end record");
        if (jb2_work(d, 1) || jb2_num(d, NUM_RECORD_TYPE, JB2_START, JB2_END, &t)) return -1;
        if (!started && t != JB2_START && t != JB2_DICT_OR_RESET && t != JB2_COMMENT) return fail(d->err, "JB2 record %d before the start", t);
        switch (t) {
            case JB2_START: {
                int w, h;
                if (started) return fail(d->err, "JB2 image started twice");
                if (jb2_num(d, NUM_IMAGE_SIZE, 0, MAX_JB2, &w)) return -1;
                if (jb2_num(d, NUM_IMAGE_SIZE, 0, MAX_JB2, &h)) return -1;
                if (zp_decode(&d->zp, &d->refine)) return fail(d->err, "JB2 image refinement is not supported");
                if (is_dict) w = h = 0;
                if (check_size(w, h, d->err)) return -1;
                if (!(d->image = bitmap_new(d->pool, w, h, d->err))) return -1;
                /* The spec puts the first line's reference at column 1; it
                 * is at column 0 */
                d->line_left = 0;
                d->line_bottom = h;
                started = 1;
                break;
            }
            case JB2_DICT_OR_RESET: {
                int n;
                if (started) {
                    /* Reset the integer contexts (spec 11.4.10.2) */
                    if (jb2_reset_nums(d)) return -1;
                    break;
                }
                if (jb2_num(d, NUM_DICT_SIZE, 0, MAX_JB2, &n)) return -1;
                if ((size_t)n > ndict) return fail(d->err, "JB2 needs %d shared symbols, has %zu", n, ndict);
                /* As DjVuLibre does, a record repeating the first only has to
                 * agree with it: copying the symbols again for each of them,
                 * which cost a few bits apiece, took minutes */
                if (inherited >= 0) {
                    if (n != inherited) return fail(d->err, "JB2 inherits %d shared symbols, then %d", inherited, n);
                    break;
                }
                inherited = n;
                for (int i = 0; i < n; i++)
                    if (jb2_add_to_library(d, dict[i])) return -1;
                break;
            }
            case JB2_COMMENT: {
                int n, octet;
                if (jb2_num(d, NUM_COMMENT_LENGTH, 0, MAX_JB2, &n) || jb2_work(d, (uint32_t)n)) return -1;
                for (int i = 0; i < n; i++)
                    if (jb2_num(d, NUM_COMMENT_OCTET, 0, 255, &octet)) return -1;
                break;
            }
            case JB2_END: return 0;
            default:
                if (jb2_symbol(d, t)) return -1;
        }
    }
}
/* }}} */

/* IW44 {{{ */

/* One color component: Y, Cb or Cr */
typedef struct {
    int blocks_wide, blocks_high;
    /* each block's 1024 coefficients, blocks bottom row first, left to
     * right; values have 6 fractional bits */
    int32_t (*coef)[1024];
    /* each block's bucket's nonzero coefficients, so that bands with
     * nothing to refine need no scan */
    uint8_t (*active)[64];
    int32_t step[16];
    int band;
    /* decode_block_band's scratch space */
    uint8_t flags[1024];
    uint8_t bucket_ctx, coef_ctx[10][2][4], activate_ctx[2][8], increase_ctx;
} IWComponent;

typedef struct {
    int w, h, gray, started, serial, delay, ncomps;
    /* whether the chrominance is at half resolution */
    int crcb_half;
    /* the largest size the layer may have, that of its page, or 0 for any */
    int max_w, max_h;
    IWComponent comps[3];
} IW44;

/* The spec's Table 4 */
static const int32_t initial_steps[16] = {
    0x04000,
    0x08000,
    0x08000,
    0x10000,
    0x10000,
    0x10000,
    0x20000,
    0x20000,
    0x20000,
    0x40000,
    0x40000,
    0x40000,
    0x80000,
    0x40000,
    0x40000,
    0x80000,
};

/* Each band's first bucket and number of buckets (Table 2) */
static const int band_buckets[10][2] = {
    {0, 1},
    {1, 1},
    {2, 1},
    {3, 1},
    {4, 4},
    {8, 4},
    {12, 4},
    {16, 16},
    {32, 16},
    {48, 16},
};

#define FLAG_ACTIVE 1
#define FLAG_POTENTIAL 2

/* The entry of the step size table for a coefficient (Table 3) */
static inline int
step_index(int i) {
    if (i < 4) return i;
    if (i < 16) return 4 + (i - 4) / 4;
    if (i < 64) return 7 + (i - 16) / 16;
    if (i < 256) return 10 + (i - 64) / 64;
    return 13 + (i - 256) / 256;
}

static void
iw44_free(IW44 *im) {
    for (int i = 0; i < im->ncomps; i++) {
        free(im->comps[i].coef);
        free(im->comps[i].active);
    }
}

/* Halves the step sizes of the band just coded (Table 5) and moves on to
 * the next band */
static void
iw_end_slice(IWComponent *c) {
    int lo = 0, hi = 6;
    if (c->band > 0) lo = hi = 6 + c->band;
    for (int i = lo; i <= hi; i++) c->step[i] >>= 1;
    c->band = (c->band + 1) % 10;
}

/* The new value of a coefficient refined by one more bit: the middle of the
 * half of the interval [L, L+2s) that the decision picks, L a multiple of
 * 2s. The spec's +-s/2 agrees for values already at a middle, not for a
 * newly activated one. */
static inline int32_t
iw_refine(ZP *zp, IWComponent *c, int32_t v, int32_t s) {
    int neg = v < 0, yes;
    int32_t a = neg ? -v : v, l;
    if (a <= 3 * s) yes = zp_decode(zp, &c->increase_ctx);
    else yes = zp_decode_pass_iw(zp);
    l = a / (2 * s) * (2 * s);
    a = yes ? l + s + s / 2 : l + s / 2;
    return neg ? -a : a;
}

/* A newly active coefficient. The spec sets 3/2 of the step, the middle of
 * the interval; the encoder's value is 11/8, nearer zero, until refined. */
static inline int32_t
iw_activate(ZP *zp, int32_t s) {
    int32_t v = 11 * s / 8;
    return zp_decode_pass_iw(zp) ? -v : v;
}

/* Updates one block's coefficients of the current band (spec 10.5). It
 * works for every band, but in practice decodes only the first:
 * iw_bucket_band decodes the others faster, as each has one step size. */
static void
iw_block_band(IWComponent *c, ZP *zp, int32_t *coef, uint8_t *counts) {
    int first = band_buckets[c->band][0], n = band_buckets[c->band][1];
    int start = first * 16, end = (first + n) * 16, band_active, decode_buckets = 1;
    int32_t band_step = 0;
    uint8_t *flags = c->flags, bucket_flags[64] = {0}, band_flags = 0;
#define STEP(i) (band_step ? band_step : c->step[step_index(i)])
    /* Bands after the first have one step size; when it is out of range
     * nothing of the band is coded */
    if (c->band > 0) {
        band_step = c->step[6 + c->band];
        if (band_step <= 0 || band_step >= 0x8000) return;
    }
    /* Preliminary flags */
    for (int i = start; i < end; i++) {
        uint8_t f = 0;
        int32_t s = STEP(i);
        if (s > 0 && s < 0x8000) f = coef[i] ? FLAG_ACTIVE : FLAG_POTENTIAL;
        flags[i] = f;
        bucket_flags[i / 16] |= f;
        band_flags |= f;
    }
    band_active = (band_flags & FLAG_ACTIVE) ? 1 : 0;
    /* Block-band pass: whether any bucket has newly active coefficients */
    if (n == 16 && !band_active) decode_buckets = (band_flags & FLAG_POTENTIAL) && zp_decode(zp, &c->bucket_ctx);
    if (decode_buckets) {
        /* Bucket pass: which buckets have newly active coefficients. The
         * context counts the bucket's parent coefficients that are not zero
         * (the spec says the ones that are). */
        uint8_t decode_coefs[64] = {0};
        for (int j = first; j < first + n; j++) {
            int n0 = 0;
            if (!(bucket_flags[j] & FLAG_POTENTIAL)) continue;
            if (c->band > 0) {
                for (int i = 4 * j; i < 4 * j + 4; i++)
                    if (coef[i]) n0++;
                n0 = MIN(n0, 3);
            }
            decode_coefs[j] = (uint8_t)zp_decode(zp, &c->coef_ctx[c->band][band_active][n0]);
        }
        /* Newly active coefficients. Their contexts follow the bucket's
         * ACTIVE flag, not the block band's. */
        for (int j = first; j < first + n; j++) {
            int active, np = 0;
            if (!decode_coefs[j]) continue;
            active = (bucket_flags[j] & FLAG_ACTIVE) ? 1 : 0;
            for (int i = 16 * j; i < 16 * j + 16; i++)
                if (flags[i] == FLAG_POTENTIAL) np++;
            for (int i = 16 * j; i < 16 * j + 16; i++) {
                if (flags[i] != FLAG_POTENTIAL) continue;
                if (zp_decode(zp, &c->activate_ctx[active][MIN(7, np)])) {
                    coef[i] = iw_activate(zp, STEP(i));
                    counts[i / 16]++;
                    np = 0;
                }
                if (np > 0) np--;
            }
        }
    }
    /* Previously active coefficients: one more bit each */
    for (int i = start; i < end; i++) {
        if (flags[i] == FLAG_ACTIVE) coef[i] = iw_refine(zp, c, coef[i], STEP(i));
    }
#undef STEP
}

/* Decodes as iw_block_band does, for a band after the first: one step size
 * for all of it, so a bucket's coefficients are potential exactly while
 * some are zero, and the active counts say so without looking at them */
static void
iw_bucket_band(IWComponent *c, ZP *zp, int32_t *coef, uint8_t *active) {
    int first = band_buckets[c->band][0], n = band_buckets[c->band][1];
    int32_t s = c->step[6 + c->band];
    /* the active counts as the band starts; activations below change
     * active, not these */
    uint8_t before[16];
    /* the coefficients activated now, bucket by bucket, which the
     * refinement below leaves alone */
    uint16_t newly[16] = {0};
    int band_active = 0, decode_buckets = 1;
    if (s <= 0 || s >= 0x8000) return;
    for (int j = 0; j < n; j++) {
        before[j] = active[first + j];
        if (before[j]) band_active = 1;
    }
    if (n == 16 && !band_active) decode_buckets = zp_decode(zp, &c->bucket_ctx);
    if (decode_buckets) {
        uint8_t decode_coefs[16] = {0};
        for (int j = 0; j < n; j++) {
            int b = first + j, n0 = 0;
            if (before[j] == 16) continue;
            for (int i = 4 * b; i < 4 * b + 4; i++)
                if (coef[i]) n0++;
            decode_coefs[j] = (uint8_t)zp_decode(zp, &c->coef_ctx[c->band][band_active][MIN(n0, 3)]);
        }
        for (int j = 0; j < n; j++) {
            int b = first + j, act, np;
            if (!decode_coefs[j]) continue;
            act = before[j] ? 1 : 0;
            /* A bucket has at most 16 active coefficients, as one refined
             * to zero cannot be activated again, but corrupt data must not
             * make this negative, an index below */
            np = MAX(0, 16 - before[j]);
            for (int i = 16 * b; i < 16 * b + 16; i++) {
                if (coef[i]) continue;
                if (zp_decode(zp, &c->activate_ctx[act][MIN(7, np)])) {
                    coef[i] = iw_activate(zp, s);
                    active[b]++;
                    newly[j] |= (uint16_t)(1u << (i - 16 * b));
                    np = 0;
                }
                if (np > 0) np--;
            }
        }
    }
    if (!band_active) return;
    for (int j = 0; j < n; j++) {
        int b = first + j;
        if (!before[j]) continue;
        for (int k = 0; k < 16; k++) {
            int i = 16 * b + k;
            if (!coef[i] || (newly[j] & (1u << k))) continue;
            coef[i] = iw_refine(zp, c, coef[i], s);
        }
    }
}

/* Whether no slice can code anything more: every step size has halved to
 * zero */
static int
iw44_done(const IW44 *im) {
    for (int i = 0; i < im->ncomps; i++)
        for (int j = 0; j < 16; j++)
            if (im->comps[i].step[j]) return 0;
    return 1;
}

/* Decodes the next chunk of the layer */
static int
iw44_decode(IW44 *im, const uint8_t *data, size_t len, Error *e) {
    int serial, slices;
    ZP zp;
    if (len < 2) return fail(e, "IW44 chunk too short");
    serial = data[0];
    slices = data[1];
    data += 2;
    len -= 2;
    if (serial != im->serial) return fail(e, "IW44 chunk %d where %d was due", serial, im->serial);
    if (serial == 0) {
        /* The codec's version, 1.2 in practice: before 1.2, the header had
         * no chrominance delay */
        int major, minor, header_len;
        if (len < 2) return fail(e, "IW44 header too short");
        major = data[0] & 0x7f;
        minor = data[1];
        if (major != 1 || minor > 2) return fail(e, "IW44 version %d.%d is not supported", major, minor);
        header_len = minor >= 2 ? 7 : 6;
        if (len < (size_t)header_len) return fail(e, "IW44 header too short");
        im->gray = (data[0] & 0x80) != 0;
        im->w = data[2] << 8 | data[3];
        im->h = data[4] << 8 | data[5];
        im->delay = minor >= 2 ? data[6] & 0x7f : 0;
        /* the flag is set for full resolution */
        im->crcb_half = minor >= 2 && !(data[6] & 0x80);
        data += header_len;
        len -= header_len;
        if (!im->w || !im->h || (int64_t)im->w * im->h > MAX_IMAGE_PIXELS) return fail(e, "IW44 image of %dx%d", im->w, im->h);
        if (im->max_w && (im->w > im->max_w || im->h > im->max_h)) return fail(e, "IW44 layer of %dx%d on a %dx%d page", im->w, im->h, im->max_w, im->max_h);
        for (int i = 0; i < (im->gray ? 1 : 3); i++) {
            IWComponent *c = &im->comps[i];
            size_t nblocks;
            memset(c, 0, sizeof *c);
            c->blocks_wide = (im->w + 31) / 32;
            c->blocks_high = (im->h + 31) / 32;
            nblocks = (size_t)c->blocks_wide * c->blocks_high;
            memcpy(c->step, initial_steps, sizeof c->step);
            c->coef = calloc(nblocks, sizeof *c->coef);
            c->active = calloc(nblocks, sizeof *c->active);
            im->ncomps++;
            if (!c->coef || !c->active) return nomem(e);
        }
        im->started = 1;
    }
    if (!im->started) return fail(e, "IW44 data without its first chunk");
    im->serial++;
    zp_init(&zp, data, len);
    for (int s = 0; s < slices; s++) {
        int ncomps = (!im->gray && im->delay == 0) ? im->ncomps : 1;
        /* The slices left could code nothing, but would still take time
         * going through every block */
        if (iw44_done(im)) break;
        for (int ci = 0; ci < ncomps; ci++) {
            IWComponent *c = &im->comps[ci];
            size_t nblocks = (size_t)c->blocks_wide * c->blocks_high;
            for (size_t b = 0; b < nblocks; b++) {
                if (c->band == 0) iw_block_band(c, &zp, c->coef[b], c->active[b]);
                else iw_bucket_band(c, &zp, c->coef[b], c->active[b]);
            }
        }
        for (int ci = 0; ci < ncomps; ci++) iw_end_slice(&im->comps[ci]);
        if (im->delay > 0) im->delay--;
        if (zp_exhausted(&zp)) return fail(e, "IW44 chunk ends early");
    }
    return 0;
}

/* Inverts one level of the (4, 4) Deslauriers-Dubuc-Lemire transform on a
 * row of n samples: lifting the even samples, then predicting the odd ones.
 * As DjVuLibre does for rows of 4 to 7 samples, lifting reads odd samples
 * past the end, up to index 7, as the last odd sample rather than as zero.
 * (Columns follow the spec, and so do shorter and longer rows.) */
static void
lift_row(int32_t *c, int n) {
    int kmax = n - 1, last_odd = (kmax % 2 == 0) ? kmax - 1 : kmax;
    int past_end = n >= 4 && n <= 7;
#define AT(k) ((k) < 0 ? 0 : (k) <= kmax ? c[k] : (past_end && (k) <= 7) ? c[last_odd] : 0)
    for (int k = 0; k <= kmax; k += 2) c[k] -= (9 * (AT(k - 1) + AT(k + 1)) - (AT(k - 3) + AT(k + 3)) + 16) >> 5;
#undef AT
    for (int k = 1; k <= kmax; k += 2) {
        /* The spec prints c - floor((...+16)/32); the prediction adds and
         * divides by 16, as weights 9, 9, -1, -1 must */
        if (k - 3 >= 0 && k + 3 <= kmax) c[k] += (9 * (c[k - 1] + c[k + 1]) - (c[k - 3] + c[k + 3]) + 8) >> 4;
        else if (k + 1 <= kmax) c[k] += (c[k - 1] + c[k + 1] + 1) >> 1;
        else c[k] += c[k - 1];
    }
}

/* The columns inverted together: going down one column at a time, each
 * sample a row apart, missed the cache at every step, so that a large
 * layer took minutes */
#define TILE 64

/* Inverts one level of the transform, as lift_row does, on t columns of n
 * samples each, stored row by row, t to a row, with zero t zeros */
static void
lift_columns(int32_t *c, int n, int t, const int32_t *zero) {
    int kmax = n - 1;
#define ROW(k) ((k) < 0 || (k) > kmax ? zero : c + (size_t)(k) * t)
    for (int k = 0; k <= kmax; k += 2) {
        int32_t *r = c + (size_t)k * t;
        const int32_t *m1 = ROW(k - 1), *p1 = ROW(k + 1), *m3 = ROW(k - 3), *p3 = ROW(k + 3);
        for (int x = 0; x < t; x++) r[x] -= (9 * (m1[x] + p1[x]) - (m3[x] + p3[x]) + 16) >> 5;
    }
#undef ROW
    for (int k = 1; k <= kmax; k += 2) {
        int32_t *r = c + (size_t)k * t;
        const int32_t *m1 = r - t, *p1 = r + t, *m3 = r - 3 * t, *p3 = r + 3 * t;
        if (k - 3 >= 0 && k + 3 <= kmax) {
            for (int x = 0; x < t; x++) r[x] += (9 * (m1[x] + p1[x]) - (m3[x] + p3[x]) + 8) >> 4;
        } else if (k + 1 <= kmax) {
            for (int x = 0; x < t; x++) r[x] += (m1[x] + p1[x] + 1) >> 1;
        } else {
            for (int x = 0; x < t; x++) r[x] += m1[x];
        }
    }
}

/* Applies the inverse transform in place (10.6.4): at each scale down to
 * min_scale, the columns, then the rows, of the samples at multiples of s.
 * DjVuLibre keeps the samples in 16 bits, so a pass's results wrap around
 * where bright and dark meet sharply enough to overflow. */
static int
inverse_wavelet(int16_t *p, int w, int h, int min_scale, Error *e) {
    int32_t *buf = malloc((size_t)MAX(w, h * TILE) * sizeof *buf), zero[TILE] = {0};
    if (!buf) return nomem(e);
    for (int s = 16; s >= min_scale; s /= 2) {
        int ny = (h - 1) / s + 1, nx = (w - 1) / s + 1;
        for (int x0 = 0; x0 < nx; x0 += TILE) {
            int t = MIN(TILE, nx - x0);
            for (int j = 0; j < ny; j++) {
                const int16_t *row = p + (size_t)j * s * w + (size_t)x0 * s;
                int32_t *b = buf + (size_t)j * t;
                for (int i = 0; i < t; i++) b[i] = row[(size_t)i * s];
            }
            lift_columns(buf, ny, t, zero);
            for (int j = 0; j < ny; j++) {
                int16_t *row = p + (size_t)j * s * w + (size_t)x0 * s;
                const int32_t *b = buf + (size_t)j * t;
                for (int i = 0; i < t; i++) row[(size_t)i * s] = (int16_t)b[i];
            }
        }
        for (int y = 0; y < h; y += s) {
            int16_t *row = p + (size_t)y * w;
            for (int i = 0; i < nx; i++) buf[i] = row[(size_t)i * s];
            lift_row(buf, nx);
            for (int i = 0; i < nx; i++) row[(size_t)i * s] = (int16_t)buf[i];
        }
    }
    free(buf);
    return 0;
}

/* A component's values, bottom row first, with 6 fractional bits
 * (spec 10.6), in 16 bits as DjVuLibre keeps them. At half resolution, as
 * DjVuLibre decodes the chrominance of a layer coded so, the last scale of
 * the transform is left out, and each 2x2 block takes the value of its
 * bottom left sample. */
static int16_t *
iw_plane(const IWComponent *c, int w, int h, int half, Error *e) {
    int16_t *p = calloc((size_t)w * h, sizeof *p);
    if (!p) {
        nomem(e);
        return NULL;
    }
    /* Reorder each block's coefficients into the plane (10.6.3) */
    for (int by = 0; by < c->blocks_high; by++) {
        for (int bx = 0; bx < c->blocks_wide; bx++) {
            const int32_t *coef = c->coef[(size_t)by * c->blocks_wide + bx];
            for (int i = 0; i < 1024; i++) {
                int row, col, x, y;
                if (!coef[i]) continue;
                row = ((i >> 1) & 1) << 4 | ((i >> 3) & 1) << 3 | ((i >> 5) & 1) << 2 | ((i >> 7) & 1) << 1 | ((i >> 9) & 1);
                col = (i & 1) << 4 | ((i >> 2) & 1) << 3 | ((i >> 4) & 1) << 2 | ((i >> 6) & 1) << 1 | ((i >> 8) & 1);
                x = bx * 32 + col;
                y = by * 32 + row;
                if (x < w && y < h) p[(size_t)y * w + x] = (int16_t)coef[i];
            }
        }
    }
    if (inverse_wavelet(p, w, h, half ? 2 : 1, e)) {
        free(p);
        return NULL;
    }
    if (half) {
        for (int y = 0; y < h; y++) {
            int16_t *row = p + (size_t)y * w, *src = p + (size_t)(y & ~1) * w;
            for (int x = 0; x < w; x++) row[x] = src[x & ~1];
        }
    }
    return p;
}

/* Rounds a value with 6 fractional bits and clamps it to a signed byte
 * (10.6.5) */
static inline int32_t
to_byte(int32_t v) {
    v = (v + 32) >> 6;
    return MAX(-128, MIN(127, v));
}

static inline uint8_t
clamp8(int32_t v) {
    return (uint8_t)MAX(0, MIN(255, v));
}

/* The layer as decoded so far, as RGB, rows top first */
static uint8_t *
iw44_rgb(const IW44 *im, Error *e) {
    int w = im->w, h = im->h;
    int16_t *planes[3] = {NULL, NULL, NULL};
    uint8_t *rgb = NULL;
    if (!im->started) {
        fail(e, "IW44 layer has no data");
        return NULL;
    }
    for (int i = 0; i < im->ncomps; i++)
        if (!(planes[i] = iw_plane(&im->comps[i], w, h, i > 0 && im->crcb_half, e))) goto end;
    if (!(rgb = malloc((size_t)w * h * 3))) {
        nomem(e);
        goto end;
    }
    for (int row = 0; row < h; row++) {
        size_t o = (size_t)(h - 1 - row) * w;
        uint8_t *d = rgb + (size_t)row * w * 3;
        for (int x = 0; x < w; x++, d += 3) {
            if (im->gray) {
                d[0] = d[1] = d[2] = (uint8_t)(127 - to_byte(planes[0][o + x]));
            } else {
                int32_t y = to_byte(planes[0][o + x]) + 128, b = to_byte(planes[1][o + x]), r = to_byte(planes[2][o + x]);
                /* Spec 10.6.7, rounded as DjVuLibre does: blue is
                 * Y + 2Cb - floor(Cb/4) rather than Y + floor(7Cb/4) */
                d[0] = clamp8(y + r + (r >> 1));
                d[1] = clamp8(y - (b >> 2) - ((3 * r) >> 2));
                d[2] = clamp8(y + 2 * b - (b >> 2));
            }
        }
    }
end:
    for (int i = 0; i < 3; i++) free(planes[i]);
    return rgb;
}
/* }}} */

/* Compositing {{{ */

/* The factor f in 1..12 by which a layer of n samples covers a page of size
 * samples: n is size/f rounded up (spec 7.1.3.2) */
static int
subsampling(int size, int n) {
    for (int f = 1; f <= 12; f++)
        if ((size + f - 1) / f == n) return f;
    return MAX(1, (size + n - 1) / MAX(1, n));
}

/* For each of m output samples enlarging n source samples by f, the source
 * sample it starts from and its weight on the next one, in sixteenths.
 * Output sample x lies at round(16x/f) - round(8 - 8/f) sixteenths:
 * DjVuLibre's placement, found by measurement. */
static void
positions(int n, int m, int f, int *k, int32_t *p) {
    int shift = (16 * (f - 1) + f) / (2 * f);
    for (int x = 0; x < m; x++) {
        int pos = (int)MAX(0, (32 * (int64_t)x + f) / (2 * f) - shift);
        k[x] = pos >> 4;
        p[x] = pos & 15;
        if (k[x] >= n - 1) {
            k[x] = n - 1;
            p[x] = 0;
        }
    }
}

/* Enlarges an RGB layer by f to cover a w x h page, interpolating linearly,
 * columns first, rounded to bytes, then rows. Rows are placed from the
 * bottom, as DjVu counts them, so a layer that overhangs the page loses its
 * top rows. */
static uint8_t *
upscale(const uint8_t *src, int sw, int sh, int f, int w, int h, Error *e) {
    int *kx = malloc(w * sizeof *kx), *ky = malloc(h * sizeof *ky);
    int32_t *px = malloc(w * sizeof *px), *py = malloc(h * sizeof *py), *line = malloc((size_t)3 * sw * sizeof *line);
    uint8_t *dst = malloc((size_t)w * h * 3);
    if (!kx || !ky || !px || !py || !line || !dst) {
        nomem(e);
        free(dst);
        dst = NULL;
        goto end;
    }
    positions(sw, w, f, kx, px);
    positions(sh, h, f, ky, py);
    for (int y = 0; y < h; y++) {
        int yb = h - 1 - y, r0 = sh - 1 - ky[yb], r1 = MAX(0, r0 - 1);
        const uint8_t *a = src + (size_t)r0 * sw * 3, *b = src + (size_t)r1 * sw * 3;
        int32_t q = py[yb];
        uint8_t *d = dst + (size_t)y * w * 3;
        for (int i = 0; i < 3 * sw; i++) line[i] = (a[i] * (16 - q) + b[i] * q + 8) >> 4;
        for (int x = 0; x < w; x++) {
            int l = 3 * kx[x], r = 3 * MIN(sw - 1, kx[x] + 1);
            int32_t qx = px[x];
            for (int c = 0; c < 3; c++) d[3 * x + c] = (uint8_t)((line[l + c] * (16 - qx) + line[r + c] * qx + 8) >> 4);
        }
    }
end:
    free(kx);
    free(ky);
    free(px);
    free(py);
    free(line);
    return dst;
}

static void
apply_lut(uint8_t *rgb, size_t n, const uint8_t *lut) {
    if (lut)
        for (size_t i = 0; i < n; i++) rgb[i] = lut[rgb[i]];
}

/* Paints the mask's pixels from fg, black without it. Unlike the
 * background, the foreground's samples are not interpolated: each covers
 * an f x f block, counted from the bottom left. */
static void
paint_mask(uint8_t *dst, const Bitmap *mask, const uint8_t *fg, int fw, int fh) {
    int w = mask->w, h = mask->h, f = fg ? subsampling(w, fw) : 1;
    for (int y = 0; y < h; y++) {
        const uint8_t *row = fg ? fg + (size_t)MAX(0, fh - 1 - (h - 1 - y) / f) * fw * 3 : NULL;
        for (int x = 0; x < w; x++) {
            uint8_t *d;
            if (!mask->pix[(size_t)y * w + x]) continue;
            d = dst + ((size_t)y * w + x) * 3;
            if (row) memcpy(d, row + 3 * MIN(x / f, fw - 1), 3);
            else d[0] = d[1] = d[2] = 0;
        }
    }
}

/* The colors of the mask's shapes, from an FGbz chunk */
typedef struct {
    const uint8_t *colors; /* RGB */
    int ncolors;
    const uint8_t *index; /* each blit's color, 16-bit big endian */
    size_t nindex;
} Palette;

static inline int
blit_color(const Palette *pal, size_t i) {
    if (pal->index && i < pal->nindex) return pal->index[2 * i] << 8 | pal->index[2 * i + 1];
    return 0;
}

/* Sorts the blits into the groups DjVuLibre paints together, found by
 * measurement (the spec says nothing of overlaps):
 *   - each color has an open group, which a blit of that color joins;
 *   - a color's group closes when a blit of it is left of the group's
 *     last blit;
 *   - when a blit is left of the blit before it, the group of that
 *     blit closes, and with it every group opened no later.
 * Groups are numbered in the order they open. */
static int32_t *
blit_groups(const Blit *blits, size_t nblits, const Palette *pal, Error *e) {
    int ncolors = MAX(pal->ncolors, 1);
    int32_t *groups = malloc(MAX(nblits, 1) * sizeof *groups), *open = malloc(ncolors * sizeof *open);
    int *open_colors = malloc(ncolors * sizeof *open_colors), nopen = 0;
    int *last_x = malloc(MAX(nblits, 1) * sizeof *last_x), ngroups = 0;
    if (!groups || !open || !open_colors || !last_x) {
        nomem(e);
        free(groups);
        groups = NULL;
        goto end;
    }
    for (int c = 0; c < ncolors; c++) open[c] = -1;
    for (size_t i = 0; i < nblits; i++) {
        int col = MIN(blit_color(pal, i), ncolors - 1);
        int32_t g;
        if (i > 0 && blits[i].x < blits[i - 1].x) {
            int32_t k = groups[i - 1];
            int kept = 0;
            for (int j = 0; j < nopen; j++) {
                int c = open_colors[j];
                if (open[c] <= k) open[c] = -1;
                else open_colors[kept++] = c;
            }
            nopen = kept;
        }
        if (open[col] >= 0 && blits[i].x < last_x[open[col]]) {
            open[col] = -1;
            for (int j = 0; j < nopen; j++)
                if (open_colors[j] == col) {
                    open_colors[j] = open_colors[--nopen];
                    break;
                }
        }
        g = open[col];
        if (g < 0) {
            g = ngroups++;
            open[col] = g;
            open_colors[nopen++] = col;
        }
        groups[i] = g;
        last_x[g] = blits[i].x;
    }
end:
    free(open);
    free(open_colors);
    free(last_x);
    return groups;
}

/* Paints each shape in its palette color. Overlapping shapes add their
 * colors, saturating at white, each group of blit_groups once. As the sums
 * saturate, their order does not matter, so the blits are painted group by
 * group, and a pixel needs only the last group that painted it to be
 * painted once by each. */
static int
paint_blits(uint8_t *dst, const Bitmap *mask, const Blit *blits, size_t nblits, const Palette *pal, Error *e) {
    int w = mask->w, h = mask->h, ret = -1;
    size_t npix = (size_t)w * h, ngroups = 0;
    uint8_t *sum = calloc(MAX(npix * 3, 1), 1);
    /* the last group that painted each pixel, plus one */
    int32_t *seen = calloc(MAX(npix, 1), sizeof *seen), *groups = NULL;
    /* the blits in the order they are painted, and where each group starts
     * in it */
    size_t *order = malloc(MAX(nblits, 1) * sizeof *order), *starts = NULL;
    if (!sum || !seen || !order) {
        nomem(e);
        goto end;
    }
    if (!(groups = blit_groups(blits, nblits, pal, e))) goto end;
    for (size_t i = 0; i < nblits; i++) ngroups = MAX(ngroups, (size_t)groups[i] + 1);
    if (!(starts = calloc(ngroups + 1, sizeof *starts))) {
        nomem(e);
        goto end;
    }
    for (size_t i = 0; i < nblits; i++) starts[groups[i] + 1]++;
    for (size_t g = 0; g < ngroups; g++) starts[g + 1] += starts[g];
    for (size_t i = 0; i < nblits; i++) order[starts[groups[i]]++] = i;
    for (size_t n = 0; n < nblits; n++) {
        size_t i = order[n];
        int32_t g = groups[i];
        int ci = blit_color(pal, i);
        uint8_t black[3] = {0, 0, 0};
        const uint8_t *c = ci < pal->ncolors ? pal->colors + 3 * ci : black;
        const Bitmap *s = blits[i].shape;
        /* the rows and columns of the shape within the page */
        int bx = blits[i].x, by = blits[i].y;
        int xs = MAX(0, -bx), xe = MIN(s->w, w - bx), ys = MAX(0, -by), ye = MIN(s->h, h - by);
        for (int y = ys; y < ye; y++) {
            const uint8_t *row = s->pix + (size_t)y * s->w;
            size_t o = (size_t)(by + y) * w + bx;
            for (int x = xs; x < xe; x++) {
                uint8_t *d;
                if (!row[x] || seen[o + x] == g + 1) continue;
                seen[o + x] = g + 1;
                d = sum + 3 * (o + x);
                for (int k = 0; k < 3; k++) d[k] = (uint8_t)MIN(255, d[k] + c[k]);
            }
        }
    }
    for (size_t i = 0; i < npix; i++)
        if (mask->pix[i]) memcpy(dst + 3 * i, sum + 3 * i, 3);
    ret = 0;
end:
    free(sum);
    free(seen);
    free(groups);
    free(order);
    free(starts);
    return ret;
}
/* }}} */

/* Python interface {{{ */

typedef struct {
    Py_buffer *items;
    Py_ssize_t n;
} Buffers;

static void
release_buffers(Buffers *b) {
    for (Py_ssize_t i = 0; i < b->n; i++) PyBuffer_Release(&b->items[i]);
    PyMem_Free(b->items);
    b->items = NULL;
    b->n = 0;
}

/* The buffers of the items of seq. They are taken from a tuple of them, as
 * getting a buffer can run Python code, which could change a list. */
static int
get_buffers(PyObject *seq, Buffers *b) {
    PyObject *items = PySequence_Tuple(seq);
    Py_ssize_t n;
    if (!items) return -1;
    n = PyTuple_GET_SIZE(items);
    b->items = PyMem_Calloc(MAX(n, 1), sizeof *b->items);
    b->n = 0;
    if (!b->items) {
        Py_DECREF(items);
        PyErr_NoMemory();
        return -1;
    }
    for (Py_ssize_t i = 0; i < n; i++) {
        if (PyObject_GetBuffer(PyTuple_GET_ITEM(items, i), &b->items[i], PyBUF_SIMPLE)) {
            Py_DECREF(items);
            release_buffers(b);
            return -1;
        }
        b->n++;
    }
    Py_DECREF(items);
    return 0;
}

static void
set_error(const Error *e) {
    if (e->nomem) PyErr_NoMemory();
    else PyErr_SetString(PyExc_ValueError, e->msg[0] ? e->msg : "Corrupt DjVu data");
}

/* Decodes a JB2 image, with the symbols of its shared dictionary, if any */
static int
decode_mask(const Py_buffer *sjbz, const Py_buffer *djbz, Pool *pool, JB2 *img, Error *e) {
    JB2 dict = {0};
    int ret;
    dict.pool = pool;
    dict.err = e;
    img->pool = pool;
    img->err = e;
    if (djbz && djbz->buf && jb2_run(&dict, djbz->buf, djbz->len, NULL, 0, 1)) {
        jb2_free(&dict);
        return -1;
    }
    ret = jb2_run(img, sjbz->buf, sjbz->len, dict.library, dict.nlib, 0);
    jb2_free(&dict);
    return ret;
}

/* Decodes an IW44 layer no larger than max_w x max_h, unless they are 0 */
static uint8_t *
decode_layer(const Buffers *chunks, int max_w, int max_h, int *w, int *h, Error *e) {
    IW44 im = {0};
    uint8_t *rgb = NULL;
    im.max_w = max_w;
    im.max_h = max_h;
    for (Py_ssize_t i = 0; i < chunks->n; i++)
        if (iw44_decode(&im, chunks->items[i].buf, chunks->items[i].len, e)) goto end;
    if ((rgb = iw44_rgb(&im, e))) {
        *w = im.w;
        *h = im.h;
    }
end:
    iw44_free(&im);
    return rgb;
}

static PyObject *
py_decode_jb2(PyObject *self, PyObject *args) {
    Py_buffer sjbz = {0}, djbz = {0};
    Pool pool = {0};
    JB2 img = {0};
    Error e = {0};
    PyObject *ans = NULL;
    int ok;
    if (!PyArg_ParseTuple(args, "y*|z*", &sjbz, &djbz)) return NULL;
    Py_BEGIN_ALLOW_THREADS;
    ok = decode_mask(&sjbz, &djbz, &pool, &img, &e) == 0;
    Py_END_ALLOW_THREADS;
    if (ok) ans = Py_BuildValue("iiy#", img.image->w, img.image->h, (const char *)img.image->pix, (Py_ssize_t)img.image->w * img.image->h);
    else set_error(&e);
    jb2_free(&img);
    pool_free(&pool);
    PyBuffer_Release(&sjbz);
    if (djbz.obj) PyBuffer_Release(&djbz);
    return ans;
}

static PyObject *
py_decode_iw44(PyObject *self, PyObject *args) {
    PyObject *seq, *ans = NULL;
    Buffers chunks = {0};
    Error e = {0};
    uint8_t *rgb;
    int w = 0, h = 0;
    if (!PyArg_ParseTuple(args, "O", &seq)) return NULL;
    if (get_buffers(seq, &chunks)) return NULL;
    Py_BEGIN_ALLOW_THREADS;
    rgb = decode_layer(&chunks, 0, 0, &w, &h, &e);
    Py_END_ALLOW_THREADS;
    release_buffers(&chunks);
    if (!rgb) {
        set_error(&e);
        return NULL;
    }
    ans = Py_BuildValue("iiy#", w, h, (const char *)rgb, (Py_ssize_t)w * h * 3);
    free(rgb);
    return ans;
}

typedef struct {
    int w, h;
    const uint8_t *lut;
    const Py_buffer *sjbz, *djbz;
    const Buffers *bg44, *fg44;
    Palette pal;
    int has_palette;
} PageData;

/* Renders a page at full size. A page with a background shows the mask in
 * the foreground's colors. A page without one is bitonal, the mask black
 * on white, whatever its colors, and so, as DjVuLibre renders it, is a page
 * with a background but no colors for its mask. */
static uint8_t *
render(const PageData *p, Error *e) {
    Pool pool = {0};
    JB2 mask = {0};
    uint8_t *bg = NULL, *fg = NULL, *dst = NULL;
    int bgw = 0, bgh = 0, fgw = 0, fgh = 0, has_mask = p->sjbz && p->sjbz->buf;
    int use_bg = p->bg44->n && (!has_mask || p->has_palette || p->fg44->n);
    size_t n = (size_t)p->w * p->h * 3;
    if (use_bg && !(bg = decode_layer(p->bg44, p->w, p->h, &bgw, &bgh, e))) goto fail;
    if (has_mask) {
        if (decode_mask(p->sjbz, p->djbz, &pool, &mask, e)) goto fail;
        if (mask.image->w != p->w || mask.image->h != p->h) {
            fail(e, "%dx%d mask on a %dx%d page", mask.image->w, mask.image->h, p->w, p->h);
            goto fail;
        }
        if (bg && !p->has_palette && p->fg44->n) {
            if (!(fg = decode_layer(p->fg44, p->w, p->h, &fgw, &fgh, e))) goto fail;
            /* Layers are corrected before they combine */
            apply_lut(fg, (size_t)fgw * fgh * 3, p->lut);
        }
    }
    if (bg) {
        dst = upscale(bg, bgw, bgh, subsampling(p->w, bgw), p->w, p->h, e);
        if (!dst) goto fail;
        apply_lut(dst, n, p->lut);
    } else {
        if (!(dst = malloc(MAX(n, 1)))) {
            nomem(e);
            goto fail;
        }
        memset(dst, 255, n);
    }
    if (has_mask) {
        if (bg && p->has_palette) {
            if (paint_blits(dst, mask.image, mask.blits, mask.nblits, &p->pal, e)) goto fail;
        } else {
            paint_mask(dst, mask.image, fg, fgw, fgh);
        }
    }
    goto end;
fail:
    free(dst);
    dst = NULL;
end:
    free(bg);
    free(fg);
    jb2_free(&mask);
    pool_free(&pool);
    return dst;
}

static PyObject *
py_render_page(PyObject *self, PyObject *args) {
    int w, h;
    Py_buffer lut = {0}, sjbz = {0}, djbz = {0}, colors = {0}, index = {0};
    PyObject *bg_seq, *fg_seq, *ans = NULL;
    Buffers bg44 = {0}, fg44 = {0};
    PageData p = {0};
    Error e = {0};
    uint8_t *rgb = NULL;
    if (!PyArg_ParseTuple(args, "iiz*z*z*OOz*z*", &w, &h, &lut, &sjbz, &djbz, &bg_seq, &fg_seq, &colors, &index)) return NULL;
    /* An INFO chunk's sizes are 16 bits */
    if (w <= 0 || h <= 0 || w > 65535 || h > 65535 || (int64_t)w * h > MAX_RENDER_PIXELS) {
        PyErr_Format(PyExc_ValueError, "Cannot render a page of %dx%d pixels", w, h);
        goto end;
    }
    if (lut.obj && lut.len != 256) {
        PyErr_SetString(PyExc_ValueError, "The gamma table must have 256 entries");
        goto end;
    }
    if (colors.obj && (colors.len % 3 || colors.len / 3 > 65535)) {
        PyErr_SetString(PyExc_ValueError, "Palette colors must be RGB triples");
        goto end;
    }
    if (get_buffers(bg_seq, &bg44) || get_buffers(fg_seq, &fg44)) goto end;
    p.w = w;
    p.h = h;
    p.lut = lut.obj ? lut.buf : NULL;
    p.sjbz = sjbz.obj ? &sjbz : NULL;
    p.djbz = djbz.obj ? &djbz : NULL;
    p.bg44 = &bg44;
    p.fg44 = &fg44;
    p.has_palette = colors.obj != NULL;
    p.pal.colors = colors.buf;
    p.pal.ncolors = colors.obj ? (int)(colors.len / 3) : 0;
    p.pal.index = index.obj ? index.buf : NULL;
    p.pal.nindex = index.obj ? (size_t)index.len / 2 : 0;
    Py_BEGIN_ALLOW_THREADS;
    rgb = render(&p, &e);
    Py_END_ALLOW_THREADS;
    if (rgb) ans = PyBytes_FromStringAndSize((const char *)rgb, (Py_ssize_t)w * h * 3);
    else set_error(&e);
    free(rgb);
end:
    release_buffers(&bg44);
    release_buffers(&fg44);
    if (lut.obj) PyBuffer_Release(&lut);
    if (sjbz.obj) PyBuffer_Release(&sjbz);
    if (djbz.obj) PyBuffer_Release(&djbz);
    if (colors.obj) PyBuffer_Release(&colors);
    if (index.obj) PyBuffer_Release(&index);
    return ans;
}

static PyMethodDef methods[] = {
    {"render_page",
     py_render_page,
     METH_VARARGS,
     "render_page(width, height, gamma_table, sjbz, djbz, bg44_chunks, fg44_chunks, palette_colors, palette_index) -> bytes\n\n"
     "Render a page of width x height pixels, before its rotation, as RGB rows top first. "
     "gamma_table is None or 256 bytes. sjbz and djbz are the mask and its shared dictionary, or None. "
     "bg44_chunks and fg44_chunks are sequences of the IW44 chunks of the background and the foreground. "
     "palette_colors is None or the RGB triples of the FGbz chunk, gamma corrected, "
     "palette_index None or the 16-bit big endian color of each blit."},
    {"decode_jb2",
     py_decode_jb2,
     METH_VARARGS,
     "decode_jb2(sjbz, djbz=None) -> (width, height, pixels)\n\n"
     "Decode a JB2 image, one byte per pixel, 1 for black, rows top first."},
    {"decode_iw44",
     py_decode_iw44,
     METH_VARARGS,
     "decode_iw44(chunks) -> (width, height, rgb)\n\n"
     "Decode the IW44 chunks of a layer as RGB rows top first."},
    {NULL, NULL, 0, NULL},
};

static int
exec_module(PyObject *module) {
    return 0;
}

static PyModuleDef_Slot slots[] = {{Py_mod_exec, exec_module}, {0, NULL}};

static struct PyModuleDef module_def = {
    .m_base = PyModuleDef_HEAD_INIT,
    .m_name = "djvudec",
    .m_doc = "Decoders for the image layers of DjVu pages",
    .m_methods = methods,
    .m_slots = slots,
};

CALIBRE_MODINIT_FUNC
PyInit_djvudec(void) { return PyModuleDef_Init(&module_def); }
/* }}} */
