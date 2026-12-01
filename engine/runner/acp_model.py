"""acp_model.py 使用同一 ACP Python 客户端调用本地审核 Agent。"""

from __future__ import annotations

import asyncio
from collections.abc import Callable
import contextlib
import copy
import hashlib
import json
import math
import os
from pathlib import Path
import signal
import tempfile

from model_common import ModelFailure, _CONTEXT_INSTRUCTIONS, _INSTRUCTIONS, _load_json


def _schema_error_path(error, value, schema):
    """_schema_error_path() 整理候选位置及受检对象，区分值、键名和无法确认的坐标。

    沿本次原对象和实际失败的schema路径同步前进，数组用下标，未知键或超长名字用原对象的零基键序号和名字长度定位。
    逐段核对properties/items/prefixItems来源；引用、组合或动态链无法直接确认时，后续对象键只用序号，不拿同名根声明代替。
    最多展示16段、每个固定名字最多160字符，超出时报告省略段数；这些只是诊断展示预算，不收紧合法回包。
    预算用于让代码及材料调用的拒收状态保留常见层级定位，同时避免异常深路径或长名字把状态记录变成另一份材料。
    16和160是项目展示选择，没有精确最优性的测算依据；调大减少截断但增加记录和读取体积，调小更常需要回查原答及schema。
    调整须保留可回查的位置或序号及明确省略状态，并连同required预览、数值边界显示和对应测试一起核对，不改准入或请求容量门槛。
    propertyNames的报告路径指向承载键的对象；复用异常已有的键名查原对象序号，不回显键名，也不重跑键名约束。
    布尔false值子schema的坐标可能漏报，此时只保留报告前缀并标为未知；不能把空前缀当成根对象失败。
    设schema路径长S、实例路径长D：完整schema路径先复制S项，关键字扫描至多S项；后面的实例定位只处理H=min(D,16)段。
    对象键仅在需要序号时扫描；键名错误且父路径未截断时还会在父对象中另查一次，实际比较/查找成本合计为K。
    本层时间为读取验证器路径元数据的成本加O(S+H+K)，自建临时空间O(S+H)；验证器路径/错误对象、原对象及后续JSON编码另计。
    16只限制实例路径展示，不限制完整schema路径处理或键扫描；这里不重读源码、不重跑验证。
    """
    parts = error.absolute_path
    schema_parts = tuple(error.absolute_schema_path)
    # 这些容器后的一个路径项是字面名字或分支下标，跳过它才能区分propertyNames关键字与恰好同名的普通属性。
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
        # 引用可能指向与同级properties不同的定义，不能仅凭同名字段或展开后相似路径认定来源已确认。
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
        # 类型和长度描述的是键名，不能与父对象路径拼成“对象值不合格”；保留父路径并利用已知错项定位，而非重做准入判断。
        location.update(checked_subject="property_name", parent_path=path, parent_path_omitted_segments=omitted)
        index = next((index for index, name in enumerate(value) if name == error.instance), None) if (
            omitted == 0 and isinstance(value, dict) and isinstance(error.instance, str)) else None
        if index is not None:
            full_path = [*path, {"property_index": index, "name_length": len(error.instance)}]
            location.update(path=full_path[:16], omitted_path_segments=max(0, len(full_path) - 16),
                            path_source="located_in_original_object")
        else:
            # 父路径已截断或现有元数据无法确认键时，不展开额外搜索，也不制造具体键坐标。
            location.update(path=None, omitted_path_segments=None, path_status="unknown_key_location")
    elif error.schema is False:
        # 固定依赖的descend(False)可能漏掉当前字段坐标；现有前缀只作线索，不能推定完整位置或省略数。
        location.update(path=None, omitted_path_segments=None, path_status="unknown",
                        reported_path_preview=path, path_reason="validator may omit boolean false subschema coordinates")
    return location


def _final_schema_failure(error, value, schema):
    """_final_schema_failure() 把本次首个ValidationError转成有界英文拒收原因，不复述候选正文或异常链。

    按调用者schema定位，报告约束和实际类型；类型、长度及数值约束补安全要求，候选标量原值、枚举或常量内容不回显。
    位置同时说明受检对象是值还是键名；布尔false值子schema缺失坐标时标未知，不把空前缀当成根对象失败。
    required只预览schema已知要求，实际缺项或多余键清单未结构化提供时明示未知，不为诊断重新求差或执行模式匹配。
    额外工作为既有路径定位、最多八项要求的显示及诊断编码；不重新执行候选准入判断，显示预算不限制合法输入。
    八项预览与路径、名字、数值显示共同约束这一条拒收原因的体积，不是额外的总字符或服务商硬上限。
    调大能多展示schema要求但增加状态体积，调小更依赖回查schema；调整仍须明示省略并保住首个违规的定位，不能借机改拒收规则。
    本函数只形成文字，不发请求、不保存进度、不决定接受；原始回答已由run()保存在私有output.json。
    """
    detail = _schema_error_path(error, value, schema)
    detail.update(constraint=error.validator or "false_schema", actual_type=type(error.instance).__name__)
    keyword = error.validator
    lengths = {"maxLength", "minLength", "maxItems", "minItems", "maxProperties", "minProperties"}
    numbers = {"minimum", "maximum", "exclusiveMinimum", "exclusiveMaximum", "multipleOf"}
    if keyword == "type":
        detail["expected"] = error.validator_value
    elif keyword in lengths | numbers:
        # 此处仅显示schema提供的数值边界：64位绝对值最多20位十进制数字，float只显示有限值，不输出Infinity或NaN。
        limit = error.validator_value
        if (type(limit) is int and limit.bit_length() <= 64) or (type(limit) is float and math.isfinite(limit)):
            detail["expected"] = limit
        else:
            detail["expected_omitted"] = "numeric bound exceeds diagnostic display"
        if keyword in lengths:
            detail["actual_length"] = len(error.instance)
        else:
            # 通用schema不能证明数字是否为凭据或个人标识，位宽和有限性不是脱敏依据；只交付类型和违反的边界。
            detail["actual_value_omitted"] = "candidate numeric values are not logged"
    elif keyword == "required":
        # 异常只提供required要求列表，未提供结构化缺项；显示要求不等于声明这些字段都缺失，不能重新做成员判定补日志。
        fields = [name if len(name) <= 160 else {"required_index": index, "name_length": len(name)}
                  for index, name in enumerate(error.validator_value[:8])]
        detail.update(required_fields=fields, required_field_count=len(error.validator_value),
                      omitted_required_fields=len(error.validator_value) - len(fields),
                      missing_fields_status="not_provided_by_validator")
    elif keyword == "additionalProperties":
        # 准入判断已经执行；ValidationError未结构化暴露多余键，不能重跑properties/patternProperties或解析含原文的消息。
        # 对象总条数可直接取得，但不是多余条数；保留父对象位置和失败约束，并明确错项清单未知。
        detail.update(expected=False, actual_property_count=len(error.instance),
                      unexpected_fields_status="not_provided_by_validator")
    elif keyword == "enum":
        detail["allowed_value_count"] = len(error.validator_value)
    else:
        # 其它约束仍按本次schema拒收；不复制pattern、const、组合分支等可能含原文的要求，接收方可回看本次schema。
        detail["constraint_details"] = "see supplied schema"
    # ASCII转义防止控制符形成伪造日志行；不拼接ValidationError.message或str(error)，它们可能含候选正文。
    return "ACP final output violates the response schema: " + json.dumps(detail, ensure_ascii=True)


class _ReviewClient:
    """_ReviewClient 按消息边界收集回答，不提供宿主文件或终端能力。"""

    def __init__(self, events, *, allow_tools=False, startup_metadata_path=None):
        """__init__() 将过程记录与回答分开，避免启动提示或推理成为审核 JSON。"""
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
        """record() 保存已解析的 ACP 过程，保留调用证据而不解释审核结论。"""
        self.events.write(json.dumps({"type": kind, **values}, ensure_ascii=False, allow_nan=False) + "\n")
        self.events.flush()

    def start_session(self, session_id, metadata):
        """start_session() 绑定会话及调用方声明的启动通知字段，不解释任何 Agent 的文本格式。

        只把该会话首条无消息标识的完整文本与元数据逐字比较，防止将后续相同的模型正文吞掉。
        首条通知可能早于 session/new 响应；它已在回答收取前到达时也记为已识别，不重新开放豁免。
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
        """_matches_startup() 只核对声明字段与一条完整通知，不裁剪、规范化或提取 JSON。"""
        content = value.get("content", {})
        return (self.startup_text is not None and value.get("messageId") is None
                and content.get("type") == "text" and content.get("text") == self.startup_text)

    def _startup_notification(self, session_id, value):
        """_startup_notification() 保存首条候选并最多识别一次，使异步早到通知与提示内通知使用同一边界。"""
        if self.startup_metadata_path is None or session_id in self.first_messages:
            return False
        self.first_messages[session_id] = value
        if self.session_id != session_id or not self._matches_startup(value):
            return False
        self.record("adapter/startup", session_id=session_id, metadata_path=self.startup_metadata_path,
                    timing="during_prompt" if self.receiving else "before_prompt")
        return True

    async def session_update(self, session_id, update, **kwargs):
        """session_update() 按 ACP 消息标识收取末条回答，过程事件只保留为调用证据。

        没有 messageId 的 Agent 在工具调用后开始新的文字组，防止工具前的进度说明混入最终 JSON。
        同一 messageId 的分块仍归同一回答；本层不从任意文字中猜选看似合法的 JSON。
        允许工具事件只表示使用已配置的原生上下文工具，不保证 Agent 的操作系统隔离。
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
            # session/load 会重放旧消息；它们是恢复证据，不能充当本轮新回答、读取或启动通知。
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
        """request_permission() 拒绝本次动作，并保留已越过静态审核边界的事实。"""
        from acp.schema import DeniedOutcome, RequestPermissionResponse

        self.violation = "ACP agent requested tool permission"
        self.record("permission/denied", session_id=session_id)
        return RequestPermissionResponse(outcome=DeniedOutcome(outcome="cancelled"))

    async def _deny(self, **kwargs):
        """_deny() 拒绝 Agent 的宿主访问，不将读取或执行操作委派给其他组件。"""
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


async def _stop_process(process):
    """_stop_process() 关闭本次独立进程组，回收适配器及其启动的 Agent 子进程。"""
    if process.returncode is not None:
        return
    for sig in (signal.SIGTERM, signal.SIGKILL):
        try:
            os.killpg(process.pid, sig)
        except ProcessLookupError:
            break
        except PermissionError:
            # 组在关闭输入后可能已退出；不让对已结束组的 EPERM 覆盖正常回答。
            if process.returncode is not None:
                break
            raise
        if process.returncode is None:
            with contextlib.suppress(asyncio.TimeoutError):
                await asyncio.wait_for(process.wait(), timeout=1)


class AcpModel:
    """AcpModel 通过通用 ACP 协议创建或恢复隔离审核会话，不解析各家 CLI 输出。"""

    def __init__(self, command: list[str], model: str | None = None, timeout: float | None = 300,
                 *, environment: dict[str, str] | None = None, cwd: Path | None = None,
                 mcp_servers: list[dict] | None = None, allow_tools: bool = False,
                 instructions: str | None = None, max_request_chars: int | None = None,
                 startup_metadata_path: tuple[str, ...] | None = None,
                 reply_feedback: Callable[[str], str | None] | None = None,
                 max_feedback_turns: int = 1, session_dir: Path | None = None):
        """__init__() 保存已选择的 Agent 启动方式，供应商认证和原生协议由现成适配器负责。"""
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
        self.command = list(command)
        self.model = model
        self.timeout = timeout
        self.environment = dict(environment) if environment is not None else None
        self.cwd = Path(cwd).resolve() if cwd is not None else None
        self.mcp_servers = copy.deepcopy(mcp_servers or [])
        self.allow_tools = allow_tools
        self.instructions = instructions if instructions is not None else (
            _CONTEXT_INSTRUCTIONS if allow_tools else _INSTRUCTIONS)
        self.max_request_chars = max_request_chars
        self.startup_metadata_path = startup_metadata_path
        self.reply_feedback = reply_feedback
        self.max_feedback_turns = max_feedback_turns
        self._reply_receipt = None
        if session_dir is not None and (not allow_tools or cwd is None):
            raise ValueError("Persistent review sessions require an explicit frozen context")
        self.session_dir = Path(session_dir).absolute() if session_dir is not None else None

    def _session_record(self, work_root, stage_scope):
        """_session_record() 只恢复同一阶段目录中与启动配置及冻结视图一致的会话标识。

        缺失、损坏或输入变化时明确新建；认证和连接故障不在本层伪装为可恢复记录问题。
        记录只含绑定摘要和会话 ID，不写认证环境或源码；读取成本与元数据大小成正比。
        """
        # 本层只比较下面列出的启动字段、阶段和视图路径，不逐字比较每轮 prompt/schema，也不核实整个外部环境或适配器发行内容。
        # 冻结材料清单与引用身份由上游上下文准备及结果校验约束；绑定摘要相符不单独证明所有环境条件相同。
        binding = hashlib.sha256(json.dumps({"command": self.command, "model": self.model,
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
        """_save_session() 在首次 prompt 前原子记录会话，使 worker 故障后仍能请求原生恢复。"""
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
        """_check_request_chars() 对完整待发文本应用启动层已核实的字符上限，超限时不截断审核证据。"""
        if self.max_request_chars is not None and len(request) > self.max_request_chars:
            raise ModelFailure(f"ACP review request contains {len(request)} characters, exceeding configured "
                               f"limit {self.max_request_chars}; the stage is incomplete")

    async def _exchange(self, process, work_root, client, request, stage_scope):
        """_exchange() 完成握手、创建或恢复会话和一次审核，只接受正常结束的最终文字回答。

        模型仅在明确选择时覆盖；选择使用 Agent 公布的配置项，不把某一家模型名写入协议层。
        SDK 负责 ACP 帧和消息类型，本文本、完成状态及后续结果校验决定能否收取回答。
        反馈次数由调用方显式限定，默认一次；各轮共用原生会话和可选外层总超时。
        回调在 Python 侧检查本轮回答并生成纠错文本；本层将该文本原样作为同一 Agent 的下一条 prompt，不派给其它审核员。
        非空反馈会分别留存待纠正回答与反馈；最后一答记为 answer/final，其 final 只表示本次调用收口。
        反馈不会授予工具权限，封闭材料核对可重交回答而不必开放额外资料或重启审核。
        最后正文仍交由原有 JSON、结构及调用方核验决定结果，不把反馈发出当成缺口已补齐。
        原样进入会话只证明文本被传递，不证明模型已经注意、理解或完成所要求的纠正。
        末答收据仅绑定真实回合及该答的回调接收事实，不能按正文相等把下一次交付当成同一条消息。
        """
        from acp import PROTOCOL_VERSION, RequestError, connect_to_agent
        from acp.schema import ClientCapabilities, Implementation, McpServerStdio, TextContentBlock

        connection = connect_to_agent(client, process.stdin, process.stdout)
        try:
            initialized = await connection.initialize(
                protocol_version=PROTOCOL_VERSION, client_capabilities=ClientCapabilities(),
                client_info=Implementation(name="clarity", version="1"),
            )
            client.record("initialize", protocol_version=initialized.protocol_version)
            if initialized.protocol_version != PROTOCOL_VERSION:
                raise ModelFailure("ACP agent uses an unsupported protocol version")
            servers = [McpServerStdio.model_validate(server) for server in self.mcp_servers]
            binding, saved_session, fallback = self._session_record(work_root, stage_scope)
            session = None
            if saved_session is not None:
                if initialized.agent_capabilities is not None and initialized.agent_capabilities.load_session:
                    # 先绑定 ID 再装载，历史重放不能跨会话或混入当前回答收集器。
                    client.start_session(saved_session, None)
                    client.replaying = True
                    try:
                        session = await connection.load_session(cwd=str(work_root), session_id=saved_session,
                                                                mcp_servers=servers)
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
                session = await connection.new_session(cwd=str(work_root), mcp_servers=servers)
                session_id = session.session_id
                event = "session/new"
            else:
                session_id = saved_session
                event = "session/load"
                client.record("session/recovery", outcome="loaded", session_id=session_id)
            client.start_session(session_id, session.field_meta)
            # 只记录本次会话的工作目录；上下文交付核验据此绑定读取路径，不记录认证环境。
            client.record(event, session={**session.model_dump(mode="json", by_alias=True, exclude_none=True),
                                         "sessionId": session_id},
                          cwd=str(work_root))
            self._save_session(binding, session_id)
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
            # 首答之外最多再发 max_feedback_turns 次纠错，边界由调用方选择，避免同一调用无限往返。
            # 这不是外层 run_stage() 的 partial 调查循环，也不是首审、交叉复核和汇总之间的消息通道。
            turns = 1 + self.max_feedback_turns if self.reply_feedback is not None else 1
            # 回调序号定位调用方已接收的记录；另存真实回合号，预算尾答不能借用前答的接收身份。
            feedback_count = 0
            for turn in range(turns):
                # 只重置本轮正文；会话、已消费的启动通知与违规事实不能因反馈而重新开始。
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
                feedback_index, feedback_accepted = None, False
                # 最后一答没有剩余重交预算，因此不再调用反馈回调；返回后仍须由外层执行原文、台账和完成条件核验。
                # 前面的回调接受或拒收不能替最后一答背书，也不能保证某份逐目标进度已经持久保存。
                if self.reply_feedback is not None and turn < self.max_feedback_turns:
                    feedback_count += 1
                    feedback_index = feedback_count
                    feedback = self.reply_feedback(text)
                    if feedback is not None and not isinstance(feedback, str):
                        raise ModelFailure("ACP reply feedback must be text or null")
                    if feedback is not None and feedback.strip():
                        # 两条事件分别保留“收到什么”和“要求怎样纠正”，以便核对局部修复，不能把 provisional 当成最终接受。
                        client.record("answer/provisional", message_id=client.message_id, text=text)
                        client.record("answer/feedback", text=feedback)
                        # 先留记录再检查发送上限；超限直接报错，不静默裁剪反馈，所以单有反馈事件不证明下一次 prompt 已实际发出。
                        self._check_request_chars(feedback)
                        # 不改写调用方诊断，也不重新附加整份任务包；已有指令、工具及证据仍依赖同一原生会话的保留。
                        request = feedback
                        continue
                    feedback_accepted = True
                # 无需继续反馈或预算耗尽时只收取本次最后正文；合法 JSON、语义完成与审核通过仍由后续核验分别判断。
                client.record("answer/final", message_id=client.message_id, text=text)
                self._reply_receipt = {"final_answer_index": turn + 1, "feedback_index": feedback_index,
                                       "feedback_accepted": feedback_accepted}
                return text
        finally:
            with contextlib.suppress(Exception):
                await asyncio.wait_for(connection.close(), timeout=1)

    async def _invoke(self, work_root, client, request, errors, stage_scope):
        """_invoke() 将适配器及 Agent 放入本次进程组，使超时清理不影响其他开发会话。"""
        process = await asyncio.create_subprocess_exec(
            *self.command, stdin=asyncio.subprocess.PIPE, stdout=asyncio.subprocess.PIPE,
            stderr=errors, cwd=work_root, env=self.environment, start_new_session=True,
            limit=16 * 1024 * 1024,
        )
        try:
            text = await asyncio.wait_for(self._exchange(process, work_root, client, request, stage_scope), timeout=self.timeout)
            # ACP 服务可保持长连接；关闭输入后先收取正常退出状态，再回收仍运行的进程。
            with contextlib.suppress(asyncio.TimeoutError):
                await asyncio.wait_for(process.wait(), timeout=0.25)
            if process.returncode not in (None, 0):
                raise ModelFailure("ACP agent exited unsuccessfully")
            return text
        except asyncio.TimeoutError as exc:
            raise ModelFailure("ACP agent timed out; the stage is incomplete") from exc
        finally:
            await _stop_process(process)

    def run(self, prompt: str, schema: dict, stage_dir: Path) -> dict:
        """run() 保存一次调用的材料与过程，返回满足 JSON 结构的回答；审核结论由调用者核对。

        默认创建空工作目录并拒绝工具事件；上下文模式使用调用者提供的冻结视图与原生只读工具。
        两种模式均不声明宿主文件或终端能力，Agent 自身的工具配置和访问边界仍由启动层约束。
        进程结束、协议回合完成、结构合法分别核对；任何一项不足都不转换成审核通过。
        最终schema违规只形成安全的具体拒收原因，不增加重交次数；其它故障保留各自既有路径。
        原答落盘后另存私有收据，供调用方复用已接收的同一条回调消息；未经过_exchange()的替代调用不推定回合或接收。
        """
        # 同一实例可服务不同阶段；上次末答的身份不能替未完成或替代的本次调用背书。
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
            # 启动层只为已核实有字符上限的 Agent 设置此界限；完整包装也计入，超限不截断审核证据。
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
            # 只有_invoke()正常返回且原答已保存才交接身份；尾部进程故障不能留下已接受的最终交付收据。
            with (stage_dir / "reply-receipt.json").open("x", encoding="utf-8") as output:
                os.chmod(output.name, 0o600)
                json.dump(receipt, output, ensure_ascii=False, allow_nan=False)
            result = _load_json(text)
            if not isinstance(result, dict):
                raise ModelFailure("ACP final output must be a JSON object")
            # 最后一答可能已无重交机会；仍按本次传入schema校验一次，不依赖阶段内反馈，也不写死代码任务字段。
            failure = None
            try:
                jsonschema.Draft202012Validator(schema).validate(result)
            except jsonschema.ValidationError as error:
                failure = _final_schema_failure(error, result, schema)
            # 在except块外抛出，避免含候选正文的ValidationError成为隐式context；原始回答仍保留在上面已写的output.json。
            # 具体ModelFailure由下方原样传递，任务状态可直接保存诊断；拒收不改变反馈次数、调用者完成条件或已有进度。
            if failure is not None:
                raise ModelFailure(failure)
            return result
        except ModelFailure:
            raise
        # 文件操作、JSON解析和其它调用异常仍走此兜底；只有本次最终schema违规在上面的校验接点转换，不能混报原因。
        except Exception as exc:
            raise ModelFailure("ACP invocation or structured answer failed; see the stage records") from exc
