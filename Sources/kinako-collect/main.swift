import CoreGraphics
import Darwin
import Foundation
import ImageIO
import KinakoCollectorsKit

private final class SignalController: @unchecked Sendable {
    private let lock = NSLock()
    private var stopped = false
    private var sources: [DispatchSourceSignal] = []

    func install() {
        signal(SIGINT, SIG_IGN)
        signal(SIGTERM, SIG_IGN)
        for sig in [SIGINT, SIGTERM] {
            let src = DispatchSource.makeSignalSource(signal: sig, queue: .global(qos: .userInitiated))
            src.setEventHandler { [weak self] in
                self?.markStopped()
            }
            src.resume()
            lock.lock()
            sources.append(src)
            lock.unlock()
        }
    }

    func markStopped() {
        lock.lock()
        stopped = true
        lock.unlock()
    }

    var isStopped: Bool {
        lock.lock()
        defer { lock.unlock() }
        return stopped
    }
}

private let globalSignalController = SignalController()

private func printUsage() {
    let text = """
    kinako-collect — Native Swift 6.2 collector CLI for Kinako

    USAGE:
      kinako-collect [--config <path>] run [collector-name] [--no-notify]
      kinako-collect [--config <path>] flush [collector-name]
      kinako-collect [--config <path>] watch <collector-name> (--interval <sec> | --daily-at HH:MM) [--run-now]
      kinako-collect [--config <path>] doctor
      kinako-collect scan [--wait <sec>]
      kinako-collect [--config <path>] test-vision <screenshot.jpg|png> [--context <label>]
      kinako-collect --help
    """
    print(text)
}

private func nextDailyFireDate(hour: Int, minute: Int, from now: Date = Date()) -> Date {
    var cal = Calendar(identifier: .gregorian)
    cal.timeZone = .current
    var comps = cal.dateComponents([.year, .month, .day], from: now)
    comps.hour = hour
    comps.minute = minute
    comps.second = 0
    let todayFire = cal.date(from: comps) ?? now.addingTimeInterval(3600)
    if todayFire > now.addingTimeInterval(1.0) {
        return todayFire
    }
    return cal.date(byAdding: .day, value: 1, to: todayFire) ?? todayFire.addingTimeInterval(86400)
}

private func parseHHMM(_ raw: String) -> (Int, Int)? {
    let parts = raw.split(separator: ":")
    guard parts.count == 2,
          let h = Int(parts[0]), let m = Int(parts[1]),
          (0 ... 23).contains(h), (0 ... 59).contains(m)
    else {
        return nil
    }
    return (h, m)
}

private func localTimestampString(_ date: Date = Date()) -> String {
    let fmt = ISO8601DateFormatter()
    fmt.timeZone = .current
    fmt.formatOptions = [.withInternetDateTime]
    return fmt.string(from: date)
}

private func logLine(_ message: String) {
    let line = "[\(localTimestampString())] \(message)\n"
    if let data = line.data(using: .utf8) {
        FileHandle.standardOutput.write(data)
    }
}

private func printError(_ message: String) {
    if let data = ("error: \(message)\n").data(using: .utf8) {
        FileHandle.standardError.write(data)
    }
}

private func runWatch(
    configURL: URL,
    collectorName: String,
    intervalSeconds: Double?,
    dailyAt: (Int, Int)?,
    runNow: Bool
) async -> Int32 {
    globalSignalController.install()

    func executeOnce() async {
        do {
            let cfg = try CollectorConfig.load(from: configURL)
            let runner = CollectorRunner(config: cfg)
            let results = try await runner.run(collectorName: collectorName)
            for res in results {
                let elapsed = String(format: "%.1fs", res.elapsedSeconds)
                logLine("\(res.collectorName): collected=\(res.collectedCount) appended=\(res.delivery.appended) skipped=\(res.delivery.skippedDuplicates) elapsed=\(elapsed)")
            }
        } catch {
            logLine("\(collectorName) error: \(error)")
        }
    }

    if runNow {
        await executeOnce()
    }

    while !globalSignalController.isStopped {
        let sleepUntil: Date
        if let dailyAt {
            sleepUntil = nextDailyFireDate(hour: dailyAt.0, minute: dailyAt.1)
            logLine("watch(\(collectorName)): schedule=daily@\(String(format: "%02d:%02d", dailyAt.0, dailyAt.1)) next=\(localTimestampString(sleepUntil))")
        } else {
            let sec = max(10.0, intervalSeconds ?? 300.0)
            sleepUntil = Date().addingTimeInterval(sec)
            logLine("watch(\(collectorName)): schedule=every \(Int(sec))s next=\(localTimestampString(sleepUntil))")
        }

        while !globalSignalController.isStopped {
            let remaining = sleepUntil.timeIntervalSinceNow
            if remaining <= 0 { break }
            let slice = min(remaining, 1.0)
            try? await Task.sleep(for: .milliseconds(Int(slice * 1000)))
        }
        if globalSignalController.isStopped { break }
        await executeOnce()
    }
    logLine("watch(\(collectorName)): stopped cleanly")
    return 0
}

private func runTestVision(configURL: URL, imagePath: String, contextLabel: String) async -> Int32 {
    do {
        let cfg = try CollectorConfig.load(from: configURL)
        guard let client = VisionClientFactory.makeClient(from: cfg.vision) else {
            printError("Vision provider is disabled or missing credentials in \(configURL.path)")
            return 2
        }
        let imgURL = URL(fileURLWithPath: CollectorPaths.expandTilde(imagePath))
        let imgData = try Data(contentsOf: imgURL)
        let screen: ScreenSize = {
            if let src = CGImageSourceCreateWithData(imgData as CFData, nil),
               let img = CGImageSourceCreateImageAtIndex(src, 0, nil)
            {
                let scale: Double = img.width <= 500 ? 1.0 : (img.width <= 860 ? 2.0 : 3.0)
                return ScreenSize(width: Double(img.width) / scale, height: Double(img.height) / scale)
            }
            return ScreenSize(width: 440, height: 956)
        }()
        let started = Date()
        let proposal = try await client.locatePromoCloseButton(jpegData: imgData, screen: screen, contextLabel: contextLabel)
        let elapsed = String(format: "%.2fs", Date().timeIntervalSince(started))
        let ocrItems = (try? LocalVisionOCR.recognizeText(in: imgData, screen: screen)) ?? []
        print("provider=\(cfg.vision.provider.rawValue) elapsed=\(elapsed)")
        print("is_promo_popup=\(proposal.isPromoPopup) close_x=\(proposal.closeX.map { String(format: "%.1f", $0) } ?? "nil") close_y=\(proposal.closeY.map { String(format: "%.1f", $0) } ?? "nil") reason=\(proposal.reason)")
        if let pt = proposal.logicalPoint(in: screen) {
            let forbidden = PopupSafety.forbiddenFrames(nodes: [], ocrItems: ocrItems)
            let safe = PopupSafety.passesPointSafety(x: pt.x, y: pt.y, screen: screen, forbiddenFrames: forbidden)
            print("logical_point=(\(String(format: "%.1f", pt.x)), \(String(format: "%.1f", pt.y))) safety_pass=\(safe) ocr_items=\(ocrItems.count)")
        }
        return 0
    } catch {
        printError("\(error)")
        return 1
    }
}

@main
enum KinakoCollectCLI {
    static func main() async {
        var args = Array(CommandLine.arguments.dropFirst())
        var configURL = CollectorPaths.defaultConfigURL

        // Parse global --config before or after subcommand
        var filtered: [String] = []
        var idx = 0
        while idx < args.count {
            if args[idx] == "--config", idx + 1 < args.count {
                configURL = URL(fileURLWithPath: CollectorPaths.expandTilde(args[idx + 1]))
                idx += 2
                continue
            }
            filtered.append(args[idx])
            idx += 1
        }
        args = filtered

        guard let command = args.first else {
            printUsage()
            exit(0)
        }
        let rest = Array(args.dropFirst())

        switch command {
        case "-h", "--help", "help":
            printUsage()
            exit(0)

        case "scan":
            var waitSec = 3.0
            if let i = rest.firstIndex(of: "--wait"), i + 1 < rest.count, let v = Double(rest[i + 1]) {
                waitSec = max(0.5, min(v, 15.0))
            }
            let devices = ICtrlDiscovery.scan(waitSeconds: waitSec)
            if devices.isEmpty {
                print("No iCTRL devices discovered on LAN or AWDL.")
                exit(1)
            }
            for dev in devices {
                print("\(dev.name)  id=\(dev.id)  channel=\(dev.channel.rawValue)  host=\(dev.host)  paired=\(dev.paired)")
            }
            exit(0)

        case "doctor":
            do {
                let cfg = try CollectorConfig.load(from: configURL)
                let runner = CollectorRunner(config: cfg, notifyEnabled: false)
                let checks = runner.doctor()
                var allOK = true
                for c in checks {
                    let badge = c.ok ? "OK  " : "FAIL"
                    print("[\(badge)] \(c.name): \(c.detail)")
                    if !c.ok { allOK = false }
                }
                exit(allOK ? 0 : 1)
            } catch {
                printError("\(error)")
                exit(1)
            }

        case "run":
            var collectorName: String?
            var noNotify = false
            for arg in rest {
                if arg == "--no-notify" {
                    noNotify = true
                } else if !arg.hasPrefix("-"), collectorName == nil {
                    collectorName = arg
                }
            }
            do {
                let cfg = try CollectorConfig.load(from: configURL)
                let runner = CollectorRunner(config: cfg, notifyEnabled: !noNotify)
                let results = try await runner.run(collectorName: collectorName)
                for res in results {
                    let elapsed = String(format: "%.1fs", res.elapsedSeconds)
                    print("\(res.collectorName) (\(res.collectorType)): collected=\(res.collectedCount) appended=\(res.delivery.appended) skipped=\(res.delivery.skippedDuplicates) target=\(res.delivery.targetPath) elapsed=\(elapsed)")
                }
                exit(0)
            } catch {
                printError("\(error)")
                exit(1)
            }

        case "flush":
            let collectorName = rest.first(where: { !$0.hasPrefix("-") })
            do {
                let cfg = try CollectorConfig.load(from: configURL)
                let runner = CollectorRunner(config: cfg, notifyEnabled: false)
                let results = try runner.flush(collectorName: collectorName)
                if results.isEmpty {
                    print("No pending spooled events to flush.")
                } else {
                    for res in results {
                        let elapsed = String(format: "%.1fs", res.elapsedSeconds)
                        print("flushed \(res.collectorName): pending=\(res.collectedCount) appended=\(res.delivery.appended) skipped=\(res.delivery.skippedDuplicates) target=\(res.delivery.targetPath) elapsed=\(elapsed)")
                    }
                }
                exit(0)
            } catch {
                printError("\(error)")
                exit(1)
            }

        case "watch":
            guard let collectorName = rest.first, !collectorName.hasPrefix("-") else {
                printError("watch requires a collector name")
                exit(2)
            }
            var intervalSec: Double?
            var dailyAt: (Int, Int)?
            var runNow = false
            var i = 1
            while i < rest.count {
                switch rest[i] {
                case "--interval":
                    if i + 1 < rest.count { intervalSec = Double(rest[i + 1]); i += 2 } else { i += 1 }
                case "--daily-at":
                    if i + 1 < rest.count { dailyAt = parseHHMM(rest[i + 1]); i += 2 } else { i += 1 }
                case "--run-now":
                    runNow = true; i += 1
                default:
                    i += 1
                }
            }
            guard intervalSec != nil || dailyAt != nil else {
                printError("watch requires --interval <seconds> or --daily-at HH:MM")
                exit(2)
            }
            let code = await runWatch(
                configURL: configURL,
                collectorName: collectorName,
                intervalSeconds: intervalSec,
                dailyAt: dailyAt,
                runNow: runNow
            )
            exit(code)

        case "test-vision":
            guard let imgPath = rest.first else {
                printError("test-vision requires a screenshot image path")
                exit(2)
            }
            var ctx = "alipay-popup"
            if let i = rest.firstIndex(of: "--context"), i + 1 < rest.count {
                ctx = rest[i + 1]
            }
            let code = await runTestVision(configURL: configURL, imagePath: imgPath, contextLabel: ctx)
            exit(code)

        default:
            printError("Unknown subcommand: \(command)")
            printUsage()
            exit(2)
        }
    }
}
