"""Credential-free registration metadata and session retirement projections."""
from __future__ import annotations


def registration_label(registration):
    return f"{registration['label']} ({registration['client_id']})"


def revocation(data, client_id):
    registration = data.get("registrations", {}).get(client_id)
    return {
        "owner": client_id if registration else None,
        "label": registration_label(registration) if registration else None,
    }


def grant_revocation(data, operation, verified_registration=None):
    owner = operation["client_id"] if operation["kind"] == "refresh" else (verified_registration or operation.get("verified_registration"))
    return revocation(data, owner)


def summarize(data, record):
    unknown = dict(data.get("unknown", {}))
    unknown[record["owner"] or ""] = record
    return {**data, "unknown": unknown}


def pending_refresh(data):
    operation = data.get("grant_pending")
    return operation if operation and operation["kind"] == "refresh" else None


def recover(stored):
    """Return the post-restart state. A pending remote result cannot be replayed."""
    data = stored
    operation = data.get("grant_pending")
    if operation and operation["kind"] == "exchange":
        data = summarize(data, grant_revocation(data, operation))
        data = {**data, "grant_pending": None}
    for record in data.get("revocations", {}).values():
        data = summarize(data, record)
    if data.get("revocations"):
        data = {**data, "revocations": {}}
    return data


def retired(data, reason):
    registrations = dict(data.get("registrations", {}))
    key = data.get("current_registration")
    if key in registrations and reason:
        registrations[key] = {**registrations[key], "reauth_reason": reason}
    return {**data, "connection": None, "identity": None, "registrations": registrations, "grant_pending": None}


def public_revocations(data):
    def row(record, operation_id):
        return {"owner_kind": "registered" if record["owner"] else "unverified",
                "label": record["label"], "state": "pending" if operation_id else "unknown",
                "operation_id": operation_id}

    return [row(record, key) for key, record in data.get("revocations", {}).items()] + [
        row(record, None) for record in data.get("unknown", {}).values()
    ]
