# Correctif V3.3 — décodage de `list_mcps`

## Constat réel (8 décembre 2026)

Après application du correctif Subject, le journal de l'opérateur indique que les claims JWT, l'échange OAuth, le renouvellement, `initialize`, `tools/list` (16 outils) et deux requêtes `tools/call` passent pour le MCP Maintenance local. Le contrôle échoue ensuite sur `list_mcps: expected one JSON result`. Le récapitulatif `Integration gate FAILED: maintenance` ne signale plus d'échec Sandbox.

La méthode `maintenance/server.py:list_mcps` renvoie une liste Python non paramétrée (`-> list`) issue de `Factory.list()`. Le décodeur précédent de `scripts/check-mcp-integration.py` exigeait exactement un bloc `TextContent` JSON si `structuredContent` était absent. Il refusait donc les réponses legacy valides composées de zéro ou plusieurs blocs JSON (une liste de zéro ou plusieurs enregistrements). Le journal ne contient pas la réponse brute, donc sa représentation exacte n'est pas confirmée.

## Correction source

- Accepte `structuredContent: {"result": [...]}`, un bloc contenant un tableau JSON, un bloc contenant un objet `{"result": [...]}`, ou zéro à plusieurs blocs contenant chacun un enregistrement de MCP enfant.
- Exige toujours un tableau `content` valide, refuse les erreurs d'outil, les blocs non JSON ou non textuels dans le format legacy, et vérifie le schéma minimal des enregistrements enfants (`name`, `url`, `client_id`, `published`, `active`, `previous`). Les autres outils gardent l'exigence d'un seul bloc JSON en mode legacy.
- Affiche `Child MCP registry: OK (N entries)` sans afficher les enregistrements.
- Ne modifie pas les serveurs MCP, les autorisations, les realms Keycloak, les jetons, les tunnels ou les données persistantes. Aucune réconciliation de l'infrastructure ni aucun redémarrage nécessaire : le test lit directement les sources du checkout.

## Application et validation

Depuis le checkout V3.3 avec le patch Subject appliqué :

```bash
unzip -o ~/Downloads/usm-v3.3-list-result-fix.zip -d /tmp
bash /tmp/usm-v3.3-list-result-fix/apply.sh "$PWD"
sudo /opt/universal-sandbox/maintenance-venv/bin/python scripts/check-mcp-integration.py --realm maintenance
```

Le contrôle limité à Maintenance évite de répéter le parcours Sandbox ; il ne valide pas à nouveau l'isolation inter-realm. Pour obtenir le rapport complet, exécuter `mise run verify:e2e`. Les deux tâches demandent une nouvelle autorisation OAuth réelle. Le diagnostic utilise des callbacks temporaires comme auparavant. Il peut laisser une autorisation offline dans Keycloak, sans stocker le jeton de rafraîchissement.

Résultats attendus pour Maintenance (non encore observés après ce patch) : `Child MCP registry: OK (0 entries)` si aucun enfant n'est déployé, puis `SERVER INTEGRATION PASS (maintenance)`. Le nombre de MCP enfants peut être supérieur à zéro. Un échec est toujours bloquant. La réussite de ce test n'implique pas que ChatGPT a importé les outils ou que le déploiement d'un enfant est validé.

## Tests

- Suite complète exécutée localement : 125 réussis, 3 ignorés (tmux, transport MCP du gateway, sérialisation FastMCP réelle). Les 31 nouveaux cas exécutés couvrent les différentes représentations de listes, les réponses invalides et le contrôle de lecture Maintenance avec registre vide. Le SDK MCP n'est pas installé dans l'environnement de développement de ce patch ; le nouveau test `test_real_sdk_list_result_formats` utilise le véritable transport FastMCP lorsqu'il est disponible. Ne pas assimiler les tests simulés à une réception réelle du serveur.
- `apply.sh` vérifie le patch avant application, et reconnaît une réapplication exacte. En cas de conflit, il s'arrête sans écraser les sources divergentes. Les fichiers privés ne sont pas inclus.
