"""Pure E1 spot event replay. Never sends, cancels or protects a real order.

Events must contain observed fills/quotes and protection status. OHLC alone cannot
establish queue priority or quantity; it is deliberately rejected for E1.
"""
import math


def replay_e1(decision,events,*,quantity,tick_size,maker_fee_pct,taker_fee_pct,
              slippage_pct,latency_seconds,cancel_latency_seconds,W,H):
    required=(quantity,tick_size,maker_fee_pct,taker_fee_pct,slippage_pct,latency_seconds,cancel_latency_seconds,W,H)
    if any(v is None or not math.isfinite(v) or v<0 for v in required) or min(quantity,tick_size,W,H)<=0:
        return {'state':'UNAVAILABLE','absence_reason':'E1_EXECUTION_PARAMETERS_REQUIRED'}
    if not events:return {'state':'UNAVAILABLE','absence_reason':'OBSERVED_E1_EVENTS_REQUIRED'}
    d=decision['decision_time'];submitted=max(d+latency_seconds,decision['trigger_available_at']);expires=d+W;cancelled=expires+cancel_latency_seconds
    if any(e.get('observed') is not True or e.get('available_at',math.inf)<e['time'] for e in events):return {'state':'UNAVAILABLE','absence_reason':'OBSERVED_EVENT_LINEAGE_REQUIRED'}
    if any(a['time']>b['time'] for a,b in zip(events,events[1:])):raise ValueError('EVENT_ORDER_REQUIRED')
    if events[-1]['time']<cancelled+H:return {'state':'UNAVAILABLE','absence_reason':'RIGHT_CENSORED_EVENT_STREAM'}
    limit=decision['entry'];stop=decision['stop'];target=decision['target'];first=None;filled=0.;cost=0.;entry_fee=0.;proceeds=0.;exit_fee=0.;remaining=0.;rejected=False;trace=[];last_bid=None;exit_state=None;deadline=None;protected=False
    for e in events:
        at=e['time'];kind=e['kind']
        if at<submitted:continue
        if kind=='quote':
            last_bid=e['bid']
            if first is None and not trace:
                if limit>=e['ask']:rejected=True;trace.append({'state':'REJECTED_POST_ONLY','at':at});break
                trace.append({'state':'PENDING','at':at})
        if remaining and deadline is not None and at>=deadline:
            if last_bid is None:return {'state':'UNAVAILABLE','absence_reason':'TIMEOUT_EXECUTION_QUOTE_MISSING'}
            price=last_bid*(1-slippage_pct/100);proceeds+=remaining*price;exit_fee+=remaining*price*taker_fee_pct/100;remaining=0;exit_state='TIMEOUT';break
        if kind=='protection':protected=e['active'];trace.append({'state':'PROTECTED' if protected else 'PROTECTION_LOST','at':at})
        if kind=='entry_fill' and not rejected and at<=cancelled and (deadline is None or at<deadline):
            if e.get('trade_price',math.inf)>limit-tick_size or e.get('price',math.inf)>limit:
                return {'state':'UNAVAILABLE','absence_reason':'ONE_TICK_TRAVERSAL_NOT_PROVEN'}
            q=float(e['quantity'])
            if q<=0 or filled+q>quantity:return {'state':'UNAVAILABLE','absence_reason':'INVALID_FILL_QUANTITY'}
            # A race fill after expiry is accepted until cancel acknowledgement;
            # protection must accompany every actual partial fill.
            if e.get('protection_active') is not True:return {'state':'PROTECTION_LOST','absence_reason':'FILLED_QUANTITY_UNPROTECTED'}
            protected=True;first=at if first is None else first;deadline=first+H
            filled+=q;remaining+=q;cost+=q*e['price'];entry_fee+=q*e['price']*maker_fee_pct/100
            trace.append({'state':'FILLED' if filled==quantity else 'PARTIAL','at':at,'quantity':q,'cancel_race':at>expires})
        if remaining and kind=='trade' and e['price']<=stop:
            if not protected:return {'state':'PROTECTION_LOST','absence_reason':'STOP_PROTECTION_LOST'}
            price=e['price']*(1-slippage_pct/100);proceeds+=remaining*price;exit_fee+=remaining*price*taker_fee_pct/100;remaining=0;exit_state='SL';break
        if remaining and kind=='target_fill':
            if e.get('trade_price',0)<target+tick_size or e['price']<target:return {'state':'UNAVAILABLE','absence_reason':'TARGET_TRAVERSAL_NOT_PROVEN'}
            q=float(e['quantity'])
            if not 0<q<=remaining:return {'state':'UNAVAILABLE','absence_reason':'INVALID_EXIT_QUANTITY'}
            proceeds+=q*e['price'];exit_fee+=q*e['price']*maker_fee_pct/100;remaining-=q
            if remaining==0:exit_state='TP';break
    if not filled:return {'state':'REJECTED' if rejected else 'NO_FILL','filled_quantity':0,'opportunity_net_pct':0,'filled_net_pct':None,'cost_pct':0,'trace':trace,'scenario':'E1','hypothetical':True}
    if remaining:return {'state':'UNAVAILABLE','absence_reason':'UNRESOLVED_POSITION'}
    net=(proceeds-cost-entry_fee-exit_fee)/cost*100
    return {'state':exit_state,'filled_quantity':filled,'entry_notional':cost,'filled_net_pct':net,'opportunity_net_pct':net,
            'entry_at':first,'deadline':deadline,'trace':trace,'scenario':'E1','hypothetical':True,
            'net_quote':proceeds-cost-entry_fee-exit_fee,'funding_status':'NOT_APPLICABLE_SPOT','operational_authority':False}
