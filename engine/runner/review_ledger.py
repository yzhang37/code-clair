"""review_ledger.py 纯粹归并同一固定版本、同一阶段执行单元的发现，不读取文件或调用模型。

每个稳定 ID 保存当前状态及消息引用；完整回答只在 messages 保存一次，供私有检查点交付。
本阶段接受的 confirmed/dismissed 仍须经过调用方的原文与独立审核链，不能据此宣称最终 Bug。
前序普通意见进入新阶段待核，同单元的有效反向结论则永久冻结；恢复和后续阶段不能自动解冻。
"""

from __future__ import annotations

import copy
import hashlib
import json


_STATES = {"pending", "confirmed", "dismissed", "conflict"}
_DECISIONS = _STATES - {"conflict"}


def _binding(value):
    """_binding() 核实持久执行单元的两个身份字段，避免恢复时借新会话绕过同阶段冲突。"""
    if (not isinstance(value, dict) or set(value) != {"snapshot_id", "stage"}
            or any(not isinstance(value[key], str) or not value[key] for key in value)):
        raise ValueError("Finding ledger binding requires snapshot_id and stage.")
    return copy.deepcopy(value)


def _empty(binding):
    """_empty() 建立只有持久身份的空台账，序号从一开始，尚无任何已接收交付。"""
    return {"version": 1, "binding": _binding(binding), "entries": {}, "messages": {},
            "next_sequence": 1, "duplicate_count": 0}


def _restore(value, binding):
    """_restore() 拒绝身份或引用损坏的检查点，再复制全部历史；拒绝时不重建空台账。"""
    if (not isinstance(value, dict) or type(value.get("version")) is not int or value["version"] != 1
            or _binding(value.get("binding")) != _binding(binding)
            or not isinstance(value.get("entries"), dict) or not isinstance(value.get("messages"), dict)
            or type(value.get("next_sequence")) is not int or value["next_sequence"] < 1
            or type(value.get("duplicate_count")) is not int or value["duplicate_count"] < 0):
        raise ValueError("Finding ledger checkpoint has invalid identity or structure.")
    sequences = set()
    for message_id, message in value["messages"].items():
        if (not isinstance(message_id, str) or not message_id or not isinstance(message, dict)
                or not {"message_id", "reply", "raw_text", "source", "sequence", "binding"} <= set(message)
                or message.get("message_id") != message_id
                or not isinstance(message.get("reply"), dict)
                or not (message.get("raw_text") is None or isinstance(message["raw_text"], str))
                or "source" not in message or type(message.get("sequence")) is not int
                or not 1 <= message["sequence"] < value["next_sequence"]
                or message["sequence"] in sequences
                or _binding(message.get("binding"))["snapshot_id"] != binding["snapshot_id"]):
            raise ValueError("Finding ledger has an invalid retained message.")
        sequences.add(message["sequence"])
    for finding_id, entry in value["entries"].items():
        if (not isinstance(finding_id, str) or not finding_id or not isinstance(entry, dict)
                or not {"id", "status", "finding", "reason", "history", "frozen", "awaiting_response"} <= set(entry)
                or entry.get("id") != finding_id or entry.get("status") not in _STATES
                or type(entry.get("frozen")) is not bool
                or entry["frozen"] != (entry["status"] == "conflict")
                or type(entry.get("awaiting_response")) is not bool
                or not isinstance(entry.get("reason"), str) or not isinstance(entry.get("history"), list)
                or not (entry.get("finding") is None or isinstance(entry["finding"], dict))
                or (entry.get("finding") is not None and entry["finding"].get("id") != finding_id)):
            raise ValueError("Finding ledger has an invalid retained entry.")
        for event in entry["history"]:
            if (not isinstance(event, dict) or event.get("message_id") not in value["messages"]
                    or event.get("status") not in _DECISIONS or not isinstance(event.get("reason"), str)):
                raise ValueError("Finding ledger entry history has a missing message or invalid decision.")
    return copy.deepcopy(value)


def _entry(finding_id, finding=None):
    """_entry() 为稳定发现建立待核槽位，发现证据和本阶段有效结论分别保存。"""
    return {"id": finding_id, "status": "pending", "finding": copy.deepcopy(finding), "reason": "",
            "history": [], "frozen": False, "awaiting_response": False}


def _message(ledger, message_id, reply, raw_text, source, binding=None):
    """_message() 在新台账副本中登记一次完整交付；顺序属于当前台账，来源顺序另行保留。"""
    try:
        json.dumps({"reply": reply, "source": source}, ensure_ascii=False, allow_nan=False)
    except (TypeError, ValueError):
        raise ValueError("Finding ledger messages require JSON-serializable content and source.") from None
    record = {"message_id": message_id, "reply": copy.deepcopy(reply), "raw_text": raw_text,
              "source": copy.deepcopy(source), "sequence": ledger["next_sequence"],
              "binding": copy.deepcopy(binding or ledger["binding"])}
    ledger["next_sequence"] += 1
    ledger["messages"][message_id] = record
    return record


def _actions(reply, entries):
    """_actions() 将已核验回包适配为逐 ID 动作，保留旧式“已确认、待人解释”的 unresolved 含义。

    显式 decision 优先；没有它时，finding 表示本阶段 confirmed，resolved 表示 dismissed。
    仅声明旧 unresolved 而没有 finding 才是 pending；新项始终需要本包证据，不能凭裸 ID 入账。
    """
    findings, resolutions, decisions = {}, {}, {}
    for field, target in (("findings", findings), ("resolved", resolutions), ("finding_decisions", decisions)):
        values = reply.get(field, [])
        if not isinstance(values, list):
            raise ValueError("Finding ledger reply lists must be arrays.")
        for item in values:
            if (not isinstance(item, dict) or not isinstance(item.get("id"), str) or not item["id"]
                    or item["id"] in target):
                raise ValueError("Finding ledger reply has a missing or duplicated ID.")
            target[item["id"]] = item
    unresolved = reply.get("unresolved_ids", [])
    if (not isinstance(unresolved, list) or any(not isinstance(item, str) or not item for item in unresolved)
            or len(set(unresolved)) != len(unresolved) or findings.keys() & resolutions.keys()):
        raise ValueError("Finding ledger reply has conflicting or invalid ID declarations.")
    for item in decisions.values():
        if (set(item) != {"id", "status", "reason"} or item["status"] not in _DECISIONS
                or not isinstance(item["reason"], str) or not item["reason"].strip()):
            raise ValueError("Finding ledger decision requires a valid status and reason.")
    actions = {}
    for finding_id in dict.fromkeys([*findings, *resolutions, *unresolved, *decisions]):
        finding, resolution, decision = findings.get(finding_id), resolutions.get(finding_id), decisions.get(finding_id)
        if decision:
            status, reason = decision["status"], decision["reason"]
            if resolution is not None and status != "dismissed":
                raise ValueError("Finding ledger resolution disagrees with its decision.")
        elif resolution is not None:
            status, reason = "dismissed", resolution.get("reason")
        elif finding is not None:
            status, reason = "confirmed", finding.get("reason")
        else:
            status, reason = "pending", entries.get(finding_id, {}).get("reason", "")
        if not isinstance(reason, str) or (status in {"confirmed", "dismissed"} and not reason.strip()):
            raise ValueError("Finding ledger conclusion requires retained reasoning.")
        if finding_id not in entries and (finding is None or status == "dismissed"):
            raise ValueError("A new finding ID needs current finding evidence before disposition.")
        if status in {"confirmed", "pending"} and finding is None and not entries.get(finding_id, {}).get("finding"):
            raise ValueError("Finding ledger cannot reuse missing finding evidence.")
        # unresolved 在此是列表，两次查找分别核对 dismissed 声明的一致性及 confirmed 是否等待解释。
        # 每个不同 ID 执行两次列表成员查找；K 个 ID、U 项声明时，最坏合计 O(K*U) 次 ID 比较。
        if finding_id in unresolved and status == "dismissed":
            raise ValueError("A dismissed finding cannot also be declared unresolved.")
        actions[finding_id] = {"status": status, "reason": reason, "finding": finding,
                               "awaiting_response": finding_id in unresolved and status == "confirmed"}
    return actions


def _import_prior(ledger, prior, index):
    """_import_prior() 导入前序完整交付及冻结事实，把普通结论交给新阶段重新核查。

    同一来源消息可能同时出现在首审和反证台账中；按原执行单元与原消息身份导入一次。
    当前台账顺序表示导入次序，source_sequence 保留该消息在原单元中的次序，不伪造跨审核员时序。
    """
    saved = prior.get("finding_ledger")
    if saved is None:
        if prior.get("snapshot_id", ledger["binding"]["snapshot_id"]) != ledger["binding"]["snapshot_id"]:
            raise ValueError("Prior review belongs to a different fixed version.")
        # 旧检查点只有结构记录，不能把重新序列化的 JSON 冒充当时未保存的原始回答。
        saved = _legacy_ledger({"snapshot_id": ledger["binding"]["snapshot_id"],
                                "stage": prior.get("stage") or "prior-" + str(index)}, prior)
    else:
        saved = _restore(saved, {"snapshot_id": ledger["binding"]["snapshot_id"],
                                  "stage": saved.get("binding", {}).get("stage")})
    message_ids = {}
    for old_id, record in sorted(saved["messages"].items(), key=lambda item: item[1]["sequence"]):
        origin_id = record.get("origin_message_id", old_id)
        origin_binding = record.get("origin_binding", record["binding"])
        identity = json.dumps([origin_binding, origin_id], sort_keys=True, ensure_ascii=False)
        message_id = "prior:" + hashlib.sha256(identity.encode()).hexdigest()
        message_ids[old_id] = message_id
        if message_id not in ledger["messages"]:
            imported = _message(ledger, message_id, record["reply"], record["raw_text"], record["source"], record["binding"])
            imported.update(origin_message_id=origin_id, origin_binding=copy.deepcopy(origin_binding),
                            source_sequence=record.get("source_sequence", record["sequence"]))
        else:
            retained = ledger["messages"][message_id]
            if (retained["reply"] != record["reply"] or retained["raw_text"] != record["raw_text"]
                    or retained["source"] != record["source"]):
                raise ValueError("Prior review reused a retained message identity with different content.")
    for finding_id, source in saved["entries"].items():
        entry = ledger["entries"].setdefault(finding_id, _entry(finding_id, source["finding"]))
        if entry["finding"] is None and source["finding"] is not None:
            entry["finding"] = copy.deepcopy(source["finding"])
        for event in source["history"]:
            imported = {**copy.deepcopy(event), "message_id": message_ids[event["message_id"]], "inherited": True}
            if imported not in entry["history"]:
                entry["history"].append(imported)
        if source["status"] == "conflict":
            entry.update(status="conflict", frozen=True)
        if not entry["reason"]:
            entry["reason"] = source["reason"]
        entry["awaiting_response"] |= source["awaiting_response"]


def _legacy_ledger(binding, progress, seeds=None):
    """_legacy_ledger() 迁移本阶段旧检查点，保留旧解除及已确认待人解释的语义，不猜原始消息。"""
    ledger = copy.deepcopy(seeds) if seeds is not None else _empty(binding)
    if progress.get("snapshot_id", binding["snapshot_id"]) != binding["snapshot_id"]:
        raise ValueError("Saved review progress belongs to a different fixed version.")
    legacy = {key: copy.deepcopy(value) for key, value in progress.items() if key != "finding_ledger"}
    if not any(legacy.get(key) for key in ("findings", "resolved", "unresolved_ids", "finding_decisions")):
        return ledger
    message_id = "legacy:" + hashlib.sha256(json.dumps(legacy, sort_keys=True, ensure_ascii=False).encode()).hexdigest()
    _message(ledger, message_id, legacy, None, {"kind": "legacy_checkpoint", "stage": binding["stage"]})
    # 旧 resolved 的原 finding 可能已不在最后检查点中，仍须保留其已接受去向，不能因迁移丢失解除。
    for resolution in legacy.get("resolved", []):
        if isinstance(resolution, dict) and isinstance(resolution.get("id"), str):
            ledger["entries"].setdefault(resolution["id"], _entry(resolution["id"]))
    actions = _actions(legacy, ledger["entries"])
    for finding_id, action in actions.items():
        entry = ledger["entries"].setdefault(finding_id, _entry(finding_id, action["finding"]))
        if not entry["frozen"]:
            entry.update(status=action["status"], reason=action["reason"])
            if action["finding"] is not None:
                entry["finding"] = copy.deepcopy(action["finding"])
            entry["awaiting_response"] = action["awaiting_response"]
        entry["history"].append({"message_id": message_id, "status": action["status"], "reason": action["reason"]})
    return ledger


def create_ledger(binding, prior=(), progress=None):
    """create_ledger() 恢复同单元累计台账，或从前序记录与本阶段旧检查点建立台账。

    新阶段只继承普通意见的证据和历史，状态重新待核，因此首次跨阶段反证可以正常改变判断。
    既有冻结冲突始终继承；已有新格式检查点严格匹配 snapshot_id 和 stage 后整体恢复，不重置历史。
    本函数只返回独立副本，保存、原文核验、范围判断及阶段生命周期均由调用方负责。
    """
    binding = _binding(binding)
    if progress is not None and not isinstance(progress, dict):
        raise ValueError("Saved review progress must be an object.")
    if progress is not None and "finding_ledger" in progress:
        return _restore(progress["finding_ledger"], binding)
    ledger = _empty(binding)
    for index, record in enumerate(prior):
        if not isinstance(record, dict):
            raise ValueError("Prior review must be a complete stage object.")
        _import_prior(ledger, record, index)
    return _legacy_ledger(binding, progress, ledger) if progress is not None else ledger


def merge_reply(ledger, reply, *, message_id, raw_text, source):
    """merge_reply() 将已过必要核验的本批变化归并到新台账，并返回实际推进与重复、冲突身份。

    同 message_id 重放不重复保存；不同真实回答即使同文仍保留完整消息，同结论只计一次完成。
    同单元有效反向结论冻结该项，后续 pending 或任一结论只能追加相关记录，不能解冻。
    先构造独立副本再提交所有动作，调用方落盘成功后才可确认收到；本函数不做 I/O，也不调用模型。
    复制成本随完整台账及消息正文增长，逐动作处理另随本批涉及的 ID 数增长；_actions() 还要在 unresolved_ids 列表里逐个查找，最坏随两者的乘积增长。

    回包结构、冻结源码和正式规则引文由调用方先核验；这里只处理消息身份、稳定发现身份及状态变化，不据此判断整轮审核已经完成。
    本包没有提到的旧记录沿用原状态。
    同一 message_id 再次交付时，回包、原文和来源必须与已保存记录一致，否则报错；完全相同时返回 replayed=True，但旧台账核验和复制仍会执行。
    已有有效结论后再收到 pending，也不能把该项退回待核。
    同一发现 ID 已接受的源码路径、源码行号、规则路径和规则行号保持不变；换位置的回包会被拒绝，不能把原有问题移动到范围外来改变阻断归属。
    change 里各字段记什么，写在它初始化的地方；同一 ID 可以进入多份清单，不能把清单长度相加作为完成数量。
    设旧台账规模为 L，本批回包、原文和来源规模为 B，本批涉及 K 个不同 ID，unresolved_ids 有 U 项：按字典／集合平均访问成本、单次 ID 比较视为常数，新交付的时间上界为 O(L + B + K*U + K log(K+1))，其中 K log(K+1) 是清单排序；额外空间上界为 O(L + B + K)。ID 很长时还须计入字符串比较成本，调用方落盘的成本不在内。
    """
    if not isinstance(reply, dict) or not isinstance(message_id, str) or not message_id or not isinstance(raw_text, str):
        raise ValueError("Finding ledger merge requires a reply, message identity and original text.")
    next_ledger = _restore(ledger, ledger.get("binding"))
    # 五份 ID 清单可以重叠：例如一条发现本批刚变成冲突，会同时进入 changed_ids、new_conflict_ids 和 conflict_ids。
    # advanced：本批新增了条目，或有条目状态改变，才为 True；保存补充消息不一定算推进，也不表示本阶段或整轮审核通过。
    # duplicate_ids：已有有效结论，本批又交付相同结论的 ID，例如已经 confirmed 又报 confirmed，或已经 dismissed 又报 dismissed。
    # conflict_ids：本批提到、处理后处于 conflict 的 ID，包括新形成的和再次提到的原冻结项；没提到的旧冲突不列入。
    # changed_ids：本批新增的条目（包括新增的 pending），以及状态变了的已有条目；只改理由或补充消息不算。
    # new_conflict_ids：本批首次因有效相反结论而进入 conflict 的 ID，例如原来 confirmed、本批 dismissed，反过来也一样。
    # frozen_ids：处理前已经冻结、本批又被提到的 ID；保留这次交付，但保持冻结，不重新裁决，也不算新形成的冲突。
    # replayed：同一消息身份及内容已经保存过，这时五份清单都是空的。
    change = {"advanced": False, "duplicate_ids": [], "conflict_ids": [], "changed_ids": [],
              "new_conflict_ids": [], "frozen_ids": [], "replayed": False}
    previous_message = next_ledger["messages"].get(message_id)
    if previous_message is not None:
        if (previous_message["reply"] != reply or previous_message["raw_text"] != raw_text
                or previous_message["source"] != source):
            raise ValueError("Finding ledger message identity was reused with different content or source.")
        change["replayed"] = True
        return next_ledger, change
    actions = _actions(reply, next_ledger["entries"])
    _message(next_ledger, message_id, reply, raw_text, source)
    for finding_id, action in actions.items():
        is_new = finding_id not in next_ledger["entries"]
        entry = next_ledger["entries"].setdefault(finding_id, _entry(finding_id, action["finding"]))
        before, after = entry["status"], action["status"]
        # 稳定ID指向同一冻结位置和规则；相同结论不能借换路径/行号把范围内问题悄悄挪成范围外advisory。
        # 引用尚未接受前可纠错；已有证据若确指另一位置，须保留本项并为新问题使用独立ID，不能后写覆盖。
        if entry["finding"] is not None and action["finding"] is not None:
            fields = ("path", "line", "rule_path", "rule_line")
            original = {key: entry["finding"].get(key) for key in fields}
            reported = {key: action["finding"].get(key) for key in fields}
            if original != reported:
                raise ValueError("Stable finding identity cannot change source or rule location: id=" + repr(finding_id)
                    + "; accepted=" + json.dumps(original, ensure_ascii=False)
                    + "; reported=" + json.dumps(reported, ensure_ascii=False)
                    + "; keep the original record and use a distinct ID for a different finding.")
        if entry["frozen"]:
            change["frozen_ids"].append(finding_id)
        elif before in {"confirmed", "dismissed"} and after in {"confirmed", "dismissed"} and before != after:
            entry.update(status="conflict", frozen=True)
            change["new_conflict_ids"].append(finding_id)
        elif before in {"confirmed", "dismissed"} and before == after:
            change["duplicate_ids"].append(finding_id)
            next_ledger["duplicate_count"] += 1
        elif before == "pending":
            entry.update(status=after, reason=action["reason"])
        # 有效完成后收到“仍在调查”只保留消息，不能倒退；冻结后任何正文也不能替换代表证据。
        if not entry["frozen"] and not (before in {"confirmed", "dismissed"} and after == "pending"):
            if action["finding"] is not None:
                entry["finding"] = copy.deepcopy(action["finding"])
            entry["reason"] = action["reason"]
            entry["awaiting_response"] = (entry["awaiting_response"] or action["awaiting_response"]) if after != "dismissed" else False
        entry["history"].append({"message_id": message_id, "status": after, "reason": action["reason"]})
        if is_new or entry["status"] != before:
            change["changed_ids"].append(finding_id)
        if entry["status"] == "conflict":
            change["conflict_ids"].append(finding_id)
    # 状态归并已经完成；这里统一按 ID 排列本批变化清单，便于稳定展示和对照。
    # 排序不会改变发现的状态，也不会把重复或冻结记录算成新的完成项。
    # 五类清单的数量固定，但各清单的长度随本批 ID 数增长，因此仍有排序成本。
    for field in ("duplicate_ids", "conflict_ids", "changed_ids", "new_conflict_ids", "frozen_ids"):
        change[field].sort()
    change["advanced"] = bool(change["changed_ids"])
    return next_ledger, change


def ledger_projection(ledger):
    """ledger_projection() 生成累计兼容字段，保留有证据的待核／冲突但不把它们变为已确认 Bug。

    dismissed 给出解除理由，其余有证据状态保留 finding；unresolved 另保留旧式等待人解释的声明。
    完成与阻断判断必须读取状态集合，不能只凭 findings 是否为空或 unresolved 数量判断。
    """
    findings, resolved, unresolved = [], [], []
    for finding_id, entry in ledger["entries"].items():
        if entry["status"] == "dismissed":
            resolved.append({"id": finding_id, "reason": entry["reason"]})
        elif entry["finding"] is not None:
            findings.append(copy.deepcopy(entry["finding"]))
        if entry["status"] in {"pending", "conflict"} or entry["awaiting_response"]:
            unresolved.append(finding_id)
    return {"findings": findings, "resolved": resolved, "unresolved_ids": sorted(unresolved)}


def ledger_counts(ledger, blocking=None):
    """ledger_counts() 按稳定 ID 统计全部状态，选择性另列本次阻断集合，不把范围外缺口扩成必审。

    blocking 由调用方以冻结范围判断 finding；无证据的旧解除仍保留总体，不能凭空推断位置。
    列表是完整集合，展示层可另做预览；消息、重复补交和不同审核员的目标覆盖不充当发现完成数。
    """
    result = {"total": len(ledger["entries"]), "duplicate_count": ledger["duplicate_count"]}
    for status in ("pending", "confirmed", "dismissed", "conflict"):
        ids = sorted(finding_id for finding_id, entry in ledger["entries"].items() if entry["status"] == status)
        result[status], result[status + "_ids"] = len(ids), ids
    if blocking is not None:
        blocking_ids = {finding_id for finding_id, entry in ledger["entries"].items()
                        if entry["finding"] is not None and blocking(copy.deepcopy(entry["finding"]))}
        result["blocking_ids"] = sorted(blocking_ids)
        result["blocking_total"] = len(blocking_ids)
        for status in ("pending", "confirmed", "dismissed", "conflict"):
            ids = sorted(blocking_ids & set(result[status + "_ids"]))
            result["blocking_" + status], result["blocking_" + status + "_ids"] = len(ids), ids
    return result


def ledger_view(ledger):
    """ledger_view() 交付含全部相关原文、来源及顺序的独立 JSON 台账，供私有保存与外部复核。"""
    return copy.deepcopy(ledger)
