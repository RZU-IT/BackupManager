# BackupManager

Sauvegardes USB vérifiées, reprise après interruption et restauration dans un nouveau dossier.

[Télécharger pour Windows](https://github.com/RZU-IT/BackupManager/releases/tag/v2.0.0-beta.1)

## Utilisation

Choisir le dossier source et le support USB, puis lancer la sauvegarde. Le contrôle MEGA est activé par défaut. Les anciens instantanés ne sont pas purgés automatiquement.

## Compiler

python -m pip install -r requirements.txt pyinstaller

```sh
python build.py
```

## Validation

Bêta testée sur un PC Windows 11. 39 tests du moteur réussis, également exécutés dans le programme compilé : copie, vérification, restauration, interruptions et refus de données incohérentes.
Les six programmes ont également été ouverts puis fermés sur un bureau Windows isolé, sans basculer le bureau actif. Ce contrôle de démarrage ne remplace pas un test de chaque fonction sur d’autres PC.

Copyright 2026 RZU Informatique. Les dépendances conservent leurs licences respectives.
