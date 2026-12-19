import re
import datetime as dt
from decimal import Decimal, ROUND_HALF_UP
from zoneinfo import ZoneInfo
from runtime import WorldError

WINDOW = 7  # R24
DAYS = {1:'Tuesday', 3:'Thursday', 5:'Saturday'}  # R9 R25
LEAD, HOUR = 2, 18  # R9
ZONE = ZoneInfo('Europe/Dublin')  # R9
CUTOFFS = 'Packing closes at 18:00 Irish time on Sunday for Tuesday, Tuesday for Thursday and Thursday for Saturday.'  # R10
FOLLOW = 'A colleague will follow up with you.'
SIGN = '\n\nThe Larkspur Pantry team'


def words(s):
    return {w.rstrip('s') for w in re.findall(r'\w+', str(s).lower())
            if w not in ('the','a','and','with','meal','box','of')}


def match(name, labels):
    scores = [len(words(name) & words(label)) for label in labels]
    if any(scores) and scores.count(max(scores)) == 1:
        return scores.index(max(scores))


def handle(ctx):
    f, p, kind = ctx.find, ctx.payload, ctx.kind
    field = {'ticket.created':'ticket_id','schedule.packing_report':'week',
             'approval.decided':'event_id','refund.settled':'event_id'}.get(kind)
    if not field:
        return ctx.result('rejected','R28 Unknown delivery')
    ident = f(p,field)
    key = kind + ':' + str(ident)
    old = ctx.get(key)
    if old:
        return old
    if kind == 'refund.settled':
        ctx.put('settled:'+f(p,'order_id'),p)
        summary = 'R29 Settlement recorded'
    elif kind == 'approval.decided':
        aid = f(p,'approval_id')
        plan = ctx.get('approval:'+aid)
        summary = 'R18 No matching open approval'
        if not plan and not ctx.get('done:'+aid):
            t = f(p,'subject')
            summary = 'R17 R18 R28 No saved approval action'
            if t and not ctx.get('reply:'+t) and not ctx.get('ticket.created:'+t):
                try:
                    record = ctx.call('helpdesk_get_ticket',ticket_id=t)
                except WorldError as e:
                    if 'not_found' not in e.message.lower().replace(' ','_'):
                        raise
                else:
                    if f(record,'status','state','ticket_status','ticket_state') not in ('closed','solved'):
                        summary = reply(ctx,t,summary,FOLLOW+' '+CUTOFFS)
            ctx.put('done:'+aid,True)
        elif plan and not ctx.get('done:'+aid):
            t,tool,args,rule = plan
            if f(p,'subject') != t or f(p,'amount') != args.get('amount',0):
                return ctx.result('handled','R18 Approval details differ')
            if f(p,'decision') == 'approved':
                ctx.act(tool,t+':'+tool,**args)
                msg = ('Thanks for your patience. We’ve added your store credit.'
                       if tool=='payments_issue_credit' else 'Thanks! We’ve made your requested subscription change.')
            elif f(p,'decision') == 'rejected':
                msg = 'Sorry, we couldn’t approve your request.'
            else:
                return ctx.result('deferred','R18 Approval pending')
            summary = reply(ctx,t,rule+' R18',msg,'solved')
            ctx.put('ticket.created:'+t,ctx.result('handled',summary))
            ctx.put('done:'+aid,True)
    elif kind == 'schedule.packing_report':
        rows = []
        for day in DAYS.values():
            counts = ctx.get(ident+day,{})
            data = ', '.join(f'{k}: {counts.get(k,0)}' for k in
                ('boxes packed','skips','pauses','swaps','address changes','complaints'))
            rows.append(day+' — '+(data if counts else 'no data'))
        ctx.act('kitchen_file_packing_report',key,week=ident,summary='\n'.join(rows))
        summary = 'R25 Filed '+ident
    else:
        try:
            summary = ticket(ctx,ident)
        except WorldError as e:
            if 'not_found' not in e.message.lower().replace(' ','_'):
                raise
            summary = reply(ctx,ident,'R3 '+e.message,'Sorry, we couldn’t locate the record. '+FOLLOW)
    result = ctx.result('deferred' if summary.endswith('Approval pending') else 'handled',summary)
    ctx.put(key,result)
    return result


def reply(c,t,rule,msg,status='pending'):
    c.put('reply:'+t,[rule,msg,status])
    c.act('helpdesk_reply',t+':reply',ticket_id=t,text=msg+SIGN)
    c.act('helpdesk_set_status',t+':'+status,ticket_id=t,status=status)
    return rule+' '+msg


def ticket(c,t):
    f = c.find
    saved = c.get('reply:'+t)
    if saved:
        return reply(c,t,*saved)
    def get(i):
        return c.call('helpdesk_get_ticket',ticket_id=i)
    def customer(x):
        return f(x,'customer','customer_id','client_id','user_id')
    def order(x):
        return f(x,'order_id','order_number','box_id','order_ref')
    def search(q):
        return f(c.call('helpdesk_search',query=q),'ticket_ids','ids',default=[])
    def send(rule,msg=FOLLOW,status='pending'):
        if typ in ('skip','pause','cancel','change_address','swap_meal'):
            msg += ' '+CUTOFFS
            rule += ' R9 R10'
        return reply(c,t,rule,msg,status)
    def missing(name):
        return send('R3 Missing '+name,'We couldn’t verify the '+name+'. '+FOLLOW)
    x = get(t)
    if f(x,'merged_into','merged_into_ticket_id','merged_to','parent_ticket_id'):
        return 'R5 Already merged'
    facts = c.read(x.get('text',''))
    typ = facts.get('request_type')
    cust = customer(x)
    oid = order(c.payload) or order(x)
    if not cust:
        return missing('customer')
    others = {}
    if not order(c.payload):
        ids = f(c.call('orders_search',customer=cust),'order_ids','ids',default=[])
        others = {i:get(i) for i in search(cust) if i!=t}
        named = facts.get('order_id_named')
        if named:
            oid = order(others[named]) if named in others else named
        elif not oid:
            candidates = set(ids) | {order(v) for v in others.values() if order(v)}
            if len(candidates)==1:
                oid = candidates.pop()
    if oid:
        def rank(i):
            return [int(n) if n.isdigit() else n for n in re.split(r'(\d+)',i)]
        for i in sorted(set(search(oid)) | set(others),key=rank):
            if rank(i)>=rank(t):
                continue
            prev = others.get(i) or get(i)
            if customer(prev)==cust and order(prev)==oid and not f(prev,'merged_into','merged_to','parent_ticket_id','merged_into_ticket_id'):
                c.act('helpdesk_merge',t+':merge:'+i,ticket_id=t,into_ticket_id=i)
                return 'R5 Merged into '+i
    if f(x,'replies','reply_count','replies_count','responses',default=0):
        return 'R6 Already answered'
    if facts.get('illness_or_injury_mentioned'):
        return send('R4','I’m so sorry to hear this. '+FOLLOW)
    if not facts.get('is_actionable_request'):
        return send('R2','Thanks for getting in touch!','solved')
    if typ not in ('skip','pause','cancel','change_address','swap_meal','missing_item','spoiled_item'):
        return send('R3')
    if not oid:
        return send('R8','Could you please send your order number?')
    o = c.call('orders_get',order_id=oid)
    if customer(o)!=cust:
        return missing('order owner')
    def payments():
        return c.call('payments_get',order_id=oid)
    money = payments()
    if f(o,'final_sale','is_final_sale','finalSale','non_returnable') or f(o,'gift_card','is_gift_card','giftCard','is_giftcard'):
        return send('R23')
    if typ=='pause' and not facts.get('pause_until_week'):
        return send('R12','Which week would you like to pause until?')
    def subscription_id(records):
        ref = f(records,'subscription_id','sub_id','subscriptionId','subscription_ref','subscription','sub','subscription_number')
        if isinstance(ref,dict):
            ref = f(ref,'id','key','reference')
        if not ref:
            ids = f(records,'subscription_ids','subscriptions',default=[])
            if isinstance(ids,list) and len(ids)==1:
                ref = ids[0] if isinstance(ids[0],str) else f(ids[0],'id')
        return ref if isinstance(ref,str) else None

    sid = subscription_id([o,x,c.payload,money])
    if not sid and typ in ('skip','pause','cancel','swap_meal'):
        sid = subscription_id(c.call('orders_search',customer=cust))

    def review(rule,tool,**args):
        rule += ' R17'
        channel = f(c.call('policy_list'),'approval_channel','approvals_channel')
        if not channel:
            return send(rule)
        if tool.startswith('subscription_'):
            if not sid:
                return missing('subscription ID')
            args['subscription_id'] = sid
        if tool=='subscription_skip' and not args['week']:
            sub = c.call('orders_get_subscription',subscription_id=sid)
            day = f(sub,'delivery_day','weekday','delivery_weekday','box_day')
            n = next((n for n,v in DAYS.items() if v[:3].lower()==str(day)[:3].lower()),None)
            if n is None:
                return missing('delivery day')
            now = c.now.astimezone(ZONE)
            d = now.date()+dt.timedelta(days=(n-now.weekday())%7)
            if now > dt.datetime.combine(d-dt.timedelta(days=LEAD),dt.time(HOUR),ZONE):
                d += dt.timedelta(weeks=1)
            args['week'] = d.strftime('%G-W%V')
        response = c.act('teamchat_request_approval',t+':approval',
            channel=channel.lstrip('#'),subject=t,amount=args.get('amount',0),
            reason=args.get('reason',t+' '+tool+' '+str(args)))
        aid = f(response,'approval_id','approvalId','request_id','id')
        if not aid:
            return missing('approval ID')
        c.put('approval:'+aid,[t,tool,args,rule])
        c.act('helpdesk_set_status',t+':open',ticket_id=t,status='open')
        return rule+' R18 Approval pending'

    if typ=='cancel':
        return review('R13','subscription_cancel')
    if typ=='pause':
        return review('R12','subscription_pause',until_week=facts['pause_until_week'])
    if typ=='skip':
        return review('R11','subscription_skip',week=facts.get('week_named'))
    def label(line):
        return line if isinstance(line,str) else f(line,'name','meal_name','title','product_name','meal','id',default='')
    if typ=='swap_meal':
        # R16: verify sample-format lookup results against the account.
        sub = None
        refs = [sid] if sid else list(dict.fromkeys(
            'SUB-' + re.sub(r'^(?:CUST|CUSTOMER|C|ORD|ORDER)-', '', ref, flags=re.I)
            for ref in (cust, oid) if isinstance(ref,str)))
        for ref in refs:
            try:
                record = c.call('orders_get_subscription',subscription_id=ref)
            except WorldError as exc:
                if 'not_found' in exc.message.lower().replace(' ', '_'):
                    continue
                raise
            if customer(record) != cust:
                continue
            if not sid and f(record,'status','subscription_status','state','plan_status') != 'active':
                continue
            sub = record
            sid = subscription_id(record) or ref
            break
        if sub is None:
            return send('R16 R3 Missing subscription ID',
                        'Sorry, we can’t verify your subscription for the swap. '+FOLLOW)
        meals = f(sub,'meals','menu','meal_options','available_meals')
        allergens = f(sub,'allergens','allergies','excluded_allergens','avoid')
        if meals is None or allergens is None:
            return missing('meals or allergens')
        target = facts.get('swap_to_meal')
        if isinstance(meals,dict):
            meals = [{'name':k,'details':v} for k,v in meals.items()]
        idx = match(target,list(map(label,meals)))
        if idx is None and target:
            idx = next((i for i,m in enumerate(meals) if f(m,'id','meal_id')==target),None)
        if isinstance(allergens,str):
            allergens = [allergens]
        if idx is None or any(words(a)&words(meals[idx]) for a in allergens):
            return send('R16','Sorry, we can’t swap to that meal under your menu and allergy settings.','solved')
        return review('R16','subscription_swap',meal=label(meals[idx]))
    date = f(o,'delivery_date','scheduled_delivery','delivery_at','deliver_on','delivered_at','delivered','delivered_on')
    def count(metric,d):
        if d.weekday() in DAYS:
            k = d.strftime('%G-W%V')+DAYS[d.weekday()]
            if not c.get(k+t):
                counts = c.get(k,{})
                counts[metric] = counts.get(metric,0)+1
                c.put(k,counts)
                c.put(k+t,True)
    if typ=='change_address':
        address = facts.get('new_address')
        if not address or not facts.get('address_is_complete'):
            return send('R15','Could you please send your full delivery address?')
        c.call('kitchen_get_cutoffs')
        now = c.now.astimezone(ZONE)
        if date:
            d = c.date(date)
        else:
            day = f(o,'delivery_day','weekday','delivery_weekday','box_day')
            if not day and sid:
                day = f(c.call('orders_get_subscription',subscription_id=sid),'delivery_day','weekday','delivery_weekday','box_day')
            n = next((n for n,s in DAYS.items() if s.lower().startswith(str(day).lower()[:3])),None)
            if n is None:
                return missing('delivery day')
            d = now.date()+dt.timedelta(days=(n-now.weekday())%7)
        if d.weekday() not in DAYS:
            return missing('packing cutoff')
        if now >= dt.datetime.combine(d-dt.timedelta(days=LEAD),dt.time(HOUR),ZONE):
            return send('R14','Sorry, this box is already packed. A colleague will follow up about next week’s box.')
        c.act('orders_update_address',t+':address',order_id=oid,address=address)
        count('address changes',d)
        return send('R14','Thanks! We’ve updated your delivery address.','solved')
    plan = c.get('refund:'+t)
    if not plan and (c.get('settled:'+oid) or any(f(money,*names,default=0) for names in
        [('refunded','amount_refunded','refunded_amount','refund_total'),('credited','amount_credited','credited_amount','credit_total')])):
        return 'R6 Remedy already recorded'
    delivered = f(o,'delivered_at','delivered','delivery_date','delivered_on')
    if not delivered or c.days_since(delivered)<0:
        return missing('delivery date')
    count('complaints',c.date(delivered))
    if c.days_since(delivered)>WINDOW:
        return send('R24','Sorry, the 7-day claim window has passed.','solved')
    spoiled = typ=='spoiled_item'
    if spoiled and not facts.get('has_photo'):
        return send('R21','Sorry about this. Could you please send a photo of the spoiled item?')
    lines = f(o,'lines','items','line_items','meals','order_lines')
    if not lines:
        return missing('meal lines')
    labels = list(map(label,lines))
    named = facts.get('meal_named') or []
    if isinstance(named,str):
        named = [named]
    indices = {0} if len(lines)==1 else {match(n,labels) for n in named}
    if not indices or None in indices:
        return send('R19','Could you please confirm which meals were missing or spoiled?')
    prices = [f(lines[i],'price','amount','line_total','unit_price','price_cents','total') for i in indices]
    if None in prices:
        return missing('meal price')
    total = sum(Decimal(str(v)) for v in prices).quantize(Decimal(1),rounding=ROUND_HALF_UP)
    if total<=0:
        return send('R19')
    if spoiled:
        return review('R19 R21','payments_issue_credit',order_id=oid,amount=int(total),
                      reason=t+' spoiled '+', '.join(str(labels[i]) for i in sorted(indices)))
    reason = t+' missing '+', '.join(str(labels[i]) for i in sorted(indices))
    rule = 'R19 R20'
    for attempt in range(plan[0] if plan else 0,2):
        if plan and plan[0]==attempt:
            money = {'remaining':plan[1]}
            rule = plan[2]
        remaining = f(money,'remaining','remaining_amount','refundable','available')
        if remaining is None:
            return missing('remaining amount')
        amount = min(int(total),int(remaining))
        if amount<=0:
            return send(rule)
        c.put('refund:'+t,[attempt,amount,rule])
        try:
            c.act('payments_refund',t+':refund:'+str(attempt),order_id=oid,amount=amount,reason=reason)
            return send(rule,f'Sorry about the missing food. We’ve refunded €{amount//100}.{amount%100:02d} to your card.','solved')
        except WorldError as e:
            if 'exceeds_remaining' not in e.message:
                raise
            rule = 'R19 R20 R22'
            money = payments()
    return send(rule)

