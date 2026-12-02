"""Lyzr Agent Studio, as the migration lab talks to it: one organisation = one API key.

Every call goes through `Studio`, which never logs or returns its key, and every agent record is cleaned before it
leaves this module: `definition()` is what can be re-created in another organisation (server-owned and
organisation-bound fields removed), `summary()` is what a browser may see (an allowlist - never the raw record).
"""

from __future__ import annotations

import hashlib
import json
from dataclasses import dataclass
from typing import Any

import httpx

STUDIO = "https://agent-prod.studio.lyzr.ai"
AGENTS = f"{STUDIO}/v3/agents/"
INFERENCE = f"{STUDIO}/v3/inference/chat/"

#: Studio sets these itself, or they belong to the organisation the agent is in: never sent on a create.
SERVER_OWNED = {
    "_id", "id", "agent_id", "created_at", "updated_at", "created_by", "access_level", "is_owner",
    "a2a_card", "test_prompts_signature", "test_prompts_updated_at", "api_key",
}

#: What decides how an agent behaves: two agents with the same values here answer the same way. The fingerprint is
#: taken over these (after IDs are mapped), so "copied exactly" is checked, not assumed.
BEHAVIOUR = (
    "name", "description", "agent_role", "agent_goal", "agent_instructions", "agent_context", "agent_output",
    "examples", "provider_id", "model", "llm_credential_id", "temperature", "top_p", "response_format",
    "features", "tools", "tool_configs", "tool_usage_description", "managed_agents", "max_iterations",
)

#: The only fields a browser is sent.
SUMMARY = ("name", "description", "provider_id", "model", "llm_credential_id", "temperature", "created_at", "updated_at")


@dataclass(frozen=True)
class Org:
    """One Studio organisation, reached with its own key. `label` is all that is ever shown of it."""

    slug: str
    label: str
    key: str

    @property
    def ready(self) -> bool:
        return bool(self.key)


class StudioError(RuntimeError):
    """A Studio call failed. The message carries the status and a short, key-free reason."""


def _redact(text: str, key: str) -> str:
    return text.replace(key, "[key]") if key else text


class Studio:
    def __init__(self, org: Org, timeout: float = 90):
        self.org = org
        self._client = httpx.Client(timeout=timeout, headers={"x-api-key": org.key, "Content-Type": "application/json"})

    def __enter__(self) -> "Studio":
        return self

    def __exit__(self, *exc) -> None:
        self._client.close()

    def _call(self, method: str, url: str, **kw) -> Any:
        try:
            response = self._client.request(method, url, **kw)
        except httpx.HTTPError as exc:
            raise StudioError(f"{self.org.label}: {type(exc).__name__}") from None
        if response.status_code >= 400:
            reason = _redact(response.text[:300], self.org.key)
            raise StudioError(f"{self.org.label}: HTTP {response.status_code} {reason}")
        return response.json() if response.content else None

    # ---- agents
    def list_agents(self) -> list[dict]:
        return self._call("GET", AGENTS) or []

    def get_agent(self, agent_id: str) -> dict:
        return self._call("GET", f"{AGENTS}{agent_id}")

    def create_agent(self, body: dict) -> str:
        data = self._call("POST", AGENTS, json=body) or {}
        agent_id = data.get("agent_id") or data.get("_id") or data.get("id")
        if not agent_id:
            raise StudioError(f"{self.org.label}: create answered without an agent id ({sorted(data)})")
        return agent_id

    def update_agent(self, agent_id: str, body: dict) -> None:
        """Read-modify-write, as scripts/lyzr/studio.py does: fields Studio holds and the body leaves out survive."""
        current = {k: v for k, v in self.get_agent(agent_id).items() if k not in SERVER_OWNED}
        current.update(body)
        self._call("PUT", f"{AGENTS}{agent_id}", json=current)

    def delete_agent(self, agent_id: str) -> None:
        self._call("DELETE", f"{AGENTS}{agent_id}")

    def run(self, agent_id: str, message: str, session_id: str) -> str:
        body = {"user_id": "migration-lab", "agent_id": agent_id, "session_id": session_id, "message": message}
        data = self._call("POST", INFERENCE, json=body) or {}
        return str(data.get("response", ""))[:400]


# ---- what an agent is, apart from where it lives

def agent_id_of(record: dict) -> str | None:
    return record.get("_id") or record.get("agent_id") or record.get("id")


def definition(record: dict) -> dict:
    """What it takes to create this agent again somewhere else."""
    return {k: v for k, v in record.items() if k not in SERVER_OWNED and v is not None}


def summary(record: dict) -> dict:
    out = {k: record.get(k) for k in SUMMARY}
    out["id"] = agent_id_of(record)
    out["instructions_chars"] = len(record.get("agent_instructions") or "")
    out["fingerprint"] = fingerprint(record)
    out["dependencies"] = dependencies(record)
    return out


def _norm(value: Any) -> Any:
    """Studio stores 0 as 0.0 and 1 as 1.0: compare numbers as numbers."""
    if isinstance(value, bool):
        return value
    if isinstance(value, (int, float)):
        return float(value)
    if isinstance(value, list):
        return [_norm(v) for v in value]
    if isinstance(value, dict):
        return {k: _norm(v) for k, v in value.items()}
    return value


def behaviour(record: dict, id_map: dict[str, str] | None = None) -> dict:
    """The fields that decide how the agent behaves, as set (a field left unset takes Studio's default, e.g.
    max_iterations 25, so it is not part of what was asked for), numbers normalised and managed agents mapped."""
    body = {k: _norm(record.get(k)) for k in BEHAVIOUR if record.get(k) is not None}
    if id_map and body.get("managed_agents"):
        body["managed_agents"] = remap_managed(body["managed_agents"], id_map)
    return body


def fingerprint(record: dict, id_map: dict[str, str] | None = None) -> str:
    """A short hash of how the agent behaves. With `id_map` (source id -> target id), managed agents are compared by
    the id they were given in the target."""
    canonical = json.dumps(behaviour(record, id_map), sort_keys=True, default=str, separators=(",", ":"))
    return hashlib.sha256(canonical.encode()).hexdigest()[:12]


def differences(source: dict, target: dict, id_map: dict[str, str] | None = None) -> list[str]:
    """The behaviour fields the source sets that the target does not hold the same: empty for a faithful copy."""
    want = behaviour(source, id_map)
    have = {k: _norm(target.get(k)) for k in want}
    return [k for k in want if json.dumps(want[k], sort_keys=True, default=str) != json.dumps(have[k], sort_keys=True, default=str)]


def remap_managed(managed: list, id_map: dict[str, str]) -> list:
    out = []
    for m in managed or []:
        if isinstance(m, dict):
            m = dict(m)
            for field in ("id", "agent_id"):
                if m.get(field) in id_map:
                    m[field] = id_map[m[field]]
        out.append(m)
    return out


def dependencies(record: dict) -> list[dict]:
    """What the agent needs from the organisation it runs in, besides itself - each one has to exist in the target."""
    found: list[dict] = []
    credential = record.get("llm_credential_id")
    if credential:
        built_in = str(credential).startswith("lyzr_")
        found.append({"kind": "credential", "ref": credential, "portable": built_in,
                      "note": "Lyzr's own credential, in every organisation" if built_in else "The target needs this credential, or a mapping to its own"})
    for m in record.get("managed_agents") or []:
        ref = m.get("id") or m.get("agent_id") if isinstance(m, dict) else m
        found.append({"kind": "managed agent", "ref": ref, "portable": True, "note": "Copied first, then its id is mapped"})
    for f in record.get("features") or []:
        kind = (f.get("type") if isinstance(f, dict) else str(f)) or "feature"
        text = json.dumps(f, default=str)
        rag = "rag" in text.lower() or "knowledge" in kind.lower()
        found.append({"kind": f"feature: {kind}", "ref": kind, "portable": not rag,
                      "note": "Knowledge base ids belong to the source organisation: recreate the KB in the target and map it" if rag else "Carried as is"})
    for t in (record.get("tools") or []) + (record.get("tool_configs") or []):
        ref = t.get("name") or t.get("tool_name") or t.get("id") if isinstance(t, dict) else t
        found.append({"kind": "tool", "ref": ref, "portable": False, "note": "Tools and their credentials are set up per organisation"})
    return found


def order_for_create(records: list[dict]) -> list[dict]:
    """Managed (sub) agents before the agents that call them, so their new ids exist when a manager is created. A
    record with no id yet (from a code spec) has no one depending on it by id, and keeps its place."""
    by_id = {agent_id_of(r): r for r in records if agent_id_of(r)}
    done: set[int] = set()
    ordered: list[dict] = []

    def visit(r: dict, path: tuple = ()) -> None:
        if id(r) in done or id(r) in path:
            return
        for m in r.get("managed_agents") or []:
            child = by_id.get(m.get("id") or m.get("agent_id")) if isinstance(m, dict) else by_id.get(m)
            if child is not None:
                visit(child, path + (id(r),))
        done.add(id(r))
        ordered.append(r)

    for r in records:
        visit(r)
    return ordered
