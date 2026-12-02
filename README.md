# Agent migration lab

A small page for testing how Lyzr agents (Madison's TPRM agents for now) can be copied from one Lyzr organisation
into another, such as a client's. It has four methods, each one or two clicks, and a button that deletes the copies so
you can test again.

| Method | What it does |
|---|---|
| 1. API to API | Reads the agents from Organisation 1 and creates them in Organisation 2 |
| 2. File | Downloads the agents as a JSON file, then uploads it to create them in Organisation 2 |
| 3. Database | Saves the agents in the lab's database, then pushes them to Organisation 2 with one click |
| 4. Sync (recommended) | Matches agents by name: creates what is missing, updates what changed, leaves the rest |

Lyzr gives every new agent a new ID (its API has no way to choose one), so every method shows the new IDs.

## Settings

Copy `.env.example` to `.env` and fill it in. `.env` is never committed.

| Name | What |
|---|---|
| `MIGRATION_TEST_1` | Lyzr API key of Organisation 1 (where the agents are) |
| `MIGRATION_TEST_2` | Lyzr API key of Organisation 2 (where they are copied to) |
| `LAB_PASSWORD` | Password for the page, any username. Required on Vercel. |
| `DATABASE_URL` | Optional Postgres. Without it, a SQLite file in `data/` is used. |

The keys stay on the server: no page, response or log shows them.

## Run locally

    python3 -m venv .venv && .venv/bin/pip install -r requirements.txt
    .venv/bin/uvicorn lab.server:app --host 127.0.0.1 --port 8020
    # open http://localhost:8020

## Deploy on Vercel

1. vercel.com → **Add New → Project** → import this GitHub repo. Leave the build settings as they are (Vercel finds
   the FastAPI `app` in `index.py`).
2. **Settings → Environment Variables**: add `MIGRATION_TEST_1`, `MIGRATION_TEST_2` and `LAB_PASSWORD`.
3. **Storage → Create Database → Neon (Postgres)**, and connect it to the project. It sets `DATABASE_URL`. Without it,
   Vercel's disk is temporary, so method 3's saved agents can disappear between clicks.
4. **Deployments → Redeploy** so the new variables take effect.

Without `LAB_PASSWORD`, the deployed page refuses every request.

## The agent file (method 2)

JSON, not Excel or CSV: instructions are long multi-line text and some settings are nested.

    {format: "madison.lyzr-agents/1", exported_at, source, count, checksum,
     agents: [{name, registry_key, source_id, fingerprint,
               definition: {agent_role, agent_goal, agent_instructions, model, provider_id, llm_credential_id, ...}}]}

The checksum is a sha256 of `agents`: a file changed after download is refused. The file holds the agents' full
instructions, so treat it like code. `bundles/`, `upload/` and `data/` are not committed.

## Files

- `index.py`: Vercel's entry point.
- `lab/server.py`: the API and the password check.
- `lab/migrate.py`: the four methods, the exact-copy check, and the delete.
- `lab/studio.py`: the Lyzr Studio API client.
- `lab/store.py`: the lab's database (Postgres or SQLite).
- `lab/experiments.py`: a local background test of all four methods. It seeds agents from Madison's code, so it needs
  a madison-backend checkout (`MADISON_BACKEND_DIR`, default `~/Desktop/madison-backend`). The page does not.
- `static/index.html`: the page.
