"""agents/ 里每家 AI 一个文件，它专用的辅助文件也放在这里；程序里只有这里写着接好了哪几家。

现在有这几家只是现状，不是限制。接新的一家：照着现有的加一个文件，再把它登记到下面的 AGENTS。
每个文件要写明：
- NAME：选它时写的名字。
- ADAPTER：ACP 适配器的命令名，以及没装时用 npx 下载的固定版本。
- TOOL_NAMES：Clarity 的只读工具（model_common.py 的 TOOLS）在它那里叫什么；写成别家的名字，它会编出读取结果。
- KEEPS_SESSION：同一个审核员下次续审时，能不能接着上次的对话。
- program()：找它要用的程序，返回要告诉适配器的环境变量；用适配器自带的就返回空。
- prepare()：启动前关掉它自带的工具和用户自己的设置，只留 Clarity 的只读工具。
- HELPERS：它专用的辅助文件，没有就不写。
"""

from __future__ import annotations

from dataclasses import dataclass
from pathlib import Path

from . import claude, codex, pi


AGENTS = {agent.NAME: agent for agent in (claude, codex, pi)}
# 安装清单和指纹都用它，接新的一家时不用再去改别处。
FILES = ("agents/__init__.py", *("agents/" + file for name, agent in AGENTS.items()
                                 for file in (name + ".py", *getattr(agent, "HELPERS", ()))))


@dataclass
class Launch:
    """Launch 是启动一次 AI 要用的全部设置；prepare() 直接改它。"""

    environment: dict
    instructions: str
    root: Path                          # 本次启动的临时目录，结束后删除
    stage_dir: Path                     # 本阶段保存记录的目录
    view: Path | None = None            # 冻结的源码；只看材料、不读源码的阶段没有
    servers: list | None = None         # 提供只读工具的 MCP 服务
    session_dir: Path | None = None     # 能续接对话时，存放对话的目录
    session_meta: dict | None = None
    startup_metadata_path: tuple | None = None
    max_request_chars: int | None = None
