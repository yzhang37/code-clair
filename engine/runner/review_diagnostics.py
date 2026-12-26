"""review_diagnostics.py 保全阶段调用与停止证据，诊断不参与认可进展或审核结论的判定。

调用入口先保存实际收到的回答，之后补实际形成的反馈和比较；因此拒收、预算尾答和适配器故障也有来源。
完整相关副本使用私有目录和必要脱敏，终端只展示有界摘要与引用；不读取认证环境，也不推测未报告的模型或网络原因。
"""

from __future__ import annotations

import copy
import hashlib
import json
import os
from pathlib import Path
import time

from command_diagnostics import diagnostic_text
from diagnostic_evidence import evidence_text, evidence_value, payload_evidence, error_evidence


def add_error_note(error, note):
    """add_error_note() 为主异常附加保存故障，Python 3.10 同样保留可由诊断读取的 notes 而不替换主异常。"""
    method = getattr(error, "add_note", None)
    if callable(method):
        method(note)
    else:
        error.__notes__ = [*getattr(error, "__notes__", []), note]


def private_save(path, value):
    """private_save() 原子保存私有诊断，只有替换成功才返回可发布的引用，失败继续传播。"""
    path = Path(path)
    path.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
    path.parent.chmod(0o700)
    temporary = path.with_suffix(path.suffix + ".tmp")
    descriptor = os.open(temporary, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
    with os.fdopen(descriptor, "w", encoding="utf-8") as stream:
        json.dump(evidence_value(value), stream, ensure_ascii=False, indent=2)
        stream.write("\n")
    temporary.chmod(0o600)
    temporary.replace(path)


def progress_evidence(progress, targets):
    """progress_evidence() 分列目标结论、发现状态和调查位置，落盘由检查点证据确认，调查不冒充完成审核。"""
    assessments = copy.deepcopy(progress.get("assessments", []))
    completed = {item["path"] for item in assessments}
    ledger = progress.get("finding_ledger", {})
    findings = {key: {field: entry.get(field) for field in ("status", "reason", "finding", "history")}
                for key, entry in ledger.get("entries", {}).items()}
    return {"assessments": assessments, "completed_targets": sorted(completed),
            "remaining_targets": [path for path in targets if path not in completed],
            "findings": findings, "pending_finding_ids": [key for key, item in findings.items() if item["status"] == "pending"],
            "conflict_finding_ids": [key for key, item in findings.items() if item["status"] == "conflict"],
            "investigation": copy.deepcopy(progress.get("investigation")), "round": progress.get("round", 0),
            "stalled_rounds": progress.get("stalled_rounds", 0), "complete": progress.get("complete", False),
            "outcome": progress.get("outcome"),
            "reviewer_self_report": {key: progress.get(key) for key in ("summary", "incomplete_reason")}}


class StageDiagnostics:
    """StageDiagnostics 按调用轮次保全原答、实际反馈和比较，按停止事件保存可独立复核的固定上下文。

    每阶段单线程写自己的私有文件，不共享命令诊断对象；历史文件保留，恢复只建立新调用记录。
    每次保存随当时记录体积和日志字节数增加，历史快照会增加写入及磁盘成本；不复制全仓、认证环境或提示词历史。
    摘要引用仅在保存成功后返回。
    """

    def __init__(self, directory, request, snapshot, name, role):
        """__init__() 绑定本次请求和阶段身份，实际身份另从 ACP 已记录的证据取得。"""
        self.directory, self.request, self.snapshot = Path(directory), request, snapshot
        self.name, self.role = name, role
        self.root = self.directory / "diagnostics" / name
        self.root.mkdir(parents=True, exist_ok=True, mode=0o700)
        self.root.parent.chmod(0o700)
        self.root.chmod(0o700)
        self.call = self.call_path = self.round_dir = None

    def relative(self, path):
        return str(Path(path).relative_to(self.directory))

    def begin_call(self, number, round_dir, progress):
        """begin_call() 固定一次 client.run 的比较起点，不按回调次数累计停滞轮次。"""
        self.round_dir = Path(round_dir)
        self.call_path = self.root / ("call-" + str(number) + "-" + str(time.time_ns()) + ".json")
        self.call = {"schema": 1, "stage": self.name, "round": number, "round_directory": self.relative(round_dir),
                     "started_at": time.time(), "before": progress_evidence(progress, self.snapshot.target_paths),
                     "deliveries": [], "comparisons": [], "finished": False}
        self.flush()

    def flush(self):
        private_save(self.call_path, self.call)

    def delivery(self, raw_text, source):
        """delivery() 在解析和核验前保存实际交付，非 ACP 替身同样保留拒收原答。"""
        index = len(self.call["deliveries"]) + 1
        payload = payload_evidence(raw_text)
        self.call["deliveries"].append({"id": index, "source": copy.deepcopy(source),
            "received_at": time.time(), **payload, "copy_representation": payload["representation"],
            "representation": source.get("raw_format", "unknown"), "feedback_state": "not_formed"})
        self.flush()
        return index

    def feedback(self, index, text, disposition, error=None):
        """feedback() 只记录核验端已形成的反馈，不把保存或返回当成适配器已经发送。"""
        record = self.call["deliveries"][index - 1]
        record.update(disposition=disposition, feedback_state="formed", feedback=text,
                      feedback_delivery="unknown; consult adapter events for any send attempt")
        if error is not None:
            record["validation_error"] = error_evidence(error)
        self.flush()

    def comparison(self, index, before, after, **decision):
        """comparison() 保留判定使用的前后值和调用级累计，消息重入只关联证据，不增加轮次。"""
        self.call["comparisons"].append({"delivery_id": index,
            "before": progress_evidence(before, self.snapshot.target_paths),
            "after": progress_evidence(after, self.snapshot.target_paths), **copy.deepcopy(decision)})
        self.flush()

    def final_result(self, index, disposition, error=None):
        """final_result() 补记最终核验，不覆盖同一次 callback 已形成的实际反馈。"""
        record = {"disposition": disposition}
        if error is not None:
            record["error"] = error_evidence(error)
        self.call["deliveries"][index - 1]["final_verification"] = record
        self.flush()

    def finish_call(self, progress):
        """finish_call() 记录正常调用结束时最后可确认的检查点，客户端返回不等于阶段完成。"""
        self.call.update(finished=True, finished_at=time.time(), after=progress_evidence(progress, self.snapshot.target_paths))
        self.flush()

    def checkpoint(self):
        """checkpoint() 只引用当前真实存在的阶段文件，不将待写内存标为已保存检查点。"""
        path = self.directory / "stages" / (self.name + ".json")
        if not path.exists():
            return {"path": self.relative(path), "exists": False, "reason": "No stage checkpoint has been saved."}, {}
        raw = path.read_bytes()
        progress = json.loads(raw)
        return {"path": self.relative(path), "exists": True, "sha256": hashlib.sha256(raw).hexdigest(),
                "round": progress.get("round", 0)}, progress

    def artifacts(self):
        """artifacts() 按真实存在性复制本阶段已取得的相关日志，缺失未知，不把缺日志猜成网络故障。"""
        records, identities, failures = [], [], []
        stage_root = self.directory / "stages" / self.name
        for round_dir in sorted((path for path in stage_root.glob("*") if path.is_dir() and not path.is_symlink()),
                                key=lambda path: int(path.name.rsplit("-", 1)[-1])):
            for name in ("output.json", "reply-receipt.json", "events.jsonl", "context-access.jsonl", "stderr.log"):
                path = round_dir / name
                record = {"source": self.relative(path), "exists": path.is_file() and not path.is_symlink()}
                if not record["exists"]:
                    record["reason"] = "Not produced by this client, not reached, or unavailable; exact reason unknown."
                else:
                    raw = path.read_bytes()
                    text = raw.decode("utf-8", "replace")
                    destination = self.root / "artifacts" / round_dir.name / (name + ".json")
                    payload = (payload_evidence(text, json_lines=name.endswith(".jsonl"))
                               if name.endswith((".json", ".jsonl")) else
                               {"text": evidence_text(text), "representation": "redacted-text-view", "redacted": True, "truncated": False})
                    private_save(destination, {"source": self.relative(path), "sha256": hashlib.sha256(raw).hexdigest(),
                        **payload, "encoding": "utf-8; invalid bytes replaced"})
                    record.update(redacted_copy=self.relative(destination), sha256=hashlib.sha256(raw).hexdigest())
                    if name == "events.jsonl":
                        for line in text.splitlines():
                            try:
                                event = json.loads(line)
                            except (ValueError, TypeError):
                                continue
                            if isinstance(event, dict) and event.get("type") == "agent/identity":
                                identities.append({"source": record["redacted_copy"], "event": event})
                            if isinstance(event, dict) and event.get("type") == "invocation/failure":
                                failures.append({"source": record["redacted_copy"], "event": event})
                records.append(record)
        return records, identities, failures

    def stop(self, status, reason, *, error=None):
        """stop() 先保存完整脱敏诊断再交付摘要引用，任何组装或保存失败均由调用者按真实故障处理。

        stalled 仅说明两次调用没有认可进展；系统比较、审核员自述和实际故障分别保留，不猜测根因。
        """
        checkpoint, saved = self.checkpoint()
        artifacts, identities, failures = self.artifacts()
        if self.call is not None and not self.call.get("finished"):
            self.call.update(finished=False, stopped_at=time.time())
            if error is not None:
                self.call["error"] = error_evidence(error)
            self.flush()
        actual = {"agent": "unknown", "model": "unknown", "model_source": "not_reported",
                  "reason": "No actual agent/model identity was reported by this client."}
        if identities:
            event = identities[-1]["event"]
            actual.update(agent=event.get("agent") or "unknown", model=event.get("model") or "unknown",
                          model_source=event.get("model_source", "not_reported"), source=identities[-1]["source"])
            actual["reason"] = "Identity reflects the adapter evidence; an unreported model remains unknown."
        configured = self.request.get("config", {})
        calls = [self.relative(path) for path in sorted(self.root.glob("call-*.json"),
                 key=lambda item: int(item.stem.rsplit("-", 1)[-1]))]
        record = {"schema": 1, "status": status, "reason": evidence_text(reason), "created_at": time.time(),
            "binding": {"task": str(self.directory), "snapshot_id": self.request["snapshot_id"], "stage": self.name,
                "role": self.role, "snapshot_root": self.request.get("snapshot_root"), "tree": self.request.get("tree"),
                "baseline_tree": self.request.get("baseline_tree"), "repository": self.request.get("repository"),
                "rules": self.request.get("rules"), "targets": self.snapshot.target_paths,
                "line_ranges": self.snapshot.line_ranges, "follow_context": self.snapshot.follow_context,
                "engine_digest": self.request.get("engine_digest", "unknown"), "config": configured,
                "configured_agent_model": self.request.get("model", {key: configured.get(key) for key in
                    ("agent", "agent_command", "agent_bin", "model", "timeout")})},
            "actual_agent_model": actual, "identity_observations": identities, "last_saved_checkpoint": checkpoint,
            "saved_progress": progress_evidence(saved, self.snapshot.target_paths),
            "call_records": calls, "triggering_calls": calls[-2:] if status == "stalled" else [],
            "artifacts": artifacts, "confirmed_failures": failures,
            "exception": error_evidence(error) if error is not None else None,
            "publication_boundary": "This diagnostic snapshot is saved before outcome publication; result.json/stage-events.jsonl establish the published stage outcome. An unreferenced snapshot does not establish a successful checkpoint or outcome write.",
            "evidence_scope": "Complete relevant redacted deliveries, formed feedback, comparisons and available stage artifacts; accepted finding ledgers cover accepted/evidence-only handoffs only.",
            "privacy": "Owner-only diagnostic files; known credential forms and email addresses redacted; authentication/environment containers omitted; arbitrary free text may contain other private data. Copies are not unredacted originals.",
            "system_observation": ("Two consecutive client.run calls made no recognized new progress; this does not establish a network or agent fault."
                                   if status == "stalled" else "The recorded stage stopped with the outcome and evidence shown above.")}
        path = self.root / ("stop-" + str(time.time_ns()) + ".json")
        private_save(path, record)
        return {"status": status, "summary": diagnostic_text(reason, 2000), "path": self.relative(path),
                "evidence_scope": record["evidence_scope"], "saved_at": time.time()}
