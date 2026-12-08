# Correctif OAuth Subject — V3.3 après patch d'audit

## Incident constaté

La réconciliation s'arrête sur `OAuth reconciliation failed: sandbox: expected exactly one name=basic`. Le précédent patch a ajouté une référence au scope `basic` dans les modèles d'import, mais son script de réconciliation exigeait que le scope soit déjà présent dans le realm existant. Ce prérequis n'est pas satisfait. Le test simulé précédent ne couvrait pas ce cas. L'échange OAuth, le renouvellement et les scopes ont auparavant réussi sur les deux realms ; les gateways ont rejeté les JWT. Le diagnostic d'origine regroupait `iat/sub` et ne permettait pas de savoir lequel des deux manquait.

## Correction reproductible

Les trois chemins de création des clients (Sandbox, Maintenance, Factory) déclarent maintenant explicitement un mapper client `usm-subject`, de type Keycloak `oidc-sub-mapper`. Le mapper ajoute le véritable identifiant Subject de l'utilisateur, pas une valeur fixe. Il est activé pour le jeton d'accès, le jeton d'accès lightweight et l'introspection. L'absence du scope `basic` n'empêche plus la réconciliation. Aucun scope global n'est créé ou supprimé. Les validateurs JWT et les contrôles d'audience, de signature, d'émetteur, de compte et de scope restent inchangés.

- `scripts/setup.py`, `maintenance/setup.py` : modèles d'import neufs avec mapper direct.
- `scripts/reconcile-oauth.py` : création ou correction du mapper sur les deux clients existants, puis lecture de contrôle de l'API d'administration. Pas de modification des autres clients ou des secrets. Une collision de nom avec un mapper d'un autre type provoque un échec explicite.
- `scripts/reconcile-install.py` : modèles générés et sources installées synchronisés ; les références `basic` introduites par le précédent patch sont retirées des modèles qui ne déclarent pas ce scope, mais aucun scope n'est détaché dans les realms actifs. Les modèles conservent leurs identifiants, callbacks et secrets.
- `maintenance/factory.py` : les nouveaux clients enfants possèdent le mapper explicite ; les clients déjà créés par la Factory le récupèrent lors d'un redéploiement normal. Pas de migration globale de clients tiers.
- `scripts/check-mcp-integration.py` : le test réel distingue `iat` et `sub` et s'arrête avec la liste exacte des claims invalides, avant la découverte MCP. La signature est toujours contrôlée lors de l'appel à la gateway.

Références : [Keycloak 25+ — Subject dans les jetons](https://www.keycloak.org/docs/26.0.8/upgrading/index.html), [Keycloak — mapper Subject](https://www.keycloak.org/admin-api/protocol-mappers).

## Application sur le checkout déjà patché

Le patch est prévu pour la V3.3 avec le patch d'intégration et le patch d'audit **déjà appliqués aux sources**, y compris lorsque la réconciliation de l'audit a échoué. Les modifications manuelles incompatibles sont détectées par `git apply --check` et ne sont pas écrasées. Ne pas lancer pendant un job de maintenance.

```bash
cd ~/CodeProjects/universal-sandbox-mcp
unzip -o ~/Downloads/usm-v3.3-subject-fix.zip -d /tmp
bash /tmp/usm-v3.3-subject-fix/apply.sh "$PWD" --reconcile && mise run verify:e2e
```

La réconciliation réutilise les ports actifs, sauvegarde les configurations, corrige les modèles et les clients existants, puis redémarre seulement Admin et Factory. Ne pas supprimer les volumes, relancer le setup initial ou recréer les tunnels. Le script peut être rejoué. Pour appliquer seulement les sources sans modifier l'installation, omettre `--reconcile`.

Le test de réception nécessite deux nouvelles connexions Keycloak dans le navigateur, avec `sandbox-owner` puis `maintenance-owner` et leurs mots de passe existants. Un jeton déjà émis ne sera pas modifié rétroactivement. Les deux tests de claims doivent annoncer `iat: OK` et `sub: OK`, puis le test doit réussir `initialize`, `tools/list` et les appels réels. Le résultat attendu est `SERVER INTEGRATION PASS (both)`. Ne reconnecter les plugins ChatGPT qu'après ce résultat. Le test ne certifie pas l'import des outils par ChatGPT ni la totalité des opérations de maintenance et des déploiements enfants.

## Validation

La suite locale couvre le realm avec ou sans `basic`, les modèles d'import, le cas d'un mapper direct désactivé, la lecture de contrôle, le conflit de nom, la réapplication idempotente et les clients enfants. Elle vérifie aussi le refus des JWT sans claims requis. Les simulations ne prouvent pas le comportement de la version Keycloak réellement déployée. Le test d'intégration réel reste indispensable ; Docker et Keycloak ne sont pas disponibles dans le sandbox de livraison.
