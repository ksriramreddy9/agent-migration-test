"""The migration lab's UI server. Local only (127.0.0.1). The organisations' keys stay in this process: every answer
is built from `summary()` and the lab's own records, never a raw Studio response.

    python -m uvicorn lab.server:app --host 127.0.0.1 --port 8020
"""

from __future__ import annotations

import json
from datetime import datetime, timezone
from pathlib import Path
from typing import Literal

from fastapi import FastAPI, File, HTTPException, UploadFile
from fastapi.responses import FileResponse, JSONResponse, Response
from pydantic import BaseModel

from . import migrate, store
from .config import orgs
from .studio import Studio, StudioError, agent_id_of, definition, fingerprint, summary

ROOT = Path(__file__).resolve().parent.parent
app = FastAPI(title="Agent migration lab", docs_url=None, redoc_url=None, openapi_url=None)

OrgSlug = Literal["org1", "org2"]
Source = Literal["spec", "org1", "org2", "db", "bundle"]


def _org(slug: str):
    org = orgs().get(slug)
    if org is None or not org.ready:
        raise HTTPException(400, f"{slug} has no key in madison-backend/.env")
    return org


def _fail(exc: Exception) -> HTTPException:
    return HTTPException(502, str(exc))


@app.exception_handler(StudioError)
async def _studio_error(_, exc: StudioError):
    return JSONResponse({"detail": str(exc)}, status_code=502)


# ---------------------------------------------------------------------------------------------- reading

def _records(source: str, names: list[str] | None = None, tprm_only: bool = True) -> tuple[list[dict], str]:
    """The agents a source holds, as full records (server side only), and the source's label."""
    if source == "spec":
        records, label = [a["definition"] for a in migrate.spec_agents()], "Madison code spec"
    elif source in ("org1", "org2"):
        org = _org(source)
        with Studio(org) as s:
            records = s.list_agents()
        records = [r for r in records if not tprm_only or migrate.is_tprm(r.get("name"))]
        label = org.label
    elif source == "db":
        records, label = [d["definition"] for d in store.definitions()], "Lab database"
    else:
        path = ROOT / "bundles" / "tprm-agents.json"
        if not path.exists():
            raise HTTPException(400, "No bundle yet: export one first")
        records, label = migrate.read_bundle(json.loads(path.read_text())), f"Bundle {path.name}"
    if names:
        records = [r for r in records if r.get("name") in names]
    return records, label


@app.get("/api/state")
def state():
    o = orgs()
    spec = migrate.spec_agents()
    out = {"orgs": [], "spec": [], "database": [], "runs": store.runs(), "bundle": None, "experiments": None}
    present: dict[str, dict[str, str]] = {}
    for slug, org in o.items():
        entry = {"slug": slug, "label": org.label, "ready": org.ready, "total": None, "tprm": [], "error": None,
                 "lab_created": [r["agent_id"] for r in store.created_by_lab(slug)]}
        if org.ready:
            try:
                with Studio(org) as s:
                    records = s.list_agents()
                entry["total"] = len(records)
                entry["tprm"] = [summary(r) for r in records if migrate.is_tprm(r.get("name"))]
                entry["others"] = sorted({r.get("name") or "" for r in records if not migrate.is_tprm(r.get("name"))})
                present[slug] = {a["name"]: a["id"] for a in entry["tprm"]}
            except StudioError as exc:
                entry["error"] = str(exc)
        out["orgs"].append(entry)
    for a in spec:
        out["spec"].append({
            "name": a["name"], "registry_key": a["registry_key"], "madison_id": a["madison_id"],
            "model": a["definition"].get("model"), "fingerprint": fingerprint(a["definition"]),
            "instructions_chars": len(a["definition"].get("agent_instructions") or ""),
            "in": {slug: present.get(slug, {}).get(a["name"]) for slug in o},
        })
    out["database"] = [{k: d[k] for k in ("name", "registry_key", "fingerprint", "version", "source", "saved_at")}
                       for d in store.definitions()]
    bundle = ROOT / "bundles" / "tprm-agents.json"
    if bundle.exists():
        b = json.loads(bundle.read_text())
        out["bundle"] = {"file": bundle.name, "exported_at": b.get("exported_at"), "source": b.get("source"),
                         "count": b.get("count"), "checksum": (b.get("checksum") or "")[:12]}
    exp = ROOT / "data" / "experiments.json"
    if exp.exists():
        out["experiments"] = json.loads(exp.read_text())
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


class Export(BaseModel):
    source: Source
    names: list[str] | None = None


@app.post("/api/method/bundle/export")
def bundle_export(body: Export):
    """Method 2, step 1: write the agents to a bundle file (also kept in bundles/ for the import button)."""
    if body.source == "bundle":
        raise HTTPException(400, "Export from an organisation, the code spec or the database")
    records, label = _records(body.source, body.names)
    if body.source == "spec":
        records = [{**r} for r in records]
    bundle = migrate.make_bundle(records, label)
    (ROOT / "bundles" / "tprm-agents.json").write_text(json.dumps(bundle, indent=2, default=str))
    return {"file": "tprm-agents.json", "count": bundle["count"], "checksum": bundle["checksum"][:12]}


@app.get("/api/method/bundle/download")
def bundle_download():
    path = ROOT / "bundles" / "tprm-agents.json"
    if not path.exists():
        raise HTTPException(404, "No bundle yet")
    stamp = datetime.now(timezone.utc).strftime("%Y%m%d-%H%M")
    return FileResponse(path, media_type="application/json", filename=f"tprm-agents-{stamp}.json")


@app.post("/api/method/bundle/import/{target}")
async def bundle_import(target: OrgSlug, file: UploadFile | None = File(None)):
    """Method 2, step 2: create every agent in a bundle in the target. Without a file, the last exported bundle."""
    if file is not None:
        try:
            bundle = json.loads((await file.read()).decode())
            records = migrate.read_bundle(bundle)
        except (ValueError, UnicodeDecodeError) as exc:
            raise HTTPException(400, str(exc)) from None
        label = f"Bundle {file.filename}"
    else:
        records, label = _records("bundle")
    with Studio(_org(target)) as t:
        return migrate.apply(records, t, method="2. Bundle file", source=label)


@app.post("/api/method/db/save")
def db_save(body: Export):
    """Method 3, step 1: keep the agents' definitions in the lab's database (a new version when one changed)."""
    if body.source == "db":
        raise HTTPException(400, "Save from an organisation, the code spec or the bundle")
    records, label = _records(body.source, body.names)
    saved = []
    for r in records:
        version = store.save_definition(r["name"], definition(r), fingerprint(r), label, migrate.registry_key_for(r["name"]))
        saved.append({"name": r["name"], "version": version})
    return {"saved": saved}


@app.post("/api/method/db/push/{target}")
def db_push(target: OrgSlug):
    """Method 3, step 2: create every agent the database holds in the target."""
    records, label = _records("db")
    if not records:
        raise HTTPException(400, "The database holds no agents yet: save some first")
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
    org = _org(body.org)
    with Studio(org) as s:
        record = s.get_agent(body.agent_id)
        if not migrate.is_tprm(record.get("name")):
            raise HTTPException(400, "The lab only calls Madison's TPRM agents")
        return {"name": record.get("name"), **migrate.smoke(s, body.agent_id)}


@app.post("/api/cleanup/{org}")
def cleanup(org: OrgSlug):
    """Delete from an organisation only the agents this lab created there."""
    with Studio(_org(org)) as s:
        return {"deleted": migrate.clean_up(s)}


@app.get("/api/registry/{org}")
def registry(org: OrgSlug):
    return {"org": orgs()[org].label, "snippet": migrate.registry_snippet(orgs()[org]), "ids": store.id_map(org)}


@app.get("/")
def index():
    return FileResponse(ROOT / "static" / "index.html", headers={"Cache-Control": "no-store"})


@app.get("/favicon.ico")
def favicon():
    return Response(status_code=204)
