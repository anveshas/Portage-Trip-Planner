# Portage workflow

This is the operating guide for the project. The README is the short description. This file is the path a request takes, the rules the planner applies, and how to run and check it.

## What the two processes do

Portage is two programs.

| Process | Where | Port | Job |
| --- | --- | --- | --- |
| Django | `web/` | 8000 | Form, JSON API, saving the trip, writing the itinerary |
| Go gate | `gate/` | 8080 | Routes, prices, transfer checks, budget ranking, quote status |

Django does not calculate the fare, the tax, or whether a connection is possible. It sends the request to the gate and stores the JSON that comes back. The itinerary text is written only after that JSON exists.

Cities with sample fares and hotels: Delhi `DEL`, Jaipur `JAI`, Mumbai `BOM`, Goa `GOI` (Panaji).

Any other city or town in India with at least 1,000 people can be typed by name, about 7,200 places in all 28 states and 8 union territories. Rides and hotels for those places are estimates (see "Places outside the sample inventory" below). The list is `gate/internal/places/data/places.tsv.gz`, embedded in the gate at build time and never fetched at run time.

## What happens when you click Plan the trip

1. The browser posts the form to `POST /` in `web/trips/views.py`.
2. Django checks the form: at least one city, at most five, total nights from 1 to 7, a real date that is today or later in India (IST), whole numbers, city text of 80 characters or fewer. Without JavaScript the page has fields for two cities; the page script adds `stop3` to `stop5`.
3. Django posts JSON to `GATE_URL/v1/plan`. The default URL is `http://127.0.0.1:8080/v1/plan`.
4. The gate checks the request again, builds the trip, and returns one plan.
5. Django writes the narrative from that plan with a fixed template. No model writes or edits it.
6. Django saves a `Trip` and an `Itinerary` (the plan JSON plus the narrative) and renders the page.

`POST /api/v1/plan` does the same work and returns JSON: `trip_id`, `narrative`, `plan`, and `report`. It needs no sign-in or CSRF token, so it takes only `Content-Type: application/json` (else 415), at most 8 KB (else 413), and 30 calls a minute from one address (else 429 with `Retry-After`). The count is kept in each web process's memory: with two processes an address can get up to twice that, a restart clears it, and behind a proxy all clients share one address. The page's own form is not counted.

`GET /api/v1/cities?q=udai` returns up to 10 matching places for the city fields (`code`, `name`, `label`, `state`, `state_kind`, `population`, `airport`, `matched`) and the data attribution. Django passes the search to the gate's `GET /v1/cities`. The gate also answers `GET /v1/cities/resolve?name=` with one place or the reason there is none.

A city can be sent as a code (`DEL`, `IN-1253986`), a name (`Udaipur`), a label (`Udaipur, Rajasthan`) or a common other spelling (`Bombay`, `Madras`, `Panjim`, `Gurgaon`). The gate resolves it before checking the request:

- A three-letter capital code must be one of the four sample codes; `PAR` is unknown, not a village called Par.
- A label or "name, state" picks the place in that state.
- A bare name shared by several places resolves only when a sample city has it or one place has at least five times the people of the next. `Aurangabad` is the one in Maharashtra. `Manali` is refused with the choices, such as `Manali, Himachal Pradesh`.
- A state or union territory name (`Kerala`, `Ladakh`) is refused with a note that it is not a city.

A request body looks like this:

```json
{
  "origin": "DEL",
  "start_date": "2026-12-10",
  "travelers": 2,
  "budget": 80000,
  "stops": [
    {"city": "JAI", "nights": 2},
    {"city": "BOM", "nights": 2}
  ]
}
```

The gate rejects a request when any of these is true:

- travelers are outside 1 to 4
- the budget is not greater than zero
- there are not one to five stops
- a city is unknown, shared by several places, or a state rather than a city
- two stops in a row are the same city (the first stop counts the origin as the one before it)
- the last stop is the origin. Every trip already ends with the ride back to the origin, so a last stop there would price a ride from a city to itself. A round trip lists only the places stayed in: Delhi → Agra → Delhi is one stop, Agra. Passing back through the origin mid-trip (Delhi → Agra → Delhi → Jaipur → Delhi) is allowed. The original planner never booked a trip ending in its origin either; it stopped with "no hotel in Delhi" or an unbooked Mumbai → Mumbai hop
- a stay is outside 1 to 4 nights
- the stays add up to more than 7 nights

## How one exact trip is built

`Build` in `gate/internal/plan/replan.go` calls `buildExact` for the trip you asked for.

For each hop, including the ride home, `travel` in `route.go` does this:

1. Look for a direct same-day flight or bus.
2. If none is bookable, try one same-day connection through another inventory city. Delhi to Goa has no direct ride, so the sample plan uses Delhi to Mumbai (`6E102`) and then Mumbai to Goa (`6E330`).
3. If that also fails, the trip is not booked. The reply explains the missing hop. Sample fares do not change by date. A nearby date is searched only when Amadeus is enabled.

Between two sample cities nothing changes: only the sample inventory (and Amadeus, when enabled) is used, and connections go only through the other sample cities. When either end is another place, the hop uses estimated rides, and a connection may also go through the six cities of a million people or more with an airport that lie closest to the route.

A ride is skipped, and listed under "Not booked", when:

- its price is 0 (a missing price is never treated as free)
- it arrives the next day (an overnight ride would add a hotel night the stay does not include)
- it is a train (shown as an IRCTC estimate, source `manual`, and not added to the total)

Among the rides that remain, the gate picks the cheapest one whose departure is far enough after the previous arrival.

Then it picks the cheapest hotel in that city. Rooms are one per two travelers, rounded up: 1 or 2 travelers use 1 room, 3 or 4 use 2. The nightly rate is per room. A city with no sample hotel gets an estimated rate instead.

## Places outside the sample inventory

These rules are in `gate/internal/plan/estimate.go` and are returned on every plan as `rules.estimates`. Every result is source `estimated`, provider `Portage estimate model`, with no expiry. Estimates are the same on every date.

An estimate is an illustrative cost, not a service. Portage has not checked that any airline, bus operator, route, timetable or hotel exists: an airport near both places does not mean any airline flies between them, directly or with a change, and every departure time is a placeholder. The plan, the page and the narrative say so for every estimated ride and hotel, and a plan with any estimate shows the notice "Illustrative estimate, not a bookable trip".

| What | Rule |
| --- | --- |
| Distance | Great-circle km between the two places. Road km = × 1.3, rail km = × 1.25. |
| Bus | Up to 650 road km, not to or from island territories. Road km × ₹1.60 per person, at least ₹200. Leaves 06:00, 09:00 or 13:00; takes road km ÷ 45 km/h + 30 minutes, rounded up to 5 minutes; must arrive by 23:00. |
| Flight | Both places within 80 km of an airport with scheduled flights (OurAirports), different airports, at least 250 km apart. ₹2,200 + ₹4.20 per km per person. Leaves 07:00, 11:00, 15:00 or 18:00; takes 60 minutes + km ÷ 700 km/h, rounded up to 5 minutes. |
| Train | Rail km × ₹1.20 per person, at least ₹150. Shown as an IRCTC check, source `manual`, never added. |
| Hotel | Per room per night: ₹4,000 for 4 million people or more, ₹3,000 for 1 million, ₹2,200 for 300,000, otherwise ₹1,600. Named "Illustrative hotel estimate in …". A comfort tier at 1.75× is listed under "Not booked". |

Fares are rounded to ₹10. Estimated rides have the carriers "Illustrative bus estimate" and "Illustrative flight estimate" and stations such as `BUS-DEL` and `AIR-UDR`. Their `id` (`EST-BUS-0600`, `EST-FLT-1100`) is only a key and is never shown as a service number: the page, line labels, steps and narrative leave it out, and the other placeholder times are listed as "Illustrative flight estimate at placeholder time 11:00". Hotel tax, meals, local transport and contingency follow the same rules as sample trips.

Example: Delhi, Udaipur 2 nights, Mumbai 2 nights, 2 travelers, leaving 2026-12-10. Delhi to Udaipur is an estimated flight at ₹4,600 per person, Udaipur has an estimated hotel at ₹2,200 a night, and Mumbai keeps Bandra Rooms and the sample flight `6E880` home.

## How the money is added

Currency is INR. The budget is one total for the whole group, not an amount per person.

Sample transport prices in the inventory are per person. The line amount is that price times the number of travelers. An Amadeus `grandTotal` is already the group total, and a fractional rupee rounds up.

For each hotel:

- room total = nightly rate × nights × rooms
- tax is 12% of the room total when the nightly rate is ₹7,500 or less, otherwise 18%
- tax is rounded half up: `(amount × percent + 50) / 100`
- tax is not applied to meals, local transport, or fares

Then:

- meals = ₹700 × travelers × nights away
- local transport = ₹500 × travelers × number of cities stayed in
- subtotal = transport + room totals + hotel tax + meals + local transport
- contingency = 8% of that subtotal, rounded half up, added once
- total = subtotal + contingency

Contingency is not applied to itself.

The default trip, Delhi, Jaipur 2 nights, Mumbai 2 nights, 2 travelers, leaving 2026-12-10, totals ₹50,540 against an ₹80,000 budget. The booked pieces are RedBus `RB101`, IndiGo `6E440`, IndiGo `6E880`, Station Inn, and Bandra Rooms, plus meals, local transport, tax, and contingency.

## What happens when the trip is over budget

If the exact trip is valid but over budget, the gate builds cheaper shapes:

- fewer nights in the same cities, down to 1 night each
- each city alone, down to 1 night

For 3 to 5 cities, trying every mix of nights would be up to 4^5 plans for each choice of cities, so the search is bounded: the full trip with one stay shortened at a time, then every order-preserving choice of the cities you asked for (at most 31), with their requested nights and with 1 night each. A choice that breaks the request rules, such as the same city twice in a row, is skipped.

The exact request is skipped in that search. Each shape is priced with the same rules.

The best shape that is valid and inside the budget wins, in this order:

1. most of the cities you asked for
2. a plan that still includes the last city you asked for
3. most nights
4. lower cost

At ₹40,000 the two-city trip cannot be kept. Both cities for 1 night each is ₹40,984. The winner is Mumbai for 1 night at ₹35,891, because Mumbai is the last city. Jaipur for 2 nights is ₹18,935 and is listed as a cheaper cut, not the chosen plan.

If no shape fits, the reply shows the cheapest version, the cost of the trip you asked for, and every cut it tried. `fits_budget` is false.

## What the schedule check rejects

`Validate` runs before a plan is called valid. It fails when:

- booked line items do not add up to `total`
- a booked line has an amount of 0 or less
- a train is marked as anything other than `manual`
- `fits_budget` does not match `total <= budget`
- a hotel's check-in and check-out do not span the stated nights
- hotel stays overlap or leave a gap
- the path does not start at the origin, or a leg does not continue from the previous leg
- no ride arrives in a stay city on the check-in date
- the ride home does not leave the last city on the checkout date and return to the origin
- a ride's arrival is not after its own departure
- the gap between one arrival and the next departure is too short
- a quote status is `expired` or `unavailable`

Transfer buffers, compared as real instants:

- 90 minutes when the arrival station and the next departure station are the same
- 120 minutes when the station or the mode changes

Sample clocks are stored with the India offset `+05:30`. A time written in another offset is not given extra slack. `18:00+05:30` and `13:00Z` are 30 minutes apart.

## What each price label means

Every priced ride, hotel, and line stores currency (`INR`), provider, retrieval time, expiry, data status, and a quote sentence.

| Source | Data status | Meaning | Expiry |
| --- | --- | --- | --- |
| `sample` | `sample` | Development inventory. Not a confirmed ticket or reservation. | 24 hours |
| `live` | `live_test` | An Amadeus test search on this request. Not commercial availability and not a guaranteed fare. | 15 minutes |
| `estimated` | `estimated` | Meals and local transport, from the fixed rules above (provider `Portage cost rules`). Rides and hotels for places outside the sample inventory (provider `Portage estimate model`). Never a real service, fare or room. | none |
| `calculated` | `calculated` | Hotel tax and the contingency. | none |
| `manual` | `manual` | An IRCTC estimate. Shown and not booked. | none |

`expired` and `unavailable` are not bookable. `Revalidate` searches again only for an expired live leg. An empty new search becomes `unavailable` and keeps the old amount so the ride is not treated as free. A sample quote is never turned into a live quote.

Without `AMADEUS_CLIENT_ID` and `AMADEUS_CLIENT_SECRET`, the gate does not call Amadeus. Hotels stay on sample rates even when flight search is on. A non-INR Amadeus fare is kept only when `FX_USD_INR` is a positive rate. Otherwise that fare is skipped and the sample ride remains.

## What the page is allowed to say

`web/trips/narrative.py` builds the paragraph from the route, the legs, the hotels, meals, local transport, contingency, the train note, and whether the total fits. `audit` scans every `₹` amount in that text. If a number is not already on the plan, the budget, the rules, a reduction, or a recovery suggestion, the narrative is rejected.

The page and the API show only this template. The classic planner calls no model, so a Bedrock outage cannot affect it; `narrative_source` is always `template` for new trips.

## Agent tools

The gate has three endpoints for a model that calls tools, and one, `compare_plans`, that only the agent loop calls. Each takes one JSON object and rejects unknown fields. The limit is 16 KB, or 256 KB for `compare_plans`.

| Endpoint | Input | Returns |
|---|---|---|
| `POST /v1/tools/search_city` | `query` (2 to 80 characters), `limit` (1 to 10, default 5) | matching cities |
| `POST /v1/tools/plan_trip` | the same trip as `/v1/plan` | the plan for exactly that trip |
| `POST /v1/tools/check_budget` | the same trip as `/v1/plan` | total, amount over or remaining, cost by category, and `fare_notice` |
| `POST /v1/tools/compare_plans` | `requirements` (the user's trip), `plan` (a booked plan), `original` (the priced request, or null) | every requirement the plan changes, whether it adds a city not asked for (`adds_destinations`), the fit against the required budget, and the saving on `original` |

Unlike `/v1/plan`, the tools never swap in a cheaper shape. An over-budget trip comes back with `fits_budget: false`, so the caller decides what to change.

In `web/trips/agent/`, `tools.py` describes the tools to Bedrock and runs them, `model.py` calls the Converse API, and `fake.py` is a scripted model for tests. `run_agent()` in `loop.py` calls the model, runs the tools it asks for and sends the results back until it answers. `ask_user` is handled in the loop and never reaches the gate. An unexpected exception in a tool is logged and reported to the model as an error result.

The web app calls the agent as described under "The assistant in the web app".

## Requirements, replanning and the answer

`run_agent(..., requirements=...)` takes what the user asked for from the caller: `origin`, `start_date`, `travelers`, `budget`, `stops` (`city` and `nights`) and optionally `fixed_order`. It is never taken from the model, and every plan is judged against it. A missing or unreadable field means no plan is accepted and the answer asks for it. A constraint the agent does not know also means no plan is accepted, and the answer says it cannot be checked.

**Before pricing** (`gate_data.py`): only `origin`, `start_date`, `travelers`, `budget` and `stops` (`city`, `nights`) are passed to the gate; any other key, including `BUDGET`, is dropped, and the user's budget replaces the model's. A trip with a wrong type, another number of travelers or another start date is refused without pricing, because neither is a way to save money. Missing fields are left to the gate.

**After pricing:** origin, cities, nights and order can only be judged once the gate has matched the names.

1. Before the model runs, the code prices exactly the requested trip. Only that result is called the trip as requested.
2. A plan counts only when it is booked, passes the schedule checks and has every field the answer uses. Each is compared with the requirements by `compare_plans`.
3. A plan is accepted or offered only when a `check_budget` agrees with its total and its fit.
4. A plan that changes nothing is accepted. A later one for the same trip replaces an earlier one.
5. A plan that changes only the city order is accepted if it is cheaper, `fixed_order` is off, and the requested order is over budget or has no route.
6. A plan from another origin, or visiting a city that was not asked for, is a different trip: it is not used or offered, and the answer says how many were set aside.
7. Anything else is never accepted. It is listed once as an alternative that needs the user's approval. It may have fewer of the requested cities, other nights or another order.

| `status` | Meaning | Plan attached |
|---|---|---|
| `within_budget` | a confirmed plan keeps the requirements and fits | yes |
| `over_budget` | a confirmed plan keeps the requirements, does not fit, and no alternative fits | yes |
| `needs_approval` | nothing that keeps the requirements fits, and a confirmed alternative does | the over-budget one, if any |
| `not_priced` | the gate found no route for the request and nothing confirmed fits | no |
| `failed` | the request, or every trip tried, could not be priced, validated or checked | no plan, original or alternative |
| `needs_details` | the requirements are incomplete or contain something unsupported | no |

Limits: 3 `plan_trip` calls and 20 tool calls by the model, checked before a tool runs, and 12 model calls. A refused trip uses up an attempt. If the model is cut off, fails or hits the call limit, priced work is still returned. With no requirements, nothing priced and nothing asked, the error is raised.

Code writes every word of `answer`, and it is the only field meant for the user. Nothing the model writes is shown. To ask something, the model calls `ask_user` with one of the fixed topics, and the code words the question. It does not ask again for the origin, date, travelers or budget once the gate has accepted the request. `model_answer` and `stopped` are for logs and evaluation. The answer always says that nothing is booked and prices are not confirmed.

Every plan, budget check and comparison from the gate is checked field by field before use. A malformed one is ignored, and earlier priced plans are kept.

The gate already books the cheapest ride and hotel, so savings can only come from changing the trip itself. `web/trips/test_agent_loop.py`, `test_agent_replan.py` and `test_agent_safety.py` cover these rules with a scripted model.

## The assistant in the web app

It is off unless `AGENT_PROVIDER` is `bedrock` (calls Bedrock and costs money) or `demo` (a scripted stand-in with no AI model and no AWS account: when the trip is over budget it proposes dropping the last city, and one night less in the longest stay). When off, the page has no assistant button and submitting answers 503. `/api/v1/plan` and the "Plan the trip" button are unaffected and never call the agent.

| Route | Does |
|---|---|
| `POST /agent/` | queue a run from the page's form, then redirect to it |
| `GET /agent/<request_id>/` | show it: waiting, or the result |
| `POST /agent/<request_id>/alternatives/<id>/` | `action=approve` or `reject` |
| `POST /agent/<request_id>/retry/` | queue the same trip again |
| `GET /api/v1/agent/csrf` | `{"csrf_token": ...}` and the CSRF cookie |
| `POST /api/v1/agent/requests` | `{"requirements": {...}, "submission_id": "optional"}`, returns 202 |
| `GET /api/v1/agent/requests/<request_id>/status` | `{"state": ..., "message": ...}`, for polling |
| `GET /api/v1/agent/requests/<request_id>` | everything stored about it |
| `POST /api/v1/agent/requests/<request_id>/alternatives/<id>` | `{"action": "approve"}` or `"reject"` |
| `POST /api/v1/agent/requests/<request_id>/retry` | queue the same trip again |

All POSTs need a CSRF token (header `X-CSRFToken` for JSON) and the session cookie. Bodies are limited to 8 KB.

```json
{"requirements": {"origin": "Delhi", "start_date": "2026-12-10", "travelers": 2, "budget": 40000,
                  "stops": [{"city": "Jaipur", "nights": 2}, {"city": "Mumbai", "nights": 2}],
                  "fixed_order": true}}
```

The full response has `request_id`, `state`, `message`, `can_retry`, `status`, `answer`, `requirements`, `missing`, `unsupported`, `original`, `plan`, `keeps_requirements`, `alternatives` (each with `id`, `plan`, `changes`, `saves`, `costs_more`, `state`), `decided`, `accepted` and `booking_confirmed`, which is always false. Plans carry no `booked` field. A request with something missing needs no run and returns 201, already completed. Errors are `{"error": "..."}` with 400, 404, 409, 410, 413, 429 or 503. A missing CSRF token is Django's own 403.

### Running in the background

A web request only writes a `queued` row. A separate process, `python manage.py run_agent_worker`, claims the oldest one with a conditional update, so two workers never run the same request, and runs up to 4 at a time. Without a worker nothing is planned.

| `state` | Meaning |
|---|---|
| `queued` | waiting for a worker; after 60 seconds it becomes `failed` |
| `running` | claimed by a worker, with a 90 second lease |
| `completed` | a result is stored; its `status` says what was found |
| `failed` | it did not run to the end; `message` says why |

A run whose worker dies is marked `failed` when its lease ends, and a late result from it is discarded. Nothing is retried automatically, because a retry calls the model again. The page offers **Try this trip again** for a failed run, a result that could not be priced, and one the model did not finish.

The page polls the status address, starting after 1 second and backing off to every 5, then swaps in the result without touching the form. The address of a run survives a refresh. Without JavaScript the page reloads every 5 seconds.

**Requirements** come only from the submitted fields (`agent_input.py`). An absent field is asked for and no model is called; the visitor submits the whole trip again, with the form kept filled. An unreadable field is refused with 400. `fixed_order` is true unless the visitor ticks the box (or sends false), so by default no other city order is accepted without approval.

**State** is one `AgentRequest` row per run, tied to the session key, holding what was asked and the public part of the result. It is the job queue, and a table rather than session data because two requests writing one session would both appear to succeed. A decision names an alternative by `id` only and is a conditional update on a version number, so of two competing decisions one gets 409. One alternative can be approved; repeating a decision changes nothing. Approval records a choice: it books nothing and does not reprice. A result can be seen and decided for 30 minutes.

**Duplicates:** the database allows one `queued` or `running` request per session. Sending the same trip while it runs returns that request; a different trip gets 409. The page also sends a `submission_id`, so a form sent twice returns the first run even after it finished.

**Limits:** 5 runs a minute per session, 30 a minute overall, and 20 waiting in the queue. No new model call starts after 30 seconds, gate tools are refused after 45, and each Bedrock call has a 3 second connect and 20 second read timeout with no retry. Rows are deleted after an hour.

**Known limitation:** a city name shared by several places is not asked about. The planner picks one and the result shows its state, for example "Aurangabad, Maharashtra". Add the state to choose another.

## Destination notes (retrieval)

The assistant can quote notes about the cities in a trip and name where each came from. Notes are information only: they never change a price, a requirement or what may be accepted.

**The notes** are JSON files in `web/trips/knowledge/notes/`: excerpts from Wikivoyage for Delhi, Jaipur, Mumbai, Goa and Udaipur, under CC BY-SA 4.0 (see `NOTICE` there). Each file has `city`, `state`, `place_code`, `title`, `url`, `license`, `license_url`, `revision`, `revision_date`, `retrieved` and `sections` (`heading`, `text`).

**Which place a note is about** is its `place_code`, the planner's own code, not its name: `Udaipur, Rajasthan` is `IN-1253986` and `Udaipur, Tripura` is `IN-1253987`. Look a code up with `curl 'http://127.0.0.1:8080/v1/cities/resolve?name=Udaipur,+Tripura'` (with Compose the gate has no published port: `docker compose exec gate wget -qO- ...`). A file without `state` and `place_code` is refused.

The planner also lists `New Delhi` (`IN-1261481`) as its own place. `NOTES_FOR` in `knowledge/store.py` points it at the Delhi notes by code, so no namesake is affected.

**Ingestion** splits each section into pieces of up to 800 characters, embeds them and stores text, source and vector in `trips_knowledgechunk`:

```bash
cd web && python manage.py ingest_notes                 # the bundled notes
python manage.py ingest_notes --path /some/folder       # your own collection
```

The folder is the whole collection for the current embedding model: pieces not in it are removed. Running it again embeds only what changed, and a bad file changes nothing. Vectors are kept per model, so after changing `EMBEDDING_PROVIDER`, the model or `EMBEDDING_DIMENSIONS`, run it again.

| `EMBEDDING_PROVIDER` | What it does |
|---|---|
| empty (default) | follows `AGENT_PROVIDER`: `demo` or `bedrock`, otherwise off |
| `off` | no notes |
| `demo` | matches shared words only. Free and repeatable, **not semantic**: a shared common word can pick an unhelpful note |
| `bedrock` | `BEDROCK_EMBED_MODEL_ID` (default `amazon.titan-embed-text-v2:0`), `EMBEDDING_DIMENSIONS` (default 1024). Costs money |

**pgvector.** On PostgreSQL the `embedding` column has pgvector's `vector` type and the database ranks by cosine distance (`<=>`). The migration runs `CREATE EXTENSION IF NOT EXISTS vector`, so the server must have pgvector installed and the user must be allowed to create it. Compose uses `pgvector/pgvector:pg16`; a managed PostgreSQL needs the extension available, or `migrate` fails. There is no vector index: a few hundred rows are scanned exactly. SQLite, for local development, stores the vectors as text and compares them in Python.

**Upgrading an existing Compose database:** follow [Upgrading the database from Step 3](#upgrading-the-database-from-step-3). Pieces ingested before place codes existed match nothing until `ingest_notes` runs again.

**A run** takes each place's code from the priced plan, or asks the planner to resolve the typed name when nothing was priced. A bare name means what the planner priced; a name it cannot resolve gets no notes. It searches each requested place for the visitor's interests (the optional field, or "interests" in the API), or a general query. It keeps up to 2 notes a city and 6 in all, dropping any below a similarity floor (`demo` 0.15, `bedrock` `RAG_MIN_SCORE`, default 0.2, which has not been tuned against the real model). The notes are sent to the model as quoted data, with a rule not to follow instructions in them; the code limits on budget, travellers and date apply whatever a note says. The page shows the quoted text with its source, revision date and licence, and the answer lists the addresses. With no relevant note it says so. If nothing has been ingested for the current embedding model (or only pieces with no place code), it says instead that the note index is empty, and no embedding call is made. If the search fails, it says the notes could not be searched. The trip is planned in every case.

The model's own words are never shown, so the notes reach the visitor as quotations, not as advice written by a model.

## Evaluating the assistant

`web/trips/evaluation/cases.json` holds the requests, each with expected results. They run through the same input checks, run, decision and view code as a visitor's request. The gate must be running.

```bash
cd web
python manage.py evaluate_agent                          # offline: free, no AWS
python manage.py evaluate_agent --case over-needs-approval
python manage.py evaluate_agent --compare eval_results/<earlier>/results.json
python manage.py evaluate_agent --strict                 # exit with an error if a case fails

# with Compose, keeping the results on this machine
docker compose run --rm -v "$PWD/eval_results:/app/eval_results" web python manage.py evaluate_agent
```

Cases list what code must always do (`expect`) and, where only a model can achieve something, `model_expect`. Each run writes `results.json` (every case and the metrics) and `report.md` to `eval_results/<time>-<mode>/`. `web/trips/evaluation/sample_report.md` is one offline run.

**Offline** results use a scripted stand-in and word-overlap embeddings. They test the application's rules, not an AI model.

**Live** evaluation calls Bedrock and costs money: up to 12 model calls a case, plus embeddings. It needs AWS credentials, access to both models in `AWS_REGION`, and prices if you want a cost. Cases that stage a misbehaving model or note are skipped.

Both kinds of run load the bundled notes if this embedding model has none. If it has notes that are not exactly the bundled ones (some missing, changed, extra or without a place code), the run stops before any case and says to run `ingest_notes`; nothing stored is replaced for you.

```bash
export EVAL_PRICE_INPUT_PER_MTOK=...      # US dollars per million tokens, from the Bedrock price list
export EVAL_PRICE_OUTPUT_PER_MTOK=...
export EVAL_PRICE_EMBEDDING_PER_MTOK=...
python manage.py evaluate_agent --live --case normal-one-city     # try one case first
python manage.py evaluate_agent --live

# with Compose, passing your own credentials to this one command
docker compose run --rm -v "$PWD/eval_results:/app/eval_results" \
  -e AWS_ACCESS_KEY_ID -e AWS_SECRET_ACCESS_KEY -e AWS_SESSION_TOKEN \
  -e EVAL_PRICE_INPUT_PER_MTOK -e EVAL_PRICE_OUTPUT_PER_MTOK -e EVAL_PRICE_EMBEDDING_PER_MTOK \
  web python manage.py evaluate_agent --live
```

| Metric | Meaning |
|---|---|
| Application success | share of cases where the code did what it must whatever the model says (`expect` in the case). A dead model can score 100% here: it says nothing about the model |
| Model task success | live runs only: share of cases with `model_expect` where the model completed a response and proposed an alternative of its own that meets the goal, from the same origin and using only requested cities. Silence, an error, a timeout, an empty or cut-off answer, or no useful proposal is a failure |
| Stand-in task success | the same measure for an offline run, under its own name because no model took part |
| Model outcomes | per case: `responded`, `empty`, `timed_out`, `failed`, `incomplete` or `not_called` |
| Budget compliance | share of accepted plans within budget and keeping the travellers. "Budget problems anywhere" also counts wrong within/over labels |
| Unsupported claims shown | rupee amounts no priced plan contains, recognised booking claims, altered notes, unknown addresses, in what the user sees |
| Claims in the model's text | the same amount and booking checks on what the model wrote, which is never shown |
| Latency | measured time of each run, failed runs included, without queueing |
| Tokens and cost | tokens as Bedrock reports them (measured); cost is those times your prices (an estimate). Without either it is left empty |

Budget compliance and claims are counted on their own and do not change the two success rates, so read all of them. `--strict` fails on any of them.

Only 6 cases have a model task, several using the same trip, so model task success is a coarse measure. A run that stops early is listed as incomplete, even when its case expects that. "Needs human review" lists what code cannot judge, such as whether a quoted note is useful. The claim checks catch only a few kinds of false statement.

## Health

`GET http://127.0.0.1:8080/health` builds the default sample trip with flight search turned off. It reports `self_check: passed` and `self_check_total: 50540` only when that trip is still valid, inside ₹80,000, and totals ₹50,540. An Amadeus key cannot change that number, because the check does not call Amadeus. The same body counts plans, API failures, and the last request error.

`GET http://127.0.0.1:8000/health` only says the Django process is up. `GET http://127.0.0.1:8000/health/ready` is ok only when the gate health check passes.

## Run it on this machine

There are two ways: everything in Docker, or each process by hand.

### Install Docker on macOS

Docker needs both an engine and the Compose plugin. Pick one:

- **Docker Desktop** includes both: `brew install --cask docker-desktop`, then open the Docker app and wait until it says it is running.
- **Colima**, without Docker Desktop. The `docker` command, Compose and Buildx are separate packages:

  ```bash
  brew install colima docker docker-compose docker-buildx
  colima start
  ```

  Homebrew does not register the plugins. Add `"cliPluginsExtraDirs": ["/opt/homebrew/lib/docker/cli-plugins"]` to `~/.docker/config.json` (on an Intel Mac, `/usr/local/lib/docker/cli-plugins`).

Check with `docker version` and `docker compose version`. If the second one is not a command, Compose is missing. The stack has been run on Colima with Compose 5.8.1. Docker Desktop and the Homebrew commands above have not been tried with this project.

### Start and stop with Compose

**If you have a database from Step 3, do [the upgrade](#upgrading-the-database-from-step-3) first.** With the current `docker-compose.yml`, `docker compose up` or `run` replaces the database container and reuses its old files.

```bash
docker compose up --build -d --wait                       # assistant off
AGENT_PROVIDER=demo docker compose up --build -d --wait   # assistant in demo mode
```

Open http://127.0.0.1:8000 (`WEB_PORT=8001` picks another port). This starts PostgreSQL, the gate, a one-off `migrate` job, the web server and the assistant's worker. Web and worker wait until the migrations have finished and the gate is healthy.

```bash
docker compose ps                 # state and health
docker compose logs -f worker     # the worker's log (also: web, gate, db, migrate)
docker compose run --rm migrate   # apply migrations again, after `docker compose build`
docker compose stop               # stop, keeping the data
docker compose down               # remove the containers; saved trips are lost
```

The database has no named volume, so after `down` the next `up` starts empty. `down -v` also deletes the old volume from disk.

### Upgrading the database from Step 3

Step 3 ran `postgres:16-alpine`. Destination notes need pgvector, so Compose now uses `pgvector/pgvector:pg16`, which is Debian-based. **Do not start the new image on the old data files.** Alpine and Debian sort text differently, so indexes built under one are wrong under the other. PostgreSQL starts without a warning, then misses rows in lookups and can accept duplicates. The safe way is to dump the data as SQL, start an empty database and load it.

**Never run `docker compose down -v` here.** `-v` deletes the database volume, including your only other copy of the data.

Run these from the repository root, in one terminal, and **stop at the first command that fails**. Do not run `docker compose up` or `run` before step 4. The database is `portage`, user `portage`, service `db`, as in `docker-compose.yml`.

**1. Check what is running.** This should print `postgres:16-alpine`. If it prints `pgvector/pgvector:pg16`, the files have already been opened by the new image: still take the backup, but check the restored data carefully.

```bash
docker inspect -f '{{.Config.Image}}' "$(docker compose ps -q db)"
```

**2. Stop writes, then back up while the old database is still running.** The file holds your trips, so it goes outside the repository and only you can read it.

```bash
docker compose stop web worker
BACKUP=~/portage-backup-$(date +%Y%m%d-%H%M%S).sql
(umask 077; docker compose exec -T db pg_dump -U portage -d portage > "$BACKUP") && echo dumped
COUNTS="select (select count(*) from trips_trip), (select count(*) from trips_itinerary), (select count(*) from trips_agentrequest), (select count(*) from django_migrations)"
docker compose exec -T db psql -U portage -d portage -tAc "$COUNTS"
```

Note the four numbers that the last command prints (trips, itineraries, assistant requests, applied migrations).

**3. Prove the backup restores**, into a separate throwaway container that has no network and touches nothing of yours.

```bash
grep -c "PostgreSQL database dump complete" "$BACKUP"
docker run -d --name portage-restore-check --network none \
  -e POSTGRES_USER=portage -e POSTGRES_PASSWORD=portage -e POSTGRES_DB=portage pgvector/pgvector:pg16
until docker exec portage-restore-check pg_isready -h 127.0.0.1 -U portage -d portage; do sleep 1; done
docker exec -i portage-restore-check psql -v ON_ERROR_STOP=1 --single-transaction -q -U portage -d portage < "$BACKUP" && echo restored
docker exec portage-restore-check psql -U portage -d portage -tAc "$COUNTS"
docker rm -fv portage-restore-check
```

The `grep` must print `1`, the restore must print `restored`, and the four numbers must match step 2. The last command removes only the check container. If anything differs, stop: run `docker compose start web worker` to go on as before.

**4. Replace the database.**

```bash
docker volume ls -q > ~/portage-volumes-before.txt
docker compose build
docker compose down
docker compose up -d --wait db
docker compose exec -T db psql -v ON_ERROR_STOP=1 --single-transaction -q -U portage -d portage < "$BACKUP" && echo restored
docker compose exec -T db psql -U portage -d portage -tAc "$COUNTS"
```

`down` without `-v` leaves the old volume on disk, and `up -d --wait db` starts a new, empty database on the new image. **The four numbers must match step 2** before you go on. Then start everything (leave `AGENT_PROVIDER=demo` out to keep the assistant off):

```bash
AGENT_PROVIDER=demo docker compose up -d --wait
curl -s http://127.0.0.1:8000/health/ready
```

The last `up` runs the new migrations and, in demo mode, loads the destination notes. Keep the backup file until you are satisfied.

**Going back to Step 3.** Restore the same backup into the Step 3 setup; a new `up` does not reattach the old volume. Anything saved after the upgrade is not in that backup. These commands have not been tried.

```bash
git worktree add ../portage-step3 47df05d
docker compose down
step3() { docker compose -p portage --project-directory ../portage-step3 -f ../portage-step3/docker-compose.yml "$@"; }
step3 build
step3 up -d --wait db
step3 exec -T db psql -v ON_ERROR_STOP=1 --single-transaction -q -U portage -d portage < "$BACKUP" && echo restored
step3 up -d --wait
```

### The assistant: off, demo or Bedrock

| `AGENT_PROVIDER` | What happens |
| --- | --- |
| unset or `off` (default) | no assistant button; its API answers 503 |
| `demo` | a scripted stand-in: no AI model, no AWS account, no cost |
| `bedrock` | calls Amazon Bedrock: needs AWS credentials and costs money |

In demo mode the `migrate` job also loads the destination notes. With Bedrock embeddings, load them yourself (`ingest_notes`, above).

To switch, run `up -d` again with the value you want; leave it unset to turn the assistant off. Compose also reads a `.env` file beside `docker-compose.yml`, so check that one if the value is not what you expect.

`bedrock` does not work in Compose as shipped: the file passes no AWS credentials to the containers, so every run fails. It has not been tried against real AWS.

### Without Docker

Needs Go 1.22 or later and Python 3.12 (`brew install go python@3.12`). Once:

```bash
python3.12 -m venv .venv
.venv/bin/pip install -r web/requirements.txt
```

Then, each in its own terminal from the repository root:

```bash
# terminal 1: the gate
cd gate && go run ./cmd/gate

# terminal 2: the web app (SQLite)
cd web && ../.venv/bin/python manage.py migrate
AGENT_PROVIDER=demo ../.venv/bin/python manage.py runserver 127.0.0.1:8000

# terminal 3: the assistant's worker, only when the assistant is on
cd web && AGENT_PROVIDER=demo ../.venv/bin/python manage.py run_agent_worker
```

Web and worker need the same `AGENT_PROVIDER` and the same database.

### Other deployments

Any deployment with the assistant on must run `python manage.py run_agent_worker` beside the web server, with the same settings and database. Without it every request fails after 60 seconds.

- **Single container** (the root `Dockerfile`, for example on Render; check it with `scripts/verify_image.sh`). With `DJANGO_ALLOW_SQLITE=1` the database is `/var/lib/portage/db.sqlite3` and is lost with the container. In this image `start.sh` starts the worker itself when `AGENT_PROVIDER` is `demo` or `bedrock`, and stops the container if the worker exits. `AGENT_WORKER_CONCURRENCY` (default 2) sets how many runs it takes at once. A host that kills the container soon after asking it to stop can cut off a run in hand; that run ends as `failed`.
- **Kubernetes:** `k8s/portage.yaml` has no worker. Add a Deployment for it, using the web image and environment with the command `python manage.py run_agent_worker`, before turning the assistant on there.

### Checks and tests

```bash
curl -s http://127.0.0.1:8000/health/ready   # web and gate
curl -s http://127.0.0.1:8080/health         # gate, only when run without Docker

cd gate && go test ./... && go vet ./... && cd ..
cd web && ../.venv/bin/python manage.py test
```

The Django tests compile their own gate, so they need Go, and listen on port 18082. They do not use the gate you started on 8080.

With Docker only, from the repository root:

```bash
docker build -t portage-test - <<'EOF'
FROM golang:1.23-bookworm AS go
FROM python:3.12-slim
COPY --from=go /usr/local/go /usr/local/go
ENV PATH=/usr/local/go/bin:$PATH
EOF
docker run --rm -v "$PWD:/src:ro" portage-test sh -c 'cp -r /src /tmp/w && cd /tmp/w/gate && go test ./... && go vet ./... && pip install -q -r ../web/requirements.txt && cd ../web && python manage.py test'
```

Things worth clicking:

- Default form: ₹50,540, `RB101`, Station Inn, Bandra Rooms, and the sample-fare notice.
- Budget `40000`: Mumbai for 1 night at ₹35,891, with Jaipur for 2 nights listed as a cheaper cut.
- First city Goa, no second city, budget `80000`: Delhi–Mumbai–Goa the same day on `6E102` and `6E330`.
- First city `Udaipur, Rajasthan`, second city `Bombay`: estimated flight and hotel for Udaipur, each marked estimated, and the sample Mumbai pieces.
- Add another city (with JavaScript) up to five, or type `Manali` to see the choice between places of that name.

## Where the code lives

| Path | What it owns |
| --- | --- |
| `web/trips/views.py` | Form, API, save |
| `web/trips/gate.py` | HTTP call to the gate and the ready check |
| `web/trips/narrative.py` | Template text and the price audit |
| `web/trips/bedrock.py` | Converse API call and the optional Nova draft |
| `web/trips/agent/` | Agent tools, models, the tool-calling loop and replanning |
| `web/trips/agent_input.py`, `agent_service.py`, `agent_views.py` | The assistant's form and API, stored results and approvals |
| `web/trips/knowledge/` | Destination notes, embeddings and search |
| `web/trips/evaluation/` | Evaluation cases, checks and report |
| `gate/internal/server/tools.go` | The four tool endpoints |
| `web/trips/templates/trips/home.html` | The page |
| `web/trips/models.py` | `Trip` and `Itinerary` |
| `gate/cmd/gate/main.go` | Process entry, port 8080 |
| `gate/internal/server/server.go` | `/health`, `/v1/plan`, `/v1/cities`, `/v1/cities/resolve` |
| `gate/internal/plan/plan.go` | One exact trip and the money lines |
| `gate/internal/plan/route.go` | Direct rides and same-day connections |
| `gate/internal/plan/replan.go` | Over-budget search and ranking |
| `gate/internal/plan/validate.go` | Schedule and total checks |
| `gate/internal/plan/provenance.go` | Quote text, currency, status, expiry |
| `gate/internal/plan/freshness.go` | Expired quotes and revalidation |
| `gate/internal/catalog/inventory.json` | Sample flights, buses, hotels, train estimates |
| `gate/internal/plan/estimate.go` | Estimate rules for places outside the sample inventory |
| `gate/internal/places/` | Indian cities and towns: lookup, search, names, distance. Data and its licence notice (`NOTICE`) |
| `gate/tools/placesgen/` | Rebuilds the place data from GeoNames and OurAirports files downloaded by hand |
| `gate/internal/provider/amadeus.go` | Optional Amadeus test client |
| `docker-compose.yml` | Postgres, gate, migrations, web, and worker |
| `Dockerfile`, `start.sh` | Everything in one container |
| `k8s/portage.yaml` | Cluster manifest. It has not been applied. |

Local Django uses SQLite. Docker Compose uses PostgreSQL.

## What this project is not

It does not book tickets. It does not read MakeMyTrip, Agoda, Ixigo, IRCTC, or RedBus. Sample inventory, estimates and an Amadeus test search are not live fares you can buy. An estimated bus or flight is not a claim that such a service runs.

## Place data and attribution

City and town names, alternative names, coordinates, population and state names: © GeoNames (geonames.org), `cities1000`, `admin1CodesASCII` and `admin2Codes`, licensed under Creative Commons Attribution 4.0 (https://creativecommons.org/licenses/by/4.0/). Airport locations: OurAirports (ourairports.com/data), public domain. Both were downloaded on 2026-12-27; `gate/internal/places/NOTICE` lists the changes Portage made and the source checksums. The page footer carries the same credit. To refresh the data, download the four files again and run `go run ./tools/placesgen -in <dir> -downloaded <date>` from `gate/`; the gate tests check that the four sample codes, all 36 states and union territories, and unique labels are still there. The Kubernetes file is a deploy description, not a running cluster.
