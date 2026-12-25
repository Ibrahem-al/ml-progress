// ML Progress sleep watcher: IORegisterForSystemPower. On "will sleep" it asks the coordinator
// to checkpoint + pause Mac jobs (POST /system/sleep, which waits up to ~20 s), then allows
// sleep. On wake it POSTs /system/wake. Exits when its parent (the coordinator) goes away.
import Foundation
import IOKit
import IOKit.pwr_mgt

let base = "http://127.0.0.1:7777"
let parentPid = CommandLine.arguments.count > 1 ? Int32(CommandLine.arguments[1]) ?? getppid() : getppid()
var rootPort: io_connect_t = 0
// iokit_common_msg(x) = sys_iokit | sub_iokit_common | x  (macros are not importable in Swift)
let kCanSystemSleep: UInt32 = 0xE0000270
let kSystemWillSleep: UInt32 = 0xE0000280
let kSystemHasPoweredOn: UInt32 = 0xE0000300

func log(_ s: String) {
    let f = DateFormatter(); f.dateFormat = "yyyy-MM-dd HH:mm:ss"
    print("\(f.string(from: Date())) \(s)"); fflush(stdout)
}

func post(_ path: String, timeout: TimeInterval) {
    guard let url = URL(string: base + path) else { return }
    var req = URLRequest(url: url, timeoutInterval: timeout)
    req.httpMethod = "POST"
    req.setValue("application/json", forHTTPHeaderField: "Content-Type")
    req.httpBody = "{}".data(using: .utf8)
    let sem = DispatchSemaphore(value: 0)
    let task = URLSession.shared.dataTask(with: req) { data, resp, err in
        if let err = err { log("\(path) failed: \(err.localizedDescription)") }
        else if let d = data, let s = String(data: d, encoding: .utf8) { log("\(path) -> \(s.prefix(300))") }
        sem.signal()
    }
    task.resume()
    _ = sem.wait(timeout: .now() + timeout + 1)
}

let callback: IOServiceInterestCallback = { _, _, messageType, messageArgument in
    let arg = Int(bitPattern: messageArgument)
    switch messageType {
    case kCanSystemSleep:
        IOAllowPowerChange(rootPort, arg)                  // idle sleep: allow (we pause on WillSleep)
    case kSystemWillSleep:
        log("will sleep: asking coordinator to checkpoint and pause Mac jobs")
        post("/system/sleep", timeout: 22)                 // must allow within 30 s
        IOAllowPowerChange(rootPort, arg)
        log("sleep allowed")
    case kSystemHasPoweredOn:
        log("woke up")
        DispatchQueue.global().async { post("/system/wake", timeout: 10) }
    default:
        break
    }
}

var notifyPort: IONotificationPortRef?
var notifier: io_object_t = 0
rootPort = IORegisterForSystemPower(nil, &notifyPort, callback, &notifier)
if rootPort == 0 { log("IORegisterForSystemPower failed"); exit(1) }
CFRunLoopAddSource(CFRunLoopGetCurrent(), IONotificationPortGetRunLoopSource(notifyPort).takeUnretainedValue(), .defaultMode)
log("sleepwatch running (parent \(parentPid))")

// exit when the coordinator dies
Timer.scheduledTimer(withTimeInterval: 5, repeats: true) { _ in
    if kill(parentPid, 0) != 0 || getppid() == 1 { log("parent gone, exiting"); exit(0) }
}
CFRunLoopRun()
