# P1 — Fiabilite, destinations, erreurs et retention

Les donnees proviennent soit de la verification active de la cible fixe
`https://www.gstatic.com/generate_204`, soit d'observations **passives** fournies par
une application pour une destination autorisee. Aucun nouveau sondage
automatique d'autres domaines n'est active.

## 1. Fiabilite et vieillissement

Les exports utilisent un **score de Wilson sur une fenetre glissante**
de sept jours par defaut (`score_window_hours=168`). L'age maximal
du dernier controle reste 24 heures par defaut. Il faut au moins deux
succes, deux observations et un **dernier resultat positif**.
Les anciens succes ne peuvent donc pas masquer des echecs recents.
Ces nouveaux seuils sont configurables par profil :
`score_window_hours` (1–720) et `min_observations` (2–100).
Le resultat de la cible de reference ne prouve jamais l'acces a un
autre site.

## 2. Destination

`system-proxy-domain record` permet toujours d'enregistrer un resultat
issu de la requete autorisee d'une application cliente, sans requete
reseau supplementaire. Le rapport par domaine distingue :

- `success` : application accessible ;
- `proxy_error` / `network_error` : echecs de transport pour cette destination ;
- `target_denied`, `rate_limited`, `challenge` : blocages du
  site, comptes separes des echecs du proxy ;
- `unknown` : resultat non concluant.

403 et 429 rendent le proxy **non eligible sur la destination pour
l'instant**, mais n'abaissent pas artificiellement le score de
transport global ni son score de transport par destination.
Les rapports conservent les champs anciens pour compatibilite et
ajoutent `transport_failures` et `restrictions`.

## 3. Diagnostic

La verification produit des motifs standards (par exemple `timeout`,
`tls_error`, `dns_resolution_failed`, `network_policy_denied`,
`proxy_or_target_denied`). Les erreurs de cible et de politique
sont `unavailable`, et non des preuves de panne du proxy.
Aucun texte d'exception brut, URL privee ou secret n'est retourne.

## 4. Politique de nettoyage

Appliquee automatiquement a la fin de chaque campagne (`ci/daily.sh`),
apres la synchronisation D1 :

| Donnee | Regle |
|---|---|
| Observations brutes (`checks`, `url_checks`, `destination_observations`, `gateway_attempts`, `target_observations`) | supprimees apres **30 jours** |
| Derniere observation de chaque proxy (et par destination) | **toujours conservee** |
| `endpoints`, `provenance`, `daily_runs` | jamais supprimees |
| Base Cloudflare D1 | non concernee |

- Au plus 50 000 lignes par campagne ; une campagne en ajoute jusqu'a 30 000.
- Une sauvegarde SQLite verifiee est creee avant tout effacement, et une
  erreur annule la transaction.
- Le fichier est compacte (`VACUUM`) quand plus de 20 % de ses pages sont vides.
- Les scores utilisent 7 jours d'historique : 30 jours ne les changent pas.

Reglages : `PROXY_RETENTION_DAYS` (7 a 3650), `PROXY_RETENTION_MAX_DELETE`,
et `PROXY_RETENTION_AUTO_APPLY=0` pour revenir a une simple previsualisation.

~~~bash
system-proxy-retention            # previsualiser, sans rien modifier
system-proxy-retention --apply    # appliquer a la main
~~~

## Tests

Le test `quick` de la CI appelle les tests offline, dont
`tests/test_p1.py` : fenetres temporelles, ordre d'arrivee,
restrictions, categorisation des erreurs, retention et sauvegardes.
Aucun proxy tiers n'est contacte par ces tests.
