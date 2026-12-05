"""A2A, a second door onto the chat API (#1724's addition of 2026-12-04): the Agent Card at
/.well-known/agent-card.json and the JSON-RPC endpoint POST /api/v1/a2a, each method the route it
maps to with that route's checks (the token, the Origin check, AGENT_MAY, delegate_may). A2A 1.0's
PascalCase methods answer in 1.0's shapes and 0.3's slash names in 0.3's. A stock client (a2a-sdk
1.4.0, in a scratch venv) made the round trip by hand; these tests speak the wire themselves,
standard library only, against a server on this test's own WB_HOME."""
import http.client
import json
import os
import queue
import subprocess
import sys
import threading
import unittest
from pathlib import Path
from unittest import mock

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))  # run as a script too

from workbench import chat, models, store  # noqa: E402
from tests.test_workbench import Base  # noqa: E402


class Door(Base):
    def setUp(self):
        super().setUp()
        os.environ["WB_CHAT_TOKEN"] = str(Path(self.tmp.name) / "chat-token")
        os.environ["WB_CHAT_CONFIG"] = str(Path(self.tmp.name) / "chat.json")  # not the user's
        for k in ("CLAUDECODE", "CLAUDE_PID", "CLAUDE_CODE_SESSION_ID", "OPENCODE_SESSION_ID", "WB_TASK"):
            os.environ.pop(k, None)
        chat.chat_dir()
        servers, _ = chat.make_servers(0)
        self.srv = servers[0]
        self.port = self.srv.server_address[1]
        threading.Thread(target=self.srv.serve_forever, daemon=True).start()

    def tearDown(self):
        self.srv.shutdown()
        self.srv.server_close()
        self.srv.RequestHandlerClass.hub.close()
        super().tearDown()

    def http(self, method, path, body=None, tok=None, headers=None) -> tuple[int, dict, str]:
        """(status, JSON body, raw text) for one request; ``tok`` "" sends no token."""
        c = http.client.HTTPConnection("127.0.0.1", self.port, timeout=30)
        h = {"Host": f"localhost:{self.port}", "Content-Type": "application/json", **(headers or {})}
        if tok != "":
            h["Authorization"] = f"Bearer {tok or chat.token()}"
        c.request(method, path, json.dumps(body) if body is not None else None, h)
        r = c.getresponse()
        raw = r.read().decode()
        c.close()
        try:
            got = json.loads(raw or "{}")
        except ValueError:
            got = {}
        return r.status, got, raw

    def rpc(self, method, params, tok=None, rid=1, headers=None) -> dict:
        code, got, _ = self.http("POST", "/api/v1/a2a", {"jsonrpc": "2.0", "id": rid, "method": method,
                                                          "params": params}, tok, headers)
        self.assertEqual(code, 200, got)
        self.assertEqual((got["jsonrpc"], got["id"]), ("2.0", rid))
        return got

    def msg(self, text, mid="m-1", **kw) -> dict:
        return {"message": {"messageId": mid, "role": "ROLE_USER", "parts": [{"text": text}], **kw}}

    def listening(self):
        me = os.getpid()
        store.write_json(chat.chat_dir() / "listener.json",
                         {"session": "s1", "cwd": "/tmp", "pid": me, "start": models._started(me)})

    def reply(self, rid, text, to, end=True):
        """The driver: takes request ``rid``, replies to ``to``, and (``end``) ends its turn."""
        chat.ack(rid, "s1")
        chat.send(text, "claude", None, re=[rid], to=to)
        if end:
            chat.turn_ended([rid])


class Card(Door):
    def test_the_agent_card_needs_no_token_and_names_the_endpoint_bearer_auth_and_both_versions(self):
        code, card, raw = self.http("GET", "/.well-known/agent-card.json", tok="")
        self.assertEqual(code, 200)
        end = f"http://localhost:{self.port}/api/v1/a2a"
        self.assertEqual([(i["url"], i["protocolBinding"], i["protocolVersion"]) for i in card["supportedInterfaces"]],
                         [(end, "JSONRPC", "1.0"), (end, "JSONRPC", "0.3")])
        self.assertEqual((card["url"], card["preferredTransport"]), (end, "JSONRPC"))      # 0.3's fields beside
        for k in ("name", "description", "version", "capabilities", "defaultInputModes", "defaultOutputModes", "skills"):
            self.assertTrue(card[k], k)                                                       # 1.0's required fields
        self.assertEqual(card["securitySchemes"]["bearer"]["httpAuthSecurityScheme"], {"scheme": "Bearer"})
        self.assertEqual((card["securitySchemes"]["bearer"]["type"], card["security"]), ("http", [{"bearer": []}]))
        self.assertTrue(card["capabilities"]["streaming"])
        self.assertNotIn(chat.token(), raw)                                                  # nothing of the user's
        code, _, _ = self.http("GET", "/.well-known/agent-card.json", tok="", headers={"Host": "evil.example:80"})
        self.assertEqual(code, 403)                                                          # the Host check holds
        _, d, _ = self.http("GET", "/api/connect")
        self.assertEqual(d["a2a"], {"card": f"http://localhost:{self.port}/.well-known/agent-card.json",
                                    "endpoint": end, "versions": ["1.0", "0.3"]})


class Methods(Door):
    def test_send_message_is_a_send_that_lands_once_per_message_id_and_get_task_follows_it_to_its_reply(self):
        tok = chat.agent_add("hermes")
        self.listening()
        sent = self.rpc("SendMessage", self.msg("In /tmp/app: add --json", "mid-1"), tok)["result"]["task"]
        rid = sent["id"]
        self.assertEqual((sent["status"]["state"], sent["contextId"]), ("TASK_STATE_SUBMITTED", "workbench"))
        self.assertEqual(sent["history"][0]["messageId"], "mid-1")                       # the sender's own id
        row = next(m for m in chat.thread() if m["id"] == rid)
        self.assertEqual((row["from"], row["role"], row["text"]), ("hermes", "agent", "In /tmp/app: add --json"))
        again = self.rpc("SendMessage", self.msg("In /tmp/app: add --json", "mid-1"), tok)["result"]["task"]
        self.assertEqual(again["id"], rid)                                               # a retry lands once
        self.assertEqual(sum(1 for m in chat.thread() if m.get("from") == "hermes"), 1)
        self.reply(rid, "On it", ["hermes"], end=False)
        got = self.rpc("GetTask", {"id": rid}, tok)["result"]
        self.assertEqual((got["status"]["state"], got["status"]["message"]["parts"][0]["text"]), ("TASK_STATE_WORKING", "On it"))
        chat.send("Done: on branch json", "claude", None, re=[rid], to=["hermes"])
        chat.turn_ended([rid])
        got = self.rpc("GetTask", {"id": rid, "historyLength": 2}, tok)["result"]
        self.assertEqual(got["status"]["state"], "TASK_STATE_COMPLETED")
        self.assertEqual([m["role"] for m in got["history"]], ["ROLE_AGENT", "ROLE_AGENT"])
        self.assertEqual(got["artifacts"][0]["parts"][0]["text"], "On it\n\nDone: on branch json")
        self.assertEqual(got["metadata"]["workbench"]["status"], "done")

    def test_an_agents_token_cancels_nothing_and_a_delegate_withdraws_a_request_nobody_has_taken(self):
        agent, wbu = chat.agent_add("hermes"), chat.agent_add("helper", as_user=True)
        rid = self.rpc("SendMessage", self.msg("x", "a-1"), agent)["result"]["task"]["id"]
        err = self.rpc("CancelTask", {"id": rid}, agent)["error"]
        self.assertEqual(err["code"], -32002)                                            # TaskNotCancelable
        self.assertIn("only the user takes a request back", err["message"])              # by its route, before any withdraw
        mine = self.rpc("SendMessage", self.msg("take this back", "u-1"), wbu)["result"]["task"]
        self.assertEqual(next(m for m in chat.thread() if m["id"] == mine["id"])["via"], "helper")
        gone = self.rpc("CancelTask", {"id": mine["id"]}, wbu)["result"]
        self.assertEqual(gone["status"]["state"], "TASK_STATE_CANCELED")
        self.assertEqual(self.rpc("CancelTask", {"id": mine["id"]}, wbu)["error"]["code"], -32002)

    def test_a_message_id_is_unique_per_token_so_two_user_tier_callers_never_share_one(self):
        # two delegates (and the user's own token) all send as "user": the messageId as the global
        # cid read the second "1" as a retry, and tureen got hermes's task, its request dropped
        # unseen (the #1724 review)
        hermes, tureen = chat.agent_add("hermes", as_user=True), chat.agent_add("tureen", as_user=True)
        tasks = [self.rpc("SendMessage", self.msg(text, "1"), tok)["result"]["task"]
                 for text, tok in (("first from hermes", hermes), ("second from tureen", tureen), ("third, mine", None))]
        self.assertEqual(len({t["id"] for t in tasks}), 3)                                 # three requests, three tasks
        self.assertEqual([t["history"][0]["parts"][0]["text"] for t in tasks],
                         ["first from hermes", "second from tureen", "third, mine"])
        self.assertEqual([t["history"][0]["messageId"] for t in tasks], ["1", "1", "1"])  # each sender's own id
        self.assertEqual([m["text"] for m in chat.thread() if m.get("from") == "user"],
                         ["first from hermes", "second from tureen", "third, mine"])     # all reach the driver
        again = self.rpc("SendMessage", self.msg("second from tureen", "1"), tureen)["result"]["task"]
        self.assertEqual(again["id"], tasks[1]["id"])                                    # its own retry still lands once

    def test_a_message_id_this_token_used_for_another_text_or_a_day_ago_is_refused_not_answered_with_the_old_task(self):
        tok = chat.agent_add("script", as_user=True)
        first = self.rpc("SendMessage", self.msg("status?", "1"), tok)["result"]["task"]
        chat.idem_path().unlink()                                       # the key's record gone: only the cid knows it
        same = self.rpc("SendMessage", self.msg("status?", "1"), tok)["result"]["task"]
        self.assertEqual(same["id"], first["id"])                       # a retry cut off before its record: once
        err = self.rpc("SendMessage", self.msg("deploy now", "1"), tok)["error"]
        self.assertEqual((err["code"], err["data"]["status"]), (-32602, 422))
        later = store.now() + chat.IDEM_FOR + 60
        with mock.patch.object(store, "now", return_value=later):       # its counter restarted at "1" a day on
            err = self.rpc("SendMessage", self.msg("status?", "1"), tok)["error"]
        self.assertEqual((err["code"], err["data"]["status"]), (-32602, 422))
        self.assertIn("new messageId", err["message"])
        self.assertEqual([m["text"] for m in chat.thread() if m.get("from") == "user"], ["status?"])

    def test_a_task_outside_the_tokens_view_is_not_found(self):
        a, b = chat.agent_add("hermes"), chat.agent_add("other")
        rid = self.rpc("SendMessage", self.msg("mine", "a-1"), a)["result"]["task"]["id"]
        self.assertEqual(self.rpc("GetTask", {"id": rid}, b)["error"]["code"], -32001)   # TaskNotFound
        self.assertEqual(self.rpc("GetTask", {"id": "nope"}, a)["error"]["code"], -32001)

    def test_only_text_one_request_and_the_versions_it_speaks_are_taken(self):
        tok = chat.agent_add("hermes")
        bad = self.msg("x")
        bad["message"]["parts"].append({"url": "https://example.org/f", "mediaType": "text/plain"})
        self.assertEqual(self.rpc("SendMessage", bad, tok)["error"]["code"], -32005)     # ContentTypeNotSupported
        self.assertEqual(self.rpc("SendMessage", {"message": {"parts": []}}, tok)["error"]["code"], -32602)
        self.assertEqual(self.rpc("ListTasks", {}, tok)["error"]["code"], -32004)        # UnsupportedOperation
        self.assertEqual(self.rpc("nope", {}, tok)["error"]["code"], -32601)
        got = self.rpc("GetTask", {"id": "x"}, tok, headers={"A2A-Version": "0.5"})["error"]
        self.assertEqual((got["code"], got["data"]["supportedVersions"]), (-32009, ["1.0", "0.3"]))
        code, got, _ = self.http("POST", "/api/v1/a2a", [{"jsonrpc": "2.0", "id": 1, "method": "GetTask"}], tok)
        self.assertEqual((code, got["error"]["code"]), (200, -32600))                    # no batch

    def test_the_0_3_names_answer_in_0_3_shapes(self):
        tok = chat.agent_add("hermes")
        self.listening()
        msg = {"message": {"kind": "message", "messageId": "m-03", "role": "user",
                           "parts": [{"kind": "text", "text": "status?"}]}}
        task = self.rpc("message/send", msg, tok)["result"]
        self.assertEqual((task["kind"], task["status"]["state"]), ("task", "submitted"))
        self.assertEqual((task["history"][0]["kind"], task["history"][0]["role"]), ("message", "user"))
        self.reply(task["id"], "all green", ["hermes"])
        got = self.rpc("tasks/get", {"id": task["id"]}, tok)["result"]
        self.assertEqual((got["status"]["state"], got["status"]["message"]["role"]), ("completed", "agent"))
        self.assertEqual(got["status"]["message"]["parts"], [{"kind": "text", "text": "all green"}])

    def test_the_stream_sends_the_task_each_reply_once_and_its_end(self):
        # The stream looks again when the hub's inotify wakes it, so on a busy machine a look fell
        # between the ack and the reply (a WORKING update with no message: KeyError, CI runs
        # 47389177813 and 47452183858, 2026-12-05) or could fall between a reply and the turn's
        # end. Each look now waits for a step's whole change (a reply, or a reply and its turn's
        # end): one look per step, so what the stream sends never depends on the clock.
        tok = chat.agent_add("hermes")
        self.listening()
        step, real = threading.Semaphore(0), chat.a2a_task

        def look(*a, **kw):  # each look waits for the test's next step (60 s bounds a hang)
            step.acquire(timeout=60)
            return real(*a, **kw)
        # in place before the request, its one free look the send's own (the task it answers):
        # patched after the first event, a look already under way in the real one still fell
        # between the ack and the reply (its verifier, 2026-12-05)
        step.release()
        with mock.patch.object(chat, "a2a_task", look):
            c = http.client.HTTPConnection("127.0.0.1", self.port, timeout=30)
            c.request("POST", "/api/v1/a2a", json.dumps({"jsonrpc": "2.0", "id": 7, "method": "SendStreamingMessage",
                                                         "params": self.msg("go", "s-1")}),
                      {"Host": f"localhost:{self.port}", "Content-Type": "application/json",
                       "Authorization": f"Bearer {tok}"})
            r = c.getresponse()
            self.assertEqual((r.status, r.getheader("Content-Type")), (200, "text/event-stream"))
            events: queue.Queue = queue.Queue()

            def read():
                for line in r:
                    if line.startswith(b"data: "):
                        events.put(json.loads(line[6:])["result"])
            t = threading.Thread(target=read, daemon=True)
            t.start()
            rid = events.get(timeout=30)["task"]["id"]      # the task, before any look
            self.reply(rid, "On it", ["hermes"], end=False)
            step.release()
            said = [events.get(timeout=30)]
            chat.send("Done", "claude", None, re=[rid], to=["hermes"])
            chat.turn_ended([rid])
            step.release()
            said.append(events.get(timeout=30))
            t.join(30)
        c.close()
        self.assertFalse(t.is_alive())                   # the stream closed at its end
        self.assertTrue(events.empty())                  # and sent nothing more
        said = [(e["statusUpdate"]["status"]["state"], e["statusUpdate"]["status"]["message"]["parts"][0]["text"])
                for e in said]
        self.assertEqual(said, [("TASK_STATE_WORKING", "On it"), ("TASK_STATE_COMPLETED", "Done")])


class Ends(Door):
    """When a task is done (the #1724 review): only its own turn, its own conversation's later
    request of the same sender, never a reply the caller sees to someone else's message."""

    def test_a_reply_to_what_the_user_typed_never_completes_a_delegates_task(self):
        wbu = chat.agent_add("helper", as_user=True)
        self.listening()
        a = self.rpc("SendMessage", self.msg("In /tmp/app: add --json", "d-1"), wbu)["result"]["task"]["id"]
        b = chat.send("and the weather?", "user")["id"]            # typed on the page after it
        chat.ack(a, "s1")
        chat.ack(b, "s1")
        chat.send("Sunny", "claude", None, re=[b], to=["user"])   # the driver answers B; no turn ended
        got = self.rpc("GetTask", {"id": a}, wbu)["result"]
        self.assertEqual(got["status"]["state"], "TASK_STATE_WORKING")
        self.assertNotIn("artifacts", got)
        chat.send("Done: on branch json", "claude", None, re=[a], to=["user"])
        chat.turn_ended([a, b])
        got = self.rpc("GetTask", {"id": a}, wbu)["result"]
        self.assertEqual((got["status"]["state"], got["artifacts"][0]["parts"][0]["text"]),
                         ("TASK_STATE_COMPLETED", "Done: on branch json"))

    def test_a_reply_to_an_agents_request_in_another_conversation_never_completes_its_earlier_one(self):
        self.listening()
        a = chat.send("one", "hermes", role="agent")["id"]                          # the queue
        b = chat.send("two", "hermes", role="agent", thread="claude:other")["id"]  # another conversation
        chat.ack(a, "s1")
        chat.ack(b, "s1")
        chat.send("two's answer", "claude", None, re=[b], to=["hermes"])
        self.assertEqual(chat.a2a_task(a, "hermes")["status"]["state"], "TASK_STATE_WORKING")
        c = chat.send("three", "hermes", role="agent")["id"]                        # its own, after it, the queue
        chat.ack(c, "s1")
        chat.send("three's answer", "claude", None, re=[c], to=["hermes"])
        self.assertEqual(chat.a2a_task(a, "hermes")["status"]["state"], "TASK_STATE_COMPLETED")  # a later turn

    def test_a_reply_with_nobody_listening_is_replied_but_never_ends_the_task(self):
        tok = chat.agent_add("hermes")
        rid = self.rpc("SendMessage", self.msg("go", "q-1"), tok)["result"]["task"]["id"]
        chat.ack(rid, "s1")
        chat.send("On it: started task t-1", "claude", None, re=[rid], to=["hermes"])
        with mock.patch.object(chat, "A2A_ALONE", 0):
            got = self.rpc("GetTask", {"id": rid}, tok)["result"]
        self.assertEqual((got["status"]["state"], got["metadata"]["workbench"]["status"]),
                         ("TASK_STATE_WORKING", "replied"))                    # not terminal: the answer can come
        self.assertNotIn("artifacts", got)
        self.assertEqual(got["status"]["message"]["parts"][0]["text"], "On it: started task t-1")
        chat.send("Done: t-1 accepted", "claude", None, re=[rid], to=["hermes"])
        chat.turn_ended([rid])
        got = self.rpc("GetTask", {"id": rid}, tok)["result"]
        self.assertEqual((got["status"]["state"], got["artifacts"][0]["parts"][0]["text"]),
                         ("TASK_STATE_COMPLETED", "On it: started task t-1\n\nDone: t-1 accepted"))


class Context(Door):
    def project(self, name) -> str:
        d = Path(self.tmp.name) / "src" / name
        (d / ".git").mkdir(parents=True)
        return str(d.resolve())

    def proc(self) -> int:
        p = subprocess.Popen(["sleep", "300"])
        self.addCleanup(p.wait)
        self.addCleanup(p.kill)
        return p.pid

    def test_a_context_id_the_token_may_not_name_continues_in_that_conversations_project_not_the_queue(self):
        app = self.project("app")
        t = chat.thread_register("claude", "s-user", self.proc(), events=self.proc(), cwd=app)[0]
        tok = chat.agent_add("hermes")
        first = self.rpc("SendMessage", self.msg("In app: add --json", "c-1", metadata={"repo": app}), tok)
        self.assertEqual(first["result"]["task"]["contextId"], t)              # found by its project
        self.assertFalse(chat.may_name(t, "hermes", chat.agent_tokens()["hermes"]))  # the user's, not lent
        again = self.rpc("SendMessage", self.msg("and the tests?", "c-2", contextId=t), tok)["result"]["task"]
        self.assertEqual(again["contextId"], t)                                 # as a stock client continues
        self.assertEqual(next(m for m in chat.thread(stamps=True) if m["id"] == again["id"])["thread"], t)


class Checks(Door):
    def test_a2a_takes_the_apis_checks_a_foreign_origin_no_token_a_revoked_one_and_a_foreign_host(self):
        tok = chat.agent_add("hermes")
        body = {"jsonrpc": "2.0", "id": 1, "method": "GetTask", "params": {"id": "x"}}
        self.assertEqual(self.http("POST", "/api/v1/a2a", body, "")[0], 401)
        code, got, _ = self.http("POST", "/api/v1/a2a", body, tok, {"Origin": "http://evil.example"})
        self.assertEqual((code, got["code"]), (403, "foreign_origin"))
        self.assertEqual(self.http("POST", "/api/v1/a2a", body, tok, {"Host": "evil.example"})[0], 403)
        self.assertTrue(chat.agent_may("POST", "/api/a2a") and chat.delegate_may("POST", "/api/a2a"))
        chat.agent_revoke("hermes")
        self.assertEqual(self.http("POST", "/api/v1/a2a", body, tok)[1]["code"], "token_revoked")


if __name__ == "__main__":
    unittest.main()
