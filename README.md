# Azure DevOps -> Python -> Jira Cloud

This service synchronizes Azure DevOps work items to Jira Cloud, one way.
Jira changes do not update Azure DevOps. Python 3.10+ is required.
The CSS in the request is presentation styling and is not needed for this API service.

## Start on Windows

```powershell
cd C:\Users\BenBrahimNidhal\devops-jira-sync
python -m venv .venv
.\.venv\Scripts\python.exe -m pip install -r requirements.txt
```

Fill in `.env` locally with the Azure organization name (not a URL), project,
PAT, Jira site URL, email, API token, project key, and a strong webhook password.
This version uses a Jira Cloud unscoped API token with email/Basic authentication.
Scoped tokens using api.atlassian.com and Jira Data Center are not supported.
Use an Azure PAT with Work Items Read permission. The Jira account needs Browse,
Create, Edit, Assign, and Transition Issues permissions, plus Delete Issues
if deletion is enabled. It must be allowed to assign each mapped user.

```powershell
.\.venv\Scripts\python.exe sync_service.py
```

Local health URL: http://127.0.0.1:8000/health

## Configure Azure DevOps

1. Host this service behind a trusted HTTPS reverse proxy or use an HTTPS tunnel for testing. Azure DevOps cannot reach localhost directly. Do not expose HTTP Basic credentials over plain HTTP.
2. Go to Project settings -> Service hooks -> Create subscription -> Web Hooks.
3. Create subscriptions for Work item created, Work item updated, and Work item deleted, restricted to the configured project.
4. For Work item updated, leave the changed-field filter unrestricted. State and Assigned To changes are included in this event.
5. Set each destination to `https://YOUR-PUBLIC-HOST/webhooks/azure-devops` and set Basic authentication username/password to the matching `.env` values. Use a full resource payload.
6. Test against a disposable real work item. Azure's synthetic test payload may reference a work item that does not exist in your project.

## Status and assignment

Set `STATUS_MAP` to your actual Azure states and Jira status names. A direct
transition to each desired status must be available in Jira's current workflow.
Transitions requiring extra fields are not supported by this starter.

Set `ASSIGNEE_MAP` using Azure identity `uniqueName` (usually email) as the key
and Jira `accountId` as the value, for example:

```dotenv
ASSIGNEE_MAP='{"person@example.com":"their-jira-account-id"}'
```

Find account IDs using Jira's user API or your Jira administrator.
Unassigned Azure items are unassigned in Jira, so Jira must allow unassigned
issues. Missing mappings or unavailable transitions return HTTP 502 instead
of silently reporting a successful sync. Fix the configuration and redeliver
the failed hook from Azure DevOps service-hook history.

Creation/update syncs title, plain-text description, source URL, assignee,
and status. Azure HTML descriptions are converted to text in Jira's required
Atlassian Document Format; formatting and embedded media are not preserved.
Every work item uses `JIRA_ISSUE_TYPE`; custom required Jira fields, attachments,
comments, hierarchy, and initial bulk backfill are not implemented.
An update to an unmapped existing Azure item creates its linked Jira issue.

## Deletion and reliability

Deletion is ignored by default. Set `ALLOW_JIRA_DELETE=true` and restart to
permanently delete the linked Jira issue. Issues with subtasks are deliberately
not deleted. Restoring deleted Azure items is not supported.

Keep `sync.db`: it holds issue mappings, deletion tombstones, event times,
and completed delivery IDs. Duplicate successful deliveries are ignored;
older events are ignored, and updates fetch the latest Azure fields.
Mapping is saved immediately after Jira creation, so retries after an
assignment/status failure reuse that issue.

Run only ONE service process/instance for this database/configuration. The
in-process lock serializes deliveries; it is not a distributed lock. Do not
reuse this database for a different organization or Jira project.
There is no durable job queue or automatic reconciliation. API calls have
timeouts and failures return non-success responses for Azure's delivery retry
mechanism. Monitor hook delivery failures and redeliver when required.
Exactly-once remote writes are not guaranteed: a crash or lost response after
Jira creation but before mapping persistence can create a duplicate on retry.
A crash after remote deletion can also require manual database reconciliation.
For production, add a durable queue, reconciliation, backups, and monitoring.

## Tests (no real tokens or API calls)

```powershell
.\.venv\Scripts\python.exe -m unittest -v test_sync_service
```