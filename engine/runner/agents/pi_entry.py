#!/usr/bin/env python3
"""用 Pi 审核时，pi-acp 启动的不是 Pi，而是这个文件：它先关掉 Pi 自带的工具，也不让 Pi 加载用户和项目里的扩展、技能和写给 AI 的指令，再启动 Pi，免得它改动用户的文件，或者被那些指令带偏。

要多这一层，是因为 pi-acp 只能指定启动哪个文件，不能加启动参数。和 Pi 来回传话仍由 pi-acp 负责，登录仍按用户自己的 Pi 设置；没有另外指定模型时，用哪个模型也按它的设置。
"""

import os
from pathlib import Path
import sys

# pi-acp 直接运行本文件，Python 只会在 agents/ 里找；共用的文件在上一层。
sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from model_common import _INSTRUCTIONS


def main():
    """main() 补上审核要的启动参数，然后把自己换成 Pi。

    审核代码时（设了 CLARITY_CONTEXT_ROOT）：只开 Clarity 的列文件、读文件、搜索、对照改动前后四个工具，由 pi_context_guard.mjs 提供；扩展也只加载写明的这一个，不去找别的。
    其他检查要看的材料都已经写在要求里，所以一个工具都不开。
    两种情况都不加载用户和项目里的扩展、技能、提示模板和指令文件。追加的系统提示故意给一个空的，否则 Pi 会自己去读 APPEND_SYSTEM.md。
    启动的是 ModelClient 这次从用户的 PATH 里找到的 Pi（CLARITY_PI_BINARY）；直接运行本文件、没有这个变量时，才从 PATH 里找 pi。
    """
    binary = os.environ.get("CLARITY_PI_BINARY", "pi")
    instructions = _INSTRUCTIONS
    tools = ["--no-tools"]
    if os.environ.get("CLARITY_CONTEXT_ROOT"):
        from agents.pi import SOURCE_TOOLS, TOOL_NAMES
        from model_common import code_job_instructions

        instructions = code_job_instructions(TOOL_NAMES)
        tools = ["--tools", TOOL_NAMES.replace(", ", ","), "--extension", str(SOURCE_TOOLS)]
    args = [binary, *sys.argv[1:], *tools, "--no-extensions", "--no-skills",
            "--no-prompt-templates", "--no-context-files", "--no-approve", "--no-session",
            "--system-prompt", instructions, "--append-system-prompt", "", "--offline"]
    # 直接启动上面定好的那个 Pi：npx 会改掉 PATH，这时再找一次，可能找到另一个 Pi。
    os.execvpe(binary, args, os.environ)


if __name__ == "__main__":
    main()
