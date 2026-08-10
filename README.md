# Self-Settling Pari-Mutuel Contract

A single-file [GenLayer](https://genlayer.com) Intelligent Contract that runs a
complete **pari-mutuel betting market with no oracle and no custodian**.

A normal on-chain betting market has two unavoidable trust points:

1. an **oracle** that reports who won, and
2. an **admin/custodian** that holds the pot and pays winners.

Both can lie, stall, or disappear with the money. This contract removes *both*
by using GenLayer's native capabilities — validators read the real-world result
directly from the web and reach consensus on it, and settlement is a public,
permissionless function that no privileged key controls. The contract itself is
the only thing that ever holds or moves funds.

It was extracted, verbatim, from the per-match markets behind
[EPL '27 Predict](https://epl27-predict-web.vercel.app) and is written to be
reused for **any binary/ternary real-world event** (sports, elections, "will X
happen by date Y") — swap the teams for your outcomes and the resolution URLs
for your sources.

---

## Why this needs GenLayer (and not a normal chain)

| Trust point in a normal market | How this contract removes it |
| --- | --- |
| An oracle service pushes the score on-chain | `resolve()` reads the score **itself** via `gl.nondet.web.render()` and reaches validator consensus on it — no external reporter, no signed feed to trust. |
| An admin decides the winner | The result is derived from the fetched web pages under `gl.eq_principle.strict_eq`; validators must **agree on the exact score** or nothing settles. |
| An admin holds the pot and pays out | Funds live in the contract. `claim()` / `refund()` pay the caller their own entitlement. The one admin function (`mark_postponed`) **cannot move money** — it can only open the universal-refund path. |
| Someone must be trusted to *trigger* settlement | `resolve()` is `@gl.public.write` — **anyone** can call it. No privileged settler. |

This is the distinction the GenLayer portal draws between "a better LLM response"
and "a real trust problem": the LLM here is not answering a question for a user,
it is **replacing the oracle and the custodian of a real-money market**.

---

## How resolution works

`resolve()` is the heart of the contract. It:

1. **Refuses to re-settle.** If the match already left the `open` state it
   reverts, so a decided market can never be reopened or double-resolved.
2. **Reads two independent sources on-chain.** It renders a **primary**
   (BBC Sport scoreboard for the date) and a **secondary** (ESPN scoreboard).
   The secondary is best-effort: if it fails to render, the contract falls back
   to the primary alone rather than stalling.
3. **Cross-checks with one LLM prompt** that returns strict JSON
   (`{score, winner, agreement}`). The prompt:
   - bases the verdict on the primary source,
   - returns `winner = -1` (unresolved) if the match hasn't finished, **or** if
     both sources are finished but *disagree* on the winner — it never guesses,
   - normalizes club names (e.g. `"Man Utd"` = `"Manchester United"`,
     `"Spurs"` = `"Tottenham"`) so a spelling difference can't break settlement.
4. **Reaches consensus with `gl.eq_principle.strict_eq`.** The final score is an
   *objective fact*, so strict equality is the correct principle: every
   validator must independently arrive at the same `{score, winner}` or the
   transaction does not finalize. A single hallucinating node cannot move funds.
5. **Only then settles.** It maps `winner` → `home`/`draw`/`away`, records the
   final score, and flips status to `resolved` (winners can claim) — unless an
   edge case forces the refund path (below).

Every call increments `resolve_attempts`, an on-chain counter that makes
repeated pre-finish poking observable (a light anti-grief signal; the real
pacing is done by whatever off-chain scheduler calls it).

### `strict_eq` vs. the non-comparative principle

This contract deliberately uses **`strict_eq`**, not the non-comparative
principle, because it is settling a *fact* (the score) where any disagreement
should block payout. A companion contract in the parent project uses
`prompt_non_comparative` for *subjective* pre-match predictions — the opposite
choice for the opposite kind of question. Picking the right equivalence
principle for the kind of claim you're resolving is the key GenLayer design
decision, and this repo is a worked example of the objective-fact side.

---

## Payout math (pari-mutuel, dust-safe)

Winners split the **entire** pool (both sides) in proportion to their stake:

```
payout = stake * total_pool / winning_pool
```

Integer division rounds every payout **down**, which would normally strand a few
wei in the contract forever. This contract avoids that: it tracks how much of
the winning side has already claimed, and the **last winner to claim** (the one
whose stake completes the winning pool) is paid the entire remaining contract
balance — their fair share *plus* all accumulated rounding dust. **Zero wei is
ever permanently locked.**

### Refund edge cases ("Option X")

If, at resolution, the pool cannot pay out fairly, the contract switches to a
universal 1:1 refund instead of paying anyone:

- **Nobody picked the winning outcome** (`winning_pool == 0`), or
- **Everybody picked the winning outcome** (`winning_pool == total_pool`, so
  there are no losers to fund a profit).

In both cases status becomes `refunding` and every staker can call `refund()`
to reclaim exactly what they put in. The same path is used for real-world
postponements (see `mark_postponed`).

---

## The only admin power, and why it's safe

The constructor records the deployer as `admin`. That address can call exactly
one state-changing function that users can't:

**`mark_postponed()`** — flips a still-**open** match to the `refunding` state so
stakers can withdraw. That is its *entire* effect. It:

- cannot set a result,
- cannot pay the admin (or anyone) a single wei,
- cannot change the pools or reach any staker's stake,
- is only callable while the match is still `open` (never after a winner is
  decided, so it can't unwind a settled market).

The worst an abusive admin can do is force an *unnecessary refund* — which
returns everyone's money. There is **no admin key that controls the pot.**

---

## Public interface

### Constructor

```python
PredictionMarket(team1: str, team2: str, game_date: str)
```

- `team1` / `team2` — home / away names, spelled as your **primary source**
  spells them (BBC Sport). The resolver normalizes common variants anyway.
- `game_date` — `YYYY-MM-DD`. Used to build both scoreboard URLs.

The primary/secondary resolution URLs are derived from `game_date` in the
constructor (BBC + ESPN). To retarget the contract to a different sport or
source, change those two lines.

### Writes

| Method | Who | What it does |
| --- | --- | --- |
| `submit_prediction(pick)` *(payable)* | anyone, while `open` | Stake ≥ 2 GEN on `"home"`/`"draw"`/`"away"`. One prediction per address. |
| `resolve()` | **anyone**, while `open` | Reads the sources, reaches consensus, settles or refunds. |
| `claim()` | a staker, when `resolved` | Pays the caller their pari-mutuel share (no-op if they lost). |
| `refund()` | a staker, when `refunding` | Returns the caller's original stake 1:1. |
| `mark_postponed()` | **admin only**, while `open` | Opens the universal-refund path. Cannot move funds. |

### Views (free reads)

| Method | Returns |
| --- | --- |
| `get_match_info()` | teams, date, status, result, final score, admin, `resolve_attempts` |
| `get_pools()` | `home` / `draw` / `away` / `total` pool sizes (wei) |
| `get_my_prediction(user)` | that address's pick, stake, and claimed flag |
| `expected_payout(user)` | hypothetical payout if the user's current pick wins |
| `get_contract_balance()` | current contract balance (wei) |

---

## Lifecycle

```
deploy(team1, team2, date)
        │  status = open
        ▼
submit_prediction(pick) + stake     ← many users, one pick each
        │
        ▼
resolve()  ← anyone, after kickoff
        │
   ┌────┴───────────────┐
   ▼                    ▼
status = resolved   status = refunding
(winners → claim)   (postponed, or all/none correct → refund)
```

---

## Deploy & try it

This is a standard GenLayer Python contract (`gl.Contract`). You can deploy and
call it with the [GenLayer Studio](https://studio.genlayer.com) or
[`genlayer-js`](https://www.npmjs.com/package/genlayer-js).

```js
import { createClient } from "genlayer-js";
import { testnetBradbury } from "genlayer-js/chains";

const client = createClient({ chain: testnetBradbury, account, provider });

// 1. Deploy one market for a fixture
const address = await client.deployContract({
  code,                                   // contents of prediction_market.py
  args: ["Arsenal", "Coventry City", "2026-08-21"],
});

// 2. Stake 2 GEN on the home side
await client.writeContract({
  address, functionName: "submit_prediction", args: ["home"],
  value: 2_000_000_000_000_000_000n,
});

// 3. After the match, anyone settles it
await client.writeContract({ address, functionName: "resolve", args: [] });

// 4. A winner collects
await client.writeContract({ address, functionName: "claim", args: [] });
```

> **Timing:** `resolve()` only settles once the primary source shows a finished
> full-time score. Call it after the match ends; if it returns `winner = -1`
> (not finished, or sources disagree) the market stays `open` and you retry
> later.

---

## Reference deployment (GenLayer Bradbury testnet)

This exact contract is live on Bradbury as the **Arsenal vs Coventry City**
market (matchday 1, 2026-08-21):

- **`0x9c7D8791659f8F4957fC1B7130eaB78755FEe4aA`**
- Explorer: <https://explorer-bradbury.genlayer.com/address/0x9c7D8791659f8F4957fC1B7130eaB78755FEe4aA>

It is one of 50 identical instances (one per fixture) powering
[EPL '27 Predict](https://epl27-predict-web.vercel.app).

---

## Design notes & limitations

- **One match per contract.** Each fixture is its own instance, so a bug or a
  griefed resolution is blast-contained to that one match's pool — no shared
  state across markets. The trade-off is a deploy per fixture.
- **Source dependency.** Resolution trusts that the BBC/ESPN scoreboards for the
  date are reachable and show a finished score. If both are unavailable the
  market simply stays `open` and can be resolved later — it never settles on
  missing data.
- **Testnet.** Deployed on GenLayer Bradbury (chain 4221) with test GEN; this is
  a demonstration of the pattern, not audited for mainnet real-money use.
- **`resolve()` cost.** Each call runs a web render + LLM prompt across
  validators, so it is not free to spam; the on-chain `resolve_attempts` counter
  plus off-chain pacing keep this in check.

---

## License

[MIT](./LICENSE) — copy it, adapt it, ship your own market.
