"""Read-only Cohort Desk reporting. No participant names or model calls."""
from __future__ import annotations

import asyncio
import hashlib
import time
from collections import Counter
from dataclasses import dataclass
from datetime import UTC, date, datetime
from urllib.parse import quote, urlparse
from zoneinfo import ZoneInfo

import httpx
from azure.identity.aio import DefaultAzureCredential

from app.config import Settings
from app.telemetry import log_event

GRAPH_ROOT = "https://graph.microsoft.com/v1.0"
GRAPH_SCOPE = "https://graph.microsoft.com/.default"
# Deliberately exclude Title, notes, attachments, contact details and consent documents.
REPORT_FIELDS = (
    "Cohort", "Track", "Stage", "IsTest", "RegistrationComplete",
    "ScheduleConfirmed", "TransportConfirmed", "GuardianConsent",
    "NextFollowUp", "FollowUpOwnerLookupId",
)
REQUIRED_FIELDS = {
    "IsTest", "Stage", "RegistrationComplete", "ScheduleConfirmed",
    "TransportConfirmed", "GuardianConsent",
}


class CohortUnavailable(Exception):
    """Safe reason suitable for a user response; never includes upstream bodies."""


def _flag(value: object) -> bool:
    if value is True or value == 1 or str(value).strip().lower() in {"true", "yes"}:
        return True
    if value is False or value == 0 or str(value).strip().lower() in {"false", "no"}:
        return False
    raise CohortUnavailable("The registration list contains an invalid readiness or test flag.")


def _label(value: object, default: str = "Unassigned") -> str:
    return " ".join(str(value or default).split())[:80]


@dataclass(frozen=True)
class CohortSummary:
    registrations: int
    ready: int
    active: int
    completed: int
    withdrawn: int
    followups: int
    overdue: int
    due_today: int
    undated: int
    unassigned: int
    pipeline: int
    pipeline_ready: int
    missing_registration: int
    missing_schedule: int
    missing_transport: int
    missing_consent: int
    pending_cohorts: tuple[tuple[str, int], ...]
    groups: tuple[tuple[str, str, int, int], ...]


def summarize(items: list[dict], today: date) -> CohortSummary:
    rows = []
    for item in items:
        fields = item.get("fields")
        if not isinstance(fields, dict) or not REQUIRED_FIELDS <= fields.keys():
            raise CohortUnavailable("The registration list schema is incomplete. Check the Cohort Desk field mapping.")
        if _flag(fields["IsTest"]):
            continue
        if fields["Stage"] not in {"New", "Active", "Completed", "Withdrawn"}:
            raise CohortUnavailable("The registration list contains an invalid stage.")
        flags = [_flag(fields[name]) for name in ("RegistrationComplete", "ScheduleConfirmed", "TransportConfirmed")]
        ready = all(flags) and fields["GuardianConsent"] in {"Received", "Not required"}
        rows.append((fields, ready))

    stages = Counter(row["Stage"] for row, _ in rows)
    pending = [row for row, ready in rows if row["Stage"] == "New" and not ready]
    pipeline = [(row, ready) for row, ready in rows if row["Stage"] in {"New", "Active"}]
    overdue = due_today = undated = unassigned = 0
    for row in pending:
        value = row.get("NextFollowUp")
        if not value:
            undated += 1
        else:
            try:
                # SharePoint date-only column: retain the stored calendar date.
                due = date.fromisoformat(str(value)[:10])
            except ValueError as exc:
                raise CohortUnavailable("A follow-up date is invalid. Review dates in Cohort Desk.") from exc
            overdue += due < today
            due_today += due == today
        unassigned += not bool(row.get("FollowUpOwnerLookupId"))
    groups: dict[tuple[str, str], list[int]] = {}
    for row, ready in rows:
        key = (_label(row.get("Cohort")), _label(row.get("Track")))
        counts = groups.setdefault(key, [0, 0])
        counts[0] += 1
        counts[1] += ready
    return CohortSummary(
        registrations=len(rows), ready=sum(ready for _, ready in rows),
        active=stages["Active"], completed=stages["Completed"], withdrawn=stages["Withdrawn"],
        followups=len(pending), overdue=overdue, due_today=due_today,
        undated=undated, unassigned=unassigned,
        pipeline=len(pipeline), pipeline_ready=sum(ready for _, ready in pipeline),
        missing_registration=sum(not _flag(row["RegistrationComplete"]) for row, _ in pipeline),
        missing_schedule=sum(not _flag(row["ScheduleConfirmed"]) for row, _ in pipeline),
        missing_transport=sum(not _flag(row["TransportConfirmed"]) for row, _ in pipeline),
        missing_consent=sum(row["GuardianConsent"] not in {"Received", "Not required"} for row, _ in pipeline),
        pending_cohorts=tuple(Counter(_label(row.get("Cohort")) for row in pending).most_common()),
        groups=tuple((cohort, track, *counts) for (cohort, track), counts in sorted(groups.items())),
    )


class CohortClient:
    def __init__(self, settings: Settings) -> None:
        self.settings = settings

    async def _get(self, client: httpx.AsyncClient, credential, url: str, params: dict | None = None) -> dict:
        parsed = urlparse(url)
        if (parsed.scheme != "https" or parsed.netloc != "graph.microsoft.com"
                or not parsed.path.startswith("/v1.0/sites/") or parsed.fragment):
            raise CohortUnavailable("Microsoft returned an unexpected pagination link.")
        for attempt in range(3):
            token = await credential.get_token(GRAPH_SCOPE)
            response = await client.get(url, params=params, headers={"Authorization": f"Bearer {token.token}"})
            if response.status_code in {429, 503, 504} and attempt < 2:
                try:
                    delay = min(3.0, max(0.0, float(response.headers.get("Retry-After", "1"))))
                except ValueError:
                    delay = 1.0
                await asyncio.sleep(delay)
                continue
            if response.status_code in {401, 403}:
                raise CohortUnavailable("Nexus does not have read access to the Cohort Desk list.")
            if response.status_code == 404:
                raise CohortUnavailable("The configured Cohort Desk site or list was not found.")
            if response.status_code >= 400 or response.is_redirect:
                raise CohortUnavailable("Microsoft Graph is unavailable. Try again shortly.")
            try:
                data = response.json()
            except ValueError as exc:
                raise CohortUnavailable("Microsoft returned an invalid response.") from exc
            if not isinstance(data, dict):
                raise CohortUnavailable("Microsoft returned an invalid response.")
            return data
        raise CohortUnavailable("Microsoft Graph is unavailable. Try again shortly.")

    async def read_items(self, client: httpx.AsyncClient, credential) -> list[dict]:
        site_id = self.settings.cohort_site_id
        if not site_id:
            site = urlparse(self.settings.cohort_site_url)
            if site.scheme != "https" or not site.hostname or not site.hostname.endswith(".sharepoint.com"):
                raise CohortUnavailable("The configured Cohort Desk site URL is invalid.")
            resolved = await self._get(client, credential,
                f"{GRAPH_ROOT}/sites/{quote(site.hostname, safe='')}:{quote(site.path.rstrip('/'), safe='/')}",
                {"$select": "id"})
            site_id = resolved.get("id")
            if not isinstance(site_id, str) or not site_id:
                raise CohortUnavailable("Microsoft did not return a SharePoint site ID.")
        url = f"{GRAPH_ROOT}/sites/{quote(site_id, safe=',')}/lists/{quote(self.settings.cohort_list_id, safe='')}/items"
        params = {"$expand": f"fields($select={','.join(REPORT_FIELDS)})", "$top": "200"}
        items: dict[str, dict] = {}
        visited: set[str] = set()
        for _ in range(self.settings.cohort_max_pages):
            if url in visited:
                raise CohortUnavailable("Microsoft returned a repeated page. No partial totals were reported.")
            visited.add(url)
            body = await self._get(client, credential, url, params)
            page = body.get("value")
            if not isinstance(page, list):
                raise CohortUnavailable("Microsoft returned an incomplete registration page.")
            for item in page:
                if not isinstance(item, dict) or not item.get("id"):
                    raise CohortUnavailable("Microsoft returned an invalid registration record.")
                items[str(item["id"])] = item
            next_url = body.get("@odata.nextLink")
            if not next_url:
                return list(items.values())
            if not isinstance(next_url, str):
                raise CohortUnavailable("Microsoft returned an invalid pagination link.")
            url, params = next_url, None
        raise CohortUnavailable("The registration list exceeds the configured page limit. No partial totals were reported.")

    async def summary(self) -> CohortSummary:
        if not self.settings.cohort_graph_enabled:
            raise CohortUnavailable("Live reporting is not enabled on this Nexus deployment.")
        try:
            async with asyncio.timeout(30):
                async with DefaultAzureCredential(
                    managed_identity_client_id=self.settings.azure_client_id,
                    exclude_interactive_browser_credential=True,
                ) as credential, httpx.AsyncClient(timeout=10, follow_redirects=False) as client:
                    items = await self.read_items(client, credential)
            return summarize(items, datetime.now(ZoneInfo("America/New_York")).date())
        except CohortUnavailable:
            raise
        except Exception as exc:
            # Credentials, tenant errors, headers and response bodies must not reach chat/logs.
            raise CohortUnavailable("The live SharePoint connection could not be verified. Check Nexus identity and connectivity.") from exc


def desk_links(settings: Settings) -> str:
    return "\n".join([
        "Cohort Desk: " + settings.cohort_app_url,
        "Follow-up queue: " + settings.cohort_queue_url,
        "Cohort summary: " + settings.cohort_summary_url,
    ])


def today_brief(result: CohortSummary, queue_url: str) -> str:
    if not result.pipeline:
        return "Cohort Desk has no new or active applications to review."
    lines = [f"{result.pipeline_ready} of {result.pipeline} new or active applications have all readiness checks verified."]
    if result.followups:
        lines.append(f"New applications needing follow-up: {result.followups}.")
        for cohort, count in result.pending_cohorts[:3]:
            lines.append(f"• {cohort} ({count})")
        if len(result.pending_cohorts) > 3:
            lines.append(f"Plus {len(result.pending_cohorts) - 3} other cohorts.")
    gaps = [(label, count) for label, count in (
        ("registration", result.missing_registration), ("schedule", result.missing_schedule),
        ("transportation", result.missing_transport), ("guardian consent", result.missing_consent),
    ) if count]
    if gaps:
        lines.append("Still to verify across new and active applications: "
                     + ", ".join(f"{label} ({count})" for label, count in gaps) + ".")
    if result.overdue or result.due_today:
        lines.append(f"Follow up first: {result.overdue} overdue, {result.due_today} due today.")
    if result.unassigned:
        lines.append(f"Assign a staff owner: {result.unassigned}.")
    if result.undated:
        lines.append(f"Set a follow-up date: {result.undated}.")
    if result.followups:
        if not (result.undated or result.overdue or result.due_today):
            lines.append("All pending follow-ups are scheduled for future dates.")
        lines.extend(["", "Open the follow-up queue: " + queue_url])
    elif gaps:
        lines.append("Review the outstanding checks on active applications in /cohort desk.")
    return "\n".join(lines)


def metrics_brief(result: CohortSummary, observed: datetime) -> str:
    local = observed.astimezone(ZoneInfo("America/New_York"))
    lines = [f"Cohort Desk • {local:%b %d, %I:%M %p %Z}",
             f"{result.registrations} applications received • {result.pipeline} new or active"]
    if not result.pipeline:
        return "\n".join(lines + ["No open applications to review."])
    lines.append(f"{result.pipeline_ready} of {result.pipeline} fully verified")
    if result.overdue or result.due_today:
        lines.append(f"Follow up first • {result.overdue} overdue, {result.due_today} due today")
    if result.unassigned or result.undated:
        lines.append(f"Follow-ups • {result.unassigned} without an owner, {result.undated} without a date")
    if all(n == result.pipeline for n in (
        result.missing_registration, result.missing_schedule,
        result.missing_transport, result.missing_consent,
    )):
        lines.append("No registration, schedule, transport or consent checks are marked complete."
                     " Check staff records and the SharePoint sync before contacting families.")
    elif result.pipeline_ready < result.pipeline:
        lines.append(f"Unverified checks • registration {result.missing_registration}, "
                     f"schedule {result.missing_schedule}, transport {result.missing_transport}, "
                     f"consent {result.missing_consent}")
    if result.unassigned or result.undated:
        lines.append("Next • Assign missing owners and dates in /cohort desk.")
    elif result.followups:
        lines.append("Review scheduled outreach in /cohort followups.")
    elif result.pipeline_ready < result.pipeline:
        lines.append("Review active records in /cohort desk.")
    return "\n".join(lines)


async def handle_cohort(payload: str, settings: Settings, client: CohortClient | None = None) -> str:
    mode = payload.strip().lower()
    if mode not in {"", "today", "summary", "followups", "impact", "desk"}:
        return "Usage: /cohort [summary|followups|impact|desk]"
    if mode == "desk":
        return desk_links(settings)
    source_key = hashlib.sha256("|".join((settings.app_env, settings.cohort_site_url.rstrip("/"),
                                        settings.cohort_list_id)).encode()).hexdigest()[:16]
    started = time.perf_counter()
    try:
        result = await (client or CohortClient(settings)).summary()
    except CohortUnavailable as exc:
        log_event("cohort.measurement", schema_version=1, source_key=source_key,
                  status="unavailable", read_seconds=round(time.perf_counter() - started, 3))
        return f"Cohort Desk reporting unavailable: {exc}\nNo counts reported.\n\n{desk_links(settings)}"
    observed_at = datetime.now(UTC).isoformat()
    # Explicit numeric allowlist: never serialize groups, raw rows, names or notes.
    measurements = {name: getattr(result, name) for name in (
        "registrations", "ready", "active", "completed", "withdrawn", "followups",
        "overdue", "due_today", "undated", "unassigned", "pipeline", "pipeline_ready",
        "missing_registration", "missing_schedule", "missing_transport", "missing_consent",
    )}
    log_event("cohort.measurement", schema_version=1, source_key=source_key,
              status="available", observed_at=observed_at,
              read_seconds=round(time.perf_counter() - started, 3), **measurements)
    if mode == "today":
        return today_brief(result, settings.cohort_queue_url)
    if mode == "impact":
        return metrics_brief(result, datetime.fromisoformat(observed_at))
    lines = ["AARI Cohort Desk", "Source: live SharePoint registrations; test records excluded.",
             "Applications count after reaching SharePoint; enrollment still requires staff verification.",
             f"Observed: {observed_at}"]
    if mode != "followups":
        lines += [f"Registrations: {result.registrations} | Ready: {result.ready}",
                  f"Active: {result.active} | Completed: {result.completed} | Withdrawn: {result.withdrawn}",
                  "Counts are registration records, not verified attendance or placements."]
        if result.groups:
            lines.append("\nCohort / track: registrations, ready")
            for cohort, track, total, ready in result.groups[:10]:
                lines.append(f"{cohort} / {track}: {total}, {ready} ready")
            if len(result.groups) > 10:
                lines.append(f"{len(result.groups) - 10} more groups in Cohort summary.")
    lines += [f"\nFollow-up queue (New + Pending): {result.followups}",
              f"Overdue: {result.overdue} | Due today: {result.due_today}",
              f"No date: {result.undated} | No owner: {result.unassigned}",
              "Dates use America/New_York.", "", desk_links(settings)]
    return "\n".join(lines)
