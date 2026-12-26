"""用户选择 Claude 审核时，Clarity 靠这个文件把 Claude 接入共同的审核流程，让它按本次审核的要求取材、交回答案。"""

from __future__ import annotations

import os

from model_common import TOOLS


NAME = "claude"
# 换版本前要真审一次：确认只剩 Clarity 的工具、读不到用户的 CLAUDE.md，并看清默认用的是哪个模型。
ADAPTER = ("claude-agent-acp", "@agentclientprotocol/claude-agent-acp@0.119.2")
_ALLOWED = ["mcp__clarity__" + tool for tool in TOOLS]
TOOL_NAMES = ", ".join(_ALLOWED)
KEEPS_SESSION = False

# Claude 默认会带上改文件、跑命令等自带工具，并读取用户的 CLAUDE.md、设置和个人 MCP；审核员只该看到冻结材料，所以全部关掉。
# persistSession 关闭后，审核对话不会混进用户自己的 Claude 历史。
_OPTIONS = {"tools": [], "settingSources": [], "strictMcpConfig": True, "persistSession": False}

# Claude 的登录位置与公司网关地址；缺少它们时，已登录的用户仍会被当成未登录或连错服务。
_ENV_KEYS = ("CLAUDE_CONFIG_DIR", "ANTHROPIC_BASE_URL")

# Claude 常给最后的 JSON 套代码框或加开场白；Clarity 只收纯 JSON，每次退回都要多等一轮。
_REPLY_INSTRUCTIONS = """When tools are provided, invoke them only as real tool calls. A tool call written
as text runs nothing, and a tool result written by you is invented evidence.
Your final reply is the JSON object alone: start with { and end with }, without a
code fence, an introduction, or a closing remark.
"""


def program(config, path):
    """program() 返回空的程序覆盖设置，让适配器使用自带的 Claude；各人装的版本不同，适配器和自带的那个才是一起试过的。"""
    return {}


def prepare(launch):
    """prepare() 为 Claude 准备本次审核的环境和会话设置，交给共同的 ACP 客户端启动。

    它保留登录位置和网关设置，补充工具调用及回答格式要求，并限制 Claude 的工具和用户设置，让审核使用本次提供的资料。
    有只读取材服务时才事先放行 Clarity 的工具；没有服务时不放行这些工具。
    """
    launch.environment.update({key: os.environ[key] for key in _ENV_KEYS if key in os.environ})
    launch.instructions += _REPLY_INSTRUCTIONS
    # 只读工具须事先放行：Clarity 会拒绝一切临时授权请求，并把请求本身记为越界。
    allowed = _ALLOWED if launch.servers else []
    launch.session_meta = {"systemPrompt": launch.instructions,
                           "claudeCode": {"options": {**_OPTIONS, "allowedTools": allowed}}}
