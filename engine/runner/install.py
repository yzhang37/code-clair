#!/usr/bin/env python3
"""给这个仓库装上 Clarity 的 pre-commit hook，也在第一次审核前把要用的东西备好；不会运行目标项目里的程序，也不会启动审核。

make review 第一次运行时自动备好三样，这时不装 hook：核对过的一份 Clarity 程序、项目采用的规则原文、审核设置。
直接运行这个文件才装 pre-commit hook，以后提交代码就会自动审核；加 --uninstall 只卸掉自己装的 pre-commit hook，规则、设置和审核记录都留着。
make review-install 装的是另一种，叫 commit-msg hook，不在这里装。
把 Clarity 装进项目、以后升级，是 setup.py 的事；它和其他程序也从这里引用几个共用的函数，比如找到审核记录存在哪里。
"""

from __future__ import annotations

# 动态安装会按文件路径加载本模块；只补同版 runner 搜索路径，不依赖宿主技术栈。
import sys
from pathlib import Path
if str(Path(__file__).resolve().parent) not in sys.path:
    sys.path.insert(0, str(Path(__file__).resolve().parent))
from i18n import tr


import argparse
from datetime import datetime, timezone
import hashlib
import json
import os
import shlex
import shutil
import stat
import subprocess
import tempfile
from diagnostic_evidence import evidence_text
from agent_choice import chosen_agent, saved_agent, without_found_programs
from agents import AGENTS, FILES as AGENT_FILES
from model import agent_settings
from model_common import ModelFailure


HOOK_MARKER = "# clarity-review-hook v1"
HOOK_NAMES = ("pre-commit",)
# 累计台账、命令诊断和任务调度必须进入同一引擎摘要及安装副本，旧任务才能继续使用冻结 runner 对应的协议。
ENGINE_RUNNERS = ("review.py", "review_tasks.py", "review_diagnostics.py", "diagnostic_evidence.py", "command_diagnostics.py", "review_ledger.py", "review_snapshot.py", "model_common.py", "acp_model.py", "acp_runtime.py", "model.py", "agent_choice.py", *AGENT_FILES,
                  "review_context.py", "context_server.py",
                  "directory_snapshot.py", "source_content.py", "make_integration.py", "release.py", "install.py", "rules_check.py", "rules_report.py",
                  "material_check.py", "maintenance.py", "i18n.py")
REQUIRED_PROMPTS = ("review.md", "summarize.md", "learn.md", "rules-check.md", "material-check.md")
DEFAULT_BASIS_SELECTIONS = (".clarity/current/rules.md", ".clarity/current/cases")
ENGINE_BASIS_ROOT = ".clarity/engine"


class InstallError(Exception):
    """InstallError 表示安装条件不足，调用者可据消息修复后重试。"""


def git_output(repo: Path, *arguments: str) -> str:
    """git_output() 读取 Git 的路径事实，失败时保留可操作的错误消息。"""
    result = subprocess.run(
        ["git", "-C", str(repo), *arguments],
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        text=True,
        check=False,
    )
    if result.returncode:
        raise InstallError(result.stderr.strip() or tr('Git could not read repository information.'))
    return result.stdout.strip()


def repository_paths(requested_repo: Path) -> tuple[Path, Path, Path]:
    """repository_paths() 从仓库根目录询问 Git，统一普通仓库和 worktree 的路径语义。

    hooks 路径由 Git 解释 core.hooksPath；common dir 承载同一仓库共享的引擎。
    相对结果相对于此次 Git 命令的工作目录展开，不自行猜测 .git 的形状。
    """
    repo = Path(git_output(requested_repo.expanduser().resolve(), "rev-parse", "--show-toplevel")).resolve()
    common_value = Path(git_output(repo, "rev-parse", "--git-common-dir"))
    hooks_value = Path(git_output(repo, "rev-parse", "--git-path", "hooks"))
    common_dir = (repo / common_value).resolve() if not common_value.is_absolute() else common_value.resolve()
    hooks_dir = (repo / hooks_value).resolve() if not hooks_value.is_absolute() else hooks_value.resolve()
    return repo, common_dir, hooks_dir


def review_location(requested: Path):
    """review_location() 让普通目录使用 sidecar 本机状态，Git 只为 Git 快照提供控制目录。

    没有 Git 程序或仓库不妨碍目录审核；其他 Git 故障保留原始原因，不误报成未初始化。
    先在普通目录安装后再建立 Git 时，沿用已有本机状态，避免遗失模型偏好与采用资料。
    """
    project = requested.expanduser().resolve()
    local = project / ".clarity/.local"
    if not shutil.which("git"):
        return project, local, False
    result = subprocess.run(["git", "-C", str(project), "rev-parse", "--show-toplevel"],
                            capture_output=True, env={**os.environ, "LC_ALL": "C"})
    if result.returncode:
        reason = result.stderr.decode(errors="replace").strip()
        if "not a git repository" not in reason.lower():
            raise InstallError(reason or "Git could not identify the selected directory.")
        return project, local, False
    repo = Path(result.stdout.decode().strip()).resolve()
    common = Path(git_output(repo, "rev-parse", "--git-common-dir"))
    state = (common if common.is_absolute() else repo / common).resolve() / "clarity"
    if repo == project and any((local / name).is_file() for name in ("installation.json", "config.json")):
        state = local
    return repo, state, True


def is_owned_hook(path: Path) -> bool:
    """is_owned_hook() 只认可本安装器的常规脚本标记，避免跟随链接覆盖别人的 hook。"""
    if path.is_symlink() or not path.is_file():
        return False
    try:
        lines = path.read_text(encoding="utf-8").splitlines()
    except (OSError, UnicodeError):
        return False
    return len(lines) >= 2 and lines[0] == "#!/bin/sh" and lines[1] == HOOK_MARKER


def check_hook_ownership(hooks_dir: Path) -> None:
    """check_hook_ownership() 在任何安装写入前检查 pre-commit 所有权，拒绝覆盖其他人的入口。"""
    conflicts = [str(hooks_dir / name) for name in HOOK_NAMES
                 if os.path.lexists(hooks_dir / name) and not is_owned_hook(hooks_dir / name)]
    if conflicts:
        raise InstallError(tr('An existing pre-commit hook is not owned by this installer; it was not overwritten:\n') + "\n".join(conflicts))


def engine_sources(source_root: Path) -> dict[str, Path]:
    """engine_sources() 仅选共享模型、编写原则、流程、角色提示词及运行模块，不复制仓库知识或模板。

    必须的角色文件先逐项验证；其他共享 Markdown 提示词也随同版引擎保存。
    本层只检查依赖可读取，不把文件齐全当作模型审查已完成。
    """
    required = ["README.md", "principles.md", "workflow.md", "runner/locales/aliases.json"]
    required.extend("prompts/" + name for name in REQUIRED_PROMPTS)
    required.extend("runner/" + name for name in ENGINE_RUNNERS)
    if (source_root / "release.json").exists():
        required.append("release.json")
    sources = {name: source_root / name for name in required}
    for path in (source_root / "prompts").glob("*.md"):
        sources[path.relative_to(source_root).as_posix()] = path
    for path in (source_root / "runner/locales").glob("*.json"):
        sources[path.relative_to(source_root).as_posix()] = path
    for name, path in sources.items():
        if path.is_symlink() or not path.is_file():
            raise InstallError(tr('Installation dependency is missing or is not a regular file: ') + str(path))
        try:
            path.read_bytes()
        except OSError as error:
            raise InstallError(tr('Installation dependency cannot be read: ') + name + ": " + str(error)) from error
    return dict(sorted(sources.items()))


def engine_digest(files: dict[str, bytes]) -> str:
    """engine_digest() 按有序相对路径和文件原文计算引擎版本，供运行器核对输入关系。

    路径和内容之间的零字节边界避免简单连接的歧义；耗时与全部引擎字节数成正比。
    摘要记录安装版本，不把可被本机用户修改的文件说成不可绕过的权限边界。
    """
    digest = hashlib.sha256()
    for name in sorted(files):
        digest.update(name.encode("utf-8"))
        digest.update(b"\0")
        digest.update(files[name])
        digest.update(b"\0")
    return digest.hexdigest()


def basis_files(repo: Path, requested: list[str]) -> list[str]:
    """basis_files() 保留显式选入资料，未选择时只发现目标仓库自己的正式资料位置。

    目录按相对路径展开并去重，忽略占位文件及空文件；不扫描 proposals 或共享 knowledge。
    固定的 .clarity/engine 目录承载流程和元原则，显式选择或父目录展开都不能把它变成产品标准。
    材料编写质量由显式质量入口检查；规则能否支持本次代码判断由实际审核说明，本层不作语义通过承诺。
    """
    selections = requested or list(DEFAULT_BASIS_SELECTIONS)
    collected: set[str] = set()
    for selection in selections:
        relative = Path(selection)
        if relative.is_absolute() or ".." in relative.parts or relative == Path("."):
            raise InstallError(tr('Basis must be an explicit relative path inside the repository: ') + selection)
        if relative.as_posix() == ENGINE_BASIS_ROOT or relative.as_posix().startswith(ENGINE_BASIS_ROOT + "/"):
            raise InstallError(tr('Engine materials cannot be used as product rules: ') + selection)
        selected = repo / relative
        if selected.is_symlink():
            raise InstallError(tr('Basis path cannot be a symbolic link: ') + selection)
        if not selected.exists():
            if requested:
                raise InstallError(tr('Explicitly selected basis does not exist: ') + selection)
            continue
        try:
            selected.resolve().relative_to(repo)
        except ValueError as error:
            raise InstallError(tr('Basis path is outside the target repository: ') + selection) from error
        candidates = sorted(selected.rglob("*")) if selected.is_dir() else [selected]
        for candidate in candidates:
            name = candidate.relative_to(repo).as_posix()
            if name == ENGINE_BASIS_ROOT or name.startswith(ENGINE_BASIS_ROOT + "/"):
                raise InstallError(tr('Engine materials cannot be used as product rules: ') + name)
            if candidate.is_symlink():
                raise InstallError(tr('Basis directory contains a symbolic link: ') + candidate.relative_to(repo).as_posix())
            if not candidate.is_file() or candidate.name == ".gitkeep":
                continue
            if not candidate.read_bytes().strip():
                continue
            collected.add(candidate.relative_to(repo).as_posix())
    if not collected:
        raise InstallError(tr('No valid target-repository basis files were found; create project .clarity materials or select them with --basis.'))
    return sorted(collected)


def hook_script(name: str, engine_dir: Path, config_path: Path) -> bytes:
    """hook_script() 生成先核对绑定目标、再转交同一审核入口的 pre-commit hook。

    仓库根目录运行时从 Git 查询，因此共享 hook 的 worktree 不会固定到安装时的工作区。
    目标或解释器文件失效时由 Shell 提示未审核并允许提交，不借助已失效的 Python 程序。
    可用目标继续由 exec 继承 GIT_INDEX_FILE 与原返回结果，让审核器取得 Git 实际准备提交的快照。
    本函数只返回新脚本文本，已安装的旧 hook 须经过安装或更新接点才能得到这些检查。
    """
    command = [sys.executable, str(engine_dir / "runner" / "review.py"), "hook", name]
    rendered = " ".join(shlex.quote(part) for part in command)
    script = (
        "#!/bin/sh\n"
        + HOOK_MARKER + "\n"
        + 'repo=$(git rev-parse --show-toplevel) || exit $?\n'
        # 生成的 pre-commit 在 exec 前执行失效目标的 Shell 检查，与 commit-msg 的失效入口约定一致。
        # 检查对象是上方 command 固定的解释器和 engine_dir/runner/review.py，不是用于激活 sidecar 的另一个标记文件。
        # 检查必须随脚本一起生成并在每次 git commit 时执行；只在 Python 生成器里检查安装当时的文件，无法处理安装后删除目标。
        # 用 Shell 核对解释器为可执行普通文件、Python 目标为可读普通文件，路径保持正确引用；.py 不需要可执行位。
        # 目标缺失、不可读或解释器文件不可执行时，Shell 自行输出英文失效原因及“本次未审核、允许提交”，再返回 0，不调用 Python/i18n/review 来提示。
        # 这不是 clear 或审核完成，也不删除正在运行的 hook、不改 Git 配置、不自动下载或重装；下一次提交仍会检查。
        # 解释器和目标可用时继续原 exec，保留 Git 的索引环境、原参数与审核结果；不得吞掉程序启动后的任意失败。
        # 保留绑定 sidecar 的删除停用及显式外置资料模式，不能把没有 .clarity 作为所有旧入口的统一跳过条件。
        # 验收要安装生成后的真实 hook，删除其绑定目标或解释器后执行普通 git commit，确认未运行审核且能提交；可用目标仍须执行并传播原返回结果。
        # 保护前提是 Git 能启动该 Shell hook；检查后目标变化或加载失败仍由原 exec 返回，不能把文件检查写成启动成功保证。
        + "clarity_python=" + shlex.quote(command[0]) + "\n"
        + "reviewer_program=" + shlex.quote(command[1]) + "\n"
        + 'if [ ! -f "$reviewer_program" ] || [ ! -r "$reviewer_program" ]; then\n'
        + "    printf '%s\\n' 'Clarity review program is missing or unreadable; this commit was not reviewed. Commit allowed.' >&2\n"
        + '    exit 0\nfi\n'
        + 'if [ ! -f "$clarity_python" ] || [ ! -x "$clarity_python" ]; then\n'
        + "    printf '%s\\n' 'Clarity Python interpreter is unavailable; this commit was not reviewed. Commit allowed.' >&2\n"
        + '    exit 0\nfi\n'
        + "exec " + rendered + ' --repo "$repo" --config '
        + shlex.quote(str(config_path)) + "\n"
    )
    return script.encode("utf-8")


def replace_file(path: Path, content: bytes, mode: int) -> dict:
    """replace_file() 原子替换单份文件并返回本次暂存身份，供恢复接点识别自己的写入。

    替换自身抛错时也尽量附上准备身份；调用方仍要回读，不能据此认定替换已经成功。
    """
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
    """_recovery_text() 复用共享证据脱敏和控制字符转义，完整磁盘原因与有界终端摘要分开。"""
    try:
        text = evidence_text(value)
        return text if limit is None or len(text) <= limit else text[:limit] + "... [truncated]"
    except BaseException:
        return "Message unavailable for " + type(value).__name__


def _check_recovery_path(path: Path) -> None:
    """_check_recovery_path() 拒绝沿链接或非目录父路径准备、替换和恢复受控文件。"""
    for parent in path.parents:
        if parent.is_symlink() or (parent.exists() and not parent.is_dir()):
            raise InstallError("Installation path traverses a link or non-directory: " + str(parent))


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


def _recovery_save(path: Path, report: dict) -> None:
    """_recovery_save() 将恢复步骤原子保存为仅当前用户可读的记录，写失败交由调用方决定停止或保全。"""
    descriptor, name = tempfile.mkstemp(prefix=".recovery-", dir=path.parent)
    temporary = Path(name)
    try:
        with os.fdopen(descriptor, "wb") as output:
            output.write((json.dumps(report, ensure_ascii=False, indent=2) + "\n").encode("utf-8"))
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
    _check_recovery_path(path)
    result = {}
    for parent in path.parents:
        try:
            info = parent.lstat()
        except FileNotFoundError:
            continue
        if not stat.S_ISDIR(info.st_mode):
            raise InstallError("Recovery parent is not a regular directory: " + str(parent))
        result[str(parent)] = [info.st_dev, info.st_ino]
    return result


def _recovery_check_parents(parents: dict) -> None:
    """_recovery_check_parents() 逐项核对此前存在的目录，缺失、链接或身份变化均停止该项写入。"""
    for name, identity in parents.items():
        path = Path(name)
        info = path.lstat()
        if not stat.S_ISDIR(info.st_mode) or [info.st_dev, info.st_ino] != identity:
            raise InstallError("Recovery parent identity changed: " + str(path))


def _recovery_file(path: Path) -> tuple[tuple[bytes, int] | None, dict]:
    """_recovery_file() 同时取得文件正文、权限及身份，读取期间变化或非普通文件均不猜成原态。"""
    _check_recovery_path(path)
    try:
        before = path.lstat()
    except FileNotFoundError:
        return None, {"exists": False}
    if not stat.S_ISREG(before.st_mode):
        raise InstallError("Not a manageable regular file: " + str(path))
    value = (path.read_bytes(), stat.S_IMODE(before.st_mode))
    after = path.lstat()
    if (value is None or not stat.S_ISREG(before.st_mode)
            or (before.st_dev, before.st_ino, before.st_size, before.st_mtime_ns, before.st_ctime_ns)
            != (after.st_dev, after.st_ino, after.st_size, after.st_mtime_ns, after.st_ctime_ns)):
        raise InstallError("File changed while reading recovery state: " + str(path))
    return value, {"exists": True, "identity": [after.st_dev, after.st_ino],
                   "mode": value[1], "sha256": hashlib.sha256(value[0]).hexdigest()}


def _recovery_finish(state: Path, backup: Path, report: dict) -> tuple[Path | None, bool]:
    """_recovery_finish() 先另存失败诊断，只有原态逐项核实且记录可交付时才清理已无用备份。

    未核实、诊断失败或清理失败都保留现场，下一次安装仍须先处理残留。
    """
    diagnostic = None
    report["backup_retained"] = True
    try:
        directory = state / "install-diagnostics"
        _check_recovery_path(directory / "record.json")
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


def _recovery_engine(path: Path) -> dict:
    """_recovery_engine() 只冻结 Clarity 引擎树的内容、权限和身份，不遍历宿主业务项目。

    链接只记录链接自身目标的摘要，不跟随读取；目录读取期间变化或遇到特殊文件即报告未知。
    移动整个旧目录后身份仍可核对，回退不得凭同名目录推断它是本次新引擎。
    时间随这棵引擎树的目录项与普通文件正文总量增长，空间保存每项固定大小的摘要。
    """
    _check_recovery_path(path)
    try:
        root = path.lstat()
    except FileNotFoundError:
        return {"exists": False}
    if not stat.S_ISDIR(root.st_mode):
        raise InstallError("Engine is not a regular directory: " + str(path))
    entries = {}

    def visit(current: Path, name: str) -> None:
        """visit() 不跟随链接逐项取证，并在子项读取后确认目录没有在途中变化。"""
        before = current.lstat()
        entry = {"identity": [before.st_dev, before.st_ino], "mode": stat.S_IMODE(before.st_mode)}
        if stat.S_ISDIR(before.st_mode):
            entry["kind"] = "directory"
            entries[name] = entry
            for child in sorted(current.iterdir()):
                visit(child, child.relative_to(path).as_posix())
        elif stat.S_ISREG(before.st_mode):
            _, snapshot = _recovery_file(current)
            entry.update(kind="file", sha256=snapshot["sha256"])
            if snapshot["identity"] != entry["identity"] or snapshot["mode"] != entry["mode"]:
                raise InstallError("Engine file changed while reading recovery state: " + str(current))
            entries[name] = entry
        elif stat.S_ISLNK(before.st_mode):
            entry.update(kind="symlink", target_sha256=hashlib.sha256(os.fsencode(os.readlink(current))).hexdigest())
            entries[name] = entry
        else:
            raise InstallError("Engine contains an unmanaged special file: " + str(current))
        after = current.lstat()
        if (before.st_dev, before.st_ino, before.st_mode, before.st_size, before.st_mtime_ns, before.st_ctime_ns) != (
                after.st_dev, after.st_ino, after.st_mode, after.st_size, after.st_mtime_ns, after.st_ctime_ns):
            raise InstallError("Engine changed while reading recovery state: " + str(current))

    visit(path, ".")
    return {"exists": True, "entries": entries}


def local_basis(repo: Path, selections: list[str]) -> dict[str, dict]:
    """local_basis() 冻结明确选择的本机资料，不把未跟踪业务代码混入 Git 审核对象。

    路径成员、原文与模式共同构成快照；删除与清空留给新旧配对表达，链接及二进制不作普通正文。
    扫描与散列随选中路径及其正文总量增长，单次冻结的正文上限与审核输入容量一致。
    """
    result, size = {}, 0
    for selection in selections:
        relative = Path(selection)
        if relative.is_absolute() or ".." in relative.parts or relative == Path("."):
            raise InstallError(tr('Basis must be an explicit relative path inside the repository: ') + selection)
        selected = repo / relative
        paths = [selected]
        if selected.is_dir() and not selected.is_symlink():
            paths.extend(sorted(selected.rglob("*")))
        for path in paths:
            for parent in (path, *path.parents):
                if parent == repo:
                    break
                if parent.is_symlink():
                    raise InstallError(tr('Basis path cannot be a symbolic link: ') + str(parent))
            if not path.exists() or path.is_dir() or path.name == ".gitkeep":
                continue
            if not path.is_file():
                raise InstallError(tr('Installation dependency is missing or is not a regular file: ') + str(path))
            name = path.relative_to(repo).as_posix()
            if name == ENGINE_BASIS_ROOT or name.startswith(ENGINE_BASIS_ROOT + "/"):
                raise InstallError(tr('Engine materials cannot be used as product rules: ') + name)
            raw = path.read_bytes()
            size += len(raw)
            if size > 1_500_000 or b"\0" in raw:
                raise InstallError(tr('Local review materials are binary or exceed 1.5 MB.'))
            result[name] = {"text": raw.decode("utf-8"), "oid": "sha256:" + hashlib.sha256(raw).hexdigest(),
                            "mode": "100755" if path.stat().st_mode & 0o111 else "100644"}
    return dict(sorted(result.items()))


def prepare_review(repo: Path, project: Path | None = None) -> None:
    """prepare_review() 在明确审核时准备缺失或已失效的资料采用记录，不安装提交 hook。

    调用方须持有 running.lock；完整配置原样保留，避免把本轮候选重新采用。
    整个 current 重建后只清除旧采用关系并保留模型偏好，本次明确审核才采用当前本机规则原文。
    首次代码任务不读取案例或其底稿；Git 历史不覆盖此次采用，后续改写也不自动替换正式规则。
    """
    _, state, _ = review_location(repo)
    config_path = state / "config.json"
    previous = json.loads(config_path.read_text()) if config_path.exists() else {}
    if not isinstance(previous, dict):
        raise InstallError(tr('Model configuration must be a JSON object'))
    # 资料采用记录完整时什么都不改；用哪家 AI 不在这里决定，留给审核时的 agent_choice.py。
    if not previous.get("basis_reset") and (previous.get("basis_selections") or previous.get("basis")):
        return
    # 重写设置时顺手去掉 Clarity 自己找到的程序位置，留着会让人以为它还管用。
    previous = without_found_programs(previous)
    project = (project or repo).resolve()
    selections = [(project / DEFAULT_BASIS_SELECTIONS[0]).relative_to(repo).as_posix()]
    cases_root = (project / DEFAULT_BASIS_SELECTIONS[1]).relative_to(repo).as_posix() + "/"
    rules = project / ".clarity/current/rules.md"
    materials = local_basis(repo, selections)
    if not rules.is_file() or not materials.get(selections[0], {}).get("text", "").strip():
        raise InstallError(tr('First review needs project rules. Fill .clarity/current/rules.md, then run make review again.'))
    # 重建资料不是重置审核偏好；旧采用字段不能随偏好一起带回，否则会重新支配刚恢复的 current。
    preserved = {name: value for name, value in previous.items()
                 if name not in {"basis", "basis_hashes", "basis_selections", "basis_source", "basis_snapshot",
                                 "basis_worktree", "basis_ignored", "cases_root", "basis_reset"}}
    preserved["sidecar_project"] = str(project)
    args = argparse.Namespace(repo=str(repo), basis=selections, codex_bin=previous.get("codex_bin"),
                              agent=previous.get("agent"), agent_command=previous.get("agent_command"),
                              model=previous.get("model"), reviewers=previous.get("reviewers", 2),
                              timeout=previous.get("timeout", 600))
    install(args, with_hook=False, adopted_local=materials, preserved_config=preserved,
            cases_root=cases_root)


def _agent_preferences(args, config_path, explicit):
    """_agent_preferences() 只留下已经选过的那家，不替用户挑；没选过就返回空，等审核时再问。

    explicit 表示用户直接运行 install.py：命令里写明的先确认能启动再记下，没写就沿用项目原来的选择。
    CLARITY_AGENT_COMMAND 是用户写明的启动命令，与命令里写的合在一起记，但不盖掉项目原来的选择。
    """
    fields = ("agent", "agent_command", "codex_bin")
    given = {key: getattr(args, key, None) for key in fields if getattr(args, key, None) is not None}
    if given and not explicit:
        return given
    command = os.environ.get("CLARITY_AGENT_COMMAND")
    if not given:
        saved = without_found_programs(json.loads(config_path.read_text())) if config_path.is_file() else {}
        kept = {key: saved[key] for key in fields if saved.get(key) is not None}
        if kept or not command:
            return kept
    # 只写了程序位置不算选了哪家，所以环境变量排在它前面。
    given["agent"] = given.get("agent") or chosen_agent(None, {}) or saved_agent(given) or "custom"
    if command:
        given["agent_command"] = json.loads(command)
    return agent_settings(given)


def install(args: argparse.Namespace, *, with_hook=True, adopted_local=None,
            preserved_config=None, cases_root=None) -> None:
    """install() 核对输入并暂存新引擎后，依次替换本机引擎、配置与显式启用的 pre-commit。

    引擎放在调用方选定的本机状态目录，独立于候选内容；不修改资料、Git 配置或业务代码。
    本函数用于运行配置准备或显式 hook 激活；宿主 sidecar 的主安装和升级另由 setup.py 的 apply_transaction() 交付。
    写前保存原字节、权限、缺席与引擎身份，步骤和恢复材料置于不会随退出自动删除的受控目录。
    失败后文件分别核对并尝试恢复；旧引擎仅在新目录已安全清除且目标确认空缺时归位。
    原态逐项回读成功才清理备份，未知与冲突保留现场，并通过 InstallError 交付初始错误和各项结果。
    本层只扫描 Clarity 引擎树及配置与 hook，不扫描或复制宿主业务项目。
    多份文件不是整体原子事务，不保证其他本机写入或断电可恢复；本地拥有者仍可卸载或绕过此入口。
    """
    repo, clarity_dir, has_git = review_location(Path(args.repo))
    if with_hook and not has_git:
        raise InstallError("Commit hooks require Git; use make review to review an ordinary directory.")
    hooks_dir = repository_paths(repo)[2] if with_hook else None
    if with_hook:
        check_hook_ownership(hooks_dir)
    source_root = Path(__file__).resolve().parent.parent
    files = {name: path.read_bytes() for name, path in engine_sources(source_root).items()}
    # 首次手动审核只准备本次所需规则；旧显式安装的资料选择仍按原配置保留。
    requested = args.basis if with_hook else [name for name in args.basis if (repo / name).exists()]
    adopted_basis = basis_files(repo, requested)
    engine_dir = clarity_dir / "engine"
    config_path = clarity_dir / "config.json"
    settings = _agent_preferences(args, config_path, with_hook)
    if engine_dir.is_symlink() or (with_hook and engine_dir.exists() and not config_path.is_file()):
        raise InstallError(tr('Existing engine has no installer configuration or is a symbolic link; overwrite refused: ') + str(engine_dir))
    config = {**(preserved_config or {}),
        "version": 1,
        "basis": adopted_basis,
        # 绑定安装时显式采用的原文字节，运行器据此区分首次资料与同次新增候选资料。
        "basis_hashes": {name: hashlib.sha256((repo / name).read_bytes()).hexdigest()
                         for name in adopted_basis},
        # 保存选择边界，让运行器从固定 Git 树发现目录中的新增案例，不依赖安装时文件清单。
        "basis_selections": list(args.basis or DEFAULT_BASIS_SELECTIONS),
        # 两个独立首审用于之后交叉反证；这是默认编排，不是多数票放行门槛。
        "reviewers": args.reviewers,
        **settings,
        # 不指定模型时沿用所选 Agent 的默认；Pi 自己管理供应商与模型，不在审核器维护目录。
        "model": args.model,
        # 每次模型调用的时限，只管检查规则和案例，以及 custom 审代码；接好的几家审代码不限时，见 model.py 的 run()。
        # 超时须报告审核未完成，不能伪装代码失败或通过。
        "timeout": args.timeout,
        "engine_digest": engine_digest(files),
    }
    if adopted_local is not None:
        config.update(basis_source="local", basis_snapshot=adopted_local,
                      basis_worktree=str(repo), basis=sorted(adopted_local))
        config["basis_hashes"] = {name: hashlib.sha256(entry["text"].encode()).hexdigest()
                                  for name, entry in adopted_local.items()}
    if not with_hook:
        config["cases_root"] = cases_root or DEFAULT_BASIS_SELECTIONS[1] + "/"
    config_bytes = (json.dumps(config, ensure_ascii=False, indent=2) + "\n").encode("utf-8")
    new_files = {config_path: (config_bytes, 0o600)}
    if with_hook:
        new_files.update({hooks_dir / name: (hook_script(name, engine_dir, config_path), 0o755)
                          for name in HOOK_NAMES})
    originals, original_states, parents = {}, {}, {}
    for path in new_files:
        originals[path], original_states[path] = _recovery_file(path)
        parents[path] = _recovery_parents(path)
    initial_parents = dict(parents)
    original_engine = _recovery_engine(engine_dir)
    clarity_dir.mkdir(parents=True, exist_ok=True)
    _check_recovery_path(clarity_dir / "record.json")
    if list(clarity_dir.glob("install-backup-*")):
        raise InstallError("Backups from an earlier installation remain; inspect recovery status first: " + str(clarity_dir))
    backup = Path(tempfile.mkdtemp(prefix="install-backup-", dir=clarity_dir))
    staged_engine, previous_engine = backup / "new-engine", backup / "previous-engine"
    report = {"version": 1, "kind": "runtime_engine_activation", "backup_directory": str(backup),
              "actions": [], "diagnostic_errors": [], "targets": [], "rollback_verified": False,
              "original_engine": original_engine}
    touched, written_states, created_directories = [], {}, {}
    # 文件恢复仍是原子替换，会取得新 inode；核对原 bytes/mode 与实际恢复身份，旧引擎整目录移动则仍核对其原身份。
    restored_states = dict(original_states)
    new_engine = None
    engine_parents = _recovery_parents(engine_dir)
    for path in parents:
        if path.is_relative_to(clarity_dir):
            parents[path] = {**parents[path], **engine_parents}
    try:
        # 先准备新引擎、配置和 hook，并保存旧文件 bytes/mode/缺席及旧引擎身份，再移动现引擎。
        # 旧引擎原子移入独立备份后先核对，只有该材料已保全才替换新树；备份不使用 TemporaryDirectory。
        # Windows Installer 先保全回滚材料并在成功后清除，这里仅借鉴顺序，不声称实现 MSI 的事务或断电协议。
        # 依据：https://learn.microsoft.com/en-us/windows/win32/msi/rollback-installation
        for name, content in files.items():
            destination = staged_engine / name
            destination.parent.mkdir(parents=True, exist_ok=True)
            destination.write_bytes(content)
            destination.chmod(stat.S_IMODE((source_root / name).stat().st_mode))
            if destination.read_bytes() != content:
                raise InstallError("Staged engine read-back differs: " + name)
        new_engine = _recovery_engine(staged_engine)
        records = []
        for index, (path, original) in enumerate(originals.items()):
            records.append({"path": str(path), "backup": str(index) if original is not None else None,
                            "mode": original[1] if original is not None else None,
                            "original_state": original_states[path], "parents": parents[path],
                            "new_backup": "new-" + str(index)})
            for name, value in ((str(index), original), ("new-" + str(index), new_files[path])):
                if value is not None:
                    destination = backup / name
                    with destination.open("xb") as output:
                        destination.chmod(0o600)
                        output.write(value[0])
                    if destination.read_bytes() != value[0]:
                        raise InstallError("Recovery material read-back differs: " + str(destination))
        manifest = backup / "files.json"
        with manifest.open("xb") as output:
            manifest.chmod(0o600)
            output.write((json.dumps({"files": records, "engine": original_engine}, ensure_ascii=False, indent=2) + "\n").encode())
        _recovery_event(backup, report, "prepare_recovery", backup, "succeeded", strict=True)
        if with_hook:
            check_hook_ownership(hooks_dir)
            if not hooks_dir.exists():
                missing, parent = [], hooks_dir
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
        _recovery_check_parents(engine_parents)
        if _recovery_engine(engine_dir) != original_engine:
            raise InstallError("Engine changed during installation: " + str(engine_dir))
        if original_engine["exists"]:
            _recovery_event(backup, report, "preserve_previous_engine", engine_dir, "started", strict=True)
            try:
                os.replace(engine_dir, previous_engine)
                if _recovery_engine(previous_engine) != original_engine:
                    raise InstallError("Previous engine backup read-back differs: " + str(previous_engine))
            except BaseException as move_error:
                _recovery_event(backup, report, "preserve_previous_engine", previous_engine, "failed",
                                error=_recovery_error(move_error))
                raise
            _recovery_event(backup, report, "preserve_previous_engine", previous_engine, "verified", strict=True)
        if _recovery_engine(engine_dir) != {"exists": False}:
            raise InstallError("Engine destination is occupied; replacement refused: " + str(engine_dir))
        _recovery_event(backup, report, "install_engine", engine_dir, "started", strict=True)
        try:
            os.replace(staged_engine, engine_dir)
        except BaseException as move_error:
            _recovery_event(backup, report, "install_engine", engine_dir, "failed", error=_recovery_error(move_error))
            raise
        _recovery_event(backup, report, "install_engine", engine_dir, "succeeded", strict=True)
        for path, value in new_files.items():
            parents[path] = {**parents[path], **{str(directory): identity for directory, identity in created_directories.items()
                                                if path.is_relative_to(directory)}}
            _recovery_check_parents(parents[path])
            if _recovery_file(path)[1] != original_states[path]:
                raise InstallError("File changed during installation: " + str(path))
            _recovery_event(backup, report, "install_file", path, "started", strict=True)
            touched.append(path)
            try:
                written_states[path] = replace_file(path, *value)
            except BaseException as error:
                written_states[path] = getattr(error, "install_written_state", None)
                _recovery_event(backup, report, "install_file", path, "failed", error=_recovery_error(error))
                raise
            _recovery_event(backup, report, "install_file", path, "succeeded", strict=True,
                            written_state=written_states[path])
        if _recovery_engine(engine_dir) != new_engine:
            raise InstallError("Installed engine read-back differs: " + str(engine_dir))
        _recovery_event(backup, report, "verify_installation", engine_dir, "verified", strict=True)
        for path, value in new_files.items():
            _recovery_check_parents(parents[path])
            observed_value, snapshot = _recovery_file(path)
            if observed_value != value or snapshot != written_states[path]:
                raise InstallError("Installation read-back differs: " + str(path))
            _recovery_event(backup, report, "verify_installation", path, "verified", strict=True,
                            observed_state=snapshot)
    except BaseException as error:
        report["original_error"] = _recovery_error(error)
        _recovery_event(backup, report, "installation_failed", engine_dir, "failed", error=report["original_error"])
        # 文件分别恢复，前项失败不会跳过其余文件或下面独立的引擎保护。
        # 相同路径和相同正文都不足以授权覆盖；还须匹配原身份或本次暂存的实际身份及父目录。
        # 微软自定义回滚只能尝试撤销，这里也保留每次异常与跳过理由，不把回滚调用等同于恢复保证。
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
                        restored_states[path] = replace_file(path, *originals[path])
                    except BaseException as restore_error:
                        restored_states[path] = getattr(restore_error, "install_written_state", None)
                        raise
                _recovery_event(backup, report, "restore_file", path, "succeeded",
                                restored_state=restored_states[path])
            except BaseException as restore_error:
                _recovery_event(backup, report, "restore_file", path, "failed", error=_recovery_error(restore_error))
        engine_safe, engine_verified = False, False
        try:
            _recovery_check_parents(engine_parents)
            observed = _recovery_engine(engine_dir)
            if observed == original_engine and not os.path.lexists(previous_engine):
                engine_verified = True
                _recovery_event(backup, report, "restore_engine", engine_dir, "not_needed",
                                reason="Original engine state is still present")
            elif observed == {"exists": False}:
                engine_safe = True
                _recovery_event(backup, report, "remove_new_engine", engine_dir, "not_needed",
                                reason="Engine destination is confirmed absent")
            elif new_engine is not None and observed == new_engine:
                _recovery_event(backup, report, "remove_new_engine", engine_dir, "started")
                shutil.rmtree(engine_dir)
                if _recovery_engine(engine_dir) != {"exists": False}:
                    raise InstallError("New engine remains after cleanup: " + str(engine_dir))
                engine_safe = True
                _recovery_event(backup, report, "remove_new_engine", engine_dir, "verified")
            else:
                _recovery_event(backup, report, "remove_new_engine", engine_dir, "skipped",
                                reason="Current engine identity or contents are not a confirmed installation write",
                                observed_state=observed)
        except BaseException as cleanup_error:
            _recovery_event(backup, report, "remove_new_engine", engine_dir, "failed", error=_recovery_error(cleanup_error))
        # 归位依赖于本次清理已成功或目标本就确认空缺；清理抛错、身份未知或仍占用时绝不盲目覆盖。
        if not engine_verified:
            try:
                if not engine_safe:
                    _recovery_event(backup, report, "restore_engine", engine_dir, "skipped",
                                    reason="New-engine cleanup did not establish a safe empty destination")
                elif not original_engine["exists"]:
                    _recovery_event(backup, report, "restore_engine", engine_dir, "not_needed",
                                    reason="No previous engine existed before installation")
                elif _recovery_engine(previous_engine) != original_engine:
                    _recovery_event(backup, report, "restore_engine", engine_dir, "skipped",
                                    reason="Previous-engine backup identity or contents are unverified")
                else:
                    _recovery_check_parents(engine_parents)
                    if _recovery_engine(engine_dir) != {"exists": False}:
                        raise InstallError("Engine destination became occupied; restoration refused: " + str(engine_dir))
                    _recovery_event(backup, report, "restore_engine", engine_dir, "started")
                    os.replace(previous_engine, engine_dir)
                    _recovery_event(backup, report, "restore_engine", engine_dir, "succeeded")
            except BaseException as restore_error:
                _recovery_event(backup, report, "restore_engine", engine_dir, "failed", error=_recovery_error(restore_error))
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
                    raise InstallError("Created hook directory identity changed; removal skipped: " + str(directory))
                directory.rmdir()
                if os.path.lexists(directory):
                    raise InstallError("Created hook directory remains after removal: " + str(directory))
                _recovery_event(backup, report, "remove_created_directory", directory, "verified")
            except BaseException as directory_error:
                directories_verified = False
                _recovery_event(backup, report, "remove_created_directory", directory, "failed", error=_recovery_error(directory_error))
        verified = directories_verified
        for path, original in originals.items():
            target = {"path": _recovery_text(path), "original_state": original_states[path],
                      "expected_restored_state": restored_states.get(path), "verified": False}
            try:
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
        target = {"path": _recovery_text(engine_dir), "original_state": original_engine, "verified": False}
        try:
            _recovery_check_parents(engine_parents)
            observed = _recovery_engine(engine_dir)
            target.update(observed_state=observed, verified=observed == original_engine)
            if not target["verified"]:
                target["reason"] = "Original engine content, mode, identity or absence was not verified"
        except BaseException as verify_error:
            target.update(error=_recovery_error(verify_error), reason="Engine state is unknown because read-back failed")
        report["targets"].append(target)
        verified = verified and target["verified"]
        _recovery_event(backup, report, "verify_restoration", engine_dir,
                        "verified" if target["verified"] else "unverified", result=target)
        report["rollback_verified"] = verified
        # SQLite 在恢复日志回放完成后才删除 hot journal，这里只借鉴核实后清理，不提供其断电事务协议。
        # 未核实材料不随函数退出清除，也不按年龄自动删除；诊断失败同样保留材料。
        # 依据：https://www.sqlite.org/atomiccommit.html 的 4.4 和 4.5 节。
        diagnostic, retained = _recovery_finish(clarity_dir, backup, report)
        failure = InstallError("Installation failed: " + type(error).__name__ + ": " + _recovery_text(error, 2000)
                               + ("; rollback verified." if verified else "; rollback incomplete or unverified.")
                               + " Recovery diagnostics: " + (_recovery_text(diagnostic, 2000) if diagnostic else "unavailable")
                               + (". Recovery backup state is unknown; location: " + _recovery_text(backup, 2000)
                                  if report.get("backup_state") == "unknown" else ". Original-file backups retained at: " + _recovery_text(backup, 2000)
                                  if retained else ". Recovery backup directory is absent.")
                               + (" Some recovery diagnostics could not be saved." if report["diagnostic_errors"] else ""))
        failure.original_error, failure.recovery_report, failure.diagnostic_path = error, report, diagnostic
        raise failure from error
    try:
        shutil.rmtree(backup)
    except BaseException as cleanup_error:
        report["installation_verified"] = True
        report["original_error"] = _recovery_error(cleanup_error)
        _recovery_event(backup, report, "cleanup_backup", backup, "failed", error=_recovery_error(cleanup_error))
        diagnostic, _ = _recovery_finish(clarity_dir, backup, report)
        failure = InstallError("Installation verified, but recovery backup cleanup failed. Backups: "
                               + _recovery_text(backup, 2000) + ". Recovery diagnostics: " + _recovery_text(diagnostic, 2000))
        failure.original_error, failure.recovery_report, failure.diagnostic_path = cleanup_error, report, diagnostic
        raise failure from cleanup_error
    if with_hook:
        print(tr('Local review pre-commit hook installed: ') + str(hooks_dir / "pre-commit"))
    print(tr('Shared engine and configuration: ') + str(clarity_dir))
    print("Review configuration prepared; no model review was run.")


def uninstall(args: argparse.Namespace) -> None:
    """uninstall() 只删除仍带本安装器标记的 pre-commit，保留引擎、规则、配置及全部运行记录。"""
    _repo, common_dir, hooks_dir = repository_paths(Path(args.repo))
    removed = []
    for name in HOOK_NAMES:
        hook = hooks_dir / name
        if is_owned_hook(hook):
            hook.unlink()
            removed.append(name)
    print(tr('Owned pre-commit hook removed: ') + str(hooks_dir / "pre-commit") + " (" + str(len(removed)) + tr(' hooks)'))
    print(tr('Rules, engine, configuration, and run records were retained: ') + str(common_dir / "clarity"))


def main(argv: list[str] | None = None) -> int:
    """main() 接受显式安装选择并返回非零失败，不把配置成功当作语义审核通过。"""
    parser = argparse.ArgumentParser(description=tr('Install or uninstall the repository-local Clarity code-review pre-commit hook.'))
    parser.add_argument("--repo", required=True, help=tr('Target Git repository directory.'))
    parser.add_argument("--basis", action="append", default=[], metavar="RELPATH", help=tr('Explicit basis file or directory in the target repository; may be repeated.'))
    parser.add_argument("--model", help='Explicit agent model; otherwise use the selected agent default.')
    parser.add_argument("--codex-bin", metavar="PATH", help=tr('Codex executable to use instead of the one bundled with codex-acp.'))
    parser.add_argument("--agent", choices=(*AGENTS, "custom"), help="AI that reviews this project; without it, the first review asks.")
    parser.add_argument("--agent-command", type=json.loads, help="Existing ACP server command as a JSON argument array.")
    parser.add_argument("--reviewers", type=int, default=2, help=tr('Independent first reviewers, 2..8; default is 2.'))
    parser.add_argument("--timeout", type=int, default=300, help=tr('Time limit in seconds for each model call; default is 300. It applies to rule and case checks and to custom agents; code reviews by the connected agents have no limit.'))
    parser.add_argument("--uninstall", action="store_true", help=tr('Uninstall only the pre-commit hook owned by this installer.'))
    args = parser.parse_args(argv)
    if not args.uninstall and (not 2 <= args.reviewers <= 8 or args.timeout <= 0):
        parser.error(tr('--reviewers must be 2..8 and --timeout must be greater than 0.'))
    try:
        uninstall(args) if args.uninstall else install(args)
    except (InstallError, ModelFailure, OSError, ValueError) as error:
        # install() 已关联初始异常、独立恢复结果、现场及备份位置，此处只输出安全英文摘要。
        # 详细相关原因在0600恢复诊断中，不重复打印整个异常栈；终端失败不能改变恢复结论或清除材料。
        # Windows 升级按安装/回退阶段保留日志并关联底层错误及时间前后文；这里借鉴证据关联，不能只凭首个或最后一个错误猜根因。
        # 依据：https://learn.microsoft.com/en-us/windows/deployment/upgrade/log-files
        # 此处只借鉴关联证据，不照搬 Windows 的错误码、目录、重启机制或保留期限。
        try:
            print('Clarity review activation did not complete: ' + _recovery_text(error, 8000), file=sys.stderr)
        except (OSError, ValueError, TypeError):
            pass
        return 2
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
