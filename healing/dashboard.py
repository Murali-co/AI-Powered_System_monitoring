import json
import os
from datetime import UTC, datetime

import httpx
import streamlit as st

API = os.getenv("HEALING_API_URL", "http://127.0.0.1:18080").rstrip("/")
VIEWS = ["Incident queue", "Incident detail", "Plan review", "Execution and recovery"]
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
        st.error(exc.response.json().get("detail", "The API rejected the request."))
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
    st.subheader("Timeline")
    history(incident["id"])


def review(incident):
    if not incident["plans"]:
        st.info("The agent has not proposed a plan.")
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
