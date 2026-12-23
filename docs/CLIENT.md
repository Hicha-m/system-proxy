# Utiliser les proxies depuis un autre projet

La collecte quotidienne remplit Cloudflare D1. Un autre projet lit cette base et
récupère les proxies qui marchent pour le site voulu, sans installer le collecteur.

## 1. Demander la vérification d'un site

Dans GitHub : **Actions → Check a site → Run workflow**. Il faut un droit
d'écriture sur le dépôt, donc un visiteur ne peut pas la lancer.

| Champ | Exemple |
| --- | --- |
| `site` | `www.linkedin.com` |
| `path` | une page publique, `/` par défaut |
| `duration` | `once`, `1 week`, `1 month`, `2 months`, ou `stop` pour arrêter |

Le site est vérifié tout de suite, puis chaque jour à 08:41 UTC jusqu'à la fin de
la durée choisie. Relancer l'Action sur le même site remplace sa durée.
`without_proxy` donne la réponse du site sans proxy : si elle n'est pas
`success`, le site refuse ce type de requête et les proxies n'y sont pour rien.

Le dépôt est public : le nom du site et les totaux sont visibles dans les journaux
de l'Action, mais pas les adresses des proxies. GitHub coupe les tâches planifiées
d'un dépôt public après 60 jours sans activité.

En local, avec les mêmes variables : `system-proxy-site check www.linkedin.com --days 30`,
`list`, `stop`.

## 2. Lire les proxies

~~~bash
pip install git+https://github.com/Hicha-m/system-proxy
export CLOUDFLARE_ACCOUNT_ID=...
export CLOUDFLARE_D1_DATABASE_ID=...
export CLOUDFLARE_API_TOKEN=...   # la permission « D1 Read » suffit
~~~

~~~python
from system_proxy.client import get_proxies, report

proxies = get_proxies("www.linkedin.com", limit=10)
urls = [p.url for p in proxies]          # JobSpy : scrape_jobs(..., proxies=urls)
requests.get(url, proxies=proxies[0].requests, timeout=15)
~~~

Les proxies qui ont récemment marché sur le site viennent en premier, avec
`verified=True`. La liste est complétée par ceux qui ont seulement réussi le test
général ; `only_verified=True` les écarte. Hors Python :

~~~bash
system-proxy-get www.linkedin.com --only-verified --format json
~~~

`report("www.linkedin.com", proxy, 200)` enregistre le résultat d'une vraie
requête et améliore le classement. Il demande la permission « D1 Write ».

## Limites

- Ce sont des proxies publics et inconnus : jamais de mot de passe, de compte ni
  de donnée personnelle à travers eux, et garder la vérification TLS active.
- Ils tombent vite en panne. Prévoir d'essayer le suivant en cas d'échec.
- Un proxy ne contourne ni un captcha ni les règles d'utilisation d'un site.

## Stockage

`target_observations` reçoit une ligne par proxy et par vérification, avec
`project_id` vide et `target_id` égal au nom de domaine. Les lignes de plus de
30 jours sont supprimées par la tâche quotidienne. `watched_sites` contient les
sites suivis et leur date de fin ; l'outil la crée au premier usage.
