"""
plaid_sync.py  —  the weekly job (runs on GitHub Actions).

Pulls new transactions from each connected card via /transactions/sync, upserts them into
Supabase — the durable transaction store (see backfill_supabase.py for the one-time full
history pull) — runs the benefits engine against everything Supabase has for each card,
and writes:
  - benefits_usage.json  (structured, for the Google Sheet updater)
  - summary.md           (human-readable weekly summary)
  - sync_status.json     (per-source result, for the Sheet's sync status cell and the job summary)

Env (from GitHub Secrets):
  PLAID_CLIENT_ID, PLAID_SECRET, PLAID_ENV (default production),
  PLAID_ACCESS_TOKENS = '{"Amex Gold":"access-...","Chase CSR":"access-..."}'
  (dict keys are just internal labels for the tokens; CARD_DISPLAY below maps
  them to the card names used in the Sheet/benefits_engine RULES.)
  PLAID_WELLS_FARGO_ACCESS_TOKEN, PLAID_VENMO_ACCESS_TOKEN (optional fallbacks)
  Wells Fargo and Venmo are read from PLAID_ACCESS_TOKENS under the keys "Wells Fargo" and
  "Venmo" when present, otherwise from the separate secrets above. All four sources are
  expected: a source with no token from either place is reported as a failure instead of
  being silently skipped.
  SUPABASE_URL, SUPABASE_SECRET_KEY
"""
import os, json, sys
from datetime import date, datetime, timezone
import requests
from benefits_engine import apply_transactions, to_rows

CLIENT_ID  = os.environ["PLAID_CLIENT_ID"]
SECRET     = os.environ["PLAID_SECRET"]
ENV        = os.environ.get("PLAID_ENV", "production")
PLAID_BASE = f"https://{ENV}.plaid.com"
CARD_DISPLAY = {"Amex Gold": "Amex Gold", "Chase CSR": "Chase Sapphire Reserve"}
REQUIRED_CARDS = ["Amex Gold", "Chase CSR"]
OPTIONAL_SOURCES = [("Wells Fargo", "PLAID_WELLS_FARGO_ACCESS_TOKEN"),
                    ("Venmo", "PLAID_VENMO_ACCESS_TOKEN")]
STATUS_FILE = "sync_status.json"

SUPABASE_URL = os.environ["SUPABASE_URL"].rstrip("/")
SUPABASE_KEY = os.environ["SUPABASE_SECRET_KEY"]
SB_HEADERS = {
    "apikey": SUPABASE_KEY,
    "Authorization": f"Bearer {SUPABASE_KEY}",
    "Content-Type": "application/json",
}
BATCH_SIZE = 500
PAGE_SIZE = 1000


class SourceError(Exception):
    """A failure syncing one source. Other sources still run; the job fails at the end."""


def _plaid_error_detail(r):
    try:
        body = r.json()
        detail = f"{body.get('error_code') or ''}: {body.get('error_message') or ''}".strip(": ")
    except ValueError:
        detail = r.text[:300]
    return f"HTTP {r.status_code} {detail}".strip()


def plaid_call(path, payload):
    try:
        r = requests.post(PLAID_BASE + path, json={"client_id": CLIENT_ID, "secret": SECRET, **payload}, timeout=45)
    except requests.RequestException as e:
        raise SourceError(f"Plaid request failed: {type(e).__name__}") from e
    if r.status_code >= 300:
        raise SourceError("Plaid error: " + _plaid_error_detail(r))
    return r.json()


def _check_supabase(r):
    if r.status_code >= 300:
        raise SourceError(f"Supabase error: HTTP {r.status_code} {r.text[:300]}")


def supabase_get_all(table, params):
    rows, offset = [], 0
    while True:
        headers = {**SB_HEADERS, "Range": f"{offset}-{offset + PAGE_SIZE - 1}"}
        r = requests.get(f"{SUPABASE_URL}/rest/v1/{table}", headers=headers, params=params, timeout=30)
        _check_supabase(r)
        batch = r.json()
        rows.extend(batch)
        if len(batch) < PAGE_SIZE:
            break
        offset += PAGE_SIZE
    return rows


def supabase_upsert(table, rows, conflict_col):
    if not rows:
        return
    headers = {**SB_HEADERS, "Prefer": "resolution=merge-duplicates"}
    for i in range(0, len(rows), BATCH_SIZE):
        chunk = rows[i:i + BATCH_SIZE]
        r = requests.post(f"{SUPABASE_URL}/rest/v1/{table}?on_conflict={conflict_col}",
                           headers=headers, json=chunk, timeout=30)
        _check_supabase(r)


def supabase_delete_ids(table, id_col, ids):
    if not ids:
        return
    r = requests.delete(f"{SUPABASE_URL}/rest/v1/{table}?{id_col}=in.({','.join(ids)})",
                         headers=SB_HEADERS, timeout=30)
    _check_supabase(r)


def get_cursor(card):
    rows = supabase_get_all("sync_state", {"card": f"eq.{card}", "select": "cursor"})
    return rows[0]["cursor"] if rows else None


def sync_card(label, access_token):
    display = CARD_DISPLAY.get(label, label)
    cursor = get_cursor(display)
    changed, removed_ids = [], []
    while True:
        req = {"access_token": access_token}
        if cursor:
            req["cursor"] = cursor
        resp = plaid_call("/transactions/sync", req)
        changed.extend(resp["added"] + resp["modified"])
        removed_ids.extend(t["transaction_id"] for t in resp["removed"])
        cursor = resp["next_cursor"]
        if not resp["has_more"]:
            break

    rows = [
        {"plaid_transaction_id": t["transaction_id"], "card": display, "date": t["date"],
         "amount": t["amount"], "merchant_name": t.get("merchant_name"), "name": t.get("name"),
         "category": (t.get("personal_finance_category") or {}).get("primary")}
        for t in changed
    ]
    supabase_upsert("transactions", rows, "plaid_transaction_id")
    supabase_delete_ids("transactions", "plaid_transaction_id", removed_ids)
    supabase_upsert("sync_state", [{"card": display, "cursor": cursor}], "card")
    return len(changed), len(removed_ids)


def load_all_transactions():
    return supabase_get_all("transactions", {"select": "date,amount,merchant_name,name,category,card"})


def _token(value):
    return value.strip() if isinstance(value, str) else ""


def expected_sources(env=None):
    """Return [(label, token or None, problem or None)] for all four sources, in sync order.

    Wells Fargo and Venmo are read from PLAID_ACCESS_TOKENS (keys "Wells Fargo" and "Venmo"),
    the same way as Amex Gold and Chase CSR. If a label isn't in that JSON, the separate
    secret (PLAID_WELLS_FARGO_ACCESS_TOKEN / PLAID_VENMO_ACCESS_TOKEN) is used instead.
    If both exist, the JSON entry wins and the source is synced once. All four are expected:
    a source with no token from either place carries a problem so the run reports it.
    """
    env = os.environ if env is None else env
    out = []
    try:
        tokens = json.loads(env.get("PLAID_ACCESS_TOKENS") or "")
        if not isinstance(tokens, dict):
            raise ValueError("not an object")
    except ValueError:
        tokens = None
    json_ok = tokens is not None
    tokens = tokens or {}
    if not json_ok:
        for label in REQUIRED_CARDS:
            out.append((label, None, "PLAID_ACCESS_TOKENS is missing or not valid JSON"))
    else:
        for label in REQUIRED_CARDS:
            tok = _token(tokens.get(label))
            out.append((label, tok or None, None if tok else f"{label} missing from PLAID_ACCESS_TOKENS"))
    bank_labels = {label for label, _ in OPTIONAL_SOURCES}
    for label, tok in tokens.items():
        tok = _token(tok)
        if label not in REQUIRED_CARDS and label not in bank_labels and tok:
            out.append((label, tok, None))
    for label, var in OPTIONAL_SOURCES:
        tok = _token(tokens.get(label)) or _token(env.get(var))
        problem = None if tok else f'{label} has no token: add "{label}" to PLAID_ACCESS_TOKENS or set {var}'
        out.append((label, tok or None, problem))
    return out


def annotate(level, title, message):
    if os.environ.get("GITHUB_ACTIONS"):
        print(f"::{level} title={title}::{message}")


def write_status(results, run_ok, path=STATUS_FILE):
    now = datetime.now(timezone.utc)
    status = {"generated": now.isoformat(timespec="seconds"), "ok": run_ok, "sources": results}
    with open(path, "w") as f:
        json.dump(status, f, indent=2)
    summary = os.environ.get("GITHUB_STEP_SUMMARY")
    if summary:
        lines = ["## Plaid sync status", "", "| Source | Result | Detail |", "|---|---|---|"]
        for x in results:
            lines.append(f"| {x['source']} | {'OK' if x['ok'] else 'FAILED'} | {x['detail']} |")
        with open(summary, "a") as f:
            f.write("\n".join(lines) + "\n")
    return status


def main():
    today = datetime.now(timezone.utc).date()
    results = []
    for label, token, problem in expected_sources():
        display = CARD_DISPLAY.get(label, label)
        if problem:
            results.append({"source": display, "ok": False, "detail": problem})
            print(f"{display}: FAILED — {problem}")
            annotate("error", f"{display} sync", problem)
            continue
        try:
            n_changed, n_removed = sync_card(label, token)
        except SourceError as e:
            results.append({"source": display, "ok": False, "detail": str(e)})
            print(f"{display}: FAILED — {e}")
            annotate("error", f"{display} sync", str(e))
            continue
        except Exception as e:  # unexpected error: record it, keep syncing the other sources
            detail = f"{type(e).__name__}: {e}"[:300]
            results.append({"source": display, "ok": False, "detail": detail})
            print(f"{display}: FAILED — {detail}")
            annotate("error", f"{display} sync", type(e).__name__)
            continue
        detail = f"{n_changed} added/modified, {n_removed} removed"
        results.append({"source": display, "ok": True, "detail": detail})
        print(f"{display}: {detail}")

    run_ok = all(x["ok"] for x in results)
    write_status(results, run_ok)

    all_txns = load_all_transactions()
    print(f"Supabase now holds {len(all_txns)} transactions total across {len(results)} sources")
    statuses = apply_transactions(all_txns, today)
    rows = to_rows(statuses)
    with open("benefits_usage.json", "w") as f:
        json.dump({"generated": today.isoformat(), "benefits": rows}, f, indent=2)

    # human summary — highlight use-it-or-lose-it and unclaimed money
    urgent = [s for s in statuses if s.remaining > 0 and s.days_to_reset <= 12]
    unclaimed = sum(s.remaining for s in statuses)
    lines = [f"# Benefits usage — {today.isoformat()}", ""]
    if urgent:
        lines.append("## ⏰ Resets soon — still unclaimed")
        for s in sorted(urgent, key=lambda x: x.days_to_reset):
            lines.append(f"- **{s.card} {s.label}**: ${s.remaining:.0f} left, resets {s.reset_date} "
                         f"({s.days_to_reset}d). {s.note}")
        lines.append("")
    lines.append(f"## All benefits (${unclaimed:.0f} total still available this period)")
    for s in statuses:
        tick = {"Fully used": "✅", "Partially used": "🟨", "Unused": "⬜",
                "Ongoing (uncapped)": "♾️", "Available (uncapped)": "♾️"}.get(s.status, "•")
        lines.append(f"- {tick} {s.card} {s.label}: used ${s.used:.0f} / ${s.period_value:.0f} "
                     f"→ ${s.remaining:.0f} left (resets {s.reset_date})")
    with open("summary.md", "w") as f:
        f.write("\n".join(lines))
    print(f"\nWrote benefits_usage.json and summary.md. Unclaimed this period: ${unclaimed:.0f}")

    if not run_ok:
        failed = ", ".join(x["source"] for x in results if not x["ok"])
        print(f"Sync failed for: {failed}")
        sys.exit(1)


if __name__ == "__main__":
    main()
