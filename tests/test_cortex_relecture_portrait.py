"""Correctifs issus d'une revue adversariale du mode deux passes et du filtre de secrets — tests HERMÉTIQUES : fakes du harnais
`test_cortex_cycle`, aucune DB, aucun `claude`, aucun réseau, runtime dir en tmp.

Toutes les fixtures sont INVENTÉES (aucune valeur d'accès ni phrase d'un corpus réel).
Points couverts : 2 (contrôle structurel), 3 (PEM, métadonnées + empreintes), 4 (alias de kind),
5 (tags), 6 (échéances absolues), 7 (rejeu), 8 (backoff persistant), 10 (filtre découplé)."""

from __future__ import annotations

import asyncio
import json
import logging
from types import SimpleNamespace

import httpx
import pytest

from agents.cortex import atoms_client, contract, cycle, dispose, policy, review_queue
from agents.cortex import secret_filter as sf
from agents.lib import claude_cli
from tests.test_cortex_cycle import (  # noqa: F401  (fixture + fakes du harnais)
    FakeRunReceiptLedger,
    FakeSpendGuard,
    _pm,
    cycle_run_harness,
)
from tests.test_cortex_two_pass import (  # noqa: F401
    OK_CLS,
    SLOT,
    _Api,
    _atom,
    _conv,
    _CursorLib,
    _Db,
    _doc,
    _built,
    disp,
    tp,
)

CODE = "4821"  # code d'accès INVENTÉ
PEM_BODY = "MIIEvQIBADANBgkqhkiG9w0BAQEFAASC"
PEM_FULL = f"-----BEGIN PRIVATE KEY-----\n{PEM_BODY}\nabcdEFGH1234\n-----END PRIVATE KEY-----"
PEM_CUT = f"-----BEGIN RSA PRIVATE KEY-----\n{PEM_BODY}\nabcdEFGH1234"


async def _run_dispose(atoms, **kw):
    api = kw.pop("api", None) or _Api()
    doc = {"conversations": [_conv(*atoms)]}
    presented = {"conv-1": {"conversation_id": "id1", "max_id": 5, "source_type": "x"}}
    totals, progress = await dispose.dispose_document(
        _Db(), doc, presented, run_ref=SLOT, valid_scopes=frozenset({"arac"}), api=api, **kw)
    return api, totals, progress


# ==========================================================================
# Point 2 — contrôle STRUCTUREL de l'atome (contexte dans une facette, valeur dans une autre)
# ==========================================================================
def test_detect_atom_relie_cle_et_valeur():
    assert sf.detect({"code-porte": 1}) == []  # non-atome : rien
    assert sf.detect_atom({"key": "code-porte", "value": CODE})  # zéro détection champ par champ avant ce correctif
    assert sf.detect(CODE) == [] and sf.detect("code-porte") == []


def test_detect_atom_relie_tags_et_rationale_a_la_valeur():
    assert sf.detect_atom({"key": "fait-un", "value": CODE, "tags": ["curator", "code porte"]})
    assert sf.detect_atom({"key": "fait-un", "value": CODE, "rationale": "Le code d'accès de la porte"})


def test_detect_atom_ignore_les_identifiants_de_provenance():
    """uid / message_ids ne sont pas des champs texte lus : jamais pris pour des codes."""
    atom = {"key": "perceuse-dremel", "value": "Une perceuse Dremel 4250.", "rationale": None,
            "tags": ["curator"], "message_ids": [4035386, 4035388], "conversation_uid": "12345678"}
    assert sf.detect_atom(atom) == []


def test_detect_atom_faux_positifs_cle_neutre():
    assert sf.detect_atom({"key": "code-postal-client", "value": "71700"}) == []
    assert sf.detect_atom({"key": "prix-piscine", "value": "4919 euros"}) == []


async def test_secret_reparti_cle_valeur_zero_post_supersede_recall(disp):
    class Api(_Api):
        calls = []

        def recall(self, *a, **k):
            self.calls.append("recall")
            return []

        def supersede(self, *a, **k):
            self.calls.append("supersede")
            return 200, {}

        def confirm_unchanged(self, *a, **k):
            self.calls.append("confirm")

    api = Api()
    _, totals, progress = await _run_dispose(
        [_atom(key="code-porte", value=CODE, supersede_key_hint="autre-cle")],
        api=api, secret_filter_enabled=True)
    assert api.posted == [] and Api.calls == [], "aucun POST, supersede, confirm ni recall"
    assert totals["atoms_quarantined"] == 1 and progress["conv-1"]["secrets_blocked"] == 1
    blob = json.dumps({"rows": disp, "progress": progress}, ensure_ascii=False)
    assert CODE not in blob and "code-porte" not in blob, "aucune valeur ni clé persistée"


async def test_secret_sous_le_seuil_pas_de_cle_dans_dispositions(disp):
    """Clé secrète + atome sous le seuil de politique : ni `dispositions` ni la revue ne la gardent."""
    _, totals, progress = await _run_dispose(
        [_atom(key="code-porte-garage", value=f"Le code est {CODE}", confidence_score=10)],
        secret_filter_enabled=True)
    assert totals["atoms_policy_skips"] == 0 and totals["atoms_quarantined"] == 1
    blob = json.dumps({"rows": disp, "progress": progress}, ensure_ascii=False)
    assert CODE not in blob and "garage" not in blob
    assert progress["conv-1"]["dispositions"][0] == {
        "atom_index": 0, "disposition": "quarantined:secret_suspect"}


async def test_message_ids_numeriques_ne_bloquent_pas(disp):
    api, totals, _ = await _run_dispose(
        [_atom(message_ids=[4035386, 4035388, 12345678])], secret_filter_enabled=True)
    assert len(api.posted) == 1 and totals["atoms_created"] == 1


def test_archive_atome_reparti_reduit_a_metadonnees_et_empreintes():
    raw = json.dumps({"conversations": [{"conversation_uid": "conv-1", "atoms": [
        {"kind": "note", "scope": "arac", "key": "code-porte", "value": CODE,
         "confidence_score": 90, "tags": ["curator"], "message_ids": [1]},
        {"kind": "note", "scope": "arac", "key": "perceuse-dremel", "value": "Dremel 4250.",
         "confidence_score": 90, "tags": ["curator"], "message_ids": [1]}]}]})
    out = cycle._archive_text(raw, True)
    assert CODE not in out and "code-porte" not in out
    atoms = json.loads(out)["conversations"][0]["atoms"]
    assert atoms[0]["redacted"] is True and atoms[0]["atom_index"] == 0
    assert "conversation_uid" not in atoms[0] and atoms[0]["conversation_index"] == 0
    assert not any("sha8" in k for k in atoms[0]), "aucune empreinte d'un atome secret"
    assert atoms[1]["key"] == "perceuse-dremel", "atome sain intact"


def test_archive_non_parseable_masque_a_travers_la_structure():
    raw = '{"key": "code-porte", "value": "4821", "rationale":"r'  # tronqué
    out = cycle._archive_text(raw, True)
    assert CODE not in out and '"rationale":"r' in out


# ==========================================================================
# Point 3 — PEM en bloc entier ; suspect = métadonnées + empreintes partout
# ==========================================================================
@pytest.mark.parametrize("pem", [PEM_FULL, PEM_CUT])
def test_pem_masque_en_bloc_entier(pem):
    out = sf.mask(f"voici la clé : {pem}")
    assert PEM_BODY not in out and "abcdEFGH1234" not in out and "BEGIN" not in out
    assert out.startswith("voici la clé : ")


def test_pem_dans_json_archive_sans_corps():
    raw = json.dumps({"audit_summary": "ok", "k": PEM_FULL})
    out = cycle._archive_text(raw, True)
    assert PEM_BODY not in out and json.loads(out)["audit_summary"] == "ok"
    raw_cut = '{"audit_summary": "x", "k": "' + PEM_CUT.replace("\n", "\\n")  # JSON tronqué
    assert PEM_BODY not in cycle._archive_text(raw_cut, True)


async def test_pem_atome_bloque_et_aucune_trace_dans_revue_ni_progress(disp):
    _, totals, progress = await _run_dispose(
        [_atom(value=PEM_FULL, key="cle-privee-serveur")], secret_filter_enabled=True)
    assert totals["atoms_quarantined"] == 1
    blob = json.dumps({"rows": disp, "progress": progress})
    assert PEM_BODY not in blob and "cle-privee" not in blob and "pem" in blob


async def test_atome_suspect_aucun_secret_dans_les_journaux(disp, caplog):
    caplog.set_level(logging.INFO)
    await _run_dispose([_atom(value=PEM_CUT, key="cle-privee-serveur")], secret_filter_enabled=True)
    assert PEM_BODY not in caplog.text and "cle-privee" not in caplog.text


async def test_quarantaine_contrat_archive_atome_suspect_sans_contenu(tp):
    bad = json.loads(_doc("P1", value=f"Le code du cadenas est {CODE}."))
    bad["complete"] = "oui"
    tp.script = [{"out": json.dumps(bad)}, {"out": json.dumps(bad)}]
    await cycle.run_cycle()
    q = [m for m in FakeRunReceiptLedger.instances[0].marks if m.get("status") == "quarantined"]
    assert q and CODE.encode() not in q[-1]["quarantine_output"]
    assert b"perceuse-dremel" not in q[-1]["quarantine_output"], "atome suspect réduit à ses métadonnées"


def test_erreurs_de_contrat_sans_secret(tp):
    msgs = cycle._safe_errors([f"atoms[0].x:'mot de passe : abc12345'", "ok.simple"], True)
    assert "abc12345" not in json.dumps(msgs) and msgs[1] == "ok.simple"
    assert cycle._safe_errors(["mot de passe : abc12345"], False) == ["mot de passe : abc12345"]


# ==========================================================================
# Point 4 — contract : seul alias autorisé `preference` -> `note`
# ==========================================================================
def _kdoc(kind):
    return {"contract_version": "cortex-dispose/1", "run_ref": SLOT, "complete": True,
            "conversations": [{"conversation_uid": "conv-1", "skips": [], "atoms": [
                {"kind": kind, "scope": "arac", "key": "pref-un", "value": "v", "rationale": None,
                 "confidence_score": 90, "tags": ["curator"], "supersede_key_hint": None,
                 "message_ids": [1]}]}], "audit_summary": "x"}


_PRES = {"conv-1": {"max_id": 5, "message_ids": {1}}}


def test_kind_alias_preference_autorise_journal_sans_kind_brut(monkeypatch, caplog):
    monkeypatch.setenv("ARAC_CORTEX_TWO_PASS", "1")
    caplog.set_level(logging.INFO)
    out = contract.validate_document(_kdoc("preference"), expected_run_ref=SLOT, presented=_PRES)
    assert out["conversations"][0]["atoms"][0]["kind"] == "note"
    line = [r.getMessage() for r in caplog.records if "kind_normalized" in r.getMessage()][0]
    assert "raw_sha8" in line and '"raw"' not in line and "preference" not in line.replace("kind_normalized", "")


@pytest.mark.parametrize("kind", ["agent_message", "validation", "delivery", "prefrence", "Preference", ""])
def test_kinds_reserves_ou_faute_de_frappe_rejetes_flag_deux_passes(monkeypatch, kind):
    monkeypatch.setenv("ARAC_CORTEX_TWO_PASS", "1")
    with pytest.raises(contract.ContractError) as exc:
        contract.validate_document(_kdoc(kind), expected_run_ref=SLOT, presented=_PRES)
    assert any("kind_forbidden" in e for e in exc.value.errors)


def test_kind_chaine_arbitraire_avec_secret_ni_dans_erreurs_ni_dans_journal(monkeypatch, caplog):
    monkeypatch.setenv("ARAC_CORTEX_TWO_PASS", "1")
    caplog.set_level(logging.INFO)
    secret_kind = "mot de passe : abc12345"
    with pytest.raises(contract.ContractError) as exc:
        contract.validate_document(_kdoc(secret_kind), expected_run_ref=SLOT, presented=_PRES)
    assert "abc12345" not in json.dumps(exc.value.errors) and "abc12345" not in caplog.text
    assert any("kind_forbidden:<redacted>" in e for e in exc.value.errors)


# ==========================================================================
# Point 5 — tags : union maîtrisée au remplacement / à la confirmation
# ==========================================================================
def test_merge_tags_preserve_existant_et_ajoute_sensible():
    assert policy.merge_tags(["pierre-angulaire", "doctrine"], ["curator", "sensible"]) == \
        ["pierre-angulaire", "doctrine", "sensible"]
    assert policy.merge_tags(["a"], ["curator"]) == ["a"], "curator n'est pas ajouté"
    assert policy.merge_tags(None, ["curator", "x"]) == ["x"]


def test_merge_tags_respecte_la_limite_et_donne_priorite_aux_proteges():
    full = [f"t{i}" for i in range(8)]
    assert policy.merge_tags(full, ["autre"]) == full, "plein : tag ordinaire non ajouté"
    out = policy.merge_tags(full, ["sensible"])
    assert "sensible" in out and len(out) == 8 and out[:7] == full[:7], "sensible évince le dernier ordinaire"
    pa = ["pierre-angulaire"] + [f"t{i}" for i in range(7)]
    out = policy.merge_tags(pa, ["sensible"])
    assert "pierre-angulaire" in out and "sensible" in out and len(out) == 8
    over = [f"t{i}" for i in range(10)]
    assert policy.merge_tags(over, ["x"]) == over, "jamais de rognage de l'existant"


class _ApiTags:
    def __init__(self, incumbent):
        self.incumbent = incumbent
        self.supersede_calls = []
        self.confirm_calls = []
        self.posted = []

    def get_by_key(self, scope, key):
        return self.incumbent

    def recall(self, *a, **k):
        return []

    def post_atom(self, payload):
        return 409, {}

    def supersede(self, iid, **kw):
        self.supersede_calls.append(kw)
        return 200, {}

    def confirm_unchanged(self, incumbent, **kw):
        self.confirm_calls.append(kw)
        return 200, {}


def _incumbent(tags, value="ancienne valeur"):
    return {"id": "11111111-1111-1111-1111-111111111111", "kind": "note", "key": "fait-un",
            "scope": "arac", "value": value, "tags": tags, "confidence_score": 60,
            "source_ref": {}}


async def test_supersede_ancien_non_sensible_remplace_par_valeur_sensible(disp):
    api = _ApiTags(_incumbent(["pierre-angulaire", "doctrine"]))
    _, totals, _ = await _run_dispose(
        [_atom(value="nouvelle valeur", tags=["curator", "sensible"])], api=api)
    assert totals["atoms_superseded"] == 1
    assert api.supersede_calls[0]["new_tags"] == ["pierre-angulaire", "doctrine", "sensible"]


async def test_supersede_sans_nouveau_tag_herite(disp):
    api = _ApiTags(_incumbent(["doctrine"]))
    await _run_dispose([_atom(value="nouvelle valeur", tags=["curator", "doctrine"])], api=api)
    assert "new_tags" not in api.supersede_calls[0], "union == existant : héritage côté API"


async def test_confirmation_valeur_inchangee_ajoute_sensible(disp):
    api = _ApiTags(_incumbent(["doctrine"], value="Une perceuse Dremel 4250."))
    _, totals, _ = await _run_dispose([_atom(tags=["curator", "sensible"])], api=api)
    assert totals["atoms_confirmed"] == 1
    assert api.confirm_calls == [{"tags": ["doctrine", "sensible"]}]


async def test_confirmation_sans_nouveau_tag_ne_touche_pas_aux_tags(disp):
    api = _ApiTags(_incumbent(["doctrine"], value="Une perceuse Dremel 4250."))
    await _run_dispose([_atom(tags=["curator"])], api=api)
    assert api.confirm_calls == [{}]


def test_client_http_transmet_new_tags_et_tags(monkeypatch):
    seen = []

    def handler(request):
        seen.append((request.method, request.url.path, json.loads(request.content)))
        return httpx.Response(200, json={})

    monkeypatch.setattr(atoms_client, "_client",
                        lambda: httpx.Client(base_url="http://t", transport=httpx.MockTransport(handler)))
    atoms_client.supersede("abc", new_value="v", new_rationale=None, new_confidence_score=80,
                           new_node_id="n", new_source_ref={}, new_tags=["a", "sensible"])
    atoms_client.supersede("abc", new_value="v", new_rationale=None, new_confidence_score=80,
                           new_node_id="n", new_source_ref={})
    atoms_client.confirm_unchanged({"id": "abc", "source_ref": {}}, tags=["a", "sensible"])
    atoms_client.confirm_unchanged({"id": "abc", "source_ref": {}})
    assert seen[0][2]["new_tags"] == ["a", "sensible"] and "new_tags" not in seen[1][2]
    assert seen[2][0] == "PATCH" and seen[2][2]["tags"] == ["a", "sensible"] and "tags" not in seen[3][2]


# ==========================================================================
# Point 6 — échéances ABSOLUES
# ==========================================================================
class FakeTime:
    """Horloge simulée : `cycle.time` remplacé ; monotonic = `now`, time = epoch + `now`."""

    EPOCH = 1_800_000_000.0

    def __init__(self):
        self.now = 0.0

    def monotonic(self):
        return self.now

    def time(self):
        return self.EPOCH + self.now

    def sleep(self, s):
        self.now += s


@pytest.fixture()
def clock(monkeypatch):
    ft = FakeTime()
    monkeypatch.setattr(cycle, "time", ft)
    return ft


def test_run_deadline_est_le_minimum_des_deux_echeances(monkeypatch):
    for v in ("ARAC_CORTEX_START_TIMEOUT_SEC", "ARAC_CORTEX_DISPOSE_MARGIN_SEC"):
        monkeypatch.delenv(v, raising=False)
    g = SimpleNamespace(config=SimpleNamespace(max_runtime_sec=900))
    assert cycle._run_deadline(0.0, 0.0, g) == 900            # guard : 900 < 1200 - 180
    assert cycle._run_deadline(0.0, 500.0, g) == 1020         # systemd : 1200 - 180 < 500 + 900
    monkeypatch.setenv("ARAC_CORTEX_DISPOSE_MARGIN_SEC", "10")
    assert cycle._run_deadline(0.0, 500.0, g) == 1020, "marge jamais < 180 s"


def _scripted_spawn(tp, clock, durations):
    async def fake_spawn(prompt, **kw):
        n = len(tp.spawns)
        tp.spawns.append({"prompt": prompt, "t_start": clock.now, **kw})
        clock.now += durations[n]
        r = tp.script[n]
        return {"ok": r.get("exit", 0) == 0, "stdout": r["out"], "stderr": "",
                "exit_code": r.get("exit", 0), "duration_ms": 2000}

    return fake_spawn


def _assert_no_spawn_past_deadline(tp, t_open, systemd_deadline=1200 - 180, cap=900):
    deadline = min(systemd_deadline, t_open + cap)
    for sp in tp.spawns:
        assert sp["t_start"] + sp["timeout_sec"] <= deadline + 1e-6, (sp["t_start"], sp["timeout_sec"])


async def test_preparation_longue_aucun_spawn(tp, clock, monkeypatch):
    async def slow_paid_ai_flag(conn):
        clock.now += 1000  # préparation avant P1 : 1000 s déjà consommées
        return True

    monkeypatch.setattr(cycle.paid_ai_flag, "read_paid_ai_enabled_async", slow_paid_ai_flag)
    tp.script = [{"out": _doc("P1")}]
    assert await cycle.run_cycle() == 0
    assert tp.spawns == [] and FakeSpendGuard.instances[0].record_spawn_calls == []
    sk = [m for m in FakeRunReceiptLedger.instances[0].marks if m.get("status") == "skipped"]
    assert sk and sk[-1]["skip_reason"] == "run_timeout"


async def test_pack_lent_p1_recoit_le_reste_reel_pas_le_plafond_configure(tp, clock, monkeypatch):
    async def slow_build(conn, **kw):
        tp.builds.append(kw)
        clock.now += 750
        return _built(1)

    monkeypatch.setattr(cycle.pack_mod, "build_pack", slow_build)
    tp.script = [{"out": _doc("P1")}]
    monkeypatch.setattr(cycle, "run_claude_subprocess", _scripted_spawn(tp, clock, [100]))
    await cycle.run_cycle()
    assert len(tp.spawns) == 1
    assert tp.spawns[0]["timeout_sec"] <= 150, "reste 900 - 750 s, pas 700/900 configurés"
    _assert_no_spawn_past_deadline(tp, t_open=0.0)


async def test_p1_lente_pas_de_passe2_et_repli(tp, clock, monkeypatch):
    tp.script = [{"out": _doc("P1")}, {"out": _doc("P2")}]
    monkeypatch.setattr(cycle, "run_claude_subprocess", _scripted_spawn(tp, clock, [650, 10]))
    await cycle.run_cycle()
    assert len(tp.spawns) == 1, "il reste 250 s avant l'échéance : pas de passe 2"
    assert json.loads([m for m in FakeRunReceiptLedger.instances[0].marks
                       if m.get("status") == "done"][-1]["progress"])["_two_pass"]["two_pass_fallback"] \
        .startswith("time_remaining_")
    _assert_no_spawn_past_deadline(tp, t_open=0.0)


async def test_archive_lente_p2_borne_par_le_reste(tp, clock, monkeypatch):
    real_archive = cycle._archive_pass1

    def slow_archive(slot_key, stdout1):
        clock.now += 250
        return real_archive(slot_key, stdout1)

    monkeypatch.setattr(cycle, "_archive_pass1", slow_archive)
    monkeypatch.setenv("ARAC_CORTEX_TWO_PASS_MAX_SEC", "2000")
    tp.script = [{"out": _doc("P1")}, {"out": _doc("P2")}]
    monkeypatch.setattr(cycle, "run_claude_subprocess", _scripted_spawn(tp, clock, [100, 10]))
    await cycle.run_cycle()
    assert len(tp.spawns) == 2
    assert tp.spawns[1]["timeout_sec"] <= 900 - 350
    _assert_no_spawn_past_deadline(tp, t_open=0.0)


# ==========================================================================
# le client claude transmet --no-session-persistence (extra_args)
# ==========================================================================
async def test_claude_cli_extra_args_dans_la_commande(monkeypatch):
    cmds = []

    async def fake_exec(*cmd, **kw):
        cmds.append(list(cmd))
        raise OSError("stop")

    monkeypatch.setattr(claude_cli, "resolve_claude_bin", lambda: "/x/claude")
    monkeypatch.setattr(asyncio, "create_subprocess_exec", fake_exec)
    await claude_cli.run_claude_subprocess("p", no_tools=True, extra_args=("--no-session-persistence",))
    await claude_cli.run_claude_subprocess("p", no_tools=True)
    assert "--no-session-persistence" in cmds[0] and "--no-session-persistence" not in cmds[1]


# ==========================================================================
# Point 8 — backoff persistant par signature de pack
# ==========================================================================
def _state_file(tmp_path):
    return tmp_path / "cortex-p1-failures.json"


async def test_echec_p1_meme_pack_pas_de_respawn_immediat(tp, clock):
    tp.script = [{"out": "", "exit": 1}] * 5
    await cycle.run_cycle()
    assert len(tp.spawns) == 1 and _state_file(tp.tmp).exists()
    await cycle.run_cycle()  # même instant : backoff
    assert len(tp.spawns) == 1, "le pack en échec n'est pas repayé"
    assert [m for m in FakeRunReceiptLedger.instances[-1].marks
            if m.get("skip_reason") == "p1_pack_backoff"]


async def test_multi_cycles_parking_apres_n_echecs_puis_reprise_apres_ttl(tp, clock):
    tp.script = [{"out": "", "exit": 1}] * 10
    for i in range(3):  # 3 échecs (backoff exponentiel respecté entre deux essais)
        await cycle.run_cycle()
        assert len(tp.spawns) == i + 1
        clock.now += 3 * 3600
    assert json.loads(_state_file(tp.tmp).read_text())[cycle._pack_signature(_built(1)["pack_meta"])]["count"] == 3
    await cycle.run_cycle()  # parké : même après 3 h
    assert len(tp.spawns) == 3
    assert [m for m in FakeRunReceiptLedger.instances[-1].marks if m.get("skip_reason") == "p1_pack_parked"]
    clock.now += 25 * 3600  # TTL écoulé : un essai de reprise
    await cycle.run_cycle()
    assert len(tp.spawns) == 4
    # sans perte de données : aucune disposition, curseurs intouchés
    assert tp.dispose == []


async def test_pack_bloque_est_reduit_pour_faire_avancer_le_reste(tp, clock, monkeypatch):
    async def honoring_build(conn, **kw):
        tp.builds.append(kw)
        return _built(min(2, kw["max_conversations"]))

    monkeypatch.setattr(cycle.pack_mod, "build_pack", honoring_build)
    tp.script = [{"out": "", "exit": 1}, {"out": "", "exit": 1}]
    await cycle.run_cycle()                    # échec du pack à 2 conversations
    assert len(tp.spawns) == 1
    await cycle.run_cycle()                    # bloqué -> reconstruit à 1 conversation, spawn de ce pack réduit
    assert len(tp.spawns) == 2
    assert [b["max_conversations"] for b in tp.builds][-1] == 1
    assert tp.dispose == []


async def test_succes_p1_remet_le_compteur_a_zero(tp, clock):
    tp.script = [{"out": "", "exit": 1}, {"out": _doc("P1")}, {"out": _doc("P2")}]
    await cycle.run_cycle()
    clock.now += 3 * 3600
    await cycle.run_cycle()
    assert json.loads(_state_file(tp.tmp).read_text()) == {}


async def test_quota_ou_auth_ne_comptent_pas_comme_echec_de_pack(tp, clock):
    FakeSpendGuard.classify_result = {"quota_hit": True, "stop": True, "kind": "quota", "auth_failed": False}
    tp.script = [{"out": "", "exit": 1}]
    await cycle.run_cycle()
    assert not _state_file(tp.tmp).exists()


# ==========================================================================
# Point 10 — filtre de secrets découplé du mode deux passes
# ==========================================================================
async def test_une_passe_plus_filtre_archives_assainies_et_dispose_filtre(tp, monkeypatch):
    monkeypatch.delenv("ARAC_CORTEX_TWO_PASS")
    monkeypatch.setenv("ARAC_CORTEX_SECRET_FILTER", "1")
    secret = f"Le code du cadenas est {CODE} pour la box."
    tp.script = [{"out": _doc("P1", value=secret)}]
    await cycle.run_cycle()
    assert len(tp.spawns) == 1 and tp.spawns[0]["system_prompt"].startswith("Tu es le CORTEX d'ARAC")
    assert tp.dispose[0][1]["secret_filter_enabled"] is True
    arch = [m for m in FakeRunReceiptLedger.instances[0].marks if "quarantine_output" in m]
    assert arch and all(CODE.encode() not in m["quarantine_output"] for m in arch)
    assert "_two_pass" not in json.loads([m for m in FakeRunReceiptLedger.instances[0].marks
                                          if m.get("status") == "done"][-1]["progress"])


async def test_une_passe_filtre_bloque_vraiment_les_secrets_dispose(disp, monkeypatch):
    monkeypatch.delenv("ARAC_CORTEX_TWO_PASS", raising=False)
    monkeypatch.setenv("ARAC_CORTEX_SECRET_FILTER", "1")
    assert review_queue.secret_filter_enabled() is True
    api, totals, progress = await _run_dispose(
        [_atom(key="code-porte", value=CODE)], secret_filter_enabled=review_queue.secret_filter_enabled())
    assert api.posted == [] and progress["conv-1"]["secrets_blocked"] == 1
    assert CODE not in json.dumps(review_queue._sanitize({"value": f"code cadenas {CODE}"}))


def test_filtre_defaut_inactif_sans_flag(monkeypatch):
    monkeypatch.delenv("ARAC_CORTEX_TWO_PASS", raising=False)
    monkeypatch.delenv("ARAC_CORTEX_SECRET_FILTER", raising=False)
    assert review_queue.secret_filter_enabled() is False
    monkeypatch.setenv("ARAC_CORTEX_TWO_PASS", "1")
    assert review_queue.secret_filter_enabled() is True


async def test_pack_bloque_non_reductible_est_saute_sans_boucle(tp, clock):
    """build_pack qui ignore la réduction (pack inchangé) : saut propre, jamais de boucle infinie."""
    tp.n_convs = 2
    tp.script = [{"out": "", "exit": 1}]
    await cycle.run_cycle()
    await cycle.run_cycle()
    assert len(tp.spawns) == 1


# ==========================================================================
# la clé normalisée ne fuit pas dans le journal de normalisation
# ==========================================================================
def test_cle_normalisee_avec_secret_ni_brute_ni_normalisee_dans_le_journal(caplog):
    caplog.set_level(logging.INFO)
    doc = _kdoc("note")
    doc["conversations"][0]["atoms"][0]["key"] = f"Code Porte {CODE}"  # normalisable : code-porte-4821
    out = contract.validate_document(doc, expected_run_ref=SLOT, presented=_PRES)
    assert out["conversations"][0]["atoms"][0]["key"] == f"code-porte-{CODE}"
    lines = [r.getMessage() for r in caplog.records if "key_normalized" in r.getMessage()]
    assert lines and all(CODE not in ln and "Porte" not in ln and "porte" not in ln for ln in lines)
    assert CODE not in caplog.text
    assert "raw_sha8" in lines[0]  # le journal public ne porte que des empreintes


# ==========================================================================
# aucune empreinte (même courte) d'un secret : un code de 4 chiffres se retrouve par hash
# ==========================================================================
def _all_sha8_of(value):
    import hashlib
    return hashlib.sha256(value.encode()).hexdigest()


async def test_aucune_empreinte_verifiable_du_secret_revue_archive_journaux(disp, caplog):
    caplog.set_level(logging.INFO)
    atom = _atom(key="code-porte", value=CODE, rationale=f"code {CODE}")
    _, _, progress = await _run_dispose([atom], secret_filter_enabled=True)
    raw = json.dumps({"conversations": [{"conversation_uid": "conv-1", "atoms": [atom]}]})
    archive = cycle._archive_text(raw, True)
    blob = json.dumps({"rows": disp, "progress": progress}) + archive + caplog.text
    for secret in (CODE, "code-porte", f"code {CODE}"):
        digest = _all_sha8_of(secret)
        assert digest[:8] not in blob and digest[:16] not in blob
    assert "sha8" not in json.dumps(disp) + json.dumps(progress) + archive


def test_erreurs_de_contrat_sans_empreinte_du_secret():
    msgs = cycle._safe_errors(["x:'mot de passe : abc12345'"], True)
    assert msgs == ["redacted"]
    sk = "mot de passe : abc12345"
    assert contract._diag_repr(sk) == "<redacted>"


# ==========================================================================
# contexte d'accès reconnu n'importe où dans une facette de clé
# ==========================================================================
@pytest.mark.parametrize("key,value", [
    ("cadenas-garage", CODE), ("wifi-maison", "tournesol"), ("alarme-garage-nord", CODE),
    ("interphone-immeuble-bleu", "73915"),
])
def test_detect_atom_contexte_n_importe_ou_dans_la_cle(key, value):
    assert sf.detect_atom({"key": key, "value": value}), (key, value)


@pytest.mark.parametrize("key,value", [
    ("cadenas-garage-dimensions", "40 mm"), ("cadenas-garage", "acier trempé, 40 mm"),
    ("cadenas-garage-reference", "REF 123456"), ("cadenas-garage-modele", "modèle 4250"),
    ("wifi-maison-debit", "5 GHz"),
])
def test_detect_atom_dimensions_et_references_restent_admissibles(key, value):
    assert sf.detect_atom({"key": key, "value": value}) == [], (key, value)


@pytest.mark.parametrize("key,value", [("cadenas-garage", CODE), ("wifi-maison", "tournesol")])
async def test_cles_courantes_zero_appel_api_et_rien_archive(disp, key, value):
    class Api(_Api):
        calls = []

        def recall(self, *a, **k):
            self.calls.append("recall")
            return []

    api = Api()
    _, totals, progress = await _run_dispose([_atom(key=key, value=value)], api=api,
                                             secret_filter_enabled=True)
    assert api.posted == [] and Api.calls == [] and totals["atoms_quarantined"] == 1
    raw = json.dumps({"conversations": [{"conversation_uid": "conv-1", "atoms": [_atom(key=key, value=value)]}]})
    out = cycle._archive_text(raw, True)
    assert value not in out and key not in out
    assert value not in json.dumps({"rows": disp, "progress": progress})


# ==========================================================================
# une confirmation refusée n'est jamais comptée comme réussie
# ==========================================================================
class _ApiConfirm(_ApiTags):
    def __init__(self, incumbent, statuses, fresh=None):
        super().__init__(incumbent)
        self.statuses = list(statuses)
        self.fresh = fresh

    def confirm_unchanged(self, incumbent, **kw):
        self.confirm_calls.append(kw)
        return self.statuses.pop(0), {}

    def get_by_key(self, scope, key):
        self.lookups = getattr(self, "lookups", 0) + 1
        if self.lookups == 1 or self.fresh is None:
            return self.incumbent  # 1re lecture (POST 409) ; ensuite la version « fraîche » après conflit
        return self.fresh


_SAME = "Une perceuse Dremel 4250."


async def test_confirmation_succes_ajoute_sensible_et_compte(disp):
    api = _ApiConfirm(_incumbent(["doctrine"], value=_SAME), [200])
    _, totals, prog = await _run_dispose([_atom(tags=["curator", "sensible"])], api=api)
    assert totals["atoms_confirmed"] == 1 and totals["atoms_quarantined"] == 0
    assert api.confirm_calls == [{"tags": ["doctrine", "sensible"]}]
    assert prog["conv-1"]["dispositions"][0]["disposition"] == "confirmed"


@pytest.mark.parametrize("status", [404, 422, 400])
async def test_confirmation_refusee_quarantaine_explicite_pas_de_succes(disp, status):
    api = _ApiConfirm(_incumbent(["doctrine"], value=_SAME), [status])
    _, totals, prog = await _run_dispose([_atom(tags=["curator", "sensible"])], api=api)
    assert totals["atoms_confirmed"] == 0 and totals["atoms_quarantined"] == 1
    assert prog["conv-1"]["dispositions"][0]["disposition"] == "quarantined"
    assert [r["reason"] for r in disp] == ["atom_quarantine"]


async def test_confirmation_409_puis_succes_apres_refetch(disp):
    inc = _incumbent(["doctrine"], value=_SAME)
    api = _ApiConfirm(inc, [409, 200], fresh=inc)
    _, totals, _ = await _run_dispose([_atom(tags=["curator", "sensible"])], api=api)
    assert totals["atoms_confirmed"] == 1 and len(api.confirm_calls) == 2


async def test_confirmation_409_valeur_changee_quarantaine(disp):
    api = _ApiConfirm(_incumbent([], value=_SAME), [409], fresh=_incumbent([], value="autre"))
    _, totals, _ = await _run_dispose([_atom()], api=api)
    assert totals["atoms_confirmed"] == 0 and totals["atoms_quarantined"] == 1


async def test_confirmation_apres_conflit_de_supersede_verifie_le_statut(disp):
    """Supersede 409 -> re-fetch montre la même valeur -> confirmation ; un PATCH refusé n'est pas un succès."""
    inc = _incumbent(["doctrine"], value="ancienne valeur")
    fresh = _incumbent(["doctrine"], value=_SAME)

    class Api(_ApiConfirm):
        def supersede(self, iid, **kw):
            return 409, {}

    api = Api(inc, [422], fresh=fresh)
    _, totals, _ = await _run_dispose([_atom(tags=["curator", "sensible"])], api=api)
    assert totals["atoms_confirmed"] == 0 and totals["atoms_quarantined"] == 1


# ==========================================================================
# une tranche parquée n'immobilise pas les conversations saines suivantes
# ==========================================================================
def _queue_build(tp, uids):
    async def build(conn, **kw):
        tp.builds.append(kw)
        ex = kw.get("exclude_uids", frozenset())
        sel = [u for u in uids if u not in ex][: kw["max_conversations"]]
        return {"pack_meta": [_pm(u, 0, 5) for u in sel],
                "presented": {u: {"conversation_id": f"id-{u}", "max_id": 5, "message_ids": {1},
                                  "source_type": "claude_code"} for u in sel},
                "known_atoms_block": "", "conversations_block": "c", "messages_reported": 1,
                "messages_truncated": 0, "oversized_messages": []}

    return build


def _park(clock, uids):
    sig = cycle._pack_signature([_pm(u, 0, 5) for u in uids])
    state = cycle._p1_load(clock.time())
    state[sig] = {"count": 3, "last_ts": clock.time()}
    cycle._p1_save(state)


async def test_conversation_isolee_parquee_les_saines_suivantes_sont_traitees(tp, clock, monkeypatch):
    uids = ["c1", "c2", "c3", "c4"]
    monkeypatch.setattr(cycle.pack_mod, "build_pack", _queue_build(tp, uids))
    monkeypatch.setattr(cycle.pack_mod, "DEFAULT_MAX_CONVERSATIONS", 4)
    for prefix in (["c1", "c2", "c3", "c4"], ["c1", "c2"], ["c1"]):
        _park(clock, prefix)  # préfixes de 4, 2 puis 1 conversation en parking
    tp.script = [{"out": _doc("P1")}, {"out": _doc("P2")}]
    await cycle.run_cycle()
    assert len(tp.spawns) >= 1, "les conversations saines suivantes sont spawnées"
    pack_marks = [m for m in FakeRunReceiptLedger.instances[0].marks if m.get("status") == "spawning"]
    packed = [m["uid"] for m in json.loads(pack_marks[0]["pack"])]
    assert "c1" not in packed and packed == ["c2", "c3", "c4"]
    assert tp.builds[-1]["exclude_uids"] == frozenset({"c1"})


async def test_tout_parque_aucune_depense_ni_empty(tp, clock, monkeypatch):
    uids = ["c1"]
    monkeypatch.setattr(cycle.pack_mod, "build_pack", _queue_build(tp, uids))
    _park(clock, ["c1"])
    tp.script = [{"out": _doc("P1")}]
    await cycle.run_cycle()
    assert tp.spawns == []
    marks = FakeRunReceiptLedger.instances[0].marks
    assert [m for m in marks if m.get("skip_reason") == "p1_pack_parked"]
    assert not [m for m in marks if m.get("status") == "empty"]


# ==========================================================================
# l'UID fourni par le modèle n'est jamais recopié dans l'archive
# ==========================================================================
def test_archive_uid_secret_aucune_occurrence_uid_legitime_preserve():
    raw = json.dumps({"conversations": [
        {"conversation_uid": f"Code porte {CODE}", "atoms": [
            {"kind": "note", "scope": "arac", "key": "code-porte", "value": CODE,
             "confidence_score": 90, "tags": ["curator"], "message_ids": [1]}]},
        {"conversation_uid": "conv-legitime-2", "atoms": [
            {"kind": "note", "scope": "arac", "key": "code-porte", "value": CODE,
             "confidence_score": 90, "tags": ["curator"], "message_ids": [1]}]}]})
    out = cycle._archive_text(raw, True)
    assert CODE not in out and "code-porte" not in out
    conv = json.loads(out)["conversations"]
    assert conv[0]["conversation_uid"].endswith("[SECRET_MASQUE]"), "UID parent masqué"
    assert conv[0]["atoms"][0]["conversation_index"] == 0 and conv[1]["atoms"][0]["conversation_index"] == 1
    assert "conversation_uid" not in conv[0]["atoms"][0] and conv[1]["conversation_uid"] == "conv-legitime-2"


async def test_sortie_contrat_invalide_uid_secret_rien_dans_l_archive_du_recu(tp):
    bad = json.loads(_doc("P1"))
    c = bad["conversations"][0]
    c["conversation_uid"] = f"Code porte {CODE}"
    c["atoms"][0].update({"key": "code-porte", "value": CODE})
    tp.script = [{"out": json.dumps(bad)}, {"out": json.dumps(bad)}]
    await cycle.run_cycle()
    marks = FakeRunReceiptLedger.instances[0].marks
    q = [m for m in marks if m.get("status") == "quarantined"]
    assert q
    for m in marks:
        if "quarantine_output" in m:
            assert CODE.encode() not in m["quarantine_output"]
    assert CODE not in json.dumps([m.get("quarantine_errors") for m in q], default=str)


# ==========================================================================
# progression garantie malgré la borne de reconstruction
# ==========================================================================
def _packed_uids(tp_marks):
    return [[m["uid"] for m in json.loads(x["pack"])] for x in tp_marks if x.get("status") == "spawning"]


@pytest.mark.parametrize("n_parked", [8, 9, 12])
async def test_tranches_parquees_devant_une_saine_progression_sur_plusieurs_cycles(
        tp, clock, monkeypatch, n_parked):
    uids = [f"p{i}" for i in range(n_parked)] + ["sain"]
    monkeypatch.setattr(cycle.pack_mod, "build_pack", _queue_build(tp, uids))
    monkeypatch.setattr(cycle.pack_mod, "DEFAULT_MAX_CONVERSATIONS", 1)
    for u in uids[:-1]:
        _park(clock, [u])
    tp.script = [{"out": _doc("P1")}, {"out": _doc("P2")}] * 6
    seen_spawn_uids = []
    for _cycle in range(3):
        before = len(tp.spawns)
        await cycle.run_cycle()
        led = FakeRunReceiptLedger.instances[-1]
        for packed in _packed_uids(led.marks):
            seen_spawn_uids += packed
        # aucune dépense pour les parquées : ni spawn de pack parqué, ni record_spawn sur elles
        assert all(u == "sain" for u in seen_spawn_uids)
        clock.now += 60
    assert "sain" in seen_spawn_uids, "progression effective vers la saine dès que les parquées sont mémorisées"
    assert len(tp.spawns) >= 1
