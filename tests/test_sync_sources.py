"""Mocked checks for per-source sync status (no Plaid, Supabase, or Sheets calls).
Run: python tests/test_sync_sources.py"""
import io, json, os, sys, tempfile, types, contextlib

os.environ.update({
    "PLAID_CLIENT_ID": "cid", "PLAID_SECRET": "sec", "PLAID_ENV": "sandbox",
    "PLAID_ACCESS_TOKENS": json.dumps({"Amex Gold": "tok-amex", "Chase CSR": "tok-chase"}),
    "PLAID_WELLS_FARGO_ACCESS_TOKEN": "tok-wf", "PLAID_VENMO_ACCESS_TOKEN": "tok-venmo",
    "SUPABASE_URL": "https://example.supabase.co", "SUPABASE_SECRET_KEY": "sb",
})
os.environ.pop("GITHUB_ACTIONS", None)
os.environ.pop("GITHUB_STEP_SUMMARY", None)
sys.path.insert(0, os.path.join(os.path.dirname(__file__), ".."))
import requests
import plaid_sync
import backfill_supabase


class Resp:
    def __init__(self, status=200, body=None, text=None):
        self.status_code = status
        self._body = body if body is not None else {}
        self.text = text if text is not None else json.dumps(self._body)
    def json(self):
        if self._body is None:
            raise ValueError("no json")
        return self._body


class FakeBackend:
    """In-memory Plaid + Supabase. plaid_fail maps token -> Plaid error body."""
    def __init__(self, plaid_fail=None):
        self.plaid_fail = plaid_fail or {}
        self.calls = []
        self.txns = {"amex-1": {"plaid_transaction_id": "amex-1", "card": "Amex Gold"}}
        self.cursors = {}
        self.sync_tokens = []

    def post(self, url, json=None, headers=None, timeout=None):
        self.calls.append(("POST", url))
        if url.endswith("/transactions/sync"):
            tok = json["access_token"]
            self.sync_tokens.append(tok)
            if tok in self.plaid_fail:
                return Resp(400, self.plaid_fail[tok])
            name = tok.split("-", 1)[1]
            return Resp(200, {"added": [{"transaction_id": f"{name}-new", "date": "2026-12-20",
                                         "amount": 5.0, "name": name}],
                              "modified": [], "removed": [], "next_cursor": f"cur-{name}", "has_more": False})
        if "/rest/v1/transactions" in url:
            for row in json:
                self.txns[row["plaid_transaction_id"]] = row
            return Resp(201, [])
        if "/rest/v1/sync_state" in url:
            for row in json:
                self.cursors[row["card"]] = row["cursor"]
            return Resp(201, [])
        raise AssertionError(url)

    def get(self, url, headers=None, params=None, timeout=None):
        self.calls.append(("GET", url))
        if url.endswith("/sync_state"):
            card = params["card"][3:]
            return Resp(200, [{"cursor": "old"}] if card else [])
        if url.endswith("/transactions"):
            return Resp(200, [{"date": "2026-04-25", "amount": 1, "merchant_name": None, "name": "SEED",
                               "category": None, "card": r["card"]} for r in self.txns.values()])
        raise AssertionError(url)

    def delete(self, url, headers=None, timeout=None):
        return Resp(204, [])


def run_main(module, backend, env_overrides=None):
    saved_env = dict(os.environ)
    if env_overrides:
        for k, v in env_overrides.items():
            if v is None:
                os.environ.pop(k, None)
            else:
                os.environ[k] = v
    orig = (requests.post, requests.get, requests.delete)
    requests.post, requests.get, requests.delete = backend.post, backend.get, backend.delete
    cwd = os.getcwd()
    tmp = tempfile.mkdtemp()
    os.chdir(tmp)
    code, out = 0, ""
    buf = io.StringIO()
    try:
        with contextlib.redirect_stdout(buf):
            module.main()
    except SystemExit as e:
        code = e.code
    finally:
        out = buf.getvalue()
        os.chdir(cwd)
        requests.post, requests.get, requests.delete = orig
        os.environ.clear(); os.environ.update(saved_env)
    files = {n: open(os.path.join(tmp, n)).read() for n in os.listdir(tmp)}
    return code, out, files, tmp


def status_of(files):
    return {s["source"]: s for s in json.loads(files["sync_status.json"])["sources"]}


def test_all_four_sources_sync_ok():
    b = FakeBackend()
    code, out, files, _ = run_main(plaid_sync, b)
    st = status_of(files)
    assert code == 0, out
    assert list(st) == ["Amex Gold", "Chase Sapphire Reserve", "Wells Fargo", "Venmo"], list(st)
    assert all(s["ok"] for s in st.values())
    assert set(b.cursors) == set(st), b.cursors
    assert {"wf-new", "venmo-new", "amex-new", "chase-new"} <= set(b.txns)


def test_venmo_login_required_flags_but_others_still_sync():
    b = FakeBackend({"tok-venmo": {"error_code": "ITEM_LOGIN_REQUIRED", "error_message": "login required"}})
    code, out, files, _ = run_main(plaid_sync, b)
    st = status_of(files)
    assert code == 1
    assert not st["Venmo"]["ok"] and "ITEM_LOGIN_REQUIRED" in st["Venmo"]["detail"]
    assert st["Wells Fargo"]["ok"] and st["Amex Gold"]["ok"] and st["Chase Sapphire Reserve"]["ok"]
    assert "wf-new" in b.txns and "venmo-new" not in b.txns
    assert "benefits_usage.json" in files  # benefits still computed so the Sheet can update
    assert "Sync failed for: Venmo" in out


def test_wells_fargo_failure_first_does_not_block_venmo():
    b = FakeBackend({"tok-wf": {"error_code": "INVALID_ACCESS_TOKEN", "error_message": "bad token"}})
    code, out, files, _ = run_main(plaid_sync, b)
    st = status_of(files)
    assert code == 1 and not st["Wells Fargo"]["ok"]
    assert st["Venmo"]["ok"] and "venmo-new" in b.txns


def test_missing_optional_secret_is_a_failure_not_a_silent_skip():
    b = FakeBackend()
    code, out, files, _ = run_main(plaid_sync, b, {"PLAID_VENMO_ACCESS_TOKEN": ""})
    st = status_of(files)
    assert code == 1
    assert not st["Venmo"]["ok"] and "no token" in st["Venmo"]["detail"]
    assert st["Wells Fargo"]["ok"]


def test_github_annotations_and_step_summary():
    summary = tempfile.NamedTemporaryFile(delete=False).name
    b = FakeBackend({"tok-wf": {"error_code": "ITEM_LOGIN_REQUIRED", "error_message": "x"}})
    code, out, files, _ = run_main(plaid_sync, b, {"GITHUB_ACTIONS": "true", "GITHUB_STEP_SUMMARY": summary})
    assert code == 1
    assert "::error title=Wells Fargo sync::" in out
    text = open(summary).read()
    assert "| Wells Fargo | FAILED |" in text and "| Venmo | OK |" in text


def test_amex_failure_no_longer_skips_later_sources():
    b = FakeBackend({"tok-amex": {"error_code": "ITEM_LOGIN_REQUIRED", "error_message": "x"}})
    code, out, files, _ = run_main(plaid_sync, b)
    st = status_of(files)
    assert code == 1 and not st["Amex Gold"]["ok"]
    assert st["Chase Sapphire Reserve"]["ok"] and st["Wells Fargo"]["ok"] and st["Venmo"]["ok"]


def test_no_token_values_in_output():
    b = FakeBackend({"tok-venmo": {"error_code": "INVALID_ACCESS_TOKEN", "error_message": "x"}})
    code, out, files, _ = run_main(plaid_sync, b)
    blob = out + files["sync_status.json"]
    for tok in ("tok-amex", "tok-chase", "tok-wf", "tok-venmo"):
        assert tok not in blob


def test_backfill_missing_secret_fails_after_other_sources():
    b = FakeBackend()
    code, out, files, _ = run_main(backfill_supabase, b, {"PLAID_WELLS_FARGO_ACCESS_TOKEN": None})
    assert code == 1 and "Backfill failed for: Wells Fargo" in out, out
    assert "Venmo" in b.cursors and "Amex Gold" in b.cursors


def test_backfill_all_ok():
    b = FakeBackend()
    code, out, files, _ = run_main(backfill_supabase, b)
    assert code == 0, out
    assert set(b.cursors) == {"Amex Gold", "Chase Sapphire Reserve", "Wells Fargo", "Venmo"}


def _load_sheet_updater():
    for name in ("google", "google.oauth2", "googleapiclient", "googleapiclient.discovery"):
        sys.modules.setdefault(name, types.ModuleType(name))
    sys.modules["google.oauth2"].service_account = types.SimpleNamespace()
    sys.modules["google"].oauth2 = sys.modules["google.oauth2"]
    sys.modules["googleapiclient.discovery"].build = lambda *a, **k: None
    sys.modules["googleapiclient"].discovery = sys.modules["googleapiclient.discovery"]
    os.environ.setdefault("GOOGLE_SHEET_ID", "sheet")
    import sheet_updater
    return sheet_updater


def test_sheet_status_text():
    su = _load_sheet_updater()
    ok = {"ok": True, "sources": [{"source": "Amex Gold", "ok": True, "detail": ""},
                                 {"source": "Venmo", "ok": True, "detail": ""}]}
    assert su.status_text(ok) == "Sources: Amex Gold OK · Venmo OK"
    bad = {"ok": False, "sources": [{"source": "Wells Fargo", "ok": False, "detail": "Plaid error: ITEM_LOGIN_REQUIRED"},
                                   {"source": "Venmo", "ok": True, "detail": ""}]}
    t = su.status_text(bad)
    assert t.startswith("⚠️ SYNC PROBLEM") and "Wells Fargo FAILED (Plaid error: ITEM_LOGIN_REQUIRED)" in t


def test_benefits_ignore_bank_and_venmo_rows():
    from datetime import date
    from benefits_engine import apply_transactions
    base = [{"card": "Amex Gold", "date": "2026-01-02", "amount": 5, "name": "SEED", "merchant_name": None, "category": None},
            {"card": "Chase Sapphire Reserve", "date": "2026-01-02", "amount": 5, "name": "SEED", "merchant_name": None, "category": None}]
    extra = [{"card": c, "date": "2026-12-10", "amount": 40, "name": n, "merchant_name": n, "category": None}
             for c in ("Wells Fargo", "Venmo") for n in ("UBER", "LYFT", "GRUBHUB", "DOORDASH", "PELOTON")]
    a = {s.key: (s.used, s.detected_spend) for s in apply_transactions(base, date(2026, 12, 20))}
    b = {s.key: (s.used, s.detected_spend) for s in apply_transactions(base + extra, date(2026, 12, 20))}
    assert a == b

CARDS_JSON = {"Amex Gold": "tok-amex", "Chase CSR": "tok-chase"}
ALL_JSON = {**CARDS_JSON, "Wells Fargo": "json-wf", "Venmo": "json-venmo"}
NO_SEPARATE = {"PLAID_WELLS_FARGO_ACCESS_TOKEN": None, "PLAID_VENMO_ACCESS_TOKEN": None}
FOUR = ["Amex Gold", "Chase Sapphire Reserve", "Wells Fargo", "Venmo"]


def test_wf_venmo_inside_json_only():
    for module in (plaid_sync, backfill_supabase):
        b = FakeBackend()
        code, out, files, _ = run_main(module, b, {**NO_SEPARATE, "PLAID_ACCESS_TOKENS": json.dumps(ALL_JSON)})
        assert code == 0, (module.__name__, out)
        assert sorted(b.sync_tokens) == sorted(ALL_JSON.values()), b.sync_tokens
        assert set(b.cursors) == set(FOUR), b.cursors
        if module is plaid_sync:
            st = status_of(files)
            assert list(st) == FOUR and all(x["ok"] for x in st.values())


def test_wf_venmo_separate_secrets_only():
    for module in (plaid_sync, backfill_supabase):
        b = FakeBackend()
        code, out, files, _ = run_main(module, b, {"PLAID_ACCESS_TOKENS": json.dumps(CARDS_JSON)})
        assert code == 0, (module.__name__, out)
        assert sorted(b.sync_tokens) == ["tok-amex", "tok-chase", "tok-venmo", "tok-wf"], b.sync_tokens
        assert set(b.cursors) == set(FOUR), b.cursors


def test_wf_venmo_in_both_places_json_wins_no_duplicate():
    for module in (plaid_sync, backfill_supabase):
        b = FakeBackend()
        code, out, files, _ = run_main(module, b, {"PLAID_ACCESS_TOKENS": json.dumps(ALL_JSON)})
        assert code == 0, (module.__name__, out)
        assert len(b.sync_tokens) == 4, b.sync_tokens
        assert "json-wf" in b.sync_tokens and "json-venmo" in b.sync_tokens
        assert "tok-wf" not in b.sync_tokens and "tok-venmo" not in b.sync_tokens
        if module is plaid_sync:
            assert list(status_of(files)) == FOUR


def test_mixed_json_and_separate_secret():
    b = FakeBackend()
    mixed = {**CARDS_JSON, "Venmo": "json-venmo"}
    code, out, files, _ = run_main(plaid_sync, b, {"PLAID_ACCESS_TOKENS": json.dumps(mixed)})
    assert code == 0, out
    assert sorted(b.sync_tokens) == ["json-venmo", "tok-amex", "tok-chase", "tok-wf"], b.sync_tokens


def test_blank_json_entry_falls_back_to_separate_secret():
    b = FakeBackend()
    blank = {**CARDS_JSON, "Wells Fargo": "", "Venmo": "  "}
    code, out, files, _ = run_main(plaid_sync, b, {"PLAID_ACCESS_TOKENS": json.dumps(blank)})
    assert code == 0, out
    assert "tok-wf" in b.sync_tokens and "tok-venmo" in b.sync_tokens


def test_wf_venmo_missing_from_both_places_flagged():
    for module in (plaid_sync, backfill_supabase):
        b = FakeBackend()
        code, out, files, _ = run_main(module, b, {**NO_SEPARATE, "PLAID_ACCESS_TOKENS": json.dumps(CARDS_JSON)})
        assert code == 1, (module.__name__, out)
        assert sorted(b.sync_tokens) == ["tok-amex", "tok-chase"], b.sync_tokens
        if module is plaid_sync:
            st = status_of(files)
            assert not st["Wells Fargo"]["ok"] and not st["Venmo"]["ok"]
            assert "no token" in st["Venmo"]["detail"]
            assert st["Amex Gold"]["ok"] and st["Chase Sapphire Reserve"]["ok"]
        else:
            assert "Backfill failed for: Wells Fargo, Venmo" in out, out


def test_one_missing_from_both_flags_only_that_source():
    b = FakeBackend()
    code, out, files, _ = run_main(plaid_sync, b, {"PLAID_VENMO_ACCESS_TOKEN": "",
                                                  "PLAID_ACCESS_TOKENS": json.dumps({**CARDS_JSON, "Wells Fargo": "json-wf"})})
    st = status_of(files)
    assert code == 1 and not st["Venmo"]["ok"] and st["Wells Fargo"]["ok"]
    assert "json-wf" in b.sync_tokens


if __name__ == "__main__":
    tests = [v for k, v in sorted(globals().items()) if k.startswith("test_")]
    for t in tests:
        t()
    print(f"{len(tests)} tests passed")
