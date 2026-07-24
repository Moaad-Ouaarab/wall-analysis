/*==============================================================*/
/* OPTIONCHART v3 — Architecture Flow-centrée, mur unique       */
/* Chaque ligne de OPTIONS_FLOW = 1 signal candidat             */
/*                                                              */
/* v3 : sélection du mur PERTINENT (le plus proche du spot en   */
/*      unités d'Expected Move), quel que soit son type.        */
/*      Les colonnes deviennent génériques : wall_strike,       */
/*      wall_dte, norm_dist_wall... et wall_option_type dit     */
/*      s'il s'agit d'un CALL ou d'un PUT.                      */
/*==============================================================*/


/*--------------------------------------------------------------*/
/* MODULE 0 — PARAMETRES                                        */
/*--------------------------------------------------------------*/

/* --- Filtres d'entrée sur les flux --- */
%let min_premium         = 100000;   /* prime minimale du flux        */
%let max_dte             = 60;       /* horizon maximal du flux       */
%let sweep_only          = 0;        /* 1 = ne garder que les sweeps  */
%let block_only          = 0;        /* 1 = ne garder que les blocks  */

/* --- Filtres de qualité sur le ticker --- */
%let min_cap             = 10000000000;
%let min_opt_vol         = 50000;
%let min_oi              = 1000000;

/* --- Paramètres des murs --- */
%let wall_radius         = 30;       /* % max spot <-> wall           */
%let max_wall_dte        = 60;       /* exclut les LEAPS              */
%let near_em_mult        = 1.5;      /* seuil near_wall en EM         */
%let near_dte_max        = 21;

/* --- Valeur temps --- */
%let min_time_value_pct  = 5;        /* % minimal de valeur temps     */
%let drop_stock_proxy    = 1;        /* 1 = supprimer, 0 = flaguer    */


/*--------------------------------------------------------------*/
/* MODULE 1 — FLOW_BASE : le point de départ                    */
/*--------------------------------------------------------------*/
data flow_base;
    set options_flow;
    length option_type $4 sentiment $10 flow_type $12;

    option_type = upcase(option_type);
    sentiment   = lowcase(sentiment);

    /* Normalisation des montants */
    if vtype(total_value) = 'C'
        then total_value_num = input(compress(total_value, '$, '), best32.);
        else total_value_num = total_value;

    /* Type d'exécution */
    flow_type = upcase(type);
    is_sweep  = (index(flow_type, 'SWEEP') > 0);
    is_block  = (index(flow_type, 'BLOCK') > 0);

    /* Filtres d'entrée */
   
    if not missing(dte) and dte > &max_dte then delete;
    %if &sweep_only %then %do; if not is_sweep then delete; %end;
    %if &block_only %then %do; if not is_block then delete; %end;

    signal_id = _n_;

    format total_value_num dollar20.2
           expiration_date date9.;
run;


/*--------------------------------------------------------------*/
/* MODULE 2 — WALLS                                             */
/* Les deux murs sont toujours calculés ici : la sélection du    */
/* mur pertinent se fait au Module 4, une fois l'Expected Move   */
/* connu.                                                        */
/*--------------------------------------------------------------*/
proc sql;
    create table wall_candidates as
    select
        c.ticker,
        upcase(c.option_type)  as option_type length=4,
        c.strike,
        c.open_interest,
        c.dte,
        c.expiration_date,
        t.underlying_price,
        abs(c.strike - t.underlying_price) / t.underlying_price * 100
            as strike_distance_pct
    from HIGHEST_OP_INTEREST_BY_CONTRACT as c
    inner join most_active_options_by_ticker as t
        on c.ticker = t.ticker
    where t.underlying_price > 0
      and c.dte <= &max_wall_dte
      and calculated strike_distance_pct <= &wall_radius;
quit;

proc sort data=wall_candidates;
    by ticker option_type descending open_interest;
run;

data walls(keep=ticker call_wall_strike call_wall_oi call_wall_dte
                call_wall_exp  put_wall_strike  put_wall_oi
                put_wall_dte   put_wall_exp);
    set wall_candidates;
    by ticker option_type;
    retain call_wall_strike call_wall_oi call_wall_dte call_wall_exp
           put_wall_strike  put_wall_oi  put_wall_dte  put_wall_exp;

    if first.ticker then call missing(call_wall_strike, call_wall_oi,
        call_wall_dte, call_wall_exp, put_wall_strike, put_wall_oi,
        put_wall_dte, put_wall_exp);

    if first.option_type then do;
        if option_type = 'CALL' then do;
            call_wall_strike = strike; call_wall_oi  = open_interest;
            call_wall_dte    = dte;    call_wall_exp = expiration_date;
        end;
        else if option_type = 'PUT' then do;
            put_wall_strike = strike;  put_wall_oi  = open_interest;
            put_wall_dte    = dte;     put_wall_exp = expiration_date;
        end;
    end;

    if last.ticker then output;
    format call_wall_exp put_wall_exp date9.;
run;


/*--------------------------------------------------------------*/
/* MODULE 3 — ENRICHISSEMENT UNIQUE                             */
/*--------------------------------------------------------------*/
proc sql;
    create table flow_enriched as
    select
        f.*,

        /* Contexte ticker */
        t.ticker_name,
        t.ticker_type,
        t.underlying_price,
        t.implied_volatility_30d,
        t.iv_rank,
        t.options_volume,
        t.open_interest          as ticker_oi,
        t.volume_put_call_ratio,
        t.open_interest_put_call_ratio,
        cap.capitalisation,

        /* Régime de volatilité */
        (hi.ticker is not null) as high_iv_flag,
        (lo.ticker is not null) as low_iv_flag,

        /* Les deux murs (temporaires, consommés au Module 4) */
        w.call_wall_strike, w.call_wall_oi, w.call_wall_dte, w.call_wall_exp,
        w.put_wall_strike,  w.put_wall_oi,  w.put_wall_dte,  w.put_wall_exp,

        /* Liquidité du contrat exact */
        mac.options_volume        as contract_volume,
        mac.open_interest as contract_oi,
        case when mac.open_interest > 0
             then mac.options_volume / mac.open_interest
             else . end   as contract_vol_oi,

        /* Caractère inhabituel */
        (uoc.ticker is not null) as unusual_flag,
        case when uoc.open_interest > 0
             then uoc.options_volume / uoc.open_interest
             else . end   as unusual_vol_oi

    from flow_base as f

    inner join most_active_options_by_ticker as t
        on f.ticker = t.ticker

    left join S_p_2026_05_26 as cap
        on f.ticker = cap.ticker

    left join (select distinct ticker from high_iv_rank_stocks) as hi
        on f.ticker = hi.ticker

    left join (select distinct ticker from low_iv_rank_stocks) as lo
        on f.ticker = lo.ticker

    left join walls as w
        on f.ticker = w.ticker

    left join most_active_options_by_contract as mac
        on  f.ticker            = mac.ticker
        and f.option_type       = upcase(mac.option_type)
        and round(f.strike,.01) = round(mac.strike,.01)
        and f.expiration_date   = mac.expiration_date

    left join unusual_options_contracts as uoc
        on  f.ticker            = uoc.ticker
        and f.option_type       = upcase(uoc.option_type)
        and round(f.strike,.01) = round(uoc.strike,.01)
        and f.expiration_date   = uoc.expiration_date

    where cap.capitalisation >= &min_cap
      and t.options_volume   >= &min_opt_vol
      and t.open_interest    >= &min_oi;
quit;


/*--------------------------------------------------------------*/
/* MODULE 4 — INDICATEURS ET SELECTION DU MUR PERTINENT         */
/*--------------------------------------------------------------*/
data flow_indicators;
    set flow_enriched;
    length wall_option_type $4 wall_type $10 wall_position $12
           wall_context $20;

    /*==========================================================*/
    /* 4.1 VALEUR TEMPS                                         */
    /*==========================================================*/
    if option_type = 'CALL'
        then intrinsic_value = max(0, underlying_price - strike);
        else intrinsic_value = max(0, strike - underlying_price);

    time_value = average_price - intrinsic_value;

    if average_price > 0
        then time_value_pct = time_value / average_price * 100;
        else time_value_pct = .;

    is_stock_proxy = (time_value_pct < &min_time_value_pct
                      and not missing(time_value_pct));

    /*==========================================================*/
    /* 4.2 EXPECTED MOVE JOURNALIER                             */
    /*==========================================================*/
    iv_dec = implied_volatility_30d / 100;
    if underlying_price > 0 and iv_dec > 0
        then expected_move_1d = underlying_price * iv_dec / sqrt(252);
        else expected_move_1d = .;

    /*==========================================================*/
    /* 4.3 DISTANCES AUX DEUX MURS (calcul intermédiaire)       */
    /* Nécessaire pour comparer et choisir le mur pertinent.    */
    /*==========================================================*/
    if expected_move_1d > 0 then do;
        if not missing(call_wall_strike) then
            _nd_call = abs(underlying_price - call_wall_strike)
                       / expected_move_1d;
        if not missing(put_wall_strike) then
            _nd_put  = abs(underlying_price - put_wall_strike)
                       / expected_move_1d;
    end;

    /*==========================================================*/
    /* 4.4 SELECTION DU MUR PERTINENT                           */
    /* Règle : score = distance normalisée x racine(DTE).       */
    /* Un mur lointain dans le temps pèse moins sur le prix     */
    /* d'aujourd'hui, même s'il est proche en niveau.           */
    /* Le mur au score le plus bas est retenu.                  */
    /*==========================================================*/
    if not missing(_nd_call) and call_wall_dte > 0 then
        _score_call = _nd_call * sqrt(call_wall_dte);
    if not missing(_nd_put)  and put_wall_dte  > 0 then
        _score_put  = _nd_put  * sqrt(put_wall_dte);

    if not missing(_score_call)
       and (missing(_score_put) or _score_call <= _score_put)
    then do;
        wall_type        = 'CALL_WALL';
        wall_option_type = 'CALL';
        wall_strike      = call_wall_strike;
        wall_oi          = call_wall_oi;
        wall_dte         = call_wall_dte;
        wall_exp         = call_wall_exp;
        norm_dist_wall   = _nd_call;
        wall_score       = _score_call;
    end;
    else if not missing(_score_put) then do;
        wall_type        = 'PUT_WALL';
        wall_option_type = 'PUT';
        wall_strike      = put_wall_strike;
        wall_oi          = put_wall_oi;
        wall_dte         = put_wall_dte;
        wall_exp         = put_wall_exp;
        norm_dist_wall   = _nd_put;
        wall_score       = _score_put;
    end;
    else do;
        wall_type        = 'AUCUN';
        wall_option_type = '';
        call missing(wall_strike, wall_oi, wall_dte, wall_exp,
                     norm_dist_wall, wall_score);
    end;

/*==========================================================*/
    /* 4.5 DISTANCE SIGNEE ET POSITION DU SPOT                  */
    /*==========================================================*/
    if underlying_price > 0 and not missing(wall_strike) then
        dist_wall_pct = (wall_strike - underlying_price)
                        / underlying_price * 100;

    if not missing(wall_strike) then do;
        if underlying_price < wall_strike      then wall_position = 'SPOT_SOUS';
        else if underlying_price > wall_strike then wall_position = 'SPOT_AU_DESSUS';
        else                                        wall_position = 'SPOT_AU_MUR';
    end;

    wall_franchi = (   (wall_option_type = 'CALL' and underlying_price > wall_strike)
                    or (wall_option_type = 'PUT'  and underlying_price < wall_strike));

    /*==========================================================*/
    /* 4.6 PROXIMITE EFFECTIVE                                  */
    /*==========================================================*/
    near_wall = (not missing(norm_dist_wall)
                 and norm_dist_wall <= &near_em_mult
                 );

    /*==========================================================*/
    /* 4.7 POSITIONNEMENT DU FLUX PAR RAPPORT AU MUR            */
    /*==========================================================*/
    if missing(wall_strike) then wall_context = 'SANS_MUR';
    else if round(strike,.01) = round(wall_strike,.01)
        then wall_context = 'AU_MUR';
    else if strike > wall_strike
        then wall_context = 'AU_DESSUS_MUR';
    else wall_context = 'SOUS_MUR';

    at_wall = (wall_context = 'AU_MUR');

    /* Le flux et le mur portent-ils le même type d'option ?     */
    same_type = (option_type = wall_option_type);

    /*==========================================================*/
    /* 4.8 FLAGS VOLATILITE ET FORCE DU MUR                     */
    /*==========================================================*/
    iv_rank_flag = (iv_rank >= 50);

    if ticker_oi > 0 and not missing(wall_oi) then
        wall_strength = wall_oi / ticker_oi;

    /*==========================================================*/
    /* 4.9 EXCLUSION DES SUBSTITUTS D'ACTIONS                   */
    /*==========================================================*/
    %if &drop_stock_proxy %then %do;
        if is_stock_proxy then delete;
    %end;

    format expected_move_1d 8.2
           intrinsic_value time_value 8.2
           time_value_pct 6.2
           dist_wall_pct
           norm_dist_wall 8.2
           wall_strength 8.6
           wall_exp date9.;

    drop iv_dec _nd_call _nd_put _score_call _score_put
         call_wall_strike call_wall_oi call_wall_dte call_wall_exp
         put_wall_strike  put_wall_oi  put_wall_dte  put_wall_exp;
run;

/*==============================================================*/
/* MODULE 5bis — VERDICT SUR LE MUR                             */
/*                                                              */
/* Question : le mur sera-t-il defendu ou casse ?               */
/* Methode  : agreger les flux dans un rayon de +/- N EM autour */
/*            du mur, les classer en camp ATTAQUE ou DEFENSE    */
/*            selon le type d'option et le sens d'execution,    */
/*            puis comparer les montants engages.               */
/*==============================================================*/


/*--------------------------------------------------------------*/
/* 5bis.0 — PARAMETRES                                          */
/* A remonter dans le MODULE 0 si vous preferez tout centraliser */
/*--------------------------------------------------------------*/
%let wall_radius_em   = 3;      /* rayon d'analyse autour du mur   */
%let side_threshold   = 0.6;    /* seuil ACHAT (1-x pour VENTE)    */
%let decay_em         = 2;      /* decroissance du poids par EM    */
%let min_flux_verdict = 3;      /* nb minimal de flux pour trancher */


/*--------------------------------------------------------------*/
/* 5bis.1 — SENS D'EXECUTION ET CAMP DU FLUX                    */
/*--------------------------------------------------------------*/
data flow_sided;
    set flow_indicators;
    length trade_side $6 camp $12;

    /*==========================================================*/
    /* Sens d'execution : position du prix paye dans le spread  */
    /* 1,0 = execute a l'ask (acheteur agressif)                */
    /* 0,0 = execute au bid  (vendeur agressif)                 */
    /*==========================================================*/
    if ask_at_execution > bid_at_execution then
        position_ratio = (average_price - bid_at_execution)
                         / (ask_at_execution - bid_at_execution);
    else position_ratio = 0.5;

    /* Bornage : une execution hors spread reste un extreme     */
    position_ratio = min(max(position_ratio, 0), 1);

    if      position_ratio >= &side_threshold        then trade_side = 'ACHAT';
    else if position_ratio <= (1 - &side_threshold)  then trade_side = 'VENTE';
    else                                                  trade_side = 'MILIEU';

    /*==========================================================*/
    /* Perimetre : le flux est-il dans le rayon d'analyse ?      */
    /*==========================================================*/
    if not missing(wall_strike) and expected_move_1d > 0 then
        dist_flux_mur_em = abs(strike - wall_strike) / expected_move_1d;

    dans_rayon = (not missing(dist_flux_mur_em)
                  and dist_flux_mur_em <= &wall_radius_em);

    /*==========================================================*/
    /* Poids : un flux perd de son influence en s'eloignant     */
    /* 0 EM -> 1,00  |  1 EM -> 0,61  |  3 EM -> 0,22           */
    /*==========================================================*/
    if dans_rayon then poids_flux = exp(-dist_flux_mur_em / &decay_em);
    else poids_flux = 0;

    /*==========================================================*/
    /* CAMP DU FLUX                                             */
    /*                                                          */
    /* CALL_WALL = resistance au-dessus du prix                 */
    /*   ATTAQUE (casser) : call achete au-dela                 */
    /*                      put vendu au-dela                   */
    /*   DEFENSE (tenir)  : call vendu au-dela                  */
    /*                      put achete en deca                  */
    /*                                                          */
    /* PUT_WALL = support sous le prix                          */
    /*   ATTAQUE (casser) : put achete en deca                  */
    /*                      call vendu en deca                  */
    /*   DEFENSE (tenir)  : put vendu en deca                   */
    /*                      call achete au-dela                 */
    /*==========================================================*/
    camp = 'HORS_JEU';

    if dans_rayon and trade_side ne 'MILIEU' then do;

        /*--- Resistance ---*/
        if wall_type = 'CALL_WALL' then do;
            if option_type = 'CALL' then do;
                if      trade_side = 'ACHAT' then camp = 'ATTAQUE';
                else if trade_side = 'VENTE' then camp = 'DEFENSE';
            end;
            else if option_type = 'PUT' then do;
                if      trade_side = 'VENTE' then camp = 'ATTAQUE';
                else if trade_side = 'ACHAT' then camp = 'DEFENSE';
            end;
        end;

        /*--- Support ---*/
        else if wall_type = 'PUT_WALL' then do;
            if option_type = 'PUT' then do;
                if      trade_side = 'ACHAT' then camp = 'ATTAQUE';
                else if trade_side = 'VENTE' then camp = 'DEFENSE';
            end;
            else if option_type = 'CALL' then do;
                if      trade_side = 'VENTE' then camp = 'ATTAQUE';
                else if trade_side = 'ACHAT' then camp = 'DEFENSE';
            end;
        end;
    end;
    else if dans_rayon and trade_side = 'MILIEU' then camp = 'INDETERMINE';

    /*==========================================================*/
    /* Contributions ponderees                                  */
    /*==========================================================*/
    val_attaque  = (camp = 'ATTAQUE') * total_value_num * poids_flux;
    val_defense  = (camp = 'DEFENSE') * total_value_num * poids_flux;
    ctr_attaque  = (camp = 'ATTAQUE') * total_size      * poids_flux;
    ctr_defense  = (camp = 'DEFENSE') * total_size      * poids_flux;

    format position_ratio 6.3
           dist_flux_mur_em poids_flux 6.3
           val_attaque val_defense dollar20.2;
run;


/*--------------------------------------------------------------*/
/* 5bis.2 — AGREGATION PAR TICKER                               */
/*--------------------------------------------------------------*/
proc sql;
    create table wall_agg as
    select
        ticker,
        max(ticker_name)        as ticker_name  length=40,
        max(underlying_price)   as spot,
        max(wall_type)          as wall_type    length=10,
        max(wall_option_type)   as wall_option_type length=4,
        max(wall_strike)        as wall_strike,
        max(wall_oi)            as wall_oi,
        max(wall_dte)           as wall_dte,
        max(norm_dist_wall)     as norm_dist_wall,
        max(wall_score)         as wall_score,
        max(near_wall)          as near_wall,
        max(expected_move_1d)   as expected_move_1d,
        max(iv_rank)            as iv_rank,

        /* Volumetrie du perimetre */
        sum(dans_rayon)                       as n_flux_rayon,
        sum(camp = 'ATTAQUE')                 as n_attaque,
        sum(camp = 'DEFENSE')                 as n_defense,
        sum(camp = 'INDETERMINE')             as n_indetermine,

        /* Montants ponderes */
        sum(val_attaque)                      as flow_attaque,
        sum(val_defense)                      as flow_defense,

        /* Contrats ponderes */
        sum(ctr_attaque)                      as size_attaque,
        sum(ctr_defense)                      as size_defense,

        /* Flux exactement au strike du mur */
        sum(at_wall)                          as n_au_mur,
        sum(at_wall * total_value_num)        as flow_au_mur

    from flow_sided
    where wall_type ne 'AUCUN'
    group by ticker;
quit;


/*--------------------------------------------------------------*/
/* 5bis.3 — VERDICT                                             */
/*--------------------------------------------------------------*/
data WALL_VERDICT;
    set wall_agg;
    length verdict $28 conviction $10 coherence $14;

    /*--- Ratio principal : sur les montants ---*/
    if flow_defense > 0 then
        ratio_ad = flow_attaque / flow_defense;
    else if flow_attaque > 0 then
        ratio_ad = 99;                    /* defense nulle */
    else ratio_ad = .;

    /*--- Ratio de controle : sur les contrats ---*/
    if size_defense > 0 then
        ratio_ad_size = size_attaque / size_defense;
    else if size_attaque > 0 then
        ratio_ad_size = 99;
    else ratio_ad_size = .;

    /*--- Part de l'attaque dans le flux qualifie ---*/
    flow_total_qualifie = flow_attaque + flow_defense;
    if flow_total_qualifie > 0 then
        part_attaque = flow_attaque / flow_total_qualifie * 100;

    /*==========================================================*/
    /* VERDICT                                                  */
    /*==========================================================*/
    n_flux_qualifie = n_attaque + n_defense;

    if n_flux_qualifie < &min_flux_verdict then
        verdict = 'Donnees insuffisantes';

    else if ratio_ad >= 2.0 then do;
        if wall_type = 'CALL_WALL' then verdict = 'Resistance menacee';
        else                            verdict = 'Support menace';
    end;

    else if ratio_ad >= 1.2 then do;
        if wall_type = 'CALL_WALL' then verdict = 'Resistance fragile';
        else                            verdict = 'Support fragile';
    end;

    else if ratio_ad >= 0.8 then
        verdict = 'Equilibre';

    else if ratio_ad >= 0.5 then do;
        if wall_type = 'CALL_WALL' then verdict = 'Resistance tenue';
        else                            verdict = 'Support tenu';
    end;

    else if not missing(ratio_ad) then do;
        if wall_type = 'CALL_WALL' then verdict = 'Resistance solide';
        else                            verdict = 'Support solide';
    end;

    else verdict = 'Aucun flux qualifie';

    /*==========================================================*/
    /* CONVICTION : combien de flux, quel montant, quelle       */
    /* proximite du mur                                         */
    /*==========================================================*/
    score_conviction = 0;
    if n_flux_qualifie >= 20      then score_conviction + 40;
    else if n_flux_qualifie >= 10 then score_conviction + 30;
    else if n_flux_qualifie >= 5  then score_conviction + 20;
    else                               score_conviction + 10;

    if flow_total_qualifie >= 20000000     then score_conviction + 30;
    else if flow_total_qualifie >= 5000000 then score_conviction + 20;
    else if flow_total_qualifie >= 1000000 then score_conviction + 10;

    if near_wall  then score_conviction + 20;
    if n_au_mur   then score_conviction + 10;

    if      score_conviction >= 70 then conviction = 'FORTE';
    else if score_conviction >= 45 then conviction = 'MOYENNE';
    else                                conviction = 'FAIBLE';

    /*==========================================================*/
    /* COHERENCE montant / contrats                             */
    /* Une divergence signale quelques gros achats chers face   */
    /* a une multitude de ventes bon marche, ou l'inverse.      */
    /*==========================================================*/
    if missing(ratio_ad) or missing(ratio_ad_size) then
        coherence = 'ND';
    else if (ratio_ad >= 1 and ratio_ad_size >= 1)
         or (ratio_ad <  1 and ratio_ad_size <  1) then
        coherence = 'CONFIRME';
    else
        coherence = 'DIVERGENT';

    format flow_attaque flow_defense flow_total_qualifie
           flow_au_mur dollar20.2
           ratio_ad ratio_ad_size 8.2
           part_attaque 6.1
           spot wall_strike expected_move_1d 8.2
           norm_dist_wall wall_score 6.2;
run;

proc sort data=WALL_VERDICT;
    by descending score_conviction wall_score;
run;


/*--------------------------------------------------------------*/
/* 5bis.4 — RETOUR DU VERDICT SUR LES FLUX                      */
/* flow_scored remplace flow_indicators en entree du Module 5    */
/*--------------------------------------------------------------*/
proc sql;
    create table flow_scored as
    select
        f.*,
        v.verdict,
        v.conviction,
        v.coherence,
        v.ratio_ad,
        v.part_attaque,
        v.n_flux_qualifie,
        v.flow_attaque   as tk_flow_attaque,
        v.flow_defense   as tk_flow_defense
    from flow_sided as f
    left join WALL_VERDICT as v
        on f.ticker = v.ticker;
quit;


/*--------------------------------------------------------------*/
/* 5bis.5 — RESTITUTION                                         */
/*--------------------------------------------------------------*/
proc sql;
    title "Verdict sur les murs — tries par conviction";
    select
        ticker,
        wall_type          label='Mur',
        wall_strike        label='Strike',
        wall_dte           label='DTE',
        norm_dist_wall     label='Dist EM',
        n_attaque          label='N att',
        n_defense          label='N def',
        flow_attaque       label='Flux attaque',
        flow_defense       label='Flux defense',
        ratio_ad        -   label='Ratio',
        part_attaque       label='% att',
        verdict,
        conviction,
        coherence
    from WALL_VERDICT
    where verdict ne 'Donnees insuffisantes'
    order by score_conviction desc, wall_score;
quit;