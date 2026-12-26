#!/usr/bin/env python3
"""setup.py 从原厂 Git 版本安装或更新宿主 sidecar，保留项目自己的 current。"""

from __future__ import annotations

import argparse
from contextlib import contextmanager, ExitStack
from datetime import datetime, timezone
import hashlib
import importlib.util
import json
import os
from pathlib import Path, PurePosixPath
import re
import shutil
import stat
import subprocess
import sys
import tempfile
import types

sys.dont_write_bytecode = True


# 兼容旧版下载入口只取得 setup.py 的情况；界面资源尚未取得时以英文原始消息回退。
try:
    from engine.runner.i18n import tr
except ModuleNotFoundError:
    def tr(message: str, **values) -> str:
        """tr() 在独立启动尚无界面包时回退英文，不改变安装选择或资料内容。"""
        return message.format(**values) if values else message


# 普通宿主用户只维护自己的项目；首次安装从原厂 HTTPS 获取版本，避免要求他们另养源码工作树。
# 维护者及需要本地同步的用户仍可用 --source 明确选入自己的 Git 仓库，既有安装继续沿用其已选来源。
DEFAULT_SOURCE = "https://github.com/yzhang37/code-clair.git"


class SetupError(Exception):
    """SetupError 表示交付条件不足，不代表目标项目代码有问题。"""


def git(directory: Path, *arguments: str) -> bytes:
    """git() 用显式目录取得版本事实，不继承提交时临时索引或其他仓库的路径覆盖。"""
    environment = dict(os.environ)
    for key in ("GIT_DIR", "GIT_WORK_TREE", "GIT_INDEX_FILE", "GIT_COMMON_DIR",
                "GIT_OBJECT_DIRECTORY", "GIT_ALTERNATE_OBJECT_DIRECTORIES"):
        environment.pop(key, None)
    environment["GIT_TERMINAL_PROMPT"] = "0"
    result = subprocess.run(["git", "-C", str(directory), *arguments],
                            capture_output=True, env=environment)
    if result.returncode:
        raise SetupError(result.stderr.decode(errors="replace").strip() or tr('Git operation failed.'))
    return result.stdout


def repository_paths(requested: Path) -> tuple[Path, Path, Path | None]:
    """repository_paths() 固定用户指定目录；Git 只提供本地状态位置，不改变安装目标或创建仓库。

    已有 Git 根目录沿用原来的控制目录，以保留审核配置和历史；其他目录把本机状态留在 sidecar 内。
    """
    repo = requested.expanduser().resolve()
    if not repo.is_dir():
        raise SetupError(tr('Installation target directory does not exist: ') + str(repo))
    root = git_root(repo)
    if root != repo:
        return repo, repo / ".clarity/.local", None
    values = [Path(git(repo, "rev-parse", *arguments).decode().strip())
              for arguments in (("--git-common-dir",), ("--git-path", "hooks"))]
    common, hooks = [(value if value.is_absolute() else repo / value).resolve() for value in values]
    local = repo / ".clarity/.local"
    state = local if (local / "installation.json").is_file() else common / "clarity"
    return repo.resolve(), state, hooks


def git_root(target: Path) -> Path | None:
    """git_root() 只检测当前目录所属 Git 工作树，不把没有 Git 当作软件无法安装。"""
    try:
        return Path(git(target, "rev-parse", "--show-toplevel").decode().strip()).resolve()
    except SetupError:
        return None


def existing_installation(target: Path) -> bool:
    """existing_installation() 只认常规 sidecar 目录，使删去部分程序后仍能沿已有安装入口补回。"""
    sidecar = target / ".clarity"
    return sidecar.is_dir() and not sidecar.is_symlink()


def ask(message: str, choices: dict[str, str], default: str) -> str:
    """ask() 在终端读取一次明确选择；回车或非交互输入结束采用显示的默认值。

    下载入口可能占用标准输入，因此优先从控制终端读取；没有控制终端时仍支持管道和自动化输入。
    """
    try:
        terminal = open("/dev/tty", "r", encoding="utf-8")
    except OSError:
        terminal = None
    try:
        while True:
            print(message, end="", flush=True)
            answer = (terminal.readline() if terminal else sys.stdin.readline()).strip().lower()
            if not answer:
                return default
            if answer in choices:
                return choices[answer]
            print(tr('Enter one of the displayed choices, or press Enter for the default.'))
    finally:
        if terminal:
            terminal.close()


def sidecar_ignore() -> bytes:
    """sidecar_ignore() 将本机缓存和运行记录排除在跟踪之外，Git 以后才建立时也不会误收这些状态。"""
    return b"/.local/\n__pycache__/\n*.py[cod]\n.DS_Store\n"


def read_file(path: Path) -> tuple[bytes, int] | None:
    """read_file() 只取得常规文件的原文字节和权限，拒绝链接及目录占用文件接点。"""
    if not os.path.lexists(path):
        return None
    if path.is_symlink() or not path.is_file():
        raise SetupError(tr('Not a manageable regular file: ') + str(path))
    return path.read_bytes(), stat.S_IMODE(path.stat().st_mode)


def safe_parents(path: Path) -> None:
    """safe_parents() 拒绝沿已有符号链接写入，防止普通 sidecar 路径实际指向外部资料。"""
    for parent in path.parents:
        if parent.is_symlink() or (parent.exists() and not parent.is_dir()):
            raise SetupError(tr('Installation path traverses a link or non-directory: ') + str(parent))


def fingerprint(value: tuple[bytes, int]) -> dict:
    """fingerprint() 将正文与权限一并登记，使本地改动不会在下次更新时被静默覆盖。"""
    content, mode = value
    return {"sha256": hashlib.sha256(content).hexdigest(), "mode": mode}


def encoded(value: dict) -> bytes:
    """encoded() 保存可直接阅读的安装事实，不把记录写成新的规则或审核依据。"""
    return (json.dumps(value, ensure_ascii=False, indent=2) + "\n").encode("utf-8")


def factory_path(name: str) -> bool:
    """factory_path() 限定持续更新的原厂文件；current 仅首装复制，不纳入后续覆盖清单。"""
    path = PurePosixPath(name)
    return (not path.is_absolute() and ".." not in path.parts
            and (name in {"setup.py", "README.md", "update"} or name.startswith(("engine/", "initial/"))))


def snapshot(cache: Path, commit: str) -> dict[str, tuple[bytes, int]]:
    """snapshot() 从固定 commit 读取程序与 initial；首次资料另取同版 current，不纳入覆盖清单。

    只接受普通 Git blob；工作树未提交修改和符号链接都不会混入这份版本。
    """
    files = {}
    for entry in git(cache, "ls-tree", "-rz", commit).split(b"\0"):
        if not entry:
            continue
        header, raw_name = entry.split(b"\t", 1)
        name = raw_name.decode("utf-8")
        if not factory_path(name):
            continue
        mode, kind, oid = header.decode().split()
        if kind != "blob" or mode not in {"100644", "100755"}:
            raise SetupError(tr('Release entry is not a regular file: ') + name)
        files[name] = (git(cache, "cat-file", "blob", oid), 0o755 if mode == "100755" else 0o644)
    return files


def current_seed(cache: Path, commit: str) -> dict[str, tuple[bytes, int]]:
    """current_seed() 从同一发布 commit 取得首次规则和案例，绝不混入维护者未提交的工作树。

    这里只为目标 sidecar 原本不存在的首次安装取材；交付后属于目标资料，不进入原厂更新所有权。
    initial 保持原厂内容，用于用户删去整个 current 后的原样重建，不在此生成或改写。
    """
    files = {}
    for entry in git(cache, "ls-tree", "-rz", commit, "--", "current").split(b"\0"):
        if not entry:
            continue
        header, raw_name = entry.split(b"\t", 1)
        name = raw_name.decode("utf-8")
        relative = PurePosixPath(name)
        mode, kind, oid = header.decode().split()
        if (relative.is_absolute() or ".." in relative.parts or not name.startswith("current/")
                or kind != "blob" or mode not in {"100644", "100755"}):
            raise SetupError(tr('Release entry is not a regular file: ') + name)
        files[name.removeprefix("current/")] = (git(cache, "cat-file", "blob", oid), 0o755 if mode == "100755" else 0o644)
    if "rules.md" not in files:
        raise SetupError(tr('Selected release has no initial project rules in current/rules.md.'))
    return files


def source_cache(state: Path, source: str) -> Path:
    """source_cache() 按来源隔离下载副本，显式换源失败时仍保留原来源和可运行部署。

    旧版单一 source 缓存只在原始 origin 与所选来源一致时复用；不修改它的 remote 来冒充新来源。
    比较原始配置而非 Git 重写后的传输地址，使用户的 HTTPS 代理或 insteadOf 设置不改变登记来源。
    """
    legacy = state / "source"
    safe_parents(legacy / "HEAD")
    if legacy.exists():
        if git(legacy, "rev-parse", "--is-bare-repository").strip() != b"true":
            raise SetupError(tr('Legacy upstream cache is not a bare Git repository: ') + str(legacy))
        legacy_source = git(legacy, "config", "--get", "remote.origin.url").decode().strip()
    else:
        legacy_source = None
    if legacy_source == source:
        cache = legacy
    else:
        cache = state / "sources" / hashlib.sha256(source.encode("utf-8")).hexdigest()
        safe_parents(cache / "HEAD")
        cache.parent.mkdir(parents=True, exist_ok=True)
    if cache.exists():
        if git(cache, "rev-parse", "--is-bare-repository").strip() != b"true":
            raise SetupError(tr('Upstream cache is not a bare Git repository: ') + str(cache))
        if git(cache, "config", "--get", "remote.origin.url").decode().strip() != source:
            raise SetupError(tr('Upstream source differs from the existing cache; the source was not switched.'))
        git(cache, "fetch", "--quiet", "--prune", "origin")
    else:
        with tempfile.TemporaryDirectory(prefix=".source-", dir=state) as temporary:
            staged = Path(temporary) / "source"
            git(state, "clone", "--quiet", "--mirror", "--", source, str(staged))
            staged.replace(cache)
    return cache


def load_module(name: str, path: Path):
    """load_module() 加载这次准备交付的版本，避免用另一版本的部署清单或 Make 模板。"""
    specification = importlib.util.spec_from_file_location(name, path)
    if specification is None or specification.loader is None:
        raise SetupError(tr('Cannot load installation dependency: ') + str(path))
    module = importlib.util.module_from_spec(specification)
    specification.loader.exec_module(module)
    return module


def release_tools():
    """release_tools() 加载同版唯一版本实现，不依赖模型 SDK 或宿主技术栈。

    旧下载脚本只检出管理器和界面资源；仅当管理器正位于其自身 Git checkout 根目录，
    且磁盘管理器与已固定 HEAD 原文相同，才从同一提交补读版本模块到内存。
    不从宿主祖先项目取代码、不下载另一版本，也不为查询补写部署文件。
    """
    root = Path(__file__).resolve().parent
    path = root / "engine/runner/release.py"
    if path.is_file() and not path.is_symlink():
        return load_module("clarity_release_tools", path)
    if Path(git(root, "rev-parse", "--show-toplevel").decode().strip()).resolve() != root:
        raise SetupError(tr('The release manager dependency is missing; rerun the installation entry.'))
    commit = git(root, "rev-parse", "--verify", "HEAD^{commit}").decode().strip()
    if git(root, "show", commit + ":setup.py") != Path(__file__).read_bytes():
        raise SetupError(tr('The bootstrap manager differs from its source commit; dependency recovery was refused.'))
    entries = git(root, "ls-tree", "-z", commit, "--", "engine/runner/release.py").split(b"\0")
    entries = [entry for entry in entries if entry]
    if len(entries) != 1:
        raise SetupError(tr('The selected manager commit has no release dependency.'))
    header, _ = entries[0].split(b"\t", 1)
    mode, kind, oid = header.decode().split()
    if kind != "blob" or mode not in {"100644", "100755"}:
        raise SetupError(tr('The release manager dependency is not a regular file.'))
    module = types.ModuleType("clarity_release_tools")
    module.__file__ = str(path)
    exec(compile(git(root, "cat-file", "blob", oid), str(path), "exec"), module.__dict__)
    return module


def offline_state(repo: Path) -> Path:
    """offline_state() 只按安装位置读取记录路径，让无 Git 程序的电脑也能查看安装身份。

    本机 sidecar 记录优先；Git 根与 worktree 的小型路径文件只用于找到已有记录，
    不向父项目搜索安装、不创建目录，也不把宿主仓库的提交当成 Clarity 版本。
    """
    local = repo / ".clarity/.local"
    if (local / "installation.json").is_file():
        return local
    git_dir = repo / ".git"
    if git_dir.is_file() and not git_dir.is_symlink():
        marker = git_dir.read_text().strip()
        if not marker.startswith("gitdir: "):
            raise SetupError(tr('The Git directory pointer is invalid.'))
        target = Path(marker[len("gitdir: "):])
        git_dir = (repo / target).resolve() if not target.is_absolute() else target.resolve()
    if git_dir.is_dir():
        common = git_dir / "commondir"
        if common.is_file():
            target = Path(common.read_text().strip())
            git_dir = (git_dir / target).resolve() if not target.is_absolute() else target.resolve()
        return git_dir / "clarity"
    return local


def installation_record(repo: Path, state: Path) -> dict | None:
    """installation_record() 读取已登记事实，不以旧记录格式号代替产品发布号。"""
    saved = read_file(state / "installation.json")
    if saved is None:
        return None
    record = json.loads(saved[0])
    if not isinstance(record, dict) or record.get("version") != 1 or record.get("worktree_root") != str(repo):
        raise SetupError(tr('Unsupported installation record or a different bound worktree; shared installation was not replaced.'))
    return record


def installed_identity(repo: Path) -> tuple[dict, dict | None, Path]:
    """installed_identity() 交付本机记录及文件现状，不联网或修复文件，也不把 current 当工厂程序。

    已登记的发布身份优先；旧管理器取得新版本资料后可显示其声明版本，但不伪造未记录的正式标签。
    缺失和本地改写单列，使同版本修复仍可执行，也避免把被改写的程序称作原版发行物。
    """
    state = offline_state(repo)
    record = installation_record(repo, state)
    changed, missing = [], []
    files = (record or {}).get("files", {})
    if not isinstance(files, dict):
        raise SetupError(tr('Recorded factory file information is invalid.'))
    for name, expected in files.items():
        if not factory_path(name) and name not in {"Makefile", ".gitignore"}:
            raise SetupError(tr('Installation record contains an out-of-scope file: ') + name)
        path = repo / ".clarity" / name
        try:
            safe_parents(path)
            actual = read_file(path)
        except SetupError:
            changed.append(name)
            continue
        if actual is None:
            missing.append(name)
        elif fingerprint(actual) != expected:
            changed.append(name)
    registered = (record or {}).get("release") or {}
    if not isinstance(registered, dict):
        raise SetupError(tr('Recorded release identity is invalid.'))
    metadata = None
    if "engine/release.json" not in changed:
        path = repo / ".clarity/engine/release.json"
        safe_parents(path)
        material = read_file(path)
        metadata = release_tools().parse_release(material[0] if material else None)
    identity = {"product_version": registered.get("product_version", (metadata or {}).get("product_version")),
                "built_at": registered.get("built_at", (metadata or {}).get("built_at")),
                "commit": (record or {}).get("commit"), "kind": registered.get("kind", "unverified" if metadata else "legacy"),
                "tag": registered.get("tag"), "modified_files": sorted(changed), "missing_files": sorted(missing),
                "installed_at": (record or {}).get("installed_at")}
    return identity, record, state


def version_selection(args: argparse.Namespace, record: dict | None) -> tuple[str, dict]:
    """version_selection() 区分跟随正式发布与显式 Git 选择，升级不把用户来源或旧 HEAD 改成另一种意图。"""
    source = args.source or (record["source"] if record else DEFAULT_SOURCE)
    if Path(source).expanduser().exists():
        source = str(Path(source).expanduser().resolve())
    if args.ref is not None:
        selection = {"mode": "ref", "ref": args.ref}
    elif record and record.get("selection") is not None:
        selection = record["selection"]
        if not isinstance(selection, dict) or selection.get("mode") not in {"stable", "ref"}:
            raise SetupError(tr('Recorded version selection is invalid.'))
        if selection["mode"] == "ref" and not isinstance(selection.get("ref"), str):
            raise SetupError(tr('Recorded version selection is invalid.'))
    elif record:
        # 旧 HEAD 无法区分原来的默认和显式选择，保留原语义，不擅自转为正式发布追踪。
        selection = {"mode": "ref", "ref": record["ref"]}
    else:
        selection = {"mode": "stable"}
    return source, selection


def commit_relation(cache: Path, installed: str | None, candidate: str) -> str:
    """commit_relation() 仅用共同历史确认开发或旧版提交方向，分叉和缺失对象不按时间猜测。"""
    import re
    if not isinstance(installed, str) or not re.fullmatch(r"[0-9a-f]{40}|[0-9a-f]{64}", installed):
        return "unknown"
    if installed == candidate:
        return "unknown"
    try:
        common = git(cache, "merge-base", installed, candidate).decode().strip()
    except SetupError:
        return "unknown"
    return "forward" if common == installed else "backward" if common == candidate else "diverged"


def candidate_release(args: argparse.Namespace, record: dict | None, state: Path) -> tuple[dict, str, dict, Path]:
    """candidate_release() 从用户选择的来源获取事实，正式版按版本号选择，显式引用保留 Git 语义。"""
    source, selection = version_selection(args, record)
    cache = source_cache(state, source)
    if selection["mode"] == "ref" and selection.get("ref") == "HEAD":
        # mirror 的 HEAD 不随 fetch 更新；只为明确跟随 HEAD 的安装固定上游当前提交。
        # 正式标签和固定引用不依赖远端默认分支，避免合法的仅标签来源因此无法查询或安装。
        git(cache, "fetch", "--quiet", "origin", "HEAD")
        head = git(cache, "rev-parse", "--verify", "FETCH_HEAD^{commit}").decode().strip()
        git(cache, "update-ref", "--no-deref", "HEAD", head)
    chosen = release_tools().select(cache, git, ref=selection.get("ref") if selection["mode"] == "ref" else None)
    return chosen, source, selection, cache


COMPARISON_MESSAGES = {
    "same": "The installed version matches the selected candidate.",
    "newer": "A newer release is available.",
    "older": "The selected candidate is older; no automatic downgrade was performed.",
    "conflict": "Release identity conflict: the same version identifies different source commits.",
    "migration": "A versioned release is available after this unversioned or development installation.",
    "development": "A later development build is available on the selected Git history.",
    "diverged": "The selected Git histories have diverged; version order cannot be confirmed.",
    "unknown": "Version order could not be confirmed from the available release and Git information.",
}


def print_identity(identity: dict, label: str) -> None:
    """print_identity() 区分发布号、构建时间和安装时间，未知资料明确显示而不补造版本。"""
    print(tr(label))
    print(tr('Product version: ') + (identity.get("product_version") or tr('unversioned')))
    print(tr('Release type: ') + tr(identity.get("kind", "legacy")))
    print(tr('Build time (UTC): ') + (identity.get("built_at") or tr('unknown')))
    print(tr('Actual commit: ') + (identity.get("commit") or tr('unknown')))
    if identity.get("installed_at"):
        print(tr('Installed at: ') + identity["installed_at"])


def inspect_version(args: argparse.Namespace) -> int:
    """inspect_version() 将离线查看和联网检查与部署分离，检查期间变动不会变成最新版结论。"""
    repo = Path(args.repo).expanduser().resolve()
    current, record, state = installed_identity(repo)
    print_identity(current, 'Installed Clarity:')
    source, selection = version_selection(args, record)
    print(tr('Upstream source: ') + source)
    print(tr('Version selection: ') + (tr('latest stable release') if selection["mode"] == "stable" else selection["ref"]))
    for label, names in [('Locally modified factory files: ', current["modified_files"]),
                         ('Missing factory files: ', current["missing_files"])]:
        if names:
            print(tr(label) + ", ".join(names))
    if getattr(args, "show_version", False):
        return 0
    candidate, _, _, cache = candidate_release(args, record, state)
    relation = commit_relation(cache, current.get("commit"), candidate["commit"])
    status = release_tools().compare(current, candidate, relation=relation)
    after, after_record, _ = installed_identity(repo)
    if after != current or after_record != record:
        raise SetupError(tr('Installed files or records changed during the version check; retry.'))
    print_identity(candidate, 'Selected candidate:')
    print(tr(COMPARISON_MESSAGES[status]))
    return 2 if status in {"conflict", "diverged", "unknown"} else 0


def materialize(root: Path, files: dict[str, tuple[bytes, int]]) -> None:
    """materialize() 在临时目录准备完整版本，交付前先验证共享引擎清单能正常读取。"""
    for name, (content, mode) in files.items():
        path = root / name
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_bytes(content)
        path.chmod(mode)


def legacy_files(sidecar: Path) -> dict[str, tuple[bytes, int]]:
    """legacy_files() 收集未登记旧安装的程序和模板，不取得 current 的所有权。

    Python 缓存和 Finder 元数据不是原厂文件，不删除也不当作可覆盖文件。
    """
    files = {}
    for base in (sidecar / "engine", sidecar / "initial", sidecar / "README.md", sidecar / "setup.py",
                 sidecar / "Makefile", sidecar / ".gitignore", sidecar / "update"):
        if not os.path.lexists(base):
            continue
        safe_parents(base / "placeholder" if base.is_dir() else base)
        paths = base.rglob("*") if base.is_dir() else [base]
        for path in paths:
            if "__pycache__" in path.parts or path.name == ".DS_Store":
                continue
            if path.is_symlink():
                raise SetupError(tr('Legacy installation contains a link; ownership was not adopted: ') + str(path))
            if path.is_file():
                files[path.relative_to(sidecar).as_posix()] = read_file(path)
    return files


def adopt_legacy(cache: Path, commit: str, existing: dict) -> tuple[dict, bytes | None]:
    """adopt_legacy() 仅接管与原厂某个历史版本逐文件一致的旧程序，保留可证明的所有权边界。

    首次迁移最多核对最近 200 个祖先；无匹配便失败，不用 hook 标记授权覆盖任意本地改动。
    已生成的 Makefile 还须与同一历史版本的生成器逐字节及权限匹配，不能仅凭管理标记认领。
    """
    if not existing:
        return {}, None
    ancestors = git(cache, "rev-list", "--max-count=200", commit).decode().splitlines()
    for ancestor in ancestors:
        previous = snapshot(cache, ancestor)
        if all(previous.get(name) == value for name, value in existing.items() if name not in {"Makefile", ".gitignore"}):
            if ".gitignore" in existing:
                with tempfile.TemporaryDirectory(prefix=".legacy-", dir=cache.parent) as temporary:
                    root = Path(temporary)
                    materialize(root, previous)
                    old_setup = load_module("clarity_legacy_setup", root / "setup.py")
                    if not hasattr(old_setup, "sidecar_ignore") or existing[".gitignore"] != (old_setup.sidecar_ignore(), 0o644):
                        continue
            if "Makefile" in existing:
                if "engine/runner/make_integration.py" not in previous:
                    continue
                with tempfile.TemporaryDirectory(prefix=".legacy-", dir=cache.parent) as temporary:
                    root = Path(temporary)
                    materialize(root, previous)
                    make = load_module("clarity_legacy_make", root / "engine/runner/make_integration.py")
                    if existing["Makefile"] != (make.rendered_sidecar_makefile(), 0o644):
                        continue
            listing = git(cache, "ls-tree", ancestor, "--", "Makefile")
            legacy_makefile = git(cache, "show", ancestor + ":Makefile") if listing else None
            if legacy_makefile and b".clarity/engine/runner/" not in legacy_makefile:
                legacy_makefile = None
            return existing, legacy_makefile
    raise SetupError(tr('Existing .clarity files match none of the last 200 upstream versions; local files were not overwritten.'))


def installed_files(sidecar: Path, manifest: dict) -> dict:
    """installed_files() 核对仍在的原厂文件；缺失文件由安装补回，本机改写仍不静默覆盖。"""
    files = {}
    for name, expected in manifest["files"].items():
        if not factory_path(name) and name not in {"Makefile", ".gitignore"}:
            raise SetupError(tr('Installation record contains an out-of-scope file: ') + name)
        path = sidecar / name
        safe_parents(path)
        value = read_file(path)
        if value is not None and fingerprint(value) != expected:
            raise SetupError(tr('Factory file has local changes; it was not overwritten: ') + str(path))
        files[name] = value
    return files


def write_file(path: Path, value: tuple[bytes, int]) -> dict:
    """write_file() 原子替换单份正文并返回本次暂存文件的身份，供失败恢复识别自己的写入。

    替换自身抛错时也尽量把已准备身份附到原异常，调用方仍须回读，不能把尝试当作写入成功。
    """
    content, mode = value
    descriptor, temporary_name = tempfile.mkstemp(prefix=".clarity-", dir=path.parent)
    temporary = Path(temporary_name)
    prepared = None
    try:
        with os.fdopen(descriptor, "wb") as output:
            output.write(content)
        temporary.chmod(mode)
        info = temporary.lstat()
        prepared = {"exists": True, "identity": [info.st_dev, info.st_ino],
                    "mode": mode, "sha256": hashlib.sha256(content).hexdigest()}
        os.replace(temporary, path)
        return prepared
    except BaseException as error:
        error.install_written_state = prepared
        try:
            temporary.unlink(missing_ok=True)
        except BaseException as cleanup_error:
            error.install_temporary_cleanup_error = cleanup_error
        raise


def _recovery_text(value, limit=None) -> str:
    """_recovery_text() 为独立 bootstrap 的诊断脱敏并转义控制字符，不依赖尚未下载的引擎。

    磁盘证据不截断相关原因，终端摘要才限长；自由文本脱敏不能识别任意秘密或个人信息。
    """
    try:
        text = str(value)
    except BaseException:
        text = "Message unavailable for " + type(value).__name__
    if text.lstrip().startswith(("{", "[")):
        try:
            parsed = json.loads(text, object_pairs_hook=lambda pairs: {"__json_object_pairs__": pairs})
            if isinstance(parsed, (dict, list)):
                # bootstrap 还没有引擎可导入；这里就地保护异常 JSON 中的环境/认证容器，pairs 保留重复键证据。
                # 转换前缀声明这不是逐字原答，并阻止同一条原因在后续安全保存时反复包装。
                def redact(node):
                    if isinstance(node, dict):
                        return {"__json_object_pairs__": [[key,
                            "[OMITTED authentication/environment container]" if re.fullmatch(r"(?i)env|environment|environ|authentication|credentials", key) else
                            "[REDACTED]" if re.search(r"(?i)password|passwd|pwd|secret|token|authorization|api[_-]?key|connection[_-]?string", key) else
                            redact(item)] for key, item in node["__json_object_pairs__"]]}
                    if isinstance(node, list):
                        return [redact(item) for item in node]
                    return _recovery_text(node) if isinstance(node, str) else node
                text = "[redacted JSON container] " + json.dumps(redact(parsed), ensure_ascii=False)
        except (ValueError, TypeError):
            pass
        except RecursionError:
            # 消息嵌套太深也属于诊断限制；安全省略，不能让解析故障跳过后面的独立恢复或替换原安装异常。
            text = "[JSON diagnostic view unavailable: RecursionError; content omitted]"
    text = re.sub(r"(?s)-----BEGIN [^-]*PRIVATE KEY-----.*?-----END [^-]*PRIVATE KEY-----",
                  "[REDACTED PRIVATE KEY]", text)
    text = re.sub(r"(?i)(--(?:password|token|api-key|secret)(?:\s+|=))[^\s,;]+", r"\1[REDACTED]", text)
    text = re.sub(r"\b[A-Za-z0-9.!#$%&'*+/=?^_`{|}~-]+@[A-Za-z0-9.-]+\.[A-Za-z]{2,}\b", "[REDACTED EMAIL]", text)
    text = re.sub(r"(?i)\b(Bearer|Basic)\s+[A-Za-z0-9._~+/=-]+", r"\1 [REDACTED]", text)
    text = re.sub(r"(?i)([a-z][a-z0-9+.-]*://)[^\s/@]+:[^\s/@]+@", r"\1[REDACTED]@", text)
    text = re.sub(
        r'''(?ix)(["']?\b(?:password|passwd|pwd|api[_-]?key|access[_-]?token|refresh[_-]?token|token|client[_-]?secret|authorization|connection[_-]?string|aws[_-]?(?:secret[_-]?access[_-]?key|session[_-]?token|access[_-]?key[_-]?id))["']?\s*[:=]\s*)("[^"]*"|'[^']*'|[^\s,;&}]+)''',
        r"\1[REDACTED]", text)
    text = re.sub(r"\b(?:sk-(?:proj-)?[A-Za-z0-9_-]{12,}|gh[pousr]_[A-Za-z0-9]{20,}|AKIA[A-Z0-9]{16})\b", "[REDACTED]", text)
    text = "".join(f"\\u{ord(char):04x}" if ord(char) < 32 or 127 <= ord(char) <= 159 else char for char in text)
    return text if limit is None or len(text) <= limit else text[:limit] + "... [truncated]"


def _recovery_error(error, seen=None, *, depth=0) -> dict:
    """_recovery_error() 采集相关异常事实，诊断自身故障不能跳过独立恢复或覆盖原安装异常。

    通常保留原因、代码位置及脱敏 notes；极深异常树或字段提取失败明确省略，原异常对象仍由调用方交付。
    """
    try:
        # 32层只限制诊断嵌套，不限制回退动作；超出时保留类型和省略事实，避免采集/JSON保存耗尽调用栈。
        if depth >= 32:
            return {"type": type(error).__name__, "details_omitted": True,
                    "reason": "Exception diagnostics exceeded safe nesting depth (32); further details omitted."}
        return _recovery_error_details(error, seen, depth)
    except BaseException as diagnostic_error:
        # 不递归诊断此失败，也不回显未知异常正文；保留安全类型，让后续文件/引擎保护仍能继续。
        return {"type": type(error).__name__, "details_omitted": True,
                "diagnostic_error_type": type(diagnostic_error).__name__,
                "reason": "Exception details could not be collected; original installation error is preserved."}


def _recovery_error_details(error, seen, depth) -> dict:
    """_recovery_error_details() 提取正常异常树，递归必须经受保护的入口，不记录局部变量或源码正文。"""
    seen = set() if seen is None else seen
    if id(error) in seen:
        return {"type": type(error).__name__, "cycle": True}
    seen.add(id(error))
    frames, current = [], error.__traceback__
    while current is not None:
        frames.append({"file": _recovery_text(current.tb_frame.f_code.co_filename), "line": current.tb_lineno,
                       "function": _recovery_text(current.tb_frame.f_code.co_name)})
        current = current.tb_next
    result = {"type": type(error).__name__, "message": _recovery_text(error),
              "frames": frames, "suppress_context": error.__suppress_context__}
    for name, related in (("cause", error.__cause__), ("context", error.__context__),
                          ("temporary_cleanup_error", getattr(error, "install_temporary_cleanup_error", None))):
        if related is not None:
            result[name] = _recovery_error(related, seen, depth=depth + 1)
    if getattr(error, "__notes__", None):
        result["notes"] = [_recovery_text(note) for note in error.__notes__]
    if isinstance(getattr(error, "exceptions", None), tuple):
        result["exceptions"] = [_recovery_error(item, seen, depth=depth + 1) for item in error.exceptions
                                if isinstance(item, BaseException)]
    return result


def _report_setup_error(error, message="Clarity installation/update did not complete: ") -> None:
    """_report_setup_error() 输出安全英文失败摘要，终端故障不覆盖原始安装或恢复事实。"""
    try:
        print(message + _recovery_text(error, 8000), file=sys.stderr)
    except (OSError, ValueError, TypeError):
        pass


def _recovery_save(path: Path, report: dict) -> None:
    """_recovery_save() 将恢复步骤原子保存为仅当前用户可读的记录，写失败交由调用方决定停止或保全。"""
    descriptor, name = tempfile.mkstemp(prefix=".recovery-", dir=path.parent)
    temporary = Path(name)
    try:
        with os.fdopen(descriptor, "wb") as output:
            output.write(encoded(report))
        os.replace(temporary, path)
    finally:
        temporary.unlink(missing_ok=True)


def _recovery_event(backup: Path, report: dict, action: str, target, status: str, *, strict=False, **facts) -> None:
    """_recovery_event() 关联一次真实尝试和结果；恢复中的诊断故障留证后继续独立保护动作。"""
    report["actions"].append({"time": datetime.now(timezone.utc).isoformat(), "action": action,
                              "target": _recovery_text(target), "status": status, **facts})
    try:
        _recovery_save(backup / "recovery.json", report)
    except BaseException as error:
        report["diagnostic_errors"].append(_recovery_error(error))
        if strict:
            raise


def _recovery_parents(path: Path) -> dict:
    """_recovery_parents() 记录现有父目录身份，避免恢复时沿被换掉的目录写入其他位置。"""
    safe_parents(path)
    result = {}
    for parent in path.parents:
        try:
            info = parent.lstat()
        except FileNotFoundError:
            continue
        if not stat.S_ISDIR(info.st_mode):
            raise SetupError("Recovery parent is not a regular directory: " + str(parent))
        result[str(parent)] = [info.st_dev, info.st_ino]
    return result


def _recovery_check_parents(parents: dict) -> None:
    """_recovery_check_parents() 逐项核对此前存在的目录，缺失、链接或身份变化均停止该项写入。"""
    for name, identity in parents.items():
        path = Path(name)
        info = path.lstat()
        if not stat.S_ISDIR(info.st_mode) or [info.st_dev, info.st_ino] != identity:
            raise SetupError("Recovery parent identity changed: " + str(path))


def _recovery_file(path: Path) -> tuple[tuple[bytes, int] | None, dict]:
    """_recovery_file() 同时取得文件正文、权限及身份，读取期间变化或非普通文件均不猜成原态。"""
    safe_parents(path)
    try:
        before = path.lstat()
    except FileNotFoundError:
        return None, {"exists": False}
    value = read_file(path)
    after = path.lstat()
    if (value is None or not stat.S_ISREG(before.st_mode)
            or (before.st_dev, before.st_ino, before.st_size, before.st_mtime_ns, before.st_ctime_ns)
            != (after.st_dev, after.st_ino, after.st_size, after.st_mtime_ns, after.st_ctime_ns)):
        raise SetupError("File changed while reading recovery state: " + str(path))
    return value, {"exists": True, "identity": [after.st_dev, after.st_ino], **fingerprint(value)}


def _recovery_finish(state: Path, backup: Path, report: dict) -> tuple[Path | None, bool]:
    """_recovery_finish() 先另存失败诊断，只有原态逐项核实且记录可交付时才清理已无用备份。

    未核实、诊断失败或清理失败都保留现场，残留仍由原 installation_lock() 拒绝忽略。
    """
    diagnostic = None
    report["backup_retained"] = True
    try:
        directory = state / "install-diagnostics"
        safe_parents(directory / "record.json")
        directory.mkdir(mode=0o700, exist_ok=True)
        directory.chmod(0o700)
        candidate = directory / (backup.name + ".json")
        _recovery_save(candidate, report)
        diagnostic = candidate
    except BaseException as error:
        report["diagnostic_errors"].append(_recovery_error(error))
    if report.get("rollback_verified") and diagnostic is not None and not report["diagnostic_errors"]:
        try:
            shutil.rmtree(backup)
            report["backup_retained"] = False
            report["actions"].append({"action": "cleanup_backup", "target": str(backup), "status": "succeeded"})
        except BaseException as error:
            report["backup_retained"] = os.path.lexists(backup)
            report["actions"].append({"action": "cleanup_backup", "target": str(backup), "status": "failed",
                                      "error": _recovery_error(error)})
    try:
        backup.lstat()
        report["backup_state"] = "present"
    except FileNotFoundError:
        report["backup_state"] = "absent"
    except BaseException as error:
        report["backup_state"] = "unknown"
        report["diagnostic_errors"].append(_recovery_error(error))
    report["backup_retained"] = report["backup_state"] != "absent"
    if report["backup_retained"]:
        _recovery_event(backup, report, "retain_backup", backup, "retained",
                        observed_state=report["backup_state"])
    if diagnostic is not None:
        try:
            _recovery_save(diagnostic, report)
        except BaseException as error:
            report["diagnostic_errors"].append(_recovery_error(error))
    if diagnostic is None:
        try:
            candidate = backup / "recovery.json"
            diagnostic = candidate if candidate.is_file() else None
        except BaseException as error:
            report["diagnostic_errors"].append(_recovery_error(error))
    return diagnostic, report["backup_retained"]


def apply_transaction(state: Path, changes: dict[Path, tuple[bytes, int] | None]) -> None:
    """apply_transaction() 保全本次 changes 的原字节、权限、缺席及身份后逐项写入，并回读安装结果。

    宿主 sidecar 主安装和升级在此交付，不调用 runner/install.py 的整目录激活路径。
    调用方持有 installation_lock()，本层只检查本次文件及父目录，不扫描或复制宿主业务项目。
    安装失败后每项独立核对身份、恢复并回读；未知或冲突不覆盖，仍继续其他无依赖保护。
    原异常、各次恢复及保留位置通过 SetupError 交付，失败诊断独立保留，未核实材料不清理。
    多文件替换不是整体原子事务；锁也不能禁止其他本机程序写入，不提供断电持久性保证。
    主要开销是本次新旧文件的读写与散列，随这些文件及正文总量增长。
    每次步骤会改写累计诊断，额外成本为步骤数乘当时记录大小；本层不把这项持久化成本算成单次写入。
    """
    originals, original_states, parents = {}, {}, {}
    for path, value in changes.items():
        original, snapshot = _recovery_file(path)
        if original != value:
            originals[path], original_states[path] = original, snapshot
            parents[path] = _recovery_parents(path)
    if not originals:
        return
    initial_parents = dict(parents)
    backup = Path(tempfile.mkdtemp(prefix="install-backup-", dir=state))
    report = {"version": 1, "kind": "sidecar_file_installation", "backup_directory": str(backup),
              "actions": [], "diagnostic_errors": [], "targets": [], "rollback_verified": False}
    touched, created_directories, written_states = [], {}, {}
    # 文件原子替换会取得新 inode，恢复后核对原 bytes/mode 与本次恢复实际生成的身份，不声称找回已替换的旧 inode。
    restored_states = dict(original_states)
    current_path = None
    try:
        records = []
        for index, (path, original) in enumerate(originals.items()):
            records.append({"path": str(path), "backup": str(index) if original is not None else None,
                            "mode": original[1] if original is not None else None,
                            "original_state": original_states[path], "parents": parents[path],
                            "new_backup": "new-" + str(index) if changes[path] is not None else None})
            for name, content in ((str(index), original), ("new-" + str(index), changes[path])):
                if content is not None:
                    destination = backup / name
                    with destination.open("xb") as output:
                        destination.chmod(0o600)
                        output.write(content[0])
                    if destination.read_bytes() != content[0]:
                        raise SetupError("Recovery material read-back differs: " + str(destination))
        manifest = backup / "files.json"
        with manifest.open("xb") as output:
            manifest.chmod(0o600)
            output.write(encoded({"files": records}))
        # 主路径原有独立磁盘备份和 files.json 继续保留；新内容也在改动前准备，磁盘准备故障不会触及现安装。
        # Windows Installer 先保存回滚动作与被删除文件，这里只借鉴该顺序，不实现 MSI 的事务或重启协议。
        # 依据：https://learn.microsoft.com/en-us/windows/win32/msi/rollback-installation
        _recovery_event(backup, report, "prepare_recovery", backup, "succeeded", strict=True)
        for path, original in originals.items():
            current_path = path
            _recovery_check_parents(parents[path])
            if _recovery_file(path)[1] != original_states[path]:
                raise SetupError("File changed during installation: " + str(path))
            missing, parent = [], path.parent
            while not parent.exists():
                missing.append(parent)
                parent = parent.parent
            for directory in reversed(missing):
                _recovery_event(backup, report, "create_directory", directory, "started", strict=True)
                created_directories[directory] = None
                directory.mkdir()
                info = directory.lstat()
                created_directories[directory] = [info.st_dev, info.st_ino]
                _recovery_event(backup, report, "create_directory", directory, "succeeded", strict=True)
            parents[path] = {**parents[path], **{str(directory): identity for directory, identity in created_directories.items()
                                                if path.is_relative_to(directory)}}
            _recovery_check_parents(parents[path])
            _recovery_event(backup, report, "install_file", path, "started", strict=True)
            touched.append(path)
            try:
                if changes[path] is None:
                    path.unlink()
                    written_states[path] = {"exists": False}
                else:
                    written_states[path] = write_file(path, changes[path])
            except BaseException as error:
                written_states[path] = getattr(error, "install_written_state", None)
                _recovery_event(backup, report, "install_file", path, "failed", error=_recovery_error(error))
                raise
            _recovery_event(backup, report, "install_file", path, "succeeded", strict=True,
                            written_state=written_states[path])
        # 安装记录即使最后写入，也须和每份实际文件一起核对；身份与正文共同限定本次受控写入。
        for path in originals:
            current_path = path
            _recovery_check_parents(parents[path])
            value, snapshot = _recovery_file(path)
            if value != changes[path] or snapshot != written_states[path]:
                raise SetupError("Installation read-back differs: " + str(path))
            _recovery_event(backup, report, "verify_installation", path, "verified", strict=True,
                            observed_state=snapshot)
    except BaseException as error:
        report["original_error"] = _recovery_error(error)
        report["failed_target"] = str(current_path) if current_path else None
        _recovery_event(backup, report, "installation_failed", current_path or backup, "failed",
                        error=report["original_error"])
        # 文件恢复各自有异常边界；某个 hook、配置或正文失败，不能跳过其他不依赖它的保护。
        # touched 只证明尝试过写入，实际可接受状态还要和原身份或本次暂存身份比较。
        # 微软自定义回滚只能尝试撤销；这里记录结果，不把尝试等同于恢复保证。
        # 依据：https://learn.microsoft.com/en-us/windows/win32/msi/rollback-custom-actions
        for path in reversed(list(originals)):
            try:
                _recovery_check_parents(parents[path])
                _, observed = _recovery_file(path)
                if observed == original_states[path]:
                    _recovery_event(backup, report, "restore_file", path, "not_needed",
                                    reason="Original file state is still present", observed_state=observed)
                    continue
                if path not in touched or written_states.get(path) is None or observed != written_states[path]:
                    _recovery_event(backup, report, "restore_file", path, "skipped",
                                    reason="Current identity is not a confirmed write of this installation",
                                    observed_state=observed)
                    continue
                _recovery_event(backup, report, "restore_file", path, "started")
                if originals[path] is None:
                    path.unlink(missing_ok=True)
                    restored_states[path] = {"exists": False}
                else:
                    try:
                        restored_states[path] = write_file(path, originals[path])
                    except BaseException as restore_error:
                        restored_states[path] = getattr(restore_error, "install_written_state", None)
                        raise
                _recovery_event(backup, report, "restore_file", path, "succeeded",
                                restored_state=restored_states[path])
            except BaseException as restore_error:
                _recovery_event(backup, report, "restore_file", path, "failed", error=_recovery_error(restore_error))
        directories_verified = True
        for directory, identity in reversed(list(created_directories.items())):
            try:
                try:
                    info = directory.lstat()
                except FileNotFoundError:
                    _recovery_event(backup, report, "remove_created_directory", directory, "not_needed",
                                    reason="Directory creation was attempted and the path is confirmed absent")
                    continue
                if identity is None or not stat.S_ISDIR(info.st_mode) or [info.st_dev, info.st_ino] != identity:
                    raise SetupError("Created directory identity changed; removal skipped: " + str(directory))
                _recovery_event(backup, report, "remove_created_directory", directory, "started")
                # rmdir 只删本次仍为空且身份一致的目录；失败保留，不递归删除可能属于别人的内容。
                directory.rmdir()
                if os.path.lexists(directory):
                    raise SetupError("Created directory remains after removal: " + str(directory))
                _recovery_event(backup, report, "remove_created_directory", directory, "verified")
            except BaseException as directory_error:
                directories_verified = False
                _recovery_event(backup, report, "remove_created_directory", directory, "failed",
                                error=_recovery_error(directory_error))
        verified = directories_verified
        for path, original in originals.items():
            target = {"path": _recovery_text(path), "original_state": original_states[path],
                      "expected_restored_state": restored_states.get(path), "verified": False}
            try:
                # 此处使用最初存在的父目录；本次新建目录已删除属于恢复缺席，不要求它们仍存在。
                _recovery_check_parents(initial_parents[path])
                value, snapshot = _recovery_file(path)
                target["observed_state"] = snapshot
                target["verified"] = value == original and snapshot == restored_states.get(path)
                if not target["verified"]:
                    target["reason"] = "Original bytes, mode, absence or controlled identity were not verified"
            except BaseException as verify_error:
                target["error"] = _recovery_error(verify_error)
                target["reason"] = "Current state is unknown because read-back failed"
            report["targets"].append(target)
            verified = verified and target["verified"]
            _recovery_event(backup, report, "verify_restoration", path,
                            "verified" if target["verified"] else "unverified", result=target)
        report["rollback_verified"] = verified
        # SQLite 完成日志回放后才清除 hot journal；这里只借鉴核实完成后的清理顺序，不提供其断电协议。
        # 依据：https://www.sqlite.org/atomiccommit.html 的 4.4 和 4.5 节。
        diagnostic, retained = _recovery_finish(state, backup, report)
        # Windows 升级将初始错误与各阶段记录关联；这里只保留本次文件安装证据，不照搬其错误码或保留期限。
        # 依据：https://learn.microsoft.com/en-us/windows/deployment/upgrade/log-files
        message = ("Installation failed: " + type(error).__name__ + ": " + _recovery_text(error, 2000)
                   + ("; rollback verified." if verified else "; rollback incomplete or unverified.")
                   + " Recovery diagnostics: " + (_recovery_text(diagnostic, 2000) if diagnostic else "unavailable")
                   + (". Recovery backup state is unknown; location: " + _recovery_text(backup, 2000)
                                  if report.get("backup_state") == "unknown" else ". Original-file backups retained at: " + _recovery_text(backup, 2000) if retained else ". Recovery backup directory is absent.")
                   + (" Some recovery diagnostics could not be saved." if report["diagnostic_errors"] else ""))
        failure = SetupError(message)
        failure.original_error, failure.recovery_report, failure.diagnostic_path = error, report, diagnostic
        raise failure from error
    # 只有所有安装目标已回读才清理；清理本身失败不再反向撤销已经核实的安装。
    try:
        shutil.rmtree(backup)
    except BaseException as cleanup_error:
        report["installation_verified"] = True
        report["original_error"] = _recovery_error(cleanup_error)
        _recovery_event(backup, report, "cleanup_backup", backup, "failed", error=_recovery_error(cleanup_error))
        diagnostic, _ = _recovery_finish(state, backup, report)
        failure = SetupError("Installation verified, but recovery backup cleanup failed. Backups: "
                             + _recovery_text(backup, 2000) + ". Recovery diagnostics: " + _recovery_text(diagnostic, 2000))
        failure.original_error, failure.recovery_report, failure.diagnostic_path = cleanup_error, report, diagnostic
        raise failure from cleanup_error


@contextmanager
def installation_lock(state: Path):
    """installation_lock() 与代码审核、组合维护共用排他锁，避免替换运行中的共享引擎。"""
    state.mkdir(parents=True, exist_ok=True)
    if list(state.glob("install-backup-*")):
        raise SetupError(tr('Backups from an earlier installation remain; inspect recovery status first: ') + str(state))
    lock = state / "running.lock"
    try:
        descriptor = os.open(lock, os.O_CREAT | os.O_EXCL | os.O_WRONLY, 0o600)
    except FileExistsError as error:
        raise SetupError(tr('A review, maintenance, or installation is running, or an old lock needs inspection: ') + str(lock)) from error
    try:
        os.write(descriptor, str(os.getpid()).encode())
        os.close(descriptor)
        yield
    finally:
        lock.unlink(missing_ok=True)


def runtime_changes(state: Path, hooks: Path, staged: Path, manifest: dict | None,
                    *, reset_basis=False, fresh=False) -> dict:
    """runtime_changes() 从所选完整程序重建运行副本，不靠已损坏的旧程序批准自身修复。

    保留 current 时只刷新程序摘要，原有模型设置与采用记录不动。整个 current 被重新创建时，
    取消旧资料的生效绑定，下一次明确审核再采用新资料；历史报告保留，不回填用户已删除的正文。
    整个 sidecar 曾被删除时，旧的本机配置不冒充新安装，自己的 hook 同时停用；外来 hook 不动。
    """
    changes = {}
    config_path, runtime = state / "config.json", state / "engine"
    safe_parents(runtime / "runner/install.py")
    config_file = read_file(config_path)
    if config_file is None and not runtime.exists():
        if (fresh or reset_basis) and read_file(state / "responses.json") is not None:
            changes[state / "responses.json"] = (b"[]\n", 0o600)
        return changes
    config = json.loads(config_file[0]) if config_file is not None and not fresh else {}
    if not isinstance(config, dict):
        raise SetupError(tr('Model configuration must be a JSON object'))
    old_files = {}
    for path in runtime.rglob("*") if runtime.exists() else ():
        safe_parents(path)
        if path.is_symlink():
            raise SetupError(tr('Not a manageable regular file: ') + str(path))
        if path.is_file() and "__pycache__" not in path.parts:
            old_files[path.relative_to(runtime).as_posix()] = read_file(path)
    new = load_module("clarity_new_install", staged / "engine/runner/install.py")
    new_files = {name: read_file(path) for name, path in new.engine_sources(staged / "engine").items()}
    for name in old_files.keys() | new_files.keys():
        changes[runtime / name] = new_files.get(name)
    # 更新程序不选也不启动 AI，用哪家照旧；旧版记下的程序位置原样留着，由 engine/runner/agent_choice.py 认出并忽略。
    updated_config = {} if fresh else dict(config)
    if fresh or reset_basis or config_file is None:
        for name in ("basis", "basis_hashes", "basis_selections", "basis_source", "basis_snapshot",
                     "basis_worktree", "basis_ignored", "cases_root"):
            updated_config.pop(name, None)
        updated_config["basis_reset"] = True
        updated_config["sidecar_project"] = manifest["worktree_root"]
        # 旧回应已绑定旧资料；原始报告仍在历史运行中，不能把旧回应作为恢复后的当前裁决。
        if read_file(state / "responses.json") is not None:
            changes[state / "responses.json"] = (b"[]\n", 0o600)
    updated_config["engine_digest"] = new.engine_digest({name: value[0] for name, value in new_files.items()})
    changes[config_path] = (encoded(updated_config), config_file[1] if config_file else 0o600)
    for name in ("commit-msg", "pre-commit") if hooks is not None else ():
        path = hooks / name
        value = read_file(path)
        if value is None or not new.is_owned_hook(path):
            continue
        if fresh:
            changes[path] = None
        elif name == "commit-msg":
            expected = manifest.get("hooks", {}).get(name)
            if expected is not None:
                matches = fingerprint(value) == expected
            else:
                source_hook = manifest.get("files", {}).get("engine/runner/commit-msg")
                # 启用 hook 时会加执行位；原厂脚本摘要可核对正文，不能拿其存储权限误判安装后的 hook。
                matches = source_hook is None or fingerprint(value)["sha256"] == source_hook["sha256"]
            if not matches:
                raise SetupError(tr('Existing commit hook has local changes or no verified source; it was not overwritten: ') + str(path))
            changes[path] = (read_file(staged / "engine/runner/commit-msg")[0], value[1])
        else:
            changes[path] = (new.hook_script(name, runtime, config_path), value[1])
    return changes


def local_exclude(target: Path, root: Path, ignored: bool = True) -> tuple[Path, tuple[bytes, int]]:
    """local_exclude() 管理此 sidecar 的本地忽略行；用户选择加入跟踪时移除此行，其他规则保持原样。"""
    value = Path(git(root, "rev-parse", "--git-path", "info/exclude").decode().strip())
    path = (root / value).resolve() if not value.is_absolute() else value.resolve()
    relative = (target / ".clarity").relative_to(root).as_posix()
    if "\n" in relative or "\r" in relative:
        raise SetupError(tr('Git local exclusions do not support installation paths containing line breaks.'))
    pattern = "/" + "".join("\\" + ch if ch in "\\*?[] !#" else ch for ch in relative) + "/"
    original = read_file(path)
    content, mode = original if original else (b"", 0o644)
    line = pattern.encode() + b"\n"
    if not ignored:
        content = b"".join(part for part in content.splitlines(keepends=True) if part.rstrip(b"\r\n") != line.rstrip(b"\n"))
    elif line.rstrip(b"\n") not in content.splitlines():
        content += (b"" if not content or content.endswith(b"\n") else b"\n") + line
    return path, (content, mode)


@contextmanager
def tracking_index(root: Path, target: Path, state: Path, changes: dict, host_make=None, make=None, legacy=None):
    """tracking_index() 只暂存用户选中的 sidecar，保留其他文件的暂存状态且不创建提交。

    新索引在临时文件中按即将交付的字节准备，再纳入同一次回滚事务；Git 索引锁阻止并发暂存覆盖。
    本机缓存不进入清单；Makefile 从原暂存版本仅加入安装入口，不夹带其工作树业务改动。
    """
    raw = Path(git(root, "rev-parse", "--git-path", "index").decode().strip())
    index = raw if raw.is_absolute() else root / raw
    safe_parents(index)
    lock = index.with_name(index.name + ".lock")
    try:
        descriptor = os.open(lock, os.O_CREAT | os.O_EXCL | os.O_WRONLY, 0o600)
    except FileExistsError as error:
        raise SetupError(tr('Git is staging another operation; its index was not changed.')) from error
    os.close(descriptor)
    try:
        with tempfile.TemporaryDirectory(prefix=".index-", dir=state) as temporary:
            staged = Path(temporary) / "index"
            original = read_file(index)
            if original:
                staged.write_bytes(original[0])
            environment = dict(os.environ)
            for name in ("GIT_DIR", "GIT_WORK_TREE", "GIT_COMMON_DIR", "GIT_OBJECT_DIRECTORY", "GIT_ALTERNATE_OBJECT_DIRECTORIES"):
                environment.pop(name, None)
            environment["GIT_INDEX_FILE"] = str(staged)

            def index_git(*arguments, data=None):
                """index_git() 只向临时索引送入确定字节，不从尚未写入的工作树重新取材。"""
                result = subprocess.run(["git", "-C", str(root), *arguments], input=data,
                                        capture_output=True, env=environment)
                if result.returncode:
                    raise SetupError(result.stderr.decode(errors="replace").strip())
                return result.stdout

            if not original:
                index_git("read-tree", "--empty")
            entries = {path: value for path, value in changes.items()
                       if path.is_relative_to(target / ".clarity")
                       and not path.is_relative_to(target / ".clarity/.local")}
            current = target / ".clarity/current"
            if current.is_dir():
                for path in current.rglob("*"):
                    if path.is_file() and path not in entries and "__pycache__" not in path.parts and path.name != ".DS_Store":
                        entries[path] = read_file(path)
            if host_make is not None:
                relative = host_make.relative_to(root).as_posix()
                indexed = index_git("ls-files", "--stage", "--", relative)
                if indexed and (len(indexed.splitlines()) != 1 or indexed.split(b"\t", 1)[0].split()[2] != b"0"):
                    raise SetupError(tr('Host Makefile has unresolved Git conflicts; it was not staged automatically.'))
                content = index_git("show", ":" + relative) if indexed else None
                mode = 0o755 if indexed.startswith(b"100755 ") else 0o644
                entries[host_make] = (make.host_makefile(content, legacy), mode)
            commands = []
            for path, value in entries.items():
                relative = path.relative_to(root).as_posix()
                content, mode = value if value else (b"", 0)
                oid = index_git("hash-object", "-w", "--stdin", data=content).decode().strip()
                git_mode = ("100755" if mode & 0o111 else "100644") if value else "0"
                commands.append((git_mode + " " + oid + "\t" + relative).encode() + b"\0")
            index_git("update-index", "-z", "--index-info", data=b"".join(commands))
            changes[index] = (staged.read_bytes(), original[1] if original else 0o644)
            yield
    finally:
        lock.unlink(missing_ok=True)


def install(args: argparse.Namespace) -> dict:
    """install() 从固定 Git 版本准备原厂文件，再一次交付程序、Make 入口、运行快照及版本记录。

    current 已存在时从不参与替换；首次新 sidecar 使用同版 current，已有目录缺 current 则原样复制 initial。
    同一共享 Git 控制目录目前只绑定一个已登记工作树，拒绝另一工作树悄悄替换共享运行版本。
    """
    repo, state, hooks = repository_paths(Path(args.repo))
    root = git_root(repo)
    already_tracked = bool(git(root, "ls-files", "--", (repo / ".clarity").relative_to(root).as_posix())) if root else False
    review_state, review_hooks = state, hooks
    if root is not None:
        common = Path(git(root, "rev-parse", "--git-common-dir").decode().strip())
        review_state = state if root == repo else (common if common.is_absolute() else root / common).resolve() / "clarity"
        hook_value = Path(git(root, "rev-parse", "--git-path", "hooks").decode().strip())
        review_hooks = (hook_value if hook_value.is_absolute() else root / hook_value).resolve()
    sidecar = repo / ".clarity"
    fresh_sidecar = not os.path.lexists(sidecar)
    current_missing = not os.path.lexists(sidecar / "current")
    safe_parents(sidecar / "setup.py")
    safe_parents(state / "installation.json")
    with ExitStack() as locks:
        locks.enter_context(installation_lock(state))
        if review_state != state:
            locks.enter_context(installation_lock(review_state))
        manifest_path = state / "installation.json"
        previous_record = read_file(manifest_path)
        try:
            manifest = json.loads(previous_record[0]) if previous_record else None
            if manifest is not None and not isinstance(manifest, dict):
                raise ValueError("invalid installation record")
        except ValueError:
            if not fresh_sidecar:
                raise
            manifest = None
        if manifest and manifest.get("worktree_root") != str(repo):
            raise SetupError(tr('Unsupported installation record or a different bound worktree; shared installation was not replaced.'))
        if fresh_sidecar:
            # 用户已删除整个 sidecar；残留记录只作历史，不凭旧文件清单阻止这次首次安装。
            manifest = None
        elif manifest and manifest.get("version") != 1:
            raise SetupError(tr('Unsupported installation record or a different bound worktree; shared installation was not replaced.'))
        legacy = legacy_files(sidecar) if manifest is None else None
        if args.command == "update" and not existing_installation(repo):
            raise SetupError(tr('No sidecar is installed; run install first.'))
        candidate, source, selection, cache = candidate_release(args, manifest, state)
        commit = candidate["commit"]
        ref = candidate["ref"]
        if manifest:
            current = installed_identity(repo)[0]
            relation = commit_relation(cache, current.get("commit"), commit)
            comparison = release_tools().compare(current, candidate, relation=relation)
            if comparison == "conflict" or (comparison in {"older", "diverged", "unknown"} and args.ref is None):
                raise SetupError(tr(COMPARISON_MESSAGES[comparison]))
        # 测试只留在原厂仓库；旧版装过去的，会当作新版没有的文件删掉。snapshot() 仍取全部文件，认领旧安装时要拿它们逐个比对。
        files = {name: value for name, value in snapshot(cache, commit).items()
                 if not PurePosixPath(name).match("test_*.py")}
        required = {"setup.py", "README.md", "initial/rules.md", "initial/cases/case.md",
                    "engine/runner/install.py", "engine/runner/make_integration.py", "engine/runner/commit-msg"}
        if not required.issubset(files):
            raise SetupError(tr('Selected version lacks required installation files: ') + ", ".join(sorted(required - files.keys())))
        if manifest:
            owned = installed_files(sidecar, manifest)
            legacy_makefile = None
        else:
            owned, legacy_makefile = adopt_legacy(cache, commit, legacy)
        with tempfile.TemporaryDirectory(prefix=".prepare-", dir=state) as temporary:
            staged = Path(temporary)
            materialize(staged, files)
            new_install = load_module("clarity_release_install", staged / "engine/runner/install.py")
            new_install.engine_sources(staged / "engine")
            make = load_module("clarity_release_make", staged / "engine/runner/make_integration.py")
            files["Makefile"] = (make.rendered_sidecar_makefile(), 0o644)
            files[".gitignore"] = (sidecar_ignore(), 0o644)
            changes = {}
            for name in owned.keys() | files.keys():
                path = sidecar / name
                safe_parents(path)
                if name not in owned and read_file(path) is not None:
                    raise SetupError(tr('A new factory path is occupied by a local file: ') + str(path))
                changes[path] = files.get(name)
            make_name = manifest.get("host_makefile") if manifest else None
            promote = args.command == "install" and getattr(args, "track", None) == "yes" and root is not None
            names = {entry.name for entry in repo.iterdir()}
            effective = next((name for name in ("GNUmakefile", "makefile", "Makefile") if name in names), "Makefile")
            original_make = read_file(repo / effective)
            # 审核入口与 Git 归属分开：默认不跟踪仍须可直接运行 make review；只有 promote 才改索引。
            if make_name and effective != make_name:
                raise SetupError(tr('The effective host Makefile has changed; check the original entry first.'))
            make_name = effective
            host_make = repo / make_name
            changes[host_make] = (make.host_makefile(original_make[0] if original_make else None, legacy_makefile),
                                  original_make[1] if original_make else 0o644)
            current = sidecar / "current"
            if os.path.lexists(current):
                if current.is_symlink() or not current.is_dir():
                    raise SetupError(tr('current is not a regular directory; it was not initialized: ') + str(current))
            elif args.command == "install":
                seed = current_seed(cache, commit) if fresh_sidecar else {
                    name.removeprefix("initial/"): value for name, value in files.items() if name.startswith("initial/")}
                changes.update({current / name: value for name, value in seed.items()})
            elif current_missing:
                changes.update({current / name.removeprefix("initial/"): value
                                for name, value in files.items() if name.startswith("initial/")})
            # current 的创建只使旧采用关系失效；程序缓存可由完整发布版本补回，不要求损坏副本可执行。
            hook_manifest = manifest or {"worktree_root": str(repo)}
            if root is None:
                changes.update(runtime_changes(state, None, staged, hook_manifest,
                                               reset_basis=current_missing and not fresh_sidecar, fresh=fresh_sidecar))
            elif review_hooks is not None:
                root_runtime = root == repo
                reset_basis = current_missing and not fresh_sidecar
                bound_runtime = root_runtime
                if not root_runtime:
                    active = read_file(review_state / "config.json")
                    config = json.loads(active[0]) if active else {}
                    selections = config.get("basis_selections", [])
                    prefix = (sidecar / "current").relative_to(root).as_posix()
                    bound_runtime = (config.get("sidecar_project") == str(repo)
                                     or any(name == prefix or name.startswith(prefix + "/") for name in selections))
                if bound_runtime:
                    changes.update(runtime_changes(review_state, review_hooks, staged, hook_manifest,
                                                   reset_basis=reset_basis, fresh=fresh_sidecar))
                if fresh_sidecar and bound_runtime:
                    for name in ("commit-msg", "pre-commit"):
                        path = review_hooks / name
                        if new_install.is_owned_hook(path):
                            changes[path] = None
            hook_records = {}
            for name in ("commit-msg", "pre-commit"):
                if hooks is None:
                    continue
                path = hooks / name
                value = changes.get(path, read_file(path))
                if value is not None and new_install.is_owned_hook(path):
                    hook_records[name] = fingerprint(value)
            record = {"version": 1, "worktree_root": str(repo), "source": source, "ref": ref,
                      "selection": selection, "release": {key: value for key, value in candidate.items() if key != "ref"},
                      "commit": commit, "previous_commit": manifest["commit"] if manifest else None,
                      "previous_release": manifest.get("release") if manifest else None,
                      "previous_source": manifest["source"] if manifest else None,
                      "installed_at": datetime.now(timezone.utc).isoformat(), "host_makefile": make_name,
                      "track_git": manifest.get("track_git", already_tracked) if args.command == "update" and manifest else bool(promote or already_tracked),
                      "files": {name: fingerprint(value) for name, value in sorted(files.items())},
                      "hooks": hook_records}
            changes[manifest_path] = (encoded(record), 0o600)
            if args.command == "install" and root is not None and not promote and not already_tracked:
                exclude, value = local_exclude(repo, root)
                changes[exclude] = value
            if promote:
                exclude, value = local_exclude(repo, root, ignored=False)
                if exclude.exists():
                    changes[exclude] = value
                with tracking_index(root, repo, state, changes, repo / make_name if make_name else None, make, legacy_makefile):
                    apply_transaction(state, changes)
            else:
                apply_transaction(state, changes)
    return record


def main(argv: list[str] | None = None) -> int:
    """main() 先检测安装并处理升级；只有全新安装才询问 Git 跟踪，不替用户建立仓库。

    重新安装程序也保留已有 current；恢复出厂不属于这里的选择。
    """
    parser = argparse.ArgumentParser(description=tr('Install or update the Clarity sidecar.'))
    commands = parser.add_subparsers(dest="command", required=True)
    for command in ("install", "update"):
        child = commands.add_parser(command)
        child.add_argument("--repo", default=".", help=tr('Installation directory; default is the current directory, never the parent Git root.'))
        child.add_argument("--source", help=tr('Upstream Git URL or local path; initially GitHub HTTPS, then reuse the selected source; supply explicitly to switch.'))
        child.add_argument("--ref", help=tr('Explicit upstream Git branch, tag, or commit; otherwise reuse the selection, initially the latest stable release.'))
        if command == "update":
            query = child.add_mutually_exclusive_group()
            query.add_argument("--version", dest="show_version", action="store_true", help=tr('Show the installed Clarity version offline without changing files.'))
            query.add_argument("--check", dest="check_version", action="store_true", help=tr('Check the selected source for updates without deploying files.'))
        if command == "install":
            child.add_argument("--track", choices=("yes", "no"), help=tr('Add a fresh installation to host Git tracking; prompt by default, Enter means no.'))
    args = parser.parse_args(argv)
    try:
        target = Path(args.repo).expanduser().resolve()
        if args.command == "update":
            if not existing_installation(target):
                raise SetupError(tr('No .clarity directory exists here; use the first-install entry.'))
            if args.show_version or args.check_version:
                return inspect_version(args)
        elif existing_installation(target):
            choice = ask(tr('Clarity detected: [1] Update (default)  [2] Fresh installation (keep current): '),
                         {"1": "update", "update": "update", "更新": "update", "2": "install", "install": "install", "全新安装": "install",
                          tr("update").casefold(): "update", tr("fresh installation").casefold(): "install"}, "update")
            if choice == "update":
                args.command = "update"
                return deliver(args)
        if args.command == "install" and git_root(target) is not None and args.track is None:
            args.track = ask(tr('Add .clarity to Git tracking? [y/N]: '),
                             {"y": "yes", "yes": "yes", "是": "yes", "n": "no", "no": "no", "否": "no",
                              tr("yes").casefold(): "yes", tr("no").casefold(): "no"}, "no")
        return deliver(args)
    except (SetupError, OSError, ValueError, KeyError, TypeError, ImportError) as error:
        message = ('Clarity version query did not complete: ' if getattr(args, "show_version", False)
                   else 'Clarity update check did not complete: ' if getattr(args, "check_version", False)
                   else 'Clarity installation/update did not complete: ')
        _report_setup_error(error, message)
        return 2


def deliver(args: argparse.Namespace) -> int:
    """deliver() 执行已经选定的安装或升级，成功仅表示软件交付，不宣称代码审核已启用或通过。"""
    try:
        record = install(args)
    except (SetupError, OSError, ValueError, KeyError, TypeError, ImportError) as error:
        _report_setup_error(error)
        return 2
    print(tr('Clarity installed at: ') + record["worktree_root"] + "/.clarity")
    print(tr('Upstream source: ') + record["source"])
    print(tr('Product version: ') + (record["release"].get("product_version") or tr('unversioned')))
    print(tr('Release type: ') + tr(record["release"]["kind"]))
    print(tr('Build time (UTC): ') + (record["release"].get("built_at") or tr('unknown')))
    print(tr('Actual commit: ') + record["commit"])
    print(tr('Existing current was preserved. A new sidecar uses release current; a missing current in an existing sidecar is restored from initial.'))
    print(tr('Start a code review with: make review'))
    return 0


if __name__ == "__main__":
    sys.exit(main())
