# Détection GPU et reprise des scans

## Base de travail

Le tag de référence est `v1.2.0-rc.3-trio`, commit `0f3e151e3521f4dbbd7701bdff480cb7e5697f64`. Vérifier la révision OCI des trois images et les couches supplémentaires des images locales. La branche de développement du dépôt a divergé de celle de la RC Trio. Une intégration ultérieure sur develop demande un portage et ses propres tests.

## Étapes et critères d’acceptation

1. Récupérer les correctifs des compteurs et de la revue. Exécuter leurs tests de régression sur la base Trio.
2. Versionner les programmes d’évaluation, d’import et d’estimation du temps. Conserver les sorties, les clés, les paramètres propres au corpus et les sauvegardes dans un espace privé.
3. Traiter un document comme une unité de validation. Chaque partie de son texte doit parvenir au détecteur avec des positions Unicode correctes. Le chevauchement doit préserver le contexte et produire une seule occurrence pour une détection identique. Une prédiction coupée sans confirmation, une erreur de moteur ou un bloc manquant doit interrompre le traitement du document avant son point de reprise.
4. Vérifier les premières et dernières positions, les frontières, les caractères supplémentaires Unicode, les résultats écartés et les erreurs injectées. Rejouer le document après échec. Sur CUDA, envoyer un document synthétique supérieur à la limite gRPC avec des témoins au début, au milieu et à la fin.
5. Avant de remplacer les services locaux, vérifier la pause, sauvegarder PostgreSQL et tester sa restauration isolée. Comparer les points de reprise, les événements, les remédiations et les réglages par empreinte, avant et après le redémarrage. La reprise opérationnelle reste manuelle.

La couverture du texte et la validation atomique du résultat sont vérifiables. La décision d’un modèle peut varier en fonction du contexte ou de la précision numérique. Une relecture des cas proches des frontières reste pertinente pour mesurer la qualité du modèle.


## Exécution locale à deux pages

L’overlay GPU local active deux pages simultanées. L’API les engage par groupes de huit au maximum et publie chaque page dès que toutes les précédentes du groupe sont complètes. Une séquence trouée ou une liste de pièces jointes illisible provoque une pause. Une reprise vérifie l’événement de fin de page avant d’interpréter un ancien marqueur de pièce jointe.

Les fenêtres incluent les séparateurs présents dans le texte source, en privilégiant les fins de ligne. Cela évite de présenter comme valeur autonome un suffixe de mot au bord du chevauchement. Si une prédiction touche un bord artificiel, l’API cherche d’abord une détection intacte dans le chevauchement. Au besoin elle relit le texte source autour de cette position. La confirmation exige un résultat intérieur du même type couvrant toute la plage observée. Une réponse manquante, une erreur de détecteur ou une plage toujours ambiguë laisse la page à reprendre.
