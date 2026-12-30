# Portage: Multi-City Trip Planner

Portage plans multi-city trips in India around one budget for the whole group. It prices rides, hotels, meals and local travel, checks that the connections work, and shows cheaper options when the trip costs too much. An optional assistant searches for those options with a tool-calling model, and changes nothing without your approval.

It is a planning prototype. **It books nothing.**

**Live demo:** https://portage-trip-planner.onrender.com/ (planner only; the assistant is switched off there)

## What it does

- **Any city or town in India.** About 7,200 places with 1,000 people or more, including old names and other spellings (Bombay, Madras, Panjim). Up to five cities and seven nights.
- **Budget-aware planning.** Transport, hotel rooms and tax, meals, local travel and an 8% contingency, for the whole group.
- **Connection checks.** Departure and arrival times, transfer buffers and overnight travel.
- **Honest price labels.** Every price is marked live, sample, estimated or calculated.
- **Assistant with approval.** Proposes fewer nights, fewer cities or another order. You approve or reject.
- **Destination notes.** Quotes Wikivoyage about your cities, with source and licence.
- **Evaluation suite.** Checks the application's rules separately from the model's success.

## Architecture

```mermaid
flowchart LR
    B[Browser] --> W[Django web]
    W -->|trip request| G[Go planner]
    W -->|queued run| D[(PostgreSQL + pgvector)]
    K[Agent worker] --> D
    K -->|tool calls| G
    K -->|Converse API| M[Amazon Bedrock or demo stand-in]
```

| Part | Responsibility |
| --- | --- |
| Go planner (`gate/`) | All money, dates, hotel nights and connection checks |
| Django (`web/`) | Forms, APIs, storage, the itinerary summary and the assistant's answers |
| Agent worker | Runs assistant requests in the background |
| Model | Chooses which tools to call. Its own words are never shown |

## Design decisions

- **The model is not trusted with facts.** Code prices the requested trip first, checks every plan the model tries against the user's requirements, and writes the answer. A model cannot raise the budget, change the date or drop a traveller.
- **Changes need consent.** A trip with fewer nights or cities is only ever offered as an alternative.
- **Runs are bounded.** At most 12 model calls, 3 `plan_trip` attempts and 20 tool calls, with time limits on each run.
- **Runs are durable.** A web request only queues a row. A worker claims it with a lease, so a dead worker's run is marked failed instead of hanging.
- **Notes are data.** Retrieved text is shown as quotations and cannot change a price or a rule.
- **No model prose in the planner.** The itinerary summary is a template filled from the validated plan.

## Run it

### With Docker

```bash
git clone https://github.com/anveshas/Portage-Trip-Planner.git
cd Portage-Trip-Planner
AGENT_PROVIDER=demo docker compose up --build -d --wait
```

Open http://127.0.0.1:8000. `demo` mode uses a scripted stand-in: no AI model, no AWS account, no cost. Leave `AGENT_PROVIDER` unset to turn the assistant off.

```bash
docker compose stop   # stop and keep your data
docker compose down   # remove the containers; saved trips are lost
```

The Compose file is for local use only: it has a development secret and accepts any host name. If you have a database from an earlier version that used `postgres:16-alpine`, [upgrade it first](WORKFLOW.md#upgrading-the-database-from-step-3).

### Without Docker

Needs Go 1.22 or later and Python 3.12.

```bash
python3.12 -m venv .venv
.venv/bin/pip install -r web/requirements.txt
```

Then use three terminals, each starting in the repository root:

```bash
# 1: the Go planner, on port 8080
cd gate && go run ./cmd/gate

# 2: the web app, on port 8000 (SQLite)
cd web && ../.venv/bin/python manage.py migrate
AGENT_PROVIDER=demo ../.venv/bin/python manage.py ingest_notes
AGENT_PROVIDER=demo ../.venv/bin/python manage.py runserver 127.0.0.1:8000

# 3: the assistant's worker
cd web && AGENT_PROVIDER=demo ../.venv/bin/python manage.py run_agent_worker
```

### Try this

Keep the default trip (Delhi, then Jaipur and Mumbai, two travellers), set the budget to ₹40,000 and choose **Plan with the assistant**. It reports that the trip as requested is over budget and offers smaller trips to approve or reject.

## Test and evaluate

```bash
cd gate && go test ./... && go vet ./... && cd ..
cd web && ../.venv/bin/python manage.py test            # needs Go; uses port 18082
./scripts/verify_image.sh                               # from the root; needs Docker
```

With the Go planner running:

```bash
cd web && ../.venv/bin/python manage.py evaluate_agent  # offline: free, no AWS
```

The evaluation runs 37 cases and reports two things separately: whether the application followed its rules, and whether the model completed its task. A dead model can pass the first and cannot pass the second. See [a sample report](web/trips/evaluation/sample_report.md).

CI runs the Go and Django tests, the pgvector search tests and the container image check.

## Deploying

The root [`Dockerfile`](Dockerfile) runs the planner, the web app and (when the assistant is on) the worker in one container, for a host such as Render, with a managed PostgreSQL such as Neon. The database must offer the `vector` extension.

| Variable | Use |
| --- | --- |
| `DATABASE_URL` | PostgreSQL connection string |
| `DJANGO_SECRET_KEY` | a private random value (required) |
| `DJANGO_ALLOWED_HOSTS` | host names; Render's own host name is added automatically |
| `DJANGO_HTTPS` | `1` behind a proxy that ends TLS |
| `AGENT_PROVIDER` | `off` (default), `demo` or `bedrock` |

`bedrock` also needs AWS credentials and access to the models, and costs money. `k8s/portage.yaml` is a sketch that has never been applied and has no worker.

## Optional integrations

- **Amadeus:** set `AMADEUS_CLIENT_ID` and `AMADEUS_CLIENT_SECRET` for test-environment flight quotes. These are not guaranteed commercial fares.
- **Amazon Bedrock:** used only by the assistant (`AGENT_PROVIDER=bedrock`), for the model and for Titan embeddings.

## Limitations

- **Bedrock has not been run for real.** The integration is covered by tests with fake and stubbed clients, so model quality, semantic retrieval, latency and cost are unmeasured.
- Demo retrieval matches shared words and is not semantic. Notes cover only Delhi, Jaipur, Mumbai, Goa and Udaipur.
- Sample fares and hotels cover only Delhi, Jaipur, Mumbai and Goa. Everywhere else is an **estimate** from distance and city size, not a real service, timetable or room.
- Trains are informational estimates and are not searched or booked.
- The `/api/v1/plan` rate limit is kept per web process, and behind a proxy all clients share it.
- The planner form and API return an error page if the Go planner is unreachable.

## Data Attribution

City and town data © [GeoNames](https://www.geonames.org/), licensed under [CC BY 4.0](https://creativecommons.org/licenses/by/4.0/). Airport locations from [OurAirports](https://ourairports.com/data/), public domain. See [`gate/internal/places/NOTICE`](gate/internal/places/NOTICE) for the files used, the changes made, and checksums.

## More documentation

[`WORKFLOW.md`](WORKFLOW.md) covers pricing and ranking rules, the agent's acceptance rules, the APIs, retrieval, evaluation and operations.
