# Agent Budget Guard

Offline, standard-library-only gross-cost preflight and receipt ledger for AI agent jobs. Useful before multimodal evaluation or parallel coding runs. This is executable software, not a prompt or markdown instruction pack.

## Run

Use Python 3.10+; no packages or API credentials required. Run from this repository.

```sh
python agent_budget_guard.py estimate --input-tokens 1000 --output-tokens 2000 --input-rate 1 --output-rate 2
python agent_budget_guard.py init --ledger demo.sqlite --daily-usd 0.01 --job-usd 0.005
python agent_budget_guard.py reserve --ledger demo.sqlite --request-id r1 --job demo --provider synthetic --model fixture --input-tokens 1000 --output-tokens 2000 --input-rate 1 --output-rate 2 --media audio text
python agent_budget_guard.py settle --ledger demo.sqlite --request-id r1 --outcome complete --actual-usd 0.005
python agent_budget_guard.py status --ledger demo.sqlite --job demo
python agent_budget_guard.py receipt --ledger demo.sqlite --request-id r1
python -m unittest -v
```

These examples use **invented fixture prices**, not current provider rates. Amount values are USD, prices USD per million tokens, receipt amounts integer micro-USD. Supply fresh verified prices and conservative token ceilings, including reasoning, tool/system overhead, and media tokens; use fixed-usd for other estimated charges. The estimator rounds upward rather than lowering risk. Gross exposure is pre-credit; net credit eligibility is unknown and never assumed or subtracted. Fees, media pricing, taxes and caching differ by provider: account for these explicitly or do not approve requests.

## Integrate in a caller

1. Initialize one dedicated shared ledger with immutable daily (UTC) and lifetime per-job gross caps. Use fresh non-sensitive request IDs and job names.
2. Reserve immediately before each external request. Only exit 0 and a new receipt authorize **your caller** to proceed. It does not authorize a service payment or substitute for the owner's policy.
3. After the call, record outcome and verified actual **gross** billed cost (USD), not discounted net. If charge is uncertain, omit actual_usd; the estimated reservation remains charged. Unknown and unfinished prior-day exposure also counts today. A charge reported after a day rollover conservatively counts toward the later day too.
4. For initial HTTP429, wait at least 60 seconds (or longer provider Retry-After; settle with --retry-after seconds), then request a fresh reservation; a second failure, incomplete output, unknown outcome or failed job stops for review. No auto-retry transport. A retry that succeeds ends the retry sequence; further work should use a distinct job, still under the same daily limit.
5. Review the receipt and actual provider billing; if actual gross exceeds the cap, the receipt flags the overrun. Never treat a receipt or input modality as evidence the model actually reviewed a recording.

## Library

```python
from agent_budget_guard import Ledger, GuardError
with Ledger("demo.sqlite") as ledger:
    ledger.initialize("0.01", "0.005")
    try:
        receipt = ledger.reserve("r1", "demo", "synthetic", "fixture",
                                 1000, 2000, "1", "2", ["audio", "text"])
    except GuardError:
        # Stop; do not issue any API request.
        pass
```

Dates and receipts are UTC; SQLite BEGIN IMMEDIATE serializes budget reservation across competing processes; UTC day and cooldown timestamps are sampled only after acquiring the transaction lock, including waits across midnight. Closed/replayed IDs are rejected. Per-job work is serial, across jobs reservations can run concurrently. No prompt, response, API key, path to media, raw provider error or user name is accepted by design. Labels must be short lowercase safe labels; do not put personal data or token-shaped secrets in labels. No API network client, provider account management, authentication or automated external billing is built in.

## Limitations and threat model

This cannot actually stop network calls made outside an integrating caller, guarantee provider billing, or prevent an operator from editing/deleting a ledger. This is not a tamper-resistant compliance log. A gross cap is enforced only against estimates and recorded exposure; actual charges can exceed an estimate and asynchronously reported charges may arrive later. Keep a single local ledger on a local filesystem; separate copies do not coordinate. Do not trust external text as billing evidence. Unknown billing remains reserved until operator review; there is no silent reset or reconciliation of finalized receipts in this version. Media modality fields describe intended request inputs, not completed analysis. Keep provider-side caps, disabled top-ups and approved spend limits as additional safeguards. Zero daily cost requires verified zero pricing/no fees, not guesswork.

## Tests

`python -m unittest -v` uses only deterministic synthetic fixtures and temporary SQLite databases. No network, account data or paid inference. The suite covers precise costing, caps, replay, concurrent reservations, gross vs promo, unknown charge, incomplete and 429 behavior, and the actual CLI.

MIT license.
