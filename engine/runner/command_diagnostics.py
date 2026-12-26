"""command_diagnostics.py 保存命令局部观察并生成安全错误报告，不依赖审核运行模块。

独立于 review_tasks 的导入，任务模块初始化失败时也能说明真正的失败步骤。
对象不读写任务，不创建进程；状态含义与审核生命周期仍由任务模块决定。
"""

import json
import re
import sys


# 保留原有0–31及127–159控制字符的显式转义，用固定表交给str.translate，避免大诊断逐字符运行Python生成器。
# 映射不改变脱敏规则、其他Unicode字符或截断边界；扫描仍随正文长度线性增长，只降低重复记录的运行开销。
_CONTROL_ESCAPES = {code: f"\\u{code:04x}" for code in (*range(32), *range(127, 160))}


class CommandDiagnostics:
    """CommandDiagnostics 记录一次命令已取得的事实，不读取任务，也不参与审核状态机。

    操作前记录步骤，成功后才登记副作用；异常出口只消费这些事实，不补查、不重试业务。
    status 是最后成功读取或保存的结果，不承诺它仍是后台当前状态；started 只有实际观测到 worker 锁时才为真。
    创建进程与观测 worker 分开，避免把 Popen 返回、running 字样或暂停请求写入当作审核已经开始或结束。
    该对象只留在协调命令中，不传给并行审核员，不向磁盘写入新的生命周期状态。
    """

    def __init__(self, command):
        self.command = command
        self.step = "prepare_command"
        self.task = self.snapshot_id = self.status = self.started = None
        self.process_created = self.worker_pid = self.legacy_run = None
        self.completed = []

    def at(self, step):
        """at() 在执行前标记即将尝试的动作，不把到达接点算成成功。"""
        self.step = step

    def done(self, event):
        """done() 保留本命令已成功完成的动作；重复探测不使诊断随等待次数增长。"""
        if event not in self.completed:
            self.completed.append(event)

    def bind(self, directory, snapshot_id=None, *, legacy=False):
        """bind() 接收调用方已构造或核验归属的身份，旧 runs 不能冒充原生 task。"""
        if legacy:
            self.legacy_run = str(directory)
        else:
            self.task = str(directory)
        if isinstance(snapshot_id, str) and snapshot_id:
            self.snapshot_id = snapshot_id

    def observe(self, result):
        """observe() 仅保留已取得的结果状态，不从状态文字推导进程是否启动。"""
        # 这里只接收状态字段的单行标识格式，防止损坏记录把凭据或控制字符混入状态；不另维护任务枚举副本。
        if (isinstance(result, dict) and isinstance(result.get("status"), str)
                and re.fullmatch(r"[a-z][a-z0-9_]{0,63}", result["status"])):
            self.status = result["status"]

    def created(self, pid):
        """created() 记录 Popen 已返回的进程身份，不据此确认审核员已开始。"""
        self.process_created, self.worker_pid = True, pid
        self.done("worker_process_created")

    def worker_confirmed(self):
        """worker_confirmed() 只在既有流程实际观察到 worker 锁被持有后确认工作进程。"""
        self.started = True
        self.done("worker_observed")


def diagnostic_text(value, limit=2000):
    """diagnostic_text() 为命令错误生成有界单行原因，遮蔽常见凭据并转义控制字符。

    不输出 traceback 或请求载荷；异常可能回显输入，故正文及原因链都经过相同处理。
    这是错误摘要的安全边界，不宣称能从任意自由文本识别所有个人信息或秘密。
    """
    try:
        text = str(value)
    except Exception as error:
        # 异常对象自身的 __str__ 也可能失败；诊断不能因此替换正在报告的原始故障。
        text = "[unrenderable " + type(value).__name__ + "; rendering failed: " + type(error).__name__ + "]"
    text = re.sub(r"(?i)\b(Bearer|Basic)\s+[A-Za-z0-9._~+/=-]+", r"\1 [REDACTED]", text)
    text = re.sub(r"(?i)([a-z][a-z0-9+.-]*://)[^\s/@]+:[^\s/@]+@", r"\1[REDACTED]@", text)
    text = re.sub(
        r'''(?ix)(["']?\b(?:password|passwd|pwd|api[_-]?key|access[_-]?token|refresh[_-]?token|token|client[_-]?secret|authorization|connection[_-]?string|aws[_-]?(?:secret[_-]?access[_-]?key|session[_-]?token|access[_-]?key[_-]?id))["']?\s*[:=]\s*)("[^"]*"|'[^']*'|[^\s,;&}]+)''',
        r"\1[REDACTED]", text)
    text = re.sub(r"\b(?:sk-(?:proj-)?[A-Za-z0-9_-]{12,}|gh[pousr]_[A-Za-z0-9]{20,}|AKIA[A-Z0-9]{16})\b", "[REDACTED]", text)
    text = text.translate(_CONTROL_ESCAPES)
    return text if len(text) <= limit else text[:limit] + "... [truncated]"


def report_command_error(diagnostic, error, *, as_json=False):
    """report_command_error() 报告本次命令失败，保留最后已知事实，始终返回命令错误码2。

    不调用 select_task/load/emit 或启动器，未知保持 null，任务状态不是本次命令的成功标记。
    原因链逐项脱敏且限长，循环或超过八层时明示省略；输出再次失败只尝试 stderr，不覆盖原错误或重做审核。
    """
    causes, seen, current = [], set(), error
    while current is not None and id(current) not in seen and len(causes) < 8:
        seen.add(id(current))
        causes.append({"type": type(current).__name__, "message": diagnostic_text(current)})
        current = current.__cause__ or (None if current.__suppress_context__ else current.__context__)
    reason = {**causes[0], "causes": causes[1:], "chain_truncated": current is not None}
    summary = f"{diagnostic.command} command failed at {diagnostic.step}: {reason['type']}: {reason['message']}"
    payload = {"status": diagnostic.status, "status_source": "last_observed_result" if diagnostic.status is not None else None,
               "summary": summary, "started": diagnostic.started, "task": diagnostic_text(diagnostic.task) if diagnostic.task else None,
               "snapshot_id": diagnostic_text(diagnostic.snapshot_id) if diagnostic.snapshot_id else None,
               "legacy_run": diagnostic_text(diagnostic.legacy_run) if diagnostic.legacy_run else None,
               "command_failed": True, "command": diagnostic.command, "step": diagnostic.step,
               "completed_steps": list(diagnostic.completed), "process_created": diagnostic.process_created,
               "worker_pid": diagnostic.worker_pid, "error": reason}
    try:
        if as_json:
            print(json.dumps(payload, ensure_ascii=False), flush=True)
        else:
            lines = [summary]
            if payload["task"]:
                lines.append("Task: " + payload["task"])
            if payload["legacy_run"]:
                lines.append("Legacy review records: " + payload["legacy_run"])
            lines.append("Last observed task status: " + (diagnostic.status or "unknown") + "; this command did not complete.")
            lines.append("Completed command steps: " + json.dumps(diagnostic.completed))
            lines.append("Error details: " + json.dumps(reason, ensure_ascii=False))
            # 错误出口不发 clear 机器标记；hook 仍需命令成功且实际 clear 才能放行。
            lines.append("CLARITY_COMMAND_FAILED=1")
            print("\n".join(lines), file=sys.stderr, flush=True)
    except (OSError, ValueError, TypeError) as output_error:
        try:
            print("Command diagnostic: " + json.dumps(payload, ensure_ascii=False)
                  + "; error output failed: " + type(output_error).__name__ + ": " + diagnostic_text(output_error),
                  file=sys.stderr, flush=True)
        except (OSError, ValueError, TypeError):
            pass
    return 2

