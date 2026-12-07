"""FastAPI single-operator local pilot. OpenAPI is the frontend contract."""
from __future__ import annotations
import collections, difflib, io, os, re, secrets, threading, time, zipfile
from dataclasses import asdict
from datetime import datetime, timezone
from pathlib import Path
from typing import Annotated, Literal
from contextlib import asynccontextmanager, contextmanager
from fastapi import FastAPI, UploadFile, File, Form, HTTPException, Depends, Query, Request
from fastapi.exception_handlers import request_validation_exception_handler
from fastapi.exceptions import RequestValidationError
from fastapi.responses import FileResponse, StreamingResponse, JSONResponse
from fastapi.middleware.cors import CORSMiddleware
from fastapi.security import HTTPBearer, HTTPAuthorizationCredentials
from pydantic import BaseModel, Field, ConfigDict, SecretStr, StringConstraints, field_validator
from starlette.concurrency import run_in_threadpool
from parsers import parse, unpack, SUPPORTED, PARSER_VERSION
from store import Store, Missing, Conflict, sha, uid, now
from ai import Ollama, ModelError, PROMPT_VERSION, retrieve, draft, norm, Category, FactType, checked, Item, IssueList, source, contains_secret_leak, detect_prompt_injection
from extraction_jobs import document_blocks, execute, prepare, public_run, recover, source_coverage
from extraction import NON_OBLIGATIONS, PLAN_VERSION, checklist_status, detailed_modality, explain_requirement, extract_structured_attributes, historical_duplicate_flags
import model_config

MAX_UPLOAD=100*1024**2
DB=Store()
TOKEN=os.getenv('RFP_API_TOKEN','')
if not TOKEN: TOKEN=secrets.token_urlsafe(32); print('Local pilot API token (copy into frontend/dev requests):',TOKEN,flush=True)

@contextmanager
def acquired_model():
    if not LOCK.acquire(blocking=False): raise Conflict('Another model operation is running; retry after completion')
    try: yield
    finally: LOCK.release()

@asynccontextmanager
async def lifespan(app):
    model_config.migrate_retired_selections(DB)
    recover(DB)
    DB.clean_deleted_blobs()
    yield

app=FastAPI(title='RFP/RFQ Phase 1 — Local Pilot',version='0.1.0',lifespan=lifespan)
app.add_middleware(CORSMiddleware,allow_origins=['http://localhost:5173','http://127.0.0.1:5173'],allow_methods=['GET','POST','PATCH','DELETE'],allow_headers=['Authorization','Content-Type'])

bearer=HTTPBearer(auto_error=False,scheme_name='LocalApiToken',description='Enter the token from start.bat -ShowApiToken.')
Role=Literal['admin','reviewer','analyst','viewer']


class Actor(BaseModel):
    user_id:str
    name:str
    role:Role
    workspace_ids:list[str]


class SlidingWindowLimiter:
    def __init__(self):
        self._lock=threading.Lock()
        self._events:dict[tuple[str,str],collections.deque[float]]=collections.defaultdict(collections.deque)

    def check(self,key:tuple[str,str],limit:int,window:float=60.0):
        if limit<=0: return
        now_t=time.monotonic()
        with self._lock:
            q=self._events[key]
            while q and now_t-q[0]>window:
                q.popleft()
            if len(q)>=limit:
                raise HTTPException(429,'Rate limit exceeded. Retry later.')
            q.append(now_t)


LIMITER=SlidingWindowLimiter()


def _rate_bucket(path:str)->tuple[str,int]:
    if any(seg in path for seg in ('/extract','/explain','/issues/analyze','/knowledge/index','/knowledge/search','/draft','/ai/config/')):
        return 'model',int(os.getenv('RFP_MODEL_RATE_LIMIT_RPM','120'))
    return 'api',int(os.getenv('RFP_RATE_LIMIT_RPM','600'))


def auth(request:Request,credentials:HTTPAuthorizationCredentials|None=Depends(bearer))->Actor:
    if credentials is None:
        DB.log_security(None,'auth_failed',{'reason':'missing_token','path':request.url.path})
        raise HTTPException(401,'Invalid local pilot API token',headers={'WWW-Authenticate':'Bearer'})
    raw=credentials.credentials
    if secrets.compare_digest(raw.encode(),TOKEN.encode()):
        actor=Actor(user_id='local_operator',name='Local Operator',role='admin',workspace_ids=['*'])
    else:
        user=DB.get_user_by_token_hash(sha(raw.encode()))
        if not user:
            DB.log_security(None,'auth_failed',{'reason':'invalid_token','path':request.url.path})
            raise HTTPException(401,'Invalid local pilot API token',headers={'WWW-Authenticate':'Bearer'})
        actor=Actor(user_id=user['id'],name=user['name'],role=user['role'],workspace_ids=user['workspace_ids'])
    bucket,limit=_rate_bucket(request.url.path)
    try:
        LIMITER.check((actor.user_id,bucket),limit)
    except HTTPException:
        DB.log_security(None,'rate_limit_exceeded',{'bucket':bucket,'path':request.url.path},actor=actor.user_id,actor_role=actor.role)
        raise
    return actor


def authorize_workspace(actor:Actor,w:str):
    if '*' not in actor.workspace_ids and w not in actor.workspace_ids:
        DB.log_security(w,'workspace_access_denied',{'workspace_id':w},actor=actor.user_id,actor_role=actor.role)
        raise HTTPException(403,'Not authorized for this workspace')


def require_role(actor:Actor,*roles:Role,workspace_id:str|None=None):
    if workspace_id is not None:
        authorize_workspace(actor,workspace_id)
    if actor.role not in roles:
        DB.log_security(workspace_id,'rbac_denied',{'required':list(roles),'actual':actor.role},actor=actor.user_id,actor_role=actor.role)
        raise HTTPException(403,'Insufficient role permissions')


def current_actor(actor:Actor=Depends(auth))->Actor: return actor
def require_admin(actor:Actor=Depends(auth))->Actor: require_role(actor,'admin'); return actor
def require_analyst(actor:Actor=Depends(auth))->Actor: require_role(actor,'admin','reviewer','analyst'); return actor
def ws_viewer(w:str,actor:Actor=Depends(auth))->Actor: authorize_workspace(actor,w); return actor
def ws_analyst(w:str,actor:Actor=Depends(auth))->Actor: require_role(actor,'admin','reviewer','analyst',workspace_id=w); return actor
def ws_reviewer(w:str,actor:Actor=Depends(auth))->Actor: require_role(actor,'admin','reviewer',workspace_id=w); return actor
def ws_admin(w:str,actor:Actor=Depends(auth))->Actor: require_role(actor,'admin',workspace_id=w); return actor

@app.exception_handler(Missing)
async def missing_handler(request,e): return JSONResponse(status_code=404,content={'detail':str(e)})
@app.exception_handler(Conflict)
async def conflict_handler(request,e): return JSONResponse(status_code=409,content={'detail':str(e)})
@app.exception_handler(ModelError)
async def model_handler(request,e): return JSONResponse(status_code=503,content={'detail':str(e),'code':e.code})
@app.exception_handler(RequestValidationError)
async def request_error(request,error):
    if request.url.path.rstrip('/')=='/api/ai/config/claude':
        return JSONResponse(status_code=422,content={'detail':'Choose a supported Claude model and enter a valid API key.'})
    return await request_validation_exception_handler(request,error)

@app.get('/health')
def health():
    provider,model,local=model_config.generation(DB)
    last_inf=model_config.last_inference(DB)
    return {'status':'ok','mode':'local_single_operator','model':model,'provider':provider,'local_model':local,
            'embedding':model_config.selected_embedding(DB),'formats':sorted(SUPPORTED|{'.zip'}),
            'parser_version':PARSER_VERSION,'extraction_plan_version':PLAN_VERSION,'model_busy':LOCK.locked(),
            'last_inference_ok':last_inf.get('ok') if last_inf else None,
            'last_inference_at':last_inf.get('at') if last_inf else None}

@app.get('/api',include_in_schema=False)
def api_index(): return {'service':app.title,'version':app.version,'documentation':'/docs','workspaces':'/api/workspaces'}

class Strict(BaseModel): model_config=ConfigDict(extra='forbid')
WorkspaceTitle=Annotated[str,StringConstraints(strip_whitespace=True,min_length=1,max_length=200)]
EventType=Literal['RFP','RFQ','RFI','other']
class Workspace(Strict):
    title:WorkspaceTitle
    event_type:EventType='RFP'
    customer:str=''; owner:str=''; business_unit:str=''; region:str=''; currency:str=''; confidentiality:str='confidential'; due_date:str=''; status:str='intake'
class WorkspaceUpdate(Strict):
    title:WorkspaceTitle|None=None
    event_type:EventType|None=None
    customer:str|None=None; owner:str|None=None; business_unit:str|None=None; region:str|None=None
    currency:str|None=None; confidentiality:str|None=None; due_date:str|None=None; status:str|None=None
    expected_revision:int|None=Field(default=None,ge=1)

    @field_validator('title','event_type','customer','owner','business_unit','region','currency','confidentiality','due_date','status')
    @classmethod
    def nonnull(cls,value):
        if value is None: raise ValueError('Use an empty string to clear optional workspace details')
        return value

class EmptyTrash(Strict):
    expected_revisions:dict[str,Annotated[int,Field(ge=1)]]

class DocumentUpdate(Strict):
    name:Annotated[str,StringConstraints(strip_whitespace=True,min_length=1,max_length=255)]
    role:Literal['bid','addendum']
    expected_revision:int=Field(ge=1)

    @field_validator('name')
    @classmethod
    def filename(cls,value):
        if re.search(r'[<>:"/\\|?*\x00-\x1f]',value) or value in ('.','..'):
            raise ValueError('Enter a filename without path separators or reserved characters')
        return value

class KnowledgeApproval(Strict):
    approved:bool
    owner:str=Field(min_length=1)
    rationale:str=Field(min_length=1)
    expires_at:datetime|None=None
class ExtractRequest(Strict):
    second_pass:bool=True
    background:bool=False
class ParseRequest(Strict):
    ocr:bool=True
    tables:bool=True
class ModelRequest(Strict):
    model:str=Field(min_length=1,max_length=120)
    kind:Literal['generation','embedding']='generation'
class VerifyModelRequest(Strict):
    include_vision:bool=True
class UserCreate(Strict):
    name:str=Field(min_length=1,max_length=120)
    role:Role
    workspace_ids:list[str]=Field(min_length=1,max_length=50)
class ClaudeRequest(Strict):
    model:Literal['claude-opus-5-5','claude-sonnet-5-5']
    api_key:SecretStr|None=None
    consent:Literal[True]
class ManualRequirement(Item): rationale:str=Field(min_length=1)
class Supersede(Strict): replacement_document_id:str; rationale:str=Field(min_length=1)
class IssueRequest(Strict): requirement_ids:list[str]=Field(min_length=2,max_length=30)
MandatoryStatus=Literal['mandatory','optional','recommended','preferred','desirable','conditional','unclear']
class Review(Strict):
    expected_revision:int=Field(ge=1)
    review:Literal['accepted','rejected','pending']
    statement:str|None=Field(default=None,min_length=1,max_length=4000)
    normalized_requirement:str|None=Field(default=None,min_length=1,max_length=4000)
    type:FactType|None=None
    category:Category|None=None
    mandatory:Literal['yes','no','unknown']|None=None
    mandatory_status:MandatoryStatus|None=None
    priority:Literal['high','medium','low','unknown']|None=None
    ambiguity:str|None=Field(default=None,max_length=2000)
    disposition:Literal['compliant','partial','non_compliant','clarification_required','not_applicable','pending_review']='pending_review'
    owner:str=''; response:str=''; rationale:str=Field(min_length=1)
class QueryRequest(Strict): query:str=Field(min_length=1,max_length=4000); k:int=Field(default=8,ge=1,le=15)
class DraftReview(Strict):
    expected_revision:int=Field(ge=1)
    review:Literal['accepted','rejected','pending']
    response:str=Field(max_length=30000)
    rationale:str=Field(min_length=1)
class WorkItem(Strict):
    title:str=Field(min_length=1,max_length=300); requirement_id:str|None=None; owner:str=''; due_date:str=''; status:Literal['open','in_progress','closed']='open'; answer:str=''; notes:str=''
class Addendum(Strict): old_document_id:str; new_document_id:str; rationale:str=Field(min_length=1)
class Approval(Strict): role:Literal['SME','finance','legal','security','executive']; decision:Literal['approved','rejected']; reviewer:str=Field(min_length=1); rationale:str=Field(min_length=1)
class Submission(Strict): method:str=Field(min_length=1); version:str=Field(min_length=1); confirmation:str=Field(min_length=1); submitted_at:datetime
class Outcome(Strict): outcome:Literal['won','lost','withdrawn','pending']; feedback:str=''; lessons:str=''

from fastapi import APIRouter
api=APIRouter(prefix='/api',dependencies=[Depends(auth)])
@api.get('/auth/me')
def auth_me(actor:Actor=Depends(current_actor)):
    return actor.model_dump()

@api.get('/auth/users')
def list_users(actor:Actor=Depends(require_admin)):
    with DB.tx() as c: return DB.list_users(c)

@api.post('/auth/users',status_code=201)
def create_user(v:UserCreate,actor:Actor=Depends(require_admin)):
    raw_token=secrets.token_urlsafe(32)
    with DB.tx() as c:
        user=DB.create_user(c,v.name.strip(),v.role,sha(raw_token.encode()),v.workspace_ids)
        DB.log(c,'_system','user_created',{'user_id':user['id'],'role':user['role'],'workspace_ids':user['workspace_ids']},actor=actor.user_id,actor_role=actor.role)
    return {**user,'token':raw_token}

@api.delete('/auth/users/{user_id}')
def revoke_user(user_id:str,actor:Actor=Depends(require_admin)):
    with DB.tx() as c:
        DB.revoke_user(c,user_id)
        DB.log(c,'_system','user_revoked',{'user_id':user_id},actor=actor.user_id,actor_role=actor.role)
    return {'revoked':user_id}

@api.get('/ai/config')
def ai_config():
    cfg=model_config.config(DB)
    active_run=None
    with DB.tx() as c:
        for ws in DB.workspaces(c):
            for run in DB.list(c,ws['id'],'run'):
                if run.get('status') in ('queued','running'):
                    active_run={'workspace_id':ws['id'],'run_id':run['id'],'document_id':run['document_id'],'status':run['status'],'phase':run.get('phase')}
                    break
            if active_run: break
    cfg['current_activity']=active_run
    return cfg

@api.post('/ai/config/verify')
def verify_model(v:VerifyModelRequest=VerifyModelRequest(),actor:Actor=Depends(require_analyst)):
    with acquired_model():
        try:
            result=model_config.verify_live_model(DB,include_vision=v.include_vision)
            DB.log_security(None,'model_verified',{'model':result.get('model'),'digest':result.get('digest'),'vision_verified':result.get('vision_verified')},actor=actor.user_id,actor_role=actor.role)
            return result
        except ModelError as err:
            DB.log_security(None,'model_verification_failed',{'code':err.code,'reason':str(err)},actor=actor.user_id,actor_role=actor.role)
            raise

@api.post('/ai/config/use',status_code=202)
def use_model(v:ModelRequest,actor:Actor=Depends(require_admin)):
    catalog,selected=(model_config.EMBEDDINGS,model_config.selected_embedding) if v.kind=='embedding' else (model_config.MODELS,model_config.selected_local)
    if v.model not in catalog and v.model!=selected(DB):
        raise HTTPException(422,'Choose a listed Ollama model for this role')
    if not LOCK.acquire(blocking=False): raise Conflict('Another model operation is running; retry after completion')
    model_config.start_operation(v.model,v.kind)
    try: threading.Thread(target=model_config.activate,args=(DB,v.model,LOCK,v.kind),name='ollama-model-switch',daemon=True).start()
    except RuntimeError:
        model_config.update(state='failed',detail='Could not start model activation')
        LOCK.release()
        raise ModelError('Could not start model activation','worker_start_failed')
    DB.log_security(None,'model_switch_requested',{'model':v.model,'kind':v.kind},actor=actor.user_id,actor_role=actor.role)
    return {'model':v.model,'state':'checking'}

@api.post('/ai/config/claude')
def use_claude(v:ClaudeRequest,actor:Actor=Depends(require_admin)):
    key=v.api_key.get_secret_value().strip() if v.api_key else ''
    if key and not re.fullmatch(r'[!-~]{1,768}',key):
        raise HTTPException(422,'Enter a valid Claude API key.')
    with acquired_model():
        model_config.activate_claude(DB,v.model,key)
        DB.log_security(None,'claude_activated',{'model':v.model},actor=actor.user_id,actor_role=actor.role)
        return {'active_provider':'claude','active_model':v.model}

@api.delete('/ai/config/claude')
def remove_claude(actor:Actor=Depends(require_admin)):
    with acquired_model():
        model_config.disconnect_claude(DB)
        DB.log_security(None,'claude_disconnected',{},actor=actor.user_id,actor_role=actor.role)
        return {'active_provider':'ollama','active_model':model_config.selected_local(DB)}

@api.get('/workspaces')
def workspaces(deleted:bool=False,actor:Actor=Depends(current_actor)):
    with DB.tx() as c:
        rows=DB.workspaces(c,deleted=deleted)
        if '*' in actor.workspace_ids: return rows
        allowed=set(actor.workspace_ids)
        return [row for row in rows if row['id'] in allowed]
@api.post('/workspaces',status_code=201)
def create_workspace(v:Workspace,actor:Actor=Depends(require_analyst)):
    if '*' not in actor.workspace_ids:
        raise HTTPException(403,'Scoped workspace tokens cannot create new workspaces')
    with DB.tx() as c:
        w=DB.create(c,v.model_dump()); DB.log(c,w['id'],'workspace_created',w,actor=actor.user_id,actor_role=actor.role); return w
@api.get('/workspaces/{w}')
def workspace(w:str,actor:Actor=Depends(ws_viewer)):
    with DB.tx() as c: return DB.workspace(c,w)

@api.patch('/workspaces/{w}')
def update_workspace(w:str,v:WorkspaceUpdate,actor:Actor=Depends(ws_analyst)):
    changes=v.model_dump(exclude_unset=True,exclude={'expected_revision'})
    with DB.tx() as c:
        before,after=DB.change_workspace(c,w,changes,v.expected_revision)
        if before!=after: DB.log(c,w,'workspace_updated',{'before':before,'after':after},actor=actor.user_id,actor_role=actor.role)
        return after

@api.delete('/workspaces/trash',summary='Permanently delete all workspaces in Trash')
def empty_trash(v:EmptyTrash,actor:Actor=Depends(require_admin)):
    with acquired_model():
        with DB.tx() as c: count=DB.empty_trash(c,v.expected_revisions)
        DB.clean_deleted_blobs()
    return {'deleted_count':count}

@api.delete('/workspaces/{w}',summary='Move a workspace to Trash')
def delete_workspace(w:str,expected_revision:int|None=Query(None,ge=1),actor:Actor=Depends(ws_admin)):
    # A model worker can commit workspace records after its inference call finishes.
    with acquired_model(),DB.tx() as c:
        _,after=DB.change_workspace(c,w,{'deleted_at':now()},expected_revision)
        DB.log(c,w,'workspace_deleted',{'title':after['title'],'deleted_at':after['deleted_at']},actor=actor.user_id,actor_role=actor.role)
        return after

@api.post('/workspaces/{w}/restore')
def restore_workspace(w:str,expected_revision:int|None=Query(None,ge=1),actor:Actor=Depends(ws_admin)):
    with DB.tx() as c:
        _,after=DB.change_workspace(c,w,{'deleted_at':None},expected_revision,deleted=True)
        DB.log(c,w,'workspace_restored',{'title':after['title']},actor=actor.user_id,actor_role=actor.role)
        return after

def invalidate(c,w,reason):
    for a in DB.list(c,w,'approval'):
        if a.get('current'): DB.put(c,w,'approval',{**a,'current':False,'invalidated_by':reason},a['id'])

def invalidate_drafts(c,w,reason,document=None,requirement=None):
    for d in DB.list(c,w,'draft'):
        uses=any(e['document_id']==document for claim in d['claims'] for e in claim['evidence']) if document else False
        if uses or (requirement and d['requirement_id']==requirement):
            DB.put(c,w,'draft',{**d,'review':'pending','stale':True,'revision':d['revision']+1,'invalidated_by':reason},d['id'])

def ingest_one(w,name,data,role,ocr,tables,actor=None):
    actor_id=actor.user_id if actor else 'local_operator'
    actor_role=actor.role if actor else 'admin'
    if data is None: return {'name':name,'status':'error','detail':'File size limit exceeded'}
    if Path(name).suffix.lower() not in SUPPORTED: return {'name':name,'status':'unsupported','detail':'Unsupported or nested archive format'}
    h=sha(data)
    with DB.tx() as c:
        DB.workspace(c,w)
        for d in DB.list(c,w,'document'):
            if d['sha256']==h and d['role']==role: return {'name':name,'status':'duplicate','document_id':d['id']}
    try: p=parse(name,data,ocr=ocr,tables=tables)
    except Exception as e:
        DB.log_security(w,'upload_rejected',{'name':name,'reason':str(e)[:200]},actor=actor_id,actor_role=actor_role)
        return {'name':name,'status':'error','detail':f'{type(e).__name__}: {str(e)[:500]}'}
    injection_hits=sum(1 for b in p.blocks if detect_prompt_injection(b.text))
    if injection_hits:
        p.warn('Potential prompt-injection phrasing detected in document text; treated as untrusted data only')
        DB.log_security(w,'prompt_injection_detected',{'name':name,'block_hits':injection_hits},actor=actor_id,actor_role=actor_role)
    methods=sorted({b.method for b in p.blocks})
    confs=[b.meta['ocr_confidence'] for b in p.blocks if isinstance(b.meta.get('ocr_confidence'),(int,float))]
    ocr_conf=round(sum(confs)/len(confs),1) if confs else None
    with DB.tx() as c:
        for d in DB.list(c,w,'document'):
            if d['sha256']==h and d['role']==role: return {'name':name,'status':'duplicate','document_id':d['id']}
        DB.save_blob(data)
        d=DB.put(c,w,'document',{
            'name':name,'file_type':Path(name).suffix.lower(),'mime_type':p.mime_type,'sha256':h,'size':len(data),'role':role,'active':True,'approved':False,
            'parse_status':'review_required' if p.warnings or not p.blocks else 'parsed','warnings':p.warnings,
            'extraction_methods':methods,'ocr_confidence':ocr_conf,'block_count':len(p.blocks),'extraction_status':'not_started',
            'created_at':now(),'parser_version':PARSER_VERSION,'source_revision':1,
        })
        for b in p.blocks: DB.put(c,w,'block',{**asdict(b),'document_id':d['id']})
        invalidate(c,w,'new_document'); DB.log(c,w,'document_ingested',{'document_id':d['id'],'name':d['name'],'file_type':d['file_type'],'role':d['role'],'block_count':d['block_count']},actor=actor_id,actor_role=actor_role)
    return {'name':name,'file_type':d['file_type'],'mime_type':d['mime_type'],'status':d['parse_status'],'document_id':d['id'],'blocks':len(p.blocks),'warnings':p.warnings}

@api.post('/workspaces/{w}/documents')
async def upload(w:str,request:Request,files:list[UploadFile]=File(...),role:Literal['bid','knowledge','addendum']=Form('bid'),ocr:bool=Form(True),tables:bool=Form(True),actor:Actor=Depends(ws_analyst)):
    with DB.tx() as c: DB.workspace(c,w)
    cl=request.headers.get('content-length')
    if cl and cl.isdigit() and int(cl)>MAX_UPLOAD+2*1024**2:
        raise HTTPException(413,'Request exceeds upload size limit')
    if len(files)>100: raise HTTPException(413,'Maximum 100 uploads')
    results=[]; total=0
    for f in files:
        name=(f.filename or 'unnamed').replace('\\','/').split('/')[-1]
        try:
            data=await f.read(MAX_UPLOAD+1); total+=len(data)
            if total>MAX_UPLOAD: raise HTTPException(413,'Request exceeds 100 MiB; prior results may already be saved')
            if len(data)>MAX_UPLOAD: raise HTTPException(413,'Upload limit exceeded')
            try: members=await run_in_threadpool(unpack,name,data)
            except Exception as e:
                DB.log_security(w,'upload_rejected',{'name':name,'reason':str(e)[:200]},actor=actor.user_id,actor_role=actor.role)
                results.append({'name':name,'status':'error','detail':str(e)[:500]}); continue
            for n,b in members: results.append(await run_in_threadpool(ingest_one,w,n,b,role,ocr,tables,actor))
        finally: await f.close()
    return {'results':results}
@api.get('/workspaces/{w}/documents')
def documents(w:str,actor:Actor=Depends(ws_viewer)):
    with DB.tx() as c: return DB.list(c,w,'document')

def editable_document(c,w,d,expected_revision):
    doc=DB.get(c,w,'document',d)
    if doc['role']=='knowledge': raise Conflict('Manage knowledge files in Knowledge')
    if doc.get('revision',1)!=expected_revision: raise Conflict('Document changed. Refresh the page and try again.')
    return doc

@api.patch('/workspaces/{w}/documents/{d}',summary='Edit a bid or addendum filename and role')
def update_document(w:str,d:str,v:DocumentUpdate,actor:Actor=Depends(ws_analyst)):
    with acquired_model(),DB.tx() as c:
        doc=editable_document(c,w,d,v.expected_revision)
        if Path(v.name).suffix.lower()!=Path(doc['name']).suffix.lower(): raise HTTPException(422,'Keep the original file extension')
        if doc['name']==v.name and doc['role']==v.role: return doc
        if v.role!=doc['role']:
            if not doc['active']: raise Conflict('Only active documents can change role')
            if any(other['role']==v.role and other['sha256']==doc['sha256'] for other in DB.list(c,w,'document')):
                raise Conflict('This file already exists in the selected role')
        updated=DB.put(c,w,'document',{**doc,'name':v.name,'role':v.role,'revision':v.expected_revision+1},d)
        invalidate(c,w,'document_updated')
        DB.log(c,w,'document_updated',{'before':doc,'after':updated},actor=actor.user_id,actor_role=actor.role)
        return updated

def remove_document_records(c,w,d):
    requirements=DB.list(c,w,'requirement')
    def remaining(citations): return [e for e in citations if e['document_id']!=d]
    removed={r['id'] for r in requirements if (r['document_id']==d or any(e['document_id']==d for e in r['evidence'])) and not remaining(r['evidence'])}
    revised=set()
    for r in requirements:
        if r['id'] in removed:
            DB.delete(c,w,'requirement',r['id'])
            continue
        changes={}
        citations=remaining(r['evidence'])
        if citations!=r['evidence']:
            changes.update(evidence=citations,compliance_explanation=None)
            if r['document_id']==d:
                changes.update(document_id=citations[0]['document_id'],run_id=None)
        if (historical:=remaining(r.get('superseded_evidence',[])))!=r.get('superseded_evidence',[]):
            changes['superseded_evidence']=historical
        for key in ('consolidated_into','equivalent_to','possible_duplicate_of','possible_conflict_with','upgrade_of'):
            if r.get(key) in removed: changes[key]=None
        if changes:
            DB.put(c,w,'requirement',{**r,**changes,'revision':r['revision']+1},r['id'])
            revised.add(r['id'])
    for issue in DB.list(c,w,'issue'):
        if removed.intersection(issue['requirement_ids']) or remaining(issue['evidence'])!=issue['evidence']:
            DB.delete(c,w,'issue',issue['id'])
    retained_drafts=set()
    for draft_ in DB.list(c,w,'draft'):
        if draft_['requirement_id'] in removed:
            DB.delete(c,w,'draft',draft_['id'])
            continue
        retained_drafts.add(draft_['id'])
        if draft_['requirement_id'] in revised:
            DB.put(c,w,'draft',{**draft_,'review':'pending','stale':True,'revision':draft_['revision']+1,'invalidated_by':'document_deleted'},draft_['id'])
    for kind in ('task','clarification'):
        for item in DB.list(c,w,kind):
            if item.get('requirement_id') in removed: DB.put(c,w,kind,{**item,'requirement_id':None},item['id'])
    for item in DB.list(c,w,'addendum'):
        kept_draft_ids=[i for i in item['affected_draft_ids'] if i in retained_drafts]
        if d in (item['old_document_id'],item['new_document_id']):
            DB.delete(c,w,'addendum',item['id'])
        elif removed.intersection(item['affected_requirement_ids']) or kept_draft_ids!=item['affected_draft_ids']:
            changes={'affected_requirement_ids':[r for r in item['affected_requirement_ids'] if r not in removed],
                     'affected_draft_ids':kept_draft_ids}
            DB.put(c,w,'addendum',{**item,**changes},item['id'])
    for doc in DB.list(c,w,'document'):
        if doc.get('superseded_by')==d:
            DB.put(c,w,'document',{**doc,'superseded_by':None,'revision':doc.get('revision',1)+1},doc['id'])
    return len(removed)

@api.delete('/workspaces/{w}/documents/{d}',summary='Delete a bid or addendum and its source records')
def delete_document(w:str,d:str,expected_revision:int=Query(...,ge=1),actor:Actor=Depends(ws_analyst)):
    with acquired_model():
        with DB.tx() as c:
            doc=editable_document(c,w,d,expected_revision)
            count=remove_document_records(c,w,d)
            DB.delete_document_source(c,w,doc)
            invalidate(c,w,'document_deleted')
            DB.log(c,w,'document_deleted',{'document_id':d,'name':doc['name'],'removed_requirements':count},actor=actor.user_id,actor_role=actor.role)
        DB.clean_deleted_blobs()
    return {'document_id':d,'removed_requirements':count}

@api.get('/workspaces/{w}/documents/{d}/original')
def original(w:str,d:str,actor:Actor=Depends(ws_viewer)):
    with DB.tx() as c:
        doc=DB.get(c,w,'document',d); DB.log(c,w,'original_downloaded',{'document_id':d},actor=actor.user_id,actor_role=actor.role); return FileResponse(DB.blob(doc['sha256']),filename=Path(doc['name']).name,media_type='application/octet-stream',headers={'X-Content-Type-Options':'nosniff'})
@api.get('/workspaces/{w}/documents/{d}/blocks')
def blocks(w:str,d:str,offset:int=Query(0,ge=0),limit:int=Query(100,ge=1,le=500),actor:Actor=Depends(ws_viewer)):
    with DB.tx() as c:
        doc=DB.get(c,w,'document',d)
        rows=document_blocks(DB,c,w,doc)
        return {'total':len(rows),'items':[{k:v for k,v in b.items() if k!='embedding'} for b in rows[offset:offset+limit]]}

@api.post('/workspaces/{w}/documents/{d}/reparse')
def reparse(w:str,d:str,v:ParseRequest,actor:Actor=Depends(ws_analyst)):
    with acquired_model():
        with DB.tx() as c:
            doc=DB.get(c,w,'document',d)
            if not doc['active'] or doc['role']=='knowledge': raise Conflict('Refresh parsing for active bid and addendum files only')
        try: parsed=parse(doc['name'],DB.blob(doc['sha256']).read_bytes(),ocr=v.ocr,tables=v.tables)
        except ValueError as error: raise HTTPException(422,str(error)) from error
        if not parsed.blocks: raise HTTPException(422,'No readable blocks in the refreshed parse. '+'. '.join(parsed.warnings)[:600])
        with DB.tx() as c:
            current=DB.get(c,w,'document',d)
            if not current['active']: raise Conflict('Document was superseded during parsing')
            if current.get('parser_version')==PARSER_VERSION and [(b.locator,b.text,b.context,b.kind,b.method,b.meta) for b in parsed.blocks]==[(b['locator'],b['text'],b['context'],b['kind'],b['method'],b['meta']) for b in document_blocks(DB,c,w,current)]:
                return current
            revision=current.get('source_revision',1)+1
            for b in parsed.blocks: DB.put(c,w,'block',{**asdict(b),'document_id':d,'source_revision':revision})
            methods=sorted({b.method for b in parsed.blocks})
            confs=[b.meta['ocr_confidence'] for b in parsed.blocks if isinstance(b.meta.get('ocr_confidence'),(int,float))]
            doc=DB.put(c,w,'document',{**current,'source_revision':revision,'revision':current.get('revision',1)+1,'parser_version':PARSER_VERSION,'block_count':len(parsed.blocks),
                       'file_type':Path(current['name']).suffix.lower(),'mime_type':parsed.mime_type,'extraction_methods':methods,
                       'ocr_confidence':round(sum(confs)/len(confs),1) if confs else None,
                       'parse_status':'review_required' if parsed.warnings else 'parsed','warnings':parsed.warnings,'extraction_status':'not_started'},d)
            invalidate(c,w,'source_reparsed')
            DB.log(c,w,'document_reparsed',{'document_id':d,'source_revision':revision,'block_count':len(parsed.blocks)},actor=actor.user_id,actor_role=actor.role)
            return doc
@api.get('/workspaces/{w}/evidence/{b}')
def evidence(w:str,b:str,actor:Actor=Depends(ws_viewer)):
    with DB.tx() as c:
        x=DB.get(c,w,'block',b)
        DB.get(c,w,'document',x['document_id'])
        x.pop('embedding',None); return x

# Serialize all model work in the single-worker local application.
LOCK=threading.Lock()
@contextmanager
def model_session(*,embedding_only=False):
    with acquired_model():
        m=model_config.open_model(DB,Ollama,embedding_only=embedding_only)
        try: yield m
        finally: m.close()

def finish_extraction(w,run,parts,model):
    try: return execute(DB,w,run,parts,model)
    finally:
        try: model.close()
        finally: LOCK.release()

@api.post('/workspaces/{w}/documents/{d}/extract',responses={202:{'description':'Extraction queued with persisted run ID'}})
def extract(w:str,d:str,v:ExtractRequest,actor:Actor=Depends(ws_analyst)):
    if not LOCK.acquire(blocking=False): raise Conflict('Another model operation is running; retry after completion')
    m=None
    try:
        m=model_config.open_model(DB,Ollama); run,parts=prepare(DB,w,d,m,v.second_pass,invalidate)
    except BaseException as err:
        if isinstance(err,ModelError):
            model_config.record_inference(DB,ok=False,model=getattr(m,'model',model_config.selected(DB)),error=str(err),error_code=err.code)
        try:
            if m: m.close()
        finally: LOCK.release()
        raise
    if parts is None:
        try: return public_run(run)
        finally:
            try: m.close()
            finally: LOCK.release()
    if v.background:
        response=JSONResponse(status_code=202,content=public_run(run))
        try: threading.Thread(target=finish_extraction,args=(w,run,parts,m),name=f"extraction-{run['id'][:8]}",daemon=True).start()
        except RuntimeError:
            try: m.close()
            finally: LOCK.release()
            raise ModelError('Could not start the extraction worker; retry to resume the queued run','worker_start_failed')
        return response
    return finish_extraction(w,run,parts,m)
@api.get('/workspaces/{w}/runs')
def runs(w:str,actor:Actor=Depends(ws_viewer)):
    with DB.tx() as c: return [public_run(run) for run in DB.list(c,w,'run')]
@api.get('/workspaces/{w}/runs/{r}/coverage')
def run_coverage(w:str,r:str,offset:int=Query(0,ge=0),limit:int=Query(100,ge=1,le=500),actor:Actor=Depends(ws_viewer)):
    with DB.tx() as c:
        run=DB.get(c,w,'run',r); rows=source_coverage(DB,c,w,run)
        return {'total':len(rows),'items':rows[offset:offset+limit]}
@api.post('/workspaces/{w}/issues/analyze')
def analyze_issues(w:str,v:IssueRequest,actor:Actor=Depends(ws_analyst)):
    # Explicit bounded cross-check, not a claim of exhaustive cross-document analysis.
    import json
    with model_session() as m:
        with DB.tx() as c:
            reqs=[DB.get(c,w,'requirement',r) for r in dict.fromkeys(v.requirement_ids)]
            if len(reqs)<2 or any(not r['active'] or r['review']=='rejected' for r in reqs): raise Conflict('Select at least two active non-rejected requirements')
            ix={e['block_id']:DB.get(c,w,'block',e['block_id']) for r in reqs for e in r['evidence']}
        payload={'requirements':[{'id':r['id'],'statement':r['statement'],'type':r['type'],'evidence':r['evidence']} for r in reqs],'source_blocks':[source(b) for b in ix.values()]}
        if len(json.dumps(payload,ensure_ascii=False))>24000: raise HTTPException(422,'Selected evidence exceeds context budget; analyze smaller groups')
        identity=m.identity(); result=m.generate(IssueList,'Compare selected requirements against source evidence. Flag contradictions, inconsistent deadlines or quantities, ambiguities, missing prerequisites, and propose clarification questions. Do not resolve contradictions or claim missing information across documents not supplied. Include affected requirement IDs and exact evidence quotes.',payload)
        out=[]; rejected=0; ids={r['id'] for r in reqs}
        with DB.tx() as c:
            if any(DB.get(c,w,'requirement',r['id'])['revision']!=r['revision'] for r in reqs): raise Conflict('Requirements changed during analysis')
            for item in result.issues:
                if contains_secret_leak(item.description+' '+item.question,(TOKEN,)):
                    rejected+=1; continue
                ev=checked(item.evidence,ix)
                if not ev or not set(item.requirement_ids)<=ids: rejected+=1; continue
                out.append(DB.put(c,w,'issue',{**item.model_dump(exclude={'evidence'}),'evidence':ev,'review':'pending','requirement_revisions':{r['id']:r['revision'] for r in reqs if r['id'] in item.requirement_ids},'model':m.model,'model_digest':identity.get(m.model),'prompt_version':PROMPT_VERSION}))
            invalidate(c,w,'issue_analysis'); DB.log(c,w,'issues_analyzed',{'issues':out,'rejected':rejected,'scope':list(ids)},actor=actor.user_id,actor_role=actor.role)
        return {'issues':out,'rejected':rejected,'scope':'selected_requirements_only'}
@api.get('/workspaces/{w}/issues')
def issue_list(w:str,actor:Actor=Depends(ws_viewer)):
    with DB.tx() as c: return DB.list(c,w,'issue')
@api.post('/workspaces/{w}/issues/{i}/review')
def issue_review(w:str,i:str,decision:Literal['confirmed','dismissed'],rationale:str=Query(...,min_length=1),actor:Actor=Depends(ws_reviewer)):
    with DB.tx() as c:
        old=DB.get(c,w,'issue',i); x=DB.put(c,w,'issue',{**old,'review':decision,'review_rationale':rationale},i); invalidate(c,w,'issue_reviewed'); DB.log(c,w,'issue_reviewed',x,actor=actor.user_id,actor_role=actor.role); return x
@api.get('/workspaces/{w}/requirements')
def requirements(w:str,actor:Actor=Depends(ws_viewer)):
    with DB.tx() as c:
        rows=DB.list(c,w,'requirement')
        doc_names={d['id']:d['name'] for d in DB.list(c,w,'document')}
    out=[]
    for idx,row in enumerate(historical_duplicate_flags(rows),1):
        orig=row.get('original_requirement') or row['statement']
        m_status=row.get('mandatory_status') or detailed_modality(orig,row['type'],row['mandatory'])
        structured=(
            {k:row[k] for k in ('responsible_party','quantity','unit','threshold','comparison_operator','currency','deadline','conditions','exceptions','dependencies','source_locator') if k in row}
            if 'source_locator' in row
            else extract_structured_attributes(orig,row.get('evidence',[]),row.get('source_context',''),row.get('source_actor',''))
        )
        out.append({
            **row,
            'requirement_code':row.get('requirement_code') or f'REQ-{idx:03d}',
            'original_requirement':orig,
            'source_document':doc_names.get(row.get('document_id'),row.get('document_id','')),
            'mandatory_status':m_status,
            **structured,
            'normalized_requirement':row.get('normalized_requirement') or row.get('checklist_text') or row['statement'],
            'normalization_status':('normalized' if row.get('normalized_requirement') or row.get('checklist_text') else 'source_text'),
            'contextual_interpretation':row.get('contextual_interpretation') or {'section':row.get('source_context','')},
            'checklist_status':checklist_status(row),
        })
    return out
@api.post('/workspaces/{w}/requirements')
def manual_requirement(w:str,v:ManualRequirement,actor:Actor=Depends(ws_analyst)):
    with DB.tx() as c:
        ix={e.block_id:DB.get(c,w,'block',e.block_id) for e in v.evidence}
        citations=checked(v.evidence,ix)
        if not citations: raise HTTPException(422,'Evidence quote does not match original block')
        ids={e['document_id'] for e in citations}
        if len(ids)!=1: raise HTTPException(422,'Create one source document requirement at a time')
        doc=DB.get(c,w,'document',next(iter(ids)))
        if not doc['active'] or doc['role']=='knowledge': raise Conflict('Use active bid evidence')
        m_status=detailed_modality(v.statement,v.type,v.mandatory)
        structured=extract_structured_attributes(v.statement,citations,ix[citations[0]['block_id']].get('context',''))
        r=DB.put(c,w,'requirement',{**v.model_dump(exclude={'evidence'}),'original_requirement':v.statement,'mandatory_status':m_status,**structured,'document_id':doc['id'],'evidence':citations,'active':True,'revision':1,'review':'pending','disposition':'pending_review','owner':'','response':'','uncertainty':'human_authored_review_required','model':None})
        invalidate(c,w,'manual_requirement'); DB.log(c,w,'manual_requirement_created',r,actor=actor.user_id,actor_role=actor.role); return r
@api.patch('/workspaces/{w}/requirements/{r}')
def review(w:str,r:str,v:Review,actor:Actor=Depends(ws_reviewer)):
    with DB.tx() as c:
        old=DB.get(c,w,'requirement',r)
        if old['revision']!=v.expected_revision: raise Conflict('Record changed; reload')
        if not old['active']: raise Conflict('Superseded requirement')
        changes=v.model_dump(exclude_none=True,exclude={'expected_revision'})
        changes.setdefault('original_requirement',old.get('original_requirement') or old['statement'])
        if 'mandatory_status' in changes and 'mandatory' not in changes:
            ms=changes['mandatory_status']
            changes['mandatory']='yes' if ms in ('mandatory','conditional') else 'no' if ms in ('optional','recommended','preferred','desirable') else 'unknown'
        elif 'mandatory' in changes and 'mandatory_status' not in changes:
            changes['mandatory_status']={'yes':'mandatory','no':'optional','unknown':'unclear'}[changes['mandatory']]
        if 'normalized_requirement' in changes:
            cleaned=norm(changes['normalized_requirement'])
            changes['normalized_requirement']=cleaned
            changes['checklist_text']=cleaned
            changes['human_edited_normalized']=True
        elif any(value in changes and changes[value]!=old.get(value) for value in ('statement','type','mandatory')):
            changes['checklist_text']=None
            changes['normalized_requirement']=None
            changes['contextual_interpretation']={k:val for k,val in old.get('contextual_interpretation',{}).items() if k!='note'}
        if any(value in changes and changes[value]!=old.get(value) for value in ('statement','normalized_requirement','type','mandatory','category')):
            changes['compliance_explanation']=None
        if changes.get('statement',old['statement'])!=old['statement']: changes['human_edited_statement']=True
        if v.review=='accepted' and v.disposition=='compliant' and not v.response.strip(): raise HTTPException(422,'Compliant requires human-reviewed response')
        new=DB.put(c,w,'requirement',{**old,**changes,'revision':old['revision']+1,'reviewed_at':now(),'reviewed_by':actor.user_id},r)
        invalidate_drafts(c,w,'requirement_edited',requirement=r); invalidate(c,w,'requirement_edited'); DB.log(c,w,'requirement_reviewed',{'before':old,'after':new},actor=actor.user_id,actor_role=actor.role); return new

@api.post('/workspaces/{w}/requirements/{r}/explain',summary='Generate a source-checked plain-language explanation')
def explain(w:str,r:str,actor:Actor=Depends(ws_analyst)):
    with model_session() as model:
        with DB.tx() as c:
            requirement=DB.get(c,w,'requirement',r)
            if not requirement['active'] or requirement['review']=='rejected': raise Conflict('Choose an active, non-rejected requirement')
        explanation=explain_requirement(model,requirement)
        if contains_secret_leak(explanation.get('text','')+' '+explanation.get('note',''),(TOKEN,)):
            raise ModelError('Model output failed security check','security_rejected')
        with DB.tx() as c:
            if DB.get(c,w,'requirement',r)!=requirement: raise Conflict('Requirement changed during generation. Refresh and try again.')
            DB.put(c,w,'requirement',{**requirement,'compliance_explanation':explanation},r)
            DB.log(c,w,'requirement_explained',{'requirement_id':r,'model':model.model,'prompt_version':PROMPT_VERSION},actor=actor.user_id,actor_role=actor.role)
        return explanation

@api.post('/workspaces/{w}/documents/{d}/knowledge-approval')
def knowledge_approval(w:str,d:str,v:KnowledgeApproval,actor:Actor=Depends(ws_reviewer)):
    if v.expires_at and v.expires_at.tzinfo is None: raise HTTPException(422,'Expiry must include timezone')
    if v.approved and v.expires_at and v.expires_at<=datetime.now(timezone.utc): raise HTTPException(422,'Cannot approve expired knowledge')
    with DB.tx() as c:
        doc=DB.get(c,w,'document',d)
        if doc['role']!='knowledge' or not doc['active'] or not doc['block_count']: raise Conflict('Not an active readable knowledge document')
        doc=DB.put(c,w,'document',{**doc,**v.model_dump(mode='json'),'approved_at':now()},d)
        invalidate_drafts(c,w,'knowledge_changed',document=d); invalidate(c,w,'knowledge_changed'); DB.log(c,w,'knowledge_reviewed',doc,actor=actor.user_id,actor_role=actor.role); return doc

def eligible(doc):
    return doc['role']=='knowledge' and doc['active'] and doc['approved'] and (not doc.get('expires_at') or datetime.fromisoformat(doc['expires_at'].replace('Z','+00:00'))>datetime.now(timezone.utc))
def knowledge_blocks(c,w):
    ids={d['id'] for d in DB.list(c,w,'document') if eligible(d)}; return [b for b in DB.list(c,w,'block') if b['document_id'] in ids]
@api.post('/workspaces/{w}/knowledge/index')
def index(w:str,actor:Actor=Depends(ws_analyst)):
    with model_session(embedding_only=True) as m:
        digest=m.identity().get(m.embedding)
        if not digest: raise ModelError('Activate an installed embedding model in AI Configuration','model_missing')
        with DB.tx() as c: bs=[b for b in knowledge_blocks(c,w) if not b.get('embedding') or b.get('embedding_model')!=m.embedding or b.get('embedding_digest')!=digest]
        done=0
        for n in range(0,len(bs),16):
            group=bs[n:n+16]; vectors=m.embed([b['context']+'\n'+b['text'] for b in group])
            with DB.tx() as c:
                for b,vec in zip(group,vectors):
                    if eligible(DB.get(c,w,'document',b['document_id'])):
                        DB.put(c,w,'block',{**b,'embedding':vec,'embedding_model':m.embedding,'embedding_digest':digest},b['id']); done+=1
        with DB.tx() as c: DB.log(c,w,'knowledge_indexed',{'count':done,'model':m.embedding,'digest':digest},actor=actor.user_id,actor_role=actor.role)
        return {'indexed':done}
@api.post('/workspaces/{w}/knowledge/search')
def search(w:str,v:QueryRequest,actor:Actor=Depends(ws_viewer)):
    with model_session(embedding_only=True) as m:
        with DB.tx() as c: bs=knowledge_blocks(c,w)
        hits,mode=retrieve(m,v.query,bs,v.k)
        with DB.tx() as c:
            ids={d['id'] for d in DB.list(c,w,'document') if eligible(d)}; hits=[h for h in hits if h['document_id'] in ids]; DB.log(c,w,'knowledge_search',{'query':v.query,'mode':mode,'block_ids':[h['id'] for h in hits]},actor=actor.user_id,actor_role=actor.role)
        return {'mode':mode,'items':hits}
@api.post('/workspaces/{w}/requirements/{r}/draft')
def generate_draft(w:str,r:str,actor:Actor=Depends(ws_analyst)):
    with model_session() as m:
        with DB.tx() as c:
            req=DB.get(c,w,'requirement',r)
            if not req['active'] or req['review']!='accepted': raise Conflict('Accept requirement extraction before drafting')
            bs=knowledge_blocks(c,w)
        statement=req.get('normalized_requirement') or req['statement']
        hits,mode=retrieve(getattr(m,'local',m),statement,bs,8)
        identity=m.identity() if hits else {}
        output=draft(m,statement,hits)
        if any(contains_secret_leak(claim.get('text',''),(TOKEN,)) for claim in output.get('claims',[])):
            raise ModelError('Generated draft failed security check','security_rejected')
        with DB.tx() as c:
            current=DB.get(c,w,'requirement',r)
            if current['revision']!=req['revision'] or not current['active']: raise Conflict('Requirement changed during generation')
            if any(not eligible(DB.get(c,w,'document',b['document_id'])) for b in hits): raise Conflict('Knowledge eligibility changed')
            record=DB.put(c,w,'draft',{**output,'requirement_id':r,'requirement_revision':req['revision'],'retrieval_mode':mode,'retrieved_block_ids':[b['id'] for b in hits],'model_digest':identity.get(m.model),'revision':1,'stale':False,'response':'\n'.join(x['text'] for x in output['claims'])})
            invalidate(c,w,'draft_generated'); DB.log(c,w,'draft_generated',record,actor=actor.user_id,actor_role=actor.role); return record
@api.get('/workspaces/{w}/drafts')
def drafts(w:str,actor:Actor=Depends(ws_viewer)):
    with DB.tx() as c: return DB.list(c,w,'draft')
@api.patch('/workspaces/{w}/drafts/{d}')
def review_draft(w:str,d:str,v:DraftReview,actor:Actor=Depends(ws_reviewer)):
    with DB.tx() as c:
        old=DB.get(c,w,'draft',d)
        if old['revision']!=v.expected_revision or old['stale']: raise Conflict('Draft changed or stale; regenerate')
        if v.review=='accepted' and (not v.response.strip() or not old['claims']): raise Conflict('Cannot accept empty/unsupported AI draft; use manual requirement response')
        if v.review=='accepted' and any(not eligible(DB.get(c,w,'document',e['document_id'])) for claim in old['claims'] for e in claim['evidence']): raise Conflict('Evidence expired or revoked')
        new=DB.put(c,w,'draft',{**old,**v.model_dump(exclude={'expected_revision'}),'revision':old['revision']+1,'human_edited':v.response!=old['response'],'reviewed_at':now()},d)
        invalidate(c,w,'draft_reviewed'); DB.log(c,w,'draft_reviewed',{'before':old,'after':new},actor=actor.user_id,actor_role=actor.role); return new

@api.post('/workspaces/{w}/documents/{d}/supersede')
def supersede(w:str,d:str,v:Supersede,actor:Actor=Depends(ws_reviewer)):
    with DB.tx() as c:
        old=DB.get(c,w,'document',d); new=DB.get(c,w,'document',v.replacement_document_id)
        if d==new['id'] or not old['active'] or not new['active'] or old['role']=='knowledge' or new['role']=='knowledge': raise Conflict('Use distinct active bid documents; supplemental addenda must not supersede entire source')
        if new['extraction_status']!='complete': raise Conflict('Extract and review replacement before superseding')
        rows=DB.list(c,w,'requirement')
        replacement=[r for r in rows if r['active'] and (r['document_id']==new['id'] or
                     any(e['document_id']==new['id'] for e in r['evidence']))]
        if not replacement or any(r['review']=='pending' for r in replacement): raise Conflict('Review all replacement requirements first')
        compared=any(a['old_document_id']==d and a['new_document_id']==new['id'] and a['status']=='reviewed' for a in DB.list(c,w,'addendum'))
        if not compared: raise Conflict('Compare and acknowledge version impact first')
        for r in rows:
            if not r['active']: continue
            retired=[e for e in r['evidence'] if e['document_id']==d]
            if r['document_id']!=d and not retired: continue
            remaining=[e for e in r['evidence'] if e['document_id']!=d]
            updates={'active':False} if not remaining else {
                'document_id':remaining[0]['document_id'],'evidence':remaining,
                'compliance_explanation':None,
                'superseded_evidence':[*r.get('superseded_evidence',[]),*retired]}
            DB.put(c,w,'requirement',{**r,**updates,'revision':r['revision']+1},r['id'])
            invalidate_drafts(c,w,'source_superseded',requirement=r['id'])
        old=DB.put(c,w,'document',{**old,'active':False,'superseded_by':new['id'],'supersession_rationale':v.rationale,'revision':old.get('revision',1)+1},d)
        invalidate(c,w,'source_superseded'); DB.log(c,w,'source_superseded',old,actor=actor.user_id,actor_role=actor.role); return old
@api.post('/workspaces/{w}/addenda/compare')
def addendum(w:str,v:Addendum,actor:Actor=Depends(ws_analyst)):
    with DB.tx() as c:
        a=DB.get(c,w,'document',v.old_document_id); b=DB.get(c,w,'document',v.new_document_id)
        if a['id']==b['id'] or a['role']=='knowledge' or b['role']=='knowledge': raise Conflict('Compare distinct bid/addendum documents')
        old=document_blocks(DB,c,w,a); new=document_blocks(DB,c,w,b)
        matcher=difflib.SequenceMatcher(a=[norm(x['text']) for x in old],b=[norm(x['text']) for x in new],autojunk=True)
        changes=[{'type':tag,'old_block_ids':[x['id'] for x in old[i:j]],'new_block_ids':[x['id'] for x in new[k:l]]} for tag,i,j,k,l in matcher.get_opcodes() if tag!='equal']
        changed={x for ch in changes for x in ch['old_block_ids']}; impacted=[r['id'] for r in DB.list(c,w,'requirement') if any(e['block_id'] in changed for e in r['evidence'])]
        tasks=[t['id'] for t in DB.list(c,w,'task') if t.get('requirement_id') in impacted]; drafts_=[d['id'] for d in DB.list(c,w,'draft') if d['requirement_id'] in impacted]
        record=DB.put(c,w,'addendum',{**v.model_dump(),'changes':changes,'affected_requirement_ids':impacted,'affected_task_ids':tasks,'affected_draft_ids':drafts_,'status':'manual_review_required','pricing_impact':'manual_review_required'})
        invalidate(c,w,'addendum_comparison'); DB.log(c,w,'addendum_compared',record,actor=actor.user_id,actor_role=actor.role); return record

@api.post('/workspaces/{w}/addenda/{comparison}/acknowledge')
def acknowledge(w:str,comparison:str,rationale:str=Query(...,min_length=1),actor:Actor=Depends(ws_reviewer)):
    with DB.tx() as c:
        a=DB.get(c,w,'addendum',comparison); a=DB.put(c,w,'addendum',{**a,'status':'reviewed','review_rationale':rationale},comparison); invalidate(c,w,'addendum_reviewed'); DB.log(c,w,'addendum_reviewed',a,actor=actor.user_id,actor_role=actor.role); return a

@api.get('/workspaces/{w}/work/{kind}')
def work_list(w:str,kind:Literal['task','clarification'],actor:Actor=Depends(ws_viewer)):
    with DB.tx() as c: return DB.list(c,w,kind)
@api.post('/workspaces/{w}/work/{kind}')
def work_create(w:str,kind:Literal['task','clarification'],v:WorkItem,actor:Actor=Depends(ws_analyst)):
    with DB.tx() as c:
        if v.requirement_id: DB.get(c,w,'requirement',v.requirement_id)
        x=DB.put(c,w,kind,v.model_dump()); invalidate(c,w,'work_changed'); DB.log(c,w,kind+'_created',x,actor=actor.user_id,actor_role=actor.role); return x
@api.patch('/workspaces/{w}/work/{kind}/{i}')
def work_edit(w:str,kind:Literal['task','clarification'],i:str,v:WorkItem,actor:Actor=Depends(ws_analyst)):
    with DB.tx() as c:
        old=DB.get(c,w,kind,i)
        if v.requirement_id: DB.get(c,w,'requirement',v.requirement_id)
        x=DB.put(c,w,kind,v.model_dump(),i); invalidate(c,w,'work_changed'); DB.log(c,w,kind+'_edited',{'before':old,'after':x},actor=actor.user_id,actor_role=actor.role); return x

def validate(c,w,approvals=True):
    docs=DB.list(c,w,'document'); reqs=[r for r in DB.list(c,w,'requirement') if r['active']]; issues=[]
    def issue(code,status,detail): issues.append({'code':code,'status':status,'detail':detail})
    bid=[d for d in docs if d['active'] and d['role']!='knowledge']
    if not bid or not reqs: issue('NO_REQUIREMENTS','fail','No extracted bid requirements')
    for d in bid:
        if d['extraction_status']!='complete': issue('EXTRACTION_INCOMPLETE','fail',d['name'])
        if d['warnings']: issue('PARSER_WARNINGS','manual_review',d['name'])
    for r in reqs:
        if r['review']=='pending': issue('PENDING_REQUIREMENT','fail',r['id'])
        contextual=r['type'] in ('objective','assumption','risk') or ('source_segment' in r and r['type'] in NON_OBLIGATIONS)
        if r['review']=='accepted' and not contextual and r['mandatory'] in ('yes','unknown') and (r['disposition'] not in ('compliant','not_applicable') or not r['response'].strip()): issue('UNRESOLVED_REQUIREMENT','fail',r['id'])
        if r['review']=='accepted' and r['type'] in ('deadline','contract','pricing','submission','form'): issue('SPECIALIST_REVIEW','manual_review',r['id'])
    for k in ('task','clarification'):
        for t in DB.list(c,w,k):
            if t['status']!='closed': issue('OPEN_'+k.upper(),'fail',t['id'])
    for i in DB.list(c,w,'issue'):
        if i['review']=='pending': issue('AI_ISSUE_UNREVIEWED','fail',i['id'])
        if i['review']=='confirmed': issue('CONFIRMED_ISSUE','manual_review',i['id'])
    for a in DB.list(c,w,'addendum'):
        if a['status']!='reviewed': issue('ADDENDUM_UNREVIEWED','fail',a['id'])
    for d in DB.list(c,w,'draft'):
        if d['review']=='accepted' and any(not eligible(DB.get(c,w,'document',e['document_id'])) for claim in d['claims'] for e in claim['evidence']): issue('EXPIRED_EVIDENCE','fail',d['id'])
    issue('FORMAT_AND_CROSS_DOCUMENT_CHECKS','manual_review','Template, signature, deadline, pricing and semantic consistency require human verification in this pilot')
    if approvals:
        ok={a['role'] for a in DB.list(c,w,'approval') if a['current'] and a['decision']=='approved'}
        for role in ('SME','finance','legal','security','executive'):
            if role not in ok: issue('MISSING_APPROVAL','fail',role)
    return {'checks':issues,'blocking_count':sum(i['status']=='fail' for i in issues),'manual_review_count':sum(i['status']=='manual_review' for i in issues),'production_release_supported':False}
@api.get('/workspaces/{w}/validation')
def validation(w:str,actor:Actor=Depends(ws_viewer)):
    with DB.tx() as c: return validate(c,w)
@api.post('/workspaces/{w}/approvals')
def approval(w:str,v:Approval,actor:Actor=Depends(ws_reviewer)):
    with DB.tx() as c:
        if v.decision=='approved' and validate(c,w,False)['blocking_count']: raise Conflict('Resolve blocking issues first')
        for a in DB.list(c,w,'approval'):
            if a['role']==v.role and a['current']: DB.put(c,w,'approval',{**a,'current':False},a['id'])
        a=DB.put(c,w,'approval',{**v.model_dump(),'current':True,'pilot_only':True}); DB.log(c,w,'approval_recorded',a,actor=actor.user_id,actor_role=actor.role); return a
@api.get('/workspaces/{w}/approvals')
def approvals(w:str,actor:Actor=Depends(ws_viewer)):
    with DB.tx() as c: return DB.list(c,w,'approval')
@api.post('/workspaces/{w}/submissions')
def submission(w:str,v:Submission,actor:Actor=Depends(ws_reviewer)):
    if v.submitted_at.tzinfo is None: raise HTTPException(422,'Submission time requires timezone')
    with DB.tx() as c:
        # External submission receipt only; this endpoint cannot send or authorize an offer.
        x=DB.put(c,w,'submission',{**v.model_dump(mode='json'),'externally_submitted':True,'pilot_only':True}); DB.log(c,w,'external_submission_recorded',x,actor=actor.user_id,actor_role=actor.role); return x
@api.post('/workspaces/{w}/outcomes')
def outcome(w:str,v:Outcome,actor:Actor=Depends(ws_reviewer)):
    with DB.tx() as c:
        x=DB.put(c,w,'outcome',v.model_dump()); DB.log(c,w,'outcome_recorded',x,actor=actor.user_id,actor_role=actor.role); return x
@api.get('/workspaces/{w}/history/{kind}')
def history(w:str,kind:Literal['submission','outcome','addendum'],actor:Actor=Depends(ws_viewer)):
    with DB.tx() as c: return DB.list(c,w,kind)
@api.get('/workspaces/{w}/audit')
def audit(w:str,actor:Actor=Depends(ws_viewer)):
    with DB.tx() as c: return DB.audit(c,w)

def safe_cell(value):
    value=str(value or '')
    # No spreadsheet formula injection. Excel cell limits explicit.
    if value.lstrip().startswith(('=','+','-','@')) or value.startswith(('\t','\r','\n')): value="'"+value
    value=re.sub(r'[\x00-\x08\x0b\x0c\x0e-\x1f]','�',value)
    return value if len(value)<=32767 else value[:32730]+' [TRUNCATED: see JSON export]'
@api.get('/workspaces/{w}/export/{fmt}')
def export(w:str,fmt:Literal['xlsx','docx','pdf','json','zip'],actor:Actor=Depends(ws_viewer)):
    from openpyxl import Workbook
    from docx import Document
    from openpyxl.styles import Font
    import json
    with DB.tx() as c:
        ws=DB.workspace(c,w); reqs=DB.list(c,w,'requirement'); ds=DB.list(c,w,'draft'); docs=DB.list(c,w,'document'); report=validate(c,w); data={'workspace':ws,'documents':docs,'requirements':reqs,'drafts':ds,'validation':report,'tasks':DB.list(c,w,'task'),'clarifications':DB.list(c,w,'clarification'),'approvals':DB.list(c,w,'approval'),'addenda':DB.list(c,w,'addendum'),'issues':DB.list(c,w,'issue'),'submissions':DB.list(c,w,'submission'),'outcomes':DB.list(c,w,'outcome'),'audit':DB.audit(c,w),'runs':DB.list(c,w,'run')}; DB.log(c,w,'pilot_export',{'format':fmt},actor=actor.user_id,actor_role=actor.role)
    names={d['id']:d['name'] for d in docs}
    def cites(es): return '\n'.join(f"{names.get(e['document_id'],e['document_id'])} | {e['locator']} | {e['quote']}" for e in es)
    def xlsx():
        wb=Workbook(); s=wb.active; s.title='Compliance'; cols=['ID','Type','Category','Requirement','Mandatory','Priority','Review','Disposition','Owner','Response','Rationale','Evidence','Active','Mandatory Status','Normalized Requirement','Responsible Party','Deadline']; s.append(cols)
        for r in reqs: s.append([safe_cell(x) for x in [r['id'],r['type'],r['category'],r['statement'],r['mandatory'],r['priority'],r['review'],r['disposition'],r['owner'],r['response'],r['rationale'],cites(r['evidence']),r['active'],r.get('mandatory_status',''),r.get('normalized_requirement') or r.get('checklist_text') or '',r.get('responsible_party') or '',r.get('deadline') or '']])
        s.freeze_panes='A2'; s.auto_filter.ref=s.dimensions
        for cell in s[1]: cell.font=Font(bold=True)
        for col,width in {'A':34,'B':18,'C':18,'D':75,'E':15,'F':15,'G':15,'H':22,'I':20,'J':65,'K':45,'L':95,'M':12,'N':18,'O':65,'P':20,'Q':22}.items(): s.column_dimensions[col].width=width
        s2=wb.create_sheet('Validation'); s2.append(['Code','Status','Detail']);
        for i in report['checks']: s2.append([safe_cell(i[k]) for k in ('code','status','detail')])
        s3=wb.create_sheet('Notice'); s3.append(['PILOT DRAFT — NOT SUBMISSION READY']); out=io.BytesIO(); wb.save(out); return out.getvalue()
    def docx():
        d=Document(); d.add_heading(ws['title'],0); d.add_paragraph('PILOT DRAFT — NOT SUBMISSION READY'); d.add_heading('Compliance and responses',1)
        for r in reqs:
            d.add_heading(r['statement'][:150],2); d.add_paragraph(r['statement']); d.add_paragraph(f"Review: {r['review']} | Disposition: {r['disposition']}"); d.add_paragraph(r['response'] or 'Response pending'); d.add_paragraph(cites(r['evidence']))
            for dr in ds:
                if dr['requirement_id']==r['id']:
                    d.add_paragraph(f"AI draft ({dr['review']}; stale={dr['stale']}): {dr['response']}"); d.add_paragraph('Gaps: '+'; '.join(dr['gaps']))
                    for claim in dr['claims']: d.add_paragraph(claim['text']+'\n'+cites(claim['evidence']))
        out=io.BytesIO(); d.save(out); return out.getvalue()
    def pdf():
        from reportlab.platypus import SimpleDocTemplate, Paragraph, Spacer
        from reportlab.lib.styles import getSampleStyleSheet
        from reportlab.lib.pagesizes import A4
        from reportlab.pdfbase import pdfmetrics
        from reportlab.pdfbase.ttfonts import TTFont
        from xml.sax.saxutils import escape
        out=io.BytesIO(); styles=getSampleStyleSheet()
        font=os.getenv('RFP_PDF_FONT')
        if font:
            pdfmetrics.registerFont(TTFont('PilotFont',font))
            for st in styles.byName.values(): st.fontName='PilotFont'
        def para(t,style='BodyText'):
            return Paragraph(escape(re.sub(r'[\x00-\x08\x0b\x0c\x0e-\x1f]','�',str(t))).replace('\n','<br/>'),styles[style])
        story=[para(ws['title'],'Title'),para('PILOT DRAFT — NOT SUBMISSION READY','Heading2'),para('Compliance summary; verify PDF font coverage and use DOCX/JSON for full evidence.')]
        for r in reqs:
            story.extend([para(r['statement'],'Heading3'),para(f"{r['review']} | {r['disposition']} | Mandatory: {r['mandatory']}"),para(r['response'] or 'Response pending'),para(cites(r['evidence'])),Spacer(1,8)])
        SimpleDocTemplate(out,pagesize=A4).build(story); return out.getvalue()
    j=json.dumps(data,ensure_ascii=False,indent=2).encode()
    if fmt=='json': b=j
    elif fmt=='xlsx': b=xlsx()
    elif fmt=='docx': b=docx()
    elif fmt=='pdf': b=pdf()
    else:
        out=io.BytesIO()
        with zipfile.ZipFile(out,'w',zipfile.ZIP_DEFLATED) as z: z.writestr('compliance.xlsx',xlsx()); z.writestr('responses.docx',docx()); z.writestr('metadata.json',j); z.writestr('compliance.pdf',pdf())
        b=out.getvalue()
    return StreamingResponse(io.BytesIO(b),media_type='application/octet-stream',headers={'Content-Disposition':f'attachment; filename="pilot-{w}.{fmt}"','X-Content-Type-Options':'nosniff'})
app.include_router(api)
