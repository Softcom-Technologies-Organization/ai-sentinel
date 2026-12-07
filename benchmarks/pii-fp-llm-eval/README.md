# Évaluation des détections

Depuis ce répertoire, installer les dépendances de requirements.txt dans un environnement Python dédié. Le lanceur lit PostgreSQL via Docker et consulte les deux juges locaux, Flash puis Speedy. Les modèles et les chemins de leurs environnements sont décrits dans run_detector_eval.py. Les clés de déchiffrement et d’accès au juge se fournissent sur le poste.

```powershell
python run_detector_eval.py --scan-id $scanId --out $repertoirePrive
python import_eval_fp.py $repertoirePrive
python -m unittest discover -p test_detector_eval.py
```

Le premier appel écrit les occurrences, les verdicts, le manifeste et le checkpoint de reprise dans le répertoire choisi. Le second simule l’import et vérifie le périmètre exact, les identifiants, les positions et les verdicts. Ajouter `--apply` écrit les faux positifs via l’API locale. Un scan qui a progressé depuis l’évaluation demande une nouvelle vérification du périmètre. Les résultats et les notes de relecture contiennent des données privées.

Pour recréer les étiquettes de référence d’un jeu local, fournir à `make_gold_labels.py --labels` un fichier JSON privé qui associe chaque index du tableau de relecture au verdict, à la catégorie, à l’indicateur d’ambiguïté et à la note. `jev_eval.py --rubrics` accepte les consignes adaptées au corpus local. Un changement de consignes ou de protocole justifie un nouveau répertoire de sortie.
