"""Correctifs (quarantaine répétée, garde de supersede périmé) — tests HERMÉTIQUES (fakes du harnais,
aucune DB, aucun `claude`, aucun réseau). Fixtures inventées.

Constat 1 : quarantaine de contrat répétée sur un pack d'UNE conversation -> backoff puis parking.
Constat 2 : garde `stale_supersede` (pas de supersede d'un atome plus récent issu d'une AUTRE conversation)."""

from __future__ import annotations

import json
from datetime import datetime, timedelta, timezone

import pytest

from agents.cortex import cycle, dispose
from tests.test_cortex_cycle import FakeRunReceiptLedger, cycle_run_harness  # noqa: F401
from tests.test_cortex_relecture_portrait import _ApiTags, _incumbent, _queue_build, clock  # noqa: F401
from tests.test_cortex_two_pass import SLOT, _atom, _conv, _Db, _doc, disp, tp  # noqa: F401

# ==========================================================================
# Constat 1 — quarantaine de contrat sur un pack d'UNE conversation
# ==========================================================================


def _doc_for(uid: str) -> str:
    d = json.loads(_doc("P1"))
    d["conversations"][0]["conversation_uid"] = uid
    return json.dumps(d)


def _ghost_doc() -> str:
    """Contrat invalide : conversation inconnue du pack (cas `unknown_conversation`)."""
    d = json.loads(_doc("P1"))
    d["conversations"][0]["conversation_uid"] = "ghost-uid"
    return json.dumps(d)


async def test_quarantaine_repetee_une_conversation_parquee_apres_deux_spawns(tp, clock, monkeypatch):
    monkeypatch.setattr(cycle.pack_mod, "build_pack", _queue_build(tp, ["conv-1"]))
    monkeypatch.setattr(cycle.pack_mod, "DEFAULT_MAX_CONVERSATIONS", 1)
    tp.script = [{"out": _ghost_doc()}] * 12
    alerts = []
    monkeypatch.setattr(cycle, "_alert", alerts.append)
    spawns_par_cycle = []
    for _ in range(3):  # 3 cycles quarantinés d'affilée (backoff écoulé entre deux)
        before = len(tp.spawns)
        await cycle.run_cycle()
        spawns_par_cycle.append(len(tp.spawns) - before)
        clock.now += 3 * 3600
    # le 1er cycle paie (P1 seule, contrat invalide : pas de passe 2), le 2e aussi, le 3e est parqué
    assert spawns_par_cycle[2] == 0
    assert spawns_par_cycle[0] >= 1 and spawns_par_cycle[1] >= 1
    n_after_two = sum(spawns_par_cycle[:2])
    assert len(tp.spawns) == n_after_two
    marks = FakeRunReceiptLedger.instances[-1].marks
    assert [m for m in marks if m.get("skip_reason") == "p1_pack_parked"]
    parked = [a for a in alerts if "PARQUÉE" in a]
    assert len(parked) == 1 and "conv-1" in parked[0], "alerte nommée, une seule fois"
    assert tp.dispose == [], "curseur intouché, aucune disposition"


async def test_quarantaine_parquee_la_saine_derriere_est_traitee(tp, clock, monkeypatch):
    monkeypatch.setattr(cycle.pack_mod, "build_pack", _queue_build(tp, ["conv-1", "conv-2"]))
    monkeypatch.setattr(cycle.pack_mod, "DEFAULT_MAX_CONVERSATIONS", 1)
    monkeypatch.setattr(cycle, "_alert", lambda t: None)
    tp.script = [{"out": _ghost_doc()}] * 2 + [{"out": _doc_for("conv-2")}] * 4
    # conv-1 quarantinée 2 fois (backoff écoulé entre les deux)
    await cycle.run_cycle()
    clock.now += 3 * 3600
    await cycle.run_cycle()
    assert json.loads((tp.tmp / "cortex-p1-failures.json").read_text())
    n_before = len(tp.spawns)
    clock.now += 3600
    await cycle.run_cycle()  # conv-1 parquée : exclue, conv-2 est spawnée et traitée
    assert len(tp.spawns) > n_before
    assert tp.builds[-1]["exclude_uids"] == frozenset({"conv-1"})
    assert len(tp.dispose) == 1 and tp.dispose[0][0]["conversations"][0]["conversation_uid"] == "conv-2"


async def test_contrat_valide_remet_le_compteur_a_zero_pack_une_conversation(tp, clock, monkeypatch):
    monkeypatch.setattr(cycle.pack_mod, "build_pack", _queue_build(tp, ["conv-1"]))
    monkeypatch.setattr(cycle, "_alert", lambda t: None)
    tp.script = [{"out": _ghost_doc()}, {"out": _doc("P1")}, {"out": _doc("P2")}]
    await cycle.run_cycle()
    assert json.loads((tp.tmp / "cortex-p1-failures.json").read_text())
    clock.now += 3 * 3600
    await cycle.run_cycle()
    assert json.loads((tp.tmp / "cortex-p1-failures.json").read_text()) == {}


# ==========================================================================
# Constat 2 — garde `stale_supersede`
# ==========================================================================
T_COURANT = datetime(2026, 9, 15, 12, 0, tzinfo=timezone.utc)  # dernier message de la conversation en cours


def _inc(*, conv="autre-conv", observed=None, created=None, tags=("doctrine",)):
    inc = _incumbent(list(tags))
    inc["source_ref"] = {"conversation_uid": conv} if conv else {}
    if observed is not None:
        inc["observed_at"] = observed
    if created is not None:
        inc["created_at"] = created
    return inc


async def _run(inc, last_msg_at="ABSENT"):
    """`last_msg_at` = date du message 1 (cité par l'atome par défaut) dans la table `msg_dates` du pack."""
    api = _ApiTags(inc)
    meta = {"conversation_id": "id1", "max_id": 5, "source_type": "x"}
    if last_msg_at != "ABSENT":
        meta["msg_dates"] = {} if last_msg_at is None else {1: last_msg_at}
    doc = {"conversations": [_conv(_atom(value="nouvelle valeur", tags=["curator", "doctrine"]))]}
    totals, _ = await dispose.dispose_document(
        _Db(), doc, {"conv-1": meta}, run_ref=SLOT, valid_scopes=frozenset({"arac"}), api=api)
    return api, totals


async def test_incumbent_autre_conversation_plus_recent_quarantaine_zero_supersede(disp):
    inc = _inc(created=(T_COURANT + timedelta(days=54)).isoformat())
    api, totals = await _run(inc, T_COURANT)
    assert api.supersede_calls == [] and totals["atoms_superseded"] == 0
    assert totals["atoms_quarantined"] == 1
    assert disp[0]["reason"] == "atom_quarantine" and disp[0]["proposed"]["quarantine_detail"] == "stale_supersede"


async def test_observed_at_prime_sur_created_at(disp):
    # créé tard (ingestion) mais fait observé AVANT le dernier message : supersede permis
    inc = _inc(observed=(T_COURANT - timedelta(days=3)).isoformat(),
               created=(T_COURANT + timedelta(days=54)).isoformat())
    api, totals = await _run(inc, T_COURANT)
    assert totals["atoms_superseded"] == 1 and len(api.supersede_calls) == 1


async def test_incumbent_autre_conversation_plus_ancien_supersede_permis(disp):
    inc = _inc(created=(T_COURANT - timedelta(days=30)).isoformat())
    api, totals = await _run(inc, T_COURANT)
    assert totals["atoms_superseded"] == 1 and len(api.supersede_calls) == 1


async def test_meme_conversation_incumbent_plus_recent_quarantaine(disp):
    # Plus d'exemption « même conversation » (rejeu d'une ancienne tranche)
    inc = _inc(conv="conv-1", created=(T_COURANT + timedelta(days=54)).isoformat())
    api, totals = await _run(inc, T_COURANT)
    assert api.supersede_calls == [] and totals["atoms_quarantined"] == 1
    assert disp[0]["proposed"]["quarantine_detail"] == "stale_supersede"


@pytest.mark.parametrize("inc_dates,last", [
    ({}, T_COURANT),                                              # date de l'incumbent absente
    ({"created": (T_COURANT - timedelta(days=30)).isoformat()}, None),  # date du dernier message absente
    ({"created": "pas-une-date"}, T_COURANT),                     # illisible
])
async def test_date_absente_quarantaine_prudente(disp, inc_dates, last):
    api, totals = await _run(_inc(**inc_dates), last)
    assert api.supersede_calls == [] and totals["atoms_quarantined"] == 1
    assert disp[0]["proposed"]["quarantine_detail"] == "stale_supersede"


async def test_appelant_hors_pack_sans_msg_dates_garde_inactive(disp):
    inc = _inc(created=(T_COURANT + timedelta(days=54)).isoformat())
    api, totals = await _run(inc)  # clé `msg_dates` absente de presented
    assert totals["atoms_superseded"] == 1
