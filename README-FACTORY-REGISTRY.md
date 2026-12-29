# Universal Sandbox — MCP Registry / Gateway

Le registre de Maintenance permet de découvrir les outils des MCP enfants et
des services externes déclarés par l’opérateur. Chaque MCP enfant conserve
son URL et son client OAuth. Le [README principal](README.md) décrit
l’installation et le premier déploiement.

## Appliquer et vérifier un registre opérateur

Une installation neuve utilise un registre vide, fourni par
[le modèle de configuration](deploy/factory-registry.example.json). Pour
déclarer des dépendances ou des alias externes, créer ou modifier
`deploy/factory-registry.json` dans le checkout opérateur, puis exécuter :

```bash
mise run setup:registry
mise run verify:registry
mise run maintenance-check
```

Attendre la fin des opérations de maintenance avant d’appliquer la
configuration. Le service Factory peut redémarrer pendant l’application.
Le test de registre utilise deux MCP jetables et des jetons de test.
Exécuter aussi `mise run verify:e2e` pour contrôler OAuth public, puis
tester le parcours visé dans le client.

Les nouvelles applications publiées par la Factory apparaissent dans le
registre Maintenance. Rafraîchir les outils du client lorsque les schémas
du MCP Maintenance lui-même évoluent.

## Fonctionnement

| Outil | Fonction |
|---|---|
| `search_mcps(query)` | Recherche par alias, nom d'outil connu, descriptions déjà découvertes. Vide = catalogue. |
| `discover_mcp_tools(name)` | Handshake MCP réel, toutes les pages de `tools/list`, schémas, annotations, empreintes et autorisations. |
| `describe_mcp_tool(name, tool_name)` | Schéma à jour d'un outil précis. |
| `check_mcp_health(name)` | Vérifie la connexion et les outils. Si le schéma annonce `storage_ok` et que le `ping` actuel est autorisé en lecture, vérifie aussi cet indicateur. L’inférence reste à tester séparément. |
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

Le profil local est `deploy/factory-registry.json` dans le checkout. Les URL privées et les jetons se configurent dans des fichiers privés hors Git. Exemple d'alias pour un endpoint à URL privée, avec une révision indicative :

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
