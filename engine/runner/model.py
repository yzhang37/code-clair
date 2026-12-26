"""Clarity 审核代码、检查规则或案例时，凡是要 AI 回答的地方，都靠这个文件启动用户选好的那家 AI，把材料和要求交给它，再拿回答案。

它还列出两样要记进结果的东西：AI 的设置，供事后查看是按什么审的；启动 AI 用到的程序文件，供规则检查发现途中有没有被改过。
选哪家由 agent_choice.py 决定，每家自己的启动办法写在 agents/ 里，和 AI 收发消息由 acp_model.py 负责。
"""

from __future__ import annotations

import os
from pathlib import Path
import shutil
import sys
import tempfile

from agents import AGENTS, FILES as AGENT_FILES, Launch
from model_common import ModelFailure, _INSTRUCTIONS


# 用户的环境变量不全部交给 AI，只带这些，另加 run() 里按名字挑出的密钥；少了会找不到程序、连不上网，或者被当成没登录。
_ENV_KEYS = (
    "PATH", "HOME", "USER", "LOGNAME", "LANG", "LC_ALL", "LC_CTYPE", "TMPDIR",
    "HTTPS_PROXY", "HTTP_PROXY", "ALL_PROXY", "NO_PROXY",
    "https_proxy", "http_proxy", "all_proxy", "no_proxy",
    "SSL_CERT_FILE", "SSL_CERT_DIR", "COPILOT_GITHUB_TOKEN", "PI_CODING_AGENT_DIR", "PI_PACKAGE_DIR",
)


# 记进结果的 AI 设置，见 model_config()。
MODEL_FIELDS = ("agent", "agent_command", "codex_bin", "model", "timeout")
# 启动 AI 要用到的全部程序文件。规则检查（rules_check.py）会记下它们的指纹，检查途中有一个变了，这次结果就作废；新加的文件漏写在这里，改了也发现不了。
ADAPTER_FILES = ("acp_model.py", "model.py", "model_common.py", "command_diagnostics.py", "diagnostic_evidence.py", "acp_runtime.py",
                 *AGENT_FILES,
                 "review_context.py", "context_server.py", "source_content.py")


def _agent_command(config):
    """_agent_command() 取出用户自己写的启动命令，没写就返回 None；写法不对（不是一串非空的文字）就报错，不拿去启动。"""
    argv = config.get("agent_command")
    if argv is not None and (not isinstance(argv, list) or not argv
                             or any(not isinstance(item, str) or not item or "\0" in item for item in argv)):
        raise ModelFailure("ACP agent command must be a nonempty JSON array of arguments.")
    return argv


def _adapter_command(agent, argv, path):
    """_adapter_command() 找到这家 AI 的适配器，也就是让 Clarity 能和它对话的那个程序，返回启动它的完整命令。

    用户自己写了启动命令的，只找他写的那个，找不到就报错，不换成别的。
    没写的，先用电脑上装好的适配器；没装就用 npx 运行固定版本；连 npx 也没有才报错。
    程序的位置写成绝对路径，因为 AI 会换到别的目录里启动，相对路径到那里就找不到了。
    """
    if argv is not None:
        executable = shutil.which(argv[0], path=path)
        if not executable:
            raise ModelFailure("ACP agent executable was not found: " + argv[0])
    else:
        adapter, package = AGENTS[agent].ADAPTER
        argv = [adapter]
        executable = shutil.which(adapter, path=path)
        if not executable:
            argv = ["npx", "--yes", package]
            executable = shutil.which("npx", path=path)
            if not executable:
                raise ModelFailure("The ACP adapter was not found: " + adapter + "; install it or provide npx.")
    return [str(Path(executable).absolute()), *argv[1:]]


def _search_path(path):
    """_search_path() 整理用户的 PATH，让程序只从用户自己的 PATH 里找，不去系统默认目录另找一份。

    没设 PATH 时返回空字符串，只写了名字的程序就都找不到。
    设了但内容是空的，意思是“当前目录”，要写成点；直接传空字符串会被当成没有地方可找。
    """
    if path is None:
        return ""
    return path or os.curdir


def _child_path(directories, root):
    """_child_path() 把用户 PATH 里的目录按原来的顺序拼成一条，交给 AI 进程，让它找到的程序和用户自己找到的一样。

    PATH 用冒号（Windows 用分号）隔开各个目录。用户在名字带冒号的目录里工作、PATH 又写了相对目录时，换成绝对路径就会多出冒号，被拆成两个目录。
    遇到这种目录，先在这次的临时目录 root 里建一个指向它的链接，用链接代替。
    链接自己的路径也带分隔符时，没有办法代替，直接报错。
    """
    entries = []
    for index, directory in enumerate(directories):
        if os.pathsep in str(directory):
            alias = root / f"path-{index}"
            if os.pathsep in str(alias):
                raise ModelFailure("Cannot preserve the caller's PATH in the selected temporary directory.")
            alias.symlink_to(directory, target_is_directory=True)
            directory = alias
        entries.append(str(directory))
    return os.pathsep.join(entries)


def agent_settings(config):
    """agent_settings() 在审核开始前确认启动 AI 要用的程序找得到，找不到就当场报错，不等审到一半才发现。

    只确认找得到；能不能登录，要用 npx 下载的能不能下载，启动时才知道。
    设置原样返回，找到的位置不写进去，真正启动时按当时的 PATH 再找一次。
    自定义的（custom）：用户必须写明启动命令。
    没选过，或者名字不认识，都直接报错，不替用户挑。
    传进来的设置要先经过 agent_choice.py 的 use_agent()，去掉 Clarity 以前自己记下的程序位置，否则会被当成用户写的。
    """
    selected = dict(config)
    agent = selected.get("agent")
    path = _search_path(os.environ.get("PATH"))
    if agent in AGENTS:
        AGENTS[agent].program(selected, path)
    elif agent != "custom":
        raise ModelFailure("Unknown review agent; use " + ", ".join(AGENTS) + ", or custom with an ACP command.")
    elif _agent_command(selected) is None:
        raise ModelFailure("A custom ACP agent requires agent_command as an argument array.")
    _adapter_command(agent, _agent_command(selected), path)
    return selected


def model_config(config):
    """model_config() 挑出要记进结果的 AI 设置，让人知道是哪家、按什么设置审的；维护检查也靠它确认几项子检查用的是同一份设置。

    记的是用户选的设置，不是实际情况：没写模型名时这里就是空的，看不出默认用的是哪个；实际用的由 AcpModel 连上以后另外记下，AI 没报就记成未知。
    """
    return {key: config.get(key) for key in MODEL_FIELDS}


class ModelClient:
    """ModelClient 记住这次用哪家 AI 和它的设置，每要 AI 回答一次，就调用一次 run()。"""

    def __init__(self, config):
        """__init__() 只留一份设置的副本，不启动 AI，也不找程序。"""
        self.config = dict(config)

    def run(self, prompt, schema, stage_dir, *, context=None, reply_feedback=None):
        """run() 让 AI 完成一次回答：交给它问题 prompt 和能看的材料，拿回一份符合 schema 的答案。

        依次做这几步：
        1. 备好环境：挑出要带的环境变量，按用户这次的 PATH 找程序，找到的位置不写回设置。
        2. 备好材料，AI 能看到什么由这里决定：
           - 代码审核：context 写明审核开始时保存下来的那份代码在哪、能看哪些文件，让 AI 自己按需要去查、去读；整个审核共用这一份，不必每个阶段都复制整个仓库。
           - 其他检查没有 context：不提供任何工具，要看的内容都写在 prompt 里；它自己去调用工具，这一次就算失败。
        3. 由 agents/ 里那家的 prepare() 补上它自己的启动设置，关掉它自带的工具和用户项目里给 AI 的指令，然后启动，等它回答。
        4. 调用方给了 reply_feedback 的，答案先交给它检查；不合格，就把写明错在哪里的文字发回同一个 AI，让它在原来的对话里重交，不重新审，也不找别的 AI 转述。
           代码审核最多重交三次，其他最多一次，每次的回答都留着。没给材料的检查，重交时也不会多给工具或资料。
        自定义的（custom）在第 1 步只找用户写的启动命令，没有第 3 步的 prepare()，也不能拿到 context；它自带的工具和指令，Clarity 关不掉。

        返回的只是这一次的最后回答，不代表结论已经保存、这个阶段已经做完，或者整个审核通过。
        调用方还要自己核对答案、合并历史记录、保存进度，并决定要不要继续下一轮；重交次数只管这一次调用，和整个任务能分几轮交无关。
        这里只管启动和传话，不改变审核规则、案例的预期答案和完成标准。
        """
        config = self.config
        agent = AGENTS.get(config.get("agent"))
        if context is not None and agent is None:
            raise ModelFailure("This agent has no read-only source access set up in Clarity (ready: "
                               + ", ".join(AGENTS) + "); the stage is incomplete.")
        if reply_feedback is not None and not callable(reply_feedback):
            raise ModelFailure("Reply feedback must be callable or null.")
        session_dir = None
        if context is not None and "session_dir" in context:
            context = dict(context)
            supplied = context.pop("session_dir")
            if not isinstance(supplied, str) or not Path(supplied).is_absolute():
                raise ModelFailure("Code-job session directory must be an absolute path")
            session_dir = Path(supplied)
            snapshot_root = Path(context["snapshot_root"]).resolve()
            if session_dir.is_symlink() or session_dir.resolve().is_relative_to(snapshot_root):
                raise ModelFailure("Code-job session state must be outside the frozen source view")
            if not agent.KEEPS_SESSION:
                # 这家接不上原来的对话，所以不留对话目录；任务保存的进度照样会交给它。
                session_dir = None
        from acp_model import AcpModel

        environment = {key: value for key, value in os.environ.items()
                       if key in _ENV_KEYS or key.endswith(("_API_KEY", "_AUTH_TOKEN", "_OAUTH_TOKEN"))
                       or key.startswith(("AWS_", "AZURE_", "GOOGLE_", "CLOUDFLARE_"))}
        scratch = None
        path = _search_path(environment.get("PATH"))
        if agent is not None:
            environment.update(agent.program(config, path))
        config = {**config, "agent_command": _adapter_command(config.get("agent"), _agent_command(config), path)}
        # AI 会换到别的目录里启动，所以先把相对目录变成绝对的，否则到那里就指错地方了。
        directories = [Path(entry).absolute() for entry in path.split(os.pathsep)]
        # _child_path() 可能要在临时目录里建链接；临时目录自己的名字也带冒号时，链接一样会被拆开，所以改用 /tmp。Windows 没有 /tmp，不这样做。
        if (os.name == "posix" and os.pathsep in tempfile.gettempdir()
                and any(os.pathsep in str(directory) for directory in directories)):
            scratch = "/tmp"
        with tempfile.TemporaryDirectory(prefix="clarity-agent-", dir=scratch) as temporary:
            root = Path(temporary)
            environment["PATH"] = _child_path(directories, root)
            view = None
            launch = Launch(environment, _INSTRUCTIONS, root, Path(stage_dir).resolve(), session_dir=session_dir)
            if context is not None:
                from model_common import code_job_instructions
                from review_context import ContextStore, prepare_snapshot_context

                view = prepare_snapshot_context(context)
                ContextStore(view, Path(stage_dir).resolve() / "context-access.jsonl")
                launch.instructions = code_job_instructions(agent.TOOL_NAMES)
                environment["CLARITY_CONTEXT_ROOT"] = str(view)
                launch.view = view
                # AI 默认靠这个只读服务查代码、读代码；有别的办法的，在自己的 prepare() 里去掉它。
                launch.servers = [{"name": "clarity", "command": sys.executable,
                                   "args": [str(Path(__file__).with_name("context_server.py")),
                                            "--root", str(view), "--log",
                                            str(launch.stage_dir / "context-access.jsonl")],
                                   "env": []}]
            if agent is not None:
                agent.prepare(launch)
            # 代码审核在后台跑，--wait 只管前台等多久，所以这里不限时；其他检查到时间就停。
            timeout = None if context is not None else config.get("timeout", 300)
            # 限制重交次数，免得同一个坏答案来回没完；3 次和 1 次是项目自己定的，没有证据说这样最合适。
            # 次数用完后的最后一份答案不再交给 reply_feedback，只核对格式，合不合格由调用方判断；不能因为次数用完，就当成代码已经审完或者不合格。
            return AcpModel(config["agent_command"], config.get("model"), timeout,
                            environment=launch.environment, cwd=view, mcp_servers=launch.servers,
                            allow_tools=view is not None, instructions=launch.instructions,
                            reply_feedback=reply_feedback,
                            max_feedback_turns=3 if context is not None else 1,
                            startup_metadata_path=launch.startup_metadata_path,
                            session_dir=launch.session_dir, session_meta=launch.session_meta,
                            max_request_chars=launch.max_request_chars).run(
                                prompt, schema, stage_dir)


def create_model(config):
    """create_model() 先确认启动 AI 要用的程序找得到，再返回可以提问的 ModelClient；代码审核、规则和案例的检查都从这里开始。"""
    return ModelClient(agent_settings(config))
