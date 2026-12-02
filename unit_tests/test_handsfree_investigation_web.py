import json
import re
import unittest
from html.parser import HTMLParser
from threading import Event

from services.handsfree.investigation_web import create_app


class TestInvestigationWeb(unittest.TestCase):
    def setUp(self):
        self.calls = []
        self.log_domains = []
        def runner(comment, root, **kwargs):
            self.calls.append((comment, kwargs["history"], kwargs["description"], kwargs.get("log_text", "")))
            self.log_domains.append(kwargs.get("log_domain"))
            kwargs["progress"]({"role": "ORCHESTRATOR", "phase": "started", "message": "Classifying"})
            kwargs["progress"]({"role": "ORCHESTRATOR", "phase": "completed", "message": "Question"})
            return {"reviewer_draft": "Internal answer", "state": {"status": "COMPLETED", "usage_calls": []}}
        self.app = create_app(llm_factory=lambda: object(), runner=runner)
        self.client = self.app.test_client()
        page = self.client.get("/")
        self.token = re.search(r'name="demo-token" content="([^"]+)"', page.get_data(as_text=True)).group(1)

    def test_page_load_does_not_run_models(self):
        self.assertEqual(self.calls, [])
        page = self.client.get("/")
        self.assertIn(b"Multi-Agent Investigation", page.data)
        self.assertIn("no-store", page.headers["Cache-Control"])

    def test_page_has_message_optional_context_and_no_route_selection(self):
        class Elements(HTMLParser):
            def __init__(self):
                super().__init__()
                self.textareas = []
                self.required = []
                self.sample_buttons = []
            def handle_starttag(self, tag, attrs):
                attrs = dict(attrs)
                if tag == "textarea":
                    self.textareas.append(attrs.get("id"))
                    if "required" in attrs:
                        self.required.append(attrs.get("id"))
                if tag == "button" and "data-example" in attrs:
                    self.sample_buttons.append(attrs["data-example"])
        elements = Elements()
        page = self.client.get("/").get_data(as_text=True)
        elements.feed(page)
        self.assertEqual(elements.textareas, ["comment", "history", "description", "log-excerpt"])
        self.assertEqual(elements.required, ["comment"])
        self.assertEqual(elements.sample_buttons, [])
        self.assertNotIn('<details id="evidence-details"', page)

    def test_stream_contains_real_progress_and_answer(self):
        response = self.client.post("/run", json={"comment": "What is DFS?", "history": ["Earlier comment"],
                             "description": "Synthetic background"},
                                    headers={"X-Demo-Token": self.token})
        self.assertEqual(response.status_code, 200)
        events = [json.loads(line) for line in response.get_data(as_text=True).splitlines()]
        self.assertEqual(events[-1]["type"], "end")
        self.assertTrue(any(event.get("role") == "ORCHESTRATOR" for event in events))
        result = next(event["result"] for event in events if event["type"] == "result")
        self.assertEqual(result["reviewer_draft"], "Internal answer")
        self.assertEqual(self.calls, [("What is DFS?", ["Earlier comment"], "Synthetic background", "")])

    def test_context_can_be_omitted(self):
        response = self.client.post("/run", json={"comment": "What is DFS?"},
                                    headers={"X-Demo-Token": self.token})
        response.get_data()
        self.assertEqual(self.calls, [("What is DFS?", [], "", "")])

    def test_scoped_log_excerpt_is_forwarded_to_the_demo_runner(self):
        response = self.client.post("/run", json={"comment": "Wi-Fi disconnects", "log_text": "parsed log", "log_domain": "bt"},
                                    headers={"X-Demo-Token": self.token})
        response.get_data()
        self.assertEqual(self.calls, [("Wi-Fi disconnects", [], "", "parsed log")])
        self.assertEqual(self.log_domains, ["bt"])

    def test_rejects_cross_origin_missing_token_and_bad_input(self):
        self.assertEqual(self.client.post("/run", json={"comment": "Hello"}).status_code, 403)
        headers = {"X-Demo-Token": self.token, "Origin": "https://other.invalid"}
        self.assertEqual(self.client.post("/run", json={"comment": "Hello"}, headers=headers).status_code, 403)
        for data in ({"comment": ""}, {"comment": "test", "history": "invalid"},
                     {"comment": "x" * 4001}, {"comment": "test", "history": [5]},
                     {"comment": "test", "log_text": "x" * 100001}, {"comment": "test", "log_domain": "other"}):
            with self.subTest(data=data):
                self.assertEqual(self.client.post("/run", json=data,
                    headers={"X-Demo-Token": self.token}).status_code, 400)
        self.assertEqual(self.calls, [])

    def test_refuses_untrusted_host(self):
        self.assertEqual(self.client.get("/", headers={"Host": "other.invalid"}).status_code, 403)

    def test_only_one_run_can_execute_at_a_time(self):
        release = Event()
        def runner(comment, root, **kwargs):
            release.wait(5)
            return {"reviewer_draft": "Done", "state": {"status": "COMPLETED", "usage_calls": []}}
        app = create_app(llm_factory=lambda: object(), runner=runner)
        client = app.test_client()
        token = re.search(r'name="demo-token" content="([^"]+)"', client.get("/").get_data(as_text=True)).group(1)
        headers = {"X-Demo-Token": token}
        first = client.post("/run", json={"comment": "First"}, headers=headers, buffered=False)
        try:
            second = app.test_client().post("/run", json={"comment": "Second"}, headers=headers)
            self.assertEqual(second.status_code, 409)
        finally:
            release.set()
            first.get_data()
            first.close()

    def test_worker_failure_is_sanitized_and_releases_run(self):
        def failing_factory():
            raise RuntimeError("credential must not be exposed")
        app = create_app(llm_factory=failing_factory)
        client = app.test_client()
        token = re.search(r'name="demo-token" content="([^"]+)"', client.get("/").get_data(as_text=True)).group(1)
        for _attempt in range(2):
            response = client.post("/run", json={"comment": "Hello"}, headers={"X-Demo-Token": token})
            output = response.get_data(as_text=True)
            self.assertNotIn("credential must not be exposed", output)
            self.assertIn('"type": "error"', output)
            self.assertEqual(response.status_code, 200)


if __name__ == "__main__":
    unittest.main()