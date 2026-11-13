"""Tests de tools/two_pass_dry_replay.py — hermétiques : connexion, build_pack et spawn
injectés ; aucune base, aucun `claude`, rien n'est écrit."""

from __future__ import annotations

import asyncio
import importlib.util
import json
from pathlib import Path

import pytest

from agents.lib import claude_cli

_PATH = Path(__file__).resolve().parent.parent / "tools" / "two_pass_dry_replay.py"
_spec = importlib.util.spec_from_file_location("two_pass_dry_replay", _PATH)
tool = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(tool)

SLOT = "dry-replay@t"


class _Conn:
    closed = False

    async def close(self):
        self.closed = True


def _built(n=1):
    return {
        "pack_meta": [{"uid": f"c{i}", "conversation_id": f"id{i}", "cursor_from": 0,
                       "max_id": 5, "n_msgs": 1} for i in range(n)],
        "presented": {f"c{i}": {"conversation_id": f"id{i}", "max_id": 5, "message_ids": {1}}
                      for i in range(n)},
        "known_atoms_block": "- [arac] note `fait-connu` : v", "conversations_block": "C",
        "est_tokens": 1234, "oversized_messages": []}


def _doc(hint=None, value="Une perceuse Dremel 4250.", uid="c0"):
    return json.dumps({
        "contract_version": "cortex-dispose/1", "run_ref": SLOT, "complete": True,
        "conversations": [{"conversation_uid": uid, "skips": [], "atoms": [
            {"kind": "note", "scope": "arac", "key": "fait-un", "value": value,
             "rationale": None, "confidence_score": 90, "tags": ["curator"],
             "supersede_key_hint": hint, "message_ids": [1]}]}],
        "audit_summary": "x"})


def _args(argv):
    return tool.parse_args(argv)


async def test_dry_run_construit_les_packs_sans_aucun_appel_modele():
    spawns = []

    async def spawn(*a, **k):
        spawns.append(1)
        return {}

    builds = []

    async def build(conn, **kw):
        builds.append(kw)
        return _built()

    conn = _Conn()

    async def connect():
        return conn

    rep = await tool.run(_args(["--dry-run", "--n", "2", "--sizes", "7,3"]),
                         connect=connect, spawn=spawn, build_pack=build)
    assert spawns == [] and conn.closed
    assert builds == [{"budget_tokens": 40000, "max_conversations": 7},
                      {"budget_tokens": 40000, "max_conversations": 3}]
    assert rep["dry_run"] is True and len(rep["packs"]) == 2
    assert rep["packs"][0]["est_tokens_p1"] > 0 and "pass1" not in rep["packs"][0]


def test_dry_run_est_un_drapeau_reconnu():
    assert _args(["--dry-run"]).dry_run is True and _args([]).dry_run is False


async def test_replay_complet_rapporte_conformite_supersede_secrets_et_repli():
    outs = iter([
        {"ok": True, "exit_code": 0, "stdout": _doc(hint="fait-connu",
                                                    value="Le code du cadenas est 4821.")},
        {"ok": True, "exit_code": 0, "stdout": "pas du json"}])

    async def spawn(prompt, **kw):
        return next(outs)

    rep = await tool.replay_pack(_built(), run_ref=SLOT, model="m", spawn=spawn, dry_run=False,
                                 timeout_sec=900, max_sec=1000, valid_scopes_block="  - arac")
    p1, p2 = rep["pass1"], rep["pass2"]
    assert p1["contract_ok"] and p1["supersede_hint_on_known"] == 1
    assert p1["secrets_blocked"] == 1 and p1["secret_patterns"]
    assert "4821" not in json.dumps(rep) and "fait-connu" not in json.dumps(rep)
    assert p2["json_ok"] is False
    assert rep["outcome"].startswith("fallback_pass1")


async def test_unknown_conversation_compte_et_passe1_invalide():
    async def spawn(prompt, **kw):
        return {"ok": True, "exit_code": 0, "stdout": _doc(uid="inconnue")}

    rep = await tool.replay_pack(_built(), run_ref=SLOT, model="m", spawn=spawn, dry_run=False,
                                 timeout_sec=900, max_sec=1000, valid_scopes_block="  - arac")
    assert rep["pass1"]["unknown_conversation"] >= 1 and rep["pass1"]["contract_ok"] is False


async def test_passe1_sans_json_arrete_le_rejeu():
    async def spawn(prompt, **kw):
        return {"ok": False, "exit_code": 1, "stdout": ""}

    rep = await tool.replay_pack(_built(), run_ref=SLOT, model="m", spawn=spawn, dry_run=False,
                                 timeout_sec=900, max_sec=1000, valid_scopes_block="  - arac")
    assert "pass2" not in rep and rep["outcome"].startswith("pass1_failed")


def test_known_keys_parse_le_bloc_already_known():
    assert tool.known_keys("- [arac] note `a-b` : x\n(aucun)") == {("arac", "a-b")}


async def test_exclude_uids_file_filtre_les_candidates_et_compte(tmp_path):
    f = tmp_path / "ex.txt"
    f.write_text("bad1\n\n# commentaire\nbad2\n", encoding="utf-8")
    assert tool.load_excluded(str(f)) == {"bad1", "bad2"} and tool.load_excluded(None) == set()
    rows = [{"conversation_uid": u} for u in ("bad1", "ok1", "bad2", "ok2", "ok3")]
    seen = []

    async def orig(db, *, limit):
        seen.append(limit)
        return rows[:limit]

    counter = {"dropped": 0}
    w = tool.make_exclusion_wrapper(orig, {"bad1", "bad2"}, counter)
    out = await w(None, limit=3)
    assert [r["conversation_uid"] for r in out] == ["ok1", "ok2", "ok3"]
    assert seen == [5] and counter["dropped"] == 2


async def test_run_exclude_installe_puis_restaure_le_select_et_rapporte(tmp_path):
    from agents.cortex import pack as pack_mod
    f = tmp_path / "ex.txt"
    f.write_text("c0\n", encoding="utf-8")
    orig = pack_mod.curator_lib_v2.select_eligible_conversations

    async def fake_select(db, *, limit):
        return [{"conversation_uid": "c0"}, {"conversation_uid": "c1"}][:limit]

    pack_mod.curator_lib_v2.select_eligible_conversations = fake_select
    try:
        async def build(conn, **kw):
            rows = await pack_mod.curator_lib_v2.select_eligible_conversations(conn, limit=1)
            b = _built(1)
            b["pack_meta"][0]["uid"] = rows[0]["conversation_uid"]
            return b

        async def connect():
            return _Conn()

        rep = await tool.run(_args(["--dry-run", "--n", "1", "--sizes", "1",
                                    "--exclude-uids-file", str(f)]),
                             connect=connect, build_pack=build)
        p = rep["packs"][0]
        assert p["excluded_candidates_dropped"] == 1 and p["excluded_in_pack"] == 0
        assert pack_mod.curator_lib_v2.select_eligible_conversations is fake_select
    finally:
        pack_mod.curator_lib_v2.select_eligible_conversations = orig


async def test_include_uids_groupes_curseur_zero_et_restauration(tmp_path):
    from agents.cortex import pack as pack_mod
    f = tmp_path / "inc.txt"
    f.write_text("\n".join(["u1", "u2", "u3", "u4", "u5"]) + "\n", encoding="utf-8")

    class Cur:
        def __init__(self, uids):
            self.uids = uids

        async def __aenter__(self):
            return self

        async def __aexit__(self, *a):
            return False

        async def execute(self, sql, params=None):
            self.rows = [(i, u, "desktop_chat", "n") for i, u in enumerate(params[0])
                         if u != "u3"]  # u3 absente de la base

        async def fetchall(self):
            return self.rows

    class Db(_Conn):
        def cursor(self):
            return Cur(None)

    orig = pack_mod.curator_lib_v2.select_eligible_conversations
    groups_seen = []

    async def build(conn, **kw):
        rows = await pack_mod.curator_lib_v2.select_eligible_conversations(conn, limit=kw["max_conversations"])
        groups_seen.append(rows)
        b = _built(len(rows))
        for m, r in zip(b["pack_meta"], rows):
            m["uid"] = r["conversation_uid"]
        return b

    async def connect():
        return Db()

    rep = await tool.run(_args(["--dry-run", "--include-uids-file", str(f), "--group-size", "2"]),
                         connect=connect, build_pack=build)
    assert [len(p_) for p_ in groups_seen] == [2, 1, 1] and len(rep["packs"]) == 3
    assert all(r["cursor"] == 0 for g in groups_seen for r in g)
    assert rep["packs"][1]["missing_in_db"] == 1
    assert pack_mod.curator_lib_v2.select_eligible_conversations is orig

# ---------------------------------------------------------------------------
# Rejeu : --no-session-persistence + HOME collecté refusé
# ---------------------------------------------------------------------------


async def test_rejeu_passe_toujours_no_session_persistence():
    seen = []

    async def spawn(prompt, **kw):
        seen.append(kw)
        return {"ok": True, "exit_code": 0, "stdout": "pas du json"}

    b = _built(1)
    b["known_atoms_block"] = ""
    await tool.replay_pack(b, run_ref=SLOT, model="m", spawn=spawn, dry_run=False,
                           timeout_sec=900, max_sec=1000, valid_scopes_block="  - arac")
    assert seen and all(kw["extra_args"] == ("--no-session-persistence",) for kw in seen)


async def test_rejeu_p1_contrat_invalide_pas_de_passe2():
    calls = []

    async def spawn(prompt, **kw):
        calls.append(1)
        return {"ok": True, "exit_code": 0, "stdout": json.dumps({"contract_version": "x"})}

    rep = await tool.replay_pack(_built(1), run_ref=SLOT, model="m", spawn=spawn, dry_run=False,
                                 timeout_sec=900, max_sec=1000, valid_scopes_block="  - arac")
    assert calls == [1] and "pass2" not in rep and rep["outcome"].startswith("pass1_invalid")


def test_home_dont_projects_est_le_repertoire_collecte_refuse(tmp_path, monkeypatch):
    home = tmp_path / "home"
    (home / ".claude" / "projects").mkdir(parents=True)
    monkeypatch.setenv("ARAC_CLAUDE_PROJECTS_DIR", str(home / ".claude" / "projects"))
    assert tool.home_is_collected(str(home)) is True
    with pytest.raises(SystemExit):
        tool.check_home_safe(str(home), persistence_disabled=False)
    tool.check_home_safe(str(home), persistence_disabled=True)  # persistance coupée : autorisé
    assert tool.home_is_collected(str(tmp_path / "autre")) is False
    tool.check_home_safe(str(tmp_path / "autre"), persistence_disabled=False)


async def test_rejeu_run_refuse_home_collecte_avec_spawn_injecte(tmp_path, monkeypatch):
    home = tmp_path / "home"
    (home / ".claude" / "projects").mkdir(parents=True)
    monkeypatch.setenv("ARAC_CLAUDE_PROJECTS_DIR", str(home / ".claude" / "projects"))

    async def spawn(*a, **k):
        return {}

    async def connect():
        raise AssertionError("ne doit pas se connecter")

    with pytest.raises(SystemExit):
        await tool.run(tool.parse_args(["--home", str(home), "--n", "1"]),
                       connect=connect, spawn=spawn, build_pack=None)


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
