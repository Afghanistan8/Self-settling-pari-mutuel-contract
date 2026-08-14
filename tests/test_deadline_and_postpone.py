# Direct-mode tests for the self-settling pari-mutuel contract.
#
# Focus (GenLayer Steward request): the fixture-specific betting deadline, the
# verifiable, constrained postponement policy, and the terminal-timeout
# fail-safe (mark_expired()) that bounds fund lock even if both scoreboards
# become permanently unreachable or perpetually ambiguous — plus proof that
# the normal resolve/claim path is untouched.
#
# Run:  python -m pytest tests/ -v      (uses the gltest pytest plugin)
#   or: python tests/test_deadline_and_postpone.py   (standalone, no pytest)
#
# Time model (see repo README): GenLayer exposes the consensus tx time as an
# ISO string on gl.message_raw["datetime"]. gltest's vm.warp() moves
# datetime.now(); we ALSO set gl.message_raw["datetime"] so the contract's
# _now_epoch() (which reads the message) advances too. Both are set by _at().

import os
import json
import datetime as _dt

from gltest.direct import VMContext, deploy_contract, create_address

HERE = os.path.dirname(os.path.abspath(__file__))
CONTRACT = os.path.join(HERE, "..", "prediction_market.py")

# Arsenal vs Coventry City, matchday 1 — kickoff 2026-08-21T19:00:00Z.
KICKOFF_TS = 1787338800
GRACE = 10800  # POSTPONE_GRACE_SECS in the contract (3h)
TIMEOUT = 14 * 24 * 3600  # MARKET_TIMEOUT_SECS in the contract (14 days)
TWO_GEN = 2_000_000_000_000_000_000


def _iso(epoch: int) -> str:
    return (
        _dt.datetime(1970, 1, 1, tzinfo=_dt.timezone.utc)
        + _dt.timedelta(seconds=epoch)
    ).isoformat().replace("+00:00", "Z")


def _at(vm, epoch: int) -> None:
    """Set BOTH the harness clock and the contract-visible message datetime.

    Before deploy the genlayer SDK isn't importable yet; vm.warp() alone sets
    vm._datetime, which is injected as the deploy-time message datetime. After
    deploy we also mutate gl.message_raw["datetime"] so the contract's
    _now_epoch() advances (warp only moves datetime.now(), not the message)."""
    iso = _iso(epoch)
    vm.warp(iso)
    import sys
    if "genlayer.gl" in sys.modules:
        sys.modules["genlayer.gl"].message_raw["datetime"] = iso


# ---- BBC/ESPN mock pages -------------------------------------------------

def _finished_page() -> str:
    return "Premier League. Arsenal 2-1 Coventry City. Full time. Match finished."


def _postponed_page() -> str:
    return (
        "Premier League. Arsenal v Coventry City. POSTPONED. "
        "The fixture has been called off. No score."
    )


def _upcoming_page() -> str:
    return "Premier League. Arsenal v Coventry City. Kick off 19:00. Not started."


def _abandoned_page() -> str:
    return (
        "Premier League. Arsenal v Coventry City. ABANDONED. "
        "The match was abandoned after kick-off; no full-time score recorded."
    )


def _fenced(obj) -> str:
    """Wrap JSON in a ```json fence, as real LLMs do. The contract strips the
    fence then json.loads(). Fenced text is not valid JSON, so gltest's LLM
    mock passes it through as a raw string (matching exec_prompt without
    response_format) instead of auto-parsing it to a dict."""
    return "```json\n" + json.dumps(obj) + "\n```"


def _mock_result(vm, winner: int = 1, score: str = "2:1") -> None:
    vm.mock_web(r"bbc\.com", {"status": 200, "body": _finished_page()})
    vm.mock_web(r"espn\.com", {"status": 200, "body": _finished_page()})
    vm.mock_llm(
        r"FULL-TIME score",
        _fenced({"score": score, "winner": winner, "agreement": "agree"}),
    )


def _mock_postponed_sources(vm, status: str = "postponed") -> None:
    """Back-compat shim: BOTH sources behave identically.

    The contract now classifies each source independently and returns
    {primary_status, secondary_status, primary_explicit}. This helper maps the
    original single `status` onto both sources so the pre-existing tests keep
    exercising the same scenarios (both agree postponed / both finished / both
    unknown)."""
    if status == "postponed":
        page = _postponed_page()
        out = {
            "primary_status": "postponed",
            "secondary_status": "postponed",
            "primary_explicit": True,
        }
    elif status == "finished":
        page = _finished_page()
        out = {
            "primary_status": "finished",
            "secondary_status": "finished",
            "primary_explicit": False,
        }
    else:  # "unknown"
        page = _upcoming_page()
        out = {
            "primary_status": "unknown",
            "secondary_status": "unknown",
            "primary_explicit": False,
        }
    vm.mock_web(r"bbc\.com", {"status": 200, "body": page})
    vm.mock_web(r"espn\.com", {"status": 200, "body": page})
    vm.mock_llm(r"POSTPONED", _fenced(out))


def _mock_postpone_verdict(
    vm,
    primary_status: str,
    secondary_status: str,
    primary_explicit: bool,
    primary_page: str = None,
    secondary_page: str = None,
) -> None:
    """Fine-grained control for the conflict / missing-secondary tests: sets the
    two rendered pages and the LLM's per-source verdict independently.

    Pass secondary_page="" to simulate an unavailable secondary — the contract
    renders an empty body and forces secondary_status -> "unavailable" on-chain,
    regardless of what the model returned for that field."""
    vm.mock_web(
        r"bbc\.com",
        {"status": 200, "body": primary_page if primary_page is not None else _postponed_page()},
    )
    if secondary_page is not None:
        vm.mock_web(r"espn\.com", {"status": 200, "body": secondary_page})
    vm.mock_llm(
        r"POSTPONED",
        _fenced({
            "primary_status": primary_status,
            "secondary_status": secondary_status,
            "primary_explicit": primary_explicit,
        }),
    )


# ---- test harness --------------------------------------------------------

_RESULTS = []


def _run(name, fn):
    vm = VMContext()
    vm.sender = create_address("deployer")
    _at(vm, KICKOFF_TS - 7 * 24 * 3600)  # deploy a week before kickoff
    try:
        with vm.activate():
            c = deploy_contract(CONTRACT, vm, "Arsenal", "Coventry City",
                                "2026-08-21", KICKOFF_TS)
            fn(vm, c)
        _RESULTS.append((name, True, ""))
        print(f"  PASS  {name}")
    except Exception as e:
        _RESULTS.append((name, False, str(e)))
        print(f"  FAIL  {name}: {e}")


def _stake(vm, c, who, pick, amount=TWO_GEN):
    vm.sender = create_address(who)
    vm.value = amount
    c.submit_prediction(pick)
    vm.value = 0


# ========================================================================
# BETTING DEADLINE / IRREVERSIBLE CLOSE
# ========================================================================

def test_bet_before_kickoff_ok(vm, c):
    _at(vm, KICKOFF_TS - 3600)  # 1h before
    _stake(vm, c, "alice", "home")
    info = c.get_my_prediction(create_address("alice"))
    assert info["has_predicted"] is True, info
    assert int(c.get_pools()["home"]) == TWO_GEN


def test_bet_one_second_before_kickoff_ok(vm, c):
    _at(vm, KICKOFF_TS - 1)
    _stake(vm, c, "alice", "draw")
    assert int(c.get_pools()["draw"]) == TWO_GEN


def test_bet_at_exact_kickoff_reverts(vm, c):
    _at(vm, KICKOFF_TS)
    vm.sender = create_address("late")
    vm.value = TWO_GEN
    with vm.expect_revert("betting closed"):
        c.submit_prediction("home")
    vm.value = 0


def test_bet_after_kickoff_reverts(vm, c):
    _at(vm, KICKOFF_TS + 60 * 45)  # 45' into the match
    vm.sender = create_address("late")
    vm.value = TWO_GEN
    with vm.expect_revert("betting closed"):
        c.submit_prediction("away")
    vm.value = 0


def test_bet_after_result_known_reverts(vm, c):
    # Long after full time: still closed (superset of "after kickoff").
    _at(vm, KICKOFF_TS + 3 * 3600)
    vm.sender = create_address("sharp")
    vm.value = TWO_GEN
    with vm.expect_revert("betting closed"):
        c.submit_prediction("home")
    vm.value = 0


def test_deadline_is_irreversible_after_resolve(vm, c):
    # Bet, resolve, then even a "past" timestamp cannot reopen betting.
    _at(vm, KICKOFF_TS - 3600)
    _stake(vm, c, "alice", "home")
    _stake(vm, c, "bob", "away")
    _at(vm, KICKOFF_TS + 2 * 3600)
    _mock_result(vm, winner=1)
    vm.sender = create_address("anyone")
    c.resolve()
    assert c.get_match_info()["status"] == "resolved"
    # Try to sneak a bet in with a pre-kickoff clock — status gate blocks it.
    _at(vm, KICKOFF_TS - 3600)
    vm.sender = create_address("cheater")
    vm.value = TWO_GEN
    with vm.expect_revert("predictions closed"):
        c.submit_prediction("home")
    vm.value = 0


# ========================================================================
# HAPPY PATH STILL WORKS (deadline change didn't break settlement)
# ========================================================================

def test_resolve_and_claim_pays_winner(vm, c):
    _at(vm, KICKOFF_TS - 3600)
    _stake(vm, c, "alice", "home")   # winner
    _stake(vm, c, "bob", "away")     # loser
    _at(vm, KICKOFF_TS + 2 * 3600)
    _mock_result(vm, winner=1, score="2:1")
    vm.sender = create_address("cron")
    c.resolve()
    info = c.get_match_info()
    assert info["status"] == "resolved", info
    assert info["result"] == "home", info
    assert info["final_score"] == "2:1", info
    # Winner claims the whole pool (4 GEN). Fund contract balance for payout.
    vm.deal(vm._contract_address, 2 * TWO_GEN)
    vm.sender = create_address("alice")
    c.claim()
    assert c.get_my_prediction(create_address("alice"))["claimed"] is True


# ========================================================================
# POSTPONEMENT: VERIFIABLE + CONSTRAINED
# ========================================================================

def test_postpone_too_early_reverts(vm, c):
    _at(vm, KICKOFF_TS - 3600)
    _stake(vm, c, "alice", "home")
    # During the grace window (match may still be in play) → must revert on time.
    _at(vm, KICKOFF_TS + GRACE - 1)
    _mock_postponed_sources(vm, "postponed")
    vm.sender = create_address("anyone")
    with vm.expect_revert("too early"):
        c.mark_postponed()


def test_postpone_confirmed_opens_refunds(vm, c):
    _at(vm, KICKOFF_TS - 3600)
    _stake(vm, c, "alice", "home")
    _stake(vm, c, "bob", "away")
    _at(vm, KICKOFF_TS + GRACE + 60)
    _mock_postponed_sources(vm, "postponed")
    vm.sender = create_address("anyone")
    c.mark_postponed()
    assert c.get_match_info()["status"] == "refunding"
    # Everyone can reclaim their own stake 1:1.
    vm.deal(vm._contract_address, 2 * TWO_GEN)
    vm.sender = create_address("alice")
    c.refund()
    assert c.get_my_prediction(create_address("alice"))["claimed"] is True


def test_postpone_when_actually_finished_reverts(vm, c):
    # The key anti-abuse case: a match that FINISHED cannot be turned into a
    # refund by calling mark_postponed — a source reports a finished result.
    _at(vm, KICKOFF_TS - 3600)
    _stake(vm, c, "alice", "home")
    _at(vm, KICKOFF_TS + GRACE + 60)
    _mock_postponed_sources(vm, "finished")  # both sources report finished
    vm.sender = create_address("loser")
    with vm.expect_revert("finished result"):
        c.mark_postponed()
    assert c.get_match_info()["status"] == "open"  # stays open → can resolve


def test_postpone_unknown_reverts(vm, c):
    _at(vm, KICKOFF_TS - 3600)
    _stake(vm, c, "alice", "home")
    _at(vm, KICKOFF_TS + GRACE + 60)
    _mock_postponed_sources(vm, "unknown")
    vm.sender = create_address("anyone")
    with vm.expect_revert("does not confirm postponement"):
        c.mark_postponed()
    assert c.get_match_info()["status"] == "open"


def test_postpone_cannot_unwind_resolved(vm, c):
    # Once resolved, mark_postponed is refused (status gate).
    _at(vm, KICKOFF_TS - 3600)
    _stake(vm, c, "alice", "home")
    _stake(vm, c, "bob", "away")
    _at(vm, KICKOFF_TS + 2 * 3600)
    _mock_result(vm, winner=1)
    vm.sender = create_address("cron")
    c.resolve()
    assert c.get_match_info()["status"] == "resolved"
    _at(vm, KICKOFF_TS + 5 * 3600)
    _mock_postponed_sources(vm, "postponed")
    vm.sender = create_address("loser")
    with vm.expect_revert("still open"):
        c.mark_postponed()


# ========================================================================
# POSTPONEMENT: CONFLICTS, MISSING SECONDARY, ABANDONED-AFTER-PLAY
# (second steward request)
# ========================================================================

def test_postpone_abandoned_after_play_opens_refunds(vm, c):
    # A match that KICKED OFF and was then abandoned (no full-time score), with
    # both sources explicitly agreeing "abandoned", opens the refund path.
    # This is well after kickoff + grace, i.e. play had begun.
    _at(vm, KICKOFF_TS - 3600)
    _stake(vm, c, "alice", "home")
    _stake(vm, c, "bob", "away")
    _at(vm, KICKOFF_TS + GRACE + 3600)  # play began, then called
    _mock_postpone_verdict(
        vm,
        primary_status="postponed",
        secondary_status="postponed",
        primary_explicit=True,
        primary_page=_abandoned_page(),
        secondary_page=_abandoned_page(),
    )
    vm.sender = create_address("anyone")
    c.mark_postponed()
    assert c.get_match_info()["status"] == "refunding"


def test_postpone_conflict_primary_postponed_secondary_finished_reverts(vm, c):
    # CONFLICT: primary says postponed, secondary shows a finished score.
    # A finished result on EITHER source must block refunds → stays open.
    _at(vm, KICKOFF_TS - 3600)
    _stake(vm, c, "alice", "home")
    _at(vm, KICKOFF_TS + GRACE + 60)
    _mock_postpone_verdict(
        vm,
        primary_status="postponed",
        secondary_status="finished",
        primary_explicit=True,
        primary_page=_postponed_page(),
        secondary_page=_finished_page(),
    )
    vm.sender = create_address("loser")
    with vm.expect_revert("finished result"):
        c.mark_postponed()
    assert c.get_match_info()["status"] == "open"


def test_postpone_conflict_primary_finished_secondary_postponed_reverts(vm, c):
    # CONFLICT the other way: primary shows a finished score, secondary says
    # postponed. Still blocked — a decided match is never refunded.
    _at(vm, KICKOFF_TS - 3600)
    _stake(vm, c, "alice", "home")
    _at(vm, KICKOFF_TS + GRACE + 60)
    _mock_postpone_verdict(
        vm,
        primary_status="finished",
        secondary_status="postponed",
        primary_explicit=False,
        primary_page=_finished_page(),
        secondary_page=_postponed_page(),
    )
    vm.sender = create_address("loser")
    with vm.expect_revert("finished result"):
        c.mark_postponed()
    assert c.get_match_info()["status"] == "open"


def test_postpone_missing_secondary_explicit_primary_opens_refunds(vm, c):
    # Safe missing-secondary policy: secondary unavailable (empty render) but
    # the primary is EXPLICIT → fall back to primary-only and open refunds.
    _at(vm, KICKOFF_TS - 3600)
    _stake(vm, c, "alice", "home")
    _stake(vm, c, "bob", "away")
    _at(vm, KICKOFF_TS + GRACE + 60)
    _mock_postpone_verdict(
        vm,
        primary_status="postponed",
        secondary_status="unavailable",
        primary_explicit=True,
        primary_page=_postponed_page(),
        secondary_page="",  # unavailable → contract forces "unavailable"
    )
    vm.sender = create_address("anyone")
    c.mark_postponed()
    assert c.get_match_info()["status"] == "refunding"


def test_postpone_missing_secondary_not_explicit_stays_open(vm, c):
    # Missing secondary AND primary not explicit → too weak; stay OPEN.
    _at(vm, KICKOFF_TS - 3600)
    _stake(vm, c, "alice", "home")
    _at(vm, KICKOFF_TS + GRACE + 60)
    _mock_postpone_verdict(
        vm,
        primary_status="postponed",
        secondary_status="unavailable",
        primary_explicit=False,  # e.g. just missing a score, no explicit word
        primary_page=_postponed_page(),
        secondary_page="",
    )
    vm.sender = create_address("anyone")
    with vm.expect_revert("primary not explicit"):
        c.mark_postponed()
    assert c.get_match_info()["status"] == "open"


def test_postpone_secondary_unknown_stays_open(vm, c):
    # Primary explicitly postponed, but secondary present and "unknown" (does
    # not confirm) → conservative: stay OPEN.
    _at(vm, KICKOFF_TS - 3600)
    _stake(vm, c, "alice", "home")
    _at(vm, KICKOFF_TS + GRACE + 60)
    _mock_postpone_verdict(
        vm,
        primary_status="postponed",
        secondary_status="unknown",
        primary_explicit=True,
        primary_page=_postponed_page(),
        secondary_page=_upcoming_page(),
    )
    vm.sender = create_address("anyone")
    with vm.expect_revert("secondary source does not confirm"):
        c.mark_postponed()
    assert c.get_match_info()["status"] == "open"


# ========================================================================
# TERMINAL TIMEOUT FAIL-SAFE: mark_expired()
# (third steward request — fund-liveness if sources are permanently broken)
# ========================================================================

def test_expire_too_early_reverts(vm, c):
    # Still well within the normal resolve()/mark_postponed() window -> must
    # revert on time, regardless of source state (none mocked here at all,
    # proving the time gate is checked before any source is ever touched).
    _at(vm, KICKOFF_TS - 3600)
    _stake(vm, c, "alice", "home")
    _at(vm, KICKOFF_TS + GRACE + 60)
    vm.sender = create_address("anyone")
    with vm.expect_revert("too early"):
        c.mark_expired()
    assert c.get_match_info()["status"] == "open"


def test_expire_after_timeout_opens_refunds(vm, c):
    # Past the terminal timeout, with NO web/LLM mocks configured at all --
    # if mark_expired() tried to read a source this would error out instead
    # of reverting cleanly, so a clean pass proves it consults no source.
    _at(vm, KICKOFF_TS - 3600)
    _stake(vm, c, "alice", "home")
    _stake(vm, c, "bob", "away")
    _at(vm, KICKOFF_TS + TIMEOUT + 1)
    vm.sender = create_address("anyone")
    c.mark_expired()
    assert c.get_match_info()["status"] == "refunding"
    # Everyone can reclaim their own stake 1:1, exactly like mark_postponed().
    vm.deal(vm._contract_address, 2 * TWO_GEN)
    vm.sender = create_address("alice")
    c.refund()
    assert c.get_my_prediction(create_address("alice"))["claimed"] is True


def test_expire_ignores_sources_even_if_they_say_finished(vm, c):
    # Deliberate design point: once truly stale, mark_expired() does NOT
    # consult BBC/ESPN at all, so it fires even if they'd show a finished
    # score. This is the intended tradeoff -- funds must never be lockable
    # forever, even by a source that resolve() can't get consensus on.
    _at(vm, KICKOFF_TS - 3600)
    _stake(vm, c, "alice", "home")
    _at(vm, KICKOFF_TS + TIMEOUT + 1)
    _mock_result(vm, winner=1)  # sources present and finished -- ignored
    vm.sender = create_address("anyone")
    c.mark_expired()
    assert c.get_match_info()["status"] == "refunding"


def test_expire_cannot_unwind_resolved(vm, c):
    # Once resolved, mark_expired is refused (status gate) -- exactly like
    # mark_postponed(), it can never unwind a settled market.
    _at(vm, KICKOFF_TS - 3600)
    _stake(vm, c, "alice", "home")
    _stake(vm, c, "bob", "away")
    _at(vm, KICKOFF_TS + 2 * 3600)
    _mock_result(vm, winner=1)
    vm.sender = create_address("cron")
    c.resolve()
    assert c.get_match_info()["status"] == "resolved"
    _at(vm, KICKOFF_TS + TIMEOUT + 1)
    vm.sender = create_address("loser")
    with vm.expect_revert("still open"):
        c.mark_expired()


def test_expire_cannot_unwind_refunding(vm, c):
    # Already refunding via a confirmed postponement -> mark_expired refuses
    # too (same status gate; it's not a second, competing refund trigger).
    _at(vm, KICKOFF_TS - 3600)
    _stake(vm, c, "alice", "home")
    _at(vm, KICKOFF_TS + GRACE + 60)
    _mock_postponed_sources(vm, "postponed")
    vm.sender = create_address("anyone")
    c.mark_postponed()
    assert c.get_match_info()["status"] == "refunding"
    _at(vm, KICKOFF_TS + TIMEOUT + 1)
    with vm.expect_revert("still open"):
        c.mark_expired()


# ---- pytest wrappers (so `pytest tests/` discovers them too) -------------

def _make_pytest(fn):
    def _wrapped():
        holder = {}
        def inner(vm, c):
            fn(vm, c)
        _run(fn.__name__, inner)
        name, ok, err = _RESULTS[-1]
        assert ok, err
    _wrapped.__name__ = fn.__name__
    return _wrapped


_ALL = [
    test_bet_before_kickoff_ok,
    test_bet_one_second_before_kickoff_ok,
    test_bet_at_exact_kickoff_reverts,
    test_bet_after_kickoff_reverts,
    test_bet_after_result_known_reverts,
    test_deadline_is_irreversible_after_resolve,
    test_resolve_and_claim_pays_winner,
    test_postpone_too_early_reverts,
    test_postpone_confirmed_opens_refunds,
    test_postpone_when_actually_finished_reverts,
    test_postpone_unknown_reverts,
    test_postpone_cannot_unwind_resolved,
    test_postpone_abandoned_after_play_opens_refunds,
    test_postpone_conflict_primary_postponed_secondary_finished_reverts,
    test_postpone_conflict_primary_finished_secondary_postponed_reverts,
    test_postpone_missing_secondary_explicit_primary_opens_refunds,
    test_postpone_missing_secondary_not_explicit_stays_open,
    test_postpone_secondary_unknown_stays_open,
    test_expire_too_early_reverts,
    test_expire_after_timeout_opens_refunds,
    test_expire_ignores_sources_even_if_they_say_finished,
    test_expire_cannot_unwind_resolved,
    test_expire_cannot_unwind_refunding,
]

# Expose pytest-visible test_* functions at module scope.
for _fn in _ALL:
    globals()["pytest_" + _fn.__name__] = _make_pytest(_fn)


if __name__ == "__main__":
    print("Running direct-mode tests for prediction_market.py\n")
    for _fn in _ALL:
        _run(_fn.__name__, _fn)
    passed = sum(1 for _, ok, _ in _RESULTS if ok)
    total = len(_RESULTS)
    print(f"\n{passed}/{total} passed")
    if passed != total:
        for name, ok, err in _RESULTS:
            if not ok:
                print(f"  FAIL {name}: {err}")
        raise SystemExit(1)
    print("ALL GREEN")
