# Universal Sandbox MCP

Universal Sandbox donne à ChatGPT ou à un autre client MCP un environnement
Linux persistant pour développer et produire des fichiers dans `/workspace`.
Le MCP **Maintenance** gère l’installation et déploie les MCP enfants.

[Installer](#installer) · [Utiliser](#connecter-et-utiliser) ·
[Sauvegarder dans le Cloud](#explorateur-local-et-cloud) ·
[Déployer un MCP enfant](#déployer-un-mcp-enfant) ·
[Mettre à jour et dépanner](#mettre-à-jour-et-sauvegarder) ·
[Référence des commandes](#référence-des-commandes)

Le **gateway** authentifie les demandes et les transmet au **runner**, qui
exécute les commandes. **Maintenance** a sa propre connexion OAuth et reste
le point d’entrée pour diagnostiquer ou reconstruire un service.

## Installer

Prévoyez un hôte Linux avec systemd, Git, Python 3.12 et venv, un compte avec
`sudo`, Docker Engine, Buildx et Docker Compose 2.30 ou plus récent. Pour un
tunnel nommé, utilisez un domaine géré par Cloudflare et un compte autorisé à
gérer le DNS et les tunnels.

```bash
git clone https://github.com/mathias8dev/universal-sandbox-mcp.git
cd universal-sandbox-mcp
bash scripts/setup-all.sh
```

Le script configure Docker, OAuth, Maintenance et les tunnels. Pour une
première installation, choisissez `docker` et le mode de tunnel `named`.
Le mode d’exécution concerne le runner principal. Les MCP enfants s’exécutent
dans Docker sur l’hôte.

| Mode | Usage |
| --- | --- |
| `docker` | Runner standard sur CPU. |
| `gpu` | Runner avec accès aux GPU NVIDIA. Il requiert le NVIDIA Container Toolkit pour Docker. |
| `kvm` | Runner dans une VM Ubuntu x86-64. Il requiert `/dev/kvm` et utilise un disque virtuel de 100 Gio par défaut. |

Pour réutiliser un tunnel, choisissez `manual` et reliez les noms configurés
aux origines affichées par le setup. Les ports par défaut sont les suivants.

| Service | Origine locale |
| --- | --- |
| Sandbox | `http://127.0.0.1:18765` |
| OAuth Sandbox | `http://127.0.0.1:18766` |
| Maintenance et MCP enfants | `http://127.0.0.1:18775` |
| OAuth Maintenance | `http://127.0.0.1:18776` |

`bash scripts/setup-all.sh --help` liste les variables d’installation et les
options de tunnel. En mode manuel, routez chaque nom public vers son origine.
Pour publier les MCP enfants, routez aussi leurs noms `mcp-<nom>.<domaine>`
vers Maintenance ou activez le wildcard au setup.

Les commandes `mise run` utilisent [mise](https://mise.jdx.dev/). Leurs
équivalents sont dans [mise.toml](mise.toml).

Le compte Sandbox donne accès à un terminal root dans le runner. Réservez-le
aux personnes autorisées à gérer le workspace et utilisez un hôte dédié pour
exécuter des projets non fiables.

## Connecter et utiliser

Ajoutez ces serveurs dans un client MCP compatible Streamable HTTP et OAuth,
en remplaçant les domaines par ceux de votre installation.

| MCP | URL | Client OAuth | Compte |
| --- | --- | --- | --- |
| Sandbox | `https://sandbox.example.com/mcp` | `sandbox-chatgpt` | `sandbox-owner` |
| Maintenance | `https://maintenance-sandbox.example.com/mcp` | `maintenance-chatgpt` | `maintenance-owner` |

Les valeurs `OIDC_CLIENT_SECRET` et `OWNER_PASSWORD` sont dans le `.env`
du checkout pour Sandbox. Pour Maintenance, cherchez les variables
`MAINT_OIDC_CLIENT_SECRET` et `MAINT_OWNER_PASSWORD` dans
`/opt/universal-sandbox/control/.maintenance.env`. Utilisez l’URI de callback
exacte indiquée par votre client.

Pour un premier essai, demandez au Sandbox « Affiche le dossier courant et
l’espace disque », puis à Maintenance « Affiche l’état de l’infrastructure ».

| Je veux… | Outil |
| --- | --- |
| Lancer une commande dans `/workspace` | `execute_command` |
| Lancer un traitement long et lire sa sortie | `start_job`, puis `get_job_status` avec l’identifiant retourné |
| Parcourir les dossiers et prévisualiser un fichier | `open_file_manager` |
| Envoyer un fichier depuis mon ordinateur | `create_upload_url`, puis `curl --fail -T fichier 'URL_REÇUE'` |
| Récupérer un résultat sur mon ordinateur | `publish_artifact` sur le fichier ou l’archive à télécharger |

Toute personne qui possède un lien d’envoi ou de téléchargement peut
l’utiliser jusqu’à son expiration. Pour conserver un résultat après la perte
du workspace, faites-en une copie Cloud.

Pour contrôler l’installation et la connexion OAuth de bout en bout, lancez
`mise run maintenance-check` puis `mise run verify:e2e`.

## Explorateur Local et Cloud

Dans `open_file_manager`, **Local** affiche le contenu réel de `/workspace`.
**Cloud** affiche les fichiers sauvegardés dans Backblaze B2 par
[mcp-storage v0.7.0](https://github.com/mathias8dev/mcp-storage/releases/tag/v0.7.0).
Le compte propriétaire d’Universal Sandbox peut aussi administrer ce catalogue
depuis son MCP. `storage_stats` compte les fichiers et les octets du catalogue,
`storage_health` vérifie son accès à B2 et `storage_get_quota` indique l’espace
utilisé et réservé.

### Activer Cloud

Renseignez ces cinq valeurs dans le `.env` privé du gateway. `ENDPOINT` est
l’origine HTTPS compatible S3. Utilisez un bucket privé et une clé limitée au
préfixe `universal-sandbox/`, avec les droits de lecture, d’écriture et de
nettoyage. Si vous reconstruisez via Maintenance, utilisez le `.env` sous
`/opt/universal-sandbox/control`.

```dotenv
UNIVERSAL_SANDBOX_B2_BUCKET_NAME=
UNIVERSAL_SANDBOX_B2_REGION=
UNIVERSAL_SANDBOX_B2_ENDPOINT=
UNIVERSAL_SANDBOX_B2_KEY_ID=
UNIVERSAL_SANDBOX_B2_APPLICATION_KEY=
```

Reconstruisez le gateway avec `rebuild_service` depuis Maintenance. En mode
local, laissez les cinq valeurs vides.

### Copier et versionner

Le bouton **Copy to Cloud** envoie un fichier au même chemin relatif. Il
réutilise une copie identique vérifiée et signale un conflit si le contenu
diffère. Pour choisir un autre chemin ou une autre politique, utilisez
`copy_workspace_file_to_cloud` avec `destination` et `policy`.

| Politique | Résultat |
| --- | --- |
| `skip_unchanged` | Réutilise un contenu identique. Un contenu différent au même chemin déclenche un conflit. |
| `create_only` | Crée une sauvegarde à un chemin libre. |
| `versioned` | Conserve les anciennes révisions du même fichier. |
| `latest_only` | Retire l’historique de ce chemin après vérification de la dernière copie. |

Par exemple, appelez `copy_workspace_file_to_cloud` avec ces arguments pour
mettre à jour un rendu Cloud en gardant son historique.

```json
{
  "path": "projet/rendu.mp4",
  "destination": "productions/rendu.mp4",
  "policy": "versioned"
}
```

Interrogez `cloud_copy_status` avec `path="projet/rendu.mp4"`. Le statut
`copied` confirme la vérification du fichier et de sa référence dans B2.
Interrogez `storage_list_versions` avec le chemin Cloud
`productions/rendu.mp4` pour retrouver les révisions.

Le mode `direct` par défaut calcule les empreintes dans le runner et lit ses
plages pour les envoyer à B2 au format brut. Le volume `cloud-catalog` conserve
le catalogue et les informations de reprise. Après une interruption, le SDK
reprend les parties manquantes si la version source est toujours disponible.

Choisissez `mode="snapshot"` pour figer la source dans une copie temporaire
avant l’envoi. Ce mode utilise de l’espace sur le volume `cloud-catalog` et
conserve la compression automatique.

### Retrouver le catalogue Cloud

Le catalogue local et les demandes de copie sont dans `/data/storage`, sur
le volume `cloud-catalog`. Après perte du volume, le gateway peut reconstruire
l’arborescence et l’historique à partir des références B2 sous
`universal-sandbox/_mcs/v1/`.

Avant la première montée de version d’un gateway existant, sauvegardez son
catalogue SQLite avec le gateway arrêté. La migration vérifie les entrées de
l’ancien `_recovery/catalog.json` et les objets B2. Si seul cet ancien export
est encore disponible, chaque entrée donne `path`, `object_key`, `codec`,
`size` et `sha256` pour retrouver et vérifier son fichier.

Après une purge volontaire de B2, définissez par exemple
`UNIVERSAL_SANDBOX_CATALOG_SUBDIR=cloud-v05` pour créer un nouveau catalogue
dans le même volume tout en conservant l’ancien répertoire.

## Déployer un MCP enfant

Depuis le dépôt, assemblez le [modèle Python](maintenance/template/) avec `zip`.

```bash
archive="$(mktemp -d)/exemple.zip"
(cd maintenance/template && zip "$archive" Dockerfile app.py requirements.txt)
```

1. Dans Maintenance, appelez `prepare_mcp_upload` avec `name="exemple"`, puis
   envoyez l’archive avec `curl --fail --upload-file "$archive" 'URL_REÇUE'`.
2. Appelez `deploy_mcp` avec `name="exemple"`, `upload_id_value` et
   `container_port=8000`. Choisissez `persistent_data=true` pour monter un
   volume dédié sur `/data`.
3. Suivez le `job_id` avec `job_status`, puis vérifiez `check_mcp_health`.
   Utilisez `discover_mcp_tools` et `authorize_mcp_tools` pour autoriser
   les outils nécessaires dans Maintenance.

Pour le connecter directement à un client MCP, utilisez
`https://mcp-exemple.example.com/mcp` avec votre domaine et le scope OAuth
`factory:use`.

Placez les variables privées d’un enfant dans
`/var/lib/universal-sandbox-factory/runtime-env/<nom>.env` avec le compte
`sandbox-deploy` et les permissions `0600`. Pour programmer sa sauvegarde
Restic, configurez le dépôt et `MCP_STORAGE_BACKUP_INTERVAL_SECONDS`.
Consultez l’état avec `python /app/app.py backup-status` dans le conteneur.

[Registre et permissions](README-FACTORY-REGISTRY.md) ·
[Sources et révisions](README-FACTORY-SOURCES.md) ·
[GPU de la Factory](README-FACTORY-GPU.md)

## Mettre à jour et sauvegarder

Depuis le checkout opérateur, relisez les changements puis lancez
`mise run reconcile` pour synchroniser les sources dans
`/opt/universal-sandbox/control`. Dans Maintenance, appelez ensuite
`rebuild_service` avec `service="gateway"` ou `service="runner"`.
Suivez la tâche avec `job_status`, puis lancez `mise run verify:e2e`.
Pour activer l’envoi Cloud direct sur une installation existante, reconstruisez
d’abord le runner pour installer la vérification des révisions, puis le gateway.
En mode KVM, la reconstruction du runner redémarre la VM.

| Données à retrouver | Emplacement ou méthode de sauvegarde |
| --- | --- |
| Workspace Docker | Volume Compose `workspace`. |
| Système et workspace KVM | Volume `vm-disk`. `create_kvm_snapshot` arrête la VM pendant la copie. |
| Sauvegardes Cloud | Objets et références dans B2. Le volume `cloud-catalog` conserve le catalogue, les transferts en cours et les fichiers temporaires du mode `snapshot`. |
| Connexions OAuth | Volumes PostgreSQL `auth-db` et `maintenance-db`, avec la configuration privée de l’installation. |
| Données d’un MCP enfant | Volume `/data` si `persistent_data=true`, ou dépôt Restic si configuré. |

`rollback_mcp` réactive une révision du MCP enfant sur le volume courant.
Vérifiez la compatibilité des données et la restauration avant un retour
arrière.

### Dépanner

| Symptôme | Premier contrôle |
| --- | --- |
| Le client MCP refuse la connexion | Comparez le domaine et l’URI de callback, puis lancez `mise run maintenance-check`. |
| Une tâche longue semble bloquée | Appelez `get_job_status` avec son identifiant pour lire son état et ses journaux. |
| La vue Cloud est indisponible | Vérifiez les cinq paramètres B2 dans le `.env` du gateway utilisé pour le déploiement, puis consultez ses journaux. |
| Une copie Cloud échoue | Lisez le champ `error` de `cloud_copy_status`, puis vérifiez la disponibilité du fichier source et l’espace du volume `cloud-catalog`. |
| Un service ne démarre plus | Appelez `infrastructure_status` puis `infrastructure_logs` dans Maintenance. |

## Développer et tester

```bash
python3 -m venv .venv
. .venv/bin/activate
python -m pip install -r requirements-test.txt
test_data=$(mktemp -d)
SANDBOX_WORKSPACE="$test_data/workspace" SANDBOX_STATE="$test_data/state" \
  python -m pytest -q tests
```

Installez `tmux` pour le test de terminal et `restic` pour les tests de
sauvegarde. `mise run verify:docker` vérifie la Factory avec des ressources
de test.

Pour qualifier une modification conjointe du gateway et du SDK avant sa
publication, utilisez le checkout voisin de `mcp-storage` en ajoutant
`PYTHONPATH="$PWD/../mcp-storage/src"` à la commande de tests.

## Référence des commandes

Ouvrez la section du MCP que vous utilisez ou celle des tâches `mise`. Les
tableaux indiquent les arguments et les valeurs par défaut. Dans un appel MCP,
fournissez les arguments sous forme d’objet JSON. Par exemple, envoyez
`{"command":"df -h .","cwd":"."}` à `execute_command` pour voir l’espace
disque du workspace. Le client peut aussi construire cet appel à partir
d’une demande en langage naturel.

<details>
<summary>MCP Sandbox — commandes, tâches, terminaux et fichiers</summary>

Les chemins de fichiers des outils locaux sont relatifs à `/workspace`.
Dans les commandes d’exécution, `wait_seconds` règle l’attente avant la
première réponse. Suivez le `job_id` si la tâche continue.

| Outil | Arguments | Cas d’usage |
| --- | --- | --- |
| `execute_command` | `command`, `cwd="."`, `wait_seconds=5`, `env=null` | Lancez un script Bash, par exemple `df -h .`. |
| `execute_python` | `code`, `cwd="."`, `wait_seconds=5` | Exécutez un court script Python pour analyser un fichier. |
| `start_job` | `command`, `cwd="."`, `env=null` | Lancez une compilation ou un rendu en arrière-plan et gardez le `job_id`. |
| `get_job_status` | `job_id`, `stdout_offset=0`, `stderr_offset=0`, `limit=16384` | Suivez la progression et reprenez chaque journal à son `next_offset`. |
| `list_jobs` | `limit=30`, `offset=0` | Retrouvez une tâche récente. `limit=0` demande la liste entière. |
| `cancel_job` | `job_id` | Arrêtez un traitement en cours à partir de son identifiant. |
| `open_terminal` | `cwd="."` | Ouvrez un terminal persistant pour travailler en plusieurs étapes. |
| `send_terminal` | `terminal_id`, `text`, `enter=true` | Envoyez une commande ou collez du texte avec `enter=false`. |
| `terminal_key` | `terminal_id`, `key` | Envoyez une touche tmux, par exemple `C-c` pour interrompre une commande. |
| `read_terminal` | `terminal_id`, `lines=100`, `offset=0`, `limit=0` | Lisez la sortie d’un terminal. L’offset compte les caractères de la capture. |
| `list_terminals` | Aucun | Retrouvez les terminaux ouverts auxquels vous reconnecter. |
| `close_terminal` | `terminal_id` | Fermez un terminal et les processus qui y tournent. |
| `create_workspace` | `name` | Créez un répertoire pour organiser un projet sous `/workspace`. |
| `list_files` | `path="."`, `offset=0`, `limit=200` | Parcourez un dossier. Utilisez `next_offset` pour la page suivante. |
| `file_info` | `path` | Vérifiez le type et la taille d’un fichier avant de l’envoyer. |
| `system_info` | Aucun | Inspectez l’environnement du runner, ses ressources et son disque. |
| `read_file` | `path`, `offset=0`, `limit=16384`, `encoding="text"` | Lisez un journal par tranches ou utilisez `base64` pour du binaire. |
| `write_file` | `path`, `data`, `encoding="text"`, `append=false` | Créez ou remplacez un fichier. Activez `append` pour ajouter à la fin. |
| `remove_file` | `path`, `recursive=false` | Supprimez un fichier. `recursive=true` supprime aussi le contenu d’un dossier. |
| `read_image` | `path` | Affichez une image enregistrée dans le workspace. |
| `open_file_manager` | Aucun | Ouvrez l’explorateur Local et, si configuré, Cloud dans un client compatible MCP Apps. |
| `download_file` | `url`, `destination`, `cwd="."`, `wait_seconds=5` | Récupérez un fichier HTTP(S) dans le workspace. |
| `http_request` | `url`, `method="GET"`, `headers=null`, `body=null`, `output_file=null`, `cwd="."`, `wait_seconds=5` | Interrogez une API HTTP(S) autorisée et enregistrez éventuellement sa réponse dans un fichier. |
| `browser_execute` | `code`, `cwd="."`, `wait_seconds=5` | Exécutez un script Python Playwright, par exemple pour capturer une page de test après installation de Playwright et Chromium. |
| `publish_artifact` | `path`, `ttl_seconds=900`, `mode="https"`, `expected_sha256=null` | Partagez un résultat par lien signé. Un client compatible peut aussi lire une ressource MCP jusqu’à 8 Mio (`resource`) ou recevoir jusqu’à 2 Mio dans la réponse (`embedded`). |
| `create_upload_url` | `path`, `ttl_seconds=900` | Obtenez une URL HTTPS PUT et envoyez un fichier avec `curl --fail -T fichier 'URL_REÇUE'`. Le chemin peut être écrasé tant que le lien est valide. |

</details>

<details>
<summary>MCP Sandbox — outils Cloud disponibles avec B2</summary>

Les chemins `storage_*` désignent le catalogue Cloud. La source de
`copy_workspace_file_to_cloud` est un chemin du workspace.
Le gateway publie 66 outils du [catalogue mcp-storage](https://github.com/mathias8dev/mcp-storage/blob/v0.7.0/README.md#tool-catalog)
pour le seul compte propriétaire. Les paramètres et les valeurs par défaut
suivent le SDK et sont consultables via `tools/list`.

| Outil | Arguments | Cas d’usage |
| --- | --- | --- |
| `copy_workspace_file_to_cloud` | `path`, `destination=null`, `policy="skip_unchanged"`, `mode="direct"` | Sauvegardez un résultat par plages ou choisissez le mode `snapshot` pour figer la source. Les politiques de [versioning](#copier-et-versionner) s’appliquent aux deux modes. |
| `cloud_copy_status` | `path` de la source | Attendez `copied` pour confirmer la sauvegarde et retrouver le chemin Cloud dans `copy.path`. |
| `storage_list_files` | `directory=""`, `search=null`, `archived=false`, `cursor=null`, `limit=100` | Parcourez un dossier ou recherchez un nom. Continuez avec `next_cursor`. |
| `storage_file_info` | `path` | Obtenez la taille, l’encodage et le SHA-256 d’une sauvegarde. |
| `storage_exists` | `path` | Vérifiez si un chemin existe, y compris parmi les fichiers archivés. |
| `storage_download_file` | `path`, `offset=0`, `length=65536`, `expected_sha256=null` | Téléchargez des blocs en base64. Pour les appels suivants, reprenez `next_offset` et le `file.sha256` initial. |
| `storage_read_text` | `path` | Lisez un document UTF-8 d’au plus 256 Kio. |
| `storage_list_trash` | `cursor=null`, `limit=50` | Consultez les fichiers en corbeille du catalogue. |
| `storage_list_versions` | `path`, `cursor=null`, `limit=50` | Retrouvez les révisions d’un fichier sauvegardé avec historique. |
| `storage_stats`, `storage_get_quota`, `storage_health`, `storage_transfer_diagnostics` | Aucun | Consultez les volumes, le quota, l’état de B2 et les compteurs de transferts. |
| `storage_analyze_usage`, `storage_find_duplicates` | `cursor=null`, `limit=100`, avec `directory=""` pour l’analyse | Ventilez la taille par chemin ou repérez le contenu partagé. |
| `storage_audit_recovery` | `limit=100`, `cursor=null`, `repair=false` | Vérifiez les références permettant de reconstruire le catalogue. `repair=true` applique les réparations disponibles. |
| `storage_repair_file`, `storage_evict_files` | `path` ou `paths` | Réparez un fichier ou libérez des répliques locales du SDK après vérification de B2. |
| `storage_list_jobs`, `storage_job_status` | `limit=100`, `after=null` ou `ident` | Suivez les transferts durables et les octets confirmés. |
| `storage_watch_status`, `storage_scan_watch`, `storage_unwatch` | `watch`, avec `limit=100`, `force=false` pour un scan | Consultez ou pilotez une surveillance déjà enregistrée par l’hôte. |
| `storage_backup_status` | Aucun | Consultez l’état d’une planification de sauvegarde. |

L’import d’URL nécessite une liste d’origines autorisées. La création, la liste,
la restauration et la vérification des snapshots Restic nécessitent un dépôt
Restic et son exécutable. Ces deux configurations sont absentes du gateway
actuel. Pour relancer une copie depuis `/workspace`, réutilisez
`copy_workspace_file_to_cloud` avec le chemin source.

Après déploiement d’un gateway avec B2, vérifiez l’inventaire et appelez
`storage_stats` et `storage_health` avec une session propriétaire.

```bash
sudo /opt/universal-sandbox/maintenance-venv/bin/python scripts/check-mcp-integration.py \
  --realm sandbox --read-only --require-cloud
```

</details>

<details>
<summary>MCP Maintenance — infrastructure, déploiements et registre</summary>

Les opérations longues renvoient un `job_id`. Consultez leur résultat avec
`job_status`. Pour les journaux et les redémarrages de la stack principale,
les services gérés sont `runner`, `gateway`, `db`, `keycloak`,
`auth-proxy` et `tunnel` s’il est installé.

| Outil | Arguments | Cas d’usage |
| --- | --- | --- |
| `infrastructure_status` | Aucun | Identifiez le mode du runner, les services indisponibles et les snapshots KVM présents. |
| `infrastructure_logs` | `service`, `lines=100` | Lisez les derniers journaux du gateway ou d’un autre service géré. |
| `restart_service` | `service` | Redémarrez un service existant. Le redémarrage du runner peut interrompre les tâches. |
| `repair_infrastructure` | Aucun | Remettez en service un runner ou un gateway manquant ou défaillant. |
| `rebuild_service` | `service` (`"gateway"` ou `"runner"`) | Appliquez des sources relues et synchronisées. Maintenance contrôle le démarrage et revient à l’ancienne image en cas d’échec. |
| `create_kvm_snapshot` | `name` | Sauvegardez le disque de la VM avant une intervention. La copie nécessite un arrêt de la VM. |
| `restore_kvm_snapshot` | `name` | Restaurez le disque du snapshot choisi. Maintenance arrête la VM et sauvegarde le disque courant avant le remplacement. |
| `resize_kvm` | `cpus`, `ram_mb`, `disk_gb` | Changez le nombre de CPU ou la RAM, ou augmentez le disque. La VM redémarre. `cpus` et `ram_mb` acceptent aussi `"auto"`. |
| `prepare_mcp_upload` | `name` | Obtenez une URL PUT à usage unique et un `upload_id` pour envoyer des sources ou un bundle. |
| `deploy_mcp` | `name`, `upload_id_value`, `container_port=8000`, `persistent_data=false`, `gpu=false` | Construisez et publiez l’enfant après son contrôle MCP. Activez `persistent_data` pour monter `/data`. |
| `job_status` | `job_id`, `offset=0`, `limit=65536` | Lisez les logs de build, de réparation ou de sauvegarde. Continuez avec `next_offset`. |
| `list_mcps` | Aucun | Retrouvez les MCP enfants déployés et leurs URL. |
| `mcp_logs` | `name`, `lines=100` | Diagnostiquez le conteneur actif d’un MCP enfant. |
| `list_mcp_versions` | `name` | Retrouvez les révisions conservées pour un export ou une reconstruction. |
| `stop_mcp` | `name` | Arrêtez l’enfant et retirez sa route publique. |
| `start_mcp` | `name` | Redémarrez et republiez un enfant déjà déployé. |
| `rollback_mcp` | `name` | Réactivez la révision précédente de l’enfant sur son volume de données courant. |
| `export_mcp_source` | `name`, `revision=null`, `ttl_seconds=86400` | Avec l’accord explicite du propriétaire, exportez le ZIP de la révision active ou choisie. |
| `export_mcp_bundle` | `name`, `revision=null`, `include_image=false`, `ttl_seconds=86400` | Avec l’accord du propriétaire, préparez un bundle portable avec sources et, sur demande, l’image OCI disponible. |
| `import_mcp_bundle` | `name`, `upload_id_value` | Déployez un bundle téléversé sous ce nom. La Factory reconstruit les sources autorisées sur l’hôte. |
| `rebuild_mcp_source` | `name`, `revision` | Créez une nouvelle révision à partir de sources déjà archivées. |
| `search_mcps` | `query=""` | Cherchez un service ou un outil connu dans le registre. |
| `discover_mcp_tools` | `name` | Obtenez les schémas, les empreintes des outils et les modes actuellement approuvés. |
| `describe_mcp_tool` | `name`, `tool_name` | Vérifiez les arguments et l’autorisation d’un outil précis. |
| `check_mcp_health` | `name` | Vérifiez la connexion MCP et la réponse de `tools/list` d’un service. |
| `refresh_mcp_registry` | `name=null` | Actualisez les métadonnées d’un service ou de tout le registre. |
| `list_mcp_dependencies` | `name` | Consultez les dépendances déclarées par l’opérateur pour ce service. |
| `register_external_mcp` | `name` | Activez un alias externe préconfiguré et approuvé par le propriétaire. |
| `unregister_external_mcp` | `name` | Retirez un alias externe du registre et révoquez ses autorisations d’invocation. |
| `authorize_mcp_tools` | `name`, `revision`, `approvals` | Après accord du propriétaire, autorisez chaque outil par `tool_name`, `fingerprint` et `mode` (`read` ou `action`). |
| `revoke_mcp_tools` | `name`, `tool_names` | Retirez les droits délégués sur les outils nommés. |
| `invoke_mcp_read_tool` | `name`, `tool_name`, `arguments`, `timeout_seconds=null` | Appelez un outil approuvé en lecture avec les arguments de son schéma. |
| `invoke_mcp_tool` | `name`, `tool_name`, `arguments`, `timeout_seconds=null` | Exécutez une action explicitement approuvée. Vérifiez l’état de l’enfant si le résultat est incertain. |

Pour appeler un outil enfant depuis Maintenance, suivez cet ordre
`search_mcps` → `discover_mcp_tools` → `authorize_mcp_tools` après validation
du propriétaire → `invoke_mcp_read_tool` ou `invoke_mcp_tool`.

</details>

<details>
<summary>Modèle Python enfant — outils de stockage et commandes Restic</summary>

Par défaut, le modèle active `files,transfers,sharing,versioning`. Réglez
`MCP_STORAGE_FEATURES` pour choisir les groupes. Les outils de partage,
d’upload signé et de placement Cloud requièrent un stockage S3 configuré.
Le pilotage des jobs et des dossiers surveillés, la vérification des snapshots
et les outils d’administration nécessitent une inscription MCP opérateur
distincte avec les permissions du SDK correspondantes. Pour un enfant
personnalisé, consultez son inventaire avec `discover_mcp_tools`.

| Outil | Arguments | Cas d’usage |
| --- | --- | --- |
| `ping` | `message="hello"` | Vérifiez que le modèle enfant répond. |
| `storage_list_files`, `storage_file_info`, `storage_download_file`, `storage_read_text`, `storage_exists`, `storage_list_trash`, `storage_list_versions` | Mêmes arguments que dans la section Cloud du Sandbox | Parcourez les fichiers, versions et éléments en corbeille du catalogue de cet enfant. |
| `storage_write_text` | `path`, `text`, `expected_sha256=null` | Créez un texte UTF-8 ou mettez à jour une révision identifiée par son SHA-256. |
| `storage_save_file` | `path`, `data_base64`, `compression="auto"` | Créez un petit fichier binaire à un chemin libre. |
| `storage_update_file` | `path`, `data_base64`, `expected_sha256`, `compression="auto"` | Remplacez le contenu et gardez la révision précédente. |
| `storage_append_file` | `path`, `data_base64`, `expected_sha256` | Ajoutez des octets à une révision précise, par exemple à un journal. |
| `storage_copy_file` | `path`, `destination` | Donnez un second nom à un fichier. Les octets sont partagés par déduplication. |
| `storage_rename_file` | `path`, `destination` | Renommez un fichier et déplacez son historique avec lui. |
| `storage_archive_file` | `path` | Masquez un fichier de la liste courante en le gardant dans les archives. |
| `storage_restore_file` | `path` | Réaffichez un fichier archivé dans la liste courante. |
| `storage_delete_file` | `path`, `expected_sha256` | Supprimez définitivement un chemin et son historique. Utilisez `storage_trash_file` pour une suppression récupérable. |
| `storage_set_metadata` | `path`, `metadata`, `expected_sha256` | Remplacez les attributs textuels de la révision indiquée. |
| `storage_batch_operations` | `changes` | Appliquez jusqu’à 100 changements en une transaction. Chaque entrée porte `path`, `expected_sha256` et `operation` (`rename`, `copy`, `trash`, `archive` ou `restore`). Ajoutez `destination` pour `rename` ou `copy`. |
| `storage_trash_file` | `path`, `expected_sha256` | Libérez le chemin tout en gardant un `trash_id` et l’historique récupérable. |
| `storage_restore_trash` | `trash_id`, `destination=null` | Restaurez un fichier de la corbeille à un chemin libre. |
| `storage_restore_version` | `path`, `version_id`, `expected_sha256` actuel | Réactivez une ancienne révision et gardez la révision déplacée dans l’historique. |
| `storage_prepare_upload` | `path`, `size`, `sha256`, `direct=false`, `compression="none"` | Réservez un upload découpé et récupérez l’identifiant et la taille des parties. |
| `storage_upload_part` | `upload_id`, `position`, `data_base64` | Envoyez une partie. La première position vaut zéro. |
| `storage_sign_upload_part` | `upload_id`, `position` | Pour un upload préparé avec `direct=true`, obtenez une URL PUT et respectez le `Content-Length` indiqué. |
| `storage_transfer_status` | `upload_id`, `position=0`, `limit=20` | Retrouvez les parties reçues avant de reprendre un envoi interrompu. |
| `storage_complete_upload` | `upload_id` | Vérifiez la taille et le SHA-256 puis publiez le fichier assemblé. |
| `storage_abort_upload` | `upload_id` | Annulez un envoi inachevé et libérez sa réservation. |
| `storage_share_file` | `path`, `seconds=300` | Créez un lien temporaire vers une copie des octets d’origine. |
| `storage_export_file` | `path`, `expected_sha256`, `seconds=300` | Exportez une révision précise avec ses métadonnées et un lien révocable. |
| `storage_revoke_share` | `share_id` | Révoquez un lien de partage avant son expiration. |

Pour créer un fichier de plus de 256 Kio, appelez `storage_prepare_upload`
avec un chemin libre et récupérez `id` et `part_size`. Envoyez les parties
numérotées à partir de zéro par `storage_upload_part` ou, en mode `direct`, par
les URL PUT de `storage_sign_upload_part`. Terminez avec
`storage_complete_upload`. Pour modifier un fichier existant, commencez par
`storage_file_info` et reprenez son SHA-256 dans `expected_sha256`.

| Groupe facultatif | Outil et arguments | Cas d’usage |
| --- | --- | --- |
| `directories` | `storage_create_directory(path)` | Créez un dossier qui reste visible même vide. |
| `directories` | `storage_move_directory(path, destination)` | Déplacez un dossier avec son historique. |
| `directories` | `storage_copy_directory(path, destination)` | Copiez les fichiers courants d’un dossier à un autre chemin. |
| `directories` | `storage_delete_directory(path, expected_files=0)` | Supprimez le dossier et mettez ses fichiers à la corbeille si leur nombre correspond. |
| `directories` | `storage_tree(directory="", cursor=null, limit=100)` | Parcourez les chemins récursivement. |
| `directories` | `storage_directory_size(directory="")` | Mesurez les tailles logiques et les octets distincts retenus. |
| `lifecycle` | `storage_offload_file(path)` | Publiez une copie Cloud vérifiée et libérez le contenu local. |
| `lifecycle` | `storage_hydrate_file(path)` | Conservez une copie locale d’un fichier Cloud pour les accès répétés. |
| `lifecycle` | `storage_evict_file(path)` | Libérez la copie locale quand la copie Cloud est vérifiée. |

Dans le conteneur enfant, l’opérateur utilise ces commandes avec un dépôt
Restic et une planification configurés. Le modèle démarre son worker si
`MCP_STORAGE_BACKUP_INTERVAL_SECONDS` est renseigné.

| Commande | Cas d’usage |
| --- | --- |
| `python /app/app.py backup` | Lancez un passage de sauvegarde si l’échéance est atteinte. |
| `python /app/app.py backup-status` | Consultez le dernier résultat et l’état d’une reprise. |
| `python /app/app.py backup-worker` | Faites tourner la boucle de sauvegarde dans un processus opérateur. |

</details>

<details>
<summary>Tâches mise — installation, exploitation et vérification</summary>

Depuis le checkout opérateur, exécutez `mise run <tâche>`. Le fichier
[mise.toml](mise.toml) donne la commande équivalente et les options Compose
utilisées.

| Tâche | Cas d’usage |
| --- | --- |
| `setup` | Installez Sandbox, les services OAuth et Maintenance. |
| `setup:tunnel` | Configurez ou vérifiez les tunnels nommés d’une installation. |
| `build` | Construisez les images du profil Docker standard. |
| `up` | Démarrez le profil Docker standard avec reconstruction si nécessaire. |
| `tunnel` | Démarrez le profil standard avec le conteneur tunnel. |
| `gpu` | Démarrez le runner Docker NVIDIA avec le profil tunnel. |
| `status` | Affichez l’état des services Compose. |
| `logs` | Suivez les journaux Compose, à partir des 100 dernières lignes. |
| `down` | Arrêtez la stack Compose standard. |
| `kvm` | Démarrez la stack avec le runner dans une VM. |
| `kvm-tunnel` | Démarrez la VM et le profil tunnel. |
| `kvm-logs` | Suivez les journaux du runner KVM. |
| `kvm-console` | Ouvrez la console série du runner KVM. |
| `kvm-down` | Arrêtez la stack avec son runner KVM. |
| `maintenance-check` | Vérifiez Maintenance, ses dépendances et l’accès HTTPS public. |
| `maintenance-logs` | Suivez les journaux systemd de la Factory et du superviseur admin. |
| `reconcile` | Synchronisez les sources examinées et réconciliez la configuration installée. |
| `reconcile:oauth` | Réconciliez les deux realms Keycloak en conservant les identifiants. |
| `verify:e2e` | Vérifiez les connexions OAuth et le protocole MCP des deux services en place. |
| `setup:gpu` | Vérifiez NVIDIA CDI et appliquez la politique GPU de la Factory. |
| `verify:gpu` | Contrôlez l’accès au GPU et à CUDA depuis un conteneur de test. |
| `setup:registry` | Installez la configuration opérateur relue du registre. |
| `verify:registry` | Vérifiez le registre et ses autorisations avec un MCP de test isolé. |
| `verify:network` | Vérifiez le réseau de la Factory et la sortie HTTPS depuis un conteneur de test. |
| `verify:factory-storage` | Exercez la persistance et le retour arrière du backend Podman avec des volumes jetables. |
| `setup:docker` | Migrez la Factory du backend Podman vers Docker. [Procédure de migration](README-FACTORY-DOCKER.md) |
| `verify:docker` | Vérifiez le cycle de déploiement Docker avec un enfant jetable. |
| `verify:docker:preflight` | Vérifiez le broker Docker et la configuration CUDA avant la migration. |
| `test` | Lancez les tests Python dans l’environnement de développement. |

</details>
