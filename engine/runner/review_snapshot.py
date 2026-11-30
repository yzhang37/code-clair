"""review_snapshot.py 固定审核版本及范围；正文保存在独立视图，读取时才解码。"""

from __future__ import annotations

import hashlib
import json
import os
from pathlib import Path, PurePosixPath
import shutil
import stat
import subprocess
import tempfile
from dataclasses import dataclass, field
from collections.abc import Mapping

from source_content import decode_source


class SnapshotError(ValueError):
    pass


class SnapshotConflict(SnapshotError):
    def __init__(self, details):
        self.details = details
        super().__init__("The proposed merge has conflicts; the working repository was not changed.")


def _path(value):
    """_path() 只接受仓库内的规范相对路径，禁止用快照接口读取宿主系统文件。"""
    value = str(value)
    parts = PurePosixPath(value).parts
    if not value or value.startswith("/") or "\0" in value or "\\" in value or any(
            part in (".", "..", ".git") for part in parts) or "/".join(parts) != value:
        raise SnapshotError(f"Unsafe snapshot path: {value!r}")
    return value


def _git(repo, *args, index=None, git_dir=None, data=None, check=True):
    """_git() 将所有索引写入限制在调用方的私有索引，并禁用安装仓库的 Git hooks。"""
    env = dict(os.environ)
    env["GIT_NO_REPLACE_OBJECTS"] = "1"
    if index is not None:
        env["GIT_INDEX_FILE"] = str(index)
    command = ["git", "-c", "core.hooksPath=/dev/null", "-c", "core.quotePath=false", "-C", str(repo)]
    if git_dir is not None:
        command += [f"--git-dir={git_dir}", f"--work-tree={repo}"]
    result = subprocess.run(command + list(args), input=data, capture_output=True, env=env)
    if check and result.returncode:
        raise SnapshotError(result.stderr.decode("utf-8", "replace").strip() or "Git snapshot operation failed")
    return result


def _oid(repo, reference, git_dir=None, *, kind="tree", optional=False):
    result = _git(repo, "rev-parse", "--verify", "--end-of-options", f"{reference}^{{{kind}}}",
                  git_dir=git_dir, check=not optional)
    return result.stdout.decode().strip() if result.returncode == 0 else None


def _names(raw):
    return [part.decode("utf-8", "strict") for part in raw.split(b"\0") if part]


def _entries(repo, tree, git_dir=None):
    """_entries() 只读取 Git 树的元数据，保留二进制、链接和子模块而不提前读取正文。"""
    if tree is None:
        return {}
    result = {}
    for entry in _git(repo, "ls-tree", "-r", "-l", "-z", tree, git_dir=git_dir).stdout.split(b"\0"):
        if not entry:
            continue
        head, raw_path = entry.split(b"\t", 1)
        mode, kind, oid, size = head.decode().split()
        path = _path(raw_path.decode("utf-8", "strict"))
        readable = kind == "blob" and mode in ("100644", "100755")
        result[path] = {"oid": oid, "mode": mode, "kind": kind,
                        "size": int(size) if size != "-" else None, "readable": readable}
        if not readable:
            result[path]["reason"] = "symlink" if mode == "120000" else "submodule_or_special"
    return result


def _matches(repo, tree, patterns, index, git_dir=None):
    """_matches() 把筛选交给 Git pathspec；路径、目录、magic 与排除无需另一套匹配规则。"""
    if not tree:
        return set()
    _git(repo, "read-tree", tree, index=index, git_dir=git_dir)
    return set(_names(_git(repo, "ls-files", "-z", "--", *patterns,
                           index=index, git_dir=git_dir).stdout))


def _normalize_ranges(values):
    """_normalize_ranges() 将同一路径的闭区间合并，行范围是目标边界而非全文读取指令。"""
    ranges = {}
    if isinstance(values, Mapping):
        iterator = ((path, start, end) for path, pairs in values.items() for start, end in pairs)
    else:
        iterator = (str(value).rsplit(":", 2) for value in (values or ()))
    try:
        for path, start, end in iterator:
            start, end = int(start), int(end)
            if start < 1 or end < start:
                raise ValueError("invalid interval")
            ranges.setdefault(_path(path), []).append([start, end])
    except (TypeError, ValueError) as exc:
        raise SnapshotError("Line ranges must use path:start:end with positive inclusive bounds") from exc
    for path, pairs in ranges.items():
        merged = []
        for start, end in sorted(pairs):
            if merged and start <= merged[-1][1] + 1:
                merged[-1][1] = max(end, merged[-1][1])
            else:
                merged.append([start, end])
        ranges[path] = merged
    return ranges


def _capture_working(repo, state, includes, git_dir, actual_index):
    """_capture_working() 用私有索引保存工作区，包括未暂存、未跟踪以及明确点名的忽略文件。

    首轮从真实索引复制 Git stat 缓存，后续复用上轮缓存；git add 扫描路径元数据，只为它判定改变的正文建对象。
    因此没有 Python 全仓哈希，也不承诺首次捕获只读差异；Git 的正常 clean filter 语义仍适用。
    真实索引、HEAD 与业务分支均不写入；索引副本不含任何审核通过含义。
    """
    cache_key = hashlib.sha256(str(repo).encode()).hexdigest()[:20]
    cache = state / f"capture-{cache_key}.index"
    with tempfile.TemporaryDirectory(prefix="capture-", dir=state) as scratch:
        index = Path(scratch) / "index"
        source = cache if cache.exists() else actual_index
        if source is not None and source.exists():
            shutil.copyfile(source, index)
        else:
            _git(repo, "read-tree", "--empty", index=index, git_dir=git_dir)
        # 真实索引中新加入但被忽略的文件也已获得 Git 跟踪授权，缓存不能把它们遗失。
        tracked = set(_names(_git(repo, "ls-files", "--cached", "-z", git_dir=git_dir).stdout)) if actual_index else set()
        cached = set(_names(_git(repo, "ls-files", "--cached", "-z", index=index, git_dir=git_dir).stdout))
        ignored_cached = set(_names(_git(repo, "ls-files", "--cached", "--ignored", "--exclude-standard", "-z",
                                        index=index, git_dir=git_dir).stdout)) - tracked
        for offset in range(0, len(ignored_cached), 200):
            _git(repo, "update-index", "--force-remove", "--", *sorted(ignored_cached)[offset:offset + 200],
                 index=index, git_dir=git_dir)
        statuses = _names(_git(repo, "ls-files", "-v", "-z", index=index, git_dir=git_dir).stdout)
        assumed = [entry[2:] for entry in statuses if entry[0].islower()]
        sparse_present = [entry[2:] for entry in statuses if entry[0].upper() == "S"
                          and ((repo / entry[2:]).is_file() or (repo / entry[2:]).is_symlink())]
        # 用户索引的性能提示不能把实际存在的修改从 working 审核隐藏，故只在副本清除这些提示。
        # sparse checkout 未落盘项仍保留 Git 对象，不把缺席误判为用户删除文件。
        for option, paths in (("--no-assume-unchanged", assumed), ("--no-skip-worktree", sparse_present)):
            for offset in range(0, len(paths), 200):
                _git(repo, "update-index", option, "--", *paths[offset:offset + 200], index=index, git_dir=git_dir)
        new_tracked = [path for path in tracked - cached if (repo / path).exists() or (repo / path).is_symlink()]
        for offset in range(0, len(new_tracked), 200):
            _git(repo, "add", "-f", "--", *new_tracked[offset:offset + 200], index=index, git_dir=git_dir)
        _git(repo, "add", "--sparse", "-A", "--", ".", index=index, git_dir=git_dir)
        if includes:
            explicit = _names(_git(repo, "ls-files", "--others", "--ignored", "--exclude-standard", "-z", "--", *includes,
                                   index=index, git_dir=git_dir).stdout)
            for offset in range(0, len(explicit), 200):
                _git(repo, "add", "-f", "--", *explicit[offset:offset + 200], index=index, git_dir=git_dir)
        tree = _git(repo, "write-tree", index=index, git_dir=git_dir).stdout.decode().strip()
        shutil.copyfile(index, cache)
        return tree


def _commit(repo, tree, parent, git_dir=None):
    """_commit() 用私有引用保活审核对象，绝不切换或创建业务分支。"""
    # 相同树也可能来自不同历史位置，合并候选必须保留本次父提交，不能复用另一条历史的快照提交。
    ref = f"refs/clarity/reviews/snapshots/{tree}-{parent or 'root'}"
    existing = _oid(repo, ref, git_dir, kind="commit", optional=True)
    if existing and _oid(repo, existing, git_dir) == tree:
        return existing
    # 身份只用于不可发布的快照提交，不修改仓库或用户的 Git 配置。
    env = {"GIT_AUTHOR_NAME": "Clarity snapshot", "GIT_AUTHOR_EMAIL": "review@clarity.invalid",
           "GIT_COMMITTER_NAME": "Clarity snapshot", "GIT_COMMITTER_EMAIL": "review@clarity.invalid"}
    args = ["git", "-c", "core.hooksPath=/dev/null", "-C", str(repo)]
    if git_dir:
        args += [f"--git-dir={git_dir}", f"--work-tree={repo}"]
    args += ["commit-tree", tree]
    if parent:
        args += ["-p", parent]
    result = subprocess.run(args, input=b"Clarity fixed review snapshot\n", capture_output=True,
                            env={**os.environ, **env})
    if result.returncode:
        raise SnapshotError(result.stderr.decode("utf-8", "replace"))
    commit = result.stdout.decode().strip()
    _git(repo, "update-ref", ref, commit, git_dir=git_dir)
    return commit


def _materialize(repo, tree_files, view, git_dir=None):
    """_materialize() 一次流式写出普通 blob，不调用 checkout，不创建可越界的符号链接。

    内存仅保留单个 64 KiB 数据块与文件元数据，磁盘成本为该视图的普通文件总字节数。
    编码前缀探测只标注可能不可读的内容；真正读取仍完整严格解码，不能由前缀冒充完成审核。
    """
    view.mkdir(parents=True, exist_ok=True)
    command = ["git", "-C", str(repo)]
    if git_dir:
        command += [f"--git-dir={git_dir}"]
    process = subprocess.Popen(command + ["cat-file", "--batch"], stdin=subprocess.PIPE,
                               stdout=subprocess.PIPE, stderr=subprocess.PIPE)
    try:
        for path, entry in tree_files.items():
            if not entry["readable"]:
                continue
            process.stdin.write((entry["oid"] + "\n").encode())
            process.stdin.flush()
            header = process.stdout.readline().decode().split()
            if len(header) != 3 or header[1] != "blob":
                raise SnapshotError(f"Missing frozen blob for {path}")
            remaining = int(header[2])
            target = view.joinpath(*PurePosixPath(path).parts)
            target.parent.mkdir(parents=True, exist_ok=True)
            prefix = b""
            with target.open("xb") as output:
                while remaining:
                    block = process.stdout.read(min(65536, remaining))
                    if not block:
                        raise SnapshotError(f"Incomplete frozen blob for {path}")
                    if len(prefix) < 8192:
                        prefix += block[:8192 - len(prefix)]
                    output.write(block)
                    remaining -= len(block)
            if process.stdout.read(1) != b"\n":
                raise SnapshotError(f"Invalid frozen blob delimiter for {path}")
            text, encoding = decode_source(prefix, final=False)
            if text is None:
                entry.update(readable=False, reason=encoding)
            else:
                entry["encoding"] = encoding
            target.chmod(0o444)
    except Exception:
        process.kill()
        raise
    finally:
        process.stdin.close()
        if process.wait() != 0:
            raise SnapshotError(process.stderr.read().decode("utf-8", "replace"))
        process.stdout.close()
        process.stderr.close()


def _open_beneath(root, path):
    """_open_beneath() 逐层锁定目录描述符且不跟随链接，读固定视图与无 Git 捕获使用同一边界。"""
    flags = os.O_RDONLY | getattr(os, "O_NOFOLLOW", 0) | getattr(os, "O_NONBLOCK", 0)
    directory_flags = flags | getattr(os, "O_DIRECTORY", 0)
    directory = os.open(root, directory_flags)
    try:
        for part in PurePosixPath(path).parts[:-1]:
            child = os.open(part, directory_flags, dir_fd=directory)
            os.close(directory)
            directory = child
        return os.open(PurePosixPath(path).name, flags, dir_fd=directory)
    except OSError as exc:
        raise SnapshotError(f"Source cannot be safely opened: {path}") from exc
    finally:
        os.close(directory)


def _freeze_directory(repo, state, includes, excludes, scope, ranges, follow_context):
    """_freeze_directory() 在没有 Git 程序时自动流式固定普通目录，不要求用户选择另一种审核模式。

    沿用现成 .gitignore SDK 的逐目录作用域，路径/目录选择和行范围仍可直接传入；只有 Git magic 需要原生 Git。
    此罕见分支首次捕获按所选普通文件总字节流式复制并计算 Git blob 身份；不引入旧全文容量门槛。
    正文留在持久视图中而不进入任务 JSON；文件列表、身份和范围固定后，活动目录变化不混入任务。
    """
    from directory_snapshot import _ignored
    from make_integration import INCLUDE_BLOCK, LEGACY_INCLUDE_BLOCK
    from pathspec import GitIgnoreSpec

    for pattern in [*includes, *excludes]:
        if pattern.startswith(":"):
            raise SnapshotError("Git pathspec magic needs Git; file and directory selection remains available without Git.")
        normalized = pattern.rstrip("/").removeprefix("./")
        if normalized != ".":
            _path(normalized)

    def selected(name, patterns):
        for pattern in patterns:
            literal = pattern.rstrip("/").removeprefix("./")
            if literal == ".":
                return True
            if not any(char in literal for char in "*?["):
                if name == literal or name.startswith(literal + "/"):
                    return True
            elif GitIgnoreSpec.from_lines([pattern]).match_file(name):
                return True
        return False

    root_parent = state / "snapshots"
    root_parent.mkdir(exist_ok=True)
    staging = Path(tempfile.mkdtemp(prefix="freeze-directory-", dir=root_parent))
    (staging / "current").mkdir()
    (staging / "baseline").mkdir()
    files, omitted = {}, {}

    def visit(folder, inherited):
        rules = inherited
        ignore = folder / ".gitignore"
        if ignore.is_file() and not ignore.is_symlink():
            name = ignore.relative_to(repo).as_posix()
            with os.fdopen(_open_beneath(repo, name), "rb") as source:
                try:
                    patterns = source.read().decode("utf-8-sig")
                except UnicodeDecodeError as exc:
                    raise SnapshotError(f"Project .gitignore is not UTF-8 text: {name}") from exc
            rules = [*inherited, (folder, GitIgnoreSpec.from_lines(patterns.splitlines()))]
        with os.scandir(folder) as scanned:
            entries = sorted(scanned, key=lambda entry: entry.name)
        for item in entries:
            path = folder / item.name
            name = path.relative_to(repo).as_posix()
            if item.name in (".git", ".clarity") or path == state:
                omitted[name] = "review_metadata"
                continue
            _path(name)
            info = item.stat(follow_symlinks=False)
            directory = stat.S_ISDIR(info.st_mode)
            ignored = _ignored(path, directory, rules)
            forced = selected(name, includes)
            if ignored and not forced:
                descendant = directory and any(
                    any(char in pattern for char in "*?[") or pattern.startswith(name + "/") for pattern in includes)
                if not descendant:
                    omitted[name + ("/" if directory else "")] = "gitignore"
                    continue
            if directory:
                visit(path, rules)
                continue
            if stat.S_ISLNK(info.st_mode):
                raw = os.fsencode(os.readlink(path))
                files[name] = {"oid": hashlib.sha1(b"blob " + str(len(raw)).encode() + b"\0" + raw).hexdigest(),
                               "mode": "120000", "kind": "blob", "size": len(raw), "readable": False,
                               "reason": "symlink", "change": "added"}
                continue
            if not stat.S_ISREG(info.st_mode):
                omitted[name] = "unsupported_file_type"
                continue
            target = staging / "current" / name
            target.parent.mkdir(parents=True, exist_ok=True)
            with os.fdopen(_open_beneath(repo, name), "rb") as source, target.open("xb") as output:
                before = os.fstat(source.fileno())
                if not stat.S_ISREG(before.st_mode):
                    raise SnapshotError(f"Source changed to a special file: {name}")
                digest = hashlib.sha1(b"blob " + str(before.st_size).encode() + b"\0")
                prefix = b""
                for block in iter(lambda: source.read(65536), b""):
                    digest.update(block)
                    output.write(block)
                    prefix += block[:max(0, 8192 - len(prefix))]
                after = os.fstat(source.fileno())
            if (before.st_size, before.st_mtime_ns, before.st_ctime_ns) != (
                    after.st_size, after.st_mtime_ns, after.st_ctime_ns):
                raise SnapshotError(f"Source changed during capture: {name}")
            if item.name in ("Makefile", "makefile", "GNUmakefile") and before.st_size <= 8192 and prefix in (INCLUDE_BLOCK, LEGACY_INCLUDE_BLOCK):
                target.unlink()
                omitted[name] = "generated_make_entry"
                continue
            text, encoding = decode_source(prefix, final=False)
            entry = {"oid": digest.hexdigest(), "mode": "100755" if before.st_mode & 0o111 else "100644",
                     "kind": "blob", "size": before.st_size, "readable": text is not None, "change": "added"}
            entry["encoding" if text is not None else "reason"] = encoding
            files[name] = entry
            target.chmod(0o444)
    try:
        visit(repo, [])
        candidates = {path for path in files if (not includes or selected(path, includes)) and not selected(path, excludes)}
        if includes and not any(selected(path, includes) for path in files):
            raise SnapshotError("No files matched the requested include paths")
        if set(ranges) - candidates:
            raise SnapshotError("A requested line range is outside the selected review targets")
        tree = "directory:" + hashlib.sha256(json.dumps(files, sort_keys=True).encode()).hexdigest()
        options = {"target": "working", "baseline": None, "includes": includes, "excludes": excludes,
                   "scope": scope, "merge_target": None, "git_available": False, "excluded_paths": omitted}
        identity = {"repo": str(repo), "tree": tree, "targets": sorted(candidates), "ranges": ranges,
                    "follow_context": follow_context, "options": options}
        root = root_parent / hashlib.sha256(json.dumps(identity, sort_keys=True).encode()).hexdigest()
        if (root / "snapshot.json").exists():
            shutil.rmtree(staging)
            return ReviewSnapshot.load(root)
        snapshot = ReviewSnapshot(staging, repo, tree, None, files, {}, sorted(candidates), ranges,
                                  follow_context, source_kind="directory", options=options, source_tree=tree)
        snapshot.save()
        staging.rename(root)
        snapshot.root = root
        return snapshot
    except Exception:
        shutil.rmtree(staging, ignore_errors=True)
        raise


@dataclass
class ReviewSnapshot:
    root: Path
    repo: Path
    tree: str
    baseline_tree: str | None
    files: dict
    baseline_files: dict
    target_paths: list
    line_ranges: dict = field(default_factory=dict)
    follow_context: bool = True
    commit: str | None = None
    baseline_commit: str | None = None
    source_kind: str = "git"
    options: dict = field(default_factory=dict)
    source_commit: str | None = None
    source_tree: str | None = None

    def save(self):
        """save() 只持久化元数据，恢复任务不依赖调用方记住模型会话 token。"""
        data = {key: value for key, value in self.__dict__.items() if key not in ("root", "repo")}
        data.update(schema=1, repo=str(self.repo))
        temporary = self.root / "snapshot.json.tmp"
        temporary.write_text(json.dumps(data, ensure_ascii=False, indent=2), encoding="utf-8")
        temporary.replace(self.root / "snapshot.json")

    @classmethod
    def load(cls, root):
        """load() 恢复固定视图及目标列表，不再从活动工作区重新取材。"""
        root = Path(root).resolve()
        data = json.loads((root / "snapshot.json").read_text(encoding="utf-8"))
        if data.pop("schema", None) != 1:
            raise SnapshotError("Unsupported review snapshot schema")
        data["repo"] = Path(data["repo"])
        for entries in (data["files"], data["baseline_files"]):
            for path in entries:
                _path(path)
        return cls(root=root, **data)

    def read(self, path, version="current"):
        """read() 按需读取固定 blob；不可读内容返回局部原因，不把整个仓库判作失败。"""
        path = _path(path)
        if version not in ("current", "baseline"):
            raise SnapshotError("Snapshot version must be current or baseline")
        entries = self.files if version == "current" else self.baseline_files
        if path not in entries:
            raise SnapshotError(f"Path is not present in frozen {version}: {path}")
        entry = dict(entries[path])
        if not entry["readable"]:
            return {**entry, "text": None}
        descriptor = _open_beneath(self.root, version + "/" + path)
        with os.fdopen(descriptor, "rb") as stream:
            if not stat.S_ISREG(os.fstat(stream.fileno()).st_mode):
                raise SnapshotError(f"Frozen path is not a regular file: {path}")
            raw = stream.read()
        digest = hashlib.sha256 if len(entry["oid"]) == 64 else hashlib.sha1
        actual = digest(b"blob " + str(len(raw)).encode() + b"\0" + raw).hexdigest()
        if actual != entry["oid"]:
            raise SnapshotError(f"Frozen source identity changed: {path}")
        text, encoding = decode_source(raw)
        if text is None:
            return {**entry, "text": None, "readable": False, "reason": encoding}
        return {**entry, "text": text, "encoding": encoding}


def freeze_snapshot(repo, state, *, target="working", baseline=None, includes=(), excludes=(),
                    scope="all", line_ranges=(), follow_context=True, merge_target=None):
    """freeze_snapshot() 将当前稿或指定 Git 版本固定为隔离视图，并用 Git pathspec 固定必审范围。

    working 默认覆盖未暂存与未跟踪源码；index 只读取真实暂存稿的副本；commit 读取已存在对象。
    快照先完成捕获再确定目标列表，后台恢复始终复用同一树，后续工作区编辑不会混入该任务。
    scope=changes 取新旧树的变化路径，删除与跨目录重命名两侧分别接受同一套包含/排除边界。
    关联追踪默认开启以让 reviewer 自主取证，target_paths 则始终只包含本次授权的阻断目标。
    """
    repo, state = Path(repo).resolve(), Path(state).resolve()
    if not repo.is_dir():
        raise SnapshotError("Review source directory does not exist")
    state.mkdir(parents=True, exist_ok=True)
    includes, excludes = list(includes or ()), list(excludes or ())
    ranges = _normalize_ranges(line_ranges)
    if ranges and not includes:
        includes = list(ranges)
    if scope not in ("all", "changes"):
        raise SnapshotError("Review scope must be all or changes")
    if shutil.which("git") is None:
        if target != "working" or baseline not in (None, "empty") or merge_target:
            raise SnapshotError("Git version comparisons need Git; current directory review remains available.")
        return _freeze_directory(repo, state, includes, excludes, scope, ranges, bool(follow_context))
    detected = _git(repo, "rev-parse", "--show-toplevel", check=False)
    git_dir = None
    source_kind = "git" if detected.returncode == 0 else "directory"
    if source_kind == "git":
        repo = Path(detected.stdout.decode().strip()).resolve()
        raw_index = _git(repo, "rev-parse", "--path-format=absolute", "--git-path", "index").stdout.decode().strip()
        actual_index = Path(raw_index)
    else:
        # 非 Git 项目只在审核记录内建对象库，不初始化或更改用户目录的版本控制。
        git_dir = state / "objects.git"
        if not git_dir.exists():
            result = subprocess.run(["git", "init", "--bare", str(git_dir)], capture_output=True)
            if result.returncode:
                raise SnapshotError(result.stderr.decode("utf-8", "replace"))
        exclusions = ["/.clarity/", "/.git/"]
        if state.is_relative_to(repo):
            exclusions.append("/" + state.relative_to(repo).as_posix() + "/")
        (git_dir / "info" / "exclude").write_text("\n".join(exclusions) + "\n", encoding="utf-8")
        actual_index = None
        if target != "working" or baseline not in (None, "empty") or merge_target:
            raise SnapshotError("Git comparisons require a Git repository; directory review remains available")
    head = _oid(repo, "HEAD", git_dir, kind="commit", optional=True)
    with tempfile.TemporaryDirectory(prefix="select-", dir=state) as scratch:
        index = Path(scratch) / "index"
        if target == "working":
            tree = _capture_working(repo, state, includes, git_dir, actual_index)
        elif target == "index":
            if actual_index.exists():
                shutil.copyfile(actual_index, index)
            else:
                _git(repo, "read-tree", "--empty", index=index, git_dir=git_dir)
            tree = _git(repo, "write-tree", index=index, git_dir=git_dir).stdout.decode().strip()
        else:
            tree = _oid(repo, target, git_dir)
        commit = (_oid(repo, target, git_dir, kind="commit", optional=True)
                  if target not in ("working", "index") else None) or _commit(repo, tree, head, git_dir)
        baseline_commit = None
        if baseline == "empty":
            baseline_tree = None
        elif baseline is not None:
            baseline_tree = _oid(repo, baseline, git_dir)
            baseline_commit = _oid(repo, baseline, git_dir, kind="commit", optional=True)
        elif target in ("working", "index"):
            baseline_tree = _oid(repo, head, git_dir) if head else None
            baseline_commit = head
        else:
            baseline_tree = _oid(repo, f"{target}^", git_dir, optional=True)
            baseline_commit = _oid(repo, f"{target}^", git_dir, kind="commit", optional=True)
        source_commit, source_tree = commit, tree
        # 显式分支提交没有经过 _commit；保存 JSON 里的 OID 不会阻止 Git GC，须以私有 ref 固定两端对象。
        for retained in (source_commit, source_tree, baseline_commit, baseline_tree):
            if retained:
                _git(repo, "update-ref", f"refs/clarity/reviews/objects/{retained}", retained, git_dir=git_dir)
        if merge_target:
            baseline_commit = _oid(repo, merge_target, git_dir, kind="commit")
            baseline_tree = _oid(repo, baseline_commit, git_dir)
            merged = _git(repo, "merge-tree", "--write-tree", baseline_commit, commit, git_dir=git_dir, check=False)
            if merged.returncode:
                output = merged.stdout.decode("utf-8", "replace")
                paths = sorted({line.split("\t", 1)[1] for line in output.splitlines() if "\t" in line})
                raise SnapshotConflict({"code": "merge_conflict", "target": baseline_commit,
                                        "source": commit, "conflicts": paths, "output": output[:12000]})
            tree = merged.stdout.decode().splitlines()[0]
            commit = _commit(repo, tree, baseline_commit, git_dir)
        files = _entries(repo, tree, git_dir)
        old_files = _entries(repo, baseline_tree, git_dir)
        for path, entry in files.items():
            old = old_files.get(path)
            entry["change"] = ("added" if old is None else "unchanged"
                               if (old["oid"], old["mode"]) == (entry["oid"], entry["mode"]) else "modified")
        for path, entry in old_files.items():
            entry["change"] = "deleted" if path not in files else "modified"
        baseline_files = {path: entry for path, entry in old_files.items()
                          if path not in files or (entry["oid"], entry["mode"]) != (files[path]["oid"], files[path]["mode"])}
        if scope == "changes":
            if baseline_tree:
                candidates = set(_names(_git(repo, "diff", "--name-only", "--no-renames", "-z",
                                              baseline_tree, tree, "--", git_dir=git_dir).stdout))
            else:
                candidates = set(files)
        else:
            candidates = set(files)
        matched = _matches(repo, tree, includes, index, git_dir)
        if scope == "changes" and baseline_tree:
            matched |= _matches(repo, baseline_tree, includes, index, git_dir)
        if includes and not matched:
            raise SnapshotError("No files matched the requested include pathspec")
        if includes:
            candidates &= matched
        if excludes:
            removed = _matches(repo, tree, excludes, index, git_dir)
            if baseline_tree:
                removed |= _matches(repo, baseline_tree, excludes, index, git_dir)
            candidates -= removed
        if set(ranges) - candidates:
            raise SnapshotError("A requested line range is outside the selected review targets")
    options = {"target": target, "baseline": baseline, "includes": includes, "excludes": excludes,
               "scope": scope, "merge_target": merge_target}
    identity = json.dumps({"format": 3, "repo": str(repo), "tree": tree, "baseline_tree": baseline_tree,
                           "source_commit": source_commit, "source_tree": source_tree,
                           "targets": sorted(candidates), "ranges": ranges, "follow_context": bool(follow_context),
                           "options": options},
                          sort_keys=True).encode()
    root = state / "snapshots" / hashlib.sha256(identity).hexdigest()
    if (root / "snapshot.json").exists():
        return ReviewSnapshot.load(root)
    root.parent.mkdir(exist_ok=True)
    staging = Path(tempfile.mkdtemp(prefix="freeze-", dir=root.parent))
    try:
        _materialize(repo, files, staging / "current", git_dir)
        _materialize(repo, baseline_files, staging / "baseline", git_dir)
        snapshot = ReviewSnapshot(staging, repo, tree, baseline_tree, files, baseline_files, sorted(candidates),
                                  ranges, bool(follow_context), commit, baseline_commit, source_kind, options,
                                  source_commit=source_commit, source_tree=source_tree)
        snapshot.save()
        try:
            staging.rename(root)
        except OSError:
            if not (root / "snapshot.json").exists():
                raise
            shutil.rmtree(staging)
        snapshot.root = root
        return snapshot
    except Exception:
        shutil.rmtree(staging, ignore_errors=True)
        raise
