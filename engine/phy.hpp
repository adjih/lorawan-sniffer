// LoRa PHY primitives: FFT, chirps, soft-decision decoding chain.
#pragma once
#include <algorithm>
#include <array>
#include <cmath>
#include <complex>
#include <cstdint>
#include <vector>

using cf = std::complex<float>;

// Power-of-two Stockham FFT on split re/im arrays (auto-vectorises well).
struct Fft {
  int n;
  std::vector<float> wr, wi, tr, ti;
  explicit Fft(int n_) : n(n_), wr(n_), wi(n_), tr(n_), ti(n_) {
    for (int i = 0; i < n; i++) {
      wr[i] = (float)std::cos(-2 * M_PI * i / n);
      wi[i] = (float)std::sin(-2 * M_PI * i / n);
    }
  }
  void run(float* re, float* im) {
    float *xr = re, *xi = im, *yr = tr.data(), *yi = ti.data();
    int s = 1;
    for (int m = n; m > 1; m >>= 1, s <<= 1) {
      int h = m >> 1;
      for (int p = 0; p < h; p++) {
        const float cr = wr[p * s], ci = wi[p * s];
        const float *ar = xr + s * p, *ai = xi + s * p, *br = xr + s * (p + h), *bi = xi + s * (p + h);
        float *ur = yr + s * 2 * p, *ui = yi + s * 2 * p, *vr = ur + s, *vi = ui + s;
#pragma GCC ivdep
        for (int q = 0; q < s; q++) {
          float dr = ar[q] - br[q], di = ai[q] - bi[q];
          ur[q] = ar[q] + br[q];
          ui[q] = ai[q] + bi[q];
          vr[q] = dr * cr - di * ci;
          vi[q] = dr * ci + di * cr;
        }
      }
      std::swap(xr, yr);
      std::swap(xi, yi);
    }
    if (xr != re) {
      std::copy(xr, xr + n, re);
      std::copy(xi, xi + n, im);
    }
  }
};

// Base up-chirp, one sample per chip.
inline std::vector<cf> upchirp(int N) {
  std::vector<cf> c(N);
  for (int n = 0; n < N; n++) {
    double t = n, ph = 2 * M_PI * (t * t / (2.0 * N) - t / 2.0);
    c[n] = cf((float)std::cos(ph), (float)std::sin(ph));
  }
  return c;
}

// ---- Coding chain --------------------------------------------------------

// Codeword for a nibble, first-transmitted bit in the MSB, 4+cr bits long.
inline int hamming_encode(int nib, int cr) {
  int d0 = nib >> 3 & 1, d1 = nib >> 2 & 1, d2 = nib >> 1 & 1, d3 = nib & 1;
  if (cr == 1) return d3 << 4 | d2 << 3 | d1 << 2 | d0 << 1 | (d0 ^ d1 ^ d2 ^ d3);
  int p0 = d3 ^ d2 ^ d1, p1 = d2 ^ d1 ^ d0, p2 = d3 ^ d2 ^ d0, p3 = d3 ^ d1 ^ d0;
  return (d3 << 7 | d2 << 6 | d1 << 5 | d0 << 4 | p0 << 3 | p1 << 2 | p2 << 1 | p3) >> (4 - cr);
}

// One demodulated symbol: |FFT| for each of the N bins -> per-bit soft values.
// `reduced` is the header / low-data-rate mode, where only every 4th bin is used.
inline void symbol_llr(const float* mag, int sf, bool reduced, float* llr) {
  const int N = 1 << sf, nb = reduced ? sf - 2 : sf, M = 1 << nb;
  float m0[12], m1[12];
  std::fill(m0, m0 + nb, 0.f);
  std::fill(m1, m1 + nb, 0.f);
  for (int m = 0; m < M; m++) {
    float v;
    if (reduced) {
      int k = 4 * m + 1;  // tolerate +-1 bin of drift, that is what the mode is for
      v = std::max({mag[(k - 1) & (N - 1)], mag[k & (N - 1)], mag[(k + 1) & (N - 1)]});
    } else {
      v = mag[(m + 1) & (N - 1)];
    }
    int g = m ^ (m >> 1);
    for (int b = 0; b < nb; b++) {
      if (g >> (nb - 1 - b) & 1) m1[b] = std::max(m1[b], v);
      else m0[b] = std::max(m0[b], v);
    }
  }
  for (int b = 0; b < nb; b++) llr[b] = m1[b] - m0[b];
}

// Deinterleave a block of (4+cr) symbols and ML-decode it into `nb` nibbles.
inline void decode_block(const std::vector<std::array<float, 12>>& llr, int nb, int cr, std::vector<uint8_t>& out) {
  const int L = 4 + cr;
  for (int row = 0; row < nb; row++) {
    float soft[8];
    for (int i = 0; i < L; i++) soft[i] = llr[i][(((i - row - 1) % nb) + nb) % nb];
    float best = -1e30f;
    int bn = 0;
    for (int nib = 0; nib < 16; nib++) {
      int cw = hamming_encode(nib, cr);
      float s = 0;
      for (int i = 0; i < L; i++) s += (cw >> (L - 1 - i) & 1) ? soft[i] : -soft[i];
      if (s > best) best = s, bn = nib;
    }
    out.push_back((uint8_t)bn);
  }
}

struct Header {
  int len = 0, cr = 0;
  bool crc = false, ok = false;
};

inline Header parse_header(const std::vector<uint8_t>& n) {
  Header h;
  auto b = [&](int i, int k) { return n[i] >> k & 1; };
  h.len = n[0] << 4 | n[1];
  h.cr = n[2] >> 1;
  h.crc = n[2] & 1;
  int c4 = b(0, 3) ^ b(0, 2) ^ b(0, 1) ^ b(0, 0);
  int c3 = b(0, 3) ^ b(1, 3) ^ b(1, 2) ^ b(1, 1) ^ b(2, 0);
  int c2 = b(0, 2) ^ b(1, 3) ^ b(1, 0) ^ b(2, 3) ^ b(2, 1);
  int c1 = b(0, 1) ^ b(1, 2) ^ b(1, 0) ^ b(2, 2) ^ b(2, 1) ^ b(2, 0);
  int c0 = b(0, 0) ^ b(1, 1) ^ b(2, 3) ^ b(2, 2) ^ b(2, 1) ^ b(2, 0);
  int chk = (n[3] & 1) << 4 | n[4];
  h.ok = chk == (c4 << 4 | c3 << 3 | c2 << 2 | c1 << 1 | c0) && n[3] < 2 && h.cr >= 1 && h.cr <= 4 && h.len > 0;
  return h;
}

inline int payload_symbols(int len, int sf, int cr, bool crc, bool ldro) {
  int num = 8 * len - 4 * sf + 28 + (crc ? 16 : 0), den = 4 * (sf - (ldro ? 2 : 0));
  return num > 0 ? (num + den - 1) / den * (cr + 4) : 0;
}

inline uint16_t lora_crc(const std::vector<uint8_t>& p) {
  uint16_t c = 0;
  int n = (int)p.size();
  for (int i = 0; i < n - 2; i++) {
    c ^= (uint16_t)(p[i] << 8);
    for (int k = 0; k < 8; k++) c = (c & 0x8000) ? (uint16_t)(c << 1 ^ 0x1021) : (uint16_t)(c << 1);
  }
  if (n >= 1) c ^= p[n - 1];
  if (n >= 2) c ^= (uint16_t)(p[n - 2] << 8);
  return c;
}

// Nibbles (low first) -> dewhitened payload. Returns CRC validity.
inline bool assemble(const std::vector<uint8_t>& nib, const Header& h, std::vector<uint8_t>& out) {
  out.clear();
  uint8_t w = 0xFF;
  for (int i = 0; i < h.len; i++) {
    out.push_back((uint8_t)((nib[2 * i] | nib[2 * i + 1] << 4) ^ w));
    w = (uint8_t)(w << 1 | ((w >> 7 ^ w >> 5 ^ w >> 4 ^ w >> 3) & 1));
  }
  if (!h.crc) return false;
  const uint8_t* c = &nib[2 * h.len];
  return lora_crc(out) == (c[0] | c[1] << 4 | c[2] << 8 | c[3] << 12);
}
