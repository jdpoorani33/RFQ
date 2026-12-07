import { useEffect, useState } from 'react'
import { Activity, Cloud, Cpu, Eye, HardDrive, RefreshCw, ShieldCheck } from 'lucide-react'
import { get, send, type AIConfig, type LocalModel } from './api'
import { Badge, ErrorPanel, Loading, Panel, bytes, dateTime, human, useActions, useLoad } from './ui'

const configuration = (signal: AbortSignal) => get<AIConfig>('/api/ai/config', signal)

function LocalModels({ models, kind, disabled, use }: {
  models: LocalModel[]; kind: 'generation' | 'embedding'; disabled: boolean; use: (model: string, kind: 'generation' | 'embedding') => void
}) {
  const Icon = kind === 'embedding' ? HardDrive : Cpu
  return <div className="record-list">{models.map((model) => <article className="record" key={model.name}>
    <div className="item-head"><div className="file-title"><span className="file-icon"><Icon size={20} /></span><div><h3>{model.label}</h3>
      <p className="meta">{model.name}{model.weight_gb !== null ? ` · ${model.weight_gb} GB download` : ''}{model.digest ? ` · ${model.digest.slice(0, 12)}` : ''}</p></div></div>
      <button className="button secondary small" aria-label={`Use ${model.name}`} disabled={disabled || (model.active && model.installed)}
        onClick={() => use(model.name, kind)}>{model.active && model.installed ? 'In use' : 'Use'}</button></div>
    <div className="button-row"><Badge value={model.installed ? 'Installed' : 'Not installed'} />{model.active && <Badge value="active" />}
      {model.resident && <span className="meta">{model.bytes_in_vram === 0 ? 'Loaded on CPU' : model.bytes_in_vram && model.resident_size ? `${Math.round(100 * model.bytes_in_vram / model.resident_size)}% GPU resident · ${bytes(model.bytes_in_vram)} in VRAM` : 'Loaded in Ollama'}</span>}
      {model.offload && <span className="meta">Can require CPU offload on an 8 GB GPU</span>}
    </div>
  </article>)}</div>
}

function ClaudeModels({ value, busy, reload }: { value: AIConfig; busy: boolean; reload: () => Promise<void> }) {
  const [key, setKey] = useState('')
  const [consent, setConsent] = useState(false)
  const { run } = useActions()
  const connect = (model: string) => void run(`Checking ${model} access…`, () => send('/api/ai/config/claude', {
    model, ...(key.trim() ? { api_key: key.trim() } : {}), consent,
  }), async () => { setKey(''); setConsent(false); await reload() }, 'Claude model activated.')
  return <Panel title="Claude" subtitle="Use your Anthropic API key to activate a hosted generation model.">
    <div className="stack">
      <div className="notice working"><Cloud size={18} /><span>While Claude is active, AI workflows can send document excerpts and selected page images to Anthropic. API generation may incur charges. Parsing and embeddings run locally.</span></div>
      <label className="field"><span>Claude API key</span><input type="password" autoComplete="off" spellCheck={false} value={key}
        maxLength={768} disabled={busy} placeholder={value.claude.key_saved ? 'Paste a new key to replace the saved key' : 'Paste your Anthropic API key'} onChange={(event) => setKey(event.target.value)} />
        <small>{value.claude.key_saved ? 'A key is saved for this Windows account.' : 'The key is encrypted for your Windows account.'}</small></label>
      <label className="check"><input type="checkbox" checked={consent} disabled={busy} onChange={(event) => setConsent(event.target.checked)} />
        I authorize sending selected workspace content to Anthropic and understand that usage may be billed.</label>
      <div className="record-list">{value.claude.models.map((model) => <article className="record" key={model.name}>
        <div className="item-head"><div><h3>{model.label}</h3><p className="meta">{model.name}</p></div>
          <button className="button secondary small" aria-label={`Use ${model.name}`}
            disabled={busy || !consent || (!key.trim() && (!value.claude.key_saved || model.active))}
            onClick={() => connect(model.name)}>{model.active ? (key.trim() ? 'Replace key' : 'In use') : 'Use'}</button></div>
      </article>)}</div>
      {value.claude.key_saved && <div><button className="button secondary" disabled={busy}
        onClick={() => void run('Removing Claude key…', () => send('/api/ai/config/claude', undefined, 'DELETE'),
          async () => { setKey(''); setConsent(false); await reload() }, 'Claude key removed. Ollama is active.')}>Remove Claude key</button></div>}
    </div>
  </Panel>
}

export function ConfigurationPage({ refreshHealth }: { refreshHealth: () => void }) {
  const [tab, setTab] = useState<'ollama' | 'cloud'>('ollama')
  const { value, error, busy, reload } = useLoad(configuration)
  const { pending, run } = useActions()
  const op = value?.operation
  const changing = Boolean(op && ['checking', 'downloading', 'warming'].includes(op.state))
  const disabled = changing || Boolean(pending)
  const active = value?.active_model
  const embedding = value?.embedding_model
  useEffect(() => {
    const clock = window.setInterval(() => void reload(), changing ? 1400 : 8000)
    return () => clearInterval(clock)
  }, [reload, changing])
  useEffect(() => { if (active) refreshHealth() }, [active, embedding, refreshHealth])
  const useLocal = (model: string, kind: 'generation' | 'embedding') => void run(`Preparing ${model}…`,
    () => send('/api/ai/config/use', { model, kind }), reload)
  const verifyLive = () => void run('Running live inference and vision smoke test…',
    () => send('/api/ai/config/verify', { include_vision: true }),
    async () => { await reload(); refreshHealth() },
    'Live model inference and vision capability verified.')

  return <div className="stack">
    <div className="button-row" role="group" aria-label="Model providers">
      <button className={`button ${tab === 'ollama' ? 'primary' : 'secondary'}`} disabled={Boolean(pending)} aria-pressed={tab === 'ollama'} onClick={() => setTab('ollama')}>Ollama</button>
      <button className={`button ${tab === 'cloud' ? 'primary' : 'secondary'}`} disabled={Boolean(pending)} aria-pressed={tab === 'cloud'} onClick={() => setTab('cloud')}>Cloud Models</button>
    </div>
    {error && <ErrorPanel error={error} retry={reload} />}
    {!value && !error && <Loading>Checking model configuration…</Loading>}
    {value && <Panel title="Live LLM status" subtitle={`Provider: ${human(value.active_provider)} · Active model: ${value.active_model} · Embeddings: ${value.embedding_model}`}
      action={<button className="button primary small" disabled={disabled || Boolean(value.error)} onClick={verifyLive}><ShieldCheck size={16} /> Test live inference</button>}>
      <div className="button-row">
        <Badge value={value.status_summary ?? (value.error ? 'unavailable' : 'installed')} />
        <Badge value={value.connected ? 'connected' : 'disconnected'} />
        <Badge value={value.installed ? 'model_installed' : 'not_installed'} />
        {value.loaded && <Badge value="model_loaded" />}
        {value.vision_capable && <span className="meta"><Eye size={14} /> Vision capable</span>}
      </div>
      {value.active_digest && <p className="meta">Digest: <code>{value.active_digest}</code>{value.details?.parameter_size ? ` · ${value.details.parameter_size} (${value.details.quantization_level ?? ''})` : ''}</p>}
      {value.current_activity && <p className="meta"><Activity size={14} /> Active extraction: {human(value.current_activity.status)}{value.current_activity.phase ? ` · ${human(value.current_activity.phase)}` : ''}</p>}
      {value.last_inference && (value.last_inference.ok ? <p className="meta">Last successful inference: {dateTime(value.last_inference.at)}{value.last_inference.wall_seconds !== undefined && value.last_inference.wall_seconds !== null ? ` · ${value.last_inference.wall_seconds}s` : ''}{value.last_inference.vision_verified ? ' · Vision verified' : ''}</p>
        : <p className="warning-copy">Last inference failed ({dateTime(value.last_inference.at)}): {value.last_inference.error || value.last_inference.error_code}</p>)}
      {value.target_architecture && <details className="details"><summary>Target architecture alignment</summary><ul>
        {Object.entries(value.target_architecture).map(([role, spec]) => <li key={role}><strong>{human(role)}:</strong> Target <code>{spec.target}</code> → Active <code>{spec.configured}</code> ({human(spec.match_status)}). {spec.note}</li>)}
      </ul></details>}
    </Panel>}
    {op && (tab === 'ollama' ? op.kind !== 'claude' : op.kind === 'claude') && <div className={`notice ${op.state === 'failed' ? 'error' : op.state === 'ready' ? 'success' : 'working'}`} role={op.state === 'failed' ? 'alert' : 'status'}>
      <Cpu size={17} /><span>{op.model} · {human(op.state)}{op.detail ? ` · ${human(op.detail)}` : ''}
        {op.state === 'downloading' && op.total && typeof op.completed === 'number' ? ` · ${bytes(op.completed)} of ${bytes(op.total)} for the current layer` : ''}</span>
    </div>}
    {value && (tab === 'cloud' ? <ClaudeModels value={value} busy={disabled} reload={reload} /> : <>
      <Panel title="Ollama generation models" subtitle="Use a model for extraction, issue analysis, and drafting. Ollama downloads missing models."
        action={<button className="button secondary" disabled={busy} onClick={() => void reload()}><RefreshCw size={16} /> Refresh status</button>}>
        {value.error && <ErrorPanel error={value.error} retry={reload} />}
        <LocalModels models={value.models} kind="generation" disabled={disabled || Boolean(value.error)} use={useLocal} />
      </Panel>
      <Panel title="Ollama embedding models" subtitle="Embeddings support knowledge search and draft retrieval. Re-index approved knowledge after changing models.">
        <LocalModels models={value.embedding_models} kind="embedding" disabled={disabled || Boolean(value.error)} use={useLocal} />
      </Panel>
    </>)}
  </div>
}
