"""用户选择 Codex 审核代码或检查规则和案例时，Clarity 靠这个文件准备 Codex 所需的审核环境，让它使用本次审核的材料和要求，并为续审保留会话条件。"""

from __future__ import annotations

import json
import os
from pathlib import Path
import shutil

from model_common import ModelFailure, TOOLS


NAME = "codex"
ADAPTER = ("codex-acp", "@agentclientprotocol/codex-acp@2.12.0")
TOOL_NAMES = "Clarity MCP " + ", ".join(TOOLS)
KEEPS_SESSION = True

# 代码阶段通过只读 MCP 取得冻结事实；关闭原生命令和环境指令，避免混入实时工作树或其他规则。
# 封闭材料阶段仍沿用无工具输入；只读上下文不会授权执行项目程序、修改文件或增加判断标准。
_CONFIG = (
    'approval_policy="never"',
    "project_doc_max_bytes=0",
    "project_doc_fallback_filenames=[]",
    "skills.include_instructions=false",
    "skills.bundled.enabled=false",
    'web_search="disabled"',
    "features.shell_tool=false",
    "features.unified_exec=false",
    "features.multi_agent=false",
    "features.multi_agent_v2=false",
    "features.apps=false",
    "features.plugins=false",
    "features.remote_plugin=false",
    "features.hooks=false",
    "features.memories=false",
    "features.goals=false",
    "features.computer_use=false",
    "features.browser_use=false",
    "features.browser_use_external=false",
    "features.browser_use_full_cdp_access=false",
    "features.in_app_browser=false",
    "features.image_generation=false",
    "features.workspace_dependencies=false",
    "features.skill_mcp_dependency_install=false",
    "features.tool_suggest=false",
    "features.shell_snapshot=false",
    'history.persistence="none"',
)


def program(config, path):
    """program() 确定要告诉适配器使用哪个 Codex 程序，保留用户对已有 codex_bin 的选择。

    未指定时返回空设置，由适配器使用自带程序；指定时按本次 PATH 查找并返回 CODEX_PATH，找不到就报错，不换用自带程序。
    """
    chosen = config.get("codex_bin")
    if not chosen:
        return {}
    binary = shutil.which(chosen, path=path)
    if not binary:
        raise ModelFailure("The Codex program set as codex_bin was not found: " + chosen
                           + ". Remove codex_bin from the project settings to use the one bundled with codex-acp.")
    return {"CODEX_PATH": str(Path(binary).absolute())}


def prepare(launch):
    """prepare() 为本次 Codex 审核准备独立环境，供调用方启动适配器时使用。

    它准备独立设置目录，在用户登录文件存在时连入该文件，再交付本次审核指令、只读配置及请求长度限制，避免沿用用户自己的设置和历史。
    代码审核可为每个审核员和阶段保留会话目录以供续审；没有持久目录时使用临时环境，不在材料检查之间共享会话。
    本函数只准备启动设置，实际调用和审核结果处理由调用方负责。
    """
    # 每个 reviewer/stage 自有 CODEX_HOME，保留原生会话而不继承宿主配置或其他审核员记忆。
    # 无持久目录的旧材料仍用临时环境，不能把恢复能力扩成跨材料共享上下文。
    if launch.session_dir is not None:
        launch.session_dir.mkdir(parents=True, exist_ok=True, mode=0o700)
    home = (launch.session_dir or launch.root) / "codex-home"
    if home.is_symlink():
        raise ModelFailure("Code-job Codex home must be an ordinary private directory")
    home.mkdir(mode=0o700, exist_ok=launch.session_dir is not None)
    source = Path(os.environ.get("CODEX_HOME", str(Path.home() / ".codex"))) / "auth.json"
    if source.is_file() and not os.path.lexists(home / "auth.json"):
        (home / "auth.json").symlink_to(source.resolve())
    launch.environment["CODEX_HOME"] = str(home)
    instruction_file = launch.root / "instructions.txt"
    instruction_file.write_text(launch.instructions)
    overrides = {"sandbox_mode": "read-only", "model_instructions_file": str(instruction_file)}
    for setting in _CONFIG:
        name, value = setting.split("=", 1)
        target = overrides
        parts = name.split(".")
        for part in parts[:-1]:
            target = target.setdefault(part, {})
        target[parts[-1]] = json.loads(value)
    launch.environment["CODEX_CONFIG"] = json.dumps(overrides)
    launch.environment["INITIAL_AGENT_MODE"] = "read-only"
    # 已核对的 Codex 入口按一次请求的字符总量限制；不把该数值套到其他 Agent 或 token 窗口。
    launch.max_request_chars = 1_048_576
