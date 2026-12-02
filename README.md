# Agent migration lab

A local tool to test how Madison's Lyzr agents (TPRM for now) can be moved into a client's Lyzr organisation.
Not part of madison-backend or madison-frontend. It reads Madison's TPRM agent spec and the two test keys from a
madison-backend checkout at `~/Desktop/madison-backend`.

Keys: `MIGRATION_TEST_1` and `MIGRATION_TEST_2` in `~/Desktop/madison-backend/.env`. They stay in the server
process: never logged, stored or sent to the page.

    cd ~/lyzr/agent-migration-lab
    ~/Desktop/madison-backend/.venv/bin/python -m uvicorn lab.server:app --host 127.0.0.1 --port 8020
    # open http://localhost:8020

    ~/Desktop/madison-backend/.venv/bin/python -m lab.experiments   # the background test, writes data/experiments.json

- `lab/studio.py`: Studio API client, record cleaning, fingerprints, dependencies.
- `lab/migrate.py`: the four methods (API to API, bundle file, database, sync) and the checks.
- `lab/store.py`: SQLite (`data/lab.db`): saved definitions with versions, the ledger of agents the lab created (clean-up
  deletes only these), the id map per organisation, run history.
- `static/index.html`: the page: four collapsible methods, each with numbered buttons and a delete-copies button.
- `bundles/`, `upload/`: exported agent files (JSON). Not committed: they hold the agents' full instructions.
- `data/`: the lab's database, log and test results. Not committed.

## The agent file (method 2)

JSON, not Excel or CSV: instructions are long multi-line text and some settings are nested. Shape:
`{format: "madison.lyzr-agents/1", exported_at, source, count, checksum, agents: [{name, registry_key, source_id,
fingerprint, definition: {agent_role, agent_goal, agent_instructions, model, provider_id, llm_credential_id, ...}}]}`.
The checksum is a sha256 of `agents`: a file changed after export is refused.
