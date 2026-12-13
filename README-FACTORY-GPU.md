# GPU NVIDIA pour les MCP enfants

La Factory Docker peut injecter un périphérique NVIDIA CDI dans un MCP
enfant. Le runner principal utilise indépendamment Docker CPU, Docker GPU
ou KVM. Une installation neuve démarre avec la politique du
[modèle GPU](deploy/factory-gpu.example.json) désactivée.

## Préparer l’hôte

Installer le pilote NVIDIA et NVIDIA Container Toolkit sur l’hôte. Vérifier
`nvidia-smi`, `nvidia-ctk cdi list` et la compatibilité CDI du moteur Docker.
Le broker privilégié existe déjà dans l’installation. Le compte
`sandbox-deploy` reste en dehors des groupes privilégiés.
[Installation de NVIDIA Container Toolkit](https://docs.nvidia.com/datacenter/cloud-native/container-toolkit/latest/install-guide.html) ·
[Configuration CDI](https://docs.nvidia.com/datacenter/cloud-native/container-toolkit/latest/cdi-support.html)

## Activer et vérifier

Le [profil d’activation](deploy/factory-gpu.json) est suivi dans Git. Si
l’hôte possède plusieurs GPU, modifier son champ `device` dans le checkout
opérateur pour cibler `nvidia.com/gpu=all`, un index ou un UUID GPU. Une mise
à jour ordinaire conserve le profil GPU installé.

```bash
mise run setup:gpu
mise run verify:gpu
mise run maintenance-check
```

`setup:gpu` vérifie le périphérique et effectue une allocation, une écriture
et une lecture de mémoire CUDA dans un conteneur jetable. Il applique la
politique après le probe. Attendre la fin des opérations de maintenance,
car la Factory peut redémarrer. `verify:gpu` vérifie l’accès réel au GPU.
Pour une installation neuve, `SETUP_FACTORY_GPU=1` active la même étape
depuis le setup unifié.

Si le dépôt APT officiel NVIDIA est déjà configuré, l’opérateur peut
installer le toolkit manquant via :

```bash
sudo python3 scripts/setup-factory-gpu.py --install-toolkit
```

## Demander le GPU pour un MCP

Appeler `deploy_mcp` avec `gpu=true`. La Factory choisit le périphérique
d’après la politique hôte et vérifie `nvidia-smi` dans le conteneur candidat.
Le build s’effectue sans périphérique GPU. L’image doit apporter les
bibliothèques de son moteur d’inférence. Valider ensuite l’inférence réelle
avec un test applicatif adapté.

Les conteneurs partagent la VRAM du périphérique sélectionné. Les réglages
`memory`, `cpus` et `pids` de la politique gouvernent les ressources hôte,
tandis que la limite de VRAM dépend du matériel et de la charge concurrente.
Un retour arrière vérifie aussi la disponibilité du périphérique associé à
la révision.
