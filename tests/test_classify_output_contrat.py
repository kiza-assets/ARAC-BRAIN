"""Une réponse exploitable qui contient « 429 » n'est pas un forfait épuisé, et le
cycle n'appelle le garde-dépense qu'avec ce que le VRAI garde-dépense accepte.

Le second contrôle existe parce que les tests du cycle emploient un double : un
double plus permissif que l'original a laissé passer un appel que le vrai refusait.
"""
from __future__ import annotations

import ast
import inspect
import sys
from pathlib import Path

_REPO = Path(__file__).resolve().parent.parent
if str(_REPO) not in sys.path:
    sys.path.insert(0, str(_REPO))

from agents.lib.spend_guard import SpendGuard  # noqa: E402


def _classe(**kw):
    # classify_output ne lit aucun état de la garde.
    return SpendGuard.classify_output(object.__new__(SpendGuard), **kw)


def test_montant_429_dans_une_reponse_valide_ne_stoppe_pas():
    out = _classe(stdout='{"atoms": [{"value": "Facture : 429,00 €"}]}', stderr="",
                  exit_code=0, stdout_is_contract=True)
    assert not out["quota_hit"] and not out["stop"]


def test_stderr_reste_lu_meme_avec_une_reponse_valide():
    out = _classe(stdout="{}", stderr="usage limit reached", exit_code=0,
                  stdout_is_contract=True)
    assert out["quota_hit"] and out["stop"]


def test_vrai_forfait_epuise_toujours_reconnu():
    for code in (0, 1):
        out = _classe(stdout="Claude usage limit reached", stderr="", exit_code=code)
        assert out["quota_hit"] and out["stop"]


def test_le_cycle_n_appelle_que_ce_que_le_vrai_garde_accepte():
    arbre = ast.parse((_REPO / "agents/cortex/cycle.py").read_text(encoding="utf-8"))
    appels = [n for n in ast.walk(arbre)
              if isinstance(n, ast.Call) and isinstance(n.func, ast.Attribute)
              and isinstance(n.func.value, ast.Name) and n.func.value.id == "guard"]
    assert len(appels) >= 5, "le garde-dépense a changé de nom : ce test ne voit plus rien"
    for n in appels:
        methode = getattr(SpendGuard, n.func.attr, None)
        assert methode is not None, f"ligne {n.lineno} : SpendGuard.{n.func.attr} n'existe pas"
        # Lève TypeError si le nombre ou le nom d'un argument ne convient pas.
        inspect.signature(methode).bind(
            None, *[None] * len(n.args), **{k.arg: None for k in n.keywords})
