# ARAC BRAIN — notes de version 1.2.0 (non publiée)

*Relecture « portrait » en deux passes et filtre de secrets, en option.*

---

## Ce qui change pour vous

- **Le rendu des messages porte leur date**, pour tous, sans rien activer : `AAAA-MM-JJ`
  ou « date inconnue ». Le texte envoyé au modèle change donc à la mise à jour.
- **Deux options, désactivées par défaut** : `ARAC_CORTEX_TWO_PASS` (deux passes) et
  `ARAC_CORTEX_SECRET_FILTER` (filtre de secrets).
- **Deux gardes actives pour tous, même sans option** : parking avec reprise différée des
  conversations dont les quarantaines se répètent ou dont le contrat plante, et refus d'un
  remplacement fondé sur une preuve plus ancienne que celle de l'atome en place. Détail et autres réglages : [`CONFIGURATION.md`](CONFIGURATION.md) section 5.
- **Un outil de rejeu à blanc** : `tools/two_pass_dry_replay.py` (`--dry-run` n'appelle aucun
  modèle ; sans lui, il dépense votre abonnement).

## Ce qui n'a pas été exercé

Seule la suite de tests hermétique a tourné (substituts du modèle, du garde-dépense et de la
base). Aucun `claude` réel, aucune base : le chemin de bout en bout est **écrit, non
exercé**.

## Ce qui n'est pas reporté

Mode drain, quota, authentification et préflight du curateur, durée de vie configurable du
verrou ; estimation par éléments du garde-dépense. Voir le [`CHANGELOG`](../CHANGELOG.md).

## Comment mettre à jour

`git pull`, puis redémarrage des services du curateur. Aucune migration.
