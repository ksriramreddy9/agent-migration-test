"""The migration lab's UI server. The organisations' keys stay in this process: every answer is built from `summary()`
and the lab's own records, never a raw Studio response.

On Vercel every request needs LAB_PASSWORD (HTTP Basic, any username), and with it unset every request is refused.
A local run (listening on 127.0.0.1) needs no password.

    uvicorn lab.server:app --host 127.0.0.1 --port 8020        (local)
    index.py exposes `app` for Vercel
"""

from __future__ import annotations

import base64
import binascii
import hmac
import json
from datetime import datetime, timezone
from typing import Literal

from fastapi import FastAPI, File, HTTPException, Request, UploadFile
from fastapi.responses import HTMLResponse, JSONResponse, Response
from pydantic import BaseModel

from . import migrate, store
from .config import DATA_DIR, ON_VERCEL, ROOT, orgs, setting
from .studio import Studio, StudioError, definition, fingerprint, summary

app = FastAPI(title="Agent migration lab", docs_url=None, redoc_url=None, openapi_url=None)

OrgSlug = Literal["org1", "org2"]
Source = Literal["spec", "org1", "org2", "db"]
PAGE = (ROOT / "static" / "index.html").read_text()


# ---------------------------------------------------------------------------------------------- the password

def _password_ok(header: str | None, password: str) -> bool:
    if not header or not header.startswith("Basic "):
        return False
    try:
        _, _, given = base64.b64decode(header[6:]).decode().partition(":")
    except (binascii.Error, UnicodeDecodeError):
        return False
    return hmac.compare_digest(given.encode(), password.encode())


@app.middleware("http")
async def require_password(request: Request, call_next):
    if not ON_VERCEL:
        return await call_next(request)  # a local run: the server listens on 127.0.0.1 only
    password = setting("LAB_PASSWORD")
    if not password:
        return Response("Set LAB_PASSWORD in the Vercel project's environment variables.", status_code=503)
    if not _password_ok(request.headers.get("authorization"), password):
        return Response("Password needed", status_code=401, headers={"WWW-Authenticate": 'Basic realm="Agent migration"'})
    return await call_next(request)


# ---------------------------------------------------------------------------------------------- helpers

def _org(slug: str):
    org = orgs().get(slug)
    if org is None or not org.ready:
        raise HTTPException(400, f"{slug} has no key: set MIGRATION_TEST_{slug[-1]}")
    return org


@app.exception_handler(StudioError)
async def _studio_error(_, exc: StudioError):
    return JSONResponse({"detail": str(exc)}, status_code=502)


def _records(source: str, names: list[str] | None = None, tprm_only: bool = True) -> tuple[list[dict], str]:
    """The agents a source holds, as full records (server side only), and the source's label."""
    if source == "spec":
        spec = migrate.spec_agents()
        if not spec:
            raise HTTPException(400, "Madison's code spec is not available here")
        records, label = [dict(a["definition"]) for a in spec], "Madison code spec"
    elif source in ("org1", "org2"):
        org = _org(source)
        with Studio(org) as s:
            records = s.list_agents()
        records = [r for r in records if not tprm_only or migrate.is_tprm(r.get("name"))]
        label = org.label
    else:
        records, label = [d["definition"] for d in store.definitions()], "Lab database"
    if names:
        records = [r for r in records if r.get("name") in names]
    return records, label


# ---------------------------------------------------------------------------------------------- reading

@app.get("/api/state")
def state():
    out = {"orgs": [], "database": [], "storage": "Postgres" if store.database_url() else "SQLite"}
    for slug, org in orgs().items():
        entry = {"slug": slug, "label": org.label, "ready": org.ready, "total": None, "tprm": [], "error": None}
        if org.ready:
            try:
                with Studio(org) as s:
                    records = s.list_agents()
                entry["total"] = len(records)
                entry["tprm"] = [summary(r) for r in records if migrate.is_tprm(r.get("name"))]
            except StudioError as exc:
                entry["error"] = str(exc)
        out["orgs"].append(entry)
    out["database"] = [{k: d[k] for k in ("name", "registry_key", "fingerprint", "version", "source", "saved_at")}
                       for d in store.definitions()]
    return out


# ---------------------------------------------------------------------------------------------- the methods

class Move(BaseModel):
    source: Source
    target: OrgSlug
    names: list[str] | None = None


@app.post("/api/method/api")
def method_api(body: Move):
    """Method 1: read the agents from one organisation and create them in the other."""
    if body.source not in ("org1", "org2") or body.source == body.target:
        raise HTTPException(400, "API to API reads one organisation and writes the other")
    records, label = _records(body.source, body.names)
    with Studio(_org(body.target)) as target:
        return migrate.apply(records, target, method="1. API to API", source=label)


@app.get("/api/method/bundle/download")
def bundle_download(source: Source = "org1"):
    """Method 2, step 1: the agents as a JSON file, built now from the source (nothing is kept on the server)."""
    records, label = _records(source)
    bundle = migrate.make_bundle(records, label)
    stamp = datetime.now(timezone.utc).strftime("%Y%m%d-%H%M")
    return Response(json.dumps(bundle, indent=2, default=str), media_type="application/json",
                    headers={"Content-Disposition": f'attachment; filename="tprm-agents-{stamp}.json"'})


@app.post("/api/method/bundle/import/{target}")
async def bundle_import(target: OrgSlug, file: UploadFile = File(...)):
    """Method 2, step 2: create every agent in an uploaded file in the target."""
    try:
        records = migrate.read_bundle(json.loads((await file.read()).decode()))
    except (ValueError, UnicodeDecodeError, AttributeError) as exc:
        raise HTTPException(400, str(exc)) from None
    with Studio(_org(target)) as t:
        return migrate.apply(records, t, method="2. File", source=f"File {file.filename}")


class Save(BaseModel):
    source: Source
    names: list[str] | None = None


@app.post("/api/method/db/save")
def db_save(body: Save):
    """Method 3, step 1: keep the agents' definitions in the lab's database (a new version when one changed)."""
    if body.source == "db":
        raise HTTPException(400, "Save from an organisation or the code spec")
    records, label = _records(body.source, body.names)
    saved = []
    for r in records:
        version = store.save_definition(r["name"], definition(r), fingerprint(r), label, migrate.registry_key_for(r["name"]))
        saved.append({"name": r["name"], "version": version})
    return {"saved": saved, "storage": "Postgres" if store.database_url() else "SQLite"}


@app.post("/api/method/db/push/{target}")
def db_push(target: OrgSlug):
    """Method 3, step 2: create every agent the database holds in the target."""
    records, label = _records("db")
    if not records:
        raise HTTPException(400, "The database holds no agents yet: click step 1 first")
    with Studio(_org(target)) as t:
        return migrate.apply(records, t, method="3. Database", source=label)


@app.post("/api/method/db/clear")
def db_clear():
    store.clear_definitions()
    return {"cleared": True}


@app.post("/api/method/sync/plan")
def sync_plan(body: Move):
    """Method 4, step 1: what a sync would do in the target, agent by agent, before anything is written."""
    records, label = _records(body.source, body.names)
    with Studio(_org(body.target)) as t:
        return {"source": label, "target": t.org.label, "plan": migrate.plan(records, t)}


@app.post("/api/method/sync/apply")
def sync_apply(body: Move):
    """Method 4, step 2: create what is missing, update what changed, leave the rest."""
    records, label = _records(body.source, body.names)
    with Studio(_org(body.target)) as t:
        return migrate.apply(records, t, method="4. Sync", source=label, mode="sync")


# ---------------------------------------------------------------------------------------------- checks and clean-up

class Smoke(BaseModel):
    org: OrgSlug
    agent_id: str


@app.post("/api/smoke")
def smoke(body: Smoke):
    """One short call to an agent, only one of Madison's TPRM agents in that organisation."""
    with Studio(_org(body.org)) as s:
        record = s.get_agent(body.agent_id)
        if not migrate.is_tprm(record.get("name")):
            raise HTTPException(400, "The lab only calls Madison's TPRM agents")
        return {"name": record.get("name"), **migrate.smoke(s, body.agent_id)}


@app.post("/api/cleanup/org2")
def cleanup():
    """Delete from Organisation 2 the copies of Organisation 1's TPRM agents: the ones the lab recorded creating, and
    any other agent there with the name of one of them. Organisation 1 is never cleaned from the page."""
    source, _ = _records("org1")
    with Studio(_org("org2")) as s:
        return {"deleted": migrate.clean_up(s, copies_of={r.get("name") for r in source})}


@app.get("/api/registry/{org}")
def registry(org: OrgSlug):
    return {"org": orgs()[org].label, "snippet": migrate.registry_snippet(orgs()[org]), "ids": store.id_map(org)}


@app.get("/")
def index():
    return HTMLResponse(PAGE, headers={"Cache-Control": "no-store"})


@app.get("/favicon.ico")
def favicon():
    return Response(status_code=204)
