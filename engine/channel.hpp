// One radio channel: down-conversion, preamble search over all SFs and both
// IQ polarities, synchronisation and packet decoding.
#pragma once
#include <functional>
#include <map>
#include <memory>

#include "phy.hpp"

constexpr int OS = 2;              // channel samples per chip
constexpr int SF_MIN = 7, SF_MAX = 12;

struct Packet {
  double freq = 0;                 // nominal channel centre, Hz
  int sf = 0, cr = 0, sync = 0;
  bool inverted = false;           // true = downlink polarity
  bool header_ok = false, has_crc = false, crc_ok = false;
  double start = 0;                // preamble start, in channel samples
  double airtime = 0;              // seconds
  float snr = 0, rssi = 0, cfo = 0;
  std::vector<uint8_t> payload;
  // Channel signal around the packet: interleaved int8 I/Q, times iq_scale.
  std::vector<int8_t> iq;
  double iq_start = 0;             // in channel samples
  float iq_scale = 0;
};

class Channel {
 public:
  using Sink = std::function<void(const Packet&)>;
  uint64_t n_candidates = 0, n_synced = 0;
  float noise_dbfs = -120;
  bool save_iq = false;

  Channel(double freq, double center, double fs, double bw, Sink sink)
      : freq_(freq), bw_(bw), fs_(bw * OS), decim_((int)std::lround(fs / (bw * OS))), sink_(std::move(sink)),
        ring_(RING), interp_(PHASES * TAPS) {
    // Channel filter, shifted to the channel frequency.
    const int n = 20 * decim_ + 1;
    const double w0 = 2 * M_PI * (freq - center) / fs, fc = 92e3 / 125e3 * bw / fs;
    tr_.resize(n), ti_.resize(n);
    double sum = 0;
    std::vector<double> h(n);
    for (int i = 0; i < n; i++) {
      double t = i - (n - 1) / 2.0;
      h[i] = (t == 0 ? 2 * fc : std::sin(2 * M_PI * fc * t) / (M_PI * t)) * kaiser(2 * t / (n - 1), 6.0);
      sum += h[i];
    }
    for (int i = 0; i < n; i++) {
      double t = i - (n - 1) / 2.0;
      tr_[i] = (float)(h[i] / sum * std::cos(-w0 * t));
      ti_[i] = (float)(h[i] / sum * std::sin(-w0 * t));
    }
    nco_step_ = std::polar(1.0, -std::remainder(w0 * decim_, 2 * M_PI));
    hr_.assign(n - 1, 0.f), hi_.assign(n - 1, 0.f);
    // Fractional-delay interpolator, band-limited to the LoRa bandwidth.
    for (int p = 0; p < PHASES; p++) {
      double s = 0;
      for (int i = 0; i < TAPS; i++) {
        double t = i - (TAPS / 2 - 1) - (double)p / PHASES, x = 1.04 / OS;
        double v = (std::abs(t) < 1e-9 ? x : std::sin(M_PI * x * t) / (M_PI * t)) * kaiser(2 * t / TAPS, 5.0);
        interp_[p * TAPS + i] = (float)v;
        s += v;
      }
      for (int i = 0; i < TAPS; i++) interp_[p * TAPS + i] /= (float)s;
    }
    for (int sf = SF_MIN; sf <= SF_MAX; sf++) {
      mod_.emplace(sf, std::make_unique<Mod>(sf));
      for (int pol = 0; pol < 2; pol++) srch_.emplace_back(sf, pol);
    }
  }

  // Feed wide-band samples (split re/im).
  void feed(const float* re, const float* im, int n) {
    const int L = (int)tr_.size();
    hr_.insert(hr_.end(), re, re + n);
    hi_.insert(hi_.end(), im, im + n);
    size_t pos = 0;
    double pw = 0;
    int cnt = 0;
    for (; pos + L <= hr_.size(); pos += decim_) {
      const float *a = &hr_[pos], *b = &hi_[pos], *c = tr_.data(), *d = ti_.data();
      float sr = 0, si = 0;
      for (int i = 0; i < L; i++) sr += a[i] * c[i] - b[i] * d[i], si += a[i] * d[i] + b[i] * c[i];
      cf y = cf(sr, si) * cf(nco_);
      nco_ *= nco_step_;
      ring_[wr_++ & (RING - 1)] = y;
      pw += std::norm(y), cnt++;
    }
    nco_ /= std::abs(nco_);
    hr_.erase(hr_.begin(), hr_.begin() + pos);
    hi_.erase(hi_.begin(), hi_.begin() + pos);
    if (cnt && pw > 1e-12 * cnt) {  // noise floor: follows minima quickly, rises slowly
      float db = (float)(10 * std::log10(pw / cnt + 1e-15));
      noise_dbfs = noise_dbfs < -119 || db < noise_dbfs ? db : noise_dbfs + 0.002f * (db - noise_dbfs);
    }
    for (auto& s : srch_) search(s);
    run_candidates();
  }

 private:
  static constexpr uint64_t RING = 1u << 22;      // ~16 s of channel history
  static constexpr int TAPS = 24, PHASES = 64;
  static constexpr int WIN = 5;                   // preamble windows integrated
  static constexpr float CAP = 9.f, THRESH = 28.f;

  struct Mod {
    int N;
    std::vector<cf> up;
    Fft fft, fft4;
    std::vector<float> re, im, re4, im4;
    explicit Mod(int sf) : N(1 << sf), up(upchirp(N)), fft(N), fft4(4 * N), re(N), im(N), re4(4 * N), im4(4 * N) {}
  };

  struct Search {
    int sf, pol, N;
    uint64_t pos = 0, win = 0;
    Fft fft;
    std::vector<float> re, im, sum;
    std::vector<std::vector<float>> hist;
    struct Mute { float bin; uint64_t until; };
    std::vector<Mute> mute;
    Search(int sf_, int pol_) : sf(sf_), pol(pol_), N(1 << sf_), fft(2 * N), re(2 * N), im(2 * N), sum(2 * N),
                                hist(WIN, std::vector<float>(2 * N, 0.f)) {}
  };

  struct Cand {
    int sf, pol, stage = 0;
    uint64_t need = 0;
    double t = 0;              // stage 0: window start; later: first payload symbol
    double cfo = 0, t_sfd = 0; // Hz (in the possibly conjugated domain), samples
    Packet pkt;
    Header hdr;
    std::vector<uint8_t> nib;
  };

  static double kaiser(double x, double beta) {
    auto i0 = [](double v) { double s = 1, t = 1; for (int k = 1; k < 30; k++) t *= v / (2 * k) * v / (2 * k), s += t; return s; };
    return std::abs(x) >= 1 ? (std::abs(x) > 1.0001 ? 0 : 1 / i0(beta)) : i0(beta * std::sqrt(1 - x * x)) / i0(beta);
  }

  // ---- Preamble search ----------------------------------------------------
  // Identical consecutive up-chirps de-chirp to the same FFT bin whatever the
  // window alignment, so power is integrated per bin over WIN windows. Each
  // window is normalised to its own noise level and capped, so that a burst
  // lasting one or two windows cannot trigger on its own.
  void search(Search& s) {
    const int N = s.N, F = 2 * N;
    const auto& up = mod_[s.sf]->up;
    while (s.pos + (uint64_t)N * OS <= wr_) {
      const float sg = s.pol ? -1.f : 1.f;
      for (int i = 0; i < N; i++) {
        cf x = ring_[(s.pos + (uint64_t)i * OS) & (RING - 1)];
        float xr = x.real(), xi = sg * x.imag(), cr = up[i].real(), ci = -up[i].imag();
        s.re[i] = xr * cr - xi * ci;
        s.im[i] = xr * ci + xi * cr;
      }
      std::fill(s.re.begin() + N, s.re.end(), 0.f);
      std::fill(s.im.begin() + N, s.im.end(), 0.f);
      s.fft.run(s.re.data(), s.im.data());
      auto& P = s.hist[s.win % WIN];
      float tot = 0;
      for (int k = 0; k < F; k++) P[k] = s.re[k] * s.re[k] + s.im[k] * s.im[k], tot += P[k];
      float m = tot / F;
      for (int it = 0; it < 3; it++) {  // trimmed mean, corrected for the trim
        float lim = 3 * m, a = 0, c = 0;
        for (int k = 0; k < F; k++) { float in = P[k] < lim ? 1.f : 0.f; a += in * P[k]; c += in; }
        m = a / std::max(c, 1.f) / 0.843f;
      }
      const float inv = 1 / (m + 1e-20f);
      for (int k = 0; k < F; k++) P[k] = std::min(P[k] * inv, CAP);
      std::fill(s.sum.begin(), s.sum.end(), 0.f);
      for (auto& h : s.hist)
        for (int k = 0; k < F; k++) s.sum[k] += h[k];
      s.win++;
      s.pos += (uint64_t)N * OS;
      if (s.win >= WIN) pick(s);
    }
  }

  void pick(Search& s) {
    const int F = 2 * s.N;
    std::erase_if(s.mute, [&](auto& m) { return m.until < s.win; });
    for (int found = 0; found < 4; found++) {
      int k = -1;
      float best = THRESH;
      for (int i = 0; i < F; i++)
        if (s.sum[i] > best) best = s.sum[i], k = i;
      if (k < 0) return;
      int hits = 0;
      for (auto& h : s.hist) hits += h[k] > 2.f;
      // Centre of the (possibly capped) peak.
      float a = 0, b = 0;
      for (int d = -2; d <= 2; d++) {
        float v = std::max(0.f, s.sum[(k + d) & (F - 1)] - 0.5f * best);
        a += v * d, b += v;
      }
      float bin = (k + a / b) / 2;
      for (int d = -4; d <= 4; d++) s.sum[(k + d) & (F - 1)] = 0;
      if (hits < WIN - 1) continue;
      bool muted = false;
      for (auto& m : s.mute) muted |= std::abs(std::remainder(m.bin - bin, (float)s.N)) < 2;
      if (muted) continue;
      s.mute.push_back({bin, s.win + 5});
      if (cands_.size() >= 256) continue;
      n_candidates++;
      Cand c;
      c.sf = s.sf, c.pol = s.pol;
      c.t = (double)(s.pos - (uint64_t)s.N * OS) - bin * OS;  // aligned to the last window
      c.need = s.pos + (uint64_t)(SPAN + 2) * s.N * OS + TAPS;
      cands_.push_back(std::move(c));
    }
  }

  // ---- Decoding -----------------------------------------------------------
  static constexpr int BACK = 6, SPAN = 13;  // symbols examined around a trigger

  void run_candidates() {
    for (size_t i = 0; i < cands_.size();) {
      Cand& c = cands_[i];
      bool keep = true;
      while (keep && c.need <= wr_) keep = step(c);
      if (keep) i++;
      else cands_.erase(cands_.begin() + i);
    }
  }

  bool step(Cand& c) {
    if (c.stage == 0) return sync(c);
    if (c.stage == 1) return header(c);
    if (c.stage == 3) { deliver(c, c.t + UNKNOWN_LEN * (double)(OS << c.sf)); return false; }
    payload(c);
    return false;
  }

  // One symbol at one sample per chip, with frequency and clock correction.
  // `t` is in channel samples, `cfo` in Hz in the polarity-corrected domain.
  void symbol(double t, double cfo, int pol, int N, cf* out) {
    const double ppm = (pol ? -cfo : cfo) / freq_, step = OS * (1 - ppm);
    const int64_t base = (int64_t)std::floor(t) - TAPS / 2;
    const int len = (int)(N * step) + TAPS + 4;
    seg_.resize(len);
    cd rot = std::polar(1.0, std::remainder(-2 * M_PI * cfo / fs_ * (double)base, 2 * M_PI));
    const cd inc = std::polar(1.0, -2 * M_PI * cfo / fs_);
    for (int i = 0; i < len; i++) {
      int64_t q = base + i;
      cf x = q < 0 || (uint64_t)q >= wr_ ? cf(0, 0) : ring_[(uint64_t)q & (RING - 1)];
      seg_[i] = (pol ? std::conj(x) : x) * cf(rot);
      rot *= inc;
    }
    for (int n = 0; n < N; n++) {
      double u = t + n * step - (double)base;
      int ip = (int)u, ph = (int)((u - ip) * PHASES + 0.5);
      if (ph == PHASES) ph = 0, ip++;
      const cf* x = &seg_[ip - (TAPS / 2 - 1)];
      const float* h = &interp_[ph * TAPS];
      float sr = 0, si = 0;
      for (int i = 0; i < TAPS; i++) sr += x[i].real() * h[i], si += x[i].imag() * h[i];
      out[n] = cf(sr, si);
    }
  }

  // De-chirp (down=false: against up-chirps) and FFT, zero-padded 4x if fine.
  void spectrum(Mod& m, const cf* x, bool down, bool fine) {
    auto& re = fine ? m.re4 : m.re;
    auto& im = fine ? m.im4 : m.im;
    for (int i = 0; i < m.N; i++) {
      cf v = x[i] * (down ? m.up[i] : std::conj(m.up[i]));
      re[i] = v.real(), im[i] = v.imag();
    }
    if (fine) {
      std::fill(re.begin() + m.N, re.end(), 0.f);
      std::fill(im.begin() + m.N, im.end(), 0.f);
    }
    (fine ? m.fft4 : m.fft).run(re.data(), im.data());
  }

  // Interpolated peak of a 4x zero-padded power spectrum, signed, in bins.
  static float peak4(const std::vector<float>& p, int N, float range) {
    const int F = 4 * N, R = std::min((int)(range * 4), F / 2 - 1);
    int k = 0;
    float best = -1;
    for (int d = -R; d <= R; d++)
      if (p[d & (F - 1)] > best) best = p[d & (F - 1)], k = d;
    float a = std::sqrt(p[(k - 1) & (F - 1)]), b = std::sqrt(best), c = std::sqrt(p[(k + 1) & (F - 1)]);
    float den = a - 2 * b + c;
    return (k + (std::abs(den) > 1e-12f ? 0.5f * (a - c) / den : 0.f)) / 4;
  }

  bool sync(Cand& c) {
    Mod& m = *mod_[c.sf];
    const int N = m.N, W = BACK + SPAN;
    const double T = N * OS;
    std::vector<cf> x(N);
    // With the up-chirps moved to bin 0 the window error equals minus the CFO.
    // Find the start-of-frame delimiter: preamble, 2 sync symbols, 2 down-chirps.
    std::vector<std::vector<float>> dn(W);
    std::vector<float> zero(W), any(W), nup(W), ndn(W);
    for (int w = 0; w < W; w++) {
      symbol(c.t + (w - BACK) * T, 0, c.pol, N, x.data());
      spectrum(m, x.data(), false, false);
      float tot = 0, mx = 0;
      for (int k = 0; k < N; k++) { float p = m.re[k] * m.re[k] + m.im[k] * m.im[k]; tot += p; mx = std::max(mx, p); }
      auto pw = [&](int k) { k &= N - 1; return m.re[k] * m.re[k] + m.im[k] * m.im[k]; };
      nup[w] = tot / N + 1e-20f;
      zero[w] = std::max({pw(0), pw(1), pw(-1)}) / nup[w];
      any[w] = mx / nup[w];
      spectrum(m, x.data(), true, false);
      dn[w].resize(N);
      tot = 0;
      for (int k = 0; k < N; k++) dn[w][k] = m.re[k] * m.re[k] + m.im[k] * m.im[k], tot += dn[w][k];
      ndn[w] = tot / N + 1e-20f;
    }
    int jb = -1;
    float best = 0;
    for (int j = 4; j + 1 < W; j++) {
      float d = 0;
      for (int k = 0; k < N; k++) d = std::max(d, dn[j][k] / ndn[j] + dn[j + 1][k] / ndn[j + 1]);
      // Amplitudes, so one strong window cannot outvote the pattern.
      float s = 1.5f * std::sqrt(d) + std::sqrt(zero[j - 3]) + std::sqrt(zero[j - 4]) + 0.5f * (std::sqrt(any[j - 1]) + std::sqrt(any[j - 2])) -
                0.7f * (std::sqrt(zero[j]) + std::sqrt(zero[j + 1]));
      if (s > best) best = s, jb = j;
    }
    if (jb < 0) return false;
    double t = c.t + (jb - BACK) * T, cfo = 0;
    const double hz = bw_ / N;
    std::vector<float> acc(4 * N);
    auto measure = [&](bool down, int from, int to, float range, bool phase, double& ph) {
      std::fill(acc.begin(), acc.end(), 0.f);
      std::vector<float> pr, pi;
      for (int i = from; i < to; i++) {
        symbol(t + i * T * (1 - (c.pol ? -cfo : cfo) / freq_), cfo, c.pol, N, x.data());
        spectrum(m, x.data(), down, true);
        for (int k = 0; k < 4 * N; k++) acc[k] += m.re4[k] * m.re4[k] + m.im4[k] * m.im4[k];
        if (phase) pr.push_back(m.re4[0]), pi.push_back(m.im4[0]);
      }
      if (phase) {
        cd s = 0;
        for (size_t i = 1; i < pr.size(); i++) s += cd(pr[i], pi[i]) * std::conj(cd(pr[i - 1], pi[i - 1]));
        ph = std::arg(s) / (2 * M_PI);
      }
      return (double)peak4(acc, N, range);
    };
    double ph = 0;
    double d0 = measure(true, 0, 2, N / 2.f, false, ph);
    cfo = d0 / 2 * hz, t += d0 / 2 * OS;
    for (int it = 0; it < 3; it++) {
      float r = it == 0 ? 6.f : 2.f;
      double u = measure(false, -7, -2, r, false, ph), d = measure(true, 0, 2, r, false, ph);
      cfo += (u + d) / 2 * hz;
      t -= (u - d) / 2 * OS;
    }
    // Phase advance between preamble symbols gives the CFO far more finely.
    double u = measure(false, -7, -2, 2.f, true, ph);
    if (std::abs(ph) < 0.35) cfo += ph * hz, t -= (u - ph) * OS;
    // Sync word and signal level.
    int nibs[2];
    bool good = true;
    for (int i = 0; i < 2; i++) {
      symbol(t + (i - 2) * T, cfo, c.pol, N, x.data());
      spectrum(m, x.data(), false, false);
      int k = 0;
      float mx = 0;
      for (int q = 0; q < N; q++) { float p = m.re[q] * m.re[q] + m.im[q] * m.im[q]; if (p > mx) mx = p, k = q; }
      nibs[i] = ((k + 4) / 8) & 15;
      good &= std::abs(k - 8 * ((k + 4) / 8)) <= 1 && k < 8 * 16;
    }
    // Quality gate: once corrected, preamble and delimiter symbols must peak at
    // bin 0. Payload data that merely resembles a preamble fails this.
    double sig = 0, noise = 0;
    int hit_up = 0, hit_dn = 0;
    for (int i = -7; i < 2; i++) {
      if (i == -2) i = 0;
      symbol(t + i * T, cfo, c.pol, N, x.data());
      spectrum(m, x.data(), i >= 0, false);
      int pk = 0;
      double mx = 0;
      for (int k = 0; k < N; k++) {
        double p = m.re[k] * m.re[k] + m.im[k] * m.im[k];
        if (p > mx) mx = p, pk = k;
        if (i < 0) (k <= 1 || k == N - 1 ? sig : noise) += p;
      }
      (i < 0 ? hit_up : hit_dn) += pk <= 1 || pk == N - 1;
    }
    good &= hit_up >= 4 && hit_dn >= 1;
    noise /= 5.0 * (N - 3);
    sig = std::max(sig / 5 - 3 * noise, noise * 0.01);
    if (!good) return false;
    n_synced++;
    c.cfo = cfo, c.t_sfd = t;
    c.pkt.freq = freq_, c.pkt.sf = c.sf, c.pkt.inverted = c.pol;
    c.pkt.sync = nibs[0] << 4 | nibs[1];
    c.pkt.cfo = (float)(c.pol ? -cfo : cfo);
    c.pkt.snr = (float)(10 * std::log10(sig / noise / N));
    c.pkt.rssi = (float)(10 * std::log10(sig / N / N));
    c.pkt.start = t - 10 * T;
    for (auto& d : recent_)
      if (d.sf == c.sf && d.pol == c.pol && std::abs(d.t - t) < T) return false;  // already being decoded
    recent_.push_back({c.sf, c.pol, t});
    if (recent_.size() > 64) recent_.erase(recent_.begin());
    c.t = t + 2.25 * T;
    c.stage = 1;
    c.need = (uint64_t)(c.t + 8.1 * T) + TAPS;
    return true;
  }

  void demod_block(Cand& c, int first, int count, bool reduced, int cr) {
    Mod& m = *mod_[c.sf];
    const int N = m.N;
    const double T = N * OS * (1 - c.pkt.cfo / freq_);
    std::vector<cf> x(N);
    std::vector<float> mag(N);
    std::vector<std::array<float, 12>> llr(count);
    for (int i = 0; i < count; i++) {
      symbol(c.t + (first + i) * T, c.cfo, c.pol, N, x.data());
      spectrum(m, x.data(), false, false);
      for (int k = 0; k < N; k++) mag[k] = std::sqrt(m.re[k] * m.re[k] + m.im[k] * m.im[k]);
      symbol_llr(mag.data(), c.sf, reduced, llr[i].data());
    }
    decode_block(llr, reduced ? c.sf - 2 : c.sf, cr, c.nib);
  }

  bool ldro(int sf) const { return (1 << sf) / bw_ > 0.016; }

  bool header(Cand& c) {
    const double T = (1 << c.sf) * OS;
    demod_block(c, 0, 8, true, 4);
    c.hdr = parse_header(c.nib);
    if (!c.hdr.ok) {
      c.pkt.airtime = 20.25 * T / fs_;
      // Reported as detected but undecodable, once a useful stretch of signal is in.
      c.stage = 3;
      c.need = (uint64_t)(c.t + UNKNOWN_LEN * T) + MARGIN;
      return true;
    }
    int n = payload_symbols(c.hdr.len, c.sf, c.hdr.cr, c.hdr.crc, ldro(c.sf));
    c.pkt.header_ok = true, c.pkt.cr = c.hdr.cr, c.pkt.has_crc = c.hdr.crc;
    c.pkt.airtime = (20.25 + n) * T / fs_;
    c.stage = 2;
    c.need = (uint64_t)(c.t + (8 + n + 0.1) * T) + MARGIN;
    return (12.25 + 10 + 8 + n) * T < (double)RING * 0.9;
  }

  void payload(Cand& c) {
    int n = payload_symbols(c.hdr.len, c.sf, c.hdr.cr, c.hdr.crc, ldro(c.sf)), L = 4 + c.hdr.cr;
    c.nib.erase(c.nib.begin(), c.nib.begin() + 5);
    for (int i = 0; i < n; i += L) demod_block(c, 8 + i, L, ldro(c.sf), c.hdr.cr);
    c.nib.resize(std::max<size_t>(c.nib.size(), 2 * c.hdr.len + 4));
    c.pkt.crc_ok = assemble(c.nib, c.hdr, c.pkt.payload);
    deliver(c, c.t + (8 + n) * (double)(OS << c.sf));
  }

  static constexpr int MARGIN = 2000;      // samples of signal kept on either side (8 ms)
  static constexpr int UNKNOWN_LEN = 48;   // symbols kept when the length is unreadable

  void deliver(Cand& c, double end) {
    Packet& p = c.pkt;
    if (save_iq) {
      int64_t a = std::max<int64_t>({0, (int64_t)wr_ - (int64_t)RING, (int64_t)p.start - MARGIN});
      int64_t b = std::min<int64_t>((int64_t)wr_, (int64_t)end + MARGIN);
      float pk = 1e-9f;
      for (int64_t i = a; i < b; i++) {
        cf x = ring_[(uint64_t)i & (RING - 1)];
        pk = std::max({pk, std::abs(x.real()), std::abs(x.imag())});
      }
      const float k = 127 / pk;
      p.iq_start = (double)a, p.iq_scale = pk / 127;
      p.iq.reserve(2 * std::max<int64_t>(0, b - a));
      for (int64_t i = a; i < b; i++) {
        cf x = ring_[(uint64_t)i & (RING - 1)];
        p.iq.push_back((int8_t)std::lround(x.real() * k));
        p.iq.push_back((int8_t)std::lround(x.imag() * k));
      }
    }
    sink_(p);
  }

  using cd = std::complex<double>;
  double freq_, bw_, fs_;
  int decim_;
  Sink sink_;
  std::vector<cf> ring_;
  uint64_t wr_ = 0;
  std::vector<float> interp_, tr_, ti_, hr_, hi_;
  cd nco_{1, 0}, nco_step_;
  std::map<int, std::unique_ptr<Mod>> mod_;
  std::vector<Search> srch_;
  std::vector<Cand> cands_;
  struct Recent { int sf, pol; double t; };
  std::vector<Recent> recent_;
  std::vector<cf> seg_;
};
