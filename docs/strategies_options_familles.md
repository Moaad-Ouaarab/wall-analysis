# Stratégies d'options : trois familles par tendance

Les 18 stratégies de l'écran « Build a strategy », regroupées par la tendance qu'elles
jouent, avec pour chacune : les jambes, le sens de la prime, le risque et le gain
maximaux, la place des strikes sur les murs d'options, et le contexte du pipeline dans
lequel elle est éligible.

## Principe de lecture : deux axes indépendants

1. **La tendance choisit la famille.** Le biais est calculé à partir des tendances CT / MT / LT
   de Zonebourse, pondérées selon la distance à l'échéance dominante (CT pèse plus quand
   l'échéance est proche, LT quand elle est lointaine). Trois familles : haussière,
   baissière, neutre / range.
2. **Le classement choisit, dans la famille, le côté de la prime.** `PRIME À VENDRE`
   (IV chère vs HV, régime gamma amorti) n'autorise que les stratégies qui encaissent la
   prime. `PRIME À ACHETER` (IV bon marché, régime amplifié) n'autorise que celles qui la
   paient. Le classement n'est jamais une direction.
3. **Les murs fixent les strikes, l'échéance dominante fixe l'échéance.** Le put wall joue
   le rôle de support, le call wall celui de résistance. Une jambe vendue se place sur le
   mur ou au-delà, jamais entre le spot et le mur. Une jambe achetée directionnelle se
   place près du spot et vise le mur opposé.

Conventions des tableaux : K = strike, « largeur » = écart entre les deux strikes d'un
spread, « prime » = débit payé ou crédit encaissé. Les risques sont donnés par action
(multiplier par 100 par contrat).

---

## Famille 1 — HAUSSIÈRE (flèche verte)

On attend que le spot monte, ou au moins qu'il ne casse pas le support. Le put wall est
le niveau à défendre, le call wall l'objectif ou le plafond.

| Stratégie | Jambes | Prime | Risque max | Gain max | Où sur les murs | Éligible quand |
|---|---|---|---|---|---|---|
| **Long call** | achat call K | payée | prime | illimité | K ATM ou 1er strike ITM, sous le call wall ; objectif = call wall | ACHETER, 3 tendances alignées, call wall à plus de 2 % |
| **Bull call spread** | achat call K1, vente call K2 > K1 | payée (réduite par la vente) | débit | largeur − débit | K2 = call wall | ACHETER, objectif borné par le mur, IV un peu moins basse |
| **Protective put** | actions + achat put K | payée | spot − K + prime | illimité | K = put wall | ACHETER, actions détenues, protéger un repli CT dans une tendance MT/LT haussière |
| **Cash secured put** (short put) | vente put K, cash bloqué = K × 100 | encaissée | K − prime (si assignation, perte jusqu'à 0) | prime | K = put wall, ou 1 strike sous si pas de confluence | VENDRE, support confluent, acceptation de recevoir les actions |
| **Bull put spread** | vente put K2, achat put K1 < K2 | encaissée | largeur − crédit | crédit | K2 = put wall, K1 = 2 à 5 % plus bas | VENDRE, sans vouloir les actions, capital limité |
| **Covered call** | actions + vente call K | encaissée | spot − prime (actions) | K − spot + prime | K = call wall | VENDRE, actions détenues, haussier modéré ; gain plafonné au mur |

Notes :
- Short put et cash secured put sont la même position ; la version « cash secured »
  impose la trésorerie pour l'assignation et c'est la seule jambe nue admise côté put.
- Covered call et bull put spread partagent le même profil (gain plafonné, perte au-delà
  du mur) ; le choix dépend de la détention des actions.
- En « repli dans la tendance » (CT baissière, MT/LT haussières), l'entrée attend le
  support CT et la structure est bornée (bull put spread plutôt que put nu).

---

## Famille 2 — BAISSIÈRE (flèche rouge)

On attend que le spot baisse, ou au moins qu'il ne franchisse pas la résistance. Le call
wall est le niveau à défendre, le put wall l'objectif.

| Stratégie | Jambes | Prime | Risque max | Gain max | Où sur les murs | Éligible quand |
|---|---|---|---|---|---|---|
| **Long put** | achat put K | payée | prime | K − prime (spot à 0) | K ATM ou 1er strike ITM, au-dessus du put wall ; objectif = put wall | ACHETER, 3 tendances alignées, put wall à plus de 2 % |
| **Bear put spread** | achat put K2, vente put K1 < K2 | payée (réduite) | débit | largeur − débit | K1 = put wall | ACHETER, objectif borné par le put wall |
| **Bear call spread** | vente call K1, achat call K2 > K1 | encaissée | largeur − crédit | crédit | K1 = call wall, K2 = 2 à 5 % plus haut | VENDRE, résistance confluente, spot sous le call wall de plus de 2 % |
| **Short call** | vente call K | encaissée | **illimité** si nu ; borné par les actions si couvert | prime | K = call wall ou 1 strike au-dessus | VENDRE, **uniquement couvert par les actions** (= covered call à biais baissier) |

Notes :
- Le short call nu est hors plan : risque illimité, et le call wall peut se dissoudre
  sans prévenir. Sa version admise est couverte, ou transformée en bear call spread.
- Le bear put spread est l'achat de prime le plus sobre pour viser le put wall : la
  jambe vendue au mur finance une partie du débit, et le mur borne de toute façon la
  trajectoire.

---

## Famille 3 — NEUTRE / RANGE (icône grise)

On attend que le spot reste entre le put wall et le call wall (vente de prime), ou au
contraire qu'il sorte brutalement d'une compression entre deux murs proches (achat de
prime). C'est la famille où les deux murs servent en même temps.

| Stratégie | Jambes | Prime | Risque max | Gain max | Où sur les murs | Éligible quand |
|---|---|---|---|---|---|---|
| **Iron condor** | bull put spread (vente put K2, achat put K1) + bear call spread (vente call K3, achat call K4) | encaissée | largeur d'un côté − crédit total | crédit total | K2 = put wall, K3 = call wall, ailes 2 à 5 % au-delà | VENDRE, spot entre les murs, écart entre murs ≥ 6 % du spot |
| **Short straddle** | vente call K + vente put K, K = spot | encaissée (double) | **illimité** | prime totale | points morts = spot ± primes ; doivent rester à l'intérieur des murs | VENDRE, p_touch des deux murs < 0,40 et dte ≤ 30 ; à borner en pratique (ailes) |
| **Long call butterfly** | achat call K1, vente 2 calls K2, achat call K3 (K1 < K2 < K3 équidistants) | payée (faible) | débit | (K2 − K1) − débit | K2 = mur le plus proche du spot (pari de « pin ») | VENDRE côté exposition (véga court) malgré le débit ; spot attendu collé au mur à l'échéance dominante ; murs trop serrés pour un condor |
| **Covered combination** | actions + vente call K_c + vente put K_p | encaissée (double) | spot + K_p − primes (assignation du put : la ligne double) | K_c − spot + primes | K_c = call wall, K_p = put wall | VENDRE, actions détenues, trésorerie pour doubler la ligne au put wall |
| **Collar** | actions + achat put K_p + vente call K_c | ≈ nulle (le call paie le put) | spot − K_p ± coût net | K_c − spot ± coût net | K_p = put wall, K_c = call wall | Couverture, actions détenues, neutre à haussier borné ; pas un pari sur la prime |
| **Long straddle** | achat call K + achat put K, K = spot | payée (double) | primes | illimité | points morts = spot ± primes ; objectifs = les deux murs | ACHETER, compression (deux murs à moins de 5 % du spot), tendances divergentes, échéance ≥ dominante + 30 j |
| **Calendar spread** | vente option échéance courte K + achat même option échéance longue K | payée | débit | maximal si spot = K à l'échéance courte | K = mur le plus proche du spot ; échéance courte = échéance dominante, longue = la suivante | ACHETER (véga long sur l'échéance longue), spot attendu ancré au mur jusqu'à l'échéance dominante |

Notes :
- Le butterfly est un débit mais une exposition courte en volatilité : il est classé côté
  VENDRE parce qu'il gagne si le spot ne bouge pas. C'est le substitut du condor quand
  l'écart entre les murs est trop étroit.
- Le collar n'est pas une stratégie de prime : c'est une assurance à coût nul sur des
  actions, bornée par les deux murs. Il remplace le covered call quand la tendance CT
  inquiète.
- Le calendar exploite l'échéance dominante : la jambe vendue expire quand l'ancrage est
  maximal, la jambe achetée survit à la dissolution du mur.
- Le short straddle nu cumule le risque illimité des deux côtés ; dans le pipeline il n'est
  admis que sous conditions strictes et avec des ailes, ce qui en fait de facto un iron
  condor resserré.

---

## Table de routage : biais × classement

| Biais | PRIME À VENDRE | PRIME À ACHETER |
|---|---|---|
| HAUSSIER | Cash secured put ; Bull put spread ; Covered call (actions détenues) | Long call ; Bull call spread ; Protective put (actions détenues) |
| BAISSIER | Bear call spread ; Short call uniquement couvert (actions détenues) | Long put ; Bear put spread |
| NEUTRE | Iron condor ; Long call butterfly ; Covered combination (actions détenues) ; Collar (actions détenues) ; Short straddle sous conditions | Long straddle ; Calendar spread |

Les 18 stratégies apparaissent chacune une fois. Short put et cash secured put comptent
pour deux entrées de l'écran mais une seule position.

## Table des strikes : quelle jambe sur quel mur

| Jambe | Niveau | Ajustement |
|---|---|---|
| Put vendu | put wall | 1 strike sous le mur si pas de confluence avec un support, ou si l'alerte vise le côté put |
| Call vendu | call wall | 1 strike au-dessus si pas de confluence avec une résistance, ou si l'alerte vise le côté call |
| Put / call acheté de protection (aile) | 2 à 5 % au-delà de la jambe vendue | arrondi au strike liquide |
| Call acheté directionnel | ATM ou 1er strike ITM | jamais au-dessus du call wall |
| Put acheté directionnel | ATM ou 1er strike ITM | jamais sous le put wall |
| Jambe vendue d'un spread directionnel | mur-cible (call wall en haussier, put wall en baissier) | — |
| Corps du butterfly (2 calls vendus) | mur le plus proche du spot | ailes équidistantes |
| Strike d'un straddle | spot | points morts à comparer aux murs |
| Strike d'un calendar | mur le plus proche du spot | échéance courte = dominante |

Échéance : vendeur → échéance dominante si 14 à 45 DTE (sinon la mensuelle suivante ≥ 21
DTE) ; acheteur → au moins 30 jours après l'échéance dominante.

## Grille de choix rapide

1. **Classement ?** `PRIME À VENDRE` → colonne de gauche ; `PRIME À ACHETER` → colonne de
   droite ; autre → abstention.
2. **Biais pondéré ?** Score des tendances CT / MT / LT pondéré par la distance à
   l'échéance dominante : ≥ +0,5 haussier, ≤ −0,5 baissier, sinon neutre. CT contre MT
   et LT → « repli dans la tendance » : sens MT/LT, entrée au niveau CT, structure bornée.
3. **Actions détenues ?** OUI ouvre covered call, protective put, collar, covered
   combination, short call couvert. NON les ferme.
4. **Écart entre les murs ?** Vendeur neutre : ≥ 6 % du spot → iron condor ; < 6 % →
   butterfly ou abstention. Acheteur neutre : < 5 % → long straddle ; sinon calendar.
5. **DTE de l'échéance dominante ?** < 14 : vendeur sur la mensuelle suivante et taille
   réduite ; 14 à 45 : échéance dominante ; > 45 : échéance dominante, surveiller le
   déplacement du mur sur deux relevés.

Ces règles sont celles du system prompt de `prompts/trading_plan_agent.md` ; les deux
documents doivent rester alignés.
