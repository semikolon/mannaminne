"""Who typed a line in a Claude Code transcript, for `said` and `session` (2026-12-11).

Every row below is copied from a real transcript line of December 2026 with its keys and nesting
kept; the words, ids and paths are replaced, since this repository is public. Kinds covered:
- a message sent while the assistant worked (an attachment of type `queued_command`), as text and
  as a list holding a picture, and a background task's report stored the same way;
- a reply that opens with the app's `<!-- reply N -->` marker and quotes Claude with `>` lines;
- the app's own "Try again", a program's prompt (`entrypoint` sdk-ts), an older slash command;
- Fyr's chat: its keepwarm line, a heartbeat, his message with what Fyr adds for the model, and a
  message a Claude Code session typed into the window through the app's test port, next to the
  tool call in the session that typed it.
"""

import json
import os
import shutil
import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
import mannaminne as m  # noqa: E402

DESKTOP = {"userType": "external", "entrypoint": "claude-desktop", "cwd": "/Users/someone/Projects/app",
           "sessionId": "11111111-1111-4111-8111-111111111111", "version": "2.1.328", "gitBranch": "master"}

QUEUED_REPLY = {
    "parentUuid": "b78ad08e-0000-4000-8000-000000000001", "isSidechain": False,
    "attachment": {"type": "queued_command",
                   "prompt": "<!-- reply 1 -->\n> The release build has no test port, so a session cannot press its buttons.\n\n"
                             "Then keep the debug build as the installed one while I am its only user.",
                   "source_uuid": "529eaf2b-0000-4000-8000-000000000002",
                   "delivery_id": "e13bf750-0000-4000-8000-000000000003",
                   "commandMode": "prompt", "origin": {"kind": "human"},
                   "timestamp": "2026-11-23T10:13:25.060Z", "humanTurn": True},
    "type": "attachment", "uuid": "f2107509-0000-4000-8000-000000000004", "timestamp": "2026-11-23T10:13:25.060Z",
    "rendered": [{"content": "<system-reminder>\nThe user sent a new message while you were working:\n<!-- reply 1 -->"}],
    "renderedRole": "system", **DESKTOP}

QUEUED_PICTURE = {
    "parentUuid": "d2f4e6c4-0000-4000-8000-000000000005", "isSidechain": False,
    "attachment": {"type": "queued_command",
                   "prompt": [{"type": "image", "source": {"type": "base64", "media_type": "image/webp", "data": "UklGRmbG"}},
                              {"type": "text", "text": "As long as I can't miss something that's late."}],
                   "source_uuid": "7cf355aa-0000-4000-8000-000000000006",
                   "delivery_id": "15ebfa5d-0000-4000-8000-000000000007",
                   "commandMode": "prompt", "origin": {"kind": "human"},
                   "timestamp": "2026-11-23T10:21:17.336Z", "humanTurn": True},
    "type": "attachment", "uuid": "ae1be86e-0000-4000-8000-000000000008", "timestamp": "2026-11-23T10:21:17.336Z",
    "renderedRole": "system", **DESKTOP}

QUEUED_TASK_REPORT = {
    "parentUuid": "5060792e-0000-4000-8000-000000000009", "isSidechain": False,
    "attachment": {"type": "queued_command",
                   "prompt": "<task-notification>\n<task-id>bk5ygjmqs</task-id>\n<status>completed</status>\n"
                             "<summary>Background command \"Build the app\" completed (exit code 0)</summary>\n</task-notification>",
                   "source_uuid": "00357eb6-0000-4000-8000-00000000000a",
                   "delivery_id": "13a894ff-0000-4000-8000-00000000000b",
                   "commandMode": "task-notification",
                   "origin": {"kind": "task-notification", "producer": "session-task"},
                   "runId": "0mwt8h91i-b5eb8aad", "timestamp": "2026-11-23T12:21:00.861Z"},
    "type": "attachment", "uuid": "730dca09-0000-4000-8000-00000000000c", "timestamp": "2026-11-23T12:21:00.861Z",
    "renderedRole": "system", **DESKTOP}

REPLY_LINE = {
    "parentUuid": "0aaf6392-0000-4000-8000-00000000000d", "isSidechain": False,
    "promptId": "98874fb9-0000-4000-8000-00000000000e", "type": "user",
    "message": {"role": "user",
                "content": "<!-- reply 3 -->\n> Upstream is 499 commits past the fork's base.\n> It now has a provider setting.\n\n"
                           "Rebase onto it then, and run the tests first:\n\n```\n> npm test\n```"},
    "uuid": "16d70680-0000-4000-8000-00000000000f", "timestamp": "2026-11-23T11:38:02.693Z",
    "permissionMode": "auto", "origin": {"kind": "human"}, "promptSource": "sdk", "turnOrigin": "human",
    "turnPosition": {"promptIndex": 3, "turnIndex": 3}, "clientPlatform": "desktop_app", **DESKTOP}

PICTURE_REPLY_LINE = {
    "parentUuid": "82606482-0000-4000-8000-000000000010", "isSidechain": False,
    "promptId": "f2997eb9-0000-4000-8000-000000000011", "type": "user",
    "message": {"role": "user", "content": [
        {"type": "image", "source": {"type": "base64", "media_type": "image/webp", "data": "UklGRlT0"}},
        {"type": "text", "text": "<system-reminder>\nA session you started finished a turn.\n</system-reminder>"},
        {"type": "text", "text": "<!-- reply 2 -->\n> None is deleted; each stays in the graph marked gone.\n\nWhere do they show, then?"}]},
    "uuid": "f6d91451-0000-4000-8000-000000000012", "timestamp": "2026-11-23T13:06:39.412Z",
    "imagePasteIds": [3], "permissionMode": "auto", "origin": {"kind": "human"}, "promptSource": "sdk",
    "turnOrigin": "human", **DESKTOP}

TRY_AGAIN = {
    "parentUuid": "900cfa72-0000-4000-8000-000000000013", "isSidechain": False,
    "promptId": "e25f9f1e-0000-4000-8000-000000000014", "type": "user",
    "message": {"role": "user", "content": "Try again"}, "uuid": "495e42c5-0000-4000-8000-000000000015",
    "timestamp": "2026-11-30T14:08:45.765Z", "permissionMode": "auto", "promptSource": "sdk",
    "rowSource": "local", "turnOrigin": "host_synthetic", "clientPlatform": "desktop_app", **DESKTOP}

PROGRAM_PROMPT = {  # an agent another app starts through the Agent SDK
    "type": "user", "message": {"role": "user", "content": "He wants to pay the storage unit. Open the payment window."},
    "uuid": "1e316473-0000-4000-8000-000000000016", "timestamp": "2026-12-07T13:34:20.000Z",
    "userType": "external", "entrypoint": "sdk-ts", "cwd": "/Users/someone/Projects/money",
    "sessionId": "1e316473-0000-4000-8000-000000000017", "version": "2.1.331"}

RUN_FROM_THE_APP = {  # `claude -p` started by a session inside the desktop app: the app's entrypoint, no origin
    "type": "user", "message": {"role": "user", "content": "Below: the session's previous reply to Fredrik. Answer with JSON only."},
    "uuid": "c1f5f864-0000-4000-8000-000000000001", "timestamp": "2026-12-26T10:00:00.000Z", "promptSource": "sdk", **DESKTOP}
TYPED_IN_THE_APP = {**RUN_FROM_THE_APP, "origin": {"kind": "human"}, "message": {"role": "user", "content": "Is this stuff still relevant?"}}

OLD_COMMAND = {  # from before the origin marks
    "type": "user", "message": {"role": "user", "content":
        "<command-message>walkthrough is running…</command-message>\n<command-name>/walkthrough</command-name>\n"
        "<command-args>everything since the last one</command-args>"},
    "uuid": "aa000000-0000-4000-8000-000000000018", "timestamp": "2026-09-02T08:00:00.000Z",
    "userType": "external", "cwd": "/Users/someone/Projects/app", "version": "2.0.10"}
OLD_BARE_COMMAND = {**OLD_COMMAND, "uuid": "aa000000-0000-4000-8000-000000000019",
                    "message": {"role": "user", "content": "<command-name>/clear</command-name>\n<command-args></command-args>"}}
INTERRUPTED = {**OLD_COMMAND, "uuid": "aa000000-0000-4000-8000-00000000001a",
               "message": {"role": "user", "content": [{"type": "text", "text": "[Request interrupted by user]"}]}}

# Fyr's chat (Agent SDK 2.1.74: no origin, turnOrigin or entrypoint on any line)
FYR = {"userType": "external", "cwd": "/Users/someone/.fyr",
       "sessionId": "05241092-0000-4000-8000-000000000020", "version": "2.1.74", "gitBranch": "master"}


def fyr_line(uuid, stamp, text):
    return {"parentUuid": "6219fd83-0000-4000-8000-000000000021", "isSidechain": False,
            "promptId": "62286a6d-0000-4000-8000-000000000022", "type": "user",
            "message": {"role": "user", "content": [{"type": "text", "text": text}]},
            "uuid": uuid, "timestamp": stamp, "permissionMode": "default", **FYR}


FYR_KEEPWARM = fyr_line("63f37308-0000-4000-8000-000000000023", "2026-11-30T17:38:28.844Z",
                        "[keepwarm ping] Nothing changed since the last check. This line only keeps the session's "
                        "cache alive. Reply with exactly \"ALL_CLEAR\" and nothing else: no tools, no other text.")
FYR_BEAT = fyr_line("90e9c110-0000-4000-8000-000000000024", "2026-12-01T14:02:47.060Z",
                    "It is Tuesday, 1 December 2026, 15:02 where he is.\n\nHeartbeat. Since the last check "
                    "(2026-12-01T13:12:54.776Z) this changed in what matters to him:\n- New first task under \"Move\"")
FYR_OLD_BEAT = fyr_line("90e9c110-0000-4000-8000-000000000025", "2026-05-06T14:09:00.000Z",
                        "Review my current tasks. Check for:\n1. Anything overdue or due within 24 hours")
FYR_HIS = fyr_line("643510d5-0000-4000-8000-000000000026", "2026-12-07T11:51:11.727Z",
                   "Can we pay for the container now?\n\n[Kept for later, 3 in all. For you; he sees only the count "
                   "and can open the list himself. Do not list them back to him unless he asks.]\n- k1 (a thread of his): \"the list\"")
FYR_TYPED_BY_SESSION = fyr_line("d399279a-0000-4000-8000-000000000027", "2026-11-30T17:47:42.795Z",
                                "Hi! What are my nieces called, and where do I live now?")
FYR_HIS_HI = fyr_line("d399279a-0000-4000-8000-000000000028", "2026-12-01T22:44:00.000Z", "Hej")

# The tool call in the developing session that typed FYR_TYPED_BY_SESSION, two seconds before.
TEST_PORT_CALL = {
    "type": "assistant", "timestamp": "2026-11-30T17:47:40.860Z", "uuid": "bb000000-0000-4000-8000-000000000029",
    "message": {"role": "assistant", "content": [{"type": "tool_use", "id": "toolu_01", "name": "Bash", "input": {
        "command": "P=49433; ex() { curl -s -m 20 -X POST http://127.0.0.1:$P/script/execute -d \"$1\"; }\n"
                   "ex 'const t=document.querySelector(\"textarea\"); set.call(t,\"Hi! What are my nieces called, "
                   "and where do I live now?\"); return \"typed\";'",
        "description": "Type a test question into the chat"}}]},
    **DESKTOP}
# A later session quoting his own words in a command: after his message, so it is no evidence.
LATER_QUOTE = {
    "type": "assistant", "timestamp": "2026-12-08T09:00:00.000Z", "uuid": "bb000000-0000-4000-8000-00000000002a",
    "message": {"role": "assistant", "content": [{"type": "tool_use", "id": "toolu_02", "name": "Bash", "input": {
        "command": "rg -F 'Can we pay for the container now?' ~/.fyr/conversations"}}]},
    **DESKTOP}


def write(path, rows):
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text("\n".join(json.dumps(r, ensure_ascii=False) for r in rows) + "\n", encoding="utf-8")
    return path


class Isolated(unittest.TestCase):
    """A throwaway home for the run's state, an empty prompt history, nothing carried over."""

    def setUp(self):
        self.tmp = Path(tempfile.mkdtemp())
        self.root = self.tmp / "projects"
        self.root.mkdir()
        self.patches = [
            mock.patch.dict(os.environ, {"MANNAMINNE_SESSION_PATHS": str(self.root),
                                         "MANNAMINNE_PROMPT_HISTORY": str(self.tmp / "none.jsonl")}),
            mock.patch.object(m, "_FINGERPRINT_FILE", str(self.tmp / "state" / "fp.json")),
            mock.patch.object(m, "_FILE_FP_DIR", str(self.tmp / "state" / "fps")),
            mock.patch.object(m, "_FYR_FOLDER", "-Users-someone--fyr"),
            mock.patch.object(m, "_cursor_export_paths", return_value=[]),     # real chats, whenever the archive disk is in
        ]
        for p in self.patches:
            p.start()
        self.saved = (dict(m._PENDING_FILE_FPS), dict(m._CARRIED_SOURCES), set(m._PARTIAL_KINDS),
                      dict(m._READ_SOURCES))
        m._PENDING_FILE_FPS.clear(); m._CARRIED_SOURCES.clear(); m._PARTIAL_KINDS.clear()
        m._READ_SOURCES.clear()

    def tearDown(self):
        for p in self.patches:
            p.stop()
        m._PENDING_FILE_FPS.clear(); m._PENDING_FILE_FPS.update(self.saved[0])
        m._CARRIED_SOURCES.clear(); m._CARRIED_SOURCES.update(self.saved[1])
        m._PARTIAL_KINDS.clear(); m._PARTIAL_KINDS.update(self.saved[2])
        m._READ_SOURCES.clear(); m._READ_SOURCES.update(self.saved[3])
        shutil.rmtree(self.tmp, ignore_errors=True)


class HisWordsInADesktopSession(Isolated):
    def rows(self):
        write(self.root / "-Users-someone-Projects-app" / "11111111-1111-4111-8111-111111111111.jsonl", [
            QUEUED_REPLY, QUEUED_PICTURE, QUEUED_TASK_REPORT, REPLY_LINE, PICTURE_REPLY_LINE, TRY_AGAIN,
            PROGRAM_PROMPT, OLD_COMMAND, OLD_BARE_COMMAND, INTERRUPTED])
        return list(m.discover_said())

    def test_messages_sent_while_the_assistant_worked_are_his(self):
        texts = [r[6] for r in self.rows()]
        self.assertIn("Then keep the debug build as the installed one while I am its only user.", texts)
        self.assertIn("As long as I can't miss something that's late.", texts)

    def test_a_reply_keeps_his_answer_and_leaves_out_what_he_quoted(self):
        rows = self.rows()
        joined = "\n".join(r[6] for r in rows)
        self.assertIn("Rebase onto it then, and run the tests first:", joined)
        self.assertIn("Where do they show, then?", joined)
        self.assertNotIn("499 commits", joined)
        self.assertNotIn("marked gone", joined)
        self.assertNotIn("<!--", joined)
        self.assertFalse(any("release build" in r[5] or r[5].startswith(("<", ">")) for r in rows))

    def test_a_quote_mark_inside_a_code_fence_is_his(self):
        joined = "\n".join(r[6] for r in self.rows())
        self.assertIn("> npm test", joined)

    def test_what_he_did_not_type_is_left_out(self):
        joined = "\n".join(r[6] for r in self.rows())
        for not_his in ("task-notification", "Try again", "storage unit", "A session you started",
                        "Request interrupted", "/clear"):
            self.assertNotIn(not_his, joined)

    def test_a_run_a_session_started_is_not_his_and_no_session_of_his(self):
        self.assertEqual(m._typed_by_him(RUN_FROM_THE_APP), [])
        self.assertEqual(m._typed_by_him(TYPED_IN_THE_APP), ["Is this stuff still relevant?"])
        self.assertTrue(m._is_programs_run([{"type": "queue-operation"}, RUN_FROM_THE_APP]))
        self.assertFalse(m._is_programs_run([TYPED_IN_THE_APP, RUN_FROM_THE_APP]))
        started_by_a_session = {**RUN_FROM_THE_APP, "turnOrigin": "host_synthetic"}      # a card he pressed: a session like any other
        self.assertFalse(m._is_programs_run([started_by_a_session]))

    def test_a_slash_command_keeps_the_words_typed_after_it(self):
        self.assertIn("/walkthrough everything since the last one", [r[6] for r in self.rows()])

    def test_the_session_row_holds_the_queued_message_and_not_the_report(self):
        write(self.root / "-Users-someone-Projects-app" / "11111111-1111-4111-8111-111111111111.jsonl",
              [REPLY_LINE, QUEUED_PICTURE, QUEUED_TASK_REPORT])
        text = "\n".join(r[6] for r in m.discover_sessions())
        self.assertIn("user: As long as I can't miss something that's late.", text)
        self.assertNotIn("task-notification", text)


class ALongSessionIsCutWhole(Isolated):
    def test_the_end_of_a_long_session_is_in_its_rows(self):
        turns = [{**REPLY_LINE, "uuid": f"cc000000-0000-4000-8000-{i:012d}",
                  "message": {"role": "user", "content": f"message {i}: " + "word " * 1000}} for i in range(70)]
        turns[-1] = {**turns[-1], "message": {"role": "user", "content": "the last thing he said"}}
        write(self.root / "-Users-someone-Projects-app" / "11111111-1111-4111-8111-111111111111.jsonl", turns)
        rows = list(m.discover_sessions())
        self.assertGreater(len(rows), m.MAX_CHUNKS)
        self.assertIn("the last thing he said", rows[-1][6])


@unittest.skipUnless(shutil.which("rg"), "rg is needed to search the transcripts")
class FyrsChat(Isolated):
    def setUp(self):
        super().setUp()
        write(self.root / "-Users-someone--fyr" / "05241092-0000-4000-8000-000000000020.jsonl",
              [FYR_OLD_BEAT, FYR_KEEPWARM, FYR_TYPED_BY_SESSION, FYR_BEAT, FYR_HIS_HI, FYR_HIS])
        write(self.root / "-Users-someone-Projects-app" / "22222222-2222-4222-8222-222222222222.jsonl",
              [TEST_PORT_CALL, LATER_QUOTE])

    def test_only_his_messages_are_kept(self):
        rows = list(m.discover_said())
        self.assertEqual([r[6] for r in rows if r[2].startswith("said:05241092")],
                         ["Hej", "Can we pay for the container now?"])

    def test_the_verdicts_are_kept_so_each_message_is_judged_once(self):
        list(m.discover_said())
        verdicts = m._load_fyr_verdicts()
        self.assertEqual(sorted(verdicts.values()), [False, False, True])
        with mock.patch.object(m, "_session_sent", side_effect=AssertionError("searched again")):
            m._PENDING_FILE_FPS.clear()
            rows = list(m._fyr_said_rows([(None, "05241092-0000-4000-8000-000000000020", "fyr",
                                           m._said_messages(self.root / "-Users-someone--fyr" /
                                                            "05241092-0000-4000-8000-000000000020.jsonl")[0])],
                                         [str(self.root)]))
        self.assertEqual(len(rows), 2)

    def test_a_short_message_counts_as_typed_only_when_a_call_quotes_it_whole(self):
        when = m._epoch(FYR_HIS_HI["timestamp"])
        call = {**TEST_PORT_CALL, "timestamp": "2026-12-01T22:43:58.000Z"}
        call["message"] = {"role": "assistant", "content": [{"type": "tool_use", "name": "Bash",
                                                              "input": {"command": "echo Hejsan"}}]}
        write(self.root / "-Users-someone-Projects-app" / "33333333-3333-4333-8333-333333333333.jsonl", [call])
        self.assertEqual(m._session_sent({"a": ("Hej", when)}, [str(self.root)], "-Users-someone--fyr"), set())
        call["message"]["content"][0]["input"] = {"command": "type 'Hej' into the chat"}
        write(self.root / "-Users-someone-Projects-app" / "33333333-3333-4333-8333-333333333333.jsonl", [call])
        self.assertEqual(m._session_sent({"a": ("Hej", when)}, [str(self.root)], "-Users-someone--fyr"), {"a"})

    def test_a_call_long_before_the_message_or_after_it_does_not_count(self):
        # Code that defines a button's label ten minutes before he pressed it, and a session
        # quoting his message a minute after he sent it (both seen on 7 and 2 December).
        when = m._epoch(FYR_HIS["timestamp"])
        for stamp in ("2026-12-07T11:41:11.000Z", "2026-12-07T11:52:20.000Z"):
            call = {**LATER_QUOTE, "timestamp": stamp}
            write(self.root / "-Users-someone-Projects-app" / "44444444-4444-4444-8444-444444444444.jsonl", [call])
            self.assertEqual(m._session_sent({"a": ("Can we pay for the container now?", when)},
                                             [str(self.root)], "-Users-someone--fyr"), set())

    def test_with_a_disk_away_the_verdicts_are_used_but_not_kept(self):
        gone = "/Volumes/GONE/claude-sessions-archive"
        with mock.patch.dict(os.environ, {"MANNAMINNE_SESSION_PATHS": os.pathsep.join([str(self.root), gone])}), \
             mock.patch.object(m, "_volume_available", side_effect=lambda p: not p.startswith("/Volumes/GONE")):
            rows = list(m.discover_said())
        self.assertEqual([r[6] for r in rows if r[2].startswith("said:05241092")],
                         ["Hej", "Can we pay for the container now?"])
        self.assertEqual(m._load_fyr_verdicts(), {})
        fyr_file = str(self.root / "-Users-someone--fyr" / "05241092-0000-4000-8000-000000000020.jsonl")
        self.assertIsNone(m._PENDING_FILE_FPS["said"][fyr_file])

    def test_a_failed_search_keeps_the_old_rows_and_reads_the_file_again(self):
        with mock.patch.object(m, "_session_sent", side_effect=RuntimeError("rg failed")):
            rows = list(m.discover_said())
        self.assertFalse([r for r in rows if r[2].startswith("said:05241092")])
        self.assertIn("said:05241092-0000-4000-8000-000000000020", m._CARRIED_SOURCES["said"])
        fyr_file = str(self.root / "-Users-someone--fyr" / "05241092-0000-4000-8000-000000000020.jsonl")
        self.assertIsNone(m._PENDING_FILE_FPS["said"][fyr_file])
        self.assertEqual(m._load_fyr_verdicts(), {})


class ADiskAway(Isolated):
    def test_the_roots_that_are_here_are_read_and_nothing_is_pruned(self):
        write(self.root / "-Users-someone-Projects-app" / "11111111-1111-4111-8111-111111111111.jsonl", [REPLY_LINE])
        gone = "/Volumes/GONE/claude-sessions-archive"
        history = self.tmp / "history.jsonl"
        write(history, [{"display": "a prompt from a session only on the absent disk", "timestamp": 1759319465137,
                         "project": "/Users/someone/Projects/app", "sessionId": "99999999-9999-4999-8999-999999999999"}])
        env = {"MANNAMINNE_SESSION_PATHS": os.pathsep.join([str(self.root), gone]),
               "MANNAMINNE_PROMPT_HISTORY": str(history)}
        with mock.patch.dict(os.environ, env), \
             mock.patch.object(m, "_volume_available", side_effect=lambda p: not p.startswith("/Volumes/GONE")):
            rows = list(m.discover_said())
            sessions = list(m.discover_sessions())
        self.assertTrue(rows and sessions)
        self.assertNotIn("absent disk", "\n".join(r[6] for r in rows))
        self.assertEqual(m._PARTIAL_KINDS, {"said", "session"})

    def test_a_partial_run_keeps_the_fingerprints_of_what_it_could_not_see(self):
        m._PARTIAL_KINDS.add("said")
        os.makedirs(m._FILE_FP_DIR)
        Path(m._FILE_FP_DIR, "said.json").write_text(json.dumps({"/Volumes/GONE/a.jsonl": "1:2:r2", "/x/b.jsonl": "1:1"}))
        m._PENDING_FILE_FPS["said"] = {"/x/b.jsonl": "3:4:r2", "/x/c.jsonl": None}
        m._save_file_fps("said")
        saved = json.loads(Path(m._FILE_FP_DIR, "said.json").read_text())
        self.assertEqual(saved, {"/Volumes/GONE/a.jsonl": "1:2:r2", "/x/b.jsonl": "3:4:r2"})


    def test_a_session_read_whole_loses_its_old_pieces_though_the_kind_is_not_pruned(self):
        recorded = []

        class Cur:
            rowcount = 0
            def execute(self, sql, params=None): recorded.append((sql, params))
            def executemany(self, sql, rows): pass
            def fetchall(self): return []
            def copy(self, _sql):
                class C:
                    def __enter__(s): return s
                    def __exit__(s, *a): return False
                    def write_row(s, _r): pass
                return C()

        class Conn:
            def cursor(self): return Cur()
            def commit(self): pass
            def rollback(self): pass

        def said():
            m._PARTIAL_KINDS.add("said")
            m._READ_SOURCES.setdefault("said", set()).add("said:x")
            yield ("said:x#0", "said", "said:x", 0, "p", "t", "his words", "", "", "h")

        with mock.patch.object(m, "load_conn", return_value=Conn()), \
             mock.patch.object(m, "ALL", {"said": said}), mock.patch.dict(m._READ_SOURCES, {}, clear=True):
            m.cmd_ingest(type("A", (), {"sources": ["said"]})())
        deletes = [(q, p) for q, p in recorded if isinstance(q, str) and q.startswith("DELETE FROM chunks")]
        self.assertEqual(len(deletes), 1)
        self.assertIn("source_id = ANY", deletes[0][0])
        self.assertEqual(deletes[0][1], ("said", ["said:x"]))

    def test_a_run_stopped_before_the_prune_saves_no_fingerprints(self):
        class Stopped(Exception):
            pass

        class Cur:
            rowcount = 0
            def execute(self, sql, params=None):
                if isinstance(sql, str) and sql.startswith("DELETE"):
                    raise Stopped()
            def executemany(self, sql, rows): pass
            def fetchall(self): return []
            def copy(self, _sql):
                class C:
                    def __enter__(s): return s
                    def __exit__(s, *a): return False
                    def write_row(s, _r): pass
                return C()

        class Conn:
            def cursor(self): return Cur()
            def commit(self): pass
            def rollback(self): pass

        def said():
            m._PENDING_FILE_FPS.setdefault("said", {})["/x/a.jsonl"] = "1:1:r2"
            yield ("said:x#0", "said", "said:x", 0, "p", "t", "his words", "", "", "h")

        with mock.patch.object(m, "load_conn", return_value=Conn()), mock.patch.object(m, "ALL", {"said": said}):
            with self.assertRaises(Stopped):
                m.cmd_ingest(type("A", (), {"sources": ["said"]})())
        self.assertFalse(Path(m._FILE_FP_DIR, "said.json").exists())

    def test_a_live_file_with_no_turns_leaves_the_session_to_the_archive_copy(self):
        archive = self.tmp / "archive"
        sid = "11111111-1111-4111-8111-111111111111"
        write(self.root / "-Users-someone-Projects-app" / f"{sid}.jsonl",
              [{"type": "custom-title", "customTitle": "A moved session", "sessionId": sid}])
        write(archive / "-Users-someone-Projects-app" / f"{sid}.jsonl", [REPLY_LINE])
        with mock.patch.dict(os.environ, {"MANNAMINNE_SESSION_PATHS": os.pathsep.join([str(self.root), str(archive)])}):
            rows = list(m.discover_said())
        self.assertTrue(rows)
        self.assertEqual({r[2] for r in rows}, {f"said:{sid}"})
        self.assertIn("Rebase onto it then", rows[0][6])


class NotesWithADiskAway(Isolated):
    def test_notes_are_read_and_nothing_on_the_absent_disk_is_pruned(self):
        home = self.tmp / "home"
        (home / "Projects" / "app" / "docs").mkdir(parents=True)
        (home / "Projects" / "app" / "docs" / "a.md").write_text("# A note\n\nEdited this morning.\n", encoding="utf-8")
        os.symlink("/Volumes/GONE/old-project", home / "Projects" / "old-project")   # an archived project
        with mock.patch.object(m, "HOME", str(home)), mock.patch.object(m, "_stored_sources", return_value=set()):
            rows = list(m.discover_docs())
        self.assertEqual({r[2] for r in rows}, {"doc:app:app/docs/a.md"})
        self.assertIn("doc", m._PARTIAL_KINDS)
        self.assertEqual(m._READ_SOURCES["doc"], {"doc:app:app/docs/a.md"})


class WritingAndEmbeddingPieces(unittest.TestCase):
    """Against the real Postgres, in temporary tables named like the real ones: they come first in
    the session's search path, so nothing reaches the index, and they go with the connection."""

    def setUp(self):
        try:
            self.conn = m.load_conn()
        except BaseException as e:
            self.skipTest(f"index unreachable: {e}")
        self.cur = self.conn.cursor()
        self.cur.execute("CREATE TEMP TABLE chunks (id text, source_kind text, source_id text, chunk_idx int, "
                         "project text, title text, text text, created text, updated text, content_hash text, "
                         f"embedding vector({m.EMBED_DIM}), PRIMARY KEY (id, source_kind))")
        self.cur.execute("CREATE TEMP TABLE embed_stale (id text PRIMARY KEY)")
        self.cur.execute("CREATE TEMP TABLE source_dates (source_id text PRIMARY KEY, updated text)")

    def tearDown(self):
        self.conn.rollback()
        self.conn.close()

    @staticmethod
    def row(i, text):
        return (f"doc:x#{i}", "doc", "doc:x", i, "p", "T", text, "2026-12-12", "2026-12-12", m.h(text))

    def stored(self):
        self.cur.execute("SELECT id, ctid::text, text, (embedding::real[])[1] FROM chunks ORDER BY id")
        return {r[0]: r[1:] for r in self.cur.fetchall()}

    def stale(self):
        self.cur.execute("SELECT id FROM embed_stale ORDER BY id")
        return [r[0] for r in self.cur.fetchall()]

    def embed(self, between=None, limit=2):
        """cmd_embed with a stand-in embedder whose vectors are all 2s; `between` runs while it works."""
        def vectors(pair):
            if between:
                between()
            return [(cid, [2.0] * m.EMBED_DIM) for cid, _ in pair]
        with mock.patch.object(m, "load_conn", return_value=self.conn), \
             mock.patch.object(m, "_ensure_email_class"), mock.patch.object(m, "EMBED_WORKERS", 1), \
             mock.patch.object(m, "_embed_pairs", side_effect=vectors):
            m.cmd_embed(type("A", (), {"limit": limit, "kind": ["doc"]})())

    def test_an_identical_piece_is_left_alone_and_a_changed_one_keeps_its_vector_until_the_new(self):
        m._upsert(self.cur, [self.row(0, "same"), self.row(1, "old")])
        self.cur.execute("UPDATE chunks SET embedding = %s::vector", (m._vec([1.0] * m.EMBED_DIM),))
        before = self.stored()
        m._upsert(self.cur, [self.row(0, "same"), self.row(1, "new"), self.row(2, "added")])
        after = self.stored()
        self.assertEqual(after["doc:x#0"], before["doc:x#0"])            # the same row version
        self.assertEqual(after["doc:x#1"][1:], ("new", 1.0))             # new text, old vector
        self.assertEqual(after["doc:x#2"][1:], ("added", None))
        self.assertEqual(self.stale(), ["doc:x#1"])
        self.embed()
        after = self.stored()
        self.assertEqual([after[f"doc:x#{i}"][2] for i in range(3)], [1.0, 2.0, 2.0])
        self.assertEqual(self.stale(), [])

    def test_pieces_moved_by_a_paragraph_above_take_their_vectors_along(self):
        m._upsert(self.cur, [self.row(i, t) for i, t in enumerate(["one", "two", "three"])])
        for i in range(3):
            self.cur.execute("UPDATE chunks SET embedding = %s::vector WHERE id = %s",
                             (m._vec([float(i + 1)] * m.EMBED_DIM), f"doc:x#{i}"))
        m._upsert(self.cur, [self.row(i, t) for i, t in enumerate(["added on top", "one", "two", "three"])])
        after = self.stored()
        self.assertEqual([after[f"doc:x#{i}"][1:] for i in range(1, 4)],
                         [("one", 1.0), ("two", 2.0), ("three", 3.0)])
        self.assertEqual(self.stale(), ["doc:x#0"])          # only the new paragraph needs a vector

    def test_a_new_date_alone_leaves_the_pieces_untouched_and_search_shows_it(self):
        m._upsert(self.cur, [self.row(0, "same")])
        before = self.stored()
        m._upsert(self.cur, [(*self.row(0, "same")[:8], "2026-12-13", m.h("same"))])
        self.assertEqual(self.stored(), before)
        hit = [{"r": ("doc:x#0", "doc", "p", "T", "snippet", "2026-12-01", "2026-12-12")}]
        m._show_source_dates(self.cur, hit)
        self.assertEqual(hit[0]["r"][6], "2026-12-13")

    def test_a_piece_changed_while_it_was_being_embedded_stays_in_line(self):
        m._upsert(self.cur, [self.row(1, "old")])
        self.cur.execute("UPDATE chunks SET embedding = %s::vector", (m._vec([1.0] * m.EMBED_DIM),))
        m._upsert(self.cur, [self.row(1, "new")])
        self.embed(between=lambda: m._upsert(self.cur, [self.row(1, "newer")]), limit=1)
        self.assertEqual(self.stored()["doc:x#1"][1:], ("newer", 1.0))   # not the vector of "new"
        self.assertEqual(self.stale(), ["doc:x#1"])


class AWriteStoppedByAnotherWriter(unittest.TestCase):
    def setUp(self):
        self.conn = mock.Mock()
        self.calls = []

    def run_with(self, *errors):
        from psycopg import errors as pg
        queue = [getattr(pg, e)() if e else None for e in errors]

        def work():
            self.calls.append(1)
            e = queue.pop(0)
            if e:
                raise e
            return "written"
        with mock.patch.object(m.time, "sleep"):
            return m._written(self.conn, work)

    def test_a_deadlock_is_rolled_back_and_the_batch_done_again(self):
        self.assertEqual(self.run_with("DeadlockDetected", "DeadlockDetected", None), "written")
        self.assertEqual((len(self.calls), self.conn.rollback.call_count, self.conn.commit.call_count), (3, 2, 1))

    def test_any_other_error_stops_the_run(self):
        from psycopg import errors as pg
        with self.assertRaises(pg.UniqueViolation):
            self.run_with("UniqueViolation")
        self.conn.commit.assert_not_called()


class BatchesHoldWholeSources(unittest.TestCase):
    def test_a_batch_ends_with_its_source_unless_the_source_is_huge(self):
        rows = [(f"{s}#{i}", "doc", s) for s, n in (("a", 400), ("b", 300), ("c", 10), ("d", 9000)) for i in range(n)]
        got = [(b[0][0], b[-1][0], len(b)) for b in m._batches(iter(rows))]
        self.assertEqual(got, [("a#0", "b#299", 700), ("c#0", "d#3989", 4000), ("d#3990", "d#7989", 4000), ("d#7990", "d#8999", 1010)])


class ReadAgainWhenTheReaderChanges(Isolated):
    def test_a_file_fingerprinted_by_the_old_reader_is_read_again(self):
        f = write(self.root / "p" / "s.jsonl", [REPLY_LINE])
        cache = {"said": {str(f): m._path_fp(str(f))}}       # the fingerprint as the old reader saved it
        self.assertFalse(m._unchanged("said", str(f), _fps_cache=cache))
        cache = {"said": {str(f): f"{m._path_fp(str(f))}:r{m._READER_VERSION['said']}"}}
        self.assertTrue(m._unchanged("said", str(f), _fps_cache=cache))


if __name__ == "__main__":
    unittest.main()
