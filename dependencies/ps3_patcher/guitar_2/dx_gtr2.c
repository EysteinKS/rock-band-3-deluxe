/*
    Rock Band 3 Deluxe - Guitar 2 chart copy

    The engine gives every player their own copy of a chart, and it makes one
    chart per MIDI track. For two players to play the guitar chart, the MIDI
    needs a second guitar track. This routine adds it: it appends a copy of the
    "PART GUITAR" track to a MIDI file held in memory and names the copy
    "PART DXGTR2". _ark/config/beatmatcher.dta maps that name to a second
    guitar chart on the guitar audio.

    It is meant to be called by the game patch on the buffer the engine has
    just read a song's MIDI into, before the engine parses it, for the song's
    own MIDI and for any update MIDI merged on top of it.

    The routine is self contained so its compiled code can be placed anywhere:
    no calls, no globals, no string constants and no stack frame. The PowerPC
    build only saves a few registers just below the stack pointer, in the 288
    bytes the ABI sets aside for that, so the code that calls it must leave
    that space free. test_dx_gtr2.py checks that all of this still holds.
*/

typedef unsigned char u8;
typedef unsigned int u32;

#define DX_GTR2_NAME_LEN 11 /* "PART GUITAR" and "PART DXGTR2" are the same length */

static inline __attribute__((always_inline)) u32 dx_be32(const u8 *p) {
    return ((u32)p[0] << 24) | ((u32)p[1] << 16) | ((u32)p[2] << 8) | (u32)p[3];
}

/*
    Finds a track's name. `d` is the data of one MTrk chunk, `len` its length.
    Returns the offset of the name's text if the track is named by a track name
    event (FF 03) at tick 0 that is DX_GTR2_NAME_LEN bytes long, else 0.
    The engine only accepts track names at tick 0. Other meta events and sysex
    at tick 0 may come first; a note or any other channel event ends the search.
*/
static inline __attribute__((always_inline)) u32 dx_track_name(const u8 *d, u32 len) {
    u32 p = 0;
    for (;;) {
        u32 status, type, n, i;
        /* delta time: anything but a single zero byte is past tick 0 */
        if (p >= len || d[p] != 0)
            return 0;
        p++;
        if (p >= len)
            return 0;
        status = d[p++];
        if (status == 0xFF) {
            if (p >= len)
                return 0;
            type = d[p++];
        } else if (status == 0xF0 || status == 0xF7) {
            type = 0;
        } else {
            return 0;
        }
        /* variable length quantity: up to four bytes, seven bits each */
        n = 0;
        for (i = 0;; i++) {
            u32 b;
            if (i == 4 || p >= len)
                return 0;
            b = d[p++];
            n = (n << 7) | (b & 0x7F);
            if (!(b & 0x80))
                break;
        }
        if (n > len - p)
            return 0;
        if (type == 0x03)
            return n == DX_GTR2_NAME_LEN ? p : 0;
        if (type == 0x2F) /* end of track */
            return 0;
        p += n;
    }
}

/*
    midi      the MIDI file. The buffer must hold `size` bytes and, where the
              copy is to be made, `capacity` bytes.
    size      length of the MIDI file in the buffer
    capacity  how many bytes of the buffer may be used

    Returns 0, leaving the buffer untouched, when there is nothing to do: the
    file is not a MIDI the engine would load, it has no "PART GUITAR" track, or
    it already has a "PART DXGTR2" track.

    Otherwise returns the length of the file with the copy appended. If that
    fits in `capacity` the copy has been made; if not, the buffer is untouched,
    so a caller can pass capacity 0 to ask for the length first.

    A capacity of twice the size is always enough. The copy is written after
    the last track, and the engine stops reading at the end of the last track,
    so bytes left over between the returned length and the end of the buffer
    are harmless.
*/
u32 dx_gtr2(u8 *midi, u32 size, u32 capacity) {
    u32 ntrks, pos, i;
    u32 src = 0, src_len = 0, src_name = 0;
    u32 end, need;

    /* header chunk: "MThd", length 6, format 1, track count, division */
    if (size < 14)
        return 0;
    if (dx_be32(midi) != 0x4D546864 || dx_be32(midi + 4) != 6)
        return 0;
    if (midi[8] != 0 || midi[9] != 1)
        return 0;
    ntrks = ((u32)midi[10] << 8) | midi[11];
    if (ntrks == 0 || ntrks >= 0x7FFF)
        return 0;

    /* walk the tracks the header counts, as the engine does */
    pos = 14;
    for (i = 0; i < ntrks; i++) {
        u32 len, name;
        const u8 *t;
        if (size - pos < 8)
            return 0;
        if (dx_be32(midi + pos) != 0x4D54726B) /* "MTrk" */
            return 0;
        len = dx_be32(midi + pos + 4);
        if (len > size - pos - 8)
            return 0;
        name = dx_track_name(midi + pos + 8, len);
        if (name) {
            t = midi + pos + 8 + name;
            if (t[0] == 'P' && t[1] == 'A' && t[2] == 'R' && t[3] == 'T' && t[4] == ' ') {
                if (t[5] == 'D' && t[6] == 'X' && t[7] == 'G' && t[8] == 'T' && t[9] == 'R'
                    && t[10] == '2')
                    return 0; /* already has the copy */
                if (!src_len && t[5] == 'G' && t[6] == 'U' && t[7] == 'I' && t[8] == 'T'
                    && t[9] == 'A' && t[10] == 'R') {
                    src = pos;
                    src_len = len + 8;
                    src_name = name + 8;
                }
            }
        }
        pos += len + 8;
    }
    if (!src_len)
        return 0;

    end = pos;
    if (src_len > 0xFFFFFFFFu - end)
        return 0;
    need = end + src_len;
    if (need > capacity)
        return need;

    for (i = 0; i < src_len; i++)
        midi[end + i] = midi[src + i];
    midi[end + src_name + 5] = 'D';
    midi[end + src_name + 6] = 'X';
    midi[end + src_name + 7] = 'G';
    midi[end + src_name + 8] = 'T';
    midi[end + src_name + 9] = 'R';
    midi[end + src_name + 10] = '2';
    ntrks++;
    midi[10] = (u8)(ntrks >> 8);
    midi[11] = (u8)ntrks;
    return need;
}
