import datetime as dt
import re
from zoneinfo import ZoneInfo
from runtime import WorldError

ZONE = ZoneInfo('Europe/Dublin') # R6
LEAD, HOUR = 2, 18 # R6
WINDOW = 7 # R19
WEEK = 7 # R6 R8
DAYS = {'tue':1,'thu':3,'sat':5} # R6
CLAIMS = ('missing_item','spoiled_item')
RULE = dict(zip(('skip','pause','cancel','address_change','meal_swap',*CLAIMS),
                ('R7','R8','R9','R10','R11','R12','R14')))

def week(d):
    return d.strftime('%G-W%V')

def named(s,d):
    s=str(s or '').lower()
    m=re.search(r'(\d{4})-w(\d+)',s)
    if m: return dt.date.fromisocalendar(int(m[1]),int(m[2]),1)
    m=re.search(r'\d{4}-\d\d-\d\d',s)
    if m: return dt.date.fromisoformat(m[0])
    for i,w in enumerate('zero one two three four five six seven eight nine ten eleven twelve'.split()):
        s=re.sub(r'\b'+w+r'\b',str(i),s)
    m=re.search(r'(\d+|a|an)\s+(day|week|month|fortnight)',s)
    if m or 'fortnight' in s:
        n=int(m[1]) if m and m[1].isdigit() else 1
        unit=m[2] if m else 'fortnight'
        if unit=='month':
            y,b=divmod(d.month-1+n,12)
            return min(dt.date(d.year+y,b+1,1)+dt.timedelta(days=d.day-1),
                       dt.date(d.year+y+(b==11),(b+1)%12+1,1)-dt.timedelta(days=1))
        return d+dt.timedelta(days=n*{'day':1,'week':WEEK,'fortnight':14}[unit])
    if 'next week' in s: return d+dt.timedelta(days=WEEK)
    if 'this week' in s: return d
    m=re.search(r'\b(\d{1,2})(?:st|nd|rd|th)?\b',s)
    if m:
        month=next((i for i,x in enumerate('jan feb mar apr may jun jul aug sep oct nov dec'.split(),1) if x in s),None)
        for i in range(13):
            y,b=divmod(d.month-1+i,12)
            if month and month!=b+1: continue
            try: date=dt.date(d.year+y,b+1,int(m[1]))
            except ValueError: continue
            if date>=d: return date
    return None

def words(s):
    return {w.rstrip('s') for w in re.findall(r'\w+',str(s).lower()) if w not in ('the','and','with','a','meal','box')}

def handle(c):
    f,p,k=c.find,c.payload,c.kind
    now=c.now.astimezone(ZONE)
    today=now.date()
    def done(msg,status='handled'): return c.result(status,msg)
    def post(channel,key,text):
        c.act('teamchat_post',key,channel='approvals',text=text[:2000])   # 1.0.1 operator fix: 'kitchen'/'accounts' do not exist in the client's team chat (channel_unknown)
    refunds=c.get('refunds',{})
    for rid,r in refunds.items():
        if r.get('issued',str(today))<str(today) and rid!=f(p,'refund_id'):
            post('accounts',r['tid']+':late:'+rid,f"{rid} {r['oid']} {r['amount']} cents awaiting settlement")
    if k=='schedule.packing_report':
        w=f(p,'week')
        for rid,r in refunds.items():
            post('accounts',r['tid']+':late:'+rid,f"{rid} {r['oid']} {r['amount']} cents awaiting settlement")
        log=c.get('log:'+w,{})
        boxes=c.get('packed:'+w,[])
        summary=f"{w} delivery days: Tuesday (Tue), Thursday (Thu), Saturday (Sat). Boxes packed on record: {len(boxes)} {', '.join(boxes)}. Skips, pauses, cancellations, swaps and open complaints: " +(' | '.join(log.values()) or 'No recorded actions.')
        c.act('kitchen_file_packing_report','report:'+w,week=w,summary=summary[:2000])
        return done('R23, R15: report filed')
    if k not in ('ticket.created','approval.decided','refund.settled'):
        return done('Unsupported event','rejected')
    event='event:'+str(f(p,'event_id'))
    if k!='ticket.created' and c.get(event,None):
        saved=c.get(event,None)
        return done(*saved) if isinstance(saved,list) else done(saved)
    if k=='approval.decided':
        aid=f(p,'approval_id')
        tid=c.get('approval:'+aid,None)
        if not tid: return done('R17: unknown approval')
    elif k=='refund.settled':
        rid=f(p,'refund_id')
        if rid not in refunds: return done('R15: no outstanding refund')
        tid=refunds[rid]['tid']
    else: tid=f(p,'ticket_id')
    key='case:'+tid
    a=c.get(key,None)
    def act(tool,suffix,**args):
        return c.act(tool,tid+':'+suffix,**args)
    def log(label,msg):
        lk='log:'+week(today)
        rows=c.get(lk,{})
        rows[tid+label]=tid+' '+str(a['oid'])+' '+msg
        c.put(lk,rows)
    def finish():
        waiting=bool(a['plans'])
        status='pending' if waiting else 'open' if a['human'] or a['refund'] else 'pending' if a['ask'] else 'solved'
        if not waiting and a['messages']:
            msg='Thanks for getting in touch. '+' '.join(a['messages'])
            act('helpdesk_reply','reply',ticket_id=tid,text=msg[:1960]+'\n\nThe Larkspur Pantry team')
        act('helpdesk_set_status','status:'+status,ticket_id=tid,status=status)
        if a['complaint']: log('complaint','complaint '+status)
        summary=', '.join(a['rules'])+' R20: '+status
        a['result']=[summary,'deferred' if waiting else 'handled']
        c.put(key,a)
        if k!='ticket.created': c.put(event,a['result'])
        return done(*a['result'])
    def human(reason):
        a['human']=True
        a['rules'].append(reason)
        a['messages'].append('Our team will review this and get in touch.')
        post('kitchen',tid+':review:'+reason,tid+' '+str(a['oid'])+' needs review: '+reason)
    def ask(msg):
        a['ask']=True
        a['messages'].append(msg)
    if k=='refund.settled':
        a['refund']=False
        a['rules'].append('R15')
        c.put('settled:'+rid,dict(order_id=a['oid'],event_id=f(p,'event_id'),amount=f(p,'amount')))
        result=finish()
        del refunds[rid]
        c.put('refunds',refunds)
        return result
    if k=='approval.decided':
        if not a or aid not in a['plans']: return done('R17: already processed')
        check=c.call('teamchat_get_approval',approval_id=aid)
        decision=f(check,'status','decision','state','outcome')
        if decision not in ('approved','rejected'): decision=f(p,'decision')
        tool,args,msg,kind=a['plans'].pop(aid)
        a['rules'].append('R17')
        if decision=='approved':
            try:
                res=act(tool,kind+':'+aid,**args)
            except WorldError as e:
                if 'exceeds_remaining' not in e.message: raise
                human('R13 remaining balance changed')
            else:
                a['messages'].append(msg)
                log(kind,kind+' '+msg)
                if tool=='payments_refund':
                    rid=f(res,'refund_id','id','refundId','reference')
                    if rid:
                        refunds[rid]=dict(tid=tid,oid=a['oid'],amount=args['amount'],issued=str(today))
                        c.put('refunds',refunds)
                        a['refund']=True
                    else: human('R15 missing refund_id')
        else: a['messages'].append("We're sorry, we can't approve your "+kind.replace('_',' ')+" request.")
        return finish()
    if a: return done(*a['result'])
    ticket=c.call('helpdesk_get_ticket',ticket_id=tid)
    if f(ticket,'merged_into','merged_into_id','parent_ticket','merge_target'): return done('R2: merged')
    facts=c.read(ticket['text'])
    g=facts.get
    kinds=list(dict.fromkeys([g('request_kind')]+(g('other_requests') or [])))
    customer=f(ticket,'customer','customer_id','customerId','user_id')
    oid=f(p,'order_id') or f(ticket,'order_id','orderId','order_number','order_ref')
    item=g('target_item')
    safety=g('harm_reported') or 'allergen_in_box' in kinds
    a=dict(oid=oid,plans={},messages=[],rules=['R1'],human=False,ask=False,refund=False,
           complaint=safety or any(x in CLAIMS for x in kinds))
    if not customer:
        human('missing customer')
        return finish()
    order=None
    if not f(p,'order_id'):
        a['rules'].append('R4')
        c.call('helpdesk_search',query=customer)
        ids=f(c.call('orders_search',customer=customer),'order_ids',default=[])
        options={}
        for i in ids:
            obj=c.call('orders_get',order_id=i)
            if str(f(obj,'status','order_status','state','order_state')).lower() not in ('closed','cancelled','canceled','delivered','completed','fulfilled'):
                options[i]=obj
        if len(options)==1:
            oid,order=next(iter(options.items()))
            a['oid']=oid
        elif not safety:
            ask('Which order or subscription is this about?')
            return finish()
    signature=str((customer,oid,sorted(map(str,kinds)),sorted(words(item or g('new_meal'))),bool(safety)))
    first=c.get('first:'+signature,None)
    if first and first!=tid:
        act('helpdesk_merge','merge:'+first,ticket_id=tid,into_ticket_id=first)
        return done('R2: merged')
    c.put('first:'+signature,tid)
    if safety:
        a['rules'].append('R18')
        a['human']=True
        post('kitchen',tid+':safety',f"{tid} {oid} allergen: {g('allergen_named')}, illness/injury reported: {g('harm_reported')}, meal: {item}")
        a['messages'].append("We're looking into this now and someone will be in touch.")
        return finish()
    if not g('is_a_request',True) or any(x not in RULE for x in kinds):
        human('R20 unclassified request')
        return finish()
    order=order or c.call('orders_get',order_id=oid)
    sid=f(order,'subscription_id','subscriptionId','sub_id','subscription_ref') or f(ticket,'subscription_id','subscriptionId','sub_id','subscription_ref')
    if not sid: sid=f(f(order,'subscription'),'id','subscription_id','sub_id','subscriptionId')
    if not sid and isinstance(f(order,'subscription'),str): sid=f(order,'subscription')
    if not sid and str(g('order_id_named')).upper().startswith('SUB'): sid=g('order_id_named')
    delivered=f(order,'delivered_at','delivered','delivered_on','delivery_date','delivery_at','deliveredAt','delivered_date')
    if delivered and c.days_since(delivered)>=0:
        packed_key='packed:'+week(c.date(delivered))
        boxes=c.get(packed_key,[])
        if oid not in boxes: c.put(packed_key,boxes+[oid])
    received=f([ticket,p],'created_at','received_at','opened_at','createdAt','submitted_at','created','received','ticket_date')
    complaint_date=c.date(received) if received else today
    if a['complaint'] and delivered and (complaint_date-c.date(delivered)).days>WINDOW:
        human('R19 outside seven-day window')
        return finish()
    def review(tool,args,msg):
        amount=args.get('amount',0)
        res=act('teamchat_request_approval','approval:'+kind,channel='approvals',subject=tid,amount=amount,
                reason=f"{kind} {tool} {oid} {item or ''} {args}"[:2000])
        aid=f(res,'approval_id','id','approvalId','request_id')
        if not aid: return human('R16 missing approval_id')
        a['plans'][aid]=[tool,args,msg,kind]
        a['rules'].append('R16')
        c.put('approval:'+aid,tid)
    sub={}
    payments=None
    def subscription():
        nonlocal sid,sub
        if sub: return sub
        for source in (p,order,ticket,payments):
            ref=f(source,'subscription_id','subscriptionId','sub_id','subscription_ref','subscription_key','subId','sub','subscription_number','subscription')
            if isinstance(ref,dict): ref=f(ref,'subscription_id','id','ref','key')
            if ref and isinstance(ref,str):
                sid=ref
                break
        if sid:
            sub=c.call('orders_get_subscription',subscription_id=sid)
            return sub
        # Search by customer and sample-style references. Verify ownership before use.
        candidates=[customer,oid]
        for value in (customer,oid):
            suffix=re.sub(r'^(?:CUST(?:OMER)?|ORD(?:ER)?|C|O)[-_]?', '', str(value),flags=re.I)
            candidates.extend(['SUB-'+suffix,'SUB'+suffix])
        for ref in dict.fromkeys(candidates):
            try:
                record=c.call('orders_get_subscription',subscription_id=ref)
            except WorldError as e:
                if not re.search('not.?found|unknown|no such|404|does not exist',e.message,re.I): raise
                continue
            owner=f(record,'customer','customer_id','customerId','user_id')
            actual=f(record,'subscription_id','subscriptionId','sub_id','subscription_ref')
            if actual and owner==customer:
                sid=actual
                sub=record
                break
        return sub
    for kind in sorted(kinds,key=lambda x:x in CLAIMS):
        a['rules'].append(RULE[kind])
        if kind in CLAIMS:
            if not delivered:
                human('R19 missing delivered_at')
                continue
            if kind=='spoiled_item' and not g('photo_provided'):
                ask('Could you send a photo of the spoiled item?')
                continue
            a['rules'].extend(['R5','R13'])
            if payments is None: payments=c.call('payments_get',order_id=oid)
            price_fields=('price','unit_price','price_cents','amount','line_total','total','price_minor','unit_price_cents','amount_cents','price_pence','item_price','meal_price','line_price','unit_amount','unit_price_minor','priceCents','unitPrice','cents','pence','minor','unit','paid','cost','value','amount_minor','unit_cents','line_amount','line_total_cents','unit_amount_cents','price_in_cents','minor_units','unit_cost','paid_cents','unit_pence')
            def price(row):
                if not isinstance(row,dict): return None
                normalized={re.sub('[^a-z0-9]','',k.lower()):v for k,v in row.items()}
                for key in price_fields:
                    val=normalized.get(key.lower().replace('_',''))
                    if isinstance(val,dict):
                        val=f(val,'minor','cents','value','amount','pence','minor_units')
                    if str(val).isdigit(): return int(val)
                for key,val in normalized.items():
                    if re.fullmatch(r'(meal|line|item|unit|product)?(price|amount|cost|total|paid)(in)?(minorunits|minor|cents|pence|eur|gbp)?',key) and str(val).isdigit():
                        return int(val)
                return None
            def get_lines(source):
                if not isinstance(source,dict): return []
                fallback=[]
                for field in ('lines','items','line_items','meals','order_lines','meal_lines','contents','products','box_items','order_items','meal_prices','lineItems','prices','meal_items','orderLines','line_prices','item_prices','mealPrices','box_contents','lineitems','breakdown','meal_costs','meal_prices_cents','line_amounts','line_prices_cents','meal_prices_minor','line_prices_minor','box_meals','line','order_line'):
                    rows=f(source,field)
                    if isinstance(rows,list) and rows and all(isinstance(r,list) and len(r)==2 for r in rows):
                        rows=[dict(name=n,price=v) for n,v in rows]
                    if isinstance(rows,dict):
                        if any(key in rows for key in price_fields):
                            rows=[rows]
                        else:
                            rows=[dict({'name':n},**v) if isinstance(v,dict) else
                                  dict(name=n,price=v if str(v).isdigit() else None)
                                  for n,v in rows.items()]
                    if isinstance(rows,list) and rows:
                        if all(price(r)!=None for r in rows): return rows
                        fallback=fallback or rows
                if fallback: return fallback
                for name,value in source.items():
                    if isinstance(value,list) and value and all(isinstance(r,dict) and
                            price(r) is not None for r in value):
                        return value
                    if isinstance(value,dict) and name not in ('address','customer','shipping','billing','tax'):
                        nested=get_lines(value)
                        if nested: return nested
                if any(field in source for field in ('meal','item','meal_name','item_name','line_id','sku','product')) and any(
                        field in source for field in price_fields if field not in ('total','amount')):
                    return [source]
                return []
            lines=[]
            def sources():
                yield order
                yield payments
                for record in (ticket,p):
                    detail=f(record,'order','order_details','order_snapshot','box_order')
                    if detail and f(detail,'order_id','orderId',default=oid)==oid:
                        yield detail
                    for field in ('order_lines','order_items','meal_lines','line_items'):
                        if f(record,field):
                            yield {field:f(record,field)}
                if sid or sub:
                    details=subscription()
                    if f(details,'customer','customer_id','customerId','user_id',default=customer)!=customer:
                        return
                    for record in f(details,'orders','boxes','deliveries',default=[]) or []:
                        if f(record,'order_id','orderId','id')==oid:
                            yield record
                    if f(details,'order_id','orderId')==oid:
                        yield details
            for source in sources():
                rows=get_lines(source)
                if rows and all(price(r) is not None for r in rows):
                    lines=rows
                    break
                lines=lines or rows
            if not lines:
                # R5/R13 A single meal may be flattened onto the order.
                fields=[prefix+suffix for prefix in ('meal_','line_','item_','unit_')
                        for suffix in ('price','price_cents','price_minor','cents','amount','cost')]
                unit=f([order,payments,ticket,p],*fields,'mealPrice','linePrice')
                if isinstance(unit,dict): unit=price(unit)
                if str(unit).isdigit(): lines=[dict(price=int(unit))]
            if not lines:
                human('R13 missing order lines')
                continue
            chosen=[]
            if len(lines)==1: chosen=lines
            else:
                for part in re.split(r',|\band\b|&|\+',str(item or ''),flags=re.I):
                    scores=[len(words(part)&words(f(l,'name','title','meal_name','product_name','item_name','meal','item','description',default=l))) for l in lines]
                    if not max(scores) or scores.count(max(scores))!=1:
                        chosen=[]
                        break
                    line=lines[scores.index(max(scores))]
                    if line not in chosen: chosen.append(line)
            if not chosen:
                ask('Which meal or item was affected?')
                continue
            prices=[price(l) for l in chosen]
            remaining=f([payments,order],'remaining','remaining_amount','refundable','balance','remaining_cents','remaining_minor')
            if None in prices or remaining is None:
                human('R13 missing line price' if None in prices else 'R13 missing remaining')
                continue
            amount=min(sum(map(int,prices)),int(remaining))
            if amount<=0:
                human('R13 no remaining balance')
                continue
            refund=kind=='missing_item'
            review('payments_refund' if refund else 'payments_issue_credit',dict(order_id=oid,amount=amount,reason=kind+' '+str(item or tid)),
                   f"We've issued €{amount//100}.{amount%100:02d} "+('as a refund to your card.' if refund else 'in store credit.'))
            continue
        address=g('new_address')
        meal=g('new_meal')
        if kind=='meal_swap' and not meal:
            ask('Which meal would you like instead?')
            continue
        if kind=='address_change' and not address:
            ask('What is your new delivery address?')
            continue
        if kind=='pause' and not g('week_named'):
            ask('How long would you like to pause?')
            continue
        if kind!='address_change' and not sid:
            subscription()
        if kind!='address_change' and not sid:
            human('missing subscription_id')
            continue
        if sid and kind in ('meal_swap','skip','address_change') and not sub:
            sub=c.call('orders_get_subscription',subscription_id=sid)
        args=dict(subscription_id=sid)
        if kind=='cancel':
            review('subscription_cancel',args,'Your subscription is cancelled.')
        elif kind=='pause':
            end=named(g('week_named'),today)
            if not end: ask('What date should your pause end?')
            else: review('subscription_pause',dict(args,until_week=week(end)),f'Your subscription is paused until {week(end)}.')
        elif kind=='meal_swap':
            allergens=f(sub,'allergens','declared_allergens','allergies','avoid')
            if allergens is None:
                human('missing allergens')
                continue
            ingredients=words(meal)
            for m in f(sub,'meals','menu','meal_options','items',default=[]):
                if words(f(m,'name','title','meal_name','label'))==words(meal): ingredients |= words(m)
            conflict=words(allergens)&ingredients
            for group in ('nut peanut almond cashew walnut hazelnut pistachio pecan','dairy milk cheese cream butter yoghurt','gluten wheat pasta bread','fish salmon tuna cod','shellfish prawn shrimp crab','soy soya tofu miso'):
                if words(allergens)&words(group) and ingredients&words(group): conflict |= words(allergens)&words(group)
            if conflict: a['messages'].append("We can't swap to that meal because of your declared "+', '.join(sorted(conflict))+" allergy.")
            else: review('subscription_swap',dict(args,meal=meal),f"Your next meal has been changed to {meal}.")
        else:
            a['rules'].append('R6')
            date=f(order,'next_delivery','next_delivery_date','delivery_date','scheduled_for','delivery_at','next_delivery_at') or f(sub,'next_delivery','next_delivery_date','delivery_date','next_delivery_at')
            day=f(order,'delivery_day','weekday','delivery_weekday','box_day') or f(sub,'delivery_day','weekday','delivery_weekday','box_day')
            target=named(g('week_named'),today)
            if not date and delivered and (kind=='address_change' or not day or c.date(delivered)>=today): date=delivered
            base=c.date(date) if date else None
            wd=DAYS.get(str(day).lower()[:3],base.weekday() if base else None)
            if kind=='skip' and base and base<today and wd is not None:
                base=today+dt.timedelta(days=(wd-today.weekday())%WEEK)
            if wd is None and target and target.weekday() in DAYS.values(): wd=target.weekday()
            if wd not in DAYS.values():
                human('R6 missing delivery day')
                continue
            box=(target+dt.timedelta(days=wd-target.weekday()) if target else base or today+dt.timedelta(days=(wd-today.weekday())%WEEK))
            late=now>=dt.datetime.combine(box-dt.timedelta(days=LEAD),dt.time(HOUR),ZONE)
            if late: box+=dt.timedelta(days=WEEK)
            if kind=='skip':
                review('subscription_skip',dict(args,week=week(box)),f"Your box for {week(box)} will be skipped.")
            elif late:
                post('kitchen',tid+':address',f"{oid} {customer} next delivery {week(box)}: {address}")
                a['messages'].append('The packing cutoff has passed, so your new address applies from the next delivery.')
            else:
                act('orders_update_address','address',order_id=oid,address=address)
                a['messages'].append('Your delivery address has been updated.')
    return finish()



