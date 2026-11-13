"""Tests de `agents/cortex/cycle.py` — bisection anti-poison
NON-attribuable, punition CIBLÉE du poison attribuable, rejeu d'une séquence de
trois reçus consécutifs (l'incident qui a motivé ce chantier).

Deux volets :
  - hermétique (AUCUNE DB, AUCUN subprocess `claude`, AUCUN réseau) : fakes +
    monkeypatch purs sur les 3 fonctions pures/quasi-pures extraites de
    `run_cycle` (le corps de `run_cycle` lui-même reste un pur assemblage de
    plomberie, hors périmètre hermétique raisonnable pour ce module).
  - DB réelle (cluster jetable, SKIP proprement si `DATABASE_URL_APP_TEST`/
    `DATABASE_URL_ADMIN_TEST` absentes, cf tests/conftest.py) : revue
    adversariale, finding 2 — `_bisected_max_conversations` doit exclure le
    reçu 'started' du run COURANT (déjà committé write-ahead par
    `create_receipt` sur une AUTRE connexion, donc déjà visible) sous peine
    de toujours se relire lui-même et de ne jamais bisecter.
"""

from __future__ import annotations

import json
import os
import uuid
from datetime import datetime, timezone
from types import SimpleNamespace

import psycopg
import pytest

from agents.cortex import contract, cycle


# ============================================================================
# Fakes
# ============================================================================


class _FakeCursor:
    def __init__(self, rows=None, empty_row=None):
        self.executed: list[tuple] = []
        self._rows = rows if rows is not None else []
        self._empty_row = empty_row  # réponse à la requête « reçu empty postérieur »
        self._last_sql = ""

    async def __aenter__(self):
        return self

    async def __aexit__(self, *a):
        return False

    async def execute(self, sql, params=None):
        self.executed.append((sql, params))
        self._last_sql = sql

    async def fetchall(self):
        return self._rows

    async def fetchone(self):
        if "status = 'empty'" in self._last_sql:
            return self._empty_row
        return self._rows[0] if self._rows else None


class _FakeConn:
    def __init__(self, rows=None, empty_row=None):
        self.cur = _FakeCursor(rows, empty_row)
        self.commits = 0

    def cursor(self, *a, **k):
        return self.cur

    async def commit(self):
        self.commits += 1


class FakeCursorLib:
    """Miroir hermétique de `curator_lib_v2.mark_curation_failed` — enregistre
    tous les appels sans jamais toucher une vraie DB."""

    def __init__(self):
        self.mark_failed_calls: list[tuple[str, str]] = []

    async def mark_curation_failed(self, db, conversation_id, *, error):
        self.mark_failed_calls.append((conversation_id, error))
        return len(self.mark_failed_calls)


@pytest.fixture()
def cursor_lib(monkeypatch):
    fake = FakeCursorLib()
    monkeypatch.setattr(cycle.dispose, "curator_lib_v2", fake)
    return fake


def _pm(uid: str, cursor_from: int, max_id: int) -> dict:
    return {"conversation_id": f"id-{uid}", "uid": uid,
            "cursor_from": cursor_from, "max_id": max_id, "n_msgs": 1}


# ============================================================================
# _pack_signature — déterministe, ordre-indépendant
# ============================================================================


def test_pack_signature_ordre_independant():
    a = [_pm("c1", 1, 10), _pm("c2", 5, 20)]
    b = [_pm("c2", 5, 20), _pm("c1", 1, 10)]
    assert cycle._pack_signature(a) == cycle._pack_signature(b)


def test_pack_signature_differe_si_tranche_differente():
    a = [_pm("c1", 1, 10)]
    b = [_pm("c1", 1, 11)]  # max_id différent -> tranche différente -> signature différente
    assert cycle._pack_signature(a) != cycle._pack_signature(b)


def test_pack_signature_differe_si_conversations_differentes():
    a = [_pm("c1", 1, 10)]
    b = [_pm("c2", 1, 10)]
    assert cycle._pack_signature(a) != cycle._pack_signature(b)


# ============================================================================
# _bisected_max_conversations
# ============================================================================


async def test_bisection_moins_de_deux_receipts_defaut():
    conn = _FakeConn(rows=[(99, "quarantined", [_pm("c1", 1, 10)], None)])
    assert await cycle._bisected_max_conversations(conn, default=20) == 20


async def test_bisection_pas_deux_quarantines_defaut():
    rows = [(98, "done", [_pm("c1", 1, 10)], None), (97, "quarantined", [_pm("c1", 1, 10)], None)]
    conn = _FakeConn(rows=rows)
    assert await cycle._bisected_max_conversations(conn, default=20) == 20


async def test_bisection_quarantine_attribuable_jamais_bisectee():
    """Une quarantaine ATTRIBUABLE (`quarantine_attributed_uids` non vide) ne
    déclenche JAMAIS la bisection — le poison recule déjà tout seul par
    retry_count (split gratuit) ; bisecter en plus serait redondant."""
    pack = [_pm("c1", 1, 10)]
    rows = [(96, "quarantined", pack, json.dumps(["c1"])),
            (95, "quarantined", pack, json.dumps(["c1"]))]
    conn = _FakeConn(rows=rows)
    assert await cycle._bisected_max_conversations(conn, default=20) == 20


async def test_bisection_signatures_differentes_defaut():
    rows = [(94, "quarantined", [_pm("c1", 1, 10)], None),
            (93, "quarantined", [_pm("c2", 1, 10)], None)]
    conn = _FakeConn(rows=rows)
    assert await cycle._bisected_max_conversations(conn, default=20) == 20


async def test_bisection_meme_pack_non_attribuable_deux_fois_bisecte():
    pack = [_pm(f"c{i}", 1, 10) for i in range(8)]
    rows = [(92, "quarantined", pack, None), (91, "quarantined", pack, None)]
    conn = _FakeConn(rows=rows)
    assert await cycle._bisected_max_conversations(conn, default=20) == 4


async def test_bisection_pack_dune_seule_conversation_ne_descend_pas_sous_1():
    pack = [_pm("c1", 1, 10)]
    rows = [(90, "quarantined", pack, None), (89, "quarantined", pack, None)]
    conn = _FakeConn(rows=rows)
    assert await cycle._bisected_max_conversations(conn, default=20) == 20


# ============================================================================
# _punish_quarantine — attribution du poison
# ============================================================================


PACK_META = [_pm("conv-good", 0, 5), _pm("conv-bad-key", 0, 10), _pm("conv-bad-ids", 0, 20)]


async def test_punish_quarantine_cible_seulement_les_attribues(cursor_lib):
    punished = await cycle._punish_quarantine(
        _FakeConn(), ["conv-bad-key", "conv-bad-ids"], PACK_META, slot_key="slot-1")
    assert punished == ["conv-bad-key", "conv-bad-ids"]
    assert cursor_lib.mark_failed_calls == [
        ("id-conv-bad-key", "cortex_quarantine_attributed:slot-1"),
        ("id-conv-bad-ids", "cortex_quarantine_attributed:slot-1"),
    ]
    assert all(c[0] != "id-conv-good" for c in cursor_lib.mark_failed_calls), \
        "conv-good (saine) jamais punie"


async def test_punish_quarantine_non_attribuable_ne_punit_personne(cursor_lib):
    punished = await cycle._punish_quarantine(
        _FakeConn(), [], PACK_META, slot_key="slot-1")
    assert punished == []
    assert not cursor_lib.mark_failed_calls


async def test_punish_quarantine_uid_absent_du_pack_ne_punit_personne(cursor_lib):
    """BREAK : une attribution pointant un uid ABSENT de CE pack ne punit
    personne (défense en profondeur — ne devrait jamais arriver en pratique,
    `contract.validate_document` n'attribue jamais hors `presented`)."""
    punished = await cycle._punish_quarantine(
        _FakeConn(), ["conv-fantome"], PACK_META, slot_key="slot-1")
    assert punished == []
    assert not cursor_lib.mark_failed_calls


# ============================================================================
# Rejeu de la séquence d'échecs d'origine (l'incident déclencheur)
# ============================================================================

PRESENTED_REPLAY = {
    "conv-good": {"conversation_id": "id-conv-good", "max_id": 5,
                 "message_ids": {1, 2, 3, 4, 5}, "source_type": "claude_code"},
    "conv-bad-key": {"conversation_id": "id-conv-bad-key", "max_id": 10,
                     "message_ids": {6, 7, 8}, "source_type": "claude_code"},
    "conv-bad-ids": {"conversation_id": "id-conv-bad-ids", "max_id": 20,
                     "message_ids": {11, 12}, "source_type": "claude_code"},
}


def _atom_ok(**over) -> dict:
    base = {"kind": "gotcha", "scope": "arac/infra", "key": "cle-saine",
            "value": "Un fait durable suffisamment long pour être crédible.",
            "rationale": None, "confidence_score": 90, "tags": [],
            "supersede_key_hint": None, "message_ids": [1]}
    base.update(over)
    return base


async def test_replay_receipt_10_camelcase_key_punit_seulement_le_coupable(cursor_lib):
    """Rejeu de l'échec réel du premier reçu (`numeRotation`, camelCase rejeté par
    `_KEY_PATTERN`) : l'ancien système punissait TOUT le pack (3
    re-présentations intégrales) ; le nouveau attribue et ne punit QUE la
    conversation fautive."""
    doc = {
        "contract_version": contract.CONTRACT_VERSION, "run_ref": "slot-10",
        "complete": True, "audit_summary": "t",
        "conversations": [
            {"conversation_uid": "conv-good", "atoms": [_atom_ok(message_ids=[1])], "skips": []},
            {"conversation_uid": "conv-bad-key",
             "atoms": [_atom_ok(key="!!!", message_ids=[6])], "skips": []},
        ],
    }
    with pytest.raises(contract.ContractError) as exc:
        contract.validate_document(doc, expected_run_ref="slot-10", presented=PRESENTED_REPLAY)
    e = exc.value
    assert any("key_invalid" in err for err in e.errors)
    assert e.attributed_uids == frozenset({"conv-bad-key"})

    punished = await cycle._punish_quarantine(
        _FakeConn(), sorted(e.attributed_uids), PACK_META, slot_key="slot-10")
    assert punished == ["conv-bad-key"]
    assert cursor_lib.mark_failed_calls == [
        ("id-conv-bad-key", "cortex_quarantine_attributed:slot-10")]


async def test_replay_receipts_11_12_foreign_ids_ne_touche_jamais_les_saines(cursor_lib):
    """Rejeu des 2e et 3e reçus (2x foreign_message_ids, MÊME conversation
    fautive) : sur les 2 cycles, `conv-good` ne prend JAMAIS retry+1 — sous
    l'ANCIEN système (punition de tout le pack), elle aurait pris 2 retries
    pour la faute d'une autre conversation, la rapprochant du park à tort."""
    for slot in ("slot-11", "slot-12"):
        doc = {
            "contract_version": contract.CONTRACT_VERSION, "run_ref": slot,
            "complete": True, "audit_summary": "t",
            "conversations": [
                {"conversation_uid": "conv-good", "atoms": [_atom_ok(message_ids=[1])],
                 "skips": []},
                {"conversation_uid": "conv-bad-ids",
                 "atoms": [_atom_ok(key="cle-fautive", message_ids=[999])], "skips": []},
            ],
        }
        with pytest.raises(contract.ContractError) as exc:
            contract.validate_document(doc, expected_run_ref=slot, presented=PRESENTED_REPLAY)
        e = exc.value
        assert any(err.startswith("foreign_message_ids:conv-bad-ids") for err in e.errors)
        assert e.attributed_uids == frozenset({"conv-bad-ids"})

        punished = await cycle._punish_quarantine(
            _FakeConn(), sorted(e.attributed_uids), PACK_META, slot_key=slot)
        assert punished == ["conv-bad-ids"]

    assert cursor_lib.mark_failed_calls == [
        ("id-conv-bad-ids", "cortex_quarantine_attributed:slot-11"),
        ("id-conv-bad-ids", "cortex_quarantine_attributed:slot-12"),
    ], "conv-bad-ids recule exactement 2 fois, conv-good jamais"
    assert all(c[0] != "id-conv-good" for c in cursor_lib.mark_failed_calls)


async def test_replay_no_json_object_found_non_attribuable_aucune_punition(cursor_lib):
    """Rejeu d'une sortie totalement illisible (`no_json_object_found`) :
    erreur de FORME globale, non-attribuable -> AUCUNE conversation punie
    (le pack entier reste éligible, seule la bisection future agit)."""
    with pytest.raises(contract.ContractError) as exc:
        contract.extract_json_object("réponse en prose, sans JSON du tout.")
    e = exc.value
    assert e.attributed_uids == frozenset()

    punished = await cycle._punish_quarantine(
        _FakeConn(), sorted(e.attributed_uids), PACK_META, slot_key="slot-x")
    assert punished == []
    assert not cursor_lib.mark_failed_calls


# ============================================================================
# DB réelle (cluster jetable) — exclusion du reçu courant par `rid`
# (revue adversariale, finding 2)
# ============================================================================
#
# Rejeu de la séquence RÉELLE de `run_cycle` : `create_receipt(started)` sur
# une connexion COURTE dédiée (write-ahead, `RunReceiptLedger`, cf
# agents/lib/spend_guard.py) PUIS `_bisected_max_conversations(conn, ...)`
# sur la connexion PARTAGÉE de `run_cycle` — le test hermétique (`_FakeConn`)
# rate cette interaction : lui n'a jamais de reçu 'started' fraîchement
# committé par une AUTRE connexion à exclure.


def _receipt_pack(uid: str, cursor_from: int, max_id: int) -> dict:
    return {"conversation_id": f"id-{uid}", "uid": uid,
            "cursor_from": cursor_from, "max_id": max_id, "n_msgs": 1}


async def test_bisection_excludes_current_run_receipt_via_rid(db_admin):
    """BREAK (avant fix, au call site) / ACCEPTANCE (après fix) — cluster
    jetable réel, séquence RÉELLE `create_receipt` -> `_bisected_max_conversations`.

    2 reçus `quarantined` (même pack, 8 conversations, non-attribuables)
    PUIS `create_receipt(started)` du run COURANT (write-ahead, connexion
    dédiée) PUIS lecture sur la connexion PARTAGÉE :
      - SANS exclusion (`rid` omis — l'appel PRE-FIX au call site de
        `run_cycle`) : le reçu 'started' du run courant est le plus récent
        (`ORDER BY id DESC LIMIT 2`) -> `status != 'quarantined'` -> retourne
        TOUJOURS `default`, la bisection ne se déclenche JAMAIS.
      - AVEC exclusion (`rid=rid` — l'appel POST-FIX réellement câblé dans
        `run_cycle`) : les 2 reçus quarantined redeviennent les 2 DERNIERS
        -> bisection déclenchée, `max_conversations` réduit de moitié.
    """
    app_dsn = os.environ.get("DATABASE_URL_APP_TEST")
    admin_dsn = os.environ.get("DATABASE_URL_ADMIN_TEST")
    if not app_dsn or not admin_dsn:
        pytest.skip("DB test not available (DATABASE_URL_APP_TEST/DATABASE_URL_ADMIN_TEST absentes)")

    pack = [_receipt_pack(f"c{i}", 1, 10) for i in range(8)]
    slot_a = f"test-fixA-finding2-a-{uuid.uuid4()}"
    slot_b = f"test-fixA-finding2-b-{uuid.uuid4()}"
    slot_cur = f"test-fixA-finding2-cur-{uuid.uuid4()}"

    try:
        async with db_admin.cursor() as cur:
            for slot in (slot_a, slot_b):
                await cur.execute(
                    "INSERT INTO arac.run_receipts "
                    "(slot_key, trigger, model, status, pack) "
                    "VALUES (%s, 'manual', 'test-model', 'quarantined', %s::jsonb)",
                    (slot, json.dumps(pack, default=str)),
                )

        # `create_receipt` write-ahead RÉEL (RunReceiptLedger, connexion
        # COURTE dédiée, sync) — même mécanisme qu'en exploitation (`run_cycle`).
        ledger = cycle.sg.RunReceiptLedger(admin_dsn)
        rid = ledger.create_receipt(slot_key=slot_cur, trigger="manual", model="test-model")
        assert rid is not None

        async with await psycopg.AsyncConnection.connect(app_dsn) as conn:
            without_exclusion = await cycle._bisected_max_conversations(conn, default=20)
            with_exclusion = await cycle._bisected_max_conversations(
                conn, default=20, rid=rid)

        assert without_exclusion == 20, (
            "sans exclusion, le reçu 'started' du run courant se relit "
            "lui-même -> bisection morte (documente le bug du call site AVANT fix)"
        )
        assert with_exclusion == 4, (
            "avec rid, les 2 reçus quarantined non-attribuables même "
            "signature redeviennent visibles -> bisection à 8//2 = 4"
        )
    finally:
        async with db_admin.cursor() as cur:
            await cur.execute(
                "DELETE FROM arac.run_receipts WHERE slot_key = ANY(%s)",
                ([slot_a, slot_b, slot_cur],),
            )


# ============================================================================
# Chaque envoi d'alerte du cortex est loggé : `_alert` ignorait le retour
# `(ok, detail)` de l'envoi et ne loggait rien en cas de succès — les alertes
# étaient déclenchées mais indémontrables (seul `cortex.alert_failed`
# existait). Désormais : `cortex.alert_sent` avec ok+detail, succès comme échec.
# ============================================================================

import logging

import httpx


def test_alert_logs_result_even_when_telegram_unconfigured(monkeypatch, caplog):
    """Sans token/chat (aucun réseau) : send_telegram retourne (False, motif)
    -> `cortex.alert_sent` DOIT être loggé avec ok=false + detail. Avant le
    fix : silence total (le retour était jeté)."""
    monkeypatch.delenv("TELEGRAM_BOT_TOKEN", raising=False)
    monkeypatch.delenv("TELEGRAM_ALLOWED_CHAT_IDS", raising=False)
    with caplog.at_level(logging.INFO, logger="arac.cortex.cycle"):
        cycle._alert("test alerte")
    events = [json.loads(r.message) for r in caplog.records]
    sent = [e for e in events if e.get("event") == "cortex.alert_sent"]
    assert len(sent) == 1
    assert sent[0]["ok"] is False
    assert "manquant" in sent[0]["detail"]


def test_alert_logs_success_result(monkeypatch, caplog):
    """Envoi réussi (httpx monkeypatché, aucun réseau) -> `cortex.alert_sent`
    ok=true : l'envoi devient DÉMONTRABLE au journal (panneau P6)."""

    class _Resp:
        status_code = 200

    class _Client:
        def __init__(self, *a, **kw):
            pass

        def __enter__(self):
            return self

        def __exit__(self, *a):
            return False

        def post(self, api, json=None):
            return _Resp()

    monkeypatch.setenv("TELEGRAM_BOT_TOKEN", "tok-test")
    monkeypatch.setenv("TELEGRAM_ALLOWED_CHAT_IDS", "111")
    # `_alert` recharge ingest_watchdog depuis le fichier, mais son
    # `import httpx` interne résout le MÊME module partagé -> patch effectif.
    monkeypatch.setattr(httpx, "Client", _Client)
    with caplog.at_level(logging.INFO, logger="arac.cortex.cycle"):
        cycle._alert("test alerte succès")
    events = [json.loads(r.message) for r in caplog.records]
    sent = [e for e in events if e.get("event") == "cortex.alert_sent"]
    assert len(sent) == 1
    assert sent[0]["ok"] is True
    assert sent[0]["detail"] == "ok"


# ============================================================================
# Fix-round-1 (revue sceptique) — oversized : plus JAMAIS d'`_alert`
# (bloquant : retry, pire-cas ~55 s par chat_id) PAR message et
# TRANSACTION OUVERTE dans `_record_oversized_messages`. La fonction écrit
# les rows review puis RETOURNE un texte d'alerte AGRÉGÉ (une seule alerte,
# pire-cas ×1 au lieu de ×n) que `run_cycle` envoie APRÈS `conn.commit()`.
# ============================================================================


async def test_record_oversized_never_alerts_in_transaction_and_aggregates(monkeypatch):
    inserted: list[tuple] = []

    async def fake_insert(conn, run_ref, uid, reason, detail, proposed, scope, kind):
        inserted.append((uid, reason, detail))

    async def fake_park(conn, uid, mid, **k):  # noqa: ARG001
        pass

    monkeypatch.setattr(cycle.review_queue, "insert_review_row", fake_insert)
    monkeypatch.setattr(cycle.curator_lib_v2, "park_oversized_conversation", fake_park)

    def forbidden_alert(text):  # noqa: ARG001
        raise AssertionError(
            "_alert appelé DANS _record_oversized_messages (transaction ouverte) "
            "— régression du finding fix-round-1")

    monkeypatch.setattr(cycle, "_alert", forbidden_alert)

    oversized = [
        {"uid": "aaaa1111", "message_id": 7, "chars": 400_000, "est_tokens": 100_000},
        {"uid": "bbbb2222", "message_id": 9, "chars": 500_000, "est_tokens": 125_000},
        {"uid": "cccc3333", "message_id": 11, "chars": 90_000, "est_tokens": 22_500},
    ]
    text = await cycle._record_oversized_messages(_FakeConn(), oversized, slot_key="s@k")

    # Toutes les rows review écrites (la trace humaine ne se perd pas)…
    assert [u for u, _, _ in inserted] == ["aaaa1111", "bbbb2222", "cccc3333"]
    assert all(r == "oversized_message" for _, r, _ in inserted)
    # …et UNE alerte agrégée retournée au caller (envoyée après commit).
    assert isinstance(text, str)
    assert "3 message(s) surdimensionné(s)" in text
    for uid in ("aaaa1111", "bbbb2222", "cccc3333"):
        assert uid in text
    assert "s@k" in text and "digestion_review_queue" in text


def test_run_cycle_source_alerts_only_after_commit():
    """Garde STATIQUE sur `run_cycle` : dans le bloc oversized, l'appel
    `_alert(` doit apparaître APRÈS `conn.commit()` (l'alerte réseau ne tient
    jamais la transaction ouverte pendant ses retries)."""
    import inspect
    src = inspect.getsource(cycle.run_cycle)
    block_start = src.index("_record_oversized_messages(")
    commit_at = src.index("conn.commit()", block_start)
    alert_at = src.index("_alert(", block_start)
    assert commit_at < alert_at, (
        "run_cycle : _alert avant conn.commit() dans le chemin oversized "
        "— régression du finding fix-round-1")


def test_resolve_slot_defaut_circadian_inchange(monkeypatch):
    """DÉFAUT (flag absent) : comportement circadien inchangé (bit-identique)."""
    monkeypatch.delenv("ARAC_CORTEX_SLOT_MODE", raising=False)
    monkeypatch.delenv("ARAC_CORTEX_FORCE_MANUAL", raising=False)
    # 13h en heure locale (UTC+2) -> circadian_1300
    now = datetime(2026, 9, 16, 11, 0, 0, tzinfo=timezone.utc)
    trigger, slot_key = cycle.resolve_slot(now)
    assert trigger == "circadian_1300"


# ============================================================================
# _bisected_max_conversations — filtre statut : ignore les reçus
# non-terminaux (started/spawning/disposing/skipped/empty) dans les « 2
# derniers » -> preuve que la requête porte bien le filtre attendu.
# ============================================================================


async def test_bisected_max_conversations_query_filtre_statuts_terminaux():
    conn = _FakeConn(rows=[])
    await cycle._bisected_max_conversations(conn, default=20)
    sql, _params = conn.cur.executed[0]
    assert "status IN ('done', 'quarantined', 'spawn_failed')" in sql


async def test_bisection_filtre_statuts_non_terminaux_db_reelle(db_admin):
    """DB réelle (cluster jetable, SKIP si absente) : deux reçus quarantined
    NON-attribuables même signature (poison structurel, doit bisecter), mais
    un reçu `skipped` plus RÉCENT (ex. run cortex NO-GO/binaire manquant)
    inséré ENTRE les deux -> sans le filtre statut, `ORDER BY id DESC LIMIT 2`
    prendrait ce `skipped` et le dernier quarantined, ratant la paire
    poison -> bisection jamais déclenchée. AVEC le filtre, les 2 quarantined
    redeviennent les 2 derniers vus."""
    app_dsn = os.environ.get("DATABASE_URL_APP_TEST")
    admin_dsn = os.environ.get("DATABASE_URL_ADMIN_TEST")
    if not app_dsn or not admin_dsn:
        pytest.skip("DB test not available (DATABASE_URL_APP_TEST/DATABASE_URL_ADMIN_TEST absentes)")

    pack = [_receipt_pack(f"c{i}", 1, 10) for i in range(8)]
    slot_a = f"test-l3-statut-a-{uuid.uuid4()}"
    slot_skipped = f"test-l3-statut-skipped-{uuid.uuid4()}"
    slot_b = f"test-l3-statut-b-{uuid.uuid4()}"

    try:
        async with db_admin.cursor() as cur:
            await cur.execute(
                "INSERT INTO arac.run_receipts "
                "(slot_key, trigger, model, status, pack) "
                "VALUES (%s, 'manual', 'test-model', 'quarantined', %s::jsonb)",
                (slot_a, json.dumps(pack, default=str)),
            )
            await cur.execute(
                "INSERT INTO arac.run_receipts "
                "(slot_key, trigger, model, status, skip_reason) "
                "VALUES (%s, 'manual', 'test-model', 'skipped', 'claude_binary_missing')",
                (slot_skipped,),
            )
            await cur.execute(
                "INSERT INTO arac.run_receipts "
                "(slot_key, trigger, model, status, pack) "
                "VALUES (%s, 'manual', 'test-model', 'quarantined', %s::jsonb)",
                (slot_b, json.dumps(pack, default=str)),
            )

        async with await psycopg.AsyncConnection.connect(app_dsn) as conn:
            result = await cycle._bisected_max_conversations(conn, default=20)

        assert result == 4, (
            "le reçu 'skipped' plus récent ne doit jamais compter parmi "
            "les 2 derniers reçus éligibles à la bisection"
        )
    finally:
        async with db_admin.cursor() as cur:
            await cur.execute(
                "DELETE FROM arac.run_receipts WHERE slot_key = ANY(%s)",
                ([slot_a, slot_skipped, slot_b],),
            )


# ============================================================================
# run_cycle — harnais hermétique (ledger/guard factices)
#
# Fakes hermétiques (ledger + guard) : ni DB réelle ni subprocess `claude`.
# `psycopg.AsyncConnection.connect` est monkeypatché sur une connexion factice
# — les deux couches best-effort (project_registry/atom_links, connexion
# séparée autocommit=True) échouent silencieusement (try/except déjà présent
# dans `run_cycle`), comme en exploitation quand ces tables sont absentes/indisponibles.
# ============================================================================


class _FakeAsyncConnCM:
    def __init__(self, conn=None, raise_on_enter=False):
        self._conn = conn
        self._raise_on_enter = raise_on_enter

    async def __aenter__(self):
        if self._raise_on_enter:
            raise RuntimeError("fake DB indisponible (chemin autocommit, attendu en test)")
        return self._conn

    async def __aexit__(self, *a):
        return False


class FakeRunReceiptLedger:
    """Miroir hermétique de `sg.RunReceiptLedger` — aucune DB."""

    instances: list["FakeRunReceiptLedger"] = []

    def __init__(self, dsn):
        self.dsn = dsn
        self.receipts: list[dict] = []
        self.marks: list[dict] = []
        FakeRunReceiptLedger.instances.append(self)

    def create_receipt(self, *, slot_key, trigger, model, status="started", skip_reason=None):
        rid = len(self.receipts) + 1
        self.receipts.append({
            "id": rid, "slot_key": slot_key, "trigger": trigger, "model": model,
            "status": status, "skip_reason": skip_reason,
        })
        return rid

    def mark(self, *, status=None, ended=False, **fields):
        self.marks.append({"status": status, "ended": ended, **fields})


class FakeSpendGuard:
    """Miroir hermétique de `sg.SpendGuard` — décisions/config pilotées par le
    test, aucun appel réseau/DB."""

    instances: list["FakeSpendGuard"] = []
    open_allowed = True
    before_spawn_allowed = True
    classify_result: dict = {}

    def __init__(self, config, ledger, **_kw):  # le cycle public passe aussi env_file=...
        self.config = config
        self.ledger = ledger
        self.open_run_called = False
        self.before_spawn_calls: list[tuple] = []
        self.record_spawn_calls: list[tuple] = []
        self.record_quota_hit_calls: list[str] = []
        self.clear_quota_cooldown_calls = 0
        self.classify_output_calls: list[dict] = []
        FakeSpendGuard.instances.append(self)

    def open_run(self, *, env_allow, config_enabled):
        self.open_run_called = True
        return SimpleNamespace(allowed=self.open_allowed,
                               code="ok" if self.open_allowed else "blocked", remede="")

    def before_spawn(self, est, est_items=0):
        self.before_spawn_calls.append((est, est_items))
        return SimpleNamespace(allowed=self.before_spawn_allowed,
                               code="ok" if self.before_spawn_allowed else "blocked", remede="")

    def record_spawn(self, *, tokens, duration_sec, items=0):
        self.record_spawn_calls.append((tokens, items))
        return {}

    def classify_output(self, *, stdout, stderr, exit_code, stdout_is_contract=False):
        self.classify_output_calls.append(
            {"stdout": stdout, "stderr": stderr, "exit_code": exit_code,
             "stdout_is_contract": stdout_is_contract})
        return self.classify_result

    def record_quota_hit(self, detail):
        self.record_quota_hit_calls.append(detail)
        return {}

    def clear_quota_cooldown(self):
        self.clear_quota_cooldown_calls += 1


@pytest.fixture()
def cycle_run_harness(monkeypatch, tmp_path):
    """Cablage hermétique commun à `run_cycle` : ledger/guard factices, DSN
    factice, connexion psycopg factice (autocommit path échoue best-effort,
    chemin principal reçoit une `_FakeConn`), `paid_ai_flag` toujours OK."""
    FakeRunReceiptLedger.instances.clear()
    FakeSpendGuard.instances.clear()
    FakeSpendGuard.open_allowed = True
    FakeSpendGuard.before_spawn_allowed = True
    FakeSpendGuard.classify_result = {}

    monkeypatch.setenv("DATABASE_URL_AGENT", "postgresql://fake/db")
    # L'état durable de backoff P1 vit dans le runtime dir -> isolé par test.
    monkeypatch.setenv("ARAC_BRAIN_RUNTIME_DIR", str(tmp_path))
    monkeypatch.setattr(cycle.sg, "RunReceiptLedger", FakeRunReceiptLedger)
    monkeypatch.setattr(cycle.sg, "SpendGuard", FakeSpendGuard)
    # Le binaire `claude` n'existe pas en test : la vérification de disponibilité est factice.
    monkeypatch.setattr(cycle.claude_cli, "curation_disponible", lambda: (True, "/x/claude", ""))

    alerts: list[str] = []
    monkeypatch.setattr(cycle, "_alert", lambda text: alerts.append(text))

    main_conn = _FakeConn(rows=[])

    async def fake_connect(dsn, autocommit=False, **kw):
        if autocommit:
            return _FakeAsyncConnCM(raise_on_enter=True)
        return _FakeAsyncConnCM(conn=main_conn)

    monkeypatch.setattr(cycle.psycopg.AsyncConnection, "connect", fake_connect)

    async def fake_read_paid_ai_enabled_async(conn):
        return True

    monkeypatch.setattr(cycle.paid_ai_flag, "read_paid_ai_enabled_async",
                        fake_read_paid_ai_enabled_async)

    return SimpleNamespace(alerts=alerts, main_conn=main_conn)


# ============================================================================
# main() — TTL du verrou par défaut
# ============================================================================


def test_main_lock_ttl_defaut_3600(monkeypatch, tmp_path):
    """DÉFAUT (env absente) : TTL 3600 inchangé (bit-identique)."""
    monkeypatch.delenv("ARAC_CORTEX_LOCK_TTL_SEC", raising=False)
    monkeypatch.setenv("ARAC_BRAIN_RUNTIME_DIR", str(tmp_path))

    seen_ttl: list[int] = []

    def fake_acquire_lock(path, *, run_id, owner, now_epoch, ttl_seconds):
        seen_ttl.append(ttl_seconds)
        return {"acquired": False, "reason": "held_by_other"}

    monkeypatch.setattr(cycle.runner_lock, "acquire_lock", fake_acquire_lock)
    monkeypatch.setattr(cycle, "_alert", lambda text: None)

    cycle.main()
    assert seen_ttl == [3600]
