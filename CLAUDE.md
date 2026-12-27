# CLAUDE.md

This file provides guidance to Claude Code (claude.ai/code) when working with code in this repository.

Portage is a budget-constrained multi-city India trip planner (prototype, not a booking service). It is two processes: a Go planning service ("the gate", `gate/`, port 8080) and a Django web app (`web/`, port 8000). `WORKFLOW.md` is the authoritative description of the pricing, ranking, and validation rules — keep it in sync when changing planner behavior.

## Commands

Requires Go 1.22+ and Python 3.12 (Django 5). There is no linter or formatter configured beyond `gofmt`/`go vet`.

```bash
# Gate (terminal 1)
cd gate && go run ./cmd/gate                 # PORT env overrides 8080

# Web (terminal 2)
python3.12 -m venv .venv && source .venv/bin/activate
pip install -r web/requirements.txt
cd web && python manage.py migrate && python manage.py runserver 127.0.0.1:8000

# Everything via Docker (Postgres + gate + web on :8000)
docker compose up --build

# Health
curl -s http://127.0.0.1:8080/health         # gate self-check
curl -s http://127.0.0.1:8000/health/ready   # web + gate

# Tests
cd gate && go test ./...
cd gate && go test ./internal/plan -run TestDemoTripFitsAndBalances
cd web && python manage.py test
cd web && python manage.py test trips.tests.NarrativeTests.test_template_only_cites_plan_prices
```

`PlannerFlowTests` in `web/trips/tests.py` shells out to `go build`, writes `web/.gate-bin`, and runs it on port 18082 with Amadeus env vars stripped — so Django tests need Go on PATH but do not use a gate you have running on 8080. CI (`.github/workflows/test.yml`) runs both suites.

`.env.example` documents env vars but nothing loads it automatically; export them yourself.

## Architecture

**Division of responsibility is the core design rule:** all money, dates, hotel nights, and connection feasibility are computed in Go. Django never does arithmetic on prices — it validates the form, POSTs JSON to `GATE_URL/v1/plan`, stores the returned plan JSON verbatim in `Itinerary.plan` (a `JSONField`), writes prose about it, and renders `trips/home.html` directly from that JSON. The Go `plan.Result` struct (`gate/internal/plan/plan.go`) is therefore the de facto API contract between the services; renaming a JSON field there breaks `web/trips/narrative.py` and the template silently (no shared schema).

**Gate request flow** (`gate/internal/plan/`):
- `replan.go` `Build` → `checkRequest` → `buildExact` for the requested trip.
- `plan.go` `buildExact` walks each hop (including the return home) via `route.go` `travel`: cheapest direct same-day ride that clears the transfer buffer, else a one-stop same-day connection through another inventory city (`connectVia`), else a `routeMiss` error which `Build` turns into an unbooked explanation (`explainMiss`). Then cheapest hotel, tax, meals, local transport, contingency, then `Validate`, then `provenance.go` `finish` stamps quote metadata.
- If the exact trip is over budget, `cheaperShapes` enumerates fewer nights / single-city variants, each rebuilt with `buildExact`, ranked by `betterFit` (most requested cities → keeps last city → most nights → lower cost).
- `validate.go` invariants (line items sum to total, stays contiguous, legs chain, transfer buffers 90/120 min, no expired/unavailable quotes) determine `valid`.
- Rides are skipped (listed in `alternatives`, not booked) when price ≤ 0, overnight, or a train. Trains are always `manual` IRCTC estimates and never counted in the total.
- Money is integer INR; percentages use `roundHalfUp` in `money.go`. Every leg/stay/line carries `source`/`data_status`/`quote`/`expires_at` provenance.

**Data sources:** `gate/internal/catalog/inventory.json` is embedded with `//go:embed`, so inventory edits require a rebuild/restart. `gate/internal/places/data/places.tsv.gz` (≈7,200 Indian places from GeoNames CC BY 4.0 + OurAirports public domain; attribution in `places/NOTICE` and the page footer) is embedded the same way and regenerated only by hand with `gate/tools/placesgen`. Hops between two of the four sample cities use only sample inventory; any hop touching another place, and any city without a sample hotel, uses `plan/estimate.go` (source `estimated`, provider "Portage estimate model"), so the golden numbers below are unaffected by estimate rules. Amadeus (`gate/internal/provider/`) is enabled only when `AMADEUS_CLIENT_ID` and `AMADEUS_CLIENT_SECRET` are set; it is behind the `provider.Flights` interface (tests use fakes). Hotels are always sample data.

**Narrative + price audit** (`web/trips/narrative.py`, `bedrock.py`): `narrate` builds template text; `audit` rejects any text containing a `₹` amount not present in the plan JSON (plan totals, legs, stays, lines, reductions, recovery suggestions, rules). With `MODEL_PROVIDER=bedrock`, the Bedrock draft goes through the same audit and falls back to the template on failure; `Itinerary.narrative_source` records which was used. Any new `₹` amount the template prints must also be added to `money_amounts`, or narration raises.

**Duplicated constants to keep aligned:** the four sample cities exist in `web/trips/views.py` (`CITIES`), `gate/internal/plan/plan.go` (`cityNames`), `inventory.json`, and as fixed codes in `tools/placesgen` (`sampleCodes`). City text (codes, names, "Name, State", aliases) is resolved only in the gate (`replan.go` `resolveRequest` → `places.Resolve`); Django passes it through. `views.SUGGESTED_CITIES` must all resolve (a live-gate test checks). Request limits are checked in both Django (`views._payload`: 1–5 stops, 1–7 total nights, city text ≤80 chars) and Go (`checkRequest`: 1–5 stops, 1–4 travelers, 1–4 nights per stop, ≤7 total, consecutive cities differ, last city ≠ origin), and mirrored for convenience in the page script and `min`/`max` attributes of `trips/home.html` (the server stays authoritative; the page must still work with JavaScript off). Server HTML must contain exactly the 8 `FORM_FIELDS` plus CSRF and submit (a test counts `input`/`select`/`button` tags): stops 3–5 and the "add city" button are created by the page script via `createElement`, never as literal tags in the template or script.

**Page formatting:** `trips/templatetags/portage.py` holds display-only filters (`inr`, `share_of`, `gap`, `total_nights`, `stamp`); they must never alter a calculated value. Several test assertions (e.g. `"50540"`, `"35891"`) are satisfied by gate-written text such as `steps[].detail` and `adjustment`, which carry unformatted numbers — keep rendering those fields verbatim.

**Golden numbers:** the default trip (DEL → JAI 2n → BOM 2n → DEL, 2 travelers, ₹80,000, start `2026-12-10`) totals ₹50,540. The gate's `/health` self-check (`server.go` `selfCheck`) hard-codes this and reports degraded otherwise, which also makes Django `/health/ready` fail. Go and Django tests assert on this total and others (₹35,891 / ₹40,000 budget case; Delhi→Goa via `6E102`/`6E330`). Changing inventory prices or cost rules means updating `selfCheck`, tests, and `WORKFLOW.md` together.

**Persistence:** SQLite (`web/db.sqlite3`) by default; Postgres when `DATABASE_URL` starts with `postgres` (parsed manually in `config/settings.py`). Only Django touches the DB; the gate is stateless apart from in-memory counters exposed on `/health`.

**Not wired up:** `plan.Revalidate`/`MarkFreshness` (`freshness.go`) are exercised only by tests, not by the server. `k8s/portage.yaml` is a description with `ACCOUNT_ID` placeholders and has never been applied.
