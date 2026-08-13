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
| An admin holds the pot and pays out | Funds live in the contract. `claim()` / `refund()` pay the caller their own entitlement. `mark_postponed()` is **permissionless and source-verified** — anyone can call it, but it only opens the universal-refund path when the sources *confirm* the fixture was called off. It can never move money to anyone. |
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
postponements (see [Betting deadline & postponements](#betting-deadline--postponements)).

---

## Betting deadline & postponements

Two time-based rules, both enforced against the **consensus transaction time**
(`gl.message_raw["datetime"]`, part of the signed message and identical for
every validator) versus the immutable on-chain `kickoff_ts` — no wall clock, no
oracle. They close the two ways a market could be gamed around kickoff.

### Irreversible betting close at kickoff

The constructor takes `kickoff_ts` (Unix epoch seconds). `submit_prediction()`
reverts at or after that instant:

```python
if _now_epoch() >= int(self.kickoff_ts):
    raise gl.vm.UserError("betting closed: match has kicked off")
```

So no stake can land once the match has started — and therefore never once the
result is known. The deadline is fixture-specific and set at deploy time; it
cannot be moved, and it is a superset of the existing `status`-gate (a resolved
market is closed regardless of clock).

### Verified, constrained postponements

**`mark_postponed()`** moves a called-off fixture to the `refunding` path. It is
**not an admin power** — it mirrors `resolve()`: permissionless to call, but it
cannot be *asserted*, only *verified*. The constraints enforced on-chain:

1. **Open only.** Callable solely while `open`, so it can never unwind a settled
   market.
2. **After kickoff + a grace window** (`POSTPONE_GRACE_SECS`, 3h). A postponement
   cannot be declared before or during the match window, so it can't be used to
   dodge a bet mid-play. By the time it's callable, the sources show either a
   full-time score or an explicit postponement.
3. **Each source is classified independently, and conflicts are rejected.** Both
   scoreboards are rendered and one LLM classifies **each** source on its own —
   `postponed` / `finished` / `unknown` (plus `unavailable` for a missing
   secondary) — returning `{primary_status, secondary_status, primary_explicit}`
   under `gl.eq_principle.strict_eq`. The fields are constrained enums/bools (no
   free text), so validators reach byte-exact consensus. The contract then
   enforces, deterministically:
   - **A `finished` result on *either* source reverts.** This rejects a plainly
     finished match *and* a conflict where one source says postponed and the
     other shows a full-time score. Refunds never open when any source reports a
     result — a losing bettor cannot convert a decided match into a refund.
   - **The primary (authoritative) source must itself say `postponed`.**
   - **The secondary must agree.** If the secondary is `postponed`, refunds open.
     If the secondary is `unavailable`, the contract falls back to **primary-only,
     but only when the primary is *explicit*** (its text carries a postponed /
     called-off / cancelled / suspended / abandoned wording, not merely a missing
     score); otherwise the market stays `open`. Any other combination (e.g.
     secondary `unknown`) also stays `open`.

   Suspended / abandoned / called-off fixtures with **no full-time score** are
   treated as postponed; a match that kicked off is only postponable if a source
   **explicitly** states it was abandoned / not completed. The guiding rule is
   *prefer safety*: any ambiguity or conflict leaves the market `open` so it can
   still resolve normally later.

Its only reachable outcome is a universal 1:1 refund. Nobody — caller
included — can be paid a *result* this way. Each call increments the on-chain
`postpone_attempts` counter (an anti-grief signal, mirroring `resolve_attempts`).

There is **no admin key that controls the pot** anywhere in this contract.

---

## Public interface

### Constructor

```python
PredictionMarket(team1: str, team2: str, game_date: str, kickoff_ts: int)
```

- `team1` / `team2` — home / away names, spelled as your **primary source**
  spells them (BBC Sport). The resolver normalizes common variants anyway.
- `game_date` — `YYYY-MM-DD`. Used to build both scoreboard URLs.
- `kickoff_ts` — kickoff as **Unix epoch seconds (UTC)**. The betting deadline:
  `submit_prediction()` reverts at or after this instant. It should match
  `game_date` (same fixture), but the deadline is enforced from `kickoff_ts`.

The constructor also records the deployer as `admin` — kept only as a
deployer-of-record label for `get_match_info()`. **It grants no privileged
powers**; every state-changing function is permissionless.

The primary/secondary resolution URLs are derived from `game_date` in the
constructor (BBC + ESPN). To retarget the contract to a different sport or
source, change those two lines.

### Writes

| Method | Who | What it does |
| --- | --- | --- |
| `submit_prediction(pick)` *(payable)* | anyone, while `open` **and before kickoff** | Stake ≥ 2 GEN on `"home"`/`"draw"`/`"away"`. One prediction per address. Reverts at/after `kickoff_ts`. |
| `resolve()` | **anyone**, while `open` | Reads the sources, reaches consensus, settles or refunds. |
| `claim()` | a staker, when `resolved` | Pays the caller their pari-mutuel share (no-op if they lost). |
| `refund()` | a staker, when `refunding` | Returns the caller's original stake 1:1. |
| `mark_postponed()` | **anyone**, while `open`, after kickoff + grace | Source-verified: opens the universal-refund path **only if** the sources confirm the fixture was postponed. Cannot move funds. |

### Views (free reads)

| Method | Returns |
| --- | --- |
| `get_match_info()` | teams, date, `kickoff_ts`, status, result, final score, admin, `resolve_attempts`, `postpone_attempts` |
| `get_pools()` | `home` / `draw` / `away` / `total` pool sizes (wei) |
| `get_my_prediction(user)` | that address's pick, stake, and claimed flag |
| `expected_payout(user)` | hypothetical payout if the user's current pick wins |
| `get_contract_balance()` | current contract balance (wei) |

---

## Lifecycle

```
deploy(team1, team2, date, kickoff_ts)
        │  status = open
        ▼
submit_prediction(pick) + stake     ← many users, one pick each, BEFORE kickoff
        │                             (reverts at/after kickoff_ts)
        ▼
resolve()  ← anyone, after kickoff
        │
   ┌────┴───────────────┐
   ▼                    ▼
status = resolved   status = refunding
(winners → claim)   (all/none correct, OR source-verified
                     mark_postponed after kickoff+grace → refund)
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

// 1. Deploy one market for a fixture. kickoff_ts is Unix epoch seconds (UTC);
//    2026-08-21T19:00:00Z = 1787338800 — the on-chain betting deadline.
const address = await client.deployContract({
  code,                                   // contents of prediction_market.py
  args: ["Arsenal", "Coventry City", "2026-08-21", 1787338800],
});

// 2. Stake 2 GEN on the home side (only before kickoff)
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

A reference instance is live on Bradbury as the **Arsenal vs Coventry City**
market (matchday 1, kickoff `2026-08-21T19:00:00Z` = `1787338800`):

- **`0xb68609B2dBCFD3668333AC29b42f57a3B5b47326`**
- Explorer: <https://explorer-bradbury.genlayer.com/address/0xb68609B2dBCFD3668333AC29b42f57a3B5b47326>

It was deployed from the **exact source in this repo** — the 4-argument
constructor `(team1, team2, game_date, kickoff_ts)` — so `get_match_info()`
reads back the `kickoff_ts` betting deadline and the `postpone_attempts`
counter that this revision adds. It is one of 50 instances (one per fixture)
powering [EPL '27 Predict](https://epl27-predict-web.vercel.app).

### Deployment evidence

- **Source:** this repository, commit
  [`3217419`](https://github.com/Afghanistan8/Self-settling-pari-mutuel-contract/commit/3217419)
  (v0.3.1 — kickoff betting deadline + permissionless, source-verified
  `mark_postponed()`).
- **Deployed address:** `0xb68609B2dBCFD3668333AC29b42f57a3B5b47326`
- **Explorer:** <https://explorer-bradbury.genlayer.com/address/0xb68609B2dBCFD3668333AC29b42f57a3B5b47326>
- **Deploy tx:** `0x0d4ed58b55dacba55ded00f33d0a2898849805f1f78566a941ec719b18af9e81`
- **Verification:** `genlayer code 0xb68609B2dBCFD3668333AC29b42f57a3B5b47326`
  returns a source that diffs byte-identical to
  [`prediction_market.py`](./prediction_market.py) at commit `3217419`, and
  `get_match_info()` on the deployed contract returns both `kickoff_ts` and
  `postpone_attempts` — fields only present on this revision, confirming the
  bytecode matches the current source and not the older, pre-deadline
  revision previously listed here.
- **Features present on this deployment:** kickoff betting deadline
  (`submit_prediction()` reverts at/after `kickoff_ts`) + permissionless,
  source-verified `mark_postponed()` (no admin refund power).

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
