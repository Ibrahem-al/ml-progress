// The process's heap. libmalloc spreads a few hundred small blocks over 300 KB of pages; this one keeps them side by side: always
// the lowest free place, no headers, 16 bytes of granularity, and pages that become free go back when the loop has nothing to do.
// It is a malloc zone like any other, put in front of libmalloc's own: free() asks each zone whose block it is, so everything
// malloc() gave out before, and what this heap passes on (odd alignments, or when it is full), stays with libmalloc.
#include "sys.h"
#include <algorithm>
#include <cstring>
#include <mach/mach.h>
#include <malloc/malloc.h>
#include <os/lock.h>
#include <pthread.h>
#include <sys/mman.h>

namespace {
// A chunk has a map, two bits for every 16 bytes (in use; first of its block), and then the blocks. All zero is all free.
// The arena is one chunk of 256 KB, enough while nothing happens, and 200 of 512 KB. Before it come up to 4 scraps: the unused rest of
// pages that are in memory anyway.
constexpr uint32_t UNIT = 16, PAGE = 16384, FIRST = 256 << 10, SIZE = 512 << 10, SCRAPS = 4, CHUNKS = SCRAPS + 201, BIGS = 32;
constexpr size_t MOST = 64 << 10, ARENA = FIRST + (size_t)(CHUNKS - SCRAPS - 1) * SIZE;
constexpr int KINDS = 48;                                // sizes in units: 1..16, then four steps to each power of two (20, 24, 28, 32, 40 ... 4096)
constexpr int TAG = VM_MAKE_TAG(VM_MEMORY_APPLICATION_SPECIFIC_1);
template <uint32_t N> struct Rest { uint64_t map[N / UNIT / 64 * 2]; uint16_t from[KINDS]; };         // from: no free place for this kind before here
Rest<FIRST> first;                                       // the program's own data page has room for the first chunk's. The others' are at their start
uint16_t scrap_from[SCRAPS][KINDS];
uint16_t used[CHUNKS];                                   // units
uint16_t longest[CHUNKS];                                // no free place in the chunk is longer than this
uint32_t held[CHUNKS];                                   // pages with memory behind them (bits)
struct Scrap { char* at; uint32_t units; bool large; } scraps[SCRAPS];
uint8_t begin[KINDS];                                    // no free place for this kind in the chunks before this one
struct Big { char* at; size_t size; } bigs[BIGS];        // more than 64 KB: mapped one by one
uint32_t top = 0, big_top = 0;                           // how many of the chunks, of the big ones, have been in use so far
bool slack = false;                                      // something was freed since the last trim
char* base = nullptr;
malloc_zone_t* old = nullptr;
os_unfair_lock lock = OS_UNFAIR_LOCK_INIT;
struct Lock { Lock() { os_unfair_lock_lock(&lock); } ~Lock() { os_unfair_lock_unlock(&lock); } };

struct Map { char* at; uint32_t units, first; uint64_t *busy, *head; uint16_t* from; };      // first: the unit after the map
Map map_of(uint32_t c) {
  if (c < SCRAPS) {
    uint32_t words = (scraps[c].units + 63) / 64; auto* m = (uint64_t*)scraps[c].at;
    return {scraps[c].at, scraps[c].units, words, m, m + words, scrap_from[c]};
  }
  if (c == SCRAPS) return {base, FIRST / UNIT, 0, first.map, first.map + FIRST / UNIT / 64, first.from};
  char* at = base + FIRST + (size_t)(c - SCRAPS - 1) * SIZE;
  auto* r = (Rest<SIZE>*)at;
  return {at, SIZE / UNIT, sizeof(Rest<SIZE>) / UNIT, r->map, r->map + SIZE / UNIT / 64, r->from};
}
static_assert(sizeof(Rest<SIZE>) % UNIT == 0 && SIZE / UNIT < 1 << 16 && CHUNKS < 1 << 8);           // (the types of the hints)
// Small blocks go to the lowest free place. Large ones start further up in the first chunk: most of them are gone soon, and the small
// ones that stay would otherwise be strewn between them. So there are two classes of kinds that do not share their hints.
constexpr uint32_t LARGE = 32, LARGE_FROM = 3 * PAGE / UNIT + 256;
constexpr int kind(uint32_t n) {
  if (n <= 16) return (int)n - 1;
  int b = 31 - __builtin_clz(n - 1);
  return 16 + (b - 4) * 4 + (int)((n - 1) >> (b - 2) & 3);
}
constexpr uint32_t least(int k) { return k < 16 ? k + 1 : ((4u + (k - 16) % 4) << ((k - 16) / 4 + 2)) + 1; }
constexpr int LARGE_KIND = kind(LARGE + 1);
static_assert(kind(MOST / UNIT) == KINDS - 1 && least(LARGE_KIND) == LARGE + 1 && kind(least(30)) == 30 && kind(least(30) - 1) == 29);
uint32_t lowest(uint32_t c, const Map& m, int k) { return c == SCRAPS && k >= LARGE_KIND ? LARGE_FROM : m.first; }
// Within a class a hint is never above that of a larger kind, so the first one that need not change ends these loops.
template <class T> void lower(T* hint, int k, int end, uint32_t v) { for (; k >= end && hint[k] > v; k--) hint[k] = (T)v; }
template <class T> void raise(T* hint, int k, int end, uint32_t v) { for (; k < end && hint[k] < v; k++) hint[k] = (T)v; }
uint32_t next(const uint64_t* w, uint32_t i, uint32_t end, uint64_t flip) {      // the first bit from i on that is 1 (flip 0) or 0 (flip ~0)
  while (i < end) {
    uint64_t x = (w[i / 64] ^ flip) >> (i % 64);
    if (x) return std::min(end, i + (uint32_t)__builtin_ctzll(x));
    i = (i | 63) + 1;
  }
  return end;
}
uint32_t back(const uint64_t* w, uint32_t i, uint32_t start) {                    // the start of the run of 0 that ends before i
  while (i > start) {
    uint32_t k = (i - 1) % 64;
    uint64_t x = w[(i - 1) / 64] << (63 - k);
    if (x) return std::max(start, i - (uint32_t)__builtin_clzll(x));
    i -= k + 1;
  }
  return start;
}
void mark(uint64_t* w, uint32_t a, uint32_t b, bool on) {
  while (a < b) {
    uint32_t n = std::min(b - a, 64 - a % 64);
    uint64_t m = (n == 64 ? ~0ull : (1ull << n) - 1) << (a % 64);
    if (on) w[a / 64] |= m; else w[a / 64] &= ~m;
    a += n;
  }
}
void hold(uint32_t c, uint32_t a, uint32_t b) {          // units a..b are about to be written
  if (c < SCRAPS || a == b) return;
  for (uint32_t p = a * UNIT / PAGE; p <= (b * UNIT - 1) / PAGE; p++) if (!(held[c] >> p & 1)) {
    madvise(map_of(c).at + p * PAGE, PAGE, MADV_FREE_REUSE);
    held[c] |= 1u << p;
  }
}
uint32_t find(const Map& m, uint32_t i, uint32_t n) {     // the first free place for n from i on; m.units: none
  if (n > 64) {
    for (i = next(m.busy, i, m.units, ~0ull); i + n <= m.units;) {
      uint32_t e = next(m.busy, i, i + n, 0);
      if (e == i + n) return i;
      i = next(m.busy, e, m.units, ~0ull);
    }
    return m.units;
  }
  uint32_t words = (m.units + 63) / 64;
  uint64_t skip = ~0ull << (i % 64);
  for (uint32_t w = i / 64; w < words; w++, skip = ~0ull) {              // all the places in a word at once: a bit stays when the n - 1 after it are free too
    uint64_t lo = ~m.busy[w] & skip;
    if (!lo) continue;
    auto r = (unsigned __int128)(w + 1 < words ? ~m.busy[w + 1] : 0) << 64 | lo;
    for (uint32_t k = 1; k < n && r;) { uint32_t s = std::min(k, n - k); r &= r >> s; k += s; }
    if ((uint64_t)r) return w * 64 + (uint32_t)__builtin_ctzll((uint64_t)r);
  }
  return m.units;
}
void* take(uint32_t n) {
  int k = kind(n), end = n > LARGE ? KINDS : LARGE_KIND, sure = n == least(k) ? k : k + 1;     // sure: what does not fit n fits none of these either
  for (uint32_t c = begin[k]; c < CHUNKS; c++) {
    if (used[c] ? n > longest[c] : c < SCRAPS && n > scraps[c].units) continue;
    if (c < SCRAPS && (n > LARGE) != scraps[c].large) continue;
    Map m = map_of(c);
    if (!used[c]) {                                      // new, or empty since
      hold(c, 0, m.first);
      memset(m.busy, 0, (m.units + 63) / 64 * 16);
      mark(m.busy, m.units, (m.units + 63) & ~63u, true);
      for (int j = 0; j < KINDS; j++) m.from[j] = (uint16_t)lowest(c, m, j);
      longest[c] = (uint16_t)m.units;
      top = std::max(top, c + 1);
    }
    uint32_t i = m.from[k] < m.units ? find(m, m.from[k], n) : m.units;
    raise(m.from, sure, end, i);
    if (i == m.units) { longest[c] = (uint16_t)(n - 1); continue; }
    raise(begin, sure, end, c);
    hold(c, i, i + n);
    mark(m.busy, i, i + n, true);
    m.head[i / 64] |= 1ull << (i % 64);
    used[c] += n;
    return m.at + i * UNIT;
  }
  raise(begin, sure, end, CHUNKS);
  return nullptr;
}
uint32_t chunk_of(const void* p) {                       // CHUNKS: in none
  if (size_t at = (uintptr_t)p - (uintptr_t)base; at < ARENA) return at < FIRST ? SCRAPS : SCRAPS + 1 + (uint32_t)((at - FIRST) / SIZE);
  for (uint32_t c = 0; c < SCRAPS; c++) if ((uintptr_t)p - (uintptr_t)scraps[c].at < scraps[c].units * UNIT) return c;
  return CHUNKS;
}
struct Place { uint32_t c, a, b; };                      // chunk, first unit, unit after the last; a == b: no block starts at p
Place place(const void* p, uint32_t c) {
  Map m = map_of(c);
  size_t at = (const char*)p - m.at; uint32_t a = (uint32_t)(at / UNIT);
  if (at % UNIT || !used[c] || a < m.first || !(m.head[a / 64] >> (a % 64) & 1)) return {c, 0, 0};
  for (uint32_t i = a + 1; i < m.units; i = (i | 63) + 1) {                // up to a unit that is free or the first of another block
    uint64_t x = (~m.busy[i / 64] | m.head[i / 64]) >> (i % 64);
    if (x) return {c, a, std::min(m.units, i + (uint32_t)__builtin_ctzll(x))};
  }
  return {c, a, m.units};
}
void drop(const Place& p) {
  Map m = map_of(p.c);
  mark(m.busy, p.a, p.b, false);
  m.head[p.a / 64] &= ~(1ull << (p.a % 64));
  used[p.c] -= p.b - p.a;
  slack = true;
  // The free place it is part of now. It is not followed further than the largest block: what is free that far is in the hints already.
  constexpr uint32_t FAR = MOST / UNIT;
  uint32_t a = back(m.busy, p.a, p.a > m.first + FAR ? p.a - FAR : m.first), b = next(m.busy, p.b, std::min(m.units, p.b + FAR), 0);
  longest[p.c] = std::max(longest[p.c], (uint16_t)(b - a));
  auto hints = [&](uint32_t from, int end, int first) {
    if (from >= b) return;
    int k = std::min(kind(std::min<uint32_t>(b - from, MOST / UNIT)), end - 1);
    lower(m.from, k, first, from); lower(begin, k, first, p.c);
  };
  if (p.c >= SCRAPS || !scraps[p.c].large) hints(a, LARGE_KIND, 0);
  if (p.c >= SCRAPS || scraps[p.c].large) hints(std::max(a, lowest(p.c, m, KINDS - 1)), KINDS, LARGE_KIND);
}
uint32_t units(size_t n) { return n ? (uint32_t)((n + UNIT - 1) / UNIT) : 1; }

size_t pages(size_t n) { return (n + PAGE - 1) & ~(size_t)(PAGE - 1); }
bool aligned(const void* p) { return (uintptr_t)p % PAGE == 0; }           // (every big one is, hardly anything else: saves the lock)
Big* big_at(const void* p) {
  for (uint32_t i = 0; i < big_top; i++) if (bigs[i].at == p) return &bigs[i];
  return nullptr;
}
void* take_big(size_t n) {                               // (all zero)
  if (n > SIZE_MAX / 2) return nullptr;
  for (uint32_t i = 0; i < BIGS; i++) if (!bigs[i].at) {
    void* p = mmap(nullptr, pages(n), PROT_READ | PROT_WRITE, MAP_PRIVATE | MAP_ANON, TAG, 0);
    if (p == MAP_FAILED) return nullptr;
    bigs[i] = {(char*)p, pages(n)};
    big_top = std::max(big_top, i + 1);
    return p;
  }
  return nullptr;
}

size_t z_size(malloc_zone_t*, const void* p) {
  uint32_t c = chunk_of(p);
  if (c == CHUNKS && !aligned(p)) return 0;
  Lock l;
  if (c == CHUNKS) { Big* b = big_at(p); return b ? b->size : 0; }
  Place x = place(p, c);
  return (size_t)(x.b - x.a) * UNIT;
}
void* z_malloc(malloc_zone_t*, size_t n) {
  { Lock l; if (void* p = n <= MOST ? take(units(n)) : take_big(n)) return p; }
  return old->malloc(old, n);
}
void* z_calloc(malloc_zone_t* z, size_t a, size_t b) {
  size_t n;
  if (__builtin_mul_overflow(a, b, &n)) return nullptr;
  if (n > MOST) { { Lock l; if (void* p = take_big(n)) return p; } return old->calloc(old, a, b); }
  void* p = z_malloc(z, n);
  if (p) memset(p, 0, n);
  return p;
}
void z_free(malloc_zone_t*, void* p) {
  if (!p) return;
  uint32_t c = chunk_of(p);
  if (c == CHUNKS) {
    Big was{};
    if (aligned(p)) { Lock l; if (Big* b = big_at(p)) { was = *b; *b = {}; } }
    if (was.at) munmap(was.at, was.size); else old->free(old, p);
    return;
  }
  Lock l;
  Place x = place(p, c);
  if (x.a == x.b) __builtin_trap();                      // not a block, or freed twice
  drop(x);
}
void* z_realloc(malloc_zone_t* z, void* p, size_t n) {
  if (!p) return z_malloc(z, n);
  size_t was = 0;
  uint32_t c = chunk_of(p);
  if (c < CHUNKS) {
    Lock l;
    Place x = place(p, c);
    if (x.a == x.b) __builtin_trap();
    was = (size_t)(x.b - x.a) * UNIT;
    uint32_t e = x.a + units(std::min(n, MOST));
    if (n <= MOST && e <= x.b && (x.b - x.a <= LARGE || e - x.a > LARGE)) {           // (what was large and is small now moves to the small ones)
      if (e < x.b) drop({c, e, x.b});
      return p;
    }
    Map m = map_of(c);
    if (n <= MOST && e > x.b && e <= m.units && next(m.busy, x.b, e, 0) == e) { hold(c, x.b, e); mark(m.busy, x.b, e, true); used[c] += e - x.b; return p; }
  } else if (aligned(p)) {
    Lock l;
    if (Big* b = big_at(p)) { was = b->size; if (n > MOST && pages(n) == was) return p; }
  }
  if (!was) was = old->size(old, p);
  void* q = z_malloc(z, n);
  if (!q) return nullptr;
  memcpy(q, p, std::min(was, n));
  z_free(z, p);
  return q;
}
void* z_valloc(malloc_zone_t*, size_t n) { return old->valloc(old, n); }
void* z_memalign(malloc_zone_t* z, size_t align, size_t n) { return align <= UNIT ? z_malloc(z, n) : old->memalign(old, align, n); }
void z_free_sized(malloc_zone_t* z, void* p, size_t n) {  // free() comes here, with what z_size() has just said
  uint32_t c = chunk_of(p);
  if (c == CHUNKS) return z_free(z, p);
  Lock l;
  Map m = map_of(c);
  uint32_t a = (uint32_t)(((char*)p - m.at) / UNIT), b = a + units(n);
  bool whole = b <= m.units && (m.head[a / 64] >> (a % 64) & 1) && (b == m.units || !(m.busy[b / 64] >> (b % 64) & 1) || (m.head[b / 64] >> (b % 64) & 1));
  Place x = whole ? Place{c, a, b} : place(p, c);
  if (x.a == x.b) __builtin_trap();
  drop(x);
}
void z_destroy(malloc_zone_t*) {}
unsigned z_batch_malloc(malloc_zone_t* z, size_t n, void** out, unsigned count) { unsigned i = 0; while (i < count && (out[i] = z_malloc(z, n))) i++; return i; }
void z_batch_free(malloc_zone_t* z, void** p, unsigned count) { for (unsigned i = 0; i < count; i++) z_free(z, p[i]); }
size_t z_relief(malloc_zone_t*, size_t) { heap::trim(); return 0; }
boolean_t z_claimed(malloc_zone_t* z, void* p) { return z_size(z, p) != 0; }

kern_return_t i_enumerate(task_t, void*, unsigned, vm_address_t, memory_reader_t, vm_range_recorder_t) { return KERN_SUCCESS; }      // (the analysis tools see nothing of it)
size_t i_good_size(malloc_zone_t*, size_t n) { return n <= MOST ? (size_t)units(n) * UNIT : pages(n); }
boolean_t i_check(malloc_zone_t*) { return true; }
void i_print(malloc_zone_t*, boolean_t) {}
void i_log(malloc_zone_t*, void*) {}
void i_lock(malloc_zone_t*) { os_unfair_lock_lock(&lock); }
void i_unlock(malloc_zone_t*) { os_unfair_lock_unlock(&lock); }
boolean_t i_locked(malloc_zone_t*) { bool free = os_unfair_lock_trylock(&lock); if (free) os_unfair_lock_unlock(&lock); return !free; }
void i_reinit(malloc_zone_t*) { lock = OS_UNFAIR_LOCK_INIT; }
void i_statistics(malloc_zone_t*, malloc_statistics_t* s) {
  *s = {};
  for (uint32_t c = 0; c < CHUNKS; c++) { s->size_in_use += used[c] * UNIT; s->size_allocated += __builtin_popcount(held[c]) * PAGE; }
  for (auto& b : bigs) { s->size_in_use += b.size; s->size_allocated += b.size; }
  s->max_size_in_use = s->size_in_use;
}
malloc_introspection_t introspect;
malloc_zone_t zone;

// Parts of pages that are in memory whatever happens become the first chunks: what follows the program's data in its last page, and
// blocks of libmalloc's in the pages it has already begun (it does not get them back).
extern "C" char data_end[] __asm("section$end$__DATA$__bss"), common_end[] __asm("section$end$__DATA$__common");
void scrap(char* a, char* b, bool large) {
  a = (char*)(((uintptr_t)a + UNIT - 1) & ~(uintptr_t)(UNIT - 1));
  if (b < a + 1024) return;
  for (auto& s : scraps) if (!s.at) { s = {a, (uint32_t)((b - a) / UNIT), large}; return; }
}
void find_scraps() {
  auto left = [](const char* p) { return PAGE - (uintptr_t)p % PAGE; };                 // to the end of p's page
  auto block = [](size_t n) { return (char*)old->malloc(old, n); };
  char* a = std::max<char*>(data_end, common_end);
  scrap(a, a + left(a) % PAGE, false);
  a = block(8192);                                       // libmalloc's first blocks of all sizes stand in one page
  if (!a) return;
  if (left(a) >= 8192) {
    char* b = a + 8192;
    for (size_t n = 4096; n >= 64; n /= 2) if (left(b) % PAGE >= n && block(n) == b) b += n;
    scrap(a, b, true);                                   // (the database's first blocks fill it)
  }
  char *from = nullptr, *to = nullptr;                   // after some of those, the small sizes get pages of their own: the one of the 64-byte blocks exists
  for (int i = 0; i < 400; i++) {
    char* p = block(64);
    if ((uintptr_t)p - (uintptr_t)a + (1 << 20) < 2 << 20) continue;
    if (!from) from = to = p;
    if (!p || p != to) break;
    to += 64;
    if (left(to) % PAGE <= 1024) break;                  // (the rest is for the system's libraries, or they start another page)
  }
  if (from) scrap(from, to, false);
}

// The stack below this function: new, empty memory in the place of pages that something deep has left behind.
__attribute__((noinline)) void trim_stack() {
  static char* const bottom = (char*)pthread_get_stackaddr_np(pthread_self()) - pthread_get_stacksize_np(pthread_self());
  char* end = (char*)(((uintptr_t)__builtin_frame_address(0) - 4096) & ~(uintptr_t)(PAGE - 1));       // (4 KB: this frame, and mmap()'s)
  if (end > bottom) mmap(bottom, end - bottom, PROT_READ | PROT_WRITE, MAP_FIXED | MAP_PRIVATE | MAP_ANON, VM_MAKE_TAG(VM_MEMORY_STACK), 0);
}
}  // namespace

namespace heap {
double trim() {
  static uint64_t last = 0;
  uint64_t now = clock_gettime_nsec_np(CLOCK_UPTIME_RAW), next_time = last + 500'000'000;
  if (last && now < next_time) return (double)(next_time - now) * 1e-9;
  last = now;
  trim_stack();
  if (!slack) return 0;
  Lock l;
  slack = false;
  for (uint32_t c = SCRAPS; c < top; c++) {
    Map m = map_of(c);
    constexpr uint32_t N = PAGE / UNIT;
    for (uint32_t p = 0; p < m.units / N; p++) {
      if (!(held[c] >> p & 1) || (used[c] && (p * N < m.first || next(m.busy, p * N, (p + 1) * N, 0) != (p + 1) * N))) continue;
      if (!madvise(m.at + p * PAGE, PAGE, MADV_FREE_REUSABLE)) held[c] &= ~(1u << p);
    }
  }
  return 0;
}
bool install() {
  void* at = mmap(nullptr, ARENA, PROT_READ | PROT_WRITE, MAP_PRIVATE | MAP_ANON | MAP_NORESERVE, TAG, 0);
  if (at == MAP_FAILED) return false;
  vm_address_t* zones = nullptr; unsigned n = 0;
  if (malloc_get_all_zones(mach_task_self(), nullptr, &zones, &n) || !n) return false;
  old = (malloc_zone_t*)zones[0];
  base = (char*)at;
  memset(held, 0xff, sizeof held);                       // (fresh memory: nothing has to be asked back)
  find_scraps();
  introspect.enumerator = i_enumerate; introspect.good_size = i_good_size; introspect.check = i_check; introspect.print = i_print; introspect.log = i_log;
  introspect.force_lock = i_lock; introspect.force_unlock = i_unlock; introspect.statistics = i_statistics; introspect.zone_locked = i_locked; introspect.reinit_lock = i_reinit;
  zone.size = z_size; zone.malloc = z_malloc; zone.calloc = z_calloc; zone.valloc = z_valloc; zone.free = z_free; zone.realloc = z_realloc; zone.destroy = z_destroy;
  zone.batch_malloc = z_batch_malloc; zone.batch_free = z_batch_free; zone.introspect = &introspect; zone.version = 10; zone.memalign = z_memalign;
  zone.free_definite_size = z_free_sized; zone.pressure_relief = z_relief; zone.claimed_address = z_claimed; zone.zone_name = "mlpd";
  malloc_zone_register(&zone);
  malloc_zone_unregister(old);                           // the first zone in the list is the one malloc() asks: out and in again puts it behind this one
  malloc_zone_register(old);
  zones = nullptr;
  return !malloc_get_all_zones(mach_task_self(), nullptr, &zones, &n) && n && (malloc_zone_t*)zones[0] == &zone;
}
}  // namespace heap
