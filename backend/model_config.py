"""Shared generation selection and an independent local knowledge embedding model."""
from datetime import datetime, timezone
import logging
import os
import threading

import httpx

from ai import DEFAULT_EMBEDDING, DEFAULT_MODEL, ModelError, Ollama, require_available_model
from claude import CLAUDE_MODELS, Claude, protect, unprotect
from model_policy import is_retired_model

LOG=logging.getLogger(__name__)
TARGET_ARCHITECTURE = {
    'generation': {
        'target': 'Qwen3-VL-4B-Instruct',
        'configured': DEFAULT_MODEL,
        'match_status': 'compatible_substitution',
        'note': 'Configured local Ollama multimodal VLM (qwen3.5:4b, Q4_K_M, vision+completion+tools+thinking) fulfills generation and vision in place of Qwen3-VL-4B-Instruct, which is not installed in local Ollama.',
    },
    'embedding': {
        'target': 'Qwen3-VL-Embedding-2B',
        'configured': DEFAULT_EMBEDDING,
        'match_status': 'compatible_substitution',
        'note': 'Configured local Ollama embedding model (qwen3-embedding:4b) fulfills dense semantic retrieval in place of Qwen3-VL-Embedding-2B, which is not available in local Ollama.',
    },
    'reranker': {
        'target': 'Qwen3-VL-Reranker-2B',
        'configured': 'hybrid_bm25_cosine_rrf',
        'match_status': 'architectural_difference',
        'note': 'Ollama has no native cross-encoder reranker endpoint for Qwen3-VL-Reranker-2B; retrieval combines BM25 + cosine Reciprocal Rank Fusion and LLM semantic verification.',
    },
}
MODELS={
    'gemma4:12b': {'label':'Gemma 4 12B','weight_gb':8.0,'offload':True},
    'qwen3.5:4b': {'label':'Qwen 3.5 4B','weight_gb':3.3},
    'qwen3:4b': {'label':'Qwen 3 4B','weight_gb':2.5},
}
EMBEDDINGS={
    'qwen3-embedding:0.6b': {'label':'Qwen3 Embedding 0.6B','weight_gb':0.6},
    'qwen3-embedding:4b': {'label':'Qwen3 Embedding 4B','weight_gb':2.5},
}
STATE_LOCK=threading.Lock()
operation={}


def local_generation_default():
    name=os.getenv('RFP_LLM',DEFAULT_MODEL)
    return DEFAULT_MODEL if is_retired_model(name) else name


def selected_local(db):
    value=db.setting('generation_model',local_generation_default())
    if is_retired_model(value): value=local_generation_default()
    return value if isinstance(value,str) and value and not value.lower().endswith((':cloud','-cloud','.cloud')) else DEFAULT_MODEL


def selected_embedding(db):
    saved=db.setting('embedding_model')
    if saved and not is_retired_model(saved): return saved
    configured=os.getenv('RFP_EMBED',DEFAULT_EMBEDDING)
    return DEFAULT_EMBEDDING if is_retired_model(configured) else configured


def migrate_retired_selections(db):
    selectors={'generation_model':selected_local,'embedding_model':selected_embedding}
    replacements={key:select(db) for key,select in selectors.items() if is_retired_model(db.setting(key))}
    if replacements: db.set_settings(replacements)


def cloud_config(db):
    return db.setting('claude_configuration') or {}


def generation(db):
    local=selected_local(db); cloud=cloud_config(db)
    if cloud.get('active') and cloud.get('model') in CLAUDE_MODELS:
        return 'claude',cloud['model'],local
    return 'ollama',local,local


def selected(db):
    return generation(db)[1]


def open_model(db, ollama=Ollama, *, embedding_only=False):
    cloud=cloud_config(db)
    key=unprotect(cloud.get('protected_key')) if not embedding_only and cloud.get('active') else None
    local=ollama(selected_local(db))
    try:
        local.embedding=selected_embedding(db)
        return Claude(cloud['model'],key,local) if key else local
    except BaseException:
        local.close()
        raise


def update(**changes):
    with STATE_LOCK: operation.update(changes)


def record_inference(db, *, ok: bool, model: str, digest=None, provider='ollama', metrics=None, vision_verified=None, error=None, error_code=None, hardware=None):
    payload = {
        'ok': ok,
        'model': model,
        'digest': digest,
        'provider': provider,
        'at': datetime.now(timezone.utc).isoformat(),
        'wall_seconds': (metrics or {}).get('wall_seconds'),
        'eval_count': (metrics or {}).get('eval_count'),
        'prompt_eval_count': (metrics or {}).get('prompt_eval_count'),
        'vision_verified': vision_verified,
        'error': error,
        'error_code': error_code,
        'hardware': hardware,
    }
    try:
        db.set_setting('last_inference', payload)
    except Exception:
        LOG.warning('Could not persist last_inference telemetry', exc_info=True)
    return payload


def last_inference(db):
    return db.setting('last_inference')


def verify_live_model(db, include_vision=True):
    provider, active, _ = generation(db)
    m = open_model(db, Ollama)
    try:
        if provider == 'claude':
            m.validate_access()
            info = record_inference(db, ok=True, model=active, digest=f'anthropic:{active}', provider='claude', vision_verified=True)
            return {'ok': True, 'provider': 'claude', 'model': active, 'vision_capable': True, 'vision_verified': True, 'last_inference': info}
        result = m.smoke_test(include_vision=include_vision)
        info = record_inference(
            db, ok=result['ok'], model=result['model'], digest=result['digest'], provider='ollama',
            metrics=result['text_metrics'], vision_verified=result['vision_verified'], hardware=result['hardware'],
        )
        return {**result, 'provider': 'ollama', 'last_inference': info}
    except ModelError as err:
        record_inference(db, ok=False, model=active, provider=provider, error=str(err), error_code=err.code)
        raise
    finally:
        m.close()


def config(db):
    installed={}; resident={}; problem=None; model=None; capabilities=[]; details={}
    try:
        model=Ollama(selected_local(db)); installed=model.identity(); resident={r['name']:r for r in model.resident()}
        if selected_local(db) in installed and hasattr(model,'show'):
            try:
                show=model.show()
                capabilities=show.get('capabilities',[])
                details=show.get('details',{})
            except ModelError:
                pass
    except (ModelError,httpx.HTTPError,ValueError,KeyError) as error:
        problem=str(error) if isinstance(error,ModelError) else 'Ollama model status is unavailable'
    finally:
        if model: model.close()
    # Ready is published after persistence. Take that snapshot before reading the selections.
    with STATE_LOCK: current=operation.copy() or None
    provider,active,local=generation(db)
    cloud=cloud_config(db)
    embedding=selected_embedding(db)
    last_inf=last_inference(db)
    active_installed = True if provider == 'claude' else (local in installed)
    active_loaded = False if provider == 'claude' else (local in resident)
    inf_ok = bool(last_inf and last_inf.get('ok') and last_inf.get('model') == active and (provider == 'claude' or last_inf.get('digest') == installed.get(local)))
    if problem:
        status_summary = 'unavailable'
    elif not active_installed:
        status_summary = 'not_installed'
    elif last_inf and not last_inf.get('ok') and last_inf.get('model') == active:
        status_summary = 'inference_failed'
    elif inf_ok:
        status_summary = 'inference_verified'
    elif active_loaded:
        status_summary = 'loaded'
    else:
        status_summary = 'installed'
    def catalog(entries,selected_name,active_name):
        names={**entries}
        if selected_name not in names: names[selected_name]={'label':selected_name,'weight_gb':None}
        return [{'name':name,**props,'installed':name in installed,'digest':installed.get(name),
                 'active':name==active_name,'resident':name in resident,
                 'bytes_in_vram':resident.get(name,{}).get('size_vram'),'resident_size':resident.get(name,{}).get('size')}
                for name,props in names.items()]
    return {'active_model':active,'active_provider':provider,'active_digest':installed.get(local) if provider=='ollama' else f'anthropic:{active}',
            'embedding_model':embedding,'embedding_digest':installed.get(embedding),
            'connected': problem is None, 'installed': active_installed, 'loaded': active_loaded,
            'vision_capable': True if provider == 'claude' else ('vision' in capabilities),
            'capabilities': ['vision', 'completion'] if provider == 'claude' else capabilities,
            'details': details,
            'status_summary': status_summary,
            'last_inference': last_inf,
            'target_architecture': TARGET_ARCHITECTURE,
            'error':problem,'operation':current,
            'models':catalog(MODELS,local,active if provider=='ollama' else None),
            'embedding_models':catalog(EMBEDDINGS,embedding,embedding),
            'claude':{'key_saved':bool(cloud.get('protected_key')),
                      'models':[{'name':name,'label':label,'active':provider=='claude' and name==active}
                                for name,label in CLAUDE_MODELS.items()]}}


def start_operation(name,kind='generation'):
    with STATE_LOCK:
        operation.clear(); operation.update(model=name,kind=kind,state='checking')


def activate(db,name,lock,kind='generation'):
    m=None
    try:
        require_available_model(name)
        embedding=kind=='embedding'
        m=Ollama(selected_local(db) if embedding else name)
        if name not in m.identity():
            update(state='downloading',detail='Preparing download')
            m.pull(name,lambda state,completed,total: update(detail=state,completed=completed,total=total))
            if name not in m.identity(): raise ModelError('Downloaded model is missing from Ollama','model_missing')
        update(state='warming',detail='Loading model in Ollama')
        if embedding:
            m.embedding=name
            m.embed(['Knowledge indexing readiness check'])
            db.set_setting('embedding_model',name)
            update(state='ready',detail='Embedding model activated. Re-index approved knowledge to update vectors.')
        else:
            m.warm()
            changes={'generation_model':name}
            cloud=cloud_config(db)
            if cloud.get('active'): changes['claude_configuration']={**cloud,'active':False}
            db.set_settings(changes)
            update(state='ready',detail='Model activated')
    except (ModelError,httpx.HTTPError,ValueError) as error:
        update(state='failed',detail=str(error) if isinstance(error,ModelError) else f'Ollama request failed ({type(error).__name__})')
    except Exception:
        LOG.exception('Model switch failed for %s',name)
        update(state='failed',detail='Could not save the active model. Check backend logs.')
    finally:
        try:
            if m: m.close()
        finally: lock.release()


def activate_claude(db,name,key):
    old=cloud_config(db)
    if not key:
        if not old.get('protected_key'):
            raise ModelError('Paste a Claude API key to activate this model.', 'configuration')
        key=unprotect(old['protected_key'])
    m=Claude(name,key,Ollama(selected_local(db)))
    try:
        m.validate_access()
        db.set_setting('claude_configuration',{'model':name,'protected_key':protect(key),'active':True})
    finally:
        m.close()
    start_operation(name,'claude')
    update(state='ready',detail='Claude model activated')


def disconnect_claude(db):
    db.set_setting('claude_configuration',None)
    with STATE_LOCK:
        if operation.get('kind')=='claude': operation.clear()
