# Transfert privé du registre préparé (v1)

Le registre des décisions linguistiques existe déjà dans la table
prepared_citations_v1 de works.sqlite3. La commande registry_transfer.py
transporte uniquement ces reçus; elle ne crée ni nouvelle base de citations ni
nouveau moteur, et ne copie pas les caches, fichiers de revue, pages wiki ou
textes des citations. Les identités du texte source, des métadonnées, de
l'occurrence historique, du document cible et des fragments sont conservées.
Les droits restent non examinés et la publication automatique interdite.

Depuis l'environnement de campagne:

    python registry_transfer.py --state "$CAMPAIGN_STATE" export --out "$PRIVATE/receipts.json"

Le résumé fournit l'empreinte canonique SHA-256 du bundle (même sérialisation
que les reçus existants, sans le saut de ligne final). Transférer le fichier
privé et communiquer l'empreinte par un canal de confiance indépendant.
Ne jamais le committer, le publier comme artefact CI ou l'envoyer à un agent
si un simple résumé suffit. Les URL, identifiants de révision et le libellé
du réviseur restent des métadonnées privées. Utiliser un libellé de réviseur
sans secret ni information personnelle inutile.

Depuis l'environnement de traduction:

    python registry_transfer.py --state "$CODEX_STATE" import --bundle "$PRIVATE/receipts.json" --sha256 "$SHA"
    python translation_handoff.py --state "$CODEX_STATE" prepare --request "$REQUEST" --lookup-only

L'import est transactionnel et idempotent. Les versions inconnues, champs
supplémentaires, preuves incohérentes et empreintes invalides sont refusés.
Les reçus contradictoires restent présents: la résolution existante s'abstient
plutôt que de choisir une édition arbitraire. Aucune ancienne preuve n'est
considérée fraîche du seul fait du transfert. La relecture du verrou source et
du document cible demeure obligatoire; une cible modifiée ne fournit pas de
texte ancien. Un SHA-256 n'authentifie pas un auteur: n'importer que les
reçus de son propre environnement de préparation de confiance.

## Export incrémental et sélection

Dans l'environnement destinataire:

    python registry_transfer.py --state "$CODEX_STATE" inventory --out "$PRIVATE/known.json"

Puis, dans l'environnement source, exporter uniquement ce que le destinataire
n'a pas annoncé posséder:

    python registry_transfer.py --state "$CAMPAIGN_STATE" export --known-inventory "$PRIVATE/known.json" --out "$PRIVATE/delta.json"

L'option répétable --source-key restreint l'export aux identités stables
retournées par l'inventaire MIA ou le handoff. Elle est compatible avec
--known-inventory. Une sélection vide peut être passée à l'API Python;
le CLI sans option de sélection exporte toutes les correspondances.
Ne pas déduire d'une sélection vide qu'aucune traduction n'existe. Il n'y a
pas de synchronisation des suppressions: la v1 transporte des reçus
append-only; les conflits nécessitent une décision explicite ultérieure.

Le format JSON canonique compact est volontairement simple, borné à 50 000
reçus et 64 Mio par fichier, sans ZIP ni SQLite à importer. Le coût réel
dépend du nombre de reçus, non de la taille des œuvres; aucune économie de
tokens IA n'est déduite de cette seule taille. L'intégration au parcours normal du kit et la politique juridique restent à réaliser.

## Sélection depuis les lots du verrou français (sans réseau)

Après l'export des requêtes par le pont du kit, construire un sélecteur
privé dans l'environnement qui possède le verrou, sans ouvrir la base ni
consulter le wiki:

    python registry_transfer.py select --request "$REQUEST_1" --request "$REQUEST_2" --out "$PRIVATE/selection.json"

Passer chaque lot voulu avec --request (une occurrence ne peut figurer dans
deux lots; tous doivent être rattachés à la même empreinte de verrou).
Le fichier ne contient que des empreintes: verrou, requêtes et identités
des paramètres littéraux de citation. Seuls les liens MIA explicites avec
révision source renseignée sont retenus. Les requêtes contenant les citations
et leurs titres n'ont pas besoin de quitter le kit pour l'export du registre.

    python registry_transfer.py --state "$CAMPAIGN_STATE" export --selection "$PRIVATE/selection.json" --selection-sha256 "$SELECTION_SHA" --out "$PRIVATE/scoped.json"

Pour une synchronisation incrémentale, inventory accepte les mêmes options
--selection et --selection-sha256; transmettre l'inventaire résultant avec
--known-inventory à export. Un sélecteur vide donne un bundle vide, jamais
un export global. Le filtrage utilise les empreintes du texte wikicode exact
et des autres paramètres littéraux, déjà conservées dans chaque reçu, plutôt
qu'une nouvelle interprétation du texte affiché. Il conserve tous les reçus
correspondants, y compris contradictoires. Il parcourt la table existante
une fois, sans index ou bibliothèque supplémentaire ni accès réseau.
La sélection ne certifie pas l'existence d'une occurrence à la révision
annoncée; le handoff la vérifie toujours avant l'utilisation d'un reçu.
Une sélection partielle ou une absence de résultat n'est jamais une preuve
d'absence d'une traduction publiée.

## Instantané enrichi (v2, expérimental et opt-in)

Le format v1 reste le défaut, sans changement d'octets ni de sélection. Le
format v2 ajoute à la liste complète des reçus une liste canonique
`documentary_attestations`. Les deux sont importées dans la même transaction
SQLite. Chaque attestation doit avoir son reçu d'origine dans l'instantané,
et l'identité du document anglais doit correspondre exactement à ce reçu.
Les décisions concurrentes, défavorables et expirées sont conservées. Un
import répété n'ajoute aucun doublon; un import v1 ultérieur n'efface rien.

    python registry_transfer.py --state "$CAMPAIGN_STATE" export --include-attestations --out "$PRIVATE/enriched.json"
    python registry_transfer.py --state "$CODEX_STATE" import --bundle "$PRIVATE/enriched.json" --sha256 "$SHA"

Cette option concerne seulement les instantanés complets. L'export sélectif
et incrémental reste v1; ne pas le combiner avec l'option enrichie. La limite
de 50 000 entrées couvre désormais le total reçus + attestations pour v2;
la limite de 64 Mio reste identique. Le champ global `rights=unreviewed`
continue à décrire les reçus linguistiques, pas à décider des droits des
citations: les nouvelles attestations sont des preuves séparées.

L'option suppose une décision autorisant le transfert de ces métadonnées
privées par un canal authentifié. Les notes d'attestation doivent rester
factuelles, sans passage de citation, contenu intégral de source, secret
ni donnée personnelle inutile. Ne pas publier ces fichiers dans Git ou
comme artefacts CI. Le déploiement du transport chiffré du kit reste v1
jusqu'à sa migration coordonnée; ce changement ne suffit pas à activer la
v2 sur le serveur ou dans Codex. Le client devra valider les deux formats,
conserver l'authentification et la fraîcheur, et inclure les attestations
dans tout contrôle d'import identique avant de pouvoir le court-circuiter.

Le transfert ne valide pas la vérité des attestations, ne reconstitue pas
les citations et n'autorise aucune publication. La recherche anticipée,
le routage MIA et les vérifications par occurrence restent inchangés.

### Réutilisation d'un dossier documentaire par passage

Le registre distingue désormais les attestations d'édition, de droits
applicables au document, de droits propres à un usage et les attestations
de passage. Cette dernière catégorie est rattachée au reçu linguistique
exact et à l'empreinte de l'attestation bibliographique examinée. Elle
conserve le jugement explicite sur l'authorship, la complétude, les limites
et les valeurs de page/localisation propres au passage. Une attestation
d'édition ne valide jamais seule un autre passage. Les décisions négatives,
les preuves concurrentes et les dates d'expiration restent conservées.
Un crédit de traduction qui n'est pas déjà représenté dans les champs
bibliographiques vérifiés empêche la réutilisation automatique.

Deux commandes privées réutilisent le verrou de campagne et la même base :

    python registry_transfer.py --state "$STATE" record-attestations --batch "$PRIVATE/reviews.json" --sha256 "$BATCH_SHA"
    python registry_transfer.py --state "$STATE" query-attestations --request "$PRIVATE/query.json" --sha256 "$QUERY_SHA" --out "$PRIVATE/result.json"

Le lot de revues canonique porte le schéma
`wikidebia-documentary-review-batch-1` et une liste `attestations`
d'attestations intégrales explicites. Son import est atomique, sans
déduction de droits ni reprise rétrospective. La requête porte le schéma
`wikidebia-documentary-query-1`, `target_origin`,
`target_policy_sha256` et `items`, avec pour chaque occurrence un
`id`, `receipt_sha256`, le `document` exact et `use_sha256`.
Le résultat contient les décisions applicables ou motifs d'abstention,
une table d'attestations et une table de reçus d'origine, dédupliquées
par empreinte dans le lot. Chaque portée référence les attestations par
`attestation_sha256s`. Pour une occurrence dont les revues sont disponibles,
`projected_metadata` assemble exclusivement les valeurs attestées de
l'édition et du passage (page/localisation) ; sinon cette valeur est nulle.
Cette projection est consultative et doit être recalculée dans le kit et
le validateur. Aucune citation n'est verrouillée ici.
La commande fixe la date de consultation au jour UTC courant. Les
empreintes du contexte et de la politique doivent être fournies par un
consommateur de confiance ; ce module n'en invente pas la teneur.

Le statut `reviews_available` indique uniquement que les revues
documentaires structurées ont été trouvées. Il ne prouve ni une
revalidation fraîche du passage, ni l'applicabilité effective d'une
exception de citation au texte anglais final, ni l'autorisation de
publication. Le kit devra vérifier indépendamment le dossier contre son
verrou, sa politique cible et les preuves de revalidation, puis produire
une projection contrôlée par le validateur. Aucun texte de citation,
aucune décision éditoriale nouvelle et aucune écriture wiki ne sont
produits par ces commandes.


### Conservation explicite des seuls fragments sélectionnés (expérimentale)

Une autorisation de publication ou une attestation bibliographique ne
constitue pas une autorisation de conservation ou de transfert. La portée
`retention` est distincte, liée au document exact et au reçu d'équivalence
exact par `receipt_sha256`. Elle utilise les mêmes champs de provenance,
date, preuves et note que les autres attestations. Sa décision explicite
`retention_reviewed`, `denied` ou `unresolved` distingue
`local_storage_allowed` et `encrypted_transfer_allowed`, exige une base
documentée (domaine public, licence compatible ou permission explicite),
les conditions et leur satisfaction. Une exception de citation contextuelle
ne suffit pas à ce cache. Aucun droit n'est déduit d'un reçu linguistique.

Seules les autorisations explicites sans terme de validité, en vigueur à
la date UTC courante et sans attestation concurrente, permettent cette
première conservation durable. La gestion de droits limités dans le temps
nécessiterait également une politique d'effacement des copies et sauvegardes;
elle n'est pas proposée ici. Une nouvelle attestation de rétention
concurrente invalide et retire atomiquement le fragment de la table logique.
Ce retrait n'est pas un effacement garanti de toutes les sauvegardes SQLite
ou des fichiers de travail déjà produits.

Une fois l'attestation explicite enregistrée par `record-attestations`,
le lot privé suivant peut être enregistré sans recherche ni appel modèle :

    python registry_transfer.py --state "$STATE" retain-passages --batch "$PRIVATE/passages.json" --sha256 "$BATCH_SHA"

Le lot canonique `wikidebia-retained-passage-batch-1` comporte une liste
`passages`, avec pour chaque passage `receipt_sha256`,
`retention_sha256` et `fragments` (coordonnées, empreinte et texte exact
de chaque fragment sélectionné). Tout le lot est validé avant commit,
les doublons sont refusés, et aucune donnée textuelle ne figure dans le
résultat de la commande. La table `retained_passages_v1` appartient à la
même base SQLite privée; ni le reçu v1 ni les autres attestations ne sont
modifiés. Aucun document entier ou passage hors des limites retenues
n'est enregistré.

Le parcours de handoff peut utiliser cette table si elle existe. Le
résolveur revalide toujours l'occurrence française, l'identité intégrale
du document anglais courant et le reçu choisi. Il vérifie chaque fragment
conservé et l'autorisation courante avant réutilisation. Un fragment absent,
non autorisé ou altéré est reconstruit exclusivement depuis le document
vérifié; un document divergent reste bloquant. Aucun assouplissement de la
revalidation fraîche, du contrat de handoff ou des contrôles de publication.
Les exports v1 et v2 demeurent sans texte, même si une autorisation de
transfert a été enregistrée. Le nouveau v3, explicitement optionnel,
est un instantané complet des reçus et attestations, augmenté uniquement
des fragments dont le transfert chiffré est autorisé.

    python registry_transfer.py --state "$STATE" export --include-retained-passages --out "$PRIVATE/receipts-v3.json"
    python registry_transfer.py --state "$STATE" import --allow-retained-passages --bundle "$PRIVATE/receipts-v3.json" --sha256 "$BUNDLE_SHA"

Ces commandes sont les primitives privées destinées au transport AES-GCM
existant; ne pas déposer le JSON déchiffré sur un serveur public, dans Git
ou dans un ZIP de revue. L'option d'import est obligatoire. L'export V3
porte le schéma `wikidebia-prepared-receipt-transfer-3` et la liste
`retained_passages` dans l'ordre canonique des reçus. Le transfert ne
comprend jamais le document intégral ni les fragments non sélectionnés.
L'export V1, les exports sélectifs/delta et V2 restent inchangés.
Le client doit vérifier l'intégrité et la provenance authentifiée du lot.

L'import vérifie d'abord la cohérence de chaque autorisation de transfert
dans le lot lui-même, puis fusionne les reçus et toutes les attestations
dans la transaction existante. Une décision locale contraire ou concurrente
empêche l'insertion du texte correspondant sans annuler la conservation
des nouvelles preuves négatives. Une nouvelle décision contraire supprime
le texte de la table logique; rejouer un instantané ancien ne peut pas le
rétablir. Les compteurs `retained_passages`, `retained_inserted`,
`retained_already_present` et `retained_skipped` ne contiennent aucun texte.
Les copies anciennes de l'instantané ou de la base ne sont pas garanties
effacées. Le cache n'autorise jamais à sauter la revalidation fraîche du
document ni à considérer une citation comme publiable.
Aucune opération sur la campagne historique ni aucun droit réel ne sont
attestés par les tests synthétiques.


### Préparation documentaire immédiatement après un nouveau lot (hors Codex)

Ne pas repartir de l'inventaire historique ni des anciens Works. Le
résultat JSON de `grouped_review.apply_review` ou de l'application de
la revue linguistique du handoff contient la liste `receipts` des
reçus effectivement enregistrés. Conserver ce résultat dans un fichier
privé, puis :

    python registry_transfer.py --state "$STATE" plan-attestations \
        --record-result "$PRIVATE/new-review-result.json" \
        --target-origin https://en.wikidebates.org \
        --target-policy-sha256 "$TARGET_POLICY_SHA" \
        --out "$PRIVATE/documentary-plan.json"

Le consommateur de confiance fournit l'empreinte du périmètre de la
politique cible versionnée par le kit (fonction
`documentary_policy_sha256()`), jamais une empreinte choisie par le
réviseur. On peut passer plusieurs `--record-result` ou sélectionner les
nouveaux reçus explicitement par `--receipt-sha256` répété. La sélection
est obligatoire ; un résultat vide reste vide. Aucun accès réseau, aucune
lecture des anciens Works et aucune recherche de correspondance. Ajouter
`--include-retention` seulement si la revue de rétention est souhaitée.

Le plan privé, sans texte de citation, indexe les documents exacts, les
reçus, les tâches par portée et les attestations présentes. Le résumé
imprime uniquement l'empreinte `plan_sha256` et les compteurs. Une tâche
bibliographique et une tâche de droits documentaires sont communes aux
reçus du même document exact ; les tâches de passage et de rétention
restent propres à chaque reçu. Ne traiter que les tâches de statut
`missing`. Les états négatifs, concurrents, expirés, non encore valides,
les crédits non représentables et les incohérences d'édition demandent
un traitement distinct ; ne pas empiler une nouvelle décision positive
pour effacer une décision existante. Les reçus linguistiques ambigus
sont signalés sans préparer de tâches. Une portée de droits contextuels
ne peut pas être déterminée sans le contexte final et n'est pas planifiée
ici.

La revue documentaire doit vérifier les sources réelles, l'édition,
les crédits, les conditions de réutilisation et les limites du passage
pendant que ces sources sont déjà consultées hors Codex. Les notices
automatiques, le simple reçu linguistique, l'absence de droits connus
ou une bibliographie similaire ne constituent pas ces attestations.
Le plan ne certifie ni fraîcheur ni vérité documentaire.

Pour éviter de recopier les identités et les empreintes, utiliser la
réponse compacte `wikidebia-documentary-plan-reply-1`, avec
`plan_sha256` et une liste `reviews`. Chaque élément a exactement
`task_sha256`, `review` (réviseur, date, validité, URL de preuve et note)
et `decision` (tous les champs explicites de la portée décrite plus
haut). Pour un passage, omettre `edition_attestation_sha256` : Python
calcule cette empreinte depuis l'attestation d'édition explicitement
revue dans la réponse ou celle déjà applicable dans le plan. Rien
d'autre n'est déduit. Seules les tâches réellement résolues sont
renvoyées ; il est possible de rendre un lot partiel.

**Plusieurs chapitres de la même édition.** Dans la même liste `reviews`,
une entrée peut remplacer `task_sha256` par `task_sha256s` (au moins
deux tâches distinctes, toutes de type `edition` ou toutes de type
`rights_document`) et `reviewed_target_urls` (les URL exactes des
documents effectivement couverts par cette décision). Le réviseur fournit
une seule `review` complète avec les preuves communes et une seule
`decision` explicite. Pour `edition`, omettre uniquement
`decision.metadata.link`, calculé à partir du document de chaque tâche.
Les autres métadonnées et crédits doivent correspondre à tous les membres ;
des éditions différentes exigent des groupes distincts. Pour les droits,
seules des décisions positives de portée documentaire sont mutualisables ;
les exceptions contextuelles et les permissions de conservation restent
individuelles. Chaque passage conserve également sa revue propre.
Le registre enregistre les attestations ordinaires, liées aux documents
exacts et à leur reçu d'origine. Les futurs Works peuvent reprendre ces
attestations par le mécanisme portable existant. Aucun rapprochement
automatique sur un préfixe d'URL ni extension à un nouveau chapitre non
revu ; aucun nouveau format de preuve, aucune nouvelle commande.
Les conflits de décisions et les tâches devenues obsolètes gardent les
protections transactionnelles habituelles.

    python registry_transfer.py --state "$STATE" record-attestations \
        --plan "$PRIVATE/documentary-plan.json" --plan-sha256 "$PLAN_SHA" \
        --reply "$PRIVATE/documentary-reply.json" --sha256 "$REPLY_SHA"

Le fichier de réponse est canonique (même sérialisation et SHA-256 que
les autres lots, sans saut de ligne final dans l'empreinte). La version
complète `--batch` reste utilisable, avec ou sans plan, comme auparavant.
Le mode lié au plan contrôle à nouveau le registre sous transaction,
refuse les tâches hors sélection, les nouvelles décisions concurrentes
et une référence d'édition incohérente ; une répétition exacte est
idempotente. Les attestations produites sont celles du registre
existant, directement exportables en V2/V3, sans format parallèle ni
nouvelle base. Le compteur `remaining_missing_by_kind` permet de
reprendre uniquement les lacunes ; un zéro n'est pas une autorisation
de publication (des tâches peuvent être bloquées). Le cache textuel
reste soumis à `retain-passages` et à une permission explicite distincte.


### Déclenchement dans la préparation des nouveaux lots (opt-in)

Dans le parcours de campagne hors Codex, l'option de confiance
`--documentary-policy-sha256 "$TARGET_POLICY_SHA"` sur `apply` ou
`apply-many` produit directement le plan documentaire des reçus acceptés,
sans commande `plan-attestations` intermédiaire.

    python prepare_citations.py --state "$STATE" apply-many "$PRIVATE/replies.json" \
        --documentary-policy-sha256 "$TARGET_POLICY_SHA" --documentary-retention

Le site cible par défaut est `https://en.wikidebates.org` ; l'option
`--documentary-target-origin` permet un autre périmètre explicitement
configuré. `--documentary-retention` est facultative. L'empreinte de
politique provient toujours du consommateur de confiance, pas du
réviseur. Sans cette option de politique, le comportement et le format
des résultats historiques sont inchangés.

Une vague produit un seul plan, même lorsque certains paquets ont été
refusés. Seuls les reçus exacts des réponses effectivement appliquées
figurent dans le plan ; les abstentions et les paquets refusés sont
exclus. Le résultat contient le chemin privé et le résumé sous
`documentary_plan`. Le fichier canonique, écrit atomiquement sous
`outgoing/documentary-plan-<sha256>.json`, est adressé par son empreinte.
La réapplication de la même réponse déjà appliquée peut recréer ce
plan à partir des reçus exacts de ce paquet, sans relecture de la
source française ni du document anglais. Les empreintes du paquet,
la réponse identique enregistrée et les coordonnées des reçus sont
contrôlées. Si le registre a changé entre-temps, le nouveau plan
représente son état courant ; aucun ancien dossier n'est inventorié
automatiquement. Une réponse différente n'est pas une reprise valide.

La même option explicite est disponible sur `grouped_review.py apply`
et `translation_handoff.py apply` pour leurs lots propres. Ces deux
commandes conservent leur revalidation linguistique habituelle.
Le kit ne transmet pas cette option lors du parcours Codex courant.
Ce déclenchement prépare des tâches, non des attestations : il ne
consulte aucun site de droits, n'appelle aucun modèle, n'accorde
aucune autorisation, et ne publie rien.


### Mutualisation des lectures à l'intérieur d'un Work

La commande expérimentale `translation_handoff.py --state "$STATE"
--audit-budget N prepare-wave --request ... --request ... --out ...`
traite plusieurs demandes ordinaires (200 occurrences au maximum par
demande), toutes liées au même verrou français. Chaque handoff conserve
son format et son identité propres. L'auditeur et le chargeur de révisions
fraîches existants sont partagés pendant ce seul processus. Les budgets
de lecture et de recherche restent globaux. Une phase lookup-only
couvre toutes les demandes avant l'ouverture éventuelle de l'index
de recherche ; seul un reçu réellement absent peut entrer dans la
seconde phase, jamais un échec de revalidation ni un conflit. Avec
`--lookup-only`, aucun index de recherche n'est ouvert. Les identifiants
et l'unicité des occurrences épinglées sont contrôlés à l'échelle de la
vague. Les documents courants sont toujours vérifiés ; aucun cache
persistant de fraîcheur, aucune dispense inter-Works et aucune
nouvelle attestation de droits ne résultent de cette mutualisation.

Le fichier de résumé privé et son empreinte (seule sortie standard)
permettent au kit de contrôler indépendamment tous les handoffs, les
sous-ensembles de recherches et les compteurs différentiels de budget.
Un échec ne constitue pas un achèvement de la vague. Les commandes
historiques restent disponibles et le nouveau parcours n'est utilisé
qu'après activation coordonnée du kit et du pin du résolveur.
