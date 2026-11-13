"""Tests du détecteur de secrets (agents/cortex/secret_filter.py) : vrais positifs
(fixtures 100 % inventées : aucune valeur d'accès ni phrase d'un corpus réel) et faux positifs
(prix, dimensions, années, modèles, références, ids)."""

from __future__ import annotations

import json
import re
from pathlib import Path

import pytest

from agents.cortex import secret_filter as sf

# Valeurs factices construites À L'EXÉCUTION (aucune chaîne littérale ne ressemble à un vrai jeton) :
# chaque morceau est assemblé pour que le motif testé s'applique, avec un marqueur EXEMPLE.
_SK_FAUX = "s" + "k" + "-" + "EXEMPLE" + "X" * 12
_NIR_FAUX = " ".join(["1", "85", "05", "78", "006", "084", "36"])  # valeur inventée, non vérifiée

POSITIFS = [
    # Formulations de type « atome sur des cadenas de boîtiers » — 100 % INVENTÉES
    # (équipement fictif « Nautilus », numéros et codes sans lien avec un corpus réel).
    "Box Nautilus 730915 a pour lock_code 641, retrouvé par déchiffrement manuel.",
    "Les codes cadenas du dépôt Nautilus actuels (641, 618, 672, 905) suivent un pattern 3 chiffres.",
    "Sur toutes les box, door_code = lock_code (730911 → 672/672, 730913 → 618/618, 730914 → 905/905).",
    "Codes des cadenas Nautilus : box #730915 = 641, box #730911 = 672.",
    "Alice a déchiffré le code du cadenas de la box #730915 (code 641).",
    "Constaté sur box 730915, code 641 définitivement perdu puis retrouvé.",
    "nautilus-box-730915-code-641",  # clé d'atome
    # Autres codes physiques / numériques
    "Le code du cadenas est 4821",
    "code cadenas : 12 34 56",
    "Boîte à clés : code 7391",
    "digicode A1234B",
    "Digicode : 4B72",
    "code alarme 9087",
    "Wi-Fi : mot de passe est Maison2026x",
    "wifi = abc123xyz",
    "PIN 4096",
    "le code PIN est 1985",
    "code porte: 2468",
    "le code du portail 135790",
    "mot de passe : exemple71",
    "Code d'accès : 1 2 3 4",
    "Le cadenas : 0000",
    "Le code est 8472",
    # Jetons classiques conservés
    "clé " + _SK_FAUX,
    "token=abcdef123456",
    # Pièces d'identité
    "CNI n° 123456789012",
    "passeport numéro 12AB34567",
    "carte d'identité : X4Y7Z9K21234",
    "permis de conduire n° 710123456789",
    "NIR " + _NIR_FAUX,
    # Cas de revue : code à la ligne suivante
    "Code du cadenas :\n4821",
    "Code du cadenas\n\n4821",
    "Digicode =\n4B72",
    "Wi-Fi :\nabc123xyz",
    # Cas de revue : accès Wi-Fi composé uniquement de lettres
    "Wi-Fi : maisonbleue",
    "Mot de passe Wi-Fi : maisonbleue",
    "wifi = soleilcouchant",
    "Le mot de passe est maisonbleue.",
    "mdp wifi: tournesol",
    # Un code reste un code avec un connecteur explicite après « code box »
    "code box : 4821",
]

NEGATIFS = [
    "La piscine coûte 4 919 € hors livraison",
    "dimensions 2,20 × 5,80 m, passage de 70 cm",
    "Il a acheté la perceuse en 2026",
    "Dremel 4250 filaire, 175 W",
    "référence produit REF 123456",
    "[id=1924364] user: bonjour",
    "code postal 71700",
    "Exempleville 71700",
    "erreur http code 404",
    "lock_code et door_code préservés par la fonction keepSecret dans nautilus-admin v10",
    "panel.js ligne 212 remplit lock_code || ''",
    "Le prix du pin est 120 €",
    "budget 12 000 € pour l'alarme incendie",
    "Constaté le 12/07/2026 sur la box",
    "wifi 6E 5 GHz",
    "digicode installé à l'entrée",
    "mot de passe oublié",
    "code NAF 4791B",
    "codes courts (3 chiffres) série visible",
    "code de la route 2026",
    "pin parasol 150 cm",
    "modèle iPhone 15 Pro 256 Go",
    "SIRET 12345678901234",
    "EAN 3760123456789",
    "cadenas 40 mm",
    "",
    # Cas de revue : numéro de box / d'équipement ≠ code
    "Codes cadenas : box 730915 (extérieur)",
    "code box 730915 installé",
    "Codes des cadenas : box n° 730915",
    "numéro de box 730915 ; codes courts listés ci-dessous",
    "Le code du casier 12 est affiché sur la porte",
    "box #730903 posée au rez-de-chaussée",
    "Wi-Fi : mot de passe oublié",
    "wifi : instable",
    "le wifi est lent",
    "mot de passe : à changer",
]


@pytest.mark.parametrize("texte", POSITIFS)
def test_vrais_positifs(texte):
    assert sf.detect(texte), texte


@pytest.mark.parametrize("texte", NEGATIFS)
def test_faux_positifs(texte):
    assert sf.detect(texte) == [], (texte, sf.detect(texte))


def test_detect_ne_retourne_jamais_la_valeur_et_tolere_les_non_str():
    r = sf.detect("Le code du cadenas est 4821")
    assert r and "4821" not in json.dumps(r)
    assert sf.detect(None) == [] and sf.detect(123) == []  # type: ignore[arg-type]


def test_module_pur_sans_import_du_depot():
    import re
    src = Path(sf.__file__).read_text(encoding="utf-8")
    imports = set(re.findall(r"(?m)^(?:from|import)\s+([a-z_]+)", src))
    assert imports <= {"__future__", "re", "unicodedata"}, imports


def test_mask_remplace_la_valeur_et_garde_le_contexte():
    out = sf.mask("Le code du cadenas est 4821, à utiliser demain")
    assert "4821" not in out and sf.MASK in out and "cadenas" in out
    assert sf.detect(out) == []


def test_mask_code_a_la_ligne_suivante_et_wifi_alphabetique():
    assert "4821" not in sf.mask("Code du cadenas :\n4821")
    assert "maisonbleue" not in sf.mask("Wi-Fi : maisonbleue")


def test_mask_jeton_classique_et_idempotent():
    t = "clé " + _SK_FAUX + " ok"
    m = sf.mask(t)
    assert "EXEMPLE" not in m and sf.mask(m) == m


def test_mask_texte_sans_secret_inchange_et_non_str_toleres():
    assert sf.mask("La piscine coûte 4 919 € hors livraison") == "La piscine coûte 4 919 € hors livraison"
    assert sf.mask(None) is None and sf.mask("") == ""


def test_mask_preserve_les_indices_avec_accents():
    t = "Été à l'hôtel — le code du cadenas est 4821 (déjà vu)"
    m = sf.mask(t)
    assert "4821" not in m and m.startswith("Été à l'hôtel")


# ---- codes de vérification / OTP / confirmation / 2FA (valeurs inventées) ----
OTP_POSITIFS = [
    "Votre code de vérification Stripe Link est 123456",
    "code de vérification Stripe Link 123456",
    "code de vérification Stripe Link 123 456",
    "code de vérification Stripe Link 123-456",
    "code : 123 456",
    "ton code de connexion est 4821",
    "Code de confirmation : 48 21 90",
    "OTP: A1B2C3",
    "code à usage unique 7391",
    "verification code 99 88 77",
    "one-time code is 554433",
    "code 2FA : 081516",
]
OTP_NEGATIFS = [
    "Prix 1011 €", "commande #1011", "Commande n° 1011 confirmée", "SKU AB1234", "[id=9684963]",
    "le 12/11/2026", "en 2026", "code de confirmation de la commande 1011",
    "code de vérification expire dans 10 minutes", "ref produit 4821", "code postal 71000",
    "code de vérification reçu, valable 10 minutes", "code de vérification envoyé le 12 novembre 2026",
    "message 9684963 code de vérification", "L'OTP a été envoyé",
]


@pytest.mark.parametrize("texte", OTP_POSITIFS)
def test_otp_positifs(texte):
    assert sf.detect(texte), texte
    assert sf.MASK in sf.mask(texte), texte


@pytest.mark.parametrize("texte", OTP_NEGATIFS)
def test_otp_negatifs(texte):
    assert sf.detect(texte) == [], (texte, sf.detect(texte))
    assert sf.mask(texte) == texte


def test_otp_masque_la_valeur_seule():
    assert sf.mask("code de vérification Stripe Link 123 456") == "code de vérification Stripe Link " + sf.MASK


def test_otp_atome_champs_value_key_rationale_tags():
    base = {"key": "stripe-link", "value": "x", "rationale": "y", "tags": ["curator"]}
    assert sf.detect_atom({**base, "value": "code de vérification Stripe Link 123456"})
    assert sf.detect_atom({**base, "key": "code-verification-stripe", "value": "123456"})
    assert sf.detect_atom({**base, "tags": ["otp"], "value": "654321"})
    assert sf.detect_atom({**base, "rationale": "reçu : ton code de connexion est 4821"})
    assert sf.detect_atom({**base, "value": "commande #1011 payée 45 € le 12/11/2026"}) == []


def test_otp_destinations_archive_revue_journal(monkeypatch):
    from agents.cortex import cycle, review_queue
    if not (hasattr(cycle, "_redact_atom") and hasattr(cycle, "_safe_errors")):
        pytest.skip("cycle._redact_atom/_safe_errors pas encore portés dans ce dépôt (lot cycle.py)")
    monkeypatch.setenv("ARAC_CORTEX_SECRET_FILTER", "1")
    atom = {"key": "stripe-link", "value": "code de vérification Stripe Link 123 456", "tags": []}
    archived = cycle._redact_atom(atom, 0)
    assert "123" not in json.dumps(archived, ensure_ascii=False)
    assert "123 456" not in review_queue._sanitize("code de vérification Stripe Link 123 456")
    assert cycle._safe_errors(["boom code de vérification 123456"], True) == ["redacted"]


# ---- OTP groupé masqué EN ENTIER (aucun fragment résiduel) ----
OTP_GROUPES = [
    ("code de vérification Stripe Link 4821 9073", ["4821", "9073"]),
    ("code de vérification Stripe Link 4821-9073", ["4821", "9073"]),
    ("verification code 482 907", ["482", "907"]),
    ("code de confirmation : 48 21 90", ["48", "21", "90"]),
    ("code : 4821 9073", ["4821", "9073"]),
    ("code = 4821-9073", ["4821", "9073"]),
]


@pytest.mark.parametrize("texte,fragments", OTP_GROUPES)
def test_otp_groupe_masque_en_entier_sans_fragment(texte, fragments):
    m = sf.mask(texte)
    assert sf.MASK in m
    for f in fragments:
        assert f not in m, (texte, m)
    assert not re.search(r"\d", m)


def test_otp_groupe_absent_de_review_queue_sanitize(monkeypatch):
    monkeypatch.setenv("ARAC_CORTEX_SECRET_FILTER", "1")
    from agents.cortex import review_queue
    if not hasattr(review_queue, "secret_filter_enabled"):
        pytest.skip("review_queue.secret_filter_enabled pas encore porté dans ce dépôt (lot modules cortex)")
    out = json.dumps(review_queue._sanitize({"value": "code de vérification Stripe Link 4821 9073", "rationale": "code : 482-907"}), ensure_ascii=False)
    assert not re.search(r"\d", out), out
