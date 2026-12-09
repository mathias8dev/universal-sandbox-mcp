# Factory: gestion des volumes persistants et récupération des déploiements

Correctif pour la Factory V3.3 équipée des patchs GPU partagé, Registry et réseau rootless. Le problème observé sur Genesis était `volume with name usm-data-stable-audio already exists` après un build réussi. La tentative précédente avait laissé le volume en place, comme prévu pour des données persistantes.

## Comportement

- Un volume nommé `usm-data-<mcp>` est inspecté avant le build. Le code distingue les codes Podman 0 (présent), 1 (absent), 125/autres (échec). Création `--ignore` seulement si absent, avec labels Factory/propriétaire et vérification après création. Les anciens volumes locaux sans labels sont acceptés dans le compte rootless dédié. Les volumes externes, bind mounts, pilotes distants ou labels propriétaires incohérents sont refusés.
- Aucun volume applicatif n'est supprimé, y compris si le build, le démarrage ou le rollback échouent. Un volume connu d'un service stateful manquant n'est pas recréé silencieusement. La demande doit conserver `persistent_data=true` lors d'une mise à jour stateful. Un changement du `USER` déclaré entre deux images stateful nécessite une migration de données explicite (le montage `:U` peut changer récursivement la propriété des fichiers). Cette vérification ne remplace pas une migration de schéma/UID réelle.
- Recherche des conteneurs utilisant le volume avant le build puis avant le démarrage; aucun arrêt forcé d'un conteneur inconnu. L'ancien service stateful est dépublié avant son arrêt; son arrêt effectif est vérifié avant de permettre un autre écrivain. Les commandes de nettoyage vérifient l'existence avant/après et ne concernent que les révisions gérées. Si plusieurs tags partagent un même ID d'image, seul le tag de la révision retirée est enlevé; aucun `rmi -f`. Les couches intermédiaires ne sont pas purgées automatiquement (`rmi --no-prune`), pour ne pas imposer des téléchargements répétés. Surveiller l'espace disque et planifier le nettoyage avec l'opérateur.
- Un journal JSON par MCP dans `transactions/` enregistre l'ancienne révision et la candidate. La publication atomique dans `registry.json` détermine si la transaction a été validée. Avant publication, restauration de l'ancienne révision; après publication, reprise du nettoyage sans supprimer le service devenu actif. Un échec de récupération garde le journal et bloque une autre mutation du même service tant qu'il n'est pas résolu. La boucle de réconciliation réessaie et journalise les erreurs.
- Une erreur de port/TLS public ou de nettoyage après la publication ne détruit plus une révision localement validée. Les logs du conteneur candidat sont conservés dans le journal du job avant son nettoyage en cas d'échec. Les noms réservés aux MCP externes sont vérifiés avant le build; la provision OAuth est vérifiée avant le build sans publication prématurée. Les options de déploiement et la présence du ZIP sont vérifiées avant de réclamer l'upload. Une soumission impossible libère la réclamation.
- L'état souhaité (`desired_running`) est distinct de la publication (`published`). Un arrêt intentionnel reste un arrêt; une activation échouée peut être retentée par la réconciliation. Aucun rollback de contenu de base de données/volume: le retour de version est un rollback de conteneur seulement.

## Installation et vérification

```bash
mise run setup:registry
mise run verify:factory-storage
```

L'installation existante valide le vrai protocole MCP et le réseau rootless, puis exécute un test de volume réel : un volume au nom aléatoire est créé/réutilisé, un conteneur UID 10001 écrit un marqueur, un autre lit le même marqueur. Un petit MCP jetable est ensuite réellement construit, déployé, redéployé et testé avec une panne volontaire au démarrage, un rollback puis un arrêt/redémarrage; la persistance du marqueur est vérifiée à chaque étape. Seules les ressources de test nommées aléatoirement sont supprimées. Résultats attendus `FACTORY PERSISTENT STORAGE PASS` et `FACTORY REAL LIFECYCLE PASS`. Ce test utilise le vrai Podman et le vrai port HTTP local; il ne provisionne aucun client Keycloak et ne publie aucune route externe. Le service Factory est activé avec contrôle de santé `factory_lifecycle_version: 2` et restauration des sources en cas de panne. Ni la VM, ni les pilotes, ni les données utilisateur ne sont modifiés.

Après activation, relancer Stable Audio avec `gpu=true,persistent_data=true`. Son volume déjà présent `usm-data-stable-audio` sera vérifié et réutilisé. Ne pas exécuter `podman volume prune`, ni supprimer le volume pour contourner l'erreur.

## Validation / limites

Les tests Python simulent les états Podman, y compris les codes d'erreur, les arrêts partiels, la reprise après interruption, les erreurs de sauvegarde du registre et les collisions. Le test rootless sur Genesis reste indispensable; les tests locaux ne prouvent pas le fonctionnement réel des pilotes, du stockage ou de l'inférence. Les mutations externes de l'opérateur pendant une transaction, un processus de build orphelin après un arrêt brutal de l'hôte, les défaillances physiques de disque, les migrations de schéma applicatif et les pannes GPU/VRAM ne peuvent pas être réparés de manière universelle par la Factory. Le correctif ne lance aucun nettoyage global et ne récupère pas arbitrairement des ressources d'autres services.

Les tests sur Genesis doivent s’exécuter dans une vraie unité systemd déléguée et non dans la session de l’opérateur : voir [README-FACTORY-CGROUPS.md](README-FACTORY-CGROUPS.md).
