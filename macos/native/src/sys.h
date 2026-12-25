// The Mac: load, memory, swap, pressure, GPU, fans, sleep/wake. Port of sysmon.py, fanwatch.swift and sleepwatch.swift,
// in this process (no helper programs). Implemented in sys.cpp.
#pragma once
#include "v.h"
namespace sys {
V sample(bool gpu_fast = false);                   // sysmon.sample(): same keys, same rounding
void prime();                                      // cpu_pct counts from here (psutil does this when it is imported)
extern V test_sample;                              // /_test: when not None, sample() returns a copy of it with "ts" = now()
V fan_sample();                                    // what one fanwatch line parses to: {"ts","fans":[..],"thermal","ok","fans_known"[,"error"]}
double rss_mb();                                   // this process: phys footprint in MB
// Power notifications on the event loop. will_sleep must call allow() (at once if nothing has to be saved; it is done for
// it after 22 s, like in sleepwatch.swift: the Mac sleeps after 30 s whatever happens).
void watch_power(std::function<void(std::function<void()> allow)> will_sleep, std::function<void()> woke);
int io_check();                                    // "mlpd --check-io": tries every way of asking IOKit that is used here, -> 0 when all work. May well end in a kill
void use_framework();                              // ...it did: IOKit.framework from now on
void relieve();                                    // give freed heap pages back to the system (after building something big)
}  // namespace sys
namespace heap {                                   // sys.heap.cpp
bool install();                                    // malloc() uses this program's own heap from here on; false: it does not
double trim();                                     // free pages go back to the system, if the last time is half a second ago; -> seconds until then, 0: done
}  // namespace heap
