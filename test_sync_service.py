import tempfile
import unittest
from pathlib import Path
from unittest.mock import Mock

from sync_service import SyncError, create_app, event_identity


class SyncTests(unittest.TestCase):
    def setUp(self):
        self.temporary = tempfile.TemporaryDirectory()
        self.addCleanup(self.temporary.cleanup)
        self.config = {
            "AZURE_DEVOPS_ORG": "example", "AZURE_DEVOPS_PROJECT": "Demo Project",
            "AZURE_DEVOPS_PAT": "test-only", "JIRA_BASE_URL": "https://example.atlassian.net",
            "JIRA_EMAIL": "test@example.com", "JIRA_API_TOKEN": "test-only",
            "JIRA_PROJECT_KEY": "DEMO", "JIRA_ISSUE_TYPE": "Task",
            "WEBHOOK_USERNAME": "hook", "WEBHOOK_PASSWORD": "test-only",
            "STATUS_MAP": {"New": "To Do", "Active": "In Progress"},
            "ASSIGNEE_MAP": {"person@example.com": "account-123"},
            "ALLOW_JIRA_DELETE": True,
            "DATABASE_PATH": str(Path(self.temporary.name) / "sync.db"),
        }
        self.app = create_app(self.config)
        self.client = self.app.test_client()
        self.sync = self.app.extensions["synchronizer"]
        self.sync.azure.request = Mock(side_effect=AssertionError("Unexpected real Azure call"))
        self.sync.jira.request = Mock(side_effect=AssertionError("Unexpected real Jira call"))
        self.work_item = {"id": 42, "fields": {
            "System.Title": "Example", "System.Description": "<p>Hello</p><style>hidden</style>",
            "System.State": "New", "System.AssignedTo": {"uniqueName": "Person@example.com"},
        }}
        self.sync.api = Mock(return_value=self.work_item)
        self.sync.jira_api = Mock(side_effect=self.fake_jira)
        self.current_status = "To Do"

    def fake_jira(self, method, path, **kwargs):
        if method == "POST" and path == "/issue":
            return {"key": "DEMO-7"}
        if method == "GET" and path.endswith("/transitions"):
            return {"transitions": [{"id": "31", "to": {"name": "In Progress"}}]}
        if method == "GET":
            return {"fields": {"status": {"name": self.current_status}}}
        return {}

    def payload(self, event="workitem.created", event_id="delivery-1", day="13"):
        return {"eventType": event, "id": event_id, "createdDate": f"2026-10-{day}T10:00:00Z", "resource": {"id": 42}}

    def post(self, payload, authenticated=True):
        return self.client.post("/webhooks/azure-devops", json=payload, auth=("hook", "test-only") if authenticated else None)

    def test_authentication_and_invalid_payload(self):
        self.assertEqual(self.post(self.payload(), False).status_code, 401)
        self.assertEqual(self.post({"eventType": "workitem.created"}).status_code, 400)
        self.sync.api.assert_not_called()

    def test_create_and_duplicate(self):
        self.assertEqual(self.post(self.payload()).json["jira_key"], "DEMO-7")
        fields = self.sync.jira_api.call_args_list[0].kwargs["json"]["fields"]
        self.assertEqual(fields["description"]["type"], "doc")
        self.assertNotIn("hidden", str(fields))
        self.sync.jira_api.assert_any_call("PUT", "/issue/DEMO-7/assignee", json={"accountId": "account-123"})
        count = self.sync.jira_api.call_count
        self.assertEqual(self.post(self.payload()).json["status"], "duplicate")
        self.assertEqual(self.sync.jira_api.call_count, count)

    def test_update_status_and_unassign(self):
        self.post(self.payload())
        self.work_item["fields"]["System.Title"] = "Changed"
        self.work_item["fields"]["System.State"] = "Active"
        self.work_item["fields"].pop("System.AssignedTo")
        payload = self.payload("workitem.updated", "delivery-2", "14")
        payload["resource"] = {"id": 999, "workItemId": 42}
        self.assertEqual(self.post(payload).status_code, 200)
        self.sync.jira_api.assert_any_call("PUT", "/issue/DEMO-7/assignee", json={"accountId": None})
        self.sync.jira_api.assert_any_call("POST", "/issue/DEMO-7/transitions", json={"transition": {"id": "31"}})
        self.assertIn("/workitems/42", self.sync.api.call_args.args[2])

    def test_delete_and_delayed_update(self):
        self.post(self.payload())
        self.assertEqual(self.post(self.payload("workitem.deleted", "delete-1", "14")).json["status"], "deleted")
        self.sync.jira_api.assert_any_call("DELETE", "/issue/DEMO-7", params={"deleteSubtasks": "false"})
        count = self.sync.jira_api.call_count
        self.assertEqual(self.post(self.payload("workitem.updated", "update-old", "12")).json["reason"], "older event")
        self.assertEqual(self.sync.jira_api.call_count, count)

    def test_deletion_disabled(self):
        self.post(self.payload())
        self.app.config["ALLOW_JIRA_DELETE"] = False
        self.assertEqual(self.post(self.payload("workitem.deleted", "delete-1", "14")).json["reason"], "ALLOW_JIRA_DELETE is false")
        self.assertFalse(any(call.args[0] == "DELETE" for call in self.sync.jira_api.call_args_list))

    def test_missing_assignee_retry_reuses_created_issue(self):
        self.app.config["ASSIGNEE_MAP"] = {}
        self.assertEqual(self.post(self.payload()).status_code, 502)
        self.app.config["ASSIGNEE_MAP"] = {"person@example.com": "account-123"}
        self.assertEqual(self.post(self.payload()).status_code, 200)
        creations = [call for call in self.sync.jira_api.call_args_list if call.args == ("POST", "/issue")]
        self.assertEqual(len(creations), 1)

    def test_unavailable_transition_is_not_success(self):
        self.app.config["STATUS_MAP"]["New"] = "Blocked"
        self.assertEqual(self.post(self.payload()).status_code, 502)
        with self.sync.database() as database:
            self.assertEqual(database.execute("SELECT COUNT(*) FROM events").fetchone()[0], 0)

    def test_upstream_errors_are_reported(self):
        self.sync.api.side_effect = SyncError("Azure DevOps GET returned HTTP 403")
        self.assertEqual(self.post(self.payload()).status_code, 502)

    def test_revision_id_shape(self):
        payload = self.payload("workitem.updated")
        payload["resource"] = {"id": 99, "revision": {"id": 42}}
        self.assertEqual(event_identity(payload)[0], 42)


if __name__ == "__main__":
    unittest.main()