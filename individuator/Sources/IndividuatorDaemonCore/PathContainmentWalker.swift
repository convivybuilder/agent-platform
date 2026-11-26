import Foundation
#if canImport(Darwin)
import Darwin
#else
import Glibc
#endif

/// What `PathContainmentWalker.resolve` answers (platform/contracts/
/// deck-keel-wire, platform/contracts/session-agent-api).
public enum PathContainmentOutcome: Equatable {
    /// Every component resolved inside an admitted root, with no symlink
    /// anywhere in the chain, and the leaf exists. Carries the file
    /// descriptor the walk already opened on that leaf — the caller owns
    /// it, must close it, and must read or write through it rather than
    /// reopening the path by name. A verdict handed back on its own, for
    /// the caller to act on later by reopening the path, would describe a
    /// filesystem state that can change before that later open
    /// (platform/contracts/session-agent-api: containment is checked at
    /// the point of open).
    case opened(fd: Int32)
    /// The path resolved entirely within an admitted root and its leaf (or
    /// an intermediate component on the way to it) is absent.
    case noSuchPath
    /// The path is outside every admitted root, or a component along the
    /// way to a root-contained path is a symlink that would carry the walk
    /// outside one.
    case contained
}

/// Resolves a path against a set of admitted roots AT THE POINT OF OPEN —
/// the check and the open are the same syscall, never a `stat` followed by
/// a separate open a caller could race between (platform/contracts/deck-
/// keel-wire, "the component walk must ABORT at the first containment
/// failure, rather than resolving or stat-ing anything past it").
///
/// No verb in this item takes a path yet; this type exists so the sixteen
/// session verbs that will have one use this already-tested walker rather
/// than each inventing their own. A verb MUST read or write through the
/// descriptor an `.opened` outcome carries and must never reopen the path
/// by name afterward — reopening re-admits the race this walker exists to
/// close. Mirrors the fd-chained, `O_NOFOLLOW`-per-component shape
/// `lib/agent-platform/session_files.py` already uses for `read-file`/
/// `write-file` — read that module's own doc comment for the full
/// reasoning; it is not duplicated here.
///
/// TWO PHASES, AND ONLY THE SECOND TOUCHES THE FILESYSTEM. A path lexically
/// outside every root in `admittedRoots` answers `.contained` without a
/// single filesystem call: this is what makes an existing and a missing
/// target outside the roots indistinguishable (deck-keel-wire, "Case two —
/// `contained` against `no_such_path`"), since neither is ever looked up.
/// A path lexically inside a root is then walked one directory component
/// at a time, opened with `O_DIRECTORY | O_NOFOLLOW`, chained by file
/// descriptor rather than by name — a symlink sitting at ANY component
/// fails that component's own open with `ELOOP` before the walk ever names,
/// let alone opens or stats, the component after it.
public enum PathContainmentWalker {
    /// Test-only seam: fires once per directory component this walk
    /// actually opens, in the order it opens them — never passed by a
    /// production caller. Lets a test prove the walk never reaches a
    /// component beyond the first one that escapes a root, rather than
    /// trusting the final outcome alone to show that.
    public static func resolve(
        path: String, admittedRoots: [String],
        onComponentOpened: (String) -> Void = { _ in }
    ) -> PathContainmentOutcome {
        guard let (root, components) = admittedComponents(path: path, admittedRoots: admittedRoots) else {
            return .contained
        }
        return walk(root: root, components: components, onComponentOpened: onComponentOpened)
    }

    // MARK: - phase 1: lexical admission, no filesystem access

    /// The admitted root `path` lexically starts with, and the components
    /// between that root and the leaf — refusing only what is refusable
    /// from the string alone (a relative path, a `..` segment, which would
    /// let the fd-relative walk below climb back out through a directory's
    /// own parent link with no symlink involved at all, or a path that does
    /// not start with any admitted root). Never resolves or stats anything:
    /// `walk` below is the only place a symlink is actually checked, and it
    /// checks by opening, not by looking first.
    private static func admittedComponents(path: String, admittedRoots: [String]) -> (root: String, components: [String])? {
        guard path.hasPrefix("/") else { return nil }
        let parts = path.split(separator: "/").map(String.init)
        guard !parts.isEmpty, !parts.contains("..") else { return nil }

        for root in admittedRoots {
            guard root.hasPrefix("/") else { continue }
            let rootParts = root.split(separator: "/").map(String.init)
            guard parts.count > rootParts.count, Array(parts.prefix(rootParts.count)) == rootParts else { continue }
            return (root, Array(parts.suffix(from: rootParts.count)))
        }
        return nil
    }

    // MARK: - phase 2: the fd-chained walk

    private static func walk(
        root: String, components: [String], onComponentOpened: (String) -> Void
    ) -> PathContainmentOutcome {
        // `root` is admin-configured, never caller data, so this one open
        // is allowed to follow a symlink — the per-component O_NOFOLLOW
        // walk below starts strictly inside it.
        var currentFD = open(root, O_DIRECTORY | O_RDONLY)
        guard currentFD >= 0 else { return .noSuchPath }

        for (index, component) in components.enumerated() {
            let isLeaf = index == components.count - 1
            // `O_RDONLY` here is what the first verbs need (they read
            // files); a write-capable verb opens its leaf with its own
            // flags rather than reusing this constant.
            let flags: Int32 = isLeaf ? (O_NOFOLLOW | O_RDONLY) : (O_DIRECTORY | O_NOFOLLOW | O_RDONLY)
            let nextFD = openat(currentFD, component, flags)
            if nextFD < 0 {
                let openErrno = errno
                if openErrno == ENOENT {
                    close(currentFD)
                    return .noSuchPath
                }
                // ENOTDIR on a non-leaf component means `O_DIRECTORY`
                // refused to descend into it, which macOS reports both
                // for a regular file (lexically inside the root, no
                // symlink — `no_such_path`) and for a symlink `O_NOFOLLOW`
                // refused to follow (escaping — `contained`), so the two
                // are told apart here by checking, without following, what
                // the component actually is.
                if openErrno == ENOTDIR && !isLeaf {
                    let outcome = classifyNonDirectoryComponent(parentFD: currentFD, component: component)
                    close(currentFD)
                    return outcome
                }
                close(currentFD)
                // ELOOP (a symlink at the leaf position, where no
                // `O_DIRECTORY` is set) means the walk stops here and
                // never names the component after it. Any other,
                // unexplained open failure fails closed the same way:
                // never read as "this path exists within the admitted
                // roots".
                return .contained
            }
            close(currentFD)
            currentFD = nextFD
            onComponentOpened(component)
        }
        // `currentFD` is now the leaf's own descriptor, already opened
        // `O_NOFOLLOW`-safe above; the caller owns it from here and must
        // close it.
        return .opened(fd: currentFD)
    }

    /// Tells apart the two things an `ENOTDIR` on a non-leaf, `O_DIRECTORY`-
    /// refused `openat` can mean, by checking — without following — what
    /// `component` actually is. Uses `AT_SYMLINK_NOFOLLOW` rather than the
    /// `openat` that already failed, so this never follows a symlink
    /// either; it only classifies a failure the walk has already stopped
    /// on, never continues the walk past it.
    private static func classifyNonDirectoryComponent(parentFD: Int32, component: String) -> PathContainmentOutcome {
        var info = stat()
        guard fstatat(parentFD, component, &info, AT_SYMLINK_NOFOLLOW) == 0 else {
            // The component that just produced ENOTDIR is gone by the
            // time this runs (a concurrent remove) — fail closed the same
            // way every other unexplained failure here does.
            return .contained
        }
        return (info.st_mode & S_IFMT) == S_IFLNK ? .contained : .noSuchPath
    }
}
