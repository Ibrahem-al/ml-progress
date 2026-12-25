// ML Progress in the menu bar: a small ring and the percentage of the running job, the jobs in a menu on click.
//
// Where the numbers come from, cheapest way first:
//  - mlpd (the native coordinator) pushes them: GET /stream?view=menu. That stream keeps mlpd alive, so it is closed when nothing is
//    active; from then on a write to its database (a kernel event on state.db-wal, no polling) says when to look again.
//  - the Python coordinator has no such stream (its own would send 1 MB frames): GET /jobs?state=... every 5 s, every 20 s at rest.
// Everything runs on the main thread. Nothing is animated, and the bar is touched only when what it shows changes.
#import <AppKit/AppKit.h>
#import <ServiceManagement/ServiceManagement.h>
#include <arpa/inet.h>
#include <dlfcn.h>
#include <fcntl.h>
#include <mach/mach.h>
#include <malloc/malloc.h>
#include <netinet/tcp.h>
#include <sys/socket.h>
#include <sys/stat.h>

static const int MAX_JOBS = 12;
static const double RUNNING_S = 5, REST_S = 20, LINGER_S = 10, SILENT_S = 45, PROBE_S = 60;
static int port = 7777;
static NSString *wal;                      // the database's write-ahead log; nil: unknown (a test server elsewhere)

#ifndef NOW                                // (tests/menubar_check.m has a clock of its own)
#define NOW NSDate.date.timeIntervalSince1970
#endif
static double now(void) { return NOW; }
static double mono(void) { return clock_gettime_nsec_np(CLOCK_UPTIME_RAW) * 1e-9; }
static NSString *str(id x) { return [x isKindOfClass:NSString.class] && [x length] ? x : nil; }
static double num(id x) { return [x isKindOfClass:NSNumber.class] ? [x doubleValue] : NAN; }
static int whole(id x) { return [x isKindOfClass:NSNumber.class] ? [x intValue] : 0; }
static NSArray *rowsOf(id x) {
  if (![x isKindOfClass:NSArray.class]) return @[];
  return [x filteredArrayUsingPredicate:[NSPredicate predicateWithBlock:^BOOL(id r, id b) { return [r isKindOfClass:NSDictionary.class]; }]];
}

#pragma mark - HTTP

typedef void (^Reply)(int status, BOOL python, id json);         // status 0: no answer
@interface Ask : NSObject { @public NSString *method, *path; NSData *body; Reply done; BOOL again; } @end
@implementation Ask @end

// One connection to 127.0.0.1, one request after the other. (NSURLSession would do it too, for some megabytes.)
@interface Link : NSObject { @public BOOL keep, busy; void (^piece)(const char *p, size_t n); }     // piece: a stream's bytes as they come
- (void)ask:(NSString *)method path:(NSString *)path body:(NSDictionary *)body done:(Reply)done;
- (void)next;                              // go on with what is asked; without `keep`: hang up when that is nothing
- (void)shut;                              // who asked is not told, only who gave a command
@end
@implementation Link {
  int fd; dispatch_source_t source;
  NSMutableArray<Ask *> *asks;             // the first one is under way when `busy`
  NSMutableData *head, *body;
  BOOL used, begun, chunked, closing, python, digits, sized;      // digits: the size of this chunk has some; sized: and they are over
  int status, part; long long left;        // part of a chunk: 0 its size, 1 its bytes, 2 the line end after them, 3 the end of the answer
}
- (instancetype)init { if ((self = [super init])) { fd = -1; asks = [NSMutableArray new]; } return self; }
- (void)dealloc { [self hangUp]; }

- (void)ask:(NSString *)method path:(NSString *)path body:(NSDictionary *)b done:(Reply)done {
  Ask *a = [Ask new];
  a->method = method; a->path = path; a->done = done;
  a->body = b ? [NSJSONSerialization dataWithJSONObject:b options:0 error:nil] : nil;
  [asks addObject:a];
  [self next];
}
- (void)next {
  if (busy) return;
  Ask *a = asks.firstObject;
  if (!a) { if (!keep) [self hangUp]; return; }
  // The server may be closing a connection that was idle. A question is simply asked again then; a command must not run twice.
  if (![a->method isEqual:@"GET"]) [self hangUp];
  busy = YES; begun = chunked = closing = python = digits = sized = NO; status = part = 0; left = 0;
  head = [NSMutableData new]; body = nil;
  NSMutableData *out = [[NSString stringWithFormat:@"%@ %@ HTTP/1.1\r\nHost: 127.0.0.1:%d\r\nContent-Type: application/json\r\nContent-Length: %lu\r\n\r\n",
                         a->method, a->path, port, (unsigned long)a->body.length] dataUsingEncoding:NSUTF8StringEncoding].mutableCopy;
  if (a->body) [out appendData:a->body];
  if ((fd < 0 && ![self dial]) || write(fd, out.bytes, out.length) != (ssize_t)out.length) [self ended];
}
- (BOOL)dial {
  struct sockaddr_in to = {.sin_len = sizeof to, .sin_family = AF_INET, .sin_port = htons(port), .sin_addr.s_addr = htonl(INADDR_LOOPBACK)};
  int on = 1, wait = 1;                    // (on this Mac a connection is there or refused at once; 1 s if the server's line is full)
  fd = socket(AF_INET, SOCK_STREAM, 0);
  setsockopt(fd, SOL_SOCKET, SO_NOSIGPIPE, &on, sizeof on);
  setsockopt(fd, IPPROTO_TCP, TCP_CONNECTIONTIMEOUT, &wait, sizeof wait);
  if (connect(fd, (struct sockaddr *)&to, sizeof to) || fcntl(fd, F_SETFL, O_NONBLOCK)) { close(fd); fd = -1; return NO; }
  used = NO;
  int f = fd;
  __weak Link *me = self;
  source = dispatch_source_create(DISPATCH_SOURCE_TYPE_READ, f, 0, dispatch_get_main_queue());
  dispatch_source_set_event_handler(source, ^{ @autoreleasepool { Link *l = me; [l readable]; } });
  dispatch_source_set_cancel_handler(source, ^{ close(f); });
  dispatch_resume(source);
  return YES;
}
- (void)hangUp { if (source) dispatch_source_cancel(source); source = nil; fd = -1; }
- (void)shut {                             // only who gave a command is told that nobody answers
  NSArray<Ask *> *told = [asks filteredArrayUsingPredicate:[NSPredicate predicateWithBlock:^BOOL(Ask *a, id _) { return ![a->method isEqual:@"GET"]; }]];
  [self hangUp]; [asks removeAllObjects]; busy = NO; head = body = nil;
  if (told.count) [self tell:told];
}
- (void)tell:(NSArray<Ask *> *)all { dispatch_async(dispatch_get_main_queue(), ^{ @autoreleasepool { for (Ask *a in all) a->done(0, NO, nil); } }); }

- (void)readable {
  static char b[16384];
  if (fd < 0) return;
  ssize_t n = read(fd, b, sizeof b);
  if (n < 0 && (errno == EAGAIN || errno == EINTR)) return;
  if (n <= 0) [self ended]; else if (!busy) [self hangUp]; else [self take:b size:n];
}
- (void)take:(const char *)p size:(size_t)n {
  if (!begun) {
    [head appendBytes:p length:n];
    const char *h = head.bytes, *end = memmem(h, head.length, "\r\n\r\n", 4);
    if (!end) { if (head.length > 65536) [self failed]; return; }
    NSString *t = [[NSString alloc] initWithBytes:h length:end - h encoding:NSISOLatin1StringEncoding].lowercaseString;
    begun = YES;
    status = t.length > 12 ? [t substringWithRange:NSMakeRange(9, 3)].intValue : 0;
    left = -1;                             // until the connection ends
    for (NSString *line in [t componentsSeparatedByString:@"\r\n"]) {
      if ([line hasPrefix:@"content-length:"]) left = [line substringFromIndex:15].longLongValue;
      else if ([line hasPrefix:@"transfer-encoding:"]) chunked = [line containsString:@"chunked"];
      else if ([line hasPrefix:@"connection:"]) closing = [line containsString:@"close"];
      else if ([line hasPrefix:@"server:"]) python = [line containsString:@"uvicorn"];
    }
    if (chunked) left = 0;
    NSData *whole = head;                  // (keeps the bytes that follow the headers)
    head = nil;
    p = end + 4; n = whole.length - (p - h);
    if (!chunked && !left) return [self finished];
    if (n) [self bytes:p size:n];
    (void)whole.length;
  } else [self bytes:p size:n];
}
- (void)bytes:(const char *)p size:(size_t)n {
  while (n && busy) {
    if (chunked && part != 1) {            // line by line: "<hex size>\r\n", then after the bytes "\r\n"
      char c = *p++; n--;
      if (part == 0 && !sized && isxdigit(c)) left = left * 16 + (isdigit(c) ? c - '0' : (c | 32) - 'a' + 10), digits = YES;
      else if (part == 0 && !sized) { if (!digits || !strchr("\r; \t", c ?: 'x')) return [self failed]; sized = YES; }      // (what follows the number is no part of it)
      else if (part == 2 && c != '\r' && c != '\n') return [self failed];
      if (left > 1 << 26) return [self failed];
      if (c != '\n') continue;
      digits = sized = NO;
      if (part == 3) return [self finished];
      part = part == 2 ? 0 : left ? 1 : 3;
      continue;
    }
    size_t k = left < 0 ? n : MIN(n, (size_t)left);
    if (piece) piece(p, k);
    else { if (!body) body = [NSMutableData new]; [body appendBytes:p length:k]; if (body.length > 1 << 24) return [self failed]; }
    if (!busy) return;                     // (the stream's reader has hung up)
    p += k; n -= k;
    if (left >= 0) left -= k;
    if (!left) { if (!chunked) return [self finished]; part = 2; }
  }
}
- (void)finished {
  Ask *a = asks.firstObject;
  id json = body.length ? [NSJSONSerialization JSONObjectWithData:body options:NSJSONReadingFragmentsAllowed error:nil] : nil;
  int s = status; BOOL py = python;
  [asks removeObjectAtIndex:0];
  busy = NO; used = YES; body = nil;
  if (closing || left < 0) [self hangUp];
  a->done(s, py, json);
  [self next];
}
- (void)ended {                            // the server closed the connection
  Ask *a = asks.firstObject;
  if (!busy) return [self hangUp];
  if (begun && left < 0 && !piece) return [self finished];
  if (!used || begun || head.length || a->again) return [self failed];
  a->again = YES; busy = NO;
  [self hangUp];
  [self next];
}
- (void)failed {
  NSArray<Ask *> *all = asks.copy;
  [asks removeAllObjects];
  [self shut];
  [self tell:all];
}
@end

#pragma mark - Jobs

@interface Job : NSObject { @public
  NSString *jid, *label, *state, *reason, *backend, *sid, *session, *why;
  double step, total, progress, since, heard, compute;           // NAN: not known
  BOOL lastSave, cancelled, waits;        // waits: asked for its share of the Mac and has not got it (its state says "running" all the same)
  NSString *detailed;                      // the state it had when mlpd was asked for its details (they are not in the stream)
  BOOL works, known; double begun, measured;    // it runs (as far as known); since when that was seen; `since` at that time
  struct { double t, step; } seen[32]; int n;                    // its progress over the last 10 minutes, for the time left
  NSString *drawn, *offered;               // what its menu item / its submenu show
} @end
@implementation Job
- (void)take:(NSDictionary *)r {           // a row of the stream, of /jobs?state= or of /jobs/<id>
  jid = str(r[@"id"]) ?: jid; label = str(r[@"label"]) ?: jid; state = str(r[@"state"]) ?: @""; backend = str(r[@"backend"]); why = str(r[@"explanation"]);
  step = num(r[@"step"]); total = num(r[@"total_steps"]); progress = num(r[@"progress"]);
  since = num(r[@"running_since"]);
  if (r[@"session_id"]) sid = str(r[@"session_id"]);
  if (r[@"session_name"]) session = str(r[@"session_name"]);
  if (r[@"reason"]) { reason = str(r[@"reason"]); detailed = state; } else if (![state isEqual:detailed]) reason = detailed = nil;
  if (r[@"compute_s"]) compute = num(r[@"compute_s"]);
  if (r[@"waiting"]) waits = num(r[@"waiting"]) > 0;
  [self began];
  if (r[@"cancel_requested"]) cancelled = num(r[@"cancel_requested"]) > 0;
  id save = r[@"stop_after_save"] ?: r[@"stop_after_epoch"];
  if (save) lastSave = num(save) > 0;
  double t = num(r[@"last_progress_at"]);  // (updated_at: when it was paused, resumed..., not when it made progress)
  heard = fmax(heard > 0 ? heard : NAN, isnan(t) ? num(r[@"updated_at"]) : t);
  if (!isnan(step) && !isnan(t) && works) [self noteAt:fmax(fmax(t, since), begun)];
}
// Its speed is measured from the moment it runs, at the step it has then: a pause or the wait for its turn is not slow work.
- (void)began {
  BOOL now_ = !waits && [state isEqual:@"running"];
  if (now_ && !works && known) begun = now();
  if (!now_ || (since > 0 && since != measured)) n = 0;
  works = now_; known = YES; measured = since;
}
- (void)noteAt:(double)t {
  if (n && step < seen[n - 1].step) n = 0;                       // it restarted from a checkpoint
  if (n && (step == seen[n - 1].step || t <= seen[n - 1].t)) return;
  while (n && seen[0].t < t - 600) memmove(seen, seen + 1, --n * sizeof *seen);
  if (n < 2 || (seen[n - 1].t - seen[n - 2].t >= 20 && n < 32)) n++;                 // one point per 20 s is enough; the last one moves
  seen[n - 1].t = t; seen[n - 1].step = step;
}
- (BOOL)is:(NSString *)s { return [state isEqual:s]; }
- (BOOL)runs { return !waits && ([self is:@"running"] || [self is:@"pausing"]); }
- (BOOL)queues { return waits && ![self is:@"paused"] && !self.needsYou; }      // (paused comes first, as in the dashboard)
- (BOOL)needsYou { return [self is:@"needs_relaunch"]; }
- (int)percent { return isnan(progress) ? -1 : (int)floor(MAX(0, MIN(1, progress)) * 100 + 1e-9); }      // never 100 before the end, as in the dashboard
// Seconds left at the speed seen over the last minutes, else at its average speed; NAN when neither says anything.
- (double)left {
  if (waits || ![self is:@"running"] || isnan(step) || !(total > step)) return NAN;
  double t = now(), rate = 0, age = isnan(heard) ? 0 : MAX(0, t - heard), quiet = n ? MAX(0, t - seen[n - 1].t) : age;      // quiet: since its last step
  if (n >= 2) {
    double span = seen[n - 1].t - seen[0].t;
    if (t - seen[n - 1].t > 2 * span + 60) return NAN;           // it has stopped reporting: any number would be made up
    if (span >= 10) rate = (seen[n - 1].step - seen[0].step) / span;
  }
  if (!(rate > 0) && compute >= 60 && step > 0 && age < MAX(300, 3 * compute / step)) rate = step / compute;
  return rate > 0 ? MAX(0, (total - step) / rate - quiet) : NAN;
}
@end

static NSString *duration(double s) {
  if (s < 60) return [NSString stringWithFormat:@"%.0f s", MAX(0, s)];
  long m = lround(s / 60);
  if (m < 60) return [NSString stringWithFormat:@"%ld min", m];
  if (m < 48 * 60) return m % 60 ? [NSString stringWithFormat:@"%ld h %ld min", m / 60, m % 60] : [NSString stringWithFormat:@"%ld h", m / 60];
  return [NSString stringWithFormat:@"%ld days", lround(m / 1440.0)];
}
static NSString *count(double v) {         // 12,400
  if (v != floor(v) || fabs(v) >= 1e15) return [NSString stringWithFormat:@"%g", v];
  NSMutableString *s = [NSMutableString stringWithFormat:@"%.0f", v];
  for (NSInteger i = (NSInteger)s.length - 3; i > (v < 0); i -= 3) [s insertString:@"," atIndex:i];
  return s;
}
static NSString *joined(NSArray *parts) { return [parts componentsJoinedByString:@" · "]; }
static NSString *situation(Job *j) {       // why it does not run
  if (j.queues) return isnan(j->since) || ![j is:@"running"] ? @"Waiting for its turn" : [@"Waiting for its turn, " stringByAppendingString:duration(now() - j->since)];
  if ([j is:@"pausing"]) return @"Saves its work, then pauses";
  if ([j is:@"resuming"]) return [j->reason hasPrefix:@"waiting"] ? @"Waiting for free resources" : @"Resuming";
  if ([j is:@"needs_relaunch"]) return [j->backend isEqual:@"colab"] ? @"An agent must reopen it" : [j->backend isEqual:@"kaggle"] ? @"It must be started again" : @"It stopped before it was done";
  NSString *known = j->reason ? @{@"user": @"Paused by you", @"guard": @"Paused by the memory guard", @"sleep": @"Paused while the Mac slept",
                                  @"heat": @"Paused until the Mac is cooler", @"quota": @"Paused: out of quota"}[j->reason] : nil;
  return known ?: j->reason ? [@"Paused: " stringByAppendingString:j->reason] : @"Paused";
}

#pragma mark - Drawing

enum { NOTHING = -2, UNKNOWN = -1 };       // instead of a percentage
// The ring in the bar, 16 pt. A template: the system gives it the right colour in every kind of menu bar.
static NSImage *ring(int percent, BOOL attention) {
  NSImage *image = [NSImage imageWithSize:NSMakeSize(16, 16) flipped:NO drawingHandler:^BOOL(NSRect r) {
    NSPoint c = NSMakePoint(8, 8);
    CGFloat radius = 6.25;
    NSBezierPath *p = [NSBezierPath bezierPathWithOvalInRect:NSInsetRect(NSMakeRect(8, 8, 0, 0), -radius, -radius)];
    p.lineWidth = 2;
    if (percent == UNKNOWN) { CGFloat dash = 2 * M_PI * radius / 16; [p setLineDash:(CGFloat[]){dash * 1.1, dash * 0.9} count:2 phase:dash / 2]; }
    [[NSColor.blackColor colorWithAlphaComponent:percent >= 0 ? 0.3 : 1] set];
    [p stroke];
    [NSColor.blackColor set];
    if (percent > 0) {
      NSBezierPath *a = [NSBezierPath bezierPath];
      [a appendBezierPathWithArcWithCenter:c radius:radius startAngle:90 endAngle:90 - 3.6 * MAX(percent, 3) clockwise:YES];
      a.lineWidth = 2; a.lineCapStyle = NSLineCapStyleRound;
      [a stroke];
    }
    if (attention) {
      [[NSBezierPath bezierPathWithRoundedRect:NSMakeRect(7.1, 7.1, 1.8, 4.4) xRadius:0.9 yRadius:0.9] fill];
      [[NSBezierPath bezierPathWithOvalInRect:NSMakeRect(7, 4.3, 2, 2)] fill];
    } else if (percent == NOTHING) [[NSBezierPath bezierPathWithOvalInRect:NSMakeRect(6.5, 6.5, 3, 3)] fill];
    return YES;
  }];
  image.template = YES;
  return image;
}

static const CGFloat BAR = 220, WIDE = 290;                      // points: the progress bar, the text of a job
static NSImage *progressBar(double f, BOOL runs, BOOL lit) {
  return [NSImage imageWithSize:NSMakeSize(BAR, 6) flipped:NO drawingHandler:^BOOL(NSRect r) {
    NSColor *front = lit ? NSColor.selectedMenuItemTextColor : runs ? NSColor.controlAccentColor : NSColor.tertiaryLabelColor;
    [lit ? [front colorWithAlphaComponent:0.35] : NSColor.quaternaryLabelColor set];
    [[NSBezierPath bezierPathWithRoundedRect:NSMakeRect(0, 1, BAR, 4) xRadius:2 yRadius:2] fill];
    [front set];
    if (f > 0) [[NSBezierPath bezierPathWithRoundedRect:NSMakeRect(0, 1, MAX(4, BAR * f), 4) xRadius:2 yRadius:2] fill];
    return YES;
  }];
}
static NSString *cut(NSString *s, NSFont *font, CGFloat wide) {  // on one line of the menu
  s = [[s componentsSeparatedByCharactersInSet:NSCharacterSet.newlineCharacterSet] componentsJoinedByString:@" "];
  if (s.length > 200) s = [s substringToIndex:[s rangeOfComposedCharacterSequenceAtIndex:200].location];
  NSDictionary *a = @{NSFontAttributeName: font};
  if ([s sizeWithAttributes:a].width <= wide) return s;
  while (s.length > 1 && [[s stringByAppendingString:@"…"] sizeWithAttributes:a].width > wide) s = [s substringToIndex:[s rangeOfComposedCharacterSequenceAtIndex:s.length - 1].location];
  return [[s stringByTrimmingCharactersInSet:NSCharacterSet.whitespaceCharacterSet] stringByAppendingString:@"…"];
}
static NSString *wrapped(NSString *s, NSFont *font, NSUInteger lines) {              // (a menu item does not break its lines)
  NSDictionary *a = @{NSFontAttributeName: font};
  NSMutableArray<NSString *> *out = [NSMutableArray new];
  NSString *line = @"";
  for (NSString *word in [s componentsSeparatedByCharactersInSet:NSCharacterSet.whitespaceAndNewlineCharacterSet]) {
    if (!word.length) continue;
    NSString *longer = line.length ? [NSString stringWithFormat:@"%@ %@", line, word] : word;
    if (line.length && out.count + 1 < lines && [longer sizeWithAttributes:a].width > WIDE) { [out addObject:line]; line = word; } else line = longer;
  }
  [out addObject:line];
  for (NSUInteger i = 0; i < out.count; i++) out[i] = cut(out[i], font, WIDE);
  return [out componentsJoinedByString:@"\n"];
}

#pragma mark - App

typedef enum { DOWN, POLL, STREAM, IDLE } Mode;                  // IDLE: mlpd has nothing to do and may have exited
@interface App : NSObject <NSApplicationDelegate, NSMenuDelegate> { @public
  NSStatusItem *item; NSStatusBarButton *button; NSMenu *menu;
  Mode mode; BOOL native, known, isOpen;
  NSArray<Job *> *jobs; int queued, paused; NSString *guard;
  int running, stopped, more;                    // how many run / need a relaunch, as mlpd counts them (its list ends at 12); -1: count the list
}
@end
@implementation App {
  Link *rpc, *feed;
  NSMutableData *event;
  dispatch_source_t timer, clock, watchLog, watchFolder;
  double backoff, restSince, fullAt, heardAt; BOOL partly;
  struct timespec polled; off_t polledSize;
  NSMutableDictionary<NSString *, NSArray *> *lists;             // POLL: the rows per state
  NSSet *waiting;                          // POLL: ids of the jobs whose lease is queued
  NSMutableDictionary<NSString *, NSString *> *names;            // POLL: session id -> name, once somebody opens the menu
  NSString *shownTitle; int shownIcon;
  NSMenuItem *lit; NSInteger place;
  uint64_t cpuBusy, cpuAll;
  double cpu, cpuTold;                     // percent, measured here / by mlpd (until there is one measured here)
}

// ---------------------------------------------------------------- finding and following the coordinator
- (void)start {
  rpc = [Link new];
  lists = [NSMutableDictionary new]; names = [NSMutableDictionary new];
  backoff = 1; cpu = cpuTold = NAN;
  __weak App *me = self;
  timer = dispatch_source_create(DISPATCH_SOURCE_TYPE_TIMER, 0, 0, dispatch_get_main_queue());
  dispatch_source_set_event_handler(timer, ^{ @autoreleasepool { [me due]; } });
  dispatch_resume(timer);
  [self look];
}
- (void)in:(double)s {                     // one timer for everything: the next thing to do in this mode
  dispatch_source_set_timer(timer, dispatch_time(DISPATCH_TIME_NOW, (int64_t)(s * NSEC_PER_SEC)), DISPATCH_TIME_FOREVER, (uint64_t)(s * 0.15 * NSEC_PER_SEC));
}
- (void)due {
  if (mode == POLL) return rpc->busy ? [self lost] : [self poll:NO];                 // (busy: no answer for a long time)
  if (mode == STREAM) {
    if (!restSince) return [self lost];    // (mlpd says something at least every 15 s)
    if (![self active]) return [self rest];
    restSince = 0;
    return [self in:SILENT_S];
  }
  if (mode == IDLE && wal) {               // somebody wrote. When mlpd exits it folds the log away: connecting now would start it again
    [self watch];
    struct stat st;
    if (!watchLog && !watchFolder) [self in:PROBE_S];
    if (stat(wal.fileSystemRepresentation, &st) || !st.st_size) return;
  }
  if (mode == DOWN && rpc->busy) return [self down];             // it accepts connections and says nothing
  [self look];
}
- (void)look {
  [self unwatch];
  [self in:native ? SILENT_S : 10];
  if (native) return [self follow];
  [rpc shut];
  rpc->keep = YES;
  [rpc ask:@"GET" path:@"/health" body:nil done:^(int status, BOOL python, id json) {
    if (status != 200) return [self down];
    if (python) {                          // (it does not tell these: nothing of what mlpd said may stay)
      self->mode = POLL; self->backoff = 1; self->more = 0; self->running = self->stopped = -1; self->guard = nil; self->cpuTold = NAN;
      [self poll:YES];
    } else { self->native = YES; [self follow]; }
  }];
}
- (void)follow {
  rpc->keep = NO;                          // (an open connection would keep mlpd from exiting)
  [rpc next];
  [feed shut];
  feed = [Link new];
  event = [NSMutableData new];
  __weak App *me = self;
  feed->piece = ^(const char *p, size_t n) { [me piece:p size:n]; };
  [feed ask:@"GET" path:@"/stream?view=menu" body:nil done:^(int status, BOOL python, id json) {
    App *a = me;
    BOOL told = a->mode == STREAM;
    [a lost];
    if (status >= 400 || !told) [a down];  // refused (too many streams), or over before it said anything: ask again later and later
  }];
}
- (void)lost {                             // the stream ended: mlpd was restarted, stopped, or replaced
  native = NO; restSince = 0;
  [feed shut]; feed = nil; event = nil;
  mode = DOWN;                             // (shown only if it cannot be reached again)
  [self in:0.5];
}
- (void)down {
  [rpc shut];
  mode = DOWN; native = NO; known = YES; restSince = 0;
  [lists removeAllObjects]; [names removeAllObjects]; waiting = nil;
  queued = paused = more = 0; running = stopped = -1; guard = nil; cpuTold = NAN;
  [self have:@[]];
  [self watch];
  [self in:backoff];
  backoff = MIN(backoff * 2, PROBE_S);
}
- (void)piece:(const char *)p size:(size_t)n {
  if (!restSince || mode != STREAM) [self in:SILENT_S];
  [event appendBytes:p length:n];
  if (event.length > 1 << 20) return [self lost];
  for (;;) {
    const char *b = event.bytes, *end = memmem(b, event.length, "\n\n", 2), *data = memmem(b, event.length, "data: ", 6);
    if (memmem(b, MIN(event.length, 32), "event: state", 12)) {                      // the Python one after all: not a byte more of its megabyte
      [self lost];
      return;
    }
    if (!end) return;
    if (data && data < end && memmem(b, data - b, "event: menu", 11)) {
      data += 6;
      id v = [NSJSONSerialization JSONObjectWithData:[NSData dataWithBytesNoCopy:(void *)data length:end - data freeWhenDone:NO] options:0 error:nil];
      if ([v isKindOfClass:NSDictionary.class]) [self frame:v];
      if (!event) return;
    }
    [event replaceBytesInRange:NSMakeRange(0, end + 2 - (const char *)event.bytes) withBytes:NULL length:0];
  }
}
- (void)frame:(NSDictionary *)v {
  mode = STREAM; known = YES; backoff = 1;
  running = v[@"running"] ? whole(v[@"running"]) : -1; stopped = v[@"needs_relaunch"] ? whole(v[@"needs_relaunch"]) : -1;
  more = whole(v[@"more"]);
  queued = whole(v[@"queued"]); paused = whole(v[@"paused"]); guard = str(v[@"guard"]); cpuTold = num(v[@"cpu_pct"]);
  NSArray *rows = rowsOf(v[@"jobs"]);
  [self have:rows];
  if (isOpen || [self active]) { if (restSince) { restSince = 0; [self in:SILENT_S]; } } else [self calm];
}
- (BOOL)active {
  for (Job *j in jobs) if (j.runs || [j is:@"resuming"]) return YES;
  return queued || [guard isEqual:@"tripped"];
}
- (void)calm {                             // is there still a reason to listen? (a moment later: often the next job follows)
  if (restSince || [self active]) return;
  restSince = mono();
  [self in:LINGER_S];
}
- (void)rest {                             // nothing is active: let mlpd go
  mode = IDLE; restSince = 0;
  [self watch];                            // (first, so that no write is missed)
  [feed shut]; feed = nil; event = nil;
  if (!watchLog && !watchFolder) [self in:PROBE_S]; else dispatch_source_set_timer(timer, DISPATCH_TIME_FOREVER, DISPATCH_TIME_FOREVER, 0);
}

- (void)unwatch {
  if (watchLog) dispatch_source_cancel(watchLog);
  if (watchFolder) dispatch_source_cancel(watchFolder);
  watchLog = watchFolder = nil;
}
- (dispatch_source_t)watch:(NSString *)path {
  int fd = path ? open(path.fileSystemRepresentation, O_EVTONLY | O_CLOEXEC) : -1;
  if (fd < 0) return nil;
  dispatch_source_t s = dispatch_source_create(DISPATCH_SOURCE_TYPE_VNODE, fd, DISPATCH_VNODE_WRITE | DISPATCH_VNODE_EXTEND | DISPATCH_VNODE_DELETE | DISPATCH_VNODE_RENAME, dispatch_get_main_queue());
  __weak App *me = self;
  dispatch_source_set_event_handler(s, ^{ @autoreleasepool { [me written]; } });
  dispatch_source_set_cancel_handler(s, ^{ close(fd); });
  dispatch_resume(s);
  return s;
}
- (void)watch {                            // the folder too: the log itself may be deleted and made again
  [self unwatch];
  watchLog = [self watch:wal];
  watchFolder = [self watch:wal.stringByDeletingLastPathComponent];
}
- (void)written {                          // one event is enough; what follows it is seen by the look
  if (mode != IDLE && mode != DOWN) return;
  [self unwatch];
  backoff = 1;
  [self in:0.4];
}

// ---------------------------------------------------------------- the Python coordinator: asking
- (void)poll:(BOOL)all {
  BOOL active = [self active];
  struct stat st;
  if (wal && !stat(wal.fileSystemRepresentation, &st)) {         // nothing was written since the last time: nothing to ask
    if (!all && !isOpen && !(partly && mono() - fullAt >= REST_S - 1) && st.st_size == polledSize && !memcmp(&st.st_mtimespec, &polled, sizeof polled)) {
      if (!active || mono() - heardAt < 2 * RUNNING_S - 1) return [self in:active ? RUNNING_S : REST_S];
      [self in:SILENT_S];                  // (a server that is gone writes nothing either)
      return [rpc ask:@"GET" path:@"/health" body:nil done:^(int status, BOOL python, id json) {
        if (self->mode != POLL) return;
        if (status != 200 || !python) return [self lost];
        self->heardAt = mono(); [self in:RUNNING_S];
      }];
    }
    polled = st.st_mtimespec; polledSize = st.st_size;
  }
  [self in:SILENT_S];
  all = all || isOpen || !active || mono() - fullAt >= REST_S - 1;
  if (all) fullAt = mono();
  partly = !all;                           // what was written may be about one of the lists that were not asked for: all of them soon
  __block BOOL failed = NO;
  // (many "running" ones: those that only wait for their turn are among them, and the newest come first)
  NSArray *states = all ? @[@"running", @"pausing", @"paused", @"resuming", @"needs_relaunch"] : @[@"running"];
  for (NSString *s in states)
    [rpc ask:@"GET" path:[NSString stringWithFormat:@"/jobs?state=%@&limit=%d", s, [s isEqual:@"running"] ? 100 : MAX_JOBS] body:nil done:^(int status, BOOL python, id json) {
      if (failed || self->mode != POLL) return;
      if (status != 200 || !python) { failed = YES; return [self lost]; }            // gone, or mlpd has taken over
      NSArray *rows = rowsOf(json), *before = self->lists[s];
      self->lists[s] = rows;
      if (!all) {
        if (![[NSSet setWithArray:[rows valueForKey:@"id"]] isEqual:[NSSet setWithArray:[before ?: @[] valueForKey:@"id"]]]) return [self poll:YES];
        [self polledAll];
      }
    }];
  if (all || queued) [rpc ask:@"GET" path:@"/leases" body:nil done:^(int status, BOOL python, id json) {
    if (failed || self->mode != POLL) return;
    if (status != 200) return [self lost];
    self->queued = 0;
    NSMutableSet *w = [NSMutableSet new];
    for (NSDictionary *l in rowsOf(json)) if ([l[@"status"] isEqual:@"queued"]) { self->queued++; if (str(l[@"job_id"])) [w addObject:l[@"job_id"]]; }
    self->waiting = w;
    [self polledAll];
  }];
}
- (void)polledAll {
  NSMutableArray *rows = [NSMutableArray new];
  for (NSString *s in @[@"running", @"pausing", @"resuming", @"needs_relaunch", @"paused"]) [rows addObjectsFromArray:lists[s] ?: @[]];
  paused = (int)lists[@"paused"].count;
  known = YES; backoff = 1; heardAt = mono();
  [self have:rows];
  [self in:isOpen ? 2 : [self active] ? RUNNING_S : REST_S];
}

// ---------------------------------------------------------------- what is known
- (void)have:(NSArray *)rows {
  NSMutableDictionary<NSString *, Job *> *old = [NSMutableDictionary new];
  NSMutableArray<Job *> *list = [NSMutableArray new];
  NSMutableSet *seen = [NSMutableSet new];
  for (Job *j in jobs) old[j->jid] = j;
  for (NSDictionary *r in rows) {
    NSString *i = str(r[@"id"]);
    if (!i || [seen containsObject:i] || [r[@"state"] isEqual:@"finished"]) continue;
    [seen addObject:i];
    Job *j = old[i];
    if (!j) { j = [Job new]; j->compute = NAN; }
    [j take:r];
    if (mode == POLL) { j->waits = [waiting containsObject:i]; [j began]; }
    if (!j->session && j->sid) j->session = str(names[j->sid]);
    [list addObject:j];
  }
  jobs = list;
  [self settle];
  if (mode == STREAM) for (Job *j in jobs) if (![j->state isEqual:j->detailed] && (isOpen || [j is:@"paused"])) [self details:j];
  if (isOpen) [self sessionNames];
}
- (void)settle {
  double t = now();
  int (^rank)(Job *) = ^int(Job *j) {      // what needs the user, what runs (first what has a total and was heard of lately), the rest
    if (j.needsYou) return 0;
    if (j.runs) return j.percent < 0 ? 3 : t - j->heard < 600 ? 1 : 2;
    return j.queues ? 5 : [j is:@"resuming"] ? 4 : 6;
  };
  jobs = [jobs sortedArrayWithOptions:NSSortStable usingComparator:^NSComparisonResult(Job *a, Job *b) {
    int x = rank(a), y = rank(b);
    if (x != y) return x < y ? NSOrderedAscending : NSOrderedDescending;
    // among running ones the one that runs longest: it stays in the bar until it is done instead of giving way to every short job
    if (x < 1 || x > 3 || isnan(a->since) || isnan(b->since) || a->since == b->since) return NSOrderedSame;
    return a->since < b->since ? NSOrderedAscending : NSOrderedDescending;
  }];
  [self bar];
  if (isOpen) [self fill];
}
- (void)details:(Job *)j {                 // the stream does not say why a job is paused, nor what was asked of it already
  j->detailed = j->state;
  [rpc ask:@"GET" path:[@"/jobs/" stringByAppendingString:j->jid] body:nil done:^(int status, BOOL python, id r) {
    if (status != 200 || ![r isKindOfClass:NSDictionary.class] || ![self->jobs containsObject:j] || ![j->jid isEqual:r[@"id"]] || ![j->state isEqual:r[@"state"]]) return;
    [j take:r];
    [self settle];
  }];
}
- (void)sessionNames {                     // one request, and only when a session is new
  BOOL missing = NO;
  for (Job *j in jobs) if (!j->session && j->sid && !names[j->sid]) { names[j->sid] = @""; missing = YES; }
  if (!missing) return;
  // (not /sessions: the Python server builds its whole 13 MB state for that)
  [rpc ask:@"GET" path:@"/state?compact=1" body:nil done:^(int status, BOOL python, id json) {
    for (NSDictionary *s in rowsOf([json isKindOfClass:NSDictionary.class] ? json[@"sessions"] : nil)) if (str(s[@"id"]) && self->names[s[@"id"]] && str(s[@"name"])) self->names[s[@"id"]] = s[@"name"];
    for (Job *j in self->jobs) if (!j->session && j->sid) j->session = str(self->names[j->sid]);
    if (self->isOpen) [self fill];
  }];
}

// ---------------------------------------------------------------- the bar
- (NSString *)titleWithIcon:(int *)icon attention:(BOOL *)attention spoken:(NSString **)spoken {
  Job *lead = nil;
  int n = 0;
  *attention = [guard isEqual:@"tripped"];
  for (Job *j in jobs) { *attention = *attention || j.needsYou; if (j.runs) { n++; if (!lead) lead = j; } }
  if (mode == STREAM && running >= 0) { n = running; *attention = *attention || stopped > 0; }
  int p = lead ? lead.percent : NOTHING;
  *icon = p;
  *spoken = !n ? known && mode == DOWN ? @"ML Progress: not running" : @"ML Progress: no job is running"
    : [NSString stringWithFormat:@"ML Progress: %d %@ running%@", n, n == 1 ? @"job" : @"jobs", p < 0 ? @"" : [NSString stringWithFormat:@", %@ at %d percent", lead->label, p]];
  if (*attention) *spoken = [*spoken stringByAppendingString:@". Something needs you"];
  if (!n) return @"";
  if (p < 0) return [NSString stringWithFormat:@"%d", n];
  // (a figure space in front of one digit: as wide as two)
  return [NSString stringWithFormat:n > 1 ? @"%@%d%% · %d" : @"%@%d%%", p < 10 ? @"\u2007" : @"", p, n];
}
- (void)bar {
  int icon; BOOL attention; NSString *spoken, *title = [self titleWithIcon:&icon attention:&attention spoken:&spoken];
  NSStatusBarButton *b = button;
  int key = icon * 2 + attention + 10;
  if (key != shownIcon) {
    shownIcon = key;
    b.image = ring(icon, attention);
    BOOL dim = icon == NOTHING && !attention;
    if (b.appearsDisabled != dim) b.appearsDisabled = dim;
  }
  if (![title isEqual:shownTitle]) {
    shownTitle = title;
    b.imagePosition = title.length ? NSImageLeading : NSImageOnly;
    b.title = title;
  }
  if (![b.accessibilityLabel isEqual:spoken]) b.accessibilityLabel = spoken;
}

// ---------------------------------------------------------------- the menu
// Loaded when the menu is first opened: the framework costs 1.5 MB, most of what this app needs beyond AppKit itself.
static SMAppService *loginItem(void) {
  static Class c;
  if (!c) { dlopen("/System/Library/Frameworks/ServiceManagement.framework/ServiceManagement", RTLD_LAZY); c = NSClassFromString(@"SMAppService"); }
  return [c mainAppService];
}
- (void)menuNeedsUpdate:(NSMenu *)m {
  if (m == menu) return [self fill];
  for (Job *j in jobs) if (m == [self itemOf:j].submenu) [self offer:j in:m];
}
- (void)menuWillOpen:(NSMenu *)m {
  if (m != menu) return;
  isOpen = YES; restSince = 0; cpuAll = 0; cpu = NAN;
  if (mode != POLL) for (Job *j in jobs) j->detailed = nil;      // (a change that is not in the stream may have been made)
  [self load];
  __weak App *me = self;
  clock = dispatch_source_create(DISPATCH_SOURCE_TYPE_TIMER, 0, 0, dispatch_get_main_queue());
  dispatch_source_set_timer(clock, dispatch_time(DISPATCH_TIME_NOW, NSEC_PER_SEC / 3), NSEC_PER_SEC, NSEC_PER_SEC / 10);
  dispatch_source_set_event_handler(clock, ^{ @autoreleasepool { [me load]; [me fill]; } });
  dispatch_resume(clock);
  // At rest without jobs everything shown is still true (nothing was written since), and mlpd can sleep on.
  if (mode == POLL) [self poll:YES];
  else if (mode == DOWN || (mode == IDLE && jobs.count)) [self look];
  else if (mode == STREAM) { [self in:SILENT_S]; for (Job *j in jobs) [self details:j]; }
}
- (void)menuDidClose:(NSMenu *)m {
  if (m != menu) return;
  isOpen = NO; lit = nil;
  if (clock) dispatch_source_cancel(clock);
  clock = nil;
  if (mode == STREAM) [self calm];
  // Later: the chosen item's action comes after this. An empty menu costs nothing until the next click.
  dispatch_after(dispatch_time(DISPATCH_TIME_NOW, 2 * NSEC_PER_SEC), dispatch_get_main_queue(), ^{ @autoreleasepool {
    if (self->isOpen) return;
    [self->menu removeAllItems];
    for (Job *j in self->jobs) j->drawn = j->offered = nil;
    malloc_zone_pressure_relief(NULL, 0);
  } });
}
- (void)menu:(NSMenu *)m willHighlightItem:(NSMenuItem *)i {     // the accent colour of the bar would vanish in the selection's
  if (m != menu || i == lit) return;
  lit = i;
  for (Job *j in jobs) [self draw:j on:[self itemOf:j]];
}
- (NSMenuItem *)itemOf:(Job *)j {
  for (NSMenuItem *i in menu.itemArray) if (i.representedObject == j) return i;
  return nil;
}
// The item for `what` (a job, or a text: "-" separator, "#" header) at the next place: the one that is there, or a new one. Items that stay
// are left in peace, so an open submenu and the selection survive an update.
- (NSMenuItem *)put:(id)what {
  NSInteger at = place++;
  if (at < menu.numberOfItems && [[menu itemAtIndex:at].representedObject isEqual:what]) return [menu itemAtIndex:at];
  for (NSMenuItem *i in menu.itemArray) if ([i.representedObject isEqual:what]) { [menu removeItem:i]; [menu insertItem:i atIndex:at]; return i; }
  NSString *s = str(what);
  NSMenuItem *i = [s hasPrefix:@"-"] ? NSMenuItem.separatorItem : [s hasPrefix:@"#"] ? [NSMenuItem sectionHeaderWithTitle:[s substringFromIndex:1]]
    : [[NSMenuItem alloc] initWithTitle:@"" action:nil keyEquivalent:@""];
  i.representedObject = what;
  [menu insertItem:i atIndex:at];
  return i;
}
- (void)say:(NSString *)text as:(NSString *)key {
  NSMenuItem *i = [self put:key];
  if (![i.title isEqual:text]) i.title = text;
  i.enabled = NO;
}
- (NSMenuItem *)put:(NSString *)title action:(SEL)action {
  NSMenuItem *i = [self put:title];
  if (!i.action) { i.title = title; i.action = action; i.target = self; }
  return i;
}
- (void)fill {
  place = 0;
  NSString *header = nil;
  if ([guard isEqual:@"tripped"]) {
    [self put:header = @"#Needs you"];
    [self say:@"The memory guard is on: new jobs wait" as:@"guard"];
  }
  int shown = 0;
  for (Job *j in jobs) {
    if (++shown > MAX_JOBS) break;
    NSString *h = j.needsYou ? @"#Needs you" : j.queues ? @"#Waiting" : j.runs || [j is:@"resuming"] ? @"#Running" : @"#Paused";
    if (![h isEqual:header]) [self put:header = h];
    NSMenuItem *i = [self put:j];
    if (!i.submenu) {
      i.submenu = [NSMenu new]; i.submenu.delegate = self; i.submenu.autoenablesItems = NO;
      j->drawn = j->offered = nil;
    }
    [self draw:j on:i];
    if (j->offered) [self offer:j in:i.submenu];
  }
  if (more > 0 || (int)jobs.count > MAX_JOBS) [self say:@"More in the dashboard" as:@"more"];
  if (!jobs.count) [self say:!known ? @"Looking for ML Progress…" : mode == DOWN ? @"Not running" : @"No jobs are running" as:@"none"];
  [self put:@"-counts"];
  NSMutableArray *line = [NSMutableArray new];
  if (queued) [line addObject:[NSString stringWithFormat:@"%d queued", queued]];
  if (paused) [line addObject:[NSString stringWithFormat:mode == POLL && paused == MAX_JOBS ? @"%d or more paused" : @"%d paused", paused]];
  if (line.count) [self say:joined(line) as:@"counts"];
  [self say:[self macLine] as:@"mac"];
  [self put:@"-open"];
  [self put:@"Open dashboard" action:@selector(openDashboard:)];
  NSMenuItem *login = [self put:@"Open at login" action:@selector(toggleLogin:)];
  if (login.tag == 0) {                    // (asked once per opening: it is a question to another process)
    login.tag = 1;
    SMAppServiceStatus s = loginItem().status;
    login.state = s == SMAppServiceStatusEnabled ? NSControlStateValueOn : s == SMAppServiceStatusRequiresApproval ? NSControlStateValueMixed : NSControlStateValueOff;
    login.toolTip = s == SMAppServiceStatusRequiresApproval ? @"Waits for your permission in System Settings > General > Login Items" : nil;
  }
  [self put:@"-quit"];
  [self put:@"Quit" action:@selector(quit:)];
  while (menu.numberOfItems > place) [menu removeItemAtIndex:menu.numberOfItems - 1];
}
- (NSArray<NSString *> *)linesOf:(Job *)j {
  NSMutableArray *a = [NSMutableArray new], *b = [NSMutableArray new];
  if (j->cancelled) [a addObject:@"Cancel requested"];
  else if (j.runs && [j is:@"running"]) {
    if (j->step > 0 || (j->total > 0 && !isnan(j->step))) [a addObject:j->total > 0 ? [NSString stringWithFormat:@"step %@ of %@", count(j->step), count(j->total)] : [@"step " stringByAppendingString:count(j->step)]];
    double left = j.left;
    if (!isnan(left)) [a addObject:left < 60 ? @"less than a minute left" : [NSString stringWithFormat:@"about %@ left", duration(left)]];
  } else [a addObject:situation(j)];
  if (j->backend && ![j->backend isEqual:@"mac"]) [b addObject:j->backend.capitalizedString];
  if (j->session) [b addObject:cut(j->session, [NSFont menuFontOfSize:11], WIDE * 0.6)];
  if (j.runs && [j is:@"running"] && !isnan(j->since)) [b addObject:[@"running " stringByAppendingString:duration(now() - j->since)]];
  if (j.queues || ![j is:@"running"]) return @[joined([a arrayByAddingObjectsFromArray:b])];
  NSMutableArray *lines = [NSMutableArray new];
  if (a.count) [lines addObject:joined(a)];
  if (b.count) [lines addObject:joined(b)];
  return lines;
}
- (void)draw:(Job *)j on:(NSMenuItem *)i {
  if (!i) return;
  BOOL on = i == lit;
  int p = j.percent;
  NSArray *lines = [self linesOf:j];
  NSString *sign = [NSString stringWithFormat:@"%@\n%d %d %d\n%@", j->label, p, on, j.runs, joined(lines)];
  if ([sign isEqual:j->drawn] && i.attributedTitle) return;
  j->drawn = sign;
  static NSFont *big, *small, *digits;
  static NSMutableParagraphStyle *gap;
  if (!big) {
    big = [NSFont menuFontOfSize:0]; small = [NSFont menuFontOfSize:11];
    digits = [NSFont monospacedDigitSystemFontOfSize:11 weight:NSFontWeightMedium];
    gap = [NSMutableParagraphStyle new]; gap.paragraphSpacing = 1;
  }
  NSString *label = cut(j->label, big, WIDE);
  NSDictionary *plain = @{NSFontAttributeName: big, NSParagraphStyleAttributeName: gap};
  NSDictionary *soft = @{NSFontAttributeName: small, NSForegroundColorAttributeName: NSColor.secondaryLabelColor, NSParagraphStyleAttributeName: gap};
  NSMutableAttributedString *s = [[NSMutableAttributedString alloc] initWithString:label attributes:plain];
  void (^add)(NSString *, NSDictionary *) = ^(NSString *t, NSDictionary *a) { [s appendAttributedString:[[NSAttributedString alloc] initWithString:t attributes:a]]; };
  if (p >= 0) {
    NSTextAttachment *bar = [NSTextAttachment new];
    bar.image = progressBar(j->progress, j.runs, on);
    bar.bounds = NSMakeRect(0, 1, BAR, 6);
    add(@"\n", plain);
    NSMutableAttributedString *b = [NSAttributedString attributedStringWithAttachment:bar].mutableCopy;
    [b addAttributes:@{NSFontAttributeName: small, NSParagraphStyleAttributeName: gap} range:NSMakeRange(0, b.length)];
    [s appendAttributedString:b];
    add([NSString stringWithFormat:@"  %d%%", p], @{NSFontAttributeName: digits, NSParagraphStyleAttributeName: gap});
  }
  for (NSString *l in lines) add([@"\n" stringByAppendingString:cut(l, small, WIDE)], soft);
  i.attributedTitle = s;
  i.accessibilityLabel = [NSString stringWithFormat:@"%@, %@%@", j->label, p >= 0 ? [NSString stringWithFormat:@"%d percent, ", p] : @"", [lines componentsJoinedByString:@", "]];
  if (j->why != i.toolTip && ![j->why isEqual:i.toolTip]) i.toolTip = j->why;
}
- (void)offer:(Job *)j in:(NSMenu *)m {    // what can be done with a job, in the words of the dashboard
  NSString *sign = [NSString stringWithFormat:@"%@ %@ %d %d %d %@", j->state, j->reason, j.runs, j->lastSave, j->cancelled, j->why];
  if ([sign isEqual:j->offered] && m.numberOfItems) return;
  j->offered = sign;
  [m removeAllItems];
  void (^add)(NSString *, SEL, NSString *) = ^(NSString *title, SEL action, NSString *tip) {
    NSMenuItem *i = [m addItemWithTitle:title action:action keyEquivalent:@""];
    i.target = self; i.representedObject = j; i.toolTip = tip; i.enabled = action != nil;
  };
  if (j->why) {
    add(j->why, nil, nil);
    NSFont *f = [NSFont menuFontOfSize:11];
    m.itemArray.lastObject.attributedTitle = [[NSAttributedString alloc] initWithString:wrapped(j->why, f, 6) attributes:@{NSFontAttributeName: f, NSForegroundColorAttributeName: NSColor.secondaryLabelColor}];
    [m addItem:NSMenuItem.separatorItem];
  }
  BOOL byItself = [j->reason isEqual:@"heat"] || [j->reason isEqual:@"sleep"];
  if ([j is:@"running"]) add(@"Pause", @selector(pause:), @"It saves its work and waits until you resume it");
  else if ([j is:@"pausing"]) add(@"Pausing…", nil, nil);
  else if ([j is:@"resuming"]) add(@"Resuming…", nil, nil);
  else if ([j is:@"needs_relaunch"]) add(@"Relaunch", @selector(resume:), @"Starts it again, from its last save if there is one");
  else add(byItself ? @"Resume now" : @"Resume", @selector(resume:), byItself ? @"It would resume by itself later" : nil);
  if (j->lastSave) add(@"Stops after next save", nil, nil);
  else add(j.runs ? @"Stop after next save" : @"Stop after its next save (when it runs again)", @selector(stopAfterSave:),
           @"Right after its next save it stops and frees its CPU and RAM. It waits paused; Resume starts it again from that save.");
  [m addItem:NSMenuItem.separatorItem];
  if (j->cancelled) add(@"Cancel requested", nil, nil); else add(@"Cancel job…", @selector(cancel:), nil);
}

// The Mac's load, measured here and only while the menu is open, by the same formulas as the dashboard's.
- (void)load {
  host_cpu_load_info_data_t c; mach_msg_type_number_t k = HOST_CPU_LOAD_INFO_COUNT;
  if (host_statistics(mach_host_self(), HOST_CPU_LOAD_INFO, (host_info_t)&c, &k)) return;
  uint64_t idle = c.cpu_ticks[CPU_STATE_IDLE], busy = (uint64_t)c.cpu_ticks[CPU_STATE_USER] + c.cpu_ticks[CPU_STATE_SYSTEM] + c.cpu_ticks[CPU_STATE_NICE], all = busy + idle;
  if (cpuAll && all > cpuAll) cpu = 100.0 * (busy - cpuBusy) / (all - cpuAll);
  cpuBusy = busy; cpuAll = all;
}
- (NSString *)macLine {
  vm_statistics64_data_t v; mach_msg_type_number_t k = HOST_VM_INFO64_COUNT;
  double c = isnan(cpu) ? cpuTold : cpu, gb = NAN;
  if (!host_statistics64(mach_host_self(), HOST_VM_INFO64, (host_info64_t)&v, &k)) gb = ((double)v.inactive_count + v.free_count) * vm_kernel_page_size / (1 << 30);
  NSMutableArray *a = [NSMutableArray new];
  if (!isnan(c)) [a addObject:[NSString stringWithFormat:@"CPU %.0f%%", c]];
  if (!isnan(gb)) [a addObject:[NSString stringWithFormat:@"%.1f GB RAM free", gb]];
  return joined(a);
}

// ---------------------------------------------------------------- what the user can do
- (void)tell:(Job *)j to:(NSString *)verb body:(NSDictionary *)body failed:(NSString *)what {
  NSString *path = [NSString stringWithFormat:@"/jobs/%@/%@", j->jid, verb];
  [rpc ask:@"POST" path:path body:body done:^(int status, BOOL python, id r) {
    if ((status == 404 || status == 405) && [verb isEqual:@"stop-after-save"]) return [self tell:j to:@"stop-after-epoch" body:body failed:what];      // (its older name)
    j->detailed = nil;
    if (self->mode == POLL) [self poll:YES]; else if (self->mode != STREAM) [self look]; else [self details:j];
    if (status >= 200 && status < 300) return;
    NSString *why = [r isKindOfClass:NSDictionary.class] ? str(r[@"error"]) : nil;
    [self alert:[NSString stringWithFormat:@"%@ “%@”", what, j->label] text:why ?: @"ML Progress did not answer." buttons:@[@"OK"]];
  }];
}
- (BOOL)alert:(NSString *)title text:(NSString *)text buttons:(NSArray *)buttons {   // -> the second button was chosen
  NSAlert *a = [NSAlert new];
  a.messageText = title; a.informativeText = text;
  for (NSString *b in buttons) [a addButtonWithTitle:b];
  if (buttons.count > 1) { a.buttons[1].hasDestructiveAction = YES; a.buttons[0].keyEquivalent = @"\033"; }
  [NSApp activate];
  return [a runModal] == NSAlertSecondButtonReturn;
}
- (void)pause:(NSMenuItem *)i { [self tell:i.representedObject to:@"pause" body:@{@"reason": @"user"} failed:@"Could not pause"]; }
- (void)resume:(NSMenuItem *)i { [self tell:i.representedObject to:@"resume" body:@{} failed:@"Could not resume"]; }
- (void)stopAfterSave:(NSMenuItem *)i { [self tell:i.representedObject to:@"stop-after-save" body:@{} failed:@"Could not change"]; }
- (void)cancel:(NSMenuItem *)i {
  Job *j = i.representedObject;
  if ([self alert:[NSString stringWithFormat:@"Cancel “%@”?", j->label] text:@"It stops now and won’t resume." buttons:@[@"Keep job", @"Cancel job"]])
    [self tell:j to:@"cancel" body:@{} failed:@"Could not cancel"];
}
- (void)openDashboard:(id)sender { [NSWorkspace.sharedWorkspace openURL:[NSURL URLWithString:[NSString stringWithFormat:@"http://127.0.0.1:%d/", port]]]; }
- (void)toggleLogin:(NSMenuItem *)i {
  SMAppService *me = loginItem();
  NSError *e = nil;
  BOOL done = me.status == SMAppServiceStatusEnabled ? [me unregisterAndReturnError:&e] : me.status != SMAppServiceStatusRequiresApproval && [me registerAndReturnError:&e];
  if (me.status == SMAppServiceStatusRequiresApproval) return [me.class openSystemSettingsLoginItems];
  if (done) return;
  [self alert:@"Could not change “Open at login”" text:e.localizedDescription ?: @"" buttons:@[@"OK"]];
}
- (void)quit:(id)sender { [NSApp terminate:nil]; }

// ---------------------------------------------------------------- start
- (void)show {
  menu = [NSMenu new];
  menu.delegate = self; menu.autoenablesItems = NO;
  item.menu = menu;
  button.font = [NSFont monospacedDigitSystemFontOfSize:[NSFont menuBarFontOfSize:0].pointSize weight:NSFontWeightRegular];
  button.imageHugsTitle = YES;
  [self bar];
}
- (void)applicationDidFinishLaunching:(NSNotification *)n {
  item = [NSStatusBar.systemStatusBar statusItemWithLength:NSVariableStatusItemLength];
  button = item.button;
  [self show];
  [self start];
  dispatch_after(dispatch_time(DISPATCH_TIME_NOW, 5 * NSEC_PER_SEC), dispatch_get_main_queue(), ^{ malloc_zone_pressure_relief(NULL, 0); });      // (what starting up left behind)
}
@end

static BOOL configure(void) {              // MLP_URL and MLP_HOME: only for tests
  NSDictionary *env = NSProcessInfo.processInfo.environment;
  NSString *url = str(env[@"MLP_URL"]), *home = str(env[@"MLP_HOME"]);
  if (url) {
    NSURL *u = [NSURL URLWithString:url];
    if (![u.scheme isEqual:@"http"] || !([u.host isEqual:@"127.0.0.1"] || [u.host isEqual:@"localhost"]) || !u.port) return NO;
    port = u.port.intValue;
  } else if (!home) home = [NSHomeDirectory() stringByAppendingPathComponent:@".ml-progress"];
  wal = [home stringByAppendingPathComponent:@"state.db-wal"];
  return YES;
}
#ifndef RENDER
int main(void) {
  @autoreleasepool {
    if (!configure()) { fprintf(stderr, "MLP_URL must be http://127.0.0.1:<port>\n"); return 1; }
    static App *app;
    app = [App new];
    NSApplication *a = NSApplication.sharedApplication;
    [a setActivationPolicy:NSApplicationActivationPolicyAccessory];
    a.delegate = app;
    [a run];
  }
  return 0;
}
#endif
