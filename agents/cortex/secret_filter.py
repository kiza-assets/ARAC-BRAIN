"""Détecteur déterministe de secrets (module pur, stdlib seule).

`detect(texte) -> list[str]` rend les NOMS de motifs trouvés (jamais la valeur).
`mask(texte) -> str` rend le texte avec les VALEURS détectées remplacées par
`[SECRET_MASQUE]` (même détection que `detect`). Filtre post-modèle du cortex
(mode deux passes) : aucune I/O, aucun import du dépôt, aucune dépendance.
Heuristique (contexte lexical + valeur) : un résultat vide ne PROUVE pas
l'absence de secret.

Cas particuliers couverts : valeur à la LIGNE SUIVANTE du contexte, mot de
passe Wi-Fi composé uniquement de LETTRES, numéro de box / d'équipement
(casier, chambre, modèle, série...) ≠ code d'accès.

Familles :
  - jetons classiques (sk-, ghp_, AKIA, xox, PEM, bearer, token=, mot de passe = ...)
  - codes d'accès physiques/numériques : contexte (code cadenas / porte / portail /
    alarme / digicode / boîte à clés / Wi-Fi / PIN / mot de passe / lock_code...)
    suivi d'une valeur (3-8 chiffres, chiffres espacés, alphanumérique court)
  - codes de vérification / OTP / confirmation / 2FA (4-8 chiffres joints ou groupés, alphanumérique court)
  - numéros de pièce d'identité (CNI, passeport, permis...) et numéro de sécurité sociale
Faux positifs écartés : dates, prix/dimensions/unités, années hors position
« valeur immédiate », ids de message ([id=N]), lignes de code, versions (v10).
"""

from __future__ import annotations

import re
import unicodedata

# --------------------------------------------------------------------------
# Jetons classiques
# --------------------------------------------------------------------------
LEGACY_PATTERNS: list[tuple[str, re.Pattern]] = [
    ("sk-", re.compile(r"\bsk-[A-Za-z0-9_\-]{8,}")),
    ("github-token", re.compile(r"\b(?:ghp_|gho_|github_pat_)[A-Za-z0-9_]{10,}")),
    ("aws-key", re.compile(r"\bAKIA[0-9A-Z]{12,}")),
    ("slack-token", re.compile(r"\bxox[abprs]-[A-Za-z0-9-]{8,}")),
    # PEM : TOUT le bloc (en-tête + corps + pied) est un secret ; un bloc tronqué (pas de pied) va
    # jusqu'à la fin du texte — jamais seulement l'en-tête masqué avec le corps de la clé en clair.
    ("pem", re.compile(r"-----BEGIN [A-Z ]*PRIVATE KEY-----(?:[\s\S]*?-----END [A-Z ]*PRIVATE KEY-----|[\s\S]*\Z)")),
    ("bearer", re.compile(r"(?i)\bbearer\s+[A-Za-z0-9._\-]{16,}")),
    ("token=", re.compile(r"(?i)\b(?:api[_-]?key|access[_-]?token|auth[_-]?token|token|secret)\s*[=:]\s*[\"']?[A-Za-z0-9._\-/+]{6,}")),
    ("password", re.compile(r"(?i)\b(?:password|passwd|pwd|mot de passe|mdp)\s*(?:est|=|:)\s*[\"']?[^\s\"'\\]{4,}")),
]

# --------------------------------------------------------------------------
# Normalisation : minuscules, sans accents, `_` et `-` collés à une lettre -> espace
# (clés d'atome « nautilus-box-730915-code-641 », identifiants « lock_code »).
# --------------------------------------------------------------------------
_SEP_RX = re.compile(r"(?<=[a-z])-|-(?=[a-z])|_")


def _norm_char(c: str) -> str:
    base = "".join(x for x in unicodedata.normalize("NFKD", c) if not unicodedata.combining(x))
    out = base if len(base) == 1 else c
    out = (out.lower() or c)[:1]
    if out in ("’", "'"):
        return " "
    return out


def _norm(text: str) -> str:
    """Minuscules, sans accents ; LONGUEUR PRÉSERVÉE (les indices du texte normalisé
    sont ceux du texte d'origine, indispensable à `mask`)."""
    t = "".join(_norm_char(c) for c in text)
    return _SEP_RX.sub(" ", t)


# --------------------------------------------------------------------------
# Contextes (sur texte normalisé)
# --------------------------------------------------------------------------
_QUAL = (r"(?:acces|porte|portail|portillon|cadenas|boite(?: a cles?)?|alarme|digicode|entree|"
         r"wi ?fi|secret|pin|deverrouillage|verrouillage|lock|housekeeping|menage|box|serrure|"
         r"cles?|clef|garage|immeuble|interphone|badge|coffre|telephone|carte sim|sim)")
# Contexte FORT : une valeur peut suivre dans la fenêtre sans connecteur.
_STRONG_RX = re.compile(
    r"(?:\b(?:lock|housekeeping|door|gate|alarm|access|key ?box)\s*code"
    r"|\bcodes?\s+(?:(?:d|de|du|des|l|la|le|les|a|au|aux|pour|en|sur)\s+)?" + _QUAL + r"\b"
    r"|\bcode pin\b|\bpin\b|\bdigicode\b|\bpasscode\b|\bmots? de passe\b|\bmdp\b|\bpasswd\b|\bpassword\b)")
# Contexte FAIBLE : exige un connecteur (=, :, est, ->) juste avant la valeur.
_WEAK_RX = re.compile(r"\b(?:cadenas|alarme|wi ?fi|ssid|boite a cles?|interphone|portail|serrure)\b")
# « code » nu directement suivi d'un nombre : « code 641 », « code : 4821 ».
_BARE_CODE_RX = re.compile(r"\bcodes?\s*(?:est|=|:|->|→|vaut)?\s*(\d{3,8})(?![\d,.]?\d)")

_CONNECTOR = r"\s*(?:=|:|->|→|est|vaut)\s*"
_UNIT_AFTER = re.compile(
    r"^\s*(?:€|eur\b|euros?\b|%|m2\b|m²|cm\b|mm\b|kg\b|g\b|m\b|h\b|k\b|ko\b|mo\b|go\b|jours?\b|j\b|"
    r"ans?\b|mois\b|heures?\b|min\b|minutes?\b|sec\b|pieces?\b|exemplaires?\b|fois\b|essais\b|"
    r"chiffres?\b|caracteres?\b|x\b|×|v\b|kw\b|w\b|l\b|litres?\b|pages?\b|lignes?\b|messages?\b)")
_PREV_EXCL = re.compile(r"(?:\bid\s*=?|\bligne|\bline|\bv|\bversion|\bn\s*°|\bno|#|€|\$)\s*$")
# Numéro d'équipement / de lieu : « box 730915 », « casier n° 12 »,
# « modèle 4250 », « série 1234 » — un identifiant de matériel n'est pas un code d'accès.
_EQUIP_PREV = re.compile(
    r"\b(?:box|boitier|casier|chambre|logement|appartement|emplacement|equipement|appareil|"
    r"modele|serie|ref|reference|serial|sn|imei|lot|etage|salle)\s*(?:n\s*°?|no\b|numero|num\b|#)?\s*$")
# Juste après un contexte « code box », un nombre >= 5 chiffres SANS connecteur = numéro de box.
_BOX_NUMBER_AFTER_CTX = re.compile(r"^\s*(?:n\s*°?\s*|no\b\s*|numero\s*|#\s*)?(\d{5,})(?![\d,.]?\d)")
_DATE_RX = re.compile(r"\b\d{1,4}[/.\-]\d{1,2}[/.\-]\d{1,4}\b")
_SENT_END = re.compile(r"[.!?;]\s|\n")
_YEAR_RX = re.compile(r"^(?:19|20)\d{2}$")
_WINDOW = 80
_IMMEDIATE = 8  # la valeur « immédiate » commence au plus tard 8 car. après le contexte

_DIGITS_RX = re.compile(r"(?<![\w#,.])\d{3,8}(?![\d,.]?\d)(?!\w)")
_SPACED_RX = re.compile(r"(?<![\w#,.])\d{1,4}(?:[ .\-]\d{1,4}){1,5}(?![\w,])")
_ALNUM_RX = re.compile(r"(?<![\w#.])(?=[a-z0-9]*\d)(?=[a-z0-9]*[a-z])[a-z0-9]{3,10}(?![\w.])")


# Valeur composée UNIQUEMENT de lettres (mot de passe Wi-Fi « maisonbleue ») : exige un
# connecteur explicite, un unique mot en fin de proposition, et écarte les adjectifs/états.
_ALPHA_VALUE_RX = re.compile(r"^\s*(?:=|:|->|→|est|vaut)\s*[\"']?([a-z]{6,24})[\"']?[\s.,)\"']*$")
_ALPHA_STOP = frozenset({
    "oublie", "perdu", "change", "modifie", "requis", "obligatoire", "inconnu", "inconnue",
    "instable", "disponible", "gratuit", "gratuite", "rapide", "installe", "installee",
    "active", "desactive", "desactivee", "inclus", "fourni", "fournie", "present", "presente",
    "absent", "absente", "public", "publique", "lent", "faible", "correct", "coupe",
    "indique", "affiche", "stocke", "partage", "partagee", "confidentiel", "secret",
    "inchange", "identique", "different", "aucun", "aucune", "inutile", "vide",
    "personnel", "personnelle", "defini", "definie", "demande", "enregistre", "reinitialise",
})
_ALPHA_CTX = re.compile(r"\b(?:mots? de passe|mdp|passwd|password|passcode|wi ?fi|ssid)\b")

Span = tuple[str, int, int]  # (nom de motif, début, fin) dans le texte normalisé


def _window_after(t: str, end: int) -> tuple[str, int, bool]:
    """Fenêtre de valeur après un contexte : (segment, offset dans `t`, connecteur_vu).
    Si le contexte se termine par la ligne (avec ou sans connecteur)
    la valeur est cherchée sur la LIGNE SUIVANTE (blancs/sauts de ligne sautés)."""
    seg = t[end:end + _WINDOW]
    off = end
    connector_seen = False
    nl = re.match(r"^([ \t]*(?:(?:=|:|->|→|\best\b|\bvaut\b)[ \t]*)?)\n\s*", seg)
    if nl:
        connector_seen = bool(nl.group(1).strip())
        off = end + nl.end()
        seg = t[off:off + _WINDOW]
    m = _SENT_END.search(seg)
    if m:
        seg = seg[:m.start()]
    return _DATE_RX.sub(lambda d: " " * len(d.group()), seg), off, connector_seen


def _prev_excluded(seg: str, start: int) -> bool:
    before = seg[max(0, start - 22):start]
    return bool(_PREV_EXCL.search(before[-12:]) or _EQUIP_PREV.search(before))


def _scan_values(seg: str, *, immediate_only: bool, allow_alnum: bool) -> list[tuple[str, int, int]]:
    out: list[tuple[str, int, int]] = []
    for m in _DIGITS_RX.finditer(seg):
        if immediate_only and m.start() > _IMMEDIATE:
            continue
        if _prev_excluded(seg, m.start()) or _UNIT_AFTER.match(seg[m.end():]):
            continue
        if _YEAR_RX.match(m.group()) and m.start() > _IMMEDIATE:
            continue
        out.append(("code-acces-num", m.start(), m.end()))
    for m in _SPACED_RX.finditer(seg):  # chiffres espacés : toujours en position immédiate
        digits = re.sub(r"\D", "", m.group())
        if not 3 <= len(digits) <= 8 or m.start() > _IMMEDIATE:
            continue
        if _prev_excluded(seg, m.start()) or _UNIT_AFTER.match(seg[m.end():]):
            continue
        out.append(("code-acces-espace", m.start(), m.end()))
    if allow_alnum:
        for m in _ALNUM_RX.finditer(seg):
            tok = m.group()
            if m.start() > _IMMEDIATE or re.fullmatch(r"v\d+", tok) or re.fullmatch(r"\d+(?:h|m|cm|mm|kg|k|w|x)\d*", tok):
                continue
            if _UNIT_AFTER.match(seg[m.end():]) and tok[-1].isdigit():
                continue
            if _prev_excluded(seg, m.start()):
                continue
            out.append(("code-acces-alnum", m.start(), m.end()))
    return out


def _scan_alpha(seg: str) -> list[tuple[str, int, int]]:
    m = _ALPHA_VALUE_RX.match(seg)
    if m and m.group(1) not in _ALPHA_STOP:
        return [("code-acces-alpha", m.start(1), m.end(1))]
    return []


# --------------------------------------------------------------------------
# Codes de vérification / à usage unique / OTP / confirmation / 2FA
# --------------------------------------------------------------------------
# Contexte (« code de vérification », « verification code », « otp », « 2fa »...) puis, après un court
# remplissage sans chiffre (« Stripe Link », « est », « : »), la valeur : 4 à 8 chiffres joints, groupés
# par espaces/tirets, ou alphanumérique court. Un remplissage qui nomme une commande / un prix / une
# référence / un id (« code de confirmation de la commande 1011 ») n'est pas un code.
_OTP_CTX_RX = re.compile(
    r"\b(?:(?:codes?|passcodes?)\s+(?:(?:d|de|du|des|l|la|le|a|au)\s+)*"
    r"(?:verification|verif|confirmation|connexion|securite|authentification|validation|activation|"
    r"reinitialisation|identification|usage unique|unique|sms|email|mail)"
    r"|(?:verification|confirmation|security|login|auth|authentication|sign in|one time|single use|"
    r"reset|2fa|mfa|sms|email)\s+(?:codes?|passcodes?)"
    r"|otp|2fa|mfa|totp|one time pass(?:word|code))\b")
_OTP_FILLER = r"[^\d.!?;\n]{0,40}?"
_OTP_VALUE_RX = re.compile(
    r"(?<![\w#,.\u20ac$])(?:\d{2,4}(?:[ \-]\d{2,4}){1,3}|\d{4,8}"
    r"|(?=[a-z0-9]*\d)(?=[a-z0-9]*[a-z])[a-z0-9]{4,8})(?![\w,]|[.,]\d)")
_OTP_FILLER_EXCL = re.compile(
    r"\b(?:commande|order|facture|invoice|colis|reference|ref|sku|article|produit|product|message|id|"
    r"prix|total|montant|tel|telephone|siret|iban|version|ligne|page)\b")
_OTP_BARE_SPACED_RX = re.compile(r"\bcodes?\s*(?:=|:|->|\u2192|est|vaut)\s*(\d{2,4}(?:[ \-]\d{2,4}){1,3})(?![\w,]|[.,]\d)")


def _spans_otp(t: str) -> list[Span]:
    out: list[Span] = []
    for c in _OTP_CTX_RX.finditer(t):
        seg, off, _ = _window_after(t, c.end())
        m = re.match(_OTP_FILLER + r"(?=" + _OTP_VALUE_RX.pattern + ")", seg)
        if not m:
            continue
        filler = seg[:m.end()]
        if _OTP_FILLER_EXCL.search(filler):
            continue
        v = _OTP_VALUE_RX.match(seg, m.end())
        if not v:
            continue
        digits = re.sub(r"\D", "", v.group())
        if v.group().isdigit() or re.search(r"[ \-]", v.group()):
            if not 4 <= len(digits) <= 8:
                continue
        if _UNIT_AFTER.match(seg[v.end():]):
            continue
        if _YEAR_RX.match(v.group()) and not re.search(r"(?:=|:|\best\b|\bvaut)\s*$", filler):
            continue
        out.append(("code-verification", off + v.start(), off + v.end()))
    for m in _OTP_BARE_SPACED_RX.finditer(t):
        if 4 <= len(re.sub(r"\D", "", m.group(1))) <= 8 and not _UNIT_AFTER.match(t[m.end(1):]):
            out.append(("code-verification", m.start(1), m.end(1)))
    return out


# --------------------------------------------------------------------------
# Pièces d'identité
# --------------------------------------------------------------------------
_ID_CTX_RX = re.compile(
    r"\b(?:cni|carte (?:nationale )?d identite|piece d identite|passeport|passport|titre de sejour|"
    r"permis de conduire|carte vitale)\b")
_ID_VALUE_RX = re.compile(r"(?:\bn\s*°?|\bno\b|\bnumero\b|\bnum\b|=|:|#|\best\b)\s*([a-z0-9]{8,15})\b")
_NIR_RX = re.compile(r"(?<!\d)[12][ .]?\d{2}[ .]?(?:0[1-9]|1[0-2])[ .]?(?:\d{2}|2[ab])[ .]?\d{3}[ .]?\d{3}(?:[ .]?\d{2})?(?!\d)")


def _spans_identity(t: str) -> list[Span]:
    out: list[Span] = []
    for c in _ID_CTX_RX.finditer(t):
        seg, off, _ = _window_after(t, c.end())
        for v in _ID_VALUE_RX.finditer(seg[:60]):
            tok = v.group(1)
            if sum(ch.isdigit() for ch in tok) >= 6:
                out.append(("piece-identite", off + v.start(1), off + v.end(1)))
    for m in _NIR_RX.finditer(t):
        out.append(("nir", m.start(), m.end()))
    return out


def _spans_access(t: str) -> list[Span]:
    out: list[Span] = []
    for m in _STRONG_RX.finditer(t):
        seg, off, _ = _window_after(t, m.end())
        # « code box 730915 » : numéro de box, pas un code (sauf connecteur explicite).
        if m.group().endswith("box"):
            bn = _BOX_NUMBER_AFTER_CTX.match(seg)
            if bn:
                seg = seg[:bn.start(1)] + " " * len(bn.group(1)) + seg[bn.end(1):]
        for name, a, b in _scan_values(seg, immediate_only=False, allow_alnum=True):
            out.append((name, off + a, off + b))
        if _ALPHA_CTX.search(m.group()):
            for name, a, b in _scan_alpha(seg):
                out.append((name, off + a, off + b))
    for m in _WEAK_RX.finditer(t):
        seg, off, had_conn = _window_after(t, m.end())
        cm = re.match(_CONNECTOR, seg)
        if cm or had_conn:
            start = cm.end() if cm else 0
            for name, a, b in _scan_values(seg[start:], immediate_only=True, allow_alnum=True):
                out.append((name, off + start + a, off + start + b))
            if _ALPHA_CTX.search(m.group()):
                # Wi-Fi : le connecteur doit être `:`/`=`/`->` (pas « est » : « le wifi est lent »).
                lead = seg[:start] if cm else ""
                if had_conn or re.search(r"(?:=|:|->|→)", lead):
                    for name, a, b in _scan_alpha("=" + seg[start:]):
                        out.append((name, off + start + a - 1, off + start + b - 1))
    for m in _BARE_CODE_RX.finditer(t):
        before = t[max(0, m.start() - 25):m.start()]
        if re.search(r"(?:http|erreur|error|statut|status|reponse)\s*$", before):
            continue
        v = m.group(1)
        if _YEAR_RX.match(v) and not re.search(r"(?:=|:|est|vaut)\s*" + v, m.group()):
            continue
        if _UNIT_AFTER.match(t[m.end(1):]):
            continue
        out.append(("code-acces-num", m.start(1), m.end(1)))
    return out


def _spans(text: str) -> list[Span]:
    """Tous les motifs trouvés, positions dans `text` (la normalisation préserve la longueur)."""
    found: list[Span] = []
    for name, rx in LEGACY_PATTERNS:
        for m in rx.finditer(text):
            found.append((name, m.start(), m.end()))
    t = _norm(text)
    found += _spans_access(t)
    found += _spans_identity(t)
    found += _spans_otp(t)
    return found


def detect(text: object) -> list[str]:
    """Noms de motifs de secret trouvés dans `text` (liste triée, sans doublon, sans valeur)."""
    if not isinstance(text, str) or not text:
        return []
    return sorted({name for name, _a, _b in _spans(text)})


MASK = "[SECRET_MASQUE]"


def mask(text: object) -> object:
    """`text` avec chaque valeur détectée remplacée par `[SECRET_MASQUE]` (non-str rendu tel quel).
    Idempotent. Les spans qui se chevauchent sont fusionnés."""
    if not isinstance(text, str) or not text:
        return text
    return _apply_mask(text, [(a, b) for _n, a, b in _spans(text)])


_JSON_PUNCT_RX = re.compile(r'\\[nrt]|["{}\[\],]')


def _flatten_json_like(text: str) -> str:
    """Texte de MÊME LONGUEUR où la ponctuation JSON (guillemets, accolades, virgules, échappements
    `\\n`) est remplacée par des espaces : `"key": "code-porte", "value": "4821"` devient une suite
    `key : code-porte   value : 4821` où le contexte et la valeur se retrouvent dans une même fenêtre."""
    return _JSON_PUNCT_RX.sub(lambda m: " " * len(m.group()), text)


def mask_loose(text: object) -> object:
    """Comme `mask`, mais détecte AUSSI à travers la structure JSON (texte non parseable, tronqué) :
    une clé de contexte et une valeur secrète dans deux chaînes voisines sont masquées."""
    if not isinstance(text, str) or not text:
        return text
    spans = [(a, b) for _n, a, b in _spans(text)]
    spans += [(a, b) for _n, a, b in _spans(_flatten_json_like(text))]
    return _apply_mask(text, spans)


def _apply_mask(text: str, raw_spans: list[tuple[int, int]]) -> str:
    spans = sorted(raw_spans)
    if not spans:
        return text
    merged: list[list[int]] = []
    for a, b in spans:
        if merged and a <= merged[-1][1]:
            merged[-1][1] = max(merged[-1][1], b)
        else:
            merged.append([a, b])
    # Un masque ne traverse JAMAIS un guillemet ni une séquence d'échappement `\x` : le JSON
    # environnant reste valide (les valeurs masquées sont découpées autour de ces barrières).
    pieces: list[tuple[int, int]] = []
    for a, b in merged:
        i, start = a, a
        while i < b:
            if text[i] == '"':
                if i > start:
                    pieces.append((start, i))
                start = i + 1
            elif text[i] == "\\":
                if i > start:
                    pieces.append((start, i))
                i += 1
                start = i + 1
            i += 1
        if b > start:
            pieces.append((start, b))
    out, pos = [], 0
    for a, b in pieces:
        out.append(text[pos:a])
        out.append(MASK)
        pos = b
    out.append(text[pos:])
    return "".join(out)


# --------------------------------------------------------------------------
# Contrôle STRUCTUREL d'un atome (key + value + rationale + tags reliés)
# --------------------------------------------------------------------------
# Un secret peut être RÉPARTI : contexte dans la clé ou un tag (« code-porte »), valeur seule dans
# `value`. Chaque chaîne inspectée isolément ne voit rien ; on relie donc chaque facette de contexte
# à la valeur (`<facette> : <valeur>`). Seuls les champs TEXTE de l'atome sont lus : jamais les
# identifiants de provenance (conversation_uid, message_ids, source_ref), qui ne sont pas des codes.
ATOM_TEXT_FIELDS = ("key", "value", "rationale", "supersede_key_hint")
_CTX_VALUE_HEAD = 240    # seule la tête de la valeur sert à relier un contexte (fenêtre ~80 car.)
_CTX_RATIONALE_TAIL = 80
_SLUG_SPLIT = re.compile(r"[^A-Za-z0-9\u00c0-\u024f]+")


def _slug_tails(slug: str) -> list[str]:
    """`code-porte-garage` -> [`code porte garage`, `porte garage`, `garage`] : chaque fin de clé peut
    être le contexte immédiat de la valeur (contexte faible : connecteur juste avant la valeur)."""
    words = [w for w in _SLUG_SPLIT.split(slug) if w][-12:]
    return [" ".join(words[i:]) for i in range(len(words))]


def _access_contexts(slug: str) -> list[str]:
    """Contextes d'accès reconnus N'IMPORTE OÙ dans une facette structurée (`cadenas-garage`,
    `wifi-maison`, `code-porte-garage`) : chaque occurrence est isolée pour être suivie d'un
    connecteur (`cadenas : <valeur>`) — le contexte n'a pas besoin de terminer la clé."""
    t = _norm(slug)
    return [m.group().strip() for rx in (_STRONG_RX, _WEAK_RX) for m in rx.finditer(t)]


def _context_facets(atom: dict) -> list[str]:
    out: list[str] = []
    for f in ("key", "supersede_key_hint"):
        v = atom.get(f)
        if isinstance(v, str):
            out += _slug_tails(v) + _access_contexts(v)
    for t in atom.get("tags") or []:
        if isinstance(t, str):
            out += _slug_tails(t) + _access_contexts(t) + [t]
    r = atom.get("rationale")
    if isinstance(r, str) and r.strip():
        out.append(r.strip()[-_CTX_RATIONALE_TAIL:])
    return list(dict.fromkeys(x for x in out if x))


def detect_atom(atom: object) -> list[str]:
    """Noms de motifs de secret trouvés dans l'atome pris COMME STRUCTURE (liste triée, sans valeur) :
    chaque champ texte seul, puis chaque facette de contexte reliée à la valeur."""
    if not isinstance(atom, dict):
        return []
    found: set[str] = set()
    for f in ATOM_TEXT_FIELDS:
        v = atom.get(f)
        if isinstance(v, str):
            found.update(detect(v))
    for t in atom.get("tags") or []:
        if isinstance(t, str):
            found.update(detect(t))
    value = atom.get("value")
    if isinstance(value, str) and value:
        head = value[:_CTX_VALUE_HEAD]
        for facet in _context_facets(atom):
            found.update(detect(facet + " : " + head))
    return sorted(found)
