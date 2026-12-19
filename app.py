import datetime as dt
import re
from zoneinfo import ZoneInfo
from decimal import Decimal, ROUND_HALF_UP
from runtime import WorldError

DAYS = ('mon','tue','wed','thu','fri','sat','sun')  # R5
CUTOFF = {'tue':'sun 18:00','thu':'tue 18:00','sat':'thu 18:00'}  # R5
ZONE = 'Europe/Dublin'  # R5
CHANNEL = None  # R12 No confirmed channel
RULES = dict(skip='R7', pause='R8', cancel='R9', swap_meal='R10, R11',
             missing_item='R14', spoiled_item='R15', change_address='R6')


def week_for(now, config, day, target):
    now = now.astimezone(ZoneInfo(config.get('tz') or ZONE))
    day = str(day).lower()[:3]
    if day not in CUTOFF:
        return None
    cutoff, clock = config.get('cutoffs', CUTOFF).get(day,CUTOFF[day]).split()
    offset = DAYS.index(day)
    lead = (offset - DAYS.index(cutoff[:3].lower())) % 7
    monday = now.date() - dt.timedelta(days=now.weekday())
    def closed(start):
        date = start + dt.timedelta(days=offset-lead)
        return now >= dt.datetime.combine(date, dt.time.fromisoformat(clock), now.tzinfo)
    while closed(monday):
        monday += dt.timedelta(weeks=1)
    if target:
        try:
            named = dt.date.fromisoformat(str(target))
            if not closed(named):
                monday = named
        except ValueError:
            pass
    return monday.strftime('%G-W%V')


def words(value):
    return {w.rstrip('s') for w in re.findall(r'\w+',str(value).lower())
            if w not in ('and','with','the','a','of','my')}


def matches(lines, item, find):
    if len(lines)==1:
        return lines
    names = [words(find(x,'name','title','meal','product_name','description',default='')) |
             words(find(x,'parts','components','contents','kit_parts',default=[])) for x in lines]
    exact = [line for line,n in zip(lines,names) if words(item) == n and n]
    if len(exact)==1:
        return exact
    chosen = set()
    for part in re.split(r'\s*(?:[,;&+]|\band\b)\s*',str(item or ''),flags=re.I):
        tokens = words(part)
        if not tokens:
            continue
        scores = [len(tokens & n) for n in names]
        best = max(scores)
        if not best or scores.count(best)>1:
            return []
        chosen.add(scores.index(best))
    return [lines[i] for i in sorted(chosen)]


def respond(c,t,r,msg,status='solved',suffix=''):
    c.act('helpdesk_reply','reply-'+t+suffix,ticket_id=t,
          text=msg+'\n\nThe Larkspur Pantry team')
    c.act('helpdesk_set_status','status-'+t+'-'+status+suffix,ticket_id=t,status=status)
    return c.result('handled',r+' '+msg)


def hand(c,t,r,why,suffix=''):
    return respond(c,t,r+', R23 ('+why+')',
                   'Thanks for letting us know. A colleague will follow up with you.','open',suffix)


def record(c,week,t,entry):
    if week:
        key = 'report:'+week
        log = c.get(key,{})
        log[t] = entry
        c.put(key,log)


def execute(c,plan):
    t,r,k,w,o,args = [plan[x] for x in ('ticket','rule','kind','week','order','args')]
    action = {'swap_meal':'swap','spoiled_item':'credit','missing_item':'refund',
              'change_address':'addr'}.get(k,k)
    tool = {'credit':'payments_issue_credit','refund':'payments_refund',
            'addr':'orders_update_address'}.get(action,'subscription_'+action)
    try:
        result = c.act(tool,action+'-'+t,**args)
    except WorldError as e:
        if 'exceeds_remaining' in e.message:
            return hand(c,t,r+', R18','exceeds_remaining')
        raise
    if action=='refund':
        rid = c.find(result,'refund_id','id','refundId','reference')
        if rid:
            c.put('refund:'+str(rid),t)
        c.put('reforder:'+o,t)
    record(c,w,t,o+' '+k+' '+plan['detail'])
    msg = {'refund':'We’ve issued a refund to your card',
           'credit':'We’ve issued store credit',
           'addr':'We’ve updated your delivery address',
           'skip':'We’ve skipped your box','pause':'We’ve paused your subscription until '+str(w),
           'cancel':'We’ve cancelled your subscription','swap':'We’ve switched your meal to '+str(args.get('meal'))}[action]
    if 'amount' in args:
        msg += f" for €{Decimal(args['amount'])/100:.2f}"
    elif w and action!='pause':
        msg += ' for '+w
    return respond(c,t,r,msg+'.')


def ticket(c,t,o,original=None):
    f = c.find
    data = original or c.call('helpdesk_get_ticket',ticket_id=t)
    facts = c.read(data['text'])
    k = facts.get('request_kind')
    if facts.get('not_a_request'):
        return respond(c,t,'R2','Hello! We can help with skips, pauses, cancellations, address changes, meal swaps and missing or spoiled items.')
    def ask(r,msg):
        return respond(c,t,r,msg,'pending')
    def refer(r,why):
        return hand(c,t,r,why)
    safety = facts.get('allergy_safety_issue')
    if not o:
        if safety:
            return refer('R25','allergy safety issue')
        customer = f(data,'customer','customer_id','customerId','email')
        if not customer:
            return refer('R4','missing customer')
        ids = f(c.call('orders_search',customer=customer),'order_ids','orders','results','ids',default=[])
        if len(ids)!=1:
            return ask('R4','Could you send us your order number, please?')
        o = ids[0] if isinstance(ids[0],str) else f(ids[0],'order_id','id','orderId','number')
        if not o:
            return refer('R4','missing order_id')
    prior = f(c.call('helpdesk_search',query=o),'ticket_ids','tickets','results','ids',default=[])
    if safety:
        return refer('R25','allergy safety issue')
    if k not in RULES:
        return refer('R1','unclear request')
    index = 'first:'+o+':'+k
    first = c.get(index,None)
    earlier = None
    for row in prior:
        if first:
            break
        other = row if isinstance(row,str) else f(row,'ticket_id','id','ticketId','number')
        if not other or other==t:
            continue
        nums = [re.findall(r'\d+',x) for x in (other,t)]
        if all(nums) and int(nums[0][-1])>int(nums[1][-1]):
            continue
        old = c.call('helpdesk_get_ticket',ticket_id=other)
        if f(old,'order_id','orderId','order_number',default=o)!=o:
            continue
        kind = f(old,'request_kind') or f(row,'request_kind')
        if old.get('text'):
            previous = c.read(old['text'])
            if previous.get('not_a_request') or previous.get('allergy_safety_issue'):
                continue
            kind = previous.get('request_kind') or kind
        if kind==k:
            first = other
            earlier = old
    c.put(index,first or t)
    if first and first!=t:
        c.act('helpdesk_merge','merge-'+t,ticket_id=t,into_ticket_id=first)
        done = 'done:'+first
        if not c.get(done,None):
            earlier = earlier or c.call('helpdesk_get_ticket',ticket_id=first)
            status = f(earlier,'status','state','ticket_status',default='open')
            if str(status).lower() not in ("closed","solved","merged"):
                outcome = ticket(c,first,o,earlier)
                c.put(done,outcome)
                return c.result(outcome['status'],'R3 merged into '+first+'; '+outcome['summary'])
        return c.result('handled','R3 merged into '+first)
    config = c.call('kitchen_get_cutoffs')
    r = RULES[k]
    target = facts.get('target_week')
    weeks = re.findall(r'\d{4}-W\d{2}',str(target))
    if k=='skip' and (len(set(weeks))>1 or isinstance(target,list) and len(target)>1 or
                      re.search(r'\b(?:[2-9]|\d{2,}|two|three|four|several|multiple) weeks',str(target),re.I)):
        return ask(r,'Which one week would you like to skip?')
    if k=='change_address' and not facts.get('new_address'):
        return ask(r,'Could you send your new delivery address, please?')
    order = c.call('orders_get',order_id=o)
    sources = [order,data,c.payload]
    sources.extend(row for row in prior if isinstance(row,dict)
                   and f(row,'ticket_id','ticketId','id')==t)
    embedded = f(sources,'subscription','subscription_details','subscription_info','subscriptions','active_subscription','subscriptionIdRef')
    sid = f(sources,'subscription_id','sub_id','subscriptionId','subscription_ref','subscription_key','subId','subscription_number','subscriptionID','subscription_ids','active_subscription_id','subscription_code','subscription_reference','sub',default=embedded)
    if isinstance(sid,list):
        sid = sid[0] if len(sid)==1 else None
    if isinstance(sid,dict):
        sid = f(sid,'id','subscription_id','sub_id','subscriptionId')
    if not sid and k=='swap_meal':
        customer = f(sources,'customer','customer_id','customerId','account_id')
        if isinstance(customer,str) and customer:
            lookup = c.call('orders_search',customer=customer)
            for row in f(lookup,'orders','results','matches','records',default=[]) or []:
                if isinstance(row,dict) and f(row,'order_id','id','orderId','number')==o:
                    sid = f(row,'subscription_id','sub_id','subscriptionId','subscription_ref')
                    break
            if not sid and isinstance(lookup,dict):
                sid = f({a:b for a,b in lookup.items() if isinstance(b,str)},
                        'subscription_id','active_subscription_id','subscriptionId','sub_id')
    day = f(order,'delivery_day','delivery_weekday','weekday','box_day','deliveryDay')
    sub = embedded if isinstance(embedded,dict) else {}
    if sid and (not day or k=='swap_meal'):
        sub = c.call('orders_get_subscription',subscription_id=sid)
        day = day or f(sub,'delivery_day','delivery_weekday','weekday','box_day','deliveryDay')
    delivery = f(order,'delivery_date','scheduled_delivery','deliver_on','delivery_at','delivered_at')
    if not day and delivery:
        day = DAYS[c.date(delivery).weekday()]
    w = week_for(c.now,config,day,weeks[-1] if weeks else target)
    detail = ''
    amount = 0
    if k in ('missing_item','spoiled_item'):
        detail = str(facts.get('item_name') or '')
        record(c,w,t,o+' '+k+' '+detail)
        if k=='spoiled_item' and not facts.get('photo_attached'):
            return ask(r,'Could you send a photo of the spoiled item, please?')
        r += ', R17'
        final = f(order,'final_sale','is_final_sale','finalSale','is_final')
        gift = f(order,'gift_card','is_gift_card','giftCard','paid_with_gift_card')
        if final or gift or final is None or gift is None:
            return refer(r,'restricted or missing final_sale/gift_card flags')
        pay = c.call('payments_get',order_id=o)
        r += ', R16'
        lines = f(order,'lines','line_items','items','order_lines','meals')
        if not lines:
            return refer(r,'missing order lines')
        selected = matches(lines,detail,f)
        if not selected:
            return ask(r,'Which item or items in your box were affected?')
        total = Decimal(0)
        for line in selected:
            price = f(line,'price','unit_price','price_cents','amount','line_total','meal_price','total')
            if price is None:
                lid = f(line,'id','line_id','item_id','lineId')
                for paid in f(pay,'lines','items','line_items','order_lines',default=[]):
                    if lid and f(paid,'line_id','id','item_id','lineId')==lid:
                        price = f(paid,'price','unit_price','price_cents','amount','line_total')
                        break
            if price is None:
                return refer(r,'missing line price')
            total += Decimal(str(price))
        amount = int(total.quantize(Decimal('1'),rounding=ROUND_HALF_UP))
        remaining = f(pay,'remaining','remaining_amount','refundable','available','balance')
        if remaining is None or amount>int(remaining) or amount<=0:
            return refer(r+', R18','missing or insufficient remaining balance')
        args = dict(order_id=o,amount=amount,reason=k.replace('_',' '))
    elif k=='change_address':
        if not w:
            return refer('R5, R6','missing delivery_day')
        args = dict(order_id=o,address=facts['new_address'])
        r += ', R5'
    else:
        args = dict(subscription_id=sid)
        if k=='swap_meal':
            meal = facts.get('swap_meal')
            if not meal:
                return ask(r,'Which meal would you like instead?')
            profile = [sub,order,data,c.payload]
            allergens = f(profile,'declared_allergens','allergens','allergies','allergen_list','allergens_declared','customer_allergens','allergen','declaredAllergens','allergy','allergens_to_avoid','dietary_allergens','avoid_allergens','allergen_flags','allergen_preferences')
            meals = f(profile,'meals','menu','meal_options','available_meals','meal_allergens','meal_catalog')
            if allergens is None:
                field = 'subscription_id' if not sid else 'subscription allergens'
                return respond(c,t,r+', R23 missing '+field,
                    'We cannot swap to the requested meal because we cannot rule out an allergen conflict. A colleague will follow up with you.','open')
            ingredients = words(meal)
            for entry in meals or []:
                if isinstance(entry,dict) and words(f(entry,'name','title','meal','meal_name'))==words(meal):
                    ingredients |= words(entry)
            if isinstance(meals,dict):
                for name, info in meals.items():
                    if words(name)==words(meal):
                        ingredients |= words(info)
            mapping = f(profile,'meal_allergens','allergens_by_meal','menu_allergens')
            if isinstance(mapping,dict):
                for name, info in mapping.items():
                    if words(name)==words(meal):
                        ingredients |= words(info)
            if ingredients & words('peanut almond cashew hazelnut pistachio pecan walnut macadamia'):
                ingredients.add('nut')
            if ingredients & words('milk cream cheese butter yoghurt yogurt'):
                ingredients.add('dairy')
            if 'dairy' in ingredients:
                ingredients.add('milk')
            if any(x and any(y.endswith(x) for y in ingredients) for x in words(allergens)):
                return respond(c,t,r,'We can’t make this swap because the meal conflicts with a declared allergen.')
            if meals is None or not sid:
                return refer(r,'missing subscription_id or meals')
            args['meal'] = detail = meal
        if k in ('skip','pause'):
            args['week' if k=='skip' else 'until_week'] = w
    plan = dict(ticket=t,rule=r,kind=k,week=w,order=o,args=args,detail=detail)
    if k in ('change_address','missing_item'):
        return execute(c,plan)
    plan['rule'] += ', R12, R13'
    if not CHANNEL:
        return refer(r+', R12','no confirmed approval channel')
    if None in args.values():
        return refer(r,'missing subscription_id or delivery_day')
    res = c.act('teamchat_request_approval','appr-'+t,channel=CHANNEL,subject=o,amount=amount,
                reason=f'{t}: customer requests {k} {detail} {w or ""}')
    aid = f(res,'approval_id','id','approvalId','reference')
    if not aid:
        return refer('R12','missing approval_id')
    c.put('plan:'+aid,plan)
    return c.result('deferred',r+', R12 awaiting approval')


def handle(ctx):
    c,p = ctx,ctx.payload
    if c.kind=='ticket.created':
        t = p['ticket_id']
        key = 'done:'+t
        result = c.get(key,None)
        if not result:
            result = ticket(c,t,p.get('order_id'))
            c.put(key,result)
        return result
    if c.kind=='schedule.packing_report':
        w = p['week']
        entries = c.get('report:'+w,{})
        summary = '\n'.join(t+' '+v for t,v in entries.items()) or 'No changes or item issues recorded for '+w
        c.act('kitchen_file_packing_report','packing-'+w,week=w,summary=summary[:2000])
        return c.result('handled','R20 filed '+w)
    if c.kind=='refund.settled':
        key = 'settled:'+p['event_id']
        t = c.get('refund:'+p['refund_id'],None) or c.get('reforder:'+p['order_id'],None)
        if t and not c.get(key,False):
            c.act('helpdesk_set_status','status-'+t+'-solved',ticket_id=t,status='solved')
            c.put(key,True)
        return c.result('handled','R19 settlement acknowledged')
    if c.kind=='approval.decided':
        aid,d = p['approval_id'],p['decision']
        plan = c.get('plan:'+aid,None)
        if not plan:
            return c.result('handled','R13 no associated approval')
        t = plan['ticket']
        key = 'decision:'+aid
        old = c.get(key,None)
        if old and old!=d:
            result = hand(c,t,'R13','conflicting decisions','-conflict')
        elif old and c.get('done:'+t,{}).get('status')=='handled':
            return c.get('done:'+t,None)
        else:
            c.put(key,d)
            result = execute(c,plan) if d=='approved' else respond(c,t,plan['rule'],'Sorry, we couldn’t complete your request.')
        c.put('done:'+t,result)
        return result
    return c.result('rejected','R1 unrelated event')

