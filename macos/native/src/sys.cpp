// The Mac's numbers, fans and power events, read-only. See sys.h.
#include "core.h"
#include "loop.h"
#include "sys.h"
#include <CoreFoundation/CoreFoundation.h>
#include <IOKit/IOCFSerialize.h>
#include <IOKit/IOKitLib.h>
#include <IOKit/IOMessage.h>
#include <IOKit/pwr_mgt/IOPMLibDefs.h>
#include <cstring>
#include <dlfcn.h>
#include <libproc.h>
#include <mach/mach.h>
#include <mach/mig_errors.h>
#include <malloc/malloc.h>
#include <notify.h>
#include <sys/event.h>
#include <sys/resource.h>
#include <sys/sysctl.h>
#include <unistd.h>

// ------------------------------------------------------------------------------------------ IOKit without IOKit.framework
// The framework and CoreFoundation cost a process 350 KB as soon as they are loaded, so the six calls needed here go to the
// kernel directly: the same messages (xnu: osfmk/device/device.defs) that the framework sends. mach_msg() cannot send them, it
// declares every message as one for another process and the kernel ends a program that then names a kernel object (EXC_GUARD);
// mach_msg2_internal(), which the framework uses too, takes that declaration as an option. None of this is documented, so at
// every start a child process tries it first (io_check), and if that fails the framework is loaded and does the same six calls.
// A macOS that does not have this function any more must still start the program: so it is a weak import (null then).
extern "C" {
__attribute__((weak_import)) mach_msg_return_t mach_msg2_internal(void* msg, uint64_t option, uint64_t bits_size, uint64_t remote_local, uint64_t voucher_id, uint64_t descs_rcv, uint64_t rcv_size, uint64_t timeout);
mach_port_t mig_get_reply_port(void);
void mig_dealloc_reply_port(mach_port_t);
kern_return_t host_get_io_main(mach_port_t, mach_port_t*);
}
namespace {
using Port = mach_port_t;
void give_back(Port p) { if (p) mach_port_deallocate(mach_task_self(), p); }
namespace direct {
constexpr uint64_t TO_KERNEL = 1ull << 33;               // MACH64_SEND_KOBJECT_CALL
struct Msg {                                             // what mig's stubs do: fields one after the other, 4-aligned
  alignas(8) char b[640];
  uint32_t n = sizeof(mach_msg_header_t), at = 0, descs;
  explicit Msg(uint32_t descriptors = 0) : descs(descriptors) { if (descs) put(descs); }
  void raw(const void* p, uint32_t k) { if (n + k + 4 > sizeof b) k = 0; memcpy(b + n, p, k); n += k; while (n & 3) b[n++] = 0; }
  template <class T> void put(const T& v) { raw(&v, sizeof v); }
  void text(const char* s) { put(0); put((uint32_t)strlen(s) + 1); raw(s, (uint32_t)strlen(s) + 1); }
  void port(Port p, uint8_t how) { mach_msg_port_descriptor_t d{}; d.name = p; d.disposition = how; d.type = MACH_MSG_PORT_DESCRIPTOR; put(d); }
  template <class T> T get() { T v{}; if (at + sizeof v <= n) memcpy(&v, b + at, sizeof v); at += sizeof v; return v; }
  Port get_port() { return get<mach_msg_port_descriptor_t>().name; }
  // -> 0: the answer can be read with get(); it has `want` descriptors
  kern_return_t call(Port to, int id, uint32_t want = 0) {
    if (!mach_msg2_internal) return KERN_FAILURE;
    auto* h = (mach_msg_header_t*)b;
    uint64_t reply = mig_get_reply_port(), bits = MACH_MSGH_BITS(MACH_MSG_TYPE_COPY_SEND, MACH_MSG_TYPE_MAKE_SEND_ONCE) | (descs ? MACH_MSGH_BITS_COMPLEX : 0);
    *h = {(mach_msg_bits_t)bits, n, to, (Port)reply, 0, id};
    kern_return_t r = mach_msg2_internal(b, TO_KERNEL | MACH_SEND_MSG | MACH_RCV_MSG, bits | (uint64_t)n << 32, to | reply << 32, (uint64_t)id << 32, descs | reply << 32, sizeof b, 0);
    if (r) { mig_dealloc_reply_port((Port)reply); return r; }
    n = h->msgh_size; at = sizeof *h;
    if (h->msgh_id != id + 100) { mach_msg_destroy(h); return MIG_REPLY_MISMATCH; }
    if (!(h->msgh_bits & MACH_MSGH_BITS_COMPLEX)) { get<NDR_record_t>(); r = get<kern_return_t>(); return r ? r : want ? MIG_TYPE_ERROR : 0; }
    if (get<uint32_t>() != want) { mach_msg_destroy(h); return MIG_TYPE_ERROR; }
    return 0;
  }
};
kern_return_t find(const char* cls, Port& service) {     // {"IOProviderClass": cls}, in the kernel's binary form (see busy_pct)
  static Port io = 0;
  if (!io) { Port host = mach_host_self(); host_get_io_main(host, &io); give_back(host); }
  uint32_t k = (uint32_t)strlen(cls);
  Msg d; d.n = 0; d.put(0xd3); d.put(0x81000001); d.put(0x08000010); d.raw("IOProviderClass", 16); d.put(0x89000000 | k); d.raw(cls, k);
  Msg m; m.put(NDR_record); m.put(d.n); m.raw(d.b, d.n);
  kern_return_t r = m.call(io, 2880, 1);                 // io_service_get_matching_service_bin
  service = r ? 0 : m.get_port();
  return r;
}
kern_return_t open(Port service, Port& conn) {
  Msg m(2); m.port(mach_task_self(), MACH_MSG_TYPE_COPY_SEND);
  mach_msg_ool_descriptor_t none{}; none.copy = MACH_MSG_PHYSICAL_COPY; none.type = MACH_MSG_OOL_DESCRIPTOR; m.put(none);
  m.put(NDR_record); m.put(0); m.put(NDR_record); m.put(0);
  kern_return_t r = m.call(service, 2862, 1);            // io_service_open_extended
  conn = r ? 0 : m.get_port();
  if (r) return r;
  m.get<NDR_record_t>(); r = m.get<kern_return_t>();
  if (r) { give_back(conn); conn = 0; }
  return r;
}
kern_return_t close(Port conn) { kern_return_t r = Msg().call(conn, 2816); give_back(conn); return r; }        // io_service_close
kern_return_t method(Port conn, uint32_t selector, const uint64_t* arg, const void* in, uint32_t in_size, void* out, uint32_t out_size) {
  Msg m; m.put(NDR_record); m.put(selector); m.put(arg ? 1 : 0); if (arg) m.put(*arg);
  m.put(in_size); m.raw(in, in_size); m.put(0ull); m.put(0ull); m.put(out_size); m.put(0); m.put(0ull); m.put(0ull);
  if (kern_return_t r = m.call(conn, 2865)) return r;    // io_connect_method
  if (m.get<uint32_t>() != out_size || m.at + out_size > m.n) return MIG_TYPE_ERROR;
  memcpy(out, m.b + m.at, out_size);
  return 0;
}
kern_return_t property(Port entry, const char* key, str& out) {
  char buf[4096];
  Msg m; m.put(NDR_record); m.text(""); m.text(key); m.put(0); m.put((uint64_t)(uintptr_t)buf); m.put((uint64_t)sizeof buf);
  if (kern_return_t r = m.call(entry, 2889, 1)) return r;                 // io_registry_entry_get_property_bin_buf
  auto big = m.get<mach_msg_ool_descriptor_t>(); m.get<NDR_record_t>();
  uint64_t n = m.get<uint64_t>();
  if (big.address && big.size) { out.assign((char*)big.address, big.size); vm_deallocate(mach_task_self(), (vm_address_t)big.address, big.size); }
  else out.assign(buf, std::min<uint64_t>(n, sizeof buf));
  return 0;
}
kern_return_t listen(Port service, const char* what, Port& port) {
  if (kern_return_t r = mach_port_allocate(mach_task_self(), MACH_PORT_RIGHT_RECEIVE, &port)) return r;
  Msg m(1); m.port(port, MACH_MSG_TYPE_MAKE_SEND);
  m.put(NDR_record); m.text(what); m.put(8); for (int i = 0; i < 8; i++) m.put(0ull);
  kern_return_t r = m.call(service, 2869, 1);            // io_service_add_interest_notification (its handle is kept for good: releasing it ends the notifications)
  if (r) { mach_port_mod_refs(mach_task_self(), port, MACH_PORT_RIGHT_RECEIVE, -1); port = 0; }
  return r;
}
}  // namespace direct

bool with_framework = false;
namespace framework {                                    // the same through IOKit.framework, loaded when it is needed
void* lib() {
  static void* l = [] { u::log("WARNING", "talking to IOKit directly does not work on this macOS: using IOKit.framework"); return dlopen("/System/Library/Frameworks/IOKit.framework/IOKit", RTLD_LAZY); }();
  return l;                                              // (CoreFoundation comes with it, its symbols are found through it)
}
#define FN(name) auto name##_ = (decltype(&name))dlsym(lib(), #name); if (!name##_) return KERN_FAILURE
kern_return_t find(const char* cls, Port& s) { FN(IOServiceMatching); FN(IOServiceGetMatchingService); s = IOServiceGetMatchingService_(0, IOServiceMatching_(cls)); return s ? 0 : KERN_FAILURE; }
kern_return_t open(Port s, Port& c) { FN(IOServiceOpen); kern_return_t r = IOServiceOpen_(s, mach_task_self(), 0, &c); if (r) c = 0; return r; }
kern_return_t close(Port c) { FN(IOServiceClose); return IOServiceClose_(c); }
kern_return_t method(Port c, uint32_t selector, const uint64_t* arg, const void* in, uint32_t in_size, void* out, uint32_t out_size) {
  FN(IOConnectCallMethod);
  size_t n = out_size;
  return IOConnectCallMethod_(c, selector, arg, arg ? 1 : 0, in, in_size, nullptr, nullptr, out, out_size ? &n : nullptr);
}
kern_return_t property(Port entry, const char* key, str& out) {
  FN(CFStringCreateWithCString); FN(IORegistryEntryCreateCFProperty); FN(IOCFSerialize); FN(CFDataGetBytePtr); FN(CFDataGetLength); FN(CFRelease);
  CFStringRef k = CFStringCreateWithCString_(nullptr, key, kCFStringEncodingUTF8);
  CFTypeRef v = IORegistryEntryCreateCFProperty_(entry, k, nullptr, 0);
  CFDataRef d = v ? IOCFSerialize_(v, kIOCFSerializeToBinary) : nullptr;
  if (d) out.assign((const char*)CFDataGetBytePtr_(d), CFDataGetLength_(d));
  for (CFTypeRef x : {(CFTypeRef)k, v, (CFTypeRef)d}) if (x) CFRelease_(x);
  return d ? 0 : KERN_FAILURE;
}
kern_return_t listen(Port s, const char* what, Port& port) {
  FN(IONotificationPortCreate); FN(IONotificationPortDestroy); FN(IONotificationPortGetMachPort); FN(IOServiceAddInterestNotification);
  IONotificationPortRef p = IONotificationPortCreate_(0); io_object_t handle = 0;
  if (!p) return KERN_FAILURE;
  port = IONotificationPortGetMachPort_(p);
  kern_return_t r = IOServiceAddInterestNotification_(p, s, what, [](void*, io_service_t, uint32_t, void*) {}, nullptr, &handle);
  if (r) { IONotificationPortDestroy_(p); port = 0; }
  return r;
}
#undef FN
}  // namespace framework
#define IO(call) (with_framework ? framework::call : direct::call)
Port service(const char* cls) { Port s = 0; IO(find(cls, s)); return s; }

// The number `key` of a dictionary in the kernel's binary form: 32-bit words with a kind, a length and "last of its collection";
// numbers are 8 bytes, texts are padded to 4. What was in it before may come as "the same as object number n" (kind 12).
V number_in(const str& s, const char* key) {
  size_t at = 8; bool name = true, found = false;              // (at the top level names and values take turns)
  auto word = [&](size_t i) { uint32_t w = 0; if (i + 4 <= s.size()) memcpy(&w, s.data() + i, 4); return w; };
  if (word(0) != 0xd3 || (word(4) & 0x7f000000) != 0x01000000 || !(word(4) & 0xffffff)) return V();
  std::vector<bool> last{true};                                           // was the collection itself the last one of its own?
  std::vector<size_t> objects{4};                                         // where each one stands
  while (at + 4 <= s.size()) {
    size_t here = at;
    uint32_t w = word(at), kind = w >> 24 & 0x7f, len = w & 0xffffff; bool end = w >> 31, again = kind == 12;
    at += 4;
    if (!again) objects.push_back(here);
    else if (len >= objects.size()) return V();
    else { here = objects[len]; w = word(here); kind = w >> 24 & 0x7f; len = w & 0xffffff; }
    bool top = last.size() == 1;
    if (kind >= 1 && kind <= 3 && len && !again) { last.push_back(end); if (top) name = true; continue; }
    const char* p = s.data() + here + 4;
    size_t n = kind == 4 ? 8 : kind == 8 || kind == 9 || kind == 10 ? (len + 3) & ~3u : 0;
    if (here + 4 + n > s.size()) return V();
    if (top && name) found = ((kind == 8 && len == strlen(key) + 1) || (kind == 9 && len == strlen(key))) && !memcmp(p, key, strlen(key));
    else if (top && found) { if (kind != 4) return V(); int64_t x; memcpy(&x, p, 8); return V((long long)x); }
    if (top) name = !name;
    if (!again) at += n;
    while (end) { end = last.back(); last.pop_back(); if (last.empty()) return V(); }
  }
  return V();
}

// ------------------------------------------------------------------------------------------ sysmon.py
double cpu_percent() {
  static double last[4]; static bool primed = false;
  static const int order[4] = {CPU_STATE_USER, CPU_STATE_NICE, CPU_STATE_SYSTEM, CPU_STATE_IDLE};
  host_cpu_load_info_data_t l{}; mach_msg_type_number_t n = HOST_CPU_LOAD_INFO_COUNT;
  static mach_port_t host = mach_host_self();
  if (host_statistics(host, HOST_CPU_LOAD_INFO, (host_info_t)&l, &n)) return -1;      // (cannot be read)
  double d[4], all = 0;
  for (int i = 0; i < 4; i++) {
    double t = l.cpu_ticks[order[i]] / 100.0;
    d[i] = primed ? std::max(0.0, t - last[i]) : 0; last[i] = t; all += d[i];
  }
  primed = true;
  return all > 0 ? round_nd((all - d[3]) / all * 100, 1) : 0.0;
}
template <class T> bool sysctl_value(const char* name, T& v) { size_t n = sizeof v; return sysctlbyname(name, &v, &n, nullptr, 0) == 0; }

V gpu_pct(double max_age) {
  static double at = 0; static V value; static Port gpu = 0;
  double t = u::now().d();
  if (t - at < max_age) return value;
  at = t; value = V();
  for (int attempt = 0; attempt < 2 && value.is_null(); attempt++) {              // (a second time when the kept handle has gone stale)
    bool kept = gpu;
    if (!gpu) gpu = service("IOAccelerator");
    if (!gpu) break;
    str s;
    if (!IO(property(gpu, "PerformanceStatistics", s))) value = number_in(s, "Device Utilization %");
    if (value.is_null()) { give_back(gpu); gpu = 0; if (!kept) break; }
  }
  return value;
}

// ------------------------------------------------------------------------------------------ fanwatch.swift: SMC keys (never written)
struct KeyInfo { uint32_t size, type; uint8_t attributes; };
struct SMCParam {
  uint32_t key; uint8_t vers[8]; uint8_t limits[16]; KeyInfo info; uint8_t result, status, data8; uint32_t data32; uint8_t bytes[32];
};
static_assert(sizeof(SMCParam) == 80 && offsetof(SMCParam, info) == 28 && offsetof(SMCParam, result) == 40 && offsetof(SMCParam, bytes) == 48);
constexpr uint8_t SMC_READ_KEY = 5, SMC_GET_KEY_INFO = 9;          // the only two commands used (6, write, is never sent)
constexpr double INTERVAL = 5, FAIL_RESET = 300;
struct Key4 { uint32_t name; KeyInfo info; bool known; };
struct SMC {
  Port conn = 0;
  double next_open = 0, backoff = 0, failing_since = -1;
  int count = -1;                                        // number of fans, -1 until it has been read (a failed read is not "no fans")
  Key4 keys[25] = {};                                    // FNum, then F<i>Ac, F<i>Mn, F<i>Mx; a key's type and size never change: asked once
} smc;
double uptime() { return clock_gettime_nsec_np(CLOCK_UPTIME_RAW) * 1e-9; }
bool smc_call(SMCParam& p) {
  SMCParam out{};
  bool ok = IO(method(smc.conn, 2, nullptr, &p, sizeof p, &out, sizeof out)) == 0 && out.result == 0;
  p = out;
  return ok;
}
bool read_num(Key4& k, double& v) {
  if (!k.known) {
    SMCParam p{}; p.key = k.name; p.data8 = SMC_GET_KEY_INFO;
    if (!smc_call(p)) return false;
    k.info = p.info; k.known = true;
  }
  if (!k.info.size || k.info.size > 32) return false;
  SMCParam q{}; q.key = k.name; q.info.size = k.info.size; q.data8 = SMC_READ_KEY;
  if (!smc_call(q)) return false;
  auto type = [&](const char* t) { for (int i = 0; t[i]; i++) if ((char)(k.info.type >> (24 - 8 * i)) != t[i]) return false; return true; };
  const uint8_t* b = q.bytes;
  if (type("flt") && k.info.size >= 4) { float f; memcpy(&f, b, 4); v = f; return std::isfinite(v); }
  if (type("ui8") && k.info.size >= 1) { v = b[0]; return true; }
  if (type("ui16") && k.info.size >= 2) { v = b[0] << 8 | b[1]; return true; }
  if (type("fpe2") && k.info.size >= 2) { v = (b[0] << 8 | b[1]) / 4.0; return true; }
  return false;
}
uint32_t four(char a, char b, char c, char d) { return (uint32_t)(uint8_t)a << 24 | (uint32_t)(uint8_t)b << 16 | (uint32_t)(uint8_t)c << 8 | (uint8_t)d; }
void smc_ready() {                                       // open (a failure is retried with backoff, at most every 60 s) and count the fans
  if (!smc.conn) {
    double t = uptime();
    if (t >= smc.next_open) {
      if (Port s = service("AppleSMC")) { IO(open(s, smc.conn)); give_back(s); }
      smc.backoff = smc.conn ? 0 : smc.backoff == 0 ? INTERVAL : std::min(smc.backoff * 2, 60.0);
      smc.next_open = t + smc.backoff;
    }
  }
  double n;
  smc.keys[0].name = four('F', 'N', 'u', 'm');
  if (smc.count >= 0 || !smc.conn || !read_num(smc.keys[0], n)) return;
  smc.count = (int)std::max(0.0, std::min(8.0, std::trunc(n)));
  for (int i = 0; i < smc.count; i++) for (int k = 0; k < 3; k++) smc.keys[1 + i * 3 + k] = {four('F', (char)('0' + i), "AMM"[k], "cnx"[k]), {}, false};
}
// ProcessInfo.thermalState without Foundation: it reads this notification's state and maps the pressure level exactly like this
const char* thermal() {
  static int token = -1; static Port port = 0; static uint64_t level = 0;
  bool changed = token < 0;                              // (told by messages: notify_check()'s shared memory is a page more)
  if (token < 0 && notify_register_mach_port("com.apple.system.thermalpressurelevel", &port, 0, &token)) { token = -1; return "nominal"; }
  struct { mach_msg_header_t h; char rest[256]; } m;
  while (!mach_msg(&m.h, MACH_RCV_MSG | MACH_RCV_TIMEOUT, 0, sizeof m, port, 0, MACH_PORT_NULL)) { changed = true; mach_msg_destroy(&m.h); }
  if (changed) notify_get_state(token, &level);
  static const char* const names[] = {"nominal", "fair", "fair", "serious", "critical"};
  return level < 5 ? names[level] : "nominal";
}

// ------------------------------------------------------------------------------------------ sleepwatch.swift
struct Power : loop::Source {
  Port port = 0, root = 0;                               // where the messages arrive, and the connection they are answered on
  std::function<void(std::function<void()>)> will_sleep; std::function<void()> woke;
} * power;
bool power_open(Port& port, Port& root) {                // IORegisterForSystemPower. A failure leaves nothing open: it is tried again and again
  Port domain = service("IOPMrootDomain");
  bool ok = domain && !IO(open(domain, root)) && !IO(listen(domain, kIOAppPowerStateInterest, port));
  give_back(domain);
  if (!ok && root) { IO(close(root)); root = 0; }
  return ok;
}
void allow(uint64_t id) {                                // IOAllowPowerChange
  if (IO(method(power->root, kPMAllowPowerChange, &id, nullptr, 0, nullptr, 0))) u::log("ERROR", "the sleep request could not be answered");
}
void power_message(uint32_t type, uint64_t id) {
  if (type == kIOMessageCanSystemSleep) allow(id);       // idle sleep: allowed, jobs are paused on "will sleep"
  else if (type == kIOMessageSystemWillSleep) {
    u::log("INFO", "will sleep: pausing the Mac's jobs");
    auto done = std::make_shared<bool>(false);
    auto once = [done, id] { if (*done) return; *done = true; allow(id); u::log("INFO", "sleep allowed"); };
    loop::after(22, once, 0);
    power->will_sleep(once);
  } else if (type == kIOMessageSystemHasPoweredOn) { u::log("INFO", "woke up"); power->woke(); }
}
#pragma pack(4)
struct Notice {                                          // OSNotificationHeader64 with an IOServiceInterestContent64 in it
  mach_msg_header_t h; mach_msg_body_t body; mach_msg_port_descriptor_t service;
  uint32_t size, kind; uint64_t reference[8]; uint32_t type; uint64_t arg;
};
#pragma pack()
static_assert(sizeof(Notice) == 124 && offsetof(Notice, type) == 112);
bool receive(Port port, Notice& n) {                     // -> a notice of the service was waiting
  union { mach_msg_header_t h; Notice n; char b[1024]; } m{};
  if (mach_msg(&m.h, MACH_RCV_MSG | MACH_RCV_TIMEOUT, 0, sizeof m, port, 0, MACH_PORT_NULL)) return false;
  n = m.n;
  bool ok = m.h.msgh_id == kOSNotificationMessageID && m.h.msgh_size >= sizeof(Notice) && (m.h.msgh_bits & MACH_MSGH_BITS_COMPLEX) &&
            m.n.body.msgh_descriptor_count == 1 && m.n.kind == kIOServiceMessageNotificationType;
  mach_msg_destroy(&m.h);                                // (it carries a right to the service)
  return ok;
}
void power_event(loop::Source*, const kevent64_s&) { Notice n; if (receive(power->port, n)) power_message(n.type, n.arg); }
}  // namespace

// CoreFoundation for re.cpp, which asks it about characters beyond Latin-1 only: nothing links it, the first such character loads it.
// (The linker's own way, -delay_framework, costs a page even when it is never needed.)
#define LATE_AS(real, type, name, params, args) \
  type name params { static auto late = (decltype(&real))dlsym(dlopen("/System/Library/Frameworks/CoreFoundation.framework/CoreFoundation", RTLD_LAZY), #real); return late args; }
#define LATE(type, name, params, args) extern "C" LATE_AS(name, type, name, params, args)
// Every text has a dash, a bullet or an arrow: in these blocks there are no letters, marks or digits, so they need no framework.
static bool symbol(UTF32Char c) {
  return (c >= 0x2000 && c < 0x2070) || (c >= 0x2190 && c < 0x2460) || (c >= 0x2500 && c < 0x2776) || (c >= 0x2794 && c < 0x2C00) || (c >= 0x1F10D && c < 0x1FBF0);
}
LATE_AS(CFCharacterSetGetPredefined, static CFCharacterSetRef, late_set, (CFCharacterSetPredefinedSet s), (s))
LATE_AS(CFCharacterSetIsLongCharacterMember, static Boolean, late_member, (CFCharacterSetRef s, UTF32Char c), (s, c))
extern "C" CFCharacterSetRef CFCharacterSetGetPredefined(CFCharacterSetPredefinedSet s) { return (CFCharacterSetRef)s; }      // (only its number, for the next one)
extern "C" Boolean CFCharacterSetIsLongCharacterMember(CFCharacterSetRef s, UTF32Char c) { return !symbol(c) && late_member(late_set((CFCharacterSetPredefinedSet)(CFIndex)s), c); }
LATE(void, CFRelease, (CFTypeRef o), (o))
LATE(void, CFStringAppendCharacters, (CFMutableStringRef s, const UniChar* c, CFIndex n), (s, c, n))
LATE(CFMutableStringRef, CFStringCreateMutable, (CFAllocatorRef a, CFIndex n), (a, n))
LATE(void, CFStringFold, (CFMutableStringRef s, CFStringCompareFlags f, CFLocaleRef l), (s, f, l))
LATE(CFIndex, CFStringGetBytes, (CFStringRef s, CFRange r, CFStringEncoding e, UInt8 loss, Boolean ext, UInt8* b, CFIndex max, CFIndex* used), (s, r, e, loss, ext, b, max, used))
LATE(CFIndex, CFStringGetLength, (CFStringRef s), (s))
LATE(void, CFStringLowercase, (CFMutableStringRef s, CFLocaleRef l), (s, l))
#undef LATE
#undef LATE_AS

namespace sys {
V test_sample;
// A number that could not be read is not 0: "0 GB free" would make the guard stop jobs, "no swap in use" would become its new baseline.
// Without a sample nothing is judged, as in Python: the tick logs it, and the next one asks again.
static void got(bool ok, const char* what) { if (!ok) throw std::runtime_error(str("the Mac's ") + what + " could not be read"); }
void prime() { cpu_percent(); }
V sample(bool gpu_fast) {
  if (!test_sample.is_null()) { V s = test_sample.copy(); s.set("ts", u::now()); return s; }
  static uint64_t total = 0; static int cores = 0;       // (these never change)
  vm_statistics64_data_t vm{}; mach_msg_type_number_t n = HOST_VM_INFO64_COUNT; int level = 1; xsw_usage sw{};
  static mach_port_t host = mach_host_self();
  got(total || (sysctl_value("hw.memsize", total) && total), "memory size");
  got(cores || (sysctl_value("hw.logicalcpu", cores) && cores > 0), "number of cores");
  got(!host_statistics64(host, HOST_VM_INFO64, (host_info64_t)&vm, &n), "free memory");
  uint64_t avail = ((uint64_t)vm.inactive_count + vm.free_count) * vm_kernel_page_size;
  got(sysctl_value("vm.swapusage", sw), "swap use");
  if (!sysctl_value("kern.memorystatus_vm_pressure_level", level)) level = 1;
  double cpu = cpu_percent();
  got(cpu >= 0, "CPU use");
  return V::obj({{"cpu_pct", cpu}, {"cores", cores},
                 {"ram_total_gb", round_nd(total / 1073741824.0, 2)}, {"ram_available_gb", round_nd(avail / 1073741824.0, 2)},
                 {"ram_used_pct", round_nd(((double)total - (double)avail) / total * 100, 1)},
                 {"pressure", level == 4 ? "critical" : level == 2 ? "warn" : "normal"},
                 {"swap_used_mb", round_nd(sw.xsu_used / 1048576.0, 1)}, {"swap_total_mb", round_nd(sw.xsu_total / 1048576.0, 1)},
                 {"gpu_pct", gpu_pct(gpu_fast ? 0 : 6)}, {"ts", u::now()}});
}
V fan_sample() {
  smc_ready();
  V fans = V::arr();
  for (int i = 0; i < smc.count; i++) {                  // a fan whose keys can't be read this time is left out
    double r, lo, hi; Key4* k = &smc.keys[1 + i * 3];
    if (smc.conn && read_num(k[0], r) && read_num(k[1], lo) && read_num(k[2], hi))
      fans.push(V::obj({{"rpm", (long long)std::round(r)}, {"min", (long long)std::round(lo)}, {"max", (long long)std::round(hi)}}));
  }
  bool ok = smc.conn && smc.count >= 0;
  V s = V::obj({{"ts", std::round(u::now().d() * 10) / 10}, {"fans", fans}, {"thermal", thermal()},
                {"ok", ok && (int)fans.size() == smc.count}, {"fans_known", std::max(smc.count, 0)}});
  if (!smc.conn) s.set("error", "smc unavailable");
  double t = uptime();
  if (ok) smc.failing_since = -1;
  else if (smc.failing_since < 0) smc.failing_since = t;
  else if (t - smc.failing_since >= FAIL_RESET) {        // (where fanwatch exits, and a fresh one is started)
    u::log("WARNING", "SMC unavailable for 300 s; starting over");
    if (smc.conn) IO(close(smc.conn));
    smc = SMC();
  }
  return s;
}
double rss_mb() {
  rusage_info_v4 r{};
  return proc_pid_rusage(getpid(), RUSAGE_INFO_V4, (rusage_info_t*)&r) ? 0 : r.ri_phys_footprint / 1048576.0;
}
void relieve() { malloc_zone_pressure_relief(nullptr, 0); }
static void power_start() {
  if ((power->root || power_open(power->port, power->root)) && loop::ctl(power, power->port, EVFILT_MACHPORT, EV_ADD)) return;
  static bool said = false;
  if (!said) u::log("ERROR", "sleep and wake notifications are not available; asking again every minute");
  said = true;
  loop::after(60, power_start);
}
void watch_power(std::function<void(std::function<void()>)> will_sleep, std::function<void()> woke) {
  if (power) return;
  power = new Power; power->fn = power_event; power->will_sleep = std::move(will_sleep); power->woke = std::move(woke);
  power_start();
}
int io_check() {
  alarm(5);                                              // (whatever hangs has failed)
  Port port = 0, root = 0;
  if (!power_open(port, root)) return 1;                 // every Mac has a power domain, not every one a GPU or an SMC to read
  if (Port gpu = service("IOAccelerator")) { str s; if (direct::property(gpu, "PerformanceStatistics", s) || number_in(s, "Device Utilization %").is_null()) return 2; }
  double n;
  smc_ready();
  if (smc.conn && smc.count < 0 && !read_num(smc.keys[0], n)) return 3;
  return 0;
}
void use_framework() { with_framework = true; }
}  // namespace sys
