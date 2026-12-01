"""Confirm quickly that a fresh installation starts and both clients' hooks respond."""

import json
import shutil
import subprocess
import sys
import unittest

import test_overrides
import test_pm


class SmokeTests(unittest.TestCase):
    setUp = test_pm.HubTests.setUp
    registered_hook = test_overrides.OverrideTests.registered_hook

    def test_commands_return_json(self):
        for command in (["onboarding", "status"], ["action", "--catalog"]):
            with self.subTest(command=" ".join(command)):
                result = subprocess.run([sys.executable, str(self.root / "tools/pm.py"), *command],
                                        cwd=self.root, capture_output=True, text=True)
                self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
                self.assertIsInstance(json.loads(result.stdout), dict)

    def test_both_client_hooks_respond_and_deny_core_edits(self):
        core_edits = {
            "claude": {"tool_name": "Edit", "tool_input": {
                "file_path": str(self.root / "AGENTS.md"), "old_string": "oryx", "new_string": "x"}},
            "codex": {"tool_name": "apply_patch", "tool_input": {
                "input": "*** Begin Patch\n*** Update File: AGENTS.md\n@@\n+x\n*** End Patch"}},
        }
        for client in ("claude", "codex"):
            events = (("SessionStart", {"source": "startup"}),
                      ("UserPromptSubmit", {"prompt": "What should I work on next?"}),
                      ("PreToolUse", core_edits[client]))
            for event, fields in events:
                with self.subTest(client=client, event=event):
                    payload = {"hook_event_name": event, "cwd": str(self.root), "session_id": "smoke", **fields}
                    reply = self.registered_hook(client, self.root, payload)
                    self.assertEqual(reply.returncode, 0, reply.stderr)
                    output = json.loads(reply.stdout)["hookSpecificOutput"]
                    self.assertEqual(output["hookEventName"], event)
                    if event == "PreToolUse":
                        self.assertEqual(output["permissionDecision"], "deny")
                        self.assertIn("Core is read-only", output["permissionDecisionReason"])

    def test_plain_client_start_sets_up_studio_and_allows_the_sandboxed_shell(self):
        shutil.rmtree(self.work)
        setup = 'python3 tools/pm.py init-workspace --owner "Smoke PM" --delivery-system Linear'
        with test_overrides.direct_client():
            for client, command in (("claude", setup), ("codex", "python3 tools/pm.py onboarding status")):
                with self.subTest(client=client):
                    payload = {"hook_event_name": "PreToolUse", "cwd": str(self.root), "session_id": "smoke",
                               "tool_name": "Bash", "tool_input": {"command": command}}
                    reply = self.registered_hook(client, self.root, payload)
                    self.assertEqual(reply.returncode, 0, reply.stderr)
                    if command == setup:
                        self.assertIn("Initialised studio/", reply.stdout)
                    else:
                        self.assertEqual(json.loads(reply.stdout), {})
        self.assertTrue((self.work / ".oryx-approvals").is_dir())
