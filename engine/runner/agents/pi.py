"""pi.py 写明怎么启动 Pi：pi-acp 没有自带 Pi，用的是电脑上装的那个。"""

from __future__ import annotations

from pathlib import Path
import shutil
import sys

from model_common import ModelFailure, TOOLS


NAME = "pi"
ADAPTER = ("pi-acp", "pi-acp@0.0.35")
TOOL_NAMES = ", ".join("clarity_" + tool for tool in TOOLS)
KEEPS_SESSION = False
# pi-acp 只能启动一个文件，加不了参数，所以由 ENTRY 补上审核要的选项；SOURCE_TOOLS 给 Pi 只读取材工具。
ENTRY = Path(__file__).with_name("pi_entry.py")
SOURCE_TOOLS = Path(__file__).with_name("pi_context_guard.mjs")
HELPERS = (ENTRY.name, SOURCE_TOOLS.name)


def program(config, path):
    """program() 每次启动都从当时的 PATH 找 Pi；没装就在启动前说清楚。"""
    binary = shutil.which(NAME, path=path)
    if not binary:
        raise ModelFailure("Pi executable was not found in the current PATH.")
    # 使用绝对路径跨过后续工作目录与 npx 环境变化，并保留用户 PATH 中链接入口的名字。
    return {"CLARITY_PI_BINARY": str(Path(binary).absolute())}


def prepare(launch):
    """prepare() 让 pi-acp 经由 ENTRY 启动 Pi，由那里关掉自带工具和用户设置。"""
    launch.environment["PI_ACP_PI_COMMAND"] = str(ENTRY)
    if launch.view is not None:
        launch.environment["CLARITY_CONTEXT_PYTHON"] = sys.executable
        launch.environment["CLARITY_CONTEXT_LOG"] = str(launch.stage_dir / "context-access.jsonl")
    # Pi 用自己的扩展取材，不连 MCP 服务。
    launch.servers = None
    # Pi 适配器声明的启动通知独立分类，避免闭合材料回合把它串入答案；其他文字仍须严格核验。
    launch.startup_metadata_path = ("piAcp", "startupInfo")
