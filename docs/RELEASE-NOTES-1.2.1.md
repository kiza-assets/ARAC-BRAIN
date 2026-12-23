# ARAC BRAIN — notes de version 1.2.1

*Version corrective : le curateur ne se bloque plus sur un « 429 », et ne confond plus deux
mois.*

---

## Faut-il mettre à jour ?

**Oui, si votre curateur tourne.** Les deux premiers défauts touchent toutes les
installations, sans option particulière.

## Ce qui est corrigé

- **Le blocage sur « 429 ».** Un montant ou un numéro 429 dans une réponse du modèle était lu
  comme l'erreur « trop de demandes ». Le passage était jeté et le même lot revenait sans fin,
  en dépensant votre abonnement à chaque essai. Signe à chercher dans `arac.run_receipts` :
  des passages successifs en `spawn_failed`, `stop_reason` à `spawn:quota`, alors que votre
  forfait n'est pas épuisé.
- **Les faux doublons.** Un relevé de février pouvait être écarté comme copie de celui de
  janvier. Deux clés datées ou numérotées différemment donnent maintenant deux atomes.
- **Le mode deux passes** (`ARAC_CORTEX_TWO_PASS`, désactivé par défaut) s'arrêtait sur une
  erreur après la première passe. Il va maintenant au bout dans les tests ; il n'a pas été
  exercé avec un vrai modèle.

## Retrouver ce qui a été écarté

Rien n'est effacé : les atomes écartés sont dans `arac.digestion_review_queue`. Cette version
ne les remet pas d'elle-même. Pour les relire :

```sql
SELECT id, created_at, scope, proposed_atom->>'key' AS cle, proposed_atom->>'value' AS valeur
FROM arac.digestion_review_queue
WHERE drop_reason IN ('atom_quarantine', 'kept_lower_confidence')
ORDER BY id;
```

## Comment mettre à jour

`git pull`, puis redémarrage des services du curateur s'ils tournent en continu. Aucune
migration, aucun réglage nouveau.
