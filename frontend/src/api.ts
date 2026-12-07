export const sections = ['overview', 'documents', 'compliance', 'knowledge', 'responses', 'work', 'review', 'audit'] as const
export type Section = typeof sections[number]
export type Workspace = {
  id: string; title: string; event_type: string; customer: string; owner: string; business_unit: string;
  region: string; currency: string; confidentiality: string; due_date: string; status: string; created_at: string;
  revision?: number; updated_at?: string; deleted_at?: string | null
}
export type Health = { status: string; model: string; provider?: 'ollama' | 'claude'; embedding: string; formats: string[];
  parser_version?: string; extraction_plan_version?: number; model_busy?: boolean;
  last_inference_ok?: boolean | null; last_inference_at?: string | null }
export type LocalModel = { name: string; label: string; weight_gb: number | null; installed: boolean; digest?: string | null; active: boolean;
  resident: boolean; offload?: boolean; bytes_in_vram: number | null; resident_size: number | null }
export type InferenceTelemetry = { ok: boolean; model: string; digest?: string | null; provider?: string; at: string;
  wall_seconds?: number | null; eval_count?: number | null; prompt_eval_count?: number | null;
  vision_verified?: boolean | null; error?: string | null; error_code?: string | null;
  hardware?: { bytes_in_vram?: number | null; resident_size?: number | null } | null }
export type TargetArchEntry = { target: string; configured: string; match_status: string; note: string }
export type AIConfig = { active_model: string; active_provider: 'ollama' | 'claude'; active_digest?: string | null;
  embedding_model: string; embedding_digest?: string | null; error: string | null;
  connected?: boolean; installed?: boolean; loaded?: boolean; vision_capable?: boolean;
  capabilities?: string[]; details?: { family?: string; parameter_size?: string; quantization_level?: string };
  status_summary?: string; last_inference?: InferenceTelemetry | null;
  current_activity?: { workspace_id: string; run_id: string; document_id: string; status: string; phase?: string } | null;
  target_architecture?: Record<string, TargetArchEntry>;
  operation: { model: string; kind?: string; state: string; detail?: string; completed?: number | null; total?: number | null } | null;
  models: LocalModel[]; embedding_models: LocalModel[];
  claude: { key_saved: boolean; models: { name: string; label: string; active: boolean }[] } }
export type Document = { id: string; name: string; file_type?: string; mime_type?: string; role: 'bid' | 'knowledge' | 'addendum'; active: boolean;
  approved: boolean; owner?: string; rationale?: string; expires_at?: string | null; superseded_by?: string;
  size: number; sha256: string; parse_status: string; warnings: string[]; block_count: number; extraction_status: string; created_at: string;
  extraction_methods?: string[]; ocr_confidence?: number | null;
  parser_version?: string; source_revision?: number; revision?: number }
export type Block = { id: string; document_id: string; locator: string; text: string; kind: string;
  method: string; context: string; meta: Record<string, unknown>; retrieval_score?: number }
export type Citation = Pick<Block, 'document_id' | 'locator' | 'method'> & { block_id: string; quote: string; original_quote?: string; start?: number; end?: number }
export type Requirement = { id: string; requirement_code?: string; document_id: string; source_document?: string; type: string; category: string;
  statement: string; original_requirement?: string;
  checklist_text?: string | null; checklist_status?: 'actionable' | 'needs_review' | 'contextual'; source_segment?: string; source_actor?: string;
  responsible_party?: string | null; quantity?: string | null; unit?: string | null; threshold?: string | null; comparison_operator?: string | null;
  currency?: string | null; deadline?: string | null; conditions?: string[]; exceptions?: string[]; dependencies?: string[];
  source_locator?: { raw?: string; page?: number; slide?: number; sheet?: string; row?: number; section?: string };
  normalized_requirement?: string; normalization_status?: 'normalized' | 'source_text'; consolidated_into?: string;
  compliance_explanation?: { text: string; note?: string; model: string; prompt_version: string } | null;
  human_edited_statement?: boolean; human_edited_normalized?: boolean;
  contextual_interpretation?: { section?: string; stakeholder?: string; note?: string; unresolved_references?: string[] };
  mandatory: string; mandatory_status?: string; priority: string; evidence: Citation[]; active: boolean; review: string; revision: number;
  disposition: string; owner: string; response: string; rationale: string; ambiguity?: string; uncertainty?: string; model?: string | null;
  source_context?: string; verification_flags?: string[]; evidence_verification?: string; possible_duplicate_of?: string }
export type Run = { id: string; document_id: string; model: string; digest?: string; prompt_version: string;
  plan_version?: number | null; completeness_status?: string; source_text_fallbacks?: string[];
  status: string; second_pass: boolean; batch_count: number; processed_batches?: number; created_requirements?: number;
  activity_stages?: string[];
  failed_batches: { batch: number | string; block_ids: string[]; reason: string; stage?: string; code?: string }[];
  rejected: { batch: number | string; statement: string; reason: string }[]; updated_at: string;
  source_blocks?: number; accounted_blocks?: number; source_segments?: number; accounted_segments?: number; phase?: string;
  needs_review?: { segment?: string; block_id: string; locator: string; reason: string }[]; resumes?: number;
  suppressed_duplicates?: number; possible_duplicates?: number;
  visual_review?: { locator: string; index: number; state: string; review: boolean; regions: string[]; layout?: string; reason?: string; transcribed_lines?: number }[] }
export type Coverage = { block_id: string; locator: string; segment: string; status: string; hint: string; reason?: string }
export type Issue = { id: string; kind: string; description: string; question: string; requirement_ids: string[];
  review: string; evidence: Citation[]; model?: string; review_rationale?: string; requirement_revisions?: Record<string, number> }
export type Draft = { id: string; requirement_id: string; requirement_revision: number; revision: number;
  review: string; response: string; rationale?: string; stale: boolean; updated_at: string; retrieval_mode: string; model: string;
  claims: { text: string; evidence: Citation[]; verification: string }[]; gaps: string[]; invalidated_by?: string }
export type WorkItem = { id: string; title: string; requirement_id: string | null; owner: string; due_date: string;
  status: string; answer: string; notes: string }
export type Addendum = { id: string; old_document_id: string; new_document_id: string; rationale: string;
  status: string; pricing_impact: string; review_rationale?: string;
  changes: { type: string; old_block_ids: string[]; new_block_ids: string[] }[];
  affected_requirement_ids: string[]; affected_task_ids: string[]; affected_draft_ids: string[] }
export type Validation = { checks: { code: string; status: 'fail' | 'manual_review'; detail: string }[];
  blocking_count: number; manual_review_count: number; production_release_supported: boolean }
export type Approval = { id: string; role: string; decision: string; reviewer: string; rationale: string; current: boolean; updated_at: string; invalidated_by?: string }
export type Submission = { id: string; method: string; version: string; confirmation: string; submitted_at: string }
export type Outcome = { id: string; outcome: string; feedback: string; lessons: string; updated_at: string }
export type Audit = { seq: number; at: string; actor: string; action: string; payload: unknown }
export type UploadResult = { name: string; file_type?: string; mime_type?: string; status: string; document_id?: string; blocks?: number; warnings?: string[]; detail?: string }

export const categories = ['company_info', 'product_service', 'functional', 'technical', 'performance', 'commercial', 'financial', 'legal', 'quality_compliance', 'security', 'privacy', 'delivery', 'warranty_support', 'scope', 'evaluation', 'submission', 'deadlines', 'service', 'ESG', 'other']
export const factTypes = ['requirement', 'deadline', 'evaluation', 'deliverable', 'contract', 'pricing', 'submission', 'form', 'scope', 'document_metadata', 'clarification', 'objective', 'specification', 'assumption', 'exclusion', 'risk', 'constraint']
export const reviews = ['pending', 'accepted', 'rejected']
export const mandatory = ['unknown', 'yes', 'no']
export const mandatoryStatuses = ['mandatory', 'optional', 'recommended', 'preferred', 'desirable', 'conditional', 'unclear']
export const priorities = ['unknown', 'high', 'medium', 'low']
export const dispositions = ['pending_review', 'compliant', 'partial', 'non_compliant', 'clarification_required', 'not_applicable']
export const roles = ['SME', 'finance', 'legal', 'security', 'executive']

export class ApiError extends Error {
  constructor(message: string, readonly status: number) { super(message) }
}

const clientHeader = { 'X-RFP-Client': 'local-workspace' }

async function request(path: string, options?: RequestInit) {
  let response: Response
  try {
    response = await fetch(path, { ...options, cache: 'no-store', headers: { ...clientHeader, ...options?.headers } })
  } catch (error) {
    if (options?.signal?.aborted) throw error
    throw new ApiError('The local service could not be reached. Check start.bat and refresh. If you were saving, check the latest records before trying again.', 0)
  }
  if (!response.ok) {
    const data = await response.json().catch(() => null)
    const detail = data?.detail
    const fallback = response.status >= 500 ? 'The local service returned an error. Check the startup logs for details.' : `Request failed (${response.status}).`
    const message = typeof detail === 'string' ? detail : Array.isArray(detail) ? detail.map((item) => `${item.loc.at(-1)} · ${item.msg}`).join('\n') : fallback
    throw new ApiError(response.status === 401 ? 'The services disagree on the API credential. Restart them together with start.bat.' : message, response.status)
  }
  return response
}

export async function get<T>(path: string, signal?: AbortSignal): Promise<T> {
  return (await request(path, { signal })).json()
}

export async function send<T = unknown>(path: string, body?: unknown, method = 'POST'): Promise<T> {
  const multipart = body instanceof FormData
  const headers = body === undefined || multipart ? undefined : { 'Content-Type': 'application/json' }
  return (await request(path, { method, body: body === undefined || multipart ? body : JSON.stringify(body), headers })).json()
}

export async function download(path: string, filename: string) {
  const response = await request(path)
  const url = URL.createObjectURL(await response.blob())
  const link = document.createElement('a')
  link.href = url
  link.download = filename.split(/[\\/]/).at(-1) || 'download'
  document.body.append(link)
  link.click()
  link.remove()
  window.setTimeout(() => URL.revokeObjectURL(url), 1000)
}
