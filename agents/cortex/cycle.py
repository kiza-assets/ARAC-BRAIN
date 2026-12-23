"""cortex-cycle — l'oneshot circadien : UN spawn max, JSON strict, disposant.

Machine à états (DESIGN-CORTEX-V3 §1) — chaque transition est committée
IMMÉDIATEMENT dans `arac.run_receipts` (write-ahead) :

  NO-GO SpendGuard        -> receipt(skipped, raison)         exit 0
  GO                      -> receipt(started)
  pack vide               -> receipt(empty)                   exit 0 (issue modale)
  pack prêt + before_spawn-> receipt(spawning, est, pack)     COMMIT AVANT exec
  spawn KO / stop quota   -> receipt(spawn_failed)            curseurs INTOUCHÉS
  sortie invalide         -> receipt(quarantined + bytea) + bump retry des
                             conversations du pack (anti-poison) + alerte
  dispose                 -> receipt(disposing) ; commit PAR conversation
  API down mid-dispose    -> receipt(dispose_interrupted)     reprise idempotente
  fin                     -> receipt(done, compteurs)

Le kill-switch fichier et les 3 freins fail-closed (env + flag DB + kill)
sont INCHANGÉS (SpendGuard). DB down => aucun spawn possible (fail-closed).
"""

from __future__ import annotations

import asyncio
import hashlib
import json
import logging
import os
import re
import sys
import time
from datetime import datetime, timezone
from typing import Any
from zoneinfo import ZoneInfo

import arac_runtime  # noqa: E402

import psycopg  # noqa: E402

from agents.lib import spend_guard as sg  # noqa: E402
from app.journal import installer_garde_journal, raison  # noqa: E402
from agents.lib import paid_ai_flag  # noqa: E402
from agents.lib import runner_lock  # noqa: E402

from agents.cortex import contract, dispose, review_queue, secret_filter, value_gate  # noqa: E402
from agents.cortex.review_queue import PLACEHOLDER_SCOPE  # noqa: E402
from agents.cortex import pack as pack_mod  # noqa: E402
from agents.cortex.prompt import (  # noqa: E402
    CORTEX_PASS1_SYSTEM_PROMPT,
    CORTEX_PASS1_USER_TEMPLATE,
    CORTEX_PASS2_SYSTEM_PROMPT,
    CORTEX_PASS2_USER_TEMPLATE,
    CORTEX_SYSTEM_PROMPT,
    CORTEX_USER_TEMPLATE,
)
from agents.lib import claude_cli, curator_lib_v2  # noqa: E402
from agents.lib.claude_cli import run_claude_subprocess  # noqa: E402
from agents.lib.token_count import count_tokens  # noqa: E402
from app.schemas.scope import Scope  # noqa: E402

logger = logging.getLogger("arac.cortex.cycle")
logging.basicConfig(level=logging.INFO, stream=sys.stderr, format="%(message)s")
# LE GARDE DU JOURNAL. Ce module est un `ExecStart` : tout ce qu'il écrit sur
# stderr part dans journald, un magasin partagé par la machine que la
# désinstallation ne sait pas purger. `_errors_pour_journal` protégeait déjà
# les erreurs de contrat ; le filtre protège tout le reste, y compris les
# traces d'exception — c'est là que psycopg range « Failing row contains (…) ».
installer_garde_journal()

_VALID_SCOPES: frozenset[str] = frozenset(s.value for s in Scope)
_VALID_SCOPES_BLOCK = "\n".join(f"  - {s.value}" for s in Scope)
_DEFAULT_MODEL = os.environ.get("ARAC_CURATOR_MODEL", "claude-sonnet-4-5")
_NODE_ID = os.environ.get("ARAC_NODE_ID", "arac-curator")
#: Nom de la variable qui porte le fuseau du cerveau, et son repli.
#: MÊME source que le cockpit (``control_center.config.cycle_tz``) et que les
#: minuteries systemd posées par le bootstrap.
CYCLE_TZ_ENV = "ARAC_CYCLE_TZ"
CYCLE_TZ_FALLBACK = "UTC"


def cycle_tz() -> ZoneInfo:
    """Le fuseau dans lequel se découpe une « journée » de ce cerveau.

    POURQUOI CE N'EST PLUS UNE CONSTANTE
    ------------------------------------
    Ce module portait un fuseau IANA gravé dans une constante. Les créneaux
    circadiens (04:00, 13:00, 21:00) étaient donc découpés sur l'horloge du pays
    où ce fichier a été écrit, pour tout le monde : à dix fuseaux de là, le
    créneau « nuit » tombait en fin d'après-midi. La documentation, elle, promet
    ``ARAC_CYCLE_TZ`` depuis le début — le code ne la lisait simplement pas.

    Le repli est UTC, et il est EXPLICITE : quand rien n'est déclaré, mieux vaut
    un fuseau visiblement neutre qu'un fuseau plausible et faux. Un nom inconnu de
    la base tzdata retombe sur le même repli plutôt que de faire tomber le cycle —
    un fuseau illisible ne doit pas empêcher le cerveau de tourner.

    Lu à CHAQUE appel : changer le fuseau ne demande pas de redémarrer le service.
    """
    declared = (os.environ.get(CYCLE_TZ_ENV) or "").strip()
    if declared:
        try:
            return ZoneInfo(declared)
        except Exception:  # noqa: BLE001 — un fuseau inconnu n'est pas une panne
            pass
    return ZoneInfo(CYCLE_TZ_FALLBACK)


def _log(event: str, **fields: Any) -> None:
    logger.info(json.dumps({"event": event, **fields}, ensure_ascii=False, default=str))


def chemin_du_coffre() -> str:
    """Le fichier d'environnement de CE cerveau, nommé aussi précisément que possible.

    Même règle que `app.auth.chemin_du_coffre` : sur une machine à deux
    cerveaux, « /etc/arac/<votre-base>/arac.env » oblige à deviner, et deviner
    c'est aller regarder dans le coffre du voisin. On ne retombe sur le
    gabarit que hors unité systemd.
    """
    depuis_env = os.environ.get("ARAC_ENV_FILE", "").strip()
    if depuis_env:
        return depuis_env
    base = os.environ.get("ARAC_DB", "").strip()
    if base:
        return f"/etc/arac/{base}/arac.env"
    return sg.GABARIT_FICHIER_ENV


def _dire_le_refus(decision: Any) -> None:
    """Un refus de préflight, écrit pour un humain — pas seulement un code.

    « Je n'ai pas pu » n'est ni « c'est bon » ni « c'est cassé » : le journal
    doit porter la phrase ET le geste. C'est la seule chose que verra qui
    vient de taper `sudo systemctl start arac-<base>-cycle.service` puis
    `journalctl -u …`.
    """
    remede = decision.remede or (
        "aucun geste ne lève ce refus-ci : il a fait son travail (durée ou "
        "plafond de run atteint). Le code exact est dans l'événement "
        "`cortex.preflight` du journal, juste au-dessus.")
    logger.warning("ARAC cortex — aucun travail. %s", remede)


def _dire_le_creneau_deja_pris(slot_key: str) -> None:
    """Le créneau est tenu par un run qui a COMMENCÉ — et on dit la valve.

    Depuis le correctif de `create_receipt`, ce cas ne se produit plus pour un
    reçu qui n'a rien dépensé : il est repris. Il reste donc pour ce qu'il a
    toujours voulu dire — deux tirs sur le même créneau — et la sortie
    silencieuse était un mur. `ARAC_CORTEX_FORCE_MANUAL=1` rejoue un cycle
    sans attendre l'horaire suivant ; elle n'était écrite nulle part.
    """
    _log("cortex.duplicate_slot", slot_key=slot_key)
    logger.warning(
        "ARAC cortex — aucun travail : le créneau %s a déjà son reçu (un cycle "
        "l'a commencé). Pour rejouer MAINTENANT sans attendre le prochain "
        "horaire, posez la valve dans le fichier d'environnement de ce cerveau "
        "(%s) : ARAC_CORTEX_FORCE_MANUAL=1, relancez le service, puis RETIREZ "
        "la ligne — laissée en place, chaque tir de la minuterie ouvrirait un "
        "créneau neuf au lieu d'un par horaire.",
        slot_key, chemin_du_coffre())


def _errors_pour_journal(errors: Any) -> list[str]:
    """Les erreurs de contrat, RÉDUITES à ce qui peut rester dans journald.

    LE PROBLÈME. `_log()` écrit dans le journal systemd — un magasin PARTAGÉ
    par la machine, lisible par tout compte du groupe `systemd-journal`,
    conservé des semaines, et que le §13 de la désinstallation ne peut pas
    purger unité par unité (`journalctl --vacuum-*` travaille sur des FICHIERS,
    qui portent aussi le journal du voisin). Or `contract._validate_atom` écho
    la valeur fautive dans deux de ses erreurs — `key_invalid:{key!r}` et
    `scope_invalid:{scope!r}` — et ces erreurs partaient telles quelles dans
    `cortex.quarantined`. La clé d'un atome est proposée par le LLM à partir de
    la conversation de quelqu'un : « aucune clé ne doit être écrite en clair
    dans un artefact durable » (invariant I5 / règle V0.107,
    `dedup_thresholds.key_sha8`), et `dispose._sanitize_error_body` nomme le
    destinataire à protéger : la revue humaine passe par la DB, « JAMAIS via
    journald ».

    LE REMÈDE, ET SON SENS. La liste COMPLÈTE, valeurs comprises, continue
    d'être écrite dans `run_receipts.quarantine_errors` — en base, sous les
    droits du cerveau, et elle part avec lui à la désinstallation. Ce qui va au
    journal garde le CODE de la règle violée (c'est lui qui dit quoi corriger)
    et remplace la valeur par son empreinte sha8 — la même que partout
    ailleurs, donc deux occurrences de la même valeur restent reconnaissables.
    La ligne porte déjà `receipt_id` : qui veut la valeur sait où la lire.

    FERMÉ PAR DÉFAUT. On ne tient pas la liste des codes qui échoueraient une
    valeur sensible — une liste oublie toujours, et ce qu'elle oublie est
    précisément ce que personne n'avait imaginé. Tout ce qui suit le premier
    « : » est donc haché, SAUF deux formes dont on peut DÉMONTRER qu'elles ne
    portent rien : une suite de chiffres (un compte, un plafond), et une
    empreinte déjà calculée en amont (`sha8=…`), qu'un second hachage rendrait
    seulement incomparable.
    """
    out: list[str] = []
    for err in (errors or []):
        texte = err if isinstance(err, str) else str(err)
        code, sep, valeur = texte.partition(":")
        if not sep:
            out.append(code)
        elif valeur.isdigit() or valeur.startswith("sha8="):
            out.append(texte)
        else:
            # `contract` écrit ses valeurs en `repr` : la clé arrive entourée de
            # quotes. On les retire AVANT de hacher, sinon l'empreinte du
            # journal ne serait comparable à aucune autre du produit —
            # `key_sha8("abc")` et un hachage de `"'abc'"` ne se rencontrent
            # jamais. Une valeur dont le repr échappe des caractères garde son
            # empreinte propre : elle reste incomparable, mais elle ne révèle
            # toujours rien, et c'est l'ordre des priorités.
            nu = valeur
            if len(nu) >= 2 and nu[0] == nu[-1] and nu[0] in ("'", '"'):
                nu = nu[1:-1]
            out.append(f"{code}:sha8={hashlib.sha256(nu.encode('utf-8')).hexdigest()[:8]}")
    return out


def _env_truthy(name: str) -> bool:
    return os.environ.get(name, "").strip().lower() in ("1", "true", "yes", "on")


# Fix round-1 (finding R2/C5) : SANS log d'armement, « flag ON mais cas jamais
# rencontré » et « flag jamais armé » sont INDISTINGUABLES dans journald — on
# peut conclure à tort qu'un correctif est mort. Chaque run logge donc l'état
# EXACT des flags de fidélité et de pack qu'il a lus (env pur, lu à chaque run).
_OBSERVED_FLAGS = (
    "ARAC_CORTEX_RUNREF_LENIENT",
    "ARAC_CORTEX_EMPTY_DROP_TOLERANT",
    "ARAC_CORTEX_UID_NEARMATCH",
    "ARAC_CORTEX_DEDUP_UID_STRICT",
    "ARAC_CORTEX_FORCE_MANUAL",
    "ARAC_PACK_DROP_EMPTY",
    "ARAC_PACK_STRICT_BOUNDARIES",
    "ARAC_PACK_SOURCE_FAIR",
    "ARAC_PACK_FILL_FLOOR",
    "ARAC_VALUE_GATE_SHADOW",
    # Fix round-2 (finding F7) : flag BOOLÉEN du chemin cortex, lu par
    # `dispose._coverage_v2_enabled()` — il change la disposition terminale
    # (park vs drain+exclusion low_yield) et il est ARMÉ EN PROD. Son
    # absence ici laissait ouvert, pour le seul flag de disposition réellement
    # actif pendant le soak, le trou que R2 était censé fermer.
    "ARAC_DISPOSE_COVERAGE_V2",
    # Filtre de secrets découplé du mode deux passes + mode deux passes lui-même :
    # le retour arrière (une passe) doit rester démontrable dans le journal d'armement.
    "ARAC_CORTEX_SECRET_FILTER",
    "ARAC_CORTEX_TWO_PASS",
)
# Compteurs de fidélité produits par `contract.validate_document` (clés
# ABSENTES quand rien n'a été toléré/réparé -> aucun bruit flag OFF).
_FIDELITY_KEYS = (
    "_runref_lenient_count", "_runref_declared_sha8",
    "_empty_ids_tolerated_count", "_empty_ids_tolerated",
    "_uid_nearmatch_count", "_uid_nearmatch_repairs",
)


def _flags_armed() -> dict[str, Any]:
    """État des flags observés — valeur brute pour les non-booléens (budget,
    caps : `ARAC_PACK_*` numériques ne sont pas dans la liste), booléen sinon."""
    return {name: _env_truthy(name) for name in _OBSERVED_FLAGS}


def _fidelity_counters(doc: dict[str, Any]) -> dict[str, Any]:
    """Compteurs de fidélité présents dans le document nettoyé (vide si aucun
    correctif n'a agi — cas nominal et cas « tous flags OFF »)."""
    return {k: doc[k] for k in _FIDELITY_KEYS if k in doc}


#: Nom de la variable qui porte les HEURES de digestion, et son repli.
#: C'est la MÊME variable que celle dont le bootstrap tire les ``OnCalendar=``
#: de la minuterie systemd : la minuterie tire, ce module doit reconnaître le
#: coup de feu. Deux listes d'heures — une dans l'unité, une dans le code —
#: n'auraient aucune raison de rester d'accord.
CYCLES_ENV = "ARAC_CYCLES"
CYCLES_FALLBACK = "04:00 13:00 21:00"

#: Combien de temps AVANT et APRÈS l'heure déclarée un tir compte encore comme
#: ce créneau-là. Le retard toléré est plus généreux que l'avance : une
#: minuterie ``Persistent=true`` rattrape APRÈS coup (machine éteinte, service
#: retardé), elle n'anticipe jamais.
_AVANCE_MIN = 2 * 60
_RETARD_MIN = 4 * 60


def declared_cycles() -> tuple[tuple[int, int], ...]:
    """Les heures de digestion déclarées, en (heure, minute), triées.

    Lue à chaque appel, comme le fuseau : changer la cadence ne demande pas de
    redémarrer le service. Une valeur illisible retombe sur le trio par défaut
    plutôt que de faire tomber le cycle — une liste d'heures mal écrite est une
    faute de configuration, pas une panne du cerveau.
    """
    brut = (os.environ.get(CYCLES_ENV) or "").strip() or CYCLES_FALLBACK
    heures: set[tuple[int, int]] = set()
    for jeton in brut.replace(",", " ").split():
        try:
            h, _, m = jeton.partition(":")
            hh, mm = int(h), int(m or 0)
        except ValueError:
            continue
        if 0 <= hh <= 23 and 0 <= mm <= 59:
            heures.add((hh, mm))
    if not heures:
        heures = {(4, 0), (13, 0), (21, 0)}
    return tuple(sorted(heures))


def resolve_slot(now_utc: datetime | None = None) -> tuple[str, str]:
    """(trigger, slot_key) — le créneau déclaré le plus proche, sinon `manual`.

    DEUX CHOSES SONT LUES, PAS GRAVÉES
    ----------------------------------
    1. Le FUSEAU (``cycle_tz()``) : « la nuit » doit être la nuit de celui à qui
       le cerveau appartient, pas celle du pays où ce fichier a été écrit.
    2. Les HEURES (``declared_cycles()``) : elles portaient les créneaux d'une
       seule installation — 04:00 / 13:00 / 21:00, en dur. La documentation
       promet pourtant ``ARAC_CYCLES`` réglable, et le bootstrap en tire la
       minuterie. Qui déclarait ``ARAC_CYCLES="09:00 18:00"`` voyait donc sa
       minuterie tirer à 09:00 et ce module répondre ``manual@<minute>`` : le
       slot_key n'était plus unique par jour, et comme la minuterie porte
       ``Persistent=true``, le rattrapage et le tir nominal obtenaient DEUX
       reçus distincts — deux cycles payants là où il n'en fallait qu'un.

    Le créneau retenu est le déclaré le plus proche parmi ceux dont la fenêtre
    contient l'instant. Une fenêtre ne franchit jamais minuit local : le
    slot_key porte la DATE locale, et un créneau qui déborderait sur le
    lendemain entrerait en collision avec celui du lendemain.
    """
    now = (now_utc or datetime.now(timezone.utc)).astimezone(cycle_tz())
    # Valve manuelle (« consolider maintenant ») : slot manuel unique à la
    # minute — ne consomme JAMAIS un créneau déclaré, utile après ré-armement
    # pour ne pas attendre le prochain cycle.
    manuel = f"manual@{now.astimezone(timezone.utc).strftime('%Y-%m-%dT%H:%M')}"
    if os.environ.get("ARAC_CORTEX_FORCE_MANUAL", "").strip().lower() in ("1", "true", "yes"):
        return "manual", manuel

    minute_du_jour = now.hour * 60 + now.minute
    meilleur: tuple[int, str] | None = None
    for hh, mm in declared_cycles():
        cible = hh * 60 + mm
        debut = max(cible - _AVANCE_MIN, 0)
        fin = min(cible + _RETARD_MIN, 24 * 60)
        if not (debut <= minute_du_jour < fin):
            continue
        ecart = abs(minute_du_jour - cible)
        if meilleur is None or ecart < meilleur[0]:
            meilleur = (ecart, f"circadian_{hh:02d}{mm:02d}")
    if meilleur is None:
        return "manual", manuel
    trig = meilleur[1]
    return trig, f"{trig}@{now.strftime('%Y-%m-%d')}"


# ---------------------------------------------------------------------------
# Mode DEUX PASSES (ARAC_CORTEX_TWO_PASS, défaut 0 = comportement inchangé).
# Passe 1 (variante A) -> passe 2 (révision B3, candidat = stdout brut de la
# passe 1) -> validate_document -> dispose. Jamais de dispose de la passe 1
# SEULE, sauf REPLI : si la passe 2 échoue après une passe 1 valide, on dispose
# la passe 1 (trace `two_pass_fallback`) — le curseur avance, aucune re-dépense.
# ---------------------------------------------------------------------------
_TWO_PASS_EST1_MAX = 80_000          # passe 1 estimée >= 80 k : pack refusé
_TWO_PASS_P2_OVERHEAD = 15_000       # système passe 2 + gabarit, au-delà de la passe 1
_TWO_PASS_CANDIDATE_MAX_TOKENS = 10_000  # taille max projetée du candidat (passe 1 -> passe 2)
_TWO_PASS_P2_MIN_REMAINING_SEC = 300     # la passe 2 ne démarre que s'il reste >= 300 s
_TWO_PASS_PACK_BUDGET_DEFAULT = 40_000
_TWO_PASS_MAX_SEC_DEFAULT = 700      # budget temps des 2 passes ; borné aussi par ARAC_MAX_AI_RUNTIME_SECONDS (900)

# Échéances ABSOLUES du run. Le run démarre à l'entrée de `run_cycle` (préparation
# comprise : registre projet, liens, préflight, pack) ; systemd le tue à TimeoutStartSec (1200) et
# SpendGuard refuse tout spawn passé `max_runtime_sec` depuis `open_run`. Chaque spawn reçoit donc
# MIN(temps restant avant l'échéance systemd − marge de disposition, temps restant du plafond du
# guard) : jamais un timeout qui dépasse ce qui reste, et la disposition garde sa marge.
_START_TIMEOUT_SEC_DEFAULT = 1200    # = TimeoutStartSec de arac-curator-batch.service
_DISPOSE_MARGIN_SEC_DEFAULT = 180    # réservé à la disposition + alertes après le dernier spawn
_P1_MIN_REMAINING_SEC = 120          # sous ce reste, aucune passe 1 n'est lancée
_P1_MAX_SELECTION_ROUNDS = 8         # reconstructions max du pack (réduction / exclusion de tranches parquées)


def _int_env(name: str, default: int) -> int:
    raw = os.environ.get(name, "").strip()
    try:
        val = int(raw) if raw else default
    except ValueError:
        return default
    return val if val > 0 else default


def _two_pass_pack_budget() -> int:
    return _int_env("ARAC_CORTEX_TWO_PASS_PACK_BUDGET", _TWO_PASS_PACK_BUDGET_DEFAULT)


def _two_pass_max_sec() -> int:
    return _int_env("ARAC_CORTEX_TWO_PASS_MAX_SEC", _TWO_PASS_MAX_SEC_DEFAULT)


def _two_pass_time_budget(guard) -> int:
    """Budget temps TOTAL des deux passes = la plus petite de ARAC_CORTEX_TWO_PASS_MAX_SEC
    et de ARAC_MAX_AI_RUNTIME_SECONDS (garde du run) : jamais de dépassement de l'une ou l'autre."""
    cap = getattr(getattr(guard, "config", None), "max_runtime_sec", None)
    budget = _two_pass_max_sec()
    return min(budget, int(cap)) if cap else budget


def _run_deadline(t_run0: float, t_open: float, guard) -> float:
    """Échéance ABSOLUE (horloge monotonic) au-delà de laquelle aucun spawn ne doit courir :
    le plus tôt de (début du run + TimeoutStartSec − marge de disposition >= 180 s) et
    (ouverture du run par le guard + `max_runtime_sec`)."""
    margin = max(_DISPOSE_MARGIN_SEC_DEFAULT, _int_env("ARAC_CORTEX_DISPOSE_MARGIN_SEC", _DISPOSE_MARGIN_SEC_DEFAULT))
    systemd_deadline = t_run0 + _int_env("ARAC_CORTEX_START_TIMEOUT_SEC", _START_TIMEOUT_SEC_DEFAULT) - margin
    cap = getattr(getattr(guard, "config", None), "max_runtime_sec", None)
    return min(systemd_deadline, t_open + int(cap)) if cap else systemd_deadline


def _two_pass_gate(guard, est1: int, n_items: int):
    """Garde AVANT la passe 1 : jamais de passe 1 payée sans place pour la passe 2.
    Projection passe 2 = est1 + 15 k + taille max candidat ; refus -> skip propre."""
    if est1 >= _TWO_PASS_EST1_MAX:
        return sg.Decision(False, "two_pass_pack_too_large",
                           f"passe 1 estimée {est1} >= {_TWO_PASS_EST1_MAX} tokens.",
                           {"est1": est1})
    est2_proj = est1 + _TWO_PASS_P2_OVERHEAD + _TWO_PASS_CANDIDATE_MAX_TOKENS
    gate = guard.before_spawn(est1 + est2_proj)
    if not gate.allowed:
        return gate
    # Deux spawns : le plafond spawns/jour doit laisser la place à la passe 2.
    snapshot = getattr(getattr(guard, "ledger", None), "snapshot", None)
    if callable(snapshot):
        snap = snapshot(datetime.now(timezone.utc))
        max_spawns = getattr(getattr(guard, "config", None), "max_spawns_per_day", None)
        if max_spawns is not None and int(snap.get("spawns", 0)) + 2 > int(max_spawns):
            return sg.Decision(False, "daily_spawns_exhausted",
                               f"2 spawns requis ({snap.get('spawns')}+2>{max_spawns}).")
    return gate


def _redact_atom(atom: Any, index: int | None = None, conversation_index: int | None = None) -> Any:
    """Atome d'une sortie LLM destinée à une archive : suspect (contrôle STRUCTUREL, champs reliés) ->
    métadonnées + INDICES de position (conversation, atome) seulement. Le `conversation_uid` écrit par
    le modèle n'est PAS recopié : non validé contre le pack (l'archive précède la validation), il peut
    porter un secret. Aucune empreinte."""
    patterns = secret_filter.detect_atom(atom)
    if patterns:
        meta = dispose.suspect_metadata(atom, patterns, atom_index=index)
        if conversation_index is not None:
            meta["conversation_index"] = conversation_index
        return meta
    return _mask_json_value(atom)


def _mask_json_value(node: Any, conversation_index: int | None = None) -> Any:
    if isinstance(node, str):
        return secret_filter.mask(node)
    if isinstance(node, dict):
        out: dict[str, Any] = {}
        for k, v in node.items():
            if k == "atoms" and isinstance(v, list):
                out[k] = [_redact_atom(a, i, conversation_index) for i, a in enumerate(v)]
            elif k == "conversations" and isinstance(v, list):
                out[k] = [_mask_json_value(c, ci) for ci, c in enumerate(v)]
            else:
                out[k] = _mask_json_value(v)
        return out
    if isinstance(node, list):
        return [_mask_json_value(v) for v in node]
    return node


def _mask_json_safe(text: str) -> str:
    """Masque les secrets d'un stdout SANS casser son JSON : si un objet/tableau JSON
    parseable s'y trouve, on parse, redige les atomes suspects (métadonnées + empreintes), masque
    chaque autre chaîne, re-sérialise ; le texte autour est masqué à part. Sinon masque « lâche »
    qui détecte à travers la structure JSON mais ne traverse jamais un guillemet."""
    candidates = [(0, len(text))]
    for opener, closer in (("{", "}"), ("[", "]")):
        i, j = text.find(opener), text.rfind(closer)
        if 0 <= i < j:
            candidates.append((i, j + 1))
    for a, b in candidates:
        try:
            parsed = json.loads(text[a:b])
        except ValueError:
            continue
        if isinstance(parsed, (dict, list)):
            return (secret_filter.mask(text[:a])
                    + json.dumps(_mask_json_value(parsed), ensure_ascii=False)
                    + secret_filter.mask(text[b:]))
    return secret_filter.mask_loose(text)


def _archive_text(text: str, filter_on: bool) -> str:
    """Filtre OFF : sortie brute telle quelle. Filtre ON (`review_queue.secret_filter_enabled`) :
    MASQUÉE (secrets ; atomes suspects réduits à métadonnées + empreintes) avant toute écriture,
    sans casser un JSON parseable."""
    return _mask_json_safe(text) if filter_on else text


def _safe_errors(errors: list[Any], filter_on: bool) -> list[Any]:
    """Messages de diagnostic (reçu, journal) : filtre ON, tout message où le détecteur trouve un
    secret est remplacé par « redacted » (sans empreinte)."""
    if not filter_on:
        return errors
    out: list[Any] = []
    for e in errors:
        if isinstance(e, str) and secret_filter.detect(e):
            out.append("redacted")  # sans empreinte : un hash d'un secret court se retrouve par énumération
        else:
            out.append(e)
    return out


def _mask_doc_free_text(doc: dict[str, Any]) -> None:
    """Masque en place les textes libres du document (skips[].excerpt, audit_summary)."""
    if isinstance(doc.get("audit_summary"), str):
        doc["audit_summary"] = secret_filter.mask(doc["audit_summary"])
    for conv in doc.get("conversations") or []:
        for sk in (conv.get("skips") or []) if isinstance(conv, dict) else []:
            if isinstance(sk, dict) and isinstance(sk.get("excerpt"), str):
                sk["excerpt"] = secret_filter.mask(sk["excerpt"])


_PASS1_RETENTION_SEC = 7 * 24 * 3600


def _purge_pass1_copies(directory: str, *, now: float | None = None) -> int:
    """Supprime les copies de passe 1 de plus de 7 jours, DANS ce dossier uniquement
    (fichiers réguliers `*.json`, jamais de lien symbolique ni de sous-dossier)."""
    cutoff = (now if now is not None else time.time()) - _PASS1_RETENTION_SEC
    removed = 0
    try:
        for name in os.listdir(directory):
            path = os.path.join(directory, name)
            if (name.endswith(".json") and os.path.isfile(path) and not os.path.islink(path)
                    and os.path.getmtime(path) < cutoff):
                os.unlink(path)
                removed += 1
    except OSError as e:
        _log("cortex.two_pass_p1_purge_failed", error=raison(e))
    return removed


def _archive_pass1(slot_key: str, stdout1: str) -> str | None:
    """Copie MASQUÉE (JSON préservé) de la sortie de la passe 1 dans le runtime dir : fichier
    0600, dossier 0700, purge des copies > 7 jours à chaque run. Best-effort."""
    try:
        runtime_dir = os.environ.get("ARAC_BRAIN_RUNTIME_DIR", sg.DEFAULT_RUNTIME_DIR)
        d = os.path.join(runtime_dir, "cortex-pass1")
        os.makedirs(d, mode=0o700, exist_ok=True)
        _purge_pass1_copies(d)
        path = os.path.join(d, re.sub(r"[^A-Za-z0-9._-]+", "_", slot_key) + ".json")
        fd = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_TRUNC | getattr(os, "O_NOFOLLOW", 0), 0o600)
        with os.fdopen(fd, "w", encoding="utf-8") as fh:
            fh.write(_mask_json_safe(stdout1))
        os.chmod(path, 0o600)
        return path
    except Exception as e:  # noqa: BLE001 — archive best-effort
        _log("cortex.two_pass_p1_archive_failed", error=raison(e))
        return None


async def _two_pass_second_pass(
    *, guard, built: dict[str, Any], slot_key: str, model: str, stdout1: str,
    est1: int, dur1: float, t0: float, deadline: float | None = None,
) -> tuple[str, dict[str, Any]]:
    """Passe 2 + REPLI. Retourne (stdout à valider/disposer, trace). Jamais d'exception
    métier : tout échec de la passe 2 -> stdout de la passe 1 + `two_pass_fallback`."""
    trace: dict[str, Any] = {"two_pass": True, "est_tokens_p1": est1,
                             "duration_sec_p1": round(dur1, 1), "fallback": False}
    # Passe 1 d'abord VALIDÉE (extract + validate_document) : sinon AUCUNE passe 2 ; la sortie
    # suit alors EXACTEMENT le chemin flag 0 d'une sortie invalide (ContractError ->
    # quarantined, éligible à la bisection anti-poison) dans le code appelant.
    try:
        contract.validate_document(
            contract.extract_json_object(stdout1), expected_run_ref=slot_key,
            presented=built["presented"])
    except Exception:  # noqa: BLE001 — le caller rejoue la même validation et classe l'erreur
        trace["pass1_invalid"] = True
        _log("cortex.two_pass_pass1_invalid", slot_key=slot_key)
        return stdout1, trace
    p1_path = _archive_pass1(slot_key, stdout1)
    if p1_path:
        trace["pass1_archive"] = p1_path

    def _fallback(reason: str) -> tuple[str, dict[str, Any]]:
        trace.update({"fallback": True, "two_pass_fallback": reason})
        _log("cortex.two_pass_fallback", slot_key=slot_key, reason=reason)
        return stdout1, trace

    remaining = _two_pass_time_budget(guard) - (time.monotonic() - t0)
    if deadline is not None:
        # Échéance ABSOLUE du run (préparation + P1 + archive déjà écoulées, marge de disposition réservée).
        remaining = min(remaining, deadline - time.monotonic())
    if remaining < _TWO_PASS_P2_MIN_REMAINING_SEC:
        return _fallback(f"time_remaining_{int(remaining)}s")
    system2 = CORTEX_PASS2_SYSTEM_PROMPT.format(
        run_ref=slot_key, valid_scopes=_VALID_SCOPES_BLOCK)
    prompt2 = CORTEX_PASS2_USER_TEMPLATE.format(
        known_atoms_block=built["known_atoms_block"],
        conversations_block=built["conversations_block"],
        candidate_document=stdout1)
    est2 = count_tokens(system2) + count_tokens(prompt2)
    trace["est_tokens_p2"] = est2
    gate2 = guard.before_spawn(est2)
    if not gate2.allowed:
        return _fallback(f"guard:{gate2.code}")
    # items=0 : les conversations ne sont comptées qu'UNE fois par run (passe 1).
    guard.record_spawn(tokens=est2, duration_sec=0, items=0)
    _log("cortex.spawning_pass2", est_tokens=est2, remaining_sec=int(remaining))
    try:
        res2 = await run_claude_subprocess(
            prompt2, timeout_sec=int(min(guard.config.per_spawn_timeout_sec, remaining)),
            model=model, no_tools=True, system_prompt=system2)
    except Exception as e:  # noqa: BLE001 — le repli prime sur tout échec de passe 2
        return _fallback(f"p2_crash:{type(e).__name__}")
    trace["duration_sec_p2"] = round(float(res2.get("duration_ms") or 0) / 1000.0, 1)
    out2 = res2.get("stdout") or ""
    doc2_ok = False
    if res2.get("ok") and res2.get("exit_code") == 0:
        try:
            doc2 = contract.extract_json_object(out2)
            contract.validate_document(
                doc2, expected_run_ref=slot_key, presented=built["presented"])
            doc2_ok = True
        except Exception:  # noqa: BLE001 — JSON/contrat invalide -> repli
            doc2_ok = False
    cls2 = guard.classify_output(stdout=res2.get("stdout"), stderr=res2.get("stderr"),
                                 exit_code=res2.get("exit_code", -1),
                                 stdout_is_contract=doc2_ok)
    if doc2_ok and not cls2.get("stop"):
        return out2, trace
    if cls2.get("stop"):
        reason = f"p2_{cls2.get('kind')}"
    elif not res2.get("ok"):
        reason = f"p2_exit_{res2.get('exit_code')}"
    else:
        reason = "p2_invalid_contract"
    return _fallback(reason)


# ---------------------------------------------------------------------------
# Backoff PERSISTANT par signature de pack après échec de spawn P1.
# Un timeout / spawn KO laisse les curseurs intacts : sans mémoire, le même pack serait repayé à
# chaque tick jusqu'aux plafonds du jour, puis le lendemain. Compteur durable dans un fichier
# runtime (aucune migration) : {signature: {count, last_ts}} ; backoff exponentiel entre deux essais,
# PARKING du pack après N échecs (TTL), jamais de perte de données (curseurs intouchés) et jamais
# de conversations déclarées fautives : un pack bloqué est RÉDUIT (moitié) pour que le reste avance.
# ---------------------------------------------------------------------------
_P1_PARK_AFTER_DEFAULT = 3
_P1_BACKOFF_BASE_SEC_DEFAULT = 1800
_P1_BACKOFF_CAP_SEC = 6 * 3600
_P1_PARK_TTL_SEC_DEFAULT = 24 * 3600
# Quarantaine de CONTRAT d'un pack d'UNE conversation (le spawn a abouti mais la sortie est invalide) :
# la bisection ne peut pas descendre plus bas, donc même backoff/parking que l'échec de spawn, mais
# parking dès la 2e quarantaine (chaque run coûte ~24 k tokens).
_P1_QUARANTINE_PARK_AFTER_DEFAULT = 2
_P1_STATE_RETENTION_SEC = 7 * 24 * 3600


def _p1_state_path() -> str:
    runtime_dir = os.environ.get("ARAC_BRAIN_RUNTIME_DIR", sg.DEFAULT_RUNTIME_DIR)
    return os.path.join(runtime_dir, "cortex-p1-failures.json")


def _p1_load(now: float) -> dict[str, dict[str, float]]:
    """État durable (best-effort : illisible/absent = vide). Entrées périmées purgées."""
    try:
        with open(_p1_state_path(), encoding="utf-8") as fh:
            raw = json.load(fh)
    except (OSError, ValueError):
        return {}
    if not isinstance(raw, dict):
        return {}
    out: dict[str, dict[str, float]] = {}
    for sig, e in raw.items():
        try:
            count, last = int(e["count"]), float(e["last_ts"])
        except (KeyError, TypeError, ValueError):
            continue
        if now - last <= _P1_STATE_RETENTION_SEC:
            out[str(sig)] = {"count": count, "last_ts": last}
            if e.get("contract") is True:
                out[str(sig)]["contract"] = True  # échec = quarantaine de contrat (seuil de parking propre)
            uids = e.get("uids")
            if isinstance(uids, list) and len(uids) == 1 and isinstance(uids[0], str):
                out[str(sig)]["uids"] = [uids[0]]  # tranche d'UNE conversation : exclusion d'emblée
    return out


def _p1_save(state: dict[str, dict[str, float]]) -> None:
    try:
        path = _p1_state_path()
        os.makedirs(os.path.dirname(path), mode=0o700, exist_ok=True)
        tmp = path + ".tmp"
        fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_TRUNC | getattr(os, "O_NOFOLLOW", 0), 0o600)
        with os.fdopen(fd, "w", encoding="utf-8") as fh:
            json.dump(state, fh)
        os.replace(tmp, path)
    except Exception as e:  # noqa: BLE001 — best-effort : ne casse jamais le cycle
        _log("cortex.p1_state_save_failed", error=type(e).__name__)


def _p1_block_reason(state: dict[str, dict[str, float]], sig: str, now: float) -> str | None:
    """`parked` / `backoff` si ce pack ne doit PAS être re-spawné maintenant, sinon None."""
    e = state.get(sig)
    if not e:
        return None
    n, since = int(e["count"]), now - float(e["last_ts"])
    park_after = (_int_env("ARAC_CORTEX_P1_QUARANTINE_PARK_AFTER", _P1_QUARANTINE_PARK_AFTER_DEFAULT)
                  if e.get("contract") else _int_env("ARAC_CORTEX_P1_FAIL_PARK_AFTER", _P1_PARK_AFTER_DEFAULT))
    if n >= park_after:
        return "parked" if since < _int_env("ARAC_CORTEX_P1_PARK_TTL_SEC", _P1_PARK_TTL_SEC_DEFAULT) else None
    base = _int_env("ARAC_CORTEX_P1_BACKOFF_BASE_SEC", _P1_BACKOFF_BASE_SEC_DEFAULT)
    return "backoff" if since < min(base * 2 ** max(0, n - 1), _P1_BACKOFF_CAP_SEC) else None


def _p1_record_failure(sig: str, now: float, uids: list[str] | None = None, *, contract: bool = False) -> int:
    state = _p1_load(now)
    n = int(state.get(sig, {}).get("count", 0)) + 1
    state[sig] = {"count": n, "last_ts": now}
    if contract:
        state[sig]["contract"] = True
    if uids is not None and len(uids) == 1:
        state[sig]["uids"] = [str(uids[0])]
    _p1_save(state)
    return n


def _p1_parked_single_uids(state: dict[str, dict[str, Any]], now: float) -> set[str]:
    """UID des tranches d'UNE conversation actuellement bloquées (backoff/parking) : exclues d'emblée de
    la sélection, pour que la progression vers les saines ne dépende pas de la borne de reconstruction.
    Borné dans le temps par le backoff (6 h max) / le TTL de parking (24 h) de l'entrée."""
    return {e["uids"][0] for sig, e in state.items()
            if e.get("uids") and _p1_block_reason(state, sig, now) is not None}


def _p1_clear(sig: str, now: float) -> None:
    state = _p1_load(now)
    if state.pop(sig, None) is not None:
        _p1_save(state)


def _alert(text: str) -> None:
    """Alerte best-effort — un SEUL émetteur pour tout le cerveau.

    L'envoi passe par ``app.perception.ingest_watchdog.send_telegram``, importé
    normalement. Ce module était auparavant chargé À LA MAIN depuis un chemin
    de fichier construit à l'exécution — un chemin qui n'existe pas dans ce
    dépôt : chaque alerte du moteur tombait donc silencieusement dans
    ``cortex.alert_failed``, et le seul symptôme visible était l'absence
    d'alerte. Un import ordinaire échoue à l'import, pas à l'incident.

    Le résultat ``(ok, detail)`` est LOGGÉ, succès compris : sans log de
    succès, « l'alerte n'est pas partie » et « l'alerte est partie et personne
    ne l'a vue » sont indiscernables dans le journal.
    """
    try:
        from app.perception.ingest_watchdog import send_telegram

        ok, detail = send_telegram(text)
        _log("cortex.alert_sent", ok=bool(ok), detail=detail)
    except Exception as e:  # noqa: BLE001 — l'alerte ne casse jamais le cycle
        _log("cortex.alert_failed", error=raison(e))


def _pack_signature(pack_meta: list[dict[str, Any]]) -> str:
    """Signature déterministe d'un pack (bisection) : hash des
    `(uid, cursor_from, max_id)` de chaque conversation, TRIÉ (ordre-
    indépendant) — deux packs identiques (même sous-ensemble de conversations
    aux mêmes tranches) produisent la MÊME signature quel que soit l'ordre
    dans lequel `build_pack` les a énumérées."""
    key = sorted(
        (str(m.get("uid")), int(m.get("cursor_from") or 0), int(m.get("max_id") or 0))
        for m in pack_meta
    )
    blob = json.dumps(key, sort_keys=True)
    return hashlib.sha256(blob.encode("utf-8")).hexdigest()


async def _bisected_max_conversations(conn, *, default: int, rid: int | None = None) -> int:
    """Bisection anti-poison NON-attribuable : relit les 2
    DERNIERS reçus. Si les deux sont `quarantined`, NON-attribuables
    (`quarantine_attributed_uids` vide/null — une quarantaine attribuable
    punit déjà la conversation coupable, le pack suivant se réduit tout seul
    par backoff, « split gratuit », pas besoin de bisection) ET portent la
    MÊME signature de pack (le pack REPRÉSENTÉ n'a pas bougé), le poison est
    structurel (pas une conversation précise) -> on BISECTE `max_conversations`
    du pack de CE cycle pour l'isoler. Sinon `default` inchangé.

    `rid` (revue adversariale, constat 2) : id du reçu 'started' du run
    COURANT, déjà committé write-ahead par `create_receipt` AVANT cet appel
    (cf `run_cycle`) — SUR UNE AUTRE CONNEXION, donc déjà visible ici. Sans
    l'exclure, `ORDER BY id DESC LIMIT 2` se relit LUI-MÊME comme le reçu le
    plus récent (`status='started'` != `'quarantined'`) -> retourne toujours
    `default`, la bisection anti-poison ne se déclenche JAMAIS. `rid=None`
    (tests hermétiques, ou appel hors `run_cycle`) désactive l'exclusion.
    """
    # Seuls les reçus TERMINAUX pour la bisection ('done'/'quarantined'/
    # 'spawn_failed') sont éligibles : un reçu en cours ('started'/'spawning'/
    # 'disposing') ou sans pack pertinent ('skipped'/'empty') ne doit jamais
    # compter parmi les « 2 derniers ».
    sql = ("SELECT id, status, pack, quarantine_attributed_uids "
           "FROM arac.run_receipts "
           "WHERE status IN ('done', 'quarantined', 'spawn_failed') ")
    params: tuple[Any, ...] = ()
    if rid is not None:
        sql += "AND id <> %s "
        params = (rid,)
    sql += "ORDER BY id DESC LIMIT 2"
    async with conn.cursor() as cur:
        await cur.execute(sql, params)
        rows = await cur.fetchall()
    if len(rows) < 2:
        return default

    metas: list[list[dict[str, Any]]] = []
    for _rid, status, pack, attributed_uids in rows:
        if status != "quarantined" or attributed_uids:
            return default
        if not pack:
            return default
        meta = pack if isinstance(pack, list) else json.loads(pack)
        if not meta:
            return default
        metas.append(meta)

    if _pack_signature(metas[0]) != _pack_signature(metas[1]):
        return default
    n = len(metas[0])
    if n <= 1:
        return default  # déjà minimal, rien à bisecter

    # Bisection NON permanente : les reçus `empty` ne comptent pas comme
    # terminaux, donc les 2 mêmes quarantaines resteraient « les 2 derniers »
    # indéfiniment. Si un reçu `empty` leur est POSTÉRIEUR, la bisection a déjà
    # été tentée sans rien isoler -> on la relâche. Invariant : une bisection
    # s'applique au plus jusqu'au premier run vide.
    newest_quarantined_id = max(int(r[0]) for r in rows)
    empty_sql = ("SELECT id FROM arac.run_receipts "
                 "WHERE status = 'empty' AND id > %s ")
    empty_params: tuple[Any, ...] = (newest_quarantined_id,)
    if rid is not None:
        empty_sql += "AND id <> %s "
        empty_params += (rid,)
    empty_sql += "LIMIT 1"
    async with conn.cursor() as cur:
        await cur.execute(empty_sql, empty_params)
        empty_row = await cur.fetchone()
    if empty_row:
        _log("cortex.bisection_released", empty_receipt_id=empty_row[0],
             quarantined_receipt_id=newest_quarantined_id)
        return default
    return max(1, n // 2)


async def _punish_quarantine(
    conn,
    attributed_uids: list[str],
    pack_meta: list[dict[str, Any]],
    *,
    slot_key: str,
) -> list[str]:
    """Punition après quarantaine : CIBLÉE sur les conversations
    RÉELLEMENT attribuées (jamais tout le pack). `attributed_uids` vide (JSON
    illisible/tronqué…) -> AUCUNE punition. Un uid attribué mais ABSENT de CE
    pack (défense en profondeur — ne devrait pas arriver, `contract.py`
    n'attribue jamais un uid hors `presented`) est IGNORÉ, pas puni.

    Les conversations SAINES du pack (jamais dans `attributed_uids`) ne
    prennent PAS `retry_count + 1` : elles restent éligibles au prochain
    cycle, seul le poison recule en backoff (« split gratuit »).

    Retourne les uids EFFECTIVEMENT punis (logs, `quarantine_attributed_uids`
    du reçu, tests).
    """
    by_uid = {m["uid"]: m for m in pack_meta}
    punished: list[str] = []
    for uid in attributed_uids:
        meta = by_uid.get(uid)
        if meta is None:
            continue
        await dispose.curator_lib_v2.mark_curation_failed(
            conn, meta["conversation_id"],
            error=f"cortex_quarantine_attributed:{slot_key}")
        punished.append(uid)
    return punished


async def _shadow_scan_guarded(conn) -> None:
    """Value-gate SHADOW — enveloppe « jamais bloquante »
    RÉELLEMENT non bloquante (fix round-1) : un échec SQL de `shadow_scan`
    laisse la transaction psycopg AVORTÉE (InFailedSqlTransaction) — sans
    rollback, la requête SUIVANTE du cycle (bisection/pack) crashait : le
    shadow « observabilité pure » cassait tout le cycle (prouvé par repro
    psycopg réel, round 1). Le rollback est lui-même GARDÉ : s'il échoue
    (connexion morte), on logge — le cycle échouera fail-closed sur la
    requête suivante, curseurs intouchés."""
    try:
        await value_gate.shadow_scan(conn)
    except Exception as e:  # noqa: BLE001 — shadow, jamais bloquant
        _log("cortex.value_gate_shadow_failed",
             error=raison(e))
        try:
            await conn.rollback()
        except Exception as re:  # noqa: BLE001 — cf docstring (fail-closed)
            _log("cortex.value_gate_shadow_rollback_failed",
                 error=raison(re))


def _coverage_signals(
    progress: dict[str, Any], slot_key: str,
) -> list[tuple[str, str, list[str]]]:
    """Fonction PURE (fix round-1, régression de visibilité au flip) :
    dérive de `progress` (retour de `dispose_document`) les signaux de
    couverture qui méritent alerte humaine, en (event_log, texte_alerte,
    uids). Trois signaux, PARITÉ de visibilité park/exclusion :

      - `parked`   (flag OFF) : park après 3 omissions — comportement ;
      - `excluded` (flag ON)  : drain-exclusion low_yield — reçu 0023 posé
        par le disposant SANS acked, donc trigger 0029 inerte : SANS cette
        alerte l'exclusion était structurellement invisible (ni Telegram, ni
        audit_log, ni compteur lu) ;
      - `drained`  sans `excluded` (flag ON) : delta présenté drainé au
        seuil mais conversation PROTÉGÉE par la garde atoms_generated>0 —
        elle reste dans le gate ; signalé pour l'audit du soak.

    Les uids sont des identifiants techniques, jamais une PII (V0.107).

    Fix round-2 (finding F8) : les MÉTA-clés réservées de `progress` (préfixe
    `_`, ex. `_fidelity` — jamais un conversation_uid, qui est un UUID) sont
    filtrées EXPLICITEMENT ici, et les entrées non-dict ignorées : le filtrage
    ne repose plus sur la coïncidence « ces valeurs ne portent pas les clés
    lues »."""
    progress = {uid: p for uid, p in progress.items()
                if isinstance(uid, str) and not uid.startswith("_")
                and isinstance(p, dict)}
    out: list[tuple[str, str, list[str]]] = []
    parked = sorted(uid for uid, p in progress.items() if p.get("parked"))
    if parked:
        out.append((
            "cortex.omission_parked",
            f"🧠🅿️ ARAC cortex : conversation(s) PARQUÉE(S) après 3 "
            f"omissions consécutives ({slot_key}) — {', '.join(parked)} "
            f"— ré-armement humain requis (retry_count)",
            parked))
    excluded = sorted(uid for uid, p in progress.items() if p.get("excluded"))
    if excluded:
        out.append((
            "cortex.omission_excluded",
            f"🧠🗂️ ARAC cortex : conversation(s) EXCLUE(S) low-yield "
            f"({slot_key}) — {', '.join(excluded)} — >=3 présentations "
            f"complètes sans atome, curseur avancé au max présenté, reçu "
            f"0023 posé (réversible : exclude_conversation.py --reinclude ; "
            f"contenu conservé raw_messages)",
            excluded))
    drained = sorted(uid for uid, p in progress.items()
                     if p.get("drained") and not p.get("excluded"))
    if drained:
        out.append((
            "cortex.omission_drained_kept",
            f"🧠🚰 ARAC cortex : delta drainé SANS exclusion ({slot_key}) — "
            f"{', '.join(drained)} — seuil d'omissions atteint mais "
            f"atoms_generated>0 (garde dure) : la conversation reste "
            f"éligible pour son contenu futur",
            drained))
    return out


# Artefacts d'outillage reconnus (message géant sans connaissance) : début de
# contenu -> saut du message au lieu du parking. Jamais de regex.
TOOL_ARTIFACT_PREFIXES: tuple[str, ...] = ("Base directory for this skill:",)


_MIN_PREFIX_LEN = 12  # un préfixe trop court risquerait de sauter un vrai message
# Longueur de la tête lue en base (`left(content, N)`) : un préfixe plus long ne
# pourrait jamais correspondre, il est donc refusé explicitement.
_MAX_PREFIX_LEN = 120


def _prefix_fingerprint(prefix: str) -> str:
    """Empreinte courte d'un préfixe reconnu : le journal ne retient aucun
    contenu de message, seulement de quoi retrouver quelle règle a joué."""
    return hashlib.sha256(prefix.encode("utf-8")).hexdigest()[:12]


def _tool_artifact_prefixes() -> tuple[str, ...]:
    """Préfixes reconnus : env `ARAC_OVERSIZED_SKIP_PREFIXES` (séparateur `|`),
    vide/absent = `TOOL_ARTIFACT_PREFIXES`. Préfixe < 12 ou > 120 caractères refusé."""
    raw = os.environ.get("ARAC_OVERSIZED_SKIP_PREFIXES", "").strip()
    parsed = []
    for p in (x.strip() for x in raw.split("|")):
        if not p:
            continue
        if len(p) < _MIN_PREFIX_LEN:
            _log("cortex.oversized_skip_prefix_refused", length=len(p))
            continue
        if len(p) > _MAX_PREFIX_LEN:
            _log("cortex.oversized_skip_prefix_too_long", length=len(p))
            continue
        parsed.append(p)
    return tuple(parsed) or TOOL_ARTIFACT_PREFIXES


async def _record_oversized_messages(
    conn, oversized: list[dict[str, Any]], *, slot_key: str,
) -> str:
    """Traite les messages BLOQUÉS par `pack.build_pack` : un
    message individuellement plus gros que le budget PLEIN ne peut jamais
    être présenté au digesteur -> trace en review-queue humaine + alerte.

    Écriture via `review_queue.insert_review_row` (module
    d'écriture dédié — MIGRÉ depuis l'INSERT ad-hoc) :
    best-effort (une file indisponible ne bloque jamais le cycle), PAS DE
    COMMIT ici (même discipline que `curator_lib_v2` : le caller committe).

    Finding revue sceptique fix-round-1 (ex-cycle.py:233) : cette fonction
    appelait `_alert` (BLOQUANT — hérite du retry, pire-cas ~55 s par
    chat_id) PAR message oversized, TRANSACTION OUVERTE (INSERTs review non
    committés pendant les sleeps, connexion psycopg tenue), dans le budget
    TimeoutStartSec=1200 déjà consommé par le spawn (900 s) -> risque de
    SIGTERM mid-run = créneau circadien brûlé (aggrave). Désormais :
    AUCUN _alert ici — la fonction RETOURNE un texte d'alerte AGRÉGÉ (une
    seule alerte quel que soit le nombre de messages, pire-cas ×1 au lieu de
    ×n) que le caller envoie APRÈS `conn.commit()` (plus jamais de sleep
    réseau transaction ouverte).

    `scope`/`kind`/`proposed_atom` sont NOT NULL sur la table mais n'ont pas
    de sens ici (le message n'a jamais atteint la digestion) : placeholders
    documentés `scope=PLACEHOLDER_SCOPE`, `kind="oversized_message"`, `proposed_atom`
    = le détail du message écarté (id/taille/tokens estimés — jamais son
    contenu brut).
    """
    skipped_ids: set[tuple[str, int]] = set()
    parked_ids: set[tuple[str, int]] = set()
    for om in oversized:
        # Dédoublonnage : une seule ligne `pending` par (conversation, message)
        # — sinon 1 INSERT par run pour le même message.
        async with conn.cursor() as cur:
            await cur.execute(
                "SELECT 1 FROM arac.digestion_review_queue "
                "WHERE conversation_uid = %s AND kind = 'oversized_message' "
                "AND status = 'pending' "
                "AND proposed_atom->>'message_id' = %s LIMIT 1",
                (om["uid"], str(int(om["message_id"]))),
            )
            already = await cur.fetchone()
        if already:
            _log("cortex.oversized_already_queued",
                 uid=om["uid"], message_id=om["message_id"])
        else:
            await review_queue.insert_review_row(
                conn, slot_key, om["uid"], "oversized_message",
                {"message_id": om["message_id"], "chars": om["chars"],
                 "est_tokens": om["est_tokens"]},
                None, PLACEHOLDER_SCOPE, "oversized_message",
            )
        # Artefact d'outillage reconnu : saut du seul message (curseur), sans parking.
        async with conn.cursor() as cur:
            await cur.execute(
                "SELECT left(content, %s) FROM arac.raw_messages "
                "WHERE id = %s AND role = 'user'",
                (_MAX_PREFIX_LEN, om["message_id"]),
            )
            head_row = await cur.fetchone()
        head = (head_row[0] or "").lstrip() if head_row else ""
        matched = next((p for p in _tool_artifact_prefixes()
                        if head.startswith(p)), None)
        if matched is not None:
            skipped = await curator_lib_v2.skip_tool_artifact_message(
                conn, om["uid"], om["message_id"])
            if skipped == 1:
                async with conn.cursor() as cur:
                    await cur.execute(
                        "UPDATE arac.digestion_review_queue "
                        "SET status = 'reviewed_dropped' "
                        "WHERE conversation_uid = %s "
                        "AND kind = 'oversized_message' AND status = 'pending' "
                        "AND proposed_atom->>'message_id' = %s",
                        (om["uid"], str(int(om["message_id"]))),
                    )
                # Journal : empreinte du préfixe, jamais le contenu du message.
                _log("cortex.oversized_tool_artifact_skipped",
                     uid=om["uid"], message_id=om["message_id"],
                     prefix_sha=_prefix_fingerprint(matched))
                skipped_ids.add((om["uid"], om["message_id"]))
                continue
            _log("cortex.oversized_tool_artifact_not_head_or_gap",
                 uid=om["uid"], message_id=om["message_id"],
                 prefix_sha=_prefix_fingerprint(matched))
        # Parking : la conversation ne monopolise plus le gate (curseur intouché).
        parked_rows = await curator_lib_v2.park_oversized_conversation(
            conn, om["uid"], om["message_id"])
        if isinstance(parked_rows, int) and parked_rows >= 1:
            parked_ids.add((om["uid"], om["message_id"]))
        else:
            _log("cortex.oversized_park_not_applied",
                 uid=om["uid"], message_id=om["message_id"])
    items = " ; ".join(
        f"conversation={om['uid']} message_id={om['message_id']} "
        f"~{om['est_tokens']} tokens ({om['chars']} chars) "
        + ("sauté (artefact d'outillage, curseur avancé)"
           if (om["uid"], om["message_id"]) in skipped_ids
           else "parqué 7 j (curseur gelé)"
           if (om["uid"], om["message_id"]) in parked_ids
           else "parking non appliqué")
        for om in oversized
    )
    return (f"🧠📦 ARAC cortex : {len(oversized)} message(s) surdimensionné(s) "
            f"({slot_key}) — {items} — voir "
            f"arac.digestion_review_queue")


async def run_cycle() -> int:
    t_run0 = time.monotonic()  # début du run : la préparation avant P1 consomme déjà TimeoutStartSec
    # Moindre privilège : le cortex EST l'agent (receipts RW, curseur UPDATE,
    # brut SELECT) — jamais le rôle app (qui, lui, a INSERT sur le brut).
    dsn = os.environ.get("DATABASE_URL_AGENT") or os.environ.get("DATABASE_URL_APP")
    if not dsn:
        _log("cortex.no_dsn")
        return 2

    # Couche de liens projet (P-V6-017) : rafraîchir le registre de projet AVANT le spend
    # gate -> frais même quand l'IA payante est OFF (état nominal). Best-effort, connexion
    # séparée (autocommit) : ne casse JAMAIS le cortex. Coût 0 (embeddings déjà stockés).
    try:
        from app.services import project_registry as _projreg  # noqa: E402
        async with await psycopg.AsyncConnection.connect(dsn, autocommit=True) as _rconn:
            _rstats = await _projreg.recompute(_rconn)
        _log("project_registry.recompute", **_rstats)
    except Exception as _rexc:  # noqa: BLE001 — best-effort, jamais bloquant
        _log("project_registry.recompute_failed", error=type(_rexc).__name__)

    # Couche de liens atome<->atome — TROIS types, dont un INFÉRÉ :
    # `supersedes` et `same_thread` (certains), plus `semantic_neighbor`
    # (mutual-kNN, θ=0.25). Ce commentaire disait « increment 1 : arêtes
    # CERTAINES only » et « semantic_neighbor = inc.2 » : l'increment 2 est
    # arrivé, et `recompute` écrit les trois. Voir `app/services/atom_links.py`.
    # AVANT le spend gate -> frais même IA OFF. Best-effort, connexion séparée
    # (autocommit ; `recompute` ouvre sa propre transaction atomique) : ne casse
    # JAMAIS le cortex. Coût IA 0 (les embeddings sont déjà en base).
    try:
        from app.services import atom_links as _atomlinks  # noqa: E402
        async with await psycopg.AsyncConnection.connect(dsn, autocommit=True) as _lconn:
            _lstats = await _atomlinks.recompute(_lconn)
        _log("atom_links.recompute", **_lstats)
    except Exception as _lexc:  # noqa: BLE001 — best-effort, jamais bloquant
        _log("atom_links.recompute_failed", error=type(_lexc).__name__)

    trigger, slot_key = resolve_slot()
    model = _DEFAULT_MODEL
    ledger = sg.RunReceiptLedger(dsn)
    guard = sg.SpendGuard(sg.BudgetConfig.from_env(), ledger,
                          env_file=chemin_du_coffre())

    env_allow = _env_truthy("ARAC_ALLOW_PAID_AI")
    async with await psycopg.AsyncConnection.connect(dsn) as conn:
        config_enabled = await paid_ai_flag.read_paid_ai_enabled_async(conn)

        decision = guard.open_run(env_allow=env_allow, config_enabled=config_enabled)
        _log("cortex.preflight", allowed=decision.allowed, code=decision.code,
             trigger=trigger, slot_key=slot_key,
             **({"remede": decision.remede} if decision.remede else {}))
        # Armement (C5) : joignable au run par `slot_key`, émis AVANT toute
        # branche de sortie -> un flag armé sans effet reste démontrable.
        _log("cortex.flags_armed", slot_key=slot_key, **_flags_armed())
        if not decision.allowed:
            # UN CYCLE QUI NE FAIT RIEN DOIT DIRE POURQUOI, EN FRANÇAIS.
            # Le code seul (`master_switch_config_off`) n'apprend rien à qui
            # vient de taper `systemctl start` : la phrase et le geste
            # partent dans le journal, à côté du code.
            _dire_le_refus(decision)
            rid = ledger.create_receipt(slot_key=slot_key, trigger=trigger,
                                        model=model, status="skipped",
                                        skip_reason=decision.code)
            if rid is None:
                _dire_le_creneau_deja_pris(slot_key)
            return 0

        # LE VRAI PRÉREQUIS DE LA CURATION, CONSTATÉ AVANT DE RÉSERVER QUOI
        # QUE CE SOIT. Sans le binaire, le pack serait construit, le reçu
        # passerait en `spawning`, la dépense serait écrite en write-ahead —
        # et le spawn échouerait quatre fois en FileNotFoundError, lu comme un
        # « swap npm transitoire ». Un prérequis absent doit se dire par son
        # nom, pas se déguiser en incident passager.
        dispo, chemin_claude, remede_claude = claude_cli.curation_disponible()
        if not dispo:
            _log("cortex.curation_binaire_absent", chemin=chemin_claude,
                 remede=remede_claude, slot_key=slot_key)
            logger.error("ARAC cortex — %s", remede_claude)
            _alert(f"🧠🔌 ARAC cortex : la curation ne peut pas démarrer "
                   f"({slot_key}) — binaire introuvable : {chemin_claude}. "
                   f"{remede_claude}")
            ledger.create_receipt(slot_key=slot_key, trigger=trigger,
                                  model=model, status="skipped",
                                  skip_reason="curation_binaire_absent")
            return 0

        t_open = time.monotonic()  # ouverture du run côté guard (départ de `max_runtime_sec`)
        rid = ledger.create_receipt(slot_key=slot_key, trigger=trigger, model=model)
        if rid is None:
            _dire_le_creneau_deja_pris(slot_key)
            return 0

        # Value-gate en SHADOW LOG-ONLY, flag OFF par
        # défaut : score le backlog pending (lecture seule stricte) et logge
        # les candidats would-be-excluded pour VOTRE revue, AVANT tout
        # armement (l'exclusion réelle n'est pas implémentée). Un échec
        # du scan ne casse JAMAIS le cycle (observabilité pure).
        if _env_truthy("ARAC_VALUE_GATE_SHADOW"):
            await _shadow_scan_guarded(conn)

        max_conversations = await _bisected_max_conversations(
            conn, default=pack_mod.DEFAULT_MAX_CONVERSATIONS, rid=rid)
        if max_conversations != pack_mod.DEFAULT_MAX_CONVERSATIONS:
            _log("cortex.pack_bisected", max_conversations=max_conversations)
        two_pass = _env_truthy("ARAC_CORTEX_TWO_PASS")
        # Filtre de secrets : découplé du mode deux passes (ARAC_CORTEX_SECRET_FILTER ; le mode deux
        # passes l'implique encore) — le retour arrière vers une passe garde la protection.
        sf_on = review_queue.secret_filter_enabled()

        p1_state = _p1_load(time.time())
        parked_uids: set[str] = _p1_parked_single_uids(p1_state, time.time())

        async def _build(max_conv: int) -> dict[str, Any]:
            kw: dict[str, Any] = {"max_conversations": max_conv}
            if two_pass:
                kw["budget_tokens"] = _two_pass_pack_budget()
            if parked_uids:
                kw["exclude_uids"] = frozenset(parked_uids)
            return await pack_mod.build_pack(conn, **kw)

        built = await _build(max_conversations)

        # Backoff persistant par signature de pack (échecs de spawn P1 passés). Un pack bloqué est
        # RÉDUIT de moitié (son PRÉFIXE : cela isole la tranche fautive, cela ne sélectionne pas les
        # suivantes). Une conversation ISOLÉE dont la signature est parquée est alors ÉCARTÉE de la
        # sélection de ce cycle (`exclude_uids`) et le pack est reconstruit à pleine taille : les
        # conversations saines suivantes sont traitées. Les curseurs de la tranche parquée ne bougent
        # pas (elle redevient éligible à la fin du backoff/parking) et aucune conversation n'est
        # déclarée fautive. Bornes : _P1_MAX_SELECTION_ROUNDS reconstructions.
        p1_blocked: str | None = None
        for _round in range(_P1_MAX_SELECTION_ROUNDS):
            if not built["pack_meta"]:
                break
            p1_sig = _pack_signature(built["pack_meta"])
            p1_blocked = _p1_block_reason(p1_state, p1_sig, time.time())
            if p1_blocked is None:
                break
            n_pack = len(built["pack_meta"])
            _log("cortex.p1_pack_blocked", reason=p1_blocked, sig8=p1_sig[:8], n_conversations=n_pack)
            if n_pack <= 1:
                uid1 = str(built["pack_meta"][0]["uid"])
                parked_uids.add(uid1)
                if "uids" not in p1_state.get(p1_sig, {}):
                    # mémorise la conversation isolée : les cycles suivants l'excluent d'emblée
                    p1_state[p1_sig]["uids"] = [uid1]
                    _p1_save(p1_state)
                built = await _build(max_conversations)
                continue
            smaller = await _build(max(1, n_pack // 2))
            if len(smaller["pack_meta"]) >= n_pack:
                break  # la reconstruction n'a pas réduit le pack (garde anti-boucle) : on saute
            built = smaller
        else:
            # Borne de reconstruction atteinte : on ÉVALUE le DERNIER pack construit (et non le dernier
            # verdict, périmé) — un pack sain n'est jamais déclaré parqué ; sinon saut, et les tranches
            # isolées découvertes sont déjà mémorisées (exclusion d'emblée au cycle suivant).
            if built["pack_meta"]:
                p1_sig = _pack_signature(built["pack_meta"])
                p1_blocked = _p1_block_reason(p1_state, p1_sig, time.time())
        if parked_uids and not built["pack_meta"]:
            p1_blocked = p1_blocked or "parked"  # tout ce qui reste éligible est parqué

        # Conservation-audit : ce que la construction du pack a
        # VU se remonte au reçu quelle que soit l'issue du cycle en aval
        # (spawn refusé/échoué, quarantaine, dispose…) — d'où le mark ICI,
        # avant toute branche de sortie.
        oversized = built.get("oversized_messages") or []
        if oversized:
            oversized_alert = await _record_oversized_messages(
                conn, oversized, slot_key=slot_key)
            await conn.commit()
            # Alerte APRÈS commit (finding fix-round-1) : le retry Telegram
            # ne tient plus jamais la transaction ouverte pendant ses
            # sleeps ; une seule alerte agrégée (pire-cas ×1, pas ×n).
            _alert(oversized_alert)
        ledger.mark(
            messages_reported=built.get("messages_reported", 0),
            messages_truncated=built.get("messages_truncated", 0),
            **({"oversized_messages": json.dumps(oversized, ensure_ascii=False, default=str)}
               if oversized else {}),
        )

        if not built["pack_meta"] and not parked_uids:
            ledger.mark(status="empty", ended=True, outcome="empty")
            _log("cortex.empty")
            return 0
        if p1_blocked is not None:
            ledger.mark(status="skipped", ended=True, skip_reason=f"p1_pack_{p1_blocked}",
                        outcome=f"p1_pack_{p1_blocked}")
            _log("cortex.spawn_skipped_p1_failures", reason=p1_blocked)
            return 0

        system_prompt = (CORTEX_PASS1_SYSTEM_PROMPT if two_pass else CORTEX_SYSTEM_PROMPT).format(
            run_ref=slot_key, valid_scopes=_VALID_SCOPES_BLOCK)
        prompt = (CORTEX_PASS1_USER_TEMPLATE if two_pass else CORTEX_USER_TEMPLATE).format(
            known_atoms_block=built["known_atoms_block"],
            conversations_block=built["conversations_block"],
        )
        est = count_tokens(system_prompt) + count_tokens(prompt)

        if two_pass:
            gate = _two_pass_gate(guard, est, len(built["pack_meta"]))
        else:
            gate = guard.before_spawn(est)
        if not gate.allowed:
            ledger.mark(status="skipped", ended=True, skip_reason=gate.code)
            _log("cortex.spawn_refused", code=gate.code, est=est)
            return 0

        # Échéance ABSOLUE : le temps déjà consommé (préparation, pack) est retranché AVANT tout spawn.
        deadline = _run_deadline(t_run0, t_open, guard)
        remaining0 = deadline - time.monotonic()
        if remaining0 < _P1_MIN_REMAINING_SEC:
            ledger.mark(status="skipped", ended=True, skip_reason="run_timeout")
            _log("cortex.spawn_refused", code="run_timeout", remaining_sec=int(remaining0))
            return 0

        # WRITE-AHEAD de la dépense : committé AVANT l'exec. Les tokens sont
        # comptés par record_spawn SEUL (les poser aussi ici doublerait le
        # compteur — mesuré sur le receipt #2 : 162k au lieu de 81k).
        ledger.mark(status="spawning",
                    pack=json.dumps(built["pack_meta"], default=str))
        # `items=len(pack_meta)` (correctif) : un seul spawn du
        # cortex circadien couvre TOUT le pack (pas de boucle par-item comme
        # batch_runner.py) — sans ce compte explicite, `max_items_per_day`/
        # `max_items_per_run` restaient inopérants pour ce chemin (cf
        # docstring `SpendGuard.record_spawn`).
        guard.record_spawn(tokens=est, duration_sec=0, items=len(built["pack_meta"]))
        _log("cortex.spawning", est_tokens=est, n_conversations=len(built["pack_meta"]))

        t0 = time.monotonic()
        p1_timeout = guard.config.per_spawn_timeout_sec
        if two_pass:
            p1_timeout = int(min(p1_timeout, _two_pass_time_budget(guard)))
        p1_timeout = int(min(p1_timeout, deadline - time.monotonic()))
        res = await run_claude_subprocess(
            prompt, timeout_sec=p1_timeout,
            model=model, no_tools=True, system_prompt=system_prompt)
        dur1 = time.monotonic() - t0

        # Un stdout dont le contrat s'extrait est une réponse, pas une erreur du
        # CLI, même si les atomes parlent de « 429 » ou de « limite ».
        stdout_is_contract = False
        if res.get("ok") and res.get("exit_code") == 0:
            try:
                contract.extract_json_object(res.get("stdout") or "")
                stdout_is_contract = True
            except (contract.ContractError, ValueError):
                stdout_is_contract = False
        cls = guard.classify_output(stdout=res.get("stdout"), stderr=res.get("stderr"),
                                    exit_code=res.get("exit_code", -1),
                                    stdout_is_contract=stdout_is_contract)
        if not res.get("ok") or cls["stop"]:
            reason = f"spawn:{cls['kind']}" if cls["stop"] else \
                     f"spawn:exit_{res.get('exit_code')}"
            ledger.mark(status="spawn_failed", ended=True, stop_reason=reason,
                        outcome=reason)
            # Alerte nommée (jusqu'ici muette) : distingue le
            # quota épuisé (attendu, rien à corriger) d'un échec dur (mérite
            # un oeil humain).
            if cls.get("quota_hit"):
                _alert(f"🧠⏳ ARAC cortex : quota Claude épuisé ({slot_key}) — "
                       f"spawn arrêté proprement, curseurs intouchés, reprise "
                       f"au prochain cycle sous intervalle mini")
            else:
                _alert(f"🧠💥 ARAC cortex : spawn KO ({slot_key}) — {reason} — "
                       f"curseurs intouchés, le prochain cycle re-tente")
            if not cls.get("auth_failed") and not cls.get("quota_hit"):
                # Échec imputable au pack (timeout / sortie KO), ni quota ni auth : compteur durable.
                n_fail = _p1_record_failure(
                    p1_sig, time.time(), [str(m["uid"]) for m in built["pack_meta"]])
                _log("cortex.p1_failure_recorded", sig8=p1_sig[:8], count=n_fail)
            _log("cortex.spawn_failed", reason=reason,
                 duration_ms=res.get("duration_ms"), quota_hit=cls.get("quota_hit", False))
            return 0  # curseurs INTOUCHÉS — le prochain cycle re-tente

        if len(built["pack_meta"]) != 1:
            _p1_clear(p1_sig, time.time())  # P1 aboutie : ce pack n'est plus en échec
        # Pack d'UNE conversation : le compteur n'est remis à zéro qu'APRÈS validation du contrat
        # (cf plus bas) — sinon une quarantaine de contrat répétée ne serait jamais comptée.

        stdout = res.get("stdout") or ""
        two_pass_trace: dict[str, Any] | None = None
        if two_pass:
            stdout, two_pass_trace = await _two_pass_second_pass(
                guard=guard, built=built, slot_key=slot_key, model=model,
                stdout1=stdout, est1=est, dur1=dur1, t0=t0, deadline=deadline)
        # Archive du stdout BRUT dans le reçu AVANT tout parsing : un crash du
        # disposant ne perd plus jamais la sortie payée (leçon receipt #5 —
        # reprise/diagnostic sans re-spawn).
        raw = _archive_text(stdout, sf_on).encode("utf-8")[:1_048_576]
        ledger.mark(quarantine_output=raw,
                    quarantine_sha256=hashlib.sha256(raw).hexdigest())
        try:
            doc = contract.extract_json_object(stdout)
            doc = contract.validate_document(
                doc, expected_run_ref=slot_key, presented=built["presented"])
        except contract.ContractError as e:
            raw = _archive_text(stdout, sf_on).encode("utf-8")[:1_048_576]
            safe_errors = _safe_errors(getattr(e, "errors", [str(e)]), sf_on)
            attributed = sorted(getattr(e, "attributed_uids", None) or ())
            # Attribution du poison : punition CIBLÉE si
            # attribuable (les saines gardent retry_count intact -> restent
            # éligibles, split gratuit au pack suivant) ; AUCUNE punition
            # sinon (JSON illisible/tronqué… -> la bisection du prochain
            # cycle isole le poison structurel si ça persiste, cf
            # `_bisected_max_conversations`).
            punished = await _punish_quarantine(
                conn, attributed, built["pack_meta"], slot_key=slot_key)
            await conn.commit()
            if len(built["pack_meta"]) == 1:
                # Pack d'UNE conversation quarantiné : backoff puis parking (curseur intouché), comme
                # une tranche isolée en échec de spawn ; les autres conversations continuent.
                uid1 = str(built["pack_meta"][0]["uid"])
                n_q = _p1_record_failure(p1_sig, time.time(), [uid1], contract=True)
                _log("cortex.p1_quarantine_recorded", sig8=p1_sig[:8], count=n_q)
                if n_q == _int_env("ARAC_CORTEX_P1_QUARANTINE_PARK_AFTER",
                                   _P1_QUARANTINE_PARK_AFTER_DEFAULT):
                    _alert(f"🧠🅿️ ARAC cortex : conversation {uid1} PARQUÉE 24 h après {n_q} "
                           f"quarantaines de contrat consécutives ({slot_key}) — curseur intouché, "
                           f"les autres conversations continuent — voir run_receipts id={rid}")
            ledger.mark(
                status="quarantined", ended=True,
                quarantine_output=raw,
                quarantine_sha256=hashlib.sha256(raw).hexdigest(),
                quarantine_errors=json.dumps(safe_errors),
                outcome="quarantined",
                **({"quarantine_attributed_uids": json.dumps(punished)} if punished else {}),
            )
            if punished:
                _alert(f"🧠🧪 ARAC cortex : sortie LLM en QUARANTAINE ATTRIBUÉE "
                       f"({slot_key}) — conversation(s) fautive(s) : "
                       f"{', '.join(punished)} — le reste du pack reste éligible — "
                       f"voir run_receipts id={rid}")
            else:
                _alert(f"🧠🧪 ARAC cortex : sortie LLM en QUARANTAINE NON ATTRIBUABLE "
                       f"({slot_key}) — curseurs INTOUCHÉS, aucune punition — "
                       f"voir run_receipts id={rid}")
            _log("cortex.quarantined", receipt_id=rid,
                 errors=_errors_pour_journal(safe_errors[:5]),
                 attributed_uids=attributed, punished=punished)
            return 0
        except Exception as e:  # noqa: BLE001 — JAMAIS un reçu ouvert orphelin
            # Fix round-3 (finding N1, défense en profondeur) : le parseur/
            # validateur travaille sur du JSON 100 % contrôlé par le LLM ; un
            # type inattendu pouvait y lever autre chose qu'une `ContractError`
            # (cas mesuré : `"atoms": 5` sous FIX C -> `TypeError`, cause racine
            # corrigée dans `contract._membership_proof_count`). Sans ce filet,
            # l'exception traversait `run_cycle` : le reçu restait au statut
            # `spawning` (ended_at NULL) -> spawn PAYÉ perdu sans trace
            # exploitable, bisection anti-poison DÉSARMÉE 2 cycles
            # (`_bisected_max_conversations` exige `quarantined`), et tuile
            # « run(s) ouvert(s) » du cockpit polluée indéfiniment
            # (`control_center/sql/perception_queries.py:121`).
            # Statut `quarantined` (pas de nouveau statut : la colonne porte un
            # CHECK, migration 0019) — sémantiquement exact : sortie
            # inexploitable, AUCUNE attribution, AUCUNE punition, curseurs
            # INTOUCHÉS. Le stdout brut est déjà archivé (mark ci-dessus).
            # On RE-LÈVE : le crash reste visible (unité systemd en échec),
            # seul le reçu orphelin disparaît.
            crash_errors = _safe_errors(
                [f"contract_crashed:{type(e).__name__}:{e}"[:2000]], sf_on)
            ledger.mark(
                status="quarantined", ended=True,
                quarantine_errors=json.dumps(crash_errors),
                outcome=f"contract_crashed:{type(e).__name__}",
            )
            if len(built["pack_meta"]) == 1:
                # Crash du validateur sur une tranche d'UNE conversation : même compteur durable
                # (backoff puis parking, alerte unique) que les quarantaines de contrat ordinaires.
                uid1 = str(built["pack_meta"][0]["uid"])
                n_c = _p1_record_failure(p1_sig, time.time(), [uid1], contract=True)
                _log("cortex.p1_quarantine_recorded", sig8=p1_sig[:8], count=n_c, crashed=True)
                if n_c == _int_env("ARAC_CORTEX_P1_QUARANTINE_PARK_AFTER",
                                   _P1_QUARANTINE_PARK_AFTER_DEFAULT):
                    _alert(f"🧠🅿️ ARAC cortex : conversation {uid1} PARQUÉE 24 h après {n_c} "
                           f"crashs de contrat consécutifs ({slot_key}) — curseur intouché, "
                           f"les autres conversations continuent — voir run_receipts id={rid}")
            _alert(f"🧠🛑 ARAC cortex : CRASH du contrat ({slot_key}) — "
                   f"{type(e).__name__} — sortie archivée, aucune punition, "
                   f"curseurs intouchés — voir run_receipts id={rid}")
            # LE TYPE, PAS LE MESSAGE. L'exception naît d'un JSON contrôlé de
            # bout en bout par le LLM : son message porte régulièrement le
            # fragment fautif (« invalid literal for int(): 'pénicilline' »),
            # c'est-à-dire de la conversation de quelqu'un, dans un journal que
            # la désinstallation ne sait pas purger. Le message complet reste
            # dans `run_receipts.quarantine_errors` (marqué juste au-dessus),
            # en base, avec le cerveau, et il part avec lui.
            # Filtre ON : diagnostic passé par `_safe_errors` (un secret devient « redacted ») ;
            # filtre OFF : le type seul, comme avant.
            crash_diag = (_safe_errors([f"{type(e).__name__}: {e}"], sf_on)[0]
                          if sf_on else type(e).__name__)
            _log("cortex.contract_crashed", receipt_id=rid, error=crash_diag)
            # L'exception d'origine (texte + chaîne) irait en traceback vers journald : on lève une
            # exception neutre au diagnostic assaini, `from None` (échec toujours visible, code non nul).
            raise RuntimeError(
                crash_errors[0] if sf_on else f"contract_crashed:{type(e).__name__}") from None

        _p1_clear(p1_sig, time.time())  # contrat valide : compteur (échec spawn/quarantaine) remis à zéro
        ledger.mark(status="disposing")
        if sf_on:
            _mask_doc_free_text(doc)
        try:
            totals, progress = await dispose.dispose_document(
                conn, doc, built["presented"],
                run_ref=slot_key, node_id=_NODE_ID, valid_scopes=_VALID_SCOPES,
                **({"secret_filter_enabled": True} if sf_on else {}))
        except dispose.default_api.AtomsApiDown as e:
            ledger.mark(status="dispose_interrupted", ended=True,
                        stop_reason=f"api_down:{e}", outcome="dispose_interrupted")
            _alert(f"🧠⚠️ ARAC cortex : API atoms down en plein dispose ({slot_key}) "
                   f"— reprise idempotente au prochain cycle")
            _log("cortex.dispose_interrupted", raison=raison(e))
            return 0
        except Exception as e:  # noqa: BLE001 — JAMAIS un reçu ouvert orphelin
            ledger.mark(status="dispose_interrupted", ended=True,
                        stop_reason=f"crash:{type(e).__name__}:{e}",
                        outcome="dispose_interrupted")
            _alert(f"🧠🛑 ARAC cortex : crash du disposant ({slot_key}) — "
                   f"{type(e).__name__}, sortie archivée dans le reçu")
            _log("cortex.dispose_crashed", error=raison(e))
            raise

        # Oracle de couverture (oracle de couverture, fix round-1) : les issues
        # terminales de `dispose_document` qui méritent un oeil humain sont
        # alertées ICI — le module dispose est hermétique (zéro I/O externe).
        # Fix round-1 (régression de visibilité au flip) : le park (OFF)
        # alertait, le drain-exclusion (ON) était MUET (trigger 0029 inerte,
        # acked reste false ; compteur 'excluded' lu nulle part) — chaque
        # signal de couverture a désormais son alerte + son log nommé, à
        # parité de visibilité avec le park.
        for event, alert_text, uids in _coverage_signals(progress, slot_key):
            _alert(alert_text)
            _log(event, slot_key=slot_key, uids=uids)

        # Invariant receipts <-> atomes : ce que le reçu
        # prétend avoir créé/supersédé doit correspondre aux rows RÉELLEMENT
        # écrites dans `memory_atoms` pour CE run (détecte par ex. une API
        # qui répondrait 201 sans écrire réellement). Vérification
        # best-effort : une panne de LECTURE ici ne doit jamais transformer
        # un run par ailleurs réussi en crash — log + continue.
        try:
            atoms_in_db = await review_queue.count_atoms_for_run(conn, slot_key)
            invariant_ok, ecart = review_queue.check_receipt_atom_invariant(
                atoms_in_db=atoms_in_db,
                atoms_created=totals["atoms_created"],
                atoms_superseded=totals["atoms_superseded"])
            if not invariant_ok:
                expected = totals["atoms_created"] + totals["atoms_superseded"]
                _alert(f"🧠❗ ARAC cortex : RECEIPT_ATOM_MISMATCH ({slot_key}) — "
                       f"memory_atoms={atoms_in_db} attendu={expected} "
                       f"écart={ecart} — voir run_receipts id={rid}")
                _log("cortex.receipt_atom_mismatch", slot_key=slot_key,
                     receipt_id=rid, atoms_in_db=atoms_in_db,
                     expected=expected, ecart=ecart)
        except Exception as e:  # noqa: BLE001 — observabilité, jamais bloquant
            _log("cortex.receipt_atom_check_failed", error=raison(e))

        # Fix round-1 (finding R1/C4) : les compteurs de fidélité (A/B/C)
        # n'avaient AUCUN consommateur — ni colonne de reçu, ni log joignable à
        # un run : « combien de runs sauvés par B/C, lesquels » était
        # inrépondable depuis la DB, donc la « preuve mesurée » exigée avant
        # prod était impossible. Ils sont désormais (i) gravés dans le reçu
        # (jsonb `progress`, sous la clé réservée `_fidelity` — aucune
        # migration) et (ii) loggués avec le `slot_key`. Dict VIDE quand aucun
        # correctif n'a agi -> reçu bit-identique flags OFF.
        # Fix round-2 (finding F8) : la justification d'origine (« aucun
        # lecteur existant de cette colonne ») était FAUSSE — le cockpit lit
        # `progress` (`control_center/sql/perception_queries.py:122`). Impact
        # nul mesuré (ce lecteur ne sélectionne que les statuts
        # started/spawning/disposing/dispose_interrupted, or `_fidelity` n'est
        # écrit qu'au statut `done`), mais la forme persistée devient
        # polymorphe (map uid -> entrée + une clé réservée). CONVENTION posée
        # ici et respectée par `_coverage_signals` : toute clé de `progress`
        # préfixée `_` est une MÉTA-clé réservée, jamais un conversation_uid
        # (les uids sont des UUID, ils ne commencent jamais par `_`).
        fidelity = _fidelity_counters(doc)
        receipt_progress = dict(progress)
        if fidelity:
            receipt_progress["_fidelity"] = fidelity
        blocked = sum(int(p.get("secrets_blocked", 0)) for p in progress.values()
                      if isinstance(p, dict))
        if two_pass_trace is not None:
            receipt_progress["_two_pass"] = {**two_pass_trace, "secrets_blocked": blocked}
        elif sf_on:
            receipt_progress["_secret_filter"] = {"secrets_blocked": blocked}
        ledger.mark(status="done", ended=True, outcome="done",
                    progress=json.dumps(receipt_progress, ensure_ascii=False,
                                        default=str),
                    **{k: totals[k] for k in dispose.DisposeTotals.KEYS})
        _log("cortex.done", receipt_id=rid, **dict(totals),
             **({"fidelity": fidelity} if fidelity else {}),
             **({"two_pass": two_pass_trace} if two_pass_trace is not None else {}))
        return 0


def main() -> int:
    import time as _time

    runtime_dir = os.environ.get("ARAC_BRAIN_RUNTIME_DIR", sg.DEFAULT_RUNTIME_DIR)
    os.makedirs(runtime_dir, exist_ok=True)
    lock_path = os.path.join(runtime_dir, "cortex-cycle.lock")
    run_id = f"cortex-{os.getpid()}-{int(_time.time())}"
    lk = runner_lock.acquire_lock(lock_path, run_id=run_id, owner=_NODE_ID,
                                  now_epoch=int(_time.time()), ttl_seconds=3600)
    if not lk.get("acquired"):
        _log("cortex.lock_busy", reason=lk.get("reason"))
        return 0
    try:
        return asyncio.run(run_cycle())
    finally:
        runner_lock.release_lock(lock_path, run_id=run_id)


if __name__ == "__main__":
    sys.exit(main())
