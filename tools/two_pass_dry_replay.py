#!/usr/bin/env python3
"""Rejeu à blanc du mode DEUX PASSES du cortex — LECTURE SEULE.

Construit N packs RÉELS par `pack.build_pack` (budget ARAC_CORTEX_TWO_PASS_PACK_BUDGET,
défaut 40 000) sur la base en LECTURE SEULE (DSN lu dans DATABASE_URL_READONLY, ou dans le fichier
désigné par ARAC_REPLAY_RO_DSN_FILE ; jamais affiché),
lance la passe 1 puis la passe 2 via `run_claude_subprocess`, valide le contrat et
RAPPORTE (JSON sur stdout) sans RIEN écrire : ni base, ni fichier, ni ledger SpendGuard.

Rapport par pack et par passe : conformité du contrat, `unknown_conversation`,
`supersede_key_hint` touchant ALREADY-KNOWN (clés en sha8 seulement), atomes qui seraient
bloqués par le filtre de secrets (motifs seulement, jamais la valeur), tokens estimés et
durée, repli éventuel (passe 2 en échec -> la passe 1 serait disposée).

NB : en lecture seule les curseurs n'avancent pas -> les N packs sont des tailles
différentes (`--sizes`, défaut 20,5,2 conversations) du MÊME début de file, donc EMBOÎTÉS,
pas disjoints.

  --dry-run : construit et mesure les packs, n'appelle AUCUN modèle (aucune dépense).
  Sans --dry-run : 2 spawns `claude` PAR PACK (dépense d'abonnement — GO requis).
HOME et binaire injectables : --home, --claude-bin
(ou ARAC_REPLAY_HOME / ARAC_REPLAY_CLAUDE_BIN).
Les spawns passent TOUJOURS `--no-session-persistence` (aucune session de rejeu écrite sur disque,
donc jamais collectée comme conversation curable) ; un --home dont `.claude/projects` est le
répertoire collecté (ARAC_CLAUDE_PROJECTS_DIR, défaut ~/.claude/projects) est refusé si la
persistance n'est pas désactivée.
"""

from __future__ import annotations

import argparse
import asyncio
import json
import os
import re
import sys
import time
from pathlib import Path
from typing import Any, Awaitable, Callable

_REPO = Path(__file__).resolve().parent.parent
if str(_REPO) not in sys.path:
    sys.path.insert(0, str(_REPO))

NO_PERSIST_ARGS = ("--no-session-persistence",)


def collected_projects_dir() -> Path:
    """Répertoire des sessions Claude Code éventuellement COLLECTÉES comme conversations curables."""
    return Path(os.environ.get("ARAC_CLAUDE_PROJECTS_DIR")
                or Path.home() / ".claude" / "projects")


def home_is_collected(home: str | None) -> bool:
    """Vrai si `<home>/.claude/projects` est (ou contient / est contenu dans) le répertoire collecté."""
    if not home:
        return False
    try:
        mine = (Path(home) / ".claude" / "projects").resolve()
        coll = collected_projects_dir().resolve()
    except OSError:
        return True  # fail-closed : chemin non résoluble
    return mine == coll or coll in mine.parents or mine in coll.parents


def check_home_safe(home: str | None, *, persistence_disabled: bool) -> None:
    """Refuse un HOME de rejeu dont les sessions seraient collectées, sauf persistance désactivée."""
    if home_is_collected(home) and not persistence_disabled:
        raise SystemExit("--home refusé : son .claude/projects est le répertoire collecté "
                         "(ARAC_CLAUDE_PROJECTS_DIR) et la persistance de session n'est pas désactivée")
_KNOWN_RX = re.compile(r"^- \[([^\]]*)\] (\S+) `([^`]*)` :", re.M)


def known_keys(block: str) -> set[tuple[str, str]]:
    """{(scope, key)} lus dans le bloc ALREADY-KNOWN du pack."""
    return {(m.group(1), m.group(3)) for m in _KNOWN_RX.finditer(block or "")}


def load_excluded(path: str | None) -> set[str]:
    """Une conversation_uid par ligne (lignes vides et `#` ignorées)."""
    if not path:
        return set()
    return {ln.strip() for ln in Path(path).read_text(encoding="utf-8").splitlines()
            if ln.strip() and not ln.lstrip().startswith("#")}


def make_include_wrapper(holder: dict[str, Any]):
    """Remplace le gate : rend les conversations de `holder["uids"]` (lues en base, LECTURE
    SEULE) avec le curseur ramené à 0 — comme un premier passage. Le bloc ALREADY-KNOWN reste
    celui que le cycle réel construirait (atomes déjà liés à ces conversations INCLUS)."""
    async def wrapped(db, *, limit: int):
        uids = list(holder["uids"])
        async with db.cursor() as cur:
            await cur.execute(
                "SELECT id, conversation_uid, source_type, node_id "
                "FROM arac.conversations WHERE conversation_uid = ANY(%s)", (uids,))
            found = {r[1]: r for r in await cur.fetchall()}
        holder["missing"] = [u for u in uids if u not in found]
        return [{"id": str(found[u][0]), "conversation_uid": u, "source_type": found[u][2],
                 "node_id": found[u][3], "cursor": 0} for u in uids if u in found][:limit]
    return wrapped


def make_exclusion_wrapper(orig, excluded: set[str], counter: dict[str, int]):
    """Enveloppe LECTURE SEULE de `select_eligible_conversations` : sur-échantillonne de
    len(excluded) lignes, écarte les uid exclues (comptées dans counter["dropped"]) puis
    tronque à `limit` — le pack n'en voit donc jamais, sans rien écrire."""
    async def wrapped(db, *, limit: int):
        rows = await orig(db, limit=limit + len(excluded))
        kept = [r for r in rows if r.get("conversation_uid") not in excluded]
        counter["dropped"] += len(rows) - len(kept)
        return kept[:limit]
    return wrapped


async def connect_ro():
    import psycopg
    try:
        dsn_file = os.environ.get("ARAC_REPLAY_RO_DSN_FILE")
        dsn = (Path(dsn_file).read_text().strip() if dsn_file
               else os.environ["DATABASE_URL_READONLY"])
        conn = await psycopg.AsyncConnection.connect(dsn, autocommit=True)
        await conn.set_read_only(True)
    except Exception as e:  # noqa: BLE001 — ne jamais laisser fuiter le DSN
        raise SystemExit(f"connexion DB lecture seule impossible: {type(e).__name__}")
    return conn


def analyse_pass(stdout: str, *, run_ref: str, built: dict[str, Any],
                 known: set[tuple[str, str]]) -> dict[str, Any]:
    """Valide une sortie de passe et la résume (aucune valeur d'atome n'est rendue)."""
    from agents.cortex import contract, secret_filter
    from agents.cortex.dedup_thresholds import key_sha8

    rep: dict[str, Any] = {"json_ok": False, "contract_ok": False, "errors": [],
                           "unknown_conversation": 0, "atoms": 0,
                           "supersede_hint_on_known": 0, "supersede_hint_on_known_sha8": [],
                           "secrets_blocked": 0, "secret_patterns": []}
    try:
        raw_doc = contract.extract_json_object(stdout)
        rep["json_ok"] = True
    except Exception as e:  # noqa: BLE001
        rep["errors"] = [f"extract:{type(e).__name__}"]
        return rep
    try:
        contract.validate_document(raw_doc, expected_run_ref=run_ref,
                                   presented=built["presented"])
        rep["contract_ok"] = True
    except contract.ContractError as e:
        errs = [str(x)[:160] for x in (getattr(e, "errors", None) or [str(e)])]
        rep["errors"] = errs[:8]
        rep["unknown_conversation"] = sum("unknown_conversation" in x for x in errs)
    except Exception as e:  # noqa: BLE001
        rep["errors"] = [f"validate_crash:{type(e).__name__}"]
    patterns: set[str] = set()
    for conv in raw_doc.get("conversations") or []:
        for atom in (conv.get("atoms") or []) if isinstance(conv, dict) else []:
            if not isinstance(atom, dict):
                continue
            rep["atoms"] += 1
            hint, scope = atom.get("supersede_key_hint"), atom.get("scope")
            if isinstance(hint, str) and (scope, hint) in known:
                rep["supersede_hint_on_known"] += 1
                rep["supersede_hint_on_known_sha8"].append(key_sha8(hint))
            found = set(secret_filter.detect_atom(atom))  # contrôle STRUCTUREL, comme le cycle réel
            if found:
                rep["secrets_blocked"] += 1
                patterns |= found
    rep["secret_patterns"] = sorted(patterns)
    return rep


SpawnFn = Callable[..., Awaitable[dict[str, Any]]]


async def replay_pack(built: dict[str, Any], *, run_ref: str, model: str, spawn: SpawnFn,
                      dry_run: bool, timeout_sec: int, max_sec: int,
                      valid_scopes_block: str) -> dict[str, Any]:
    from agents.cortex import prompt as P
    from agents.lib.token_count import count_tokens

    known = known_keys(built.get("known_atoms_block", ""))
    sys1 = P.CORTEX_PASS1_SYSTEM_PROMPT.format(run_ref=run_ref, valid_scopes=valid_scopes_block)
    usr1 = P.CORTEX_PASS1_USER_TEMPLATE.format(
        known_atoms_block=built["known_atoms_block"],
        conversations_block=built["conversations_block"])
    est1 = count_tokens(sys1) + count_tokens(usr1)
    out: dict[str, Any] = {
        "n_conversations": len(built["pack_meta"]), "known_atoms": len(known),
        "pack_est_tokens": built.get("est_tokens"), "est_tokens_p1": est1,
        "oversized_messages": len(built.get("oversized_messages") or []),
        "dry_run": dry_run}
    if dry_run:
        return out
    t0 = time.monotonic()
    r1 = await spawn(usr1, timeout_sec=min(timeout_sec, max_sec), model=model,
                     no_tools=True, system_prompt=sys1, extra_args=NO_PERSIST_ARGS)
    d1 = time.monotonic() - t0
    s1 = r1.get("stdout") or ""
    out["pass1"] = {"ok": bool(r1.get("ok")), "exit_code": r1.get("exit_code"),
                    "duration_sec": round(d1, 1), "est_tokens": est1,
                    **analyse_pass(s1, run_ref=run_ref, built=built, known=known)}
    if not out["pass1"]["json_ok"]:
        out["outcome"] = "pass1_failed (cycle réel : spawn KO, curseurs intouchés)"
        return out
    if not out["pass1"]["contract_ok"]:
        # Comme le cycle réel (`_two_pass_second_pass`) : P1 au contrat invalide -> AUCUNE passe 2 ;
        # la sortie suit le chemin d'une sortie invalide (quarantaine).
        out["outcome"] = "pass1_invalid (cycle réel : quarantaine, aucune passe 2)"
        return out
    sys2 = P.CORTEX_PASS2_SYSTEM_PROMPT.format(run_ref=run_ref, valid_scopes=valid_scopes_block)
    usr2 = P.CORTEX_PASS2_USER_TEMPLATE.format(
        known_atoms_block=built["known_atoms_block"],
        conversations_block=built["conversations_block"], candidate_document=s1)
    est2 = count_tokens(sys2) + count_tokens(usr2)
    remaining = max_sec - (time.monotonic() - t0)
    if remaining < 300:
        out["outcome"] = f"fallback_pass1 (temps restant {int(remaining)} s < 300)"
        return out
    t1 = time.monotonic()
    r2 = await spawn(usr2, timeout_sec=int(min(timeout_sec, remaining)), model=model,
                     no_tools=True, system_prompt=sys2, extra_args=NO_PERSIST_ARGS)
    d2 = time.monotonic() - t1
    a2 = analyse_pass(r2.get("stdout") or "", run_ref=run_ref, built=built, known=known)
    out["pass2"] = {"ok": bool(r2.get("ok")), "exit_code": r2.get("exit_code"),
                    "duration_sec": round(d2, 1), "est_tokens": est2, **a2}
    out["est_tokens_total"] = est1 + est2
    good2 = bool(r2.get("ok")) and r2.get("exit_code") == 0 and a2["contract_ok"]
    out["outcome"] = "pass2_disposable" if good2 else "fallback_pass1 (passe 2 en échec/invalide)"
    return out


async def run(args: argparse.Namespace, *, connect=connect_ro, spawn: SpawnFn | None = None,
              build_pack=None) -> dict[str, Any]:
    # Le contrat normalise `kind` hors liste en mode deux passes : même environnement que le cycle réel.
    prev = os.environ.get("ARAC_CORTEX_TWO_PASS")
    os.environ["ARAC_CORTEX_TWO_PASS"] = "1"
    try:
        return await _run(args, connect=connect, spawn=spawn, build_pack=build_pack)
    finally:
        if prev is None:
            os.environ.pop("ARAC_CORTEX_TWO_PASS", None)
        else:
            os.environ["ARAC_CORTEX_TWO_PASS"] = prev


async def _run(args: argparse.Namespace, *, connect, spawn, build_pack) -> dict[str, Any]:
    from agents.cortex import cycle, pack as pack_mod
    build = build_pack or pack_mod.build_pack
    if not args.dry_run:
        # Spawn par défaut = `run_claude_subprocess` + --no-session-persistence (persistance coupée) ;
        # un spawn injecté n'offre pas cette garantie : un HOME collecté est alors refusé.
        check_home_safe(args.home, persistence_disabled=spawn is None)
    if spawn is None and not args.dry_run:
        from agents.lib import claude_cli
        if args.home:
            claude_cli._AGENT_HOME = args.home
        if args.claude_bin:
            claude_cli.resolve_claude_bin = lambda: args.claude_bin
        spawn = claude_cli.run_claude_subprocess
    excluded = load_excluded(getattr(args, "exclude_uids_file", None))
    counter = {"dropped": 0}
    orig_select = None
    if excluded:
        orig_select = pack_mod.curator_lib_v2.select_eligible_conversations
        pack_mod.curator_lib_v2.select_eligible_conversations = make_exclusion_wrapper(
            orig_select, excluded, counter)
    include = load_excluded(getattr(args, "include_uids_file", None))
    inc_order = ([ln.strip() for ln in Path(args.include_uids_file).read_text(
        encoding="utf-8").splitlines() if ln.strip() and not ln.lstrip().startswith("#")]
        if include else [])
    inc_order = list(dict.fromkeys(inc_order))
    holder: dict[str, Any] = {"uids": [], "missing": []}
    if include:
        k = max(1, args.group_size)
        groups = [inc_order[i:i + k] for i in range(0, len(inc_order), k)]
        if args.n is not None:
            groups = groups[: args.n]
        sizes = [len(g) for g in groups]
        if orig_select is None:
            orig_select = pack_mod.curator_lib_v2.select_eligible_conversations
        pack_mod.curator_lib_v2.select_eligible_conversations = make_include_wrapper(holder)
    else:
        groups = []
        sizes = [int(x) for x in args.sizes.split(",") if x.strip()][: (args.n or 3)]
    conn = await connect()
    packs = []
    try:
        for i, size in enumerate(sizes):
            counter["dropped"] = 0
            if include:
                holder["uids"] = groups[i]
            built = await build(conn, budget_tokens=args.budget, max_conversations=size)
            ex_info = ({"excluded_candidates_dropped": counter["dropped"],
                        "excluded_in_pack": sum(m["uid"] in excluded for m in built["pack_meta"]),
                        "pack_uids": len(built["pack_meta"])} if excluded else {})
            if include:
                in_pack = {m["uid"] for m in built["pack_meta"]}
                ex_info = {**ex_info, "include_group": len(groups[i]),
                           "missing_in_db": len(holder["missing"]),
                           "not_in_pack_budget": len([u for u in groups[i] if u not in in_pack
                                                      and u not in holder["missing"]])}
            if not built["pack_meta"]:
                packs.append({"pack": i + 1, "max_conversations": size, "empty": True, **ex_info})
                continue
            run_ref = f"dry-replay@{time.strftime('%Y-%m-%dT%H:%M:%S', time.gmtime())}-{i + 1}"
            rep = await replay_pack(
                built, run_ref=run_ref, model=args.model, spawn=spawn, dry_run=args.dry_run,
                timeout_sec=args.timeout, max_sec=args.max_sec,
                valid_scopes_block=cycle._VALID_SCOPES_BLOCK)
            packs.append({"pack": i + 1, "max_conversations": size, **ex_info, **rep})
    finally:
        if orig_select is not None:
            pack_mod.curator_lib_v2.select_eligible_conversations = orig_select
        await conn.close()
    return {"dry_run": args.dry_run, "budget": args.budget, "packs": packs}


def parse_args(argv: list[str] | None = None) -> argparse.Namespace:
    ap = argparse.ArgumentParser(description=__doc__.split("\n")[0])
    ap.add_argument("--dry-run", action="store_true",
                    help="construit/mesure les packs, AUCUN appel modèle")
    ap.add_argument("--exclude-uids-file", default=None,
                    help="fichier d'uid (une par ligne) à ne JAMAIS faire entrer dans un pack")
    ap.add_argument("--include-uids-file", default=None,
                    help="construit les packs À PARTIR de ces conversations (une uid par ligne ; "
                         "curseur ramené à 0, lecture seule)")
    ap.add_argument("--group-size", type=int, default=5,
                    help="conversations par pack avec --include-uids-file (défaut 5)")
    ap.add_argument("--n", type=int, default=None,
                    help="nombre de packs (défaut 3 ; avec --include : tous les groupes)")
    ap.add_argument("--sizes", default="20,5,2", help="max_conversations par pack")
    ap.add_argument("--budget", type=int,
                    default=int(os.environ.get("ARAC_CORTEX_TWO_PASS_PACK_BUDGET", "40000")))
    ap.add_argument("--model", default=os.environ.get("ARAC_CURATOR_MODEL", "claude-sonnet-4-5"))
    ap.add_argument("--timeout", type=int, default=900)
    ap.add_argument("--max-sec", type=int,
                    default=int(os.environ.get("ARAC_CORTEX_TWO_PASS_MAX_SEC", "700")))
    ap.add_argument("--home", default=os.environ.get("ARAC_REPLAY_HOME"))
    ap.add_argument("--claude-bin", default=os.environ.get("ARAC_REPLAY_CLAUDE_BIN"))
    return ap.parse_args(argv)


def main(argv: list[str] | None = None) -> int:
    args = parse_args(argv)
    report = asyncio.run(run(args))
    print(json.dumps(report, ensure_ascii=False, indent=2, default=str))
    return 0


if __name__ == "__main__":
    sys.exit(main())
