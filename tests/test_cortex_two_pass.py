"""Tests du mode DEUX PASSES du cortex (ARAC_CORTEX_TWO_PASS). HERMÉTIQUES : fakes du harnais `test_cortex_cycle`,
aucun subprocess `claude`, aucune DB, aucun réseau, runtime dir en tmp."""

from __future__ import annotations

import json
from datetime import datetime, timezone
from types import SimpleNamespace

import pytest

from agents.cortex import contract, cycle, dispose, review_queue
from agents.cortex import prompt as prompt_mod
from agents.cortex.secret_filter import MASK
from agents.lib import spend_guard as sg
from tests.test_cortex_cycle import (  # noqa: F401  (fixture + fakes du harnais)
    FakeRunReceiptLedger,
    FakeSpendGuard,
    _pm,
    cycle_run_harness,
)

SLOT = "manual@test"
SECRET = "Le code du cadenas est 4821 pour la box."
OK_CLS = {"quota_hit": False, "stop": False, "kind": "ok", "auth_failed": False}


def _doc(summary: str, value: str = "Alice possède une perceuse Dremel 4250.") -> str:
    return json.dumps({
        "contract_version": "cortex-dispose/1", "run_ref": SLOT, "complete": True,
        "conversations": [{
            "conversation_uid": "conv-1", "no_new_knowledge": False,
            "atoms": [{"kind": "note", "scope": "arac", "key": "perceuse-dremel",
                       "value": value, "rationale": None, "confidence_score": 90,
                       "tags": ["curator", "portrait"], "supersede_key_hint": None,
                       "message_ids": [1]}],
            "skips": [{"reason": "noise", "excerpt": SECRET}]}],
        "audit_summary": summary}, ensure_ascii=False)


def _built(n=1):
    uids = ["conv-1"] + [f"conv-{i}" for i in range(2, n + 1)]
    return {
        "pack_meta": [_pm(u, 0, 5) for u in uids],
        "presented": {u: {"conversation_id": f"id-{u}", "max_id": 5,
                          "message_ids": {1}, "source_type": "claude_code"} for u in uids},
        "known_atoms_block": "", "conversations_block": "c",
        "messages_reported": 1, "messages_truncated": 0, "oversized_messages": [],
    }


@pytest.fixture()
def tp(cycle_run_harness, monkeypatch, tmp_path):  # noqa: F811
    """Câblage run_cycle deux passes : build_pack, subprocess scripté, dispose espion."""
    monkeypatch.setenv("ARAC_CORTEX_TWO_PASS", "1")
    monkeypatch.setenv("ARAC_BRAIN_RUNTIME_DIR", str(tmp_path))
    monkeypatch.setattr(cycle, "resolve_slot", lambda now_utc=None: ("manual", SLOT))
    FakeSpendGuard.classify_result = dict(OK_CLS)

    st = SimpleNamespace(builds=[], spawns=[], script=[], dispose=[], harness=cycle_run_harness,
                         tmp=tmp_path, n_convs=1)

    async def fake_build_pack(conn, **kw):
        st.builds.append(kw)
        return _built(st.n_convs)

    async def fake_spawn(prompt, **kw):
        st.spawns.append({"prompt": prompt, **kw})
        r = st.script[len(st.spawns) - 1]
        return {"ok": r.get("exit", 0) == 0, "stdout": r["out"], "stderr": "",
                "exit_code": r.get("exit", 0), "duration_ms": 2000}

    async def fake_dispose(conn, doc, presented, **kw):
        st.dispose.append((doc, kw))
        return dispose.DisposeTotals(), {"conv-1": {"coverage": "covered"}}

    monkeypatch.setattr(cycle.pack_mod, "build_pack", fake_build_pack)
    monkeypatch.setattr(cycle, "run_claude_subprocess", fake_spawn)
    monkeypatch.setattr(cycle.dispose, "dispose_document", fake_dispose)
    return st


def _marks(statut):
    return [m for m in FakeRunReceiptLedger.instances[0].marks if m.get("status") == statut]


def _last_progress():
    done = _marks("done")[-1]
    return json.loads(done["progress"])


# --------------------------------------------------------------------------
# Nominal, comptage, repli
# --------------------------------------------------------------------------
async def test_deux_passes_nominal_budget_pack_items_comptes_une_fois(tp):
    tp.script = [{"out": _doc("P1")}, {"out": _doc("P2")}]
    assert await cycle.run_cycle() == 0
    assert tp.builds == [{"max_conversations": cycle.pack_mod.DEFAULT_MAX_CONVERSATIONS,
                          "budget_tokens": 40_000}]
    assert len(tp.spawns) == 2
    # passe 2 : candidat = stdout brut de la passe 1 ; prompts distincts (A puis B3)
    assert "P1" in tp.spawns[1]["prompt"] and "<candidates>" in tp.spawns[1]["prompt"]
    assert tp.spawns[0]["system_prompt"] != tp.spawns[1]["system_prompt"]
    guard = FakeSpendGuard.instances[0]
    (est1, n1), (est2, n2) = [(t, i) for t, i in guard.record_spawn_calls]
    assert n1 == 1 and n2 == 0, "items comptés UNE seule fois par run"
    assert guard.before_spawn_calls[-1] == (est2, 0)
    assert len(tp.dispose) == 1 and tp.dispose[0][0]["audit_summary"] == "P2"
    assert tp.dispose[0][1]["secret_filter_enabled"] is True
    tr = _last_progress()["_two_pass"]
    assert tr["fallback"] is False and tr["est_tokens_p1"] == est1 and tr["est_tokens_p2"] == est2


async def test_passe1_echec_comportement_actuel_curseurs_intouches(tp):
    tp.script = [{"out": "", "exit": 1}]
    assert await cycle.run_cycle() == 0
    assert len(tp.spawns) == 1 and tp.dispose == []
    assert len(_marks("spawn_failed")) == 1 and _marks("done") == []


async def test_passe1_prose_exit0_quarantaine_comme_flag0_sans_passe2(tp):
    tp.script = [{"out": "Je ne peux pas faire cela."}]
    await cycle.run_cycle()
    assert len(tp.spawns) == 1 and tp.dispose == []
    q = _marks("quarantined")
    assert len(q) == 1 and _marks("spawn_failed") == [], "chemin flag 0 d'une sortie invalide"


async def test_passe1_contrat_invalide_quarantaine_sans_passe2(tp):
    bad = json.loads(_doc("P1"))
    bad["conversations"][0]["atoms"][0]["message_ids"] = [999]
    tp.script = [{"out": json.dumps(bad)}]
    await cycle.run_cycle()
    assert len(tp.spawns) == 1 and tp.dispose == [] and len(_marks("quarantined")) == 1


async def test_prose_passe1_trois_cycles_bisection_pas_trois_spawns_identiques(tp, caplog):
    """Anti-boucle payante : la prose exit 0 est `quarantined` (éligible à la bisection) —
    après 2 quarantaines non attribuables du même pack, le 3e cycle réduit le pack."""
    import logging
    caplog.set_level(logging.INFO)
    tp.n_convs = 2
    tp.script = [{"out": "refus en prose"}] * 3
    rows = []
    for _ in range(2):
        await cycle.run_cycle()
        led = FakeRunReceiptLedger.instances[-1]
        pack = [m for m in led.marks if m.get("status") == "spawning"][-1]["pack"]
        assert [m for m in led.marks if m.get("status") == "quarantined"]
        rows.append((len(rows) + 1, "quarantined", json.loads(pack), None))
    tp.harness.main_conn.cur._rows = list(reversed(rows))
    await cycle.run_cycle()
    assert [b["max_conversations"] for b in tp.builds][:2] == [cycle.pack_mod.DEFAULT_MAX_CONVERSATIONS] * 2
    assert tp.builds[2]["max_conversations"] == 1, "pack bisecté au 3e cycle"
    assert any("cortex.pack_bisected" in r.getMessage() for r in caplog.records)


async def test_passe2_echec_repli_sur_passe1(tp):
    tp.script = [{"out": _doc("P1")}, {"out": "", "exit": 1}]
    await cycle.run_cycle()
    assert tp.dispose[0][0]["audit_summary"] == "P1"
    tr = _last_progress()["_two_pass"]
    assert tr["fallback"] is True and tr["two_pass_fallback"] == "p2_exit_1"
    assert len(_marks("done")) == 1


async def test_passe2_json_invalide_repli_sur_passe1(tp):
    tp.script = [{"out": _doc("P1")}, {"out": "{pas json"}]
    await cycle.run_cycle()
    assert tp.dispose[0][0]["audit_summary"] == "P1"
    assert _last_progress()["_two_pass"]["two_pass_fallback"] == "p2_invalid_contract"


async def test_passe2_contrat_invalide_repli_sur_passe1(tp):
    bad = json.loads(_doc("P2"))
    bad["conversations"][0]["atoms"][0]["message_ids"] = [999]  # hors tranche présentée
    tp.script = [{"out": _doc("P1")}, {"out": json.dumps(bad)}]
    await cycle.run_cycle()
    assert tp.dispose[0][0]["audit_summary"] == "P1"
    assert _last_progress()["_two_pass"]["two_pass_fallback"] == "p2_invalid_contract"


async def test_passe2_quota_repli_et_cooldown(tp):
    tp.script = [{"out": _doc("P1")}, {"out": "", "exit": 1}]
    calls = {"n": 0}
    orig = FakeSpendGuard.classify_output

    def classify(self, **kw):
        calls["n"] += 1
        if calls["n"] == 2:
            return {"quota_hit": True, "stop": True, "kind": "quota", "auth_failed": False}
        return orig(self, **kw)

    FakeSpendGuard.classify_output = classify
    try:
        await cycle.run_cycle()
    finally:
        FakeSpendGuard.classify_output = orig
    assert FakeSpendGuard.instances[0].record_quota_hit_calls == ["two_pass_p2"]
    assert tp.dispose[0][0]["audit_summary"] == "P1"
    assert _last_progress()["_two_pass"]["two_pass_fallback"] == "p2_quota"


# --------------------------------------------------------------------------
# Budget / temps (O1)
# --------------------------------------------------------------------------
async def test_budget_refuse_avant_passe1_aucune_depense(tp):
    FakeSpendGuard.before_spawn_allowed = False
    await cycle.run_cycle()
    assert tp.spawns == [] and FakeSpendGuard.instances[0].record_spawn_calls == []
    assert _marks("skipped")


async def test_garde_pose_la_projection_des_deux_passes(tp):
    tp.script = [{"out": _doc("P1")}, {"out": _doc("P2")}]
    await cycle.run_cycle()
    est1 = FakeSpendGuard.instances[0].record_spawn_calls[0][0]
    gate_est, _items = FakeSpendGuard.instances[0].before_spawn_calls[0]  # le guard public n'a pas d'est_items
    proj2 = est1 + cycle._TWO_PASS_P2_OVERHEAD + cycle._TWO_PASS_CANDIDATE_MAX_TOKENS
    assert gate_est == est1 + proj2


async def test_passe2_refusee_par_le_guard_repli(tp, monkeypatch):
    tp.script = [{"out": _doc("P1")}]
    calls = {"n": 0}

    def before_spawn(self, est, est_items=0):
        calls["n"] += 1
        ok = calls["n"] == 1
        return SimpleNamespace(allowed=ok, code="ok" if ok else "run_tokens_cap", remede="")

    monkeypatch.setattr(FakeSpendGuard, "before_spawn", before_spawn)
    await cycle.run_cycle()
    assert len(tp.spawns) == 1 and tp.dispose[0][0]["audit_summary"] == "P1"
    assert _last_progress()["_two_pass"]["two_pass_fallback"] == "guard:run_tokens_cap"


async def test_temps_restant_inferieur_a_300s_pas_de_passe2(tp, monkeypatch):
    monkeypatch.setenv("ARAC_CORTEX_TWO_PASS_MAX_SEC", "250")
    tp.script = [{"out": _doc("P1")}]
    await cycle.run_cycle()
    assert len(tp.spawns) == 1
    assert tp.spawns[0]["timeout_sec"] <= 250, "timeout passe 1 = min(timeout, budget temps)"
    assert tp.dispose[0][0]["audit_summary"] == "P1"
    assert _last_progress()["_two_pass"]["two_pass_fallback"].startswith("time_remaining_")


async def test_timeouts_par_defaut_700s_passe2_borne_par_le_reste(tp, monkeypatch):
    monkeypatch.delenv("ARAC_CORTEX_TWO_PASS_MAX_SEC", raising=False)
    tp.script = [{"out": _doc("P1")}, {"out": _doc("P2")}]
    await cycle.run_cycle()
    assert tp.spawns[0]["timeout_sec"] == 700 and 300 <= tp.spawns[1]["timeout_sec"] <= 700


async def test_budget_temps_borne_par_le_plafond_runtime_du_guard(tp, monkeypatch):
    """Le total ne dépasse jamais la plus petite de MAX_SEC et ARAC_MAX_AI_RUNTIME_SECONDS."""
    monkeypatch.setenv("ARAC_CORTEX_TWO_PASS_MAX_SEC", "2000")
    monkeypatch.setenv("ARAC_MAX_AI_RUNTIME_SECONDS", "400")
    tp.script = [{"out": _doc("P1")}, {"out": _doc("P2")}]
    await cycle.run_cycle()
    # échéance ABSOLUE  : le temps déjà écoulé depuis l'ouverture du run est retranché
    # (quelques ms) -> au plus 400, jamais au-delà
    assert 395 <= tp.spawns[0]["timeout_sec"] <= 400 and 300 <= tp.spawns[1]["timeout_sec"] <= 400
    monkeypatch.setenv("ARAC_MAX_AI_RUNTIME_SECONDS", "299")
    FakeRunReceiptLedger.instances.clear()
    tp.spawns.clear()
    tp.script = [{"out": _doc("P1")}]
    await cycle.run_cycle()
    assert len(tp.spawns) == 1 and 295 <= tp.spawns[0]["timeout_sec"] <= 299, "reste < 300 s : pas de passe 2"


def test_time_budget_est_le_minimum_des_deux_limites(monkeypatch):
    monkeypatch.delenv("ARAC_CORTEX_TWO_PASS_MAX_SEC", raising=False)
    g = SimpleNamespace(config=SimpleNamespace(max_runtime_sec=900))
    assert cycle._two_pass_time_budget(g) == 700
    g = SimpleNamespace(config=SimpleNamespace(max_runtime_sec=500))
    assert cycle._two_pass_time_budget(g) == 500


def _real_guard(tmp_path, **cfg):
    config = sg.BudgetConfig.from_env({k: str(v) for k, v in cfg.items()})
    return sg.SpendGuard(config, sg.SpendLedger(str(tmp_path / "ledger.json")),
                         kill_switch_path=str(tmp_path / "KILL"))


def test_budget_reel_record_95k_puis_garde_refuse_avant_passe1(tmp_path):
    guard = _real_guard(tmp_path, ARAC_MAX_TOKENS_PER_RUN=150000)
    guard.record_spawn(tokens=95_000, duration_sec=0, items=1)
    gate = cycle._two_pass_gate(guard, 45_000, 1)
    assert gate.allowed is False and gate.code == "run_tokens_cap"


def test_budget_reel_pack_nominal_40k_autorise(tmp_path):
    guard = _real_guard(tmp_path, ARAC_MAX_TOKENS_PER_RUN=150000)
    assert cycle._two_pass_gate(guard, 45_000, 1).allowed is True  # 45 k + 70 k projetés < 150 k


def test_garde_refuse_si_une_seule_place_de_spawn_jour(tmp_path):
    guard = _real_guard(tmp_path, ARAC_MAX_SPAWNS_PER_DAY=5)
    for _ in range(4):
        guard.record_spawn(tokens=10, duration_sec=0)
    gate = cycle._two_pass_gate(guard, 1000, 1)
    assert gate.allowed is False and gate.code == "daily_spawns_exhausted"


def test_pack_passe1_80k_ou_plus_refuse(tmp_path):
    guard = _real_guard(tmp_path, ARAC_MAX_TOKENS_PER_RUN=900000, ARAC_DAILY_AI_BUDGET=9000000)
    for est in (80_000, 95_000):
        gate = cycle._two_pass_gate(guard, est, 1)
        assert gate.allowed is False and gate.code == "two_pass_pack_too_large"
    assert cycle._two_pass_gate(guard, 79_999, 1).allowed is True


def test_defauts_et_env_des_trois_variables(monkeypatch):
    for v in ("ARAC_CORTEX_TWO_PASS_PACK_BUDGET", "ARAC_CORTEX_TWO_PASS_MAX_SEC"):
        monkeypatch.delenv(v, raising=False)
    assert cycle._two_pass_pack_budget() == 40_000 and cycle._two_pass_max_sec() == 700
    monkeypatch.setenv("ARAC_CORTEX_TWO_PASS_PACK_BUDGET", "30000")
    monkeypatch.setenv("ARAC_CORTEX_TWO_PASS_MAX_SEC", "abc")
    assert cycle._two_pass_pack_budget() == 30_000 and cycle._two_pass_max_sec() == 700


# --------------------------------------------------------------------------
# Flag 0 = comportement actuel
# --------------------------------------------------------------------------
async def test_flag0_une_seule_passe_build_pack_sans_budget_dispose_sans_filtre(tp, monkeypatch):
    monkeypatch.delenv("ARAC_CORTEX_TWO_PASS")
    tp.script = [{"out": _doc("P1")}]
    await cycle.run_cycle()
    assert tp.builds == [{"max_conversations": cycle.pack_mod.DEFAULT_MAX_CONVERSATIONS}]
    assert len(tp.spawns) == 1 and "secret_filter_enabled" not in tp.dispose[0][1]
    assert "_two_pass" not in _last_progress()
    assert tp.spawns[0]["system_prompt"].startswith("Tu es le CORTEX d'ARAC")
    # sortie brute archivée NON masquée en flag 0 (comportement strictement inchangé)
    raw = [m for m in FakeRunReceiptLedger.instances[0].marks if "quarantine_output" in m][0]
    assert b"4821" in raw["quarantine_output"]


# --------------------------------------------------------------------------
# Secrets masqués (O2)
# --------------------------------------------------------------------------
async def test_stdout_archive_et_copie_passe1_masques(tp):
    tp.script = [{"out": _doc("P1", value=SECRET)}, {"out": _doc("P2", value=SECRET)}]
    await cycle.run_cycle()
    arch = [m for m in FakeRunReceiptLedger.instances[0].marks if "quarantine_output" in m]
    assert arch and all(b"4821" not in m["quarantine_output"] for m in arch)
    assert MASK.encode() in arch[-1]["quarantine_output"]
    files = list((tp.tmp / "cortex-pass1").glob("*.json"))
    assert len(files) == 1
    txt = files[0].read_text(encoding="utf-8")
    assert "4821" not in txt and MASK in txt


async def test_quarantaine_contrat_archive_masquee(tp):
    bad = json.loads(_doc("P1", value=SECRET))
    bad["complete"] = "oui"  # contrat invalide, valable pour la passe 1 (JSON extractible)
    tp.script = [{"out": json.dumps(bad)}, {"out": json.dumps(bad)}]
    await cycle.run_cycle()
    q = _marks("quarantined")
    assert q and b"4821" not in q[-1]["quarantine_output"]


async def test_skips_et_audit_summary_masques_avant_dispose(tp):
    tp.script = [{"out": _doc("bilan : code du cadenas 4821")}] * 2
    await cycle.run_cycle()
    doc = tp.dispose[0][0]
    assert "4821" not in doc["audit_summary"]
    assert "4821" not in doc["conversations"][0]["skips"][0]["excerpt"]


def test_mask_doc_free_text_tolere_les_formes_inattendues():
    doc = {"audit_summary": None, "conversations": [None, {"skips": [None, {"excerpt": 5}]}]}
    cycle._mask_doc_free_text(doc)  # ne lève pas


# --------------------------------------------------------------------------
# dispose : secret bloqué, sensible écrit avec tag, atom_quarantine accepté
# --------------------------------------------------------------------------
class _Api:
    def __init__(self):
        self.posted = []

    def get_by_key(self, scope, key):
        return None

    def recall(self, *a, **k):
        return []

    def post_atom(self, payload):
        self.posted.append(payload)
        return 201, {}


class _CursorLib:
    async def advance_cursor(self, db, cid, max_id, *, atoms_generated):
        return None

    async def mark_curation_failed(self, *a, **k):
        return None


class _Db:
    async def commit(self):
        return None


def _conv(*atoms):
    return {"conversation_uid": "conv-1", "atoms": list(atoms), "skips": []}


def _atom(**o):
    a = {"kind": "note", "scope": "arac", "key": "fait-un", "value": "Une perceuse Dremel 4250.",
         "rationale": None, "confidence_score": 90, "tags": ["curator"],
         "supersede_key_hint": None, "message_ids": [1]}
    a.update(o)
    return a


@pytest.fixture()
def disp(monkeypatch):
    rows = []

    async def fake_insert(conn, run_ref, uid, reason, proposed, inc, scope, kind):
        rows.append({"reason": reason, "proposed": proposed, "scope": scope, "kind": kind})

    monkeypatch.setattr(dispose.review_queue, "insert_review_row", fake_insert)
    monkeypatch.setattr(dispose, "curator_lib_v2", _CursorLib())
    return rows


async def _run_dispose(atoms, **kw):
    api = _Api()
    doc = {"conversations": [_conv(*atoms)]}
    presented = {"conv-1": {"conversation_id": "id1", "max_id": 5, "source_type": "x"}}
    totals, progress = await dispose.dispose_document(
        _Db(), doc, presented, run_ref=SLOT, valid_scopes=frozenset({"arac"}), api=api, **kw)
    return api, totals, progress


async def test_secret_bloque_pas_de_post_review_queue_masquee(disp):
    api, totals, progress = await _run_dispose(
        [_atom(value=SECRET), _atom(key="fait-deux")], secret_filter_enabled=True)
    assert [p["key"] for p in api.posted] == ["fait-deux"], "atome suspect NON écrit"
    assert totals["atoms_quarantined"] == 1 and totals["atoms_created"] == 1
    assert progress["conv-1"]["secrets_blocked"] == 1
    assert len(disp) == 1 and disp[0]["reason"] == "atom_quarantine"
    blob = json.dumps(disp[0]["proposed"], ensure_ascii=False)
    # atome suspect = métadonnées + empreintes seulement (jamais de contenu partiellement masqué)
    assert "4821" not in blob and "cadenas" not in blob and MASK not in blob
    assert disp[0]["proposed"]["quarantine_detail"] == "secret_suspect"
    assert disp[0]["proposed"]["secret_patterns"]
    assert not any("sha8" in k for k in disp[0]["proposed"]), "aucune empreinte d'un secret"
    assert disp[0]["proposed"]["atom_index"] == 0 and disp[0]["proposed"]["conversation_uid"] == "conv-1"


async def test_secret_dans_la_cle_ou_les_tags_bloque_aussi(disp):
    api, totals, _ = await _run_dispose(
        [_atom(tags=["curator", "mot de passe : exemple-4821"])], secret_filter_enabled=True)
    assert api.posted == [] and totals["atoms_quarantined"] == 1


async def test_sensible_ecrit_avec_son_tag(disp):
    api, totals, progress = await _run_dispose(
        [_atom(tags=["curator", "portrait", "sensible"],
               value="Camille est née au printemps ; suivi pédiatrique en cours.")],
        secret_filter_enabled=True)
    assert len(api.posted) == 1 and "sensible" in api.posted[0]["tags"]
    assert totals["atoms_created"] == 1 and "secrets_blocked" not in progress["conv-1"]


async def test_filtre_inactif_par_defaut_flag0(disp):
    api, totals, _ = await _run_dispose([_atom(value=SECRET)])
    assert len(api.posted) == 1 and disp == []


def test_atom_quarantine_accepte_par_review_queue():
    assert "atom_quarantine" in review_queue.DROP_REASONS


async def test_review_queue_insert_atom_quarantine_sans_valeur_secrete():
    executed = []

    class Cur:
        async def __aenter__(self):
            return self

        async def __aexit__(self, *a):
            return False

        async def execute(self, sql, params=None):
            executed.append((sql, params))

    class Tx:
        async def __aenter__(self):
            return self

        async def __aexit__(self, *a):
            return False

    class Conn:
        def cursor(self):
            return Cur()

        def transaction(self):
            return Tx()

    masked = dispose.suspect_metadata(_atom(value=SECRET), ["code-acces-num"])
    await review_queue.insert_review_row(Conn(), SLOT, "conv-1", "atom_quarantine",
                                         masked, None, "arac", "note")
    assert executed and "4821" not in json.dumps(executed[0][1], default=str)
    assert "secret_suspect" in json.dumps(executed[0][1], default=str)


# --------------------------------------------------------------------------
# D4 : kind normalisé / D1 : prompts
# --------------------------------------------------------------------------
def _contract_doc(kind):
    return {"contract_version": "cortex-dispose/1", "run_ref": SLOT, "complete": True,
            "conversations": [{"conversation_uid": "conv-1", "skips": [], "atoms": [
                {"kind": kind, "scope": "arac", "key": "pref-un", "value": "v",
                 "rationale": None, "confidence_score": 90, "tags": ["curator"],
                 "supersede_key_hint": None, "message_ids": [1]}]}],
            "audit_summary": "x"}


PRESENTED = {"conv-1": {"max_id": 5, "message_ids": {1}}}


def test_d4_kind_hors_liste_normalise_en_note_flag1(monkeypatch):
    monkeypatch.setenv("ARAC_CORTEX_TWO_PASS", "1")
    out = contract.validate_document(_contract_doc("preference"), expected_run_ref=SLOT,
                                     presented=PRESENTED)
    assert out["conversations"][0]["atoms"][0]["kind"] == "note"


def test_d4_flag0_kind_hors_liste_reste_rejete(monkeypatch):
    monkeypatch.delenv("ARAC_CORTEX_TWO_PASS", raising=False)
    with pytest.raises(contract.ContractError) as exc:
        contract.validate_document(_contract_doc("preference"), expected_run_ref=SLOT,
                                   presented=PRESENTED)
    assert any("kind_forbidden" in e for e in exc.value.errors)


def test_d4_kind_non_chaine_reste_rejete_flag1(monkeypatch):
    monkeypatch.setenv("ARAC_CORTEX_TWO_PASS", "1")
    with pytest.raises(contract.ContractError):
        contract.validate_document(_contract_doc(None), expected_run_ref=SLOT, presented=PRESENTED)


def test_d1_prompts_deux_passes_formatables_et_anciens_intacts():
    kw = dict(run_ref=SLOT, valid_scopes="  - arac")
    assert SLOT in prompt_mod.CORTEX_PASS1_SYSTEM_PROMPT.format(**kw)
    assert SLOT in prompt_mod.CORTEX_PASS2_SYSTEM_PROMPT.format(**kw)
    u1 = prompt_mod.CORTEX_PASS1_USER_TEMPLATE.format(known_atoms_block="K", conversations_block="C")
    assert "<conversations>" in u1 and "K" in u1
    u2 = prompt_mod.CORTEX_PASS2_USER_TEMPLATE.format(
        known_atoms_block="K", conversations_block="C", candidate_document='{"a": 1}')
    assert '<candidates>\n{"a": 1}\n</candidates>' in u2
    assert prompt_mod.CORTEX_SYSTEM_PROMPT.startswith("Tu es le CORTEX d'ARAC")
    assert "{known_atoms_block}" in prompt_mod.CORTEX_USER_TEMPLATE


# --------------------------------------------------------------------------
# Secrets : review_queue partout, masque JSON-sûr, copie passe 1 (0600 + purge)
# --------------------------------------------------------------------------
async def test_policy_skip_sous_seuil_valeur_masquee_dans_toute_row(monkeypatch):
    monkeypatch.setenv("ARAC_CORTEX_TWO_PASS", "1")
    monkeypatch.setattr(dispose, "curator_lib_v2", _CursorLib())
    executed = []

    class Cur:
        async def __aenter__(self):
            return self

        async def __aexit__(self, *a):
            return False

        async def execute(self, sql, params=None):
            executed.append(params)

    class Tx(Cur):
        pass

    class Conn(_Db):
        def cursor(self):
            return Cur()

        def transaction(self):
            return Tx()

    atom = _atom(value="code cadenas 4821", confidence_score=10)  # sous le seuil note (50)
    doc = {"conversations": [_conv(atom)]}
    presented = {"conv-1": {"conversation_id": "id1", "max_id": 5, "source_type": "x"}}
    api = _Api()
    totals, _ = await dispose.dispose_document(
        Conn(), doc, presented, run_ref=SLOT, valid_scopes=frozenset({"arac"}), api=api,
        secret_filter_enabled=True)
    # le contrôle de secret passe AVANT la politique -> quarantaine « secret_suspect »
    # (et non policy_skip), jamais de POST, aucune valeur dans les lignes de revue
    assert totals["atoms_quarantined"] == 1 and api.posted == []
    assert executed and all("4821" not in json.dumps(p, default=str) for p in executed)


def test_review_queue_flag0_inchange(monkeypatch):
    monkeypatch.delenv("ARAC_CORTEX_TWO_PASS", raising=False)
    assert "4821" in review_queue._sanitize({"value": "code cadenas 4821"})["value"]


def test_masque_json_sur_reste_json_valide():
    raw = '{"value": "mot de passe: abc12345","rationale":"r"}'
    out = cycle._archive_text(raw, True)
    parsed = json.loads(out)
    assert "abc12345" not in out and parsed["rationale"] == "r"


def test_masque_json_entoure_de_prose_et_fence():
    raw = 'Voici :\n```json\n{"value": "le code du cadenas est 4821", "k": [1, "x"]}\n```\nfin'
    out = cycle._archive_text(raw, True)
    assert "4821" not in out and out.startswith("Voici :")
    assert json.loads(out[out.index("{"):out.rindex("}") + 1])["k"] == [1, "x"]


def test_masque_non_parseable_ne_traverse_jamais_un_guillemet():
    raw = '{"value": "mot de passe: abc12345","rationale":"r'  # tronqué : JSON non parseable
    out = cycle._archive_text(raw, True)
    assert "abc12345" not in out and '","rationale":"r' in out


def test_masque_flag0_archive_inchangee():
    assert cycle._archive_text('{"v": "code cadenas 4821"}', False) == '{"v": "code cadenas 4821"}'


def test_copie_passe1_0600_et_purge_7_jours(tmp_path, monkeypatch):
    import os
    import time
    monkeypatch.setenv("ARAC_BRAIN_RUNTIME_DIR", str(tmp_path))
    d = tmp_path / "cortex-pass1"
    d.mkdir()
    vieux, recent, autre = d / "vieux.json", d / "recent.json", tmp_path / "hors-dossier.json"
    for f in (vieux, recent, autre):
        f.write_text("x")
    old = time.time() - 8 * 24 * 3600
    os.utime(vieux, (old, old))
    os.utime(autre, (old, old))
    path = cycle._archive_pass1("manual@t:1", _doc("P1", value=SECRET))
    assert not vieux.exists() and recent.exists() and autre.exists(), "purge limitée au dossier"
    assert oct(os.stat(path).st_mode & 0o777) == "0o600"
    assert "4821" not in open(path, encoding="utf-8").read()
