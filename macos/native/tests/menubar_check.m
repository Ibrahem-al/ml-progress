// The menu bar app's own logic about jobs, without a screen and with a clock of its own: what is measured as a job's speed, the time left, what
// counts as running, what is said of it, and what stays when the coordinator is exchanged. (tests/all.py runs it)
//   clang -fobjc-arc -Wno-everything tests/menubar_check.m -framework AppKit -o /tmp/menubar_check && /tmp/menubar_check
#define RENDER
static double T = 1e9;
#define NOW T
#include "../../menubar/main.m"
static int bad, checks;
static void check(BOOL ok, const char *what, double got) { checks++; if (!ok) { bad++; printf("FAIL %s: %g\n", what, got); } }
static NSDictionary *row(NSString *state, double step, double heard, double since, BOOL waits) {
  return @{@"id": @"j", @"label": @"job", @"state": state, @"step": @(step), @"total_steps": @1000, @"progress": @(step / 1000), @"updated_at": @(since),
           @"last_progress_at": @(heard), @"running_since": since ? @(since) : NSNull.null, @"waiting": @(waits)};
}
static Job *fresh(void) { Job *j = [Job new]; j->compute = NAN; return j; }
static BOOL near(double x, double want) { return fabs(x - want) <= want * 0.15 + 2; }
static double runs(Job *j, double step, int k, double every, double since) {      // k steps, one every so many seconds, each reported at once
  for (int i = 1; i <= k; i++) { T += every; [j take:row(@"running", step + i, T, since, NO)]; }
  return step + k;
}
@interface FakeLink : Link { @public int asked; NSDictionary *lists; id detail; } @end      // GET /health: "ok" from the Python server; lists: by state, else empty
@implementation FakeLink
- (void)ask:(NSString *)method path:(NSString *)path body:(NSDictionary *)b done:(Reply)done { 
  asked++;
  if (detail && [path isEqual:@"/jobs/j"]) return done(200, NO, detail);
  for (NSString *state in lists) if ([path containsString:[NSString stringWithFormat:@"state=%@&", state]]) return done(200, YES, lists[state]);
  done(200, YES, [path isEqual:@"/health"] ? (id)@"ok" : @[]);
}
@end
@interface TestApp : App { @public double next; } @end
@implementation TestApp
- (void)in:(double)s { next = s; }
@end
int main(void) { @autoreleasepool {
  Job *j = fresh(); double s = T, at;
  [j take:row(@"running", 0, T, s, NO)];
  at = runs(j, 0, 100, 1, s);
  check(near(j.left, 900), "one step a second", j.left);
  T += 3; check(near(j.left, 897), "it counts down between two reports", j.left);
  [j take:row(@"running", at, T, s, NO)]; check(near(j.left, 897), "a sign of life without a step is not progress", j.left);

  for (NSNumber *pause in @[@60, @300, @28800]) {                                  // paused, then on at the same speed
    [j take:row(@"paused", at, T, s, NO)]; check(isnan(j.left), "paused: no time left", j.left);
    T += pause.doubleValue; s = T;
    [j take:row(@"running", at, T - pause.doubleValue, s, NO)];
    at = runs(j, at, 15, 1, s);
    check(near(j.left, 1000 - at), "after a pause", j.left);
  }
  s = T += 300;                                                                    // the pause itself was not seen, only its new start
  at = runs(j, at, 15, 1, s); check(near(j.left, 1000 - at), "after a pause nobody saw", j.left);

  j = fresh(); s = T; [j take:row(@"running", 0, T, s, YES)];                       // it waits for its turn: its state says "running"
  check(!j.runs && j.queues && isnan(j.left), "waits: does not run", j.left);
  T += 400; [j take:row(@"running", 0, s, s, NO)];
  at = runs(j, 0, 20, 2, s); check(near(j.left, 1960), "after waiting for its turn", j.left);

  at = runs(j, at, 40, 30, s); check(near(j.left, (1000 - at) * 30), "it became slower", j.left);
  [j take:row(@"running", 10, T += 5, s, NO)]; at = runs(j, 10, 12, 1, s); check(near(j.left, 1000 - at), "it went back to a checkpoint", j.left);
  T += 3000; check(isnan(j.left), "silent for long: no number", j.left);

  j = fresh(); s = T; [j take:row(@"running", 0, T, s, NO)]; j->compute = 1800; at = runs(j, 0, 2, 900, s);      // steps of a quarter of an hour
  check(near(j.left, 998 * 900.0), "slow steps: by its average", j.left);
  [j take:row(@"running", 2, NAN, 0, NO)]; j = fresh(); s = 0;                      // no start known
  [j take:row(@"running", 0, T, 0, NO)]; at = runs(j, 0, 30, 1, 0); check(near(j.left, 970), "running_since unknown", j.left);
  NSMutableDictionary *r = [row(@"running", 0, T, T, NO) mutableCopy]; r[@"step"] = r[@"progress"] = NSNull.null;
  j = fresh(); [j take:r]; TestApp *a = [TestApp new];
  check(![[a linesOf:j].description containsString:@"nan"], "step unknown", 0);

  // The app itself, with a server that answers as told and a timer that is only noted.
  TestApp *t = [TestApp new]; FakeLink *l = [FakeLink new];
  [t setValue:l forKey:@"rpc"]; [t setValue:[NSMutableDictionary new] forKey:@"lists"]; [t setValue:[NSMutableDictionary new] forKey:@"names"];
  double (^rest)(void) = ^{ return [[t valueForKey:@"restSince"] doubleValue]; };
  int icon; BOOL attention; NSString *spoken, *title;
  [t frame:@{@"jobs": @[row(@"running", 5, T, T, NO)], @"running": @14, @"needs_relaunch": @1, @"queued": @0, @"paused": @0, @"more": @3, @"guard": @"tripped", @"cpu_pct": @7}];
  title = [t titleWithIcon:&icon attention:&attention spoken:&spoken];
  check(attention && [title hasSuffix:@"· 14"], "the totals of the frame", 0);
  [t frame:@{@"jobs": @[], @"running": @0, @"needs_relaunch": @0, @"queued": @0, @"paused": @0, @"more": @0, @"guard": @"ok"}];
  title = [t titleWithIcon:&icon attention:&attention spoken:&spoken];
  check(!attention && !title.length && rest() > 0 && t->next == LINGER_S, "nothing runs: about to rest", t->next);
  [t frame:@{@"jobs": @[row(@"running", 5, T, T, NO)], @"running": @1, @"guard": @"ok"}];
  check(rest() == 0 && t->next == SILENT_S, "a job came: listens on, and the timer is the one for that", t->next);
  // the details of a job, asked for because the stream does not say why it is paused: only an answer about this job is taken
  NSDictionary *held = @{@"jobs": @[row(@"paused", 5, T, 0, NO)], @"running": @0, @"paused": @1};
  for (id odd in @[@{@"state": @"paused"}, @{@"id": NSNull.null, @"state": @"paused"}, @{@"id": @7, @"state": @"paused"}, @{@"id": @"other", @"state": @"paused", @"label": @"other"}, @[], NSNull.null]) {
    l->detail = odd;
    [t frame:@{@"jobs": @[row(@"running", 5, T, T, NO)], @"running": @1}];
    @try { [t frame:held]; [t frame:held]; Job *k = [[t valueForKey:@"jobs"] firstObject]; check([k->jid isEqual:@"j"] && [k->label isEqual:@"job"] && !k->reason, "details that are not this job's", 0); }
    @catch (NSException *e) { check(NO, e.reason.UTF8String, 0); }
  }
  l->detail = @{@"id": @"j", @"state": @"paused", @"label": @"job", @"reason": @"user"};
  [t frame:@{@"jobs": @[row(@"running", 5, T, T, NO)], @"running": @1}]; [t frame:held];
  check([((Job *)[[t valueForKey:@"jobs"] firstObject])->reason isEqual:@"user"], "details that are", 0);
  l->detail = nil; [t frame:@{@"jobs": @[row(@"running", 5, T, T, NO)], @"running": @1, @"guard": @"ok"}];
  // the server says "too many streams": later and later, not twice a second
  double before = 0;
  for (int k = 0; k < 4; k++) { [t lost]; [t down]; check(t->next >= before && t->next >= 1, "refused: asks again later and later", t->next); before = t->next; }
  check(before >= 8, "refused four times", before);
  // mlpd's numbers must not stay when the Python server takes over
  [t frame:@{@"jobs": @[row(@"running", 5, T, T, NO)], @"running": @14, @"needs_relaunch": @1, @"queued": @0, @"paused": @0, @"more": @3, @"guard": @"tripped", @"cpu_pct": @7}];
  check([[t valueForKey:@"more"] intValue] == 3 && [t valueForKey:@"guard"], "mlpd told more and guard", 0);
  [t lost]; [t look];                                                               // (/health is answered by "uvicorn"; no job there)
  check([[t valueForKey:@"mode"] intValue] == POLL && l->asked > 1, "asks the Python server", l->asked);
  title = [t titleWithIcon:&icon attention:&attention spoken:&spoken];
  check(![[t valueForKey:@"more"] intValue] && ![t valueForKey:@"guard"] && !attention && !title.length && isnan([[t valueForKey:@"cpuTold"] doubleValue]), "nothing of what mlpd said stays", 0);
  // the Python server is asked for the running jobs only when something was written. One that waits for a relaunch is seen nevertheless, also if nothing more is written
  wal = [NSTemporaryDirectory() stringByAppendingFormat:@"menubar_check.%d", getpid()];
  [@"1" writeToFile:wal atomically:NO encoding:NSUTF8StringEncoding error:nil];
  l->lists = @{@"running": @[row(@"running", 5, T, T, NO)]}; [t poll:YES];
  [@"12" writeToFile:wal atomically:NO encoding:NSUTF8StringEncoding error:nil];
  NSMutableDictionary *other = [row(@"needs_relaunch", 5, T, T, NO) mutableCopy]; other[@"id"] = @"k";
  l->lists = @{@"running": l->lists[@"running"], @"needs_relaunch": @[other]}; l->asked = 0; [t poll:NO];
  check(l->asked == 1, "something was written: asks for the running ones", l->asked);
  void (^later)(void) = ^{ for (NSString *at in @[@"fullAt", @"heardAt"]) [t setValue:@([[t valueForKey:at] doubleValue] - 5) forKey:at]; T += 5; [t poll:NO]; };      // (these two go by the Mac's own clock)
  for (int k = 0; k < 4; k++) later();
  [t titleWithIcon:&icon attention:&attention spoken:&spoken];
  check(attention, "20 s later it knows the one that needs a relaunch", l->asked);
  l->asked = 0; for (int k = 0; k < 8; k++) later();
  check(l->asked >= 3 && l->asked <= 4, "nothing was written for 40 s: only asks whether the server is there", l->asked);
  [NSFileManager.defaultManager removeItemAtPath:wal error:nil];
  // The connection itself: an answer in chunks counts only when it is whole and its sizes are numbers
  int ear = socket(AF_INET, SOCK_STREAM, 0); struct sockaddr_in me = {.sin_len = sizeof me, .sin_family = AF_INET, .sin_addr.s_addr = htonl(INADDR_LOOPBACK)}; socklen_t size = sizeof me;
  bind(ear, (struct sockaddr *)&me, sizeof me); listen(ear, 5); getsockname(ear, (struct sockaddr *)&me, &size); port = ntohs(me.sin_port);
  struct { const char *what, *says; int status; } wire[] = {{"in one chunk", "9\r\n{\"ok\": 1}\r\n0\r\n\r\n", 200}, {"two chunks, capitals, an extension with letters of a number", "4;a=b\r\n{\"ok\r\n0005 \r\n\": 1}\r\n0\r\n\r\n", 200},
    {"a size with junk", "9oops\r\n{\"ok\": 1}\r\n0\r\n\r\n", 0}, {"no size", "\r\n{\"ok\": 1}\r\n0\r\n\r\n", 0}, {"a word for a size", "xyz\r\n\r\n", 0}, {"longer than its size", "4\r\n{\"ok\": 1}\r\n0\r\n\r\n", 0},
    {"no last chunk", "9\r\n{\"ok\": 1}\r\n", 0}, {"cut short", "9\r\n{\"ok", 0}};
  for (int k = 0; k < 8; k++) {
    const char *says = wire[k].says;
    dispatch_async(dispatch_get_global_queue(0, 0), ^{ int c = accept(ear, 0, 0); char b[4096]; read(c, b, sizeof b); dprintf(c, "HTTP/1.1 200 OK\r\nTransfer-Encoding: chunked\r\nConnection: close\r\n\r\n%s", says); close(c); });
    __block int got = -1; __block id json = nil; Link *w = [Link new]; w->keep = YES;
    [w ask:@"POST" path:@"/x" body:@{} done:^(int st, BOOL py, id x) { got = st; json = x; }];
    for (int n = 0; n < 300 && got < 0; n++) [NSRunLoop.mainRunLoop runUntilDate:[NSDate dateWithTimeIntervalSinceNow:0.01]];
    check(got == wire[k].status && (got == 0 || [json isEqual:@{@"ok": @1}]), wire[k].what, got);
  }
  close(ear);
  printf("%d checks, %d failed\n", checks, bad);
  return bad > 0;
} }
