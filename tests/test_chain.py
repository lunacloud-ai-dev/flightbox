"""Permissions, reasoning, links between events, and gaps that are shown as gaps."""

from __future__ import annotations

import json
import os
from pathlib import Path
from typing import Any
from unittest import mock

from helpers import FAKE_AWS_KEY, Case
from test_hooks import HookCase

from flightbox import hosts, install, ledger, programs, story

LATER = "2099-01-01T00:00:0{}Z"


def line(kind: str, at: int, **fields: Any) -> str:
    return json.dumps({"type": kind, "timestamp": LATER.format(at), **fields}) + "\n"


def reply(at: int, *content: dict[str, Any], key: str = "m1") -> str:
    message = {"id": key, "model": "claude-x", "content": list(content), "usage": {"output_tokens": 5}}
    return line("assistant", at, message=message)


def refusal(call: str, *, by_user: bool = True) -> str:
    block = {"type": "tool_result", "tool_use_id": call, "is_error": True, "content": "User rejected tool use"}
    extra = {"toolUseResult": "User rejected tool use", "toolDenialKind": "user-rejected"} if by_user else {}
    return line("user", 3, message={"content": [block]}, **extra)


class ChainCase(HookCase):
    def setUp(self) -> None:
        super().setUp()
        self.turn_on()

    def gaps(self, kind: str) -> list[tuple[str, str]]:
        return [(g["what"], g["cause"]) for rec in self.events(kind) for g in ledger.gaps_of(rec)]

    def begin(self) -> str:
        path = self.transcript("")
        self.claude_event("SessionStart", transcript_path=path)
        self.claude_event("UserPromptSubmit", prompt="fix it", prompt_id="p1", transcript_path=path)
        return path

    def call(self, name: str, call_id: str | None = "t1", command: str = "ls", **fields: Any) -> str:
        ids = {"tool_use_id": call_id} if call_id else {}
        return self.claude_event(
            name, prompt_id="p1", permission_mode="default", tool_name="Bash", tool_input={"command": command},
            **ids, **fields,
        )  # fmt: skip


class PermissionTests(ChainCase):
    def test_a_call_that_ran_after_a_request_is_inferred_never_approved(self) -> None:
        self.begin()
        self.call("PreToolUse")
        self.call("PermissionRequest", None)
        self.call("PostToolUse", tool_response="ok", duration_ms=12)
        request, result = self.events("permission_request")[0], self.events("tool_post")[0]
        self.assertEqual(request["meta"]["call_id"], "t1")
        self.assertEqual(request["meta"]["links"], {"prompt": "recorded", "call": "inferred"})
        self.assertEqual(request["meta"]["permission_mode"], "default")
        self.assertEqual(request["payload"]["tool_input"], {"command": "ls"})
        self.assertEqual(result["meta"]["links"]["call"], "recorded")
        self.assertEqual(result["payload"]["duration_ms"], 12)
        self.assertEqual(result["payload"]["permission"]["outcome"], "let through")
        self.assertIn(("who allowed this tool call", "not_reported"), self.gaps("tool_post"))
        self.assertNotIn("approved", self.stored())

    def test_a_call_without_a_request_says_nothing_about_permission(self) -> None:
        self.begin()
        self.call("PreToolUse")
        self.call("PostToolUse", tool_response="ok")
        self.assertNotIn("permission", self.events("tool_post")[0]["payload"])

    def test_permission_hooks_never_answer(self) -> None:
        self.turn_on(fail_closed=True)
        for broken in (False, True):
            failure = mock.patch("flightbox.ledger.append_event", side_effect=OSError("disk full"))
            with failure if broken else mock.patch.dict(os.environ):
                self.assertEqual(self.call("PermissionRequest", None), "")
                self.assertEqual(self.call("PermissionDenied", reason="unsafe"), "")
                args = {"toolName": "bash", "toolArgs": json.dumps({"command": "ls"})}
                self.assertEqual(self.copilot_event("permissionRequest", **args), "")
        for host in ("claude", "copilot"):
            for kind in ("permission_request", "permission_decision"):
                self.assertIsNone(hosts.deny_response(host, kind, "x"))

    def test_the_users_refusal_comes_from_the_transcript(self) -> None:
        path = self.begin()
        self.call("PreToolUse")
        self.call("PermissionRequest", None)
        self.transcript(reply(2, {"type": "tool_use", "id": "t1", "name": "Bash"}), refusal("t1"))
        self.claude_event("Stop", prompt_id="p1", transcript_path=path)
        found = self.events("permission_decision")[0]
        self.assertEqual((found["payload"]["decision"], found["payload"]["decided_by"]), ("denied", "user"))
        self.assertEqual((found["actor"], found["meta"]["call_id"]), ("user", "t1"))
        self.assertEqual(self.events("tool_unfinished"), [], "the refusal explains the missing result")

    def test_tool_output_cannot_fake_a_refusal(self) -> None:
        path = self.begin()
        self.transcript(refusal("t1", by_user=False))
        self.claude_event("Stop", prompt_id="p1", transcript_path=path)
        self.assertEqual(self.events("permission_decision"), [])

    def test_auto_mode_denial(self) -> None:
        self.begin()
        self.call("PreToolUse")
        self.call("PermissionDenied", reason="touches production")
        self.claude_event("SessionEnd")
        payload = self.events("permission_decision")[0]["payload"]
        self.assertEqual((payload["decided_by"], payload["reason"]), ("auto mode", "touches production"))
        self.assertEqual(self.events("tool_unfinished"), [])

    def test_copilot_decisions(self) -> None:
        folder = self.copilot / "session-state" / "c1"
        path = self.transcript(folder=folder)
        self.copilot_event("sessionStart")
        self.copilot_event("userPromptSubmitted", prompt="go")
        rows = [
            ("approved", "human_response", "allowed", "user"),
            ("denied-by-rules", None, "denied", "rule"),
            ("something-new", None, "not reported", "not reported"),
        ]
        for label, source, _, _ in rows:
            data = {"requestId": label, "toolCallId": f"c-{label}", "result": {"kind": label}, "decisionSource": source}
            self.transcript(line("permission.completed", 1, data=data), folder=folder)
        self.transcript(line("session.permissions_changed", 2, id="x", data={"mode": "all"}), folder=folder)
        self.copilot_event("agentStop", transcriptPath=path)
        found = [(e["payload"]["decision"], e["payload"]["decided_by"]) for e in self.events("permission_decision")]
        self.assertEqual(found, [(d, by) for _, _, d, by in rows])
        self.assertIn(("decision", "not_reported"), self.gaps("permission_decision"))
        self.assertEqual(self.events("permission_mode")[0]["payload"]["to_mode"], "all")

    def test_user_answers_and_settings_changes(self) -> None:
        self.begin()
        self.claude_event("ElicitationResult", mcp_server_name="db", action="accept", content={"env": "test"})
        self.claude_event("ConfigChange", source="user_settings", file_path="/x/settings.json")
        self.assertEqual(self.events("user_answer")[0]["payload"]["answer"], {"env": "test"})
        self.assertEqual(self.events("host_config_changed")[0]["payload"]["source"], "user_settings")


class GapTests(ChainCase):
    def test_reasoning_kept_withheld_or_absent(self) -> None:
        path = self.begin()
        self.transcript(
            reply(1, {"type": "thinking", "thinking": f"try {FAKE_AWS_KEY} first"}, key="a"),
            reply(2, {"type": "thinking", "thinking": "", "signature": "s"}, key="b"),
            reply(3, {"type": "text", "text": "done"}, key="c"),
        )
        self.claude_event("Stop", prompt_id="p1", transcript_path=path)
        kept, withheld, absent = self.events("assistant_turn")
        self.assertIn("first", kept["payload"]["reasoning"])
        self.assertEqual(kept["payload"]["reasoning_form"], "summary")
        self.assertNotIn(FAKE_AWS_KEY, self.stored())
        self.assertEqual(ledger.gaps_of(kept), [])
        self.assertEqual(ledger.gaps_of(withheld), [{"what": "reasoning", "cause": "withheld_by_host"}])
        self.assertEqual(ledger.gaps_of(absent), [{"what": "reasoning", "cause": "none_reported"}])

    def test_calls_without_a_start_or_a_result(self) -> None:
        self.begin()
        self.call("PostToolUse", "t0", tool_response="ok")
        self.call("PreToolUse", "t1")
        self.claude_event("PreToolUse", tool_name="Read", tool_input={}, tool_use_id="t2", agent_id="a1")
        self.claude_event("Stop", prompt_id="p1")
        self.assertIn(("start of this tool call", "not_reported"), self.gaps("tool_post"))
        self.assertEqual([e["meta"]["call_id"] for e in self.events("tool_unfinished")], ["t1"])
        self.assertIn(("replies, reasoning and tokens of this turn", "not_provided"), self.gaps("turn_stop"))
        self.claude_event("SessionEnd")
        self.assertEqual([e["meta"]["call_id"] for e in self.events("tool_unfinished")], ["t1", "t2"])

    def test_an_interrupted_turn_is_closed_under_its_own_prompt(self) -> None:
        path = self.begin()
        self.call("PreToolUse")
        self.claude_event("UserPromptSubmit", prompt="stop", prompt_id="p2", transcript_path=path)
        self.assertEqual(self.events("tool_unfinished")[0]["meta"]["prompt_id"], "p1")
        self.assertEqual(self.events("user_prompt")[-1]["meta"]["prompt_id"], "p2")

    def test_cut_text_recording_off_and_a_late_start(self) -> None:
        self.call("PostToolUse", tool_response="x" * 50_000)
        self.assertIn(("rest of tool_output", "cut_at_limit"), self.gaps("tool_post"))
        self.assertIn(("earlier events of this session", "recording_off"), self.gaps("coverage"))
        self.call("PreToolUse", "t5")
        self.assertEqual(len(self.events("coverage")), 1, "once per session")
        self.ok("off")
        self.ok("on")
        self.assertIn(("everything since recording was paused", "recording_off"), self.gaps("recording_resumed"))
        self.call("PreToolUse", "t6")
        self.assertEqual(len(self.events("coverage")), 2, "again after a pause")

    def test_minimal_preset_names_what_it_leaves_out(self) -> None:
        self.turn_on(preset="minimal")
        self.begin()
        self.assertIn(("text", "left_out_by_setting"), self.gaps("user_prompt"))

    def test_what_a_host_does_not_provide_is_a_gap(self) -> None:
        payload = {"hook_event_name": "UserPromptSubmit", "session_id": "v1", "prompt": "hi", "timestamp": "2099"}
        self.send("copilot", payload, "userPromptSubmitted")
        self.assertIn(("reasoning", "not_provided"), self.gaps("coverage"))
        self.assertIn(("permission requests", "not_provided"), self.gaps("coverage"))

    def test_gaps_are_covered_by_the_chain_and_shown(self) -> None:
        self.begin()
        self.call("PreToolUse")
        self.claude_event("SessionEnd")
        self.assertIn("tool result: the host did not report it", self.ok("status"))
        for mode in ("full", "proof-only"):
            out = self.root / f"{mode}.zip"
            self.ok("bundle", "--mode", mode, "--no-sign", "-o", str(out))
            self.ok("verify-bundle", str(out))
        for fmt in ("md", "html"):
            path = self.root / f"r.{fmt}"
            path.write_text(self.ok("report", "--format", fmt), encoding="utf-8")
            self.assertIn("tool result: the host did not report it", path.read_text(encoding="utf-8").replace("\\", ""))
        for segment in self.home.rglob("*.jsonl"):
            text = segment.read_text(encoding="utf-8")
            if '"tool result"' in text:
                segment.write_text(text.replace('"tool result"', '"tool resulT"'), encoding="utf-8")
        self.assertNotEqual(self.cli("verify")[0], 0)


class TraceTests(ChainCase):
    def test_from_prompt_to_file_change(self) -> None:
        path = self.begin()
        target = self.repo / "main.py"
        edit = {"tool_name": "Edit", "tool_use_id": "t1", "prompt_id": "p1", "tool_input": {"file_path": str(target)}}
        self.claude_event("PreToolUse", **edit)
        self.claude_event("PermissionRequest", **{k: v for k, v in edit.items() if k != "tool_use_id"})
        target.write_text("x = 2\n", encoding="utf-8")
        self.claude_event("PostToolUse", **edit, tool_response="ok")
        thinking = {"type": "thinking", "thinking": "the constant is wrong"}
        self.transcript(reply(1, thinking, {"type": "tool_use", "id": "t1", "name": "Edit"}))
        self.claude_event("Stop", prompt_id="p1", transcript_path=path)
        self.claude_event("UserPromptSubmit", prompt="another one", prompt_id="p2")

        out = self.ok("trace", "s1", "--full")
        order = ["PROMPT fix it", "REASONING (summary) the constant is wrong", "CALL Edit", "permission needed",
                 "result: ok", "permission let through [inferred", "file changed", "PROMPT another one"]  # fmt: skip
        places = [out.find(text) for text in order]
        self.assertNotIn(-1, places, out)
        self.assertEqual(places, sorted(places), out)
        self.assertNotIn("not linked to a reply", out)
        seq = str(self.events("tool_post")[0]["seq"])
        around = self.ok("trace", "--event", seq)
        self.assertIn(f">#{seq}", around)
        self.assertNotIn("another one", around)
        self.assertTrue(json.loads(self.ok("trace", "s1", "--json")))

    def test_parallel_calls_keep_their_own_results(self) -> None:
        self.copilot_event("userPromptSubmitted", prompt="go")
        for name in ("preToolUse", "postToolUse"):
            for command in ("one", "two"):
                args = {"toolName": "bash", "toolArgs": json.dumps({"command": command})}
                result = {"resultType": "success", "textResultForLlm": command}
                self.copilot_event(name, **args, **({"toolResult": result} if name == "postToolUse" else {}))
        calls = {e["payload"]["tool_input"]["command"]: e["meta"]["call_id"] for e in self.events("tool_pre")}
        results = {e["payload"]["tool_input"]["command"]: e["meta"]["call_id"] for e in self.events("tool_post")}
        self.assertEqual(calls, results)
        self.assertEqual(len(set(calls.values())), 2)
        self.assertIn("[inferred link]", self.ok("trace", "c1"))

    def test_odd_records_do_not_break_it(self) -> None:
        odd = [
            {"seq": 1, "kind": k, "meta": m, "payload": None} for k in ("tool_post", "x") for m in (None, {"gaps": 3})
        ]
        self.assertTrue(story.tell(odd))


class NewerHookTests(Case):
    def test_old_claude_code_gets_only_events_it_knows(self) -> None:
        # An unknown event makes older versions ignore the whole settings file.
        for version, present, absent in (
            (None, "PreToolUse", "PermissionRequest"),
            ((2, 0, 44), "SubagentStart", "PermissionRequest"),
            ((2, 1, 88), "PermissionRequest", "PermissionDenied"),
            ((2, 1, 358), "PermissionDenied", None),
        ):
            with self.subTest(version), mock.patch("flightbox.install.claude_version", return_value=version):
                install.add_hooks("claude")
                hooks = json.loads((self.claude / "settings.json").read_text(encoding="utf-8"))["hooks"]
                self.assertIn(present, hooks)
                self.assertNotIn(absent, hooks)
        self.assertEqual(install.missing_newer_events(), [])


class ProgramTests(Case):
    def test_programs_in_the_current_folder_are_not_used(self) -> None:
        ending = ".exe" if os.name == "nt" else ""
        for folder in ("project", "bin"):
            path = self.root / folder / f"tool{ending}"
            path.parent.mkdir()
            path.write_text("", encoding="utf-8")
            path.chmod(0o755)
        before = Path.cwd()
        os.chdir(self.root / "project")
        try:
            with mock.patch.dict(os.environ, {"PATH": os.pathsep.join([".", ""])}):
                self.assertIsNone(programs.find("tool"))
            with mock.patch.dict(os.environ, {"PATH": os.pathsep.join([".", str(self.root / "bin")])}):
                self.assertEqual(Path(programs.find("tool") or "").parent, self.root / "bin")
        finally:
            os.chdir(before)
