// ML Progress fan watcher (read only). Keeps one AppleSMC connection open and prints one JSON line every
// 5 s to stdout:
//   {"ts":1764500000.1,"fans":[{"rpm":2400,"min":1200,"max":6800}],"thermal":"nominal","ok":true,"fans_known":1}
// thermal is ProcessInfo.thermalState (nominal|fair|serious|critical). fans_known is the number of fans the SMC
// reports (FNum). ok is true only when every one of them was read in this sample: a fanless Mac prints
// "fans":[],"ok":true,"fans_known":0; failed reads print "ok":false (a fan whose keys can't be read is left out of
// "fans"; values are never null). If FNum can't be read (it is asked again at each sample until it can), or the
// SMC can't be opened, a line has "ok":false,"fans_known":0, and the latter also "error":"smc unavailable".
// A failed SMC open is retried with backoff (from one interval, doubling, at most 60 s). After 5 minutes in which
// the SMC could not be opened or its fan count read (no sample with "fans_known" established), it exits (status 3)
// so the coordinator starts a fresh one.
// It only reads SMC keys (FNum, F<i>Ac, F<i>Mn, F<i>Mx), which needs no root; it never writes to the SMC.
// It exits when its parent (the coordinator) goes away, or when stdout is closed.
//
//   fanwatch [parent_pid] [--interval seconds] [--once] [--fail-exit seconds] [--test-smc-fail n]
//
// --fail-exit: the 5 minutes above (tests). --test-smc-fail n: tests only, the first n SMC opens fail (-1: all).
//
// Build: swiftc -O -o fanwatch fanwatch.swift
import Foundation
import IOKit

var parentPid: Int32 = getppid()
var interval: Double = 5
var once = false
var failExit: Double = 300          // continuous SMC failure after which it exits (the coordinator restarts it)
var testFailOpens = 0               // tests: how many SMC opens fail on purpose (-1: every one)
do {
    var a = Array(CommandLine.arguments.dropFirst())
    while !a.isEmpty {
        let s = a.removeFirst()
        if s == "--once" { once = true }
        else if s == "--interval", let v = a.first.flatMap(Double.init), v >= 0.05 { interval = v; a.removeFirst() }
        else if s == "--fail-exit", let v = a.first.flatMap(Double.init), v > 0 { failExit = v; a.removeFirst() }
        else if s == "--test-smc-fail", let v = a.first.flatMap(Int.init) { testFailOpens = v; a.removeFirst() }
        else if let p = Int32(s), p > 1 { parentPid = p }
    }
}
signal(SIGPIPE, SIG_IGN)            // a closed stdout shows up as a write error: we exit then

// ------------------------------------------------------------------------------------------- SMC (read only)
struct KeyDataVer { var major: UInt8 = 0; var minor: UInt8 = 0; var build: UInt8 = 0; var reserved: UInt8 = 0; var release: UInt16 = 0 }
struct PLimit { var version: UInt16 = 0; var length: UInt16 = 0; var cpu: UInt32 = 0; var gpu: UInt32 = 0; var mem: UInt32 = 0 }
struct KeyInfo { var dataSize: UInt32 = 0; var dataType: UInt32 = 0; var dataAttributes: UInt8 = 0 }
typealias Bytes32 = (UInt8, UInt8, UInt8, UInt8, UInt8, UInt8, UInt8, UInt8, UInt8, UInt8, UInt8, UInt8, UInt8, UInt8, UInt8, UInt8,
                     UInt8, UInt8, UInt8, UInt8, UInt8, UInt8, UInt8, UInt8, UInt8, UInt8, UInt8, UInt8, UInt8, UInt8, UInt8, UInt8)
struct SMCParam {
    var key: UInt32 = 0; var vers = KeyDataVer(); var pLimit = PLimit(); var keyInfo = KeyInfo()
    var padding: UInt16 = 0; var result: UInt8 = 0; var status: UInt8 = 0; var data8: UInt8 = 0; var data32: UInt32 = 0
    var bytes: Bytes32 = (0, 0, 0, 0, 0, 0, 0, 0, 0, 0, 0, 0, 0, 0, 0, 0, 0, 0, 0, 0, 0, 0, 0, 0, 0, 0, 0, 0, 0, 0, 0, 0)
}
let SMC_READ_KEY: UInt8 = 5          // the only two selectors used: read a key, read a key's info
let SMC_GET_KEY_INFO: UInt8 = 9      // (6, write, is never sent)

func fourCC(_ s: String) -> UInt32 { s.utf8.reduce(0) { ($0 << 8) | UInt32($1) } }

var conn: io_connect_t = 0
var smcOpen = false
func openSMC() -> Bool {
    if testFailOpens != 0 {
        if testFailOpens > 0 { testFailOpens -= 1 }
        return false
    }
    let svc = IOServiceGetMatchingService(kIOMainPortDefault, IOServiceMatching("AppleSMC"))
    guard svc != 0 else { return false }
    defer { IOObjectRelease(svc) }
    return IOServiceOpen(svc, mach_task_self_, 0, &conn) == kIOReturnSuccess
}

// A failed open is retried with backoff; failingSince: when the current run of failures began (nil: none)
var nextOpen: Double = 0
var openBackoff: Double = 0
var failingSince: Double? = nil
func monoNow() -> Double { Double(DispatchTime.now().uptimeNanoseconds) / 1e9 }
func ensureSMC() {
    guard !smcOpen else { return }
    let now = monoNow()
    guard now >= nextOpen else { return }
    smcOpen = openSMC()
    if !smcOpen {
        openBackoff = openBackoff == 0 ? max(interval, 0.05) : min(openBackoff * 2, 60)
        nextOpen = now + openBackoff
    } else {
        openBackoff = 0
    }
}

func smcCall(_ p: inout SMCParam) -> Bool {
    var out = SMCParam()
    var size = MemoryLayout<SMCParam>.stride
    let r = IOConnectCallStructMethod(conn, 2, &p, MemoryLayout<SMCParam>.stride, &out, &size)
    p = out
    return r == kIOReturnSuccess && out.result == 0
}

var keyInfos: [UInt32: KeyInfo] = [:]   // a key's type and size never change: asked once

func readNum(_ key: String) -> Double? {
    let k = fourCC(key)
    var info = keyInfos[k]
    if info == nil {
        var p = SMCParam(); p.key = k; p.data8 = SMC_GET_KEY_INFO
        guard smcCall(&p) else { return nil }
        info = p.keyInfo
        keyInfos[k] = p.keyInfo
    }
    guard let ki = info, ki.dataSize > 0, ki.dataSize <= 32 else { return nil }
    var q = SMCParam(); q.key = k; q.keyInfo.dataSize = ki.dataSize; q.data8 = SMC_READ_KEY
    guard smcCall(&q) else { return nil }
    let t = ki.dataType
    let ts = String(bytes: [UInt8(t >> 24), UInt8((t >> 16) & 255), UInt8((t >> 8) & 255), UInt8(t & 255)], encoding: .ascii) ?? "?"
    let b = withUnsafeBytes(of: q.bytes) { Array($0.prefix(Int(ki.dataSize))) }
    if ts.hasPrefix("flt") && b.count >= 4 {
        let v = Double(b.withUnsafeBytes { $0.loadUnaligned(as: Float32.self) })
        return v.isFinite ? v : nil
    }
    if ts.hasPrefix("ui8") && b.count >= 1 { return Double(b[0]) }
    if ts.hasPrefix("ui16") && b.count >= 2 { return Double((UInt16(b[0]) << 8) | UInt16(b[1])) }
    if ts.hasPrefix("fpe2") && b.count >= 2 { return Double((UInt16(b[0]) << 8) | UInt16(b[1])) / 4 }
    return nil
}

// ------------------------------------------------------------------------------------------- sampling
// FNum: the number of fans. nil until it has been read (a failed read is not "no fans": asked again next sample)
var fanCount: Int? = nil
var keys: [(String, String, String)] = []
func knowFans() {
    guard fanCount == nil, smcOpen, let n = readNum("FNum") else { return }
    fanCount = max(0, min(8, Int(n)))
    keys = (0..<fanCount!).map { ("F\($0)Ac", "F\($0)Mn", "F\($0)Mx") }
}

func thermal() -> String {
    switch ProcessInfo.processInfo.thermalState {
    case .nominal: return "nominal"
    case .fair: return "fair"
    case .serious: return "serious"
    case .critical: return "critical"
    @unknown default: return "serious"     // a future state: J1 allows only the four values
    }
}

func sample() {
    ensureSMC()
    knowFans()
    var fans: [String] = []
    fans.reserveCapacity(keys.count)
    for (ac, mn, mx) in keys {
        // a fan whose keys can't be read this time is left out (never a null value in a line)
        guard let r = readNum(ac), let lo = readNum(mn), let hi = readNum(mx) else { continue }
        fans.append("{\"rpm\":\(Int(r.rounded())),\"min\":\(Int(lo.rounded())),\"max\":\(Int(hi.rounded()))}")
    }
    let ts = (Date().timeIntervalSince1970 * 10).rounded() / 10
    let ok = smcOpen && fanCount != nil && fans.count == keys.count
    var line = "{\"ts\":\(ts),\"fans\":[\(fans.joined(separator: ","))],\"thermal\":\"\(thermal())\""
    line += ",\"ok\":\(ok),\"fans_known\":\(fanCount ?? 0)"
    if !smcOpen { line += ",\"error\":\"smc unavailable\"" }
    line += "}\n"
    if fputs(line, stdout) < 0 || fflush(stdout) != 0 { exit(0) }   // the reader went away
    // continuous failure (no SMC, or no fan count from it) for failExit seconds: exit, a fresh helper is started
    if smcOpen && fanCount != nil {
        failingSince = nil
    } else {
        let now = monoNow()
        if failingSince == nil { failingSince = now }
        if !once, let t0 = failingSince, now - t0 >= failExit {
            fputs("fanwatch: SMC unavailable for \(Int(failExit)) s; exiting so a fresh one is started\n", stderr)
            exit(3)
        }
    }
}

func parentGone() -> Bool { getppid() == 1 || kill(parentPid, 0) != 0 && errno == ESRCH }

if once { sample(); exit(0) }

// Exit as soon as the parent exits (kqueue process watch, no polling), and also re-check at each sample.
let parentWatch = DispatchSource.makeProcessSource(identifier: parentPid, eventMask: .exit, queue: .main)
parentWatch.setEventHandler { exit(0) }
parentWatch.resume()
if parentGone() { exit(0) }

let timer = DispatchSource.makeTimerSource(queue: .main)
// leeway lets the kernel coalesce this wake-up with others (fewer wake-ups, less power)
timer.schedule(deadline: .now(), repeating: interval, leeway: .milliseconds(Int(min(1000, interval * 100))))
timer.setEventHandler {
    if parentGone() { exit(0) }
    sample()
}
timer.resume()
dispatchMain()
