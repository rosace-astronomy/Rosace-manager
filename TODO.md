# TODO

## Dernière mise à jour : 2026-11-28 8h40

Liste des tâches en attente du projet Rosace. Claude peut ajouter une
ligne dès qu'une nouvelle idée apparaît en conversation. **Seul
l'utilisateur supprime une ligne ou la marque `[x]` (terminée)** —
Claude peut le suggérer, jamais le faire lui-même.

## Bugs / fiabilité matérielle

- [ ] Premier pointage après le homing jugé terminé en moins d'une seconde
      (2026-12-02 20:37 UT) : juste après la synchro de `home_sync_am3`,
      `_wait_for_slew()` a vu « fini » alors que l'AM3 partait vers 10 Lac
      (41° de la cible) ; les cibles suivantes, envoyées aussitôt, ont
      chacune annulé le mouvement en cours (6 échecs en 4 s, « Slew
      aborted » côté pilote). Les pointages suivants ont été normaux. Le même
      enchaînement avait marché le 27 et le 30/10 ; le code n'a pas changé
      depuis. Comprendre (état transitoire du pilote après SYNC ? mise à
      jour Stellarmate/INDI ?) et éviter la réaction en chaîne

- [ ] Correction proposée pour le pointage jugé terminé trop tôt (analyse
      du 2026-12-03 : le pilote AM3 publie un bref état « non BUSY » juste
      après le départ du mouvement, sans doute l'état laissé par la SYNC ;
      première occurrence dans les journaux, pas de mise à jour connue du
      Stellarmate ni d'INDI) : dans `IndiMount._wait_for_slew()`, ne
      déclarer l'arrivée que si la monture n'est plus BUSY *et* est à moins
      de 10′ de la cible ; non BUSY mais loin → continuer d'attendre jusqu'à
      la limite de 60 s. Supprime aussi la cascade (un pointage n'est plus
      annulé par le suivant). Test reproduisant la séquence BUSY → bref non
      BUSY loin → BUSY. À décider : tout de suite ou après quelques nuits

- [ ] Première pose d'une série DARK (science) pas franchement noire (un
      vrai spectre visible), alors que les poses suivantes de la même série
      sont bonnes (constaté 2026-09-19) — probable pose lancée trop tôt
      après le changement de position du spectro : `set_switch(sync=True)`
      n'attend que le retour à IDLE/OK du *vecteur* de propriété, qui peut
      déjà être dans cet état avant l'envoi (rien ne le repasse à BUSY
      localement tant que le driver n'a pas confirmé). Revu le 2026-10-12
      (Vega, DARK 5×180 s) : trace de Vega dans la 1re pose ; passage du
      spectro sur DARK et lancement de la pose dans la même seconde
      (18:36:53 UTC). Une fraction de seconde de lumière suffit sur une
      étoile brillante (4 s de pose science) — attendre la confirmation du
      driver, ou une pause de stabilisation comme `light_settle_seconds`
- [ ] Redémarrage du serveur INDI (KStars relancé) en pleine session : les
      devices de la session restent perdus jusqu'à la session suivante (un
      client INDI neuf n'est créé qu'au démarrage d'une session ou d'un test
      matériel) (2026-10-13)
- [ ] Résumé et page `/be/` sans image de guidage quand le contrôle de fin
      de `stop_phd2_guiding` échoue : `summary.guide_image()` se rabat sur
      `pointing_72ed["corrected_guide_image"]`, mais `pointing_72ed`
      enregistre `guide_image` — le repli ne marche jamais (HD 206773,
      nuit du 27) ; puis `--build-validation-data --apply` (2026-10-28)

## Gros chantiers

- [ ] Passer sur le RC8 sous abri : nouvel instrument, donc nouveau profil
      matériel (`hardware_indi_<…>.yaml` : caméras, monture, spectro,
      focuser, PHD2), nouvelle config (site, noms BeSS, réglages du guidage
      `slit_x`/`slit_y`/échantillonnage, bornes de réduction, réponse
      instrumentale, raies de la lampe), étapes propres à la monture
      (`sequencer_prefix`), et validation sur le ciel (2026-10-17)
- [ ] Simplifier CLAUDE.md (232 ko, ~940 lignes ; traduction française
      dans `~/Téléchargements/CLAUDE_fr_2026-10-17_v1.0.pdf`) : y garder les
      règles, conventions et l'architecture ; déplacer l'histoire (dates,
      incidents, options écartées) vers HISTORY.md et le détail des
      algorithmes (seuils, étapes, valeurs mesurées) vers les docstrings des
      modules ; corriger au passage les phrases périmées. Section par
      section, chaque changement validé par l'utilisateur. Objectif
      indicatif : taille divisée par 3 ou 4 (2026-10-17)
- [ ] Supprimer l'étape SHARING ? Question à laisser décanter : est-elle
      encore nécessaire ? L'envoi vers BeSS se fait après validation, donc
      en différé par rapport aux observations, et la page de validation
      sera une étape de REDUCTION de `Be_stars.yaml`. Une étape SHARING
      exécutée automatiquement juste après la réduction n'aurait alors plus
      de rôle. La retirer touche la machine à états (`main.py`),
      `models.py` (casier `sharing_data`), `rosace.db`
      (`sharing_status`/`sharing_done`), la clé `sharing:` de tous les
      programmes, `sharing_plugins/`, la GUI et les tests ; même question
      pour ARCHIVE, encore un espace réservé (2026-10-17)
- [ ] Revoir où Rosace range ses fichiers : tout est sous `~/.rosace/`
      (`base_data_dir`), sauf la configuration de l'installation et ses
      profils matériels, partis dans `~/.config/rosace/` le 2026-10-25 —
      peu naturel. Réflexion de fond à mener : séparer ce qui se règle
      (configuration, profils, listes d'observation, horizon, raies de
      référence, réponse) de ce que Rosace produit (bases, journaux,
      observations, bibliothèque de darks, caches), et décider où va
      chacun (2026-10-28)

## Chantiers proposés

- [ ] Plus tard : construction automatique de l'image à chaque push
      (Forgejo Actions / GitHub Actions) — télécharger le jeu de rejeu
      demande un jeton tant que le dépôt est privé (2026-10-25)
- [ ] Démarrer les simulateurs INDI et PHD2 depuis Rosace (serveur INDI
      avec le profil « simulators », PHD2 avec son profil équivalent) pour un
      premier essai sans les avoir lancés à la main — aujourd'hui, un premier
      lancement échoue tant qu'ils ne tournent pas en tâche de fond ; leur
      installation reste à faire à part (2026-10-25)
- [ ] Sortir aussi `programs/*.yaml` du code (réglages propres à
      l'installation, comme les parts de temps de `Be_stars.yaml`) : la démo
      les utilise et le sélecteur lit tout un dossier, à concevoir (2026-10-25)
- [ ] Supprimer le backend `internal` (`sequencer_backend: internal`,
      `programs/demo.yaml`, les `_internal.py`) : la démo ne s'en sert plus.
      Basculer d'abord ses tests sur le matériel rejoué (2026-10-16)
- [ ] Flux et transparence dans la table `observations` : un résumé par
      observation, calculé par `calculate_flux` et recopié via
      `obs.measurements` — flux médian en ADU/s, dispersion du flux de
      l'étoile d'une pose à l'autre, flux de la pose la plus faible rapporté
      à la meilleure, nombre de poses mesurées / saturées, et nombre
      d'étoiles détectées dans les images de guidage ; le détail pose par
      pose reste dans `spectrum_flux` (2026-10-02). La nuit du 13 a montré
      que ce sont les bons indicateurs de nuages, et que le fond des zones de
      ciel des spectres ne l'est pas (surtout le halo de l'étoile)
      (2026-10-14)
- [ ] Documentation Sphinx (dépôt `Rosace-docs`) : ajouter le bilan de temps
      d'une nuit et `TIME_CATEGORY` — texte prêt dans
      `~/Téléchargements/sphinx_time_category.rst` (un point dans la liste des
      principes de `Modules/Module3.rst`, une courte section dans la même
      page, un paragraphe pour `Contribute.rst` quand la partie « écrire un
      plugin » sera rédigée) (2026-11-24)
- [ ] Revoir les bibliothèques "fragiles"/peu maintenues du projet — une ou
      deux repérées, probablement liées au chantier ASCOM/Windows (à
      confirmer/préciser lesquelles) (2026-09-20)
- [ ] Retraiter une observation ou toute une session (réduction relancée sur
      les fichiers existants) : un point d'entrée API REST, appelé depuis
      le GUI (2026-10-06)
- [ ] Relire la configuration sans redémarrer le serveur. Aujourd'hui
      `config.py` la lit une seule fois au démarrage, 43 modules en copient
      les valeurs à leur import, et une quarantaine de sous-plugins figent
      leur part de `SUBPLUGIN_PARAMS` en constantes de module. Recharger le
      fichier ne suffit donc pas. Options : (a) bouton « Recharger » qui
      redémarre le processus lui-même, hors session seulement (simple, perd
      l'état en mémoire : démarrage/arrêt programmés) ; (b) vraie relecture :
      lire la config au moment de l'usage plutôt qu'à l'import (refonte
      d'une cinquantaine de fichiers). Dans les deux cas, refusé pendant une
      session (2026-10-14)
- [ ] Mise au point et température. Constat : sur les médianes des 7 nuits
      du 27/09 au 29/10, FWHM du guidage +0,21″/°C (r = +0,78) et largeur de
      la trace +0,18 px/°C (r = +0,86), focuser fixe ; à l'intérieur d'une
      nuit le lien est moins net (graphe
      `~/Téléchargements/Rosace_focus_temperature_2026-09-27_2026-10-29_v1.0.pdf`).
      1) Mesures en base : enregistrer la FWHM de la trace au centre du
      capteur (mesurée par `extract`, ou au même endroit) dans les mesures
      de chaque observation, à côté du FWHM du guidage et de la
      température ; l'afficher (GUI ou export) en fonction de la
      température du focuser, pas seulement de la date (2026-09-25,
      2026-10-14).
      2) Mesure plus robuste du FWHM du guidage : pondérer la moyenne par la
      distance au centre de la fenêtre (100 % au centre, 30 % dans les
      coins).
      3) Une nuit d'essai : faire varier la position du focuser à
      température à peu près constante, pour séparer focus et turbulence.
      4) Si le lien se confirme : compensation en température du focuser
      (pas de focuser par °C) (2026-10-30)

## GUI

- [ ] Étape SEQUENCER en jaune (avertissement) quand une étape non
      bloquante échoue — backend + GUI
- [ ] Responsive design sur la GUI web (X4) pour tablette et téléphone
      (2026-09-20)
- [ ] GUI : version anglaise de l'interface (libellés, messages, menus d'aide),
      avec choix de la langue — x4js a un module de traduction (`core_i18n`)
      à regarder (2026-10-11)
- [ ] GUI : écran de gestion du catalogue (programmes, import d'étoiles
      depuis Simbad, liens, temps de pose) — aujourd'hui seulement par la
      page API `/docs` ; demandé par un utilisateur externe (2026-10-31)

## Chantiers plus lointains

- [ ] Backend ASCOM / passage sous Windows — bloqué sur l'accès à un
      environnement Windows
- [ ] Deuxième instrument ("gros télescope", ex. UVEX) — driver
      IndiUsisSpectro existant, aucun profil matériel
- [ ] INIT_SESSION / CLOSE_SESSION adaptables par observatoire : aujourd'hui
      classes fixes (seul le SCHEDULER est choisi en config) ; rôles mount /
      science_camera / focuser et ambiante lue sur le focuser en dur — pistes :
      registre comme les schedulers, ou étapes de session déclarées dans le
      YAML matériel (comme sequencer_prefix) (idée 2026-10-05)

## Petits items

- [ ] Publier la version 0.2.0.0 (nouvelles fonctions depuis 0.1.0.0 :
      placement dans la fente, `--horizon`, règle de la Lune, `A0V`, bilan
      de temps, mode salon...) : `pyproject.toml`, section `[0.2.0.0]` du
      CHANGELOG, `pip install -e`, tag `v0.2.0.0`, image Docker de démo sur
      Codeberg (2026-12-06)
- [ ] `rosace --horizon` : `view.html` ne s'ouvre pas dans Firefox installé
      en snap (refuse les dossiers cachés comme `~/.rosace`) ; ouvrir
      `last.png` avec la visionneuse d'images, ou écrire la page ailleurs
      (2026-12-02)
- [ ] Fente mesurée par `slit_xy` à Y ≈ 523,6 px le 2026-12-02 (instrument
      remonté), défaut `guiding.slit_y` = 529,3 : mettre à jour le défaut
      après quelques observations
- [ ] Réduire à nouveau 10 Lac en poses courtes du 2026-12-02 (`f1ed35e2`) :
      lampes calib/flat inversées par une erreur de branchement, séries
      mises de côté dans `lampes_inversees/` ; utiliser les séries
      `CALIB_3x3s_20261202_212023` / `FLAT_5x3s_20261202_212039`

- [ ] Supprimer `~/ROSACE/analyses/` (analyse de la réponse
      instrumentale, 3,5 Go, créé par Claude hors du dépôt) une fois le
      travail sur la RI terminé (2026-10-28)
- [ ] Écrire le vrai type de pose dans les FITS : régler `CCD_FRAME_TYPE`
      d'INDI (Light / Dark / Bias / Flat) avant chaque série, pour que
      l'en-tête dise `IMAGETYP = 'Dark Frame'` etc. — aujourd'hui toutes les
      poses sont `'Light Frame'`, y compris darks, bias, flats et lampe (utile
      à Demetra et aux autres logiciels). À valider sur le vrai matériel
      (2026-10-17)
- [ ] Liste d'observation manuelle : accepter les lignes en commentaire
      (`#` en début de ligne), ignorées sans message, dans les deux lecteurs
      (`manual_list` du sélecteur et `scheduler_rosace_2026`). Aujourd'hui
      une telle ligne est bien ignorée, mais comme ligne invalide, avec une
      ERROR dans le journal (2026-10-17)
- [ ] flat_acquisition : la lampe flat chauffe encore pendant la série — 1re
      image à 88 % des suivantes, puis +1 % jusqu'à la 5e (nuit 2026-09-25).
      Le rejet min/max du master l'écarte, mais une pause de stabilisation
      avant la série (comme light_settle_seconds de slit_xy) serait plus
      propre (idée 2026-10-07)
- [ ] Masque d'horizon trop bas vers le nord : le 2026-10-30 à 18:34 UT,
      del UMi (az 355,7°, haut. 46,9°) était dans la maison — champ en partie
      reconnu, pas d'étoile dans la fente — alors que `Horizon St-Pan.txt`
      donne 46° à cet azimut. Remesurer le bord de la maison entre ~340° et
      10° et corriger le fichier (hors session) (2026-10-30)
- [ ] Bibliothèque de darks : une option (commande `rosace`, ou bouton) pour
      copier les darks d'une nuit dans `dark_library/`, dans le dossier de
      leur température (`TempMinus5degrees`...), lue dans le nom des fichiers
      comme le fait déjà `dark_acquisition`. Aujourd'hui seul un transfert à
      la main les y met. À préciser : quelles séries (la plus récente, toutes
      les complètes), que faire d'une série déjà présente, vérification de la
      taille et de l'EXPTIME (2026-10-30)
- [ ] Liste d'observation : une commande qui vérifie à l'avance, pour une
      nuit donnée, chaque ligne fenêtrée avec les contrôles mêmes du
      sélecteur (`checks.py` : hauteur, masque d'horizon, méridien), sans
      démarrer de session. Le 2026-10-30, une trentaine de lignes RI
      (HD 172728 après 20:00, Vega après 19:55, del UMi après 19:50) étaient
      impossibles d'avance à cause du masque NO et N (2026-10-31)
- [ ] Démo : le WARNING « Replay dataset not found » (`demo_seed.py`) dit
      de construire le jeu avec `scripts/build_demo_dataset.py`, ce qu'un
      utilisateur ne peut pas faire (il faut les données de l'observatoire) ;
      il devrait renvoyer au téléchargement de la release
      `demo-data-2026-10-14` (2026-10-31)
- [ ] Documentation utilisateur de `rosace --horizon` (page Sphinx en
      anglais), une fois la commande validée sur le ciel avec la 72ED : à
      quoi elle sert, précautions (monture, Soleil), préparation, commandes
      et touches, juger une image, fichier produit et comment l'activer,
      usage de jour ; liée depuis Module2.rst (2026-11-30)

## Réduction

- [ ] Trace pas tout à fait droite : sur HD 7636 (2026-10-14), droite entre
      x ≈ 250 et 1350 (−0,12°) mais remonte d'environ 2 px au bout bleu
      (x < 200). Un seul angle (tilt) ne la décrit pas exactement : l'angle
      mesuré dépend du poids donné au bout bleu (axes d'inertie −0,09°,
      bandes −0,14°). Étudier une correction courbe, ou ignorer le bout bleu
      (2026-10-16)
- [ ] Rayons cosmiques : les traiter au prétraitement (détection sur l'image
      2D seule), en vérifiant que les raies de la lampe ne sont pas touchées
      (2026-10-09)
- [ ] Mouvement propre : le pointage (slew_72ed, pointing_72ed) place sur la
      fente la position J2000 du catalogue, sans mouvement propre. Pour Vega
      (0,35"/an), l'étoile réelle est à 9,4" de ce point en 2026 ; pour la
      plupart des étoiles Be l'effet est faible, mais certaines ont un
      mouvement propre notable. Importer pmra/pmdec de Simbad dans targets.db
      et ramener la position à la date de l'observation (2026-10-10)
- [ ] Summary et log : séparer l'écart étoile–fente en composante le long de
      la fente (sans effet sur le flux) et en travers (pertes de lumière) ;
      seule la seconde compte pour le centrage (2026-10-10)
- [ ] `guiding_stats` compte aussi les images de guidage prises après la
      perte de l'étoile : HD 212044 (nuit du 27, suivi arrêté au méridien)
      donne `GUIDRMS = 1311.26` dans le FITS livré. Limiter aux poses
      retenues par `stack`, ou signaler un guidage perdu — à discuter
      (2026-10-28)
- [ ] `--purge-simulated` ne supprime que les fichiers du haut du répertoire
      de session : les sous-répertoires de réduction des observations
      (`<nom>_<id>/`) restent (1,9 Go laissés par le salon le 2026-11-01).
      Les supprimer avec leur observation (2026-11-01)
- [ ] Réponse instrumentale et atmosphérique (RI × RA), une fois la RI
      établie par la campagne dédiée :
      1) dans le résumé de chaque observation, un graphe montrant la RI et
      les trois courbes de RA (Rayleigh, aérosols, ozone), avec la valeur
      de l'AOD utilisée ;
      2) mesurer et garder en base l'AOD de chaque A0V observée (τ₅₅₀, α,
      masse d'air, forme mesurée) (2026-11-22)
- [ ] Étoiles non Be traitées comme les Be : en fin d'observation, un
      spectre réduit et un summary PDF pour les autres programmes aussi
      (`All_stars`, `PN`, `Cataclysmic`…), qui n'ont aujourd'hui que
      `calculate_flux` et `export_demetra` — frustrant de ne pas voir le
      résultat. Bételgeuse du 2026-12-04 réduite à la main avec la chaîne
      Be : tout fonctionne (2026-12-05)
- [ ] Comprendre la lumière diffuse en fond d'image des flats : hors de la
      bande éclairée par la fente, les poses de flat reçoivent 700 à 1 200 ADU
      au-dessus du bias (5 à 6 % du signal), et sous 3950 Å le flat n'est
      presque que cette lumière. D'où vient-elle (diffusion dans le
      spectrographe, fuite de lumière du module de calibration) ? Faut-il la
      retirer du flat dans l'étape master_flat ? Analyse :
      ~/ROSACE/analyses/reponse_instrumentale/doc/rapport_flats.md (2026-11-22)
- [ ] Flat : ne s'en servir que pour les variations pixel à pixel (forme
      spectrale portée par la RI). Les poses brutes montrent que la couleur
      de la lampe de flat change : +13 % au-delà de la colonne 1000 les 12 et
      14 décembre, sur les 5 poses de chaque série, absent des poses néon ;
      cause inconnue. Ce soir la RI utilise la forme moyenne des flats de 4
      nuits (2026-12-15)
- [ ] Première pose de chaque série de flat 7 à 15 % plus faible (lampe qui
      s'allume) : une pause après l'allumage, comme pour slit_xy (2026-12-15)
- [ ] RA phase 2 : τ mesuré sur la première A0V de la nuit et gardé en base,
      au lieu de τ = 0,08 fixe (2026-12-15)
- [ ] Démo et mode salon sur la nouvelle RI (ils gardent la réponse Vega de
      Demetra, désormais suivie de l'étape atmosphere) (2026-12-15)
- [ ] RA phase 2, choix des étoiles : en hiver, les 9 CALSPEC du programme
      A0V ne couvrent que 66 à 68 % de la nuit noire à X ≤ 1,5 (trous en
      soirée et après minuit). Compléter avec des CALSPEC vers 3 h–10 h
      d'ascension droite (HD 93521, HD 37725 ? à vérifier dans le catalogue)
      et/ou utiliser les A0V dont le rougissement est déjà mesuré ; le
      planificateur a0v_scheduler devra préférer ces étoiles pour la première
      de la nuit (2026-12-15)
- [ ] Écart étoile–fente selon le côté du pilier : l'étoile est placée à
      +0,4 px (monture ouest) / −0,3 px (monture est) de la fente dès la fin
      de la stabilisation PHD2, et finit à +0,6 / −0,5 px ; saut au méridien,
      direction fixe sur le ciel (déclinaison). Fente, astrométrie, rotation
      de champ et forme des étoiles écartées (HISTORY.md 2026-12-25). La
      tolérance de stabilisation (0,8 px, 3 s) explique une partie côté ouest
      seulement : essayer 0,3 px ? chercher la cause côté est (guidage en
      déclinaison, ResistSwitch, multi-étoiles ?) (2026-12-25)
- [ ] τ mesuré (étape aerosol_depth, 2026-12-25) : après une dizaine de nuits
      claires, décider de passer `atmosphere.tau_source` à `measured`. Critères :
      deux CALSPEC d'une même nuit donnent le même τ à ±0,03 ; τ varie peu au
      cours d'une nuit claire ; réduites à nouveau avec le τ mesuré, les étoiles
      de contrôle sont meilleures qu'avec 0,08. Regarder aussi l'écart des
      mesures sur modèle A0V (couleur propre) et la comparaison avec CAMS.
      (2026-12-25)

- [ ] Glissement du champ avant le verrouillage de PHD2 : `pointing_72ed`
      calcule le déplacement du point visé sur une image prise avant le
      démarrage du guidage, alors que PHD2 se verrouille quelques secondes plus
      tard (monture non guidée entre les deux). Le 12-24, l'étoile de guidage
      avait glissé de −0,19 px en vertical côté ouest (4 observations, toujours
      négatif) et +0,05 px côté est : une partie de l'écart étoile–fente côté
      ouest. À mesurer de nouveau sur une nuit avec plus d'observations côté
      ouest ; si confirmé, reprendre une image une fois PHD2 verrouillé et
      stabilisé, et y calculer le déplacement. (2026-12-25)

- Fond de ciel (2026-12-25) : après quelques nuits avec le capteur du SM Pro (`ENV-TEMP` dans les darks et images de guidage), recalculer le coefficient de température du dark de guidage (0,14 ADU/s/°C, estimé avec `FOCUSTEM` sur 14 sessions) et comparer les deux températures. Remesurer le fond des nuits passées si utile (les images brutes sont gardées).
