"""Workspace reviewer credentials and queue controls."""

from __future__ import annotations

import json
import secrets
from typing import Literal

from fastapi import APIRouter, Depends, HTTPException, Request
from pydantic import AwareDatetime, BaseModel, Field

from app.models import to_utc_iso, utc_now, utc_now_iso
from app.security import hash_api_key

REVIEW_ROUTES = {
    "GET": {
        "/inbox",
        "/inbox/counts",
        "/events",
        "/events/stream",
        "/events/{event_id}",
        "/metrics",
    },
    "POST": {"/events/{event_id}/approve", "/events/{event_id}/reject", "/events/{event_id}/queue"},
}


def authenticate_reviewer(request, candidate):
    with request.app.state.repo.transaction(write=False) as run:
        row = run(
            "SELECT workspace_id,name FROM team_members WHERE key_hash=?",
            (hash_api_key(candidate),),
        ).fetchone()
    if not row:
        raise HTTPException(401, "Invalid reviewer key")
    if request.scope["route"].path not in REVIEW_ROUTES.get(request.method, ()):
        raise HTTPException(403, "Workspace owner access required")
    request.state.actor = "reviewer/" + row["name"]
    request.state.reviewer = True
    request.state.reviewer_key_hash = hash_api_key(candidate)
    return request.app.state.repo.get_workspace(row["workspace_id"])


def reviewer_is_active(repo, workspace_id, key_hash):
    """A long-lived stream must stop sending data after this exact key is revoked."""
    with repo.transaction(write=False) as run:
        return (
            run(
                "SELECT 1 FROM team_members WHERE workspace_id=? AND key_hash=?",
                (workspace_id, key_hash),
            ).fetchone()
            is not None
        )


class Reviewer(BaseModel):
    name: str = Field(pattern=r"^[A-Za-z0-9][A-Za-z0-9_. -]{0,47}$")


class Reconciliation(BaseModel):
    action: str = Field(min_length=1, max_length=64)
    receipt: str = Field(min_length=1, max_length=240, pattern=r"^[^\r\n\x00]+$")
    accepted: bool


class QueueChange(BaseModel):
    review_version: str
    command: Literal["claim", "release", "open", "waiting", "snoozed", "resolved", "restore"]
    due_at: AwareDatetime | None = None


def team_router(auth, limit):
    router = APIRouter()

    @router.get("/team")
    def members(request: Request, ws: str = Depends(auth)):
        if getattr(request.state, "sandbox_readonly", False):
            raise HTTPException(403, "Private workspace required")
        with request.app.state.repo.transaction(write=False) as run:
            return [
                row["name"]
                for row in run(
                    "SELECT name FROM team_members WHERE workspace_id=? ORDER BY name", (ws,)
                ).fetchall()
            ]

    @router.post("/team", dependencies=[Depends(limit)])
    def invite(member: Reviewer, request: Request, ws: str = Depends(auth)):
        key = "sp_review_" + secrets.token_urlsafe(32)
        with request.app.state.repo.transaction() as run:
            created = run(
                """INSERT INTO team_members(workspace_id,name,key_hash)
                          VALUES (?,?,?) ON CONFLICT DO NOTHING""",
                (ws, member.name.strip(), hash_api_key(key)),
            )
            if not created.rowcount:
                raise HTTPException(409, "Reviewer already exists")
        return {"workspace_id": ws, "name": member.name.strip(), "key": key}

    @router.delete("/team/{name}")
    def revoke(name: str, request: Request, ws: str = Depends(auth)):
        with request.app.state.repo.transaction() as run:
            removed = run("DELETE FROM team_members WHERE workspace_id=? AND name=?", (ws, name)).rowcount
            run(
                """UPDATE review_queue SET owner=NULL WHERE owner=? AND event_id IN
                (SELECT event_id FROM events WHERE workspace_id=?)""",
                ("reviewer/" + name, ws),
            )
        if removed:
            # Wake idle streams so they recheck the key before the next inbox event.
            request.app.state.broadcaster.publish(
                "team_changed", workspace_id=ws, event_id="", status="updated"
            )
        return {"revoked": True}

    @router.post("/events/{event_id}/reconcile", dependencies=[Depends(limit)])
    def reconcile(event_id: str, result: Reconciliation, request: Request, ws: str = Depends(auth)):
        """Record externally verified evidence. Never re-send an ambiguous write."""
        reference = result.receipt.strip()
        if not reference:
            raise HTTPException(422, "A provider reference is required")
        key = event_id + ":" + result.action
        status = "executed" if result.accepted else "failed"
        actor = getattr(request.state, "actor", "workspace owner")
        now = utc_now_iso()
        with request.app.state.repo.transaction() as run:
            changed = run(
                """UPDATE delivery_jobs SET status=?,snapshot='{}'
                          WHERE workspace_id=? AND event_id=? AND job_id=? AND status='uncertain'""",
                (status, ws, event_id, key),
            )
            if not changed.rowcount:
                raise HTTPException(409, "No matching uncertain delivery")
            run(
                """UPDATE action_executions SET status=?,external_ref=?,error_msg=NULL,updated_at=?
                   WHERE workspace_id=? AND execution_key=?""",
                (status, reference, now, ws, key),
            )
            run(
                """INSERT INTO event_audit_log(event_id,action,actor,details_json,created_at)
                   VALUES (?,?,?,?,?)""",
                (event_id, "delivery_reconciled", actor, result.model_dump_json(), now),
            )
        request.app.state.broadcaster.publish(
            "event_updated", event_id=event_id, workspace_id=ws, status="approved"
        )
        return {"status": status, "reference": reference}

    @router.post("/events/{event_id}/queue")
    def update(event_id: str, change: QueueChange, request: Request, ws: str = Depends(auth)):
        repo = request.app.state.repo
        actor = getattr(request.state, "actor", "workspace owner")
        cmd = change.command
        with repo.transaction() as run:
            lock = " FOR UPDATE" if repo.postgres else ""
            row = run(
                "SELECT * FROM events WHERE workspace_id=? AND event_id=?" + lock, (ws, event_id)
            ).fetchone()
            if not row:
                raise HTTPException(404, "Event not found")
            event = repo._row_to_event(row)
            if event.review_version != change.review_version or event.status in (
                "queued",
                "processing",
            ):
                raise HTTPException(409, "Refresh the inquiry before changing the queue")
            prev = run("SELECT * FROM review_queue WHERE event_id=?", (event_id,)).fetchone()
            owner = prev["owner"] if prev else None
            if owner and owner != actor and getattr(request.state, "reviewer", False):
                raise HTTPException(409, "Already assigned to another reviewer")
            state = prev["state"] if prev else "open"
            due = prev["due_at"] if prev else None
            if cmd == "claim":
                owner = actor
                if change.due_at:
                    due = to_utc_iso(change.due_at)
            elif cmd == "release":
                owner = None
            elif cmd == "restore":
                if event.status != "processed" or event.intent != "spam":
                    raise HTTPException(409, "Only archived spam can be restored")
                original = event.decision
                if not original:
                    raise HTTPException(409, "No draft available")
                decision = original.model_copy(
                    update={
                        "intent": "other",
                        "draft_reply": "Thanks for reaching out. We have received your message.",
                        "next_action": "Review the restored inquiry and edit the reply.",
                        "requires_human_approval": True,
                    }
                )
                run(
                    """UPDATE events SET status='needs_approval',intent='other',triage_decision_json=?
                       WHERE event_id=?""",
                    (decision.model_dump_json(), event_id),
                )
                state, due = "open", None
            else:
                if cmd == "snoozed" and (not change.due_at or change.due_at <= utc_now()):
                    raise HTTPException(422, "Choose a future wake-up time")
                state, due = cmd, to_utc_iso(change.due_at) if change.due_at else None
            now = utc_now_iso()
            run(
                """INSERT INTO review_queue(event_id,owner,state,due_at) VALUES (?,?,?,?)
                ON CONFLICT(event_id) DO UPDATE SET owner=excluded.owner,
                state=excluded.state,due_at=excluded.due_at""",
                (event_id, owner, state, due),
            )
            run("UPDATE events SET updated_at=? WHERE event_id=?", (now, event_id))
            details = {"owner": owner, "state": state, "due_at": due}
            if cmd == "restore":
                details["previous_intent"] = event.intent
            run(
                """INSERT INTO event_audit_log(event_id,action,actor,details_json,created_at)
                  VALUES (?,?,?,?,?)""",
                (event_id, "queue_" + cmd, actor, json.dumps(details), now),
            )
        request.app.state.broadcaster.publish(
            "event_updated",
            event_id=event_id,
            workspace_id=ws,
            status="needs_approval" if cmd == "restore" else event.status,
        )
        return details

    return router
