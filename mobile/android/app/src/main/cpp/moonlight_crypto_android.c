/*
 * Self-contained FIPS-197 AES (128/192/256) + CBC + NIST SP 800-38D GCM
 * crypto backend for moonlight-common-c on Android (16 KB page-size safe,
 * zero external OpenSSL .so dependencies).
 */
#include "Limelight-internal.h"
#include "PlatformCrypto.h"

#include <fcntl.h>
#include <stdint.h>
#include <stdlib.h>
#include <string.h>
#include <unistd.h>

/* ---- FIPS-197 AES ---- */
static const uint8_t AES_SBOX[256] = {
    0x63,0x7c,0x77,0x7b,0xf2,0x6b,0x6f,0xc5,0x30,0x01,0x67,0x2b,0xfe,0xd7,0xab,0x76,
    0xca,0x82,0xc9,0x7d,0xfa,0x59,0x47,0xf0,0xad,0xd4,0xa2,0xaf,0x9c,0xa4,0x72,0xc0,
    0xb7,0xfd,0x93,0x26,0x36,0x3f,0xf7,0xcc,0x34,0xa5,0xe5,0xf1,0x71,0xd8,0x31,0x15,
    0x04,0xc7,0x23,0xc3,0x18,0x96,0x05,0x9a,0x07,0x12,0x80,0xe2,0xeb,0x27,0xb2,0x75,
    0x09,0x83,0x2c,0x1a,0x1b,0x6e,0x5a,0xa0,0x52,0x3b,0xd6,0xb3,0x29,0xe3,0x2f,0x84,
    0x53,0xd1,0x00,0xed,0x20,0xfc,0xb1,0x5b,0x6a,0xcb,0xbe,0x39,0x4a,0x4c,0x58,0xcf,
    0xd0,0xef,0xaa,0xfb,0x43,0x4d,0x33,0x85,0x45,0xf9,0x02,0x7f,0x50,0x3c,0x9f,0xa8,
    0x51,0xa3,0x40,0x8f,0x92,0x9d,0x38,0xf5,0xbc,0xb6,0xda,0x21,0x10,0xff,0xf3,0xd2,
    0xcd,0x0c,0x13,0xec,0x5f,0x97,0x44,0x17,0xc4,0xa7,0x7e,0x3d,0x64,0x5d,0x19,0x73,
    0x60,0x81,0x4f,0xdc,0x22,0x2a,0x90,0x88,0x46,0xee,0xb8,0x14,0xde,0x5e,0x0b,0xdb,
    0xe0,0x32,0x3a,0x0a,0x49,0x06,0x24,0x5c,0xc2,0xd3,0xac,0x62,0x91,0x95,0xe4,0x79,
    0xe7,0xc8,0x37,0x6d,0x8d,0xd5,0x4e,0xa9,0x6c,0x56,0xf4,0xea,0x65,0x7a,0xae,0x08,
    0xba,0x78,0x25,0x2e,0x1c,0xa6,0xb4,0xc6,0xe8,0xdd,0x74,0x1f,0x4b,0xbd,0x8b,0x8a,
    0x70,0x3e,0xb5,0x66,0x48,0x03,0xf6,0x0e,0x61,0x35,0x57,0xb9,0x86,0xc1,0x1d,0x9e,
    0xe1,0xf8,0x98,0x11,0x69,0xd9,0x8e,0x94,0x9b,0x1e,0x87,0xe9,0xce,0x55,0x28,0xdf,
    0x8c,0xa1,0x89,0x0d,0xbf,0xe6,0x42,0x68,0x41,0x99,0x2d,0x0f,0xb0,0x54,0xbb,0x16
};

static const uint8_t AES_RSBOX[256] = {
    0x52,0x09,0x6a,0xd5,0x30,0x36,0xa5,0x38,0xbf,0x40,0xa3,0x9e,0x81,0xf3,0xd7,0xfb,
    0x7c,0xe3,0x39,0x82,0x9b,0x2f,0xff,0x87,0x34,0x8e,0x43,0x44,0xc4,0xde,0xe9,0xcb,
    0x54,0x7b,0x94,0x32,0xa6,0xc2,0x23,0x3d,0xee,0x4c,0x95,0x0b,0x42,0xfa,0xc3,0x4e,
    0x08,0x2e,0xa1,0x66,0x28,0xd9,0x24,0xb2,0x76,0x5b,0xa2,0x49,0x6d,0x8b,0xd1,0x25,
    0x72,0xf8,0xf6,0x64,0x86,0x68,0x98,0x16,0xd4,0xa4,0x5c,0xcc,0x5d,0x65,0xb6,0x92,
    0x6c,0x70,0x48,0x50,0xfd,0xed,0xb9,0xda,0x5e,0x15,0x46,0x57,0xa7,0x8d,0x9d,0x84,
    0x90,0xd8,0xab,0x00,0x8c,0xbc,0xd3,0x0a,0xf7,0xe4,0x58,0x05,0xb8,0xb3,0x45,0x06,
    0xd0,0x2c,0x1e,0x8f,0xca,0x3f,0x0f,0x02,0xc1,0xaf,0xbd,0x03,0x01,0x13,0x8a,0x6b,
    0x3a,0x91,0x11,0x41,0x4f,0x67,0xdc,0xea,0x97,0xf2,0xcf,0xce,0xf0,0xb4,0xe6,0x73,
    0x96,0xac,0x74,0x22,0xe7,0xad,0x35,0x85,0xe2,0xf9,0x37,0xe8,0x1c,0x75,0xdf,0x6e,
    0x47,0xf1,0x1a,0x71,0x1d,0x29,0xc5,0x89,0x6f,0xb7,0x62,0x0e,0xaa,0x18,0xbe,0x1b,
    0xfc,0x56,0x3e,0x4b,0xc6,0xd2,0x79,0x20,0x9a,0xdb,0xc0,0xfe,0x78,0xcd,0x5a,0xf4,
    0x1f,0xdd,0xa8,0x33,0x88,0x07,0xc7,0x31,0xb1,0x12,0x10,0x59,0x27,0x80,0xec,0x5f,
    0x60,0x51,0x7f,0xa9,0x19,0xb5,0x4a,0x0d,0x2d,0xe5,0x7a,0x9f,0x93,0xc9,0x9c,0xef,
    0xa0,0xe0,0x3b,0x4d,0xae,0x2a,0xf5,0xb0,0xc8,0xeb,0xbb,0x3c,0x83,0x53,0x99,0x61,
    0x17,0x2b,0x04,0x7e,0xba,0x77,0xd6,0x26,0xe1,0x69,0x14,0x63,0x55,0x21,0x0c,0x7d
};

static const uint8_t AES_RCON[11] = {
    0x00, 0x01, 0x02, 0x04, 0x08, 0x10, 0x20, 0x40, 0x80, 0x1b, 0x36
};

typedef struct {
    uint8_t rk[240];
    int nr;
    uint8_t cbc_iv[16];
    bool has_key;
} AesState;

static inline uint8_t xtime(uint8_t x) {
    return (uint8_t)((x << 1) ^ ((x & 0x80) ? 0x1b : 0));
}

static inline uint8_t gmul(uint8_t a, uint8_t b) {
    uint8_t p = 0;
    for (int i = 0; i < 8; i++) {
        if (b & 1) p ^= a;
        uint8_t hi = a & 0x80;
        a <<= 1;
        if (hi) a ^= 0x1b;
        b >>= 1;
    }
    return p;
}

static bool aes_set_key(AesState* st, const uint8_t* key, int keyLen) {
    int nk;
    if (keyLen == 16) { nk = 4; st->nr = 10; }
    else if (keyLen == 24) { nk = 6; st->nr = 12; }
    else if (keyLen == 32) { nk = 8; st->nr = 14; }
    else return false;

    memcpy(st->rk, key, (size_t)keyLen);
    int totalWords = 4 * (st->nr + 1);
    for (int i = nk; i < totalWords; i++) {
        uint8_t t[4];
        memcpy(t, &st->rk[(i - 1) * 4], 4);
        if (i % nk == 0) {
            uint8_t tmp = t[0];
            t[0] = AES_SBOX[t[1]] ^ AES_RCON[i / nk];
            t[1] = AES_SBOX[t[2]];
            t[2] = AES_SBOX[t[3]];
            t[3] = AES_SBOX[tmp];
        } else if (nk > 6 && (i % nk == 4)) {
            for (int j = 0; j < 4; j++) t[j] = AES_SBOX[t[j]];
        }
        for (int j = 0; j < 4; j++) {
            st->rk[i * 4 + j] = st->rk[(i - nk) * 4 + j] ^ t[j];
        }
    }
    st->has_key = true;
    return true;
}

static void aes_add_round_key(uint8_t s[16], const uint8_t* rk) {
    for (int i = 0; i < 16; i++) s[i] ^= rk[i];
}

static void aes_encrypt_block(const AesState* st, const uint8_t in[16], uint8_t out[16]) {
    uint8_t s[16];
    memcpy(s, in, 16);
    aes_add_round_key(s, st->rk);

    for (int r = 1; r <= st->nr; r++) {
        /* SubBytes */
        for (int i = 0; i < 16; i++) s[i] = AES_SBOX[s[i]];
        /* ShiftRows */
        uint8_t t;
        t = s[1]; s[1] = s[5]; s[5] = s[9]; s[9] = s[13]; s[13] = t;
        t = s[2]; s[2] = s[10]; s[10] = t; t = s[6]; s[6] = s[14]; s[14] = t;
        t = s[15]; s[15] = s[11]; s[11] = s[7]; s[7] = s[3]; s[3] = t;
        /* MixColumns (skip last round) */
        if (r < st->nr) {
            for (int c = 0; c < 4; c++) {
                uint8_t* col = &s[c * 4];
                uint8_t a0 = col[0], a1 = col[1], a2 = col[2], a3 = col[3];
                uint8_t xr = a0 ^ a1 ^ a2 ^ a3;
                col[0] ^= xr ^ xtime(a0 ^ a1);
                col[1] ^= xr ^ xtime(a1 ^ a2);
                col[2] ^= xr ^ xtime(a2 ^ a3);
                col[3] ^= xr ^ xtime(a3 ^ a0);
            }
        }
        aes_add_round_key(s, &st->rk[r * 16]);
    }
    memcpy(out, s, 16);
}

static void aes_decrypt_block(const AesState* st, const uint8_t in[16], uint8_t out[16]) {
    uint8_t s[16];
    memcpy(s, in, 16);
    aes_add_round_key(s, &st->rk[st->nr * 16]);

    for (int r = st->nr - 1; r >= 0; r--) {
        /* InvShiftRows */
        uint8_t t;
        t = s[13]; s[13] = s[9]; s[9] = s[5]; s[5] = s[1]; s[1] = t;
        t = s[2]; s[2] = s[10]; s[10] = t; t = s[6]; s[6] = s[14]; s[14] = t;
        t = s[3]; s[3] = s[7]; s[7] = s[11]; s[11] = s[15]; s[15] = t;
        /* InvSubBytes */
        for (int i = 0; i < 16; i++) s[i] = AES_RSBOX[s[i]];
        aes_add_round_key(s, &st->rk[r * 16]);
        /* InvMixColumns (skip round 0) */
        if (r > 0) {
            for (int c = 0; c < 4; c++) {
                uint8_t* col = &s[c * 4];
                uint8_t a0 = col[0], a1 = col[1], a2 = col[2], a3 = col[3];
                col[0] = gmul(a0, 0x0e) ^ gmul(a1, 0x0b) ^ gmul(a2, 0x0d) ^ gmul(a3, 0x09);
                col[1] = gmul(a0, 0x09) ^ gmul(a1, 0x0e) ^ gmul(a2, 0x0b) ^ gmul(a3, 0x0d);
                col[2] = gmul(a0, 0x0d) ^ gmul(a1, 0x09) ^ gmul(a2, 0x0e) ^ gmul(a3, 0x0b);
                col[3] = gmul(a0, 0x0b) ^ gmul(a1, 0x0d) ^ gmul(a2, 0x09) ^ gmul(a3, 0x0e);
            }
        }
    }
    memcpy(out, s, 16);
}

/* ---- NIST SP 800-38D GCM (GHASH + GCTR) ---- */
static void gf128_mul(const uint8_t X[16], const uint8_t Y[16], uint8_t Z[16]) {
    uint8_t V[16];
    memset(Z, 0, 16);
    memcpy(V, Y, 16);
    for (int i = 0; i < 128; i++) {
        if ((X[i >> 3] >> (7 - (i & 7))) & 1) {
            for (int j = 0; j < 16; j++) Z[j] ^= V[j];
        }
        uint8_t lsb = V[15] & 1;
        for (int j = 15; j > 0; j--) V[j] = (uint8_t)((V[j] >> 1) | (V[j - 1] << 7));
        V[0] >>= 1;
        if (lsb) V[0] ^= 0xe1;
    }
}

static void ghash_update(const uint8_t H[16], uint8_t Y[16], const uint8_t* data, size_t len) {
    uint8_t blk[16];
    while (len > 0) {
        size_t take = len < 16 ? len : 16;
        memset(blk, 0, 16);
        memcpy(blk, data, take);
        for (int i = 0; i < 16; i++) Y[i] ^= blk[i];
        uint8_t tmp[16];
        gf128_mul(Y, H, tmp);
        memcpy(Y, tmp, 16);
        data += take;
        len -= take;
    }
}

static inline void inc32(uint8_t ctr[16]) {
    uint32_t v = ((uint32_t)ctr[12] << 24) | ((uint32_t)ctr[13] << 16) |
                 ((uint32_t)ctr[14] << 8) | (uint32_t)ctr[15];
    v++;
    ctr[12] = (uint8_t)(v >> 24);
    ctr[13] = (uint8_t)(v >> 16);
    ctr[14] = (uint8_t)(v >> 8);
    ctr[15] = (uint8_t)(v);
}

static void gcm_compute_j0(const AesState* st, const uint8_t H[16],
                           const uint8_t* iv, size_t ivLen, uint8_t J0[16]) {
    if (ivLen == 12) {
        memcpy(J0, iv, 12);
        J0[12] = 0; J0[13] = 0; J0[14] = 0; J0[15] = 1;
    } else {
        memset(J0, 0, 16);
        ghash_update(H, J0, iv, ivLen);
        uint8_t lenBlk[16];
        memset(lenBlk, 0, 16);
        uint64_t bits = (uint64_t)ivLen * 8ULL;
        for (int i = 0; i < 8; i++) lenBlk[15 - i] = (uint8_t)(bits >> (i * 8));
        ghash_update(H, J0, lenBlk, 16);
    }
    (void)st;
}

static void gcm_gctr(const AesState* st, const uint8_t icb[16],
                     const uint8_t* in, size_t len, uint8_t* out) {
    uint8_t cb[16], ks[16];
    memcpy(cb, icb, 16);
    size_t off = 0;
    while (off < len) {
        aes_encrypt_block(st, cb, ks);
        inc32(cb);
        size_t take = (len - off) < 16 ? (len - off) : 16;
        for (size_t i = 0; i < take; i++) out[off + i] = in[off + i] ^ ks[i];
        off += take;
    }
}

static void gcm_compute_tag(const AesState* st, const uint8_t H[16], const uint8_t J0[16],
                            const uint8_t* ct, size_t ctLen, uint8_t tagOut[16]) {
    uint8_t S[16];
    memset(S, 0, 16);
    ghash_update(H, S, ct, ctLen);
    uint8_t lenBlk[16];
    memset(lenBlk, 0, 16);
    uint64_t ctBits = (uint64_t)ctLen * 8ULL;
    for (int i = 0; i < 8; i++) lenBlk[15 - i] = (uint8_t)(ctBits >> (i * 8));
    ghash_update(H, S, lenBlk, 16);
    uint8_t ej0[16];
    aes_encrypt_block(st, J0, ej0);
    for (int i = 0; i < 16; i++) tagOut[i] = S[i] ^ ej0[i];
}

/* ---- Replay window (identical to upstream PlatformCrypto.c) ---- */
static bool isReplayedMessage(PPLT_CRYPTO_CONTEXT ctx, int algorithm, int flags,
                              unsigned char replayWindowIndex, unsigned int sequenceNumber) {
    if (algorithm != ALGORITHM_AES_GCM || (flags & CIPHER_FLAG_NO_REPLAY_CHECK)) {
        return false;
    }
    if (replayWindowIndex >= ctx->replayWindowCount) {
        return true;
    }
    PREPLAY_WINDOW window = &ctx->replayWindows[replayWindowIndex];
    if (!window->decryptedAuthedMessage) {
        return false;
    }
    uint32_t diff = sequenceNumber - window->lastDecryptedAuthedSeqNum;
    if (diff > 0 && diff < 0x80000000U) {
        return false;
    }
    if (diff == 0) {
        return true;
    }
    uint32_t offset = window->lastDecryptedAuthedSeqNum - sequenceNumber;
    if (offset >= REPLAY_WINDOW_SIZE) {
        return true;
    }
    int wordIndex = (int)(offset / 64);
    int bitIndex = (int)(offset % 64);
    return (window->replayWindow[wordIndex] & ((uint64_t)1 << bitIndex)) != 0;
}

static void shiftReplayWindow(PREPLAY_WINDOW window, uint32_t shift) {
    if (shift >= REPLAY_WINDOW_SIZE) {
        memset(window->replayWindow, 0, sizeof(window->replayWindow));
        window->replayWindow[0] = 1;
        return;
    }
    int wordShift = (int)(shift / 64);
    int bitShift = (int)(shift % 64);
    for (int i = REPLAY_WINDOW_WORDS - 1; i >= 0; i--) {
        uint64_t val = 0;
        if (i >= wordShift) {
            val = window->replayWindow[i - wordShift] << bitShift;
            if (bitShift > 0 && i > wordShift) {
                val |= window->replayWindow[i - wordShift - 1] >> (64 - bitShift);
            }
        }
        window->replayWindow[i] = val;
    }
    window->replayWindow[0] |= 1;
}

static void recordSuccessfulDecryption(PPLT_CRYPTO_CONTEXT ctx, int flags,
                                       unsigned char replayWindowIndex,
                                       unsigned int sequenceNumber) {
    if (flags & CIPHER_FLAG_NO_REPLAY_CHECK) return;
    if (replayWindowIndex >= ctx->replayWindowCount) return;

    PREPLAY_WINDOW window = &ctx->replayWindows[replayWindowIndex];
    if (!window->decryptedAuthedMessage) {
        window->decryptedAuthedMessage = true;
        window->lastDecryptedAuthedSeqNum = sequenceNumber;
        memset(window->replayWindow, 0, sizeof(window->replayWindow));
        window->replayWindow[0] = 1;
        return;
    }
    uint32_t diff = sequenceNumber - window->lastDecryptedAuthedSeqNum;
    if (diff > 0 && diff < 0x80000000U) {
        shiftReplayWindow(window, diff);
        window->lastDecryptedAuthedSeqNum = sequenceNumber;
    } else if (diff >= 0x80000000U) {
        uint32_t offset = window->lastDecryptedAuthedSeqNum - sequenceNumber;
        if (offset < REPLAY_WINDOW_SIZE) {
            window->replayWindow[offset / 64] |= ((uint64_t)1 << (offset % 64));
        }
    }
}

/* ---- moonlight-common-c PlatformCrypto API ---- */
PPLT_CRYPTO_CONTEXT PltCreateCryptoContext(unsigned char replayWindowCount) {
    size_t sz = sizeof(PLT_CRYPTO_CONTEXT) + (size_t)replayWindowCount * sizeof(REPLAY_WINDOW);
    PPLT_CRYPTO_CONTEXT ctx = (PPLT_CRYPTO_CONTEXT)calloc(1, sz);
    if (!ctx) return NULL;
    ctx->ctx = (EVP_CIPHER_CTX*)calloc(1, sizeof(AesState));
    if (!ctx->ctx) {
        free(ctx);
        return NULL;
    }
    ctx->replayWindowCount = replayWindowCount;
    return ctx;
}

void PltDestroyCryptoContext(PPLT_CRYPTO_CONTEXT ctx) {
    if (!ctx) return;
    if (ctx->ctx) {
        PltSecureZero(ctx->ctx, sizeof(AesState));
        free(ctx->ctx);
    }
    free(ctx);
}

bool PltEncryptMessage(PPLT_CRYPTO_CONTEXT ctx, int algorithm, int flags,
                       unsigned char* key, int keyLength,
                       unsigned char* iv, int ivLength,
                       unsigned char* tag, int tagLength,
                       unsigned char* inputData, int inputDataLength,
                       unsigned char* outputData, int* outputDataLength) {
    if (!ctx || !ctx->ctx || inputDataLength < 0) return false;
    AesState* st = (AesState*)ctx->ctx;
    if (!st->has_key) {
        if (!aes_set_key(st, key, keyLength)) return false;
    }

    if (algorithm == ALGORITHM_AES_GCM) {
        if (!tag || tagLength <= 0 || tagLength > 16 || !iv || ivLength <= 0) return false;
        uint8_t zero[16] = {0}, H[16], J0[16], ctr[16], fullTag[16];
        aes_encrypt_block(st, zero, H);
        gcm_compute_j0(st, H, iv, (size_t)ivLength, J0);
        memcpy(ctr, J0, 16);
        inc32(ctr);
        gcm_gctr(st, ctr, inputData, (size_t)inputDataLength, outputData);
        gcm_compute_tag(st, H, J0, outputData, (size_t)inputDataLength, fullTag);
        memcpy(tag, fullTag, (size_t)tagLength);
        *outputDataLength = inputDataLength;
        ctx->initialized = true;
        return true;
    }

    if (algorithm == ALGORITHM_AES_CBC) {
        if (!ctx->initialized || (flags & CIPHER_FLAG_RESET_IV)) {
            if (!iv || ivLength < 16) return false;
            memcpy(st->cbc_iv, iv, 16);
            ctx->initialized = true;
        }
        int totalLen = inputDataLength;
        if ((flags & CIPHER_FLAG_PAD_TO_BLOCK_SIZE) || (flags & CIPHER_FLAG_FINISH)) {
            int padded = ROUND_TO_PKCS7_PADDED_LEN(inputDataLength);
            uint8_t padByte = (uint8_t)(16 - (inputDataLength % 16));
            if (flags & CIPHER_FLAG_PAD_TO_BLOCK_SIZE) {
                memset(&inputData[inputDataLength], padByte, (size_t)(padded - inputDataLength));
                totalLen = padded;
            } else {
                /* CIPHER_FLAG_FINISH: pad without mutating inputData */
                int fullBlocks = (inputDataLength / 16) * 16;
                for (int off = 0; off < fullBlocks; off += 16) {
                    uint8_t x[16];
                    for (int j = 0; j < 16; j++) x[j] = inputData[off + j] ^ st->cbc_iv[j];
                    aes_encrypt_block(st, x, &outputData[off]);
                    memcpy(st->cbc_iv, &outputData[off], 16);
                }
                uint8_t last[16];
                int rem = inputDataLength - fullBlocks;
                if (rem > 0) memcpy(last, &inputData[fullBlocks], (size_t)rem);
                memset(&last[rem], padByte, (size_t)(16 - rem));
                for (int j = 0; j < 16; j++) last[j] ^= st->cbc_iv[j];
                aes_encrypt_block(st, last, &outputData[fullBlocks]);
                memcpy(st->cbc_iv, &outputData[fullBlocks], 16);
                *outputDataLength = padded;
                return true;
            }
        }
        if ((totalLen % 16) != 0) return false;
        for (int off = 0; off < totalLen; off += 16) {
            uint8_t x[16];
            for (int j = 0; j < 16; j++) x[j] = inputData[off + j] ^ st->cbc_iv[j];
            aes_encrypt_block(st, x, &outputData[off]);
            memcpy(st->cbc_iv, &outputData[off], 16);
        }
        *outputDataLength = totalLen;
        return true;
    }

    return false;
}

bool PltDecryptMessage(PPLT_CRYPTO_CONTEXT ctx, int algorithm, int flags,
                       unsigned char replayWindowIndex,
                       unsigned int sequenceNumber,
                       unsigned char* key, int keyLength,
                       unsigned char* iv, int ivLength,
                       unsigned char* tag, int tagLength,
                       unsigned char* inputData, int inputDataLength,
                       unsigned char* outputData, int* outputDataLength) {
    if (!ctx || !ctx->ctx || inputDataLength < 0) return false;
    if (isReplayedMessage(ctx, algorithm, flags, replayWindowIndex, sequenceNumber)) {
        return false;
    }

    AesState* st = (AesState*)ctx->ctx;
    if (!st->has_key) {
        if (!aes_set_key(st, key, keyLength)) return false;
    }

    if (algorithm == ALGORITHM_AES_GCM) {
        if (!tag || tagLength <= 0 || tagLength > 16 || !iv || ivLength <= 0) return false;
        uint8_t zero[16] = {0}, H[16], J0[16], ctr[16], expectedTag[16];
        aes_encrypt_block(st, zero, H);
        gcm_compute_j0(st, H, iv, (size_t)ivLength, J0);
        gcm_compute_tag(st, H, J0, inputData, (size_t)inputDataLength, expectedTag);

        /* Constant-time tag compare */
        uint8_t diff = 0;
        for (int i = 0; i < tagLength; i++) diff |= (uint8_t)(expectedTag[i] ^ tag[i]);
        if (diff != 0) return false;

        memcpy(ctr, J0, 16);
        inc32(ctr);
        gcm_gctr(st, ctr, inputData, (size_t)inputDataLength, outputData);
        *outputDataLength = inputDataLength;
        ctx->initialized = true;
        recordSuccessfulDecryption(ctx, flags, replayWindowIndex, sequenceNumber);
        return true;
    }

    if (algorithm == ALGORITHM_AES_CBC) {
        if ((inputDataLength % 16) != 0) return false;
        if (!ctx->initialized || (flags & CIPHER_FLAG_RESET_IV)) {
            if (!iv || ivLength < 16) return false;
            memcpy(st->cbc_iv, iv, 16);
            ctx->initialized = true;
        }
        for (int off = 0; off < inputDataLength; off += 16) {
            uint8_t ctCopy[16], pt[16];
            memcpy(ctCopy, &inputData[off], 16);
            aes_decrypt_block(st, ctCopy, pt);
            for (int j = 0; j < 16; j++) outputData[off + j] = pt[j] ^ st->cbc_iv[j];
            memcpy(st->cbc_iv, ctCopy, 16);
        }
        if ((flags & CIPHER_FLAG_FINISH) && inputDataLength > 0) {
            uint8_t pad = outputData[inputDataLength - 1];
            if (pad == 0 || pad > 16 || pad > inputDataLength) return false;
            for (int i = 0; i < pad; i++) {
                if (outputData[inputDataLength - 1 - i] != pad) return false;
            }
            *outputDataLength = inputDataLength - pad;
        } else {
            *outputDataLength = inputDataLength;
        }
        return true;
    }

    return false;
}

bool PltGenerateRandomData(unsigned char* data, int length) {
    if (!data || length <= 0) return false;
    int fd = open("/dev/urandom", O_RDONLY);
    if (fd < 0) return false;
    int got = 0;
    while (got < length) {
        ssize_t n = read(fd, data + got, (size_t)(length - got));
        if (n <= 0) {
            close(fd);
            return false;
        }
        got += (int)n;
    }
    close(fd);
    return true;
}

void PltSecureZero(void* ptr, size_t len) {
    volatile unsigned char* p = (volatile unsigned char*)ptr;
    while (len--) *p++ = 0;
}
