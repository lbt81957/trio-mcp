"""Git snapshots, patch delivery, and restricted writes."""

from __future__ import annotations

import difflib
import hashlib
import logging
import os
import re
import shutil
import stat
import subprocess
import tempfile
import uuid
from collections.abc import Callable
from contextlib import ExitStack, contextmanager
from fnmatch import fnmatchcase
from io import BytesIO
from pathlib import Path, PureWindowsPath

from trio_mcp._subprocess import CREATE_NO_WINDOW


logger = logging.getLogger(__name__)
HUNK_HEADER = re.compile(rb"^@@ -(\d+)(?:,(\d+))? \+(\d+)(?:,(\d+))? @@", re.MULTILINE)
CACHE_DIRECTORIES = (".pytest_tmp", ".pytest_cache", "__pycache__")
CACHE_PATHSPECS = tuple(f":(top,exclude,glob)**/{name}/**" for name in CACHE_DIRECTORIES) + (
    ":(top,exclude,glob)**/*.pyc",
)
LEGACY_EXCLUDE_BLOCK = ("/\n".join(CACHE_DIRECTORIES) + "/\n*.pyc\n").encode("ascii")


def git_environment(index_file: Path | None = None, object_dir: Path | None = None) -> dict[str, str]:
    env = {key: value for key, value in os.environ.items() if not key.upper().startswith("GIT_")}
    if index_file is not None:
        env["GIT_INDEX_FILE"] = str(index_file)
    if object_dir is not None:
        env["GIT_OBJECT_DIRECTORY"] = str(object_dir)
    return env


def git_run(
    cwd: Path, *args: str, check: bool = True, binary: bool = False,
    data: bytes | None = None, index_file: Path | None = None, object_dir: Path | None = None,
) -> subprocess.CompletedProcess:
    try:
        result = subprocess.run(
            ["git", "--no-optional-locks", "-C", str(cwd), *args], input=data, env=git_environment(index_file, object_dir),
            capture_output=True, check=False, creationflags=CREATE_NO_WINDOW,
        )
    except FileNotFoundError as exc:
        raise RuntimeError("Git executable not found. Install Git and add it to PATH.") from exc
    if check and result.returncode:
        detail = result.stderr.decode("utf-8", "replace").strip()
        raise RuntimeError(f"Git {args[0]} failed in {cwd}: {detail}")
    if not binary:
        result.stdout = result.stdout.decode("utf-8", "surrogateescape")
        result.stderr = result.stderr.decode("utf-8", "replace")
    return result


def git_root(cwd: Path) -> Path:
    return Path(git_run(cwd, "rev-parse", "--show-toplevel").stdout.strip()).resolve()


def remove_legacy_worktree_excludes(cwd: Path) -> None:
    # The old writer had no marker. A partial match could be the user's own rules.
    location = git_run(cwd, "rev-parse", "--path-format=absolute", "--git-path", "info/exclude").stdout.rstrip("\r\n")
    exclude = Path(location)
    if not exclude.is_file() or _is_link(exclude) or exclude.resolve() != exclude:
        return
    with exclude.open("rb") as file:
        existing = file.read()
    match = re.search(rb"^" + re.escape(LEGACY_EXCLUDE_BLOCK), existing, re.MULTILINE)
    if match:
        with exclude.open("r+b") as file:
            if file.read() == existing:
                file.seek(0)
                file.write(existing[:match.start()] + existing[match.end():])
                file.truncate()


def is_cache_artifact(relative: str) -> bool:
    parts = relative.split("/")
    return parts[-1].endswith(".pyc") or any(part in CACHE_DIRECTORIES for part in parts[:-1])


def git_paths(
    cwd: Path, command: str, *args: str, index_file: Path | None = None, object_dir: Path | None = None,
) -> list[str]:
    return git_run(cwd, command, "-z", *args, index_file=index_file, object_dir=object_dir).stdout.split("\0")[:-1]


def untracked_paths(cwd: Path) -> list[str]:
    return git_paths(cwd, "ls-files", "--others", "--exclude-standard", "--", *CACHE_PATHSPECS)


def git_patch(cwd: Path, *refs: str, object_dir: Path | None = None) -> bytes:
    return git_run(
        cwd, "diff", "--binary", "--full-index", "--no-color", "--no-renames",
        "--src-prefix=a/", "--dst-prefix=b/", "--no-ext-diff", "--no-textconv",
        "--ignore-submodules=none", *refs, "--", *CACHE_PATHSPECS, binary=True, object_dir=object_dir,
    ).stdout


def _add_paths(cwd: Path, paths: list[str], index_file: Path | None = None, object_dir: Path | None = None) -> None:
    if paths:
        git_run(
            cwd, "--literal-pathspecs", "add", "-f", "--pathspec-from-file=-", "--pathspec-file-nul",
            data=os.fsencode("\0".join(paths) + "\0"), index_file=index_file, object_dir=object_dir,
        )


def commit_snapshot(
    source: Path, target: Path, head: str, patch: bytes, untracked: list[str], limit: int,
) -> tuple[str, str, list[str]]:
    if patch:
        git_run(target, "apply", "--index", "--binary", "--whitespace=nowarn", data=patch)
    remaining = limit
    included = []
    skipped = []
    # Keep small files first so a large file cannot crowd the rest out of the snapshot.
    entries = sorted(((source / rel).lstat().st_size, rel) for rel in untracked)
    for size, rel in entries:
        original, copied = source / rel, target / rel
        is_link = original.is_symlink()
        if is_link:
            link = os.readlink(original)
            size = len(os.fsencode(link))
        elif not original.is_file():
            raise ValueError(f"Cannot snapshot an untracked entry that is not a file or symlink: {rel}")
        if size > remaining:
            skipped.append(rel)
            continue
        copied.parent.mkdir(parents=True, exist_ok=True)
        if is_link:
            copied.symlink_to(link, target_is_directory=original.is_dir())
        else:
            size = 0
            with original.open("rb") as src, copied.open("xb") as dst:
                while chunk := src.read(1024 * 1024):
                    size += len(chunk)
                    if size > remaining:
                        break
                    dst.write(chunk)
            if size > remaining:
                copied.unlink()
                skipped.append(rel)
                continue
            shutil.copymode(original, copied)
        remaining -= size
        included.append(rel)
    _add_paths(target, included)
    tree = git_run(target, "write-tree").stdout.strip()
    snapshot = git_run(
        target, "-c", "user.name=Trio", "-c", "user.email=trio@localhost", "-c", "commit.gpgsign=false",
        "commit-tree", tree, "-p", head, "-m", "trio snapshot",
    ).stdout.strip()
    git_run(target, "update-ref", "HEAD", snapshot, head)
    return snapshot, hashlib.sha256(git_patch(target, head, snapshot)).hexdigest(), sorted(skipped)


def remove_read_only(remove, entry, failure):
    entry = Path(entry)
    if os.name != "nt" or not issubclass(failure[0], PermissionError) or entry.resolve() != entry:
        raise failure[1]
    entry.chmod(stat.S_IWRITE)
    remove(entry)


@contextmanager
def temporary_workspace(prefix: str):
    root = Path(tempfile.gettempdir()).resolve()
    path = root / f"{prefix}{uuid.uuid4().hex}"
    # Inherit the per-user TEMP ACL on Windows. A private 0700 ACL may exclude a
    # restricted process token even when it can write to the parent directory.
    path.mkdir(mode=0o777 if os.name == "nt" else 0o700)
    try:
        yield path
    finally:
        try:
            if path.resolve() != path or path.parent != root:
                raise OSError(f"Temporary workspace resolves outside its expected location: {path}")
            shutil.rmtree(path, onerror=remove_read_only)
        except OSError as exc:
            logger.warning("Could not remove temporary workspace %s: %s", path, exc)


@contextmanager
def _temporary_index(cwd: Path, *, copy_index: bool = False):
    with temporary_workspace("trio-index-") as temp:
        index = temp / "index"
        if copy_index:
            original = git_run(cwd, "rev-parse", "--path-format=absolute", "--git-path", "index").stdout.strip()
            if Path(original).is_file():
                # Git uses the index mtime to detect same-timestamp file edits.
                shutil.copy2(original, index)
            else:
                git_run(cwd, "read-tree", "HEAD", index_file=index)
        else:
            git_run(cwd, "read-tree", "--empty", index_file=index)
        yield index


def changed_git_paths(cwd: Path, base: str, *refs: str, object_dir: Path | None = None) -> list[str]:
    paths = git_paths(
        cwd, "diff", "--name-only", "--no-renames", "--ignore-submodules=none", base, *refs,
        "--", *CACHE_PATHSPECS, object_dir=object_dir,
    )
    return sorted(set(paths if refs else paths + untracked_paths(cwd)))


def worker_patch(cwd: Path, base: str, *, ignored_outputs: list[str] | None = None) -> tuple[bytes, list[str]]:
    with _temporary_index(cwd, copy_index=True) as index:
        # A preview must not add the worker's uncommitted files to the repository's object store.
        existing = git_run(cwd, "rev-parse", "--path-format=absolute", "--git-path", "objects").stdout.rstrip("\r\n")
        objects = index.parent / "objects"
        (objects / "info").mkdir(parents=True)
        (objects / "info" / "alternates").write_bytes(os.fsencode(existing) + b"\n")
        git_run(cwd, "add", "-A", "--", ".", *CACHE_PATHSPECS, index_file=index, object_dir=objects)
        _add_paths(cwd, [path for path in ignored_outputs or [] if not is_cache_artifact(path)], index, objects)
        tree = git_run(cwd, "write-tree", index_file=index, object_dir=objects).stdout.strip()
        return git_patch(cwd, base, tree, object_dir=objects), changed_git_paths(cwd, base, tree, object_dir=objects)


def apply_worker_patch(cwd: Path, patch: bytes, paths: list[str]) -> list[str]:
    if not patch:
        return []
    with _temporary_index(cwd) as index:
        # Populate the temporary index from the caller's current files, including untracked ones.
        # A cached three-way merge can then fail without touching the caller's files or index.
        scratch = index.parent
        backups = {}
        expected = {}
        for rel in paths:
            target = _safe_target(cwd, rel)
            expected[rel] = _file_fingerprint(target)
            if expected[rel] is not None:
                backup = scratch / f"backup-{len(backups)}"
                shutil.copy2(target, backup)
                backups[rel] = backup
        _add_paths(cwd, list(backups), index)
        before = git_run(cwd, "write-tree", index_file=index).stdout.strip()
        args = ("apply", "--3way", "--cached", "--whitespace=nowarn")
        try:
            git_run(cwd, *args, "--check", data=patch, index_file=index)
            git_run(cwd, *args, data=patch, index_file=index)
        except RuntimeError as exc:
            raise RuntimeError(f"Cannot apply worker patch cleanly: {exc}") from exc
        after = git_run(cwd, "write-tree", index_file=index).stdout.strip()
        touched = changed_git_paths(cwd, before, after)
        if not touched:
            return []

        for entry in git_paths(cwd, "ls-files", "--stage", index_file=index):
            metadata, rel = entry.split("\t", 1)
            if rel in touched and metadata.split()[0] not in {"100644", "100755"}:
                raise ValueError(f"Worker patch contains a symlink or special file: {rel}")
        staged = scratch / "merged"
        staged.mkdir()
        git_run(
            cwd, "-c", "core.autocrlf=false", "-c", "core.eol=lf",
            "checkout-index", "--all", f"--prefix={staged.as_posix()}/", index_file=index,
        )
        # A changed path absent from the merged index is a deletion. Install those first so
        # file/directory transitions work, and undo each mutation if any later write fails.
        installs = {rel: staged / rel for rel in touched if (staged / rel).is_file()}
        for rel, replacement in installs.items():
            if rel in backups:
                _preserve_untouched_lines(cwd, rel, before, after, backups[rel], replacement)
        with _file_transaction() as (rollback, conflicts):
            for rel in sorted(touched, key=lambda path: path in installs):
                target = _safe_target(cwd, rel)

                def verify(rel=rel):
                    _require_file_state(cwd, rel, expected[rel], f"Caller changed {rel} during patch delivery.")

                verify()
                backup = backups.get(rel)
                original = backup.stat() if backup is not None else None
                written = None
                if rel in installs:
                    if target.is_dir():
                        _remove_empty_tree(cwd, target, rollback, conflicts)
                    _make_parents(cwd, target, rollback, conflicts)
                    replacement = installs[rel]
                    written = _replace_file(target, replacement, replacement.stat().st_mode, verify=verify)
                else:
                    target.unlink()
                rollback.callback(_restore_file, cwd, rel, backup, original, written, conflicts)
        return touched


def _preserve_untouched_lines(
    cwd: Path, relative: str, before: str, after: str, backup: Path, replacement: Path,
) -> None:
    original = backup.read_bytes()
    merged = replacement.read_bytes()
    if (b"\r\n" not in original and b"\r\n" not in merged) or b"\0" in original or b"\0" in merged:
        return

    # The merge compares Git's stored text. Use its hunk boundaries to restore
    # untouched working-tree bytes even when staging normalized mixed endings.
    diff = git_run(
        cwd, "--literal-pathspecs", "diff", "--text", "--no-color", "--no-ext-diff", "--no-textconv",
        "--no-renames", "--unified=0", "--inter-hunk-context=0", before, after, "--", relative, binary=True,
    ).stdout
    old_lines = BytesIO(original).readlines()
    new_lines = BytesIO(merged).readlines()
    old_end = new_end = 0
    parts = []

    def unchanged(old_stop: int, new_stop: int) -> bytes:
        old = b"".join(old_lines[old_end:old_stop])
        new = b"".join(new_lines[new_end:new_stop])
        return old if old.replace(b"\r\n", b"\n") == new.replace(b"\r\n", b"\n") else new

    for header in HUNK_HEADER.finditer(diff):
        old_start, old_count, new_start, new_count = (int(part or b"1") for part in header.groups())
        # Git gives zero-line ranges the number of the preceding line.
        old_start -= old_count > 0
        new_start -= new_count > 0
        parts.append(unchanged(old_start, new_start))
        old_end, new_end = old_start + old_count, new_start + new_count
        parts.extend(new_lines[new_start:new_end])
    parts.append(unchanged(len(old_lines), len(new_lines)))
    result = b"".join(parts)
    if result != merged:
        replacement.write_bytes(result)


@contextmanager
def _file_transaction():
    conflicts: set[str] = set()
    try:
        with ExitStack() as rollback:
            yield rollback, conflicts
            rollback.pop_all()
    except Exception as exc:
        if conflicts:
            raise ValueError(f"{exc}\nRollback conflict at: {', '.join(sorted(conflicts))}") from exc
        raise


def _make_parents(cwd: Path, target: Path, rollback: ExitStack, conflicts: set[str]) -> None:
    missing = [parent for parent in target.parents if parent.is_relative_to(cwd) and not parent.exists()]
    for parent in reversed(missing):
        parent.mkdir()
        rollback.callback(_remove_directory, cwd, parent.relative_to(cwd).as_posix(), conflicts)


def _remove_directory(cwd: Path, relative: str, conflicts: set[str]) -> None:
    try:
        _safe_target(cwd, relative).rmdir()
    except FileNotFoundError:
        pass
    except (OSError, ValueError, RuntimeError):
        conflicts.add(relative)


def _restore_directory(cwd: Path, relative: str, mode: int, conflicts: set[str]) -> None:
    try:
        _safe_target(cwd, relative).mkdir(mode)
    except (OSError, ValueError, RuntimeError):
        conflicts.add(relative)


def _remove_empty_tree(cwd: Path, target: Path, rollback: ExitStack, conflicts: set[str]) -> None:
    directories = [target.relative_to(cwd).as_posix()]
    # Check entries before descent. Windows junctions are not always listed as symlinks.
    for relative in directories:
        directory = _safe_target(cwd, relative)
        for entry in directory.iterdir():
            if _is_link(entry) or not entry.is_dir():
                raise RuntimeError(f"Cannot replace a nonempty directory: {target}")
            directories.append(entry.relative_to(cwd).as_posix())
    for relative in reversed(directories):
        directory = _safe_target(cwd, relative)
        mode = stat.S_IMODE(directory.stat().st_mode)
        directory.rmdir()
        rollback.callback(_restore_directory, cwd, relative, mode, conflicts)


class _RollbackFileChanged(ValueError):
    pass


def _restore_file(
    cwd: Path, relative: str, backup: bytes | Path | None, original: os.stat_result | None,
    written: FileFingerprint | None, conflicts: set[str],
) -> None:
    target = cwd / relative

    def verify():
        try:
            _safe_target(cwd, relative)
            initial = target.lstat()
            if written is not None and _file_fingerprint(target) == written:
                final = target.lstat()
                # An editor can replace the directory entry while the old file is being hashed.
                if os.path.samestat(initial, final) and (
                    initial.st_mode, initial.st_size, initial.st_mtime_ns, initial.st_ctime_ns,
                ) == (final.st_mode, final.st_size, final.st_mtime_ns, final.st_ctime_ns):
                    return
        except (FileNotFoundError, NotADirectoryError):
            if written is None:
                return
        except (OSError, ValueError, RuntimeError) as exc:
            raise _RollbackFileChanged(relative) from exc
        raise _RollbackFileChanged(relative)

    try:
        verify()
        if backup is None:
            target.unlink()
        else:
            _replace_file(
                target, backup, original.st_mode, verify=verify,
                times=(original.st_atime_ns, original.st_mtime_ns),
            )
    except (_RollbackFileChanged, OSError):
        conflicts.add(relative)


def _is_link(path: Path) -> bool:
    try:
        info = path.lstat()
    except (FileNotFoundError, NotADirectoryError):
        return False
    return stat.S_ISLNK(info.st_mode) or bool(
        getattr(info, "st_file_attributes", 0) & stat.FILE_ATTRIBUTE_REPARSE_POINT
    )


def _repo_relative(path: str, *, glob: bool = False) -> str:
    normalized = path.replace("\\", "/")
    parts = normalized.split("/")
    if any(
        part in {"", ".", ".."} or part.casefold() in {".git", ".trio"}
        or (not glob and (
            part[-1:] in {".", " "} or any(c in part for c in '*?<>|"') or PureWindowsPath(part).is_reserved()
        ))
        for part in parts
    ) or ":" in normalized or any(ord(c) < 32 for c in normalized):
        raise ValueError(f"Expected a repository-relative {'glob' if glob else 'file path'}: {path!r}")
    return normalized


def _safe_target(cwd: Path, relative: str) -> Path:
    if _repo_relative(relative) != relative:
        raise ValueError(f"Expected a canonical repository path: {relative!r}")
    target = cwd / relative
    parents = (path for path in reversed(target.parents) if path != cwd and path.is_relative_to(cwd))
    if any(_is_link(path) for path in parents) or _is_link(target) or target.resolve() != target:
        raise ValueError(f"Path crosses a link or changes its normalized destination: {relative}")
    return target


def forbidden_write_paths(cwd: Path, paths: list[str]) -> list[str]:
    forbidden = []
    for path in paths:
        try:
            _safe_target(cwd, path)
        except (ValueError, OSError, RuntimeError):
            forbidden.append(path)
    return forbidden


def validate_write_set(patterns: list[str] | None) -> list[str] | None:
    if patterns is None:
        return None
    return list(dict.fromkeys(_repo_relative(pattern, glob=True) for pattern in patterns))


def _segments(path: str) -> list[str]:
    return (path.casefold() if os.name == "nt" else path).split("/")


def _path_match(left: list[str], right: list[str], match_segment, *, left_is_glob: bool = False) -> bool:
    """Match segment sequences, allowing ** to consume zero or more segments."""
    pending = [(0, 0)]
    seen = set()
    while pending:
        i, j = pending.pop()
        if (i, j) in seen:
            continue
        seen.add((i, j))
        if i == len(left) and j == len(right):
            return True
        a = left[i] if i < len(left) else None
        b = right[j] if j < len(right) else None
        recursive_left = left_is_glob and a == "**"
        if recursive_left:
            pending.append((i + 1, j))
        if b == "**":
            pending.append((i, j + 1))
        if a is None or b is None:
            continue
        if recursive_left:
            pending.append((i, j + 1))
        elif b == "**":
            pending.append((i + 1, j))
        elif match_segment(a, b):
            pending.append((i + 1, j + 1))
    return False


def outside_write_set(cwd: Path, paths: list[str], patterns: list[str] | None) -> list[str]:
    forbidden = set(forbidden_write_paths(cwd, paths))
    return [
        path for path in paths
        if path in forbidden or (patterns is not None and not any(
            _path_match(_segments(path), _segments(pattern), fnmatchcase) for pattern in patterns
        ))
    ]


def write_sets_overlap(first: list[str], second: list[str]) -> bool:
    def could_match(left: str, right: str) -> bool:
        wildcard = r"[*?\[]"
        if not re.search(wildcard, left):
            return fnmatchcase(left, right)
        if not re.search(wildcard, right):
            return fnmatchcase(right, left)
        # Be conservative for two wildcard segments. Incompatible fixed text rules out overlap.
        start_left, start_right = (re.split(wildcard, part, maxsplit=1)[0] for part in (left, right))
        end_left, end_right = (re.split(r"[*?\]]", part)[-1] for part in (left, right))
        return (
            (start_left.startswith(start_right) or start_right.startswith(start_left))
            and (end_left.endswith(end_right) or end_right.endswith(end_left))
        )

    return any(_path_match(_segments(a), _segments(b), could_match, left_is_glob=True) for a in first for b in second)


FileFingerprint = tuple[int, int, str]


def _file_fingerprint(path: Path) -> FileFingerprint | None:
    try:
        info = path.lstat()
        if stat.S_ISLNK(info.st_mode):
            digest = hashlib.sha256(os.fsencode(os.readlink(path))).hexdigest()
        elif stat.S_ISREG(info.st_mode):
            with path.open("rb") as stream:
                digest = hashlib.file_digest(stream, "sha256").hexdigest()
        else:
            return None
    except (FileNotFoundError, NotADirectoryError):
        return None
    return info.st_mtime_ns, info.st_mode, digest


def _require_file_state(cwd: Path, relative: str, expected: FileFingerprint | None, error: str) -> None:
    if _file_fingerprint(_safe_target(cwd, relative)) != expected:
        raise ValueError(error)


def ignored_untracked_paths(cwd: Path) -> list[str]:
    return git_paths(
        cwd, "ls-files", "--others", "--ignored", "--exclude-standard", "--", ":(top,exclude).trio", *CACHE_PATHSPECS,
    )


def matching_ignored_paths(cwd: Path, patterns: list[str]) -> list[str]:
    if not patterns:
        return []
    globs = [_segments(pattern) for pattern in patterns]
    return sorted({
        path for path in ignored_untracked_paths(cwd)
        if any(_path_match(_segments(path), glob, fnmatchcase) for glob in globs)
    })


def copy_ignored_file(source: Path, cwd: Path, relative: str, *, overwrite: bool) -> bool:
    original = _safe_target(source, relative)
    target = _safe_target(cwd, relative)
    info = original.stat()
    if not stat.S_ISREG(info.st_mode):
        raise ValueError("Source is not a regular file.")
    if target.exists() and not target.is_file():
        raise ValueError("Destination is not a regular file.")
    existing = _file_fingerprint(target)
    if existing is not None:
        original_state = _file_fingerprint(original)
        if original_state is None:
            raise ValueError("Source changed during delivery.")
        if existing[2] == original_state[2]:
            return False
        if not overwrite:
            raise ValueError("Destination has different content. Use overwrite_ignored=True to replace it.")

    def verify():
        _require_file_state(cwd, relative, existing, f"Caller changed {relative} during ignored file delivery.")
        current = _safe_target(source, relative).stat()
        if (current.st_ino, current.st_size, current.st_mtime_ns) != (info.st_ino, info.st_size, info.st_mtime_ns):
            raise ValueError("Source changed during delivery.")

    with _file_transaction() as (rollback, conflicts):
        _make_parents(cwd, target, rollback, conflicts)
        _replace_file(target, original, info.st_mode, verify=verify)
    return True


def ignored_file_metadata(cwd: Path) -> dict[str, tuple[int, ...]]:
    # A direct dispatch can have gigabytes of ignored results. Observe writes without reading those files.
    files = {}
    for rel in ignored_untracked_paths(cwd):
        try:
            info = (cwd / rel).lstat()
        except (FileNotFoundError, NotADirectoryError):
            continue
        files[rel] = (info.st_mode, info.st_ino, info.st_size, info.st_mtime_ns, info.st_ctime_ns)
    return files


def file_fingerprints(cwd: Path, *, include_ignored: bool = False) -> dict[str, FileFingerprint]:
    files = git_paths(cwd, "ls-files", "--cached", "--others", "--exclude-standard", "--", *CACHE_PATHSPECS)
    if include_ignored:
        files.extend(ignored_untracked_paths(cwd))
    fingerprints = {}
    linked_directories = {}
    for rel in set(files):
        if rel.split("/", 1)[0].casefold() == ".trio":
            continue
        target = cwd / rel
        parents = [p for p in target.parents if p != cwd and p.is_relative_to(cwd)]
        for parent in parents:
            if parent not in linked_directories:
                linked_directories[parent] = _is_link(parent)
        if any(linked_directories[p] for p in parents):
            continue
        fingerprint = _file_fingerprint(target)
        if fingerprint is not None:
            fingerprints[rel] = fingerprint
    return fingerprints


def scoped_file(root: Path, relative: str) -> Path:
    """Resolve a file within a review directory, or raise for paths outside it."""
    target = (root / relative).resolve()
    if target == root or not target.is_relative_to(root):
        raise ValueError(f"File path must be inside {root}: {relative!r}")
    return target


def _review_text(path: Path) -> tuple[str, bool]:
    if not path.is_file():
        return "", False
    limit = 262_144
    with path.open("rb") as file:
        data = file.read(limit + 1)
    text = data[:limit].decode("utf-8", "replace").replace("\r\n", "\n").replace("\r", "\n")
    return text, len(data) > limit


def review_files(cwd: Path, files: list[str], baseline: Path | None) -> tuple[str, str]:
    parts = []
    names = []
    for name in files:
        supplied = Path(name)
        if supplied.is_absolute() and not supplied.is_relative_to(cwd):
            raise ValueError(f"File path must be inside {cwd}: {name!r}")
        rel = supplied.relative_to(cwd).as_posix() if supplied.is_absolute() else supplied.as_posix()
        names.append(rel)
        path = scoped_file(cwd, rel)
        previous = scoped_file(baseline, rel) if baseline else None
        if not path.is_file() and not (previous and previous.is_file()):
            raise ValueError(f"Review file does not exist: {rel}")
        after, after_truncated = _review_text(path)
        if previous is None:
            parts.append(f"--- FILE {rel} ---\n{after}\n--- END FILE {rel} ---\n")
            before_truncated = False
        else:
            before, before_truncated = _review_text(previous)
            diff = _text_diff(rel, before, after, previous.is_file(), path.is_file())
            scope = "the reviewed prefixes" if before_truncated or after_truncated else "both directories"
            parts.append(diff or f"{rel} has identical content in {scope}.\n")
        for label, truncated in (("current file", after_truncated), ("baseline", before_truncated)):
            if truncated:
                parts.append(f"[TRUNCATED {rel}: {label} after 262144 bytes]\n")
    return "\n".join(names), "\n".join(parts)


def _text_diff(rel: str, before: str, after: str, existed: bool, exists: bool = True) -> str:
    lines = difflib.unified_diff(
        before.splitlines(keepends=True), after.splitlines(keepends=True),
        f"a/{rel}" if existed else "/dev/null", f"b/{rel}" if exists else "/dev/null",
    )
    diff = "".join(line if line.endswith("\n") else f"{line}\n\\ No newline at end of file\n" for line in lines)
    if not diff and existed != exists:
        return f"{'Added' if exists else 'Removed'} empty file {rel}\n"
    return diff


def parse_file_blocks(response: str) -> dict[str, bytes]:
    blocks = {}
    name = None
    contents: list[str] = []
    for line in response.splitlines(keepends=True):
        marker = line.rstrip("\r\n")
        if marker.startswith("<<<FILE"):
            if name is not None or not marker.startswith("<<<FILE ") or not marker.endswith(">>>"):
                raise ValueError("Invalid or nested FILE block.")
            name = _repo_relative(marker[len("<<<FILE "):-3])
            continue
        if marker == "<<<END>>>":
            if name is None or name in blocks:
                raise ValueError(f"Unexpected end marker or duplicate FILE block: {name}")
            blocks[name] = "".join(contents).encode("utf-8")
            name, contents = None, []
        elif name is not None:
            contents.append(line)
    if name is not None:
        raise ValueError(f"Unterminated FILE block: {name}")
    return blocks


def ignored_paths(cwd: Path, paths: list[str]) -> list[str]:
    if not paths:
        return []
    result = git_run(
        cwd, "check-ignore", "--stdin", "-z", check=False, data=os.fsencode("\0".join(paths) + "\0"),
    )
    if result.returncode not in {0, 1}:
        raise RuntimeError(f"Could not check for ignored targets: {result.stderr}")
    return result.stdout.split("\0")[:-1]


def ignored_existing_paths(cwd: Path, paths: list[str]) -> list[str]:
    unsafe = set(forbidden_write_paths(cwd, paths))
    return ignored_paths(cwd, [
        path for path in paths if path not in unsafe and not is_cache_artifact(path) and (cwd / path).is_file()
    ])


def apply_file_blocks(
    cwd: Path, blocks: dict[str, bytes], before_run: dict[str, FileFingerprint] | None,
) -> tuple[list[str], str]:
    prior = {Path(rel): fingerprint for rel, fingerprint in (before_run or {}).items()}
    originals: dict[Path, tuple[bytes | None, os.stat_result | None]] = {}
    updates: dict[Path, tuple[str, bytes]] = {}
    for rel, data in blocks.items():
        target = _safe_target(cwd, rel)
        if target in updates:
            raise ValueError(f"Duplicate FILE block path: {rel}")
        existing = target.exists()
        if existing and not target.is_file():
            raise ValueError(f"FILE block target is not a regular file: {rel}")
        originals[target] = (target.read_bytes(), target.stat()) if existing else (None, None)
        updates[target] = (rel, data)
    for target in updates:
        for parent in target.parents:
            if parent in updates or (parent.is_relative_to(cwd) and parent.exists() and not parent.is_dir()):
                raise ValueError(f"FILE block has a non-directory parent: {target.relative_to(cwd)}")

    changed = []
    diff = []
    with _file_transaction() as (rollback, conflicts):
        for target, (rel, data) in updates.items():
            def verify(rel=rel):
                if before_run is not None:
                    _require_file_state(
                        cwd, rel, prior.get(Path(rel)), f"FILE block conflict: {rel} changed after dispatch began.",
                    )
                else:
                    _safe_target(cwd, rel)

            verify()
            before, info = originals[target]
            if before == data:
                continue
            _make_parents(cwd, target, rollback, conflicts)
            written = _replace_file(target, data, info.st_mode if info else None, verify=verify)
            rollback.callback(_restore_file, cwd, rel, before, info, written, conflicts)
            changed.append(rel)
            diff.append(_text_diff(
                rel, (before or b"").decode("utf-8", "replace"), data.decode("utf-8"), before is not None,
            ))
    return changed, "\n".join(diff)


def _replace_file(
    target: Path, data: bytes | Path, mode: int | None, *, verify: Callable[[], None] | None = None,
    times: tuple[int, int] | None = None,
) -> FileFingerprint:
    with tempfile.NamedTemporaryFile(dir=target.parent, delete=False) as file:
        pending = Path(file.name)
        try:
            if isinstance(data, Path):
                with data.open("rb") as source:
                    shutil.copyfileobj(source, file)
            else:
                file.write(data)
            file.close()
            if mode is not None:
                pending.chmod(stat.S_IMODE(mode))
            if times is not None:
                os.utime(pending, ns=times)
            fingerprint = _file_fingerprint(pending)
            if fingerprint is None:
                raise OSError(f"Temporary replacement disappeared: {pending}")
            if verify is not None:
                verify()
            pending.replace(target)
            return fingerprint
        finally:
            if pending.exists():
                if os.name == "nt":
                    pending.chmod(stat.S_IWRITE)
                pending.unlink()
