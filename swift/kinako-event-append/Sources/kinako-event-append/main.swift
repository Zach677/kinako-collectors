import Foundation
import KinakoEventAppendCore

private func writeLine(_ text: String, to handle: FileHandle) {
    if let data = (text + "\n").data(using: .utf8) {
        try? handle.write(contentsOf: data)
    }
}

private func runCLI() -> Int32 {
    let args = Array(CommandLine.arguments.dropFirst())
    let action: CLIAction
    do {
        action = try CLIAction.parse(args)
    } catch {
        writeLine(error.jsonString(), to: .standardError)
        return error.exitCode
    }

    switch action {
    case .help:
        writeLine(CLIAction.usageText, to: .standardOutput)
        return 0
    case let .append(options):
        let inputData: Data
        do {
            if let inputPath = options.inputPath {
                inputData = try Data(contentsOf: URL(fileURLWithPath: inputPath))
            } else {
                inputData = try FileHandle.standardInput.readToEnd() ?? Data()
            }
        } catch {
            let ioErr = EventAppenderError.ioError("Failed to read input: \(error.localizedDescription)")
            writeLine(ioErr.jsonString(), to: .standardError)
            return ioErr.exitCode
        }

        let appender = EventAppender()
        do {
            let result = try appender.append(
                incomingData: inputData,
                to: options.targetPath,
                timeoutSeconds: options.timeoutSeconds
            )
            writeLine(try result.jsonString(), to: .standardOutput)
            return 0
        } catch let appenderError as EventAppenderError {
            writeLine(appenderError.jsonString(), to: .standardError)
            return appenderError.exitCode
        } catch {
            let unexpected = EventAppenderError.ioError(error.localizedDescription)
            writeLine(unexpected.jsonString(), to: .standardError)
            return unexpected.exitCode
        }
    }
}

exit(runCLI())
