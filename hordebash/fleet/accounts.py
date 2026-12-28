"""Account pool inventory, benching, deterministic selection, and usage sampling."""

from __future__ import annotations

import hashlib
import json
import math
import os
import shlex
import sqlite3
import subprocess
import time
from datetime import datetime, timedelta, timezone
from typing import Any, Callable

from . import availability
from .config import DEFAULT_CLIENTS, PROVIDERS, Account
from .errors import INVALID_ARGUMENT, FleetError
from .models import LaunchChoice
from .sessions import _new_id, _now, _record_event, _require_non_empty_str, _write_tx

_STRIP_ENV_KEYS = frozenset({
    "CODEX_THREAD_ID",
    "CLAUDECODE",
    "CLAUDE_CODE_SESSION_ID",
    "CLAUDE_CODE_ENTRYPOINT",
    "CLAUDE_CODE_OAUTH_TOKEN",
    "CLAUDE_CONFIG_DIR",
})

_CODEX_WINDOW_SCOPES = {
    300: "5h",
    10080: "weekly",
    1440: "daily",
    43200: "monthly",
}


def _utc_dt(value: datetime | str | None = None) -> datetime:
    if value is None:
        return datetime.now(timezone.utc)
    if isinstance(value, datetime):
        return value.astimezone(timezone.utc) if value.tzinfo else value.replace(tzinfo=timezone.utc)
    if isinstance(value, str):
        text = value.strip()
        if not text:
            raise FleetError(INVALID_ARGUMENT, "timestamp must be non-empty")
        if text.endswith("Z"):
            text = text[:-1] + "+00:00"
        try:
            parsed = datetime.fromisoformat(text)
        except ValueError as exc:
            raise FleetError(INVALID_ARGUMENT, f"invalid ISO timestamp: {value!r}") from exc
        return parsed.astimezone(timezone.utc) if parsed.tzinfo else parsed.replace(tzinfo=timezone.utc)
    raise FleetError(INVALID_ARGUMENT, f"unsupported timestamp type: {type(value).__name__}")


def _iso_utc(dt: datetime) -> str:
    return dt.astimezone(timezone.utc).isoformat()


def _home_ref_token(bench_key: str) -> str:
    return f"home-{bench_key[:16]}"


def _compute_bench_key(
    conn: sqlite3.Connection,
    *,
    provider: str,
    home: str | None,
    selector: str | None,
    assigned_by_identity: dict[tuple[str, str, str], str],
) -> tuple[str, str | None, str | None]:
    """Compute a deterministic bench_key so two refs to one login share one bench identity."""
    real_home = os.path.realpath(os.path.expanduser(home)) if home is not None else None
    identities: list[tuple[str, str, str]] = []
    if real_home is not None:
        identities.append((provider, "home", real_home))
    if selector is not None:
        identities.append((provider, "selector", selector))
    if not identities:
        raise FleetError(INVALID_ARGUMENT, "account needs a home or selector")

    for ident in identities:
        if ident in assigned_by_identity:
            return assigned_by_identity[ident], real_home, selector

    if selector is not None:
        row = conn.execute(
            "SELECT ap.bench_key FROM account_profiles ap "
            "JOIN accounts a ON a.id = ap.account_id "
            "WHERE a.provider = ? AND ap.selector_key = ? LIMIT 1",
            (provider, selector),
        ).fetchone()
        if row is not None:
            bench_key = row[0]
            for ident in identities:
                assigned_by_identity[ident] = bench_key
            return bench_key, real_home, selector

    if real_home is not None:
        row = conn.execute(
            "SELECT ap.bench_key FROM account_profiles ap "
            "JOIN accounts a ON a.id = ap.account_id "
            "WHERE a.provider = ? AND ap.home_path IS NOT NULL",
            (provider,),
        ).fetchall()
        # Fallback scan by realpath in case an existing row stored a symlink path.
        for (existing_bk,) in row:
            candidate = _hash_identity(provider, "home", real_home)
            if existing_bk == candidate:
                for ident in identities:
                    assigned_by_identity[ident] = existing_bk
                return existing_bk, real_home, selector

    kind, value = identities[0][1], identities[0][2]
    bench_key = _hash_identity(provider, kind, value)
    for ident in identities:
        assigned_by_identity[ident] = bench_key
    return bench_key, real_home, selector


def _hash_identity(provider: str, kind: str, value: str) -> str:
    raw = f"{provider}\0{kind}\0{value}"
    return hashlib.sha256(raw.encode("utf-8")).hexdigest()


def _validate_settings_account(item: Any) -> tuple[str, str, str, str | None, str | None, int, tuple[str, ...]]:
    ref = _require_non_empty_str(getattr(item, "ref", None), "account.ref")
    alias = _require_non_empty_str(getattr(item, "alias", None), "account.alias")
    provider = _require_non_empty_str(getattr(item, "provider", None), "account.provider")
    if provider not in PROVIDERS:
        raise FleetError(INVALID_ARGUMENT, f"unknown provider: {provider!r}")
    home = getattr(item, "home", None)
    if home is not None:
        home = os.path.expanduser(_require_non_empty_str(home, "account.home"))
    selector = getattr(item, "selector", None)
    if selector is not None:
        selector = _require_non_empty_str(selector, "account.selector")
    if home is None and selector is None:
        raise FleetError(INVALID_ARGUMENT, f"account {ref!r} needs a home or selector")
    order = getattr(item, "order", 0)
    if type(order) is not int:
        raise FleetError(INVALID_ARGUMENT, f"account {ref!r} order must be an integer")
    raw_models = getattr(item, "models", ())
    if not isinstance(raw_models, (tuple, list)):
        raise FleetError(INVALID_ARGUMENT, f"account {ref!r} models must be a sequence")
    models = tuple(_require_non_empty_str(m, "account.models[]") for m in raw_models)
    return ref, alias, provider, home, selector, order, models


def sync_inventory(
    conn: sqlite3.Connection,
    settings: Any,
    now: datetime | str | None = None,
) -> dict[str, Any]:
    """Upsert configured accounts, assign shared bench_key per real login, and deactivate removed ones."""
    now_iso = _iso_utc(_utc_dt(now))
    raw_accounts = getattr(settings, "accounts", ())
    if not isinstance(raw_accounts, (tuple, list)):
        raise FleetError(INVALID_ARGUMENT, "settings.accounts must be a sequence")

    validated = [_validate_settings_account(item) for item in raw_accounts]
    seen_refs: set[str] = set()
    for ref, *_ in validated:
        if ref in seen_refs:
            raise FleetError(INVALID_ARGUMENT, f"duplicate account ref in settings: {ref!r}")
        seen_refs.add(ref)

    with _write_tx(conn):
        existing_rows = conn.execute(
            "SELECT a.id, a.account_ref, a.alias, a.provider, a.home_ref, a.selector, "
            "a.sort_order, a.eligible_models_json, a.revision, "
            "ap.bench_key, ap.home_path, ap.is_active, ap.revision "
            "FROM accounts a "
            "LEFT JOIN account_profiles ap ON ap.account_id = a.id"
        ).fetchall()

        by_ref: dict[str, tuple[Any, ...]] = {row[1]: row for row in existing_rows}
        by_alias: dict[str, str] = {row[2]: row[1] for row in existing_rows}

        # Clear colliding aliases before upserting so alias swaps or reassignments never hit UNIQUE errors.
        incoming_aliases = {alias: ref for ref, alias, *_ in validated}
        for alias, target_ref in incoming_aliases.items():
            owner_ref = by_alias.get(alias)
            if owner_ref is not None and owner_ref != target_ref:
                owner_id = by_ref[owner_ref][0]
                temp_alias = f"__retired_{owner_id}"
                conn.execute(
                    "UPDATE accounts SET alias = ?, updated_at = ?, revision = revision + 1 WHERE id = ?",
                    (temp_alias, now_iso, owner_id),
                )

        assigned_by_identity: dict[tuple[str, str, str], str] = {}
        synced: list[dict[str, Any]] = []

        for ref, alias, provider, home, selector, order, models in validated:
            bench_key, _real_home, selector_key = _compute_bench_key(
                conn,
                provider=provider,
                home=home,
                selector=selector,
                assigned_by_identity=assigned_by_identity,
            )
            # Never store a filesystem path in accounts (which snapshot reads).
            home_ref = _home_ref_token(bench_key) if home is not None else None
            models_json = json.dumps(list(models), separators=(",", ":"))

            existing = by_ref.get(ref)
            if existing is None:
                account_id = _new_id()
                conn.execute(
                    "INSERT INTO accounts(id, provider, account_ref, alias, home_ref, selector, "
                    "sort_order, eligible_models_json, signin_health, created_at, updated_at, revision) "
                    "VALUES (?, ?, ?, ?, ?, ?, ?, ?, 'unknown', ?, ?, 1)",
                    (account_id, provider, ref, alias, home_ref, selector, order, models_json, now_iso, now_iso),
                )
                conn.execute(
                    "INSERT INTO account_profiles(account_id, bench_key, home_path, selector_key, "
                    "is_active, created_at, updated_at, revision) VALUES (?, ?, ?, ?, 1, ?, ?, 1)",
                    (account_id, bench_key, home, selector_key, now_iso, now_iso),
                )
            else:
                account_id = existing[0]
                conn.execute(
                    "UPDATE accounts SET provider = ?, alias = ?, home_ref = ?, selector = ?, "
                    "sort_order = ?, eligible_models_json = ?, updated_at = ?, revision = revision + 1 "
                    "WHERE id = ?",
                    (provider, alias, home_ref, selector, order, models_json, now_iso, account_id),
                )
                if existing[9] is None:
                    conn.execute(
                        "INSERT INTO account_profiles(account_id, bench_key, home_path, selector_key, "
                        "is_active, created_at, updated_at, revision) VALUES (?, ?, ?, ?, 1, ?, ?, 1)",
                        (account_id, bench_key, home, selector_key, now_iso, now_iso),
                    )
                else:
                    conn.execute(
                        "UPDATE account_profiles SET bench_key = ?, home_path = ?, selector_key = ?, "
                        "is_active = 1, updated_at = ?, revision = revision + 1 WHERE account_id = ?",
                        (bench_key, home, selector_key, now_iso, account_id),
                    )

            synced.append({
                "id": account_id,
                "ref": ref,
                "alias": alias,
                "provider": provider,
                "bench_key": bench_key,
                "order": order,
                "active": True,
            })

        deactivated: list[str] = []
        for ref, row in by_ref.items():
            if ref in seen_refs:
                continue
            account_id = row[0]
            was_active = row[11]
            if was_active is None:
                fallback_bk = _hash_identity(row[3], "ref", ref)
                conn.execute(
                    "INSERT INTO account_profiles(account_id, bench_key, home_path, selector_key, "
                    "is_active, created_at, updated_at, revision) VALUES (?, ?, NULL, ?, 0, ?, ?, 1)",
                    (account_id, fallback_bk, row[5], now_iso, now_iso),
                )
                deactivated.append(ref)
            elif was_active == 1:
                conn.execute(
                    "UPDATE account_profiles SET is_active = 0, updated_at = ?, revision = revision + 1 "
                    "WHERE account_id = ?",
                    (now_iso, account_id),
                )
                conn.execute(
                    "UPDATE accounts SET updated_at = ?, revision = revision + 1 WHERE id = ?",
                    (now_iso, account_id),
                )
                deactivated.append(ref)

    return {"accounts": synced, "deactivated": deactivated}


def _load_active_accounts(
    conn: sqlite3.Connection,
    provider: str,
) -> list[tuple[Account, str]]:
    rows = conn.execute(
        "SELECT a.account_ref, a.alias, a.provider, ap.home_path, a.selector, "
        "a.sort_order, a.eligible_models_json, ap.bench_key "
        "FROM accounts a "
        "JOIN account_profiles ap ON ap.account_id = a.id "
        "WHERE ap.is_active = 1 AND a.provider = ? "
        "ORDER BY a.sort_order ASC, a.account_ref ASC",
        (provider,),
    ).fetchall()
    result: list[tuple[Account, str]] = []
    for ref, alias, prov, home_path, selector, sort_order, models_json, bench_key in rows:
        models_tuple = tuple(json.loads(models_json)) if models_json else ()
        acct = Account(
            ref=ref,
            alias=alias,
            provider=prov,
            home=home_path,
            selector=selector,
            order=sort_order,
            models=models_tuple,
        )
        result.append((acct, bench_key))
    return result


def _active_deadlines_by_bench_key(
    conn: sqlite3.Connection,
    *,
    model: str | None,
    now_dt: datetime,
) -> dict[str, datetime]:
    rows = conn.execute(
        "SELECT COALESCE(bk.bench_key, ap.bench_key, a.id), b.deadline_at, b.model "
        "FROM benches b "
        "JOIN accounts a ON a.id = b.account_id "
        "LEFT JOIN bench_keys bk ON bk.bench_id = b.id "
        "LEFT JOIN account_profiles ap ON ap.account_id = b.account_id "
        "WHERE b.cleared_at IS NULL"
    ).fetchall()
    deadlines: dict[str, datetime] = {}
    for bench_key, deadline_at, bench_model in rows:
        if bench_model is not None and model is not None and bench_model != model:
            continue
        deadline_dt = _utc_dt(deadline_at)
        if deadline_dt <= now_dt:
            continue
        prev = deadlines.get(bench_key)
        if prev is None or deadline_dt > prev:
            deadlines[bench_key] = deadline_dt
    return deadlines


def select_account(
    conn: sqlite3.Connection,
    choice: LaunchChoice,
    *,
    current_ref: str | None = None,
    now: datetime | str | None = None,
    probe_fn: Callable[[Account, LaunchChoice], availability.Availability] = availability.probe,
    run_id: str | None = None,
) -> dict[str, Any]:
    """Select an eligible subscription for choice, preferring current_ref if still eligible.

    A run opened with a list of accounts only ever uses those accounts.
    """
    if not isinstance(choice, LaunchChoice):
        raise FleetError(INVALID_ARGUMENT, "choice must be a LaunchChoice")
    now_dt = _utc_dt(now)

    active_entries = _load_active_accounts(conn, choice.backend)
    if run_id is not None:
        try:
            allowed = {r[0] for r in conn.execute("SELECT account_ref FROM run_accounts WHERE run_id = ?", (run_id,))}
        except sqlite3.OperationalError:
            allowed = set()
        if allowed:
            active_entries = [(acct, bk) for acct, bk in active_entries if acct.ref in allowed]
    accounts = [acct for acct, _bk in active_entries]
    deadlines_by_bk = _active_deadlines_by_bench_key(conn, model=choice.model, now_dt=now_dt)
    benches_by_ref: dict[str, datetime] = {
        acct.ref: deadlines_by_bk[bk]
        for acct, bk in active_entries
        if bk in deadlines_by_bk
    }

    probe_cache: dict[str, availability.Availability] = {}

    def cached_probe(account: Account, launch_choice: LaunchChoice) -> availability.Availability:
        if account.ref not in probe_cache:
            probe_cache[account.ref] = probe_fn(account, launch_choice)
        return probe_cache[account.ref]

    if current_ref is not None:
        current_account = next((acct for acct in accounts if acct.ref == current_ref), None)
        if current_account is not None and current_account.ref not in benches_by_ref:
            sticky = availability.choose_account(
                choice,
                [current_account],
                probe_fn=cached_probe,
                benches=benches_by_ref,
                now=now_dt,
            )
            if sticky["result"] == "selected":
                return {"account": current_account.ref}

    chosen = availability.choose_account(
        choice,
        accounts,
        probe_fn=cached_probe,
        benches=benches_by_ref,
        now=now_dt,
    )
    if chosen["result"] == "selected":
        return {"account": chosen["account"].ref}
    if chosen["result"] == "waiting_for_usage":
        return {"result": "waiting_for_usage", "next_reset": chosen["next_reset"]}
    if chosen["result"] == "model_unavailable":
        return {"result": "model_unavailable", "evidence": chosen["evidence"]}
    return chosen


def _bench_dict(
    row: tuple[Any, ...],
    *,
    account_ref: str,
    alias: str,
    bench_key: str,
) -> dict[str, Any]:
    (
        bench_id,
        account_id,
        limit_event_id,
        scope,
        model,
        reason_code,
        source,
        deadline_at,
        is_estimate,
        cleared_at,
        revision,
    ) = row
    return {
        "id": bench_id,
        "account_id": account_id,
        "account_ref": account_ref,
        "alias": alias,
        "bench_key": bench_key,
        "limit_event_id": limit_event_id,
        "scope": scope,
        "model": model,
        "reason_code": reason_code,
        "source": source,
        "deadline_at": deadline_at,
        "is_estimate": bool(is_estimate),
        "cleared_at": cleared_at,
        "revision": revision,
    }


def _resolve_event_run_id(
    conn: sqlite3.Connection,
    account_id: str,
    run_id: str | None,
) -> str | None:
    if run_id is not None:
        return run_id
    attempt_row = conn.execute(
        "SELECT run_id FROM attempts WHERE account_id = ? AND is_current = 1 "
        "ORDER BY updated_at DESC LIMIT 1",
        (account_id,),
    ).fetchone()
    if attempt_row is not None:
        return attempt_row[0]
    open_runs = conn.execute(
        "SELECT id FROM runs WHERE phase = 'open' ORDER BY rowid DESC LIMIT 2"
    ).fetchall()
    if len(open_runs) == 1:
        return open_runs[0][0]
    return None


def record_limit(
    conn: sqlite3.Connection,
    *,
    account_ref: str,
    event_id: str,
    payload: dict[str, Any] | str,
    backend: str,
    now: datetime | str | None = None,
    scope: str = "account",
    model: str | None = None,
    source: str = "client_event",
    run_id: str | None = None,
) -> dict[str, Any] | None:
    """Classify a limit payload; bench only 'usage_limit', dedupe by event_id, and emit account_benched."""
    _require_non_empty_str(account_ref, "account_ref")
    _require_non_empty_str(event_id, "event_id")
    _require_non_empty_str(backend, "backend")
    _require_non_empty_str(scope, "scope")
    _require_non_empty_str(source, "source")
    if model is not None:
        _require_non_empty_str(model, "model")

    now_dt = _utc_dt(now)
    now_iso = _iso_utc(now_dt)

    kind = availability.classify_error(backend, payload)
    if kind != "usage_limit":
        return None

    deadline_dt, is_estimate = availability.reset_from(backend, payload, now_dt)
    if deadline_dt is None:
        deadline_dt = now_dt + timedelta(hours=1)
        is_estimate = True
    deadline_iso = _iso_utc(deadline_dt)

    with _write_tx(conn):
        acct_row = conn.execute(
            "SELECT a.id, a.alias, COALESCE(ap.bench_key, '') "
            "FROM accounts a "
            "LEFT JOIN account_profiles ap ON ap.account_id = a.id "
            "WHERE a.account_ref = ?",
            (account_ref,),
        ).fetchone()
        if acct_row is None:
            raise FleetError(INVALID_ARGUMENT, f"unknown account_ref: {account_ref!r}")
        account_id, alias, bench_key = acct_row
        if not bench_key:
            bench_key = _hash_identity(backend, "ref", account_ref)

        # Dedupe by event_id (both direct benches and benches superseded/covered by a longer confirmed one).
        existing_le = conn.execute(
            "SELECT b.id, b.account_id, b.limit_event_id, b.scope, b.model, b.reason_code, "
            "b.source, b.deadline_at, b.is_estimate, b.cleared_at, b.revision, "
            "a.account_ref, a.alias, COALESCE(bk.bench_key, ap.bench_key, '') "
            "FROM limit_events le "
            "JOIN benches b ON b.id = le.bench_id "
            "JOIN accounts a ON a.id = b.account_id "
            "LEFT JOIN bench_keys bk ON bk.bench_id = b.id "
            "LEFT JOIN account_profiles ap ON ap.account_id = b.account_id "
            "WHERE le.event_id = ?",
            (event_id,),
        ).fetchone()
        if existing_le is not None:
            return _bench_dict(
                existing_le[:11],
                account_ref=existing_le[11],
                alias=existing_le[12],
                bench_key=existing_le[13],
            )

        existing_bench = conn.execute(
            "SELECT b.id, b.account_id, b.limit_event_id, b.scope, b.model, b.reason_code, "
            "b.source, b.deadline_at, b.is_estimate, b.cleared_at, b.revision, "
            "a.account_ref, a.alias, COALESCE(bk.bench_key, ap.bench_key, '') "
            "FROM benches b "
            "JOIN accounts a ON a.id = b.account_id "
            "LEFT JOIN bench_keys bk ON bk.bench_id = b.id "
            "LEFT JOIN account_profiles ap ON ap.account_id = b.account_id "
            "WHERE b.limit_event_id = ?",
            (event_id,),
        ).fetchone()
        if existing_bench is not None:
            return _bench_dict(
                existing_bench[:11],
                account_ref=existing_bench[11],
                alias=existing_bench[12],
                bench_key=existing_bench[13],
            )

        active_rows = conn.execute(
            "SELECT b.id, b.account_id, b.limit_event_id, b.scope, b.model, b.reason_code, "
            "b.source, b.deadline_at, b.is_estimate, b.cleared_at, b.revision, "
            "a.account_ref, a.alias "
            "FROM benches b "
            "JOIN accounts a ON a.id = b.account_id "
            "LEFT JOIN bench_keys bk ON bk.bench_id = b.id "
            "LEFT JOIN account_profiles ap ON ap.account_id = b.account_id "
            "WHERE b.cleared_at IS NULL AND COALESCE(bk.bench_key, ap.bench_key) = ?",
            (bench_key,),
        ).fetchall()

        matching_confirmed: list[tuple[datetime, tuple[Any, ...]]] = []
        matching_estimated_ids: list[str] = []
        for row in active_rows:
            row_model = row[4]
            # An account-wide bench covers any model; a model-specific bench covers only that model.
            if model is not None and row_model is not None and row_model != model:
                continue
            if model is None and row_model is not None:
                continue
            row_deadline = _utc_dt(row[7])
            if row_deadline <= now_dt:
                continue
            if row[8] == 0:
                matching_confirmed.append((row_deadline, row))
            else:
                matching_estimated_ids.append(row[0])

        # Never shorten an existing confirmed deadline with an older or estimated one.
        if matching_confirmed:
            best_dt, best_row = max(matching_confirmed, key=lambda item: item[0])
            if is_estimate or deadline_dt <= best_dt:
                conn.execute(
                    "INSERT INTO limit_events(event_id, bench_id, created_at) VALUES (?, ?, ?)",
                    (event_id, best_row[0], now_iso),
                )
                return _bench_dict(
                    best_row[:11],
                    account_ref=best_row[11],
                    alias=best_row[12],
                    bench_key=bench_key,
                )

        # Confirmed evidence replaces earlier estimated benches for the same scope.
        if not is_estimate and matching_estimated_ids:
            for est_id in matching_estimated_ids:
                conn.execute(
                    "UPDATE benches SET cleared_at = ?, updated_at = ?, revision = revision + 1 "
                    "WHERE id = ?",
                    (now_iso, now_iso, est_id),
                )

        bench_id = _new_id()
        est_int = 1 if is_estimate else 0
        conn.execute(
            "INSERT INTO benches(id, account_id, limit_event_id, scope, model, reason_code, "
            "source, deadline_at, is_estimate, cleared_at, created_at, updated_at, revision) "
            "VALUES (?, ?, ?, ?, ?, 'usage_limit', ?, ?, ?, NULL, ?, ?, 1)",
            (bench_id, account_id, event_id, scope, model, source, deadline_iso, est_int, now_iso, now_iso),
        )
        conn.execute(
            "INSERT INTO bench_keys(bench_id, bench_key) VALUES (?, ?)",
            (bench_id, bench_key),
        )
        conn.execute(
            "INSERT INTO limit_events(event_id, bench_id, created_at) VALUES (?, ?, ?)",
            (event_id, bench_id, now_iso),
        )

        resolved_run_id = _resolve_event_run_id(conn, account_id, run_id)
        if resolved_run_id is not None:
            event_data: dict[str, Any] = {
                "from_account": account_id,
                "bench_id": bench_id,
                "reason_code": "usage_limit",
                "scope": scope,
                "deadline_at": deadline_iso,
                "is_estimate": bool(is_estimate),
                "limit_event_id": event_id,
            }
            if model is not None:
                event_data["model"] = model
            _record_event(
                conn,
                at=now_iso,
                run_id=resolved_run_id,
                action="account_benched",
                subjects=[alias],
                data=event_data,
            )

        return {
            "id": bench_id,
            "account_id": account_id,
            "account_ref": account_ref,
            "alias": alias,
            "bench_key": bench_key,
            "limit_event_id": event_id,
            "scope": scope,
            "model": model,
            "reason_code": "usage_limit",
            "source": source,
            "deadline_at": deadline_iso,
            "is_estimate": bool(is_estimate),
            "cleared_at": None,
            "revision": 1,
        }


def record_sample(
    conn: sqlite3.Connection,
    *,
    account_ref: str,
    scope: str,
    used_fraction: float | int | None,
    reset_at: datetime | str | None,
    source: str,
    observed_at: datetime | str,
) -> dict[str, Any]:
    """Persist one non-spending usage window sample for an account."""
    _require_non_empty_str(account_ref, "account_ref")
    _require_non_empty_str(scope, "scope")
    _require_non_empty_str(source, "source")

    if used_fraction is not None:
        if isinstance(used_fraction, bool) or not isinstance(used_fraction, (int, float)):
            raise FleetError(INVALID_ARGUMENT, "used_fraction must be a number or None")
        frac = float(used_fraction)
        if not math.isfinite(frac) or frac < 0.0 or frac > 1.0:
            raise FleetError(INVALID_ARGUMENT, "used_fraction must be within [0.0, 1.0]")
    else:
        frac = None

    obs_iso = _iso_utc(_utc_dt(observed_at))
    reset_iso = _iso_utc(_utc_dt(reset_at)) if reset_at is not None else None
    now_iso = _now()

    with _write_tx(conn):
        acct = conn.execute(
            "SELECT id, alias, provider FROM accounts WHERE account_ref = ?",
            (account_ref,),
        ).fetchone()
        if acct is None:
            raise FleetError(INVALID_ARGUMENT, f"unknown account_ref: {account_ref!r}")
        account_id, alias, provider = acct
        sample_id = _new_id()
        conn.execute(
            "INSERT INTO samples(id, account_id, window_name, used_fraction, observed_at, "
            "reset_at, source, created_at, updated_at, revision) "
            "VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, 1)",
            (sample_id, account_id, scope, frac, obs_iso, reset_iso, source, now_iso, now_iso),
        )

    return {
        "id": sample_id,
        "account_id": account_id,
        "account_ref": account_ref,
        "alias": alias,
        "provider": provider,
        "scope": scope,
        "used_fraction": frac,
        "reset_at": reset_iso,
        "source": source,
        "observed_at": obs_iso,
        "revision": 1,
    }


def latest_samples(conn: sqlite3.Connection) -> list[dict[str, Any]]:
    """Return the most recent usage sample per (account, scope)."""
    rows = conn.execute(
        "SELECT s.id, s.account_id, a.account_ref, a.alias, a.provider, "
        "COALESCE(ap.is_active, 1), s.window_name, s.used_fraction, s.observed_at, "
        "s.reset_at, s.source, s.rowid "
        "FROM samples s "
        "JOIN accounts a ON a.id = s.account_id "
        "LEFT JOIN account_profiles ap ON ap.account_id = a.id "
        "ORDER BY s.rowid ASC"
    ).fetchall()

    latest: dict[tuple[str, str], tuple[datetime, int, dict[str, Any]]] = {}
    for (
        sample_id,
        account_id,
        account_ref,
        alias,
        provider,
        is_active,
        window_name,
        used_fraction,
        observed_at,
        reset_at,
        source,
        rowid,
    ) in rows:
        obs_dt = _utc_dt(observed_at)
        key = (account_id, window_name)
        item = {
            "id": sample_id,
            "account_id": account_id,
            "account_ref": account_ref,
            "alias": alias,
            "provider": provider,
            "active": bool(is_active),
            "scope": window_name,
            "used_fraction": used_fraction,
            "reset_at": reset_at,
            "source": source,
            "observed_at": observed_at,
        }
        prev = latest.get(key)
        if prev is None or (obs_dt, rowid) > (prev[0], prev[1]):
            latest[key] = (obs_dt, rowid, item)

    ordered = [entry[2] for entry in latest.values()]
    ordered.sort(key=lambda item: (item["account_ref"], item["scope"]))
    return ordered


def _clean_env(extra: dict[str, str] | None = None) -> dict[str, str]:
    env = {
        key: value
        for key, value in os.environ.items()
        if not key.startswith("HORDEBASH_")
        and not key.startswith("ANTHROPIC_")
        and key not in _STRIP_ENV_KEYS
    }
    if extra:
        env.update(extra)
    return env


def _epoch_to_iso(value: Any) -> str | None:
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        return None
    seconds = float(value)
    if not math.isfinite(seconds) or seconds <= 0:
        return None
    if seconds > 1e12:
        seconds /= 1000.0
    try:
        return datetime.fromtimestamp(seconds, tz=timezone.utc).isoformat()
    except (ValueError, OverflowError, OSError):
        return None


def ask_codex(
    home: str | os.PathLike[str] | None,
    method: str,
    params: dict[str, Any] | None = None,
    runner: Callable[..., Any] = subprocess.run,
    *,
    command: str | None = None,
) -> str:
    """What `codex app-server` writes until it has answered one request that spends nothing; empty if it cannot."""
    cmd_parts = shlex.split(command or DEFAULT_CLIENTS["codex"])
    extra = {"CODEX_HOME": os.path.expanduser(os.fspath(home))} if home is not None else {}
    env = _clean_env(extra)

    init_req = json.dumps({
        "jsonrpc": "2.0",
        "id": 1,
        "method": "initialize",
        "params": {"clientInfo": {"name": "rl", "version": "0"}},
    })
    initialized = json.dumps({"jsonrpc": "2.0", "method": "initialized"})
    read_req = json.dumps({"jsonrpc": "2.0", "id": 2, "method": method, **({"params": params} if params is not None else {})})

    stdout = ""
    try:
        if runner is not subprocess.run:
            proc = runner(
                [*cmd_parts, "app-server"],
                input=f"{init_req}\n{initialized}\n{read_req}\n",
                env=env,
                capture_output=True,
                text=True,
                timeout=20,
            )
            stdout = getattr(proc, "stdout", "") or ""
        else:
            child = subprocess.Popen(
                [*cmd_parts, "app-server"],
                stdin=subprocess.PIPE,
                stdout=subprocess.PIPE,
                stderr=subprocess.DEVNULL,
                env=env,
                text=True,
            )
            lines: list[str] = []
            try:
                assert child.stdin is not None and child.stdout is not None
                child.stdin.write(f"{init_req}\n{initialized}\n{read_req}\n")
                child.stdin.flush()
                deadline = time.monotonic() + 20.0
                while time.monotonic() < deadline:
                    line = child.stdout.readline()
                    if not line:
                        break
                    lines.append(line)
                    try:
                        msg = json.loads(line)
                    except ValueError:
                        continue
                    if isinstance(msg, dict) and msg.get("id") == 2:
                        break
                stdout = "".join(lines)
            finally:
                child.kill()
                try:
                    child.wait(timeout=5)
                except subprocess.TimeoutExpired:
                    pass
    except (subprocess.TimeoutExpired, OSError):
        return ""
    return stdout


def sample_codex(
    home: str | os.PathLike[str] | None,
    runner: Callable[..., Any] = subprocess.run,
    *,
    command: str | None = None,
) -> list[dict[str, Any]]:
    """Read non-spending Codex rate-limit windows via `codex app-server` `account/rateLimits/read`."""
    stdout = ask_codex(home, "account/rateLimits/read", runner=runner, command=command)

    limits: dict[str, Any] | None = None
    for line in stdout.splitlines():
        text = line.strip()
        if not text:
            continue
        try:
            msg = json.loads(text)
        except ValueError:
            continue
        if not isinstance(msg, dict) or msg.get("id") != 2 or "error" in msg:
            continue
        result = msg.get("result")
        if isinstance(result, dict):
            candidate = result.get("rateLimits") or result.get("rate_limits")
            if isinstance(candidate, dict):
                limits = candidate
                break

    if not isinstance(limits, dict):
        return []

    windows: list[dict[str, Any]] = []
    for key in ("primary", "secondary"):
        win = limits.get(key)
        if not isinstance(win, dict):
            continue
        used_pct = win.get("usedPercent", win.get("used_percent"))
        if isinstance(used_pct, bool) or not isinstance(used_pct, (int, float)) or not math.isfinite(used_pct):
            continue
        used_fraction = max(0.0, min(1.0, round(float(used_pct) / 100.0, 6)))
        mins = win.get("windowDurationMins", win.get("window_duration_mins"))
        if isinstance(mins, int) and mins in _CODEX_WINDOW_SCOPES:
            scope = _CODEX_WINDOW_SCOPES[mins]
        elif isinstance(mins, int) and mins > 0:
            scope = f"{mins}m"
        else:
            scope = "5h" if key == "primary" else "weekly"
        reset_at = _epoch_to_iso(win.get("resetsAt", win.get("resets_at")))
        windows.append({
            "scope": scope,
            "used_fraction": used_fraction,
            "reset_at": reset_at,
        })
    return windows


def sample_gemini(
    home: str | os.PathLike[str] | None,
    runner: Callable[..., Any] = subprocess.run,
    *,
    command: str | None = None,
) -> list[dict[str, Any]]:
    """Read non-spending Gemini quota windows via `agy usage --json` (window fields only)."""
    base_cmd = shlex.split(command or DEFAULT_CLIENTS["gemini"])
    agy_exe = base_cmd[0]
    extra: dict[str, str] = {"AGY_CLI_DISABLE_AUTO_UPDATE": "true"}
    if home is not None:
        extra["HOME"] = os.path.expanduser(os.fspath(home))
    env = _clean_env(extra)

    try:
        proc = runner(
            [agy_exe, "usage", "--json"],
            env=env,
            stdin=subprocess.DEVNULL,
            capture_output=True,
            text=True,
            timeout=60,
        )
    except (subprocess.TimeoutExpired, OSError):
        return []

    if getattr(proc, "returncode", 1) != 0:
        return []
    stdout = getattr(proc, "stdout", "") or ""
    try:
        payload = json.loads(stdout)
    except ValueError:
        return []
    if not isinstance(payload, dict):
        return []

    command_obj = payload.get("command")
    data_obj = command_obj.get("data") if isinstance(command_obj, dict) else payload.get("data")
    groups = data_obj.get("groups") if isinstance(data_obj, dict) else payload.get("groups")
    if not isinstance(groups, list):
        return []

    windows: list[dict[str, Any]] = []
    for group in groups:
        if not isinstance(group, dict):
            continue
        buckets = group.get("buckets")
        if not isinstance(buckets, list):
            continue
        for bucket in buckets:
            if not isinstance(bucket, dict):
                continue
            raw_reset = bucket.get("reset_time")
            reset_str = str(raw_reset).strip() if raw_reset is not None else ""
            if not reset_str or reset_str.startswith("1970"):
                continue
            try:
                reset_at = _iso_utc(_utc_dt(reset_str))
            except FleetError:
                continue

            rem = bucket.get("remaining_fraction")
            used_raw = bucket.get("used_fraction")
            if not isinstance(rem, bool) and isinstance(rem, (int, float)) and math.isfinite(rem):
                used_fraction = max(0.0, min(1.0, round(1.0 - float(rem), 6)))
            elif not isinstance(used_raw, bool) and isinstance(used_raw, (int, float)) and math.isfinite(used_raw):
                used_fraction = max(0.0, min(1.0, round(float(used_raw), 6)))
            else:
                continue

            raw_window = bucket.get("window")
            scope = str(raw_window).strip() if isinstance(raw_window, str) and raw_window.strip() else "unknown"
            windows.append({
                "scope": scope,
                "used_fraction": used_fraction,
                "reset_at": reset_at,
            })
    return windows


def sample_usage(
    provider: str,
    home: str | os.PathLike[str] | None = None,
    runner: Callable[..., Any] = subprocess.run,
    *,
    command: str | None = None,
) -> list[dict[str, Any]]:
    """Return non-spending usage windows for providers that expose them; [] for others."""
    if provider == "codex":
        return sample_codex(home, runner=runner, command=command)
    if provider == "gemini":
        return sample_gemini(home, runner=runner, command=command)
    return []


def next_reset(
    conn: sqlite3.Connection,
    choice: LaunchChoice,
    now: datetime | str | None = None,
) -> datetime | None:
    """Return the earliest effective reset deadline among compatible active benched accounts."""
    if not isinstance(choice, LaunchChoice):
        raise FleetError(INVALID_ARGUMENT, "choice must be a LaunchChoice")
    now_dt = _utc_dt(now)

    active_entries = _load_active_accounts(conn, choice.backend)
    deadlines_by_bk = _active_deadlines_by_bench_key(conn, model=choice.model, now_dt=now_dt)

    compatible_resets: list[datetime] = []
    for acct, bk in active_entries:
        if acct.models and choice.model not in acct.models:
            continue
        if bk in deadlines_by_bk:
            compatible_resets.append(deadlines_by_bk[bk])

    return min(compatible_resets) if compatible_resets else None


def release_expired(
    conn: sqlite3.Connection,
    now: datetime | str | None = None,
) -> int:
    """Mark benches past their deadline as cleared without moving running sessions."""
    now_dt = _utc_dt(now)
    now_iso = _iso_utc(now_dt)

    with _write_tx(conn):
        rows = conn.execute(
            "SELECT id, deadline_at FROM benches WHERE cleared_at IS NULL"
        ).fetchall()
        expired_ids = [
            bench_id
            for bench_id, deadline_at in rows
            if _utc_dt(deadline_at) <= now_dt
        ]
        for bench_id in expired_ids:
            conn.execute(
                "UPDATE benches SET cleared_at = ?, updated_at = ?, revision = revision + 1 "
                "WHERE id = ?",
                (now_iso, now_iso, bench_id),
            )
    return len(expired_ids)
