"""Correctifs issus d'une revue adversariale (date de preuve, journal assaini) — tests HERMÉTIQUES (fakes du harnais, aucune DB, aucun `claude`).

Point 1 : `kind` de type inattendu = erreur de contrat propre ; crash du validateur -> compteur P1 (parking).
Point 2 : garde temporelle par la PREUVE (messages cités) ; flag ARAC_CORTEX_SUPERSEDE_REVIEW."""

from __future__ import annotations

import json
from datetime import datetime, timedelta, timezone

import pytest

from agents.cortex import cycle, dispose
from agents.cortex.contract import ContractError, validate_document
from tests.test_cortex_contract import RUN_REF, _atom as c_atom, _doc as c_doc, _presented
from tests.test_cortex_cycle import FakeRunReceiptLedger, cycle_run_harness  # noqa: F401
from tests.test_cortex_correctifs_quarantaine import _inc
from tests.test_cortex_relecture_portrait import _ApiTags, _incumbent, _queue_build, clock  # noqa: F401
from tests.test_cortex_two_pass import SLOT, _atom, _conv, _Db, _doc, disp, tp  # noqa: F401

# ==========================================================================
# Point 1a — `kind` de type inattendu
# ==========================================================================


@pytest.mark.parametrize("bad_kind", [[], {}, ["note"], 5, None, True, 1.5])
def test_kind_type_inattendu_erreur_de_contrat_propre(bad_kind):
    doc = c_doc(conversations=[{"conversation_uid": "conv-1", "atoms": [c_atom(kind=bad_kind)], "skips": []}])
    with pytest.raises(ContractError) as exc:
        validate_document(doc, expected_run_ref=RUN_REF, presented=_presented(**{"conv-1": [1, 2, 3]}))
    assert any("kind_forbidden" in e for e in exc.value.errors)


# ==========================================================================
# Point 1b — crash du validateur : backoff, parking, une seule alerte
# ==========================================================================


def _crash(*_a, **_k):
    raise TypeError("unhashable type: 'list'")


def _doc_for(uid):
    d = json.loads(_doc("P1"))
    d["conversations"][0]["conversation_uid"] = uid
    return json.dumps(d)


async def test_crash_validateur_compte_backoff_puis_parking_une_alerte(tp, clock, monkeypatch):
    monkeypatch.setattr(cycle.pack_mod, "build_pack", _queue_build(tp, ["conv-1"]))
    monkeypatch.setattr(cycle.pack_mod, "DEFAULT_MAX_CONVERSATIONS", 1)
    monkeypatch.setattr(cycle.contract, "validate_document", _crash)
    tp.script = [{"out": _doc("P1")}] * 12
    alerts = []
    monkeypatch.setattr(cycle, "_alert", alerts.append)
    spawns = []
    for i in range(3):
        before = len(tp.spawns)
        if i < 2:
            with pytest.raises(RuntimeError):  # le crash reste visible (re-levé)
                await cycle.run_cycle()
        else:
            await cycle.run_cycle()  # parquée : plus de spawn, plus de crash
        spawns.append(len(tp.spawns) - before)
        clock.now += 3 * 3600
    assert spawns[0] >= 1 and spawns[1] >= 1 and spawns[2] == 0, "pas de nouveau spawn payant une fois parquée"
    state = json.loads((tp.tmp / "cortex-p1-failures.json").read_text())
    assert any(e.get("count") == 2 and e.get("uids") == ["conv-1"] for e in state.values())
    parked = [a for a in alerts if "PARQUÉE" in a]
    assert len(parked) == 1 and "conv-1" in parked[0]
    assert tp.dispose == []


async def test_crash_validateur_backoff_bloque_le_respawn_immediat(tp, clock, monkeypatch):
    monkeypatch.setattr(cycle.pack_mod, "build_pack", _queue_build(tp, ["conv-1"]))
    monkeypatch.setattr(cycle.pack_mod, "DEFAULT_MAX_CONVERSATIONS", 1)
    monkeypatch.setattr(cycle.contract, "validate_document", _crash)
    monkeypatch.setattr(cycle, "_alert", lambda t: None)
    tp.script = [{"out": _doc("P1")}] * 6
    with pytest.raises(RuntimeError):
        await cycle.run_cycle()
    n = len(tp.spawns)
    await cycle.run_cycle()  # même instant : backoff, aucun spawn ni crash
    assert len(tp.spawns) == n


async def test_crash_puis_saine_traitee_et_contrat_valide_remet_a_zero(tp, clock, monkeypatch):
    monkeypatch.setattr(cycle.pack_mod, "build_pack", _queue_build(tp, ["conv-1"]))
    monkeypatch.setattr(cycle, "_alert", lambda t: None)
    real = cycle.contract.validate_document
    mode = {"crash": True}

    def flaky(*a, **k):
        if mode["crash"]:
            raise TypeError("x")
        return real(*a, **k)

    monkeypatch.setattr(cycle.contract, "validate_document", flaky)
    tp.script = [{"out": _doc("P1")}, {"out": _doc("P1")}, {"out": _doc("P2")}]
    with pytest.raises(RuntimeError):
        await cycle.run_cycle()
    assert json.loads((tp.tmp / "cortex-p1-failures.json").read_text())
    mode["crash"] = False
    clock.now += 3 * 3600
    await cycle.run_cycle()
    assert json.loads((tp.tmp / "cortex-p1-failures.json").read_text()) == {}


# ==========================================================================
# Point 2 — date de preuve (messages CITÉS)
# ==========================================================================
T0 = datetime(2026, 11, 8, 12, 0, tzinfo=timezone.utc)  # date de l'incumbent
VIEUX = T0 - timedelta(days=60)
RECENT = T0 + timedelta(days=2)


async def _run(inc, msg_dates, message_ids=(1,)):
    api = _ApiTags(inc)
    meta = {"conversation_id": "id1", "max_id": 5, "source_type": "x", "msg_dates": msg_dates}
    doc = {"conversations": [_conv(_atom(value="nouvelle valeur", tags=["curator", "doctrine"],
                                         message_ids=list(message_ids)))]}
    totals, _ = await dispose.dispose_document(
        _Db(), doc, {"conv-1": meta}, run_ref=SLOT, valid_scopes=frozenset({"arac"}), api=api)
    return api, totals


async def test_ancienne_tranche_meme_conversation_quarantaine(disp):
    api, totals = await _run(_inc(conv="conv-1", created=T0.isoformat()), {1: VIEUX})
    assert api.supersede_calls == [] and totals["atoms_quarantined"] == 1
    assert disp[0]["proposed"]["quarantine_detail"] == "stale_supersede"


async def test_preuve_ancienne_message_recent_non_cite_quarantaine(disp):
    # le message 2 (récent) est dans la tranche mais l'atome ne cite que le message 1 (ancien)
    api, totals = await _run(_inc(created=T0.isoformat()), {1: VIEUX, 2: RECENT}, message_ids=(1,))
    assert api.supersede_calls == [] and totals["atoms_quarantined"] == 1
    assert disp[0]["proposed"]["quarantine_detail"] == "stale_supersede"


async def test_preuve_reellement_recente_permise_meme_conversation(disp):
    api, totals = await _run(_inc(conv="conv-1", created=T0.isoformat()), {1: VIEUX, 2: RECENT},
                             message_ids=(1, 2))
    assert totals["atoms_superseded"] == 1 and len(api.supersede_calls) == 1


async def test_message_cite_sans_date_quarantaine(disp):
    api, totals = await _run(_inc(created=(T0 - timedelta(days=90)).isoformat()), {2: RECENT}, message_ids=(1,))
    assert api.supersede_calls == [] and disp[0]["proposed"]["quarantine_detail"] == "stale_supersede"


def test_pack_fournit_msg_dates_des_messages_rendus_seulement():
    import inspect
    from agents.cortex import pack
    src = inspect.getsource(pack.build_pack)
    assert '"msg_dates"' in src and '"last_msg_at"' not in src


# ==========================================================================
# Point 2c — ARAC_CORTEX_SUPERSEDE_REVIEW
# ==========================================================================


async def test_flag_review_aucun_supersede_ligne_de_revue_secrets_filtres(disp, monkeypatch):
    monkeypatch.setenv("ARAC_CORTEX_SUPERSEDE_REVIEW", "1")
    inc = _inc(created=(T0 - timedelta(days=90)).isoformat())  # preuve récente : serait permis sans le flag
    api = _ApiTags(inc)
    meta = {"conversation_id": "id1", "max_id": 5, "source_type": "x", "msg_dates": {1: RECENT}}
    doc = {"conversations": [_conv(_atom(value="nouvelle valeur", tags=["curator", "doctrine"]))]}
    totals, _ = await dispose.dispose_document(
        _Db(), doc, {"conv-1": meta}, run_ref=SLOT, valid_scopes=frozenset({"arac"}), api=api)
    assert api.supersede_calls == [] and totals["atoms_superseded"] == 0 and totals["atoms_quarantined"] == 1
    assert disp[0]["reason"] == "atom_quarantine"
    assert disp[0]["proposed"]["quarantine_detail"] == "supersede_review"
    assert disp[0]["proposed"]["value"] == "nouvelle valeur"  # valeur proposée conservée


async def test_flag_review_secret_jamais_dans_la_ligne(monkeypatch):
    """Le vrai `insert_review_row` masque les secrets de la valeur proposée (filtre actif)."""
    from agents.cortex import review_queue
    monkeypatch.setenv("ARAC_CORTEX_SECRET_FILTER", "1")
    secret = "sk-ant-api03-" + "A1b2C3d4E5f6G7h8I9j0" * 3
    sanit = review_queue._sanitize({"value": f"clé {secret}", "quarantine_detail": "supersede_review"})
    assert secret not in json.dumps(sanit)


async def test_flag_review_confirmation_identique_et_creation_restent_appliquees(disp, monkeypatch):
    monkeypatch.setenv("ARAC_CORTEX_SUPERSEDE_REVIEW", "1")
    inc = _inc(created=T0.isoformat())
    inc["value"] = "Même valeur."
    api = _ApiTags(inc)
    meta = {"conversation_id": "id1", "max_id": 5, "source_type": "x", "msg_dates": {1: RECENT}}
    doc = {"conversations": [_conv(_atom(value="Même valeur.", tags=["curator", "doctrine"]))]}
    totals, _ = await dispose.dispose_document(
        _Db(), doc, {"conv-1": meta}, run_ref=SLOT, valid_scopes=frozenset({"arac"}), api=api)
    assert totals["atoms_confirmed"] == 1 and totals["atoms_quarantined"] == 0 and api.supersede_calls == []


async def test_flag_off_par_defaut_supersede_permis(disp, monkeypatch):
    monkeypatch.delenv("ARAC_CORTEX_SUPERSEDE_REVIEW", raising=False)
    api, totals = await _run(_inc(created=T0.isoformat()), {1: RECENT})
    assert totals["atoms_superseded"] == 1


# ==========================================================================
# date de preuve : UN message cité sans date => preuve inconnue
# ==========================================================================


def test_proof_at_un_message_cite_sans_date_donne_none():
    meta = {"msg_dates": {1: T0, 2: None}}
    assert dispose._proof_at(meta, {"message_ids": [1, 2]}) is None
    assert dispose._proof_at({"msg_dates": {1: T0}}, {"message_ids": [1, 3]}) is None  # message 3 absent de la table
    assert dispose._proof_at({"msg_dates": {1: T0, 2: RECENT}}, {"message_ids": [1, 2]}) == RECENT


async def test_un_message_cite_sans_date_quarantaine_stale_supersede(disp):
    api, totals = await _run(_inc(created=T0.isoformat()), {1: RECENT}, message_ids=(1, 2))
    assert api.supersede_calls == [] and totals["atoms_quarantined"] == 1
    assert disp[0]["proposed"]["quarantine_detail"] == "stale_supersede"


# ==========================================================================
# journal contract_crashed assaini
# ==========================================================================


async def test_journal_contract_crashed_sans_texte_brut_de_l_exception(tp, clock, monkeypatch):
    monkeypatch.setenv("ARAC_CORTEX_SECRET_FILTER", "1")
    monkeypatch.setattr(cycle.pack_mod, "build_pack", _queue_build(tp, ["conv-1"]))
    monkeypatch.setattr(cycle.pack_mod, "DEFAULT_MAX_CONVERSATIONS", 1)

    def _crash_secret(*_a, **_k):
        raise TypeError("code de vérification Stripe Link 123456 inattendu")

    monkeypatch.setattr(cycle.contract, "validate_document", _crash_secret)
    tp.script = [{"out": _doc("P1")}] * 3
    logs = []
    monkeypatch.setattr(cycle, "_log", lambda event, **f: logs.append((event, f)))
    monkeypatch.setattr(cycle, "_alert", lambda *_a, **_k: None)
    with pytest.raises(RuntimeError) as exc:  # exception neutre, `from None`
        await cycle.run_cycle()
    assert "123456" not in str(exc.value) and exc.value.__cause__ is None and exc.value.__suppress_context__
    crashed = [f for e, f in logs if e == "cortex.contract_crashed"]
    assert len(crashed) == 1
    assert "123456" not in json.dumps(crashed[0]) and crashed[0]["error"] == "redacted"


# ==========================================================================
# l'exception qui sort de main() ne porte ni le texte ni la chaîne d'origine
# ==========================================================================


def test_main_traceback_du_crash_contrat_sans_secret(tp, clock, monkeypatch, tmp_path):
    import traceback

    monkeypatch.setenv("ARAC_CORTEX_SECRET_FILTER", "1")
    monkeypatch.setenv("ARAC_BRAIN_RUNTIME_DIR", str(tmp_path))
    monkeypatch.setattr(cycle.pack_mod, "build_pack", _queue_build(tp, ["conv-1"]))
    monkeypatch.setattr(cycle.pack_mod, "DEFAULT_MAX_CONVERSATIONS", 1)

    def _crash_secret(*_a, **_k):
        raise TypeError("code de vérification Stripe Link 123456 inattendu")

    monkeypatch.setattr(cycle.contract, "validate_document", _crash_secret)
    monkeypatch.setattr(cycle.runner_lock, "acquire_lock", lambda *a, **k: {"acquired": True})
    monkeypatch.setattr(cycle.runner_lock, "release_lock", lambda *a, **k: None)
    monkeypatch.setattr(cycle, "_alert", lambda *_a, **_k: None)
    tp.script = [{"out": _doc("P1")}] * 3
    with pytest.raises(Exception) as exc:  # échec toujours visible (code de sortie non nul)
        cycle.main()
    tb = "".join(traceback.format_exception(exc.value))
    assert "123456" not in tb and "inattendu" not in tb and "TypeError: code" not in tb
    assert isinstance(exc.value, RuntimeError)


async def test_otp_groupe_absent_de_l_archive_et_des_textes_libres(tp, monkeypatch):
    monkeypatch.delenv("ARAC_CORTEX_TWO_PASS", raising=False)
    monkeypatch.setenv("ARAC_CORTEX_SECRET_FILTER", "1")
    tp.script = [{"out": _doc("P1", value="Le code de vérification Stripe Link 4821 9073 a expiré.")}]
    await cycle.run_cycle()
    arch = [m for m in FakeRunReceiptLedger.instances[0].marks if "quarantine_output" in m]
    assert arch
    for m in arch:
        assert b"4821" not in m["quarantine_output"] and b"9073" not in m["quarantine_output"]
