# Universal Sandbox MCP

Universal Sandbox donne à un client MCP, comme ChatGPT, accès à un environnement
Linux persistant pour développer, exécuter des scripts et produire des fichiers.
Un second MCP, **Maintenance**, permet à l’opérateur de contrôler l’installation
et de déployer ses propres MCP sur le même hôte.

- [Comprendre l’architecture](#architecture)
- [Installer et vérifier le service](#installation-neuve)
- [Connecter un client et utiliser le sandbox](#connexion-et-premier-test)
- [Activer le stockage Cloud](#explorateur-local-et-cloud)
- [Déployer un MCP enfant](#déployer-un-mcp-enfant)
- [Exploiter, sauvegarder et mettre à jour](#exploitation-et-sauvegardes)

## Architecture

```mermaid
flowchart LR
    Client["Client MCP"] --> Tunnel["Cloudflare Tunnel"]
    Tunnel --> Gateway["Gateway Sandbox"]
    Tunnel --> Maint["Maintenance et proxy des MCP enfants"]
    Tunnel --> Auth["Proxys OAuth"]
    Auth --> KC["Deux realms Keycloak et leurs bases PostgreSQL"]
    Gateway --> Runner["Runner Docker, Docker NVIDIA ou VM KVM"]
    Runner --> Workspace["/workspace et état des tâches"]
    Gateway --> Storage["Catalogue local et Backblaze B2 facultatif"]
    Maint --> Admin["Superviseur admin sur l’hôte"]
    Maint --> Broker["Broker Docker de la Factory"]
    Broker --> Child["Conteneurs enfants et volumes /data"]
```

| Composant | Rôle |
| --- | --- |
| [Gateway](gateway/) | Expose `/mcp`, valide OAuth et transmet les commandes au runner sur un réseau privé. Il sert aussi les liens temporaires d’artefacts et l’explorateur de fichiers. |
| [Runner](runner/) et [mode KVM](kvm/) | Exécutent Bash, Python, les tâches de fond et les terminaux dans l’environnement Linux. Le répertoire habituel de travail est `/workspace`. |
| [Maintenance](maintenance/) | Expose un autre `/mcp`. Le superviseur admin exécute des opérations définies sur la stack principale. La Factory construit, teste, publie et rétablit les révisions des MCP enfants via un broker Docker local. |
| [Compose](compose.yml) et [configuration](deploy/) | Assemblent les services, réseaux, proxys OAuth et volumes. Les deux stacks d’authentification possèdent chacune leur Keycloak et leur base PostgreSQL. |
| [Scripts](scripts/) et [tests](tests/) | Installent, vérifient et mettent à jour les composants. Le checkout de l’opérateur fournit les sources. L’installation de contrôle réside dans `/opt/universal-sandbox/control`. |

Le compte propriétaire du sandbox dispose d’un terminal root **dans le runner**.
Réserver ce compte aux personnes autorisées à lire, modifier et supprimer ses
fichiers. Utiliser un hôte dédié pour exécuter du code non fiable. En Docker,
le runner partage le noyau de l’hôte. Choisir KVM pour isoler aussi le noyau et
limiter les accès réseau du runner aux destinations nécessaires. Les dossiers
de projet partagent le même environnement.

## Installation neuve

### 1. Préparer l’hôte et le domaine

- Un hôte Linux avec systemd, un compte opérateur avec `sudo`, Git, Bash,
  `curl`, Python 3.12 ou plus récent et le module `venv` (paquet
  `python3-venv` sur Debian ou Ubuntu).
- Docker Engine, Buildx et Docker Compose **2.30 ou plus récent** pour
  utiliser toutes les variantes. Vérifier `sudo docker info`,
  `sudo docker compose version` et `sudo docker buildx version`.
  [Installation de Docker Engine](https://docs.docker.com/engine/install/) ·
  [Champ Compose `gpus`](https://docs.docker.com/reference/compose-file/services/#gpus)
- Un domaine géré par Cloudflare pour le parcours avec tunnel nommé, un compte
  autorisé à administrer les tunnels et le DNS de la zone, et un navigateur
  pour valider la connexion. Installer `cloudflared` sur l’hôte au préalable
  ou accepter son installation APT au moment du setup.
  [Installation de cloudflared](https://developers.cloudflare.com/cloudflare-one/networks/connectors/cloudflare-tunnel/downloads/) ·
  [Gestion locale des tunnels](https://developers.cloudflare.com/cloudflare-one/networks/connectors/cloudflare-tunnel/do-more-with-tunnels/local-management/tunnel-useful-commands/)
- Prévoir de la place pour les images, les volumes, les modèles et les rendus.
  En mode KVM, le disque virtuel par défaut fait **100 Gio** et son allocation
  sur l’hôte augmente avec l’utilisation. Budgéter séparément les sauvegardes.

Choisir le mode **du runner principal**. La Factory des MCP enfants utilise
Docker sur l’hôte dans chacun de ces modes.

| Mode | Usage | Prérequis supplémentaire |
| --- | --- | --- |
| `docker` | Installation standard CPU | Aucun |
| `gpu` | Runner Docker avec accès aux GPU NVIDIA | Pilote NVIDIA et NVIDIA Container Toolkit configurés pour Docker |
| `kvm` | VM Ubuntu x86-64 dédiée au runner | Hôte x86-64, virtualisation activée et périphérique `/dev/kvm` |

Les MCP enfants peuvent utiliser le GPU indépendamment du mode du runner.
L’installation neuve le laisse désactivé. L’opérateur peut l’activer après
vérification NVIDIA CDI. [Configuration GPU de la Factory](README-FACTORY-GPU.md)

### 2. Lancer l’installation

Sur un hôte sans installation de contrôle existante, depuis un checkout de
confiance, sous le compte de l’opérateur :

```bash
git clone https://github.com/mathias8dev/universal-sandbox-mcp.git
cd universal-sandbox-mcp
bash scripts/setup-all.sh
```

`mise run setup` est équivalent si vous utilisez [mise](https://mise.jdx.dev/).
Le script demande les droits `sudo` pour Docker et systemd. En mode `named`,
l’opérateur autorise Cloudflare dans son navigateur, puis le script configure
deux tunnels. Une installation existante relève de la procédure de
[mise à jour](#mettre-à-jour-une-installation-existante).

Pour un premier déploiement CPU, choisir `docker` et `named`. Fournir un
nom comme `sandbox.example.com` en remplaçant `example.com` par votre zone.
Ci-dessous, les quatre noms déduits et leurs ports par défaut.

| Nom public | Origine sur l’hôte | Usage |
| --- | --- | --- |
| `sandbox.example.com` | `http://127.0.0.1:18765` | MCP principal, artefacts et uploads |
| `auth-sandbox.example.com` | `http://127.0.0.1:18766` | OAuth du realm `sandbox` |
| `maintenance-sandbox.example.com` | `http://127.0.0.1:18775` | MCP Maintenance |
| `auth-maintenance-sandbox.example.com` | `http://127.0.0.1:18776` | OAuth du realm `maintenance` |
| `*.example.com`, facultatif | `http://127.0.0.1:18775` | Noms `mcp-<nom>.example.com` des enfants |

Le port local **8786** sert au Keycloak de maintenance. Garder ce port, les
bases et le runner privés. Valider le wildcard seulement si la zone permet
de router les sous-domaines sans entrée DNS explicite vers la Factory.
Pour publier des enfants sans wildcard, créer une route HTTPS individuelle
vers l’origine Maintenance pour chaque `mcp-<nom>.<zone>`. Vérifier que
le certificat public couvre chaque nom utilisé.

Le setup génère `.env` et le realm principal, lance la stack Compose,
installe le superviseur, le broker et la Factory, puis lance la stack
d’authentification indépendante. Il vérifie d’abord les services en local
et, en mode nommé, les routes publiques. Les deux configurations de realm
et les secrets sont générés sur place.

### 3. Utiliser un tunnel existant ou automatiser le setup

En mode `manual`, renseigner les quatre noms et `SETUP_FACTORY_ZONE`.
Après l’installation, créer les routes du tableau dans votre tunnel en
conservant les noms et ports choisis. Exemple pour un setup CPU sans
interaction sur les noms, après avoir remplacé le domaine :

```bash
SETUP_MODE=docker \
SETUP_TUNNEL_MODE=manual \
SETUP_MCP_HOST=sandbox.example.com \
SETUP_AUTH_HOST=auth-sandbox.example.com \
SETUP_MAINT_HOST=maintenance-sandbox.example.com \
SETUP_MAINT_AUTH_HOST=auth-maintenance-sandbox.example.com \
SETUP_FACTORY_ZONE=example.com \
bash scripts/setup-all.sh
```

`bash scripts/setup-all.sh --help` liste les variables de ports, le callback
OAuth et les options de tunnel et de watchdog. En mode non interactif, choisir
explicitement `SETUP_TUNNEL_MODE=named` pour provisionner des tunnels nommés.
`SETUP_TUNNEL_WILDCARD=1` donne l’accord pour créer le wildcard.
`mise run setup:tunnel` reprend la configuration des tunnels nommés à partir
d’une installation existante.

### 4. Vérifier le déploiement

Depuis le checkout opérateur :

```bash
sudo python3 scripts/check-maintenance.py
sudo python3 scripts/check-maintenance.py --public
sudo /opt/universal-sandbox/maintenance-venv/bin/python scripts/check-mcp-integration.py
```

- Le premier contrôle examine l’installation locale. Le deuxième vérifie
  les métadonnées OAuth publiques et le refus attendu sans jeton.
- Le dernier ouvre un parcours OAuth réel dans le navigateur pour les deux
  realms, vérifie l’isolation des jetons, initialise MCP et appelle des outils
  de test. L’équivalent est `mise run verify:e2e`.
- Tester ensuite depuis le client MCP lui-même. La connexion dépend aussi des
  droits de création d’apps et des réglages du compte ou de l’espace ChatGPT.
  [Connexion des serveurs MCP personnalisés dans ChatGPT](https://help.openai.com/en/articles/12584461-connecting-custom-mcp-servers-in-chatgpt)

Si la vérification publique échoue, contrôler les origines et les ports, les
journaux de `universal-sandbox-tunnel@primary.service` et
`universal-sandbox-tunnel@maintenance.service`, puis le nom et le TLS publics.
Un HTTP 403 explicitement attribué à Browser Integrity Check peut se traiter
par une règle Cloudflare limitée aux noms affectés. Conserver OAuth et les
autres protections. [Browser Integrity Check](https://developers.cloudflare.com/waf/tools/browser-integrity-check/)

Pour un échec local, consulter l’état Compose et les journaux
`universal-sandbox-admin.service`, `universal-sandbox-factory.service` et
`universal-sandbox-docker-broker.service`. Après une installation partielle,
identifier l’étape qui a échoué avant de relancer. Le setup protège les
fichiers générés et le répertoire de contrôle déjà présents.

## Connexion et premier test

Ajouter les deux serveurs MCP via **Plugins** dans ChatGPT, ou dans un autre
client prenant en charge Streamable HTTP et OAuth. Configurer le callback
exact fourni par le client si celui-ci diffère du callback ChatGPT choisi
par défaut lors du setup. Autoriser `offline_access` pour le rafraîchissement
des jetons lorsque le client le demande.

| MCP | URL, avec votre domaine | Client OAuth | Compte Keycloak | Fichier privé |
| --- | --- | --- | --- | --- |
| Sandbox | `https://sandbox.example.com/mcp` | `sandbox-chatgpt` | `sandbox-owner` | `.env`, valeurs `OIDC_CLIENT_SECRET` et `OWNER_PASSWORD` |
| Maintenance | `https://maintenance-sandbox.example.com/mcp` | `maintenance-chatgpt` | `maintenance-owner` | `/opt/universal-sandbox/control/.maintenance.env`, valeurs `MAINT_OIDC_CLIENT_SECRET` et `MAINT_OWNER_PASSWORD` |

Lire ces valeurs localement. Les liens d’upload, d’export ou d’artefacts signés
donnent accès par possession du lien jusqu’à leur expiration.

Demander d’abord au Sandbox « Affiche le dossier courant et l’espace disque ».
Demander à Maintenance « Affiche l’état de l’infrastructure ». On peut ensuite
utiliser les outils suivants.

| Besoin | Outils |
| --- | --- |
| Lancer une commande | `execute_command`, `execute_python` |
| Laisser tourner un traitement | `start_job`, `get_job_status` avec offsets des journaux, `cancel_job` |
| Travailler dans un terminal | `open_terminal`, `send_terminal`, `read_terminal`, `close_terminal` |
| Manipuler les fichiers | `create_workspace`, `list_files`, `read_file`, `write_file`, `open_file_manager` |
| Transférer un résultat | `create_upload_url` pour envoyer un fichier, `publish_artifact` pour donner un accès temporaire au résultat |

Pour transférer un dossier, créer une archive dans `/workspace` et publier
l’archive. Garder les sorties volumineuses dans des fichiers et demander
leur téléchargement. Les journaux de commandes et de tâches peuvent
contenir leurs arguments et leur sortie. Passer les secrets par une
configuration privée adaptée, hors du texte des commandes.

## Explorateur Local et Cloud

`open_file_manager` ouvre l’explorateur fourni par le SDK
[mcp-storage](https://github.com/mathias8dev/mcp-storage).

- **Local** parcourt le `/workspace` réel du runner. Il offre un aperçu texte
  et le téléchargement par lien d’artefact.
- **Cloud** parcourt les fichiers enregistrés dans le catalogue B2.
  **Copy to Cloud** copie en arrière-plan le fichier sous son chemin relatif.
  L’objet est relu et vérifié avant d’apparaître dans le catalogue. La copie
  est terminée lorsque le catalogue de récupération est aussi publié dans B2.
  Si cette publication échoue, relancer la copie suffit pour réessayer la
  publication du fichier déjà vérifié. Répéter une copie de contenu identique
  est possible. Un contenu différent au même chemin provoque un conflit.

Laisser les cinq valeurs suivantes vides pour un sandbox local. Pour activer
Cloud, les renseigner ensemble dans le `.env` privé du gateway :

```dotenv
UNIVERSAL_SANDBOX_B2_BUCKET_NAME=
UNIVERSAL_SANDBOX_B2_REGION=
UNIVERSAL_SANDBOX_B2_ENDPOINT=
UNIVERSAL_SANDBOX_B2_KEY_ID=
UNIVERSAL_SANDBOX_B2_APPLICATION_KEY=
```

L’endpoint est l’origine HTTPS de l’API compatible S3. Utiliser un bucket
privé, une clé limitée au périmètre `universal-sandbox/` et les droits de
lecture, d’écriture et de nettoyage des versions requises. Mettre aussi à jour
les réglages du gateway dans le `.env` installé sous
`/opt/universal-sandbox/control` si vous utilisez Maintenance pour les
reconstructions. Recréer le gateway avec la configuration Compose du mode
installé et vérifier son endpoint.

Le volume Compose `cloud-catalog` conserve le catalogue et les demandes de
copie dans `/data/storage`. Au démarrage, puis à chaque copie terminée, le
gateway publie `universal-sandbox/_recovery/catalog.json` dans le bucket B2.
Ce fichier JSON permet de retrouver les données Cloud après la perte du
volume. Pour chaque entrée `files`, télécharger `object_key`, appliquer le
format `codec` (`raw`, `zstd` ou `xz`), vérifier la taille `size` et le
`sha256` des octets décodés, puis les enregistrer au chemin relatif `path`.
Un catalogue local vierge ou incomplet ne remplace jamais celui de B2.
Les copies sont explicites, par fichier. Prévoir de l’espace de travail
temporaire pour les transferts.

## Déployer un MCP enfant

La Factory accepte un ZIP de sources dont le `Dockerfile` se trouve à la
racine. L’application doit servir Streamable HTTP sur `/mcp`, écouter sur
`0.0.0.0` au port déclaré et accepter le nom fourni dans `PUBLIC_HOST`.
Déployer uniquement des sources dont le propriétaire a autorisé
l’utilisation. Garder les secrets, répertoires de données et dépendances
locales hors du ZIP.

### Exemple complet avec le modèle Python

1. Installer `zip` si nécessaire. Depuis la racine du dépôt, créer une archive
   du [modèle Python](maintenance/template/), qui expose `ping` et les outils
   de stockage.

   ```bash
   dossier=$(mktemp -d)
   (cd maintenance/template && zip "$dossier/exemple.zip" Dockerfile app.py requirements.txt)
   printf '%s\n' "$dossier/exemple.zip"
   ```

2. Dans **Maintenance**, appeler `prepare_mcp_upload` avec
   `name="exemple"`. Envoyer l’archive via la valeur `url` retournée et
   garder la valeur `upload_id`. L’URL est à usage unique et expire après
   15 minutes.

   ```bash
   curl --fail --show-error --upload-file "$dossier/exemple.zip" 'URL_REÇUE'
   ```

3. Appeler `deploy_mcp` avec les paramètres ci-dessous. Suivre le `job_id`
   renvoyé avec `job_status`.

   ```json
   {
     "name": "exemple",
     "upload_id_value": "IDENTIFIANT_REÇU",
     "container_port": 8000,
     "persistent_data": true,
     "gpu": false
   }
   ```

4. Attendre la réussite du build et du probe MCP. Vérifier la révision
   active avec `list_mcps` puis `check_mcp_health`. L’URL publique est
   `https://mcp-exemple.example.com/mcp` dans cet exemple. Pour connecter
   l’enfant directement à un client, utiliser son client OAuth
   `factory-exemple` et le scope `factory:use`. Les identifiants sont
   disponibles pour l’opérateur dans le répertoire privé
   `credentials/` de l’état Factory.

Le déploiement avec `persistent_data=true` monte un volume dédié sur
`/data`. Une mise à jour stateful interrompt le service le temps de changer
le conteneur qui écrit dans le volume. `rollback_mcp` réactive une
révision et son routage. Les données restent dans le volume courant.
Sauvegarder et vérifier la compatibilité des données avant une migration.

### Paramètres et stockage des enfants

L’opérateur place les variables privées dans
`/var/lib/universal-sandbox-factory/runtime-env/<nom>.env` avec le compte
`sandbox-deploy` comme propriétaire et des permissions `0600`. La Factory
les fournit au conteneur à l’exécution. Elle épingle la source archivée
et conserve la révision précédente pour le retour arrière.
[Archives des sources et export de révisions](README-FACTORY-SOURCES.md)

| Paramètre du modèle | Effet |
| --- | --- |
| `MCP_STORAGE_NAMESPACE` | Nom stable du catalogue. Par défaut, première composante de `PUBLIC_HOST`. |
| `MCP_STORAGE_B2_BUCKET_NAME`, `MCP_STORAGE_B2_REGION`, `MCP_STORAGE_B2_ENDPOINT`, `MCP_STORAGE_B2_KEY_ID`, `MCP_STORAGE_B2_APPLICATION_KEY` | Fournir les cinq paramètres pour B2. Le modèle utilise le stockage local par défaut. |
| `MCP_STORAGE_HYBRID=1` | Écrit d’abord sur disque et permet de transférer vers B2 via `storage_offload_file` si le groupe `lifecycle` est activé. |
| `MCP_STORAGE_FEATURES` | Groupes d’outils, séparés par des virgules. Valeur par défaut `files,transfers,sharing,versioning`. |
| `MCP_STORAGE_CACHE_BYTES`, `MCP_STORAGE_QUOTA_BYTES`, `MCP_STORAGE_RETENTION_DAYS` | Cache local facultatif, quota des contenus persistants et rétention des versions et de la corbeille. |
| `MCP_STORAGE_DATABASE_URL` | Catalogue PostgreSQL partagé pour plusieurs instances. Les originaux locaux nécessitent alors aussi un disque partagé. |

Le modèle stocke son catalogue dans `/data/storage`. Les utilisateurs du
MCP partagent les mêmes fichiers et les permissions configurées dans
`TOOL_PERMISSIONS`. Les opérations d’administration et de sauvegarde
s’exécutent sous une autorisation séparée. Le SDK est épinglé à une
révision vérifiée dans le [fichier de dépendances du modèle](maintenance/template/requirements.txt).

Pour programmer les sauvegardes du catalogue, initialiser un dépôt Restic et
fournir `RESTIC_REPOSITORY` avec son mot de passe, les identifiants du dépôt
et `MCP_STORAGE_BACKUP_INTERVAL_SECONDS` dans l’environnement privé.
Utiliser `MCP_STORAGE_BACKUP_KEEP_LAST` pour la rétention,
`MCP_STORAGE_BACKUP_VERIFY_INTERVAL_SECONDS` pour exercer la restauration,
et `MCP_STORAGE_BACKUP_PRUNE_INTERVAL_SECONDS` sur un seul planificateur par
dépôt. L’opérateur consulte le dernier état avec
`python /app/app.py backup-status` dans le conteneur.
[Sauvegarde et récupération avec mcp-storage](https://github.com/mathias8dev/mcp-storage#capacity-and-recovery)

### Utiliser un MCP déjà déployé depuis Maintenance

`search_mcps` trouve les services enregistrés et `discover_mcp_tools`
affiche les outils et leurs empreintes. L’opérateur autorise chaque outil
nécessaire avec `authorize_mcp_tools` pour sa révision et son empreinte, en
mode `read` ou `action`. La connexion directe de l’enfant reste possible.
Pour un MCP externe, configurer son alias et ses dépendances dans le registre
opérateur, puis appeler `register_external_mcp`.
[Registre et permissions des MCP](README-FACTORY-REGISTRY.md)

## Exploitation et sauvegardes

| Données | Emplacement |
| --- | --- |
| Workspace, métadonnées de tâches, home du runner et environnement Python en Docker | Volumes Compose `workspace`, `runner-state`, `runner-home` et `runner-python` |
| Système et workspace du runner KVM | `/vm/system.qcow2` dans le volume Compose `vm-disk` |
| Authentification et catalogue Cloud | Volumes `auth-db` (Sandbox), `maintenance-db` (Maintenance) et `cloud-catalog` |
| Données des enfants | Volumes Docker `usm-data-<nom>` si montage persistant demandé |
| Révisions, archives sources, journaux de tâches et variables privées | État Factory dans `/var/lib/universal-sandbox-factory` par défaut |
| Configuration d’installation et tunnels | Checkout opérateur, `/opt/universal-sandbox/control` et `/etc/universal-sandbox` |
| Snapshots KVM | `/var/lib/universal-sandbox-backups` par défaut |

Un redémarrage du runner interrompt les tâches en cours. En Docker, la
recréation conserve les volumes, tandis que les installations système
reproductibles se déclarent dans le [Dockerfile du runner](runner/Dockerfile).
En KVM, la configuration permet d’agrandir la capacité virtuelle et le
disque persiste pendant les recréations. `create_kvm_snapshot` arrête la VM
pendant la copie et exige de l’espace sur l’hôte. Tester la restauration
séparément pour chaque type de données. Le snapshot de VM, l’export d’une
image enfant et le snapshot Restic d’un catalogue couvrent chacun leur
propre périmètre.

Pour les opérations Compose, conserver les mêmes fichiers et le même projet
que lors du setup. Par exemple, pour observer un runner KVM :

```bash
sudo docker compose -f compose.yml -f compose.kvm.yml ps
sudo docker compose -f compose.yml -f compose.kvm.yml logs -f --tail=100 runner
sudo journalctl -u universal-sandbox-factory.service -u universal-sandbox-docker-broker.service --since today
```

Choisir `compose.gpu.yml` à la place du fichier KVM pour le mode GPU,
ou seulement `compose.yml` pour le mode Docker standard. Éviter
`docker compose down -v` sur une installation dont les données sont à garder.
Avec Maintenance, `infrastructure_status` et `infrastructure_logs`
permettent de diagnostiquer la stack, même quand son gateway principal est indisponible.

### Mettre à jour une installation existante

Depuis le checkout d’origine, après avoir examiné les changements :

```bash
mise run reconcile
mise run maintenance-check
mise run verify:e2e
```

Sans mise, lancer `sudo python3 scripts/reconcile-install.py` puis les contrôles
de l’[installation](#4-vérifier-le-déploiement). La réconciliation conserve
les ports et les secrets, met à jour les fichiers de contrôle qu’elle gère et
réconcilie les deux realms OAuth. Pour appliquer un changement dans le runner
ou le gateway, utiliser `rebuild_service` depuis Maintenance ou reconstruire
le service concerné avec le Compose de l’installation. Une migration de
Factory depuis Podman dispose d’une
[procédure dédiée](README-FACTORY-DOCKER.md).

Le [profil d’activation GPU](deploy/factory-gpu.json) est suivi dans Git.
Une installation neuve utilise la [politique GPU désactivée](deploy/factory-gpu.example.json)
jusqu’à son activation explicite. `mise run setup:gpu` vérifie le matériel
avant d’appliquer le profil d’activation. Une mise à jour ordinaire conserve
la politique GPU installée.

Le registre local `deploy/factory-registry.json` est ignoré par Git. Pour le
personnaliser, partir du [modèle de registre](deploy/factory-registry.example.json),
puis appliquer le fichier relu avec `mise run setup:registry`. Sans registre
local, une mise à jour conserve le registre installé.

## Développement

```bash
python3 -m venv .venv
. .venv/bin/activate
python -m pip install -r requirements-test.txt
test_data=$(mktemp -d)
SANDBOX_WORKSPACE="$test_data/workspace" SANDBOX_STATE="$test_data/state" \
  python -m pytest -q tests
```

Le répertoire temporaire isole le workspace et l’état du runner pendant
les tests. Installer `tmux` pour exercer également les tests de terminal.
`mise run verify:docker` exerce le cycle de déploiement et de retour arrière
de la Factory avec des ressources jetables sur un hôte installé. Le test
local Python, le contrôle du protocole MCP et une génération réelle par
un MCP enfant vérifient des comportements distincts.
