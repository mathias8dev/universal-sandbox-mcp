# Factory : délégation cgroup v2 réelle et vérification rootless

Le volume est déjà réutilisé correctement. Le nouveau défaut est apparu lors du test `verify:factory-storage` : `runc ... rootless needs no limits + no cgrouppath ... user-1000.slice/user@1000.service/app.slice/... permission denied`. L'ancien test appelait `runuser` depuis `sudo` : le changement d'UID ne change pas le cgroup de la session de l'opérateur. Un probe sans limites CPU/RAM/PID pouvait donc passer, mais le vrai déploiement limité échouait.

## Correction

- Le test complet utilise une unité **systemd système transitoire** au nom aléatoire, `User=sandbox-deploy`, `Group=sandbox-deploy`, `Delegate=yes`, et le même compte, répertoire runtime et moteur `cgroupfs` que la Factory. Les seuls fichiers mis à disposition de cette unité sont les sources nécessaires et les paramètres de ressources/GPU non secrets. Aucun fichier OAuth ni configuration d'authentification n'est transmis.
- Au démarrage, la Factory crée deux sous-groupes dans **son propre cgroup délégué** : `usm-supervisor` (processus Factory et moniteurs) et `usm-payloads` (cgroups des conteneurs). Elle active `cpu`, `memory` et `pids` exclusivement dans cette sous-arborescence. Elle refuse les sessions interactives, cgroup v1, les unités inattendues et les contrôleurs absents. Aucune modification de `user@.service`, d'AppArmor, des droits globaux de `/sys/fs/cgroup`, du moteur OCI ou de la VM. Compatibilité sans `DelegateSubgroup=` (systemd 254 n'est pas obligatoire).
- Si l'ancien Podman a laissé son processus `pause` dans le cgroup racine de la Factory, seule cette sentinelle vérifiée est déplacée : PID provenant du fichier privé `libpod/tmp/pause.pid`, UID du service, marqueur `_PODMAN_PAUSE=1`, nom de processus et appartenance exacte au cgroup. Pas de signal envoyé, pas de réinitialisation de Podman, pas de déplacement de conteneur. Tout processus inconnu bloque la migration sans nettoyage global.
- Tous les nouveaux conteneurs reçoivent `--cgroups=no-conmon`, `--cgroupns=private` et `--cgroup-parent=<sous-arbre de la Factory>`. `no-conmon` concerne uniquement le moniteur ; **les payloads conservent leurs cgroups et leurs limites**. Le profil par défaut CPU et GPU est sans plafond individuel ; les quotas explicites restent appliqués et vérifiés. Les anciens conteneurs ne sont pas modifiés ; une ancienne révision peut nécessiter un redéploiement explicite si son contexte cgroup d'origine ne permet pas de la réactiver. Aucune désactivation automatique des quotas en cas d'erreur.
- Le préflight utilise exactement les arguments de ressources du déploiement, et lit les fichiers du noyau dans le conteneur de test (`cpu.max`, `memory.max`, `pids.max`). Il échoue avant le build si un quota demandé n'est pas appliqué. Le test opérateur passe par les deux profils (CPU et GPU si activé), puis valide volume, cycle de vie, reprise et rollback du MCP jetable.
- L'installation vérifie `User`, `Group` et `Delegate` de l'unité réelle, les tests MCP et Podman, puis exige `factory_cgroup_version=1` et `factory_cgroup_ready=true` sur le `/health` du service installé. Le service reste joignable pour le diagnostic si la préparation échoue, mais l'installateur restaure les sources précédentes en cas de non-validation. Les états et volumes existants ne sont pas supprimés.

## Installation

Après application du patch de résilience, appliquer ce correctif incrémental. La commande `apply.sh CHECKOUT --enable` installe les sources uniquement après le succès des tests réels et après avoir vérifié l'absence de jobs de maintenance actifs. Ne pas relancer Stable Audio avant cette activation.

```bash
mise run setup:registry
```

Tests indépendants :

```bash
mise run verify:network
mise run verify:factory-storage
```

Résultats attendus : `FACTORY DELEGATED CGROUPS PASS`, `FACTORY PERSISTENT STORAGE PASS`, `FACTORY REAL LIFECYCLE PASS`, puis `FACTORY REGISTRY INSTALLED`. Avec les nouveaux défauts sans plafond individuel, le test doit lire `cpu.max=max <période>`, `memory.max=max`, `pids.max=max`. Avec l’ancien profil explicite 2 CPU / 2 Gio / 512 tâches, les valeurs sont `cpu.max=200000 100000`, `memory.max=2147483648`, `pids.max=512`. Les valeurs effectives varient selon la configuration locale. Le profil GPU n'ajoute pas les plafonds CPU/RAM/PID par défaut ; le noyau et les politiques de l'hôte peuvent toujours imposer leurs propres limites.

En cas d'erreur, vérifier (lecture seule) :

```bash
sudo systemctl show universal-sandbox-factory.service -p User -p Group -p Delegate -p ControlGroup
sudo journalctl -u universal-sandbox-factory.service -n 100 --no-pager
```

Ne pas exécuter `podman system reset`, `podman volume prune`, `chmod -R /sys/fs/cgroup`, ni désactiver les limites pour contourner un refus. Le patch suppose une hiérarchie cgroup v2 et une délégation effective de l'unité système. Les tests de la VM ne remplacent pas ceux de Genesis, notamment la version de Podman et le GPU/CDI.

## Références techniques

- systemd : https://systemd.io/CGROUP_DELEGATION/
- Podman : https://docs.podman.io/en/latest/markdown/podman-run.1.html (`--cgroup-parent`, `--cgroups=no-conmon`, `--cgroupns`).
