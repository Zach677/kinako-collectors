import CryptoKit
import Darwin
import Foundation

/// Structured error raised when plumbing-only single-file Git delivery fails.
public struct GitPushError: Error, Equatable, Sendable {
    public let code: String
    public let message: String

    public init(code: String, message: String) {
        self.code = code
        self.message = message
    }
}

/// Summary returned after pushing `events/<collector>.jsonl` to a Git branch.
public struct GitPushResult: Equatable, Sendable {
    public let didPush: Bool
    public let appended: Int
    public let skippedDuplicates: Int
    public let totalIncoming: Int
    public let commitOID: String?
    public let attempts: Int
    public let targetPath: String

    public init(
        didPush: Bool,
        appended: Int,
        skippedDuplicates: Int,
        totalIncoming: Int,
        commitOID: String?,
        attempts: Int,
        targetPath: String
    ) {
        self.didPush = didPush
        self.appended = appended
        self.skippedDuplicates = skippedDuplicates
        self.totalIncoming = totalIncoming
        self.commitOID = commitOID
        self.attempts = attempts
        self.targetPath = targetPath
    }
}

/// Plumbing-only single-file Git pusher using an isolated bare cache repo (`flock`-serialized, zero working-tree edits).
public enum GitDelivery {
    private static let badBranchRegex = try! NSRegularExpression(pattern: #"[\s~^:?*\[\]\\]|\.\.|@\{"#)
    private static let urlInTextRegex = try! NSRegularExpression(pattern: #"[a-zA-Z][a-zA-Z0-9+.-]*://[^\s'\"<>]+"#)
    private static let nonFFTokens = [
        "non-fast-forward",
        "fetch first",
        "failed to push some refs",
        "[rejected]",
        "cannot lock ref",
    ]
    private static let transientNetworkTokens = [
        "connection closed",
        "connection reset",
        "broken pipe",
        "ssh_exchange_identification",
        "kex_exchange_identification",
        "early eof",
        "timed out",
        "operation timed out",
        "could not resolve host",
        "ssl_read",
        "gnutls",
        "unexpected disconnect",
    ]

    /// Strips embedded credentials, query parameters, and fragments from remote URLs before logging or raising errors.
    public static func sanitizeRemoteURL(_ rawURL: String) -> String {
        let trimmed = rawURL.trimmingCharacters(in: .whitespacesAndNewlines)
        guard trimmed.contains("://") else {
            return trimmed.split(separator: "#", maxSplits: 1).first
                .flatMap { $0.split(separator: "?", maxSplits: 1).first }
                .map(String.init) ?? trimmed
        }
        guard var comps = URLComponents(string: trimmed) else {
            return "<redacted-remote>"
        }
        comps.user = nil
        comps.password = nil
        comps.query = nil
        comps.fragment = nil
        return comps.string ?? "<redacted-remote>"
    }

    public static func sanitizeText(_ text: String, remoteURL: String) -> String {
        var result = text.trimmingCharacters(in: .whitespacesAndNewlines)
        let safeURL = sanitizeRemoteURL(remoteURL)
        if !remoteURL.isEmpty, remoteURL != safeURL {
            result = result.replacingOccurrences(of: remoteURL, with: safeURL)
        }
        let ns = result as NSString
        let matches = urlInTextRegex.matches(in: result, range: NSRange(location: 0, length: ns.length))
        for match in matches.reversed() {
            let found = ns.substring(with: match.range)
            let safe = sanitizeRemoteURL(found)
            if let swiftRange = Range(match.range, in: result) {
                result.replaceSubrange(swiftRange, with: safe)
            }
        }
        return result
    }

    public static func pushCollectorEvents(
        remoteURL: String,
        branch: String,
        collectorName: String,
        events: [CapturedEvent],
        cacheDir: URL? = nil,
        maxAttempts: Int = 3,
        commitAuthorName: String = "Kinako Collector",
        commitAuthorEmail: String = "collector@localhost",
        extraEnv: [String: String] = [:],
        timeoutSeconds: TimeInterval = 60.0
    ) throws -> GitPushResult {
        let safeCollector = try EventProtocol.validateCollectorName(collectorName)
        let safeBranch = try validateBranch(branch)
        let safeRemote = try validateRemoteURL(remoteURL)
        guard maxAttempts >= 1 else {
            throw GitPushError(code: "invalid_attempts", message: "maxAttempts must be >= 1")
        }

        let relPath = "events/\(safeCollector).jsonl"
        if events.isEmpty {
            return GitPushResult(
                didPush: false,
                appended: 0,
                skippedDuplicates: 0,
                totalIncoming: 0,
                commitOID: nil,
                attempts: 0,
                targetPath: relPath
            )
        }
        var env = ProcessInfo.processInfo.environment
        env["GIT_TERMINAL_PROMPT"] = "0"
        env["GIT_CONFIG_NOSYSTEM"] = "1"
        if env["GIT_AUTHOR_NAME"] == nil { env["GIT_AUTHOR_NAME"] = commitAuthorName }
        if env["GIT_AUTHOR_EMAIL"] == nil { env["GIT_AUTHOR_EMAIL"] = commitAuthorEmail }
        if env["GIT_COMMITTER_NAME"] == nil { env["GIT_COMMITTER_NAME"] = commitAuthorName }
        if env["GIT_COMMITTER_EMAIL"] == nil { env["GIT_COMMITTER_EMAIL"] = commitAuthorEmail }
        for (k, v) in extraEnv { env[k] = v }

        let bareRepo = try ensureBareCache(remoteURL: safeRemote, cacheDir: cacheDir, env: env, timeoutSeconds: timeoutSeconds)
        let lockPath = bareRepo.appendingPathComponent(".kinako-push.lock")
        let lockFD = open(lockPath.path, O_CREAT | O_RDWR | O_NOFOLLOW | O_CLOEXEC, 0o600)
        guard lockFD >= 0 else {
            throw GitPushError(code: "git_lock_failed", message: "Failed to open cache lock: errno \(errno)")
        }
        defer {
            flock(lockFD, LOCK_UN)
            close(lockFD)
        }
        guard flock(lockFD, LOCK_EX) == 0 else {
            throw GitPushError(code: "git_lock_failed", message: "Failed to acquire cache lock: errno \(errno)")
        }

        return try pushLocked(
            bareRepo: bareRepo,
            safeRemote: safeRemote,
            safeBranch: safeBranch,
            safeCollector: safeCollector,
            relPath: relPath,
            events: events,
            maxAttempts: maxAttempts,
            env: env,
            timeoutSeconds: timeoutSeconds
        )
    }

    private static func pushLocked(
        bareRepo: URL,
        safeRemote: String,
        safeBranch: String,
        safeCollector: String,
        relPath: String,
        events: [CapturedEvent],
        maxAttempts: Int,
        env: [String: String],
        timeoutSeconds: TimeInterval
    ) throws -> GitPushResult {
        let gitDirArgs = ["--git-dir", bareRepo.path]
        var lastPushErr = ""

        for attempt in 1 ... maxAttempts {
            let fetchRes = try runGitNetworkWithRetry(
                gitDirArgs + ["fetch", "--no-tags", "--", safeRemote, "refs/heads/\(safeBranch)"],
                env: env,
                remoteURL: safeRemote,
                cwd: bareRepo,
                timeoutSeconds: timeoutSeconds
            )
            guard fetchRes.exitCode == 0 else {
                throw GitPushError(code: "git_fetch_failed", message: sanitizeText(fetchRes.stderr, remoteURL: safeRemote))
            }

            let revRes = try runGit(
                gitDirArgs + ["rev-parse", "FETCH_HEAD"],
                env: env,
                remoteURL: safeRemote,
                cwd: bareRepo,
                timeoutSeconds: timeoutSeconds
            )
            guard revRes.exitCode == 0 else {
                throw GitPushError(code: "git_rev_parse_failed", message: sanitizeText(revRes.stderr, remoteURL: safeRemote))
            }
            let parentOID = revRes.stdout.trimmingCharacters(in: .whitespacesAndNewlines)

            let lsRes = try runGit(
                gitDirArgs + ["ls-tree", parentOID, "--", relPath],
                env: env,
                remoteURL: safeRemote,
                cwd: bareRepo,
                timeoutSeconds: timeoutSeconds
            )
            guard lsRes.exitCode == 0 else {
                throw GitPushError(code: "git_ls_tree_failed", message: sanitizeText(lsRes.stderr, remoteURL: safeRemote))
            }

            var existingBytes = Data()
            var existingIDs: Set<String> = []
            if !lsRes.stdout.trimmingCharacters(in: .whitespacesAndNewlines).isEmpty {
                let catRes = try runGit(
                    gitDirArgs + ["cat-file", "blob", "\(parentOID):\(relPath)"],
                    env: env,
                    remoteURL: safeRemote,
                    cwd: bareRepo,
                    timeoutSeconds: timeoutSeconds
                )
                guard catRes.exitCode == 0 else {
                    throw GitPushError(code: "git_cat_file_failed", message: sanitizeText(catRes.stderr, remoteURL: safeRemote))
                }
                existingBytes = catRes.stdoutData
                do {
                    let parsed = try EventProtocol.decodeJSONL(existingBytes)
                    for item in parsed {
                        for id in item.allIDs { existingIDs.insert(id) }
                    }
                } catch {
                    throw GitPushError(code: "corrupt_remote_file", message: "Corrupt \(relPath): \(error)")
                }
            }

            let (newEvents, skipped) = dedupeIncoming(existingIDs: existingIDs, incoming: events)
            if newEvents.isEmpty {
                return GitPushResult(
                    didPush: false,
                    appended: 0,
                    skippedDuplicates: skipped,
                    totalIncoming: events.count,
                    commitOID: nil,
                    attempts: attempt,
                    targetPath: relPath
                )
            }

            let addition = try EventProtocol.encodeJSONL(newEvents)
            var merged = existingBytes
            if !merged.isEmpty, merged.last != 0x0A {
                merged.append(0x0A)
            }
            merged.append(addition)

            let tmpIndexDir = FileManager.default.temporaryDirectory.appendingPathComponent("kinako-git-index-\(UUID().uuidString)")
            try FileManager.default.createDirectory(at: tmpIndexDir, withIntermediateDirectories: true)
            defer { try? FileManager.default.removeItem(at: tmpIndexDir) }

            var indexEnv = env
            indexEnv["GIT_INDEX_FILE"] = tmpIndexDir.appendingPathComponent("index").path

            let readTree = try runGit(gitDirArgs + ["read-tree", parentOID], env: indexEnv, remoteURL: safeRemote, cwd: bareRepo, timeoutSeconds: timeoutSeconds)
            guard readTree.exitCode == 0 else {
                throw GitPushError(code: "git_read_tree_failed", message: sanitizeText(readTree.stderr, remoteURL: safeRemote))
            }

            let hashRes = try runGit(gitDirArgs + ["hash-object", "-w", "--stdin"], env: indexEnv, remoteURL: safeRemote, input: merged, cwd: bareRepo, timeoutSeconds: timeoutSeconds)
            guard hashRes.exitCode == 0 else {
                throw GitPushError(code: "git_hash_object_failed", message: sanitizeText(hashRes.stderr, remoteURL: safeRemote))
            }
            let blobOID = hashRes.stdout.trimmingCharacters(in: .whitespacesAndNewlines)

            let updRes = try runGit(gitDirArgs + ["update-index", "--add", "--cacheinfo", "100644,\(blobOID),\(relPath)"], env: indexEnv, remoteURL: safeRemote, cwd: bareRepo, timeoutSeconds: timeoutSeconds)
            guard updRes.exitCode == 0 else {
                throw GitPushError(code: "git_update_index_failed", message: sanitizeText(updRes.stderr, remoteURL: safeRemote))
            }

            let writeTree = try runGit(gitDirArgs + ["write-tree"], env: indexEnv, remoteURL: safeRemote, cwd: bareRepo, timeoutSeconds: timeoutSeconds)
            guard writeTree.exitCode == 0 else {
                throw GitPushError(code: "git_write_tree_failed", message: sanitizeText(writeTree.stderr, remoteURL: safeRemote))
            }
            let treeOID = writeTree.stdout.trimmingCharacters(in: .whitespacesAndNewlines)

            let msg = "events(\(safeCollector)): append \(newEvents.count) event(s)"
            let commitRes = try runGit(gitDirArgs + ["-c", "commit.gpgsign=false", "commit-tree", treeOID, "-p", parentOID, "-m", msg], env: env, remoteURL: safeRemote, cwd: bareRepo, timeoutSeconds: timeoutSeconds)
            guard commitRes.exitCode == 0 else {
                throw GitPushError(code: "git_commit_tree_failed", message: sanitizeText(commitRes.stderr, remoteURL: safeRemote))
            }
            let commitOID = commitRes.stdout.trimmingCharacters(in: .whitespacesAndNewlines)

            let pushRes = try runGitNetworkWithRetry(
                gitDirArgs + ["push", "--", safeRemote, "\(commitOID):refs/heads/\(safeBranch)"],
                env: env,
                remoteURL: safeRemote,
                cwd: bareRepo,
                timeoutSeconds: timeoutSeconds
            )
            if pushRes.exitCode == 0 {
                return GitPushResult(
                    didPush: true,
                    appended: newEvents.count,
                    skippedDuplicates: skipped,
                    totalIncoming: events.count,
                    commitOID: commitOID,
                    attempts: attempt,
                    targetPath: relPath
                )
            }

            lastPushErr = sanitizeText(pushRes.stderr, remoteURL: safeRemote)
            if isNonFastForward(lastPushErr) && attempt < maxAttempts {
                continue
            }
            if isNonFastForward(lastPushErr) {
                throw GitPushError(code: "non_fast_forward", message: "Push rejected after \(maxAttempts) attempts: \(lastPushErr)")
            }
            throw GitPushError(code: "git_push_failed", message: lastPushErr.isEmpty ? "git push failed" : lastPushErr)
        }
        throw GitPushError(code: "non_fast_forward", message: lastPushErr.isEmpty ? "Push retries exhausted" : lastPushErr)
    }

    public static func checkRemoteReachable(remoteURL: String, branch: String, timeoutSeconds: TimeInterval = 15.0) -> (ok: Bool, detail: String) {
        guard let safeRemote = try? validateRemoteURL(remoteURL),
              let safeBranch = try? validateBranch(branch)
        else {
            return (false, "Invalid remote URL or branch name")
        }
        var env = ProcessInfo.processInfo.environment
        env["GIT_TERMINAL_PROMPT"] = "0"
        do {
            let res = try runGit(
                ["ls-remote", "--heads", "--", safeRemote, "refs/heads/\(safeBranch)"],
                env: env,
                remoteURL: safeRemote,
                timeoutSeconds: timeoutSeconds
            )
            if res.exitCode == 0 {
                let found = !res.stdout.trimmingCharacters(in: .whitespacesAndNewlines).isEmpty
                return found ? (true, "Branch \(safeBranch) reachable") : (false, "Branch \(safeBranch) not found on remote")
            }
            return (false, sanitizeText(res.stderr, remoteURL: safeRemote))
        } catch let err as GitPushError {
            return (false, "\(err.code): \(err.message)")
        } catch {
            return (false, error.localizedDescription)
        }
    }

    private static func dedupeIncoming(existingIDs: Set<String>, incoming: [CapturedEvent]) -> ([CapturedEvent], Int) {
        var seen = existingIDs
        var accepted: [CapturedEvent] = []
        var skipped = 0
        for item in incoming {
            if item.allIDs.contains(where: { seen.contains($0) }) {
                skipped += 1
                continue
            }
            for id in item.allIDs { seen.insert(id) }
            accepted.append(item)
        }
        return (accepted, skipped)
    }

    private static func ensureBareCache(remoteURL: String, cacheDir: URL?, env: [String: String], timeoutSeconds: TimeInterval) throws -> URL {
        let root = cacheDir ?? CollectorPaths.defaultGitCacheDir
        try FileManager.default.createDirectory(at: root, withIntermediateDirectories: true)
        let initLockPath = root.appendingPathComponent(".kinako-init.lock")
        let initFD = open(initLockPath.path, O_CREAT | O_RDWR | O_NOFOLLOW | O_CLOEXEC, 0o600)
        guard initFD >= 0 else {
            throw GitPushError(code: "git_lock_failed", message: "Failed to open init lock: errno \(errno)")
        }
        defer {
            flock(initFD, LOCK_UN)
            close(initFD)
        }
        guard flock(initFD, LOCK_EX) == 0 else {
            throw GitPushError(code: "git_lock_failed", message: "Failed to lock init cache: errno \(errno)")
        }

        let digest = SHA256.hash(data: Data(sanitizeRemoteURL(remoteURL).utf8))
            .prefix(8)
            .map { String(format: "%02x", $0) }
            .joined()
        let bareRepo = root.appendingPathComponent("\(digest).git")
        if !FileManager.default.fileExists(atPath: bareRepo.appendingPathComponent("HEAD").path) {
            let initRes = try runGit(["init", "--bare", bareRepo.path], env: env, remoteURL: remoteURL, cwd: root, timeoutSeconds: timeoutSeconds)
            guard initRes.exitCode == 0 else {
                throw GitPushError(code: "git_init_failed", message: sanitizeText(initRes.stderr, remoteURL: remoteURL))
            }
        }
        return bareRepo
    }

    private static func validateBranch(_ branch: String) throws -> String {
        let ns = branch as NSString
        let hasBad = badBranchRegex.firstMatch(in: branch, range: NSRange(location: 0, length: ns.length)) != nil
        guard !branch.isEmpty,
              !branch.hasPrefix("-"),
              !branch.hasPrefix("/"),
              !branch.hasSuffix("/"),
              !branch.hasSuffix("."),
              !branch.hasSuffix(".lock"),
              !hasBad
        else {
            throw GitPushError(code: "invalid_branch", message: "Invalid Git branch name: \(branch)")
        }
        return branch
    }

    private static func validateRemoteURL(_ remoteURL: String) throws -> String {
        let cleaned = remoteURL.trimmingCharacters(in: .whitespacesAndNewlines)
        guard !cleaned.isEmpty, !cleaned.hasPrefix("-") else {
            throw GitPushError(code: "invalid_remote", message: "Git remote URL must be non-empty and not start with '-'.")
        }
        return cleaned
    }

    private static func isNonFastForward(_ stderr: String) -> Bool {
        let lowered = stderr.lowercased()
        return nonFFTokens.contains(where: { lowered.contains($0) })
    }

    private static func isTransientNetworkError(_ stderr: String) -> Bool {
        let lowered = stderr.lowercased()
        return transientNetworkTokens.contains(where: { lowered.contains($0) })
    }

    private static func runGitNetworkWithRetry(
        _ args: [String],
        env: [String: String],
        remoteURL: String,
        cwd: URL? = nil,
        timeoutSeconds: TimeInterval,
        maxRetries: Int = 3
    ) throws -> GitCommandOutput {
        var lastOutput: GitCommandOutput?
        for retry in 1 ... max(1, maxRetries) {
            let res = try runGit(args, env: env, remoteURL: remoteURL, cwd: cwd, timeoutSeconds: timeoutSeconds)
            lastOutput = res
            if res.exitCode == 0 { return res }
            if isTransientNetworkError(res.stderr), retry < maxRetries {
                Thread.sleep(forTimeInterval: Double(retry))
                continue
            }
            return res
        }
        return lastOutput!
    }

    private struct GitCommandOutput {
        let exitCode: Int32
        let stdoutData: Data
        let stderrData: Data
        var stdout: String { String(data: stdoutData, encoding: .utf8) ?? "" }
        var stderr: String { String(data: stderrData, encoding: .utf8) ?? "" }
    }

    private static func runGit(
        _ args: [String],
        env: [String: String],
        remoteURL: String,
        input: Data? = nil,
        cwd: URL? = nil,
        timeoutSeconds: TimeInterval
    ) throws -> GitCommandOutput {
        let proc = Process()
        proc.executableURL = URL(fileURLWithPath: "/usr/bin/git")
        proc.arguments = args
        proc.environment = env
        if let cwd { proc.currentDirectoryURL = cwd }

        let outPipe = Pipe()
        let errPipe = Pipe()
        proc.standardOutput = outPipe
        proc.standardError = errPipe

        var inPipe: Pipe?
        if input != nil {
            let p = Pipe()
            proc.standardInput = p
            inPipe = p
        }

        do {
            try proc.run()
        } catch {
            throw GitPushError(code: "git_exec_failed", message: "Failed to run git: \(error.localizedDescription)")
        }

        let group = DispatchGroup()
        final class DataBox: @unchecked Sendable { var data = Data() }
        let outBox = DataBox()
        let errBox = DataBox()

        group.enter()
        DispatchQueue.global(qos: .userInitiated).async {
            outBox.data = outPipe.fileHandleForReading.readDataToEndOfFile()
            group.leave()
        }
        group.enter()
        DispatchQueue.global(qos: .userInitiated).async {
            errBox.data = errPipe.fileHandleForReading.readDataToEndOfFile()
            group.leave()
        }
        if let input, let inPipe {
            group.enter()
            DispatchQueue.global(qos: .userInitiated).async {
                inPipe.fileHandleForWriting.write(input)
                try? inPipe.fileHandleForWriting.close()
                group.leave()
            }
        }

        let deadline = DispatchTime.now() + timeoutSeconds
        let exitSem = DispatchSemaphore(value: 0)
        DispatchQueue.global(qos: .userInitiated).async {
            proc.waitUntilExit()
            exitSem.signal()
        }

        let subcommand = args.first(where: { !$0.hasPrefix("-") && !$0.hasPrefix("/") && !($0.contains("/")) }) ?? "git"
        if exitSem.wait(timeout: deadline) == .timedOut {
            proc.terminate()
            if exitSem.wait(timeout: .now() + 1.0) == .timedOut {
                kill(proc.processIdentifier, SIGKILL)
                _ = exitSem.wait(timeout: .now() + 1.0)
            }
            _ = group.wait(timeout: .now() + 2.0)
            let target = remoteURL.isEmpty ? "<git-remote>" : sanitizeRemoteURL(remoteURL)
            throw GitPushError(code: "git_timeout", message: "git \(subcommand) timed out after \(Int(timeoutSeconds))s for \(target)")
        }
        guard group.wait(timeout: .now() + 5.0) == .success else {
            let target = remoteURL.isEmpty ? "<git-remote>" : sanitizeRemoteURL(remoteURL)
            throw GitPushError(code: "git_io_timeout", message: "git \(subcommand) pipe drain timed out for \(target)")
        }

        return GitCommandOutput(exitCode: proc.terminationStatus, stdoutData: outBox.data, stderrData: errBox.data)
    }
}
