"""diagnostic_evidence.py 为协议客户端和任务报告提供同一套纯数据脱敏，不读取任务或认证环境。

JSON结构视图保留重复键及顺序，附原文hash和转换声明；它不替代实际回包、原文核验或审核结论。
"""

import hashlib
import json
import re

from command_diagnostics import diagnostic_text


_SECRET_KEY = re.compile(r"(?i)(?:password|passwd|pwd|secret|token|authorization|api[_-]?key|connection[_-]?string)")
_ENV_KEY = re.compile(r"(?i)^(?:env|environment|environ|authentication|credentials)$")
_COMMAND_FIELDS = {"agent_command", "command", "argv", "args", "arguments"}
_COMMAND_SECRET_FLAG = re.compile(r"(?i)^--(?:password|passwd|pwd|secret|token|authorization|api[-_]?key|access[-_]?token|refresh[-_]?token|client[-_]?secret|connection[-_]?string|aws[-_]?(?:secret[-_]?access[-_]?key|session[-_]?token|access[-_]?key[-_]?id))$")



def evidence_text(value, limit=None):
    """evidence_text() 保存脱敏文字；JSON容器先结构保护，控制字符转义，只有显式摘要才限长。

    异常/notes 也可能把环境藏在合法 JSON 消息中；先确认可解析，避免无效 JSON 的文本回退递归。
    转换后的容器加说明前缀，后续安全保存不会反复把本层结构视图再包装，也不冒称逐字原答。
    """
    try:
        value = str(value)
    except Exception:
        value = diagnostic_text(value)
    if value.lstrip().startswith(("{", "[")):
        try:
            parsed = json.loads(value)
            if isinstance(parsed, (dict, list)):
                value = "[redacted JSON container] " + payload_evidence(value)["text"]
        except (ValueError, TypeError):
            pass
        except RecursionError:
            # 深层 JSON 可能连结构检查都无法完成；省略该文字并交代原因，不能让诊断故障替代原异常或回显未知秘密。
            value = "[JSON diagnostic view unavailable: RecursionError; content omitted]"
    value = re.sub(r"(?s)-----BEGIN [^-]*PRIVATE KEY-----.*?-----END [^-]*PRIVATE KEY-----",
                   "[REDACTED PRIVATE KEY]", value)
    value = re.sub(r"(?i)(--(?:password|token|api-key|secret)(?:\s+|=))[^\s,;]+", r"\1[REDACTED]", value)
    value = re.sub(r"\b[A-Za-z0-9.!#$%&'*+/=?^_`{|}~-]+@[A-Za-z0-9.-]+\.[A-Za-z]{2,}\b", "[REDACTED EMAIL]", value)
    return diagnostic_text(value, limit=len(value) * 6 + 1 if limit is None else limit)



def evidence_value(value):
    """evidence_value() 递归脱敏已取得的诊断值，环境和认证容器整体省略，避免复制完整认证环境。"""
    if isinstance(value, dict):
        return {evidence_text(key): ("[OMITTED authentication/environment container]" if _ENV_KEY.search(str(key)) else
                "[REDACTED]" if _SECRET_KEY.search(str(key)) else
                command_evidence(item, evidence_value) if str(key).lower() in _COMMAND_FIELDS and isinstance(item, (list, tuple)) else
                evidence_value(item))
                for key, item in value.items()}
    if isinstance(value, (list, tuple)):
        return [evidence_value(item) for item in value]
    return evidence_text(value) if isinstance(value, str) else value


def command_evidence(arguments, redact):
    """command_evidence() 只在命令参数字段内保留参数位置，将已知敏感选项的下一项省略。

    flag 与值可能分成两个 argv 元素，逐字符串脱敏抓不到；其余元素仍走调用方的结构保护，不读取认证环境。
    这只转换诊断副本，不改变实际启动参数；未知选项不猜成秘密，普通文件列表也不套用命令语义。
    """
    result, redact_next = [], False
    for argument in arguments:
        if redact_next:
            result.append("[REDACTED command credential]")
            redact_next = False
            continue
        result.append(redact(argument))
        redact_next = isinstance(argument, str) and _COMMAND_SECRET_FLAG.fullmatch(argument) is not None
    return result



def payload_evidence(text, *, json_lines=False):
    """payload_evidence() 对 JSON 容器先做结构脱敏，再保存文字视图，避免环境秘密藏在字符串副本中。

    表示转换明确记录且保留来源哈希；无效 JSON 的文本视图只承诺已知文字模式脱敏，不冒充可逐字复原的原答。
    """
    failures = []
    def convert(value, line=None):
        try:
            # pairs 保留重复键的存在和顺序，避免用普通 dict 悄悄吞掉本来非法的交付证据。
            parsed = json.loads(value, object_pairs_hook=lambda pairs: {"__json_object_pairs__": pairs})
            def redact_pairs(node):
                if isinstance(node, dict) and "__json_object_pairs__" in node:
                    return {"__json_object_pairs__": [[evidence_text(key),
                        "[OMITTED authentication/environment container]" if _ENV_KEY.search(key) else
                        "[REDACTED]" if _SECRET_KEY.search(key) else
                        command_evidence(item, redact_pairs) if key.lower() in _COMMAND_FIELDS and isinstance(item, list) else
                        redact_pairs(item)]
                        for key, item in node["__json_object_pairs__"]]}
                if isinstance(node, list):
                    return [redact_pairs(item) for item in node]
                # 只有对象/数组文本或可能含外部转义空白的文本会形成嵌套容器；普通路径、状态和理由仍走下方文字保护。
                # 不再为每个普通字符串反复解析标量JSON或抛异常，不跳过任何实际容器的结构脱敏。
                if isinstance(node, str) and (node.lstrip().startswith(("{", "[")) or "\\u000" in node):
                    try:
                        nested = json.loads(node)
                    except (ValueError, TypeError):
                        # 既有安全事件可能将 JSON 外部换行转成字面 \\u000a；仅对结构脱敏再试规范化视图，不称其为原答。
                        normalized = re.sub(r"\\u000[9aAdD]", " ", node)
                        try:
                            nested = json.loads(normalized) if normalized != node else None
                        except (ValueError, TypeError):
                            nested = None
                        if isinstance(nested, (dict, list)):
                            return payload_evidence(normalized)["text"]
                    # ACP 事件可能把回答 JSON 放进 text 字符串，仍须省略其中的环境容器，不能靠套一层字符串绕过保护。
                    if isinstance(nested, (dict, list)):
                        return payload_evidence(node)["text"]
                return evidence_value(node)
            return json.dumps(redact_pairs(parsed), ensure_ascii=False)
        except RecursionError:
            failures.append({"line": line, "error": "RecursionError",
                             "limitation": "JSON diagnostic conversion exceeded recursion depth; content omitted."})
            return "[JSON diagnostic view unavailable: RecursionError; content omitted]"
        except (ValueError, TypeError) as error:
            failures.append({"line": line, "error": diagnostic_text(error),
                             "limitation": "Invalid JSON; only known free-text credential forms can be redacted."})
            return evidence_text(value)
    view = "\n".join(convert(line, index) for index, line in enumerate(text.splitlines(), 1)) if json_lines else convert(text)
    return {"text": view, "representation": "redacted-json-object-pairs-view" + ("-per-line" if json_lines else ""),
            "original_sha256": hashlib.sha256(text.encode()).hexdigest(), "redacted": True,
            "conversion_notes": "Object member order and duplicate keys are represented as pairs; formatting is transformed and nested escaped-control JSON views may be normalized for structural redaction; this is not a verbatim original.",
            "invalid_json_views": failures, "truncated": False}



def error_evidence(error):
    """error_evidence() 保存实际异常和原因链的脱敏副本，循环明确标记，不按摘要长度截掉原始原因。"""
    records, seen = [], set()
    current = error
    while current is not None and id(current) not in seen:
        seen.add(id(current))
        record = {"type": type(current).__name__, "message": evidence_text(current)}
        for key in ("errno", "code", "status_code", "returncode"):
            value = getattr(current, key, None)
            if isinstance(value, (str, int)) and not isinstance(value, bool):
                record[key] = evidence_value(value)
        if getattr(current, "__notes__", None):
            record["notes"] = evidence_value(current.__notes__)
        records.append(record)
        current = current.__cause__ or (None if current.__suppress_context__ else current.__context__)
    return {"causes": records, "cycle_detected": current is not None}

