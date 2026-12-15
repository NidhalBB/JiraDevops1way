"""One-way Azure DevOps service-hook receiver for Jira Cloud (Python 3.10+)."""

import hmac
import json
import logging
import os
import sqlite3
from contextlib import contextmanager
from datetime import datetime, timezone
from pathlib import Path
from threading import Lock
from urllib.parse import quote, urlparse

import requests
from bs4 import BeautifulSoup
from dotenv import load_dotenv
from flask import Flask, jsonify, request
from werkzeug.exceptions import BadRequest


BASE_DIR = Path(__file__).resolve().parent
EVENTS = {"workitem.created", "workitem.updated", "workitem.deleted"}
LOGGER = logging.getLogger(__name__)


class SyncError(Exception):
    pass


def required(name):
    value = os.getenv(name, "").strip()
    if not value:
        raise ValueError(f"Set {name} in .env before starting the service")
    return value


def json_map(name):
    value = json.loads(os.getenv(name, "{}"))
    if not isinstance(value, dict) or not all(
        isinstance(key, str) and isinstance(item, str) and item
        for key, item in value.items()
    ):
        raise ValueError(f"{name} must be a JSON object of string mappings")
    return value


def load_config():
    load_dotenv(BASE_DIR / ".env")
    config = {name: required(name) for name in (
        "AZURE_DEVOPS_ORG", "AZURE_DEVOPS_PROJECT", "AZURE_DEVOPS_PAT",
        "JIRA_BASE_URL", "JIRA_EMAIL", "JIRA_API_TOKEN", "JIRA_PROJECT_KEY",
        "WEBHOOK_USERNAME", "WEBHOOK_PASSWORD",
    )}
    parsed = urlparse(config["JIRA_BASE_URL"])
    if parsed.scheme != "https" or not parsed.netloc or parsed.username or parsed.query or parsed.fragment:
        raise ValueError("JIRA_BASE_URL must be an HTTPS URL without credentials, query or fragment")
    config["STATUS_MAP"] = json_map("STATUS_MAP")
    config["ASSIGNEE_MAP"] = {key.casefold(): value for key, value in json_map("ASSIGNEE_MAP").items()}
    config["JIRA_ISSUE_TYPE"] = os.getenv("JIRA_ISSUE_TYPE", "Task")
    config["ALLOW_JIRA_DELETE"] = os.getenv("ALLOW_JIRA_DELETE", "false").lower() == "true"
    config["DATABASE_PATH"] = str(BASE_DIR / os.getenv("DATABASE_PATH", "sync.db"))
    return config


def adf_document(text):
    return {"type": "doc", "version": 1, "content": [
        {"type": "paragraph", "content": [{"type": "text", "text": line}]}
        for line in text.splitlines() if line.strip()
    ] or [{"type": "paragraph", "content": []}]}


def event_identity(payload):
    resource = payload.get("resource")
    if not isinstance(resource, dict):
        raise ValueError("resource must be an object")
    revision = resource.get("revision") or {}
    if not isinstance(revision, dict):
        raise ValueError("resource.revision must be an object")
    work_id = resource.get("workItemId") or revision.get("id") or resource.get("id")
    if isinstance(work_id, bool) or not str(work_id).isdigit() or int(work_id) <= 0:
        raise ValueError("resource must contain a positive work item ID")
    event_id = payload.get("id")
    if not isinstance(event_id, str) or not event_id:
        raise ValueError("id must be a nonempty event ID")
    timestamp = datetime.fromisoformat(payload["createdDate"].replace("Z", "+00:00"))
    if timestamp.tzinfo is None:
        raise ValueError("createdDate must include a timezone")
    return int(work_id), event_id, timestamp.astimezone(timezone.utc).isoformat()


class Synchronizer:
    def __init__(self, config):
        self.config = config
        self.lock = Lock()
        self.azure = requests.Session()
        self.azure.auth = ("", config["AZURE_DEVOPS_PAT"])
        self.jira = requests.Session()
        self.jira.auth = (config["JIRA_EMAIL"], config["JIRA_API_TOKEN"])
        self.jira.headers.update({"Accept": "application/json"})
        organization = quote(config["AZURE_DEVOPS_ORG"], safe="")
        project = quote(config["AZURE_DEVOPS_PROJECT"], safe="")
        self.azure_base = f"https://dev.azure.com/{organization}/{project}"
        self.jira_base = config["JIRA_BASE_URL"].rstrip("/") + "/rest/api/3"
        with self.database() as database:
            database.execute("CREATE TABLE IF NOT EXISTS mappings (work_id INTEGER PRIMARY KEY, jira_key TEXT, last_time TEXT, deleted INTEGER NOT NULL DEFAULT 0)")
            database.execute("CREATE TABLE IF NOT EXISTS events (event_id TEXT PRIMARY KEY)")

    @contextmanager
    def database(self):
        connection = sqlite3.connect(self.config["DATABASE_PATH"], timeout=30)
        try:
            with connection:
                yield connection
        finally:
            connection.close()

    def api(self, session, method, url, **kwargs):
        response = session.request(method, url, timeout=(5, 15), allow_redirects=False, **kwargs)
        if not 200 <= response.status_code < 300:
            system = "Azure DevOps" if session is self.azure else "Jira"
            raise SyncError(f"{system} {method} returned HTTP {response.status_code}; check permissions, fields and workflow")
        return response.json() if response.content else {}

    def jira_api(self, method, path, **kwargs):
        return self.api(self.jira, method, self.jira_base + path, **kwargs)

    def fields(self, work_item):
        fields = work_item["fields"]
        work_id = work_item["id"]
        description = BeautifulSoup(fields.get("System.Description", "") or "", "html.parser")
        for element in description(["script", "style"]):
            element.decompose()
        text = description.get_text("\n", strip=True)
        source = f"Azure DevOps work item #{work_id}\n{self.azure_base}/_workitems/edit/{work_id}"
        return {
            "summary": str(fields.get("System.Title") or f"Work item {work_id}")[:255],
            "description": adf_document(f"{text}\n\n{source}"),
        }

    def sync_assignee(self, jira_key, fields):
        identity = fields.get("System.AssignedTo")
        if not identity:
            account_id = None
        else:
            username = identity.get("uniqueName", "") if isinstance(identity, dict) else str(identity)
            if "<" in username and username.endswith(">"):
                username = username.rsplit("<", 1)[1][:-1]
            account_id = self.config["ASSIGNEE_MAP"].get(username.strip().casefold())
            if not account_id:
                raise SyncError("Assigned Azure user is missing from ASSIGNEE_MAP; add their Jira accountId")
        self.jira_api("PUT", f"/issue/{quote(jira_key, safe='')}/assignee", json={"accountId": account_id})

    def sync_status(self, jira_key, state):
        target = self.config["STATUS_MAP"].get(state)
        if not target:
            raise SyncError(f"Azure state {state!r} is missing from STATUS_MAP")
        path = f"/issue/{quote(jira_key, safe='')}"
        current = self.jira_api("GET", path, params={"fields": "status"})
        if current["fields"]["status"]["name"].casefold() == target.casefold():
            return
        transitions = self.jira_api("GET", path + "/transitions")["transitions"]
        for transition in transitions:
            if transition["to"]["name"].casefold() == target.casefold():
                self.jira_api("POST", path + "/transitions", json={"transition": {"id": transition["id"]}})
                return
        raise SyncError(f"No available Jira transition to {target!r}; configure a direct workflow transition")

    def process(self, payload):
        event_type = payload.get("eventType")
        if event_type not in EVENTS:
            return {"status": "ignored", "reason": "unsupported event"}
        work_id, event_id, timestamp = event_identity(payload)
        with self.lock, self.database() as database:
            if database.execute("SELECT 1 FROM events WHERE event_id = ?", (event_id,)).fetchone():
                return {"status": "duplicate"}
            row = database.execute("SELECT jira_key, last_time, deleted FROM mappings WHERE work_id = ?", (work_id,)).fetchone()
            if row and row[1] and timestamp < row[1]:
                return {"status": "ignored", "reason": "older event"}
            jira_key = row[0] if row else None
            if event_type == "workitem.deleted":
                if not self.config["ALLOW_JIRA_DELETE"]:
                    return {"status": "ignored", "reason": "ALLOW_JIRA_DELETE is false"}
                if jira_key and not row[2]:
                    self.jira_api("DELETE", f"/issue/{quote(jira_key, safe='')}", params={"deleteSubtasks": "false"})
                database.execute("INSERT INTO mappings(work_id, jira_key, last_time, deleted) VALUES (?, ?, ?, 1) ON CONFLICT(work_id) DO UPDATE SET last_time=excluded.last_time, deleted=1", (work_id, jira_key, timestamp))
                result = {"status": "deleted" if jira_key else "no linked issue", "jira_key": jira_key}
            else:
                if row and row[2]:
                    return {"status": "ignored", "reason": "work item was deleted; restoration is not supported"}
                work_item = self.api(self.azure, "GET", f"{self.azure_base}/_apis/wit/workitems/{work_id}", params={"api-version": "7.1"})
                fields = self.fields(work_item)
                if jira_key:
                    self.jira_api("PUT", f"/issue/{quote(jira_key, safe='')}", json={"fields": fields})
                else:
                    fields.update({"project": {"key": self.config["JIRA_PROJECT_KEY"]}, "issuetype": {"name": self.config["JIRA_ISSUE_TYPE"]}})
                    jira_key = self.jira_api("POST", "/issue", json={"fields": fields})["key"]
                    database.execute("INSERT INTO mappings(work_id, jira_key) VALUES (?, ?)", (work_id, jira_key))
                    database.commit()
                self.sync_assignee(jira_key, work_item["fields"])
                self.sync_status(jira_key, work_item["fields"]["System.State"])
                database.execute("UPDATE mappings SET last_time = ? WHERE work_id = ?", (timestamp, work_id))
                result = {"status": "synced", "work_item_id": work_id, "jira_key": jira_key}
            database.execute("INSERT INTO events(event_id) VALUES (?)", (event_id,))
            return result


def create_app(config=None):
    app = Flask(__name__)
    app.config.update(config if config is not None else load_config())
    app.config["MAX_CONTENT_LENGTH"] = 1024 * 1024
    synchronizer = Synchronizer(app.config)
    app.extensions["synchronizer"] = synchronizer

    @app.get("/health")
    def health():
        return jsonify({"status": "ok"})

    @app.post("/webhooks/azure-devops")
    def azure_webhook():
        authorization = request.authorization
        valid_user = hmac.compare_digest((authorization.username or "").encode(), app.config["WEBHOOK_USERNAME"].encode()) if authorization else False
        valid_password = hmac.compare_digest((authorization.password or "").encode(), app.config["WEBHOOK_PASSWORD"].encode()) if authorization else False
        if not authorization or authorization.type.lower() != "basic" or not (valid_user and valid_password):
            return jsonify({"error": "Unauthorized"}), 401, {"WWW-Authenticate": 'Basic realm="Azure DevOps webhook"'}
        try:
            payload = request.get_json(silent=True)
            if not isinstance(payload, dict):
                raise BadRequest("Expected a JSON object")
            return jsonify(synchronizer.process(payload))
        except (ValueError, KeyError, TypeError, BadRequest):
            return jsonify({"error": "Invalid webhook payload; include id, createdDate and resource work item ID"}), 400
        except SyncError as error:
            LOGGER.warning("Sync failed: %s", error)
            return jsonify({"error": str(error)}), 502
        except requests.RequestException:
            LOGGER.warning("Upstream API connection failed")
            return jsonify({"error": "Upstream API connection failed; delivery may be retried"}), 502
        except sqlite3.Error:
            LOGGER.error("Local sync database operation failed")
            return jsonify({"error": "Local sync database unavailable"}), 503

    return app


if __name__ == "__main__":
    logging.basicConfig(level=logging.INFO)
    application = create_app()
    from waitress import serve

    serve(application, host=os.getenv("HOST", "127.0.0.1"), port=int(os.getenv("PORT", "8000")), threads=4)