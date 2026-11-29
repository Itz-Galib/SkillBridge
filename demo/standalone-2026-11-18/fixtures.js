// Synthetic in-memory API. No fetch, device APIs, storage, keys or live services.
export const setToken = () => {};
export const published = { stage: 'published', ready: true, pending_evaluations: 0, academic_status: 'approved', honesty_status: 'approved', honesty: { score: 100, status: 'approved', advisory: true } };
export const topics = { sql: { score: 92, level: 'Advanced', n: 10 }, python: { score: 50, level: 'Intermediate', n: 10 }, statistics: { score: 84, level: 'Advanced', n: 10 }, visualization: { score: 89, level: 'Advanced', n: 10 } };
export const credential = { pid: 'mock-passport-2026', holder: 'Sadia Rahman', release_id: 'mock-release-20261118', issued: '2026-11-18', expires: '2027-11-18', issuer: 'TalentForge Global R0 prototype', honesty: published.honesty, assessment: { overall: 76, review_decision: 'approved' }, skills: Object.entries(topics).map(([skill,t]) => ({ skill, name: ({ sql: 'SQL', python: 'Python', statistics: 'Statistics', visualization: 'Data visualization' })[skill], ...t, questions: t.n, section: skill === 'sql' ? 'fundamental' : 'cv' })) };
const resource = { id: 'mock-course-python', topic: 'python', title: 'MOCK reviewed Python practice', provider: 'MOCK curated catalogue', source: 'MOCK curated catalogue', language: 'en', level: 2, url: 'https://example.test/python', estimated_minutes: 30, reason: 'Matches your approved Python topic score.', licence: 'MOCK catalogue fixture · source review required' };
const job = { id: 'mock-job-1', title: 'Junior Data Analyst', company_name: 'Northstar Technologies · MOCK', description: 'Build SQL reports and Python analyses. Share reviewed skill evidence with your application.', location: 'Dhaka · Hybrid', employment_type: 'Full-time', skills: ['SQL', 'Python'], is_mock: true };
let progress = 'not_started', applied = false, shared = false, drafts = [], approved = false;
export function resetFixtures() { progress = 'not_started'; applied = shared = approved = false; drafts = []; }
export const fixtureState = () => ({ applied, shared, approved, progress, drafts: drafts.map(d => ({ ...d })) });
export const passportState = () => ({ attempts: [{ id: 'mock-attempt', kind: 'pre', status: 'done', finalized: true, overall: 76, topics, honesty: published.honesty, publication: published, reviewed_at: 1795000000 }], passports: [{ id: credential.pid, auto: true, reviewed: true, revoked: 0 }] });
const planBody = () => ({ weeks: [{ week: 1, focus: 'Python', target: 'Reach the MOCK role threshold through practice.' }], resources: [resource], based_on_attempt: 'mock-attempt', note: 'Advisory plan from stored results and the curated catalogue.' });
export async function api(path, { method = 'GET', body } = {}) {
  window.__apiCalls?.push({ path, method });
  if (path === '/cv') return { source: 'rules', redaction: { email: 1, phone: 1, name: 1, url: 1, address: 1 }, redacted_preview: '[NAME]\n[ADDRESS]\n[EMAIL] | [PHONE] | [URL]\nEducation: BSc in Computer Science.\nProjects: Power BI dashboard; pandas and MySQL joins.\nSkills: SQL, Python, Excel, Git.\nMOCK CV', identity: { status: 'strong', confirmed: true }, skills: [{ id: 'sql', evidence: 'MySQL joins', name: 'SQL' }, { id: 'python', evidence: 'pandas customer analysis', name: 'Python' }, { id: 'git', evidence: 'Git project workflow', name: 'Git' }], taxonomy: [{ id: 'sql', name: 'SQL' }, { id: 'python', name: 'Python' }, { id: 'git', name: 'Git' }] };
  if (path === '/skills') return { ok: true };
  if (path === '/skill-journey') return { approved: true, journey: [], latest_result: { publication: published } };
  if (path === '/learning/dashboard') return { based_on: 'mock-attempt', approved: true, publication: published, result_summary: { overall: 76, level: 'Advanced' }, resources: [{ ...resource, progress_status: progress }], gaps: ['python'], gap_details: [{ skill: 'python', name: 'Python', score: 50 }], gap_labels: { python: 'Python' }, performance: credential.skills.map(s => ({ ...s, status: s.skill === 'python' ? 'needs_practice' : 'verified' })), progress: { started: progress === 'started' ? 1 : 0, completed: 0 }, retake: { balance: 1, credit_cost: 1, max_attempts_90d: 3, attempts_used_90d: 1, cooldown_hours: 336, has_result: true, eligible: false }, attempt_history: [], release_history: [], learning_plan: { release_id: credential.release_id } };
  if (path.includes('/progress')) { progress = body.status; return { ok: true }; }
  if (path === '/jobs') return { items: [job] };
  if (path.endsWith('/apply')) { applied = true; return { status: 'applied' }; }
  if (path === '/applications/mine') return { items: applied ? [{ ...job, application_id: 'mock-application', job_id: job.id, status: 'submitted', results_shared: shared }] : [] };
  if (path.includes('/share-results')) { shared = body.share; return { ok: true }; }
  if (path === '/agent/status') return { enabled: true, role: 'candidate', intents: ['study_plan', 'gap_explain', 'practice_hint', 'application_draft'] };
  if (path.startsWith('/agent/artifacts?')) return { items: drafts.filter(d => d.status === 'pending_approval'), count: drafts.filter(d => d.status === 'pending_approval').length };
  if (path === '/agent/run') {
    const artifact = { id: 'mock-plan-draft', kind: 'study_plan', title: 'Week-by-week study plan', status: 'pending_approval', body: planBody() };
    drafts = [artifact];
    return { status: 'ok', agent: 'career_coach', summary: 'Drafted a week-by-week study plan from your weak topics.', artifacts: [artifact], data: {}, tool_calls: [{ tool: 'draft_study_plan', ok: true, ms: 0 }], usage: { tool_calls: 1, latency_ms: 0, tokens_in: 0, tokens_out: 0 }, advisory: true };
  }
  if (path.endsWith('/approve')) { drafts = drafts.map(d => ({ ...d, status: 'approved' })); approved = true; return { ok: true }; }
  if (path === '/mcp/status') return { enabled: true, transports: { http: '/mcp' }, resources: [{}, {}], tools: [ ['verify_passport','Re-verify a Skill Passport signature, revocation and skills.','public'], ['lookup_skill','Resolve a skill term to canonical taxonomy IDs.','public'], ['my_weak_topics','Your stored weak or unverified topics.','signed-in'], ['practice_questions','Approved practice; answers withheld.','signed-in'], ['learning_path','Curated published learning path.','signed-in'] ].map(([name, description, auth]) => ({ name, description, auth, surface: auth === 'public' ? 'verification' : 'candidate_learning' })) };
  if (path === '/mcp/verify' || path.startsWith('/public/passport/')) return { found: true, signature_valid: true, revoked: false, expired: false, passport: credential };
  throw new Error('Unimplemented MOCK endpoint: ' + method + ' ' + path);
}
