# Universal Sandbox MCP — V3.3 (réconciliation)

**Installation neuve :** `mise run setup` depuis une copie relue du projet, en tant qu'opérateur local normal. **Installation V3.2 déjà déployée :** appliquer le patch fourni, puis `mise run reconcile` (ne pas relancer le setup complet). Le patch et la réconciliation couvrent les défauts rencontrés lors du déploiement réel : conflits de ports, permission `.env`, rôles du provisioner, répertoire Podman, JSON `null` Cloudflare, diagnostic 1010 et accès OAuth hors session.

## Mise à jour d'une installation existante

1. Sauvegarder/committer les sources suivies par Git sans les secrets. Arrêter les opérations de maintenance en cours. Relire le patch local fourni. Ne pas exécuter un patch de contrôle issu du sandbox sans revue de l'opérateur.
2. Dans le checkout d'origine, appliquer les fichiers du patch avec `apply.sh` (voir `README-PATCH.md` de l'archive). Le script sauvegarde les sources remplacées ; par défaut il refuse les modifications locales inconnues. `--sources-only` applique uniquement les fichiers. Par défaut, il enchaîne avec la migration locale ci-dessous.
3. Pour rejouer la migration :

```bash
mise run reconcile
# équivalent, depuis le checkout relu :
sudo python3 scripts/reconcile-install.py
```

La migration détecte les ports loopback des conteneurs en service et de la Factory, conserve les secrets, les domaines, les callbacks, les volumes, la VM et les tunnels existants. Elle ajoute les ports dans les fichiers `.env`, `.maintenance.env` et la configuration installée. Les modèles de realms générés sont mis à jour en conservant leurs placeholders et autres propriétés. Le script `reconcile-oauth.py` applique les rôles et scopes manquants aux deux realms **déjà importés**, avec `kcadm.sh` et analyse JSON sur l'hôte (pas de `awk` dans Keycloak). Il corrige également les rôles, scope et mapper JWT du compte `factory-provisioner`. L'opérateur peut rejouer cette partie via `mise run reconcile:oauth`. Les services Admin et Factory sont redémarrés ; les jobs de maintenance peuvent être interrompus. Aucun redémarrage de la VM, du gateway principal, des bases ou des tunnels n'est prévu. Ne lancer la migration que quand les conteneurs Keycloak et les services existants sont opérationnels.

Une sauvegarde privée de la configuration précédente est placée dans `/var/lib/universal-sandbox-backups/v3.3-*` (mode 0700, contient des secrets : ne pas partager). Ce n'est pas une sauvegarde transactionnelle des bases ou de la VM. Si une étape échoue, les volumes sont conservés ; corriger le problème puis relancer `mise run reconcile`. La migration s'arrête si les secrets principaux ou les ports configurés et les ports actifs divergent. Elle ne modifie pas les overrides systemd existants : le précédent override de `WorkingDirectory`/`PYTHONPATH` est compatible. Vérifier tout override additionnel.

Après migration, `mise run maintenance-check` vérifie la maintenance locale et publique. `mise run setup:tunnel` reste disponible si la configuration DNS ou tunnel doit être reprise. La configuration nommée est comparée aux fichiers installés avant tout redémarrage des connecteurs inchangés. Pour la connexion ChatGPT, utiliser les mêmes Client ID, secrets et comptes propriétaires, puis demander une nouvelle autorisation OAuth. Le rôle `offline_access` autorise des jetons hors session : ceux-ci sont révocables via Keycloak, restent limités au propriétaire/client et ne doivent pas être transmis dans un chat. Vérifier la connexion réelle et `tools/list` pour chaque MCP ; le diagnostic local ne valide pas à lui seul le flux authorization-code complet.

### Ports configurables

| Service | Variable setup (installation neuve) | Variable persistée | Défaut |
|---|---|---|---:|
| Gateway principal | `SETUP_MCP_PORT` | `MCP_PORT` | 18765 |
| Proxy OAuth principal | `SETUP_AUTH_PORT` | `AUTH_PORT` | 18766 |
| Factory / maintenance | `SETUP_MAINT_PORT` | `MAINT_PORT` | 18775 |
| Proxy OAuth maintenance | `SETUP_MAINT_AUTH_PORT` | `MAINT_AUTH_PORT` | 18776 |
| Keycloak maintenance local | `SETUP_MAINT_KC_PORT` | `MAINT_KC_PORT` | 8786 |

Le setup vérifie que les ports sont distincts et disponibles avant de créer une nouvelle installation. Pour une nouvelle installation, par exemple : `SETUP_MCP_PORT=28765 SETUP_AUTH_PORT=28766 mise run setup`. En migration V3.2 les ports actifs sont détectés et conservés ; ne pas changer les ports d'une installation active uniquement dans un fichier. Le changement de port après installation exige une opération planifiée sur Compose, systemd et les tunnels. Le mode, les noms de domaine et les callbacks demeurent configurables ; aucun domaine client n'est imposé dans les sources.

### Cloudflare : règle de compatibilité API (configuration externe)

`HTTP 403` avec `error code: 1010` signale généralement un refus Browser Integrity Check. Dans le Dashboard de la zone : **Rules → Configuration Rules → Create rule**. Pour une zone `example.com` et un hostname principal `sandbox.example.com`, utiliser une expression de ce type, en remplaçant les noms par ceux de votre installation :

```text
(http.host in {"sandbox.example.com" "auth-sandbox.example.com" "maintenance-sandbox.example.com" "auth-maintenance-sandbox.example.com"}) or (starts_with(http.host, "mcp-") and ends_with(http.host, ".example.com"))
```

Paramètre : **Browser Integrity Check → Off** uniquement pour ces hostnames. Conserver OAuth et les autres protections. Ne pas utiliser une règle Redirect. Cette règle est appliquée dans Cloudflare par l'opérateur, pas via le certificat Named Tunnel : aucun token d'administration Cloudflare n'est confié au MCP. Pour retrouver les quatre hostnames, consulter `.env` et `.maintenance.env` localement, sans afficher leurs secrets. Le script indique maintenant l'URL en erreur, le code 1010 et cette procédure. Un `530/1033` transitoire après démarrage peut se résoudre après reconnexion des tunnels.

Documentation : [Keycloak — offline access](https://www.keycloak.org/docs/latest/server_admin/#_offline-access), [Keycloak Admin REST API](https://www.keycloak.org/docs-api/latest/rest-api/), [Cloudflare error 1010](https://developers.cloudflare.com/support/troubleshooting/http-status-codes/cloudflare-1xxx-errors/error-1010/).

### Validation et périmètre de la reproductibilité

Les tests automatisés couvrent la génération de configuration, le setup simulé, la réconciliation des rôles et templates (idempotence avec API simulée), le refus d'un port occupé, les retours JSON `null` et les options de routage. Le transport MCP, les services Docker/Keycloak/Podman et le login OAuth réels restent à valider sur l'hôte cible. Les images et dépendances amont ne sont pas toutes verrouillées par digest/version exacte : reproductibilité de configuration et migration, pas un build binaire bit à bit. Aucun plafond de ressources ni nouvelle permission sur l'hôte n'est introduit par ce correctif. Les plafonds et règles d'isolation de la V3.2 restent en place. 

---

## Documentation générale V3 (conservée et actualisée)

### Architecture et utilisation

Cette version conserve les outils et modes Docker / GPU / KVM de la V2 (voir `README-v2.md`) et ajoute un **second MCP indépendant** capable d'administrer la stack principale et de construire, tester, publier et redéployer des MCP enfants. La V3 contient 16 outils de maintenance/fabrique en plus des outils du sandbox principal. Les endpoints enfants sont stables et protégés par OAuth.

## Architecture

```text
ChatGPT — OAuth — https://sandbox.example.com/mcp (V2)
              |       └── runner Docker/GPU ou VM KVM
              |
              └── https://maintenance.example.com/mcp (V3)
                     ├── superviseur local via socket Unix (actions fixes)
                     │      └── stack principale Docker Compose + snapshots KVM
                     ├── fabrique Podman rootless (utilisateur sandbox-deploy)
                     │      ├── build depuis ZIP de sources, jobs, tests MCP
                     │      └── conteneurs enfants, réseaux dédiés, ports loopback
                     ├── proxy OAuth par nom de domaine et révision
                     └── Keycloak + PostgreSQL indépendants de la V2

Cloudflare Tunnel (séparé) : maintenance.example.com, auth-maintenance.example.com,
*.example.com -> routeur V3 (noms autorisés : mcp-<nom>.example.com).
```

La fabrique n'exécute pas de commandes root sur l'hôte et ne monte ni le socket Docker hôte, ni un dossier personnel, ni les identifiants OAuth ou Cloudflare dans les enfants. Le superviseur root est local uniquement, sur socket Unix protégé, avec une liste d'opérations stricte. Installer de préférence sur une **machine Linux ou VM dédiée** : le conteneur rootless réduit les privilèges mais ne remplace pas une VM comme frontière de sécurité. Les builds et les enfants ont Internet ; aucun filtrage complet des réseaux privés/LAN n'est installé. Ne pas fournir du code non fiable à un hôte contenant des secrets ou des services sensibles.

## 1. Prérequis et installation

Linux avec systemd, Docker Engine + Compose v2 (>=2.24.4 pour KVM), Python 3, Podman rootless, user namespaces, `uidmap`, `slirp4netns`, `fuse-overlayfs`, cgroups v2, accès Internet. `cloudflared` sur l'hôte, ou profil tunnel dédié. Pour KVM, `/dev/kvm` côté hôte. Les ports loopback configurés doivent être disponibles (voir les variables V3.3 ci-dessus).

**Migration V2** : extraire dans un nouveau dossier, y recopier `.env` et `deploy/realm.generated.json` de la V2 (ne pas les envoyer à ChatGPT). Ne pas supprimer les volumes existants ; le nom de projet Compose `universal-sandbox` ne change pas. Si première installation, lancer `python3 scripts/setup.py --mcp-host sandbox.example.com --auth-host auth-sandbox.example.com` et déployer la stack principale (voir `README-v2.md`).

Depuis le dossier V3 **après revue du code** :

```bash
sudo bash scripts/install-maintenance.sh \
  --stack-mode kvm \
  --maintenance-host maintenance.example.com \
  --auth-host auth-maintenance.example.com \
  --factory-zone example.com
```

Remplacer `example.com` par votre zone DNS Cloudflare. `--stack-mode docker|gpu|kvm` doit correspondre au mode principal déjà déployé. Ajouter `--main-tunnel` si le tunnel V2 est géré via le profil Compose `tunnel`. `--callback` permet d'utiliser l'URI OAuth exacte affichée dans ChatGPT. Le script crée un compte `sandbox-deploy` sans sudo/groupe Docker, copie **le checkout approuvé** dans `/opt/universal-sandbox/control`, installe les deux services systemd et démarre la stack d'identité indépendante. Il n'écrase pas une installation de contrôle existante. En cas d'échec partiel d'installation, inspecter les services et `/opt/universal-sandbox/control` avant de reprendre manuellement ; ne pas effacer de volumes contenant des données.

### Installation unifiée avec mise (Named Tunnel)

Prérequis : Linux avec systemd, Docker Engine et Compose v2, Python 3, mise, un compte opérateur avec sudo et un domaine dont la zone DNS est gérée par Cloudflare. Lancez comme **votre utilisateur normal**, pas `sudo mise`, depuis le checkout relu :

```bash
mise run setup
```

Le mode Cloudflare interactif par défaut est `named`. Le script demande le mode Docker/GPU/KVM et le hostname principal, par exemple `sandbox.example.com`. Il déduit les autres noms (`auth-sandbox.example.com`, `maintenance-sandbox.example.com`, `auth-maintenance-sandbox.example.com`), affiche ces quatre noms et demande si vous autorisez le wildcard `*.example.com` destiné aux MCP enfants. Répondez `1` au wildcard pour la publication automatique des enfants ; répondez `0` pour conserver le contrôle DNS individuel. Le wildcard affecte les sous-domaines non couverts par des enregistrements explicites : choisissez une zone dédiée si nécessaire. Les noms doivent appartenir à la même zone dans le mode automatique. Les exemples supposent des sous-domaines de premier niveau pour les certificats HTTPS standards.

Si `cloudflared` manque, le script propose d'installer le paquet via APT sur Debian/Ubuntu, depuis un dépôt configuré ou le dépôt officiel Cloudflare. Sur les autres distributions, installez préalablement `cloudflared` sur l'hôte. Un binaire dans un répertoire privé de l'utilisateur peut ne pas être accessible au service systemd isolé : utilisez de préférence le paquet système.

Le script exécute ensuite `cloudflared tunnel login`. Votre navigateur ouvre la page d'autorisation Cloudflare ; à défaut, copiez l'URL affichée dans le terminal. Connectez-vous et sélectionnez la zone. Si votre utilisateur dispose déjà d'un `~/.cloudflared/cert.pem`, ce certificat est réutilisé et l'étape navigateur est ignorée. Si le certificat est obsolète ou associé à un autre compte, relancez une autorisation avec un certificat approprié avant le setup. Ne transmettez jamais ce certificat dans ChatGPT. Aucun token Cloudflare n'est à saisir.

Le setup crée la configuration OAuth principale et conserve les secrets existants lors d'une migration V2, démarre la stack principale, installe le superviseur et la Factory, contrôle la disponibilité locale et active le watchdog. Il crée ensuite deux Named Tunnels indépendants (principal et maintenance), ajoute les CNAME avec `cloudflared tunnel route dns`, installe deux instances systemd et vérifie les URL publiques, les métadonnées OAuth, les challenges 401 et, si demandé, le wildcard. Il n'écrase pas un enregistrement DNS préexistant : un conflit est signalé, pas ignoré. Une erreur peut laisser des tunnels, des entrées DNS et des services locaux déjà créés ; n'effacez pas les volumes pour reprendre l'installation.

Le certificat d'administration Cloudflare reste dans le répertoire de l'opérateur. Seules les informations d'exécution propres à chaque tunnel sont copiées vers `/etc/universal-sandbox/tunnels/`, protégées par les permissions du système et chargées par systemd. Le MCP et les conteneurs enfants n'y ont pas accès par défaut. Les services `universal-sandbox-tunnel@primary.service` et `universal-sandbox-tunnel@maintenance.service` sont activés au démarrage et redémarrent en cas de panne. Ils restent sur le même hôte : une panne de l'hôte ou de Cloudflare peut affecter les deux.

Pour une V3.1 déjà installée, ou pour reprendre la configuration DNS après une erreur publique sans réinstaller les services, conservez `.env` et les données, puis utilisez depuis ce checkout :

```bash
mise run setup:tunnel
```

La commande lit les hostnames déjà configurés (elle ne change pas les noms OAuth) et conserve le wildcard précédemment configuré comme choix par défaut. Le certificat peut être réutilisé. Si vous désactivez un wildcard existant, retirez aussi explicitement son CNAME dans Cloudflare si vous ne voulez plus le routage DNS correspondant. Le setup ne supprime pas de DNS existants.

Pour une nouvelle installation non interactive avec un certificat Cloudflare **déjà autorisé** dans le compte opérateur :

```bash
SETUP_MODE=kvm \
SETUP_TUNNEL_MODE=named \
SETUP_MCP_HOST=sandbox.example.com \
SETUP_TUNNEL_WILDCARD=1 \
mise run setup
```

`SETUP_AUTH_HOST`, `SETUP_MAINT_HOST`, `SETUP_MAINT_AUTH_HOST` et `SETUP_FACTORY_ZONE` permettent de remplacer les noms déduits. `SETUP_INSTALL_CLOUDFLARED=1` autorise l'installation APT non interactive si le binaire manque. `SETUP_WATCHDOG=0` désactive le watchdog. En mode non interactif, l'absence de `SETUP_TUNNEL_MODE` conserve par compatibilité le mode manuel. `SETUP_TUNNEL_MODE=manual` permet de réutiliser un tunnel existant ; `SETUP_MAIN_TUNNEL=1` reste disponible uniquement en mode manuel avec `TUNNEL_TOKEN` préconfiguré. Les plafonds de ressources V3.1 sont inchangés.

`bash scripts/setup-all.sh --help` affiche les options. Les tâches `setup` et `setup:tunnel` utilisent `raw = true` pour accéder au terminal. Les tests de provisioning Cloudflare sont simulés ; la connexion effective au compte Cloudflare, la création DNS, l'installation APT, systemd et la disponibilité publique doivent être vérifiées sur l'hôte. La connexion initiale à ChatGPT reste manuelle. L'authentification OAuth des MCP reste obligatoire.

## 2. Tunnel Cloudflare indépendant : configuration manuelle (option alternative)

Créer un tunnel séparé pour éviter qu'une panne du tunnel V2 ne rende la maintenance inaccessible. Configurer les routes vers **cloudflared exécuté sur l'hôte** :

| Hostname public | Service local |
|---|---|
| `maintenance.example.com` | `http://127.0.0.1:18775` |
| `auth-maintenance.example.com` | `http://127.0.0.1:18776` |
| `*.example.com` | `http://127.0.0.1:18775` |

Le wildcard ne remplace pas les entrées DNS explicites existantes. Utiliser une zone dédiée si vous ne souhaitez pas d'un wildcard sur la zone principale. Les règles exactes doivent précéder le wildcard, et celui-ci doit disposer d'un certificat HTTPS valide. Créer le CNAME proxifié `*` vers `<ID-TUNNEL>.cfargotunnel.com` s'il n'est pas créé automatiquement. Les noms enfants sont de premier niveau (`mcp-foo.example.com`), ce qui évite les certificats imbriqués du type `*.apps.example.com`. L'origine doit conserver le Host public, et les routes `/mcp` ne doivent pas être mises en cache. Ne pas mettre Cloudflare Access interactif devant ces routes OAuth MCP.

Pour le tunnel géré depuis Cloudflare, lancer `cloudflared` sur l'hôte en tant que service dédié. Sinon, remplir `MAINT_TUNNEL_TOKEN` dans `/opt/universal-sandbox/control/.maintenance.env` et utiliser :

```bash
cd /opt/universal-sandbox/control
sudo docker compose --env-file .maintenance.env -f compose.maintenance-auth.yml --profile tunnel up -d
```

**Aucun jeton d'administration Cloudflare n'est nécessaire dans le MCP** : le tunnel wildcard est configuré une fois par l'opérateur. Chaque nouveau nom est routé automatiquement par le registre local après validation. Si votre DNS/TLS ou tunnel n'est pas prêt, une URL calculée n'implique pas que la publication soit réellement joignable depuis Internet.

Documentation : https://developers.cloudflare.com/tunnel/features/locally-managed-tunnels/configuration-file/ ; https://developers.cloudflare.com/dns/manage-dns-records/reference/wildcard-dns-records/

## 3. Connexion du MCP de maintenance

Dans les plugins ChatGPT, ajouter un serveur MCP personnalisé (Streamable HTTP) à `https://maintenance.example.com/mcp`, OAuth, client `maintenance-chatgpt`. Les valeurs `MAINT_OIDC_CLIENT_SECRET` et `MAINT_OWNER_PASSWORD` sont dans le fichier root-only `/opt/universal-sandbox/control/.maintenance.env`. Utilisateur `maintenance-owner`. Ne jamais copier ces secrets dans une conversation. Les droits d'accès aux outils d'écriture dépendent des autorisations ChatGPT / workspace.

Vérifier après démarrage de Keycloak :

```bash
sudo python3 scripts/check-maintenance.py --public
sudo systemctl status universal-sandbox-admin universal-sandbox-factory
sudo journalctl -u universal-sandbox-factory -n 100
```

Le compte de service Keycloak `factory-provisioner` dans le realm `maintenance` doit avoir `realm-management` → `manage-clients` et `view-clients`. L'import du realm V3 contient ces rôles. Si `check-maintenance.py` indique qu'ils manquent après import, lancer `mise run reconcile:oauth` puis `mise run maintenance-check`. Le script utilise le CLI Keycloak dans son conteneur et ne publie pas l'administration. Le compte admin n'est pas publié sur l'URL publique. Ne pas utiliser de compte master-admin dans les enfants.

## 4. Construire et publier un nouveau MCP depuis ChatGPT

Le MCP principal écrit le code dans `/workspace`. Toute stack capable de produire une image OCI (Python, Node, Java, Go, Rust...) fonctionne si son `Dockerfile` est à la racine du ZIP, son serveur écoute sur `0.0.0.0:<port>` et expose MCP Streamable HTTP à `/mcp`. Le gateway assure l'OAuth externe ; le backend reste privé, ne nécessite pas de jeton OAuth en interne et ne reçoit pas les tokens du client.

1. Créer le projet, par exemple en prenant `maintenance/template/` comme modèle. Le modèle Python expose `ping` et les outils de fichiers de [mcp-storage](https://github.com/mathias8dev/mcp-storage). Inclure son `requirements.txt` dans le ZIP.
2. Dans le sandbox principal : `cd /workspace/mon-mcp && zip -r /workspace/mon-mcp.zip . -x '.git/*' '.env' '.env.*' '__pycache__/*'`. Ne pas inclure de secrets.
3. Appeler `prepare_mcp_upload(name="mon-mcp")` du MCP de maintenance. Il retourne `upload_id` et une URL PUT à usage unique, valide 15 minutes. Transférer directement le fichier depuis le sandbox principal :

```bash
curl --fail-with-body --upload-file /workspace/mon-mcp.zip 'URL_PUT_RETOURNEE'
```

4. Appeler `deploy_mcp(name="mon-mcp", upload_id_value="ID_RETOURNE", container_port=8000, persistent_data=true)` ; suivre `job_status(job_id=...)`. Le build peut durer et continue côté serveur même si la requête MCP se termine.
5. En cas de succès, le résultat fournit `https://mcp-mon-mcp.example.com/mcp` et le client OAuth `factory-mon-mcp`. Le résultat `public_check.verified` indique si le superviseur a effectivement vérifié DNS/TLS, métadonnées et challenge OAuth via l'URL publique ; sinon, diagnostiquer le tunnel. Le proxy a testé `initialize`, `notifications/initialized` et `tools/list` du nouveau conteneur et créé son client OAuth (PKCE S256, audience exacte du MCP). Les secrets du client sont récupérables par l'opérateur local seulement :

```bash
sudo cat /var/lib/universal-sandbox-factory/credentials/mon-mcp.json
```

Ajouter ce nouveau MCP dans les plugins ChatGPT avec ses propres identifiants OAuth et le compte `maintenance-owner`. La V3 ne tente pas de modifier automatiquement les plugins ou permissions de ChatGPT. Une fois le plugin connecté, les outils de ce serveur enfant peuvent être utilisés directement.

6. Pour redéployer, refaire les étapes 1–4 avec le **même nom**. Le nouveau conteneur est construit et testé avant la bascule. L'URL et le client OAuth restent identiques. `rollback_mcp` réactive la dernière révision réussie. En mode sans volume persistant, les requêtes en cours ou sessions stateful peuvent tout de même être interrompues à la bascule.

### Stockage du modèle Python

Le modèle conserve le catalogue SQLite et les fichiers dans `/data/storage`. Utiliser `persistent_data=true` dès le premier déploiement et conserver ce réglage aux mises à jour. Sans volume, la suppression du conteneur supprime aussi son catalogue local, même si les objets sont sur B2. Le modèle fonctionne sans serveur de stockage supplémentaire. Les applications existantes ne changent pas avant leur intégration et leur redéploiement explicites.

Les utilisateurs autorisés à utiliser ce MCP partagent le même espace et peuvent y supprimer des fichiers. Pour un accès en lecture seule, limiter `TOOL_PERMISSIONS` à `Permission.READ`. Les outils conservent le périmètre OAuth `factory:use`. Choisir un espace distinct par application. Le nom par défaut est la première composante de `PUBLIC_HOST`, par exemple `mcp-mon-mcp`. Garder ce nom stable ou définir `MCP_STORAGE_NAMESPACE` avant la première écriture.

Les outils du modèle portent le préfixe `storage_`. La version du SDK est épinglée à un commit et à son empreinte SHA-256 dans `maintenance/template/requirements.txt`. Voir le [catalogue des actions](https://github.com/mathias8dev/mcp-storage#tool-catalog). Les groupes activés par défaut sont `files,transfers,sharing,versioning`. Pour les remplacer, définir `MCP_STORAGE_FEATURES` avec une liste séparée par des virgules. On peut notamment y ajouter `directories` ou `lifecycle`. Les outils dépendent aussi du fournisseur et des permissions. L’administration, la purge de la corbeille et les sauvegardes Restic restent réservées à l’opérateur. Les imports depuis des URL sont désactivés dans le modèle.

| Paramètre de l’environnement privé | Effet |
| --- | --- |
| `MCP_STORAGE_B2_BUCKET_NAME`, `MCP_STORAGE_B2_REGION`, `MCP_STORAGE_B2_ENDPOINT`, `MCP_STORAGE_B2_KEY_ID`, `MCP_STORAGE_B2_APPLICATION_KEY` | Laisser les cinq valeurs vides pour un stockage local ou les fournir ensemble pour un bucket B2 privé. Limiter les clés à cet espace et prévoir la suppression des versions. |
| `MCP_STORAGE_HYBRID=1` | Conserver les nouvelles productions sur disque avec B2 disponible pour `storage_offload_file`. Le transfert est vérifié avant libération locale. Sans ce réglage, un nouvel espace configuré avec B2 écrit directement dans le bucket. |
| `MCP_STORAGE_CACHE_BYTES` | Limite du cache local facultatif, désactivé par défaut. |
| `MCP_STORAGE_QUOTA_BYTES` | Plafond initial persistant des originaux distincts, versions et corbeille incluses, avec réservation des transferts en cours. Prévoir aussi de l’espace temporaire. |
| `MCP_STORAGE_RETENTION_DAYS` | Durée facultative avant purge des anciennes versions et de la corbeille. Par défaut, elles restent disponibles sans limite de temps. |
| `MCP_STORAGE_DATABASE_URL` | Catalogue PostgreSQL partagé à configurer dès l’initialisation pour plusieurs instances. Les originaux locaux exigent aussi un disque partagé. |

Ne jamais placer de secrets dans le ZIP. Les productions volumineuses peuvent passer directement par `storage.save(chemin, fichier_binaire)` dans le code applicatif. Par MCP, ouvrir un transfert avec `storage_prepare_upload`, envoyer les morceaux avec `storage_upload_part`, puis appeler `storage_complete_upload`. Pour reprendre dans les 24 heures, consulter `storage_transfer_status`. Avec B2, `direct=true` et `storage_sign_upload_part` permettent aussi des PUT signés. Les liens de partage, y compris pour les objets compressés, utilisent une copie temporaire révocable.

Le processus du modèle exécute un nettoyage au démarrage puis toutes les cinq minutes avec une autorisation séparée. Archiver un nom le masque de la liste active. La corbeille conserve ses octets et son historique. La suppression définitive retire cet historique. Le nettoyage efface les objets physiques une heure après la disparition de leur dernière référence. Pour des sauvegardes indépendantes, prévoir un dépôt Restic et une tâche opérateur selon le [guide des opérations](https://github.com/mathias8dev/mcp-storage#capacity-and-recovery). La première ouverture d’un ancien catalogue migre son schéma. Sauvegarder catalogue et objets avant toute mise à niveau.

#### Sauvegardes automatiques pour un nouveau MCP

Le modèle épingle `mcp-storage 0.4.0` à un commit et à son empreinte SHA‑256.
Conserver ce verrou dans le `requirements.txt` du nouveau MCP pour disposer
du planificateur et des tests de restauration.

Initialiser un dépôt Restic distinct et fournir `RESTIC_REPOSITORY` et ses
identifiants dans l’environnement privé du nouveau MCP. Déployer avec
`persistent_data=true` pour retrouver le résultat et l’échéance après un
redémarrage. L’application lance le processus de sauvegarde quand
`MCP_STORAGE_BACKUP_INTERVAL_SECONDS` est défini.

| Paramètre privé | Effet |
| --- | --- |
| `MCP_STORAGE_BACKUP_INTERVAL_SECONDS` | Active la tâche et définit l’intervalle entre deux sauvegardes réussies. |
| `MCP_STORAGE_BACKUP_KEEP_LAST` | Nombre de points de restauration à garder. Utiliser `1` pour le dernier état. Sans valeur, la rétention relève du dépôt. |
| `MCP_STORAGE_BACKUP_VERIFY_INTERVAL_SECONDS` | Restaure un snapshot dans un catalogue jetable au premier passage, puis selon cet intervalle. |
| `MCP_STORAGE_BACKUP_PRUNE_INTERVAL_SECONDS` | Cadence facultative du nettoyage des packs du dépôt. Affecter ce travail à un seul processus planifié par dépôt. |
| `MCP_STORAGE_BACKUP_WORK_DIR` | Répertoire privé de travail, éventuellement monté sur un disque dédié. Par défaut, `/data/storage`. |
| `MCP_STORAGE_BACKUP_CACHE_BYTES`, `MCP_STORAGE_BACKUP_MAX_STAGE_BYTES` | Budget du cache persistant et plafond des octets originaux préparés par snapshot. |
| `MCP_STORAGE_BACKUP_RETRY_SECONDS`, `MCP_STORAGE_BACKUP_RESTIC_TIMEOUT_SECONDS` | Délai de reprise après échec et délai maximal par commande Restic. |

Le journal du conteneur signale les sauvegardes et erreurs. L’opérateur peut
vérifier le dernier résultat avec `python /app/app.py backup-status` dans le
conteneur, ou évaluer l’échéance immédiatement avec `python /app/app.py backup`.
Quand les tests sont activés, la rétention vérifie un nouveau point avant de
supprimer le dernier snapshot testé. En cas d’échec, la reprise reteste le même
snapshot. Prévoir une sauvegarde distincte pour les fichiers
de travail hors catalogue et les bases métier du MCP.

**Données persistantes optionnelles** : `deploy_mcp(..., persistent_data=true)` monte un volume dédié au nom de l'application sur `/data`. L'ancienne version est arrêtée avant le démarrage de la candidate pour éviter les écritures concurrentes ; il y a donc une interruption. Le rollback concerne l'image et le routage, pas les migrations de schéma ni les données. Prévoir des sauvegardes applicatives. Les paramètres privés peuvent être placés par l'opérateur dans `/var/lib/universal-sandbox-factory/runtime-env/<nom>.env`, propriétaire `sandbox-deploy`, permissions `0600`. Ils sont passés seulement au conteneur de ce nom, pas à l'étape de build ; le code applicatif a accès à ses propres secrets, ne les journalisez pas.

## 5. Outils de maintenance V3

| Outil | Fonction |
|---|---|
| `infrastructure_status` | État, mode, images, snapshots |
| `infrastructure_logs` | Logs bornés des services principaux |
| `restart_service` | Redémarrage d'un service géré |
| `repair_infrastructure` | Réparation explicite runner/gateway en panne |
| `rebuild_service` | Reconstruction depuis le checkout approuvé ; test de santé et rollback d'image |
| `create_kvm_snapshot` | Sauvegarde QCOW2 hors ligne ; arrêt/redémarrage VM |
| `restore_kvm_snapshot` | Restauration hors ligne avec sauvegarde préalable du disque actuel |
| `resize_kvm` | Configuration CPU/RAM/disque, disque extensible seulement |
| `prepare_mcp_upload` | URL PUT temporaire pour les sources |
| `deploy_mcp` | Build, probe, provision OAuth, bascule de révision |
| `list_mcps` | Registre des MCP, URLs et révisions |
| `mcp_logs` | Logs de l'enfant actif |
| `rollback_mcp` | Réactiver la révision précédente |
| `stop_mcp` | Dépublier et arrêter, sans supprimer les données |
| `start_mcp` | Démarrer, tester, republier |
| `job_status` | Suivi de jobs, logs paginés |

Le watchdog optionnel redémarre runner/gateway **en cours d'exécution** après trois détections consécutives d'échec de santé, avec dix minutes de cooldown. Il ne modifie aucun code et ne redémarre pas les services volontairement arrêtés. Les enfants publiés sont contrôlés toutes les deux minutes : si leur conteneur est arrêté, la fabrique tente de le relancer et de le tester ; pas de redéploiement autonome de code.

```bash
sudo systemctl enable --now universal-sandbox-watchdog.timer
sudo systemctl disable --now universal-sandbox-watchdog.timer  # désactiver
```

Les snapshots KVM sont des copies QCOW2 indépendantes dans `/var/lib/universal-sandbox-backups` avec arrêt du runner avant copie. Ils nécessitent de l'espace disque et interrompent les jobs. Si la VM ne s'arrête pas proprement et doit être tuée, le snapshot peut être crash-consistent, pas application-consistent. Les sauvegardes/restaurations de volumes Docker et de bases de données applicatives sont à prévoir séparément.

## 6. Évolution du système de contrôle

Le sandbox peut produire un patch ou une nouvelle version du code de la V3. Les sources **de la couche de contrôle elle-même** restent propriété de l'opérateur root ; ne jamais synchroniser automatiquement du code produit par le runner vers le superviseur root, ni faire exécuter au superviseur un Dockerfile ou Compose fourni sans revue. Pour une évolution de `runner/` ou `gateway/`, l'opérateur relit et copie les fichiers approuvés dans `/opt/universal-sandbox/control/` (ne pas remplacer `.env`, les volumes ou les fichiers d'identité). Ensuite `rebuild_service("runner")` ou `rebuild_service("gateway")` peut reconstruire et tester avec retour à l'image précédente si le test échoue. Les mises à jour du service de maintenance, du superviseur root et de Keycloak nécessitent une intervention locale approuvée ; ce sont les canaux de secours. Le test de santé d'un rebuild principal n'est pas une validation complète du protocole MCP ni de la compatibilité des données.

## 7. Paramètres et limites

Les plafonds V2 restent désactivables. Les **enfants** ne reçoivent par défaut aucun plafond individuel CPU, RAM ou PID. Des plafonds explicites restent configurables dans `/etc/universal-sandbox/factory.env` (`FACTORY_MEMORY`, `FACTORY_CPUS`, `FACTORY_PIDS` ; `0` désactive le plafond correspondant). Voir [les mesures et la politique de ressources](README-FACTORY-RESOURCES.md). Les archives sont limitées par défaut à 512 Mio upload, 2 Gio décompressés et 100 000 entrées (`FACTORY_MAX_UPLOAD`, `FACTORY_MAX_EXPANDED`, `FACTORY_MAX_FILES`, `0` désactive le plafond concerné). Ces garde-fous protègent le disque et les ressources partagées. Les builds peuvent consommer davantage de ressources que les limites d'exécution des enfants : prévoir un hôte dédié. Redémarrer `universal-sandbox-factory` après modification de la configuration ; elle s'applique aux nouveaux déploiements. Les limites de Cloudflare et du client MCP restent externes à la V3. Cloudflare peut refuser un gros upload avant que le serveur ne le reçoive ; dans ce cas, utiliser des petits archives de sources et télécharger les dépendances lors du build, ou un canal de transfert local approprié. Ne jamais rendre les ports enfants accessibles publiquement sans le gateway OAuth.

Les versions précédentes sont conservées sur disque (une révision de rollback par app), les images et conteneurs abandonnés lors d'un crash du superviseur peuvent nécessiter un nettoyage local. Ne pas utiliser `podman system prune -a --volumes` sans vérifier les révisions et volumes à conserver. Pas de suppression automatique des données ni de modification automatique des DNS hors wildcard. Les deux modes d'exécution principaux restent Docker/GPU ou KVM ; la fabrique V3 utilise Podman rootless sur l'hôte Linux du superviseur, pas Docker dans la VM principale. Pour une isolation matérielle supplémentaire, déployer l'ensemble du plan de contrôle V3 sur une VM Linux dédiée disposant des ressources nécessaires.

## 8. Validation et limites connues

```bash
python -m pip install -r requirements-test.txt
python -m pytest -q tests
```

Au moment de la livraison : **38 tests réussis, 2 ignorés**. Tests unitaires et simulations (moteur V2, archive sécurisée, registre, build/redeploy/rollback via moteur simulé, configuration OAuth, jobs, allowlist). Le sandbox de livraison n'a pas Docker, Podman, QEMU, tmux ou le SDK MCP installé. Pas de validation réelle du build OCI, des conteneurs, du provisionnement Keycloak, du transport Streamable HTTP de bout en bout, de KVM ni du tunnel. Exécuter `scripts/check-maintenance.py`, puis déployer le modèle `maintenance/template` comme test de bout en bout sur l'hôte. Vérifier également l'URL publique avec le véritable client ChatGPT et les droits des outils. Le provisionnement de clients Keycloak est testé au niveau configuration mais dépend de l'import correct des rôles du compte de service ; voir section 3.

Références : https://developers.openai.com/api/docs/guides/custom-mcp-server ; https://developers.openai.com/plugins/build/auth ; https://docs.podman.io/en/latest/markdown/podman-create.1.html

## Validation d’intégration réelle

Voir [README-INTEGRATION.md](README-INTEGRATION.md). `mise run verify:e2e` valide les deux MCP déployés avec de vrais jetons OAuth, les schémas des outils et des appels de test sûrs. La compatibilité et les permissions ChatGPT doivent être vérifiées séparément.

## Audit de la V3.3 et correction du scope Subject

Voir [README-AUDIT.md](README-AUDIT.md) pour les constats et les critères de réception, puis [README-SUBJECT.md](README-SUBJECT.md) pour le correctif qui remplace la dépendance au scope `basic` par un mapper Subject propre à chaque client. Un contrôle HTTP ou un test simulé ne constitue pas une validation complète.

## GPU partagé des MCP enfants (CDI)

Voir [README-FACTORY-GPU.md](README-FACTORY-GPU.md) pour activer le GPU NVIDIA partagé avec `mise run setup:gpu`, indépendamment du mode KVM/Docker du runner principal.

## MCP Registry and Gateway

See [README-FACTORY-REGISTRY.md](README-FACTORY-REGISTRY.md) for dynamic discovery, delegated invocation, permissions, external registration and verification.

### Factory rootless networking

See [network verification and migration](README-FACTORY-NETWORK.md). New children use an independent rootless user-mode network.

### Résilience de la Factory

Voir [README-FACTORY-RESILIENCE.md](README-FACTORY-RESILIENCE.md) pour les volumes persistants, la reprise de transaction et le test réel `mise run verify:factory-storage`.

Délégation cgroup rootless et vérification réelle du runtime : [README-FACTORY-CGROUPS.md](README-FACTORY-CGROUPS.md).

### Factory source backups

See [Factory source archives and OCI image exports](README-FACTORY-SOURCES.md).
