# Factory — politique de ressources et validation

## Décision

Les nouveaux conteneurs CPU et GPU n'ont plus de plafond individuel CPU, mémoire ou PID **par défaut**. `0` signifie non plafonné : Podman reçoit explicitement `--memory 0 --cpus 0 --pids-limit -1` (dans l'ordre des paramètres applicable). Les trois contrôleurs restent actifs. Le préflight lit `cpu.max`, `memory.max` et `pids.max` dans le noyau et refuse un profil différent de celui demandé. Les quotas explicites restent disponibles via `FACTORY_MEMORY`, `FACTORY_CPUS`, `FACTORY_PIDS` pour le profil CPU et via les champs `memory`, `cpus`, `pids` de `deploy/factory-gpu.json` pour le profil GPU. Ce changement ne modifie pas les limites matérielles, les limites parentes systemd, les limites de la VM, les règles de réseau, les limites d'archives, l'authentification ou les permissions rootless. Pas de quota VRAM ajouté.

## Migration

Appliquer le paquet consolidé sur les sources V3.3 avec le patch Factory Resilience déjà appliqué (avec ou sans le patch Cgroup Delegation). `apply.sh CHECKOUT --enable` installe les sources après validation et demande une migration unique des anciens quotas. Les deux fichiers installés `/opt/universal-sandbox/control/.maintenance.env` et `/etc/universal-sandbox/factory.env` ne sont modifiés que si **tous deux** contiennent exactement `FACTORY_MEMORY=2g`, `FACTORY_CPUS=2`, `FACTORY_PIDS=512`. Si l'un contient un profil personnalisé, partiel ou différent, le profil est conservé. Les valeurs manquantes héritent des nouveaux défauts. `--keep-existing-quotas` conserve même le profil ancien. Une modification explicite ultérieure reste possible en éditant les configurations privées côté opérateur. Les conteneurs déjà créés gardent leurs cgroups ; un redéploiement explicite est requis pour changer leurs quotas. Les révisions précédentes conservent leurs quotas d'origine lors d'un rollback.

L'installateur sauvegarde les fichiers de configuration et leur propriétaire/mode pour le rollback en cas d'échec contrôlé. Il teste la configuration candidate avec le réel compte Podman avant de modifier les fichiers installés. Après activation, `/health` expose `factory_resources_version=1` et `cpu_resource_policy`, la politique attendue, et exige la délégation cgroup prête. Ce n'est pas une mesure de la consommation réelle. Le test Podman vérifie les valeurs du noyau. Aucun secret n'est affiché ni transmis au conteneur de test.

## Essais comparatifs (Universal Sandbox KVM)

Noyau Linux 6.8.0-147-generic, Podman 4.9.3 rootless, cgroup v2, 28 vCPU et 8,6 Gio de RAM visibles. Python 3.12. Trois exécutions alternées du calcul de 80 millions d'itérations (4 workers, checksums identiques) : ancien profil 4,7074 / 4,6487 / 4,6316 s ; profil sans quota individuel 2,0712 / 2,4241 / 1,997 s. Médianes 4,6487 et 2,0712 s (2,24x). 45–46 périodes throttled avec le quota CPU ; aucune période de throttling dans le cgroup enfant sans quota. Un programme demandant 540 threads s'arrête à 511 avec pids.max=512 (`pids.events max 1`), mais crée les 540 threads sans quota. Allocation réelle de 2304 Mio : arrêt 137 sous 2 Gio ; compteur hiérarchique oom_kill augmenté de 1 lors du test de confirmation. Sans quota : allocation complète. Les tests sont bornés par un service systemd jetable (4 Gio, 6 CPU, 1200 tâches) afin de ne pas saturer la VM. Ces charges synthétiques ne sont pas un benchmark Stable Audio ni une prédiction des performances de Genesis.

Risque de la suppression : sous un plafond **collectif** de 3584 Mio, deux conteneurs sans quota mémoire individuel demandant 1840 Mio chacun ont produit un OOM (un processus tué, l'autre terminé). Le cgroup parent limite donc toujours la consommation agrégée, et une charge non bornée peut affecter d'autres applications. Surveiller la RAM, les événements OOM, la pression CPU/IO, les tâches et la VRAM du véritable hôte ; choisir éventuellement des plafonds explicites adaptés aux charges, ou une enveloppe collective calculée selon la capacité réelle. Ne pas déduire une valeur optimale universelle de ce test. Les conteneurs ne sont pas des mécanismes de garantie de disponibilité absolue.

## Validation de bout en bout

Le code de la Factory, des contrôleurs cgroup et du test de cycle de vie a été transféré dans Universal Sandbox, puis vérifié par empreinte SHA-256. Avec Podman réel, les deux profils suivants ont terminé avec un code de sortie 0 :

| Profil | cpu.max | memory.max | pids.max | Cycle complet |
| --- | --- | --- | --- | --- |
| Sans quota enfant | max 100000 | max | max | PASS |
| Quotas explicites | 150000 100000 | 1610612736 | 384 | PASS |

Le cycle teste un build réel, un premier déploiement, un redéploiement, la récupération après échec volontaire du candidat, un rollback, un arrêt/redémarrage et la conservation des données du volume. Les quatre marqueurs `FACTORY ROOTLESS NETWORK PASS`, `FACTORY DELEGATED CGROUPS PASS`, `FACTORY PERSISTENT STORAGE PASS`, `FACTORY REAL LIFECYCLE PASS` ont été émis lors des deux essais. La migration du profil historique et la conservation des paramètres personnalisés et des autres valeurs ont aussi été testées dans la VM. Suite de régression Python exécutée séparément dans l'environnement de travail : 297 réussis, 3 ignorés (ne pas confondre avec les essais Podman réels).

La VM ne dispose pas de la RTX de Genesis. Le cycle réel utilise un MCP et des paramètres OIDC synthétiques, sans modifier Keycloak ni publier un service externe. Le contrôle final de l'unité systemd de Genesis, du GPU/CDI activé et du service local est donc obligatoire avant installation définitive. Stable Audio n'a pas été redéployé et aucune inférence CUDA n'a été revendiquée.
