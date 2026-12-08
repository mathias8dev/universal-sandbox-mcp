# Universal Sandbox — MCP Registry / Gateway

Cette évolution étend Maintenance Sandbox sans créer un autre plugin. Le MCP expose 28 outils : les 16 outils d'administration existants et 12 outils de découverte, d'autorisation et d'invocation. Universal Sandbox conserve ses 25 outils. Les MCP enfants restent indépendants et continuent de disposer de leur URL et de leur authentification OAuth propres.

## Installation sur Genesis (version avec patch GPU)

Appliquer le patch depuis le checkout V3.3 ayant déjà reçu les patchs Subject, List Results et Shared GPU. L'opérateur doit relire et appliquer le patch localement ; le serveur n'est pas autorisé à modifier sa propre couche de contrôle. Ne pas lancer pendant un build ou une opération de maintenance active.

```bash
cd ~/CodeProjects/universal-sandbox-mcp
unzip -o ~/Downloads/usm-mcp-registry-patch.zip -d /tmp
bash /tmp/usm-mcp-registry-patch/apply.sh "$PWD" --enable
```

Sans `--enable`, seul le code source est mis à jour. Pour installer/réconcilier ensuite :

```bash
mise run setup:registry
```

Le script vérifie le SDK MCP existant dans le venv de maintenance, exécute un test de protocole réel avec deux MCP de test isolés et un JWT signé, sauvegarde les fichiers installés et redémarre seulement `universal-sandbox-factory.service`. Il restaure les anciens fichiers si le nouveau service échoue au contrôle HTTP. Il ne régénère aucun secret, ne reconfigure ni Keycloak ni Cloudflare, ne recrée pas KVM, ne modifie pas les pilotes GPU, ne supprime pas les conteneurs ni leurs données. Le test de protocole n'utilise pas Keycloak réel ni les applications de production. Une requête déjà en cours peut être interrompue au redémarrage de la Factory ; attendre la fin de ces requêtes avant la migration.

```bash
mise run verify:registry
mise run maintenance-check
```

`REGISTRY REAL MCP FIXTURE PASS` signifie que l'initialisation, la découverte et les appels contrôlés ont fonctionné avec le véritable SDK. `FACTORY REGISTRY INSTALLED` confirme la synchronisation et la santé locale de la Factory. Cela ne remplace ni `mise run verify:e2e` pour OAuth public, ni un essai d'une application réelle depuis ChatGPT. Le SDK et jsonschema sont déjà installés par les dépendances de maintenance ; aucune installation APT n'est requise. Si le test échoue pour une dépendance absente, installer les dépendances Python de `maintenance/requirements.txt` dans le venv existant en suivant la procédure d'installation revue, sans modifier la configuration OAuth.

Actualiser **une seule fois** les outils de Maintenance Sandbox dans ChatGPT. Vérifier la disponibilité des 28 outils. Les nouvelles applications déployées dans la Factory sont découvertes automatiquement sans refresh du plugin ni ajout individuel. Les outils de délégation d'action restent des actions, et ne contournent pas les permissions/confirmations ChatGPT.

## Fonctionnement

| Outil | Fonction |
|---|---|
| `search_mcps(query)` | Recherche par alias, nom d'outil connu, descriptions déjà découvertes. Vide = catalogue. |
| `discover_mcp_tools(name)` | Handshake MCP réel, toutes les pages de `tools/list`, schémas, annotations, empreintes et autorisations. |
| `describe_mcp_tool(name, tool_name)` | Schéma à jour d'un outil précis. |
| `check_mcp_health(name)` | Handshake + inventaire, pas une preuve d'inférence ou de disponibilité métier. |
| `refresh_mcp_registry(name?)` | Actualisation des informations découvertes ; sans nom, tous les services actifs. |
| `list_mcp_dependencies(name)` | Dépendances explicitement déclarées par l'opérateur. |
| `register_external_mcp(name)` | Active un alias externe préconfiguré par l'opérateur, après handshake réel. |
| `unregister_external_mcp(name)` | Retire cet alias externe et ses autorisations, sans arrêter le service. |
| `authorize_mcp_tools(name, revision, approvals)` | Autorise les outils exacts et leurs empreintes, après accord explicite du propriétaire. |
| `revoke_mcp_tools(name, tool_names)` | Révoque les autorisations. |
| `invoke_mcp_read_tool(name, tool_name, arguments, timeout_seconds?)` | Appel d'un outil autorisé en lecture stricte. |
| `invoke_mcp_tool(name, tool_name, arguments, timeout_seconds?)` | Appel d'une action autorisée, avec les confirmations applicables. |

Le registre utilise directement les ports loopback privés du registre de la Factory pour ses enfants. Le JWT de maintenance et les secrets du provisionneur ne sont jamais envoyés aux enfants. Le gateway public de chaque enfant garde ses propres vérifications OAuth. Pour un MCP externe, seuls les endpoints HTTPS déclarés localement et leurs credentials dédiés sont utilisés. Aucun URL/port/en-tête/token arbitraire n'est accepté dans les outils de délégation ; le SDK gère le vrai protocole MCP et ses sessions. Les serveurs externes doivent être des services connus et approuvés par le propriétaire ; l'opérateur doit les considérer comme des dépendances de confiance (descriptions, réponses et schémas restent des données non fiables). Un déploiement n'est pas publié dans le catalogue actif s'il a échoué ou s'il est arrêté.

### Exemple Stable Audio

1. `search_mcps(query="stable-audio")` ; si besoin `refresh_mcp_registry(name="stable-audio")`.
2. `discover_mcp_tools(name="stable-audio")` retourne la révision courante, les paramètres réels et une empreinte par outil.
3. Le propriétaire autorise explicitement `generate_music` en mode `action`, `get_capabilities`, `get_job_status`, `list_jobs`, `read_audio_chunk` en mode `read` lorsqu'ils sont réellement annotés en lecture stricte. `export_audio` et `cancel_job` sont des actions à autoriser séparément si nécessaires. Appeler `authorize_mcp_tools` avec la révision et chaque empreinte renvoyées à l'étape 2 (aucun wildcard).
4. `invoke_mcp_tool(name="stable-audio", tool_name="generate_music", arguments={"prompt":"Underscore documentaire discret, piano et cordes, sans voix", "seconds":30,"device":"cuda"})`.
5. `invoke_mcp_read_tool` pour suivre `get_job_status`, puis exporter par l'outil d'action autorisé. Les arguments exacts sont ceux de la version courante du service, pas ceux d'un exemple ancien.

Les réponses contiennent `content`, `structuredContent`, `isError` et `ok`, avec le nom et la révision du service. Les blocs multimédia sont encapsulés sous forme de données JSON, pas convertis en affichage natif ChatGPT. Les outils asynchrones de génération retournent des identifiants de job. Une invocation avec un résultat incertain ne doit pas être rejouée automatiquement.

### Autorisations

Aucun outil métier n'est autorisé par le simple fait d'être découvert ou déployé. L'accord porte sur un nom, une révision, une empreinte de la définition et un mode. Le mode `read` exige les trois annotations explicites `readOnlyHint=true`, `destructiveHint=false`, `openWorldHint=false`, et une approbation du propriétaire ; les autres appels doivent utiliser le mode action. Les annotations ne constituent pas une preuve que le code est inoffensif : examiner les sources et le comportement avant d'accorder une lecture. Les changements de révision ou de schéma invalident les autorisations applicables. Les services externes nécessitent aussi une révision déclarée par l'opérateur ; la mettre à jour lors de chaque changement d'implémentation, même si les schémas restent identiques. Une invocation prend le verrou de la Factory pour éviter qu'un port/révision soit remplacé durant l'appel ; si un build ou un rollback le détient, l'invocation échoue sans être envoyée. Les lectures de découverte restent possibles. Le délai réseau est configurable (`timeout_seconds` dans le fichier de configuration ou paramètre d'invocation, 0 sans échéance applicative de lecture) ; les limites du client et du réseau continuent de s'appliquer.

Les autorisations sont persistées dans `FACTORY_STATE/registry-grants.json` (lecture/écriture par le compte rootless de maintenance seulement). Le cache et les alias externes actifs sont également persistés ; aucun token utilisateur ni secret de provisionnement n'est exposé par le catalogue. Le registre ne fournit pas de shell, d'accès arbitraire à l'hôte, de modification de la couche privilégiée ni de mécanisme d'installation automatique de plugins ChatGPT.

## Ajouter un MCP existant (Content Creation Studio, par exemple)

Le fichier de référence est `deploy/factory-registry.json` dans le checkout. Ne pas inscrire d'URL secrète ni de token dans Git. Exemple d'alias pour un endpoint à URL privée, avec une révision indicative :

```json
{
  "version": 1,
  "timeout_seconds": 120,
  "external": {
    "content-creation-studio": {
      "url_file": "content-creation-studio.url",
      "revision": "0.7.1",
      "description": "Bibliothèque média, transcription, montage et export vidéo"
    }
  },
  "dependencies": {"content-creation-studio": ["stable-audio"]}
}
```

Créer le fichier de credential local sans afficher son contenu dans ChatGPT :

```bash
sudo install -d -o root -g sandbox-deploy -m 0750 /etc/universal-sandbox/registry-secrets
sudo install -o root -g sandbox-deploy -m 0640 /dev/null /etc/universal-sandbox/registry-secrets/content-creation-studio.url
sudoedit /etc/universal-sandbox/registry-secrets/content-creation-studio.url
```

Inscrire uniquement l'URL MCP privée complète, connue et déjà autorisée, sur une ligne. Pour un serveur avec URL publique `/mcp` et jeton bearer dédié, configurer `url` et `bearer_file` à la place, puis créer le fichier du jeton de même manière. Pour une URL sans credential, `url` suffit. Les credentials doivent être root-owned, 0640 (groupe sandbox-deploy) ou 0600 si le service a effectivement lecture. Ni OAuth dynamique externe ni refresh token ne sont gérés automatiquement dans cette version ; utiliser un credential interservice autorisé et le renouveler sur l'hôte.

`mise run setup:registry` synchronise la déclaration revue. Puis demander à Maintenance Sandbox d'activer l'alias via `register_external_mcp`, de découvrir ses outils, et de solliciter l'accord sur les outils précis. L'enregistrement ne permet pas de modifier le code source, les conteneurs ni le tunnel d'une application externe : l'adoption pour sa maintenance système est une autre évolution. Ne pas migrer ses données pour l'enregistrer.

## État de Stable Audio au moment de ce patch

Le second build a terminé, mais le démarrage du conteneur a échoué dans Podman rootless avec `Couldn't open PID file .../rootless-netns-conn.pid: Permission denied`. Aucun MCP `stable-audio` n'a été publié. Le test CPU déjà réussi n'est pas un test de l'inférence CUDA. Ce patch est indépendant de la réparation de Pasta et ne change pas les droits de fichiers réseau de l'hôte ; diagnostiquer et réparer ce problème avant de relancer le déploiement. Le registre ne présente pas un service en échec comme disponible.
