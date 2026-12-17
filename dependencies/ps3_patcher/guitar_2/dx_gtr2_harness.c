/*
    Test harness for dx_gtr2.c, driven by test_dx_gtr2.py.

    harness list <file>
        <file> holds one MIDI path per line. For each, runs the routine through
        every way it can be called and prints "<length> <crc32 of result> <path>",
        or "0 0 <path>" when the routine leaves the file alone. The script
        compares these against its own implementation. This is how the PowerPC
        build is checked, under qemu.

    harness fuzz <midi> <iterations> <seed>
        Damages the MIDI at random and runs the routine on it. Every buffer is
        allocated at exactly the size the routine is told, so a build with
        AddressSanitizer catches any read or write outside it.

    Exits non-zero, with a message, on the first broken promise.
*/

#include <stdio.h>
#include <stdlib.h>
#include <string.h>

typedef unsigned char u8;
typedef unsigned int u32;

u32 dx_gtr2(u8 *midi, u32 size, u32 capacity);

#define GUARD 32

static void fail(const char *what, const char *path) {
    fprintf(stderr, "FAIL: %s: %s\n", what, path);
    exit(1);
}

static u32 crc32(const u8 *p, u32 n) {
    u32 c = 0xFFFFFFFFu;
    while (n--) {
        int k;
        c ^= *p++;
        for (k = 0; k < 8; k++)
            c = (c >> 1) ^ (0xEDB88320u & (0u - (c & 1)));
    }
    return ~c;
}

static u8 *read_file(const char *path, u32 *size) {
    FILE *f = fopen(path, "rb");
    long n;
    u8 *buf;
    if (!f)
        fail("cannot open", path);
    fseek(f, 0, SEEK_END);
    n = ftell(f);
    fseek(f, 0, SEEK_SET);
    buf = malloc(n ? n : 1);
    if (fread(buf, 1, n, f) != (size_t)n)
        fail("cannot read", path);
    fclose(f);
    *size = (u32)n;
    return buf;
}

/*
    Runs the routine on a fresh copy of `data` in a buffer of exactly
    max(size, capacity) bytes. With `guard`, GUARD extra bytes follow and must
    come back untouched; without, the allocation is exact so that
    AddressSanitizer sees any overrun. Returns the buffer through `out`.
*/
static u32 run(const u8 *data, u32 size, u32 capacity, int guard, u8 **out, const char *path) {
    u32 alloc = size > capacity ? size : capacity;
    u32 total = alloc + (guard ? GUARD : 0);
    u8 *buf = malloc(total ? total : 1);
    u32 ret, i;
    memset(buf, 0xEE, alloc);
    memcpy(buf, data, size);
    if (guard)
        memset(buf + alloc, 0xA5, GUARD);
    ret = dx_gtr2(buf, size, capacity);
    if (guard)
        for (i = 0; i < GUARD; i++)
            if (buf[alloc + i] != 0xA5)
                fail("wrote past the buffer", path);
    if (ret == 0 || ret > capacity) {
        if (memcmp(buf, data, size))
            fail("changed a buffer it reported leaving alone", path);
        for (i = size; i < alloc; i++)
            if (buf[i] != 0xEE)
                fail("wrote beyond the file while leaving it alone", path);
    }
    *out = buf;
    return ret;
}

static u32 check(const u8 *data, u32 size, const char *path, u32 *crc) {
    u8 *a, *b;
    u32 need = run(data, size, 0, 0, &a, path);
    free(a);
    if (need == 0) {
        if (run(data, size, size * 2, 1, &a, path) != 0)
            fail("copies only when given room", path);
        free(a);
        *crc = 0;
        return 0;
    }
    if (need > size * 2 && size * 2 > size)
        fail("needs more than twice the size", path);
    if (run(data, size, need - 1, 1, &a, path) != need)
        fail("length changed with capacity", path);
    free(a);
    if (run(data, size, need, 0, &a, path) != need)
        fail("did not copy at exact capacity", path);
    if (run(data, size, need, 1, &b, path) != need || memcmp(a, b, need))
        fail("result differs between runs", path);
    free(b);
    if (run(data, size, size * 2 > need ? size * 2 : need, 1, &b, path) != need
        || memcmp(a, b, need))
        fail("result differs with spare capacity", path);
    free(b);
    /* a file that has the copy must be left alone */
    if (run(a, need, need * 2, 1, &b, path) != 0)
        fail("copied twice", path);
    free(b);
    *crc = crc32(a, need);
    free(a);
    return need;
}

static u32 rng_state;
static u32 rng(void) {
    rng_state ^= rng_state << 13;
    rng_state ^= rng_state >> 17;
    rng_state ^= rng_state << 5;
    return rng_state;
}

int main(int argc, char **argv) {
    if (argc == 3 && !strcmp(argv[1], "list")) {
        FILE *list = fopen(argv[2], "r");
        char path[4096];
        if (!list)
            fail("cannot open", argv[2]);
        while (fgets(path, sizeof path, list)) {
            u32 size, crc, need;
            u8 *data;
            path[strcspn(path, "\r\n")] = 0;
            if (!path[0])
                continue;
            data = read_file(path, &size);
            need = check(data, size, path, &crc);
            printf("%u %u %s\n", need, crc, path);
            free(data);
        }
        fclose(list);
        return 0;
    }
    if (argc == 5 && !strcmp(argv[1], "fuzz")) {
        u32 size, n = (u32)strtoul(argv[3], 0, 10), it, copied = 0;
        u8 *orig = read_file(argv[2], &size);
        u8 *data = malloc(size + 1);
        rng_state = (u32)strtoul(argv[4], 0, 10) | 1;
        for (it = 0; it < n; it++) {
            u32 len = size, k, crc;
            memcpy(data, orig, size);
            switch (rng() % 4) {
            case 0: /* cut short */
                len = rng() % (size + 1);
                break;
            case 1: /* flip a few bytes anywhere */
                for (k = rng() % 4 + 1; k; k--)
                    data[rng() % size] ^= (u8)(1u << (rng() % 8));
                break;
            case 2: /* damage the first 64 bytes, where the header and first track sit */
                for (k = rng() % 4 + 1; k; k--)
                    data[rng() % (size < 64 ? size : 64)] = (u8)rng();
                break;
            default: /* overwrite four bytes, to hit a length field now and then */
                if (size >= 4) {
                    u32 at = rng() % (size - 3), v = rng() % 3 ? rng() % (size * 2) : rng();
                    data[at] = (u8)(v >> 24);
                    data[at + 1] = (u8)(v >> 16);
                    data[at + 2] = (u8)(v >> 8);
                    data[at + 3] = (u8)v;
                }
                break;
            }
            if (check(data, len, argv[2], &crc))
                copied++;
        }
        printf("%u of %u damaged files still got a copy\n", copied, n);
        free(data);
        free(orig);
        return 0;
    }
    fprintf(stderr, "usage: harness list <file> | harness fuzz <midi> <iterations> <seed>\n");
    return 2;
}
