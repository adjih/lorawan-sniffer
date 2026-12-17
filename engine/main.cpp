// lora-engine: RTL-SDR (or recorded cu8 file) in, one JSON object per line out.
#include <atomic>
#include <chrono>
#include <condition_variable>
#include <cerrno>
#include <csignal>
#include <cstdio>
#include <cstdlib>
#include <cstring>
#include <deque>
#include <mutex>
#include <string>
#include <thread>

#include <fcntl.h>
#include <unistd.h>

#include "channel.hpp"

// librtlsdr, declared here so the -dev package is not needed.
extern "C" {
typedef struct rtlsdr_dev rtlsdr_dev_t;
uint32_t rtlsdr_get_device_count(void);
int rtlsdr_open(rtlsdr_dev_t**, uint32_t);
int rtlsdr_close(rtlsdr_dev_t*);
int rtlsdr_set_center_freq(rtlsdr_dev_t*, uint32_t);
int rtlsdr_set_freq_correction(rtlsdr_dev_t*, int);
int rtlsdr_set_tuner_gain_mode(rtlsdr_dev_t*, int);
int rtlsdr_set_tuner_gain(rtlsdr_dev_t*, int);
int rtlsdr_get_tuner_gains(rtlsdr_dev_t*, int*);
int rtlsdr_set_sample_rate(rtlsdr_dev_t*, uint32_t);
int rtlsdr_reset_buffer(rtlsdr_dev_t*);
typedef void (*rtlsdr_read_async_cb_t)(unsigned char*, uint32_t, void*);
int rtlsdr_read_async(rtlsdr_dev_t*, rtlsdr_read_async_cb_t, void*, uint32_t, uint32_t);
int rtlsdr_cancel_async(rtlsdr_dev_t*);
}

static constexpr double BW = 125e3;
static double FS = 2e6;
static constexpr int BLOCK = 1 << 16;  // IQ samples per block (~33 ms)
static constexpr int MAX_QUEUE = 120;  // ~4 s of backlog before samples are dropped

struct Block {
  std::vector<float> re, im;
  uint64_t pos = 0;  // index of the first sample
};
using BlockP = std::shared_ptr<const Block>;

struct Worker {
  std::unique_ptr<Channel> ch;
  double freq = 0;
  std::mutex mu;
  std::condition_variable cv, cv_space;
  std::deque<BlockP> q;
  bool done = false;
  std::thread th;
};

static std::vector<std::unique_ptr<Worker>> workers;
static std::mutex out_mu;
static std::atomic<bool> stopping{false};
static std::atomic<uint64_t> samples_in{0}, dropped{0};
static std::atomic<int64_t> last_rx_ms{0};
static std::atomic<float> clip_frac{0};
static std::mutex clock_mu;
static double clock_off = 0;  // epoch time of sample 0
static bool clock_set = false;
static rtlsdr_dev_t* dev = nullptr;

static double now_s() {
  return std::chrono::duration<double>(std::chrono::system_clock::now().time_since_epoch()).count();
}
static int64_t mono_ms() {
  return std::chrono::duration_cast<std::chrono::milliseconds>(std::chrono::steady_clock::now().time_since_epoch()).count();
}

static void emit(const std::string& s) {
  std::lock_guard<std::mutex> l(out_mu);
  fputs(s.c_str(), stdout);
  fputc('\n', stdout);
  if (fflush(stdout) != 0) stopping = true;  // reader went away
}

static std::string iq_dir;

static bool write_all(int fd, const void* d, size_t n) {
  const char* c = (const char*)d;
  while (n) {
    ssize_t r = write(fd, c, n);
    if (r < 0 && errno == EINTR) continue;
    if (r <= 0) return false;
    c += r, n -= (size_t)r;
  }
  return true;
}

// Store a packet's signal; returns the JSON describing it, or "" on failure.
static std::string save_signal(const Packet& p, double start) {
  static std::atomic<unsigned> seq{0};
  char name[96], b[256];
  snprintf(name, sizeof name, "sig_%.0f_%.0f_sf%d_%u.ci8", start * 1e6, p.freq, p.sf, seq++);
  std::string path = iq_dir + "/" + name;
  int fd = open(path.c_str(), O_WRONLY | O_CREAT | O_EXCL | O_CLOEXEC, 0644);
  bool ok = fd >= 0 && write_all(fd, p.iq.data(), p.iq.size());
  if (!ok) fprintf(stderr, "cannot store signal %s: %s\n", path.c_str(), strerror(errno));
  if (fd >= 0) close(fd);
  if (!ok) {
    if (fd >= 0) unlink(path.c_str());
    return "";
  }
  snprintf(b, sizeof b, ",\"signal\":{\"file\":\"%s\",\"start\":%.6f,\"rate\":%.0f,\"samples\":%zu,\"scale\":%.6g}", name, start, BW * OS,
           p.iq.size() / 2, p.iq_scale);
  return b;
}

static void on_packet(const Packet& p) {
  double off;
  {
    std::lock_guard<std::mutex> l(clock_mu);
    off = clock_off;
  }
  char b[512];
  snprintf(b, sizeof b,
           "{\"type\":\"packet\",\"time\":%.6f,\"freq\":%.0f,\"bw\":%.0f,\"sf\":%d,\"cr\":%d,\"sync\":%d,\"inverted\":%s,"
           "\"header_ok\":%s,\"has_crc\":%s,\"crc_ok\":%s,\"snr\":%.1f,\"rssi_dbfs\":%.1f,\"cfo\":%.0f,\"airtime\":%.6f,\"payload\":\"",
           off + p.start / (BW * OS), p.freq, BW, p.sf, p.cr, p.sync, p.inverted ? "true" : "false", p.header_ok ? "true" : "false",
           p.has_crc ? "true" : "false", p.crc_ok ? "true" : "false", p.snr, p.rssi, p.cfo, p.airtime);
  std::string s = b;
  for (uint8_t v : p.payload) snprintf(b, sizeof b, "%02x", v), s += b;
  s += "\"";
  if (!p.iq.empty()) s += save_signal(p, off + p.iq_start / (BW * OS));
  emit(s + "}");
}

static void worker_loop(Worker* w) {
  for (;;) {
    BlockP b;
    {
      std::unique_lock<std::mutex> l(w->mu);
      w->cv.wait(l, [&] { return w->done || !w->q.empty(); });
      if (w->q.empty()) return;
      b = std::move(w->q.front());
      w->q.pop_front();
    }
    w->cv_space.notify_one();
    w->ch->feed(b->re.data(), b->im.data(), (int)b->re.size());
  }
}

// ---- Spectrum -------------------------------------------------------------
// Levels are one byte per bin: dBFS = value / 2 - 127.5, lowest frequency first.
static uint8_t level(float p) {
  float db = 10 * std::log10(p + 1e-20f);
  return (uint8_t)std::clamp(2 * (db + 127.5f) + 0.5f, 0.f, 255.f);
}

struct Analyser {
  int n;
  Fft fft;
  std::vector<float> win, re, im;
  explicit Analyser(int n_) : n(n_), fft(n_), win(n_), re(n_), im(n_) {
    float s = 0;
    for (int i = 0; i < n; i++) win[i] = 0.5f - 0.5f * (float)std::cos(2 * M_PI * (i + 0.5) / n), s += win[i];
    for (auto& w : win) w /= s;  // full-scale tone = 0 dBFS
  }
  // max-holds |FFT|^2 into out (n bins, natural order shifted to low-first)
  void add(const float* r, const float* q, float* out) {
    for (int i = 0; i < n; i++) re[i] = r[i] * win[i], im[i] = q[i] * win[i];
    fft.run(re.data(), im.data());
    for (int k = 0; k < n; k++) {
      int j = (k + n / 2) & (n - 1);
      out[k] = std::max(out[k], re[j] * re[j] + im[j] * im[j]);
    }
  }
};

// Waterfall rows: double epoch time of the row start, then BINS levels, each the
// peak over the row, so that bursts much shorter than a row remain visible.
struct SpectrumOut {
  static constexpr int BINS = 1024, ROWS = 20;  // per second
  int fd;
  std::mutex mu;
  std::condition_variable cv, cv_space;
  std::deque<BlockP> q;
  bool done = false;
  std::thread th;

  void push(const BlockP& b, bool live) {
    std::unique_lock<std::mutex> l(mu);
    if (live && q.size() >= MAX_QUEUE) return;  // the display may lose rows, decoding may not
    if (!live) cv_space.wait(l, [&] { return q.size() < 16 || done; });
    q.push_back(b);
    cv.notify_one();
  }
  void run() {
    Analyser an(BINS);
    const uint64_t len = (uint64_t)(FS / ROWS);
    std::vector<float> re, im, acc(BINS, 0.f);
    uint64_t pos = 0, row = 0;  // stream position of re[0]; current row number
    bool have = false, broken = false;
    for (;;) {
      BlockP b;
      {
        std::unique_lock<std::mutex> l(mu);
        cv.wait(l, [&] { return done || !q.empty(); });
        if (q.empty()) return;
        b = std::move(q.front());
        q.pop_front();
      }
      cv_space.notify_one();
      if (broken) continue;
      if (b->pos != pos + re.size()) {  // gap: start afresh
        re.clear(), im.clear(), pos = b->pos, row = pos / len, have = false;
        std::fill(acc.begin(), acc.end(), 0.f);
      }
      re.insert(re.end(), b->re.begin(), b->re.end());
      im.insert(im.end(), b->im.begin(), b->im.end());
      size_t i = 0;
      for (; i + BINS <= re.size(); i += BINS / 2) {
        if ((pos + i) / len != row) {
          if (have && !emit_row(row * len, acc)) { broken = true; break; }
          row = (pos + i) / len;
          std::fill(acc.begin(), acc.end(), 0.f);
        }
        an.add(&re[i], &im[i], acc.data());
        have = true;
      }
      re.erase(re.begin(), re.begin() + i);
      im.erase(im.begin(), im.begin() + i);
      pos += i;
    }
  }
  bool emit_row(uint64_t start, const std::vector<float>& acc) {
    uint8_t rec[8 + BINS];
    double t;
    {
      std::lock_guard<std::mutex> l(clock_mu);
      t = clock_off + (double)start / FS;
    }
    memcpy(rec, &t, 8);
    for (int k = 0; k < BINS; k++) rec[8 + k] = level(acc[k]);
    if (write_all(fd, rec, sizeof rec)) return true;
    fprintf(stderr, "spectrum output closed: %s\n", strerror(errno));
    return false;
  }
};
static std::unique_ptr<SpectrumOut> spectrum;

// ---- Raw recording ---------------------------------------------------------
// cu8 segments named by the epoch time (us) of their first sample. Runs in its
// own thread so that a slow disk never delays reception.
struct RawOut {
  static constexpr uint64_t SEGMENT = 20'000'000;  // samples, 10 s
  std::string dir;
  struct Chunk { std::vector<uint8_t> d; uint64_t pos; double time; };
  std::mutex mu;
  std::condition_variable cv;
  std::deque<Chunk> q;
  bool done = false, lost = false;
  std::thread th;

  void push(const uint8_t* d, size_t n, uint64_t pos, double time) {
    std::lock_guard<std::mutex> l(mu);
    if (q.size() >= 300) {  // ~10 s behind
      if (!lost) fprintf(stderr, "raw recording cannot keep up, skipping data\n");
      lost = true;
      return;
    }
    lost = false;
    q.push_back({std::vector<uint8_t>(d, d + n), pos, time});
    cv.notify_one();
  }
  void run() {
    int fd = -1;
    uint64_t next = 0, count = 0;
    double begun = 0;
    for (;;) {
      Chunk c;
      {
        std::unique_lock<std::mutex> l(mu);
        cv.wait(l, [&] { return done || !q.empty(); });
        if (q.empty()) break;
        c = std::move(q.front());
        q.pop_front();
      }
      bool jump = std::abs(begun + (double)count / FS - c.time) > 0.2;
      if (fd >= 0 && (c.pos != next || count >= SEGMENT || jump)) close(fd), fd = -1;
      if (fd < 0) {
        char name[64];
        snprintf(name, sizeof name, "/raw_%.0f.cu8", c.time * 1e6);
        fd = open((dir + name).c_str(), O_WRONLY | O_CREAT | O_EXCL | O_CLOEXEC, 0644);
        if (fd < 0) fprintf(stderr, "cannot record to %s: %s\n", dir.c_str(), strerror(errno));
        begun = c.time, count = 0;
      }
      if (fd >= 0 && !write_all(fd, c.d.data(), c.d.size())) {
        fprintf(stderr, "raw recording failed: %s\n", strerror(errno));
        close(fd), fd = -1;
      }
      next = c.pos + c.d.size() / 2, count += c.d.size() / 2;
    }
    if (fd >= 0) close(fd);
  }
};
static std::unique_ptr<RawOut> raw_out;

// Spectrogram of a short recording: rows of n levels, one every `step` samples.
static int spectrogram(const std::string& file, bool ci8, int n, int step, float scale) {
  FILE* f = file == "-" ? stdin : fopen(file.c_str(), "rb");
  if (!f || n < 16 || n > 16384 || (n & (n - 1)) || step < 1) { fprintf(stderr, "bad spectrogram arguments\n"); return 2; }
  std::vector<float> re, im;
  std::vector<uint8_t> buf(1 << 16), row(n);
  for (size_t r; (r = fread(buf.data(), 2, buf.size() / 2, f)) > 0;)
    for (size_t i = 0; i < r; i++) {
      re.push_back(scale * (ci8 ? (float)(int8_t)buf[2 * i] : buf[2 * i] - 127.5f));
      im.push_back(scale * (ci8 ? (float)(int8_t)buf[2 * i + 1] : buf[2 * i + 1] - 127.5f));
    }
  Analyser an(n);
  std::vector<float> acc(n);
  for (size_t i = 0; i + n <= re.size(); i += step) {
    std::fill(acc.begin(), acc.end(), 0.f);
    an.add(&re[i], &im[i], acc.data());
    for (int k = 0; k < n; k++) row[k] = level(acc[k]);
    if (fwrite(row.data(), 1, n, stdout) != (size_t)n) return 1;
  }
  return 0;
}

// Convert and hand one block to every channel. Live input never blocks; it
// substitutes silence for dropped blocks so that sample time stays correct.
static void push(const uint8_t* d, int n, bool live) {
  static double dcr = 0, dci = 0;
  static bool first = true;
  auto b = std::make_shared<Block>();
  b->re.resize(n), b->im.resize(n);
  b->pos = samples_in;
  bool full = false;
  if (live)
    for (auto& w : workers) {
      std::lock_guard<std::mutex> l(w->mu);
      full |= w->q.size() >= MAX_QUEUE;
    }
  if (full) {
    dropped += n;  // zeros are cheap to queue but still cost memory: skip if hopeless
  } else {
    int64_t sr = 0, si = 0;
    int clip = 0;
    for (int i = 0; i < n; i++) {
      int r = d[2 * i], q = d[2 * i + 1];
      sr += r, si += q;
      clip += (r == 0) | (r == 255) | (q == 0) | (q == 255);
    }
    double a = first ? 1 : 0.1;
    first = false;
    dcr += a * ((double)sr / n - dcr), dci += a * ((double)si / n - dci);
    const float r0 = (float)dcr, i0 = (float)dci;
    for (int i = 0; i < n; i++) b->re[i] = (d[2 * i] - r0) / 128.f, b->im[i] = (d[2 * i + 1] - i0) / 128.f;
    clip_frac = std::max(clip_frac * 0.98f, (float)clip / n);
  }
  BlockP p = b;
  for (auto& w : workers) {
    {
      std::unique_lock<std::mutex> l(w->mu);
      if (!live) w->cv_space.wait(l, [&] { return w->q.size() < 16; });
      w->q.push_back(p);
    }
    w->cv.notify_one();
  }
  if (spectrum) spectrum->push(p, live);
  samples_in += n;
}

static void on_rtl(unsigned char* d, uint32_t len, void*) {
  if (stopping) {
    rtlsdr_cancel_async(dev);
    return;
  }
  int n = (int)len / 2;
  double off = now_s() - (double)(samples_in + n) / FS;
  {
    std::lock_guard<std::mutex> l(clock_mu);
    if (!clock_set || std::abs(off - clock_off) > 0.25) {
      if (clock_set) fprintf(stderr, "sample clock jumped by %.3f s (lost samples or clock step)\n", off - clock_off);
      clock_off = off, clock_set = true;
    } else if (off < clock_off) {
      clock_off = off;  // least-delayed callback is the best estimate
    } else {
      clock_off += 0.002 * (off - clock_off);
    }
  }
  last_rx_ms = mono_ms();
  if (raw_out) raw_out->push(d, len, samples_in, clock_off + (double)samples_in / FS);
  push(d, n, true);
}

static void emit_status() {
  std::string ch;
  char b[256];
  for (auto& w : workers) {
    snprintf(b, sizeof b, "%s{\"freq\":%.0f,\"noise_dbfs\":%.1f,\"candidates\":%lu,\"synced\":%lu,\"queue\":%zu}", ch.empty() ? "" : ",", w->freq,
             w->ch->noise_dbfs, (unsigned long)w->ch->n_candidates, (unsigned long)w->ch->n_synced, w->q.size());
    ch += b;
  }
  snprintf(b, sizeof b, "{\"type\":\"status\",\"time\":%.3f,\"samples\":%lu,\"dropped\":%lu,\"clip\":%.5f,\"channels\":[", now_s(),
           (unsigned long)samples_in.load(), (unsigned long)dropped.load(), clip_frac.load());
  emit(b + ch + "]}");
}

static void on_signal(int) { stopping = true; }

int main(int argc, char** argv) {
  double center = 867.8e6, gain = 40.2, epoch = 0;
  int ppm = 0, device = 0;
  std::string file, sgram;
  bool ci8 = false;
  int nfft = 128, step = 32;
  float scale = 1 / 128.f;
  std::vector<double> freqs;
  for (int i = 1; i < argc; i++) {
    std::string a = argv[i];
    auto val = [&]() -> const char* {
      if (i + 1 >= argc) { fprintf(stderr, "%s needs a value\n", a.c_str()); exit(2); }
      return argv[++i];
    };
    if (a == "--center") center = atof(val());
    else if (a == "--gain") gain = atof(val());
    else if (a == "--ppm") ppm = atoi(val());
    else if (a == "--device") device = atoi(val());
    else if (a == "--file") file = val();
    else if (a == "--epoch") epoch = atof(val());
    else if (a == "--rate") FS = atof(val());
    else if (a == "--format") ci8 = std::string(val()) == "ci8";
    else if (a == "--iq-dir") iq_dir = val();
    else if (a == "--raw-dir") { raw_out = std::make_unique<RawOut>(); raw_out->dir = val(); }
    else if (a == "--spectrum") {
      spectrum = std::make_unique<SpectrumOut>();
      const char* path = val();
      spectrum->fd = open(path, O_WRONLY | O_CREAT | O_CLOEXEC, 0644);
      if (spectrum->fd < 0) { perror(path); return 1; }
    }
    else if (a == "--spectrogram") sgram = val();
    else if (a == "--fft") nfft = atoi(val());
    else if (a == "--step") step = atoi(val());
    else if (a == "--scale") scale = (float)atof(val());
    else if (a == "--channel") freqs.push_back(atof(val()));
    else {
      fprintf(stderr, "usage: lora-engine [--center HZ] [--gain DB] [--ppm N] [--device N] [--channel HZ]...\n"
              "                   [--iq-dir DIR] [--raw-dir DIR] [--spectrum PATH]\n"
              "                   [--file IQ [--format cu8|ci8] [--rate HZ] [--epoch T]]\n"
              "       lora-engine --spectrogram IQ [--format cu8|ci8] [--fft N] [--step N] [--scale X]\n");
      return 2;
    }
  }
  if (!sgram.empty()) return spectrogram(sgram, ci8, nfft, step, scale);
  if (file.empty() && FS != 2e6) { fprintf(stderr, "--rate is for recordings\n"); return 2; }
  if (freqs.empty())
    for (int i = 0; i < 8; i++) freqs.push_back(867.1e6 + i * 200e3);
  for (double f : freqs)
    if (std::abs(f - center) > FS / 2 - BW) { fprintf(stderr, "channel %.0f Hz is outside the captured band\n", f); return 2; }
  signal(SIGINT, on_signal), signal(SIGTERM, on_signal), signal(SIGPIPE, SIG_IGN);
  for (double f : freqs) {
    auto w = std::make_unique<Worker>();
    w->ch = std::make_unique<Channel>(f, center, FS, BW, on_packet);
    w->ch->save_iq = !iq_dir.empty();
    w->freq = f;
    workers.push_back(std::move(w));
  }
  for (auto& w : workers) w->th = std::thread(worker_loop, w.get());
  if (spectrum) spectrum->th = std::thread([] { spectrum->run(); });
  if (raw_out) raw_out->th = std::thread([] { raw_out->run(); });
  auto finish = [&] {
    for (auto& w : workers) {
      { std::lock_guard<std::mutex> l(w->mu); w->done = true; }
      w->cv.notify_all();
      w->th.join();
    }
    auto end = [](auto& o) {
      if (!o) return;
      { std::lock_guard<std::mutex> l(o->mu); o->done = true; }
      o->cv.notify_all();
      o->th.join();
    };
    end(spectrum);
    end(raw_out);
  };

  if (!file.empty()) {
    FILE* f = file == "-" ? stdin : fopen(file.c_str(), "rb");
    if (!f) { perror(file.c_str()); return 1; }
    clock_off = epoch;
    std::vector<uint8_t> buf(2 * BLOCK);
    size_t r;
    while (!stopping && (r = fread(buf.data(), 2, BLOCK, f)) > 0) {
      if (ci8) for (size_t i = 0; i < 2 * r; i++) buf[i] ^= 0x80;
      push(buf.data(), (int)r, false);
    }
    std::fill(buf.begin(), buf.end(), 128);
    for (int i = 0; i < 40; i++) push(buf.data(), BLOCK, false);  // flush pending decodes
    finish();
    emit_status();
    return 0;
  }

  if (device >= (int)rtlsdr_get_device_count()) { fprintf(stderr, "no RTL-SDR device %d\n", device); return 1; }
  if (int r = rtlsdr_open(&dev, device)) { fprintf(stderr, "cannot open RTL-SDR: error %d\n", r); return 1; }
  int gains[64], ng = rtlsdr_get_tuner_gains(dev, gains), g = 0;
  for (int i = 0; i < ng && i < 64; i++)
    if (i == 0 || std::abs(gains[i] - gain * 10) < std::abs(g - gain * 10)) g = gains[i];
  bool bad = rtlsdr_set_sample_rate(dev, (uint32_t)FS) < 0;
  if (ppm) bad |= rtlsdr_set_freq_correction(dev, ppm) < 0;
  bad |= rtlsdr_set_center_freq(dev, (uint32_t)center) < 0;
  bad |= rtlsdr_set_tuner_gain_mode(dev, 1) < 0 || rtlsdr_set_tuner_gain(dev, g) < 0;
  bad |= rtlsdr_reset_buffer(dev) < 0;
  if (bad) { fprintf(stderr, "cannot configure RTL-SDR\n"); return 1; }
  fprintf(stderr, "listening: centre %.3f MHz, %zu channels, gain %.1f dB\n", center / 1e6, freqs.size(), g / 10.0);
  last_rx_ms = mono_ms();
  std::atomic<bool> ended{false};
  std::thread rx([&] {
    int r = rtlsdr_read_async(dev, on_rtl, nullptr, 15, 2 * BLOCK);
    if (!stopping) fprintf(stderr, "RTL-SDR stream ended (%d)\n", r);
    ended = true;
  });
  int tick = 0;
  while (!stopping && !ended) {
    std::this_thread::sleep_for(std::chrono::milliseconds(200));
    if (++tick % 25 == 0) emit_status();
    if (mono_ms() - last_rx_ms > 3000) {
      fprintf(stderr, "no samples from the RTL-SDR for 3 s\n");
      fflush(nullptr);
      _exit(3);  // the USB call may be wedged, do not wait for it
    }
  }
  bool ok = stopping;
  stopping = true;
  rtlsdr_cancel_async(dev);
  rx.join();
  rtlsdr_close(dev);
  finish();
  return ok ? 0 : 1;
}
