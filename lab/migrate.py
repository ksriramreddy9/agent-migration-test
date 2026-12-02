"""The ways to put a set of agents into a client's organisation, and the checks that they arrived as they were.

Sources (where the definitions come from):
  - an organisation, read live with its key            (method 1: API to API)
  - a bundle file, JSON, kept in git or sent to a client (method 2: agents as a file)
  - the lab's database                                  (method 3: agents kept in a database)
  - Madison's code spec (scripts/lyzr/*_spec.py)         (method 4's usual source of truth)

Ways to write them into the target:
  - "copy": create every agent, every time               (methods 1-3)
  - "sync": match by name - create what is missing, update what changed, leave what is the same
            (method 4: declarative, safe to run again and again)

Studio picks every new agent's id itself (no create takes one), so a migration never keeps ids: it returns the
id map (name -> new id) that Madison's registry needs, and checks each new agent's fingerprint against its source.
"""

from __future__ import annotations

import functools
import hashlib
import json
import os
import re
import sys
import uuid
from datetime import datetime, timezone
from pathlib import Path

from . import store
from .studio import Org, Studio, StudioError, agent_id_of, behaviour, definition, dependencies, differences, fingerprint, order_for_create, remap_managed

#: A madison-backend checkout, needed only to seed agents from Madison's code (lab/experiments.py). The page works
#: without it: it copies whatever TPRM agents Organisation 1 holds.
MADISON_BACKEND = Path(os.environ.get("MADISON_BACKEND_DIR") or Path.home() / "Desktop" / "madison-backend")
BUNDLE_FORMAT = "madison.lyzr-agents/1"


# ---------------------------------------------------------------------------------------------- sources

@functools.cache
def spec_agents() -> tuple[dict, ...]:
    """Madison's TPRM agents as the code declares them (scripts/lyzr/tprm_linker_agents_spec.py), with the id each
    has in Madison's own workspace (app/modules/third_party_risk/agents/__init__.py), read from the files only.
    Empty when there is no madison-backend checkout (e.g. on Vercel)."""
    if not (MADISON_BACKEND / "scripts" / "lyzr" / "tprm_linker_agents_spec.py").exists():
        return ()
    if str(MADISON_BACKEND) not in sys.path:
        sys.path.insert(0, str(MADISON_BACKEND))
    from scripts.lyzr.tprm_linker_agents_spec import AGENTS  # noqa: PLC0415

    registry = _registry_ids()
    out = []
    for a in AGENTS:
        payload = dict(a["payload"])
        key = f"LK_{a['key'].upper()}_AGENT"
        out.append({"name": payload["name"], "registry_key": key, "madison_id": registry.get(a["key"]), "definition": payload})
    return tuple(out)


def _registry_ids() -> dict[str, str]:
    """`AGENTS` in the TPR registry, by spec key - parsed from the file, so the app is never imported."""
    text = (MADISON_BACKEND / "app/modules/third_party_risk/agents/__init__.py").read_text()
    ids: dict[str, str] = {}
    for line in text.splitlines():
        line = line.strip()
        if line.startswith("LK_") and '"' in line and ":" in line:
            name, _, rest = line.partition(":")
            key = name.strip().removeprefix("LK_").removesuffix("_AGENT").lower()
            ids[key] = rest.strip().strip(",").strip('"')
    return ids


def is_tprm(name: str | None) -> bool:
    return bool(name) and (name.startswith("TPRM ") or name in {a["name"] for a in spec_agents()})


def registry_key_for(name: str) -> str | None:
    """The agent's key in Madison's TPR registry: from the spec when it is here, else from the name the spec gives
    every Linker agent ("TPRM Linker - Vendor Finder" -> LK_VENDOR_FINDER_AGENT)."""
    known = next((a["registry_key"] for a in spec_agents() if a["name"] == name), None)
    if known:
        return known
    match = re.fullmatch(r"TPRM Linker - (.+)", name or "")
    return f"LK_{re.sub(r'[^A-Z0-9]+', '_', match.group(1).upper()).strip('_')}_AGENT" if match else None


# ---------------------------------------------------------------------------------------------- bundles

def make_bundle(records: list[dict], source: str) -> dict:
    agents = [
        {"name": r.get("name"), "registry_key": registry_key_for(r.get("name") or ""), "source_id": agent_id_of(r),
         "fingerprint": fingerprint(r), "definition": definition(r)}
        for r in records
    ]
    body = json.dumps(agents, sort_keys=True, default=str)
    return {"format": BUNDLE_FORMAT, "exported_at": datetime.now(timezone.utc).isoformat(timespec="seconds"),
            "source": source, "count": len(agents), "checksum": hashlib.sha256(body.encode()).hexdigest(), "agents": agents}


def read_bundle(bundle: dict) -> list[dict]:
    """A bundle's agents as records, after checking it is one and was not altered on the way."""
    if bundle.get("format") != BUNDLE_FORMAT:
        raise ValueError(f"Not an agent bundle (format {bundle.get('format')!r})")
    body = json.dumps(bundle.get("agents", []), sort_keys=True, default=str)
    if hashlib.sha256(body.encode()).hexdigest() != bundle.get("checksum"):
        raise ValueError("The bundle's checksum does not match its agents: it was changed after export")
    return [{**a["definition"], "_id": a.get("source_id")} for a in bundle["agents"]]


# ---------------------------------------------------------------------------------------------- writing

def plan(desired: list[dict], target: Studio) -> list[dict]:
    """For a sync: what would happen to each desired agent in the target, matched by name."""
    live = {}
    for r in target.list_agents():
        live.setdefault(r.get("name"), r)
    rows = []
    for d in desired:
        name = d.get("name")
        current = live.get(name)
        if current is None:
            rows.append({"name": name, "action": "create", "target_id": None})
        elif not differences(definition(d), current):
            rows.append({"name": name, "action": "unchanged", "target_id": agent_id_of(current)})
        else:
            rows.append({"name": name, "action": "update", "target_id": agent_id_of(current)})
    return rows


def apply(records: list[dict], target: Studio, *, method: str, source: str, mode: str = "copy") -> dict:
    """Write `records` into the target organisation and check every one. `mode` is "copy" (always create) or "sync"
    (create, update or leave, by name). Returns the run: per agent, its source and new id, and whether it matches."""
    run_id = store.start_run(method, source, target.org.label)
    planned = {p["name"]: p for p in plan(records, target)} if mode == "sync" else {}
    id_map: dict[str, str] = {}
    rows: list[dict] = []
    for record in order_for_create(records):
        name, source_id = record.get("name"), agent_id_of(record)
        body = definition(record)
        if body.get("managed_agents"):
            body["managed_agents"] = remap_managed(body["managed_agents"], id_map)
        row = {"name": name, "source_id": source_id, "dependencies": [d for d in dependencies(record) if not d["portable"]]}
        try:
            step = planned.get(name, {"action": "create", "target_id": None})
            if step["action"] == "create":
                new_id = target.create_agent(body)
                store.record_created(target.org.slug, new_id, name, method, run_id)
            elif step["action"] == "update":
                new_id = step["target_id"]
                target.update_agent(new_id, body)
            else:
                new_id = step["target_id"]
            row.update(action=step["action"], target_id=new_id)
            if source_id:
                id_map[source_id] = new_id
            store.map_id(target.org.slug, name, new_id, source_id, run_id)
            arrived = target.get_agent(new_id)
            row["differences"] = differences(record, arrived, id_map)
            row["matches"] = not row["differences"]
            row["source_fingerprint"] = fingerprint(record, id_map)
            row["target_fingerprint"] = fingerprint({k: arrived.get(k) for k in behaviour(record)})
        except StudioError as exc:
            row.update(action="failed", error=str(exc), matches=False)
        rows.append(row)
    outcome = {
        "agents": rows,
        "created": sum(r.get("action") == "create" for r in rows),
        "updated": sum(r.get("action") == "update" for r in rows),
        "unchanged": sum(r.get("action") == "unchanged" for r in rows),
        "failed": sum(r.get("action") == "failed" for r in rows),
        "all_match": all(r.get("matches") for r in rows),
    }
    store.finish_run(run_id, outcome)
    return {"run_id": run_id, "method": method, "source": source, "target": target.org.label, **outcome}


def smoke(target: Studio, agent_id: str) -> dict:
    """One short call to a migrated agent: it answers in its new organisation."""
    session = f"migration-lab-{uuid.uuid4().hex[:8]}"
    try:
        reply = target.run(agent_id, "Health check from the migration lab. Reply with any valid answer to an empty request.", session)
        return {"ok": True, "reply": reply}
    except StudioError as exc:
        return {"ok": False, "error": str(exc)}


def clean_up(target: Studio, copies_of: set[str] | None = None) -> list[dict]:
    """Delete, from the target, the agents this lab created there (store.created) - nothing else. With `copies_of`
    (names of the source's agents), also any agent in the target with one of those names: the lab's ledger may be
    gone (Vercel's disk is temporary), but a copy is still a copy. Only ever used on the test target."""
    rows = store.created_by_lab(target.org.slug)
    if copies_of:
        known = {r["agent_id"] for r in rows}
        rows += [{"agent_id": agent_id_of(r), "name": r.get("name")} for r in target.list_agents()
                 if r.get("name") in copies_of and agent_id_of(r) not in known]
    out = []
    for row in rows:
        try:
            target.delete_agent(row["agent_id"])
            store.mark_deleted(target.org.slug, row["agent_id"])
            out.append({"name": row["name"], "agent_id": row["agent_id"], "deleted": True})
        except StudioError as exc:
            if "HTTP 404" in str(exc):
                store.mark_deleted(target.org.slug, row["agent_id"])
                out.append({"name": row["name"], "agent_id": row["agent_id"], "deleted": True, "note": "already gone"})
            else:
                out.append({"name": row["name"], "agent_id": row["agent_id"], "deleted": False, "error": str(exc)})
    return out


def registry_snippet(org: Org) -> str:
    """What to paste into Madison's TPR registry (or a deployment's id file) for this organisation."""
    lines = []
    for row in store.id_map(org.slug):
        key = registry_key_for(row["name"])
        if key:
            lines.append(f'    {key}: "{row["agent_id"]}",')
    return "\n".join(lines)
