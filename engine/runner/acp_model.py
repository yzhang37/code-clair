"""人能不能看懂一段代码，Clarity 是让 AI 来判断的；要问 AI 时，就靠这个文件启动用户选好的那家，把要求发过去，再收回它的回答。选哪家由 agent_choice.py 决定，怎么启动由 model.py 备好。

各家都用同一套叫 ACP 的约定和它来回传话，支持 ACP 的都能接，不必为每家各写一套读输出的办法。
这里只收回答：AI 想让 Clarity 代它读写文件、执行命令，或者请求放行，一律拒绝，正在等回答的这次提问也算失败。回答对不对、审核通不通过，由调用方判断。
它发来的消息、报的错和最后的原话都存进这次审核的记录，事后能查它看了什么、答了什么。
"""

from __future__ import annotations

import asyncio
from collections.abc import Callable
import contextlib
import copy
import hashlib
import json
import logging
import math
import os
from pathlib import Path
import signal
import sys
import tempfile
import time

from model_common import ModelFailure, _INSTRUCTIONS, _load_json
from command_diagnostics import diagnostic_text
from diagnostic_evidence import evidence_text, payload_evidence


# 正常答完以后，先关掉它的输入，再最多等它两秒，让它自己退出；等不到才去结束它。以前只等一秒，有时还没退完就被结束了。
# 两秒是照 ACP 的 Python 库的默认值定的，没有测过是不是最合适；调大了，碰上不肯退出的程序，每次都要多等这么久。
# 它不是等 AI 回答的时限。断开连接、关输入、结束程序各有自己的等待时间，写在用到的地方。
_NORMAL_EXIT_TIMEOUT = 2.0


def _schema_error_path(error, value, schema):
    """_schema_error_path() 找出回答里哪个位置不合格式，好写进报错，让人知道去哪里看；说不准的就标明不知道，不猜。

    从整份回答开始，照着报错给的路径一层一层往里走，同时对照格式要求（schema）里的同一层。
    - 数组写第几个，字段写名字。对不上格式要求的名字，或者太长的名字，只写它是第几个、有多长，不把 AI 写的内容抄进报错。第几个都从 0 数起。
    - 要求写在引用（$ref）或 allOf、anyOf 这类组合里时，没法直接对上，名字就算写在要求里，也只写第几个，再往里的几层也一样。
    - 不合格的可能是字段的值，也可能是字段的名字本身（propertyNames），用 checked_subject 分开。名字不合格时，再从原来的回答里找出它是第几个，不写这个名字。
    - 格式要求直接写 false（这里什么都不许有）时，验证库给的路径可能少一截，只当线索，位置标为不知道；路径是空的，也不能说成整份回答都不合格。
    - 最多写 16 层，每个名字最多 160 个字，超出的写明省了几层。常见的层级看得清，又不会让特别深、特别长的内容把状态记录撑大。
    - 这两个数是估的，没有测算依据：调大了记录更长，调小了更常要回去翻原答和格式要求。它们只管报错写多长，不管回答收不收，也不管一次能发多长。
    - 改的时候，仍要留下能回去查的位置或第几个，省了多少也要写明；160 在 _final_schema_failure() 里列字段名时也写了一次，16 在下面写名字的位置时也写了一次，要一起改；数字界限怎么写（也在 _final_schema_failure()）和对应的测试，也要一起核对。
    - 开销：设格式要求的路径有 S 段，回答里往里走了 H 层（最多 16），为了写“第几个”，比对和查找名字一共花了 K，这个函数用的时间是 O(S+H+K)，临时空间是 O(S+H)；验证库自己花的、原来的回答占的、后面转成 JSON 花的都不算。
    - 16 只限制往回答里走几层；格式要求的路径仍从头到尾看一遍，一层里有多少名字也不限，所以要写“第几个”时，那一层的字段越多越慢。回答不会重新验证，也不会再去读代码文件。
    """
    parts = error.absolute_path
    schema_parts = tuple(error.absolute_schema_path)
    # 这几种写法后面跟着的是字段名，或者第几个分支，要跳过去；不然有个字段恰好就叫 propertyNames，会被当成“名字不合格”。
    keywords = iter(schema_parts)
    name_check = False
    for keyword in keywords:
        if keyword == "propertyNames":
            name_check = True
            break
        if keyword in {"properties", "patternProperties", "dependentSchemas", "$defs", "definitions",
                       "allOf", "anyOf", "oneOf", "prefixItems"}:
            next(keywords, None)
    offset, confirmed = 0, True
    path = []
    for depth, part in enumerate(parts):
        if depth == 16:
            break
        node = schema if isinstance(schema, dict) else {}
        # 有引用（$ref）时，真正的要求写在别处，旁边同名的字段不一定是它。验证库给的路径里不写经过了引用，看上去和直接写在这里一样，所以不能只比路径，要单独查；从这一层起，都不再当成对得上。
        confirmed = confirmed and "$ref" not in node and "$dynamicRef" not in node
        if isinstance(value, dict):
            properties = node.get("properties", {})
            confirmed = confirmed and schema_parts[offset:offset + 2] == ("properties", part) and part in properties
            if confirmed and len(part) <= 160:
                path.append(part)
            else:
                index = next(index for index, name in enumerate(value) if name == part)
                path.append({"property_index": index, "name_length": len(part)})
            schema = properties[part] if confirmed else {}
            offset += 2 if confirmed else 0
        else:
            path.append(part)
            prefix = node.get("prefixItems", [])
            if confirmed and part < len(prefix) and schema_parts[offset:offset + 2] == ("prefixItems", part):
                schema, offset = prefix[part], offset + 2
            elif confirmed and schema_parts[offset:offset + 1] == ("items",):
                schema, offset = node.get("items", {}), offset + 1
            else:
                confirmed, schema = False, {}
        value = value[part]
    omitted = max(0, len(parts) - len(path))
    location = {"path": path, "omitted_path_segments": omitted, "checked_subject": "value"}
    if name_check:
        # 类型和长度说的是名字，不是这一层的值，不标明就会看成“值不合格”，所以另外写出上一层的位置。第几个是在原来的回答里找，不重新验证。
        location.update(checked_subject="property_name", parent_path=path, parent_path_omitted_segments=omitted)
        index = next((index for index, name in enumerate(value) if name == error.instance), None) if (
            omitted == 0 and isinstance(value, dict) and isinstance(error.instance, str)) else None
        if index is not None:
            full_path = [*path, {"property_index": index, "name_length": len(error.instance)}]
            location.update(path=full_path[:16], omitted_path_segments=max(0, len(full_path) - 16),
                            path_source="located_in_original_object")
        else:
            # 上一层的位置已经不完整，或者找不到这个名字，就标为不知道，不再到处找，也不编一个位置。
            location.update(path=None, omitted_path_segments=None, path_status="unknown_key_location")
    elif error.schema is False:
        # 现在用的验证库，碰到格式要求是 false 时，可能漏掉出错的那一层；已经给出的只能当线索，不能说成完整的位置，也说不出省了几层。
        location.update(path=None, omitted_path_segments=None, path_status="unknown",
                        reported_path_preview=path, path_reason="validator may omit boolean false subschema coordinates")
    return location


def _final_schema_failure(error, value, schema):
    """_final_schema_failure() 把“最后的回答不合格式”写成一句英文：哪个位置、违反了哪条要求、实际是什么类型。这句话会存进任务状态给人看，所以不抄 AI 写的内容，也不抄验证库那一整串报错。

    各种要求写到什么程度：
    - 类型不对：写出要求的类型。
    - 长度、个数、大小不对：写出界限；长度和个数也写实际是多少，回答里的数字本身不写。
    - 缺字段：列出要求有哪些字段，最多 8 个。
    - 多了字段：只写一共有几个字段。
    - 只能从几个值里选：只写有几个可选。
    - 其他：让人去看这次的格式要求。
    位置会写明不合格的是值，还是字段的名字；验证库说不清位置时写成不知道，不当成整份回答都不合格。
    只说碰到的第一处错。缺的、多的是哪几个，验证库没有单独给出，就写明不知道，不为了报错再自己比一遍。
    最多列 8 个字段，是为了这句话不要太长，省了几个会写明；调大了状态记录更长，调小了更常要回去翻格式要求。它不影响回答收不收，改的时候仍要写明省了几个，也要保住第一处错的位置。
    8 个字段、每个名字 160 个字、位置 16 层，加上数字界限只写短的，合起来让这句话不会太长；没有给整句话另外定一个总长度，这也不是哪家 AI 的限制。
    这里只负责写这句话，收不收由 run() 决定；AI 的原话 run() 已经存进 output.json。
    """
    detail = _schema_error_path(error, value, schema)
    detail.update(constraint=error.validator or "false_schema", actual_type=type(error.instance).__name__)
    keyword = error.validator
    lengths = {"maxLength", "minLength", "maxItems", "minItems", "maxProperties", "minProperties"}
    numbers = {"minimum", "maximum", "exclusiveMinimum", "exclusiveMaximum", "multipleOf"}
    if keyword == "type":
        detail["expected"] = error.validator_value
    elif keyword in lengths | numbers:
        # 界限是格式要求里写的，可以显示；64 位以内的整数最多 20 位，不会把报错撑长，再大的、无穷大和 NaN 就不写了。
        limit = error.validator_value
        if (type(limit) is int and limit.bit_length() <= 64) or (type(limit) is float and math.isfinite(limit)):
            detail["expected"] = limit
        else:
            detail["expected_omitted"] = "numeric bound exceeds diagnostic display"
        if keyword in lengths:
            detail["actual_length"] = len(error.instance)
        else:
            # 格式要求里看不出这个数字是不是密码、证件号之类，所以不写它，只写类型和违反了哪条界限；数字短、不是无穷大，也不说明它可以公开。
            detail["actual_value_omitted"] = "candidate numeric values are not logged"
    elif keyword == "required":
        # 缺的是哪个，验证库只写在它那句报错文字里，那句话这里不用；所以照实列出要求有哪些字段，不代表它们都缺。
        fields = [name if len(name) <= 160 else {"required_index": index, "name_length": len(name)}
                  for index, name in enumerate(error.validator_value[:8])]
        detail.update(required_fields=fields, required_field_count=len(error.validator_value),
                      omitted_required_fields=len(error.validator_value) - len(fields),
                      missing_fields_status="not_provided_by_validator")
    elif keyword == "additionalProperties":
        # 收不收在前面已经判过；多出来的是哪几个，ValidationError 没有单独给出。不按 properties/patternProperties 重新比一遍，也不去它那句报错文字里找，那里面有 AI 的原话。
        # 对象一共有几个字段可以直接知道，但那不是多了几个；所以照样写出是哪一层、违反了哪条要求，多的是哪几个写成不知道。
        detail.update(expected=False, actual_property_count=len(error.instance),
                      unexpected_fields_status="not_provided_by_validator")
    elif keyword == "enum":
        detail["allowed_value_count"] = len(error.validator_value)
    else:
        # 其他要求不符合，仍按这次的 schema 拒收；pattern、const、几个分支组合起来的要求可能带着原文，不抄出来，看的人可以回去看这次的 schema。
        detail["constraint_details"] = "see supplied schema"
    # 都转成 ASCII 写法，免得换行之类的控制符在日志里造出一行假记录；不用 ValidationError.message 或 str(error) 的文字，里面可能有 AI 写的内容。
    return "ACP final output violates the response schema: " + json.dumps(detail, ensure_ascii=True)


class _ReviewClient:
    """_ReviewClient 接收 AI 在这次对话里发来的所有消息：挑出真正的回答，其余的只记下来；AI 想让 Clarity 代它读写文件或执行命令，一律拒绝。"""

    def __init__(self, events, *, allow_tools=False, startup_metadata_path=None):
        """__init__() 备好收消息要用的几个状态。

        parts 只放正在收的这条回答，启动提示、思考过程和用工具的记录都不放进去，免得混进审核结果。
        receiving 表示问题已经发出，正在等回答；replaying 表示正在恢复上次的对话，来的都是旧消息。
        violation 写明哪里违规。收每次回答时都会看，写了就算这次提问失败；最后一次回答收下以后才来的，只留在这里，不再影响结果。
        """
        self.events = events
        self.session_id = None
        self.receiving = False
        self.parts = []
        self.message_id = None
        self.after_tool = False
        self.allow_tools = allow_tools
        self.startup_metadata_path = startup_metadata_path
        self.first_messages = {}
        self.startup_text = None
        self.violation = None
        self.replaying = False

    def record(self, kind, **values):
        """record() 把发生的事一条一条写进 events.jsonl，写完马上送到文件里，中途出错也查得到；只记录，不判断审核结论。"""
        self.events.write(json.dumps({"type": kind, **values}, ensure_ascii=False, allow_nan=False) + "\n")
        self.events.flush()

    def start_session(self, session_id, metadata):
        """start_session() 记住这次对话的编号，之后别的对话发来的消息就算违规；同时认出 AI 启动时自动发的那条提示，免得把它当成回答。

        AI 答复“对话已经建好”时，附带的信息里也写着这条提示；写在哪个字段，由 startup_metadata_path 指定，没指定就不找。
        只有这个对话的第一条、没有消息编号、和那个字段一字不差的才算，最多认一次；不然后面有一条真回答恰好内容相同，就会被丢掉。
        这条提示可能比“对话已经建好”的答复先到。那时还没开始收回答，它本来就没被收进来，在这里补记一笔就行。
        """
        self.session_id = session_id
        if self.startup_metadata_path is None:
            return
        value = metadata
        for key in self.startup_metadata_path:
            value = value.get(key) if isinstance(value, dict) else None
        self.startup_text = value if isinstance(value, str) and value else None
        first = self.first_messages.get(session_id)
        if first is not None and self._matches_startup(first):
            self.record("adapter/startup", session_id=session_id,
                        metadata_path=self.startup_metadata_path, timing="before_session_response")

    def _matches_startup(self, value):
        """_matches_startup() 判断一条消息是不是启动提示：没有消息编号，文字和指定字段里的一字不差；不去空格、不改写法，也不从里面挑出 JSON 来比。"""
        content = value.get("content", {})
        return (self.startup_text is not None and value.get("messageId") is None
                and content.get("type") == "text" and content.get("text") == self.startup_text)

    def _startup_notification(self, session_id, value):
        """_startup_notification() 看一个对话的第一条 AI 消息是不是启动提示，是就返回真，不当回答收；每个对话只看第一条。

        第一条来得太早、还不知道对话编号时，先存着，等 start_session() 再认。
        """
        if self.startup_metadata_path is None or session_id in self.first_messages:
            return False
        self.first_messages[session_id] = value
        if self.session_id != session_id or not self._matches_startup(value):
            return False
        self.record("adapter/startup", session_id=session_id, metadata_path=self.startup_metadata_path,
                    timing="during_prompt" if self.receiving else "before_prompt")
        return True

    async def session_update(self, session_id, update, **kwargs):
        """session_update() 处理 AI 发来的每一条消息：按 ACP 的消息编号（messageId）收下最后一条回答，其余的过程消息只记下来，留着以后查这次是怎么问答的。

        没有 messageId 的 AI，用过工具以后说的话算新的一条，免得把用工具之前的进度说明混进最后的 JSON。
        messageId 相同的几段，仍接成同一条回答；编号变了就是新的一条，前面那条改记为 answer/progress。这里不去文字里猜哪一段像合格的 JSON。
        允许用工具（allow_tools），只表示 AI 可以用 Clarity 给它配好的工具去看代码；这里不能保证把它和用户的电脑隔开。
        下面几种情况写进 violation：不许用工具却用了，回答里有文字以外的内容，消息属于别的对话，收到不认识的消息。
        """
        value = update.model_dump(mode="json", by_alias=True, exclude_none=True)
        kind = value.get("sessionUpdate")
        category = ("tool" if kind in {"tool_call", "tool_call_update"} else
                    "plan" if kind in {"plan", "plan_update", "plan_removed"} else
                    "compaction" if kind in {"compaction_update", "compaction_summary_chunk"} else
                    "notice" if kind == "notice" else
                    "message" if kind == "agent_message_chunk" else
                    "thought" if kind == "agent_thought_chunk" else "state")
        self.record("session/update", session_id=session_id, category=category, update=value,
                    **({"replayed": True} if self.replaying else {}))
        if self.session_id is not None and session_id != self.session_id:
            self.violation = "ACP update belongs to another session"
            return
        if self.replaying:
            # 恢复对话时，AI 会把旧消息重发一遍；只记下来，不能当成这次的回答、这次读过代码的证据或启动提示。
            return
        if kind == "agent_message_chunk" and self._startup_notification(session_id, value):
            return
        if kind in {"tool_call", "tool_call_update"}:
            if not self.allow_tools:
                self.violation = "ACP agent attempted a tool call"
            if self.receiving:
                self.after_tool = True
        elif kind == "agent_message_chunk" and self.receiving:
            content = value.get("content", {})
            if content.get("type") != "text":
                self.violation = "ACP review answer contains unsupported content"
            else:
                message_id = value.get("messageId")
                if self.parts and (message_id != self.message_id or (self.after_tool and message_id is None)):
                    self.record("answer/progress", message_id=self.message_id, text="".join(self.parts))
                    self.parts = []
                self.message_id = message_id
                self.after_tool = False
                self.parts.append(content["text"])
        elif kind not in {
            "agent_message_chunk", "agent_thought_chunk", "user_message_chunk",
            "available_commands_update", "current_mode_update", "config_option_update",
            "session_info_update", "usage_update", "plan", "plan_update", "plan_removed",
            "compaction_update", "compaction_summary_chunk", "notice",
        }:
            self.violation = "ACP agent emitted an unsupported review update"

    async def request_permission(self, session_id, tool_call, options, **kwargs):
        """request_permission() 在 AI 请求放行某个动作时一律拒绝，并写进 violation：审核时不该有这种请求，所以正在等回答的这次提问算失败。"""
        from acp.schema import DeniedOutcome, RequestPermissionResponse

        self.violation = "ACP agent requested tool permission"
        self.record("permission/denied", session_id=session_id)
        return RequestPermissionResponse(outcome=DeniedOutcome(outcome="cancelled"))

    async def _deny(self, **kwargs):
        """_deny() 拒绝 AI 让 Clarity 代它读写文件或执行命令，并写进 violation；下面列出的几种请求都走这里，也不会转给别的程序去做。"""
        from acp import RequestError

        self.violation = "ACP agent requested filesystem or terminal access"
        self.record("host-access/denied")
        raise RequestError.method_not_found("Host access is unavailable during static review")

    read_text_file = _deny
    write_text_file = _deny
    create_terminal = _deny
    terminal_output = _deny
    release_terminal = _deny
    wait_for_terminal_exit = _deny
    kill_terminal = _deny


def _group_state(pgid):
    """_group_state() 只看启动 AI 时的那一组程序（进程组）这时还在不在，返回能确认到的情况；不去找它们又启动了哪些程序，也不因为直接启动的那个退出了，就说整组都没有了。

    absent 是没有了，present 是还在，permission_denied 是没有权限看，unknown 是看不出来。
    """
    try:
        os.killpg(pgid, 0)
    except ProcessLookupError:
        return {"state": "absent"}
    except PermissionError as error:
        return {"state": "permission_denied", "error_type": type(error).__name__, "errno": error.errno}
    except OSError as error:
        return {"state": "unknown", "error_type": type(error).__name__, "errno": error.errno}
    return {"state": "present"}


async def _close_input(process):
    """_close_input() 关掉通往 AI 程序的输入，让它知道不会再有新内容，返回关得怎么样。关好了只说明我们这边关了，不能说它已经看到，或者已经退出。"""
    if process.stdin is None:
        return {"status": "unavailable"}
    try:
        process.stdin.close()
        # 整次提问结束了才会关。只等 0.25 秒，因为等的是我们这边关好，不是等 AI 程序看到或退出。
        # 到时间后会取消这一步，还要等这一步真正停下来，所以不保证一定在 0.25 秒内回来。
        await asyncio.wait_for(process.stdin.wait_closed(), timeout=0.25)
    except (BrokenPipeError, ConnectionResetError):
        return {"status": "peer_closed"}
    except asyncio.TimeoutError:
        return {"status": "timed_out"}
    except Exception as error:
        return {"status": "error", "error_type": type(error).__name__, "errno": getattr(error, "errno", None)}
    return {"status": "closed"}


async def _stop_process(process):
    """_stop_process() 用 TERM、KILL 结束这次启动的那一组程序（进程组），等的时间有限，免得审完了还有程序留在用户电脑上；整组还在不在、直接启动的那个等到没有，分开返回。

    直接启动的适配器退出了，同组的别的程序可能还在，所以每一步要不要发信号都看整组，不拿它的退出码（returncode）当成整组的情况。
    发了 TERM（请它们自己退出），给整组一点时间退出（一秒左右）；还看得到，再发 KILL（直接结束），也再等一秒左右。到时间仍在就写 present，看不出来就写 unknown，不说它们启动的程序都结束了。
    只管启动时的那一组：脱离出去的程序不追，不重启服务，也不删存下来的对话；Clarity 自己被强行结束或崩溃了，也不保证还能收尾。
    """
    probe = _group_state(process.pid)
    result = {"pgid": process.pid, "group_state": probe["state"], "probe": probe, "signals": []}
    for sig in (signal.SIGTERM, signal.SIGKILL):
        if result["group_state"] != "present":
            break
        attempt = {"signal": sig.name}
        try:
            os.killpg(process.pid, sig)
            attempt["outcome"] = "sent"
        except ProcessLookupError:
            attempt["outcome"], result["group_state"] = "absent", "absent"
        except PermissionError as error:
            # EPERM 只表示这次没有权限发信号；不能因为直接启动的那个退出了，就写成整组都没有了。
            attempt.update(outcome="permission_denied", errno=error.errno)
            result["group_state"] = "permission_denied"
        except OSError as error:
            attempt.update(outcome="error", errno=error.errno)
            result["group_state"] = "unknown"
        result["signals"].append(attempt)
        if attempt["outcome"] != "sent":
            break
        # 一秒是因为有人在等结果，收尾不能拖太久，不保证每家 AI 在这段时间里都退得完；每 50 毫秒看一次，只看这一组，不去列出一个个程序编号（PID）。
        # 适配器收到 TERM 后先退出了，同组的其他程序也照样有这一秒，不马上发 KILL。
        deadline = asyncio.get_running_loop().time() + 1
        while result["group_state"] == "present":
            remaining = deadline - asyncio.get_running_loop().time()
            if remaining <= 0:
                break
            await asyncio.sleep(min(0.05, remaining))
            # 存下最后一次看到的情况，原因只记类型和 errno 这类安全的内容；unknown 也要带着 errno，发信号的结果另外留在 signals 里。
            probe = _group_state(process.pid)
            result["probe"], result["group_state"] = probe, probe["state"]
    try:
        # wait 只管直接启动的那个；它的管道可能还被同组的别的程序占着，所以这里也不能一直等下去。
        await asyncio.wait_for(process.wait(), timeout=0.25)
        result["direct_wait"] = "exited"
    except asyncio.TimeoutError:
        result["direct_wait"] = "timed_out"
    except Exception as error:
        result.update(direct_wait="error", error_type=type(error).__name__, errno=getattr(error, "errno", None))
    result["returncode"] = process.returncode
    return result


async def _cleanup_process(process, connection, normal_exit):
    """_cleanup_process() 在一次提问结束后收尾：断开连接、关掉输入、等程序自己退出，再试着结束还没退出的那一组；返回每一步的结果，以及收尾途中有没有哪一步被取消。

    每一步都可能失败，也可能被取消，所以分开处理：前一步没成，后面的照样做，不会漏掉最后的结束程序。
    断开连接、关输入每次都做。正常答完的（normal_exit），再给它时间自己退出；出错或被取消的不等，接着就结束整组。断开连接、关输入没成，不影响给不给这段时间。
    这里说的取消，是某一步自己被取消；外面要取消整次提问时，由 _invoke() 记住，等这里做完再往上报。
    每一步都限了时间；用 wait_for 等的，到时间后会取消那一步，还要等它真正停下来，遇到不理会取消的代码仍可能更久，甚至等不完。哪些情况管不到，见 _stop_process()。
    收尾顺利不代表审核通过。
    """
    cancellation = None
    connection_result = {"status": "not_created"}
    if connection is not None:
        try:
            # 所有来回都结束了（答完、出错或被取消都算），才断开 SDK；它不会替我们关 stdin，下一步仍要自己关。
            # 这一秒只限制断开 SDK 的时间，和等 AI 回答的 timeout 分开；免得已经拿到了最后的回答或真正的错误，又因为断开得慢被改成“超时”。
            await asyncio.wait_for(connection.close(), timeout=1)
        except asyncio.CancelledError as error:
            cancellation = error
            connection_result = {"status": "cancelled"}
        except asyncio.TimeoutError:
            connection_result = {"status": "timed_out"}
        except Exception as error:
            connection_result = {"status": "error", "error_type": type(error).__name__,
                                 "errno": getattr(error, "errno", None)}
        else:
            connection_result = {"status": "closed"}

    try:
        # 就算 SDK 没建成、断开时出错或自己被取消，也要关掉这次的 stdin，让适配器有机会看到 EOF、自己退出。
        # 只关这一次的输入，不删存下来的任务、对话文件或历史；下次接着审，还用原来的记录。
        input_result = await _close_input(process)
    except asyncio.CancelledError as error:
        cancellation = cancellation if cancellation is not None else error
        input_result = {"status": "cancelled"}
    except Exception as error:
        input_result = {"status": "error", "error_type": type(error).__name__, "errno": getattr(error, "errno", None)}

    normal_wait, normal_wait_error = "not_run", None
    if normal_exit:
        try:
            # 问答正常结束以后才给这段时间；等不到，或者等的时候被取消，仍接着去结束整组。没等到它退出，不能当成代码违反了规则。
            await asyncio.wait_for(process.wait(), timeout=_NORMAL_EXIT_TIMEOUT)
            normal_wait = "exited"
        except asyncio.CancelledError as error:
            cancellation = cancellation if cancellation is not None else error
            normal_wait = "cancelled"
        except asyncio.TimeoutError:
            normal_wait = "timed_out"
        except Exception as error:
            normal_wait = "error"
            normal_wait_error = {"error_type": type(error).__name__, "errno": getattr(error, "errno", None)}

    # 这是这里发信号之前看到的退出码；后面才拿到的另外记，不能倒填回来，当成这时就已经知道。
    pre_signal_returncode = process.returncode
    group_complete = False
    try:
        group = await _stop_process(process)
        group_complete = True
    except asyncio.CancelledError as error:
        cancellation = cancellation if cancellation is not None else error
        group = {"status": "cancelled", "pgid": process.pid, "group_state": "unknown", "signals": None,
                 "returncode": process.returncode}
    except Exception as error:
        # _stop_process() 可能发过信号以后才出错；signals 写 None 表示不知道发没发，不能写成空表，让人以为确定没发过。
        group = {"status": "error", "pgid": process.pid, "group_state": "unknown", "signals": None,
                 "returncode": process.returncode, "error_type": type(error).__name__,
                 "errno": getattr(error, "errno", None)}
    natural_returncode = pre_signal_returncode
    if natural_returncode is None and group_complete and all(
            attempt["outcome"] in {"absent", "permission_denied"} for attempt in group["signals"]):
        # 直接启动的那个也可能过了等待时间才自己退出；只有 _stop_process() 完整做完、确定没有发出过结束信号，才把这个后来的退出码算成它自己退出的。
        # 发过 TERM/KILL，或者不知道发没发，就不拿后来看到的退出码怪 AI 那边；它自己退出、退出码又不是 0 的，也不能因为已经有了回答就算成功。
        natural_returncode = group["returncode"]
    return ({"pid": process.pid, "pgid": process.pid, "pre_signal_returncode": pre_signal_returncode,
             "natural_returncode": natural_returncode, "input": input_result, "normal_wait": normal_wait,
             "normal_wait_error": normal_wait_error, "connection": connection_result, "group": group}, cancellation)


def _record_cleanup(client, errors, details):
    """_record_cleanup() 尽量把收尾的结果存进 events.jsonl；写不进去就改写到 stderr.log，再不行就打印出来，并写明没存进去。记录出了问题，也不能盖过 AI 的回答或真正的错误。"""
    try:
        client.record("process/cleanup", **details)
    except Exception as error:
        # 改写的这份只有这里自己产生的状态、已经知道的 PID 和错误类型；不抄错误的文字、带登录信息的环境变量，也不抄发给 AI 的内容。
        fallback = json.dumps({"type": "process/record_failure", "event": "process/cleanup",
                               "event_recorded": False, "error_type": type(error).__name__,
                               "cleanup": details}, ensure_ascii=True, allow_nan=False) + "\n"
        try:
            errors.write(fallback.encode("utf-8"))
            errors.flush()
        except Exception:
            # 两个文件都写不进去，只能尽量打印出来，告诉正在用它的人或程序；不能把这条说成已经存下来了。
            with contextlib.suppress(Exception):
                sys.stderr.write(fallback)
                sys.stderr.flush()


def _failure_details(error):
    """_failure_details() 把这次的错误和引起它的原因整理成一份可以放心存下来的摘要；ACP 的错误码就当成它自己的错误码，不猜成 HTTP 状态码。

    每层文字最多 2000 字，密码之类先去掉；几个原因互相指来指去，或者超过 8 层，就不再往上找，并在 chain_truncated 里写明。和它有关的完整记录，由 review_diagnostics.py 另外找来对上。
    """
    causes, seen, current = [], set(), error
    while current is not None and id(current) not in seen and len(causes) < 8:
        seen.add(id(current))
        # AI 那边的错误可能把环境变量当 JSON 整份打出来；摘要也要先按 JSON 的结构去掉密码，不能只在文字里找像密码的名字。
        item = {"type": type(current).__name__, "message": evidence_text(current, 2000)}
        for key in ("errno", "code", "status_code"):
            value = getattr(current, key, None)
            if type(value) in (int, str):
                item[key] = evidence_text(value, 2000) if isinstance(value, str) else value
        causes.append(item)
        current = current.__cause__ or (None if current.__suppress_context__ else current.__context__)
    return {**causes[0], "causes": causes[1:], "chain_truncated": current is not None}


def _record_failure(client, errors, error, phase, returncode=None, *, natural_returncode=None):
    """_record_failure() 在启动 AI 的地方（_invoke()）记下这次为什么失败，review_diagnostics.py 靠它说明原因；记录写不成，也不盖过原来的错误，更不会再问一次 AI。"""
    try:
        failure = _failure_details(error)
    except Exception as rendering_error:
        # 读原因的某个属性也可能出错；那就仍留下原来的错误类型，并写明摘要没拿到，不让整理时出的错盖过真正的错误。
        failure = {"type": type(error).__name__, "message": None, "causes": [], "chain_truncated": True,
                   "rendering_error_type": type(rendering_error).__name__}
    # 后来才拿到的、它自己退出的退出码（natural_returncode）单独写；不能为了说明是退出时失败，就倒填进发信号之前看到的那个（pre_signal_returncode），那时还不知道。
    details = {"phase": phase, "error": failure, "pre_signal_returncode": returncode,
               "natural_returncode": natural_returncode, "stderr": "stderr.log"}
    try:
        client.record("invocation/failure", **details)
    except Exception as recording_error:
        # events.jsonl 写不进去时，只往原有的 stderr.log 改写一次，写明那条记录没存下；这是记录出了问题，不能记成 AI 出了问题。
        fallback = {"type": "invocation/record_failure", "event_recorded": False,
                    "error_type": type(recording_error).__name__, "failure": details}
        try:
            errors.write((json.dumps(fallback, ensure_ascii=True) + "\n").encode())
            errors.flush()
        except Exception:
            pass


def _reportable(record):
    """_reportable() 不让“没见过的通知”刷屏，其他报错照常打印。

    ACP 允许适配器发新版才有的通知，收的一方不认识就略过；SDK 却会为每一条打印一整段报错。
    这里只认 SDK 的这一句和“没有这个方法”的错误码，认识的通知出了错仍会打印。
    """
    error = record.exc_info[1] if record.exc_info else None
    return not (record.msg == "Unhandled error while handling notification method=%s"
                and getattr(error, "code", None) == -32601)


logging.getLogger().addFilter(_reportable)


def _agent_identity(initialized, session, confirmed_model=None):
    """_agent_identity() 取出这次用的是哪家 AI、哪个版本、哪个模型；只写它自己报的，或者切换模型时确认过的，没有就写不知道，不拿我们的设置当答案，也不说背后真的就是这个模型。"""
    info = getattr(initialized, "agent_info", None)
    agent = {key: diagnostic_text(getattr(info, key), 256)
             if isinstance(getattr(info, key, None), str) else None
             for key in ("name", "version", "title")}
    model, source = confirmed_model, "explicit_confirmation" if confirmed_model is not None else "not_reported"
    if model is None:
        # 现在用的 ACP 库把模型放在 config_options 里；没有就写不知道，不去猜默认是哪一家的哪个模型。
        options = [item for item in getattr(session, "config_options", None) or [] if item.category == "model"]
        if len(options) == 1 and isinstance(options[0].current_value, str) and options[0].current_value:
            model, source = options[0].current_value, "acp_config_option"
    return {"agent": agent, "model": diagnostic_text(model, 256) if model is not None else None,
            "model_source": source}


class AcpModel:
    """AcpModel 记着一家 AI 的启动设置，每次 run() 就启动它问一次；上次的对话能接着用就接着用，不能就新建一个。"""

    def __init__(self, command: list[str], model: str | None = None, timeout: float | None = 300,
                 *, environment: dict[str, str] | None = None, cwd: Path | None = None,
                 mcp_servers: list[dict] | None = None, allow_tools: bool = False,
                 instructions: str | None = None, max_request_chars: int | None = None,
                 startup_metadata_path: tuple[str, ...] | None = None,
                 reply_feedback: Callable[[str], str | None] | None = None,
                 max_feedback_turns: int = 1, session_dir: Path | None = None,
                 session_meta: dict | None = None):
        """__init__() 记下怎么启动 AI；设置写得不对，马上报错。登录和各家自己的规矩，由它的适配器处理。

        reply_feedback 负责看回答、写出要改什么；max_feedback_turns 是最多让它改几次。
        session_meta 是给某一家适配器的专门设置，例如关掉它自带的工具，由 agents/ 里那一家准备好；这里不看内容，新建或恢复对话时照原样带上（ACP 的 _meta）。
        """
        if (not isinstance(command, list) or not command
                or any(not isinstance(item, str) or not item or "\0" in item for item in command)):
            raise ValueError("ACP command must be a nonempty list of arguments")
        if timeout is not None and (type(timeout) not in (int, float) or not math.isfinite(timeout) or timeout <= 0):
            raise ValueError("timeout must be a positive finite number or null")
        if model is not None and (not isinstance(model, str) or not model.strip()):
            raise ValueError("model must be a nonempty string or null")
        if not isinstance(allow_tools, bool):
            raise ValueError("allow_tools must be a boolean")
        if allow_tools and cwd is None:
            raise ValueError("Context tools require a supplied frozen view directory")
        if mcp_servers is not None and (not isinstance(mcp_servers, list)
                                        or any(not isinstance(server, dict) for server in mcp_servers)):
            raise ValueError("MCP servers must be a list of stdio server specifications")
        if mcp_servers and not allow_tools:
            raise ValueError("MCP servers require context tools")
        if instructions is not None and (not isinstance(instructions, str) or not instructions.strip()):
            raise ValueError("instructions must be a nonempty string or null")
        if max_request_chars is not None and (type(max_request_chars) is not int or max_request_chars <= 0):
            raise ValueError("max_request_chars must be a positive integer or null")
        if startup_metadata_path is not None and (not isinstance(startup_metadata_path, tuple)
                                                  or not startup_metadata_path
                                                  or any(not isinstance(key, str) or not key or "\0" in key
                                                         for key in startup_metadata_path)):
            raise ValueError("startup_metadata_path must be a nonempty tuple of metadata field names or null")
        if reply_feedback is not None and not callable(reply_feedback):
            raise ValueError("reply_feedback must be callable or null")
        if type(max_feedback_turns) is not int or max_feedback_turns < 0:
            raise ValueError("max_feedback_turns must be a nonnegative integer")
        if session_meta is not None and not isinstance(session_meta, dict):
            raise ValueError("session_meta must be an object or null")
        self.command = list(command)
        self.model = model
        self.timeout = timeout
        self.environment = dict(environment) if environment is not None else None
        self.cwd = Path(cwd).resolve() if cwd is not None else None
        self.mcp_servers = copy.deepcopy(mcp_servers or [])
        self.allow_tools = allow_tools
        self.instructions = instructions if instructions is not None else _INSTRUCTIONS
        self.max_request_chars = max_request_chars
        self.startup_metadata_path = startup_metadata_path
        self.reply_feedback = reply_feedback
        self.max_feedback_turns = max_feedback_turns
        self.session_meta = copy.deepcopy(session_meta or {})
        self._reply_receipt = None
        if session_dir is not None and (not allow_tools or cwd is None):
            raise ValueError("Persistent review sessions require an explicit frozen context")
        self.session_dir = Path(session_dir).absolute() if session_dir is not None else None

    def _session_record(self, work_root, stage_scope):
        """_session_record() 判断上次的对话能不能接着用。返回这次设置的指纹、能接着用的对话编号，以及不能接着用的原因。

        没有记录、记录坏了，或者设置变了，就明确开新的对话；登录和连接出的问题不归这里管，不能当成记录坏了、还能恢复。
        记录里只有指纹和对话编号，不写登录信息，也不写代码；每次整份读进来，读的时间和记录的大小成正比。
        代码目录只比位置，不看里面的内容，所以交进来的必须是审核开始时存下来、不会再变的那份；换成会变的目录，代码改了也会接上旧对话。
        只从 session_dir 里找记录；它不是普通文件夹，直接报错。
        """
        # 只比下面列出的启动设置、审核阶段和代码目录的位置；每次的 prompt 和 schema 不逐字比，电脑上的其他设置、适配器装的到底是什么也不查（启动命令里写了版本号的，也只比那几个字）。
        # 能看哪些代码、引用的代码对不对，由前面准备代码清单、后面核对回答的地方管；指纹一样，也不能单独说明别的条件都一样。
        # command 是这次启动现找到的程序。先沿快捷方式找到真正的位置再比：fnm 等工具给每个终端窗口一个不同的入口，指向的是同一个程序。
        # 真换了位置，指纹就变，不再续接旧对话，改用保存的进度继续；同一位置换了版本，从这里看不出来。
        binding = hashlib.sha256(json.dumps({"command": [os.path.realpath(self.command[0]), *self.command[1:]], "model": self.model,
            "binary": (self.environment or {}).get("CODEX_PATH"), "stage": str(stage_scope),
            "cwd": str(work_root), "instructions": self.instructions}, sort_keys=True).encode()).hexdigest()
        if self.session_dir is None:
            return binding, None, "disabled"
        self.session_dir.mkdir(parents=True, exist_ok=True, mode=0o700)
        if self.session_dir.is_symlink() or not self.session_dir.is_dir():
            raise ModelFailure("Persistent session directory must be an ordinary directory")
        path = self.session_dir / "session.json"
        try:
            descriptor = os.open(path, os.O_RDONLY | os.O_NOFOLLOW)
        except FileNotFoundError:
            return binding, None, "missing_record"
        with os.fdopen(descriptor, "r", encoding="utf-8") as source:
            try:
                record = json.load(source)
            except (ValueError, UnicodeError):
                return binding, None, "invalid_record"
        if (not isinstance(record, dict) or record.get("schema") != 1
                or not isinstance(record.get("session_id"), str) or not record["session_id"].strip()):
            return binding, None, "invalid_record"
        if record.get("binding") != binding:
            return binding, None, "binding_changed"
        return binding, record["session_id"], None

    def _save_session(self, binding, session_id):
        """_save_session() 存下对话编号，下次才能接着用。发第一个问题之前就存，后台程序中途出事，下次仍能请 AI 恢复这个对话；先写临时文件再换成正式名字，不会留下只写了一半的记录。"""
        if self.session_dir is None:
            return
        temporary = None
        try:
            with tempfile.NamedTemporaryFile(mode="w", encoding="utf-8", dir=self.session_dir,
                                             prefix=".session-", delete=False) as output:
                temporary = Path(output.name)
                os.fchmod(output.fileno(), 0o600)
                json.dump({"schema": 1, "binding": binding, "session_id": session_id}, output)
                output.flush()
                os.fsync(output.fileno())
            temporary.replace(self.session_dir / "session.json")
        finally:
            if temporary is not None:
                temporary.unlink(missing_ok=True)

    def _check_request_chars(self, request):
        """_check_request_chars() 检查要发的文字有没有超过设好的上限（确认过这家 AI 一次能收多长才设）；超了就报错，不自己截短，免得漏掉要审的内容。没设上限就不查。"""
        if self.max_request_chars is not None and len(request) > self.max_request_chars:
            raise ModelFailure(f"ACP review request contains {len(request)} characters, exceeding configured "
                               f"limit {self.max_request_chars}; the stage is incomplete")

    async def _exchange(self, connection, process, work_root, client, request, stage_scope):
        """_exchange() 和 AI 完成一次问答：打招呼（initialize），新建对话或接上旧对话，发要求，收回答；只收正常结束的最后一次文字回答。

        指定了模型才切换；只能从 AI 自己报出来的选项里选，还要它确认换好了，哪一家有哪些模型不写死在这里。
        SDK 管 ACP 的消息怎么打包、有哪些种类；能不能收下这次回答，要看回答的文字、有没有正常结束，还有后面的检查。中途停下、用完工具就没再说话、有违规，或者程序报错退出，都算失败。
        最多让它改几次由调用方定（max_feedback_turns），默认 1 次；几次来回用的是同一个对话，合起来算一个时限（timeout，可以不设）。
        连接由 _invoke() 拿着，断开和收尾也在那里做；这里有了最后的回答或出了错以后，断开 SDK 花的时间不再算进这个时限。
        reply_feedback 在 Python 这边检查这次的回答，写出要改什么；这里照原样发给同一个 AI，当作下一条 prompt，不转给别的审核员。
        要它改时，待改的回答和意见分开存；最后一次回答记为 answer/final，这里的 final 只表示这次提问到此为止。
        让它改，不会多给它工具；只看要求里写的材料时，也能直接重答，不用另外开放资料，也不用重开审核。
        最后的回答行不行，仍由后面的 JSON 检查、格式检查和调用方核对来定；意见发出去了，不代表缺的已经补上。
        意见照原样发进对话，只能说明话带到了，不能说明 AI 注意到了、看懂了或者改对了。
        _reply_receipt 只记最后一次是第几次回答、是 reply_feedback 第几次看的、收下了没有；不能因为下一次交来的文字一样，就当成同一次回答。
        """
        from acp import PROTOCOL_VERSION, RequestError
        from acp.schema import ClientCapabilities, Implementation, McpServerStdio, TextContentBlock

        initialized = await connection.initialize(
            protocol_version=PROTOCOL_VERSION, client_capabilities=ClientCapabilities(),
            client_info=Implementation(name="clarity", version="1"),
        )
        # 打招呼和建对话时 AI 报的身份，下面另外记，只挑能放心存的几项；协议版本、要求用的模型和它实际报的模型，各记各的。
        # 上面的 ClientCapabilities() 留空，是一开始就告诉 AI：Clarity 不提供读写文件和终端。所以它再来要，就算违规。
        client.record("initialize", protocol_version=initialized.protocol_version)
        # 就算后面建对话或选模型失败，已经知道的是哪家 AI 也要留下来；这时还没有模型的依据，就写不知道。
        client.record("agent/identity", **_agent_identity(initialized, None))
        if initialized.protocol_version != PROTOCOL_VERSION:
            raise ModelFailure("ACP agent uses an unsupported protocol version")
        servers = [McpServerStdio.model_validate(server) for server in self.mcp_servers]
        binding, saved_session, fallback = self._session_record(work_root, stage_scope)
        session = None
        if saved_session is not None:
            if initialized.agent_capabilities is not None and initialized.agent_capabilities.load_session:
                # 先记住编号再恢复：恢复时会重发旧消息，有了编号，才认得出哪些不是这个对话的；是这个对话的旧消息，也不能混进这次的回答。
                client.start_session(saved_session, None)
                client.replaying = True
                try:
                    session = await connection.load_session(cwd=str(work_root), session_id=saved_session,
                                                            mcp_servers=servers, **self.session_meta)
                except RequestError as error:
                    client.record("session/recovery", outcome="new", reason="load_rejected", code=error.code)
                    fallback = "load_rejected"
                finally:
                    client.replaying = False
                if client.violation:
                    raise ModelFailure(client.violation)
            else:
                fallback = "unsupported"
        if session is None:
            if self.session_dir is not None and fallback != "load_rejected":
                client.record("session/recovery", outcome="new", reason=fallback)
            client.session_id = None
            session = await connection.new_session(cwd=str(work_root), mcp_servers=servers, **self.session_meta)
            session_id = session.session_id
            event = "session/new"
        else:
            session_id = saved_session
            event = "session/load"
            client.record("session/recovery", outcome="loaded", session_id=session_id)
        client.start_session(session_id, session.field_meta)
        # 这里另外记的只有这次对话的工作目录（cwd），带登录信息的环境变量不记。
        client.record(event, session={**session.model_dump(mode="json", by_alias=True, exclude_none=True),
                                     "sessionId": session_id},
                      cwd=str(work_root))
        client.record("agent/identity", **_agent_identity(initialized, session))
        self._save_session(binding, session_id)
        confirmed_model = None
        if self.model is not None:
            options = [option for option in session.config_options or [] if option.category == "model"]
            if len(options) != 1:
                raise ModelFailure("ACP agent did not advertise a model selection option")
            offered = {item.value for option in options[0].options
                       for item in (option.options if hasattr(option, "options") else [option])}
            if self.model not in offered:
                raise ModelFailure("The selected model was not advertised by the ACP agent")
            selected = await connection.set_config_option(
                config_id=options[0].id, session_id=session_id, value=self.model,
            )
            if not any(option.id == options[0].id and option.current_value == self.model
                       for option in selected.config_options):
                raise ModelFailure("ACP agent did not confirm the selected model")
            client.record("session/model", model=self.model)
            confirmed_model = self.model
        # 用默认模型、AI 又没报是哪个，上面那次已经写明不知道；换过模型的，在这里再记一次。只留必要的几项身份，不抄登录信息，也不说自己知道服务商背后实际用的是什么。
        if confirmed_model is not None:
            client.record("agent/identity", **_agent_identity(initialized, session, confirmed_model))
        # 第一次回答以后，最多再让它改 max_feedback_turns 次；次数由调用方定，免得同一次提问没完没了地来回。
        # 这不是 run_stage() 那种没查完（partial）再接着查的循环，也不用来在第一遍审、交叉复核和汇总之间传话。
        turns = 1 + self.max_feedback_turns if self.reply_feedback is not None else 1
        # feedback_count 是第几次给 reply_feedback 看，靠它找到调用方记下的那一条；第几次回答（turn）另外记。次数用完后的那次回答没给它看过，不能借用前一次“收下了”的结果。
        # feedback_count 从 1 数起，没收下的也算，会写进 _reply_receipt 的 feedback_index；review_tasks.final_delivery() 会拿它和调用方自己数的比，对不上就报错，所以不能换一种数法。
        feedback_count = 0
        for turn in range(turns):
            # 只清空和这一次回答有关的几项；对话、已经认出的启动提示和违规记录，不能因为让它改就从头来过。
            client.parts = []
            client.message_id = None
            client.after_tool = False
            client.receiving = True
            response = await connection.prompt(
                session_id=session_id, prompt=[TextContentBlock(text=request)],
            )
            client.receiving = False
            client.record("session/prompt", response=response.model_dump(mode="json", by_alias=True, exclude_none=True))
            if client.violation:
                raise ModelFailure(client.violation)
            if response.stop_reason != "end_turn":
                raise ModelFailure("ACP agent did not finish the review turn")
            if client.after_tool or not client.parts or not "".join(client.parts).strip():
                raise ModelFailure("ACP agent completed without a review answer")
            if process.returncode not in (None, 0):
                raise ModelFailure("ACP agent exited unsuccessfully")
            text = "".join(client.parts)
            # 先记下收到了什么，再交给 reply_feedback 检查；记下的这份去掉了密码之类，特殊字符也转过写法，不能当成一字不差的原话。
            # 原话照样交给 reply_feedback，最后返回的也是原话；指纹（hash）按真正收到的原话逐字节算，另外标明这份处理过没有。
            received_view = payload_evidence(text)
            client.record("answer/received", message_id=client.message_id, answer_index=turn + 1,
                          **received_view)
            feedback_index, feedback_accepted = None, False
            # 次数用完后的最后一次回答没有机会再改了，所以不再给 reply_feedback 看；返回以后，原文、进度记录和有没有审完，仍要由外面核对。
            # 前几次收没收下，都不能说明最后这一次行不行，也不能保证每个目标的进度都存下来了。
            if self.reply_feedback is not None and turn < self.max_feedback_turns:
                feedback_count += 1
                feedback_index = feedback_count
                # 收到回答（answer/received）、写出意见（answer/feedback）、发出去并等到答复（session/prompt）、又收到一次回答（下一条 answer/received），各记各的；reply_feedback 自己出错时，后面的意见记录就不会有，不能当成有。
                feedback = self.reply_feedback(text)
                if feedback is not None and not isinstance(feedback, str):
                    raise ModelFailure("ACP reply feedback must be text or null")
                if feedback is not None and feedback.strip():
                    # 两条记录分开存“它答了什么”和“让它怎么改”，方便核对改了哪里；provisional 是还要改的，不能当成最后收下的回答。
                    client.record("answer/provisional", message_id=client.message_id, text=text)
                    client.record("answer/feedback", text=feedback)
                    # 先记下来，再检查有没有超过能发的长度；超了直接报错，不偷偷截短意见，所以只有 answer/feedback 这条记录，不能证明下一条 prompt 真的发出去了。
                    self._check_request_chars(feedback)
                    # 不改调用方写的意见，也不重新附上整份任务材料；之前的要求、工具和看过的内容，靠同一个对话还留着。
                    request = feedback
                    continue
                feedback_accepted = True
            # 不用再改，或者次数用完了，就只收这最后一次的文字；是不是合格的 JSON、有没有审完、审核通不通过，仍由后面分别判断。
            client.record("answer/final", message_id=client.message_id, text=text)
            self._reply_receipt = {"final_answer_index": turn + 1, "feedback_index": feedback_index,
                                   "feedback_accepted": feedback_accepted}
            return text

    async def _invoke(self, work_root, client, request, errors, stage_scope):
        """_invoke() 启动 AI 程序，让 _exchange() 完成问答，再把程序收尾；返回回答，或者抛出真正的错误。

        问答的几次来回共用一个时限（timeout）；断开 SDK 不算在里面，有了最后的回答或真正的错误以后才开始收尾，而且只收尾一次。
        程序和连接都是这里建的，所以也由这里收尾：放在 finally 里，哪一步出错都会开始收尾；但收尾时的等待也可能失败，或者又收到取消，所以用 shield 护住它，再接着等同一次收尾做完，后面的步骤才不会漏掉。
        收尾自己出的普通错误只记下来，不盖过真正的错误。取消要继续往上报：本来就是被取消的，照原样抛出；先出了错、后来才被取消的，把那个错作为原因（cause）带上。
        问答顺利，还要看程序是不是自己退出、退出码又不是 0，是就算失败；被我们用 TERM/KILL 结束的，不能说成 AI 那边出了错。收尾的记录写好了，不代表回答被收下，也不代表审核通过。
        只管启动时的那一组程序，不追它们启动的所有程序，不看管别的服务，也不保证 Clarity 被强行结束后还能善后；时间有限制，也不保证别人写的代码一定按时停下。
        """
        from acp import connect_to_agent

        # 在启动的地方就记下失败原因，每个审核员各记各的；只记真正拿到的错误（启动、HTTP、协议或超时），不因为没动静就猜是网络或 AI 出了问题。
        try:
            # 照原样启动 command 里写的程序；写成绝对路径的，不看 PATH，只写了名字的，才按启动环境里的 PATH 找。
            # 程序在哪里，要在这次启动之前找好，和上面算指纹用的是同一次找到的结果（现在由 model.py 每次启动前去找）；这里只管启动，不会再去找一遍。
            process = await asyncio.create_subprocess_exec(
                *self.command, stdin=asyncio.subprocess.PIPE, stdout=asyncio.subprocess.PIPE,
                stderr=errors, cwd=work_root, env=self.environment, start_new_session=True,
                limit=16 * 1024 * 1024,
            )
        except OSError as error:
            _record_failure(client, errors, error, "spawn")
            raise
        connection, primary, text = None, None, None
        failure_phase = "exchange"
        try:
            # 程序已经启动了，所以记下它的编号、连接 SDK 都放在 try 里；哪一步失败，都会接着去关 stdin，再试着结束这一组程序。
            # 用了 start_new_session=True，直接启动的程序编号（PID）就是这一组的编号（PGID）；owner_pid 是正在跑审核的 Clarity 程序的编号（可能在后台跑），不能当成适配器的。
            # 这条也写进 events.jsonl；控制字符由 JSON 转掉，程序名和阶段名限了长度，不记完整的命令参数、带登录信息的环境变量或发给 AI 的内容。
            # 直接启动的可能是 npx，也可能是适配器；这个编号不包括它们以后启动的程序，也不能一直拿来当作手动结束程序的依据。
            # 旧的 PID、PGID 以后可能分给别的程序，手动结束之前先看清现在是谁的；这里不为哪家 AI 单独写一套，也不一直盯着它启动了哪些程序。
            client.record("process/start", pid=process.pid, pgid=process.pid, owner_pid=os.getpid(),
                          program=Path(self.command[0]).name[:160], stage=str(stage_scope)[:1024], started_at=time.time())
            connection = connect_to_agent(client, process.stdin, process.stdout)
            text = await asyncio.wait_for(
                self._exchange(connection, process, work_root, client, request, stage_scope), timeout=self.timeout)
        except asyncio.TimeoutError as error:
            primary = ModelFailure("ACP agent timed out; the stage is incomplete")
            primary.__cause__ = error
        except BaseException as error:
            # 问答时被取消，本来就会进 finally 收尾；这里存着原来的那个取消，收完再照原样抛出去。
            primary = error
        finally:
            # 关闭可能失败，放在 finally 里没有问题；要防的是收尾到一半又来了取消，直接 await 会跳出去，漏掉后面的结束程序和写记录。
            # 单独开一个任务，把问答的时限和收尾的时限分开；要一直拿着它，在这次 asyncio 运行结束前等它做完，不能只 shield 一次就丢在后台不管。
            cleanup_task = asyncio.create_task(_cleanup_process(process, connection, primary is None))
            caller_cancellation, cleanup_cancellation, cleanup_error = None, None, None
            while True:
                try:
                    details, cleanup_cancellation = await asyncio.shield(cleanup_task)
                    break
                except asyncio.CancelledError as error:
                    if cleanup_task.cancelled():
                        # 收尾任务自己已经被取消，就不会再变了，不能反复等它，一直空转；做到了哪一步拿不回来，就写明不知道。
                        cleanup_cancellation, cleanup_error = error, error
                        break
                    # shield 只护住收尾任务，这里还是会收到取消；存下第一次，再来几次也接着等同一个任务，不重新收尾，也不重新计时。
                    caller_cancellation = caller_cancellation if caller_cancellation is not None else error
                except Exception as error:
                    # _cleanup_process() 每一步已经处理了常见的错误；整个出了意外时，仍在这里接住并记下来，不能留一个没人看的任务错误。
                    cleanup_error = error
                    break
            if cleanup_error is not None:
                details = {"pid": process.pid, "pgid": process.pid, "status": "error",
                           "error_type": type(cleanup_error).__name__, "errno": getattr(cleanup_error, "errno", None),
                           "pre_signal_returncode": None, "natural_returncode": None,
                           "group": {"group_state": "unknown", "signals": None, "returncode": process.returncode}}
            # 每一步自己被取消，已经记在那一步的状态里；这个值只说明等收尾时外面来了取消，两种不混在一起，也不说成 SDK 或网络出了问题。
            details["owner_cancelled_during_cleanup"] = caller_cancellation is not None
            _record_cleanup(client, errors, details)
            cancellation = (primary if isinstance(primary, asyncio.CancelledError) else
                            caller_cancellation if caller_cancellation is not None else cleanup_cancellation)
            if cancellation is not None:
                # 本来就是被取消的，抛出原来的那个；先出了错、后来才被取消的，取消仍要往上报，原来的错放进 cause。不能把取消吞掉，也不能把它设成自己的原因。
                if primary is not None and primary is not cancellation:
                    cancellation.__cause__ = primary
                # 最后抛的还是问答时的那个取消，就保留原来的阶段，收尾时又来了取消也不改；收尾时才来的取消，才记成 cleanup 阶段。
                if primary is not cancellation:
                    failure_phase = "cleanup"
                primary = cancellation
            elif primary is None and details["natural_returncode"] not in (None, 0):
                primary = ModelFailure("ACP agent exited unsuccessfully")
                failure_phase = "exit"
        if primary is not None:
            # 哪个阶段出的错，出错时就定了（收尾时才被取消的，见上面）；不因为后来又看到退出码，就把登录或协议的错改成程序退出。
            # 后来看到的、它自己退出的退出码，和发信号之前看到的 pre_signal_returncode 分开留着；被我们发信号结束的，只写在收尾的记录里。
            _record_failure(client, errors, primary, failure_phase, details["pre_signal_returncode"],
                            natural_returncode=details["natural_returncode"])
            raise primary
        return text

    def run(self, prompt: str, schema: dict, stage_dir: Path) -> dict:
        """run() 问 AI 一次，返回符合格式要求（schema）的回答。答完了没有、程序有没有报错退出、格式对不对，分别检查，有一样不行就抛 ModelFailure；审核通不通过，由调用方判断。

        没给代码目录（cwd）时，AI 在一个空的临时目录里工作，不能用工具，只看要求里写的材料；给了，并且允许用工具（allow_tools），才能用只读工具看审核开始时存下来的那份代码。
        这两种情况，Clarity 都不替它读写文件、执行命令；AI 自己带的工具能不能用、能看到哪里，要靠启动设置去管。
        退出码还没拿到（None）时，不能说程序或者整组已经退出了；还有没有程序留着、给它们发过什么信号，单独写在收尾的记录里（events.jsonl）。
        stage_dir 里会留下这些文件，只有用户自己能读；已经有了就报错，不覆盖以前的记录：
        - schema.json、instructions.txt：格式要求，和给 AI 的指令。
        - events.jsonl、stderr.log：对话过程，和程序打印的报错。
        - output.json：AI 最后的原话。先存下来再检查，所以不合格也查得到。
        - reply-receipt.json：这是第几次回答、调用方收下过没有，供 review_tasks.final_delivery() 认出是不是已经收下的那一次，是就直接用那一次的；内容相同的两次回答也不会弄混。没走 _exchange() 的，这两项写成没有。
        最后的回答格式不对，只写明具体哪里不对，不再让它重答；别的错误仍照各自的办法处理。
        """
        # 同一个对象可以问好几次，不同的审核阶段也可以；这次没答完，或者没走 _exchange()，都不能把上一次的结果算到这一次头上。
        self._reply_receipt = None
        if not isinstance(prompt, str) or not prompt.strip() or not isinstance(schema, dict):
            raise ModelFailure("ACP review needs a nonempty prompt and an object schema")
        try:
            import jsonschema
            from acp import connect_to_agent
        except ImportError as exc:
            raise ModelFailure("ACP Python dependencies are unavailable") from exc
        del connect_to_agent
        stage_dir = Path(stage_dir).resolve()
        try:
            stage_dir.mkdir(parents=True, exist_ok=True)
            names = ("schema.json", "output.json", "reply-receipt.json", "events.jsonl", "stderr.log", "instructions.txt")
            if any((stage_dir / name).exists() or (stage_dir / name).is_symlink() for name in names):
                raise ModelFailure("ACP stage artifacts already exist; use a fresh stage directory")
            for name, content in (("schema.json", json.dumps(schema, ensure_ascii=False, allow_nan=False)),
                                  ("instructions.txt", self.instructions)):
                with (stage_dir / name).open("x", encoding="utf-8") as output:
                    os.chmod(output.name, 0o600)
                    output.write(content)
            jsonschema.Draft202012Validator.check_schema(schema)
            request = ("Review stage: " + stage_dir.parent.name + "\n" + self.instructions + "\nResponse JSON Schema:\n" +
                       json.dumps(schema, ensure_ascii=False, allow_nan=False) + "\n\n" + prompt)
            # 连指令和格式要求一起算长度，超了就报错，不截短；只有确认过有上限的 AI 才会设（见 agents/）。
            self._check_request_chars(request)
            with (stage_dir / "events.jsonl").open("x", encoding="utf-8") as events, \
                    (stage_dir / "stderr.log").open("xb") as errors:
                os.chmod(events.name, 0o600)
                os.chmod(errors.name, 0o600)
                client = _ReviewClient(events, allow_tools=self.allow_tools,
                                       startup_metadata_path=self.startup_metadata_path)
                if self.cwd is None:
                    with tempfile.TemporaryDirectory(prefix="clarity-acp-") as temporary:
                        text = asyncio.run(self._invoke(Path(temporary), client, request, errors, stage_dir.parent))
                else:
                    text = asyncio.run(self._invoke(self.cwd, client, request, errors, stage_dir.parent))
            with (stage_dir / "output.json").open("x", encoding="utf-8") as output:
                os.chmod(output.name, 0o600)
                output.write(text)
            receipt = {"schema": 1, "raw_path": "output.json", "final_answer_index": None,
                       "feedback_index": None, "feedback_accepted": False}
            if self._reply_receipt is not None:
                receipt.update(self._reply_receipt)
            # 问答成功、没有被取消、程序自己也没有报错退出，原话也存好了，才写这份记录，免得失败的也留下“已经收下”。收尾时别的小错只记下来，不影响写它。
            with (stage_dir / "reply-receipt.json").open("x", encoding="utf-8") as output:
                os.chmod(output.name, 0o600)
                json.dump(receipt, output, ensure_ascii=False, allow_nan=False)
            result = _load_json(text)
            if not isinstance(result, dict):
                raise ModelFailure("ACP final output must be a JSON object")
            # 最后一次回答可能没有机会再改，所以不管前面看过没有，都照这次的格式要求查一遍；格式由调用方给，这里不写死字段。
            failure = None
            try:
                jsonschema.Draft202012Validator(schema).validate(result)
            except jsonschema.ValidationError as error:
                failure = _final_schema_failure(error, result, schema)
            # 到 except 外面再抛，免得验证库的错误跟着一起出去，那里面有 AI 的原话；原话已经存在 output.json。
            # 下面的 except ModelFailure 把它原样抛出去，任务状态里能看到具体原因；能改几次、调用方怎样才算审完、已经存下的进度，都不受影响。
            if failure is not None:
                raise ModelFailure(failure)
            return result
        except ModelFailure:
            raise
        # 最后的回答不符合 schema 的，上面已经处理了；走到这里的，是程序启动不了、AI 那边报错、读写文件出错、回答不是合法 JSON 之类的错误。
        except Exception as exc:
            # 原来的错误要带上，review_diagnostics.py 会顺着它，再加上 events.jsonl 里记下的失败，找出原因，不会只剩一句“去看记录”。
            raise ModelFailure("ACP invocation or structured answer failed; see the stage records") from exc
