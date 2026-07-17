proc sql;
    create table base_ticker_inputs as
    select
        ticker,
        ticker_type,
        ticker_name,
        underlying_price,
        implied_volatility_30d,
        iv_rank,
        options_volume,
        volume_put_call_ratio,
        open_interest,
        open_interest_put_call_ratio
    from most_active_options_by_ticker;
quit;


/*==============================================================*/
/* 2. Flag High IV Rank                                         */
/*==============================================================*/

proc sql;
    create table high_iv_flag as
    select distinct
        ticker,
        1 as high_iv_rank_flag
    from high_iv_rank_stocks;
quit;


/*==============================================================*/
/* 3. Flag Low IV Rank                                          */
/*==============================================================*/

proc sql;
    create table low_iv_flag as
    select distinct
        ticker,
        1 as low_iv_rank_flag
    from low_iv_rank_stocks;
quit;


/*==============================================================*/
/* 4. Call wall : CALL avec le plus gros open interest          */
/*==============================================================*/

/* 1. Ajouter le spot aux contrats OI */
proc sql;
    create table oi_contracts_with_spot as
    select
        a.*,
        b.underlying_price
    from HIGHEST_OP_INTEREST_BY_CONTRACT as a
    left join most_active_options_by_ticker as b
        on a.ticker = b.ticker;
quit;


/* 2. Garder uniquement les strikes proches du spot */
data oi_contracts_near_spot;
    set oi_contracts_with_spot;

    strike_distance_pct =
        abs(strike - underlying_price) / underlying_price * 100;

    if strike_distance_pct <= 30;
run;


/* 3. Call wall pertinent */
proc sort data=oi_contracts_near_spot
          out=call_oi_sorted;
    where option_type = "CALL";
    by ticker descending open_interest;
run;

data call_wall;
    set call_oi_sorted;
    by ticker;

    if first.ticker;

    keep ticker strike open_interest dte expiration_date strike_distance_pct ;

    rename strike              = highest_call_oi_strike
           open_interest       = max_call_oi
           dte                 = call_wall_dte
           expiration_date     = call_wall_expiration
           strike_distance_pct = call_wall_distance_pct;
run;


/*==============================================================*/
/* 5. Put wall : PUT avec le plus gros open interest            */
/*==============================================================*/

proc sort data=oi_contracts_near_spot
          out=put_oi_sorted;
    where option_type = "PUT";
    by ticker descending open_interest;
run;

data put_wall;
    set put_oi_sorted;
    by ticker;

    if first.ticker;

    keep ticker strike open_interest dte expiration_date;

    rename strike          = highest_put_oi_strike
           open_interest   = max_put_oi
           dte             = put_wall_dte
           expiration_date = put_wall_expiration;
run;


/*==============================================================*/
/* 6. Table finale des inputs de structure                      */
/*==============================================================*/

proc sql;
    create table structure_inputs as
    select
        a.ticker,
        a.ticker_type,
        a.ticker_name,
        a.underlying_price,

        a.implied_volatility_30d,
        a.iv_rank,

        coalesce(b.high_iv_rank_flag, 0) as high_iv_rank_flag,
        coalesce(c.low_iv_rank_flag, 0)  as low_iv_rank_flag,

        a.options_volume,
        a.volume_put_call_ratio,
        a.open_interest,
        a.open_interest_put_call_ratio,

        d.highest_call_oi_strike,
        d.max_call_oi,
        d.call_wall_dte,
        d.call_wall_expiration,
d.call_wall_distance_pct,

        e.highest_put_oi_strike,
        e.max_put_oi,
        e.put_wall_dte,
        e.put_wall_expiration,

f.capitalisation

    from base_ticker_inputs as a

    left join high_iv_flag as b
        on a.ticker = b.ticker

    left join low_iv_flag as c
        on a.ticker = c.ticker

    left join call_wall as d
        on a.ticker = d.ticker

    left join put_wall as e
        on a.ticker = e.ticker

   left join S_p_2026_05_26 as f
        on a.ticker = f.ticker;


quit;

/*==============================================================*/
/* 1. Garder les tickers ayant au moins un wall                 */
/*==============================================================*/

data structure_inputs_pertinent;
    set structure_inputs;

    if highest_call_oi_strike ne .
       or highest_put_oi_strike ne .;
if capitalisation<= 10000000000 or options_volume< 50000 or  open_interest<1000000  then delete;
run;
data structure_inputs_pertinent;
    set structure_inputs;

    /* Garder uniquement les tickers ayant au moins un wall */
    if highest_call_oi_strike ne .
       or highest_put_oi_strike ne .;

    /* Filtre qualité / liquidité */
    if capitalisation <= 10000000000
       or options_volume < 50000
       or open_interest < 1000000 then delete;

    /* Filtre pertinence du call wall */
    if highest_call_oi_strike ne . then do;
        call_wall_distance_pct =
            abs(highest_call_oi_strike - underlying_price)
            / underlying_price * 100;

        if call_wall_distance_pct > 30 then
            highest_call_oi_strike = .;
    end;

    /* Filtre pertinence du put wall */
    if highest_put_oi_strike ne . then do;
        put_wall_distance_pct =
            abs(highest_put_oi_strike - underlying_price)
            / underlying_price * 100;

        if put_wall_distance_pct > 30 then
            highest_put_oi_strike = .;
    end;

    /* Après nettoyage, supprimer les tickers sans wall pertinent */
    if highest_call_oi_strike = .
       and highest_put_oi_strike = . then delete;

run;


/*==============================================================*/
/* 2. Transformer les call/put walls en lignes séparées         */
/*==============================================================*/

data walls_to_validate;
    set structure_inputs_pertinent;

    length wall_type $10 wall_option_type $4;

    /* Call wall */
    if highest_call_oi_strike ne . then do;
        wall_type        = "CALL_WALL";
        wall_option_type = "CALL";
        wall_strike      = highest_call_oi_strike;
        wall_oi          = max_call_oi;
        wall_dte         = call_wall_dte;
        wall_expiration  = call_wall_expiration;
        output;
    end;

    /* Put wall */
    if highest_put_oi_strike ne . then do;
        wall_type        = "PUT_WALL";
        wall_option_type = "PUT";
        wall_strike      = highest_put_oi_strike;
        wall_oi          = max_put_oi;
        wall_dte         = put_wall_dte;
        wall_expiration  = put_wall_expiration;
        output;
    end;

   
run;




/*==============================================================*/
/* Vérifier si le contrat du wall est :                         */
/* 1. Actif aujourd’hui                                         */
/* 2. Présent dans unusual_options_contracts                    */
/* 3. Présent dans options_flow                                 */
/* + récupérer les ratios volume/OI et les flux                 */
/*==============================================================*/

proc sql;
    create table wall_validation_flags as
    select
        a.*,

        /* Contrat actif */
        case
            when b.ticker is not missing then 1
            else 0
        end as active_contract_flag,

        b.volume_to_open_interest_ratio
            as active_volume_oi_ratio,

        /* Contrat inhabituel */
        case
            when c.ticker is not missing then 1
            else 0
        end as unusual_contract_flag,

        c.volume_to_open_interest_ratio
            as unusual_volume_oi_ratio,

        /* Présence dans options_flow */
        case
            when count(d.ticker) > 0 then 1
            else 0
        end as wall_flow_flag,

        sum(d.total_value) as wall_flow_total_value,

        sum(case when d.sentiment = "bullish"
                 then d.total_value else 0 end)
            as wall_bullish_flow_value,

        sum(case when d.sentiment = "bearish"
                 then d.total_value else 0 end)
            as wall_bearish_flow_value,

        sum(case when d.sentiment = "neutral"
                 then d.total_value else 0 end)
            as wall_neutral_flow_value,

        count(d.ticker) as wall_flow_count,

        max(d.total_value) as wall_max_single_flow_value

    from walls_to_validate as a

    left join most_active_options_by_contract as b
        on a.ticker = b.ticker
       and round(a.wall_strike,0.01) = round(b.strike,0.01)
       and a.wall_option_type = b.option_type
       and a.wall_expiration = b.expiration_date

    left join unusual_options_contracts as c
        on a.ticker = c.ticker
       and round(a.wall_strike,0.01) = round(c.strike,0.01)
       and a.wall_option_type = c.option_type
       and a.wall_expiration = c.expiration_date

    left join options_flow as d
        on a.ticker = d.ticker
       and round(a.wall_strike,0.01) = round(d.strike,0.01)
       and a.wall_option_type = d.option_type
       and a.wall_expiration = d.expiration_date

    group by
        a.ticker,
        a.wall_option_type,
        a.wall_strike,
        a.wall_expiration;
quit;

data wall_validation_flags;
    set wall_validation_flags;

    /* Sécurisation des valeurs manquantes */
    wall_bullish_flow_value = coalesce(wall_bullish_flow_value, 0);
    wall_bearish_flow_value = coalesce(wall_bearish_flow_value, 0);
    wall_neutral_flow_value  = coalesce(wall_neutral_flow_value, 0);
    wall_flow_total_value    = coalesce(wall_flow_total_value, 0);

    /* 1. Ratio Bullish / Bearish */
    if wall_bearish_flow_value > 0 then
        flow_ratio = wall_bullish_flow_value / wall_bearish_flow_value;
    else if wall_bullish_flow_value > 0 then
        flow_ratio = 999;
    else
        flow_ratio = .;

    /* 2. Part du flow bullish */
    if wall_flow_total_value > 0 then do;
        bullish_share = wall_bullish_flow_value / wall_flow_total_value;
        bearish_share = wall_bearish_flow_value / wall_flow_total_value;
        neutral_share = wall_neutral_flow_value / wall_flow_total_value;

        /* 3. Net Flow Ratio */
        net_flow_ratio =
            (wall_bullish_flow_value - wall_bearish_flow_value)
            / wall_flow_total_value;
    end;
    else do;
        bullish_share = .;
        bearish_share = .;
        neutral_share = .;
        net_flow_ratio = .;
    end;

    /* 4. Lecture simple du signal */
    length wall_flow_signal $30;

    if wall_flow_total_value = 0 then
        wall_flow_signal = "Aucun flow";

    else if net_flow_ratio >= 0.50 then
        wall_flow_signal = "Fortement bullish";

    else if net_flow_ratio >= 0.20 then
        wall_flow_signal = "Bullish";

    else if net_flow_ratio > -0.20 then
        wall_flow_signal = "Neutre";

    else if net_flow_ratio > -0.50 then
        wall_flow_signal = "Bearish";

    else
        wall_flow_signal = "Fortement bearish";

run;

/*==============================================================*/
/* Calcul de la distance au wall                                */
/* Base : wall_validation_flags                                 */
/*==============================================================*/

data wall_validation_distance;
    set wall_validation_flags;

    /*----------------------------------------------------------*/
    /* 1. IV en décimal                                        */
    /*----------------------------------------------------------*/
    iv_30d_decimal = implied_volatility_30d / 100;

    /*----------------------------------------------------------*/
    /* 2. Expected move journalier                              */
    /*----------------------------------------------------------*/
    expected_move_1d = .;

    if underlying_price > 0
       and iv_30d_decimal > 0 then
        expected_move_1d = underlying_price * iv_30d_decimal / sqrt(252);

    /*----------------------------------------------------------*/
    /* 3. Distance brute au wall                                */
    /*----------------------------------------------------------*/
    distance_to_wall = .;
    distance_to_wall_pct = .;

    if underlying_price > 0
       and wall_strike > 0 then do;

        distance_to_wall =
            (underlying_price - wall_strike) / underlying_price;

        distance_to_wall_pct =
            distance_to_wall * 100;
    end;

    /*----------------------------------------------------------*/
    /* 4. Distance absolue en dollars                           */
    /*----------------------------------------------------------*/
    abs_distance_to_wall = .;

    if underlying_price > 0
       and wall_strike > 0 then
        abs_distance_to_wall = abs(underlying_price - wall_strike);

    /*----------------------------------------------------------*/
    /* 5. Distance normalisée par volatilité                    */
    /*----------------------------------------------------------*/
    norm_distance_to_wall = .;

    if expected_move_1d > 0
       and not missing(abs_distance_to_wall) then
        norm_distance_to_wall =
            abs_distance_to_wall / expected_move_1d;

    /*----------------------------------------------------------*/
    /* 6. Identification des walls proches                      */
    /* Condition : distance <= 1 Expected Move et DTE < 21 jours */
    /*----------------------------------------------------------*/
    near_wall = 0;

    if not missing(norm_distance_to_wall)
       and norm_distance_to_wall <= 1.5
       and not missing(wall_dte)
       and wall_dte < 21 then
        near_wall = 1;

run;




data wall_validation_fin;
    retain
        /*======================================================*/
        /* 1. Décision / signal principal                       */
        /*======================================================*/
        ticker
        ticker_name
capitalisation
        decision
        setup_side
norm_distance_to_wall
        near_wall
dte_weighted_distance_to_wall
       

        /*======================================================*/
        /* 2. Niveau de gravité                                 */
        /*======================================================*/
        wall_option_type
        wall_strike
        wall_dte
        wall_expiration
        wall_oi
        underlying_price
        distance_to_wall_pct
        dte_weighted_distance_to_wall

        /*======================================================*/
        /* 3. Validation du wall                                */
        /*======================================================*/
        active_contract_flag
        unusual_contract_flag
        wall_flow_flag
        active_volume_oi_ratio
        unusual_volume_oi_ratio

        /*======================================================*/
        /* 4. Flow sur le wall                                  */
        /*======================================================*/
        wall_flow_total_value
        wall_bullish_flow_value
        wall_bearish_flow_value
        wall_neutral_flow_value
        wall_flow_count
        wall_max_single_flow_value
flow_ratio
bullish_share
        bearish_share
        neutral_share
        net_flow_ratio

        /*======================================================*/
        /* 5. Régime volatilité / contexte ticker               */
        /*======================================================*/
        implied_volatility_30d
        iv_rank
        expected_move_1d
       
        dte_weight

        /*======================================================*/
        /* 6. Informations secondaires                          */
        /*======================================================*/
        ticker_type
        volume_put_call_ratio
        open_interest
        open_interest_put_call_ratio
    ;
/* Format date */
    format wall_expiration date9.;
    set wall_validation_distance;
run;


/*==============================================================*/
/* Contrôle                                                     */
/*==============================================================*/
proc sort data=wall_validation_fin;
by  norm_distance_to_wall;






/*============================================================*/
/* 0. PARAMETRES                                              */
/*============================================================*/

%let em_multiplier = 5;


/*============================================================*/
/* 1. BASE DES WALLS                                          */
/*============================================================*/

data wall_base_3em;
    set wall_validation_fin;

if near_wall=1;
    lower_bound = wall_strike - (&em_multiplier * expected_move_1d);
    upper_bound = wall_strike + (&em_multiplier * expected_move_1d);

    wall_option_type = upcase(wall_option_type);


    format lower_bound upper_bound 8.2;
run;


/*============================================================*/
/* 2. PREPARATION OPTIONS FLOW                                */
/*============================================================*/

data options_flow_clean;
    set options_flow;


    option_type = upcase(option_type);
    sentiment   = lowcase(sentiment);

    total_value_num = input(compress(total_value, ','), best32.);
run;


/*============================================================*/
/* 3. FLOW DANS LE RAYON ±3 EM, TOUTES EXPIRATIONS            */
/*============================================================*/

proc sql;
    create table wall_flow_3em_all_exp as
    select
        a.ticker,
        a.wall_option_type,
        a.wall_strike,
        a.wall_expiration,
        a.underlying_price,
        a.expected_move_1d,
a.implied_volatility_30d,
        a.iv_rank,
        a.norm_distance_to_wall,
       
        a.lower_bound,
        a.upper_bound,

        /* Flow sur le wall */
        sum(case when f.strike = a.wall_strike
                  and f.sentiment = "bullish"
                 then f.total_value_num else 0 end) as bullish_flow_wall format=dollar20.2,

        sum(case when f.strike = a.wall_strike
                  and f.sentiment = "bearish"
                 then f.total_value_num else 0 end) as bearish_flow_wall format=dollar20.2,

        /* Flow au-dessus du wall */
        sum(case when f.strike > a.wall_strike
                  and f.strike <= a.upper_bound
                  and f.sentiment = "bullish"
                 then f.total_value_num else 0 end) as bullish_flow_above format=dollar20.2,

        sum(case when f.strike > a.wall_strike
                  and f.strike <= a.upper_bound
                  and f.sentiment = "bearish"
                 then f.total_value_num else 0 end) as bearish_flow_above format=dollar20.2,

        /* Flow en dessous du wall */
        sum(case when f.strike < a.wall_strike
                  and f.strike >= a.lower_bound
                  and f.sentiment = "bullish"
                 then f.total_value_num else 0 end) as bullish_flow_below format=dollar20.2,

        sum(case when f.strike < a.wall_strike
                  and f.strike >= a.lower_bound
                  and f.sentiment = "bearish"
                 then f.total_value_num else 0 end) as bearish_flow_below format=dollar20.2,

        /* Flow total */
        sum(f.total_value_num) as total_flow_3em format=dollar20.2

    from wall_base_3em as a
    left join options_flow_clean as f
        on a.ticker = f.ticker
       and f.strike between a.lower_bound and a.upper_bound

    group by
        a.ticker,
        a.wall_option_type,
        a.wall_strike,
        a.wall_expiration;
quit;


/*============================================================*/
/* 4. PREPARATION UNUSUAL ACTIVITY                            */
/*============================================================*/

data unusual_clean;
    set unusual_options_contracts;

    option_type = upcase(option_type);
run;


/*============================================================*/
/* 5. UNUSUAL ACTIVITY DANS ±3 EM, TOUTES EXPIRATIONS         */
/*============================================================*/

proc sql;
    create table wall_unusual_3em_all_exp as
    select
        a.ticker,
        a.wall_option_type,
        a.wall_strike,
        a.wall_expiration,

        /* Unusual sur le wall */
        sum(case when u.strike = a.wall_strike
                 then 1 else 0 end) as unusual_wall_count,

        max(case when u.strike = a.wall_strike
                 then u.volume_to_open_interest_ratio else . end)
            as max_vol_oi_wall format=8.2,

        /* Unusual calls au-dessus */
        sum(case when u.strike > a.wall_strike
                  and u.strike <= a.upper_bound
                  and u.option_type = "CALL"
                 then 1 else 0 end) as unusual_calls_above_count,

        max(case when u.strike > a.wall_strike
                  and u.strike <= a.upper_bound
                  and u.option_type = "CALL"
                 then u.volume_to_open_interest_ratio else . end)
            as max_vol_oi_calls_above format=8.2,

        /* Unusual puts en dessous */
        sum(case when u.strike < a.wall_strike
                  and u.strike >= a.lower_bound
                  and u.option_type = "PUT"
                 then 1 else 0 end) as unusual_puts_below_count,

        max(case when u.strike < a.wall_strike
                  and u.strike >= a.lower_bound
                  and u.option_type = "PUT"
                 then u.volume_to_open_interest_ratio else . end)
            as max_vol_oi_puts_below format=8.2

    from wall_base_3em as a
    left join unusual_clean as u
        on a.ticker = u.ticker
       and u.strike between a.lower_bound and a.upper_bound

    group by
        a.ticker,
        a.wall_option_type,
        a.wall_strike,
        a.wall_expiration;
quit;


/*============================================================*/
/* 6. TABLE FINALE                                            */
/*============================================================*/

proc sql;
    create table wall_3em_all_exp_monitoring as
    select
        f.*,

        u.unusual_wall_count,
        u.max_vol_oi_wall,
        u.unusual_calls_above_count,
        u.max_vol_oi_calls_above,
        u.unusual_puts_below_count,
        u.max_vol_oi_puts_below

    from wall_flow_3em_all_exp as f
    left join wall_unusual_3em_all_exp as u
        on f.ticker = u.ticker
       and f.wall_option_type = u.wall_option_type
       and f.wall_strike = u.wall_strike
       and f.wall_expiration = u.wall_expiration;
quit;


/*============================================================*/
/* 7. SCORE ET INTERPRETATION                                 */
/*============================================================*/

data wall_3em_all_exp_decision;
    set wall_3em_all_exp_monitoring;

    length wall_status $40 wall_signal $60;

    array nums _numeric_;
    do over nums;
        if nums = . then nums = 0;
    end;

    /* CALL WALL : résistance */
    if wall_option_type = "CALL" then do;

        attack_score =
            bullish_flow_wall
            + bullish_flow_above
            + unusual_calls_above_count * 100000;

        defense_score =
            bearish_flow_wall
            + bearish_flow_below
            + unusual_puts_below_count * 100000;

        if defense_score > 0 then
            attack_defense_ratio = attack_score / defense_score;
        else if attack_score > 0 then
            attack_defense_ratio = 999;
        else attack_defense_ratio = .;

        if attack_defense_ratio >= 2 then
            wall_status = "Call Wall attaqué";
        else if attack_defense_ratio >= 1 then
            wall_status = "Call Wall fragile";
        else if attack_defense_ratio >= 0.5 then
            wall_status = "Call Wall neutre";
        else
            wall_status = "Call Wall défendu";

        if attack_score > defense_score then
            wall_signal = "Pression haussière";
        else if defense_score > attack_score then
            wall_signal = "Pression baissière";
        else
            wall_signal = "Signal équilibré";
    end;

    /* PUT WALL : support */
    else if wall_option_type = "PUT" then do;

        defense_score =
            bullish_flow_wall
            + bullish_flow_above
            ;

        attack_score =
            bearish_flow_wall
            + bearish_flow_below
            ;

        if defense_score > 0 then
            attack_defense_ratio = attack_score / defense_score;
        else if attack_score > 0 then
            attack_defense_ratio = 999;
        else attack_defense_ratio = .;

        if attack_defense_ratio >= 2 then
            wall_status = "Put Wall attaqué";
        else if attack_defense_ratio >= 1 then
            wall_status = "Put Wall fragile";
        else if attack_defense_ratio >= 0.5 then
            wall_status = "Put Wall neutre";
        else
            wall_status = "Put Wall défendu";

        if defense_score > attack_score then
            wall_signal = "Pression haussière / rebond";
        else if attack_score > defense_score then
            wall_signal = "Pression baissière / cassure";
        else
            wall_signal = "Signal équilibré";
    end;

run;

PROC sort data=wall_3em_all_exp_decision nodup;
by _all_;


data wall_3em_all_exp_decision;
    set wall_3em_all_exp_decision;
    signal_date = today()-1;
    format signal_date yymmdd10.;
run;
proc append
    base=bib_dsm.wall_3em_all_exp_decision_hist
    data=wall_3em_all_exp_decision
    force;
run;
