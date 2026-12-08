# Universal Sandbox — GPU NVIDIA partagé pour les MCP enfants

## Architecture et activation

Le runner principal reste une VM KVM. La Factory Podman rootless sur l'hôte crée des MCP enfants avec accès optionnel à la même carte NVIDIA que l'hôte. Il ne s'agit pas d'un passthrough PCI/VFIO. Aucun pilote n'est retiré ou reconfiguré, aucun GPU n'est réservé, aucun socket Docker hôte n'est monté.

Après application du patch, depuis le checkout opérateur **sur Genesis** :

```bash
mise run setup:gpu
```

La tâche est rejouable : elle vérifie `nvidia-smi`, le CDI, puis exécute un vrai test CUDA dans un conteneur Podman rootless, sous le compte `sandbox-deploy` et l'UID conteneur 10001. Le test crée un contexte CUDA, alloue quatre octets sur le GPU, initialise la mémoire, relit la valeur et libère les ressources. Aucun outil ne simule un GPU. Le test utilise une image Python Linux et les bibliothèques NVIDIA injectées par CDI. Il ne constitue pas un benchmark Stable Audio.

Si le toolkit est absent et que son dépôt APT officiel est déjà configuré, la commande suivante peut installer cette dépendance système (pas de réinstallation des pilotes) :

```bash
sudo python3 scripts/setup-factory-gpu.py --install-toolkit
```

Sinon suivre les instructions officielles NVIDIA pour installer **NVIDIA Container Toolkit** : https://docs.nvidia.com/datacenter/cloud-native/container-toolkit/latest/install-guide.html. La tâche ne modifie pas les dépôts APT, la configuration Docker, les groupes système ou les permissions des périphériques. Mise reste le choix pour les dépendances de développement. Le toolkit, le pilote et le runtime OCI sont des dépendances du système hôte.

Si la spécification CDI n'existe pas, le script utilise le service `nvidia-cdi-refresh` des versions récentes, ou crée `/etc/cdi/nvidia.yaml` si cette spécification n'existe pas avec un toolkit ancien. Il ne remplace pas une spécification existante. Voir https://docs.nvidia.com/datacenter/cloud-native/container-toolkit/latest/cdi-support.html.

Un runtime OCI compatible CDI et `--group-add keep-groups` (crun) est requis pour le compte rootless. Le test échoue si ce compte n'a pas accès au GPU ou si le pilote/runtime/CDI n'est pas compatible. Ne pas résoudre ces erreurs en ajoutant `sandbox-deploy` au groupe Docker, en passant en mode privilégié ou en rendant les périphériques accessibles à tous. Si SELinux est actif, examiner sa politique de périphériques ; le patch ne désactive pas SELinux.

## Migration et reproductibilité

La politique est versionnée dans `deploy/factory-gpu.json`, puis synchronisée dans `/opt/universal-sandbox/control/deploy/factory-gpu.json` uniquement après le succès du test CUDA. Le patch ne change ni les secrets ni les ports ni la VM KVM. La seule interruption est un redémarrage du service Factory ; les opérations de maintenance doivent être terminées avant activation. Les fichiers installés sont sauvegardés dans `/var/lib/universal-sandbox-backups/factory-gpu-*`. En cas de redémarrage défaillant, le script restaure les anciens fichiers et l'ancienne politique puis redémarre la Factory. Cela ne désinstalle pas un éventuel toolkit ni ne supprime le CDI généré.

Vérifier après activation :

```bash
mise run verify:gpu
mise run maintenance-check
```

Résultat attendu : `FACTORY SHARED GPU PASS`, seulement si le test CUDA réel et la politique déployée sont valides. Une activation déjà synchronisée ne redémarre pas inutilement le service.

Pour une installation neuve, `SETUP_FACTORY_GPU=1 mise run setup` active le GPU des MCP enfants après installation du service de maintenance, indépendamment de `SETUP_MODE=kvm|docker|gpu`. Une politique versionnée déjà activée est également reprise au setup ; il faut valider le matériel sur chaque nouvelle machine. `mise run reconcile` synchronise les fichiers GPU et leur politique. Ne pas modifier le fichier installé à la main. Après validation, versionner le patch et `deploy/factory-gpu.json` dans Git, sans secrets.

## Utilisation par les MCP

Actualiser les actions du plugin Sandbox Maintenance dans ChatGPT pour découvrir le nouveau paramètre `gpu` de `deploy_mcp` :

```json
{
  "name": "stable-audio",
  "upload_id_value": "<upload_id délivré par prepare_mcp_upload>",
  "container_port": 8000,
  "persistent_data": true,
  "gpu": true
}
```

Le périphérique est sélectionné par la politique de l'opérateur, jamais par un argument libre du MCP. Par défaut : `nvidia.com/gpu=all`, ce qui donne accès aux GPU NVIDIA disponibles sur la machine. On peut sélectionner un index ou un UUID CDI dans le fichier de politique. Le build n'a pas accès au GPU ; l'accès est injecté uniquement à l'exécution par Podman. L'image doit disposer des dépendances CUDA nécessaires à l'application (le driver est fourni par l'hôte). `gpu=true` exige aussi un `nvidia-smi` fonctionnel dans le conteneur candidat avant activation du routage public. Les révisions GPU mémorisent le sélecteur CDI ; le redémarrage et le rollback vérifient également le GPU. Une ancienne révision avec un sélecteur devenu incompatible doit être redéployée. Le contrôle public de la Factory reste un contrôle de disponibilité OAuth ; il ne valide pas toute l'inférence du modèle.

La politique ne fixe par défaut aucun plafond supplémentaire RAM/CPU/PID pour les conteneurs GPU (`memory`, `cpus`, `pids` à `"0"` ; PID illimités explicitement). Les plafonds des MCP CPU existants restent inchangés. Le runtime, les ressources physiques, la configuration système et la concurrence continuent de s'appliquer. Si plusieurs processus dépassent la VRAM disponible, CUDA peut échouer ; aucun quota de VRAM n'est réservé par ce patch. Le matériel reste accessible aux applications de Genesis et aux autres conteneurs. Les conteneurs GPU ne sont pas un mécanisme d'isolation forte de la mémoire GPU. Utiliser uniquement des images de confiance et conserver OAuth.

**Important :** désactiver la politique empêche les nouveaux déploiements GPU et les réactivations contrôlées par la Factory. Cela ne retire pas rétroactivement les périphériques d'un conteneur déjà créé, ni n'interdit un redémarrage autonome par Podman. Pour retirer l'accès GPU d'un MCP, l'arrêter et le redéployer avec `gpu=false` (les anciennes révisions conservent leur configuration jusqu'à suppression). 

Stable Audio : le GPU partagé est une capacité générale. L'image Stable Audio doit elle-même utiliser un moteur CUDA (PyTorch ou TensorRT) ; le moteur LiteRT CPU actuellement testé ne devient pas automatiquement CUDA. Le test d'inférence réel sur la RTX reste nécessaire avant de déclarer ce MCP opérationnel.

## Tests

`mise run test` couvre la compatibilité des anciens déploiements, l'activation explicite, le refus des périphériques arbitraires, les arguments Podman, le probe candidat, le rollback, les limites optionnelles, la migration et l'idempotence. Les tests unitaires simulent Podman/systemd ; seuls `setup:gpu` et `verify:gpu` exécutés sur Genesis valident le matériel. Aucune intervention sur le pilote hôte ni exécution GPU réelle n'a eu lieu lors de la préparation du patch.
