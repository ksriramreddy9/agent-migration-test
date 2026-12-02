"""The background test: seed organisation 1 with Madison's TPRM agents, then move them into organisation 2 every way
the lab knows, check each copy, and delete the copies. Writes data/experiments.json (no keys, no raw records).

    python -m lab.experiments
"""

from __future__ import annotations

import json
import time
from pathlib import Path

from . import migrate, store
from .config import orgs
from .studio import Studio, StudioError, agent_id_of, definition, fingerprint

OUT = Path(__file__).resolve().parent.parent / "data" / "experiments.json"
log: dict = {"steps": []}


def step(title: str, **facts) -> None:
    print(f"- {title}: " + ", ".join(f"{k}={v}" for k, v in facts.items() if not isinstance(v, (list, dict))))
    log["steps"].append({"title": title, **facts})


def tprm_in(studio: Studio) -> list[dict]:
    return [r for r in studio.list_agents() if migrate.is_tprm(r.get("name"))]


def main() -> None:
    o = orgs()
    with Studio(o["org1"]) as org1, Studio(o["org2"]) as org2:
        step("start", org1_agents=len(org1.list_agents()), org2_agents=len(org2.list_agents()))

        # 0. Seed organisation 1 from Madison's code spec (sync: never a duplicate when run again).
        seeded = migrate.apply([a["definition"] for a in migrate.spec_agents()], org1, method="seed from code spec",
                               source="Madison code spec", mode="sync")
        step("seed organisation 1 with the 6 TPRM agents", created=seeded["created"], unchanged=seeded["unchanged"],
             failed=seeded["failed"], all_match=seeded["all_match"], agents=seeded["agents"])
        source = tprm_in(org1)

        # 1. Can a create keep the source's id? Try the fields a client might expect to work.
        probe = definition(source[0])
        attempts = []
        for field in ("_id", "agent_id", "id"):
            body = {**probe, field: agent_id_of(source[0])}
            try:
                new_id = org2.create_agent(body)
                store.record_created("org2", new_id, probe["name"], f"id probe ({field})", None)
                attempts.append({"field": field, "accepted": True, "kept_id": new_id == agent_id_of(source[0])})
            except StudioError as exc:
                attempts.append({"field": field, "accepted": False, "error": str(exc)[:160]})
        step("choose the id on create", attempts=attempts,
             kept=any(a.get("kept_id") for a in attempts))
        migrate.clean_up(org2)

        # 2. Method 1: API to API.
        m1 = migrate.apply(source, org2, method="1. API to API", source=o["org1"].label)
        step("method 1: API to API", created=m1["created"], all_match=m1["all_match"], agents=m1["agents"])
        first = next(r for r in m1["agents"] if r.get("target_id"))
        smoke = migrate.smoke(org2, first["target_id"])
        step("a copied agent answers in organisation 2", agent=first["name"], ok=smoke["ok"],
             reply=smoke.get("reply", smoke.get("error", ""))[:200])
        step("clean-up after method 1", deleted=sum(d["deleted"] for d in migrate.clean_up(org2)))

        # 3. Method 2: bundle file.
        bundle = migrate.make_bundle(source, o["org1"].label)
        path = Path(__file__).resolve().parent.parent / "bundles" / "tprm-agents.json"
        path.write_text(json.dumps(bundle, indent=2, default=str))
        m2 = migrate.apply(migrate.read_bundle(json.loads(path.read_text())), org2, method="2. Bundle file",
                           source=path.name)
        step("method 2: bundle file", bundle=path.name, checksum=bundle["checksum"][:12], created=m2["created"],
             all_match=m2["all_match"], agents=m2["agents"])
        step("clean-up after method 2", deleted=sum(d["deleted"] for d in migrate.clean_up(org2)))

        # 4. Method 3: database.
        for r in source:
            store.save_definition(r["name"], definition(r), fingerprint(r), o["org1"].label, migrate.registry_key_for(r["name"]))
        saved = store.definitions()
        m3 = migrate.apply([{**d["definition"]} for d in saved], org2, method="3. Database", source="lab database")
        step("method 3: database", saved=len(saved), created=m3["created"], all_match=m3["all_match"], agents=m3["agents"])

        # 5. Method 4: declarative sync, run on top of method 3's agents: nothing to do, then one change, then a gap.
        desired = [d["definition"] for d in saved]
        again = migrate.apply(desired, org2, method="4. Sync (second run)", source="lab database", mode="sync")
        step("method 4: sync when the target already matches", created=again["created"], updated=again["updated"],
             unchanged=again["unchanged"])
        changed = [dict(d) for d in desired]
        changed[0]["temperature"] = round(float(changed[0].get("temperature") or 0) + 0.1, 2)
        upd = migrate.apply(changed, org2, method="4. Sync (one agent changed)", source="lab database", mode="sync")
        step("method 4: sync after one agent changed", created=upd["created"], updated=upd["updated"],
             unchanged=upd["unchanged"], all_match=upd["all_match"])
        gone = next(r for r in m3["agents"] if r.get("target_id"))
        org2.delete_agent(gone["target_id"])
        store.mark_deleted("org2", gone["target_id"])
        fill = migrate.apply(desired, org2, method="4. Sync (one agent missing)", source="lab database", mode="sync")
        step("method 4: sync after one agent was deleted in the target", created=fill["created"], updated=fill["updated"],
             unchanged=fill["unchanged"], all_match=fill["all_match"])
        step("registry snippet for organisation 2", snippet=migrate.registry_snippet(o["org2"]))

        # 6. Leave organisation 2 as it was.
        cleaned = migrate.clean_up(org2)
        time.sleep(1)
        left = tprm_in(org2)
        step("clean-up: organisation 2 as it was", deleted=sum(d["deleted"] for d in cleaned), tprm_left=len(left),
             org2_agents=len(org2.list_agents()))
    OUT.write_text(json.dumps(log, indent=2, default=str))
    print(f"\nwritten {OUT}")


if __name__ == "__main__":
    main()
