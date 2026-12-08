import io, os, json, secrets, uuid, logging, hashlib, unicodedata
from datetime import datetime, timezone, timedelta, date
from pathlib import Path
from urllib.parse import urlencode
from zoneinfo import ZoneInfo
from fastapi import FastAPI, Depends, HTTPException, Request, Response, UploadFile, File, Query
from fastapi.responses import FileResponse, StreamingResponse, JSONResponse
from fastapi.staticfiles import StaticFiles
from sqlalchemy import select, func, or_, update
from sqlalchemy.exc import IntegrityError
from argon2.exceptions import VerifyMismatchError, InvalidHashError
from openpyxl import Workbook, load_workbook
from backend.db import Session, User, LoginSession, LoginAttempt, Salon, Activity, Appointment, Job, Training, now
from backend.security import database, current, manager, digest, expires, secure, ph, public_user
from backend.schemas import *
from backend.discovery import enabled as radius_discovery_enabled
from backend.visit_planner import enabled as visit_planner_enabled
from backend.worker_control import paused as agent_processing_paused

logging.basicConfig(level=logging.INFO)
log = logging.getLogger('focus')
app = FastAPI(title='Ai Focus 3.0', version='3.0.4')
from backend.limits import BodyLimitMiddleware
app.add_middleware(BodyLimitMiddleware)
uid = lambda: str(uuid.uuid4())

@app.exception_handler(IntegrityError)
async def integrity_error(request, exc):
    return JSONResponse(status_code=409, content={'detail':'Duplikat danych lub konflikt zapisu'})


def serial(obj): return {c.name:getattr(obj,c.name) for c in obj.__table__.columns}
def key(name, city):
    text = unicodedata.normalize('NFKD', name+'|'+city).casefold()
    return digest(''.join(c for c in text if c.isalnum() or c=='|'))
def scope(stmt,user): return stmt if user.role=='manager' else stmt.where(Salon.owner_id==user.id)
def salon_access(db,id,user):
    salon=db.scalar(scope(select(Salon).where(Salon.id==id),user))
    if not salon: raise HTTPException(404,'Salon nie istnieje')
    return salon
def record(db,salon,user,kind,body):
    db.flush()
    db.add(Activity(id=uid(),salon_id=salon.id,user_id=user.id,kind=kind,body=body))

def commit(db):
    try: db.commit()
    except IntegrityError:
        db.rollback()
        raise HTTPException(409,'Duplikat danych lub konflikt zapisu')

@app.middleware('http')
async def headers(request: Request, call_next):
    request_id=secrets.token_hex(8)
    if request.method not in ('GET','HEAD','OPTIONS'):
        origin=request.headers.get('origin')
        allowed=os.getenv('APP_ORIGIN',str(request.base_url).rstrip('/'))
        if origin and origin != allowed:
            return Response('Niedozwolone źródło',status_code=403)
    response=await call_next(request)
    response.headers.update({'X-Request-ID':request_id,'X-Content-Type-Options':'nosniff','X-Frame-Options':'DENY','Referrer-Policy':'strict-origin-when-cross-origin','Permissions-Policy':'camera=(), microphone=(), geolocation=()','Content-Security-Policy':"default-src 'self'; script-src 'self'; style-src 'self' 'unsafe-inline'; img-src 'self' data:; connect-src 'self'; object-src 'none'; base-uri 'self'; frame-ancestors 'none'; form-action 'self'"})
    if request.url.path.startswith('/api'): response.headers['Cache-Control']='no-store'
    if secure: response.headers['Strict-Transport-Security']='max-age=31536000; includeSubDomains'
    log.info('audit %s',json.dumps({'request_id':request_id,'user_id':getattr(request.state,'audit_user_id',None),'method':request.method,'route':getattr(request.scope.get('route'),'path','unmatched'),'status':response.status_code,'at':now()}))
    return response

@app.get('/api/health')
def health(db=Depends(database)):
    db.execute(select(func.count()).select_from(User))
    return {'status':'ok','version':'3.0.4'}

@app.post('/api/auth/login')
def login(payload:LoginIn, request:Request, response:Response, db=Depends(database)):
    email=payload.email.strip().lower()
    # Email-based durable throttling works across processes, without trusting spoofable proxy headers.
    bucket=digest(email)
    cutoff=(datetime.now(timezone.utc)-timedelta(minutes=15)).isoformat()
    attempts=db.scalar(select(func.count()).select_from(LoginAttempt).where(LoginAttempt.key==bucket,LoginAttempt.at>cutoff))
    if attempts>=8: raise HTTPException(429,'Zbyt wiele prób. Spróbuj za 15 minut.')
    user=db.scalar(select(User).where(User.email==email))
    valid=False
    try: valid=ph.verify(user.password_hash if user else DUMMY_HASH,payload.password)
    except (VerifyMismatchError,InvalidHashError): pass
    if not valid or not user or not user.active:
        db.add(LoginAttempt(id=uid(),key=bucket,at=now())); db.commit()
        raise HTTPException(401,'Nieprawidłowy e-mail lub hasło')
    request.state.audit_user_id=user.id
    token=secrets.token_urlsafe(48); csrf=secrets.token_urlsafe(32)
    db.add(LoginSession(token_hash=digest(token),user_id=user.id,csrf=csrf,expires=expires()))
    db.commit()
    response.set_cookie('focus_session',token,httponly=True,secure=secure,samesite='strict',max_age=43200,path='/')
    return {'user':public_user(user),'csrf':csrf}
DUMMY_HASH=ph.hash(secrets.token_urlsafe(32))

@app.get('/api/auth/me')
def me(request:Request,user=Depends(current),db=Depends(database)):
    session=db.get(LoginSession,digest(request.cookies['focus_session']))
    return {'user':public_user(user),'csrf':session.csrf}
@app.post('/api/auth/logout')
def logout(request:Request,response:Response,user=Depends(current),db=Depends(database)):
    db.delete(db.get(LoginSession,digest(request.cookies['focus_session']))); db.commit()
    response.delete_cookie('focus_session',path='/',secure=secure,httponly=True,samesite='strict')
    return {'ok':True}
@app.get('/api/users')
def users(user=Depends(manager),db=Depends(database)):
    return [public_user(u) for u in db.scalars(select(User).order_by(User.name))]
@app.post('/api/users',status_code=201)
def add_user(payload:UserIn,user=Depends(manager),db=Depends(database)):
    if db.scalar(select(func.count()).select_from(User).where(User.active==1))>=6:
        raise HTTPException(409,'Limit sześciu aktywnych kont')
    new=User(id=uid(),email=payload.email.strip().lower(),name=payload.name,password_hash=ph.hash(payload.password),role=payload.role)
    db.add(new); commit(db)
    return public_user(new)
@app.get('/api/salons')
def salons(q:str='',priority:str='',city:str='',stage:str='',limit:int=Query(100,ge=1,le=500),offset:int=Query(0,ge=0),user=Depends(current),db=Depends(database)):
    stmt=scope(select(Salon),user)
    if q: stmt=stmt.where(or_(Salon.name.ilike('%'+q+'%'),Salon.city.ilike('%'+q+'%'),Salon.phone.ilike('%'+q+'%')))
    if priority: stmt=stmt.where(Salon.priority==priority)
    if city: stmt=stmt.where(Salon.city==city)
    if stage: stmt=stmt.where(Salon.stage==stage)
    total=db.scalar(select(func.count()).select_from(stmt.subquery()))
    return {'items':[serial(s) for s in db.scalars(stmt.order_by(Salon.updated_at.desc()).limit(limit).offset(offset))],'total':total}
@app.post('/api/salons',status_code=201)
def add_salon(payload:SalonIn,user=Depends(current),db=Depends(database)):
    salon=Salon(id=uid(),owner_id=user.id,**payload.model_dump(),dedup_key=key(payload.name,payload.city))
    db.add(salon); record(db,salon,user,'created','Dodano salon'); commit(db)
    return serial(salon)
@app.get('/api/salons/{id}')
def salon_detail(id:str,user=Depends(current),db=Depends(database)):
    return serial(salon_access(db,id,user))
@app.put('/api/salons/{id}')
def edit_salon(id:str,payload:SalonUpdate,user=Depends(current),db=Depends(database)):
    salon=salon_access(db,id,user)
    values=payload.model_dump(exclude={'version'})
    changes=[f'{k}: {getattr(salon,k)} → {v}' for k,v in values.items() if getattr(salon,k)!=v]
    result=db.execute(update(Salon).where(Salon.id==id,Salon.version==payload.version).values(**values,version=payload.version+1,updated_at=now(),dedup_key=key(payload.name,payload.city)))
    if result.rowcount!=1: db.rollback(); raise HTTPException(409,'Rekord zmieniono w innym oknie. Odśwież dane.')
    record(db,salon,user,'updated','; '.join(changes) or 'Zapis bez zmian'); commit(db)
    db.refresh(salon); return serial(salon)
@app.get('/api/salons/{id}/activities')
def activities(id:str,user=Depends(current),db=Depends(database)):
    salon_access(db,id,user)
    return [serial(a) for a in db.scalars(select(Activity).where(Activity.salon_id==id).order_by(Activity.created_at.desc()))]
@app.post('/api/salons/{id}/activities',status_code=201)
def add_activity(id:str,payload:ActivityIn,user=Depends(current),db=Depends(database)):
    from backend.contact_guard import lock_contact
    lock_contact(db,id)
    salon=salon_access(db,id,user); record(db,salon,user,payload.kind,payload.body); db.commit()
    return {'ok':True}

@app.get('/api/export.xlsx')
def export(user=Depends(current),db=Depends(database)):
    wb=Workbook(); ws=wb.active; ws.title='Salony'
    fields=list(SalonIn.model_fields); ws.append(fields)
    for s in db.scalars(scope(select(Salon),user)):
        row=[]
        for field in fields:
            value=getattr(s,field)
            if isinstance(value,str) and value.startswith(('=','+','-','@','\t','\r')): value="'"+value
            row.append(value)
        ws.append(row)
    out=io.BytesIO(); wb.save(out); out.seek(0)
    return StreamingResponse(out,media_type='application/vnd.openxmlformats-officedocument.spreadsheetml.sheet',headers={'Content-Disposition':'attachment; filename="focus3-salony.xlsx"'})

@app.post('/api/import')
async def import_excel(file:UploadFile=File(...),dry_run:bool=True,user=Depends(current),db=Depends(database)):
    import zipfile
    raw=await file.read(5*1024*1024+1)
    if len(raw)>5*1024*1024: raise HTTPException(413,'Limit pliku: 5 MB')
    try:
        with zipfile.ZipFile(io.BytesIO(raw)) as archive:
            if sum(i.file_size for i in archive.infolist())>30*1024*1024: raise ValueError('Archiwum zbyt duże')
        wb=load_workbook(io.BytesIO(raw),read_only=True,data_only=False)
        rows=wb.active.iter_rows(values_only=True); fields=next(rows)
        if not fields or len(set(fields))!=len(fields) or not {'name','city'}.issubset(fields): raise ValueError('Wymagane unikalne nagłówki name i city')
        if any(f not in SalonIn.model_fields for f in fields): raise ValueError('Nieznane kolumny; użyj wzoru eksportu')
        accepted=[]; errors=[]; seen=set(db.scalars(select(Salon.dedup_key)))
        for idx,row in enumerate(rows,2):
            if idx>2001: raise ValueError('Limit 2000 wierszy')
            if all(v is None for v in row): continue
            try:
                data={f:v for f,v in zip(fields,row) if v is not None}
                if any(isinstance(v,str) and v.startswith('=') for v in data.values()): raise ValueError('Formuły nie są dozwolone')
                payload=SalonIn.model_validate(data); dedup=key(payload.name,payload.city)
                if dedup in seen: raise ValueError('Duplikat nazwy i miasta')
                seen.add(dedup); accepted.append(payload)
            except Exception: errors.append({'row':idx,'error':'Nieprawidłowe dane lub duplikat'})
        wb.close()
    except Exception as e: raise HTTPException(422,'Nieprawidłowy plik XLSX: '+str(e)[:160])
    if not dry_run:
        if errors: raise HTTPException(422,{'message':'Import anulowany w całości; popraw błędy','errors':errors})
        for p in accepted:
            s=Salon(id=uid(),owner_id=user.id,**p.model_dump(),dedup_key=key(p.name,p.city)); db.add(s); record(db,s,user,'imported','Import Excel')
        commit(db)
    return {'dry_run':dry_run,'accepted':len(accepted),'errors':errors,'saved':0 if dry_run else len(accepted)}

@app.get('/api/appointments')
def appointments(day:str='',user=Depends(current),db=Depends(database),days:int=1,representative_id:str='',limit:int=100,offset:int=0,status_filter:str='',response:Response=None):
    if days not in ((1,7,28,29,30,31) if __import__('backend.native_planning',fromlist=['enabled']).enabled() else (1,7)):raise HTTPException(422,'Wybierz dzień lub tydzień')
    if representative_id and user.role!='manager' and representative_id!=user.id:raise HTTPException(403,'Niedozwolony kalendarz')
    if not 1<=limit<=100 or not 0<=offset<=100000:raise HTTPException(422,'Nieprawidłowa strona')
    if status_filter not in ('','proposed','confirmed','completed','cancelled'):raise HTTPException(422,'Nieprawidłowy status')
    stmt=select(Appointment,Salon).join(Salon,Salon.id==Appointment.salon_id)
    if status_filter:stmt=stmt.where(Appointment.status==status_filter)
    if representative_id:stmt=stmt.where(Appointment.user_id==representative_id)
    if user.role!='manager': stmt=stmt.where(Appointment.user_id==user.id,Salon.owner_id==user.id)
    if day:
        try: date.fromisoformat(day)
        except ValueError: raise HTTPException(422,'Nieprawidłowy dzień')
        # Europe/Warsaw day boundaries, including DST.
        start=datetime.combine(date.fromisoformat(day),datetime.min.time(),ZoneInfo('Europe/Warsaw'))
        stmt=stmt.where(Appointment.starts_at>=start.astimezone(timezone.utc).isoformat(),Appointment.starts_at<(start+timedelta(days=days)).astimezone(timezone.utc).isoformat())
    if response is not None:
        total=db.scalar(select(func.count()).select_from(stmt.subquery()))
        response.headers['X-Focus-Total']=str(total);response.headers['X-Focus-Has-More']=str(offset+limit<total).lower()
    from backend.visit_planner import verified,links,revision
    return [{**serial(a),'salon_name':s.name,'city':s.city,'address':s.address,'revision':revision(a),**links(a,s,verified(db,s))} for a,s in db.execute(stmt.order_by(Appointment.starts_at,Appointment.id).limit(limit).offset(offset))]
@app.post('/api/appointments',status_code=201)
def add_appointment(payload:AppointmentIn,user=Depends(current),db=Depends(database)):
    salon=salon_access(db,payload.salon_id,user)
    if visit_planner_enabled():
        from backend.contact_guard import lock_contact
        lock_contact(db,salon.id)
        from backend.meta_models import MetaConversation
        if salon.status=='do_not_contact' or db.scalar(select(MetaConversation.id).where(MetaConversation.salon_id==salon.id,MetaConversation.opted_out==1).limit(1)):raise HTTPException(409,'Kontakt zablokowany')
    from backend.sales_workflow import enabled as sales_enabled, history as sales_history, data as sales_data
    if sales_enabled():
        events=sales_history(db,salon)
        if any(a.kind=='sales_draft' for a in events) and not any(a.kind=='instagram_reply_manual' and sales_data(a).get('customer_initiated') for a in events):raise HTTPException(409,'Najpierw klient musi zainicjować uzgodnienie terminu')
    if payload.starts_at.tzinfo is None: raise HTTPException(422,'Termin wymaga strefy czasowej')
    start=payload.starts_at.astimezone(timezone.utc); end=start+timedelta(minutes=payload.minutes)
    owner=salon.owner_id
    assigned=db.scalar(select(User).where(User.id==owner).with_for_update(key_share=True))
    if visit_planner_enabled():
        salon=db.get(Salon,salon.id,populate_existing=True,with_for_update={'key_share':True})
        if not assigned or not assigned.active or salon.owner_id!=owner:raise HTTPException(409,'Opiekun salonu zmieniony lub nieaktywny')
        salon_access(db,salon.id,user)
        if salon.status=='do_not_contact':raise HTTPException(409,'Kontakt zablokowany')
    overlap=db.scalar(select(Appointment).where(Appointment.user_id==owner,Appointment.status.in_(['proposed','confirmed']),Appointment.starts_at<end.isoformat(),Appointment.ends_at>start.isoformat()))
    if overlap: raise HTTPException(409,'Termin koliduje z inną wizytą')
    from backend.visit_planner import enabled
    if enabled() and payload.status=='confirmed' and user.role!='manager':raise HTTPException(403,'Potwierdzenie wizyty wymaga menedżera')
    if enabled() and payload.status=='confirmed' and not payload.confirmation_recorded:raise HTTPException(422,'Potwierdź, że klient uzgodnił wizytę')
    a=Appointment(id=uid(),salon_id=salon.id,user_id=owner,starts_at=start.isoformat(),ends_at=end.isoformat(),status=payload.status,notes=payload.notes)
    db.add(a); record(db,salon,user,'appointment','Zaplanowano wizytę '+a.starts_at+' ('+a.status+')'); db.commit(); return serial(a)
@app.patch('/api/appointments/{id}')
def appointment_status(id:str,payload:AppointmentStatus,user=Depends(current),db=Depends(database)):
    a=db.get(Appointment,id)
    if not a or (user.role!='manager' and a.user_id!=user.id):raise HTTPException(404,'Brak wizyty')
    salon_access(db,a.salon_id,user)
    if visit_planner_enabled() and payload.status in ('proposed','confirmed'):
        from backend.contact_guard import lock_contact
        lock_contact(db,a.salon_id)
        from backend.meta_models import MetaConversation
        salon=salon_access(db,a.salon_id,user)
        if salon.status=='do_not_contact' or db.scalar(select(MetaConversation.id).where(MetaConversation.salon_id==salon.id,MetaConversation.opted_out==1).limit(1)):raise HTTPException(409,'Kontakt zablokowany')
    # Same user lock as creation, then refresh the appointment to avoid stale writes.
    db.scalar(select(User).where(User.id==a.user_id).with_for_update(key_share=True))
    a=db.scalar(select(Appointment).where(Appointment.id==id).with_for_update().execution_options(populate_existing=True))
    salon=db.get(Salon,a.salon_id,populate_existing=True)
    salon_access(db,a.salon_id,user)
    if visit_planner_enabled() and payload.status in ('proposed','confirmed') and salon.status=='do_not_contact':raise HTTPException(409,'Kontakt zablokowany')
    from backend.visit_planner import revision
    if payload.expected_revision is not None and payload.expected_revision!=revision(a):raise HTTPException(409,'Wizyta została zmieniona; odśwież plan')
    from backend.visit_planner import enabled
    if any(v is not None for v in (payload.starts_at,payload.minutes,payload.notes)) and not enabled():raise HTTPException(404,'Zmiana terminu wyłączona')
    if payload.status=='confirmed' and enabled() and user.role!='manager':raise HTTPException(403,'Potwierdzenie wizyty wymaga menedżera')
    if payload.status=='confirmed' and enabled() and not payload.confirmation_recorded:raise HTTPException(422,'Potwierdź, że klient uzgodnił wizytę')
    if payload.starts_at is not None and payload.starts_at.tzinfo is None:raise HTTPException(422,'Termin wymaga strefy czasowej')
    start=payload.starts_at.astimezone(timezone.utc) if payload.starts_at is not None else datetime.fromisoformat(a.starts_at)
    minutes=payload.minutes if payload.minutes is not None else int((datetime.fromisoformat(a.ends_at)-datetime.fromisoformat(a.starts_at)).total_seconds()/60)
    end=start+timedelta(minutes=minutes)
    if payload.status in ('confirmed','proposed'):
        overlap=db.scalar(select(Appointment).where(Appointment.id!=id,Appointment.user_id==a.user_id,Appointment.status.in_(['proposed','confirmed']),Appointment.starts_at<end.isoformat(),Appointment.ends_at>start.isoformat()))
        if overlap:raise HTTPException(409,'Termin koliduje z inną wizytą')
    a.starts_at=start.isoformat();a.ends_at=end.isoformat();a.status=payload.status
    if payload.notes is not None:a.notes=payload.notes
    record(db,db.get(Salon,a.salon_id),user,'visit' if a.status=='completed' else 'appointment','Zaktualizowano wizytę: '+a.starts_at+' ('+a.status+')')
    db.commit();return serial(a)

@app.post('/api/salons/{id}/verify-address')
def verify_address(id:str,payload:AddressVerificationIn,user=Depends(current),db=Depends(database)):
    salon=salon_access(db,id,user)
    from backend.contact_guard import lock_contact
    lock_contact(db,id)
    db.scalar(select(Salon).where(Salon.id==id).with_for_update().execution_options(populate_existing=True))
    salon=salon_access(db,id,user)
    if payload.address.strip()!=salon.address.strip() or payload.city.strip()!=salon.city.strip():raise HTTPException(409,'Adres zmieniono; sprawdź aktualny profil')
    from backend.visit_planner import address_text
    record(db,salon,user,'address_verified',address_text(salon));db.commit()
    return {'address_verified':True,'method':'manual_user_confirmation'}

@app.get('/api/appointments/{id}/calendar-preview')
def calendar_preview(id:str,user=Depends(current),db=Depends(database)):
    a=db.get(Appointment,id)
    if not a or (user.role!='manager' and a.user_id!=user.id):raise HTTPException(404,'Brak wizyty')
    salon=salon_access(db,a.salon_id,user)
    from backend.calendar_preview import google_event
    from backend.visit_planner import verified
    return {'mode':'preview','connected':False,'external_write':False,'requires_owner_approval':True,'event':google_event(a,salon,verified(db,salon))}

@app.get('/api/routes')
def routes(day:str,user=Depends(current),db=Depends(database),representative_id:str=''):
    visits=[v for v in appointments(day,user,db,1,representative_id,status_filter='confirmed') if v['status']=='confirmed' and v['address_verified']]
    if len({v['user_id'] for v in visits})>1:return {'visits':visits,'url':None,'note':'Wybierz jednego handlowca do planu trasy.'}
    stops=[v['address']+', '+v['city']+', Polska' for v in visits]
    params={'api':'1','travelmode':'driving'}
    if stops:
        params['destination']=stops[-1]
        if len(stops)>1: params['origin']=stops[0]
        if len(stops)>2: params['waypoints']='|'.join(stops[1:-1])
    return {'visits':visits,'url':'https://www.google.com/maps/dir/?'+urlencode(params) if stops else None,'note':'Kolejność według godzin wizyt. Brak optymalizacji ruchu drogowego.'}

@app.get('/api/dashboard')
def dashboard(days:int=Query(30,ge=1,le=366),user=Depends(current),db=Depends(database)):
    salons=list(db.scalars(scope(select(Salon),user))); ids=[s.id for s in salons]
    current_time=datetime.now(timezone.utc)
    cutoff=(current_time-timedelta(days=days)).isoformat()
    warsaw_today=current_time.astimezone(ZoneInfo("Europe/Warsaw")).date().isoformat()
    activities=list(db.scalars(select(Activity).where(Activity.salon_id.in_(ids),Activity.created_at>=cutoff)))
    pipeline={stage:sum(s.stage==stage for s in salons) for stage in ['new','contacted','discovery','offer','negotiation','won','lost']}
    weights={'new':.05,'contacted':.1,'discovery':.25,'offer':.5,'negotiation':.75,'won':1,'lost':0}
    # A recorded refusal still applies when the Meta integration is switched off.
    from backend.meta_models import MetaConversation
    recorded_optout = select(MetaConversation.id).where(
        MetaConversation.salon_id == Salon.id, MetaConversation.opted_out == 1
    ).exists()
    due_query = scope(select(Salon).where(
        Salon.next_contact != '', Salon.next_contact <= warsaw_today,
        Salon.status != 'do_not_contact', ~recorded_optout,
    ), user)
    due = [serial(s) for s in db.scalars(due_query)]
    return {'total':len(salons),'active':sum(s.status=='active' for s in salons),'potential':sum(s.potential for s in salons),'weighted_forecast':round(sum(s.potential*weights[s.stage] for s in salons)),'forecast_note':'Model orientacyjny: stałe wagi etapów, bez danych zamówień. Potencjał miesięczny w PLN.','pipeline':pipeline,'activities':len(activities),'days':days,'conversion':round(100*pipeline['won']/max(1,pipeline['won']+pipeline['lost']),1),'follow_ups':due,'team':[{'name':u.name,'salons':sum(s.owner_id==u.id for s in salons),'activities':sum(a.user_id==u.id for a in activities)} for u in db.scalars(select(User).where(User.active==1))] if user.role=='manager' else []}
@app.get('/api/integrations')
def integrations(user=Depends(current),db=Depends(database)):
    from backend.meta import credentials,require_config
    from backend.meta_flags import feature,MODULES
    modules={name:feature(name) for name in MODULES}
    meta={'connected':False,'outbound':False,'mode':'development' if any(modules.values()) else 'disabled','modules':modules}
    if feature('diagnostics') and user.role=='manager' and user.email.casefold()==os.getenv('BOOTSTRAP_EMAIL','').casefold():
        try:
            require_config('diagnostics');meta.update(connected=bool(credentials(db)),mode='development')
        except HTTPException:meta['mode']='needs_configuration'
    return {'sales_workflow':{'enabled':__import__('backend.sales_workflow',fromlist=['enabled']).enabled(),'outbound':False},'instagram':meta,'google_calendar':{'connected':False,'mode':'manual_link','local_planner_enabled':visit_planner_enabled()},'livespace':{'connected':False,'mode':'adapter_schema_ready'},'agent':{'mode':'openai' if os.getenv('AI_PAID_PROCESSING_APPROVED','false').lower()=='true' and os.getenv('OPENAI_API_KEY') else 'rules','qualification_enabled':os.getenv('AGENT_V2_ENABLED','false').lower()=='true','processing_paused':agent_processing_paused(),'outbound':False},'discovery':{'provider':'OpenStreetMap','radius_enabled':radius_discovery_enabled(),'connected':True,'note':'Publiczne wpisy wymagają weryfikacji; nie stanowią zgody na kontakt.'}}
@app.post('/api/agent/jobs',status_code=202)
def queue_job(payload:JobIn,user=Depends(current),db=Depends(database)):
    from backend.contact_guard import lock_contact
    from backend.meta_models import MetaConversation
    salon=salon_access(db,payload.salon_id,user)
    lock_contact(db,salon.id)
    db.scalar(select(Salon).where(Salon.id==salon.id).with_for_update().execution_options(populate_existing=True))
    salon=salon_access(db,payload.salon_id,user)
    opted_out=db.scalar(select(MetaConversation.id).where(MetaConversation.salon_id==salon.id,MetaConversation.opted_out==1).limit(1))
    if salon.status=='do_not_contact' or opted_out: raise HTTPException(409,'Salon ma zablokowany kontakt')
    pending=db.scalar(select(Job).where(Job.salon_id==salon.id,Job.status.in_(['queued','running'])))
    if pending: raise HTTPException(409,'Analiza salonu już oczekuje')
    if agent_processing_paused(): raise HTTPException(503,'Przetwarzanie analiz jest wstrzymane. Spróbuj po wznowieniu.')
    job=Job(id=uid(),salon_id=salon.id,user_id=user.id,evidence=payload.evidence); db.add(job); db.commit(); return serial(job)
@app.get('/api/agent/jobs')
def jobs(user=Depends(current),db=Depends(database)):
    stmt=select(Job)
    if user.role!='manager': stmt=stmt.join(Salon,Salon.id==Job.salon_id).where(Job.user_id==user.id,Salon.owner_id==user.id)
    return [serial(j) for j in db.scalars(stmt.order_by(Job.created_at.desc()).limit(100))]
@app.get('/api/discovery/places')
def discovery_places(city:str=Query(min_length=2,max_length=80),user=Depends(current),db=Depends(database)):
    from backend.discovery import places
    return places(city,db)

@app.get('/api/discovery')
def discovery(city:str=Query(min_length=2,max_length=80),radius_km:float|None=Query(default=None,ge=1,le=50),latitude:float|None=Query(default=None,ge=-90,le=90),longitude:float|None=Query(default=None,ge=-180,le=180),user=Depends(current)):
    if any(v is not None for v in (radius_km,latitude,longitude)):
        if any(v is None for v in (radius_km,latitude,longitude)):raise HTTPException(422,'Wybierz miejscowość, punkt i promień')
        from backend.discovery import search_radius
        return search_radius(city,latitude,longitude,radius_km)
    import httpx
    # JSON quoting prevents Overpass query injection. No arbitrary URL fetching.
    city_json=json.dumps(city)
    query=f'[out:json][timeout:20];area["name"={city_json}]["boundary"="administrative"]["admin_level"~"6|7|8"]->.a;nwr["shop"="hairdresser"](area.a);out center tags 40;'
    try:
        result=httpx.post('https://overpass-api.de/api/interpreter',data={'data':query},timeout=30,headers={'User-Agent':'AiFocus3/3.0 CRM public-business-research'})
        result.raise_for_status()
        data=result.json()
        if not isinstance(data,dict) or not isinstance(data.get('elements'),list) or data.get('remark'):
            raise ValueError('Incomplete OSM response')
    except (httpx.HTTPError,ValueError):
        raise HTTPException(503,'Wyszukiwarka OSM chwilowo niedostępna; spróbuj później') from None
    items=[]
    for row in data['elements'][:40]:
        if not isinstance(row,dict):continue
        kind,identity,tags=row.get('type'),row.get('id'),row.get('tags',{})
        if kind not in ('node','way','relation') or type(identity)!=int or identity<=0 or not isinstance(tags,dict):continue
        def field(name):
            value=tags.get(name,'')
            return value if isinstance(value,str) else ''
        items.append({'name':field('name') or 'Salon bez nazwy','city':city,'address':' '.join(filter(None,[field('addr:street'),field('addr:housenumber')])),'phone':field('phone'),'source_url':f'https://www.openstreetmap.org/{kind}/{identity}'})
    return {'source':'© OpenStreetMap contributors, ODbL','items':items}

@app.post('/api/auth/password')
def password_change(payload:PasswordIn,request:Request,user=Depends(current),db=Depends(database)):
    bucket=digest('password-change:'+user.id)
    cutoff=(datetime.now(timezone.utc)-timedelta(minutes=15)).isoformat()
    failures=db.scalar(select(func.count()).select_from(LoginAttempt).where(LoginAttempt.key==bucket,LoginAttempt.at>cutoff))
    if failures>=8:raise HTTPException(429,'Zbyt wiele prób. Spróbuj za 15 minut.')
    try: ph.verify(user.password_hash,payload.current_password)
    except (VerifyMismatchError,InvalidHashError):
        db.add(LoginAttempt(id=uid(),key=bucket,at=now()));db.commit()
        raise HTTPException(403,'Nieprawidłowe obecne hasło')
    if payload.current_password==payload.new_password:raise HTTPException(422,'Nowe hasło musi różnić się od obecnego')
    user.password_hash=ph.hash(payload.new_password)
    from sqlalchemy import delete
    active_hash=digest(request.cookies['focus_session'])
    db.execute(delete(LoginSession).where(LoginSession.user_id==user.id,LoginSession.token_hash!=active_hash))
    db.commit(); return {'ok':True}

@app.post('/api/salons/{id}/assign')
def assign_salon(id:str,payload:AssignmentIn,user=Depends(manager),db=Depends(database)):
    salon=salon_access(db,id,user); owner=db.get(User,payload.owner_id)
    if not owner or not owner.active: raise HTTPException(422,'Nieprawidłowy opiekun')
    salon.owner_id=owner.id; salon.version+=1; salon.updated_at=now()
    record(db,salon,user,'assignment','Przypisano opiekuna: '+owner.name); db.commit()
    return serial(salon)

@app.get('/api/trainings')
def trainings(user=Depends(current),db=Depends(database)):
    return [serial(t) for t in db.scalars(select(Training).order_by(Training.starts_at))]
@app.post('/api/trainings',status_code=201)
def add_training(payload:TrainingIn,user=Depends(manager),db=Depends(database)):
    if payload.starts_at.tzinfo is None: raise HTTPException(422,'Termin wymaga strefy czasowej')
    t=Training(id=uid(),title=payload.title,starts_at=payload.starts_at.astimezone(timezone.utc).isoformat(),minutes=payload.minutes,notes=payload.notes,created_by=user.id)
    db.add(t); db.commit(); return serial(t)

@app.post('/api/users/{id}/deactivate')
def deactivate_user(id:str,user=Depends(manager),db=Depends(database)):
    list(db.scalars(select(User.id).where(User.role=='manager').order_by(User.id).with_for_update()))
    target=db.get(User,id)
    if not target: raise HTTPException(404,'Brak użytkownika')
    if target.role=='manager' and target.active:
        active_managers=db.scalar(select(func.count()).select_from(User).where(User.role=='manager',User.active==1))
        if active_managers<=1: raise HTTPException(409,'Nie można wyłączyć ostatniego menedżera')
    target.active=0
    from sqlalchemy import delete
    db.execute(delete(LoginSession).where(LoginSession.user_id==id));db.commit()
    return {'ok':True}

@app.get('/api/admin/integrity')
def database_integrity(user=Depends(manager)):
    from scripts.backup import fingerprint
    return {'tables':fingerprint(os.environ['DATABASE_URL'],include_metadata=True),'version':'3.0.4'}

@app.post('/api/admin/backup')
def download_backup(payload:BackupIn,user=Depends(manager)):
    import tempfile, shutil
    from starlette.background import BackgroundTask
    from scripts.backup import backup
    if not os.getenv('DATABASE_URL','').startswith(('postgres://','postgresql://','postgresql+psycopg://')):
        raise HTTPException(409,'Kopie bazy wymagają PostgreSQL')
    directory=tempfile.mkdtemp(prefix='focus3-backup-'); path=Path(directory)/'focus3.enc'
    try: backup(str(path),phrase=payload.passphrase)
    except Exception:
        shutil.rmtree(directory,ignore_errors=True)
        raise HTTPException(503,'Kopia nie powiodła się. Sprawdź klienta PostgreSQL i dostępność bazy.')
    return FileResponse(path,filename='focus3-backup.enc',media_type='application/octet-stream',background=BackgroundTask(shutil.rmtree,directory,ignore_errors=True),headers={'Cache-Control':'no-store'})

from backend.meta import router as meta_router
app.include_router(meta_router)
from backend.google_calendar import router as google_router
app.include_router(google_router)

from backend.native_planning import router as native_router
from backend import native_retention, native_diagnostics
app.include_router(native_router)

from backend.sales_workflow import router as sales_router
app.include_router(sales_router)

DIST=Path(__file__).resolve().parent.parent/'frontend'/'dist'
if DIST.exists():
    app.mount('/assets',StaticFiles(directory=DIST/'assets'),name='assets')
    @app.get('/{path:path}',include_in_schema=False)
    def spa(path:str):
        if path.startswith('api/'): raise HTTPException(404)
        file=(DIST/path).resolve()
        if file != DIST.resolve() and DIST.resolve() not in file.parents: raise HTTPException(404)
        return FileResponse(file if file.is_file() else DIST/'index.html',headers={'Cache-Control':'no-cache'})
