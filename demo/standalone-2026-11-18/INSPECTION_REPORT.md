# SkillBridge / TalentForge — source inspection and silent demonstration

Inspected revision: `5c730d9` (`main`, 18 November 2026). Application source and the previous demo are left unchanged. Deliverables are additive in this directory.

## Product and users

The source implements an evidence-led candidate development and hiring prototype, not just the Junior Data Analyst exercise described at the top of the older README. Candidates confirm CV/profile information, sit approved-bank assessments, receive human-reviewed results, learn from measured gaps and share revocable credentials with employers. Company staff manage jobs and applicants. Permission-scoped administrators govern accounts, companies, jobs, assessment marks, integrity, content and privacy. AI assists with extraction, explanations and drafts; it does not assign final grades or make hiring decisions.

## Feature inventory and source map

| Area | Implemented capabilities | Primary source |
|---|---|---|
| Public entry / authentication | Landing, candidate/company registration, consent, login, verification, password reset/change, MFA, sessions/revocation, EN/BN | `frontend/src/App.jsx`, `PasswordReset.jsx`, `SecurityPanel.jsx`; `backend/main.py`, `security.py` |
| Candidate workspace | Career overview, search, sidebar/mobile navigation, notifications, profile, jobs, applications, exams, journey, learning, MCP, Copilot, passport, settings | `App.jsx:CandidatePortal`, `WorkspaceUI.jsx`, `notifications.js` |
| Profile / CV | Manual or CV-based draft; PDF/DOCX/TXT/MD parsing and OCR; redacted provider extraction; evidence-backed editing and explicit confirmation; education, experience, projects, skills, links, preferences and other repeatable sections; avatar | `CandidateProfileWorkspace.jsx`, `App.jsx:CandidateProfileOnboarding`; `main.py`, `enterprise.py`, `ai_providers.py` |
| CV update / storage | Up to three newer CVs per batch, suggestions merged for review before saving, retained document list; original local/S3 storage, database-backed PDF; ownership/identity review | `CvUpdatePanel.jsx`, `cv-update.css`; `cv_store.py`, `storage.py`, `identity.py` |
| Initial assessment | CS/IT launched; approved questions only; 40 questions / 40 minutes: 20 fundamentals, 16 CV-skill, 4 project probes; 50/40/10 weighting; missing quota reported, not fabricated | `App.jsx:Exam`, `backend/exam_policy.py`, `main.py` |
| Profile retake | 25 fundamentals plus five questions per covered confirmed skill, selected-question duration; freshness, cooldown, credits and attempt caps; saved attempt resume without resetting deadline | `graphrag.py`, `exam_policy.py`, `main.py`, `enterprise.py` |
| Exam room | Palette, saved answers, flags, previous/next, MCQ, SQL runner, descriptive/scenario answers and code workspace, timer, submit, quit without score | `App.jsx:GraphRAGExamRun`, `CodeWorkspace.jsx`, `exam-room.css`; attempt routes in `main.py` |
| Proctoring | Explicit monitoring consent; camera, microphone, entire-screen share and full-screen; local model readiness and face comparison/manual-review acknowledgement; local face/phone/noise signals; interruptions pause answer controls while deadline continues | `useExamDevices.js`, `useExamMonitoring.js`, `proctorModels.js`, `App.jsx`; `proctoring.py`, `main.py` |
| Integrity evidence | Sequenced/session-bound events, heartbeats, bounded event-triggered JPEG evidence/retention and human timeline review; no continuous video/audio recording; flags do not change marks or auto-fail | `main.py`, `engine.py`, `enterprise.py`, `docs/PROCTORED_EXAM.md` |
| Scoring / publication | Stored-key MCQ and reference SQL scoring; deterministic stored-rubric descriptive drafts; human mark edits with reasons; separate academic and honesty decisions; provisional MCQ-only candidate feedback; immutable dual-approved releases | `engine.py`, `assessment_workflow.py`, `enterprise.py` |
| Appeals | Reasoned candidate appeal of invalidation; uphold/overturn/more-information; separate reviewer where available; audited single-admin override; restoration governed by publication gate | `App.jsx:AttemptAppeal`, `enterprise.py` |
| Learning / progress | Human-reviewed resource retrieval from approved topic scores, missing coverage shown, progress/feedback, optional source-grounded AI explanation, revision history; retake eligibility | `App.jsx:Learn`, `enterprise.py`, `engine.py`, `assessment_workflow.py`, `ai_providers.py` |
| Skill Passport | Automatic issuance after both approvals, account-name holder, per-topic evidence, separate academic/honesty scores, HMAC signature, public verification, expiry, copy/print and revocation; amendments withdraw stale credentials | `SkillCredential.jsx`, `App.jsx:Passport/PublicPassport`; `main.py`, `assessment_workflow.py` |
| Candidate hiring | Job search/type filter, application, application tracking and explicit revocable per-employer result-sharing switch | `App.jsx:CandidateJobs/CandidateApplications`; `enterprise.py` |
| Company workspace | Verification, job draft/edit/publish/moderation and revisions, applicant pipeline/stages/notes, application drawer/CV, consent-gated results/passports, analytics, team invitations/roles, phase-two requests, MFA | `App.jsx:HiringWorkspace`, `TeamInvitations.jsx`, `SecurityPanel.jsx`; `enterprise.py` |
| Admin governance | Overview queues, users/status, staff roles and last-super-admin protection, company verification, job moderation, CV identity, academic and integrity review, appeals, phase-two requests, audit | `App.jsx:AdminConsole/IdentityReviewQueue`; `enterprise.py` |
| Question / learning governance | Categories, authoring, import preview/commit, URL scrape staging and approval, bank coverage/reindex, reviewed resources and retake policy/credits | `enterprise.py`, `question_scraper.py`, `import_question_bank.py`, `graphrag.py` |
| AI Copilot | Candidate study plan/gaps/practice/application-note drafts; company skill mapping/consenting shortlist/evidence/feedback; admin coverage/question drafts/advisory integrity summaries; tool telemetry and approval queue | `AgentConsole.jsx`; `agent_console_api.py`, `agent_platform.py`, `agent_specialists.py`, `agent_tools.py` |
| Specialist assistance | Integrity analyst (read-only advisory); question assist source chain, validation/provenance, pending drafts and explicit curator activation | `agent_api.py`, `agent_integrity.py`, `agent_questions.py`, `agent_llm.py` |
| MCP | Read-only passport verification, taxonomy lookup, own weak topics, approved practice without answer keys, published learning path; stdio/HTTP transport and in-app REST bridge | `McpConsole.jsx`; `mcp_server.py`, `mcp_api.py`, `mcp_tools.py` |
| Operations | Provider/key fallback, optional complex routing, estimated usage ledger/budget, AI operations, billing plans/credits/refund workflow, privacy/quality and audit panels | `AiUsagePanel.jsx`, `ai_routing.py`, `ai_providers.py`, `enterprise.py` |
| Data rights / persistence | Export/deletion, source and evidence cleanup; PostgreSQL adapter with SQLite fallback; additive schemas/indexes; Docker, Render/Vercel configuration | `main.py`, `storage.py`, `cv_store.py`, Docker/compose/deployment files |

## Important distinctions found during inspection

- The old README and some older documents contradict current source. Current exams are **always proctored**. A new legacy ten-question adaptive attempt is refused without a blueprint.
- Initial-exam policy is 40 questions / 40 minutes, not the old ten-question demo. Profile retakes are different. Only CS/IT is launched; other department configurations are not advertised as available.
- Academic approval alone does **not** publish scores, courses or credentials. Both reviews and completed mark evaluation are required. Review amendments can withdraw existing public credentials.
- `engine.public_question` protects the legacy question shape; the GraphRAG path also has an explicit public-field whitelist in `graphrag.question_page`. Admin-only stored references are not candidate payloads.
- Agents and MCP are configuration-gated. The demo depicts an enabled **MOCK configuration**, not proof that a deployed provider/transport is configured. Artifact approval records a human decision; it does not automatically submit applications, alter grades or publish questions through the general artifact queue.
- SQL execution is SELECT-only with limits and two-dataset checking. Browser Python/JavaScript workspace execution is not secure executable-code grading. Descriptive drafts still need humans.
- Billing checkout is not a completed payment integration (`billing_checkout` returns a not-integrated response). No successful payment is demonstrated. Quality/analytics panels do not establish validated fairness or hiring uplift.
- Browser flags are fallible advisory telemetry, not proof of misconduct. The simulation never accesses real media devices or calls external AI.

## Database and business workflow

Core tables cover users, consents, profiles, candidate profiles/drafts, CV documents/files/extractions, blueprints, attempts, answer evaluations, events/evidence, academic/honesty reviews, releases/learning snapshots, passports, companies, jobs/revisions, applications, team/invitations, governance/audit, learning resources/progress, billing/credits, agent runs/artifacts/question drafts and AI usage. Schemas are defined in `main.py` and additive `ensure_*_schema` helpers rather than a conventional ORM model directory.

Key route groups inspected: `/api/auth/*`, `/api/state`, `/api/consent`, `/api/candidate/*`, `/api/cv*`, `/api/skills`, `/api/skill-journey`, `/api/assessment/*`, `/api/attempts/*`, `/api/learning/*`, `/api/retake/status`, `/api/passport/*`, `/api/public/passport/*`, `/api/jobs`, `/api/applications/*`, `/api/company/*`, `/api/admin/*`, `/api/agent/*`, `/api/mcp/*`, and the MCP transport.

The connected loop is: candidate confirms claimed information → approved bank supplies a blueprint → explicit device/monitoring checks → server-timed attempt stores answers and advisory events → deterministic checks/drafts → human academic review and independent honesty review → immutable released result + retrieved learning plan + signed passport → candidate applies and opts into employer sharing → company reviewer sees the shared evidence and makes the hiring decision.

## Selected journey and 60-second plan

The hiring-evidence loop is the central product story. Login, every admin CRUD screen, full exam completion, full courses, retake cooldowns and all settings cannot be legibly operated in one minute. They are inventoried above, not falsely presented as fully exercised. The exam samples a prepared attempt's final questions; elapsed assessment/review time is compressed between scenes. No uplift is invented.

| Time | Actual interface / interaction |
|---|---|
| 0–2s | Candidate career overview → Skill Journey |
| 2–8s | Sample CV → Analyse → redacted evidence → confirm claimed skills |
| 8–14s | Initial-exam setup: monitoring consent, camera/microphone, manual identity review, entire screen and full-screen → start |
| 14–21s | Current three-column exam room, final-question answers, palette, flag/navigation and submission |
| 21–23s | Provisional feedback and locked publication gates |
| 23–29s | Admin opens stored-response report and records academic approval with reason |
| 29–33s | Independent advisory honesty review and reasoned approval |
| 33–36s | Published candidate result and topic evidence |
| 36–40s | Curated learning plan → mark resource started |
| 40–45s | Actual AI Copilot component → study-plan request → pending draft → human approval |
| 45–49s | Automatically issued Skill Passport → actual public credential component |
| 49–52s | Actual MCP console → enter passport ID → verification output |
| 52–55s | Actual job search/filter → apply to labelled MOCK job |
| 55–57s | Actual application list → explicit result-sharing consent |
| 57–60s | Employer applicant report → same shared reviewed evidence; replay appears at 60s |

## Implementation and verification

All scores, people, jobs, permissions, signatures and provider results in the offline file are synthetic **MOCK** fixtures, not live certifications. A persistent small MOCK UI badge discloses this without explanatory overlays. There is no audio, narration, tutorial or presentation slide.

### Open the finished demo

Open **`skillbridge-60s-demo.html`** directly in a current desktop Chromium browser (Chrome or Edge), then press **PLAY · 60 SECONDS**. No server, installation, account, network, companion file or media permission is needed. **REPLAY 60s** resets the full journey. The 1440×900 presentation scales to the available window; 1280×720 framing was also checked. Keep the tab visible while presenting: hiding it pauses the clock so actions are not skipped, preserving 60 seconds of visible playback.

### Actual frontend reuse

- `build.mjs` reads the inspected `frontend/src/App.jsx` with Babel's parser and extracts **nine existing functions without editing them**: `Err`, `Bar`, `Profile`, `Learn`, `Passport`, `DataRights`, `PublicPassport`, `CandidateJobs`, `CandidateApplications`, plus the source sample CV.
- It bundles these with the actual `AgentConsole.jsx`, `McpConsole.jsx`, `SkillCredential.jsx`, `AssessmentStatus.jsx`, translation hooks and React runtime. Those controls run their real component handlers and render their actual state changes.
- The API import is replaced **only in this offline build** by `fixtures.js`, a synthetic in-memory adapter. There is no backend, database, device access, provider request or real signature verification. Scores are preset mock values, not a newly graded attempt. The prepared exam's first 38 answers and elapsed time are not shown; the demo operates its final two questions. The public mock credential is a compact four-topic fixture, not a claim that a live blueprint has precisely those four topics.
- Candidate/admin/company shells and review tables reuse the earlier demo's frontend-class templates. The exam room and setup are current-source-based DOM reconstructions, not the full live proctoring component: device/model outputs are simulated. Their structure, controls and status labels were checked against the current `Exam` and `GraphRAGExamRun` source. Report evidence and approval dialogs are local deterministic interactions. This is a **hybrid live-component / DOM simulation**, not a live server screen recording or a screenshot slideshow.
- Current application CSS is embedded from `styles.css`, `workspace.css`, `assessment.css`, `avatar.css`, `initial-exam-setup.css`, `exam-room.css`, `proctoring.css`, and the imported Copilot/MCP styles. Presentation-only overrides provide viewport framing, cursor/click feedback, the thin progress bar, PLAY/replay and the MOCK badge.
- One absolute animation-frame clock owns the 60,000 ms timeline; action durations are not accumulated with chained sleeps. Browser paint occurs on the next frame at the 60-second boundary. Source components, mock state, answers and modal states reset on replay.
- A restrictive content-security policy blocks networking and media access. No environment files, secrets, real CVs, production identities or answer keys were included. The admin reference shown in the report is a mock reviewer-only fixture, not a candidate API response.

### Executed verification

`node demo/standalone-2026-11-18/verify.mjs` passed in offline Chromium:

- Entire 60-second timeline **and a full replay**: 16 scenes, 36 simulated clicks, native React form changes, SQL text entry, review-note entry and mock query output.
- Final state: academic approved, honesty approved, learning resource started, Copilot draft approved, job application submitted, employer sharing enabled, employer drawer visible, replay visible.
- Logical duration exactly **60,000 ms**; scene order and final state asserted.
- **Zero JavaScript/console errors and zero external HTTP requests.** No audio, video or iframe element; no media capture permissions.
- Main workspace framing and scaled 1280×720 stage boundaries asserted.
- Sixteen current milestone screenshots plus a scaled end-state image saved under `verification/` and inspected for CV, setup, exam, pending/published results, reviewer modals, learning, Copilot, credential, MCP verification, jobs, consent and employer evidence. `verification.json` records the run. Earlier diagnostic captures may also be present; the JSON lists the current run's captures.

The **real-time 60-second browser check also passed**, including cursor alignment over every clicked control, both review gates, the final employer drawer, zero errors and zero external requests. Its result is recorded in `verification-live.json`.

These checks verify the **presentation**, not production integrations, model accuracy, live PostgreSQL, email, payments, provider credentials or deployed MCP connectivity. No production test claim is made. The backend suite was not rerun because no application source was changed and no commit is being made.

### Rebuild / retest (optional, repository dependencies already installed)

From the repository root:

```powershell
node demo/standalone-2026-11-18/build.mjs
node demo/standalone-2026-11-18/verify.mjs
node demo/standalone-2026-11-18/verify.mjs --live
```

Only the new `demo/standalone-2026-11-18/` directory is added. `git diff --stat` for existing tracked files remains empty. The older `demo/skillbridge-60s-demo.html` and its inspection report are untouched.
