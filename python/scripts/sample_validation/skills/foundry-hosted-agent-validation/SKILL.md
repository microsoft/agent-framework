---
name: foundry-hosted-agent-validation
description: >
  Step-by-step process for validating a Python Foundry hosted agent sample
  (under python/samples/04-hosting/foundry-hosted-agents/) end to end — running
  it locally (native runtime and `azd ai agent run`) and after deploying it to
  an Azure AI Foundry project with `azd`. Use this when asked to validate a hosted
  agent sample.
license: MIT
compatibility: Works with any model that supports tool use.
metadata:
  author: agent-framework-samples
  version: "1.0"
---

# Validating a Foundry Hosted Agent Sample

A hosted agent sample is "validated" when it passes **three** independent
checks, plus cleanup:

1. **Local, native runtime** — run the sample's own entry point
   (`python main.py`) and invoke it over HTTP.
2. **Local, via `azd ai agent run`** — the `azd` local dev loop.
3. **Deployed** — `azd deploy` to Foundry, then invoke the hosted agent.

Each check must succeed for **single-turn** and **multi-turn** (session /
`previous_response_id`) conversation. Always end with **cleanup** of the
agent and temporary project created for the validation.

> Read the sample's own `README.md` and the parent
> `.../foundry-hosted-agents/README.md` first — they define the run/deploy
> commands and any sample-specific payload. This skill captures the process and
> the non-obvious gotchas the READMEs don't.

---

## Inputs you need before starting

Gather these:

- **Foundry project endpoint**, e.g.
  `https://<account>.services.ai.azure.com/api/projects/<project>`.
- **Foundry project resource id** (for non-interactive `azd ai agent init`):
  `/subscriptions/<sub>/resourceGroups/<rg>/providers/Microsoft.CognitiveServices/accounts/<account>/projects/<project>`.
  Find it with `az cognitiveservices account list` + the project name.
- **A real, deployed model name** in that project (e.g. `gpt-4.1-mini`). This is
  often **different** from the model declared in `azure.yaml`. The
  model-free workflow sample does not need one.
- **An existing ACR to reuse** for deployment (login server, e.g.
  `myacr.azurecr.io`). Reusing one avoids `azd provision` creating resources.
- A **unique agent name** for the validation, so deployment does not create a
  new version of an existing agent.

## Tooling / auth

- `az` (logged in: `az login`) and `azd` (logged in: `azd auth login`).
- `azd` 1.36.0 or later and the Foundry extensions: install them with
  `azd extension install microsoft.foundry`.
- `uv` for the native-Python local run. **`python` need not be on PATH** — `uv`
  and `azd ai agent run` provision their own interpreter.
- Container deployment needs a local Docker build or an ACR remote build, with
  the permissions required by the chosen build path.

---

## Phase 0 — Understand the sample

A responses/invocations sample folder typically contains:
`main.py` (entry point + agent `ResponsesHostServer`/`InvocationsHostServer`, or native
`ResponsesWorkflowHostServer`/`InvocationsWorkflowHostServer` with a request-aware factory and parser),
`azure.yaml` (the project and hosted-agent definition used by
`azd ai agent init -t`), `requirements.txt`, `Dockerfile`, `.env.example`.

**The sample is the whole directory whose entry point is `main.py` — not every
`.py` file in it.** Other Python files in (or alongside) a sample folder are
**helper/companion scripts**, not standalone samples. Do **not** treat a helper
script as an individual sample — validate the sample via its `main.py` host, and
run a helper only when the sample's `README.md` calls for it as a setup.

Note the **protocol** (`responses` or `invocations`) from the agent service in
`azure.yaml` — it changes the invoke command (`--protocol invocations`) and the HTTP
path (`/responses` vs the invocations route).

---

## Phase 1 — Local validation, native runtime (Python)

Run from the sample directory.

```bash
uv venv .venv --python 3.12          # 3.12 matches the sample Dockerfile
uv pip install --python .venv/... -r requirements.txt
```

Create `.env` from `.env.example` with the **real** values:

```
FOUNDRY_PROJECT_ENDPOINT="https://<account>.services.ai.azure.com/api/projects/<project>"
FOUNDRY_MODEL="<real-deployed-model>"
```

Start the server (`python main.py`) — it listens on `http://localhost:8088`.
The local Azure credential requires a current `az login`; check the sample's
README for additional authentication requirements.
The sample code prefers `FOUNDRY_MODEL` locally and falls back to the
azd-managed `AZURE_AI_MODEL_DEPLOYMENT_NAME` when hosted.

Invoke (single turn), capture the returned `response_id`, then reuse it for a
follow-up turn to confirm memory:

```bash
curl -X POST http://localhost:8088/responses -H "Content-Type: application/json" \
  -d '{"input": "My name is Tao. Remember it."}'
# take response_id from the JSON, then:
curl -X POST http://localhost:8088/responses -H "Content-Type: application/json" \
  -d '{"input": "What is my name?", "previous_response_id": "<response_id>"}'
```

PowerShell: use `Invoke-WebRequest -Uri http://localhost:8088/responses -Method POST -ContentType application/json -Body '...'`.

**Pass:** HTTP 200, non-empty `output[].content[].text`, and the second turn
recalls the name. Stop the server afterward.

### Recording the playbook (cached replay)

The sample-validation harness caches a **playbook** so future runs replay your
result without an agent. For a hosted-agent sample the playbook is an
agent-authored **Python script** that reproduces **only this Phase 1
native-local smoke test** — never the `azd`/deploy phases (those are
credential- and deployment-bound, non-deterministic, and must not enter the
replay cache).

Emit a self-contained script that the harness runs with the active interpreter
from the `python/` directory (exit code 0 = success). It may import only the
sample's own installed deps, the Python stdlib, and `httpx`. It must:

1. Start the sample server in the **background** with
   `subprocess.Popen([sys.executable, "<sample>/main.py"])` (path relative to
   `python/`; the shared `python/.env` and the process env supply credentials).
2. **Poll** `http://localhost:8088` until the port accepts a connection (bounded
   readiness loop with a timeout), failing if it never comes up.
3. POST turn 1 to the protocol's route (`/responses` for `responses` samples;
   the invocations route for `invocations` samples), capture the `response_id`,
   then POST turn 2 with `previous_response_id` to confirm recall.
4. **Assert** HTTP 200, non-empty `output[].content[].text`, and that turn 2
   recalls the fact from turn 1.
5. **Always** terminate the server in a `finally` block so port 8088 is freed
   (the harness force-kills the process group as a backstop, but the script must
   still clean up). On any failure, print the captured server output before
   exiting non-zero.

Keep the deep three-phase validation (below) for a full manual/`azd` pass; it is
out of scope for the cached playbook.

---

## Phase 2 — Local validation via `azd ai agent run`

### Init the azd project (once)

Run in an **empty temp directory outside the repo** (short path avoids Windows
path-length issues, e.g. `C:\afval\<sample>`). Point `-t` at the **local**
`azure.yaml` so it validates the working-tree sample:

```bash
azd ai agent init -t <path>/azure.yaml --src . \
  --project-id "<project-resource-id>" \
  --model-deployment "<real-deployed-model>" \
  --agent-name "<unique-validation-agent-name>" \
  --no-prompt
```

Omit `--model-deployment` for a model-free sample. With `--src .`, the current
temporary directory is the project root; run subsequent commands there.

> Use a clean sample source without a local `.venv` or credential-bearing `.env`;
> initialization copies the referenced source into the temporary project.

### Fix the model deployment name (critical — see Gotcha 1)

```bash
azd env set AZURE_AI_MODEL_DEPLOYMENT_NAME "<real-deployed-model>"
```

The agent service passes this value to the container. Check any sample-specific
environment values as well.

### Run and invoke locally

```bash
azd ai agent run --no-client           # installs deps and listens on :8088
azd ai agent invoke --local --new-session "My name is Tao. Remember it."
azd ai agent invoke --local "What is my name?"   # same session is reused automatically
```

**Pass:** both invokes return text; the second recalls the name (same
`Session:` id). Stop the `run` process afterward.

---

## Choose a unique validation agent

Pass a unique `--agent-name` during initialization. Reusing an existing name
creates another version of that agent; do not remove an existing agent as a
prerequisite for validating the sample.

---

## Phase 3 — Deploy and validate

### Reuse an existing ACR (avoid provisioning)

For an existing project + model, avoid `azd provision`/`azd up` when the sample
doesn't need other resources: its `azure.yaml` can declare a model deployment
that provisioning would try to create. When container deployment is configured,
reuse an ACR:

```bash
azd env set AZURE_CONTAINER_REGISTRY_ENDPOINT <acr-login-server>   # e.g. myacr.azurecr.io
azd env set AZURE_CONTAINER_REGISTRY_RESOURCE_ID "<acr-resource-id>"
azd deploy
```

Check the ACR permissions for the selected local or remote build path. Code
deployment does not require an ACR. Some samples, such as Foundry Toolbox,
declare connections that `azd provision` must create first; follow their setup
instructions and review the model declarations before provisioning.

### Verify the deployed model env var, then invoke

```bash
azd ai agent show --output json   # check definition.environment_variables.AZURE_AI_MODEL_DEPLOYMENT_NAME
azd ai agent invoke --new-session "My name is Tao. Remember it."
azd ai agent invoke "What is my name?"
```

Use `--output raw` on invoke to see raw SSE events and any failure, e.g.:

```
event: response.failed
... "code": "DeploymentNotFound" ... 404 ...
```

`DeploymentNotFound` means the deployed `AZURE_AI_MODEL_DEPLOYMENT_NAME` points
at a model that isn't deployed. Update the azd model value and redeploy.

**Pass:** agent reaches `status: active`, invoke returns text (not empty, no
`response.failed`), and multi-turn recalls the name.

---

## Cleanup (always)

- Delete only the validation agent created for this run, with explicit approval.
- Delete the temp `azd` project directory.
- Remove `.env`/`.venv` you created in the sample dir; confirm the sample dir is
  pristine (`git status --porcelain <dir>` is empty — `.env`/`.venv` are
  gitignored).
- Stop any leftover local server started for this validation, using its recorded
  process ID. Stopping the shell may leave the child interpreter running.

---

## Gotchas (the parts that waste the most time)

1. **The model deployment name must match the existing project.** Pass
   `--model-deployment` during initialization and verify
   `AZURE_AI_MODEL_DEPLOYMENT_NAME` in the azd environment and in the deployed
   agent.

2. **`azd provision`/`azd up` can create the model deployment** declared in
   `azure.yaml`. Review it before provisioning an existing project.

3. **`python` on PATH is not required.** `uv venv` and `azd ai agent run`
   provision their own interpreter and install `requirements.txt`.

4. **`init -t` copies the referenced source.** Keep local virtual environments
   out of the source to keep the copy clean and fast.

5. **Port 8088 can stay bound after stopping the shell** — stop only the
   interpreter started by this validation, by PID (see Cleanup).

---

## Success checklist

- [ ] Native local run: 200 + non-empty text + multi-turn recall.
- [ ] `azd ai agent run` local: text returned + session reused across invokes.
- [ ] Unique validation agent name selected.
- [ ] `azd deploy` succeeds; agent `status: active`.
- [ ] `azd ai agent show` confirms `AZURE_AI_MODEL_DEPLOYMENT_NAME` = the real
      deployed model.
- [ ] Deployed invoke: text returned (no `response.failed`) + multi-turn recall.
- [ ] Cleanup done: agent deleted, temp project removed, sample dir pristine,
      port 8088 free.
