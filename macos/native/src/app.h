// The application on top of the event loop (app.py). Implemented in app.cpp; called by main.cpp / http.cpp.
#pragma once
#include "core.h"
#include "loop.h"
void app_start(Core& core);                        // startup() of app.py: grace, on_startup, housekeeping, event, loops
void app_handle(std::shared_ptr<Req> req, Res res);   // every request, after http.cpp has parsed it completely (body <= 2 MB, see app.py body())
void app_stopping();                               // SIGTERM/SIGINT: request_shutdown + _on_stopping + heat_stop: streams end, everything slowed is let go
bool app_idle();                                   // nothing that needs this process: no unfinished unarchived job on the Mac or in the cloud, no
                                                   // granted/queued lease, no SSE client, nothing throttled/frozen/stopped, no pending spawn/relay work,
                                                   // guard not tripped, no request in the last 60 s -> main may exit (launchd restarts on demand)
double app_next_due();                             // seconds until something timed needs the process although it is idle (session heartbeat expiry,
                                                   // hourly housekeeping...), or a negative number for "nothing"; only informative

// ------------------------------------------------------------------ between app.cpp, state.cpp and relay.cpp
extern bool app_running;                           // the background loops run by themselves (false: /_test "auto": false, or stopping)
namespace state {                                  // state.cpp: long answers and live feeds
void watch(Core& c);                               // counts the writes per table from here on (one by another program counts for every table)
uint32_t jobs_written(); uint32_t leases_written();
void send_all(Core& c, Res res, bool compact);     // GET /state
void send_part(Core& c, Res res, const char* key); // one list of the full state: "sessions", "tabs", "jobs"
void send_rows(Core& c, Res res, const str& sql, const Args& args);
V tab(Core& c, const str& tid);                    // one tab as in the state, or None
void open(Core& c, Res res, bool compact, bool delta, bool menu);     // GET /stream
void changed();                                    // after anything that may have set core.dirty
void tick(const V& sys);                           // the numbers of every sample, for whoever listens
size_t listeners(bool menus_too);
void close_all();
}  // namespace state
namespace relay {                                  // relay.cpp: the public site and its control relay
void start(Core& c);
void push(bool force_mac, std::function<void(bool)> done);            // relay_push(); done may be null
void publish(std::function<void(V)> done);         // publish_now(manual=True) -> {ok, ..., status}
void kick();                                       // loop_relay: after anything that may have marked a cloud job
void slow_step(std::function<void()> then);       // the relay's part of loop_slow, every 5 s or less often; `then` runs after it
bool wanted();                                     // cloud jobs depend on this process (heartbeat, drains) and a site is configured
bool busy();                                       // a request is on its way or waits for its turn
}  // namespace relay
