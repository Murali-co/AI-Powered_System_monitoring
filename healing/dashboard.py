import json
import os
import shutil
from datetime import UTC, datetime

import httpx
import streamlit as st

from healing import laptop_metrics

API = os.getenv("HEALING_API_URL", "http://127.0.0.1:18080").rstrip("/")
VIEWS = [
    "Incident queue",
    "Incident detail",
    "Plan review",
    "Execution and recovery",
    "Laptop health",
]
STATES = [
    "open",
    "investigating",
    "awaiting_approval",
    "approved",
    "executing",
    "verifying",
    "resolved",
    "needs_review",
    "escalated",
]


def request(method, path, **kwargs):
    try:
        response = httpx.request(
            method,
            API + path,
            timeout=5,
            trust_env=False,
            headers={"Authorization": "Bearer " + st.session_state["operator_token"]},
            **kwargs,
        )
        response.raise_for_status()
        return response.json()
    except httpx.HTTPStatusError as exc:
        try:
            body = exc.response.json()
        except ValueError:
            body = None
        detail = body.get("detail") if isinstance(body, dict) else None
        st.error(detail if isinstance(detail, str) else "The API rejected the request.")
    except (httpx.HTTPError, ValueError):
        st.error("The incident API is unavailable.")


def select_incident(incident_id):
    st.session_state["selected_incident"] = incident_id
    st.session_state["view"] = VIEWS[1]


def queue():
    st.title("Incident queue")
    left, middle, right = st.columns(3)
    status = left.selectbox("Status", ["Any", *STATES])
    environment = middle.selectbox("Environment", ["Current", "lab", "staging", "production"])
    severity = right.selectbox("Severity", ["Any", "critical", "warning", "info"])
    service = st.text_input("Service")
    offset = st.number_input("Result offset", min_value=0, step=25)
    params = {
        key: value
        for key, value in {
            "status": status,
            "environment": environment,
            "severity": severity,
            "service": service,
        }.items()
        if value and value not in {"Any", "Current"}
    }
    data = request("GET", "/v1/incidents", params={**params, "offset": offset})
    if data:
        st.caption(f"{data['mode'].upper()} mode")
        if not data["incidents"]:
            st.info("No incidents match these filters.")
        for incident in data["incidents"]:
            with st.container(border=True):
                label, action = st.columns([4, 1], vertical_alignment="center")
                label.subheader(incident["summary"])
                label.caption(
                    " · ".join(
                        [
                            incident["severity"].upper(),
                            incident["environment"],
                            incident["mode"].upper(),
                            incident["service"] or "Unknown service",
                            incident["status"].replace("_", " ").title(),
                        ]
                    )
                )
                action.button(
                    "Open", key=incident["id"], on_click=select_incident, args=(incident["id"],)
                )
        if data["next_offset"] is not None:
            st.caption(f"More results start at offset {data['next_offset']}.")
    with st.expander("Report an incident"):
        asset_data = request("GET", "/v1/assets")
        if not asset_data:
            return
        choices = {item["id"]: item["service"] for item in asset_data["assets"]}
        with st.form("manual_report", clear_on_submit=True):
            asset_id = st.selectbox(
                "Affected asset",
                [None, *choices],
                format_func=lambda key: choices.get(key, "Unknown"),
            )
            reported_severity = st.selectbox("Severity", ["warning", "info", "critical"])
            summary = st.text_area("Observed symptoms", max_chars=1000)
            if st.form_submit_button("Create incident") and summary.strip():
                result = request(
                    "POST",
                    "/v1/incidents",
                    json={
                        "environment": asset_data["environment"],
                        "asset_id": asset_id,
                        "severity": reported_severity,
                        "summary": summary,
                    },
                )
                if result:
                    st.session_state["selected_incident"] = result["id"]
                    st.success(
                        f"Created incident {result['id']}. Open it from the queue or detail view."
                    )


def history(incident_id):
    data = request("GET", f"/v1/incidents/{incident_id}/timeline")
    if data:
        st.dataframe(
            [
                {
                    "Time": item["created_at"],
                    "Event": item["event"],
                    "Actor": item["actor"],
                    "Details": json.dumps(item["detail"], ensure_ascii=False),
                }
                for item in data["events"]
            ],
            width="stretch",
            hide_index=True,
        )


def inspect(incident):
    st.subheader("Hypotheses")
    for hypothesis in incident["hypotheses"]:
        st.write(hypothesis)
    if not incident["hypotheses"]:
        st.caption("No hypotheses recorded.")
    st.subheader("Dependencies")
    if incident["dependencies"]:
        st.dataframe(incident["dependencies"], width="stretch", hide_index=True)
    else:
        st.caption("No registered dependencies.")
    st.subheader("Evidence")
    for item in incident["evidence"]:
        with st.expander(
            f"{item['kind']} · {item['asset_id'] or 'Incident'} · {item['collected_at']}"
        ):
            st.json(item["data"])
            st.caption(item["id"])
    diagnostics = next(
        (
            item["data"]
            for item in incident["evidence"]
            if item["kind"] == "laptop_triage" and "hardware_diagnostics" in item["data"]
        ),
        None,
    )
    if diagnostics:
        st.subheader("Laptop diagnostics")
        st.caption(diagnostics["next_check"])
        for field, label in (
            ("cpu_temperatures", "CPU temperature sensors"),
            ("highest_cpu_processes", "Top processes by lifetime CPU usage"),
            ("gpu_readings", "NVIDIA GPU readings"),
            ("fan_readings", "Fan sensors"),
            ("largest_rss_processes", "Processes by resident memory"),
        ):
            if field in diagnostics["hardware_diagnostics"]:
                st.markdown(f"**{label}**")
                values = diagnostics["hardware_diagnostics"][field]
                if values:
                    st.table(values)
                else:
                    st.caption("No readings available.")
        if memory := diagnostics["hardware_diagnostics"].get("memory"):
            with st.expander("Memory and swap evidence"):
                st.json(memory)
        if compute := diagnostics["hardware_diagnostics"].get("gpu_compute_processes"):
            with st.expander("GPU compute processes"):
                if compute["processes"]:
                    st.table(compute["processes"])
                else:
                    st.caption(
                        "No GPU compute processes reported."
                        if compute["status"] == "available"
                        else "GPU process reporting is unavailable."
                    )
    disk_scan = next(
        (
            item["data"]["disk_scan"]
            for item in incident["evidence"]
            if item["kind"] == "laptop_triage" and "disk_scan" in item["data"]
        ),
        None,
    )
    if disk_scan:
        st.subheader("Disk usage scan")
        st.caption(f"Latest scan status: {disk_scan['scan_status'].replace('_', ' ')}")
        capacity = disk_scan
        capacity_label = "Capacity at scan time"
        if not all(key in disk_scan for key in ("total_bytes", "used_bytes", "free_bytes")):
            # The laptop view and API run on this same host. Use one current measurement
            # rather than mixing current used space with historical capacity numbers.
            try:
                usage = shutil.disk_usage(disk_scan.get("filesystem", "/"))
            except OSError:
                capacity = None
            else:
                capacity = {
                    "total_bytes": usage.total,
                    "used_bytes": usage.used,
                    "free_bytes": usage.free,
                }
                capacity_label = "Current capacity · the older scan omitted used space"
        if capacity is None:
            st.info("Current disk capacity is unavailable.")
        else:
            st.markdown(f"**{capacity_label}**")
            total, used, available, reserved = st.columns(4)
            total.metric("Total", laptop_metrics.gb(capacity["total_bytes"]))
            used.metric("Used", laptop_metrics.gb(capacity["used_bytes"]))
            available.metric("Available", laptop_metrics.gb(capacity["free_bytes"]))
            reserved_bytes = max(
                0, capacity["total_bytes"] - capacity["used_bytes"] - capacity["free_bytes"]
            )
            reserved.metric("Reserved", laptop_metrics.gb(reserved_bytes))
            st.caption("Reserved space is unavailable to regular users.")
        if disk_scan.get("largest_directories"):
            st.table(
                [
                    {
                        "Directory": item["path"],
                        "Allocated": laptop_metrics.gb(item["allocated_bytes"]),
                    }
                    for item in disk_scan["largest_directories"]
                ]
            )
        else:
            st.info("The scan returned no directory totals.")
        if disk_scan["scan_status"] != "complete":
            st.caption("Some directories may be missing because of permissions or the time limit.")
    st.subheader("Timeline")
    history(incident["id"])


def review(incident):
    if not incident["plans"]:
        diagnosis = next(
            (item["data"] for item in incident["evidence"] if item["kind"] == "laptop_triage"),
            None,
        )
        if diagnosis is None:
            st.info("The agent has not proposed a plan.")
            return

        st.subheader("Operator investigation plan")
        st.caption("Read-only review · no executable action proposed")
        st.write(diagnosis.get("next_check", "Review current readings in Laptop health."))
        metric = diagnosis.get("observed_metric")
        if metric and metric.get("value") is not None and metric.get("limit") is not None:
            st.write(
                f"Captured reading: **{metric['value']:.2f}** · "
                f"Configured limit: **{metric['limit']:g}** · "
                f"Sustained duration: **{metric['duration']} seconds**"
            )
        scan = diagnosis.get("disk_scan")
        if scan is not None:
            st.markdown("**Review scanned directories**")
            if scan.get("largest_directories"):
                st.table(
                    [
                        {
                            "Directory": item["path"],
                            "Allocated": laptop_metrics.gb(item["allocated_bytes"]),
                        }
                        for item in scan["largest_directories"]
                    ]
                )
            if scan.get("scan_status") != "complete":
                st.caption("The scan was incomplete. Confirm a candidate before taking action.")
        elif details := diagnosis.get("hardware_diagnostics"):
            with st.expander("Captured hardware evidence"):
                st.json(details)
        st.markdown("**Verify afterward**")
        if diagnosis.get("alert_cleared"):
            st.write(
                "The threshold alert cleared. Confirm that the current reading remains normal."
            )
        elif diagnosis.get("metric") == "disk_free":
            st.write("Recheck available space on the same mount and confirm the alert clears.")
        else:
            st.write("Check the same metric in Laptop health and confirm the alert clears.")
        return
    versions = {plan["version"]: plan for plan in incident["plans"]}
    version = st.selectbox("Plan version", list(versions))
    plan = versions[version]
    st.write(plan["body"]["summary"])
    st.caption(f"Plan digest {plan['digest']}")
    st.write(f"Expires {plan['expires_at']}")
    if plan["body"]["high_impact"]:
        st.info("Two distinct operators must approve this plan.")
    for step in plan["body"]["steps"]:
        with st.container(border=True):
            st.subheader(f"{step['operation']} · {step['target']}")
            st.write(step["impact"])
            st.json(step, expanded=False)
    st.subheader("Recovery checks")
    st.json(plan["body"]["verification"])
    st.caption("Evidence IDs")
    st.write(plan["body"]["evidence_ids"])
    existing = [item for item in incident["decisions"] if item["version"] == version]
    if existing:
        st.dataframe(existing, width="stretch", hide_index=True)
    can_review = (
        incident["status"] == "awaiting_approval"
        and version == max(versions)
        and datetime.fromisoformat(plan["expires_at"]) > datetime.now(UTC)
    )
    if can_review:
        with st.form(f"review-{version}"):
            comment = st.text_area("Decision notes", max_chars=1000)
            approve, reject = st.columns(2)
            choice = "approve" if approve.form_submit_button("Approve", type="primary") else None
            if reject.form_submit_button("Reject"):
                choice = "reject"
            if choice:
                result = request(
                    "POST",
                    f"/v1/incidents/{incident['id']}/plans/{version}/decision",
                    json={"verdict": choice, "digest": plan["digest"], "comment": comment},
                )
                if result:
                    st.success("Decision recorded.")
    else:
        st.info(incident["reason"].replace("_", " ").capitalize())


def execution(incident):
    st.subheader("Step attempts")
    if incident["attempts"]:
        st.dataframe(incident["attempts"], width="stretch", hide_index=True)
    else:
        st.caption("No step attempts yet.")
    st.subheader("Before and after")
    evidence = next((item for item in incident["evidence"] if item["kind"] == "precondition"), None)
    before, after = st.columns(2)
    before.caption("Pre-write evidence")
    if evidence:
        before.json(evidence["data"], expanded=False)
    after.caption("Most recent independent probe")
    if incident["probes"]:
        after.json(incident["probes"][0]["details"], expanded=False)
    st.subheader("Functional probe results")
    if incident["probes"]:
        st.dataframe(
            [
                {key: value for key, value in probe.items() if key != "details"}
                for probe in incident["probes"]
            ],
            width="stretch",
            hide_index=True,
        )
    else:
        st.caption("No independent samples yet.")
    st.subheader("Execution timeline")
    history(incident["id"])


def main():
    st.set_page_config(page_title="Infrastructure incidents", layout="wide")
    st.sidebar.header("Infrastructure incidents")
    st.sidebar.text_input(
        "Operator access token",
        key="operator_token",
        type="password",
        help="Use your lab token or an organization-issued OIDC access token.",
    )
    if not st.session_state["operator_token"]:
        st.title("Infrastructure incidents")
        st.info("Enter your operator access token to view incidents.")
        return
    view = st.sidebar.radio("View", VIEWS, key="view")
    st.sidebar.button("Refresh data")
    if view == "Laptop health":
        laptop_metrics.render()
        return
    if view == VIEWS[0]:
        queue()
        return
    st.title(view)
    incident_id = st.text_input("Incident ID", key="selected_incident").strip()
    if not incident_id:
        st.info("Open an incident from the queue or enter its ID.")
        return
    incident = request("GET", f"/v1/incidents/{incident_id}")
    if not incident:
        return
    st.header(incident["summary"])
    status, severity, mode = st.columns(3)
    status.metric("Status", incident["status"].replace("_", " ").title())
    severity.metric("Severity", incident["severity"].upper())
    mode.metric("Inference", incident["mode"].upper())
    st.caption(f"{incident['environment']} · {incident['reason'].replace('_', ' ')}")
    {VIEWS[1]: inspect, VIEWS[2]: review, VIEWS[3]: execution}[view](incident)


if __name__ == "__main__":
    main()
