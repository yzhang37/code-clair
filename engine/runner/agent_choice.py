"""agent_choice.py 决定这次用哪家 AI 来审，全程序只有这里做这件事。

按顺序取，前面的有就不看后面的：
1. 命令里的 --agent，只管这一次。
2. 环境变量 CLAIR_AGENT，每次都看。
3. 项目里设置的。
4. 都没有就问用户，回答记成项目的设置。
Clarity 不替用户选：不因为电脑上装了哪家就用哪家，也不推荐。
"""

from __future__ import annotations

import json
import os
from pathlib import Path
import sys

from agents import AGENTS
from i18n import tr
from model import agent_settings
from model_common import ModelFailure


# 这几项只对原来那家有意义，换一家时要去掉。
_AGENT_FIELDS = ("agent", "agent_command", "codex_bin", "model")


class AgentNotChosen(ModelFailure):
    """AgentNotChosen 表示还不知道该用哪家，必须由人来选；审核没有开始。"""


class SettingsUnreadable(ModelFailure):
    """SettingsUnreadable 表示项目的设置文件坏了；不能当成没选过，再写一份盖掉它。"""


def chosen_agent(flag, config):
    """chosen_agent() 返回已经选好的那家；没人选过就返回空，由调用方去问。"""
    for name, source in ((flag, "--agent"), (os.environ.get("CLAIR_AGENT"), "CLAIR_AGENT"),
                         (saved_agent(config), tr("project settings"))):
        name = (name or "").strip().lower()
        if not name:
            continue
        if name not in AGENTS and name != "custom":
            raise AgentNotChosen(tr("Clarity is not connected to {name} yet (named in {source}). Connected now: {agents}.",
                                    name=name, source=source, agents=", ".join(AGENTS)))
        return name
    return None


def saved_agent(config):
    """saved_agent() 读出项目里设置的那家；最早的版本不写名字，只留下启动命令或 Codex 的位置。"""
    name = str(config.get("agent") or "").strip().lower()
    return name or ("custom" if config.get("agent_command") else "codex" if config.get("codex_bin") else None)


def ask_agent():
    """ask_agent() 让用户自己选，直到选中列表里的一家；没有终端时不等，直接说明怎么选。"""
    names = list(AGENTS)
    interactive = all(stream is not None and stream.isatty() for stream in (sys.stdin, sys.stderr))
    while interactive:
        print("\n" + tr("Which AI should do the review?"), file=sys.stderr)
        for number, name in enumerate(names, 1):
            print(f"  {number}. {name}", file=sys.stderr)
        print(tr("Enter a number or a name: "), end="", file=sys.stderr, flush=True)
        try:
            line = sys.stdin.readline()
        except KeyboardInterrupt:
            print(file=sys.stderr)
            break
        if not line:
            break
        answer = line.strip().lower()
        if answer in names:
            return answer
        if answer.isdecimal() and 1 <= int(answer) <= len(names):
            return names[int(answer) - 1]
    # 看到这段话的常常是正在写代码的 AI，所以写明要由人来选。
    raise AgentNotChosen(tr("No AI has been chosen for the review yet, and a person has to choose it. "
                            "Run make review-agent in a terminal, or name one for this run only: "
                            "make review REVIEW_ARGS='--agent NAME' or CLAIR_AGENT=NAME make review. "
                            "Connected now: {agents}.", agents=", ".join(names)))


def without_found_programs(config):
    """without_found_programs() 去掉 Clarity 自己找到后记进设置的程序位置，只留用户写的；那些位置换个终端就可能没了，照着启动会失败，所以每次都重新找。

    Clarity 以前找到程序后，会把 agent_bin 和启动命令 agent_command 一起记下，所以有 agent_bin 就两样一起去掉。
    先让 Clarity 找过、后来才自己写启动命令的，这里分不出来，也会去掉；用户要把设置里的 agent_bin 删掉，自己写的才有效。
    自定义的（custom）例外：它的启动命令只能是用户自己写的，要留着。
    """
    if not config.get("agent_bin") or saved_agent(config) == "custom":
        return dict(config)
    return {key: value for key, value in config.items() if key not in ("agent_bin", "agent_command")}


def use_agent(config, name):
    """use_agent() 返回换成这一家以后的设置，不改传进来的那份。

    Clarity 自己找到的程序位置总是去掉。
    换了一家，原来那家的启动命令、程序位置和模型名都不能带过去；没换，或以前没选过，剩下的全部保留。
    """
    config = without_found_programs(config)
    kept = config if saved_agent(config) in (name, None) else {
        key: value for key, value in config.items() if key not in _AGENT_FIELDS}
    return {**kept, "agent": name}


def point_out_old_name():
    """point_out_old_name() 提醒还设着旧变量名的人；悄悄失效会让人以为设置坏了。"""
    if os.environ.get("CLARITY_AGENT") and not os.environ.get("CLAIR_AGENT"):
        print(tr("CLARITY_AGENT is now called CLAIR_AGENT; the old name is ignored."), file=sys.stderr)


def project_agent(flag, config_path):
    """project_agent() 是各个命令的统一入口：按四步得出这次用哪家，只有用户当场回答的才记下来。"""
    point_out_old_name()
    name = chosen_agent(flag, _load(config_path))
    if name is None:
        name = ask_agent()
        save_agent(name, config_path)
    return name


def save_agent(name, config_path):
    """save_agent() 把用户选的那家记成项目的设置；先确认它能启动，起不来的不记。"""
    path = Path(config_path)
    # 用户回答前可能过了很久，写之前重新读，不盖掉这期间别的改动。
    config = use_agent(_load(path), name)
    agent_settings(config)
    mode = path.stat().st_mode & 0o777 if path.exists() else 0o600
    temporary = path.with_name(path.name + ".agent.tmp")
    temporary.write_text(json.dumps(config, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    temporary.chmod(mode)
    temporary.replace(path)
    print(tr("This project now uses {name}. To change it, run make review-agent.", name=name), file=sys.stderr)
    override = os.environ.get("CLAIR_AGENT", "").strip()
    if override and override.lower() != name:
        print(tr("CLAIR_AGENT={name} is still set and comes before the project setting.", name=override), file=sys.stderr)


def _load(config_path):
    """_load() 读项目的设置；还没有就当空的，坏了就报错。"""
    path = Path(config_path)
    try:
        config = json.loads(path.read_text(encoding="utf-8")) if path.exists() else {}
    except ValueError as error:
        raise SettingsUnreadable(f"{path}: {error}") from error
    if not isinstance(config, dict):
        raise SettingsUnreadable(tr("Model configuration must be a JSON object"))
    return config
