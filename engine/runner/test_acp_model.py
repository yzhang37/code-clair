"""test_acp_model.py 通过确定性 ACP 服务核对通用客户端，不调用真实模型。"""

import importlib.util
import copy
import json
import os
from pathlib import Path
import sys
import tempfile
import time
import traceback
import unittest
from unittest.mock import AsyncMock, Mock, patch
from types import SimpleNamespace

from acp_model import AcpModel, _ReviewClient, _stop_process
from model_common import ModelFailure, _CONTEXT_INSTRUCTIONS, _INSTRUCTIONS


AVAILABLE = importlib.util.find_spec("acp") is not None and importlib.util.find_spec("jsonschema") is not None
SCHEMA = {"type": "object", "properties": {"accepted": {"type": "boolean"}},
          "required": ["accepted"], "additionalProperties": False}

SERVER = r'''
import json, os, signal, subprocess, sys, time
from pathlib import Path

mode, capture = sys.argv[1], Path(sys.argv[2])
session_id = "transport-fixture"
model = "fixture/default"
startup = "Synthetic adapter startup notice.\n"
answer_mode = {"banner_bad_json": "markdown", "banner_bad_schema": "schema",
               "banner_refusal": "refusal", "banner_max_tokens": "max_tokens"}.get(mode, mode)

def send(value):
    print(json.dumps(value), flush=True)

def reply(identifier, result):
    send({"jsonrpc": "2.0", "id": identifier, "result": result})

def update(update_type, **fields):
    send({"jsonrpc": "2.0", "method": "session/update",
          "params": {"sessionId": session_id, "update": {"sessionUpdate": update_type, **fields}}})

def options():
    return [{"id": "model", "name": "Model", "category": "model", "type": "select",
             "currentValue": model, "options": [{"value": "fixture/default", "name": "Default"},
                                                   {"value": "fixture/selected", "name": "Selected"}]}]

for line in sys.stdin:
    message = json.loads(line)
    with capture.open("a") as saved:
        saved.write(json.dumps(message) + "\n")
    method = message.get("method")
    identifier = message.get("id")
    if method == "initialize":
        if mode == "bad_protocol":
            reply(identifier, {"protocolVersion": 99})
        else:
            reply(identifier, {"protocolVersion": 1, "agentCapabilities": {
                "loadSession": mode.startswith("load_") and mode != "load_unsupported"}})
    elif method == "session/new":
        if not mode.startswith("banner_"):
            update("agent_message_chunk", content={"type": "text", "text": "Startup information"})
        elif mode in {"banner_before_response", "banner_echo_after_early"}:
            update("agent_message_chunk", content={"type": "text", "text": startup})
        response = {"sessionId": session_id}
        if mode.startswith("banner_") and mode != "banner_missing_metadata":
            response["_meta"] = {"fixture": {"startup": None if mode == "banner_null_metadata" else
                                           1 if mode == "banner_invalid_metadata" else startup}}
        if mode != "no_model_option":
            response["configOptions"] = options()
        reply(identifier, response)
    elif method == "session/load":
        if mode == "load_crash":
            sys.exit(7)
        if mode == "load_rejected":
            send({"jsonrpc": "2.0", "id": identifier,
                  "error": {"code": -32602, "message": "Synthetic missing session"}})
            continue
        session_id = message["params"]["sessionId"]
        if mode == "load_foreign":
            send({"jsonrpc": "2.0", "method": "session/update", "params": {
                "sessionId": "foreign-session", "update": {"sessionUpdate": "agent_message_chunk",
                    "content": {"type": "text", "text": "Historical foreign text"}}}})
        update("agent_message_chunk", content={"type": "text", "text": "HISTORICAL NOT JSON"})
        update("tool_call", toolCallId="old-read", title="Historical read", kind="read", status="completed")
        update("user_message_chunk", content={"type": "text", "text": "Historical user message"})
        reply(identifier, {"configOptions": options()})
    elif method == "session/set_config_option":
        if mode == "banner_before_prompt":
            update("agent_message_chunk", content={"type": "text", "text": startup})
        if mode != "ignore_model":
            model = message["params"]["value"]
        reply(identifier, {"configOptions": options()})
    elif method == "session/prompt":
        if mode == "slow_success":
            time.sleep(0.3)
        if mode.startswith("banner_") and mode not in {"banner_before_response", "banner_before_prompt",
                                                        "banner_suffix"}:
            if mode == "banner_prefix":
                update("agent_message_chunk", content={"type": "text", "text": "Unrelated prefix."})
            if mode == "banner_split":
                update("agent_message_chunk", content={"type": "text", "text": startup[:8]})
                update("agent_message_chunk", content={"type": "text", "text": startup[8:]})
            elif mode == "banner_wrong_session":
                send({"jsonrpc": "2.0", "method": "session/update", "params": {
                    "sessionId": "other-session", "update": {"sessionUpdate": "agent_message_chunk",
                                                               "content": {"type": "text", "text": startup}}}})
            else:
                text = startup.rstrip("\n") if mode == "banner_changed" else (
                       startup + '{"accepted":true}' if mode == "banner_combined" else startup)
                fields = {"messageId": "answer"} if mode == "banner_message_id" else {}
                update("agent_message_chunk", content={"type": "text", "text": text}, **fields)
            if mode == "banner_duplicate":
                update("agent_message_chunk", content={"type": "text", "text": startup})
            if mode == "banner_answer_prefix":
                update("agent_message_chunk", content={"type": "text", "text": "Unrelated answer prefix."})
        if mode == "provider_error":
            send({"jsonrpc": "2.0", "id": identifier,
                  "error": {"code": -32000, "message": "Synthetic provider failure"}})
            continue
        if mode == "timeout":
            child = subprocess.Popen([sys.executable, "-c", "import time;time.sleep(60)"])
            capture.with_suffix(".pid").write_text(str(child.pid))
            time.sleep(60)
        if mode in {"permission", "read", "write", "terminal"}:
            request_method = {"permission": "session/request_permission", "read": "fs/read_text_file",
                              "write": "fs/write_text_file", "terminal": "terminal/create"}[mode]
            params = {"sessionId": session_id}
            if mode == "permission":
                params.update(toolCall={"toolCallId": "tool", "title": "Try action", "kind": "execute",
                                        "status": "pending"},
                              options=[{"optionId": "yes", "name": "Allow", "kind": "allow_once"}])
            elif mode in {"read", "write"}:
                params["path"] = "/not-provided"
                if mode == "write":
                    params["content"] = "not allowed"
            else:
                params["command"] = "not-provided"
            send({"jsonrpc": "2.0", "id": "external-request", "method": request_method, "params": params})
            answer = json.loads(sys.stdin.readline())
            with capture.open("a") as saved:
                saved.write(json.dumps(answer) + "\n")
        if mode == "tool":
            update("tool_call", toolCallId="tool", title="Unexpected tool", kind="execute", status="completed")
        if mode in {"message_ids", "pi_tools", "same_id", "unmarked_progress", "invalid_final", "tool_no_final", "banner_with_tools"}:
            initial = '{"accepted":false}' if mode in {"invalid_final", "tool_no_final"} else "Inspecting related code."
            fields = {} if mode in {"pi_tools", "unmarked_progress", "banner_with_tools"} else {"messageId": "progress"}
            update("agent_message_chunk", content={"type": "text", "text": initial}, **fields)
        if mode in {"message_ids", "pi_tools", "banner_with_tools"}:
            update("plan", entries=[{"content": "Inspect related code", "priority": "medium", "status": "completed"}])
            update("session_info_update", _meta={"fixture": {"state": "working"}})
            update("usage_update", used=10, size=100)
            update("tool_call", toolCallId="context", title="Read frozen context", kind="execute", status="in_progress")
            update("tool_call_update", toolCallId="context", kind="other", status="completed",
                   rawOutput={"text": '{"not_the_answer":true}'})
        if mode == "nontext":
            update("agent_message_chunk", content={"type": "resource_link", "uri": "file:///not-provided", "name": "file"})
        if mode in {"state_updates", "state_updates_no_answer"}:
            update("plan_update", plan={"type": "markdown", "planId": "fixture-plan", "content": "Working plan"})
            update("plan_removed", planId="fixture-plan")
            update("compaction_update", compactionId="fixture-compaction", status="in_progress")
            update("compaction_summary_chunk", compactionId="fixture-compaction",
                   content={"type": "text", "text": '{"accepted":true}'})
            update("compaction_update", compactionId="fixture-compaction", status="completed")
            update("notice", severity="warning", title="Fixture advisory", description="Not a review answer")
        body = {"duplicate": '{"accepted":true,"accepted":false}', "invalid_final": 'not JSON',
                "nan": '{"accepted":NaN}', "array": '[]', "schema": '{"accepted":"yes"}',
                "markdown": '```json\n{"accepted":true}\n```', "empty": '', "banner_only": '',
                "state_updates_no_answer": ''}.get(answer_mode, '{"accepted":true}')
        update("agent_thought_chunk", content={"type": "text", "text": "Transport fixture reasoning"})
        fields = {"messageId": "final"} if mode in {"message_ids", "invalid_final"} else (
                 {"messageId": "progress"} if mode == "same_id" else (
                 {"messageId": "answer"} if mode == "banner_message_id" else {}))
        for text in (body[:5], body[5:]):
            if mode not in {"tool_no_final", "banner_combined"}:
                update("agent_message_chunk", content={"type": "text", "text": text}, **fields)
        if mode in {"banner_suffix", "banner_answer_suffix"}:
            text = startup if mode == "banner_suffix" else "Unrelated answer suffix."
            update("agent_message_chunk", content={"type": "text", "text": text})
        if mode == "tool_no_final":
            update("tool_call", toolCallId="last", title="Last action", kind="read", status="completed")
        if mode == "other_session":
            send({"jsonrpc": "2.0", "method": "session/update", "params": {
                "sessionId": "other-session", "update": {"sessionUpdate": "agent_message_chunk",
                                                           "content": {"type": "text", "text": "{}"}}}})
        reply(identifier, {"stopReason": answer_mode if answer_mode in {"cancelled", "max_tokens", "refusal"} else "end_turn"})
        if mode == "exit_failure":
            sys.exit(7)
'''


FEEDBACK_SERVER = r'''
import json, sys, time
from pathlib import Path

mode, capture = sys.argv[1], Path(sys.argv[2])
session_id = "feedback-session"
startup = "Declared startup.\n"
turn = 0
closed = mode.startswith("closed_")
mode = mode.removeprefix("closed_")

def send(value):
    print(json.dumps(value), flush=True)

def update(kind, **fields):
    send({"jsonrpc": "2.0", "method": "session/update", "params": {
        "sessionId": session_id, "update": {"sessionUpdate": kind, **fields}}})

def reply(identifier, result):
    send({"jsonrpc": "2.0", "id": identifier, "result": result})

for line in sys.stdin:
    request = json.loads(line)
    with capture.open("a") as saved:
        saved.write(json.dumps(request) + "\n")
    method, identifier = request.get("method"), request.get("id")
    if method == "initialize":
        reply(identifier, {"protocolVersion": 1, "agentCapabilities": {}})
    elif method == "session/new":
        reply(identifier, {"sessionId": session_id, "_meta": {"fixture": {"startup": startup}}})
    elif method == "session/prompt":
        turn += 1
        if turn == 1:
            update("agent_message_chunk", content={"type": "text", "text": startup})
        if mode == "provider_error":
            send({"jsonrpc": "2.0", "id": identifier,
                  "error": {"code": -32000, "message": "Synthetic provider failure"}})
            continue
        action = mode.removeprefix("second_")
        if action in {"permission", "read", "write", "terminal"} and (not mode.startswith("second_") or turn == 2):
            params = {"sessionId": session_id}
            if action == "permission":
                method = "session/request_permission"
                params.update(toolCall={"toolCallId": "forbidden", "title": "Forbidden action", "kind": "execute"},
                              options=[{"optionId": "yes", "name": "Allow", "kind": "allow_once"}])
            elif action in {"read", "write"}:
                method = "fs/read_text_file" if action == "read" else "fs/write_text_file"
                params["path"] = "/not-provided"
                if action == "write":
                    params["content"] = "not allowed"
            else:
                method = "terminal/create"
                params["command"] = "not-provided"
            send({"jsonrpc": "2.0", "id": "forbidden", "method": method, "params": params})
            answer = json.loads(sys.stdin.readline())
            with capture.open("a") as saved:
                saved.write(json.dumps(answer) + "\n")
        if not closed or (mode == "tool_first" and turn == 1) or (mode == "tool_second" and turn == 2):
            update("tool_call", toolCallId=f"read-{turn}", title=f"Frozen body {turn}", status="completed",
                   rawOutput={"body": f"source-body-{turn}"})
        if mode == "total_timeout":
            time.sleep(0.45)
        if mode == "repeat_startup" and turn == 2:
            update("agent_message_chunk", content={"type": "text", "text": startup})
        if mode == "nontext":
            update("agent_message_chunk", content={"type": "resource_link", "uri": "file:///not-provided", "name": "file"})
        if mode == "other_session":
            send({"jsonrpc": "2.0", "method": "session/update", "params": {
                "sessionId": "another-session", "update": {"sessionUpdate": "agent_message_chunk",
                    "content": {"type": "text", "text": "{}"}}}})
        body = '{"accepted":false}' if turn == 1 else '{"accepted":true}'
        if mode in {"same_reply", "same_json_reformatted", "same_json_crlf"}:
            body = '{"accepted":true}'
            if mode == "same_json_reformatted" and turn == 2:
                body = ' \n{\n  "accepted" : true\n}\n '
            if mode == "same_json_crlf" and turn == 2:
                body = ' \r\n{\r\n  "accepted" : true\r\n}\r\n '
        if mode == "schema_sequence":
            body = '{"accepted":"yes"}' if turn == 1 else '{}' if turn == 2 else '{"accepted":true}'
        if mode == "schema_forever":
            body = '{"accepted":"yes"}'
        if mode == "empty":
            body = ""
        if (mode == "fenced_first" and turn == 1) or (mode == "fenced_final" and turn == 2):
            body = "```json\n" + body + "\n```"
        if mode == "schema_final" and turn == 2:
            body = '{"accepted":"yes"}'
        for text in (body[:6], body[6:]):
            update("agent_message_chunk", content={"type": "text", "text": text})
        reply(identifier, {"stopReason": mode if mode in {"refusal", "max_tokens", "cancelled"} else "end_turn"})
        if mode == "exit_after_answer":
            for _ in range(200):
                if capture.with_suffix(".accepted").exists():
                    break
                time.sleep(0.01)
            sys.exit(7)
'''


@unittest.skipUnless(AVAILABLE, "ACP client dependencies are not installed")
class AcpModelTests(unittest.TestCase):
    def setUp(self):
        self.temporary = tempfile.TemporaryDirectory(prefix="clarity-acp-test-")
        self.root = Path(self.temporary.name)
        self.server = self.root / "agent.py"
        self.server.write_text(SERVER)
        self.capture = self.root / "requests.jsonl"

    def tearDown(self):
        self.temporary.cleanup()

    def invoke(self, mode="success", model=None, timeout=3, **kwargs):
        stage = self.root / mode / "attempt"
        client = AcpModel([sys.executable, str(self.server), mode, str(self.capture)], model, timeout, **kwargs)
        result = client.run("Transport-only fixture prompt", SCHEMA, stage)
        return result, stage

    def invoke_feedback(self, mode="success", callback=None, timeout=3, closed=False, **kwargs):
        self.server.write_text(FEEDBACK_SERVER)
        if closed:
            mode = "closed_" + mode
        options = {} if closed else {"cwd": self.root, "allow_tools": True}
        return self.invoke(mode, timeout=timeout, startup_metadata_path=("fixture", "startup"),
                           reply_feedback=callback, **options, **kwargs)

    def captured_prompts(self):
        return [message for line in self.capture.read_text().splitlines()
                if (message := json.loads(line)).get("method") == "session/prompt"]

    def test_sdk_handshake_collects_only_current_answer_and_saves_artifacts(self):
        result, stage = self.invoke()
        self.assertEqual(result, {"accepted": True})
        messages = [json.loads(line) for line in self.capture.read_text().splitlines()]
        self.assertEqual([message["method"] for message in messages],
                         ["initialize", "session/new", "session/prompt"])
        self.assertFalse(messages[0]["params"]["clientCapabilities"].get("terminal", False))
        self.assertEqual(messages[1]["params"]["mcpServers"], [])
        self.assertNotEqual(messages[1]["params"]["cwd"], str(Path.cwd()))
        prompt = messages[2]["params"]["prompt"][0]["text"]
        self.assertTrue(prompt.startswith("Review stage: success\n"))
        self.assertIn('"additionalProperties": false', prompt)
        self.assertTrue(prompt.endswith("Transport-only fixture prompt"))
        self.assertEqual((stage / "output.json").read_text(), '{"accepted":true}')
        self.assertEqual((stage / "instructions.txt").read_text(), _INSTRUCTIONS)
        for name in ("schema.json", "output.json", "reply-receipt.json", "events.jsonl", "stderr.log", "instructions.txt"):
            self.assertEqual((stage / name).stat().st_mode & 0o777, 0o600)
        self.assertEqual(json.loads((stage / "reply-receipt.json").read_text()), {
            "schema": 1, "raw_path": "output.json", "final_answer_index": 1,
            "feedback_index": None, "feedback_accepted": False})

    def test_explicit_model_uses_and_confirms_advertised_config_option(self):
        self.assertEqual(self.invoke(model="fixture/selected")[0], {"accepted": True})
        messages = [json.loads(line) for line in self.capture.read_text().splitlines()]
        selection = next(message for message in messages if message.get("method") == "session/set_config_option")
        self.assertEqual(selection["params"]["value"], "fixture/selected")

    def persistent_invoke(self, attempt, mode="load_success", *, model=None, instructions=None, session_dir=None):
        view = self.root / "persistent-view"
        view.mkdir(exist_ok=True)
        client = AcpModel([sys.executable, str(self.server), mode, str(self.capture)], model, 3,
                          cwd=view, allow_tools=True, instructions=instructions,
                          session_dir=session_dir or self.root / "stage-session")
        stage = self.root / "rounds" / str(attempt)
        return client.run("Continue the saved investigation.", SCHEMA, stage), stage

    def test_persistent_session_loads_in_a_new_adapter_process_and_keeps_replay_out_of_answer(self):
        self.persistent_invoke(1, model="fixture/selected")
        result, stage = self.persistent_invoke(2, model="fixture/selected")
        self.assertEqual(result, {"accepted": True})
        messages = [json.loads(line) for line in self.capture.read_text().splitlines()]
        self.assertEqual([item["method"] for item in messages], [
            "initialize", "session/new", "session/set_config_option", "session/prompt",
            "initialize", "session/load", "session/set_config_option", "session/prompt"])
        self.assertEqual(next(item for item in messages if item["method"] == "session/load")["params"]["sessionId"],
                         "transport-fixture")
        events = [json.loads(line) for line in (stage / "events.jsonl").read_text().splitlines()]
        self.assertEqual(sum(item.get("replayed") is True for item in events), 3)
        self.assertTrue(any(item["type"] == "session/load" for item in events))
        self.assertEqual((stage / "output.json").read_text(), '{"accepted":true}')
        metadata = self.root / "stage-session/session.json"
        self.assertEqual(metadata.stat().st_mode & 0o777, 0o600)

    def test_persistent_session_falls_back_observably_when_load_is_unsupported_or_rejected(self):
        for mode, expected in (("load_unsupported", "unsupported"), ("load_rejected", "load_rejected")):
            with self.subTest(mode=mode):
                self.persistent_invoke(mode + "-first", mode)
                result, stage = self.persistent_invoke(mode + "-second", mode)
                self.assertEqual(result, {"accepted": True})
                events = [json.loads(line) for line in (stage / "events.jsonl").read_text().splitlines()]
                self.assertTrue(any(item["type"] == "session/recovery" and item.get("reason") == expected
                                    for item in events))
                self.assertTrue(any(item["type"] == "session/new" for item in events))

    def test_corrupt_and_changed_session_records_create_new_sessions_without_reusing_other_context(self):
        self.persistent_invoke(1)
        metadata = self.root / "stage-session/session.json"
        metadata.write_text("{broken")
        _, corrupt = self.persistent_invoke(2)
        _, changed = self.persistent_invoke(3, instructions="Changed formal stage instructions")
        for stage, reason in ((corrupt, "invalid_record"), (changed, "binding_changed")):
            events = [json.loads(line) for line in (stage / "events.jsonl").read_text().splitlines()]
            self.assertTrue(any(item["type"] == "session/recovery" and item.get("reason") == reason
                                for item in events))
            self.assertFalse(any(item["type"] == "session/load" for item in events))

    def test_independent_stage_directories_never_load_each_others_session(self):
        for name in ("reviewer-1", "reviewer-2", "cross", "summary"):
            self.persistent_invoke(name, session_dir=self.root / name)
        methods = [json.loads(line).get("method") for line in self.capture.read_text().splitlines()]
        self.assertEqual(methods.count("session/new"), 4)
        self.assertNotIn("session/load", methods)

    def test_session_record_precedes_prompt_failure_and_survives_for_recovery(self):
        view = self.root / "failed-view"
        view.mkdir()
        client = AcpModel([sys.executable, str(self.server), "provider_error", str(self.capture)], timeout=3,
                          cwd=view, allow_tools=True, session_dir=self.root / "failed-session")
        with self.assertRaises(ModelFailure):
            client.run("Fixture failure", SCHEMA, self.root / "failed-round")
        saved = json.loads((self.root / "failed-session/session.json").read_text())
        self.assertEqual(saved["session_id"], "transport-fixture")

    def test_loading_transport_failure_or_foreign_replay_is_not_silently_replaced_by_a_new_session(self):
        for mode in ("load_crash", "load_foreign"):
            with self.subTest(mode=mode):
                self.persistent_invoke(mode + "-first", mode)
                with self.assertRaises(ModelFailure):
                    self.persistent_invoke(mode + "-second", mode)
                events = [json.loads(line) for line in
                          (self.root / "rounds" / (mode + "-second") / "events.jsonl").read_text().splitlines()]
                self.assertFalse(any(item["type"] == "session/new" for item in events))

    def test_reusing_a_session_directory_for_another_stage_cannot_load_its_history(self):
        self.persistent_invoke(1)
        client = AcpModel([sys.executable, str(self.server), "load_success", str(self.capture)], timeout=3,
                          cwd=self.root / "persistent-view", allow_tools=True,
                          session_dir=self.root / "stage-session")
        stage = self.root / "different-reviewer/attempt"
        client.run("Independent stage", SCHEMA, stage)
        events = [json.loads(line) for line in (stage / "events.jsonl").read_text().splitlines()]
        self.assertTrue(any(item["type"] == "session/recovery" and item.get("reason") == "binding_changed"
                            for item in events))
        self.assertFalse(any(item["type"] == "session/load" for item in events))

    def test_persistent_state_cannot_enable_sessions_for_closed_material_calls(self):
        with self.assertRaisesRegex(ValueError, "explicit frozen context"):
            AcpModel([sys.executable], session_dir=self.root / "closed-session")

    def test_explicit_model_cannot_be_silently_ignored_or_unavailable(self):
        for mode, model in (("ignore_model", "fixture/selected"), ("no_model_option", "fixture/selected"),
                            ("success", "fixture/not-offered")):
            with self.subTest(mode=mode), self.assertRaises(ModelFailure):
                self.invoke(mode, model)

    def test_incomplete_responses_or_invalid_json_never_become_results(self):
        for mode in ("cancelled", "max_tokens", "refusal", "duplicate", "nan", "array", "schema",
                     "markdown", "empty", "nontext", "other_session", "bad_protocol", "exit_failure", "provider_error"):
            with self.subTest(mode=mode), self.assertRaises(ModelFailure):
                self.invoke(mode)

    def test_tools_and_host_requests_are_denied_even_with_valid_answer(self):
        for mode in ("tool", "permission", "read", "write", "terminal"):
            with self.subTest(mode=mode), self.assertRaises(ModelFailure):
                self.invoke(mode)
        messages = [json.loads(line) for line in self.capture.read_text().splitlines()]
        replies = [message for message in messages if message.get("id") == "external-request"]
        permission = next(message for message in replies if "result" in message)
        self.assertEqual(permission["result"]["outcome"]["outcome"], "cancelled")
        self.assertTrue(any("error" in message for message in replies))

    def test_context_uses_supplied_cwd_and_sdk_stdio_mcp_server(self):
        view = self.root / "frozen"
        view.mkdir()
        servers = [{"name": "clarity", "command": sys.executable,
                    "args": ["context_server.py", "--root", str(view)], "env": []}]
        result, stage = self.invoke("message_ids", cwd=view, mcp_servers=servers, allow_tools=True)
        self.assertEqual(result, {"accepted": True})
        messages = [json.loads(line) for line in self.capture.read_text().splitlines()]
        session = next(message for message in messages if message.get("method") == "session/new")
        self.assertEqual(session["params"]["cwd"], str(view.resolve()))
        self.assertEqual(session["params"]["mcpServers"], servers)
        self.assertEqual((stage / "instructions.txt").read_text(), _CONTEXT_INSTRUCTIONS)
        self.assertEqual((stage / "output.json").read_text(), '{"accepted":true}')
        events = [json.loads(line) for line in (stage / "events.jsonl").read_text().splitlines()]
        self.assertTrue(any(event.get("category") == "tool" for event in events))
        self.assertTrue(any(event.get("category") == "plan" for event in events))
        self.assertTrue(any(event["type"] == "answer/progress" and event["message_id"] == "progress"
                            for event in events))
        self.assertEqual(events[-1], {"type": "answer/final", "message_id": "final", "text": '{"accepted":true}'})

    def test_context_tool_boundary_groups_messages_without_ids(self):
        result, stage = self.invoke("pi_tools", cwd=self.root, allow_tools=True)
        self.assertEqual(result, {"accepted": True})
        self.assertEqual((stage / "output.json").read_text(), '{"accepted":true}')
        events = [json.loads(line) for line in (stage / "events.jsonl").read_text().splitlines()]
        self.assertTrue(any(event["type"] == "answer/progress" and event["text"] == "Inspecting related code."
                            for event in events))

    def test_sdk_compaction_notice_and_plan_updates_are_recorded_without_becoming_answers(self):
        result, stage = self.invoke("state_updates", cwd=self.root, allow_tools=True)
        self.assertEqual(result, {"accepted": True})
        events = [json.loads(line) for line in (stage / "events.jsonl").read_text().splitlines()]
        updates = {event["update"]["sessionUpdate"]: event for event in events if event["type"] == "session/update"}
        for kind, category in (("plan_update", "plan"), ("plan_removed", "plan"),
                               ("compaction_update", "compaction"), ("compaction_summary_chunk", "compaction"),
                               ("notice", "notice")):
            self.assertEqual(updates[kind]["category"], category)
        self.assertEqual(events[-1]["text"], '{"accepted":true}')
        with self.assertRaisesRegex(ModelFailure, "without a review answer"):
            self.invoke("state_updates_no_answer", cwd=self.root, allow_tools=True)

    def test_unrecognized_session_update_remains_a_protocol_violation(self):
        import asyncio
        from io import StringIO

        client = _ReviewClient(StringIO(), allow_tools=True)
        client.start_session("fixture", None)
        client.receiving = True
        update = SimpleNamespace(model_dump=lambda **kwargs: {"sessionUpdate": "unknown_execute_request"})
        asyncio.run(client.session_update("fixture", update))
        self.assertEqual(client.violation, "ACP agent emitted an unsupported review update")

    def test_context_does_not_choose_a_json_fragment_or_an_earlier_message(self):
        for mode in ("same_id", "unmarked_progress", "invalid_final", "tool_no_final", "duplicate", "nan", "array", "schema",
                     "markdown", "empty", "nontext", "other_session", "cancelled", "refusal", "provider_error"):
            with self.subTest(mode=mode), self.assertRaises(ModelFailure):
                self.invoke(mode, cwd=self.root, allow_tools=True)

    def test_context_keeps_host_permission_filesystem_and_terminal_requests_denied(self):
        for mode in ("permission", "read", "write", "terminal"):
            with self.subTest(mode=mode), self.assertRaises(ModelFailure):
                self.invoke(mode, cwd=self.root, allow_tools=True)

    def test_unknown_update_still_invalidates_review(self):
        import asyncio
        import io

        client = _ReviewClient(io.StringIO(), allow_tools=True)
        client.session_id = "transport-fixture"
        update = SimpleNamespace(model_dump=lambda **kwargs: {"sessionUpdate": "unknown_update"})
        asyncio.run(client.session_update("transport-fixture", update))
        self.assertEqual(client.violation, "ACP agent emitted an unsupported review update")

    def test_context_options_require_an_explicit_view_and_boolean_tool_choice(self):
        for options in ({"allow_tools": True}, {"allow_tools": 1}, {"mcp_servers": [{}]},
                        {"mcp_servers": "not a list"}, {"instructions": ""},
                        {"max_request_chars": 0}, {"max_request_chars": True}, {"max_request_chars": 1.5},
                        {"startup_metadata_path": []}, {"startup_metadata_path": ()},
                        {"startup_metadata_path": ("",)}, {"startup_metadata_path": (1,)}):
            with self.subTest(options=options), self.assertRaises(ValueError):
                AcpModel([sys.executable], **options)

    def test_declared_whole_startup_notification_is_separate_from_closed_answer(self):
        result, stage = self.invoke("banner_during_prompt", startup_metadata_path=("fixture", "startup"))
        self.assertEqual(result, {"accepted": True})
        self.assertEqual((stage / "output.json").read_text(), '{"accepted":true}')
        events = [json.loads(line) for line in (stage / "events.jsonl").read_text().splitlines()]
        startup = [event for event in events if event["type"] == "adapter/startup"]
        self.assertEqual(startup, [{"type": "adapter/startup", "session_id": "transport-fixture",
                                    "metadata_path": ["fixture", "startup"], "timing": "during_prompt"}])
        self.assertTrue(any(event.get("update", {}).get("content", {}).get("text") ==
                            "Synthetic adapter startup notice.\n" for event in events))

    def test_startup_metadata_is_opt_in_and_never_a_prefix_or_json_parser(self):
        with self.assertRaises(ModelFailure):
            self.invoke("banner_during_prompt")
        for mode in ("banner_missing_metadata", "banner_null_metadata", "banner_invalid_metadata", "banner_changed",
                     "banner_split", "banner_combined", "banner_duplicate", "banner_prefix", "banner_suffix",
                     "banner_answer_prefix", "banner_answer_suffix", "banner_message_id", "banner_only",
                     "banner_wrong_session", "banner_echo_after_early", "banner_bad_json", "banner_bad_schema",
                     "banner_refusal", "banner_max_tokens"):
            with self.subTest(mode=mode), self.assertRaises(ModelFailure):
                self.invoke(mode, startup_metadata_path=("fixture", "startup"))

    def test_early_startup_is_consumed_before_response_or_before_prompt(self):
        for mode, model in (("banner_before_response", None), ("banner_before_prompt", "fixture/default")):
            with self.subTest(mode=mode):
                result, stage = self.invoke(mode, model=model, startup_metadata_path=("fixture", "startup"))
                self.assertEqual(result, {"accepted": True})
                events = [json.loads(line) for line in (stage / "events.jsonl").read_text().splitlines()]
                notices = [event for event in events if event["type"] == "adapter/startup"]
                self.assertEqual(len(notices), 1)
                self.assertIn(notices[0]["timing"], {"before_session_response", "before_prompt"})

    def test_declared_startup_does_not_change_tool_or_answer_boundaries(self):
        result, stage = self.invoke("banner_with_tools", cwd=self.root, allow_tools=True,
                                    startup_metadata_path=("fixture", "startup"))
        self.assertEqual(result, {"accepted": True})
        self.assertEqual((stage / "output.json").read_text(), '{"accepted":true}')
        command = [sys.executable, str(self.server), "banner_with_tools", str(self.capture)]
        client = AcpModel(command, startup_metadata_path=("fixture", "startup"))
        with self.assertRaisesRegex(ModelFailure, "attempted a tool"):
            client.run("Closed stage", SCHEMA, self.root / "closed_banner_tools" / "attempt")

    def test_each_invocation_has_its_own_startup_consumption(self):
        command = [sys.executable, str(self.server), "banner_during_prompt", str(self.capture)]
        client = AcpModel(command, startup_metadata_path=("fixture", "startup"))
        for attempt in ("first", "second"):
            with self.subTest(attempt=attempt):
                self.assertEqual(client.run("Closed stage", SCHEMA, self.root / "private_session" / attempt),
                                 {"accepted": True})

    def test_feedback_reuses_native_session_and_keeps_turn_evidence_separate(self):
        feedback = "Read the missing frozen baseline body, then return the original response schema.\n"
        callback = Mock(return_value=feedback)
        result, stage = self.invoke_feedback(callback=callback)
        self.assertEqual(result, {"accepted": True})
        callback.assert_called_once_with('{"accepted":false}')
        messages = [json.loads(line) for line in self.capture.read_text().splitlines()]
        self.assertEqual([message.get("method") for message in messages],
                         ["initialize", "session/new", "session/prompt", "session/prompt"])
        prompts = self.captured_prompts()
        self.assertEqual([message["params"]["sessionId"] for message in prompts], ["feedback-session"] * 2)
        self.assertEqual(prompts[1]["params"]["prompt"], [{"type": "text", "text": feedback}])
        self.assertEqual((stage / "output.json").read_text(), '{"accepted":true}')
        self.assertEqual(json.loads((stage / "reply-receipt.json").read_text()), {
            "schema": 1, "raw_path": "output.json", "final_answer_index": 2,
            "feedback_index": None, "feedback_accepted": False})
        events = [json.loads(line) for line in (stage / "events.jsonl").read_text().splitlines()]
        self.assertEqual(sum(event["type"] == "adapter/startup" for event in events), 1)
        self.assertEqual([event["update"]["rawOutput"]["body"] for event in events
                          if event.get("category") == "tool"], ["source-body-1", "source-body-2"])
        self.assertIn({"type": "answer/provisional", "message_id": None, "text": '{"accepted":false}'}, events)
        self.assertIn({"type": "answer/feedback", "text": feedback}, events)
        self.assertEqual(events[-1], {"type": "answer/final", "message_id": None, "text": '{"accepted":true}'})

    def test_feedback_default_or_no_gap_keeps_a_single_turn(self):
        for mode, callback in (("success", None), ("no_gap", Mock(return_value=None)),
                               ("empty_feedback", Mock(return_value="")), ("blank_feedback", Mock(return_value=" \n"))):
            with self.subTest(mode=mode):
                result, stage = self.invoke_feedback(mode, callback=callback)
                self.assertEqual(result, {"accepted": False})
                if callback is not None:
                    callback.assert_called_once_with('{"accepted":false}')
                self.assertEqual(json.loads((stage / "reply-receipt.json").read_text()), {
                    "schema": 1, "raw_path": "output.json", "final_answer_index": 1,
                    "feedback_index": 1 if callback is not None else None,
                    "feedback_accepted": callback is not None})
        self.assertEqual(len(self.captured_prompts()), 4)

    def test_zero_feedback_budget_does_not_claim_callback_acceptance(self):
        """test_zero_feedback_budget_does_not_claim_callback_acceptance() 区分真实首答与未执行的反馈接收。"""
        callback = Mock(return_value=None)
        result, stage = self.invoke_feedback(callback=callback, max_feedback_turns=0)
        self.assertEqual(result, {"accepted": False})
        callback.assert_not_called()
        self.assertEqual(json.loads((stage / "reply-receipt.json").read_text()), {
            "schema": 1, "raw_path": "output.json", "final_answer_index": 1,
            "feedback_index": None, "feedback_accepted": False})

    def test_repeated_json_delivery_has_its_own_turn_and_preserves_final_raw_text(self):
        """test_repeated_json_delivery_has_its_own_turn_and_preserves_final_raw_text() 让同文与改排版重交都保留真实末答身份。"""
        first = '{"accepted":true}'
        for mode, final in (("same_reply", first),
                            ("same_json_reformatted", ' \n{\n  "accepted" : true\n}\n '),
                            ("same_json_crlf", ' \r\n{\r\n  "accepted" : true\r\n}\r\n ')):
            with self.subTest(mode=mode):
                callback = Mock(return_value="Return another complete reply with the same judgment.")
                result, stage = self.invoke_feedback(mode, callback=callback)
                self.assertEqual(result, json.loads(first))
                callback.assert_called_once_with(first)
                self.assertEqual((stage / "output.json").read_bytes(), final.encode("utf-8"))
                self.assertEqual(json.loads((stage / "reply-receipt.json").read_text()), {
                    "schema": 1, "raw_path": "output.json", "final_answer_index": 2,
                    "feedback_index": None, "feedback_accepted": False})
                events = [json.loads(line) for line in (stage / "events.jsonl").read_text().splitlines()]
                self.assertEqual([item["text"] for item in events if item["type"] == "answer/provisional"], [first])
                self.assertEqual(events[-1]["text"], final)

    def test_reused_client_does_not_assign_old_callback_identity_to_mocked_invoke(self):
        """test_reused_client_does_not_assign_old_callback_identity_to_mocked_invoke() 核对替代调用不能继承上次真实接收。"""
        self.server.write_text(FEEDBACK_SERVER)
        callback = Mock(return_value=None)
        command = [sys.executable, str(self.server), "closed_no_gap", str(self.capture)]
        client = AcpModel(command, startup_metadata_path=("fixture", "startup"), reply_feedback=callback)
        first = self.root / "reuse" / "first"
        client.run("A prompt", SCHEMA, first)
        self.assertTrue(json.loads((first / "reply-receipt.json").read_text())["feedback_accepted"])
        raw = '\n{ "accepted" : true }\n'
        second = self.root / "reuse" / "mocked"
        with patch.object(client, "_invoke", new=AsyncMock(return_value=raw)):
            self.assertEqual(client.run("A prompt", SCHEMA, second), {"accepted": True})
        self.assertEqual((second / "output.json").read_bytes(), raw.encode("utf-8"))
        self.assertEqual(json.loads((second / "reply-receipt.json").read_text()), {
            "schema": 1, "raw_path": "output.json", "final_answer_index": None,
            "feedback_index": None, "feedback_accepted": False})
        callback.assert_called_once()

    def test_tail_process_failure_does_not_publish_an_accepted_reply_receipt(self):
        """test_tail_process_failure_does_not_publish_an_accepted_reply_receipt() 核对已进入接收回调的答仍会被进程尾故障阻止交付。"""
        def accept(text):
            """accept() 在反馈确已接受后通知假服务失败退出，避免靠固定延时猜测故障先后。"""
            self.capture.with_suffix(".accepted").write_text("accepted")
            return None

        callback = Mock(side_effect=accept)
        with self.assertRaisesRegex(ModelFailure, "exited unsuccessfully"):
            self.invoke_feedback("exit_after_answer", callback=callback)
        callback.assert_called_once_with('{"accepted":false}')
        stage = self.root / "exit_after_answer" / "attempt"
        self.assertFalse((stage / "output.json").exists())
        self.assertFalse((stage / "reply-receipt.json").exists())

    def test_bounded_feedback_corrects_two_different_schema_errors_in_one_session(self):
        import jsonschema
        observed = []

        def feedback(text):
            value = json.loads(text)
            observed.append(value)
            try:
                jsonschema.validate(value, SCHEMA)
            except jsonschema.ValidationError as error:
                return "Correct only the response schema: " + error.message
            return None

        result, stage = self.invoke_feedback("schema_sequence", callback=feedback, max_feedback_turns=3)
        self.assertEqual(result, {"accepted": True})
        self.assertEqual(observed, [{"accepted": "yes"}, {}, {"accepted": True}])
        prompts = self.captured_prompts()
        self.assertEqual(len(prompts), 3)
        self.assertEqual({item["params"]["sessionId"] for item in prompts}, {"feedback-session"})
        requests = [json.loads(line) for line in self.capture.read_text().splitlines()]
        self.assertEqual(sum(item.get("method") == "initialize" for item in requests), 1)
        self.assertEqual(sum(item.get("method") == "session/new" for item in requests), 1)
        events = [json.loads(line) for line in (stage / "events.jsonl").read_text().splitlines()]
        self.assertEqual([item["text"] for item in events if item["type"] == "answer/provisional"],
                         ['{"accepted":"yes"}', '{}'])
        self.assertEqual(sum(item["type"] == "answer/feedback" for item in events), 2)
        self.assertEqual(sum(item["type"] == "adapter/startup" for item in events), 1)
        self.assertEqual(events[-1]["type"], "answer/final")
        self.assertEqual(json.loads((stage / "reply-receipt.json").read_text()), {
            "schema": 1, "raw_path": "output.json", "final_answer_index": 3,
            "feedback_index": 3, "feedback_accepted": True})

    def test_default_closed_feedback_still_stops_after_one_correction(self):
        callback = Mock(return_value="Correct the schema without changing the judgment.")
        with self.assertRaises(ModelFailure):
            self.invoke_feedback("schema_sequence", callback=callback, closed=True)
        self.assertEqual(len(self.captured_prompts()), 2)
        callback.assert_called_once_with('{"accepted":"yes"}')

    def test_configured_feedback_bound_keeps_the_fourth_invalid_reply_and_stops(self):
        callback = Mock(return_value="Correct the response schema only.")
        with self.assertRaises(ModelFailure) as raised:
            self.invoke_feedback("schema_forever", callback=callback, max_feedback_turns=3)
        # 最后一次不再调用反馈，但真正的ACP末答仍须给具体schema原因；不能靠新增第五次请求把失败藏掉。
        prefix = "ACP final output violates the response schema: "
        self.assertTrue(str(raised.exception).startswith(prefix))
        diagnostic = json.loads(str(raised.exception).removeprefix(prefix))
        self.assertEqual(diagnostic["path"], ["accepted"])
        self.assertEqual(diagnostic["constraint"], "type")
        self.assertEqual(diagnostic["expected"], "boolean")
        self.assertEqual(diagnostic["actual_type"], "str")
        self.assertEqual(len(self.captured_prompts()), 4)
        self.assertEqual(callback.call_count, 3)
        stage = self.root / "schema_forever/attempt"
        self.assertEqual((stage / "output.json").read_text(), '{"accepted":"yes"}')
        events = [json.loads(line) for line in (stage / "events.jsonl").read_text().splitlines()]
        self.assertEqual(sum(item["type"] == "answer/provisional" for item in events), 3)
        self.assertEqual(sum(item["type"] == "answer/feedback" for item in events), 3)

    def test_feedback_bound_rejects_invalid_counts_before_starting_an_agent(self):
        for value in (-1, True, 1.0, "3", None):
            with self.subTest(value=value), self.assertRaisesRegex(ValueError, "nonnegative integer"):
                AcpModel(["adapter"], max_feedback_turns=value)

    def test_feedback_may_correct_first_raw_format_but_final_format_stays_strict(self):
        callback = Mock(return_value="Return only the original schema JSON object.")
        result, _ = self.invoke_feedback("fenced_first", callback=callback)
        self.assertEqual(result, {"accepted": True})
        callback.assert_called_once_with('```json\n{"accepted":false}\n```')
        final_callback = Mock(return_value="A gap remains.")
        with self.assertRaises(ModelFailure):
            self.invoke_feedback("fenced_final", callback=final_callback)
        final_callback.assert_called_once_with('{"accepted":false}')
        self.assertEqual((self.root / "fenced_final" / "attempt" / "output.json").read_text(),
                         '```json\n{"accepted":true}\n```')
        self.assertEqual(json.loads((self.root / "fenced_final" / "attempt" / "reply-receipt.json").read_text()), {
            "schema": 1, "raw_path": "output.json", "final_answer_index": 2,
            "feedback_index": None, "feedback_accepted": False})
        self.assertEqual(len(self.captured_prompts()), 4)

    def test_feedback_does_not_reset_startup_consumption_or_allow_third_prompt(self):
        callback = Mock(return_value="Read the remaining source.")
        with self.assertRaises(ModelFailure):
            self.invoke_feedback("repeat_startup", callback=callback)
        callback.assert_called_once_with('{"accepted":false}')
        self.assertEqual(len(self.captured_prompts()), 2)

    def test_feedback_never_repairs_protocol_host_permission_or_stop_failures(self):
        modes = ("permission", "read", "write", "terminal", "refusal", "max_tokens", "cancelled",
                 "empty", "nontext", "other_session", "provider_error")
        for mode in modes:
            callback = Mock(return_value="Do not use for a failed turn.")
            with self.subTest(mode=mode), self.assertRaises(ModelFailure):
                self.invoke_feedback(mode, callback=callback)
            callback.assert_not_called()
        self.assertEqual(len(self.captured_prompts()), len(modes))
        callback = Mock(return_value="Read remaining source.")
        with self.assertRaisesRegex(ModelFailure, "requested tool permission"):
            self.invoke_feedback("second_permission", callback=callback)
        callback.assert_called_once()
        self.assertEqual(len(self.captured_prompts()), len(modes) + 2)

    def test_feedback_shares_the_original_total_timeout(self):
        callback = Mock(return_value="Read the missing source.")
        started = time.monotonic()
        with self.assertRaisesRegex(ModelFailure, "timed out"):
            self.invoke_feedback("total_timeout", callback=callback, timeout=0.75)
        self.assertLess(time.monotonic() - started, 2)
        callback.assert_called_once_with('{"accepted":false}')
        self.assertEqual(len(self.captured_prompts()), 2)

    def test_feedback_request_uses_the_same_character_cap_without_truncation(self):
        limit = 5000
        text = "验证" * (limit // 2)
        result, _ = self.invoke_feedback("at_cap", callback=lambda reply: text, max_request_chars=limit)
        self.assertEqual(result, {"accepted": True})
        self.assertEqual(self.captured_prompts()[1]["params"]["prompt"][0]["text"], text)
        with self.assertRaisesRegex(ModelFailure, f"contains {limit + 1} characters.*limit {limit}"):
            self.invoke_feedback("over_cap", callback=lambda reply: text + "x", max_request_chars=limit)
        self.assertEqual(len(self.captured_prompts()), 3)

    def test_feedback_callback_rejects_noncallable_or_nontext_results(self):
        for options in ({"reply_feedback": "invalid"},
                        {"reply_feedback": "invalid", "cwd": self.root, "allow_tools": True}):
            with self.subTest(options=options), self.assertRaises(ValueError):
                AcpModel([sys.executable], **options)
        with self.assertRaisesRegex(ModelFailure, "must be text or null"):
            self.invoke_feedback(callback=lambda text: 1)
        self.assertEqual(len(self.captured_prompts()), 1)

    def test_closed_feedback_reuses_session_without_granting_tools_or_host_capabilities(self):
        feedback = "Correct the response format using the same supplied materials."
        callback = Mock(return_value=feedback)
        result, stage = self.invoke_feedback("fenced_first", callback=callback, closed=True)
        self.assertEqual(result, {"accepted": True})
        callback.assert_called_once_with('```json\n{"accepted":false}\n```')
        requests = [json.loads(line) for line in self.capture.read_text().splitlines()]
        self.assertEqual([request.get("method") for request in requests],
                         ["initialize", "session/new", "session/prompt", "session/prompt"])
        capabilities = requests[0]["params"]["clientCapabilities"]
        self.assertFalse(capabilities.get("terminal", False))
        self.assertFalse(capabilities.get("fs", {}).get("readTextFile", False))
        self.assertFalse(capabilities.get("fs", {}).get("writeTextFile", False))
        self.assertEqual(requests[1]["params"]["mcpServers"], [])
        self.assertNotEqual(requests[1]["params"]["cwd"], str(self.root))
        prompts = self.captured_prompts()
        self.assertEqual([prompt["params"]["sessionId"] for prompt in prompts], ["feedback-session"] * 2)
        self.assertEqual(prompts[1]["params"]["prompt"], [{"type": "text", "text": feedback}])
        self.assertEqual((stage / "instructions.txt").read_text(), _INSTRUCTIONS)
        events = [json.loads(line) for line in (stage / "events.jsonl").read_text().splitlines()]
        self.assertEqual(sum(event["type"] == "answer/provisional" for event in events), 1)
        self.assertFalse(any(event.get("category") == "tool" for event in events))

    def test_closed_feedback_keeps_final_json_strict_and_stops_after_second_turn(self):
        for mode, final in (("fenced_final", '```json\n{"accepted":true}\n```'),
                            ("schema_final", '{"accepted":"yes"}')):
            before = len(self.captured_prompts()) if self.capture.exists() else 0
            callback = Mock(return_value="Return only the requested JSON object.")
            with self.subTest(mode=mode), self.assertRaises(ModelFailure):
                self.invoke_feedback(mode, callback=callback, closed=True)
            callback.assert_called_once_with('{"accepted":false}')
            self.assertEqual(len(self.captured_prompts()) - before, 2)
            self.assertEqual((self.root / ("closed_" + mode) / "attempt" / "output.json").read_text(), final)

    def test_closed_feedback_cannot_repair_permission_tool_or_incomplete_turns(self):
        for mode, turns in (("tool_first", 1), ("tool_second", 2), ("permission", 1),
                            ("second_permission", 2), ("read", 1), ("second_read", 2),
                            ("write", 1), ("second_write", 2), ("terminal", 1),
                            ("second_terminal", 2), ("refusal", 1), ("max_tokens", 1),
                            ("cancelled", 1), ("empty", 1), ("provider_error", 1)):
            before = len(self.captured_prompts()) if self.capture.exists() else 0
            callback = Mock(return_value="Correct the response format.")
            with self.subTest(mode=mode), self.assertRaises(ModelFailure):
                self.invoke_feedback(mode, callback=callback, closed=True)
            self.assertEqual(callback.call_count, turns - 1)
            self.assertEqual(len(self.captured_prompts()) - before, turns)

    def test_closed_feedback_uses_one_total_timeout_for_both_turns(self):
        callback = Mock(return_value="Correct the response format.")
        started = time.monotonic()
        with self.assertRaisesRegex(ModelFailure, "timed out"):
            self.invoke_feedback("total_timeout", callback=callback, timeout=0.75, closed=True)
        self.assertLess(time.monotonic() - started, 2)
        callback.assert_called_once_with('{"accepted":false}')
        self.assertEqual(len(self.captured_prompts()), 2)

    def test_custom_instructions_are_saved_and_sent(self):
        _, stage = self.invoke(instructions="Use the supplied frozen evidence.")
        self.assertEqual((stage / "instructions.txt").read_text(), "Use the supplied frozen evidence.")
        messages = [json.loads(line) for line in self.capture.read_text().splitlines()]
        self.assertIn("Use the supplied frozen evidence.", messages[-1]["params"]["prompt"][0]["text"])

    def test_request_character_limit_measures_full_wrapper_without_truncating_unicode(self):
        prompt = "验证" * 10
        instructions = "Explicit test instructions."
        expected = ("Review stage: capacity\n" + instructions + "\nResponse JSON Schema:\n" +
                    json.dumps(SCHEMA, ensure_ascii=False, allow_nan=False) + "\n\n" + prompt)
        command = [sys.executable, str(self.server), "success", str(self.capture)]
        client = AcpModel(command, instructions=instructions, max_request_chars=len(expected))
        self.assertEqual(client.run(prompt, SCHEMA, self.root / "capacity" / "exact"), {"accepted": True})
        messages = [json.loads(line) for line in self.capture.read_text().splitlines()]
        self.assertEqual(messages[-1]["params"]["prompt"][0]["text"], expected)
        self.assertGreater(len(expected.encode("utf-8")), len(expected))
        self.capture.unlink()
        limit = len(expected) - 1
        client = AcpModel(command, instructions=instructions, max_request_chars=limit)
        with self.assertRaisesRegex(ModelFailure, f"contains {len(expected)} characters.*limit {limit}"):
            client.run(prompt, SCHEMA, self.root / "capacity" / "over")
        self.assertFalse(self.capture.exists())

    def test_timeout_stops_the_adapter_and_its_child(self):
        started = time.monotonic()
        with self.assertRaisesRegex(ModelFailure, "timed out"):
            self.invoke("timeout", timeout=0.2)
        self.assertLess(time.monotonic() - started, 5)
        pid = int(self.capture.with_suffix(".pid").read_text())
        for _ in range(30):
            try:
                os.kill(pid, 0)
            except ProcessLookupError:
                break
            time.sleep(0.02)
        else:
            self.fail("Timed-out agent left its child running")

    def test_explicit_no_deadline_waits_for_the_same_adapter_result(self):
        started = time.monotonic()
        result, stage = self.invoke("slow_success", timeout=None)
        self.assertEqual(result, {"accepted": True})
        self.assertGreater(time.monotonic() - started, 0.25)
        self.assertEqual(json.loads((stage / "output.json").read_text()), result)

    def test_existing_artifacts_are_preserved_without_starting_agent(self):
        for name in ("output.json", "reply-receipt.json"):
            with self.subTest(name=name):
                stage = self.root / "occupied" / name
                stage.mkdir(parents=True)
                (stage / name).write_text("owner evidence")
                client = AcpModel([sys.executable, str(self.server), "success", str(self.capture)])
                with self.assertRaisesRegex(ModelFailure, "already exist"):
                    client.run("A prompt", SCHEMA, stage)
                self.assertEqual((stage / name).read_text(), "owner evidence")
        self.assertFalse(self.capture.exists())

    def test_cleanly_exited_adapter_is_not_signalled_again(self):
        import asyncio

        class Finished:
            returncode = 0

        with patch("acp_model.os.killpg", side_effect=PermissionError) as signal_group:
            asyncio.run(_stop_process(Finished()))
        signal_group.assert_not_called()


@unittest.skipUnless(AVAILABLE, "ACP client dependencies are not installed")
class AcpFinalDiagnosticTests(unittest.TestCase):
    """AcpFinalDiagnosticTests 核对通用客户端的最终schema诊断，以及真实执行器对该原因的持久化。

    只替换上游最终正文，真实run()仍写原答、严格解码并执行调用方schema；不调用真实Agent或重演完整反馈循环。
    完整反馈次数由上方确定性ACP服务测试另行核对，不能把这里的一次模拟声称为服务或会话恢复验收。
    """

    def setUp(self):
        """setUp() 为最终核验场景创建独立目录，每次调用另用新阶段，避免既有文件拒收遮住预期失败。"""
        temporary = tempfile.TemporaryDirectory(prefix="clarity-final-schema-")
        self.addCleanup(temporary.cleanup)
        self.root, self.attempt = Path(temporary.name), 0

    def invoke_final(self, value, schema, *, raw=None):
        """invoke_final() 以确定性正文替换一次上游调用，并保存实际交付文本供逐字节读盘核对。"""
        self.attempt += 1
        self.stage = self.root / str(self.attempt)
        text = json.dumps(value, ensure_ascii=False, allow_nan=False) if raw is None else raw
        self.final_text = text
        client = AcpModel(["unused-final-fixture"])
        with patch.object(AcpModel, "_invoke", new=AsyncMock(return_value=text)):
            return client.run("Check the supplied response schema.", schema, self.stage)

    def detail(self, error):
        """detail() 要求实际异常走具体最终拒收路径，再解码元数据，普通ModelFailure不能冒充通过。"""
        prefix = "ACP final output violates the response schema: "
        self.assertTrue(str(error).startswith(prefix), str(error))
        return json.loads(str(error).removeprefix(prefix))

    def test_final_field_limit_reports_actual_values_and_preserves_private_output(self):
        """test_final_field_limit_reports_actual_values_and_preserves_private_output() 复核2001/2000案例及拒收后的原答留存。

        先用合法边界2000通过，再仅加一个字符；诊断必须指出同一字段和真实约束，不能由输入本就有错造成假通过。
        schema实参保持不变；用含中文、缩进和尾部换行的最终文本逐字节核对output.json，不以JSON等价冒充文本未改写。
        """
        schema = {"type": "object", "properties": {"investigation": {"type": "object", "properties": {
            "focus": {"type": "string", "maxLength": 2000}}}}}
        valid = {"investigation": {"focus": "界" * 2000}}
        self.assertEqual(self.invoke_final(valid, schema), valid)
        candidate = {"investigation": {"focus": "界" * 2001}}
        original_schema = copy.deepcopy(schema)
        raw = json.dumps(candidate, ensure_ascii=False, indent=2) + "\n"
        with self.assertRaises(ModelFailure) as raised:
            self.invoke_final(candidate, schema, raw=raw)
        diagnostic = self.detail(raised.exception)
        self.assertEqual(diagnostic["path"], ["investigation", "focus"])
        self.assertEqual(diagnostic["constraint"], "maxLength")
        self.assertEqual(diagnostic["actual_type"], "str")
        self.assertEqual(diagnostic["actual_length"], 2001)
        self.assertEqual(diagnostic["expected"], 2000)
        self.assertEqual(schema, original_schema)
        self.assertEqual(json.loads((self.stage / "output.json").read_text()), candidate)
        self.assertEqual((self.stage / "output.json").read_bytes(), raw.encode("utf-8"))
        self.assertEqual((self.stage / "output.json").stat().st_mode & 0o777, 0o600)

    def test_supplied_material_schema_keeps_array_and_field_coordinates(self):
        """test_supplied_material_schema_keeps_array_and_field_coordinates() 用实际材料回包schema验证客户端没有写死代码调查字段。

        合法材料答复先通过，再仅破坏第一条coverage的reason类型，定位必须保留coverage、数组下标及reason。
        这验证结构诊断兼容材料入口，不声称材料语义或principles审查已经通过。
        """
        from material_check import response_schema
        schema = response_schema()
        candidate = {"snapshot_id": "fixture", "material_id": "example", "summary": "Checked.", "incomplete_reason": "",
                     "coverage": [{"unit_id": "u1", "material_line": 1, "material_quote": "example",
                                   "principle_line": 1, "principle_quote": "principle", "reason": "Checked."}], "findings": []}
        self.assertEqual(self.invoke_final(candidate, schema), candidate)
        candidate["coverage"][0]["reason"] = 7
        with self.assertRaises(ModelFailure) as raised:
            self.invoke_final(candidate, schema)
        diagnostic = self.detail(raised.exception)
        self.assertEqual(diagnostic["path"], ["coverage", 0, "reason"])
        self.assertEqual((diagnostic["constraint"], diagnostic["expected"], diagnostic["actual_type"]),
                         ("type", "string", "int"))

    def test_sensitive_values_and_unknown_names_do_not_enter_message_or_exception_chain(self):
        """test_sensitive_values_and_unknown_names_do_not_enter_message_or_exception_chain() 检查最终消息及完整异常链的敏感标记。

        类型、枚举、常量和未知键子项都会令jsonschema异常含原文；诊断只取安全元数据，既不能直接打印也不能隐式挂回该异常。
        原始回答按既有私有文件保留不是诊断泄露；这里另查输出内容，确认没有靠改写原答取得安全断言。
        """
        marker = "SYNTHETIC_SECRET_VALUE_"
        cases = [
            ("type", {"type": "object", "properties": {"choice": {"type": "boolean"}}}, {"choice": marker}),
            ("enum", {"type": "object", "properties": {"choice": {"enum": [marker + "expected"]}}}, {"choice": marker}),
            ("const", {"type": "object", "properties": {"choice": {"const": marker + "expected"}}}, {"choice": marker}),
            ("dynamic_key", {"type": "object", "additionalProperties": {"type": "integer"}},
             {marker + "\nunknown": marker}),
        ]
        for name, schema, candidate in cases:
            with self.subTest(case=name):
                with self.assertRaises(ModelFailure) as raised:
                    self.invoke_final(candidate, schema)
                error = raised.exception
                diagnostic = self.detail(error)
                self.assertNotIn(marker, str(error))
                self.assertEqual(len(str(error).splitlines()), 1)
                self.assertIsNone(error.__cause__)
                self.assertIsNone(error.__context__)
                self.assertNotIn(marker, "".join(traceback.format_exception(error)))
                self.assertEqual(json.loads((self.stage / "output.json").read_text()), candidate)
                self.assertEqual((self.stage / "output.json").read_bytes(), self.final_text.encode("utf-8"))
                if name == "dynamic_key":
                    self.assertEqual(diagnostic["path"], [{"property_index": 0, "name_length": len(marker + "\nunknown")}])

    def test_additional_properties_reports_known_metadata_without_repeating_validation(self):
        """test_additional_properties_reports_known_metadata_without_repeating_validation() 验证额外属性拒收仅使用已有元数据。

        一个授权键和十一个未授权键混合；对象总条数已知，但验证异常未结构化暴露错项清单，不能把总数当多余数。
        在真正验证完成后禁止诊断再次执行正则匹配，且敏感键名和值都不能进入消息。
        """
        marker = "SYNTHETIC_SECRET_VALUE_"
        schema = {"type": "object", "patternProperties": {"^allowed-": {"type": "integer"}}, "additionalProperties": False}
        self.assertEqual(self.invoke_final({"allowed-one": 1}, schema), {"allowed-one": 1})
        candidate = {"allowed-one": 1, **{marker + str(index): marker for index in range(11)}}
        from acp_model import _final_schema_failure

        def format_without_matching(error, value, schema):
            """format_without_matching() 只在诊断阶段禁止重复匹配，原始schema校验仍先正常执行。"""
            with patch("re.search", side_effect=AssertionError("Diagnostics must not repeat pattern matching.")):
                return _final_schema_failure(error, value, schema)

        with patch("acp_model._final_schema_failure", side_effect=format_without_matching):
            with self.assertRaises(ModelFailure) as raised:
                self.invoke_final(candidate, schema)
        diagnostic = self.detail(raised.exception)
        self.assertEqual(diagnostic["constraint"], "additionalProperties")
        self.assertEqual(diagnostic["actual_property_count"], 12)
        self.assertEqual(diagnostic["unexpected_fields_status"], "not_provided_by_validator")
        self.assertNotIn("unexpected_field_count", diagnostic)
        self.assertNotIn("unexpected_fields", diagnostic)
        self.assertNotIn(marker, str(raised.exception))

    def test_candidate_numeric_values_are_not_repeated_in_diagnostics(self):
        """test_candidate_numeric_values_are_not_repeated_in_diagnostics() 防止短数值通过显示预算进入拒收记录。

        通用客户端不知道数字是否是凭据或个人标识，不能因它是有限浮点数或64位内整数就认定可以输出。
        类型和违反的schema边界仍应准确，候选数值只留在原答，不进入消息、原因链或渲染异常。
        """
        for value in (1234567890123456, 731.125):
            with self.subTest(actual_type=type(value).__name__):
                schema = {"type": "object", "properties": {"amount": {"type": "number", "maximum": 1}}}
                with self.assertRaises(ModelFailure) as raised:
                    self.invoke_final({"amount": value}, schema)
                error = raised.exception
                diagnostic = self.detail(error)
                self.assertEqual((diagnostic["path"], diagnostic["constraint"], diagnostic["expected"]),
                                 (["amount"], "maximum", 1))
                self.assertEqual(diagnostic["actual_type"], type(value).__name__)
                self.assertNotIn("actual_value", diagnostic)
                self.assertNotIn(str(value), str(error))
                self.assertIsNone(error.__cause__)
                self.assertIsNone(error.__context__)
                self.assertNotIn(str(value), "".join(traceback.format_exception(error)))

    def test_actual_schema_branch_controls_whether_property_names_are_displayed(self):
        """test_actual_schema_branch_controls_whether_property_names_are_displayed() 验证同名根properties不能替实际分支背书。

        根properties许可config.mode，但allOf或引用分支通过动态键拒收mode的值；实际来源不明时两层都须按原对象序号定位。
        这样不能仅因碰巧找到同名字段，就把动态分支中的键标成已经核实的固定字段名。
        """
        static = {"config": {"type": "object", "properties": {"mode": {}}}}
        dynamic = {"properties": {"config": {"type": "object", "additionalProperties": {"type": "integer"}}}}
        schemas = [
            ("allOf", {"type": "object", "properties": static, "allOf": [dynamic]}),
            ("reference", {"type": "object", "properties": static, "$defs": {"dynamic": dynamic}, "$ref": "#/$defs/dynamic"}),
        ]
        for name, schema in schemas:
            with self.subTest(branch=name):
                with self.assertRaises(ModelFailure) as raised:
                    self.invoke_final({"config": {"mode": "invalid"}}, schema)
                diagnostic = self.detail(raised.exception)
                self.assertEqual(diagnostic["path"], [{"property_index": 0, "name_length": 6},
                                                      {"property_index": 0, "name_length": 4}])
                self.assertEqual((diagnostic["constraint"], diagnostic["expected"]), ("type", "integer"))

    def test_display_limits_do_not_change_required_numeric_or_deep_path_rejection(self):
        """test_display_limits_do_not_change_required_numeric_or_deep_path_rejection() 核对缺失项、数值及路径的显示预算。

        检查十二项schema要求的预览及省略数、实际字符串长度、schema数值边界，以及十八层路径的截断。
        候选数值不论大小都不回显，要求列表不能冒充缺项清单；本方法只核对拒收及诊断，不读取原答文件。
        原答留存由本类字段预算与敏感内容测试分别读盘验证，不能拿共享行为冒充本方法的断言。
        """
        required = ["r" * 200, *[f"field-{index}" for index in range(11)]]
        with self.assertRaises(ModelFailure) as raised:
            self.invoke_final({required[0]: "present", required[1]: "present"}, {"type": "object", "required": required})
        diagnostic = self.detail(raised.exception)
        self.assertEqual((diagnostic["required_field_count"], diagnostic["omitted_required_fields"]), (12, 4))
        self.assertEqual(diagnostic["required_fields"][0], {"required_index": 0, "name_length": 200})
        self.assertEqual(diagnostic["missing_fields_status"], "not_provided_by_validator")
        self.assertNotIn("missing_field_count", diagnostic)
        self.assertNotIn("r" * 200, str(raised.exception))
        huge = 1 << 256
        with self.assertRaises(ModelFailure) as raised:
            self.invoke_final({"text": "x"}, {"type": "object", "properties": {"text": {"minLength": huge}}})
        diagnostic = self.detail(raised.exception)
        self.assertEqual(diagnostic["actual_length"], 1)
        self.assertEqual(diagnostic["expected_omitted"], "numeric bound exceeds diagnostic display")
        with self.assertRaises(ModelFailure) as raised:
            self.invoke_final({"number": -huge}, {"type": "object", "properties": {"number": {"minimum": 1}}})
        diagnostic = self.detail(raised.exception)
        self.assertEqual(diagnostic["expected"], 1)
        self.assertIn("actual_value_omitted", diagnostic)
        self.assertNotIn(str(huge), str(raised.exception))
        value, schema = "invalid", {"type": "integer"}
        for depth in range(18):
            name = "n" * 200 if depth == 17 else f"field-{depth}"
            value, schema = {name: value}, {"type": "object", "properties": {name: schema}}
        with self.assertRaises(ModelFailure) as raised:
            self.invoke_final(value, schema)
        diagnostic = self.detail(raised.exception)
        self.assertEqual(len(diagnostic["path"]), 16)
        self.assertEqual(diagnostic["omitted_path_segments"], 2)
        self.assertEqual(diagnostic["path"][0], {"property_index": 0, "name_length": 200})

    def test_false_subschemas_mark_unavailable_coordinates_as_unknown(self):
        """test_false_subschemas_mark_unavailable_coordinates_as_unknown() 区分根对象位置与布尔false子schema漏报坐标。

        固定验证库会在False分支提前生成错误，直接属性可能报告空路径，嵌套属性也可能只报告父路径。
        保留报告前缀作线索，实际位置和未展示段数都标为未知，不把空前缀伪装成根对象失败或零缺口。
        """
        cases = [
            ("direct", {"properties": {"denied": False}}, {"denied": "value"}),
            ("nested", {"properties": {"config": {"properties": {"denied": False}}}}, {"config": {"denied": "value"}}),
            ("composite", {"allOf": [False]}, {"x": 1}),
        ]
        for name, schema, candidate in cases:
            with self.subTest(case=name):
                with self.assertRaises(ModelFailure) as raised:
                    self.invoke_final(candidate, schema)
                diagnostic = self.detail(raised.exception)
                self.assertEqual(diagnostic["constraint"], "false_schema")
                self.assertIsNone(diagnostic["path"])
                self.assertIsNone(diagnostic["omitted_path_segments"])
                self.assertEqual(diagnostic["path_status"], "unknown")
                self.assertIn("reported_path_preview", diagnostic)

    def test_property_name_failures_distinguish_the_key_from_its_containing_object(self):
        """test_property_name_failures_distinguish_the_key_from_its_containing_object() 区分键名长度/模式与对象值校验。

        propertyNames不把受检键加入实例路径；利用异常已有名字回查原对象序号，保留父路径，显式标明长度或类型描述键名。
        同名的普通propertyNames属性是反向对照，不能因路径里出现该文字就把值错误误判为键名错误。
        """
        marker = "SYNTHETIC_PRIVATE_KEY_"
        cases = [
            ("root", {"propertyNames": {"maxLength": 3}}, {marker: 1}, [], "maxLength"),
            ("nested", {"properties": {"config": {"propertyNames": {"pattern": "^[A-Z]+$"}}}},
             {"config": {marker: 1}}, ["config"], "pattern"),
            ("false", {"propertyNames": False}, {marker: 1}, [], "false_schema"),
        ]
        for name, schema, candidate, parent, constraint in cases:
            with self.subTest(case=name):
                with self.assertRaises(ModelFailure) as raised:
                    self.invoke_final(candidate, schema)
                diagnostic = self.detail(raised.exception)
                self.assertEqual(diagnostic["checked_subject"], "property_name")
                self.assertEqual(diagnostic["parent_path"], parent)
                self.assertEqual(diagnostic["path"], [*parent, {"property_index": 0, "name_length": len(marker)}])
                self.assertEqual(diagnostic["constraint"], constraint)
                self.assertEqual(diagnostic["actual_type"], "str")
                if name == "root":
                    self.assertEqual(diagnostic["actual_length"], len(marker))
                self.assertNotIn(marker, str(raised.exception))
                self.assertEqual(json.loads((self.stage / "output.json").read_text()), candidate)
                self.assertEqual((self.stage / "output.json").read_bytes(), self.final_text.encode("utf-8"))
        with self.assertRaises(ModelFailure) as raised:
            self.invoke_final({"propertyNames": "long"}, {"properties": {"propertyNames": {"maxLength": 3}}})
        diagnostic = self.detail(raised.exception)
        self.assertEqual(diagnostic["checked_subject"], "value")
        self.assertEqual(diagnostic["path"], ["propertyNames"])

    def test_other_failure_paths_are_not_reclassified_as_final_schema_rejection(self):
        """test_other_failure_paths_are_not_reclassified_as_final_schema_rejection() 区分候选schema拒收与解析、传输或schema定义故障。

        新诊断仅接最终validate(result)的ValidationError，不能把整个run()的通用兜底替换为schema失败。
        每个场景核对专用消息或保留的底层异常类型，并确认未调用诊断器，不能用同一句通用消息冒充原因检查。
        """
        with patch("acp_model._final_schema_failure") as formatter:
            with self.assertRaisesRegex(ModelFailure, "ACP final output must be a JSON object"):
                self.invoke_final([], {"type": "object"})
            with self.assertRaisesRegex(ModelFailure, "ACP invocation or structured answer failed") as raised:
                self.invoke_final(None, {"type": "object"}, raw="not json")
            self.assertIsInstance(raised.exception.__cause__, json.JSONDecodeError)
            with self.assertRaisesRegex(ModelFailure, "ACP invocation or structured answer failed") as raised:
                self.invoke_final({}, {"type": "not-a-schema-type"})
            import jsonschema
            self.assertIsInstance(raised.exception.__cause__, jsonschema.SchemaError)
            client = AcpModel(["unused-final-fixture"])
            with patch.object(AcpModel, "_invoke", new=AsyncMock(side_effect=ModelFailure("Synthetic transport failure"))):
                with self.assertRaisesRegex(ModelFailure, "Synthetic transport failure"):
                    client.run("A prompt", SCHEMA, self.root / "transport")
            formatter.assert_not_called()

    def test_worker_persists_the_specific_final_reason_without_candidate_content(self):
        """test_worker_persists_the_specific_final_reason_without_candidate_content() 让真实执行器保存客户端的具体拒收原因。

        两路首审都经真实run()拒收同一错误类型，再由execute()保存单路及整体interrupted记录；不能只检查内存异常。
        最小桥接只适配阶段调用参数，省略原生会话和工具；这不是完整模型传输或恢复验收，也不允许失败冒充clear。
        """
        import review_tasks as tasks
        from review_snapshot import freeze_snapshot
        repo = self.root / "repo"
        repo.mkdir()
        (repo / "app.py").write_text("value = 1\n")
        snapshot = freeze_snapshot(repo, self.root / "state", includes=["app.py"])
        directory = self.root / "state/tasks/final-schema"
        request = {"snapshot_id": "final-schema", "tree": snapshot.tree, "baseline_tree": snapshot.baseline_tree,
                   "snapshot_root": str(snapshot.root), "repository": {"worktree_root": str(repo)},
                   "rules": {"rules.md": {"text": "Check the selected source."}}, "responses": [], "config": {"reviewers": 2}}
        tasks.save(directory / "request.json", request)
        marker = "SYNTHETIC_SECRET_VALUE_"

        class FinalClient:
            """FinalClient 只把阶段接口转交真实通用客户端，调用正文由下方统一替换。"""
            def run(self, prompt, schema, stage, **options):
                """run() 忽略本测试不用的上下文选项，保留真实最终校验和异常传播。"""
                return AcpModel(["unused-final-fixture"]).run(prompt, schema, stage)

        with patch.object(AcpModel, "_invoke", new=AsyncMock(return_value=json.dumps({"snapshot_id": [marker]}))):
            result = tasks.execute(directory, client_factory=lambda config: FinalClient())
        saved = tasks.load(directory / "result.json")
        self.assertEqual(result["status"], "interrupted")
        self.assertEqual(saved["status"], "interrupted")
        self.assertNotIn(marker, json.dumps(saved))
        self.assertIn("ACP final output violates the response schema", saved["incomplete_reason"])
        self.assertEqual(set(saved["stages"]), {"reviewer-1", "reviewer-2"})
        for stage in saved["stages"].values():
            self.assertEqual(stage["status"], "interrupted")
            self.assertTrue(stage["reason"].startswith("ModelFailure: "))
            diagnostic = self.detail(ModelFailure(stage["reason"].removeprefix("ModelFailure: ")))
            self.assertEqual((diagnostic["path"], diagnostic["constraint"], diagnostic["actual_type"]),
                             (["snapshot_id"], "type", "list"))


if __name__ == "__main__":
    unittest.main()
