import datetime as dt
import re, json
from zoneinfo import ZoneInfo
from decimal import Decimal, ROUND_HALF_UP
from runtime import WorldError

LIMIT = 2000  # R13
WINDOW = 7  # R10
ZONE = ZoneInfo('Europe/Dublin')  # R4
CHANGE_DATE = dt.date(2026, 3, 10)  # R4
CUTOFF = {'tue':'sun 18:00','thu':'tue 12:00','sat':'thu 18:00'}  # R4
DAYS = 'mon tue wed thu fri sat sun'.split()
DAY = dt.timedelta(days=1)
WEEK = 7 * DAY  # R4, R5

def week(d):
    return d.strftime('%G-W%V')

def named(s, today):
    s = ' '.join(str(s).lower().replace('_',' ').split())
    s = re.sub(r'\b(?:ord|sub)-[\w-]+', '', s).strip()
    s = re.sub(r"week (?:of|starting|commencing) (?:the )?", "", s)
    m=re.search(r'\b(?:(\d{4})[- ]?)?(?:week|w)\s*(\d{1,2})\b',s)
    if m:
        try: return dt.date.fromisocalendar(int(m[1] or today.isocalendar()[0]),int(m[2]),1)
        except ValueError: return None
    clean=re.sub(r'(\d)(st|nd|rd|th)\b',r'\1',s.replace(',',''))
    for pattern,fmt in [(r'\d{1,2}/\d{1,2}', '%d %m'),(r'\d{1,2} [a-z]+','%d %B'),(r'[a-z]+ \d{1,2}','%B %d')]:
        for match in re.finditer(r'\b'+pattern+r'\b(?:[ /](\d{4}))?',clean):
            for form in (fmt,fmt.replace('%B','%b')):
                try:
                    value=match[0].replace('/',' ')
                    if not match[1]: value+=' '+str(today.year)
                    date=dt.datetime.strptime(value,form+' %Y').date()
                    if not match[1] and date < today-WEEK:
                        if today.month != 12 or date.month != 1: return None
                        date=date.replace(year=today.year+1)
                    return date
                except ValueError: continue
    if 'tomorrow' in s: return today+DAY
    if s=='today': return today
    if 'week after next' in s or 'fortnight' in s: return today+14*DAY
    s=re.sub(r'\b(?:coming|upcoming|following) week\b','next week',s)
    if s=='next': return today+7*DAY
    m = re.search(r'\d{4}-(?:w\d\d|\d\d-\d\d)',s)
    if m:
        try:
            return dt.date.fromisoformat(m[0].upper())
        except ValueError:
            return None
    for i,d in enumerate(DAYS):
        if re.search(r'\b'+d+r'[a-z]*\b',s):
            if "next "+d in s and "this week" not in s: return today + (7+i-today.weekday())*DAY
            if "this "+d in s: return today + (i-today.weekday())*DAY
            if "next week" in s or "this week" in s:
                return today + (i-today.weekday() + (7 if 'next week' in s else 0))*DAY
            return today + ((i-today.weekday())%7 or (7 if 'next' in s else 0))*DAY
    if 'next week' in s: return today+7*DAY
    if 'this week' in s: return today
    m = re.search(r'\b(\d{1,2})(?:st|nd|rd|th)\b',s)
    if m:
        for i in range(-today.weekday(), 366):
            date = today+i*DAY
            if date.day == int(m[1]) and (not re.search(r'\b(?:jan|feb|mar|apr|may|jun|jul|aug|sep|oct|nov|dec)',s) or date.strftime('%b').lower() in s):
                return date

def words(s):
    return {x.rstrip('s') for x in re.findall(r'\w+',str(s).lower()) if x not in ('and','the','with','meal','a')}

def match(lines,s,f):
    if len(lines)==1: return lines
    scores=[len(words(s)&words(f(l,'name','meal_name','title','product_name','description','meal',default=''))) for l in lines]
    return [l for l,v in zip(lines,scores) if v and v==max(scores)]

def handle(c):
    f,p,k=c.find,c.payload,c.kind
    now=c.now.astimezone(ZONE)
    today=now.date()
    wk=week(today)
    tid=f(p,'ticket_id')
    key={'ticket.created':'ticket_id','approval.decided':'approval_id','refund.settled':'refund_id','schedule.packing_report':'week'}.get(k)
    if not key: return c.result('rejected','Unsupported delivery')
    ident=f(p,key)
    cache=k+':'+str(ident)
    event=k+':event:'+str(f(p,'event_id')) if f(p,'event_id') else None
    old=c.get(cache) or (event and c.get(event))
    if old: return old
    def done(summary,status='handled'):
        result=c.result(status,summary)
        c.put(cache,result)
        if event: c.put(event,result)
        return result
    if k=='schedule.packing_report':
        log=c.get('log:'+ident,{})
        summary='Box outcomes for '+ident+'\n'+'\n'.join(x+' '+y for x,y in log.items())
        c.act('kitchen_file_packing_report',ident,week=ident,summary=summary[:2000] if log else 'No recorded changes or pending items for '+ident)
        return done('R20 packing report '+ident)
    rules='R1 R3'
    kind='request'
    oid=f(p,'order_id')
    def log(outcome):
        data=c.get('log:'+wk,{})
        data[tid]=kind+' '+outcome
        c.put('log:'+wk,data)
    def status(state):
        c.act('helpdesk_set_status',tid+':'+k+':'+state,ticket_id=tid,status=state)
    def reply(msg):
        c.act('helpdesk_reply',tid+':'+k+':reply',ticket_id=tid,text=msg[:1900]+'\n\nThe Larkspur Pantry team')
    def finish(msg,state='solved'):
        reply(msg)
        status(state)
        log(state+' '+msg)
        return done(rules+' R17 '+msg)
    def ask(msg):
        return finish(msg,'pending')
    def hand(reason):
        try:
            c.act('teamchat_post',tid+':handoff',channel='accounts',text=f'{tid} {oid or ""} {kind} needs review. {reason}'[:2000])
        except WorldError as e:
            if 'channel_unknown' not in e.message: raise
            reason+=' accounts unavailable'
        if 'ticket_merged' not in reason: status('open')
        log('pending review '+reason)
        return done(rules+' R18 '+reason)
    def execute(plan):
        tool,args,msg=plan['tool'],plan['args'],plan['msg']
        result=c.act(tool,tid+':'+tool,**args)
        if tool=='payments_refund':
            rid=f(result,'refund_id','refundId','id','reference')
            if not rid: return hand('Refund issued but missing refund_id')
            c.put('refund:'+rid,tid)
        if plan.get('conflict'):
            reply(msg)
            return hand('R19 requested remedy differs from policy. '+msg)
        return finish(msg)
    try:
        if k=='refund.settled':
            rules='R14'
            tid=c.get('refund:'+ident)
            if not tid: return done('R14 unknown refund ignored')
            kind='refund'
            return finish('Your refund has settled. Thanks for your patience!')
        if k=='approval.decided':
            plan=c.get('approval:'+ident)
            if not plan: return done('R13 R15 unknown approval ignored')
            tid,oid,kind,rules=map(plan.get,['tid','oid','kind','rules'])
            if f(p,'decision')!='approved':
                reply('A colleague will follow up with you about your request.')
                return hand('Approval rejected '+ident)
            return execute(plan)
        ticket=c.call('helpdesk_get_ticket',ticket_id=tid)
        facts=c.read(ticket['text'])
        g=facts.get
        kind=g('request_kind') or 'unknown'
        customer=f(ticket,'customer','customer_id','customerId','account_id','user_id')
        sid=f(facts,'subscription_id_named','subscription_id','subscriptionId','subscription_hint') or f(p,'subscription_id_named','subscription_id','subscriptionId')
        hint=g('order_hint') or ''
        # R3: intake may place the named subscription in the order hint.
        if kind in ("skip","pause","cancel","meal_swap"):
            for value in (hint,oid,g("week_named")):
                refs=set(re.findall(r"\bSUB-[A-Z0-9]+(?:-[A-Z0-9]+)*\b",str(value or "").upper()))
                if not sid and len(refs)==1:
                    sid=next(iter(refs))
            if oid and sid and oid.upper()==str(sid).upper(): oid=None
        if customer:
            c.call('helpdesk_search',query=customer)
        if not oid and customer and kind in ('complaint','address_change','skip','pause','cancel','meal_swap') and not g('allergen_reaction'):
            ids=f(c.call('orders_search',customer=customer),'order_ids','ids',default=[])
            hits=[i for i in ids if i.lower() in hint.lower()]
            if not hits and len(ids)>1 and hint:
                for i in ids:
                    rec=c.call('orders_get',order_id=i)
                    date=f(rec,'delivered_at','delivery_date','scheduled_at','delivered')
                    if date and (str(date)[:10] in hint or c.date(date).strftime('%a').lower() in hint.lower()): hits.append(i)
            if len(hits or ids)==1: oid=(hits or ids)[0]
        sig=json.dumps([customer,oid or hint,sid,kind,*[str(g(x) or '').strip().lower() for x in ('item_named','item_condition','new_meal','new_address','week_named','photo_sent','allergen_reaction')]])
        if customer and (oid or sid or hint) and kind not in ('other','unknown'):
            first=c.get('first:'+sig)
            if first and first!=tid:
                c.act('helpdesk_merge',tid+':merge',ticket_id=tid,into_ticket_id=first)
                return done('R15 merged into '+first)
            c.put('first:'+sig,tid)
        if g('allergen_reaction'): return hand('Urgent food safety or allergen report')
        if not g('is_request') or kind in ('other','unknown'):
            rules+=' R2'
            return ask('Thanks for getting in touch! What can we help you with?')
        if not customer: return hand('Missing customer')
        sub=kind in ('skip','pause','cancel','meal_swap')
        if sub and not sid: return ask('Could you send us your subscription ID?')
        if not sub and not oid: return ask('Which order is this about? Please send your order ID.')
        amount=0
        conflict=False
        if sub:
            args={'subscription_id':sid}
            tool='subscription_'+('swap' if kind=='meal_swap' else kind)
            rules+=' '+dict(skip='R5',pause='R6',cancel='R7',meal_swap='R8')[kind]
            msg='We’ve cancelled your subscription.'
        if kind=='complaint':
            rules+=' R10'
            order=c.call('orders_get',order_id=oid)
            delivered=f(order,'delivered_at','delivered','delivery_date','delivered_on','delivery_time')
            if not delivered: return hand('Missing delivered_at')
            if c.days_since(delivered)>WINDOW: return hand('Complaint outside seven days')
            for flag,aliases in [('final_sale',('finalSale','is_final_sale','final')),('gift_card',('giftCard','is_gift_card','gift'))]:
                val=f(order,flag,*aliases)
                if val is None or val: return hand(flag+' flagged or missing')
            condition=g('item_condition')
            if condition not in ('missing','damaged','spoiled'): return ask('Was the item missing, damaged or spoiled?')
            if condition=='spoiled' and not g('photo_sent'): return ask('Sorry about that. Could you send a photo of the spoiled item?')
            rules+=' R11'
            lines=f(order,'meals','lines','items','line_items','order_lines','meal_lines')
            if not lines: return hand('Missing meal lines and meal prices')
            if isinstance(lines,dict): lines=[dict(v,name=n) if isinstance(v,dict) else dict(name=n,price=v) for n,v in lines.items()]
            item=g('item_named') or ''
            names=item if isinstance(item,list) else [item]
            if len(lines)>1 and isinstance(item,str):
                parts=re.split(r',|\s+(?:and|&)\s+',item,flags=re.I)
                if all(len(match(lines,x,f))==1 for x in parts): names=parts
            selected=[]
            for name in names:
                found=match(lines,name,f)
                if len(found)!=1: return ask('Which meal was affected? Please send the meal name.')
                if found[0] not in selected: selected.append(found[0])
            total=Decimal(0)
            for line in selected:
                price=f(line,'price','price_cents','unit_price','amount','meal_price','price_minor','unit_price_cents','line_total')
                if price is None: return hand('Missing meal price')
                total+=Decimal(str(price))
            amount=int(total.quantize(Decimal(1),rounding=ROUND_HALF_UP))
            remaining=f(c.call('payments_get',order_id=oid),'remaining','remaining_refundable','refundable_amount','remaining_amount','refundable')
            if remaining is None: return hand('Missing remaining refundable amount')
            amount=min(amount,int(remaining))
            if amount<=0: return hand('No payable amount remaining')
            tool='payments_refund'
            args=dict(order_id=oid,amount=amount,reason=f'{tid} {condition} {item}'[:2000])
            value=f'€{Decimal(amount)/100:.2f}'
            msg=f'Sorry about your meal. We’ve issued a {value} refund to your card. We’ll confirm when it settles.'
            conflict=g('requested_remedy') in ('credit','store_credit')
        elif kind in ('skip','pause','meal_swap','address_change'):
            rules+=' R4'
            target=None
            if kind in ('skip','pause'):
                when=g('week_named') or (hint if kind=='skip' else '')
                target=named(when,today)
                upcoming=kind=='skip' and not target and re.search(r'\b(?:next|this|upcoming|coming)\s+(?:scheduled )?(?:box|delivery|one|order)\b',when,re.I)
                if upcoming: target=today
                if not target: return ask('Which week should we pause until?' if kind=='pause' else 'Which week would you like to skip?')
            if sub:
                rec=c.call('orders_get_subscription',subscription_id=sid)
                if f(rec,'customer','customer_id','customerId','account_id',default=customer)!=customer: return hand('Subscription customer mismatch')
                oid=oid or f(rec,'order_id','next_order_id','current_order_id')
            else:
                rules+=' R9'
                address=g('new_address')
                if not address: return ask('Could you send the full new delivery address?')
                rec=c.call('orders_get',order_id=oid)
            if kind=='meal_swap':
                meal=g('new_meal')
                if not meal: return ask('Which meal would you like instead?')
                allergens=f(rec,'allergens','allergies','declared_allergens','avoid','dietary_allergens')
                if allergens is None: return hand('Missing declared allergens')
                menu=f(rec,'menu','available_meals','meals','options','dishes',default=[])
                entry=next((m for m in menu if str(f(m,'name','title','meal_name','meal')).lower()==meal.lower()),{})
                contains=f(entry,'allergens','contains','ingredients','allergen_list')
                risks=words(allergens)
                ingredients=words(contains or meal)
                if 'nut' in risks: risks.update('peanut almond walnut cashew pistachio hazelnut'.split())
                if risks & ingredients: return finish('We can’t make this swap because the meal conflicts with your declared allergy to '+', '.join(sorted(risks & ingredients))+'. Your box is unchanged.')
                if allergens and contains is None: return hand('Cannot verify new meal allergens')
            cuts=f(c.call('kitchen_get_cutoffs'),'cutoffs',default=CUTOFF)
            date=f(rec,'delivery_date','next_delivery','next_delivery_date','scheduled_at','delivered_at','delivered','delivered_on')
            day=str(f(rec,'delivery_day','delivery_weekday','weekday','box_day','day',default='')).lower()[:3]
            if not day and date: day=DAYS[c.date(date).weekday()]
            if kind == "skip" and oid:
                order = c.call("orders_get", order_id=oid)
                scheduled = f(order, "delivery_date", "scheduled_delivery", "scheduled_at", "delivery_at")
                actual_day = f(order, "delivery_day", "delivery_weekday", "weekday", "box_day")
                recorded = f(order,"delivered_at","delivered","delivered_on","delivery_time")
                if not scheduled and not actual_day and recorded and c.date(recorded)>=today:
                    scheduled=recorded
                if scheduled:
                    date = scheduled
                    day = DAYS[c.date(date).weekday()]
                elif actual_day:
                    day = str(actual_day).lower()[:3]
                    date=None
                elif not scheduled and not upcoming and re.search(r"\b(?:tue|thu|sat)\w*",when,re.I):
                    day=DAYS[target.weekday()]
                if day not in CUTOFF: return hand("Unsupported order delivery day")
            if day not in CUTOFF: return hand("Missing or unsupported delivery_day")
            idx=DAYS.index(day)
            delivery=today+((idx-today.weekday())%7)*DAY
            if date and c.date(date)>=today: delivery=c.date(date)
            if kind=='skip' and not upcoming: delivery=target+(idx-target.weekday())*DAY
            close,clock=(CUTOFF[day] if day=='thu' and delivery - 2*DAY >= CHANGE_DATE else cuts.get(day,CUTOFF[day])).split()
            cutoff=dt.datetime.combine(delivery-((idx-DAYS.index(close[:3]))%7)*DAY,dt.time.fromisoformat(clock),ZONE)
            late=now>cutoff
            # R4, R5 shift the named delivery exactly one week.
            if late:
                delivery += WEEK
                if kind == "skip" and now > cutoff + WEEK:
                    return ask("That delivery week has passed. Which upcoming week should we skip?")
            effective=week(delivery)
            note='The packing cutoff has passed, so this applies from the following week. ' if late else ''
            if kind=='skip':
                args['week']=effective
                msg=note+f'We’ve skipped your box for {delivery:%A %d %B %Y} ({effective}).'
                if late: msg+=f" The box for {delivery-WEEK:%d %B} is unchanged."
            elif kind=='pause':
                args['until_week']=week(target)
                msg=note+f'Your subscription is paused from {effective} until {week(target)}.'
            elif kind=='meal_swap':
                args['meal']=meal
                msg=note+f'We’ve swapped your meal to {meal} for {effective}.'
            else:
                c.act('orders_update_address',tid+':address',order_id=oid,address=address)
                return finish(note+'We’ve updated your delivery address for '+effective+'.')
        elif kind!='cancel': return hand('Unsupported request')
        rules+=' R2 R13 R15'
        plan=dict(tid=tid,oid=oid,kind=kind,rules=rules,tool=tool,args=args,msg=msg,conflict=conflict)
        if tool=='payments_refund' and amount<=LIMIT: return execute(plan)
        response=c.act('teamchat_request_approval',tid+':approval',channel='accounts',subject=oid or sid,amount=amount,reason=(tid+' '+tool+' '+json.dumps(args,ensure_ascii=False))[:2000])
        aid=f(response,'approval_id','approvalId','id','request_id','reference')
        if not aid: return hand('Missing approval_id')
        c.put('approval:'+aid,plan)
        status('open')
        log('pending approval '+tool)
        return done(rules+' awaiting approval '+aid,'deferred')
    except WorldError as e:
        if not re.search('exceeds_remaining|channel_unknown|ticket_merged|not_found|out_of_stock|unavailable_meal|insufficient_stock|invalid_week|already_cancel',e.message): raise
        return hand('R16 '+e.message)

