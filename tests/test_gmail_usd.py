"""ASC-6: correos en USD en el modo en tiempo real, el backfill y la oficina. Nada sale a la red."""
from datetime import date

import pytest

import agents.gmail_backfill as gb
import agents.gmail_office as go
import agents.gmail_push as gp
from tests.gmail_fakes import (ARQ_CONVERSION, ARQ_CONVERSION_NO_COP, ARQ_GEM_INCOME, ARQ_MARKETING,
                               ARQ_OTHER_INCOME, BANK_MONETIZATION, GEM_SOURCE, PURCHASE, FakeWorld,
                               ScriptedProvider)

D1 = date(2026, 12, 3)
ACCOUNT = 7


@pytest.fixture
def world(monkeypatch):
    w = FakeWorld()
    w.income_sources = [GEM_SOURCE]
    monkeypatch.setattr(gp.httpx, "get", w.get)
    monkeypatch.setattr(gp.httpx, "post", w.post)
    monkeypatch.setattr(gp.httpx, "patch", w.forbid)
    monkeypatch.setattr(gp.httpx, "put", w.forbid)
    monkeypatch.setattr(gp.httpx, "delete", w.forbid)
    return w


def _set_emails(world, by_day):
    world.emails_by_day = by_day
    for emails in by_day.values():
        for e in emails:
            world.add_message(e)


def _deps(provider):
    return gb.BackfillDeps(
        list_message_ids=lambda d: gb.list_message_ids_for_day("tok", d),
        fetch_message=lambda mid: gp._fetch_message("tok", mid),
        fetch_month_rows=lambda y, m: gb.fetch_month_rows(ACCOUNT, y, m),
        build_tool_map=lambda: gp._build_tool_map(ACCOUNT, notify=False),
        provider=provider,
        model="deepseek-chat",
    )


# ── Tiempo real ───────────────────────────────────────────────────────────────

def test_realtime_gem_income_is_usd_and_confirmed_without_llm(world, monkeypatch):
    world.add_message(ARQ_GEM_INCOME)
    world.history_ids = [ARQ_GEM_INCOME["id"]]
    provider = ScriptedProvider()
    monkeypatch.setattr(gp, "build_llm_provider", lambda: provider)

    gp.run_gmail_push(ACCOUNT, "1")

    assert provider.calls == []  # lo resuelve el adaptador, sin LLM
    [row] = world.created_rows()
    assert row["currency"] == "USD" and row["amount"] == 850
    assert row["transaction_type"] == "income" and row["status"] == "confirmed"
    assert row["income_source_id"] == 31
    assert row["source"] == "gmail" and row["metadata"]["source_event_id"] == ARQ_GEM_INCOME["id"]
    assert row["metadata"]["auto_confirmed_reason"] == "income_source_match"


def test_realtime_other_usd_income_stays_pending(world, monkeypatch):
    world.add_message(ARQ_OTHER_INCOME)
    world.history_ids = [ARQ_OTHER_INCOME["id"]]
    monkeypatch.setattr(gp, "build_llm_provider", lambda: ScriptedProvider())
    gp.run_gmail_push(ACCOUNT, "1")
    [row] = world.created_rows()
    assert row["currency"] == "USD" and row["amount"] == 1250.75 and row["status"] == "pending"
    assert "income_source_id" not in row or row["income_source_id"] is None


def test_gem_matches_the_provisional_cop_source_by_name(world, monkeypatch):
    world.income_sources = [{"id": "5", "attributes": {"name": "GEM Fire & Security", "currency": "COP",
                                                       "active": True}}]
    world.add_message(ARQ_GEM_INCOME)
    world.history_ids = [ARQ_GEM_INCOME["id"]]
    monkeypatch.setattr(gp, "build_llm_provider", lambda: ScriptedProvider())
    gp.run_gmail_push(ACCOUNT, "1")
    [row] = world.created_rows()
    assert row["status"] == "confirmed" and row["income_source_id"] == 5


def test_realtime_marketing_from_arq_creates_nothing(world, monkeypatch):
    for e in ARQ_MARKETING:
        world.add_message(e)
    world.history_ids = [e["id"] for e in ARQ_MARKETING]
    provider = ScriptedProvider()
    monkeypatch.setattr(gp, "build_llm_provider", lambda: provider)
    gp.run_gmail_push(ACCOUNT, "1")
    assert provider.calls == [] and world.created_rows() == [] and world.transfer_posts() == []


def test_realtime_conversion_is_a_transfer_never_income(world, monkeypatch):
    world.add_message(ARQ_CONVERSION)
    world.history_ids = [ARQ_CONVERSION["id"]]
    monkeypatch.setattr(gp, "build_llm_provider", lambda: ScriptedProvider())
    gp.run_gmail_push(ACCOUNT, "1")
    assert world.created_rows() == []
    [transfer] = world.transfer_posts()
    assert transfer["from_currency"] == "USD" and transfer["from_amount"] == 1000.0
    assert transfer["to_amount"] == 3900000.0 and transfer["client_key"] == f"gmail:{ARQ_CONVERSION['id']}"
    assert "to_account_id" not in transfer  # va a la cuenta por defecto


def test_realtime_conversion_without_cop_amount_asks_for_review(world, monkeypatch):
    world.add_message(ARQ_CONVERSION_NO_COP)
    world.history_ids = [ARQ_CONVERSION_NO_COP["id"]]
    monkeypatch.setattr(gp, "build_llm_provider", lambda: ScriptedProvider())
    gp.run_gmail_push(ACCOUNT, "1")
    assert world.created_rows() == [] and world.transfer_posts() == []
    cards = [e for e in world.ui_events() if e["event_type"] == "show_card"]
    assert len(cards) == 1 and "pesos" in cards[0]["payload"]["body"]


def test_realtime_mixed_batch_sends_only_cop_emails_to_llm(world, monkeypatch):
    world.add_message(ARQ_GEM_INCOME)
    world.add_message(PURCHASE)
    world.history_ids = [ARQ_GEM_INCOME["id"], PURCHASE["id"]]
    provider = ScriptedProvider()
    monkeypatch.setattr(gp, "build_llm_provider", lambda: provider)
    monkeypatch.setattr(gp, "resolve_llm_model", lambda **_kw: "modelo-x")
    gp.run_gmail_push(ACCOUNT, "1")
    assert len(provider.calls) == 1
    assert ARQ_GEM_INCOME["id"] not in provider.calls[0]["initial_message"]
    assert sorted(r.get("currency", "COP") for r in world.created_rows()) == ["COP", "USD"]


# ── Backfill: idempotencia con correos en USD ─────────────────────────────────

def test_backfill_usd_is_idempotent(world):
    _set_emails(world, {D1: [ARQ_GEM_INCOME, BANK_MONETIZATION, *ARQ_MARKETING[:2]]})
    first = gb.run_backfill(ACCOUNT, [D1], _deps(ScriptedProvider()))
    t = first.totals()
    assert t["created"] == 1 and t["transfers"] == 1 and t["currency_rule"] == 2 and t["pending"] == 0
    assert t["guard_email"] == 2
    [row] = world.created_rows()
    assert row["date"] == D1.isoformat() and row["currency"] == "USD" and row["status"] == "confirmed"

    second = gb.run_backfill(ACCOUNT, [D1], _deps(ScriptedProvider()))
    t2 = second.totals()
    assert t2["created"] == 0 and t2["transfers"] == 0
    assert t2["already_registered"] == 1      # el ingreso: su id ya es source_event_id
    assert t2["duplicate_transfer"] == 1      # el traslado: client_key repetido → created: false
    assert len(world.created_rows()) == 1 and len(world.transfers) == 1


def test_backfill_usd_409_counts_as_duplicate(world):
    _set_emails(world, {D1: [ARQ_GEM_INCOME]})
    # Ya existe con otro source (no lo ve known_ids por mes distinto): la API responde 409.
    world.add_transaction(date_str="2026-11-30", amount=850, ttype="income", sid=ARQ_GEM_INCOME["id"])
    result = gb.run_backfill(ACCOUNT, [D1], _deps(ScriptedProvider()))
    assert result.totals()["created"] == 0 and result.totals()["duplicate_id"] == 1


def test_backfill_dry_run_and_no_llm_write_nothing(world):
    _set_emails(world, {D1: [ARQ_GEM_INCOME, ARQ_CONVERSION]})
    dry = gb.run_backfill(ACCOUNT, [D1], _deps(ScriptedProvider()), dry_run=True)
    assert dry.totals()["created"] == 1 and dry.totals()["transfers"] == 1
    no_llm = gb.run_backfill(ACCOUNT, [D1], _deps(ScriptedProvider()), no_llm=True)
    assert no_llm.totals()["currency_rule"] == 2 and no_llm.totals()["created"] == 0
    assert world.created_rows() == [] and world.transfer_posts() == []


# ── Oficina ───────────────────────────────────────────────────────────────────

def test_office_marks_arq_marketing_as_guard_and_usd_as_currency_rule(world):
    _set_emails(world, {D1: [ARQ_GEM_INCOME, ARQ_MARKETING[0]]})
    lines = list(go.extract_headers([D1], _deps(None)))
    states = {line["id"]: line["state"] for line in lines if "id" in line}
    assert states == {ARQ_GEM_INCOME["id"]: "new", ARQ_MARKETING[0]["id"]: "guard"}
    [body] = go.extract_bodies([ARQ_GEM_INCOME["id"]], _deps(None), lambda _mid: D1)
    assert body["currency_rule"] == {"adapter": "arq", "kind": "income", "currency": "USD"}


def test_office_apply_adapter_decision_handles_usd(world):
    _set_emails(world, {D1: [ARQ_GEM_INCOME, ARQ_CONVERSION]})
    decisions = [{"email_id": ARQ_GEM_INCOME["id"], "day": D1.isoformat(), "decision": "adapter"},
                 {"email_id": ARQ_CONVERSION["id"], "day": D1.isoformat(), "decision": "adapter"}]
    stats = go.apply_decisions(ACCOUNT, decisions, _deps(None))
    assert stats["invalid"] == 0 and stats["created"] == 1 and stats["transfers"] == 1
    [row] = world.created_rows()
    assert row["currency"] == "USD" and row["status"] == "confirmed"
    again = go.apply_decisions(ACCOUNT, decisions, _deps(None))
    assert again["created"] == 0 and again["duplicate_id"] == 1 and again["duplicate_transfer"] == 1


def test_office_create_with_usd_currency_accepts_decimals(world):
    _set_emails(world, {D1: [PURCHASE]})
    decision = {"email_id": PURCHASE["id"], "day": D1.isoformat(), "decision": "create",
                "transaction": {"concept": "Compra en dólares", "amount": 19.99, "currency": "USD",
                                "transaction_type": "expense", "status": "confirmed"}}
    stats = go.apply_decisions(ACCOUNT, [decision], _deps(None))
    assert stats["invalid"] == 0 and stats["created"] == 1
    assert world.created_rows()[0]["currency"] == "USD"
