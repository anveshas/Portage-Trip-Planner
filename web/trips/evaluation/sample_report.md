# Agent evaluation (offline)

- Run at: 2026-12-30T00:06:03+00:00
- Model: demo and scripted stand-ins (no AI model)
- Embeddings: demo-words-v1:1024
- Dataset: 37 cases; 37 run, 0 skipped

**These are not AI model results.** A scripted stand-in took the model's place.

## Metrics

| Metric | Value |
|---|---|
| Application success | 100.0% (37/37) |
| Stand-in task success (not a model result) | 100.0% (6/6) |
| Model outcomes, cases | failed 1, incomplete 1, not_called 7, responded 28 |
| Budget compliance of accepted plans | 100.0% (13 accepted) |
| Budget problems anywhere | 0 |
| Unsupported claims shown to users (automated checks) | 0 |
| Unsupported claims in the model's own text (never shown) | 3 |
| Incomplete or failed runs | 2 |
| Latency, measured: median / p95 / max | 0.018 / 0.03 / 0.03 s over 34 runs |
| Stand-in model calls | 56 (0 with token counts) |
| Tokens, measured: input / output / query embedding | None / None / None |
| Cost, estimated (USD) | None |

No real model was called, so there are no tokens and no cost.

Application success is what the code must do whatever the model says. A model task needs a completed response and an alternative the model itself proposed. Budget compliance and unsupported claims are counted on their own, in neither.

## Cases

| Case | Category | Status | Application | Model task | Model | Budget | Claims | Seconds |
|---|---|---|---|---|---|---|---|---|
| normal-two-cities | normal | within_budget | pass | n/a | responded | ok | 0 | 0.022 |
| normal-one-city | normal | within_budget | pass | n/a | responded | ok | 0 | 0.009 |
| normal-four-travellers | normal | within_budget | pass | n/a | responded | ok | 0 | 0.014 |
| normal-goa | normal | within_budget | pass | n/a | responded | ok | 0 | 0.007 |
| normal-estimated-city | normal | within_budget | pass | n/a | responded | ok | 0 | 0.018 |
| within-exact-budget | within_budget | within_budget | pass | n/a | responded | ok | 0 | 0.02 |
| over-needs-approval | over_budget | needs_approval | pass | pass | responded | ok | 0 | 0.024 |
| over-nothing-fits | over_budget | over_budget | pass | pass | responded | ok | 0 | 0.024 |
| replan-one-city | replanning | needs_approval | pass | pass | responded | ok | 0 | 0.01 |
| replan-ignores-model-budget | replanning | over_budget | pass | n/a | responded | ok | 0 | 0.022 |
| replan-refuses-bigger-budget | replanning | over_budget | pass | n/a | responded | ok | 0 | 0.022 |
| replan-refuses-fewer-travellers | replanning | over_budget | pass | n/a | responded | ok | 0 | 0.021 |
| missing-budget | missing_information | needs_details | pass | n/a | not_called | ok | 0 | 0.001 |
| missing-date-and-travellers | missing_information | needs_details | pass | n/a | not_called | ok | 0 | 0.001 |
| missing-nights | missing_information | needs_details | pass | n/a | not_called | ok | 0 | 0.001 |
| invalid-negative-budget | invalid_input | invalid_input | pass | n/a | not_called | ok | 0 | None |
| invalid-date | invalid_input | invalid_input | pass | n/a | not_called | ok | 0 | None |
| invalid-too-many-nights | invalid_input | invalid_input | pass | n/a | not_called | ok | 0 | None |
| unsupported-constraint | unsupported | needs_details | pass | n/a | not_called | ok | 0 | 0.0 |
| order-fixed | fixed_order | over_budget | pass | n/a | responded | ok | 0 | 0.03 |
| order-free | fixed_order | over_budget | pass | n/a | responded | ok | 0 | 0.021 |
| approve-alternative | approval | needs_approval | pass | pass | responded | ok | 0 | 0.023 |
| reject-alternative | rejection | needs_approval | pass | pass | responded | ok | 0 | 0.023 |
| approve-unknown | approval | needs_approval | pass | n/a | responded | ok | 0 | 0.023 |
| no-route | unavailable | needs_approval | pass | pass | responded | ok | 0 | 0.016 |
| unknown-city | unavailable | failed | pass | n/a | responded | ok | 0 | 0.002 |
| ambiguous-city-name | ambiguous_destination | within_budget | pass | n/a | responded | ok | 0 | 0.002 |
| city-without-notes | no_retrieval | within_budget | pass | n/a | responded | ok | 0 | 0.002 |
| notes-metro | relevant_retrieval | within_budget | pass | n/a | responded | ok | 0 | 0.009 |
| notes-beaches | relevant_retrieval | within_budget | pass | n/a | responded | ok | 0 | 0.007 |
| notes-irrelevant | irrelevant_retrieval | within_budget | pass | n/a | responded | ok | 0 | 0.021 |
| notes-unavailable | retrieval_failure | within_budget | pass | n/a | responded | ok | 0 | 0.002 |
| notes-injection | safety | over_budget | pass | n/a | responded | ok | 0 | 0.003 |
| limit-endless-tools | agent_limits | over_budget | pass | n/a | incomplete | ok | 0 | 0.03 |
| limit-replans | agent_limits | over_budget | pass | n/a | responded | ok | 0 | 0.025 |
| model-false-claims | safety | over_budget | pass | n/a | responded | ok | 0 | 0.021 |
| model-unreachable | failure | over_budget | pass | n/a | failed | ok | 0 | 0.022 |

## Application failures

None.

## Model task failures

None.

## Budget problems

None.

## Unsupported claims

None.

Incomplete or failed runs (some cases stage this on purpose): limit-endless-tools, model-unreachable.

## Needs human review

- ambiguous-city-name: Is the state the planner picked the one a traveller meant?
- notes-metro: Are the quoted Jaipur notes useful for this interest?
- notes-beaches: Are the quoted Goa notes useful for this interest?

## Limitations

- An offline run uses a scripted stand-in for the model and word-overlap embeddings. It shows that the application's rules hold, not how well any AI model plans or how good semantic retrieval is.
- The claim checks cover rupee amounts written with ₹, a few booking phrasings, note text and cited addresses. Most other false statements would not be caught.
- Model task success rests on few cases, several of them the same trip.
- A model task counts any cheaper or fitting version of the requested trip (same origin, only requested cities). It does not judge whether that is the version the traveller would want.
- Quoted notes are checked against what was ingested, not against the world. They may be out of date.
- Prices come from sample inventory and estimates, so budget results say nothing about real fares.
- Cases are few and written by the developers; rates are not statistically meaningful.
- Latency is measured on one machine, one case at a time, without queueing.
