# Universal Sandbox MCP — validation d'intégration V3.3

## Objet

Le contrôle `maintenance-check` vérifie uniquement la disponibilité et le provisioner.
La tâche `verify:e2e` teste les deux serveurs réellement déployés, avec de vrais jetons
Keycloak obtenus par Authorization Code + PKCE, puis renouvelés. Elle distingue
explicitement la validation serveur de la validation de ChatGPT.

## Appliquer le patch

Dans le checkout V3.3 (avec ou sans le complément de découverte précédent) :

```bash
unzip -o ~/Downloads/usm-v3.3-integration-patch.zip -d /tmp
bash /tmp/usm-v3.3-integration-patch/apply.sh "$PWD"
mise run verify:e2e
```

La tâche utilise le Python de l'environnement de maintenance déjà installé
(`/opt/universal-sandbox/maintenance-venv/bin/python`, dont le SDK MCP dépend de
`jsonschema`). Elle utilise `sudo` pour lire les configurations privées et faire
les modifications temporaires de callback dans Keycloak. Elle ne modifie ni les
secrets, ni les ports, ni les services, ni les permissions ChatGPT. Aucun
redémarrage/rebuild du serveur n'est nécessaire. Les sources du test restent dans
le checkout et peuvent être versionnées.

Ouvrir chaque URL d'autorisation dans un **nouveau contexte de navigation privé**
sur la machine hôte, pour utiliser une session Keycloak distincte de celle de ChatGPT.
Se connecter d'abord avec `sandbox-owner`, puis avec `maintenance-owner` lorsque
la seconde URL s'affiche. Les mots de passe existants sont dans `.env` et
`/opt/universal-sandbox/control/.maintenance.env`. Ne transmettre aucun secret,
code OAuth, URL d'autorisation ou jeton dans le chat. Seuls les résultats de la suite
sont utiles.

L'URI loopback exacte du test est temporairement ajoutée au client existant, puis
retirée dans un bloc `finally`. Après un arrêt brutal de type `kill -9` ou une
coupure électrique, vérifier les Redirect URIs et retirer uniquement l'URI locale
`/usm-oauth-check` annoncée au lancement. Ne pas modifier les callbacks ChatGPT.
La suite demande `offline_access` et réalise un vrai renouvellement de jeton.
Un grant offline de test peut rester dans Keycloak ; aucun jeton n'est imprimé ou
écrit dans un fichier. Ne pas révoquer tous les grants du client pour nettoyer le
test : cela pourrait déconnecter ChatGPT. Ne pas lancer deux suites simultanément.

## Ce qui doit réussir

Pour chacun des deux serveurs, en local et à travers Cloudflare :

- Cohérence des métadonnées OAuth, issuer, audience attendue et PKCE S256.
- Échange d'un véritable code OAuth, obtention d'un refresh token et renouvellement.
- Rejet HTTP 401 d'une requête sans jeton ou avec un jeton invalide, challenge OAuth correct.
- `initialize`, version négociée, notification `initialized`, capacité `tools`.
- `tools/list` exhaustif, gestion de la pagination et vérification de l'inventaire exact.
- Schémas JSON valides et annotations `readOnlyHint` cohérentes des 41 outils.
- Appels réels de lecture : `list_files`, `system_info`, `infrastructure_status`, `list_mcps`.
- Nouvelle initialisation et découverte avec le jeton renouvelé.
- En mode complet, commande fixe `printf` avec marqueur unique et code retour 0,
  puis écriture/lecture/suppression d'un seul fichier temporaire au nom aléatoire
  dans `/workspace`. Les logs de jobs sont conservés. Une coupure après écriture
  pourrait laisser ce fichier `.usm-e2e-*.txt` ; ne supprimer que le fichier de test concerné.
- Rejet des jetons d'un realm sur l'autre serveur.

Le contrôle de lecture ne présente pas les données consultées, les logs de jobs,
les claims JWT ou les secrets. Les seules actions d'écriture exercées sont les
opérations de test décrites ci-dessus. Il ne lance pas de snapshot, rollback,
redémarrage ou build de MCP enfant sur l'infrastructure active. Il ne certifie pas
chaque effet possible des 41 outils : tous sont découverts et contrôlés, seuls les
appels indiqués sont exécutés.

Code retour 0 et `SERVER INTEGRATION PASS (both)` signifient que tous ces tests
serveur ont réussi. Toute autre issue est un échec ou une interruption de la suite.
Aucun de ces résultats ne certifie l'importation des actions dans ChatGPT, qui
n'est pas contrôlable par un script exécuté sur l'hôte.

Pour limiter le test à un seul realm ou aux opérations de lecture :

```bash
sudo /opt/universal-sandbox/maintenance-venv/bin/python scripts/check-mcp-integration.py --realm sandbox --read-only
```

Ce mode ne valide pas les écritures ni l'isolation croisée des realms.

## Validation ChatGPT séparée

Ouvrir la page du plugin dans ChatGPT, contrôler ses outils, utiliser **Refresh**
si disponible, puis sélectionner explicitement le plugin dans une nouvelle
conversation. Demander l'appel de `system_info` pour le Sandbox et
`infrastructure_status` pour la Maintenance. Confirmer les actions éventuelles
seulement si elles sont bien celles demandées. Vérifier la présence d'un véritable
résultat d'appel d'outil, et non d'une réponse simulée. Tester ensuite la commande
fixe `printf USM_CHATGPT_OK` uniquement si les actions d'exécution sont disponibles.

La documentation OpenAI précise actuellement que Pro peut connecter des MCP
personnalisés avec des permissions de lecture/récupération ; la prise en charge
MCP complète est réservée à Business et Enterprise/Edu. Ne pas transformer
une commande ou une écriture en outil déclaré en lecture seule pour contourner
cette restriction. Les 14 outils en lecture doivent être distingués des 27
outils d'écriture/exécution. Les politiques du compte et de l'espace de travail
peuvent encore influer sur les actions disponibles. Si le serveur passe mais que
les outils manquent dans ChatGPT, examiner l'importation des outils et les
permissions du produit, plutôt que modifier Keycloak à l'aveugle.

Références :
- https://help.openai.com/en/articles/12584461-connecting-custom-mcp-servers-in-chatgpt
- https://developers.openai.com/plugins/deploy/connect-chatgpt
- https://developers.openai.com/api/docs/guides/custom-mcp-server

## Tests du code du diagnostic

```bash
python -m pytest -q tests/test_check_mcp_oauth.py tests/test_mcp_integration_gate.py
```

Ces tests vérifient notamment l'inventaire par rapport aux décorateurs du code,
les schémas invalides, les doublons, les erreurs RPC, la pagination, la validation
des refus OAuth, le renouvellement et le nettoyage du fichier de test. Les
réponses réseau simulées ne sont pas un test réel de Keycloak, KVM ou Cloudflare.
Pour lancer la suite live sur l'installation, utiliser `mise run verify:e2e`.

### Correctif de sérialisation des listes

Voir [README-LIST-RESULTS.md](README-LIST-RESULTS.md) pour le décodage de `list_mcps` et les tests de régression. Ce correctif concerne uniquement le client de validation.
