# Universal Sandbox MCP — v2 (Docker + KVM)

Pour une nouvelle installation ou une mise à jour, suivre le [README actuel](README.md). Ce document conserve la référence du runner et les procédures V2.

Serveur MCP généraliste privé, auto-hébergé et connecté à Internet. Il donne à un client MCP (ChatGPT, Codex, Inspector…) un véritable environnement de développement Linux. L'environnement d'exécution possède les droits root **dans le conteneur Docker ou la machine virtuelle KVM**, jamais sur l'hôte. Ce projet est destiné à un seul propriétaire de confiance, pas à un service public multi-utilisateur.

## Architecture

```text
ChatGPT / client MCP
       | HTTPS Streamable HTTP + OAuth 2.1 / PKCE
Cloudflare Tunnel (existant ou conteneur optionnel)
       |                                |
Gateway FastAPI + MCP             Nginx (auth-proxy)
       | réseau control interne         | réseau edge
Runner Docker OU VM KVM           Keycloak (OAuth/OIDC)
       | réseau execution               | réseau database
 Internet / GPU optionnel         PostgreSQL
       |
 Volumes Docker OU disque système QCOW2 persistant
```

Le gateway vérifie la signature, l'issuer, l'audience, le type, l'expiration, le client et le propriétaire des jetons Keycloak. Le runner ne reçoit ni les identifiants OAuth ni le secret de signature des liens d'artefacts. Les appels gateway → runner sont protégés par un jeton interne distinct (`RUNNER_TOKEN`). Le runner, Keycloak et PostgreSQL n'ont pas de port publié sur Internet. Il n'y a pas de montage du socket Docker, ni de mode privilégié, ni de montage de ton dossier personnel. Le gateway écoute également sur le loopback de l'hôte, `127.0.0.1:18765`, et le proxy OAuth sur `127.0.0.1:18766` pour les tunnels existants.

## 1. Prérequis

- Linux, Docker Engine et plugin Docker Compose v2 récent (2.30+ pour l'option GPU).
- Python 3 sur l'hôte pour générer la configuration.
- Un domaine géré par Cloudflare, deux sous-domaines libres, et un Cloudflare Tunnel nommé. Autre reverse proxy HTTPS possible.
- KVM : hôte Linux x86_64, extensions Intel VT-x/AMD-V activées et `/dev/kvm` disponible. Docker Engine rootful recommandé. Compose v2.30+ convient aux deux modes.
- GPU en mode Docker : NVIDIA Container Toolkit et pilote NVIDIA fonctionnel sur l'hôte. Le passthrough PCI/VFIO en KVM n'est pas automatisé.

Le runner est livré avec Ubuntu 24.04, Python 3/venv/pip, Git, Java, Node.js/npm, GCC, CMake, FFmpeg, curl, wget, tmux, zip et jq. Tu peux installer d'autres logiciels depuis MCP sans modifier le gateway. Pour jouer avec Docker/Podman privilégié, administrer des services système complets avec systemd, charger des modules noyau ou exécuter des simulations qui nécessitent des capacités noyau particulières, utilise plutôt une VM dédiée. Ces fonctionnalités ne sont pas ouvertes sur l'hôte par défaut.

## 2. Générer la configuration

Décompresse l'archive puis :

```bash
cd universal-sandbox-mcp
python3 scripts/setup.py \
  --mcp-host sandbox.example.com \
  --auth-host auth-sandbox.example.com
```

Remplace les deux noms par tes domaines. La commande génère `.env` (0600) avec des secrets aléatoires et `deploy/realm.generated.json` (configuration Keycloak). Elle refuse d'écraser une configuration existante. Ne commite jamais ces fichiers. Aucun secret réel n'est inclus dans l'archive.

L'URI de callback par défaut est `https://chatgpt.com/connector_platform_oauth_redirect`. Si ton interface ChatGPT indique une URI spécifique, utilise **exactement** celle-ci avec `--redirect-uri` lors de la génération (ou modifie la liste `redirectUris` dans le fichier de realm avant son premier import). Après le premier démarrage, Keycloak n'écrase pas un realm existant : toute modification doit passer par l'administration Keycloak. Ne supprime pas les volumes de données pour régler un problème de callback.

### Mettre à jour la version 1

Si tu as déjà déployé la version précédente, conserve `.env`, `deploy/realm.generated.json` et les volumes Docker. Remplace les fichiers du programme par ceux de cette archive, puis lance :

```bash
python3 scripts/upgrade.py --remove-limits
```

Cette migration ajoute le jeton interne et les nouveaux paramètres, supprime les anciennes limites applicatives, sans régénérer les identifiants OAuth. Sans `--remove-limits`, les valeurs que tu as déjà définies sont conservées. Ne lance pas `setup.py` sur une configuration existante. Redéploie ensuite dans le mode choisi.

### Paramètres de ressources et de réponses

| Variable | Défaut v2 | Signification |
|---|---:|---|
| `RUNNER_MEMORY` | `0` | Pas de plafond RAM Docker supplémentaire |
| `RUNNER_CPUS` | `0` | Pas de quota CPU Docker supplémentaire |
| `RUNNER_PIDS` | `-1` | Pas de plafond PIDs Docker supplémentaire |
| `MAX_TOOL_BYTES` | `0` | Pas de plafond de lecture ; terminal en caractères |
| `MAX_IMAGE_BYTES` | `0` | Pas de plafond d'aperçu image au niveau applicatif |
| `MAX_LIST_ITEMS` | `0` | Pas de plafond de pagination jobs/fichiers |
| `MAX_INITIAL_WAIT` | `0` | Pas de plafond à l'attente initiale demandée |
| `GATEWAY_CALL_TIMEOUT` | `0` | Pas de timeout de lecture/écriture HTTP interne |
| `GATEWAY_TRANSFER_TIMEOUT` | `0` | Pas de timeout d'inactivité des transferts internes |
| `RUNNER_CONNECT_TIMEOUT` | `10` | Timeout de connexion en secondes, `0` désactive |
| `TMUX_TIMEOUT` | `0` | Pas de timeout pour les appels tmux |
| `TMUX_HISTORY_LIMIT` | `100000` | Scrollback tmux configurable ; `0` désactive l'historique, pas le plafond |
| `MAX_ARTIFACT_TTL` | `86400` | TTL maximum des liens signés ; `0` désactive le maximum, mais une expiration positive est obligatoire |
| `KVM_CPUS` | `auto` | Nombre de CPU logiques disponibles à QEMU |
| `KVM_RAM_MB` | `auto` | RAM disponible moins 2048 Mio, ou valeur explicite |
| `KVM_DISK_GB` | `100` | Capacité virtuelle en Gio du QCOW2 sparse, extensible |

Les appels MCP gardent des tailles de retour par défaut raisonnables, mais `limit=0` permet de demander tous les octets/éléments restants. Pour les images et fichiers massifs, préfère `publish_artifact` : ChatGPT, Cloudflare, la mémoire du gateway et les limites physiques continuent de s'appliquer. Pour les traitements longs, préfère `start_job` : une requête synchrone peut expirer côté client même sans timeout interne. Le nombre de jobs et leur durée ne sont pas plafonnés par le moteur. `TMUX_HISTORY_LIMIT` reste nécessairement fini dans tmux ; utilise des fichiers de logs pour garder une trace complète.

## 3. Déployer

### Option A — utiliser un Cloudflare Tunnel déjà installé sur l'hôte

```bash
docker compose up -d --build
docker compose ps
docker compose logs -f --tail=100 gateway keycloak runner
```

Dans la configuration de ton tunnel, ajoute deux routes publiques HTTPS :

| Hostname | Service local |
|---|---|
| `sandbox.example.com` | `http://127.0.0.1:18765` |
| `auth-sandbox.example.com` | `http://127.0.0.1:18766` |

Ces adresses sont valables si cloudflared tourne **sur l'hôte**. S'il tourne dans un autre conteneur, utilise le réseau Docker approprié plutôt que `127.0.0.1`.

### Option B — utiliser le conteneur cloudflared fourni

Crée un tunnel nommé dans le tableau de bord Cloudflare, copie son token dans `TUNNEL_TOKEN` dans `.env` et configure les routes :

| Hostname | Service Docker |
|---|---|
| `sandbox.example.com` | `http://gateway:8000` |
| `auth-sandbox.example.com` | `http://auth-proxy:8080` |

Puis :

```bash
docker compose --profile tunnel up -d --build
docker compose ps
```

Pas besoin d'ouvrir des ports Internet sur le routeur. Le tunnel doit être configuré en HTTPS côté public. Ne désactive pas OAuth et n'utilise pas l'option « No authentication » dans ChatGPT. Le proxy OAuth expose uniquement les routes du realm `sandbox`, les ressources de login et les métadonnées OAuth/OIDC ; la console admin n'est pas publiée. Ne mets pas de règle Cloudflare Access exigeant une connexion interactive supplémentaire devant `/mcp`, car le client MCP ne saura pas forcément la satisfaire.

### GPU NVIDIA (optionnel)

Vérifie d'abord sur l'hôte `nvidia-smi` et l'installation du NVIDIA Container Toolkit. Puis :

```bash
docker compose -f compose.yml -f compose.gpu.yml --profile tunnel up -d --build
docker compose exec runner nvidia-smi
```

Retire `--profile tunnel` si tu utilises un tunnel existant sur l'hôte. Le conteneur expose le GPU, mais CUDA/PyTorch/TensorFlow ne sont pas installés automatiquement. Installe la version de bibliothèques correspondant à ton pilote et à ton GPU (ou configure `RUNNER_BASE` avec une image CUDA Ubuntu compatible). La RTX 4070 peut être utilisée sous réserve de cette configuration ; aucun benchmark n'a été exécuté ici.

### Option C — véritable machine virtuelle KVM (recommandé pour le développement système)

Ce mode conserve le gateway, OAuth, le tunnel et les 25 outils MCP. Seul le service `runner` est remplacé par une VM QEMU/KVM à l'intérieur d'un conteneur de gestion non privilégié. QEMU est exécuté sous un compte dédié sans capacités Linux supplémentaires ; `/dev/kvm` est le seul périphérique hôte ajouté. Il n'y a pas de montage du socket Docker hôte ni de dossier personnel. La VM possède son propre noyau, systemd, Docker et Docker Compose, installés au premier démarrage.

**Prérequis sur l'hôte :**

```bash
test -c /dev/kvm && echo 'KVM disponible'
ls -l /dev/kvm
docker compose version
```

Si `/dev/kvm` n'existe pas, active VT-x/AMD-V dans le BIOS/UEFI et vérifie les modules KVM du noyau hôte. Sur un VPS, il faut que l'hyperviseur autorise la virtualisation imbriquée. Le projet n'utilise pas de fallback vers l'émulation lente TCG : il échoue explicitement si KVM ne fonctionne pas.

Paramètre éventuellement `.env` (exemple, adapte les valeurs à ton matériel) :

```dotenv
KVM_CPUS=auto
KVM_RAM_MB=auto
KVM_DISK_GB=100
```

Une VM doit recevoir une quantité finie de RAM et de vCPU. Le mode auto utilise l'affinité CPU visible et la mémoire disponible avec une réserve de 2 Gio pour le système hôte. Pour une allocation stable, définis explicitement les deux valeurs. Une allocation trop grande peut faire manquer de RAM à l'hôte. Le disque est sparse : les 100 Gio correspondent à sa capacité virtuelle, pas à l'espace immédiatement consommé.

**Démarrage KVM :**

```bash
docker compose -f compose.yml -f compose.kvm.yml up -d --build
# Ou, si le tunnel cloudflared est dans Compose :
docker compose -f compose.yml -f compose.kvm.yml --profile tunnel up -d --build
# Avec mise :
mise run kvm
```

Au premier démarrage, le conteneur télécharge l'image officielle Ubuntu 24.04 AMD64 et vérifie son SHA-256 publié par Ubuntu via HTTPS. Il crée un disque QCOW2 indépendant, une image cloud-init NoCloud et démarre QEMU avec `accel=kvm` et le CPU hôte. Cloud-init installe les outils et active le service runner. La VM ne partage pas les répertoires de l'hôte ; le runner utilise le réseau NAT de QEMU et une redirection de port interne au réseau Compose. Le port 8001 n'est pas publié sur l'hôte. Les routes Cloudflare et l'URL MCP restent identiques. La première installation nécessite Internet et peut dépasser le délai de santé initial si les dépôts sont lents ; consulte les logs et relance `up -d` une fois la VM prête si nécessaire.

```bash
docker compose -f compose.yml -f compose.kvm.yml ps
docker compose -f compose.yml -f compose.kvm.yml logs -f runner
docker compose -f compose.yml -f compose.kvm.yml exec runner tail -n 100 /vm/serial.log
```

Les logs de provisioning sont également dans la VM : `journalctl -u sandbox-bootstrap -u sandbox-runner`, `/var/log/cloud-init-output.log`. Le bootstrap est configuré pour réessayer automatiquement en cas d'échec. `mise run kvm-console` donne accès à la console série (pas de mot de passe root préconfiguré). Pour un accès de dépannage SSH facultatif, mets ta **clé publique** dans `KVM_SSH_PUBLIC_KEY` avant le premier démarrage et ajoute l'override `compose.kvm.ssh.yml` :

```bash
docker compose -f compose.yml -f compose.kvm.yml -f compose.kvm.ssh.yml up -d --build
ssh -p 2222 ubuntu@127.0.0.1
```

La clé privée reste sur ton poste. Le port SSH n'est publié que sur le loopback. Ce paramètre initial n'ajoute pas une nouvelle clé à une VM déjà provisionnée : utilise alors ton accès SSH existant ou les outils MCP pour administrer les clés du compte `ubuntu`.

**Vérifications depuis MCP** : `system_info`, puis `execute_command` avec `systemd-detect-virt; docker info; docker compose version; free -h; df -h /`. `docker run --rm hello-world` teste le Docker propre à la VM ; les images et conteneurs restent dans son disque. Le nom de virtualisation attendu est `kvm`. Teste aussi un fichier et un paquet apt après un arrêt/redémarrage du runner.

**Persistance KVM** : `vm-disk` contient `system.qcow2`. Tout le système invité (apt, `/etc`, `/root`, `/workspace`, Docker, venv, services et logs) persiste même si le conteneur QEMU est recréé. Le seed est régénéré au démarrage ; les deux fichiers Python du moteur et ses paramètres sont synchronisés depuis le seed au lancement du service. `/opt/runner` et les scripts de service sont réservés au moteur. La mise à jour des autres scripts de provisioning d'une VM déjà initialisée n'est pas automatique. Les processus ordinaires et sessions tmux ne survivent pas à un arrêt du système ; les services systemd activés et les conteneurs Docker avec politique de redémarrage appropriée peuvent redémarrer. Les jobs interrompus sont signalés dans l'historique. Une demande ACPI d'arrêt propre est envoyée au guest sur SIGTERM ; Docker a un délai de grâce de trois minutes.

Pour augmenter le disque, augmente `KVM_DISK_GB` puis recrée le runner ; le QCOW2 est agrandi sans être réinitialisé et cloud-init tente d'étendre la partition racine. Vérifie `lsblk` et `df -h /` dans la VM. La réduction automatique est interdite pour éviter la perte de données. Pour sauvegarder, arrête le runner et copie le fichier `system.qcow2` depuis le volume sur un stockage protégé ; ne copie pas un disque actif sans mécanisme de snapshot cohérent. **Ne supprime pas le volume `vm-disk`.**

**Changer de mode** : arrête et recrée le runner avec l'override souhaité. Les volumes Docker de la v1 et le disque de la VM sont distincts. Pour déplacer un projet, archive-le via le runner Docker avant la bascule et transfère-le dans la VM via les outils d'upload/téléchargement ; aucune migration automatique de `/workspace`, des images Docker ou des paquets apt. OAuth et son volume restent communs. Ne combine pas `compose.gpu.yml` avec `compose.kvm.yml`. La RTX 4070 reste utilisable directement dans le mode Docker GPU ; la VM KVM ne voit pas le GPU physique sans configuration VFIO/PCI passthrough indépendante et adaptée au matériel. Le GPU virtuel n'est pas un GPU CUDA.

**Isolation** : le KVM renforce la frontière système, mais le NAT sortant n'est pas un pare-feu. La VM et le conteneur peuvent atteindre des services privés accessibles au réseau hôte. Si tu exécutes du code non fiable, applique des règles réseau sur un hôte/réseau dédié pour interdire l'accès au LAN, au réseau de gestion et aux métadonnées cloud. Aucun filtre réseau hôte n'est installé automatiquement. Un déploiement correspond à une VM ; les dossiers de projets n'isolent pas les projets entre eux.

## 4. Connecter à ChatGPT

1. Dans les paramètres Plugins / connecteurs personnalisés de ChatGPT, ajoute un serveur MCP (selon les possibilités de ton compte et du mode Chat).
2. URL : `https://sandbox.example.com/mcp` (remplace le domaine).
3. Authentification : **OAuth**. Utilise les identifiants statiques suivants : client ID `sandbox-chatgpt`, client secret `OIDC_CLIENT_SECRET` de `.env`. Scope : `sandbox:execute` si demandé ; la configuration le fournit aussi par défaut. N'ajoute pas le secret du client au prompt ChatGPT.
4. Lance la connexion. La page Keycloak doit te demander le nom d'utilisateur `sandbox-owner` et le mot de passe `OWNER_PASSWORD` de `.env`. Accepte le scope demandé.
5. Installe/active le plugin privé et sélectionne-le dans une conversation compatible. Autorise les outils d'action lorsque ChatGPT le demande. N'accorde pas d'accès à des tiers.

Le serveur publie les métadonnées protégées OAuth sur `/.well-known/oauth-protected-resource` et `/.well-known/oauth-protected-resource/mcp`. Keycloak publie les métadonnées de son realm et le JWKS. Il utilise un client statique, PKCE S256 et un scope dédié qui attribue une audience exacte à l'URL MCP, selon le modèle de configuration Keycloak sans indicateurs de ressources expérimentaux. La connexion OAuth de bout en bout doit être vérifiée après déploiement.

### Vérifier avant la connexion

```bash
python3 scripts/check-deployment.py https://sandbox.example.com/mcp
```

Le script vérifie la santé, le refus des appels anonymes, les métadonnées et PKCE. Pour vérifier le protocole authentifié, fournis un jeton OAuth légitime dans `MCP_ACCESS_TOKEN` (ne le colle pas dans un prompt) et relance le script avec `--execute`. Tu peux aussi utiliser MCP Inspector et une connexion OAuth.

### Premier prompt

> Utilise Universal Sandbox. Appelle system_info, crée un workspace demo, vérifie Git/Python/Java/FFmpeg, puis exécute un test Python et montre le résultat. Ne modifie pas les fichiers en dehors de ce workspace.

## 5. Outils MCP

| Outil | Description |
|---|---|
| `execute_command` | Bash, cwd absolu/relatif, variables d'environnement, stdout/stderr, code retour et ID |
| `execute_python` | Exécuter un script Python |
| `start_job` | Traitement en tâche de fond dans le runner |
| `get_job_status` | État, code retour, logs avec offsets |
| `list_jobs` | Historique des traitements |
| `cancel_job` | Annuler le groupe de processus |
| `open_terminal` | Terminal Bash tmux interactif persistant |
| `send_terminal` | Texte/commandes dans le terminal |
| `terminal_key` | Touches telles que Ctrl-C, Tab, Entrée |
| `read_terminal` | Écran et scrollback |
| `list_terminals` | Liste des terminaux |
| `close_terminal` | Fermeture de session |
| `create_workspace` | Répertoire de projet (pas une frontière de sécurité) |
| `list_files` | Exploration paginée |
| `open_file_manager` | Ouvre l’explorateur Local et Cloud dans ChatGPT |
| `read_file` | Lecture texte/base64 paginée |
| `write_file` | Création/écrasement/ajout de texte ou binaire |
| `remove_file` | Suppression, éventuellement récursive |
| `file_info` | Type et taille |
| `download_file` | Téléchargement HTTP(S) avec curl |
| `http_request` | Requête API HTTP(S), corps et en-têtes |
| `browser_execute` | Script Playwright Python (installation préalable) |
| `system_info` | Linux, CPU, RAM, disque, logiciels et GPU |
| `read_image` | Image MCP pour inspecter les rendus |
| `publish_artifact` | URL HTTPS de téléchargement temporaire |
| `create_upload_url` | URL PUT temporaire pour transférer un fichier |

### Exemples

**Installation de dépendances** : `execute_command` avec `apt-get update && apt-get install -y octave` ou `python -m pip install numpy scipy matplotlib`. Ne pas modifier le venv interne `/opt/runner-venv` réservé au moteur.

**Git / Java** : `git clone https://github.com/...` puis `./gradlew test` ou `mvn test` après installation de Maven. Toute commande Linux supportée par le conteneur est disponible.

**Playwright** : `python -m pip install playwright && python -m playwright install --with-deps chromium`. Puis `browser_execute` avec un script Python Playwright, ou utilise la CLI. Certains moteurs de navigateur peuvent exiger des options spécifiques pour le root en conteneur ; une VM et un utilisateur non-root pour le navigateur sont préférables pour des sites non fiables.

**Job long** : `start_job(command="ffmpeg ...", cwd="demo")` renvoie un `job_id` immédiatement. Interroge `get_job_status(job_id=..., stdout_offset=..., stderr_offset=...)`. Un `execute_command` attend par défaut 5 s, ou la durée demandée par `wait_seconds` ; le traitement continue dans le runner si l'attente s'achève. `MAX_INITIAL_WAIT=0` ne limite pas cette attente. Il n'y a pas de limite de durée codée dans le moteur. Les limites de ressources de Docker et du système restent applicables. Les processus qui se détachent volontairement de leur groupe peuvent survivre à `cancel_job`.

**Terminal interactif** : `open_terminal`, `send_terminal`, `read_terminal`. Le cwd, les exports de variables et les applications interactives persistent tant que la session tmux existe. Pour des processus nécessitant de la saisie, utilise tmux plutôt que `execute_command`, dont stdin est fermé.

**Artefacts** : génère `demo/result.zip`, appelle `publish_artifact("demo/result.zip")` et récupère l'URL. Pour un upload depuis ton ordinateur, appelle `create_upload_url("demo/input.bin")` puis :

```bash
curl --fail -T ./input.bin 'URL_SIGNEE_RENVOYEE_PAR_MCP'
```

Les liens sont des capacités d'accès par possession du lien : toute personne qui le détient peut lire ou écrire le fichier concerné jusqu'à l'expiration. Durée par défaut 15 min, réglable de 1 seconde au maximum défini par `MAX_ARTIFACT_TTL` (24 h par défaut, maximum désactivable). Un lien d'upload peut écraser le même fichier durant sa validité. Pour des fichiers volumineux, les limites du proxy Cloudflare et le disque de l'hôte restent applicables ; les transferts directs locaux peuvent utiliser le gateway loopback avec un lien signé (remplacer uniquement l'origine de l'URL par `http://127.0.0.1:18765`). Les logs et fichiers sont complets ; la pagination limite seulement les octets renvoyés dans une réponse MCP, pas la taille des fichiers créés ou téléchargés. Les aperçus d'images peuvent avoir un plafond configurable (`MAX_IMAGE_BYTES`, désactivé par défaut), distinct du transfert d'artefacts.


### Explorateur Local et Cloud

Dans ChatGPT, demander « Ouvre l’explorateur de fichiers ». L’outil
`open_file_manager` affiche le sélecteur **Local / Cloud** sur le MCP principal.
Le gateway déclare les deux sources et la copie dans `register_file_manager`.
Le paquet Python `mcp-storage` fournit l’interface et ses menus.
**Local** parcourt le vrai `/workspace` via le runner. **Cloud** parcourt
le catalogue B2 de `mcp-storage`. Chaque source retrouve le dernier
dossier ouvert. La vue Local propose un aperçu texte borné et utilise les
liens temporaires d’artefacts pour le téléchargement. Cloud permet de
parcourir et de télécharger les fichiers catalogués.

Dans les détails d’un fichier local, **Copy to Cloud** copie le fichier
en arrière-plan sous le même chemin relatif. L’original reste disponible
dans le workspace. Le runner fournit la version et les octets du fichier.
Le SDK relit et vérifie l’objet B2 avant de le rendre visible dans Cloud.
Une nouvelle copie du même contenu est idempotente. Un contenu différent
au même chemin est signalé sans écrasement.
Prévoir de la place temporaire sur le volume du catalogue pour les octets
reçus et leur encodage éventuel.

Les demandes de copie sont enregistrées dans le volume du catalogue.
Sélectionner de nouveau le fichier affiche la progression et le résultat.
Après un redémarrage du gateway, une copie interrompue repart depuis le début
si la version de la source est encore disponible. À la fin, **Open Cloud
folder** ouvre le dossier de destination.

Pour activer Cloud, fournir ensemble les cinq paramètres privés
`UNIVERSAL_SANDBOX_B2_BUCKET_NAME`, `UNIVERSAL_SANDBOX_B2_REGION`,
`UNIVERSAL_SANDBOX_B2_ENDPOINT`, `UNIVERSAL_SANDBOX_B2_KEY_ID` et
`UNIVERSAL_SANDBOX_B2_APPLICATION_KEY`. L’endpoint est l’origine HTTPS
compatible S3. Utiliser une clé limitée au bucket et au préfixe
du sandbox, avec les droits de lecture et d’écriture des objets. Le
nettoyage des objets temporaires sans référence requiert aussi la
suppression des versions de ces objets. Sans configuration valide,
la vue Cloud indique qu’elle est
indisponible et le workspace reste accessible.

Le catalogue SQLite réside sur le volume Compose `cloud-catalog`, dans
`/data/storage`, avec le namespace `universal-sandbox`. Conserver ou
restaurer ce volume pour retrouver les chemins logiques. La vue Cloud
affiche les fichiers inscrits dans ce catalogue. Une installation avec un
catalogue neuf affiche un dossier vide jusqu’à la première copie vérifiée.

Après une mise à jour du gateway, actualiser la connexion du plugin
dans ChatGPT pour découvrir le nouvel outil.

## 6. Persistance et opérations

- `/workspace` : fichiers, projets, dépôts Git, modèles et résultats persistants.
- `/root` : configuration personnelle du compte root **interne au runner**.
- `/opt/sandbox-venv` : paquets Python installés par défaut.
- `/var/lib/sandbox` : métadonnées et logs des jobs.
- PostgreSQL : données d'authentification.

**Mode Docker seulement.** Un simple redémarrage du même conteneur conserve les paquets système installés. Une recréation de conteneur conserve les volumes, mais pas les changements de la couche système (paquets apt, configurations `/etc`, etc.). Pour reproduire les installations, ajoute les paquets au `runner/Dockerfile` ou conserve un script de bootstrap dans `/workspace`. Les terminaux et processus ne survivent pas au redémarrage du conteneur. Les jobs antérieurs en cours sont marqués `interrupted`. Le runtime n'est pas une sauvegarde : effectue des sauvegardes des volumes si nécessaire. **Ne lance pas `docker compose down -v`** sauf si tu veux effacer les volumes.

Les tâches `mise.toml` incluent `mise run build`, `up`, `tunnel`, `gpu`, `logs`, `status`, `test`, `down`, et `kvm`, `kvm-tunnel`, `kvm-logs`, `kvm-console`, `kvm-down`. Mise est optionnel.

## 7. Sécurité à respecter

Ce service expose un terminal root dans un conteneur ou une VM doté(e) d'Internet. Toute personne possédant un jeton OAuth valable peut exécuter du code, installer des logiciels, lire les fichiers du runner et les effacer. Traite-le comme un accès d'administration distant, pas comme une API de lecture ordinaire. N'utilise pas de clé SSH d'hôte ni de compte cloud principal dans le runner. Ne stocke pas de secrets dans les commandes journalisées. N'expose jamais le runner directement. Réserve l'authentification à ton compte, révoque les sessions Keycloak en cas de fuite, et protège les secrets de `.env`. Les tokens déjà émis restent valides jusqu'à leur expiration courte ; une rotation de `ARTIFACT_SIGNING_KEY` invalide les liens signés. Les annotations MCP indiquent les opérations destructives, mais ne sont pas un contrôle d'accès.

L'isolation Docker ne remplace pas une VM. Le runner partage le noyau de l'hôte ; il peut aussi joindre des adresses réseau accessibles depuis son bridge, y compris potentiellement le LAN et les services de l'hôte. **Si tu souhaites exécuter du code non fiable, déploie sur une VM ou un serveur dédié sans données personnelles et filtre l'accès réseau aux sous-réseaux privés, au service de métadonnées cloud et au réseau de gestion.** Cela n'empêche pas les téléchargements Internet habituels. Les répertoires de projet ne sont pas isolés entre eux. Prévois une limite de disque au niveau du stockage si plusieurs gros modèles ou rendus sont téléchargés. Le moteur n'implémente pas une politique anti-intrusion complète, un contrôle des quotas multi-tenant, ou un audit de sécurité indépendant.

## 8. Build et tests

Le gateway installe le SDK `mcp-storage` à partir d’un commit et d’une
empreinte SHA‑256 épinglés dans `gateway/requirements.txt`. L’archive inclut
l’explorateur compilé. Depuis la racine d’Universal Sandbox :

```bash
docker build gateway
```

```bash
python3 -m venv .venv
source .venv/bin/activate
pip install -r requirements-test.txt
python -m pytest -q tests
```

La suite couvre les commandes, les jobs, les fichiers, les liens signés,
le protocole MCP, la validation JWT et les tests simulés de configuration KVM.
Le test de terminal nécessite tmux. Le build du gateway et son explorateur
sont testables localement avec Docker. Valider Cloudflare, Keycloak,
Backblaze B2, le GPU et le démarrage de la VM sur l’hôte de déploiement.

Sources techniques :
- [SDK MCP Python (ligne v1)](https://py.sdk.modelcontextprotocol.io/v1/)
- [Authentification des plugins OpenAI](https://developers.openai.com/plugins/build/auth)
- [Configurer un serveur MCP personnalisé](https://developers.openai.com/api/docs/guides/custom-mcp-server)
- [Intégration Keycloak et MCP](https://www.keycloak.org/securing-apps/mcp-authz-server)
- [Import de realm Keycloak](https://www.keycloak.org/server/importExport)

- [Ubuntu Cloud Images : NoCloud et QEMU/KVM](https://ubuntu.com/docs/public-images/public-images-how-to/use-local-cloud-init-ds/)
- [Documentation QEMU](https://www.qemu.org/docs/master/system/invocation.html)
