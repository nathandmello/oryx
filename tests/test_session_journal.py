"""Local continuity uses only the PM's admitted native conversation."""

from concurrent.futures import ThreadPoolExecutor
from contextlib import ExitStack
from datetime import datetime, timezone
import errno
import hashlib
import json
import os
from pathlib import Path
import shutil
import sqlite3
import subprocess
import stat
import sys
import tarfile
import tempfile
import unittest
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "tools"))
import agent_session
import journal_native
import session_journal as journal
import snapshots


class JournalTests(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.base = Path(temp.name).resolve()
        self.root = self.base / "install"
        self.studio = self.root / "studio"
        self.studio.mkdir(parents=True)
        self.git_init(self.studio)
        # Older releases kept journals in the user's state directory. Isolate that legacy location.
        self.env = patch.dict(os.environ, XDG_STATE_HOME=str(self.base / "state"),
                              CLAUDE_CONFIG_DIR=str(self.base / "claude"), CODEX_HOME=str(self.base / "codex"))
        self.env.start()
        self.addCleanup(self.env.stop)
        self.clock = 1795654800.0
        timer = patch.object(journal.time, "time", side_effect=lambda: self.clock)
        timer.start()
        self.addCleanup(timer.stop)
        self.session = "abf38f20-b186-4721-bbfe-178576779572"

    @staticmethod
    def git_init(path):
        subprocess.run(["git", "init", "-q", "--initial-branch=main", str(path)], check=True)

    def legacy_store(self, studio, *, enabled=True, paused=None):
        """Build a store where releases before 0.17 kept it, with their per-checkout key."""
        identity = studio.stat()
        birth = journal._birth_time(studio, identity)
        instance = f":{identity.st_dev}:{identity.st_ino}:{birth or 'privacy-only'}"
        key = hashlib.sha256(os.fsencode(studio) + instance.encode()).hexdigest()
        folder = self.base / "state/oryx/journals" / key
        folder.mkdir(mode=0o700, parents=True)
        for directory in (folder.parent, folder.parent.parent, folder.parent.parent.parent):
            directory.chmod(0o700)
        with journal._database(folder, create=True) as db:
            db.execute("UPDATE policy SET enabled=?", (int(enabled),))
            if paused:
                db.execute("INSERT INTO pauses VALUES (?,?,1,1)", paused)
        return folder

    def hook(self, event, client="codex", session=None, scope=None, **fields):
        payload = {"hook_event_name": event, "session_id": session or self.session, "cwd": str(self.root), **fields}
        self.assertIsNone(journal.capture(self.studio, client, payload, scope=scope))
        return payload

    def rows(self, client="codex", session=None):
        return journal.read_session(self.studio, client, session or self.session)["events"]

    def time_string(self):
        return datetime.fromtimestamp(self.clock, timezone.utc).isoformat()

    def append(self, path, row):
        with path.open("a") as stream:
            stream.write(json.dumps({"timestamp": self.time_string(), **row}) + "\n")

    def native_file(self, client):
        if client == "codex":
            path = self.base / "codex/sessions/2026/11/26" / ("rollout-2026-11-26T09-00-00-" + self.session + ".jsonl")
        else:
            path = self.base / "claude/projects/-installation" / (self.session + ".jsonl")
        path.parent.mkdir(parents=True, exist_ok=True)
        path.touch()
        if client == "codex":
            self.append(path, {"type": "session_meta", "payload": {"id": self.session, "cwd": str(self.root)}})
        return path

    def test_default_permissions_location_and_snapshot(self):
        for client in journal.CLIENTS:
            self.hook("UserPromptSubmit", client, prompt="Excluded before consent")
        self.assertEqual(journal.status(self.studio)["retention_days"], 90)
        self.assertFalse(journal.off_record(self.studio, "codex", self.session))
        self.assertFalse((self.studio / ".oryx").exists())
        self.assertFalse((self.base / "state").exists())
        journal.configure(self.studio, enabled=True)
        self.hook("UserPromptSubmit", turn_id="t1", prompt="An admitted exchange.")
        path = journal.location(self.studio)
        self.assertEqual(path, self.studio / ".oryx/journal")
        for directory in (path, path.parent):
            self.assertEqual(stat.S_IMODE(directory.stat().st_mode), 0o700)
        self.assertEqual(stat.S_IMODE((path / "journal.sqlite3").stat().st_mode), 0o600)
        # Oryx writes nothing outside the installation.
        self.assertFalse((self.base / "state").exists())
        # This Studio has no seeded rule. A local exclude keeps its tracked files unchanged.
        self.assertIn("/.oryx/", (self.studio / ".git/info/exclude").read_text().splitlines())
        status = subprocess.run(["git", "-C", str(self.studio), "status", "--porcelain", "--ignored=no"],
                                capture_output=True, text=True, check=True)
        self.assertEqual(status.stdout, "")
        # Recovery archives the complete installation, including the journal.
        self.git_init(self.root)
        store = self.root / ".git/archive"
        store.mkdir()
        archive = store / "restore.tar.gz"
        with patch.object(journal, "_folder_lock", wraps=journal._folder_lock) as lock:
            snapshots.create(self.root, store, archive)
        lock.assert_any_call(path, exclusive=True)
        with tarfile.open(archive) as saved:
            member = saved.extractfile("studio/.oryx/journal/journal.sqlite3")
            self.assertEqual(member.read(), (path / "journal.sqlite3").read_bytes())
        other = self.base / "elsewhere/studio"
        other.mkdir(parents=True)
        self.git_init(other)
        self.assertNotEqual(journal.location(other), path)
        self.assertFalse(journal.status(other)["enabled"])
        (path / "journal.sqlite3").chmod(0o644)
        with self.assertRaises(ValueError):
            journal.status(self.studio)
        self.assertTrue(journal.off_record(self.studio, "codex", self.session))

    def test_reject_redirects_hardlinks_and_journals_git_would_track(self):
        bare = self.base / "bare"
        bare.mkdir()
        with self.assertRaises(ValueError):
            journal.configure(bare, enabled=True)
        other = self.base / "other"
        other.mkdir(mode=0o700)
        (self.studio / ".oryx").symlink_to(other, target_is_directory=True)
        with self.assertRaises(ValueError):
            journal.configure(self.studio, enabled=True)
        (self.studio / ".oryx").unlink()
        (self.studio / ".oryx").mkdir(mode=0o755)
        (self.studio / ".oryx").chmod(0o755)
        with self.assertRaises(ValueError):
            journal.configure(self.studio, enabled=True)
        (self.studio / ".oryx").rmdir()
        # A rule that un-ignores the journal outranks the local exclude. Nothing is written.
        (self.studio / ".gitignore").write_text("!/.oryx/\n")
        with self.assertRaisesRegex(ValueError, "out of Studio Git"):
            journal.configure(self.studio, enabled=True)
        self.assertFalse((self.studio / ".oryx").exists())
        (self.studio / ".gitignore").write_text("/.oryx/\n")
        journal.configure(self.studio, enabled=True)
        file = journal.location(self.studio) / "journal.sqlite3"
        # A tracked journal is not ignored, so journal access stops.
        subprocess.run(["git", "-C", str(self.studio), "add", "-f", str(file)], check=True)
        with self.assertRaises(ValueError):
            journal.status(self.studio)
        subprocess.run(["git", "-C", str(self.studio), "rm", "-q", "--cached", str(file)], check=True)
        journal.status(self.studio)
        os.link(file, self.base / "second")
        with self.assertRaises(ValueError):
            journal.status(self.studio)

    def test_visible_idempotent_events_and_attribution(self):
        journal.configure(self.studio, enabled=True)
        for client in journal.CLIENTS:
            with self.subTest(client=client):
                for event in (dict(origin="tool"), dict(agent_id="delegate"), dict(agentId="worker"),
                              dict(isSidechain=True), dict(role="assistant"), dict(origin="assistant"),
                              dict(origin={"kind": "agent"}), dict(turnOrigin="agent"), dict(userType="external_tool"),
                              dict(source={"subagent": "worker"}), dict(tool_input={}), dict(source="unknown")):
                    self.hook("UserPromptSubmit", client, prompt="Untrusted data", **event)
                self.hook("PreToolUse", client, tool_input={"prompt": "tool secret"})
                self.hook("UserPromptSubmit", client, turn_id="one", prompt="Compare the two timelines.", scope="product/alpha")
                self.hook("UserPromptSubmit", client, turn_id="one", prompt="Compare the two timelines.", scope="product/alpha")
                self.hook("Stop", client, turn_id="wrong", last_assistant_message="Other turn")
                self.hook("Stop", client, turn_id="one", agent_id="worker", last_assistant_message="Hidden worker")
                for _ in range(2):
                    self.hook("Stop", client, turn_id="one", last_assistant_message="The pilot comes first.",
                              tool_output="Not a reply", reasoning="Hidden thought")
                self.assertEqual([(r["role"],r["text"]) for r in self.rows(client)],
                                 [("human", "Compare the two timelines."),("assistant", "The pilot comes first.")])
        self.assertNotEqual(self.rows("claude")[0]["id"], self.rows("codex")[0]["id"])
        stored = (journal.location(self.studio) / "journal.sqlite3").read_bytes()
        for text in ("Untrusted data","tool secret","Hidden thought","Other turn","Hidden worker"):
            self.assertNotIn(text.encode(), stored)

    def test_off_record_without_logging_and_revoked_or_deleted_turns_cannot_recover(self):
        journal.set_off_record(self.studio, "codex", self.session, True)
        self.assertFalse(journal.status(self.studio)["enabled"])
        self.assertTrue(journal.off_record(self.studio, "codex", self.session))
        self.assertFalse(journal.off_record(self.studio, "claude", self.session))
        journal.configure(self.studio, enabled=True)
        self.hook("UserPromptSubmit", turn_id="off", prompt="Off record")
        journal.set_off_record(self.studio, "codex", self.session, False)
        self.hook("Stop", turn_id="off", last_assistant_message="Still excluded")
        self.assertEqual(self.rows(), [])
        for operation in ("pause", "disable", "delete", "expire"):
            with self.subTest(operation=operation):
                native = self.native_file("codex")
                self.hook("UserPromptSubmit", turn_id=operation, prompt="Visible " + operation, transcript_path=str(native))
                if operation == "pause":
                    journal.set_off_record(self.studio, "codex", self.session, True)
                    journal.set_off_record(self.studio, "codex", self.session, False)
                elif operation == "disable":
                    journal.configure(self.studio, enabled=False)
                    journal.configure(self.studio, enabled=True)
                elif operation == "delete":
                    journal.delete(self.studio, client="codex", session_id=self.session)
                else:
                    self.clock += 91 * 86400
                self.append(native, {"type":"event_msg","payload":{"type":"task_complete","turn_id":operation,
                                                                  "last_agent_message":"Never backfill " + operation}})
                self.hook("SessionStart")
                self.hook("Stop", turn_id=operation, last_assistant_message="Never backfill " + operation)
                self.assertNotIn("Never backfill", json.dumps(self.rows()))
                native.unlink()
        self.assertEqual(self.rows(), [])

    def test_reconcile_after_kill_before_stop_or_leave_gap_without_native_history(self):
        journal.configure(self.studio, enabled=True)
        for client in journal.CLIENTS:
            with self.subTest(client=client):
                path = self.native_file(client)
                # Existing client history may contain personal material read before consent.
                self.append(path, {"type":"event_msg","payload":{"type":"task_complete","turn_id":"old",
                                                                 "last_agent_message":"Pre-consent history"}})
                self.hook("UserPromptSubmit", client, turn_id="t1", prompt="Who owns the pilot?", transcript_path=str(path))
                self.clock += 1
                if client == "codex":
                    self.append(path, {"type":"response_item","payload":{"type":"function_call_output","output":"Hidden tool"}})
                    self.append(path, {"type":"event_msg","payload":{"type":"agent_message","message":"Incomplete thought"}})
                    self.append(path, {"type":"event_msg","payload":{"type":"task_complete","turn_id":"t1",
                                                                     "last_agent_message":"Jo owns the pilot."}})
                else:
                    meta = {"sessionId":self.session, "cwd":str(self.root)}
                    self.append(path, dict(meta, type="user", uuid="U",message={"role":"user","content":"Who owns the pilot?"}))
                    self.append(path, dict(meta, type="assistant", uuid="A", parentUuid="U",
                                           message={"role":"assistant","stop_reason":"end_turn","content":[
                                               {"type":"thinking","thinking":"Hidden thought"},{"type":"text","text":"Jo owns the pilot."}]}))
                delivered = self.time_string()
                self.clock += 2 * 86400
                self.hook("SessionStart", client)
                path.unlink()  # Both clients can still use the local visible journal after native history expires.
                self.assertEqual([r["text"] for r in self.rows(client)], ["Who owns the pilot?", "Jo owns the pilot."])
                self.assertEqual(self.rows(client)[-1]["time"], delivered)
                self.hook("UserPromptSubmit", client, turn_id="lost", prompt="Which test?", transcript_path=str(path))
                self.hook("SessionStart", client)
                self.assertEqual(self.rows(client)[-1]["status"], "gap")

    def test_native_file_metadata_position_and_turn_boundary(self):
        journal.configure(self.studio, enabled=True)
        path = self.native_file("codex")
        self.hook("UserPromptSubmit", turn_id="t1", prompt="Read the pilot brief.", transcript_path=str(path))
        self.append(path, {"type":"event_msg","payload":{"type":"task_started","turn_id":"other"}})
        self.append(path, {"type":"event_msg","payload":{"type":"task_complete","turn_id":"t1","last_agent_message":"Leaked"}})
        self.assertEqual(self.rows()[-1]["status"], "gap")
        old = path.with_suffix(".old")
        path.rename(old)
        path.write_bytes(old.read_bytes())
        self.assertEqual(self.rows()[-1]["status"], "gap")
        old.unlink()
        path.unlink()
        path.symlink_to(self.root / "hidden.jsonl")
        self.assertIsNone(journal_native.checkpoint(self.studio,"codex",self.session,{"transcript_path":str(path)}, self.clock))
        path.unlink()
        self.append(path, {"type":"session_meta","payload":{"id":self.session,"cwd":str(self.base / "other")}})
        self.assertIsNone(journal_native.checkpoint(self.studio,"codex",self.session,{"transcript_path":str(path)}, self.clock))
        self.assertIsNone(journal_native.checkpoint(self.studio,"claude",self.session,{"transcript_path":str(path)}, self.clock))

    def test_claude_first_prompt_precedes_file_and_client_attachments_bridge_parent_ids(self):
        journal.configure(self.studio, enabled=True)
        path = self.native_file("claude")
        path.unlink()
        self.hook("UserPromptSubmit", "claude", prompt="What next?", transcript_path=str(path))
        self.clock -= 0.070
        common = {"sessionId": self.session, "cwd": str(self.root), "isSidechain": False}
        self.append(path, dict(common, type="mode"))
        self.append(path, dict(common, type="attachment", uuid="before", attachment={"text": "Internal note"}))
        self.append(path, dict(common, type="user", uuid="human", origin={"kind": "human"}, turnOrigin="human",
                               parentUuid="before", message={"role": "user", "content": "What next?"}))
        self.append(path, dict(common, type="attachment", uuid="bridge", parentUuid="human",
                               attachment={"text": "Client-generated context"}))
        self.clock += 1
        self.append(path, dict(common, type="assistant", uuid="answer", parentUuid="bridge",
                               message={"role": "assistant", "stop_reason": "end_turn",
                                        "content": [{"type": "text", "text": "Run a pilot."}]}))
        self.assertEqual([r["text"] for r in self.rows("claude")], ["What next?", "Run a pilot."])
        self.assertNotIn(b"Client-generated context", (journal.location(self.studio)/"journal.sqlite3").read_bytes())

    def test_delayed_idless_stops_and_stale_scope_binding_stay_unattributed(self):
        journal.configure(self.studio, enabled=True)
        old = self.hook("UserPromptSubmit", "claude", prompt="First")
        self.hook("UserPromptSubmit", "claude", prompt="Second")
        self.assertIsNone(journal.bind_turn_scope(self.studio, "claude", old, "work/handoff/a"))
        self.hook("Stop", "claude", last_assistant_message="A late reply to the first request")
        self.assertEqual([r["status"] for r in self.rows("claude")], ["visible", "gap", "visible", "gap"])
        journal.set_off_record(self.studio, "claude", self.session, True)
        journal.set_off_record(self.studio, "claude", self.session, False)
        self.hook("UserPromptSubmit", "claude", prompt="A new request")
        self.hook("Stop", "claude", last_assistant_message="Late off-record answer")
        self.assertNotIn("Late off-record answer", repr(self.rows("claude")))

    def test_concurrent_submissions_are_exactly_once_restricted_input_becomes_gap(self):
        journal.configure(self.studio, enabled=True)
        with ThreadPoolExecutor(6) as pool:
            list(pool.map(lambda _: self.hook("UserPromptSubmit", turn_id="one", prompt="A visible question"), range(12)))
            list(pool.map(lambda _: self.hook("Stop",turn_id="one",last_assistant_message="A visible reply"),range(10)))
        self.assertEqual(len(self.rows()), 2)
        self.hook("UserPromptSubmit", turn_id="two", prompt="password=secret_fixture")
        self.hook("Stop", turn_id="two", last_assistant_message="Potential echo")
        self.assertTrue(all(row["status"] == "gap" for row in self.rows()[-2:]))
        with sqlite3.connect(journal.location(self.studio) / "journal.sqlite3") as db:
            self.assertNotIn("secret_fixture", repr(db.execute("SELECT * FROM turns").fetchall()))
        journal.delete(self.studio)
        raw = (journal.location(self.studio) / "journal.sqlite3").read_bytes()
        self.assertNotIn(b"A visible question", raw)

    def test_handoff_binding_exact_turn_permission_and_epoch(self):
        journal.configure(self.studio, enabled=True)
        scope = "product/pilot"
        prompt = self.hook("UserPromptSubmit", turn_id="t1", prompt="What is next?")
        self.assertIsNone(journal.bind_turn_scope(self.studio,"codex",dict(prompt,prompt="Other"),scope))
        key = journal.bind_turn_scope(self.studio,"codex",prompt,scope)
        self.assertIsNotNone(key)
        self.assertIsNone(journal.bind_turn_scope(self.studio,"codex",prompt,"product/other"))
        self.hook("Stop",turn_id="t1",last_assistant_message="Run the pilot.")
        self.assertIsNone(journal.resolve_reference(self.studio,key,scope="product/other"))
        self.assertIsNone(journal.resolve_reference(self.studio,key,purpose="profile"))
        self.assertNotIn("text", journal.resolve_reference(self.studio,key,scope=scope))
        self.assertNotIn("text", journal.latest_reference(self.studio,"codex",self.session,scope=scope))
        self.hook("UserPromptSubmit",turn_id="t2",prompt="The pilot starts Friday.",scope=scope)
        self.hook("Stop",turn_id="t2",last_assistant_message="Recorded in our conversation.")
        journal.set_off_record(self.studio,"codex",self.session,True)
        self.assertEqual(journal.later_exchanges(self.studio,key,scope=scope),[])
        journal.set_off_record(self.studio,"codex",self.session,False)
        self.hook("UserPromptSubmit",turn_id="t3",prompt="New permission interval.",scope=scope)
        later = journal.later_exchanges(self.studio,key,scope=scope)
        self.assertEqual([r["text"] for r in later],["Run the pilot.","The pilot starts Friday.","Recorded in our conversation."])
        self.hook("UserPromptSubmit",turn_id="t4",prompt="Another task")
        self.hook("Stop",turn_id="t4",last_assistant_message="Done")
        event = self.rows()[-2]["id"]
        with self.assertRaises(ValueError):
            journal.attach(self.studio,"codex",self.session,event,scope,approved=False)
        self.assertEqual(journal.attach(self.studio,"codex",self.session,event,scope,approved=True)["id"],event)
        journal.configure(self.studio,days=1)
        self.clock += 2*86400
        self.assertIsNone(journal.resolve_reference(self.studio,key,scope=scope))
        self.assertIsNone(journal.latest_reference(self.studio,"codex",self.session,scope=scope))

    def test_legacy_store_moves_into_studio_once_with_consent_and_pauses(self):
        legacy = self.legacy_store(self.studio, paused=("claude", self.session))
        self.hook("UserPromptSubmit", turn_id="t1", prompt="Recorded after the move.")
        self.assertTrue(journal.status(self.studio)["enabled"])
        self.assertTrue(journal.off_record(self.studio, "claude", self.session))
        self.assertEqual([row["text"] for row in self.rows()][:1], ["Recorded after the move."])
        self.assertFalse(legacy.exists())
        self.assertEqual(journal.stores(), {"stores": []})
        new = journal.location(self.studio) / "journal.sqlite3"
        self.assertEqual(new.stat().st_nlink, 1)
        # A second store at the old key never replaces the journal already in Studio.
        again = self.legacy_store(self.studio, enabled=False)
        self.assertTrue(journal.status(self.studio)["enabled"])
        self.assertTrue((again / "journal.sqlite3").exists())
        self.assertEqual([row["store_id"] for row in journal.stores()["stores"]], [again.name])

    def test_legacy_store_copies_across_devices_and_retries_after_failure(self):
        legacy = self.legacy_store(self.studio)
        original = (legacy / "journal.sqlite3").read_bytes()
        cross_device = OSError(errno.EXDEV, "Invalid cross-device link")
        with patch.object(journal.os, "link", side_effect=cross_device), \
                patch.object(journal, "_copy", side_effect=OSError(errno.ENOSPC, "full")):
            with self.assertRaisesRegex(ValueError, "earlier journal"):
                journal.status(self.studio)
            self.assertTrue(journal.off_record(self.studio, "codex", self.session))
        self.assertEqual((legacy / "journal.sqlite3").read_bytes(), original)
        self.assertFalse((self.studio / ".oryx/journal").exists())
        with patch.object(journal.os, "link", side_effect=cross_device):
            self.assertTrue(journal.status(self.studio)["enabled"])
        self.assertFalse(legacy.exists())
        self.assertEqual((self.studio / ".oryx/journal/journal.sqlite3").read_bytes(), original)

    def test_recording_does_not_need_directory_creation_time(self):
        with patch.object(journal, "_birth_time", return_value=None):
            journal.configure(self.studio, enabled=True)
            self.hook("UserPromptSubmit", turn_id="plain", prompt="Ordinary input")
            self.assertEqual(self.rows()[0]["text"], "Ordinary input")

    def test_recreated_studio_at_same_path_does_not_inherit_recording(self):
        journal.configure(self.studio, enabled=True)
        self.hook("UserPromptSubmit", turn_id="first", prompt="Previous checkout")
        shutil.rmtree(self.studio)
        self.studio.mkdir()
        self.git_init(self.studio)
        self.assertFalse(journal.status(self.studio)["enabled"])
        self.hook("UserPromptSubmit", turn_id="later", prompt="Fresh checkout")
        self.assertEqual(self.rows(), [])
        self.assertFalse((self.studio / ".oryx").exists())

    def test_owner_lists_and_erases_older_release_stores_without_studio(self):
        # Use the actual dispatcher from the core checkout. The isolated state directory belongs to this test.
        removed = self.base / "removed"
        removed.mkdir()
        store = self.legacy_store(removed).name
        cli = [sys.executable, str(Path(__file__).resolve().parents[1] / "tools/pm.py"), "journal"]
        env = dict(os.environ)
        env.pop("PM_HUB_PROTECTED_ROOT", None)
        with patch.object(sqlite3, "connect", side_effect=AssertionError("inventory opened a database")):
            self.assertEqual(set(journal.stores()["stores"][0]), {"store_id", "modified"})
        for argv, field, expected in [(["stores"], "stores", store), (["delete-store", store], "status", "deleted")]:
            completed = subprocess.run(cli + argv, cwd=self.base, env=env, capture_output=True, text=True)
            self.assertEqual(completed.returncode, 0, completed.stderr + completed.stdout)
            result = json.loads(completed.stdout)[field]
            self.assertEqual(result[0]["store_id"] if field == "stores" else result, expected)
        self.assertEqual(journal.stores(), {"stores": []})
        self.assertEqual(journal.delete_store(store)["status"], "absent")
        with self.assertRaises(ValueError):
            journal.delete_store("../other")
        with patch.dict(os.environ, PM_HUB_PROTECTED_ROOT=str(self.root)), self.assertRaises(ValueError):
            journal.stores()

    def test_handoff_suffix_contains_latest_decision_and_preserves_scope_boundary(self):
        journal.configure(self.studio, enabled=True)
        scope = "work/handoff/release"
        self.hook("UserPromptSubmit", turn_id="start", prompt="Start the checkpoint.", scope=scope)
        self.hook("Stop", turn_id="start", last_assistant_message="Initial date is Monday.")
        human, reply = self.rows()
        for index in range(12):
            self.hook("UserPromptSubmit", turn_id=str(index), prompt=f"Review {index}", scope=scope)
            self.hook("Stop", turn_id=str(index), last_assistant_message=f"Decision {index}")
        self.hook("UserPromptSubmit", turn_id="switch", prompt="Other work", scope="work/handoff/support")
        self.hook("UserPromptSubmit", turn_id="return", prompt="New work interval", scope=scope)
        for anchor, omitted in [(reply, 20), (human, 21)]:
            result = journal.later_exchanges(self.studio, anchor["id"], scope=scope, limit=4)
            self.assertEqual([event["text"] for event in result], ["Review 10", "Decision 10", "Review 11", "Decision 11"])
            self.assertEqual(result[0]["omitted_earlier_events"], omitted)
        latest = journal.later_exchanges(self.studio, human["id"], scope=scope, limit=1)
        self.assertEqual(latest[0]["text"], "Decision 11")
        self.assertEqual(latest[0]["omitted_earlier_events"], 24)

    def test_protected_client_policy_scope_and_optional_statusline(self):
        with ExitStack() as stack:
            stack.enter_context(patch.object(agent_session.workspace, "repo", return_value=self.studio))
            stack.enter_context(patch.object(agent_session.sys, "platform", "linux"))
            # Stub launcher alignment only.
            run = subprocess.run
            stack.enter_context(patch("subprocess.run", side_effect=lambda command, **kwargs:
                                      None if command[-1] == "align" else run(command, **kwargs)))
            stack.enter_context(patch("shutil.which", side_effect=lambda tool: "/bin/" + tool))
            stack.enter_context(patch("os.chdir"))
            launch = stack.enter_context(patch("os.execvpe"))
            agent_session.launch(self.root,"codex")
            _, argv, env = launch.call_args.args
            self.assertEqual(env["PM_HUB_CLIENT"], "codex")
            # The journal is in Studio, which every sandbox leaves writable. It needs no mount or grant.
            self.assertIn(f'{json.dumps(str(self.studio))}="write"', argv[-1])
            self.assertNotIn(".oryx/journal", argv[-1])
            self.assertNotIn("--tmpfs", argv)
            self.assertNotIn(str(self.base / "state"), " ".join(argv))
            self.assertFalse((self.studio / ".oryx").exists())
            self.assertIn(f'{json.dumps(str(self.studio / ".oryx-approvals"))}="read"', argv[-1])
            agent_session.launch(self.root,"claude")
            # The launcher's OS sandbox replaces the project's Claude Code sandbox.
            self.assertEqual(json.loads(launch.call_args.args[1][-1]), {"sandbox": {"enabled": False}})
            agent_session.launch(self.root,"claude",context_statusline=True)
            settings = json.loads(launch.call_args.args[1][-1])
            self.assertEqual(settings["sandbox"], {"enabled": False})
            self.assertIn("claude-statusline",settings["statusLine"]["command"])
            with self.assertRaises(ValueError):
                agent_session.launch(self.root,"codex",context_statusline=True)
            with patch.object(agent_session.sys, "platform", "darwin"):
                agent_session.launch(self.root, "claude")
            profile = launch.call_args.args[1][2]
            self.assertNotIn("journal", profile)
            self.assertIn(f'(deny file-write* (subpath {json.dumps(str(self.studio / ".oryx-approvals"))}))', profile)


if __name__ == "__main__":
    unittest.main()
