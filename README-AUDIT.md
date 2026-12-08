# Universal Sandbox MCP — audit de la V3.3 et correctif OAuth

> **Mise à jour :** le retour de production `sandbox: expected exactly one name=basic` invalide l’hypothèse selon laquelle le scope `basic` existe dans le realm importé. La procédure et le correctif Subject décrits ci-dessous sont historiques ; utiliser maintenant [README-SUBJECT.md](README-SUBJECT.md). Les autres constats de cet audit restent ouverts.

**Date :** 8 décembre 2026
**Périmètre :** code de l'archive `universal-sandbox-mcp-v3.3.zip` auquel est appliqué `usm-v3.3-integration-patch.zip`. Les journaux du test `verify:e2e` sur genesis complètent cette revue. Il ne s'agit pas d'une inspection directe de l'hôte ni d'un audit d'intrusion.

## Verdict

**NON VALIDÉ pour une utilisation de production ou un déploiement automatique sans supervision.** Le contrôle E2E fourni par l'opérateur reproduit le refus des deux jetons par les gateways locaux, avant même la découverte des outils. Le problème actuel ne peut donc pas être expliqué uniquement par le forfait ChatGPT, Cloudflare ou le callback.

### Preuves disponibles

| Vérification | Résultat observé | Portée |
|---|---|---|
| OAuth authorization code + PKCE | HTTP 200 pour les deux realms | Test réel fourni par l'opérateur |
| Renouvellement OAuth | HTTP 200 pour les deux realms | Test réel fourni par l'opérateur |
| Émetteur, audience, azp, utilisateur, scope, typ, expiration | OK | Décodage diagnostique des jetons, pas une vérification cryptographique |
| `iat/sub` | MISMATCH | Au moins l'une des deux conditions du diagnostic échoue |
| `initialize` local avec jeton réel | HTTP 401 sur les deux gateways | Blocage serveur confirmé |
| Rejet des jetons d'un autre realm | OK | Test réel, mais ne prouve pas l'acceptation d'un bon jeton |
| `tools/list`, appels réels et transport public authentifié | Non atteints | Ne pas les déclarer réussis |
| ChatGPT | Outils indisponibles lors des essais précédents | La compatibilité finale reste à tester |

### Cause la plus probable et incohérence confirmée

Les trois générateurs de clients OIDC définissent explicitement `defaultClientScopes` sans `basic` : `scripts/setup.py`, `maintenance/setup.py`, `maintenance/factory.py`. Or Keycloak 25+ fournit le mapper Subject (`oidc-sub-mapper`) dans le scope `basic`. Les deux validateurs (`gateway/security.py`, `maintenance/server.py`) exigent `exp`, `iat`, `iss`, `aud`, `sub`. Les tests synthétiques utilisaient systématiquement des jetons contenant `sub` et `iat`, et ne vérifiaient pas la correspondance avec les clients générés.

Les tests ajoutés reproduisent indépendamment l'échec de chaque claim requis absent avec des jetons signés RSA ; ils ne prouvent pas lequel manque effectivement dans le jeton de genesis, car la sortie précédente regroupe les deux conditions. Le nouveau diagnostic les sépare et vérifie aussi les claims du jeton renouvelé. Le correctif ajoute le scope `basic` aux deux clients principaux et aux futurs clients enfants ; la réconciliation vérifie le mapper actif et attache le scope aux clients principaux existants. Aucune validation JWT n'est supprimée.

Références :
- [Keycloak, migration 25 : basic et sub](https://www.keycloak.org/docs/25.0.6/upgrading/)
- [Keycloak, mappers de protocole : Subject](https://www.keycloak.org/admin-api/protocol-mappers)

## Inventaire des constats

P0 = blocage du parcours principal ; P1 = risque sérieux de disponibilité, sécurité ou cohérence ; P2 = robustesse, exploitation ou dette technique. Les constats ci-dessous décrivent le code de départ, et non une preuve d'exploitation sur genesis. Le patch joint traite le P0 lié aux scopes et une partie du diagnostic/synchronisation. Les autres travaux restent ouverts.

| ID | Niveau | Constat et emplacement | Remédiation / test de réception | Statut |
|---|---|---|---|---|
| A01 | P0 | `scripts/setup.py`, `maintenance/setup.py` : `basic` omis dans les clients utilisateurs ; `gateway/security.py`, `maintenance/server.py` requièrent `sub`. | Ajouter `basic`, vérifier `oidc-sub-mapper`, obtenir un vrai JWT et appeler les deux gateways. | Patch fourni ; E2E réel à rejouer |
| A02 | P0 | `maintenance/factory.py:Keycloak.provision` : même omission pour les nouveaux clients enfants. | Ajouter `basic` ; tester le jeton enfant puis le proxy public authentifié. | Nouveaux clients corrigés ; migration des clients enfants déjà créés reste à faire |
| A03 | P1 | `scripts/reconcile-oauth.py`, `scripts/reconcile-install.py:update_template` : réconciliation des rôles et scopes offline mais pas du scope Subject. | Réconciliation vérifiant le mapper, mise à jour des modèles d'import, test d'idempotence. | Patch fourni pour les deux clients principaux |
| A04 | P1 | `gateway/app.py:authenticate_mcp`, `maintenance/server.py:authorized` : toutes les exceptions JWT deviennent un même 401. | Journaliser uniquement des catégories sûres (claim manquant, signature, expiration, JWKS indisponible), pas de jeton ou secret ; distinguer panne amont. | Ouvert |
| A05 | P2 | `scripts/check-mcp-oauth.py:jwt_diagnostics` regroupe `iat/sub`; l'ancien script ne montre pas les claims du jeton renouvelé. | Résultats séparés, diagnostic sur les deux jetons. | Patch fourni |
| A06 | P2 | `scripts/check-mcp-oauth.py:obtain_token` : callback temporaire retiré dans finally, mais interruption brutale peut le laisser ; offline grant peut subsister. | Client de test distinct ou nettoyage vérifiable du callback et révocation du seul grant de test ; conserver les grants ChatGPT. | Ouvert |
| A07 | P1 | `scripts/setup-all.sh`, `scripts/check-maintenance.py`, `scripts/setup-named-tunnels.py:check_public` : readiness = health, métadonnées et 401 attendu, sans parcours utilisateur authentifié. | État explicite « installé mais non validé », gate OAuth réel requis avant acceptation. | E2E disponible, pas obligatoire au setup |
| A08 | P1 | `maintenance/factory.py:deploy` : probe interne sans OAuth ; `public_check` intervient après la bascule et l'arrêt de l'ancien conteneur. Un échec externe ne déclenche pas automatiquement de rollback. | Préparer candidat, vérifier un vrai parcours OAuth et le proxy en environnement de test, bascule contrôlée et restauration si le contrôle échoue. | Ouvert |
| A09 | P1 | `maintenance/factory.py:deploy,rollback` : avec `persistent_data`, ancien service arrêté avant test candidat, même volume monté ; une migration peut rendre l'ancien code incompatible. | Sauvegarde des données et restauration contrôlée, test avec schéma modifié et panne injectée. | Ouvert |
| A10 | P1 | `maintenance/factory.py:reconcile` : contrôle processus/port seulement, exceptions ignorées. | Sonde MCP authentifiée, délais/circuit breaker, alerte structurée et tests de panne. | Ouvert |
| A11 | P1 | `maintenance/admin.py:wait,dispatch`, `maintenance/watchdog.py` : `/health` du gateway est statique ; watchdog ignore les services arrêtés et ne répare pas Keycloak, PostgreSQL, proxy, tunnel ou toute la maintenance. | Readiness dépendante de JWKS/runner, contrôles ciblés des dépendances ; distinguer arrêt volontaire et panne ; conserver validation opérateur pour opérations destructrices. | Ouvert |
| A12 | P1 | `maintenance/admin.py:rebuild` : retour `ok:false, rolled_back:true` peut être enregistré `succeeded` par `maintenance/jobs.py:Jobs.submit`. | Statuts distincts `failed`, `rolled_back`, `succeeded` et test de rollback. | Ouvert |
| A13 | P1 | `scripts/reconcile-install.py:FILES` synchronise une liste incomplète ; gateway, runner et plusieurs modules de maintenance ne sont pas copiés/reconstruits. | Manifestes de versions et empreintes pour toutes les sources, plan d'application, tests de dérive et migration explicite. | Synchronisation du seul correctif OAuth/Factory ajoutée ; reste ouvert |
| A14 | P1 | `maintenance/admin.py:resize` modifie `/opt/.../control/.env`, pas le checkout. | Une seule configuration de référence persistante, export/plan de migration et preuve d'égalité après changement. | Ouvert |
| A15 | P1 | `mise.toml` : `up`, `build`, `tunnel`, `gpu` sélectionnent leur propre mode ; ne lisent pas le mode actif. | Tâches sensibles au mode enregistré ; changement de mode explicitement approuvé ; test de non-régression KVM. | Ouvert ; ne pas lancer `mise run up` sur KVM |
| A16 | P1 | `maintenance/admin.py:snapshot,resize` : copies QCOW2 locales, pas de sauvegarde cohérente des bases OAuth, registre Factory, volumes enfants, configuration et secrets ; pas de sauvegarde hors hôte. | Plan de sauvegarde chiffrée, restaurations vérifiées et vérification d'intégrité des disques ; pas de suppression automatique des sauvegardes. | Ouvert |
| A17 | P1 | `scripts/setup-all.sh`, `scripts/install-maintenance.sh` : refus si le répertoire de contrôle existe, y compris si installation partielle ; `reconcile-install` exige plusieurs services déjà présents. | Installer par étapes idempotentes, journal d'état, reprise testée à chaque interruption. | Ouvert |
| A18 | P2 | `gateway/requirements.txt`, `maintenance/requirements.txt`, Dockerfiles, `compose*.yml` : intervalles de versions et tags mutables (`latest`, `alpine`, `ubuntu:24.04`, `noble/current`). | Lockfiles et digests vérifiés sur la machine cible, processus de mise à jour explicite ; archive avec provenance et nomenclature des composants. | Ouvert |
| A19 | P2 | `kvm/launch.py:ensure_disk` : image Ubuntu `current`, contrôle SHA256 téléchargé de la même origine, sans vérification de signature indépendante. | Image versionnée et somme signée selon procédure officielle Ubuntu. | Ouvert |
| A20 | P1 | `maintenance/factory.py:Keycloak.provision` : le provisionneur dispose de `manage-clients` dans tout le realm de maintenance, pas uniquement sur les clients enfants ; secret injecté dans Factory. | Dédier un realm aux enfants ou permissions fines testées ; séparer le compte d'administration de la Factory et les clients propriétaires. | Ouvert |
| A21 | P1 | `compose.yml`, `compose.kvm.yml`, `maintenance/factory.py` : isolation des volumes et du socket Docker, mais accès réseau sortant sans politique explicite excluant réseau local/host et services de contrôle. | Tester et documenter les flux autorisés ; isoler le réseau local non nécessaire, avec dérogations opérateur explicites. | Ouvert ; aucune intrusion constatée |
| A22 | P2 | `runner/core.py:start`, `gateway/app.py:http_request`, `maintenance/jobs.py` : historique persistant des commandes et logs pouvant contenir des secrets ; outils de publication par liens porteurs. | Redaction et politique de rétention, secrets hors arguments, expiration et révocation de liens ; permissions minimales. | Ouvert |
| A23 | P2 | `runner/core.py`, `maintenance/jobs.py`, `maintenance/server.py`: pas de politique globale de rétention des jobs, logs et uploads expirés ; certaines réponses/logs non plafonnés. | Quotas configurables pour protection du disque, collecte des uploads expirés et mesure de charge, sans supprimer les données utilisateur. | Ouvert |
| A24 | P2 | `kvm/launch.py:resources` : `auto` réserve 2 Gio, utilise les CPU disponibles ; aucune garantie contre contention ou surallocation ultérieure. | Test sur machine chargée, limites explicites facultatives, télémétrie de mémoire/disque ; distinguer GPU Docker de KVM sans passthrough. | Ouvert |
| A25 | P1 | `requirements-test.txt`, `tests/test_gateway.py`, `tests/test_core.py` : MCP et tmux peuvent être absents et tests ignorés ; `tests/test_gateway` remplace le validateur et le runner. | CI avec dépendances réelles, zéro skip sur les parcours obligatoires, vrais conteneurs et vrai Keycloak pour intégration. | Ouvert |
| A26 | P2 | `scripts/setup-named-tunnels.py` : règle Cloudflare BIC externe, TLS et DNS wildcard dépendent du compte ; diagnostics limités aux routes sondées. | Documenter état externe et contrôle de conformité, ne pas modifier silencieusement le WAF ; configurer seulement les noms nécessaires. | Ouvert ; routes validées par opérateur |
| A27 | P1 | `maintenance/jobs.py` et `runner/core.py:recover` marquent les jobs interrompus au redémarrage sans reprise transactionnelle ; un build ou opération admin peut avoir déjà produit des effets. | Journal d'opération et reprise idempotente, tests d'arrêt brutal pendant build, snapshot et bascule. | Ouvert |

## Points positifs vérifiés dans les sources

- Les gateways exigent signature RS256, issuer, audience, type de jeton, client, compte propriétaire, scope et claims temporels. Le patch ne relâche aucune vérification.
- OAuth : PKCE S256, clients confidentiels, mots de passe et secrets générés localement, pas de password grant activé pour les clients propriétaires.
- Le proxy public Keycloak expose les routes de realm et les ressources nécessaires, et non l'API d'administration via ce proxy.
- Le runner n'expose pas de port hôte par défaut, ne monte pas `/var/run/docker.sock` ni le home de l'utilisateur ; la VM dispose d'un disque dédié. L'absence de montages n'est pas une preuve de sécurité totale.
- La Factory extrait les ZIP dans un répertoire temporaire, rejette traversée de chemin, liens symboliques et fichiers spéciaux ; Podman tourne rootless et les conteneurs enfants ne reçoivent pas les secrets du provisionneur par défaut.
- Le superviseur privilégié expose des opérations nommées via un socket Unix contrôlé, pas un shell root généraliste. Conserver cette frontière.
- Les tests existants couvrent plusieurs contrôles négatifs, l'extraction d'archive, les fichiers, les jobs, des configurations KVM et des scénarios simulés de rollback.

## Validation effectuée dans cet environnement

- Avant patch : `python -m pytest -q tests --disable-warnings -rs` → **74 réussis, 2 ignorés**.
- Après patch : même commande → **81 réussis, 2 ignorés**.
- Les 7 cas ajoutés testent le refus de JWT RSA privés de `sub` / `iat`, la distinction des diagnostics, le rejet d'un scope Subject absent/désactivé et la configuration du client OAuth enfant. Les tests existants sont enrichis pour les modèles d'import et la réconciliation idempotente.
- Les 2 skips concernent tmux absent et le SDK MCP absent. Docker, Podman, QEMU, `/dev/kvm`, Keycloak et Cloudflare ne sont pas disponibles ici pour un véritable test de déploiement. Aucun scan CVE en temps réel ni pentest de genesis n'a été exécuté. Aucun accès à l'hôte ou aux secrets réels.
- Le patch est un correctif source ciblé, pas une certification de l'ensemble des 27 constats ni une V4 entièrement corrigée. Le code est compatible avec le checkout V3.3 + patch d'intégration fourni ; des modifications manuelles divergentes feront échouer la pré-vérification plutôt que d'être écrasées.

## Application du correctif

Depuis le checkout de l'opérateur, après revue du patch :

```bash
unzip -o ~/Downloads/usm-v3.3-audit-patch.zip -d /tmp
bash /tmp/usm-v3.3-audit-patch/apply.sh "$PWD" --reconcile
mise run verify:e2e
```

Sans `--reconcile`, le script applique seulement les modifications aux fichiers sources. La réconciliation conserve les ports, les noms de domaine, les secrets et les volumes existants ; elle sauvegarde la configuration précédente, met à jour les imports générés et les deux clients OAuth existants, copie les fichiers de ce correctif dans le checkout de contrôle, puis redémarre Admin et Factory. Ne pas exécuter pendant un déploiement ou une opération de maintenance active. Ni le runner KVM, ni le gateway principal, ni les tunnels n'ont à être reconstruits par ce correctif.

La réconciliation s'arrête explicitement si le scope `basic` n'existe pas dans le realm ou si son mapper Subject d'accès n'est pas actif. Elle ne modifie pas globalement un scope potentiellement personnalisé et ne désactive pas la validation JWT. Les MCP enfants déjà existants ne sont pas migrés par cette correction ; le générateur des futurs MCP est corrigé.

Pour le test E2E, demander deux nouvelles autorisations utilisateur, ne jamais réutiliser un ancien jeton. Le résultat doit désormais distinguer `iat` et `sub` et tester les jetons renouvelés. Le résultat attendu (non observé sur genesis à ce stade) est `SERVER INTEGRATION PASS (both)`. Les comptes doivent ensuite être reconnectés/actualisés côté ChatGPT. Si le test échoue, conserver le statut d'échec ; ne pas modifier les validations pour le faire passer.

## Conditions de réception pour une version stable

1. Installation neuve réelle des deux modes Docker et KVM ; reprise après interruptions à chaque étape ; ports occupés et DNS existants testés.
2. Authentification réelle Keycloak pour les deux clients : scopes, claims, PKCE, renouvellement, refus des mauvais jetons, `initialize`, `tools/list`, puis tests de lecture et commande/fichier temporaires sur les deux routes locales et publiques.
3. Déploiement d'un MCP enfant de test dans un environnement dédié : build réel, autorisation OAuth réelle, invocation publique `ping`, nouvelle version, version volontairement invalide, arrêt/redémarrage, rollback vérifié y compris données si persistantes.
4. Crash des composants, redémarrage de l'hôte, redémarrage des services, indisponibilité Keycloak/PostgreSQL/tunnel et reprise contrôlée ; démontrer que l'état n'est jamais déclaré sain sur une simple réponse `/health`.
5. Sauvegarde/restauration cohérente sur environnement de test, y compris identité, registre, volumes, disque KVM, configurations et secrets chiffrés. Vérification des empreintes de versions et absence de dérive entre la source et le déploiement.
6. Contrôles de sécurité : rôles par client, isolation de l'hôte, réseau sortant, limites de stockage, secrets/logs, résistance aux entrées non fiables et accès inter-realm/inter-client.
7. CI sur versions verrouillées, dépendances réelles, zéro skip dans les suites obligatoires. Rapport de résultats distinct par mode et par test. Les tests simulés restent utiles, mais ne sont pas les tests de réception.
8. Dans ChatGPT : import effectif des outils puis exécution d'un outil de lecture et d'une commande inoffensive explicitement autorisée, si la configuration du compte le permet. Ce dernier critère n'est pas certifiable par le test du serveur seul.

**Règle de release :** un test requis échoué ou ignoré signifie « non validé ». Ne pas confondre nombre de tests réussis, couverture réelle et disponibilité de production.
