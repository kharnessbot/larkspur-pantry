import re
from runtime import WorldError
from datetime import date, datetime, timedelta
from zoneinfo import ZoneInfo
from decimal import Decimal, ROUND_HALF_UP

WINDOW = 7  # R3, R4
APPROVAL = 30000  # R3
DAYS = {'tue': 1, 'thu': 3, 'sat': 5}  # R5
LEAD, HOUR = 2, 18  # R5
LOCAL = ZoneInfo('Europe/Dublin')  # R5


def words(value):
    return {w.rstrip('s') for w in re.findall(r'\w+', str(value).lower())}


def handle(ctx):
    f, p, kind = ctx.find, ctx.payload, ctx.kind
    if kind == 'schedule.packing_report':
        week = f(p, 'week')
        if not week:
            return ctx.result('rejected', 'R6 missing week')
        changes = ctx.get('packing:'+week, [])
        summary = f'Packing week {week}. Desk changes recorded: {len(changes)}. ' + ' | '.join(changes)
        ctx.act('kitchen_file_packing_report', 'report:'+week, week=week, summary=summary[:1900])
        return ctx.result('handled', 'R6 filed '+week)
    if kind == 'refund.settled':
        return ctx.result('handled', 'R3 settlement acknowledged')
    if kind not in ('ticket.created', 'approval.decided'):
        return ctx.result('rejected', 'Unsupported delivery')

    aid = f(p, 'approval_id')
    decision = kind == 'approval.decided'
    plan = ctx.get('approval:'+str(aid), None) if decision else None
    if decision and not plan:
        return ctx.result('rejected', 'R3 unrelated approval')
    tid = plan['ticket'] if decision else f(p, 'ticket_id')
    key = 'ticket:'+tid
    cached = ctx.get(key, None)
    if cached and (not decision or cached[0] != 'deferred'):
        return ctx.result(*cached)

    def finish(summary, message=None, status='solved', result='handled'):
        if message:
            ctx.act('helpdesk_reply', tid+':reply:'+status, ticket_id=tid, text=message)
        ctx.act('helpdesk_set_status', tid+':status:'+status, ticket_id=tid, status=status)
        ctx.put(key, [result, summary])
        return ctx.result(result, summary)

    def review(reason):
        return finish(rule+' review needed: '+reason,
                      'Our team will review your request. We need to check '+reason+'.', 'open')

    def ask(detail):
        return finish(rule+' requested '+detail, 'Could you please send '+detail+'?', 'pending')

    def pay(data):
        credit = data['credit']
        amount = data['amount']
        tool = 'payments_issue_credit' if credit else 'payments_refund'
        ctx.act(tool, tid+':payment', order_id=data['order'], amount=amount, reason=data['reason'])
        value = f"€{Decimal(amount)/100:.2f}"
        action = 'issued '+value+' in store credit' if credit else 'requested a refund of '+value+' to your payment card'
        return finish(rule+' '+action, 'Sorry about your meal. We’ve '+action+'.')

    if decision:
        rule = 'R3'
        if f(p,'subject') != tid or f(p,'amount') != plan['amount']:
            return ctx.result('rejected', 'R3 approval details mismatch')
        if f(p,'decision') == 'approved':
            return pay(plan)
        if f(p,'decision') == 'rejected':
            return finish('R3 approval declined', 'Our accounts team declined the refund request. No refund has been issued.')
        return ctx.result('deferred', 'R3 awaiting accounts')

    saved = ctx.get('payment:'+tid,None)
    if saved:
        rule = 'R4' if saved['credit'] else 'R3'
        return pay(saved)
    ticket = ctx.call('helpdesk_get_ticket', ticket_id=tid)
    if f(ticket,'merged_into','merged_to','parent_ticket_id','merged_ticket_id'):
        return ctx.result('handled','R1 merged ticket')
    facts = ctx.read(ticket['text'])
    intent = f(facts,'request_type')
    item = f(facts,'item_mentioned','meal','item')
    rule = 'R1, R2'
    spoiled = intent == 'spoiled_item'
    complaint = spoiled or intent == 'missing_item'
    if complaint:
        rule = 'R4' if spoiled else 'R3'
        if spoiled and not f(facts,'has_photo'):
            return ask('a photo of the spoiled meal')
    elif intent in ('skip','pause','cancel','address_change','swap'):
        rule = 'R5'
    else:
        return review('the type of request')
    oid = f(p,'order_id') or f(facts,'order_id','order_number') or f(ticket,'order_id','order_number','orderId','box_id')
    subnames = ('subscription_id','subscriptionId','sub_id','subscription','sub','subscription_ref','subscription_number','plan_id','subId','subscription_key','subscriptionID','box_subscription_id')
    sid = f([p,facts,ticket], *subnames)
    customer = f(facts,'customer','customer_id','email','customer_email') or f(ticket,'customer','customer_id','email','customer_email')
    if not oid and (complaint or not sid or intent == 'address_change'):
        ids = f(ctx.call('orders_search',customer=customer),'order_ids',default=[]) if customer else []
        if len(ids)!=1:
            rule += ', R2'
            return ask('the order number for this box')
        oid = ids[0]
    if not complaint and intent != 'address_change' and re.match(r'^(S|SUB)-', str(oid), re.I):
        sid, oid = sid or oid, None
    try:
        order = ctx.call('orders_get',order_id=oid) if oid else {}
    except WorldError as exc:
        if 'not_found' not in exc.message.lower().replace(' ','_'):
            raise
        return review('the order ID')
    if complaint:
        delivered = f(order,'delivered_at','delivered','delivery_date','delivered_on','delivery_at')
        if not delivered:
            return review('the delivery date')
        if not 0 <= ctx.days_since(delivered) <= WINDOW:
            return review('eligibility outside the seven-day reporting window')
        lines = f(order,'lines','items','line_items','meals','order_lines')
        if not lines:
            return review('the order lines')
        if isinstance(lines,dict):
            lines = [dict(v, name=v.get('name',k)) if isinstance(v,dict) else dict(name=k,price=v) for k,v in lines.items()]
        lines = [dict(name=x) if isinstance(x,str) else x for x in lines]
        if len(lines)>1:
            scores = [len(words(item or '') & words([f(line,'name','title','meal','product_name','item'),f(line,'parts','components','contents')])) for line in lines]
            if not max(scores) or scores.count(max(scores))!=1:
                return ask('the name of the affected meal')
            line = lines[scores.index(max(scores))]
        else:
            line = lines[0]
        price = f(line,'unit_price','price','price_cents','unit_amount','amount','line_total','total','price_minor',
                  'meal_price','unit_price_minor','unit_price_cents','unit_cents','unit','paid',
                  'paid_minor','amount_minor','value','cost','cents','line_amount','total_minor')
        if price is None:
            price = f(order,'meal_price','meal_price_minor','meal_price_cents','price_per_meal')
        if price is None and len(lines)==1:
            price = f(order,'subtotal','items_total','merchandise_total','total','order_total','total_minor','amount')
        if isinstance(price,dict):
            price = f(price,'amount','minor','cents','value')
        if price is None:
            return review('the meal price')
        amount = int(Decimal(str(price)).quantize(Decimal('1'),rounding=ROUND_HALF_UP))
        remaining = f(ctx.call('payments_get',order_id=oid),'remaining','remaining_amount','refundable','available','balance')
        if remaining is None or not 0 < amount <= int(remaining):
            return review('the remaining payment balance')
        reason = intent+' '+str(f(line,'id','line_id','item_id','name',default=oid))+' on '+oid
        data = dict(ticket=tid,order=oid,amount=amount,credit=spoiled,reason=reason)
        if not spoiled and amount >= APPROVAL:
            response = ctx.act('teamchat_request_approval',tid+':approval',channel='accounts',subject=tid,amount=amount,reason=reason)
            aid = f(response,'approval_id','id','approvalId','request_id')
            if not aid:
                return review('the approval ID')
            ctx.put('approval:'+aid,data)
            return finish('R3 awaiting accounts',None,'pending','deferred')
        ctx.put('payment:'+tid,data)
        return pay(data)

    sid = sid or f(order,*subnames)
    if isinstance(sid,dict):
        sid = f(sid,'subscription_id','id','sub_id','subscriptionId')
    sub = {}
    owner = f(order,'customer','customer_id','customerId','client_id') or customer
    candidates = [sid] if sid else [oid,owner]
    if isinstance(owner,dict):
        owner = f(owner,'customer_id','id','customerId','email')
    if not sid and intent != 'address_change':
        # Sample IDs share a suffix. Verify ownership before using a match.
        candidates = []
        for source in (owner,oid):
            match = re.fullmatch(r'(?:CUSTOMER|CUST|CUS|ORDER|ORD|C|O)([-_]?)(.+)',str(source or ''),re.I)
            if match:
                sep, suffix = match.groups()
                candidates.extend(prefix+sep+suffix for prefix in ('S','SUB'))
        candidates.extend([oid,owner])
    for ref in dict.fromkeys(candidates):
        if not isinstance(ref,str) or not ref or (not sid and intent=='address_change'):
            continue
        try:
            record = ctx.call('orders_get_subscription',subscription_id=ref)
        except WorldError as exc:
            if 'not_found' not in exc.message.lower().replace(' ','_'):
                raise
            continue
        holder = f(record,'customer','customer_id','customerId','client_id')
        if isinstance(holder,dict):
            holder = f(holder,'customer_id','id','customerId','email')
        if owner and holder and owner != holder:
            continue
        if not sid and (not holder or not owner):
            continue
        sid = f(record,'subscription_id','subscriptionId','sub_id','id',default=ref)
        sub = record
        break
    if not sub and intent!='address_change':
        return review('the subscription ID')
    now = ctx.now.astimezone(LOCAL)
    day = str(f([sub,order,p,ticket,facts],'delivery_day','weekday','delivery_weekday','day','box_day','deliveryDay','drop_day',default='')).lower()[:3]
    scheduled = f(order,'scheduled_delivery','delivery_date','delivery_at','deliver_on','scheduled_for','delivery_on','delivers_at','delivery_datetime','due_at')
    if not scheduled and day not in DAYS:
        scheduled = f(order,'delivered_at','delivered','delivered_on','delivered_date')
    if scheduled:
        box = ctx.date(scheduled)
        if box.weekday() in DAYS.values() and day not in DAYS:
            day = box.strftime('%a').lower()
        if box < now.date():
            box = None
    else:
        box = None
    if box is None:
        if day not in DAYS:
            return review('the delivery day')
        box = now.date()+timedelta(days=(DAYS[day]-now.weekday())%7)
    if box.weekday() not in DAYS.values():
        return review('the packing cutoff')
    cutoff = datetime.combine(box-timedelta(days=LEAD),datetime.min.time(),LOCAL).replace(hour=HOUR)
    late = now >= cutoff
    effective = box+timedelta(weeks=int(late))
    target = f(facts,'target_week','until_week','week')
    if target and intent in ('skip','pause'):
        try:
            year, number = str(target).split('-W')
            requested = date.fromisocalendar(int(year),int(number),box.weekday()+1)
        except ValueError:
            return ask('the week in YYYY-Www format')
        if intent=='skip':
            effective = max(requested,effective)
        elif requested <= effective:
            return ask('a pause end week after the first available box')
    week = effective.strftime('%G-W%V')
    args = dict(subscription_id=sid)
    tool = 'subscription_'+intent
    if intent=='skip':
        args['week'] = week
        action = 'skipped your box'
    elif intent=='pause':
        if not target:
            return ask('the week you want deliveries to resume')
        args['until_week'] = target
        action = 'paused your subscription until '+target
    elif intent=='cancel':
        action = 'cancelled your subscription'
    elif intent=='swap':
        if not item:
            return ask('the meal you would like to swap')
        allergens = f(sub,'allergens','allergies','excluded_allergens','dietary_allergens')
        if allergens is None or allergens:
            return review('meal allergen safety')
        args['meal'] = item
        action = 'recorded your meal swap for '+item
    else:
        address = f(facts,'new_address')
        if not address:
            return ask('your new delivery address')
        if late:
            oid = f(order,'next_order_id','following_order_id','next_box_id','next_week_order_id')
            if not oid:
                return review('the following week’s order ID because packing has closed')
        tool = 'orders_update_address'
        args = dict(order_id=oid,address=address)
        action = 'updated your delivery address'
    ctx.act(tool,tid+':change',**args)
    log = ctx.get('packing:'+week,[])
    entry = f'{tid} {sid or oid} {action}'
    if entry not in log:
        ctx.put('packing:'+week,log+[entry])
    prefix = 'Packing has closed for this box. ' if late else ''
    return finish('R5 '+action+' '+week,prefix+'We’ve '+action+' effective '+week+'.')

