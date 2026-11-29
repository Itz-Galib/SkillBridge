"""Initial hiring workflow APIs for TalentForge PRD."""
import json, time, uuid, os, re, secrets, csv, io, logging, base64
from contextlib import contextmanager
from typing import Annotated, Optional, List, Literal
from fastapi import APIRouter, Depends, HTTPException, UploadFile, File, Form, Response
from pydantic import BaseModel, ConfigDict, Field, ValidationError
from main import (current_user, one, allr, run, audit, QBYID, db, DATABASE_URL,
                  COOLDOWN_HOURS, MAX_ATTEMPTS_90D, profile_skill_entries,
                  attempt_evaluations, upsert_answer_evaluation,
                  recompute_attempt_scores, evaluation_view, require_verified_email,
                  IS_PRODUCTION, MFA_REQUIRED_ROLES, revoke_all_sessions)
import engine as E
from ai_providers import normalize_project
from content import RESOURCES, JOB, TAXONOMY
from urllib.parse import urlparse

router = APIRouter(tags=["hiring"])
log = logging.getLogger("skillbridge.enterprise")
# Candidate profile drafts are private until the candidate confirms.
run("""
CREATE TABLE IF NOT EXISTS candidate_profile_drafts (
    user_id INTEGER PRIMARY KEY,
    profile_json TEXT NOT NULL,
    status TEXT NOT NULL DEFAULT 'draft',
    method TEXT NOT NULL DEFAULT 'manual',
    document_id TEXT,
    created REAL NOT NULL,
    updated REAL NOT NULL,
    confirmed_at REAL
)
""")

def role_of(user):
    row = one("SELECT role FROM user_roles WHERE user_id=?", (user["id"],))
    return row["role"] if row else "candidate"

def require_role(user, *roles):
    if role_of(user) not in roles:
        raise HTTPException(403, "This action is not allowed for your account role")
    # AUTH-04: privileged roles must use MFA on a production deployment.
    if IS_PRODUCTION and role_of(user) in MFA_REQUIRED_ROLES and not user.get("_mfa_verified"):
        raise HTTPException(403, "mfa_enrollment_required")

def company_for(user):
    company = one("SELECT * FROM companies WHERE owner_user_id=?", (user["id"],))
    if company:
        return dict(company)
    # Membership lookup is tenant-scoped; company role alone never grants access.
    member = one("""SELECT c.* FROM companies c JOIN company_members m ON m.company_id=c.id
                    WHERE m.user_id=? AND m.status='active' LIMIT 1""", (user["id"],))
    if not member:
        raise HTTPException(409, "Your account is not connected to an organisation yet")
    return dict(member)

def _transaction():
    """One explicit write transaction: delegates to main.transaction()
    (BEGIN on PostgreSQL's autocommit pool, BEGIN IMMEDIATE on SQLite; any
    exception, including HTTPException, rolls everything back)."""
    import main as core
    return core.transaction()


def _notify(user_ids, kind, title, body="", link="", dedupe_key=None):
    """Best-effort in-app notification; never breaks the business decision."""
    try:
        import notification_center
        if isinstance(user_ids, (list, tuple, set)):
            return notification_center.notify_many(user_ids, kind, title, body, link, dedupe_key)
        return notification_center.notify(user_ids, kind, title, body, link, dedupe_key)
    except Exception:  # pragma: no cover - notify itself never raises
        log.warning("notification %s could not be queued", kind)
        return 0


def _company_member_ids(company_id, roles=("owner", "recruiter", "hiring_manager")):
    """Owner and active members holding one of ``roles`` in a company."""
    ids = set()
    company = one("SELECT owner_user_id FROM companies WHERE id=?", (company_id,))
    if company and "owner" in roles and company["owner_user_id"]:
        ids.add(company["owner_user_id"])
    member_roles = [r for r in roles if r != "owner"]
    if member_roles:
        placeholders = ",".join("?" for _ in member_roles)
        for row in allr(f"SELECT user_id FROM company_members WHERE company_id=? AND status='active' "
                        f"AND user_id IS NOT NULL AND company_role IN ({placeholders})",
                        (company_id, *member_roles)):
            ids.add(row["user_id"])
    return ids


def _company_owner_id(company_id):
    row = one("SELECT owner_user_id FROM companies WHERE id=?", (company_id,))
    return row["owner_user_id"] if row else None


def _page(limit, offset, default, maximum):
    """Clamp list pagination parameters (backward compatible defaults)."""
    try:
        limit = int(limit if limit is not None else default)
    except (TypeError, ValueError):
        limit = default
    try:
        offset = int(offset or 0)
    except (TypeError, ValueError):
        offset = 0
    return max(1, min(limit, maximum)), max(0, offset)


def _json_field(column, key):
    """Dialect-neutral SQL expression reading a top-level JSON text field."""
    if DATABASE_URL:
        return (f"(CASE WHEN {column} IS NULL OR {column}='' THEN NULL "
                f"ELSE ({column}::json->>'{key}') END)")
    return f"(CASE WHEN {column} IS NULL OR {column}='' THEN NULL ELSE CASE WHEN json_valid({column}) THEN json_extract({column},'$.{key}') END END)"


class CompanyProfile(BaseModel):
    name: str = Field(min_length=2, max_length=120)
    website: Optional[str] = Field(default=None, max_length=240)
class JobCreate(BaseModel):
    title: str = Field(min_length=3, max_length=140)
    description: str = Field(min_length=20, max_length=8000)
    location: str = Field(default="Remote", max_length=120)
    employment_type: str = Field(default="Full-time", max_length=40)
    skills: List[str] = Field(default_factory=list, max_length=30)
    publish: bool = False
class ShareResults(BaseModel):
    share: bool
class CompanyAssessmentCreate(BaseModel):
    title: str = Field(min_length=3, max_length=140)
    requirements: str = Field(min_length=10, max_length=5000)
    questions: List[dict] = Field(default_factory=list, max_length=100)
    job_id: Optional[str] = None


class ProfileModel(BaseModel):
    model_config = ConfigDict(extra="forbid")


Text100 = Annotated[str, Field(max_length=100)]
Text160 = Annotated[str, Field(max_length=160)]


class EducationItem(ProfileModel):
    institution: str = Field(default="", max_length=160)
    degree: str = Field(default="", max_length=160)
    field: str = Field(default="", max_length=160)
    location: str = Field(default="", max_length=160)
    start_year: str = Field(default="", max_length=10)
    end_year: str = Field(default="", max_length=10)
    grade: str = Field(default="", max_length=80)
    details: str = Field(default="", max_length=1000)

class ExperienceItem(ProfileModel):
    company: str = Field(default="", max_length=160)
    title: str = Field(default="", max_length=160)
    location: str = Field(default="", max_length=160)
    employment_type: str = Field(default="", max_length=60)
    start_date: str = Field(default="", max_length=20)
    end_date: str = Field(default="", max_length=20)
    current: bool = False
    duration_months: int = Field(default=0, ge=0, le=600)
    description: str = Field(default="", max_length=2000)
    achievements: List[Text160] = Field(default_factory=list, max_length=30)
    technologies: List[Text160] = Field(default_factory=list, max_length=30)

class ProjectItem(ProfileModel):
    name: str = Field(default="", max_length=160)
    url: str = Field(default="", max_length=300)
    description: str = Field(default="", max_length=2000)
    role: str = Field(default="", max_length=160)
    technologies: List[Text160] = Field(default_factory=list, max_length=30)
    start_date: str = Field(default="", max_length=40)
    end_date: str = Field(default="", max_length=40)

class SkillItem(ProfileModel):
    name: str = Field(default="", max_length=100)
    category: str = Field(default="", max_length=60)
    status: Literal["claimed"] = "claimed"

class CertificationItem(ProfileModel):
    name: str = Field(default="", max_length=180)
    issuer: str = Field(default="", max_length=160)
    issue_date: str = Field(default="", max_length=40)
    expiry_date: str = Field(default="", max_length=40)
    credential_id: str = Field(default="", max_length=120)
    credential_url: str = Field(default="", max_length=300)

class AchievementItem(ProfileModel):
    title: str = Field(default="", max_length=180)
    description: str = Field(default="", max_length=1000)
    date: str = Field(default="", max_length=40)

class LanguageItem(ProfileModel):
    name: str = Field(default="", max_length=100)
    proficiency: str = Field(default="", max_length=80)

class ReferenceItem(ProfileModel):
    name: str = Field(default="", max_length=120)
    relationship: str = Field(default="", max_length=80)
    email: str = Field(default="", max_length=254)
    phone: str = Field(default="", max_length=40)

class VolunteerItem(ProfileModel):
    organization: str = Field(default="", max_length=120)
    role: str = Field(default="", max_length=120)
    start_date: str = Field(default="", max_length=20)
    end_date: str = Field(default="", max_length=20)
    description: str = Field(default="", max_length=1000)

class CandidatePreferences(ProfileModel):
    job_types: List[Literal["Internship", "Full-time", "Part-time", "Contract", "Temporary"]] = Field(default_factory=list, max_length=5)
    work_mode: Literal["", "Any", "Remote", "Hybrid", "On-site"] = ""
    locations: List[Text100] = Field(default_factory=list, max_length=10)
    show_photo_to_employers: bool = False

class CandidateProfileUpdate(ProfileModel):
    name: str = Field(default="", max_length=120)
    email: str = Field(default="", max_length=254)
    headline: str = Field(default="", max_length=180)
    phone: str = Field(default="", max_length=40)
    location: str = Field(default="", max_length=160)
    summary: str = Field(default="", max_length=3000)
    linkedin: str = Field(default="", max_length=300)
    github: str = Field(default="", max_length=300)
    portfolio: str = Field(default="", max_length=300)
    education: List[EducationItem] = Field(default_factory=list, max_length=12)
    experience: List[ExperienceItem] = Field(default_factory=list, max_length=20)
    projects: List[ProjectItem] = Field(default_factory=list, max_length=20)
    skills: List[SkillItem] = Field(default_factory=list, max_length=80)
    certifications: List[CertificationItem] = Field(default_factory=list, max_length=30)
    achievements: List[AchievementItem] = Field(default_factory=list, max_length=30)
    languages: List[LanguageItem] = Field(default_factory=list, max_length=20)
    references: List[ReferenceItem] = Field(default_factory=list, max_length=20)
    volunteer: List[VolunteerItem] = Field(default_factory=list, max_length=20)
    preferences: CandidatePreferences = Field(default_factory=CandidatePreferences)

class CandidateProfileDraftInput(CandidateProfileUpdate):
    method: Optional[str] = None
    document_id: Optional[str] = None


def _profile_payload(body):
    data = body.model_dump(exclude={"method", "document_id"})
    data["preferences"]["locations"] = [
        value.strip() for value in data["preferences"]["locations"]
        if value.strip()
    ]

    return data


def _decode_profile_json(raw):
    profile = json.loads(raw or "{}")
    from ai_providers import empty_profile, normalize_profile, normalize_project

    canonical = {**empty_profile(), **profile}
    canonical["projects"] = [
        normalize_project(item)
        for item in canonical.get("projects", [])
        if isinstance(item, dict)
    ]
    preferences = canonical.get("preferences")
    show_photo_to_employers = (
        bool(preferences.get("show_photo_to_employers", False))
        if isinstance(preferences, dict) else False
    )
    if isinstance(preferences, dict):
        canonical["preferences"] = {
            key: preferences.get(key, default)
            for key, default in (
                ("job_types", []),
                ("work_mode", ""),
                ("locations", []),
            )
        }
        preferences = canonical["preferences"]
    if preferences == {
        "job_types": ["Internship", "Full-time"],
        "work_mode": "Any",
        "locations": [],
    }:
        canonical["preferences"] = {
            "job_types": [],
            "work_mode": "",
            "locations": [],
        }
    for skill in canonical.get("skills", []):
        if isinstance(skill, dict):
            skill["status"] = "claimed"
    normalized = normalize_profile({**canonical, "evidence": []})["profile"]
    normalized["preferences"]["show_photo_to_employers"] = show_photo_to_employers
    return normalized


@router.get("/api/candidate/profile/status")
def candidate_profile_status(user=Depends(current_user)):
    require_role(user, "candidate")

    # Existing profiles created before this feature are already confirmed.
    existing = one(
        "SELECT user_id FROM candidate_profiles WHERE user_id=?",
        (user["id"],),
    )

    if existing:
        return {
            "status": "confirmed",
            "method": "existing",
        }

    draft = one(
        """
        SELECT status, method
        FROM candidate_profile_drafts
        WHERE user_id=?
        """,
        (user["id"],),
    )

    if not draft:
        return {
            "status": "not_created",
            "method": None,
        }

    return {
        "status": draft["status"],
        "method": draft["method"],
    }


@router.get("/api/candidate/profile/draft")
def get_candidate_profile_draft(user=Depends(current_user)):
    require_role(user, "candidate")

    draft = one(
        """
        SELECT profile_json, status, method, document_id
        FROM candidate_profile_drafts
        WHERE user_id=?
        """,
        (user["id"],),
    )

    if not draft:
        raise HTTPException(404, "Profile draft not found")

    if draft["status"] != "draft":
        raise HTTPException(409, "This profile draft is no longer editable")

    extraction = []
    if draft["document_id"]:
        import cv_store

        extraction = cv_store.list_extractions(
            user["id"], draft["document_id"]
        )

    profile = _decode_profile_json(draft["profile_json"])
    profile["name"] = profile.get("name") or user["name"]
    profile["email"] = profile.get("email") or user["email"]
    from main import avatar_metadata, profile_completeness, profile_review_summary
    review = profile_review_summary(profile, extraction)
    return {
        **avatar_metadata(user["id"]),
        "status": draft["status"],
        "method": draft["method"],
        "document_id": draft["document_id"],
        "profile": profile,
        "extraction": review,
        "completeness": profile_completeness(profile),
    }


@router.put("/api/candidate/profile/draft")
def save_candidate_profile_draft(
    body: CandidateProfileDraftInput,
    user=Depends(current_user),
):
    require_role(user, "candidate")

    # Never allow a draft request to overwrite an already confirmed profile.
    existing = one(
        "SELECT user_id FROM candidate_profiles WHERE user_id=?",
        (user["id"],),
    )

    if existing:
        raise HTTPException(
            409,
            "Your profile is already confirmed. Use the profile update endpoint.",
        )

    previous = one(
        """
        SELECT method, document_id
        FROM candidate_profile_drafts
        WHERE user_id=?
        """,
        (user["id"],),
    )

    method = body.method or (
        previous["method"] if previous else "manual"
    )

    if method not in ("manual", "cv", "cv_ai", "cv_offline"):
        raise HTTPException(422, "Method must be manual or cv")

    document_id = (
        body.document_id
        if body.document_id is not None
        else (previous["document_id"] if previous else None)
    )

    profile = _profile_payload(body)
    profile["name"] = profile.get("name") or user["name"]
    profile["email"] = profile.get("email") or user["email"]

    if document_id:
        import cv_store

        if not cv_store.get_document(user["id"], document_id):
            raise HTTPException(422, "The selected CV document does not belong to this account")

    now = time.time()

    run(
        """
        INSERT INTO candidate_profile_drafts(
            user_id, profile_json, status, method,
            document_id, created, updated
        )
        VALUES (?, ?, 'draft', ?, ?, ?, ?)
        ON CONFLICT(user_id) DO UPDATE SET
            profile_json=excluded.profile_json,
            status='draft',
            method=excluded.method,
            document_id=excluded.document_id,
            updated=excluded.updated
        """,
        (
            user["id"],
            json.dumps(profile),
            method,
            document_id,
            now,
            now,
        ),
    )

    audit(user["id"], "candidate_profile_draft_saved", method)

    extraction = []
    if document_id:
        import cv_store

        extraction = cv_store.list_extractions(user["id"], document_id)
    from main import profile_completeness, profile_review_summary
    return {
        "ok": True,
        "status": "draft",
        "method": method,
        "completeness": profile_completeness(profile),
        "extraction": profile_review_summary(profile, extraction),
    }


@router.post("/api/candidate/profile/confirm")
def confirm_candidate_profile(user=Depends(current_user)):
    require_role(user, "candidate")

    existing = one(
        "SELECT user_id FROM candidate_profiles WHERE user_id=?",
        (user["id"],),
    )
    draft = one(
        """
        SELECT *
        FROM candidate_profile_drafts
        WHERE user_id=?
        """,
        (user["id"],),
    )

    if existing:
        if draft and draft["status"] == "confirmed":
            saved_profile = dict(one(
                "SELECT * FROM candidate_profiles WHERE user_id=?",
                (user["id"],),
            ))
            for key in ("skills", "experience", "projects"):
                saved_profile[key] = json.loads(saved_profile[key] or "[]")
            from main import sync_skill_journey
            sync_skill_journey(user["id"], saved_profile)
            return {
                "ok": True,
                "status": "confirmed",
                "message": "Candidate profile is already confirmed.",
            }
        raise HTTPException(409, "Profile is already confirmed")

    if not draft:
        raise HTTPException(404, "Profile draft not found")

    if draft["status"] != "draft":
        raise HTTPException(409, "Profile draft is not awaiting confirmation")

    try:
        profile = CandidateProfileUpdate.model_validate(
            _decode_profile_json(draft["profile_json"])
        ).model_dump()
    except ValidationError as exc:
        raise HTTPException(
            422,
            detail={
                "message": "The profile contains invalid fields.",
                "errors": exc.errors(),
            },
        ) from exc
    profile["name"] = profile["name"].strip() or user["name"]
    profile["email"] = profile.get("email") or user["email"]

    required_fields = {
        "education": ("institution",),
        "experience": ("company", "title"),
        "projects": ("name",),
        "skills": ("name",),
        "certifications": ("name",),
        "achievements": ("title",),
        "languages": ("name",),
        "references": ("name",),
        "volunteer": ("organization",),
    }
    incomplete = []
    for collection, fields in required_fields.items():
        for index, item in enumerate(profile[collection]):
            missing = [
                field for field in fields
                if not str(item.get(field) or "").strip()
            ]
            if missing:
                incomplete.append({
                    "field": f"{collection}[{index}]",
                    "missing": missing,
                })
    if incomplete:
        raise HTTPException(
            422,
            detail={
                "message": "Complete or remove the listed profile entries before confirming.",
                "fields": incomplete,
            },
        )

    # Require some meaningful profile information before publication.
    has_content = any([
        profile["headline"].strip(),
        profile["summary"].strip(),
        profile["location"].strip(),
        profile["education"],
        profile["experience"],
        profile["projects"],
        profile["skills"],
        profile["certifications"],
        profile["achievements"],
        profile["languages"],
        profile["volunteer"],
    ])

    if not has_content:
        raise HTTPException(
            422,
            "Please add some profile information before confirming.",
        )

    now = time.time()

    # Save the confirmed profile and update draft status in one transaction.
    from main import db, DATABASE_URL

    # main.transaction(): BEGIN on Postgres (autocommit pool) so FOR UPDATE is
    # held until COMMIT; BEGIN IMMEDIATE on SQLite.
    with _transaction() as conn:
        if DATABASE_URL:
            conn.execute(
                "SELECT id FROM users WHERE id=? FOR UPDATE",
                (user["id"],),
            ).fetchone()

        current = conn.execute(
            "SELECT user_id FROM candidate_profiles WHERE user_id=?",
            (user["id"],),
        ).fetchone()

        if current:
            current_draft = conn.execute(
                "SELECT status FROM candidate_profile_drafts WHERE user_id=?",
                (user["id"],),
            ).fetchone()
            if current_draft and current_draft["status"] == "confirmed":
                return {
                    "ok": True,
                    "status": "confirmed",
                    "message": "Candidate profile is already confirmed.",
                }
            raise HTTPException(409, "Profile is already confirmed")

        conn.execute(
            """
            INSERT INTO candidate_profiles(
                user_id, name, headline, phone, location, summary,
                linkedin, github, portfolio, education,
                experience, projects, skills, certifications,
                achievements, languages, email, profile_references,
                volunteer, preferences, updated
            )
            VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
            """,
            (
                user["id"],
                profile["name"],
                profile["headline"].strip(),
                profile["phone"].strip(),
                profile["location"].strip(),
                profile["summary"].strip(),
                profile["linkedin"].strip(),
                profile["github"].strip(),
                profile["portfolio"].strip(),
                json.dumps(profile["education"]),
                json.dumps(profile["experience"]),
                json.dumps([normalize_project(item) for item in profile["projects"]]),
                json.dumps(profile["skills"]),
                json.dumps(profile["certifications"]),
                json.dumps(profile["achievements"]),
                json.dumps(profile["languages"]),
                profile["email"].strip(),
                json.dumps(profile["references"]),
                json.dumps(profile["volunteer"]),
                json.dumps(profile["preferences"]),
                now,
            ),
        )

        conn.execute(
            """
            UPDATE candidate_profile_drafts
            SET status='confirmed', confirmed_at=?, updated=?
            WHERE user_id=?
            """,
            (now, now, user["id"]),
        )

    audit(user["id"], "candidate_profile_confirmed", draft["method"])
    from main import sync_skill_journey, avatar_metadata
    sync_skill_journey(user["id"], profile)

    return {
        "ok": True,
        "status": "confirmed",
        "message": "Candidate profile created successfully.",
        **avatar_metadata(user["id"]),
    }
@router.get("/api/candidate/profile")
def get_candidate_profile(user=Depends(current_user)):
    require_role(user, "candidate")
    row = one("SELECT * FROM candidate_profiles WHERE user_id=?", (user["id"],))
    cv = one("SELECT extracted,confirmed,source,redaction FROM profiles WHERE user_id=?", (user["id"],))
    result = {
        "user": {"name": user["name"], "email": user["email"]},
        "profile": {
            "name": user["name"],
            "email": user["email"],
            "headline": "", "phone": "", "location": "", "summary": "",
            "linkedin": "", "github": "", "portfolio": "",
            "education": [], "experience": [], "projects": [],
            "skills": [], "certifications": [], "achievements": [], "languages": [],
            "references": [], "volunteer": [],
            "preferences": {"job_types": [], "work_mode": "", "locations": []},
            "updated": None,
        },
        "cv": {"uploaded": bool(cv and cv["extracted"]), "source": cv["source"] if cv else None,
               "skills": json.loads(cv["confirmed"]) if cv and cv["confirmed"] else [],
               "extracted_skills": json.loads(cv["extracted"]) if cv and cv["extracted"] else [],
               "redaction": json.loads(cv["redaction"]) if cv and cv["redaction"] else {}},
    }
    from main import avatar_metadata
    result.update(avatar_metadata(user["id"]))
    if row:
        p = dict(row)
        for key in (
            "education", "experience", "projects", "skills",
            "certifications", "achievements", "languages", "preferences",
            "profile_references", "volunteer",
        ):
            p[key] = json.loads(p[key] or ("{}" if key == "preferences" else "[]"))
        p["references"] = p.pop("profile_references", [])
        p["projects"] = [normalize_project(item) for item in p["projects"] if isinstance(item, dict)]
        p["name"] = p.get("name") or user["name"]
        p["email"] = p.get("email") or user["email"]
        if p["preferences"] == {
            "job_types": ["Internship", "Full-time"],
            "work_mode": "Any",
            "locations": [],
        }:
            p["preferences"] = {
                "job_types": [],
                "work_mode": "",
                "locations": [],
            }
        result["profile"].update({k: p[k] for k in (
            "name", "email", "headline", "phone", "location", "summary", "linkedin", "github",
            "portfolio", "education", "experience", "projects", "skills",
            "certifications", "achievements", "languages", "references",
            "volunteer", "preferences", "updated"
        )})
    else:
        result["profile"]["email"] = user["email"]
        result["profile"]["references"] = []
        result["profile"]["volunteer"] = []
    from main import profile_completeness
    result["completeness"] = profile_completeness(result["profile"])
    return result

@router.put("/api/candidate/profile")
def update_candidate_profile(body: CandidateProfileUpdate, user=Depends(current_user)):
    require_role(user, "candidate")
    profile = _profile_payload(body)
    preferences = profile["preferences"]
    run("""INSERT INTO candidate_profiles(user_id,name,email,headline,phone,location,summary,linkedin,github,portfolio,education,experience,projects,skills,certifications,achievements,languages,profile_references,volunteer,preferences,updated)
           VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)
           ON CONFLICT(user_id) DO UPDATE SET name=excluded.name,headline=excluded.headline,phone=excluded.phone,location=excluded.location,
           summary=excluded.summary,linkedin=excluded.linkedin,github=excluded.github,portfolio=excluded.portfolio,
           education=excluded.education,experience=excluded.experience,projects=excluded.projects,
           skills=excluded.skills,certifications=excluded.certifications,achievements=excluded.achievements,
           email=excluded.email,languages=excluded.languages,profile_references=excluded.profile_references,
           volunteer=excluded.volunteer,preferences=excluded.preferences,updated=excluded.updated""",
        (user["id"],profile["name"].strip() or user["name"],profile["email"].strip() or user["email"],body.headline.strip(),body.phone.strip(),body.location.strip(),body.summary.strip(),
         body.linkedin.strip(),body.github.strip(),body.portfolio.strip(),
         json.dumps([x.model_dump() for x in body.education]),json.dumps([x.model_dump() for x in body.experience]),
         json.dumps([normalize_project(x.model_dump()) for x in body.projects]),
         json.dumps([x.model_dump() for x in body.skills]),
         json.dumps([x.model_dump() for x in body.certifications]),
         json.dumps([x.model_dump() for x in body.achievements]),
         json.dumps([x.model_dump() for x in body.languages]),
         json.dumps([x.model_dump() for x in body.references]),
         json.dumps([x.model_dump() for x in body.volunteer]),
         json.dumps(preferences),time.time()))
    audit(user["id"], "candidate_profile_updated")
    from main import avatar_metadata, profile_completeness, sync_skill_journey
    sync_skill_journey(user["id"], profile)
    return {
        "ok": True,
        "updated": time.time(),
        "completeness": profile_completeness(profile),
        **avatar_metadata(user["id"]),
    }


def _process_candidate_avatar(data: bytes) -> bytes:
    from PIL import Image, ImageOps, UnidentifiedImageError

    try:
        with Image.open(io.BytesIO(data)) as opened:
            if opened.format not in {"PNG", "JPEG", "WEBP"}:
                raise HTTPException(415, "Upload a PNG, JPEG or WebP image")
            if opened.width * opened.height > 16_000_000:
                raise HTTPException(413, "Image dimensions too large (max 16 megapixels)")
            opened.load()
            image = ImageOps.exif_transpose(opened)
            if image.mode in {"RGBA", "LA"} or (
                image.mode == "P" and "transparency" in image.info
            ):
                image = image.convert("RGBA")
            else:
                image = image.convert("RGB")
            image = ImageOps.fit(
                image,
                (512, 512),
                method=Image.Resampling.LANCZOS,
                centering=(0.5, 0.5),
            )
            output = io.BytesIO()
            image.save(output, format="WEBP", quality=85, method=6)
            return output.getvalue()
    except HTTPException:
        raise
    except (UnidentifiedImageError, OSError, ValueError, Image.DecompressionBombError) as exc:
        raise HTTPException(415, "The uploaded file is not a valid supported image") from exc


@router.post("/api/candidate/avatar")
def upload_candidate_avatar(file: UploadFile = File(...), user=Depends(current_user)):
    # Sync handler: FastAPI runs it in the threadpool, so the bounded read,
    # Pillow processing and storage I/O never block the event loop.
    require_role(user, "candidate")
    data = file.file.read(2 * 1024 * 1024 + 1)
    if len(data) > 2 * 1024 * 1024:
        raise HTTPException(413, "File too large (max 2 MB)")
    processed = _process_candidate_avatar(data)
    key = f"avatars/{user['id']}/{uuid.uuid4().hex}.webp"
    from storage import StorageError, get_storage
    storage = get_storage()
    try:
        storage.put(key, processed, "image/webp")
    except StorageError as exc:
        raise HTTPException(503, "Could not store the profile photo, please try again") from exc

    old = one("SELECT storage_key FROM candidate_avatars WHERE user_id=?", (user["id"],))
    updated = time.time()
    run(
        """INSERT INTO candidate_avatars(user_id,storage_key,content_type,updated)
           VALUES (?,?,?,?) ON CONFLICT(user_id) DO UPDATE SET
           storage_key=excluded.storage_key,content_type=excluded.content_type,
           updated=excluded.updated""",
        (user["id"], key, "image/webp", updated),
    )
    if old and old["storage_key"] != key:
        try:
            storage.delete(old["storage_key"])
        except StorageError as exc:
            log.error("Replaced avatar could not be deleted; orphaned key %s: %s", old["storage_key"], exc)
    return {"ok": True, "has_avatar": True, "avatar_updated": updated}


@router.get("/api/candidate/avatar")
def get_candidate_avatar(user=Depends(current_user)):
    require_role(user, "candidate")
    avatar = one(
        "SELECT storage_key,content_type FROM candidate_avatars WHERE user_id=?",
        (user["id"],),
    )
    if not avatar:
        raise HTTPException(404, "No profile photo is set")
    from storage import StorageError, StorageNotFound, get_storage
    try:
        image = get_storage().get(avatar["storage_key"])
    except StorageNotFound:
        # The file is gone for good (e.g. it lived on a wiped container disk).
        # Drop the dangling record so the workspace falls back to initials and
        # the candidate is asked to upload again, instead of failing forever.
        log.warning("Profile photo file missing for user %s; clearing stale record", user["id"])
        run("DELETE FROM candidate_avatars WHERE user_id=? AND storage_key=?", (user["id"], avatar["storage_key"]))
        raise HTTPException(404, "No profile photo is set")
    except StorageError as exc:
        raise HTTPException(503, "Could not load the profile photo, please try again") from exc
    return Response(content=image, media_type=avatar["content_type"], headers={"Cache-Control": "private, no-store"})


@router.delete("/api/candidate/avatar")
def delete_candidate_avatar(user=Depends(current_user)):
    require_role(user, "candidate")
    avatar = one("SELECT storage_key FROM candidate_avatars WHERE user_id=?", (user["id"],))
    if avatar:
        from storage import StorageError, get_storage
        try:
            get_storage().delete(avatar["storage_key"])
        except StorageError as exc:
            raise HTTPException(503, "Could not remove the profile photo, please try again") from exc
        run("DELETE FROM candidate_avatars WHERE user_id=?", (user["id"],))
    return {"ok": True, "has_avatar": False, "avatar_updated": None}


@router.get("/api/enterprise/me")
def enterprise_me(user=Depends(current_user)):
    from main import avatar_metadata
    return {"user":{"id":user["id"],"name":user["name"],"email":user["email"]},"role":role_of(user), **avatar_metadata(user["id"])}

@router.get("/api/jobs")
def public_jobs():
    rows=allr("SELECT j.id,j.title,j.description,j.location,j.employment_type,j.skills,j.status,j.is_mock,j.created,c.name AS company_name FROM jobs j JOIN companies c ON c.id=j.company_id WHERE j.status='published' ORDER BY j.created DESC")
    return {"items":[{**dict(r),"skills":json.loads(r["skills"]),"is_mock":bool(r["is_mock"])} for r in rows]}

@router.post("/api/company/profile")
def create_company_profile(body:CompanyProfile,user=Depends(current_user)):
    require_role(user,"company")
    current=one("SELECT id FROM companies WHERE owner_user_id=?",(user["id"],))
    if current:
        run("UPDATE companies SET name=?,website=? WHERE owner_user_id=?",(body.name.strip(),body.website,user["id"]))
    else:
        membership=one("SELECT id FROM company_members WHERE user_id=? AND status='active' LIMIT 1",(user["id"],))
        if membership:
            raise HTTPException(403,"Only the organisation owner can create or edit company identity details")
        run("INSERT INTO companies(id,owner_user_id,name,website,verified,created) VALUES (?,?,?,?,?,?)",(uuid.uuid4().hex,user["id"],body.name.strip(),body.website,0,time.time()))
    audit(user["id"],"company_profile_saved",body.name.strip())
    return {"ok":True,"company":dict(one("SELECT id,name,website,verified FROM companies WHERE owner_user_id=?",(user["id"],)))}

@router.post("/api/jobs")
def create_job(body:JobCreate,user=Depends(current_user)):
    require_role(user,"company"); company=company_for(user); require_company_permission(user, company, "owner", "recruiter")
    if not (company.get("name") or "").strip():
        raise HTTPException(409, "Create and save your company profile before creating jobs")
    if body.publish and not company["verified"]:
        raise HTTPException(403, "Company verification is required before publishing jobs")
    jid=uuid.uuid4().hex
    skills=list(dict.fromkeys(s.strip() for s in body.skills if s.strip()))
    # The legacy endpoint follows the same moderation policy as the new flow:
    # "publish" submits the job for platform review unless direct publishing
    # is explicitly enabled for this deployment.
    direct = os.getenv("ALLOW_DIRECT_JOB_PUBLISH", "false").lower() == "true"
    status = ("published" if direct else "pending_review") if body.publish else "draft"
    run("INSERT INTO jobs(id,company_id,title,description,location,employment_type,skills,status,is_mock,created) VALUES (?,?,?,?,?,?,?,?,?,?)",
        (jid,company["id"],body.title.strip(),body.description.strip(),body.location.strip(),body.employment_type.strip(),json.dumps(skills),status,0,time.time()))
    audit(user["id"],"job_created",jid)
    return {"id":jid,"status":status}

@router.get("/api/company/jobs")
def company_jobs(user=Depends(current_user)):
    require_role(user,"company"); company=company_for(user)
    rows=allr("SELECT * FROM jobs WHERE company_id=? ORDER BY created DESC",(company["id"],))
    items=[]
    for row in rows:
        item=dict(row); item["skills"]=json.loads(item["skills"] or "[]"); item["is_mock"]=bool(item["is_mock"])
        detail=one("SELECT details_json,revision,updated FROM job_details WHERE job_id=?",(item["id"],))
        item["details"]=json.loads(detail["details_json"]) if detail else {}
        item["revision"]=detail["revision"] if detail else 1
        items.append(item)
    return {"items":items}

@router.post("/api/jobs/{job_id}/apply")
def apply_to_job(job_id:str,user=Depends(current_user)):
    require_role(user,"candidate")
    require_verified_email(user)
    if not one("SELECT id FROM jobs WHERE id=? AND status='published'",(job_id,)): raise HTTPException(404,"Published job not found")
    existing=one("SELECT id FROM applications WHERE job_id=? AND candidate_id=?",(job_id,user["id"]))
    if existing: return {"application_id":existing["id"],"status":"already_applied"}
    aid=uuid.uuid4().hex
    run("INSERT INTO applications(id,job_id,candidate_id,status,results_shared,created) VALUES (?,?,?,?,?,?)",(aid,job_id,user["id"],"submitted",0,time.time()))
    audit(user["id"],"job_applied",job_id)
    job=one("SELECT title,company_id FROM jobs WHERE id=?",(job_id,))
    if job:
        _notify(_company_member_ids(job["company_id"]), "application_received",
                "New application for " + (job["title"] or "a job"),
                "A candidate applied. Review the application in your pipeline.",
                "company-applications", dedupe_key="application_received:" + aid)
    return {"application_id":aid,"status":"submitted"}

@router.get("/api/applications/mine")
def my_applications(user=Depends(current_user)):
    require_role(user,"candidate")
    rows=allr("""SELECT a.id AS application_id,a.status,a.results_shared,a.created,
                        a.interview_method,z.meeting_url,z.scheduled_at,z.note,
                        j.id AS job_id,j.title,j.location,j.employment_type,c.name AS company_name
                 FROM applications a
                 JOIN jobs j ON j.id=a.job_id
                 JOIN companies c ON c.id=j.company_id
                 LEFT JOIN zoom_details z ON z.application_id=a.id
                 WHERE a.candidate_id=? ORDER BY a.created DESC""",(user["id"],))
    items=[]
    for row in rows:
        item={**dict(row),"results_shared":bool(row["results_shared"]),
              "interview_method":row["interview_method"] or "none"}
        item["zoom"]=({"meeting_url":row["meeting_url"],"scheduled_at":row["scheduled_at"],
                       "note":row["note"]} if row["meeting_url"] else None)
        item.pop("meeting_url",None); item.pop("scheduled_at",None); item.pop("note",None)
        items.append(item)
    return {"items":items}

@router.put("/api/applications/{application_id}/share-results")
def share_results(application_id:str,body:ShareResults,user=Depends(current_user)):
    require_role(user,"candidate")
    if not one("SELECT id FROM applications WHERE id=? AND candidate_id=?",(application_id,user["id"])): raise HTTPException(404,"Application not found")
    run("UPDATE applications SET results_shared=? WHERE id=? AND candidate_id=?",(1 if body.share else 0,application_id,user["id"]))
    audit(user["id"],"application_results_sharing_changed",application_id)
    return {"application_id":application_id,"results_shared":body.share}


APPLICATION_TERMINAL_STAGES = {"withdrawn", "hired", "rejected", "closed", "offer_declined"}


class WithdrawApplication(BaseModel):
    reason: str = Field(default="", max_length=1000)


@router.post("/api/applications/{application_id}/withdraw")
def withdraw_application(application_id: str, body: Optional[WithdrawApplication] = None, user=Depends(current_user)):
    """The candidate withdraws their own application from any non-terminal stage."""
    require_role(user, "candidate")
    reason = (body.reason if body else "").strip()
    with _transaction() as conn:
        row = conn.execute("""SELECT a.id,a.status,j.company_id,j.title FROM applications a
                              JOIN jobs j ON j.id=a.job_id WHERE a.id=? AND a.candidate_id=?""",
                           (application_id, user["id"])).fetchone()
        if not row:
            raise HTTPException(404, "Application not found")
        if row["status"] in APPLICATION_TERMINAL_STAGES:
            raise HTTPException(409, "This application can no longer be withdrawn")
        conn.execute("UPDATE applications SET status='withdrawn' WHERE id=?", (application_id,))
        conn.execute("INSERT INTO application_history(id,application_id,company_id,actor_id,from_stage,to_stage,reason,created) VALUES (?,?,?,?,?,?,?,?)",
                     (uuid.uuid4().hex, application_id, row["company_id"], user["id"], row["status"], "withdrawn",
                      reason or "Withdrawn by the candidate", time.time()))
    audit(user["id"], "application_withdrawn", application_id + ":" + row["status"])
    _notify(_company_member_ids(row["company_id"]), "application_withdrawn",
            "A candidate withdrew from " + (row["title"] or "a job"),
            "The application was withdrawn by the candidate.", "company-applications",
            dedupe_key="application_withdrawn:" + application_id)
    return {"application_id": application_id, "from": row["status"], "status": "withdrawn"}

@router.get("/api/company/applications")
def company_applications(user=Depends(current_user)):
    require_role(user,"company"); company=company_for(user); require_company_permission(user, company, "owner", "recruiter", "hiring_manager")
    if not company["verified"]:
        raise HTTPException(403, "Company verification is required before accessing applicant records")
    rows=allr("SELECT a.id AS application_id,a.status,a.results_shared,a.created,a.shortlisted,a.interview_method,j.id AS job_id,j.title AS job_title,u.id AS candidate_id,u.name AS candidate_name FROM applications a JOIN jobs j ON j.id=a.job_id JOIN users u ON u.id=a.candidate_id WHERE j.company_id=? ORDER BY a.created DESC",(company["id"],))
    items=[]
    for row in rows:
        item=dict(row); item["results_shared"]=bool(item["results_shared"]); item["latest_assessment"]=None
        item["shortlisted"]=bool(item["shortlisted"]); item["interview_method"]=row["interview_method"] or "none"
        if item["results_shared"]:
            item["latest_assessment"]=company_assessment_summary(item["candidate_id"])
        items.append(item)
    return {"items":items}


def company_assessment_summary(candidate_id):
    """Recruiter-safe summary of a candidate's latest completed assessment.

    Scores appear only after human publication (assessment_workflow) and the
    integrity/trust label is never sent to a company (AGENTS.md). Shared by
    the applications list and the hiring copilot shortlist.
    """
    att=one("SELECT id,result,finished FROM attempts WHERE user_id=? AND status='done' ORDER BY finished DESC LIMIT 1",(candidate_id,))
    if not att or not att["result"]:
        return None
    import assessment_workflow as workflow
    try:
        result=workflow.candidate_summary(att["id"], json.loads(att["result"]))
    except (TypeError, ValueError):
        return None
    published=bool(result.get("finalized"))
    topics={}
    if published:
        topics={key:{"score":value.get("score"),"level":value.get("level")}
                for key,value in (result.get("topics") or {}).items() if isinstance(value,dict)}
    return {"attempt_id":att["id"],"overall":result.get("overall") if published else None,
            "level":result.get("level") if published else None,"topics":topics,
            "finished":att["finished"],"result_status":"published" if published else "awaiting_reviews"}

@router.post("/api/company/assessments")
def request_company_assessment(body:CompanyAssessmentCreate,user=Depends(current_user)):
    require_role(user,"company"); company=company_for(user); require_company_permission(user, company, "owner", "recruiter")
    if not company["verified"]:
        raise HTTPException(403, "Company verification is required before requesting assessments")
    if body.job_id and not one("SELECT id FROM jobs WHERE id=? AND company_id=?",(body.job_id,company["id"])): raise HTTPException(404,"Job not found for this company")
    aid=uuid.uuid4().hex
    run("INSERT INTO company_assessments(id,company_id,job_id,title,requirements,questions,status,created) VALUES (?,?,?,?,?,?,?,?)",(aid,company["id"],body.job_id,body.title.strip(),body.requirements.strip(),json.dumps(body.questions),"requested",time.time()))
    audit(user["id"],"company_assessment_requested",aid)
    return {"id":aid,"status":"requested"}

@router.get("/api/admin/overview")
def admin_overview(user=Depends(current_user)):
    admin_only(user,"overview")
    counts={"users":one("SELECT COUNT(*) AS n FROM users")["n"],"candidates":one("SELECT COUNT(*) AS n FROM user_roles WHERE role='candidate'")["n"],"companies":one("SELECT COUNT(*) AS n FROM companies")["n"],"jobs":one("SELECT COUNT(*) AS n FROM jobs")["n"],"applications":one("SELECT COUNT(*) AS n FROM applications")["n"],"attempts":one("SELECT COUNT(*) AS n FROM attempts")["n"],"assessment_requests":one("SELECT COUNT(*) AS n FROM company_assessments WHERE status='requested'")["n"]}
    return {"counts":counts,"demo_data":True,"note":"Counts may include explicitly labelled synthetic demo records."}

@router.get("/api/admin/users")
def admin_users(user=Depends(current_user), limit: int = 500, offset: int = 0):
    admin_only(user,"users_read")
    limit, offset = _page(limit, offset, 500, 500)
    rows=allr("SELECT u.id,u.name,u.email,COALESCE(r.role,'candidate') AS role,u.created FROM users u LEFT JOIN user_roles r ON r.user_id=u.id ORDER BY u.created DESC, u.id DESC LIMIT ? OFFSET ?",(limit,offset))
    total=one("SELECT COUNT(*) AS n FROM users")["n"]
    return {"items":[dict(r) for r in rows],"total":total,"limit":limit,"offset":offset}

@router.get("/api/admin/identity-reviews")
def admin_identity_reviews(user=Depends(current_user)):
    """Human review queue for CVs that did not clearly match the account (SB-004)."""
    admin_only(user, "identity_review")
    rows = allr(
        "SELECT r.id, r.user_id, r.status, r.signal, r.created, r.reviewed_at, r.note, "
        "r.reviewed_by, ru.name AS reviewed_by_name, "
        "u.name AS account_name, u.email AS account_email "
        "FROM identity_reviews r JOIN users u ON u.id=r.user_id "
        "LEFT JOIN users ru ON ru.id=r.reviewed_by "
        "ORDER BY CASE WHEN r.status='open' THEN 0 ELSE 1 END, r.created DESC LIMIT 200"
    )
    items = []
    for row in rows:
        item = dict(row)
        try:
            item["signal"] = json.loads(item["signal"] or "{}")
        except (TypeError, ValueError):
            item["signal"] = {}
        items.append(item)
    return {"items": items}


class IdentityReviewDecision(BaseModel):
    decision: str
    note: str = ""


# A cleared review is final; "superseded" is closed by a later matching CV.
IDENTITY_REVIEW_CLOSED = {"cleared", "superseded"}


@router.post("/api/admin/identity-reviews/{review_id}/decision")
def admin_identity_decision(review_id: str, body: IdentityReviewDecision, user=Depends(current_user)):
    admin_only(user, "identity_review")
    if body.decision not in ("cleared", "needs_review", "escalated"):
        raise HTTPException(422, "Decision must be cleared, needs_review or escalated")
    review = one("SELECT * FROM identity_reviews WHERE id=?", (review_id,))
    if not review:
        raise HTTPException(404, "Identity review not found")
    if review["status"] in IDENTITY_REVIEW_CLOSED:
        raise HTTPException(409, "This identity review is already closed")
    # Conditional update: a concurrent decision cannot re-open a closed review.
    closed = sorted(IDENTITY_REVIEW_CLOSED)
    placeholders = ",".join("?" for _ in closed)
    with _transaction() as conn:
        updated = conn.execute(
            "UPDATE identity_reviews SET status=?, reviewed_by=?, reviewed_at=?, note=? "
            "WHERE id=? AND status NOT IN (" + placeholders + ")",
            (body.decision, user["id"], time.time(), body.note[:1000], review_id, *closed))
        if getattr(updated, "rowcount", 1) == 0:
            raise HTTPException(409, "This identity review is already closed")
    audit(user["id"], "identity_review_" + body.decision, review_id)
    # Neutral wording only; the evidence and the reviewer's note stay internal.
    if body.decision == "cleared":
        _notify(review["user_id"], "identity_review_cleared", "Your CV check is complete",
                "No further action is needed for your CV.", "profile",
                dedupe_key="identity_review:" + review_id + ":cleared")
    elif body.decision == "needs_review":
        _notify(review["user_id"], "identity_review_action", "Please review your CV details",
                "Check that the CV on your profile is yours and up to date.", "profile",
                dedupe_key="identity_review:" + review_id + ":needs_review")
    return {"id": review_id, "status": body.decision}


@router.get("/api/admin/company-assessments")
def admin_company_assessments(user=Depends(current_user)):
    admin_only(user,"phase_two")
    rows=allr("SELECT a.id,a.title,a.requirements,a.questions,a.status,a.created,c.name AS company_name FROM company_assessments a JOIN companies c ON c.id=a.company_id ORDER BY a.created DESC")
    return {"items":[{**dict(r),"questions":json.loads(r["questions"])} for r in rows]}


# ---------------------------------------------------------------------------
# Company / recruiter workspace — PRD v2.0 implementation slice.
# These tables are tenant-scoped and intentionally keep candidate evidence
# separate from recruiter notes and assessment integrity data.
def ensure_company_workspace_schema():
    statements = [
        """CREATE TABLE IF NOT EXISTS company_verification (
            company_id TEXT PRIMARY KEY, legal_name TEXT NOT NULL, country TEXT NOT NULL,
            business_id TEXT NOT NULL DEFAULT '', evidence_note TEXT NOT NULL DEFAULT '',
            status TEXT NOT NULL DEFAULT 'pending_review', decision_reason TEXT NOT NULL DEFAULT '',
            submitted_at REAL NOT NULL, reviewed_at REAL, reviewed_by INTEGER)""",
        """CREATE TABLE IF NOT EXISTS job_details (
            job_id TEXT PRIMARY KEY, details_json TEXT NOT NULL DEFAULT '{}',
            revision INTEGER NOT NULL DEFAULT 1, updated REAL NOT NULL)""",
        """CREATE TABLE IF NOT EXISTS job_revisions (
            id TEXT PRIMARY KEY, job_id TEXT NOT NULL, revision INTEGER NOT NULL,
            snapshot_json TEXT NOT NULL, actor_id INTEGER NOT NULL, created REAL NOT NULL)""",
        """CREATE TABLE IF NOT EXISTS application_notes (
            id TEXT PRIMARY KEY, application_id TEXT NOT NULL, company_id TEXT NOT NULL,
            author_id INTEGER NOT NULL, body TEXT NOT NULL, created REAL NOT NULL)""",
        """CREATE TABLE IF NOT EXISTS application_history (
            id TEXT PRIMARY KEY, application_id TEXT NOT NULL, company_id TEXT NOT NULL,
            actor_id INTEGER NOT NULL, from_stage TEXT NOT NULL, to_stage TEXT NOT NULL,
            reason TEXT NOT NULL DEFAULT '', created REAL NOT NULL)""",
        """CREATE TABLE IF NOT EXISTS company_members (
            id TEXT PRIMARY KEY, company_id TEXT NOT NULL, user_id INTEGER,
            email TEXT NOT NULL, company_role TEXT NOT NULL, status TEXT NOT NULL DEFAULT 'invited',
            invite_token TEXT NOT NULL, created REAL NOT NULL, UNIQUE(company_id,email))""",
        """CREATE TABLE IF NOT EXISTS phase_two_invites (
            id TEXT PRIMARY KEY, company_id TEXT NOT NULL, job_id TEXT NOT NULL,
            application_id TEXT NOT NULL, title TEXT NOT NULL, requirements TEXT NOT NULL,
            config_json TEXT NOT NULL, version INTEGER NOT NULL DEFAULT 1,
            status TEXT NOT NULL DEFAULT 'pending_platform_review', deadline TEXT NOT NULL DEFAULT '',
            created REAL NOT NULL, updated REAL NOT NULL)"""
    ]
    for statement in statements:
        run(statement)
    # Hot-path indexes for tenant-scoped hiring queries (idempotent).
    for index_sql in (
        "CREATE INDEX IF NOT EXISTS idx_applications_candidate ON applications(candidate_id, created)",
        "CREATE INDEX IF NOT EXISTS idx_applications_job ON applications(job_id, status)",
        "CREATE INDEX IF NOT EXISTS idx_jobs_company_status ON jobs(company_id, status)",
        "CREATE INDEX IF NOT EXISTS idx_jobs_status_created ON jobs(status, created)",
        "CREATE INDEX IF NOT EXISTS idx_companies_owner ON companies(owner_user_id)",
        "CREATE INDEX IF NOT EXISTS idx_company_members_company ON company_members(company_id, status)",
        "CREATE INDEX IF NOT EXISTS idx_company_members_user ON company_members(user_id, status)",
        "CREATE INDEX IF NOT EXISTS idx_company_members_token ON company_members(invite_token)",
        "CREATE INDEX IF NOT EXISTS idx_application_history_app ON application_history(application_id, created)",
        "CREATE INDEX IF NOT EXISTS idx_application_notes_app ON application_notes(application_id, created)",
        "CREATE INDEX IF NOT EXISTS idx_job_revisions_job ON job_revisions(job_id, revision)",
        "CREATE INDEX IF NOT EXISTS idx_phase_two_company ON phase_two_invites(company_id, created)",
        "CREATE INDEX IF NOT EXISTS idx_phase_two_application ON phase_two_invites(application_id, status)",
        "CREATE INDEX IF NOT EXISTS idx_identity_reviews_user ON identity_reviews(user_id, status)",
    ):
        try:
            run(index_sql)
        except Exception:
            log.warning("Index could not be created: %s", index_sql.split(" ON ")[0])

ensure_company_workspace_schema()


def company_for_access(user):
    require_role(user, "company")
    company = one("SELECT * FROM companies WHERE owner_user_id=?", (user["id"],))
    if company:
        return dict(company)
    member = one("""SELECT c.* FROM companies c JOIN company_members m ON m.company_id=c.id
                    WHERE m.user_id=? AND m.status='active' LIMIT 1""", (user["id"],))
    if not member:
        raise HTTPException(409, "Your account is not connected to an organisation yet")
    return dict(member)


def company_role_for(user, company):
    if company["owner_user_id"] == user["id"]:
        return "owner"
    member = one("SELECT company_role FROM company_members WHERE company_id=? AND user_id=? AND status='active'",
                 (company["id"], user["id"]))
    return member["company_role"] if member else None


def require_company_permission(user, company, *roles):
    role = company_role_for(user, company)
    if role not in roles:
        raise HTTPException(403, "Your organisation role does not allow this action")
    return role


# Job posting is gated on the company profile existing (registered) and on
# platform verification. Drafts are allowed for registered companies that are
# still awaiting review, but nothing can be published until verification passes.
def company_job_eligibility(company):
    verification = one(
        "SELECT status,decision_reason FROM company_verification WHERE company_id=?",
        (company["id"],),
    )
    verification_status = verification["status"] if verification else "not_submitted"
    rejection_reason = verification["decision_reason"] if verification else ""
    registered = bool((company.get("name") or "").strip())
    verified = registered and bool(company.get("verified")) and verification_status == "verified"
    if not registered:
        reason = "Create and save your company profile before creating jobs."
    elif verification_status == "rejected":
        reason = rejection_reason or "Company verification was rejected. Update and resubmit verification."
    elif verification_status == "pending_review":
        reason = "Your company is awaiting verification. You can save drafts, but publishing is locked."
    elif not verified:
        reason = "Verify your company before publishing jobs."
    else:
        reason = ""
    return {
        "registered": registered,
        "verification_status": verification_status,
        "verified": verified,
        "can_create_draft": registered and verification_status != "rejected",
        "can_publish": verified,
        "reason": reason,
    }


def require_job_creation_eligibility(company):
    eligibility = company_job_eligibility(company)
    if not eligibility["registered"]:
        raise HTTPException(409, "Create and save your company profile before creating jobs")
    if eligibility["verification_status"] == "rejected":
        raise HTTPException(403, eligibility["reason"])
    return eligibility


def company_job(company_id, job_id):
    row = one("SELECT * FROM jobs WHERE id=? AND company_id=?", (job_id, company_id))
    if not row:
        raise HTTPException(404, "Job not found")
    return dict(row)


class CompanyVerificationInput(BaseModel):
    legal_name: str = Field(min_length=2, max_length=180)
    country: str = Field(min_length=2, max_length=80)
    business_id: str = Field(default="", max_length=100)
    evidence_note: str = Field(min_length=10, max_length=2000)


class CompanyJobInput(BaseModel):
    title: str = Field(min_length=3, max_length=140)
    description: str = Field(min_length=20, max_length=8000)
    location: str = Field(default="Remote", max_length=120)
    employment_type: str = Field(default="Full-time", max_length=40)
    work_mode: str = Field(default="Remote", max_length=30)
    experience_level: str = Field(default="Any", max_length=40)
    salary_min: Optional[int] = Field(default=None, ge=0)
    salary_max: Optional[int] = Field(default=None, ge=0)
    salary_currency: str = Field(default="BDT", max_length=8)
    deadline: str = Field(default="", max_length=30)
    required_skills: List[str] = Field(default_factory=list, max_length=30)
    preferred_skills: List[str] = Field(default_factory=list, max_length=30)
    eligibility: str = Field(default="", max_length=2000)
    hard_requirements: List[str] = Field(default_factory=list, max_length=20)
    match_weights: dict = Field(default_factory=dict)


class CompanyJobStatus(BaseModel):
    status: str
    reason: str = Field(default="", max_length=1000)


class ApplicationStageUpdate(BaseModel):
    stage: str
    reason: str = Field(default="", max_length=1000)


class RecruiterNote(BaseModel):
    body: str = Field(min_length=2, max_length=3000)


class TeamInviteInput(BaseModel):
    email: str = Field(min_length=5, max_length=254)
    role: str


class TeamRoleUpdate(BaseModel):
    role: str


class PhaseTwoInviteInput(BaseModel):
    title: str = Field(min_length=3, max_length=140)
    requirements: str = Field(min_length=10, max_length=5000)
    syllabus: List[str] = Field(default_factory=list, max_length=40)
    question_types: List[str] = Field(default_factory=list, max_length=8)
    duration_minutes: int = Field(default=60, ge=10, le=360)
    difficulty: dict = Field(default_factory=lambda: {"easy": 30, "medium": 50, "hard": 20})
    rubric: List[dict] = Field(default_factory=list, max_length=30)
    deadline: str = Field(default="", max_length=30)
    allowed_resources: List[str] = Field(default_factory=list, max_length=20)
    attempt_count: int = Field(default=1, ge=1, le=3)
    integrity_mode: str = Field(default="light")
    accommodations: str = Field(default="", max_length=1000)
    credit_cost: int = Field(default=0, ge=0, le=10000)


@router.get("/api/company/workspace")
def company_workspace(user=Depends(current_user)):
    company = company_for_access(user)
    role = company_role_for(user, company)
    jobs = allr("SELECT status,COUNT(*) AS n FROM jobs WHERE company_id=? GROUP BY status", (company["id"],))
    apps = allr("""SELECT a.status,COUNT(*) AS n FROM applications a JOIN jobs j ON j.id=a.job_id
                   WHERE j.company_id=? GROUP BY a.status""", (company["id"],))
    verification = one("SELECT status,decision_reason,submitted_at,reviewed_at FROM company_verification WHERE company_id=?",
                       (company["id"],))
    recent = allr("""SELECT a.id AS application_id,a.status,a.created,j.title AS job_title,u.name AS candidate_name
                     FROM applications a JOIN jobs j ON j.id=a.job_id JOIN users u ON u.id=a.candidate_id
                     WHERE j.company_id=? ORDER BY a.created DESC LIMIT 6""", (company["id"],)) if company["verified"] and role in ("owner", "recruiter", "hiring_manager") else []
    return {
        "company": {"id": company["id"], "name": company["name"], "website": company["website"] or "",
                    "verified": bool(company["verified"]), "role": role},
        "verification": dict(verification) if verification else {"status": "not_submitted", "decision_reason": ""},
        "jobs": {r["status"]: r["n"] for r in jobs},
        "applications": {r["status"]: r["n"] for r in apps},
        "recent_applications": [dict(r) for r in recent],
        "job_eligibility": company_job_eligibility(company),
        "permissions": {"manage_company": role == "owner", "manage_team": role == "owner",
                        "manage_jobs": role in ("owner", "recruiter"), "manage_pipeline": role in ("owner", "recruiter", "hiring_manager"),
                        "view_reports": role in ("owner", "recruiter", "hiring_manager", "viewer")}
    }


@router.get("/api/company/verification")
def get_company_verification(user=Depends(current_user)):
    company = company_for_access(user)
    row = one("SELECT legal_name,country,business_id,evidence_note,status,decision_reason,submitted_at,reviewed_at FROM company_verification WHERE company_id=?",
              (company["id"],))
    return {"company": {"name": company["name"], "website": company["website"] or "", "verified": bool(company["verified"])},
            "verification": dict(row) if row else {"status": "not_submitted"}}


@router.post("/api/company/verification")
def submit_company_verification(body: CompanyVerificationInput, user=Depends(current_user)):
    company = company_for_access(user)
    require_company_permission(user, company, "owner")
    now = time.time()
    run("""INSERT INTO company_verification(company_id,legal_name,country,business_id,evidence_note,status,decision_reason,submitted_at,reviewed_at,reviewed_by)
           VALUES (?,?,?,?,?,'pending_review','',?,NULL,NULL)
           ON CONFLICT(company_id) DO UPDATE SET legal_name=excluded.legal_name,country=excluded.country,
           business_id=excluded.business_id,evidence_note=excluded.evidence_note,status='pending_review',
           decision_reason='',submitted_at=excluded.submitted_at,reviewed_at=NULL,reviewed_by=NULL""",
        (company["id"], body.legal_name.strip(), body.country.strip(), body.business_id.strip(), body.evidence_note.strip(), now))
    run("UPDATE companies SET verified=0 WHERE id=?", (company["id"],))
    audit(user["id"], "company_verification_submitted", company["id"])
    return {"status": "pending_review", "message": "Verification request submitted for review."}


@router.post("/api/company/jobs")
def create_company_job(body: CompanyJobInput, user=Depends(current_user)):
    company = company_for_access(user)
    require_company_permission(user, company, "owner", "recruiter")
    eligibility = require_job_creation_eligibility(company)
    if body.salary_min is not None and body.salary_max is not None and body.salary_max < body.salary_min:
        raise HTTPException(422, "Salary maximum must be greater than salary minimum")
    jid, now = uuid.uuid4().hex, time.time()
    skills = list(dict.fromkeys([s.strip() for s in body.required_skills + body.preferred_skills if s.strip()]))
    details = body.model_dump()
    run("""INSERT INTO jobs(id,company_id,title,description,location,employment_type,skills,status,is_mock,created)
           VALUES (?,?,?,?,?,?,?,?,?,?)""",
        (jid, company["id"], body.title.strip(), body.description.strip(), body.location.strip(),
         body.employment_type.strip(), json.dumps(skills), "draft", 0, now))
    run("INSERT INTO job_details(job_id,details_json,revision,updated) VALUES (?,?,1,?)", (jid, json.dumps(details), now))
    snapshot = {"title": body.title, "description": body.description, **details, "status": "draft"}
    run("INSERT INTO job_revisions(id,job_id,revision,snapshot_json,actor_id,created) VALUES (?,?,?,?,?,?)",
        (uuid.uuid4().hex, jid, 1, json.dumps(snapshot), user["id"], now))
    audit(user["id"], "company_job_created", jid)
    return {"id": jid, "status": "draft", "revision": 1, "eligibility": eligibility}


@router.patch("/api/company/jobs/{job_id}")
def update_company_job(job_id: str, body: CompanyJobInput, user=Depends(current_user)):
    company = company_for_access(user)
    require_company_permission(user, company, "owner", "recruiter")
    job = company_job(company["id"], job_id)
    if job["status"] not in ("draft", "needs_changes", "paused"):
        raise HTTPException(409, "Only draft, needs-changes or paused jobs can be edited")
    if body.salary_min is not None and body.salary_max is not None and body.salary_max < body.salary_min:
        raise HTTPException(422, "Salary maximum must be greater than salary minimum")
    now = time.time()
    old = one("SELECT revision FROM job_details WHERE job_id=?", (job_id,))
    revision = (old["revision"] if old else 1) + 1
    skills = list(dict.fromkeys([s.strip() for s in body.required_skills + body.preferred_skills if s.strip()]))
    run("UPDATE jobs SET title=?,description=?,location=?,employment_type=?,skills=? WHERE id=? AND company_id=?",
        (body.title.strip(), body.description.strip(), body.location.strip(), body.employment_type.strip(), json.dumps(skills), job_id, company["id"]))
    run("""INSERT INTO job_details(job_id,details_json,revision,updated) VALUES (?,?,?,?)
           ON CONFLICT(job_id) DO UPDATE SET details_json=excluded.details_json,revision=excluded.revision,updated=excluded.updated""",
        (job_id, json.dumps(body.model_dump()), revision, now))
    snapshot = {"title": body.title, "description": body.description, **body.model_dump(), "status": job["status"]}
    run("INSERT INTO job_revisions(id,job_id,revision,snapshot_json,actor_id,created) VALUES (?,?,?,?,?,?)",
        (uuid.uuid4().hex, job_id, revision, json.dumps(snapshot), user["id"], now))
    audit(user["id"], "company_job_updated", job_id)
    return {"id": job_id, "revision": revision, "status": job["status"]}


@router.post("/api/company/jobs/{job_id}/publish")
def publish_company_job(job_id: str, user=Depends(current_user)):
    require_verified_email(user)
    company = company_for_access(user)
    require_company_permission(user, company, "owner", "recruiter")
    job = company_job(company["id"], job_id)
    eligibility = company_job_eligibility(company)
    if not eligibility["can_publish"]:
        raise HTTPException(403, eligibility["reason"] or "Company verification is required before a job can be published")
    if job["status"] not in ("draft", "needs_changes", "paused"):
        raise HTTPException(409, "This job cannot be submitted from its current state")
    direct = os.getenv("ALLOW_DIRECT_JOB_PUBLISH", "false").lower() == "true"
    status = "published" if direct else "pending_review"
    run("UPDATE jobs SET status=? WHERE id=? AND company_id=?", (status, job_id, company["id"]))
    audit(user["id"], "company_job_submitted", job_id)
    return {"id": job_id, "status": status, "direct_publish_policy": direct}


@router.post("/api/company/jobs/{job_id}/status")
def change_company_job_status(job_id: str, body: CompanyJobStatus, user=Depends(current_user)):
    company = company_for_access(user)
    require_company_permission(user, company, "owner", "recruiter")
    job = company_job(company["id"], job_id)
    allowed = {"paused", "closed", "draft"}
    if body.status not in allowed:
        raise HTTPException(422, "Status must be paused, closed or draft")
    if body.status == "draft" and job["status"] not in ("paused", "needs_changes"):
        raise HTTPException(409, "Only paused or needs-changes jobs can return to draft")
    run("UPDATE jobs SET status=? WHERE id=? AND company_id=?", (body.status, job_id, company["id"]))
    audit(user["id"], "company_job_status_changed", job_id + ":" + body.status + ":" + body.reason)
    return {"id": job_id, "status": body.status}


@router.get("/api/company/analytics")
def company_analytics(user=Depends(current_user)):
    company = company_for_access(user)
    require_company_permission(user, company, "owner", "recruiter", "hiring_manager", "viewer")
    totals = {
        "jobs": one("SELECT COUNT(*) AS n FROM jobs WHERE company_id=?", (company["id"],))["n"],
        "published_jobs": one("SELECT COUNT(*) AS n FROM jobs WHERE company_id=? AND status='published'", (company["id"],))["n"],
        "applicants": one("""SELECT COUNT(*) AS n FROM applications a JOIN jobs j ON j.id=a.job_id
                             WHERE j.company_id=?""", (company["id"],))["n"],
        "shared_results": one("""SELECT COUNT(*) AS n FROM applications a JOIN jobs j ON j.id=a.job_id
                                 WHERE j.company_id=? AND a.results_shared=1""", (company["id"],))["n"]
    }
    stages = allr("""SELECT a.status,COUNT(*) AS n FROM applications a JOIN jobs j ON j.id=a.job_id
                     WHERE j.company_id=? GROUP BY a.status ORDER BY n DESC""", (company["id"],))
    job_performance = allr("""SELECT j.id,j.title,j.status,COUNT(a.id) AS applicants FROM jobs j
                              LEFT JOIN applications a ON a.job_id=j.id WHERE j.company_id=?
                              GROUP BY j.id,j.title,j.status ORDER BY applicants DESC,j.created DESC""", (company["id"],))
    return {"totals": totals, "stages": [dict(r) for r in stages], "jobs": [dict(r) for r in job_performance]}


@router.get("/api/admin/candidates/{user_id}")
def admin_candidate_detail(user_id: int, user=Depends(current_user)):
    """Everything an administrator needs to review one candidate in one place."""
    admin_only(user, "users_read")
    # Integrity labels are shown only to staff who may review integrity.
    show_integrity = has_admin_scope(user, "integrity_review")
    target = one("SELECT id,name,email,created,email_verified,mfa_enabled FROM users WHERE id=?", (user_id,))
    if not target:
        raise HTTPException(404, "Candidate not found")
    roles = [r["role"] for r in allr("SELECT role FROM user_roles WHERE user_id=?", (user_id,))]
    profile_row = one("SELECT * FROM candidate_profiles WHERE user_id=?", (user_id,))
    profile = dict(profile_row) if profile_row else None
    if profile:
        for key in ("skills", "experience", "projects", "education", "certifications",
                    "achievements", "languages", "profile_references", "volunteer", "preferences"):
            if key in profile and isinstance(profile[key], str):
                try:
                    profile[key] = json.loads(profile[key] or "[]")
                except (TypeError, ValueError):
                    profile[key] = [] if key != "preferences" else {}
    journey = one("SELECT redacted,extracted,source,confirmed,identity FROM profiles WHERE user_id=?", (user_id,))
    journey_view = {}
    if journey:
        journey_view = {"source": journey["source"], "redacted_preview": (journey["redacted"] or "")[:2000]}
        for key in ("extracted", "confirmed", "identity"):
            try:
                journey_view[key] = json.loads(journey[key]) if journey[key] else None
            except (TypeError, ValueError):
                journey_view[key] = None

    import cv_store
    documents = cv_store.list_documents(user_id)
    latest_pdf = cv_store.latest_pdf(user_id)

    attempts = []
    for row in allr("SELECT id,kind,status,started,finished,result FROM attempts WHERE user_id=? "
                    "ORDER BY finished DESC, started DESC", (user_id,)):
        result = {}
        if row["result"]:
            try:
                result = json.loads(row["result"])
            except (TypeError, ValueError):
                result = {}
        review = one("SELECT decision,reason FROM admin_attempt_reviews WHERE attempt_id=?", (row["id"],))
        attempts.append({
            "attempt_id": row["id"], "kind": row["kind"], "status": row["status"],
            "started": row["started"], "finished": row["finished"],
            "overall": result.get("overall"), "level": result.get("level"),
            "trust": result.get("trust") if show_integrity else None, "topics": result.get("topics", {}),
            "review": dict(review) if review else None,
        })

    passports = []
    for row in allr("SELECT id,payload,created,revoked FROM passports WHERE user_id=? ORDER BY created DESC", (user_id,)):
        payload = {}
        try:
            payload = json.loads(row["payload"] or "{}")
        except (TypeError, ValueError):
            payload = {}
        passports.append({
            "pid": row["id"], "created": row["created"], "revoked": bool(row["revoked"]),
            "issued": payload.get("issued"), "expires": payload.get("expires"),
            "holder": payload.get("holder"), "skills": payload.get("skills", []),
            "uplift": payload.get("uplift"), "public_url": f"/#/p/{row['id']}",
        })

    applications = [dict(r) for r in allr(
        "SELECT a.id,a.status,a.results_shared,a.created,j.title AS job_title,c.name AS company_name "
        "FROM applications a JOIN jobs j ON j.id=a.job_id JOIN companies c ON c.id=j.company_id "
        "WHERE a.candidate_id=? ORDER BY a.created DESC", (user_id,))]

    audit(user["id"], "admin_candidate_viewed", user_id)
    return {
        "user": {**dict(target), "roles": roles},
        "profile": profile,
        "journey": journey_view,
        "cv": {
            "documents": documents,
            "has_pdf": bool(latest_pdf),
            "filename": latest_pdf["filename"] if latest_pdf else None,
            "size_bytes": latest_pdf["size_bytes"] if latest_pdf else None,
            "uploaded": latest_pdf["created"] if latest_pdf else None,
            "pdf_url": f"/api/admin/candidates/{user_id}/cv" if latest_pdf else None,
        },
        "attempts": attempts,
        "passports": passports,
        "applications": [{**a, "results_shared": bool(a["results_shared"])} for a in applications],
    }


@router.get("/api/admin/candidates/{user_id}/cv")
def admin_candidate_cv(user_id: int, document_id: Optional[str] = None, user=Depends(current_user)):
    """Stream the stored PDF of a candidate's CV to an administrator."""
    admin_only(user, "users_read")
    import cv_store
    doc = (cv_store.latest_pdf_for_document(user_id, document_id) if document_id
           else cv_store.latest_pdf(user_id))
    if not doc:
        raise HTTPException(404, "No CV PDF is stored for this candidate")
    audit(user["id"], "admin_cv_viewed", f"{user_id}:{doc['id']}")
    return Response(
        content=doc["data"],
        media_type="application/pdf",
        headers={
            "Content-Disposition": f'inline; filename="cv-{user_id}-{doc["id"][:8]}.pdf"',
            "Cache-Control": "private, no-store",
        },
    )


@router.get("/api/company/applications/{application_id}/cv")
def company_application_cv(application_id: str, user=Depends(current_user)):
    """A company may read the CV of a candidate who applied to its own job."""
    company = company_for_access(user)
    require_company_permission(user, company, "owner", "recruiter", "hiring_manager")
    if not company["verified"]:
        raise HTTPException(403, "Company verification is required before accessing applicant records")
    row = one("""SELECT a.candidate_id FROM applications a JOIN jobs j ON j.id=a.job_id
                 WHERE a.id=? AND j.company_id=?""", (application_id, company["id"]))
    if not row:
        raise HTTPException(404, "Application not found")
    import cv_store
    doc = cv_store.latest_pdf(row["candidate_id"])
    if not doc:
        raise HTTPException(404, "This candidate has not uploaded a CV")
    audit(user["id"], "company_cv_viewed", f"{application_id}:{doc['id']}")
    return Response(
        content=doc["data"],
        media_type="application/pdf",
        headers={
            "Content-Disposition": f'inline; filename="application-{application_id[:8]}-cv.pdf"',
            "Cache-Control": "private, no-store",
        },
    )


@router.get("/api/company/applications/{application_id}")
def company_application_detail(application_id: str, user=Depends(current_user)):
    company = company_for_access(user)
    require_company_permission(user, company, "owner", "recruiter", "hiring_manager")
    if not company["verified"]:
        raise HTTPException(403, "Company verification is required before accessing applicant records")
    row = one("""SELECT a.id AS application_id,a.status,a.results_shared,a.created,
                 a.shortlisted,a.interview_method,j.id AS job_id,j.title AS job_title,
                 j.skills AS job_skills,u.id AS candidate_id,u.name AS candidate_name
                 FROM applications a JOIN jobs j ON j.id=a.job_id JOIN users u ON u.id=a.candidate_id
                 WHERE a.id=? AND j.company_id=?""", (application_id, company["id"]))
    if not row:
        raise HTTPException(404, "Application not found")
    item = dict(row)
    item["results_shared"] = bool(item["results_shared"])
    item["shortlisted"] = bool(item.get("shortlisted"))
    item["interview_method"] = item.get("interview_method") or "none"
    import cv_store
    cv_doc = cv_store.latest_pdf(item["candidate_id"])
    # The candidate applied to this company's job, so their CV is available to
    # this workspace only (never to other companies).
    item["candidate_cv"] = {
        "available": bool(cv_doc),
        "filename": cv_doc["filename"] if cv_doc else None,
        "uploaded": cv_doc["created"] if cv_doc else None,
        "url": f"/api/company/applications/{application_id}/cv" if cv_doc else None,
    }
    item["passport"] = None
    item["required_skills"] = json.loads(item.pop("job_skills") or "[]")
    item["assessment_history"] = []
    item["candidate_skills"] = []
    item["skill_evidence_summary"] = {"verified": 0, "claimed": 0, "missing": 0, "not_shared": 0}
    if item["results_shared"]:
        import assessment_workflow as workflow
        attempts = allr("SELECT id,result,finished FROM attempts WHERE user_id=? AND status='done' ORDER BY finished DESC",
                        (item["candidate_id"],))
        for attempt in attempts:
            if not attempt["result"]:
                continue
            result = workflow.candidate_summary(attempt["id"], json.loads(attempt["result"]))
            item["assessment_history"].append({
                "attempt_id": attempt["id"], "score": result.get("overall"),
                "scale": "0–100", "finished": attempt["finished"],
                "topics": result.get("topics", {}), "result_status": "published" if result.get("finalized") else "awaiting_reviews",
                "honesty": result.get("honesty") if result.get("finalized") else None,
                "integrity_summary": "No recruiter-facing integrity evidence is available; human review status is not asserted."
            })
        # Align the company view with the candidate's profile/CV skill journey.
        import graphrag as G
        profile_row = one("SELECT skills FROM candidate_profiles WHERE user_id=?", (item["candidate_id"],))
        profile_entries = profile_skill_entries(
            {"skills": json.loads(profile_row["skills"] or "[]")}
        ) if profile_row else []
        claimed_ids = {skill_id for entry in profile_entries for skill_id in (entry.get("taxonomy_ids") or [])}
        confirmed_row = one("SELECT confirmed FROM profiles WHERE user_id=?", (item["candidate_id"],))
        if confirmed_row and confirmed_row["confirmed"]:
            claimed_ids.update(json.loads(confirmed_row["confirmed"]))
        latest_topics = workflow.candidate_summary(attempts[0]["id"], json.loads(attempts[0]["result"])).get("topics", {}) if attempts and attempts[0]["result"] else {}
        for required_name in item["required_skills"]:
            ids = G.canonical_skill_ids(str(required_name))
            topic_id = next((skill_id for skill_id in ids if skill_id in latest_topics), None)
            topic_score = None
            topic_level = None
            if topic_id and isinstance(latest_topics.get(topic_id), dict):
                topic_score = latest_topics[topic_id].get("score")
                topic_level = latest_topics[topic_id].get("level")
            if topic_score is not None:
                status = "verified"
                score = topic_score
            elif any(skill_id in claimed_ids for skill_id in ids):
                status = "claimed"
                score = None
            else:
                status = "missing"
                score = None
            item["candidate_skills"].append({
                "required": required_name,
                "skill_ids": ids,
                "status": status,
                "score": score,
                "level": topic_level,
                "threshold_met": bool(score is not None and score >= 60),
                "verified": status == "verified",
            })
        summary = {"verified": 0, "claimed": 0, "missing": 0, "not_shared": 0}
        for skill in item["candidate_skills"]:
            summary[skill["status"]] = summary.get(skill["status"], 0) + 1
        item["skill_evidence_summary"] = summary
        passport_row = one(
            "SELECT id,payload,created,revoked FROM passports WHERE user_id=? ORDER BY created DESC LIMIT 1",
            (item["candidate_id"],),
        )
        if passport_row and not passport_row["revoked"]:
            payload = {}
            try:
                payload = json.loads(passport_row["payload"] or "{}")
            except (TypeError, ValueError):
                payload = {}
            item["passport"] = {
                "pid": passport_row["id"],
                "issued": payload.get("issued"),
                "expires": payload.get("expires"),
                "holder": payload.get("holder"),
                "skills": payload.get("skills", []),
                "uplift": payload.get("uplift"),
                "public_url": f"/#/p/{passport_row['id']}",
            }
            passport_source = payload.get("attempt_id") or payload.get("assessment", {}).get("attempt_id")
            release = workflow.current_release(passport_source) if passport_source else None
            if not release or payload.get("release_id") != release["id"]:
                item["passport"] = None
    else:
        item["candidate_skills"] = [
            {"required": name, "skill_ids": [], "status": "not_shared", "score": None,
             "level": None, "threshold_met": False, "verified": False}
            for name in item["required_skills"]
        ]
        item["skill_evidence_summary"]["not_shared"] = len(item["candidate_skills"])
    notes = allr("SELECT id,body,author_id,created FROM application_notes WHERE application_id=? AND company_id=? ORDER BY created DESC",
                 (application_id, company["id"]))
    history = allr("SELECT from_stage,to_stage,reason,actor_id,created FROM application_history WHERE application_id=? AND company_id=? ORDER BY created DESC",
                   (application_id, company["id"]))
    item["notes"] = [dict(n) for n in notes] if company_role_for(user, company) in ("owner", "recruiter", "hiring_manager") else []
    item["history"] = [dict(h) for h in history]
    item["profile_visibility"] = (
        "CV and profile details are shown because the candidate applied to this company's job. "
        "Assessment scores and the Skill Passport are shown only because the candidate shared results "
        "for this application."
    )
    # Interview status only. Answers and admin notes stay behind the review gate
    # (GET .../interview/result returns 403 until an admin approves).
    try:
        import ai_interview as _ai_interview
        item["interview"] = _ai_interview.company_application_summary(application_id, company["id"])
    except Exception:  # the interview module must never break the applicant page
        item["interview"] = None
    return item


@router.patch("/api/company/applications/{application_id}/stage")
def update_application_stage(application_id: str, body: ApplicationStageUpdate, user=Depends(current_user)):
    company = company_for_access(user)
    require_company_permission(user, company, "owner", "recruiter", "hiring_manager")
    row = one("""SELECT a.status FROM applications a JOIN jobs j ON j.id=a.job_id
                 WHERE a.id=? AND j.company_id=?""", (application_id, company["id"]))
    if not row:
        raise HTTPException(404, "Application not found")
    current = row["status"]
    target = body.stage
    if target not in APPLICATION_TRANSITIONS.get(current, set()):
        raise HTTPException(409, "This pipeline transition is not allowed")
    if target in ("rejected", "hired", "offer_declined", "closed") and len(body.reason.strip()) < 3:
        raise HTTPException(422, "A structured human decision reason is required for this stage")
    now = time.time()
    with _transaction() as conn:
        # Compare-and-set: a concurrent change (or a candidate withdrawal)
        # cannot be silently overwritten.
        changed = conn.execute("UPDATE applications SET status=? WHERE id=? AND status=?",
                               (target, application_id, current))
        if getattr(changed, "rowcount", 1) == 0:
            raise HTTPException(409, "The application changed while you were editing it; reload and try again")
        conn.execute("INSERT INTO application_history(id,application_id,company_id,actor_id,from_stage,to_stage,reason,created) VALUES (?,?,?,?,?,?,?,?)",
                     (uuid.uuid4().hex, application_id, company["id"], user["id"], current, target, body.reason.strip(), now))
    audit(user["id"], "application_stage_changed", application_id + ":" + current + "->" + target)
    info = one("""SELECT a.candidate_id,j.title FROM applications a JOIN jobs j ON j.id=a.job_id WHERE a.id=?""",
               (application_id,))
    if info and target in APPLICATION_STAGE_MESSAGES:
        title, message = APPLICATION_STAGE_MESSAGES[target]
        _notify(info["candidate_id"], "application_stage", title + ": " + (info["title"] or "your application"),
                message, "applications", dedupe_key=f"application_stage:{application_id}:{current}->{target}:{int(now)}")
    return {"application_id": application_id, "from": current, "stage": target}


# Rejection is allowed from every review stage (always with a human reason);
# offer_declined can be closed. Candidates withdraw via their own endpoint.
_EARLY_REJECT = {"rejected", "withdrawn"}
APPLICATION_TRANSITIONS = {
    "submitted": {"preliminary_assessment", "in_review"} | _EARLY_REJECT,
    "applied": {"preliminary_assessment", "in_review"} | _EARLY_REJECT,
    "preliminary_assessment": {"in_review", "phase_two_invited", "human_interview"} | _EARLY_REJECT,
    "in_review": {"preliminary_assessment", "phase_two_invited", "human_interview"} | _EARLY_REJECT,
    "phase_two_invited": {"human_interview", "further_review"} | _EARLY_REJECT,
    "further_review": {"human_interview"} | _EARLY_REJECT,
    "human_interview": {"offer", "rejected", "on_hold"},
    "on_hold": {"human_interview", "rejected"},
    "offer": {"hired", "offer_declined", "offer_withdrawn"},
    "offer_withdrawn": {"human_interview", "closed"},
    "offer_declined": {"closed"},
    "hired": {"closed"}, "rejected": {"closed"},
    "withdrawn": {"closed"},
}

# Candidate-facing wording per stage (no recruiter notes or decision reasons).
APPLICATION_STAGE_MESSAGES = {
    "preliminary_assessment": ("Assessment stage", "The company moved your application to the assessment stage."),
    "in_review": ("Application in review", "The company is reviewing your application."),
    "phase_two_invited": ("Next-stage assessment", "The company is preparing a next-stage assessment for you."),
    "further_review": ("Further review", "Your application is in further review."),
    "human_interview": ("Interview stage", "The company would like to move forward to an interview."),
    "on_hold": ("Application on hold", "The company has put your application on hold for now."),
    "offer": ("Offer stage", "The company has moved your application to the offer stage."),
    "offer_withdrawn": ("Offer update", "The company has withdrawn the offer for this application."),
    "hired": ("Congratulations", "The company has marked you as hired."),
    "rejected": ("Application update", "The company has decided not to move forward with your application."),
    "closed": ("Application closed", "This application has been closed."),
}


@router.post("/api/company/applications/{application_id}/notes")
def add_application_note(application_id: str, body: RecruiterNote, user=Depends(current_user)):
    company = company_for_access(user)
    require_company_permission(user, company, "owner", "recruiter", "hiring_manager")
    if not one("""SELECT a.id FROM applications a JOIN jobs j ON j.id=a.job_id
                  WHERE a.id=? AND j.company_id=?""", (application_id, company["id"])):
        raise HTTPException(404, "Application not found")
    nid = uuid.uuid4().hex
    run("INSERT INTO application_notes(id,application_id,company_id,author_id,body,created) VALUES (?,?,?,?,?,?)",
        (nid, application_id, company["id"], user["id"], body.body.strip(), time.time()))
    audit(user["id"], "recruiter_note_added", application_id)
    return {"id": nid}


@router.get("/api/company/team")
def company_team(user=Depends(current_user)):
    company = company_for_access(user)
    require_company_permission(user, company, "owner")
    rows = allr("SELECT id,email,company_role,status,created FROM company_members WHERE company_id=? ORDER BY created",
                (company["id"],))
    return {"owner": {"name": one("SELECT name FROM users WHERE id=?", (company["owner_user_id"],))["name"]},
            "role": company_role_for(user, company), "items": [dict(r) for r in rows]}


@router.post("/api/company/team/invitations")
def invite_company_member(body: TeamInviteInput, user=Depends(current_user)):
    company = company_for_access(user)
    require_company_permission(user, company, "owner")
    roles = {"recruiter", "hiring_manager", "viewer"}
    email = body.email.strip().lower()
    if not re.fullmatch(r"[^\s@]+@[^\s@]+\.[^\s@]+", email):
        raise HTTPException(422, "Enter a valid email address")
    if email == user["email"].lower():
        raise HTTPException(409, "You already own this workspace")
    if body.role not in roles:
        raise HTTPException(422, "Choose Recruiter, Hiring Manager or Viewer")
    existing = one("SELECT id,status FROM company_members WHERE company_id=? AND LOWER(email)=?", (company["id"], email))
    if existing and existing["status"] == "active":
        raise HTTPException(409, "This teammate is already active. Change their role in Workspace access.")
    token = secrets.token_urlsafe(24)
    mid = existing["id"] if existing else uuid.uuid4().hex
    if existing:
        run("UPDATE company_members SET user_id=NULL,email=?,company_role=?,status='invited',invite_token=?,created=? WHERE id=? AND company_id=?",
            (email, body.role, token, time.time(), mid, company["id"]))
    else:
        run("INSERT INTO company_members(id,company_id,user_id,email,company_role,status,invite_token,created) VALUES (?,?,NULL,?,?, 'invited',?,?)",
            (mid, company["id"], email, body.role, token, time.time()))
    audit(user["id"], "company_member_invited", email + ":" + body.role)
    return {"id": mid, "status": "invited", "invite_token": token,
            "delivery": "manual_link", "message": "Invitation ready. Share the token securely, or ask the teammate to sign in with this email to accept it during company setup. No invitation email was sent."}


@router.get("/api/company/invitations")
def my_company_invitations(user=Depends(current_user)):
    """Discover invitations without needing an existing organisation membership."""
    require_role(user, "company")
    require_verified_email(user)
    rows = allr("""SELECT m.id,m.company_role,m.invite_token,m.created,c.name AS company_name
                   FROM company_members m JOIN companies c ON c.id=m.company_id
                   WHERE LOWER(m.email)=? AND m.status='invited' ORDER BY m.created DESC""",
                (user["email"].lower(),))
    return {"items": [dict(row) for row in rows]}


@router.post("/api/company/team/accept/{token}")
def accept_company_invitation(token: str, user=Depends(current_user)):
    require_role(user, "company")
    require_verified_email(user)
    row = one("SELECT * FROM company_members WHERE invite_token=? AND status='invited'", (token,))
    if not row or row["email"].lower() != user["email"].lower():
        raise HTTPException(404, "Invitation not found for this account")
    # The current product has one workspace per account. Do not accept an invite
    # that company_for_access would immediately hide behind another membership.
    if one("SELECT id FROM companies WHERE owner_user_id=?", (user["id"],)):
        raise HTTPException(409, "This account already owns a workspace. Use a separate company account to join this team.")
    if one("SELECT id FROM company_members WHERE user_id=? AND status='active'", (user["id"],)):
        raise HTTPException(409, "This account already belongs to a workspace. Ask its owner to revoke access before joining another team.")
    run("UPDATE company_members SET user_id=?,status='active',invite_token='' WHERE id=? AND status='invited' AND invite_token=?",
        (user["id"], row["id"], token))
    audit(user["id"], "company_invitation_accepted", row["company_id"])
    _notify(_company_owner_id(row["company_id"]), "team_invite_accepted",
            "A teammate joined your workspace", (user.get("name") or "A teammate") + " accepted the invitation.",
            "company-team", dedupe_key="team_invite_accepted:" + row["id"] + ":" + str(user["id"]))
    return {"status": "active", "company_id": row["company_id"], "role": row["company_role"]}


@router.patch("/api/company/team/{member_id}")
def update_company_member(member_id: str, body: TeamRoleUpdate, user=Depends(current_user)):
    company = company_for_access(user)
    require_company_permission(user, company, "owner")
    row = one("SELECT id,status FROM company_members WHERE id=? AND company_id=?", (member_id, company["id"]))
    if not row:
        raise HTTPException(404, "Team member not found")
    if body.role not in ("recruiter", "hiring_manager", "viewer", "revoked"):
        raise HTTPException(422, "Unsupported team role")
    if body.role == "revoked":
        run("UPDATE company_members SET status='revoked',invite_token='' WHERE id=?", (member_id,))
    else:
        if row["status"] == "revoked":
            raise HTTPException(409, "Send a new invitation to restore access; the teammate must accept again")
        run("UPDATE company_members SET company_role=? WHERE id=?", (body.role, member_id))
    audit(user["id"], "company_member_permission_changed", member_id + ":" + body.role)
    return {"id": member_id, "role": body.role}


@router.get("/api/company/phase-two")
def list_phase_two(user=Depends(current_user)):
    company = company_for_access(user)
    require_company_permission(user, company, "owner", "recruiter", "hiring_manager", "viewer")
    rows = allr("""SELECT p.*,j.title AS job_title,a.status AS application_status,u.name AS candidate_name
                   FROM phase_two_invites p JOIN jobs j ON j.id=p.job_id
                   JOIN applications a ON a.id=p.application_id JOIN users u ON u.id=a.candidate_id
                   WHERE p.company_id=? ORDER BY p.created DESC""", (company["id"],))
    return {"items": [{**dict(r), "config": json.loads(r["config_json"])} for r in rows]}


@router.post("/api/company/applications/{application_id}/phase-two-invitations")
def create_phase_two_invitation(application_id: str, body: PhaseTwoInviteInput, user=Depends(current_user)):
    company = company_for_access(user)
    require_company_permission(user, company, "owner", "recruiter")
    if not company["verified"]:
        raise HTTPException(403, "Company verification is required before inviting candidates to assessments")
    row = one("""SELECT a.id,a.job_id,a.status FROM applications a JOIN jobs j ON j.id=a.job_id
                 WHERE a.id=? AND j.company_id=?""", (application_id, company["id"]))
    if not row:
        raise HTTPException(404, "Application not found")
    if row["status"] not in ("submitted", "preliminary_assessment", "in_review", "phase_two_invited"):
        raise HTTPException(409, "This application is not eligible for a second phase")
    _validate_phase_two(body)
    now, iid = time.time(), uuid.uuid4().hex
    config = body.model_dump()
    with _transaction() as conn:
        conn.execute("""INSERT INTO phase_two_invites(id,company_id,job_id,application_id,title,requirements,config_json,version,status,deadline,created,updated)
                        VALUES (?,?,?,?,?,?,?,?,?,?,?,?)""",
                     (iid, company["id"], row["job_id"], application_id, body.title.strip(), body.requirements.strip(),
                      json.dumps(config), 1, "pending_platform_review", body.deadline, now, now))
        conn.execute("UPDATE applications SET status='phase_two_invited' WHERE id=?", (application_id,))
        if row["status"] != "phase_two_invited":
            conn.execute("INSERT INTO application_history(id,application_id,company_id,actor_id,from_stage,to_stage,reason,created) VALUES (?,?,?,?,?,?,?,?)",
                         (uuid.uuid4().hex, application_id, company["id"], user["id"], row["status"], "phase_two_invited",
                          "Second-phase setup submitted for platform review", now))
    audit(user["id"], "phase_two_invitation_requested", iid)
    return {"id": iid, "status": "pending_platform_review", "version": 1,
            "message": ("Configuration saved and sent for platform review. The candidate is notified "
                        "and can accept or decline once the platform approves it.")}


def _validate_phase_two(body):
    if body.integrity_mode not in ("light", "standard", "strict"):
        raise HTTPException(422, "Unsupported integrity mode")
    if sum(body.difficulty.values()) != 100 or any(v < 0 for v in body.difficulty.values()):
        raise HTTPException(422, "Difficulty distribution must total 100")
    if not body.syllabus:
        raise HTTPException(422, "Add at least one syllabus topic")


@router.put("/api/company/phase-two/{invite_id}")
def update_phase_two_invitation(invite_id: str, body: PhaseTwoInviteInput, user=Depends(current_user)):
    """Edit a second-phase setup the platform sent back (needs_changes) or that is
    still awaiting review, and resubmit it as a new version."""
    company = company_for_access(user)
    require_company_permission(user, company, "owner", "recruiter")
    if not company["verified"]:
        raise HTTPException(403, "Company verification is required before inviting candidates to assessments")
    _validate_phase_two(body)
    now = time.time()
    with _transaction() as conn:
        invite = conn.execute("SELECT id,status,version FROM phase_two_invites WHERE id=? AND company_id=?",
                              (invite_id, company["id"])).fetchone()
        if not invite:
            raise HTTPException(404, "Second-phase setup not found")
        if invite["status"] not in PHASE_TWO_EDITABLE:
            raise HTTPException(409, "Only setups that need changes or await review can be edited")
        version = int(invite["version"] or 1) + 1
        conn.execute("""UPDATE phase_two_invites SET title=?,requirements=?,config_json=?,deadline=?,
                        version=?,status='pending_platform_review',updated=? WHERE id=? AND company_id=?""",
                     (body.title.strip(), body.requirements.strip(), json.dumps(body.model_dump()), body.deadline,
                      version, now, invite_id, company["id"]))
    audit(user["id"], "phase_two_invitation_resubmitted", f"{invite_id}:v{version}")
    return {"id": invite_id, "status": "pending_platform_review", "version": version,
            "message": "Changes saved and resubmitted for platform review."}


PHASE_TWO_EDITABLE = {"needs_changes", "pending_platform_review"}
PHASE_TWO_CANDIDATE_VISIBLE = ("approved", "accepted", "declined")


class PhaseTwoResponse(BaseModel):
    decision: Literal["accept", "decline"]


@router.get("/api/candidate/phase-two-invites")
def candidate_phase_two_invites(user=Depends(current_user)):
    """Platform-approved second-phase invitations for the candidate's own applications."""
    require_role(user, "candidate")
    placeholders = ",".join("?" for _ in PHASE_TWO_CANDIDATE_VISIBLE)
    rows = allr(f"""SELECT p.id,p.application_id,p.title,p.requirements,p.deadline,p.status,
                           j.title AS job_title,c.name AS company_name
                    FROM phase_two_invites p JOIN applications a ON a.id=p.application_id
                    JOIN jobs j ON j.id=p.job_id JOIN companies c ON c.id=p.company_id
                    WHERE a.candidate_id=? AND p.status IN ({placeholders})
                    ORDER BY p.updated DESC""", (user["id"], *PHASE_TWO_CANDIDATE_VISIBLE))
    return {"items": [dict(r) for r in rows]}


@router.post("/api/candidate/phase-two-invites/{invite_id}/respond")
def candidate_respond_phase_two(invite_id: str, body: PhaseTwoResponse, user=Depends(current_user)):
    require_role(user, "candidate")
    status = "accepted" if body.decision == "accept" else "declined"
    with _transaction() as conn:
        invite = conn.execute("""SELECT p.id,p.status,p.company_id,p.application_id,j.title AS job_title
                                 FROM phase_two_invites p JOIN applications a ON a.id=p.application_id
                                 JOIN jobs j ON j.id=p.job_id
                                 WHERE p.id=? AND a.candidate_id=?""", (invite_id, user["id"])).fetchone()
        if not invite or invite["status"] not in PHASE_TWO_CANDIDATE_VISIBLE:
            raise HTTPException(404, "Invitation not found")
        if invite["status"] != "approved":
            raise HTTPException(409, "You have already responded to this invitation")
        changed = conn.execute("UPDATE phase_two_invites SET status=?,updated=? WHERE id=? AND status='approved'",
                               (status, time.time(), invite_id))
        if getattr(changed, "rowcount", 1) == 0:
            raise HTTPException(409, "You have already responded to this invitation")
    audit(user["id"], "phase_two_invitation_" + status, invite_id)
    _notify(_company_member_ids(invite["company_id"], ("owner", "recruiter")), "phase_two_response",
            "Candidate " + status + " the next-stage assessment",
            "Response received for " + (invite["job_title"] or "a job") + ".", "company-applications",
            dedupe_key="phase_two_response:" + invite_id)
    return {"ok": True, "status": status}


@router.get("/api/company/jobs/{job_id}/revisions")
def company_job_revisions(job_id: str, user=Depends(current_user)):
    company = company_for_access(user)
    require_company_permission(user, company, "owner", "recruiter", "hiring_manager", "viewer")
    company_job(company["id"], job_id)
    rows = allr("SELECT revision,snapshot_json,actor_id,created FROM job_revisions WHERE job_id=? ORDER BY revision DESC",
                (job_id,))
    return {"items": [{**dict(r), "snapshot": json.loads(r["snapshot_json"])} for r in rows]}


# Platform review endpoints required to complete the company verification/job moderation loop.
class CompanyReviewDecision(BaseModel):
    decision: str
    reason: str = Field(min_length=3, max_length=1500)


@router.get("/api/admin/company-verifications")
def admin_company_verifications(user=Depends(current_user)):
    admin_only(user, "company_verification")
    rows = allr("""SELECT v.company_id,v.legal_name,v.country,v.business_id,v.evidence_note,v.status,
                   v.decision_reason,v.submitted_at,c.name AS company_name,c.website
                   FROM company_verification v JOIN companies c ON c.id=v.company_id
                   ORDER BY v.submitted_at DESC""")
    return {"items": [dict(r) for r in rows]}


@router.post("/api/admin/companies/{company_id}/verification-decision")
def admin_company_verification_decision(company_id: str, body: CompanyReviewDecision, user=Depends(current_user)):
    admin_scope(user, "company_verification")
    if body.decision not in ("verified", "needs_information", "rejected"):
        raise HTTPException(422, "Decision must be verified, needs_information or rejected")
    row = one("SELECT company_id FROM company_verification WHERE company_id=?", (company_id,))
    if not row:
        raise HTTPException(404, "Verification request not found")
    now = time.time()
    run("""UPDATE company_verification SET status=?,decision_reason=?,reviewed_at=?,reviewed_by=?
           WHERE company_id=?""", (body.decision, body.reason.strip(), now, user["id"], company_id))
    run("UPDATE companies SET verified=? WHERE id=?", (1 if body.decision == "verified" else 0, company_id))
    audit(user["id"], "company_verification_decision", company_id + ":" + body.decision + ":" + body.reason.strip())
    titles = {"verified": "Your company is verified",
              "needs_information": "More information needed for verification",
              "rejected": "Company verification was not approved"}
    _notify(_company_owner_id(company_id), "company_verification", titles[body.decision],
            body.reason.strip()[:500], "company-verification",
            dedupe_key=f"company_verification:{company_id}:{body.decision}:{int(now)}")
    return {"company_id": company_id, "status": body.decision}


@router.get("/api/admin/job-review-queue")
def admin_job_review_queue(user=Depends(current_user)):
    admin_only(user, "job_moderation")
    rows = allr("""SELECT j.id,j.title,j.description,j.location,j.employment_type,j.created,c.name AS company_name,c.id AS company_id
                   FROM jobs j JOIN companies c ON c.id=j.company_id
                   WHERE j.status='pending_review' ORDER BY j.created ASC""")
    return {"items": [dict(r) for r in rows]}


@router.post("/api/admin/jobs/{job_id}/moderation-decision")
def admin_job_moderation_decision(job_id: str, body: CompanyReviewDecision, user=Depends(current_user)):
    admin_scope(user, "job_moderation")
    if body.decision not in ("published", "needs_changes", "rejected", "paused"):
        raise HTTPException(422, "Unsupported moderation decision")
    row = one("SELECT j.id,j.title,j.company_id,c.verified FROM jobs j JOIN companies c ON c.id=j.company_id WHERE j.id=?", (job_id,))
    if not row:
        raise HTTPException(404, "Job not found")
    if body.decision == "published" and not row["verified"]:
        raise HTTPException(409, "Company verification must be completed before a job can be published")
    run("UPDATE jobs SET status=? WHERE id=?", (body.decision, job_id))
    audit(user["id"], "job_moderation_decision", job_id + ":" + body.decision + ":" + body.reason.strip())
    titles = {"published": "Job published", "needs_changes": "Job needs changes",
              "rejected": "Job was not approved", "paused": "Job paused by the platform"}
    _notify(_company_owner_id(row["company_id"]), "job_moderation",
            titles[body.decision] + ": " + (row["title"] or "your job"), body.reason.strip()[:500],
            "company-jobs", dedupe_key=f"job_moderation:{job_id}:{body.decision}:{int(time.time())}")
    return {"job_id": job_id, "status": body.decision}


# ---------------------------------------------------------------------------
# Admin console expansion — PRD v2.0
# The console exposes only data that exists in this implementation.
def ensure_admin_console_schema():
    for statement in [
        """CREATE TABLE IF NOT EXISTS admin_user_status (
            user_id INTEGER PRIMARY KEY, status TEXT NOT NULL DEFAULT 'active',
            reason TEXT NOT NULL DEFAULT '', changed_by INTEGER NOT NULL, changed_at REAL NOT NULL)""",
        """CREATE TABLE IF NOT EXISTS admin_attempt_reviews (
            attempt_id TEXT PRIMARY KEY, decision TEXT NOT NULL, reason TEXT NOT NULL,
            reviewer_id INTEGER NOT NULL, reviewed_at REAL NOT NULL)""",
        """CREATE TABLE IF NOT EXISTS attempt_honesty_reviews (
            attempt_id TEXT PRIMARY KEY, auto_score INTEGER NOT NULL, score INTEGER NOT NULL,
            status TEXT NOT NULL DEFAULT 'pending', reason TEXT NOT NULL DEFAULT '',
            reviewer_id INTEGER, reviewed_at REAL, updated_at REAL NOT NULL)""",
        """CREATE TABLE IF NOT EXISTS admin_appeal_decisions (
            attempt_id TEXT PRIMARY KEY, decision TEXT NOT NULL, reason TEXT NOT NULL,
            reviewer_id INTEGER NOT NULL, decided_at REAL NOT NULL)""",
        """CREATE TABLE IF NOT EXISTS admin_staff_roles (
            user_id INTEGER PRIMARY KEY, admin_role TEXT NOT NULL DEFAULT 'super_admin',
            updated_by INTEGER NOT NULL, updated_at REAL NOT NULL)""",
        """CREATE TABLE IF NOT EXISTS question_categories (
            id TEXT PRIMARY KEY, name TEXT NOT NULL UNIQUE, description TEXT NOT NULL DEFAULT '',
            icon TEXT NOT NULL DEFAULT '◇', subcategories TEXT NOT NULL DEFAULT '[]',
            created_by TEXT NOT NULL DEFAULT 'System', created_at REAL NOT NULL)""",
        """CREATE TABLE IF NOT EXISTS assessment_track_config (
            department TEXT PRIMARY KEY, config TEXT NOT NULL,
            launched INTEGER NOT NULL DEFAULT 0, updated_at REAL NOT NULL)""",
        """CREATE TABLE IF NOT EXISTS question_bank (
            id TEXT PRIMARY KEY, category_id TEXT NOT NULL, subcategory TEXT NOT NULL DEFAULT '',
            question_type TEXT NOT NULL, difficulty_level TEXT NOT NULL, question_text TEXT NOT NULL,
            options TEXT NOT NULL DEFAULT '[]', correct_answer TEXT NOT NULL DEFAULT '',
            explanation TEXT NOT NULL DEFAULT '', reference_answer TEXT NOT NULL DEFAULT '',
            grading_rubric TEXT NOT NULL DEFAULT '', marks REAL NOT NULL DEFAULT 1,
            time_allocation INTEGER NOT NULL DEFAULT 60, status TEXT NOT NULL DEFAULT 'draft',
            created_by TEXT NOT NULL, created_at REAL NOT NULL, version INTEGER NOT NULL DEFAULT 1)""",
        """CREATE TABLE IF NOT EXISTS question_import_staging (
            id TEXT PRIMARY KEY, batch_id TEXT NOT NULL, source_url TEXT NOT NULL DEFAULT '',
            category_id TEXT NOT NULL DEFAULT '', subcategory TEXT NOT NULL DEFAULT '',
            question_type TEXT NOT NULL, difficulty_level TEXT NOT NULL, question_text TEXT NOT NULL,
            options TEXT NOT NULL DEFAULT '[]', correct_answer TEXT NOT NULL DEFAULT '',
            explanation TEXT NOT NULL DEFAULT '', reference_answer TEXT NOT NULL DEFAULT '',
            grading_rubric TEXT NOT NULL DEFAULT '', marks REAL NOT NULL DEFAULT 1,
            time_allocation INTEGER NOT NULL DEFAULT 60, status TEXT NOT NULL DEFAULT 'draft',
            raw TEXT NOT NULL DEFAULT '', created_by TEXT NOT NULL, created_at REAL NOT NULL)""",
        "CREATE UNIQUE INDEX IF NOT EXISTS idx_question_categories_name_ci ON question_categories(lower(name))",
        "CREATE INDEX IF NOT EXISTS idx_question_bank_category_status ON question_bank(category_id,status)",
        "CREATE INDEX IF NOT EXISTS idx_question_staging_category ON question_import_staging(category_id)"
    ]:
        run(statement)
    # One-time legacy migration: a deployment that predates staff roles has no
    # admin_staff_roles rows at all, so its existing admins keep their authority.
    # Once any staff row exists this never runs again, so an account that only
    # gains user_roles.role='admin' later (e.g. a direct SQL edit) gets NO admin
    # scope until a Super Admin assigns one (least privilege). create_admin.py
    # and the staff console always write an explicit staff row.
    #
    # Upgrade safety: before staff scopes were enforced, an admin WITHOUT a staff
    # row was treated as super_admin. On the first boot of this version every
    # such existing admin is written in explicitly as super_admin, so nobody who
    # can administer the platform today is locked out by the upgrade. The marker
    # makes this run exactly once; afterwards least privilege applies.
    run("CREATE TABLE IF NOT EXISTS app_migrations(name TEXT PRIMARY KEY, applied_at DOUBLE PRECISION NOT NULL)")
    migration = "admin_staff_roles_explicit_v1"
    if not one("SELECT name FROM app_migrations WHERE name=?", (migration,)):
        for row in allr("SELECT r.user_id FROM user_roles r WHERE r.role='admin' AND NOT EXISTS "
                        "(SELECT 1 FROM admin_staff_roles s WHERE s.user_id=r.user_id)"):
            run("INSERT INTO admin_staff_roles(user_id,admin_role,updated_by,updated_at) VALUES (?,?,?,?)",
                (row["user_id"], "super_admin", row["user_id"], time.time()))
            log.warning("Upgrade: admin %s had no staff role and keeps super_admin explicitly", row["user_id"])
        run("INSERT INTO app_migrations(name,applied_at) VALUES (?,?)", (migration, time.time()))
    # Department exam budgets are configurable data, not hard-coded UI branches.
    # Seeding is insert-only: an operator edit is never overwritten on restart.
    try:
        import exam_policy
        for department, track in exam_policy.DEPARTMENT_TRACKS.items():
            if one("SELECT department FROM assessment_track_config WHERE department=?", (department,)):
                continue
            config = {key: value for key, value in track.items() if key not in ("department", "launched")}
            run("INSERT INTO assessment_track_config(department,config,launched,updated_at) VALUES (?,?,?,?)",
                (department, json.dumps(config), int(bool(track.get("launched"))), time.time()))
    except Exception:
        log.exception("Could not seed assessment track config")


ensure_admin_console_schema()


ADMIN_SCOPE_ROLES = {
    "overview": {"super_admin"}, "users_read": {"super_admin", "support_agent", "trust_safety_reviewer"},
    "users_write": {"super_admin", "trust_safety_reviewer"}, "company_verification": {"super_admin", "company_verification_admin"},
    "job_moderation": {"super_admin", "company_verification_admin"}, "assessment_review": {"super_admin", "trust_safety_reviewer"},
    "integrity_review": {"super_admin", "trust_safety_reviewer"},
    "appeals": {"super_admin", "trust_safety_reviewer"}, "phase_two": {"super_admin", "question_content_admin", "company_verification_admin"},
    "identity_review": {"super_admin", "trust_safety_reviewer"},
    "questions": {"super_admin", "question_content_admin"}, "ai": {"super_admin", "compliance_officer"},
    "billing": {"super_admin", "finance_admin"}, "learning": {"super_admin", "question_content_admin", "finance_admin"}, "privacy": {"super_admin", "compliance_officer"},
    "quality": {"super_admin", "compliance_officer", "trust_safety_reviewer"}, "audit": {"super_admin", "compliance_officer"},
    "staff": {"super_admin"},
}
def staff_role_of(user_id):
    """The explicit admin staff role, or None when none was ever assigned."""
    row = one("SELECT admin_role FROM admin_staff_roles WHERE user_id=?", (user_id,))
    return row["admin_role"] if row else None


def admin_scopes_for(staff_role):
    return sorted(scope for scope, roles in ADMIN_SCOPE_ROLES.items() if staff_role in roles)


def admin_scope(user, scope="overview"):
    """Role + MFA gate (require_role) plus the scoped staff-role check.

    An admin without an admin_staff_roles row has no scope at all (least
    privilege); see ensure_admin_console_schema for the legacy migration.
    """
    require_role(user, "admin")
    staff_role = staff_role_of(user["id"])
    if not staff_role:
        raise HTTPException(403, "No admin staff role is assigned to this account")
    if staff_role not in ADMIN_SCOPE_ROLES.get(scope, {"super_admin"}):
        raise HTTPException(403, "Your admin staff role does not permit this action")
    return staff_role


def has_admin_scope(user, scope):
    try:
        admin_scope(user, scope)
        return True
    except HTTPException:
        return False


def admin_only(user, scope="overview"):
    admin_scope(user, scope)
    return user


class AdminUserStatusInput(BaseModel):
    status: str
    reason: str = Field(min_length=3, max_length=1500)


class EvaluationEditInput(BaseModel):
    question_id: str
    marks: Optional[float] = Field(default=None, allow_inf_nan=False)
    admin_note: str = Field(default="", max_length=2000)
    additional_info: str = Field(default="", max_length=4000)
    status: Literal["pending_approval", "approved", "rejected"] = "approved"


class EvaluationRunInput(BaseModel):
    question_ids: Optional[List[str]] = None
    use_llm: bool = False


class AdminReviewInput(BaseModel):
    decision: str
    reason: str = Field(min_length=3, max_length=1500)
    evaluations: List[EvaluationEditInput] = Field(default_factory=list)


@router.get("/api/admin/console/overview")
def admin_overview_v2(user=Depends(current_user)):
    admin_only(user, "overview")
    counts = {
        "users": one("SELECT COUNT(*) AS n FROM users")["n"],
        "candidates": one("SELECT COUNT(*) AS n FROM user_roles WHERE role='candidate'")["n"],
        "companies": one("SELECT COUNT(*) AS n FROM companies")["n"],
        "verified_companies": one("SELECT COUNT(*) AS n FROM companies WHERE verified=1")["n"],
        "pending_companies": one("SELECT COUNT(*) AS n FROM company_verification WHERE status='pending_review'")["n"],
        "jobs": one("SELECT COUNT(*) AS n FROM jobs")["n"],
        "pending_jobs": one("SELECT COUNT(*) AS n FROM jobs WHERE status='pending_review'")["n"],
        "published_jobs": one("SELECT COUNT(*) AS n FROM jobs WHERE status='published'")["n"],
        "applications": one("SELECT COUNT(*) AS n FROM applications")["n"],
        "attempts": one("SELECT COUNT(*) AS n FROM attempts")["n"],
        "completed_attempts": one("SELECT COUNT(*) AS n FROM attempts WHERE status='done'")["n"],
        "open_appeals": one("""SELECT COUNT(*) AS n FROM attempts a
                              LEFT JOIN admin_appeal_decisions d ON d.attempt_id=a.id
                              WHERE a.appeal IS NOT NULL AND a.appeal!=''
                                AND (d.decision IS NULL OR d.decision='needs_more_info')""")["n"],
        "assessment_requests": one("SELECT COUNT(*) AS n FROM phase_two_invites WHERE status='pending_platform_review'")["n"],
        "suspended_users": one("SELECT COUNT(*) AS n FROM admin_user_status WHERE status='suspended'")["n"],
    }
    return {"counts": counts, "demo_data": True,
            "note": "Counts may include explicitly labelled synthetic demo records. AI spend is metered in the AI operations view; live billing is not connected in this deployment."}


@router.get("/api/admin/console/users")
def admin_users_v2(user=Depends(current_user), q: str = "", role: str = "all", status: str = "all",
                   limit: int = 500, offset: int = 0):
    admin_only(user, "users_read")
    limit, offset = _page(limit, offset, 500, 500)
    select = """SELECT u.id,u.name,u.email,COALESCE(r.role,'candidate') AS role,u.created,
               COALESCE(s.status,'active') AS account_status,COALESCE(s.reason,'') AS status_reason"""
    query = """ FROM users u LEFT JOIN user_roles r ON r.user_id=u.id
               LEFT JOIN admin_user_status s ON s.user_id=u.id WHERE 1=1"""
    args = []
    if q.strip():
        query += " AND (LOWER(u.name) LIKE ? OR LOWER(u.email) LIKE ?)"
        needle = "%" + q.strip().lower() + "%"
        args.extend([needle, needle])
    if role in ("candidate", "company", "admin"):
        query += " AND COALESCE(r.role,'candidate')=?"; args.append(role)
    if status in ("active", "suspended"):
        query += " AND COALESCE(s.status,'active')=?"; args.append(status)
    total = one("SELECT COUNT(*) AS n" + query, tuple(args))["n"]
    rows = allr(select + query + " ORDER BY u.created DESC, u.id DESC LIMIT ? OFFSET ?", tuple(args) + (limit, offset))
    return {"items": [dict(r) for r in rows], "total": total, "limit": limit, "offset": offset}


@router.post("/api/admin/users/{user_id}/status")
def admin_set_user_status(user_id: int, body: AdminUserStatusInput, user=Depends(current_user)):
    admin_only(user, "users_write")
    if body.status not in ("active", "suspended"):
        raise HTTPException(422, "Status must be active or suspended")
    target = one("SELECT id FROM users WHERE id=?", (user_id,))
    if not target: raise HTTPException(404, "User not found")
    target_role = one("SELECT role FROM user_roles WHERE user_id=?", (user_id,))
    if user_id == user["id"] and body.status == "suspended":
        raise HTTPException(409, "You cannot suspend your own active admin session")
    if target_role and target_role["role"] == "admin" and body.status == "suspended":
        raise HTTPException(409, "Admin staff suspension requires the privileged staff workflow")
    run("""INSERT INTO admin_user_status(user_id,status,reason,changed_by,changed_at) VALUES (?,?,?,?,?)
           ON CONFLICT(user_id) DO UPDATE SET status=excluded.status,reason=excluded.reason,
           changed_by=excluded.changed_by,changed_at=excluded.changed_at""",
        (user_id, body.status, body.reason.strip(), user["id"], time.time()))
    audit(user["id"], "admin_user_status_changed", str(user_id) + ":" + body.status + ":" + body.reason.strip())
    return {"user_id": user_id, "status": body.status}


@router.get("/api/admin/console/company-verifications")
def admin_company_verifications_v2(user=Depends(current_user)):
    admin_only(user, "company_verification")
    rows = allr("""SELECT v.company_id,v.legal_name,v.country,v.business_id,v.evidence_note,v.status,
                   v.decision_reason,v.submitted_at,v.reviewed_at,c.name AS company_name,c.website
                   FROM company_verification v JOIN companies c ON c.id=v.company_id
                   ORDER BY CASE WHEN v.status='pending_review' THEN 0 ELSE 1 END,v.submitted_at DESC""")
    return {"items": [dict(r) for r in rows]}


@router.get("/api/admin/console/job-review-queue")
def admin_job_review_queue_v2(user=Depends(current_user)):
    admin_only(user, "job_moderation")
    rows = allr("""SELECT j.id,j.title,j.description,j.location,j.employment_type,j.status,j.created,
                   c.name AS company_name,c.id AS company_id,c.verified
                   FROM jobs j JOIN companies c ON c.id=j.company_id
                   WHERE j.status IN ('pending_review','needs_changes','rejected')
                   ORDER BY CASE WHEN j.status='pending_review' THEN 0 ELSE 1 END,j.created ASC""")
    return {"items": [dict(r) for r in rows]}


INTEGRITY_FLAG_TYPES = {
    "copy", "cut", "paste", "blur", "tab_hidden", "tab_visible", "fullscreen_exit",
    "screen_share_stopped", "screen_share_unavailable", "wrong_share_surface",
    "camera_stopped", "heartbeat_gap", "network_ip_changed",
    "ai_gaze_away", "ai_multiple_faces", "ai_no_face", "ai_phone_detected",
    "ai_audio_level", "ai_model_unavailable", "identity_mismatch", "identity_skipped",
    "microphone_stopped",
}


@router.get("/api/admin/integrity/attempts")
def admin_integrity_attempts(user=Depends(current_user), q: str = "", status: str = "all", kind: str = "all", trust: str = "all",
                             limit: int = 300, offset: int = 0):
    admin_only(user, "integrity_review")
    import main as core
    core.finalize_expired_attempts()  # expired attempts must not show as active
    limit, offset = _page(limit, offset, 300, 500)
    select = """SELECT a.id,a.user_id,a.kind,a.status,a.started,a.finished,a.result,a.appeal,
               u.name AS candidate_name,u.email,
               r.decision AS review_decision,r.reason AS review_reason,r.reviewed_at,
               h.score AS honesty_score,h.status AS honesty_status,
               (SELECT COUNT(*) FROM events e WHERE e.attempt_id=a.id) AS event_count"""
    query = """ FROM attempts a JOIN users u ON u.id=a.user_id
               LEFT JOIN admin_attempt_reviews r ON r.attempt_id=a.id
               LEFT JOIN attempt_honesty_reviews h ON h.attempt_id=a.id WHERE 1=1"""
    args = []
    if status in ("active", "done"):
        query += " AND a.status=?"; args.append(status)
    if kind in ("pre", "post"):
        query += " AND a.kind=?"; args.append(kind)
    if q.strip():
        needle = "%" + q.strip().lower() + "%"
        query += " AND (LOWER(u.name) LIKE ? OR LOWER(u.email) LIKE ? OR LOWER(a.id) LIKE ?)"
        args.extend([needle, needle, needle])
    if trust != "all":
        # Filter in SQL (before LIMIT) so a page is never silently short.
        query += " AND COALESCE(" + _json_field("a.result", "trust") + ",'Not scored')=?"
        args.append(trust)
    total = one("SELECT COUNT(*) AS n" + query, tuple(args))["n"]
    items = []
    for row in allr(select + query + " ORDER BY COALESCE(a.finished,a.started) DESC, a.id LIMIT ? OFFSET ?",
                    tuple(args) + (limit, offset)):
        item = dict(row)
        try: item["result"] = json.loads(item["result"]) if item["result"] else None
        except Exception: item["result"] = None
        result = item["result"] or {}
        item["trust"] = result.get("trust", "Not scored")
        if item.get("honesty_score") is None:
            item["honesty_score"] = E.honesty_score(
                result.get("trust_points", 0), result.get("trust_hard_flags") or [])
        item["honesty_status"] = item.get("honesty_status") or "pending"
        items.append(item)
    return {"items": items, "limit": limit, "offset": offset, "total": total}


@router.get("/api/admin/integrity/attempts/{attempt_id}")
def admin_integrity_attempt_detail(attempt_id: str, response: Response, user=Depends(current_user)):
    admin_only(user, "integrity_review")
    response.headers["Cache-Control"] = "no-store"
    row = one("""SELECT a.*,u.name AS candidate_name,u.email,
                 r.decision AS review_decision,r.reason AS review_reason,
                 r.reviewed_at,r.reviewer_id
                 FROM attempts a JOIN users u ON u.id=a.user_id
                 LEFT JOIN admin_attempt_reviews r ON r.attempt_id=a.id
                 WHERE a.id=?""", (attempt_id,))
    if not row:
        raise HTTPException(404, "Assessment attempt not found")
    item = dict(row)
    try: item["result"] = json.loads(item["result"]) if item["result"] else None
    except Exception: item["result"] = None
    try:
        state = json.loads(item["state"]) if item.get("state") else {}
    except Exception:
        state = {}
    item["proctoring"] = state.get("proctoring", {"mode": "legacy_unproctored"})
    raw_answers = state.get("answers", [])
    if isinstance(raw_answers, dict):
        questions = {q.get("id"): q for q in state.get("selected_questions", [])}
        item["answers"] = [{
            "question_id": qid, "topic": (questions.get(qid) or {}).get("assessment_topic"),
            "question": (questions.get(qid) or {}).get("question_text"),
            "answer": answer, "type": (questions.get(qid) or {}).get("question_type"),
            "difficulty": (questions.get(qid) or {}).get("difficulty_level"),
            "seconds": state.get("question_time_seconds", {}).get(qid), "answered": True,
        } for qid, answer in raw_answers.items()]
    else:
        item["answers"] = [{
            "question_id": a.get("qid"), "question_index": i + 1,
            "question": QBYID.get(a.get("qid"), {}).get("prompt", "Question text unavailable"),
            "topic": a.get("topic"), "type": a.get("type"), "difficulty": a.get("difficulty"),
            "answer": a.get("answer", ""), "seconds": a.get("seconds"),
            "started_at": a.get("started_at"), "submitted_at": a.get("submitted_at"), "answered": True,
        } for i, a in enumerate(raw_answers) if isinstance(a, dict)]
    item.pop("state", None)
    item["events"] = [dict(e) for e in allr(
        "SELECT id,type,ts AS server_ts,question_id,question_index,seq,client_ts,metadata FROM events WHERE attempt_id=? ORDER BY ts,id",
        (attempt_id,)
    )]
    for event in item["events"]:
        try: event["metadata"] = json.loads(event.get("metadata") or "{}")
        except Exception: event["metadata"] = {}
    interval_pairs = {"tab_hidden": "tab_visible", "blur": "focus", "fullscreen_exit": "fullscreen_enter", "screen_share_stopped": "screen_share_started", "screen_share_unavailable": "screen_share_started", "camera_stopped": "camera_started", "microphone_stopped": "microphone_started"}
    pending = {}
    now_ts = time.time()
    for event in item["events"]:
        question = QBYID.get(event.get("question_id"))
        event["question"] = question.get("prompt") if question else None
        # All database timestamps are Unix seconds. Normalize legacy millisecond
        # values defensively so old attempts cannot collapse to 00:00.
        started_ts = float(item.get("started") or 0)
        event_ts = float(event.get("server_ts") or 0)
        if started_ts > 100_000_000_000:
            started_ts /= 1000
        if event_ts > 100_000_000_000:
            event_ts /= 1000
        event["elapsed_seconds"] = round(max(0, event_ts - started_ts), 1)
        event["elapsed_label"] = (
            f"{int(event['elapsed_seconds'] // 3600):02d}:"
            f"{int((event['elapsed_seconds'] % 3600) // 60):02d}:"
            f"{int(event['elapsed_seconds'] % 60):02d}"
        )
        event["duration_seconds"] = None
        event["duration_status"] = "instant" if event["type"] in {"copy", "cut", "paste"} else None
        if event["type"] in interval_pairs:
            pending.setdefault(event["type"], []).append(event)
        else:
            for start_type, end_type in interval_pairs.items():
                starts = pending.get(start_type) or []
                if end_type == event["type"] and starts:
                    start_event = starts.pop(0)
                    duration = round(max(0, float(event["server_ts"]) - float(start_event["server_ts"])), 1)
                    start_event["duration_seconds"] = duration
                    start_event["duration_status"] = "measured"
                    event["duration_seconds"] = duration
                    event["duration_status"] = "interval_end"
                    break
    for starts in pending.values():
        for start_event in starts:
            if item["status"] == "active":
                start_event["duration_seconds"] = round(max(0, now_ts - float(start_event["server_ts"])), 1)
                start_event["duration_status"] = "ongoing"
            else:
                start_event["duration_status"] = "no_end_event"
    for answer in item["answers"]:
        question_data = QBYID.get(answer.get("question_id")) or {}
        if answer.get("type") == "mcq":
            try:
                option_index = int(answer.get("answer", ""))
                options = question_data.get("options") or []
                if 0 <= option_index < len(options):
                    answer["answer"] = options[option_index]
            except (TypeError, ValueError):
                pass
    # Metadata only: image bytes are fetched one at a time through the
    # authenticated evidence endpoint instead of being inlined as base64.
    evidence_rows = allr("SELECT id,event_id,captured_at,mime_type,size_bytes,expires_at,vision_json,vision_model,vision_at FROM exam_evidence WHERE attempt_id=? AND expires_at>? ORDER BY captured_at", (attempt_id, time.time()))
    item["evidence"] = []
    for e in evidence_rows:
        e = dict(e)
        try:
            vision = json.loads(e["vision_json"]) if e.get("vision_json") else None
        except Exception:
            vision = None
        item["evidence"].append({
            "id": e["id"], "event_id": e["event_id"], "captured_at": e["captured_at"],
            "mime_type": e["mime_type"], "size_bytes": e["size_bytes"], "expires_at": e["expires_at"],
            "url": f"/api/admin/attempts/{attempt_id}/evidence/{e['id']}",
            "vision": vision, "vision_model": e.get("vision_model"), "vision_at": e.get("vision_at"),
        })
    item["integrity"] = item["result"] or {}
    integrity = item["integrity"] or {}
    auto_score = E.honesty_score(
        integrity.get("trust_points", 0), integrity.get("trust_hard_flags") or [])
    honesty = one("""SELECT auto_score,score,status,reason,reviewer_id,reviewed_at,updated_at
                     FROM attempt_honesty_reviews WHERE attempt_id=?""", (attempt_id,))
    item["honesty"] = {
        "auto_score": honesty["auto_score"] if honesty else auto_score,
        "score": honesty["score"] if honesty else auto_score,
        "source": "admin" if honesty else "system",
        "status": honesty["status"] if honesty else "pending",
        "reason": honesty["reason"] if honesty else "",
        "reviewer_id": honesty["reviewer_id"] if honesty else None,
        "reviewed_at": honesty["reviewed_at"] if honesty else None,
    }
    flag_counts = {}
    for event in item["events"]:
        if event["type"] in INTEGRITY_FLAG_TYPES:
            flag_counts[event["type"]] = flag_counts.get(event["type"], 0) + 1
    item["flags"] = [{"type": key, "count": value} for key, value in sorted(flag_counts.items())]
    import main as core
    # The candidate's reply to a "needs more info" review ({note, created} or None).
    item["review_response"] = core.attempt_review_response(attempt_id)
    audit(user["id"], "integrity_attempt_viewed", attempt_id)
    return item


@router.get("/api/admin/attempts/{attempt_id}/evidence/{evidence_id}")
def admin_attempt_evidence_image(attempt_id: str, evidence_id: str, user=Depends(current_user)):
    """Stream one unexpired proctoring evidence image (same scope as the detail view)."""
    admin_only(user, "integrity_review")
    row = one("SELECT mime_type,image_data FROM exam_evidence WHERE id=? AND attempt_id=? AND expires_at>?",
              (evidence_id, attempt_id, time.time()))
    if not row:
        raise HTTPException(404, "Evidence not found or expired")
    mime = row["mime_type"] if row["mime_type"] in ("image/jpeg", "image/png", "image/webp") else "application/octet-stream"
    audit(user["id"], "integrity_evidence_viewed", f"{attempt_id}:{evidence_id}")
    return Response(content=bytes(row["image_data"]), media_type=mime,
                    headers={"Cache-Control": "private, no-store", "X-Content-Type-Options": "nosniff"})


class HonestyReviewInput(BaseModel):
    score: Optional[int] = Field(default=None, ge=0, le=100)
    decision: str = Field(default="pending")
    reason: str = Field(default="", max_length=2000)


@router.post("/api/admin/integrity/attempts/{attempt_id}/honesty")
def admin_honesty_review(attempt_id: str, body: HonestyReviewInput, user=Depends(current_user)):
    """Store, edit, approve or reject the advisory honesty score for one attempt.

    The honesty score is an integrity review signal. It never changes the
    assessment score by itself; the technical score only changes through the
    existing assessment-review endpoint.
    """
    admin_only(user, "integrity_review")
    if body.decision not in ("pending", "approved", "rejected"):
        raise HTTPException(422, "Unsupported honesty decision")
    row = one("SELECT id,result,status FROM attempts WHERE id=?", (attempt_id,))
    if not row:
        raise HTTPException(404, "Assessment attempt not found")
    if row["status"] != "done":
        raise HTTPException(409, "Complete the assessment before reviewing honesty")
    try:
        result = json.loads(row["result"]) if row["result"] else {}
    except Exception:
        result = {}
    auto_score = E.honesty_score(
        result.get("trust_points", 0), result.get("trust_hard_flags") or [])
    existing = one("""SELECT score,status,reason,reviewer_id,reviewed_at
                      FROM attempt_honesty_reviews WHERE attempt_id=?""", (attempt_id,))
    score = int(body.score) if body.score is not None else (
        int(existing["score"]) if existing else auto_score)
    decision = body.decision
    reason = body.reason.strip()
    if decision in ("approved", "rejected") and len(reason) < 3:
        raise HTTPException(422, "A reason is required to approve or reject the honesty score")
    now = time.time()
    reviewed_at = None
    reviewer_id = user["id"]
    if decision == "pending" and existing:
        reviewed_at = existing["reviewed_at"]
        reviewer_id = existing["reviewer_id"] or user["id"]
    elif decision != "pending":
        reviewed_at = now
    run("""INSERT INTO attempt_honesty_reviews
               (attempt_id,auto_score,score,status,reason,reviewer_id,reviewed_at,updated_at)
           VALUES (?,?,?,?,?,?,?,?)
           ON CONFLICT(attempt_id) DO UPDATE SET auto_score=excluded.auto_score,
               score=excluded.score,status=excluded.status,reason=excluded.reason,
               reviewer_id=excluded.reviewer_id,reviewed_at=excluded.reviewed_at,
               updated_at=excluded.updated_at""",
        (attempt_id, auto_score, score, decision, reason, reviewer_id, reviewed_at, now))
    audit(user["id"], "exam_honesty_reviewed", f"{attempt_id}:{decision}:{score}:{reason[:200]}")
    import assessment_workflow as workflow
    publication = workflow.sync_release(attempt_id)
    return {"attempt_id": attempt_id, "honesty": {
        "auto_score": auto_score, "score": score, "source": "admin",
        "status": decision, "reason": reason,
        "reviewer_id": reviewer_id, "reviewed_at": reviewed_at}, **publication}


@router.get("/api/admin/assessment-reviews")
def admin_assessment_reviews(user=Depends(current_user), limit: int = 300, offset: int = 0):
    admin_only(user, "assessment_review")
    import main as core
    core.finalize_expired_attempts()  # expired attempts must not show as active
    limit, offset = _page(limit, offset, 300, 500)
    where = """ FROM attempts a JOIN users u ON u.id=a.user_id
                   LEFT JOIN admin_attempt_reviews r ON r.attempt_id=a.id
                   WHERE a.status='done' OR (a.appeal IS NOT NULL AND a.appeal!='')"""
    total = one("SELECT COUNT(*) AS n" + where)["n"]
    # The admin-only answer state is read in the same query (no per-row SELECT).
    rows = allr("""SELECT a.id,a.user_id,a.kind,a.status,a.started,a.finished,a.result,a.appeal,a.state,
                   u.name AS candidate_name,u.email,
                   r.decision AS review_decision,r.reason AS review_reason,r.reviewed_at""" + where + """
                   ORDER BY CASE WHEN a.appeal IS NOT NULL AND a.appeal!='' AND r.decision IS NULL THEN 0 ELSE 1 END,
                   COALESCE(a.finished,a.started) DESC, a.id LIMIT ? OFFSET ?""", (limit, offset))
    # One query for every evaluation draft avoids an N+1 lookup while building the queue.
    evaluations_by_attempt = {}
    honesty_by_attempt = {}
    if rows:
        ids = [r["id"] for r in rows]
        placeholders = ",".join("?" for _ in ids)
        for evaluation in allr(
                f"SELECT * FROM answer_evaluations WHERE attempt_id IN ({placeholders})", tuple(ids)):
            evaluations_by_attempt.setdefault(evaluation["attempt_id"], []).append(
                evaluation_view(evaluation))
        honesty_by_attempt = {review["attempt_id"]: dict(review) for review in allr(
            f"SELECT * FROM attempt_honesty_reviews WHERE attempt_id IN ({placeholders})", tuple(ids))}
    responses = core.latest_review_responses([r["id"] for r in rows]) if rows else {}
    items=[]
    for row in rows:
        item=dict(row)
        item["review_response"]=responses.get(item["id"])
        try: item["result"]=json.loads(item["result"]) if item["result"] else None
        except Exception: item["result"]=None
        # The state is admin-only here. Preserve the original response for manual review;
        # legacy attempts created before response capture are explicitly marked unavailable.
        raw_state = item.pop("state", None)
        try:
            state = json.loads(raw_state) if raw_state else {}
        except Exception:
            state = {}
        evidence = []
        if state.get("graphrag"):
            saved_answers = state.get("answers", {})
            grade_map = {x.get("question_id"): x for x in (item.get("result") or {}).get("question_results", [])}
            for index, question in enumerate(state.get("selected_questions", []), start=1):
                raw_answer = saved_answers.get(question.get("id"))
                grade = grade_map.get(question.get("id"), {})
                qtype = str(question.get("question_type", "")).lower()
                objective = qtype in ("mcq", "multiple choice") or ("sql" in qtype and bool(question.get("reference_answer")))
                evidence.append({
                    "number": index, "question_id": question.get("id"),
                    "topic": question.get("assessment_topic"), "assessment_section": question.get("assessment_section"),
                    "type": question.get("question_type"), "difficulty": question.get("difficulty_level"),
                    "question": question.get("question_text") or "Question text unavailable",
                    "options": question.get("options") or [], "candidate_answer": raw_answer,
                    "selected_option": raw_answer if objective else None,
                    "expected_answer": grade.get("correct_answer") or (question.get("correct_answer") if objective else question.get("reference_answer")),
                    "explanation": question.get("explanation"),
                    "grading_rubric": question.get("grading_rubric"),
                    "answer_available": raw_answer is not None and str(raw_answer).strip() != "",
                    "automated_correct": (grade.get("review_status") == "correct") if objective else None,
                    "review_status": grade.get("review_status") or ("objective_auto_graded" if objective else "pending_human_review"),
                    "marks": question.get("marks", 1), "time_allocation": question.get("time_allocation"),
                    "max_marks": question.get("marks", 1), "awarded_marks": grade.get("awarded_marks"),
                    "objective": objective,
                    "time_seconds": grade.get("time_seconds", 0)
                })
        else:
            for index, saved in enumerate(state.get("answers", []), start=1):
                question = QBYID.get(saved.get("qid"), {})
                raw_answer = saved.get("answer")
                options = question.get("options") or []
                selected_option = None
                if saved.get("type") == "mcq" and raw_answer not in (None, ""):
                    try:
                        selected_option = options[int(raw_answer)]
                    except (ValueError, TypeError, IndexError):
                        selected_option = str(raw_answer)
                evidence.append({
                    "number": index, "question_id": saved.get("qid"),
                    "topic": saved.get("topic") or question.get("topic"),
                    "type": saved.get("type") or question.get("type"),
                    "difficulty": saved.get("difficulty") or question.get("difficulty"),
                    "question": question.get("prompt") or "Question text unavailable",
                    "options": options, "candidate_answer": raw_answer,
                    "selected_option": selected_option, "answer_available": raw_answer is not None,
                    "automated_correct": saved.get("correct"), "time_seconds": saved.get("seconds")
                })
        evaluations = evaluations_by_attempt.get(item["id"], []) if state.get("graphrag") else []
        eval_map = {e.get("question_id"): e for e in evaluations}
        for entry in evidence:
            evaluation = eval_map.get(entry.get("question_id"))
            if evaluation:
                entry["evaluation"] = evaluation
                entry["max_marks"] = evaluation.get("max_marks")
                entry["awarded_marks"] = (evaluation.get("final_marks")
                                          if evaluation.get("status") == "approved" else None)
                entry["ai_marks"] = evaluation.get("ai_marks")
                entry["evaluation_status"] = evaluation.get("status")
                entry["review_status"] = ("pending_admin_approval"
                                          if evaluation.get("status") == "pending_approval"
                                          else evaluation.get("status"))
        item["evaluations"] = evaluations
        item["evaluation_summary"] = (item.get("result") or {}).get("evaluation_summary")
        item["answer_evidence"] = evidence
        item["answer_evidence_complete"] = bool(evidence) and all(x["answer_available"] for x in evidence)
        item["manual_review_required"] = bool(item.get("result") and item["result"].get("manual_review_required"))
        import assessment_workflow as workflow
        item["publication"] = workflow.review_state(item["id"], attempt=item,
            academic={"decision": item["review_decision"], "reviewed_at": item["reviewed_at"]} if item["review_decision"] else None,
            honesty=honesty_by_attempt.get(item["id"]), evaluations=evaluations)
        item["honesty"] = item["publication"].get("honesty")
        if state.get("graphrag"):
            item["evaluation_method"] = (
                "MCQs and reference-answer SQL are graded deterministically. Descriptive, scenario, "
                "coding and analytical answers receive a stored-rubric draft (keyword coverage and "
                "reference similarity) with partial marks. No external model grades the answer. Every draft is "
                "pending administrator approval and can be edited.")
        else:
            item["evaluation_method"] = (
                "Deterministic answer-key / SQL grader; no generative AI score was produced.")
        items.append(item)
    return {"items":items,"total":total,"limit":limit,"offset":offset}


@router.get("/api/admin/attempts/{attempt_id}/evaluations")
def admin_attempt_evaluations(attempt_id: str, user=Depends(current_user)):
    admin_only(user, "assessment_review")
    if not one("SELECT id FROM attempts WHERE id=?", (attempt_id,)):
        raise HTTPException(404, "Assessment attempt not found")
    try:
        import ai_providers as AIP
        llm_configured = AIP.any_provider_configured()
    except Exception:
        llm_configured = False
    evaluations = attempt_evaluations(attempt_id)
    pending = sum(1 for e in evaluations if e.get("status") == "pending_approval")
    return {"attempt_id": attempt_id, "items": evaluations, "llm_configured": llm_configured,
            "pending_admin_approval": pending,
            "note": "AI-assisted drafts are advisory and never counted until an administrator approves them."}


@router.post("/api/admin/attempts/{attempt_id}/evaluate")
def admin_run_answer_evaluations(attempt_id: str, body: Optional[EvaluationRunInput] = None,
                                 user=Depends(current_user)):
    """Run the hybrid (keyword + similarity + optional LLM) evaluator on demand.

    Drafts are stored as ``pending_approval``. Approved or administrator-edited
    evaluations are never overwritten by a re-run.
    """
    admin_only(user, "assessment_review")
    row = one("""SELECT a.*,u.name AS candidate_name FROM attempts a
                 JOIN users u ON u.id=a.user_id WHERE a.id=?""", (attempt_id,))
    if not row:
        raise HTTPException(404, "Assessment attempt not found")
    if row["status"] != "done":
        raise HTTPException(409, "Assessment must be submitted before evaluation")
    try:
        state = json.loads(row["state"]) if row["state"] else {}
        result = json.loads(row["result"]) if row["result"] else {}
    except Exception:
        raise HTTPException(409, "Attempt state is unavailable")
    if not state.get("graphrag"):
        raise HTTPException(409, "Hybrid evaluation is available for GraphRAG assessments only")

    wanted = set((body.question_ids if body and body.question_ids else []) or [])
    # Stored-key/rubric drafts are produced by engine.py. External model marks
    # must not enter grading (AGENTS.md); course explanations are separate.
    llm_configured = False

    existing = {e["question_id"]: e for e in attempt_evaluations(attempt_id)}
    answers = state.get("answers", {}) or {}
    evaluated, skipped = 0, 0
    llm_calls = 0
    for question in state.get("selected_questions", []):
        qid = question.get("id")
        if wanted and qid not in wanted:
            continue
        qtype = str(question.get("question_type", "")).lower()
        objective = qtype in ("mcq", "multiple choice") or (
            "sql" in qtype and bool(str(question.get("reference_answer", "")).strip()))
        if objective:
            continue
        prior = existing.get(qid)
        if prior and prior.get("status") != "pending_approval":
            skipped += 1
            continue
        answer = str(answers.get(qid, "") or "")
        reference = str(question.get("correct_answer") or "")
        rubric = " ".join(part for part in (question.get("grading_rubric"),
                                             question.get("reference_answer")) if part)
        max_marks = float(question.get("marks") or 1)
        redacted, _ = E.redact(answer, [row["candidate_name"] or ""],
                               assume_first_line_name=False)
        llm_opinion = None
        draft = E.evaluate_descriptive_answer(
            answer, reference=reference, rubric=rubric,
            question=str(question.get("question_text") or ""), max_marks=max_marks,
            llm=llm_opinion)
        evaluation = upsert_answer_evaluation(attempt_id, qid, draft)
        existing[qid] = evaluation
        evaluated += 1

    evaluations = attempt_evaluations(attempt_id)
    eval_map = {e["question_id"]: e for e in evaluations}
    for question_result in result.get("question_results", []) or []:
        evaluation = eval_map.get(question_result.get("question_id"))
        if evaluation and not question_result.get("objective", False):
            question_result["ai_marks"] = evaluation.get("ai_marks")
            question_result["ai_confidence"] = evaluation.get("confidence")
            question_result["ai_method"] = evaluation.get("method")
            question_result["evaluation_status"] = evaluation.get("status")
            if evaluation.get("status") == "approved":
                question_result["awarded_marks"] = evaluation.get("final_marks")
                question_result["review_status"] = "human_approved"
    result = recompute_attempt_scores(result, evaluations)
    result["evaluation_summary"]["llm_configured"] = llm_configured
    run("UPDATE attempts SET result=? WHERE id=?", (json.dumps(result), attempt_id))
    audit(user["id"], "answer_evaluations_run", attempt_id + f":{evaluated}")
    return {"attempt_id": attempt_id, "items": evaluations, "evaluated": evaluated,
            "skipped_approved": skipped, "llm_configured": llm_configured,
            "llm_calls": llm_calls,
            "note": ("Drafts are pending administrator approval; no candidate score changed."
                     if evaluated else "No pending descriptive answers needed evaluation.")}


@router.patch("/api/admin/attempts/{attempt_id}/evaluations/{question_id}")
def admin_edit_evaluation(attempt_id: str, question_id: str, body: EvaluationEditInput,
                          user=Depends(current_user)):
    """Administrator override for one AI-assisted descriptive evaluation."""
    admin_only(user, "assessment_review")
    attempt = one("SELECT id,result,status FROM attempts WHERE id=?", (attempt_id,))
    if not attempt:
        raise HTTPException(404, "Assessment attempt not found")
    if attempt["status"] != "done":
        raise HTTPException(409, "Assessment must be submitted before editing marks")
    if body.question_id != question_id:
        raise HTTPException(422, "Question id must match the URL")
    current = one("SELECT * FROM answer_evaluations WHERE attempt_id=? AND question_id=?",
                  (attempt_id, question_id))
    if not current:
        result = json.loads(attempt["result"] or "{}")
        question = next((q for q in result.get("question_results", []) if q.get("question_id") == question_id and q.get("objective")), None)
        if not question:
            raise HTTPException(404, "Evaluation not found")
        if body.marks is None or not 0 <= body.marks <= float(question.get("max_marks") or 1):
            raise HTTPException(422, "Enter marks within the question's allowed range")
        if len(body.admin_note.strip()) < 3:
            raise HTTPException(422, "Explain the objective mark adjustment in an administrator note")
        upsert_answer_evaluation(attempt_id, question_id, {"max_marks": question.get("max_marks", 1), "ai_marks": question.get("awarded_marks", 0), "method": "objective_admin_review_v1"})
        current = one("SELECT * FROM answer_evaluations WHERE attempt_id=? AND question_id=?", (attempt_id, question_id))
    max_marks = float(current["max_marks"] or 1)
    if body.status == "approved" and "missing_stored_rubric" in evaluation_view(current).get("flags", []) and (body.marks is None or len(body.admin_note.strip()) < 3):
        raise HTTPException(422, "A missing-rubric response requires explicit human marks and a review note")
    if body.marks is not None and not (0 <= float(body.marks) <= max_marks):
        raise HTTPException(422, f"Marks must be between 0 and {max_marks:g}")
    marks = body.marks
    if marks is None and body.status == "approved":
        marks = (current["final_marks"] if current["final_marks"] is not None
                 else current["ai_marks"])
    evaluation = evaluation_view(current)
    saved = upsert_answer_evaluation(
        attempt_id, question_id, evaluation, status=body.status, final_marks=marks,
        admin_note=body.admin_note.strip(), additional_info=body.additional_info.strip(),
        reviewer_id=user["id"])
    review = one("SELECT decision FROM admin_attempt_reviews WHERE attempt_id=?", (attempt_id,))
    if attempt["result"]:
        evaluations = attempt_evaluations(attempt_id)
        try:
            result = json.loads(attempt["result"]) if attempt["result"] else {}
        except Exception:
            result = {}
        for question_result in result.get("question_results", []) or []:
            entry = next((e for e in evaluations
                          if e["question_id"] == question_result.get("question_id")), None)
            if entry and not question_result.get("objective", False):
                question_result["evaluation_status"] = entry.get("status")
                if entry.get("status") == "approved":
                    question_result["awarded_marks"] = entry.get("final_marks")
                    question_result["review_status"] = "human_approved"
        result = recompute_attempt_scores(result, evaluations)
        run("UPDATE attempts SET result=? WHERE id=?", (json.dumps(result), attempt_id))
    if review and review["decision"] == "approved":
        run("UPDATE admin_attempt_reviews SET decision='needs_more_info',reason=?,reviewer_id=?,reviewed_at=? WHERE attempt_id=?",
            ("Marks changed; review and approve the revised academic result.", user["id"], time.time(), attempt_id))
    import assessment_workflow as workflow
    workflow.sync_release(attempt_id)
    audit(user["id"], "answer_evaluation_edited",
          attempt_id + ":" + question_id + ":" + str(marks) + ":" + body.status)
    return saved


@router.post("/api/admin/attempts/{attempt_id}/review")
def admin_review_attempt(attempt_id: str, body: AdminReviewInput, user=Depends(current_user)):
    admin_only(user, "assessment_review")
    if body.decision not in ("approved", "needs_more_info", "invalidated"):
        raise HTTPException(422, "Unsupported review decision")
    attempt = one("SELECT id,user_id,result,status FROM attempts WHERE id=?", (attempt_id,))
    if not attempt:
        raise HTTPException(404, "Assessment attempt not found")
    if attempt["status"] != "done" or not attempt["result"]:
        raise HTTPException(409, "Assessment must be submitted before review")
    # Validate every submitted override BEFORE writing any decision or mark.
    evaluations = attempt_evaluations(attempt_id)
    validation_map = {e["question_id"]: e for e in evaluations}
    seen = set()
    for item in body.evaluations:
        current = validation_map.get(item.question_id)
        if not current or item.question_id in seen:
            raise HTTPException(422, "Unknown or duplicate evaluation question id")
        seen.add(item.question_id)
        if item.marks is not None and not 0 <= item.marks <= float(current.get("max_marks") or 1):
            raise HTTPException(422, f"Marks for {item.question_id} are out of range")
    explicit_overrides = {item.question_id: item for item in body.evaluations}
    if body.decision == "approved":
        for evaluation in evaluations:
            if "missing_stored_rubric" not in evaluation.get("flags", []) or evaluation["status"] == "approved":
                continue
            override = explicit_overrides.get(evaluation["question_id"])
            if not override or override.marks is None or len(override.admin_note.strip()) < 3:
                raise HTTPException(409, "A response has no stored rubric. Enter explicit human marks and a review note before approving it.")
    result_for_validation = json.loads(attempt["result"])
    missing = [q["question_id"] for q in result_for_validation.get("question_results", []) if not q.get("objective", True) and q["question_id"] not in validation_map]
    if body.decision == "approved" and missing:
        raise HTTPException(409, "Some responses have no evaluation draft. Run the evaluator before approving.")
    now = time.time()
    # Commit the marks, recomputed result and academic decision as one unit.
    # A concurrent honesty review cannot observe half-approved marks.
    with _transaction() as conn:
        locked = conn.execute("SELECT result FROM attempts WHERE id=?" + (" FOR UPDATE" if DATABASE_URL else ""), (attempt_id,)).fetchone()
        result = json.loads(locked["result"])
        current_evaluations = {e["question_id"]: dict(e) for e in conn.execute("SELECT * FROM answer_evaluations WHERE attempt_id=?", (attempt_id,)).fetchall()}
        for item in body.evaluations:
            current = current_evaluations[item.question_id]
            target_marks = item.marks if item.marks is not None else current["final_marks"] if current["final_marks"] is not None else current["ai_marks"]
            target_status = "approved" if body.decision == "approved" else "rejected" if body.decision == "invalidated" else "pending_approval"
            conn.execute("""UPDATE answer_evaluations SET status=?,final_marks=?,admin_note=?,additional_info=?,reviewed_by=?,reviewed_at=?
                            WHERE attempt_id=? AND question_id=?""",
                         (target_status, target_marks, item.admin_note.strip(), item.additional_info.strip(), user["id"], now, attempt_id, item.question_id))
        if body.decision == "approved":
            conn.execute("""UPDATE answer_evaluations SET status='approved',final_marks=COALESCE(final_marks,ai_marks),reviewed_by=?,reviewed_at=?
                            WHERE attempt_id=? AND status='pending_approval'""", (user["id"], now, attempt_id))
        elif body.decision == "invalidated":
            conn.execute("UPDATE answer_evaluations SET status='rejected',reviewed_by=?,reviewed_at=? WHERE attempt_id=?", (user["id"], now, attempt_id))
        evaluations = [evaluation_view(e) for e in conn.execute("SELECT * FROM answer_evaluations WHERE attempt_id=?", (attempt_id,)).fetchall()]
        if result.get("question_results"):
            result = recompute_attempt_scores(result, evaluations)
        result.update({"review_status": body.decision, "human_review_decision": body.decision,
                       "human_review_reason": body.reason.strip(), "reviewed_at": now, "reviewer_id": user["id"],
                       "manual_review_required": body.decision == "needs_more_info" or any(e["status"] == "pending_approval" for e in evaluations)})
        conn.execute("UPDATE attempts SET result=? WHERE id=?", (json.dumps(result), attempt_id))
        conn.execute("""INSERT INTO admin_attempt_reviews(attempt_id,decision,reason,reviewer_id,reviewed_at)
                        VALUES (?,?,?,?,?) ON CONFLICT(attempt_id) DO UPDATE SET decision=excluded.decision,
                        reason=excluded.reason,reviewer_id=excluded.reviewer_id,reviewed_at=excluded.reviewed_at""",
                     (attempt_id, body.decision, body.reason.strip(), user["id"], now))
        if body.decision == "invalidated":
            # A fresh invalidation starts a new appeal cycle. Stale appeal text or
            # an earlier decision must not block the candidate from appealing it.
            conn.execute("UPDATE attempts SET appeal=NULL WHERE id=?", (attempt_id,))
            conn.execute("DELETE FROM admin_appeal_decisions WHERE attempt_id=?", (attempt_id,))

    import assessment_workflow as workflow
    publication = workflow.sync_release(attempt_id)
    passport_id = publication["passport_id"]
    learning_path_updated = publication["publication"]["ready"]

    audit(user["id"], "assessment_result_reviewed", attempt_id + ":" + body.decision + ":" + body.reason.strip())
    return {"attempt_id": attempt_id, "decision": body.decision,
            "review_status": body.decision,
            "passport_id": passport_id,
            "learning_path_updated": learning_path_updated,
            "publication": publication["publication"], "release_id": publication["release_id"],
            "note": ("The original answer record is preserved. Only administrator-approved "
                     "descriptive marks are counted; AI drafts never change a score by themselves.")}



def _appeals_eligible_admin_ids():
    """Admin accounts that may decide appeals (staff role defaults to super admin)."""
    rows = allr("""SELECT DISTINCT u.id FROM users u
                   JOIN user_roles r ON r.user_id=u.id AND r.role='admin'
                   JOIN admin_staff_roles s ON s.user_id=u.id
                   LEFT JOIN admin_user_status st ON st.user_id=u.id
                   WHERE s.admin_role IN ('super_admin','trust_safety_reviewer')
                     AND (st.status IS NULL OR st.status!='suspended')""")
    return {row["id"] for row in rows}


@router.get("/api/admin/appeals")
def admin_appeals(user=Depends(current_user), limit: int = 300, offset: int = 0):
    admin_only(user, "appeals")
    limit, offset = _page(limit, offset, 300, 500)
    total = one("SELECT COUNT(*) AS n FROM attempts a WHERE a.appeal IS NOT NULL AND a.appeal!=''")["n"]
    rows = allr("""SELECT a.id AS attempt_id,a.appeal,a.kind,a.finished,u.id AS user_id,
                          u.name AS candidate_name,u.email,
                          r.decision AS review_decision,r.reviewer_id AS original_reviewer_id,
                          ru.name AS original_reviewer_name,
                          d.decision,d.reason AS review_reason,d.decided_at,
                          d.reviewer_id AS appeal_reviewer_id,au.name AS appeal_reviewer_name,
                          h.status AS honesty_status,h.reviewer_id AS honesty_reviewer_id
                   FROM attempts a JOIN users u ON u.id=a.user_id
                   LEFT JOIN admin_attempt_reviews r ON r.attempt_id=a.id
                   LEFT JOIN attempt_honesty_reviews h ON h.attempt_id=a.id
                   LEFT JOIN users ru ON ru.id=r.reviewer_id
                   LEFT JOIN admin_appeal_decisions d ON d.attempt_id=a.id
                   LEFT JOIN users au ON au.id=d.reviewer_id
                   WHERE a.appeal IS NOT NULL AND a.appeal!=''
                   ORDER BY CASE WHEN d.decision IS NULL OR d.decision='needs_more_info' THEN 0 ELSE 1 END,
                            a.finished DESC, a.id LIMIT ? OFFSET ?""", (limit, offset))
    other_admin_available = bool(_appeals_eligible_admin_ids() - {user["id"]})
    items = []
    for row in rows:
        item = dict(row)
        item["open"] = item["decision"] in (None, "needs_more_info")
        # Appealable outcomes: an invalidated result or a rejected honesty review.
        item["appealed_outcome"] = ("invalidated" if item["review_decision"] == "invalidated" else
                                    "honesty_rejected" if item["honesty_status"] == "rejected" else None)
        original = {item["original_reviewer_id"] if item["review_decision"] == "invalidated" else None,
                    item["honesty_reviewer_id"] if item["honesty_status"] == "rejected" else None} - {None}
        separation_blocked = (user["id"] in original and other_admin_available)
        item["can_decide"] = bool(item["open"] and item["appealed_outcome"] and not separation_blocked)
        item["blocked_reason"] = (
            "For separation of duties, an appeal against your own review must be decided by another administrator."
            if separation_blocked else
            "" if item["can_decide"] else
            "This appeal already has a final decision."
            if not item["open"] else
            "This result is no longer invalidated or honesty-rejected, so the appeal is already resolved."
        )
        item["other_admin_available"] = other_admin_available
        items.append(item)
    return {"items": items, "total": total, "limit": limit, "offset": offset}


@router.post("/api/admin/appeals/{attempt_id}/decision")
def admin_appeal_decision(attempt_id: str, body: AdminReviewInput, user=Depends(current_user)):
    admin_only(user, "appeals")
    if body.decision not in ("upheld", "overturned", "needs_more_info"):
        raise HTTPException(422, "Unsupported appeal decision")
    att = one("SELECT id,result,status FROM attempts WHERE id=? AND appeal IS NOT NULL AND appeal!=''", (attempt_id,))
    if not att:
        raise HTTPException(404, "Appeal not found")
    review = one("SELECT decision,reason,reviewer_id FROM admin_attempt_reviews WHERE attempt_id=?", (attempt_id,))
    honesty_row = one("SELECT status,reviewer_id FROM attempt_honesty_reviews WHERE attempt_id=?", (attempt_id,))
    academic_invalidated = bool(review and review["decision"] == "invalidated")
    honesty_rejected = bool(honesty_row and honesty_row["status"] == "rejected")
    if not academic_invalidated and not honesty_rejected:
        raise HTTPException(409, "This appeal is already resolved because the result is no longer invalidated or honesty-rejected.")
    original_reviewers = ({review["reviewer_id"]} if academic_invalidated else set()) |                          ({honesty_row["reviewer_id"]} if honesty_rejected else set())

    eligible_admins = _appeals_eligible_admin_ids()
    other_admin_available = bool(eligible_admins - {user["id"]})
    single_admin_override = False
    if user["id"] in original_reviewers:
        if other_admin_available:
            raise HTTPException(409, "For separation of duties, an appeal against your own review must be decided by another administrator.")
        # A single-admin deployment cannot satisfy separation of duties. Record the
        # override so the audit trail shows that the same reviewer closed the case.
        single_admin_override = True

    reason = body.reason.strip()
    now = time.time()
    publication = None
    if body.decision == "overturned" and not academic_invalidated:
        # Honesty-rejected result: the academic review stands; the appeal
        # overrides the human honesty rejection (advisory signal only).
        with _transaction() as conn:
            conn.execute("""UPDATE attempt_honesty_reviews SET status='approved',reason=?,reviewer_id=?,
                            reviewed_at=?,updated_at=? WHERE attempt_id=?""",
                         ("Appeal overturned: " + reason, user["id"], now, now, attempt_id))
            conn.execute("""INSERT INTO admin_appeal_decisions(attempt_id,decision,reason,reviewer_id,decided_at)
                            VALUES (?,?,?,?,?) ON CONFLICT(attempt_id) DO UPDATE SET decision=excluded.decision,
                            reason=excluded.reason,reviewer_id=excluded.reviewer_id,decided_at=excluded.decided_at""",
                         (attempt_id, body.decision, reason, user["id"], now))
    elif body.decision == "overturned":
        with _transaction() as conn:
            if honesty_rejected:
                conn.execute("""UPDATE attempt_honesty_reviews SET status='approved',reason=?,reviewer_id=?,
                                reviewed_at=?,updated_at=? WHERE attempt_id=?""",
                             ("Appeal overturned: " + reason, user["id"], now, now, attempt_id))
            locked = conn.execute("SELECT result FROM attempts WHERE id=?" + (" FOR UPDATE" if DATABASE_URL else ""), (attempt_id,)).fetchone()
            result = json.loads(locked["result"] or "{}")
            # Invalidation rejected every response mark. An overturn restores marks
            # a human had already approved; drafts that never had human marks stay
            # pending instead of being silently promoted to verified scores.
            conn.execute("""UPDATE answer_evaluations SET status='approved',reviewed_by=?,reviewed_at=?
                            WHERE attempt_id=? AND status='rejected' AND final_marks IS NOT NULL""",
                         (user["id"], now, attempt_id))
            conn.execute("""UPDATE answer_evaluations SET status='pending_approval'
                            WHERE attempt_id=? AND status='rejected' AND final_marks IS NULL""",
                         (attempt_id,))
            evaluations = [evaluation_view(e) for e in conn.execute(
                "SELECT * FROM answer_evaluations WHERE attempt_id=?", (attempt_id,)).fetchall()]
            if result.get("question_results"):
                result = recompute_attempt_scores(result, evaluations)
            result.update({
                "review_status": "approved", "human_review_decision": "approved",
                "human_review_reason": "Appeal overturned: " + reason,
                "reviewed_at": now, "reviewer_id": user["id"],
                "manual_review_required": any(e["status"] == "pending_approval" for e in evaluations),
            })
            conn.execute("UPDATE attempts SET result=? WHERE id=?", (json.dumps(result), attempt_id))
            conn.execute("""INSERT INTO admin_attempt_reviews(attempt_id,decision,reason,reviewer_id,reviewed_at)
                            VALUES (?,?,?,?,?) ON CONFLICT(attempt_id) DO UPDATE SET decision=excluded.decision,
                            reason=excluded.reason,reviewer_id=excluded.reviewer_id,reviewed_at=excluded.reviewed_at""",
                         (attempt_id, "approved", "Appeal overturned: " + reason, user["id"], now))
            conn.execute("""INSERT INTO admin_appeal_decisions(attempt_id,decision,reason,reviewer_id,decided_at)
                            VALUES (?,?,?,?,?) ON CONFLICT(attempt_id) DO UPDATE SET decision=excluded.decision,
                            reason=excluded.reason,reviewer_id=excluded.reviewer_id,decided_at=excluded.decided_at""",
                         (attempt_id, body.decision, reason, user["id"], now))
    else:
        run("""INSERT INTO admin_appeal_decisions(attempt_id,decision,reason,reviewer_id,decided_at)
               VALUES (?,?,?,?,?) ON CONFLICT(attempt_id) DO UPDATE SET decision=excluded.decision,
               reason=excluded.reason,reviewer_id=excluded.reviewer_id,decided_at=excluded.decided_at""",
            (attempt_id, body.decision, reason, user["id"], now))

    import assessment_workflow as workflow
    if body.decision == "overturned":
        publication = workflow.sync_release(attempt_id)
    state = publication["publication"] if publication else workflow.review_state(attempt_id)
    audit(user["id"], "candidate_appeal_decided", attempt_id + ":" + body.decision + ":" + reason)
    if single_admin_override:
        audit(user["id"], "appeal_single_admin_override", attempt_id)
    return {
        "attempt_id": attempt_id, "decision": body.decision,
        "publication": state,
        "passport_id": publication["passport_id"] if publication else None,
        "release_id": publication["release_id"] if publication else None,
        "single_admin_override": single_admin_override,
    }


@router.get("/api/admin/phase-two-requests")
def admin_phase_two_requests(user=Depends(current_user)):
    admin_only(user, "phase_two")
    rows=allr("""SELECT p.id,p.title,p.requirements,p.config_json,p.status,p.deadline,p.created,p.version,p.updated,
                 c.name AS company_name,j.title AS job_title,u.name AS candidate_name
                 FROM phase_two_invites p JOIN companies c ON c.id=p.company_id
                 JOIN jobs j ON j.id=p.job_id JOIN applications a ON a.id=p.application_id
                 JOIN users u ON u.id=a.candidate_id ORDER BY p.created DESC""")
    return {"items":[{**dict(r),"config":json.loads(r["config_json"])} for r in rows]}


@router.post("/api/admin/phase-two-requests/{request_id}/decision")
def admin_phase_two_decision(request_id: str, body: AdminReviewInput, user=Depends(current_user)):
    admin_only(user, "phase_two")
    if body.decision not in ("approved","needs_changes","rejected"):
        raise HTTPException(422,"Unsupported phase-two review decision")
    row=one("""SELECT p.id,p.status,p.version,p.company_id,a.candidate_id,j.title AS job_title,c.name AS company_name
               FROM phase_two_invites p JOIN applications a ON a.id=p.application_id
               JOIN jobs j ON j.id=p.job_id JOIN companies c ON c.id=p.company_id WHERE p.id=?""",(request_id,))
    if not row: raise HTTPException(404,"Assessment request not found")
    if row["status"]!="pending_platform_review":
        raise HTTPException(409,"Only setups awaiting platform review can be decided")
    with _transaction() as conn:
        changed=conn.execute("UPDATE phase_two_invites SET status=?,updated=? WHERE id=? AND status='pending_platform_review'",
                             (body.decision,time.time(),request_id))
        if getattr(changed,"rowcount",1)==0:
            raise HTTPException(409,"Only setups awaiting platform review can be decided")
    audit(user["id"],"phase_two_request_reviewed",request_id+":"+body.decision+":"+body.reason.strip())
    version=row["version"] or 1
    company_users=_company_member_ids(row["company_id"],("owner","recruiter"))
    job=row["job_title"] or "a job"
    if body.decision=="approved":
        _notify(row["candidate_id"],"phase_two_invite","New assessment invitation from "+(row["company_name"] or "a company"),
                "You are invited to a next-stage assessment for "+job+". Accept or decline it in Applications.",
                "applications",dedupe_key=f"phase_two_invite:{request_id}:v{version}")
        _notify(company_users,"phase_two_approved","Next-stage assessment approved",
                "The platform approved your setup for "+job+" and the candidate was invited.",
                "company-applications",dedupe_key=f"phase_two_decision:{request_id}:v{version}")
    else:
        _notify(company_users,"phase_two_"+body.decision,
                "Next-stage assessment "+("needs changes" if body.decision=="needs_changes" else "was not approved"),
                body.reason.strip()[:500],"company-applications",
                dedupe_key=f"phase_two_decision:{request_id}:v{version}")
    return {"id":request_id,"status":body.decision}


@router.get("/api/admin/audit-logs")
def admin_audit_logs(user=Depends(current_user), limit: int = 100, action: str = ""):
    admin_only(user, "audit")
    limit=max(1,min(limit,300))
    if action.strip():
        rows=allr("""SELECT a.id,a.ts,a.actor,a.action,a.target,u.name AS actor_name,u.email AS actor_email
                     FROM audit a LEFT JOIN users u ON u.id=a.actor WHERE a.action LIKE ?
                     ORDER BY a.ts DESC LIMIT ?""",("%"+action.strip()+"%",limit))
    else:
        rows=allr("""SELECT a.id,a.ts,a.actor,a.action,a.target,u.name AS actor_name,u.email AS actor_email
                     FROM audit a LEFT JOIN users u ON u.id=a.actor ORDER BY a.ts DESC LIMIT ?""",(limit,))
    return {"items":[dict(r) for r in rows]}



QUESTION_CATEGORIES = [
    {"id":"CAT-01","name":"SQL","icon":"▤","description":"Queries, joins, indexing and database operations","subcategories":["SQL Basics","Joins","Aggregation","Subqueries","Indexing","Transactions","Query Optimization"]},
    {"id":"CAT-02","name":"DSA","icon":"⌘","description":"Data structures, algorithms and complexity","subcategories":["Arrays & Strings","Linked Lists","Stacks & Queues","Trees","Graphs","Sorting & Searching","Dynamic Programming","Big-O Analysis","Data Structures & Algorithms"]},
    {"id":"CAT-03","name":"Coding","icon":"</>","description":"Programming exercises and implementation","subcategories":["Python","C++","Problem Solving","Debugging","Functions","OOP Coding","Programming Fundamentals","C Programming","JavaScript"]},
    {"id":"CAT-04","name":"RAG & AI","icon":"✳","description":"LLMs, retrieval, embeddings and AI agents","subcategories":["LLM Fundamentals","RAG Pipelines","Embeddings","Vector Databases","Prompt Engineering","AI Agents","Evaluation","LangChain","LangGraph","Machine Learning","Fine-Tuning & PyTorch"]},
    {"id":"CAT-05","name":"Java","icon":"☕","description":"Java language, JVM and ecosystem","subcategories":["Core Java","OOP","Collections","Exception Handling","Multithreading","JVM & Memory","Spring Basics"]},
    {"id":"CAT-06","name":"Scenario-Based","icon":"◇","description":"Practical workplace and technical situations","subcategories":["Troubleshooting","Decision Making","Production Issues","Team Collaboration","Case Study","Debugging Scenario"]},
    {"id":"CAT-07","name":"IQ & Aptitude","icon":"◎","description":"Logical, numerical and analytical reasoning","subcategories":["Logical Reasoning","Numerical Ability","Pattern Recognition","Verbal Reasoning","Data Interpretation"]},
    {"id":"CAT-08","name":"CS Fundamentals","icon":"▦","description":"Core computer science and engineering concepts","subcategories":["Operating Systems","Computer Networks","DBMS","OOP Concepts","Software Engineering","Computer Architecture","Compiler Basics"]},
    {"id":"CAT-09","name":"System Design","icon":"⌘","description":"Architecture, APIs, scalability and reliability","subcategories":["Architecture","API Design","Scalability","Caching","Messaging","Database Design","Security & Reliability"]},
    {"id":"CAT-10","name":"CV Technology Skills","icon":"◇","description":"Technology-specific questions matched to explicitly confirmed CV skills","subcategories":[spec["name"] for spec in TAXONOMY.values()] + ["Other"]},
    {"id":"CAT-11","name":"Backend Frameworks","icon":"▤","description":"FastAPI, Django, Node.js and backend framework engineering","subcategories":["FastAPI","Django","Node.js","Express","REST APIs","Framework Architecture"]},
    {"id":"CAT-12","name":"Frontend Frameworks","icon":"▦","description":"React, Next.js, state management and frontend performance","subcategories":["React","Next.js","React & Next.js","State Management","Performance","Testing"]},
    {"id":"CAT-13","name":"DevOps & Systems","icon":"⌘","description":"Linux, containers, operating systems, CI/CD and deployment","subcategories":["Linux","Docker","Operating Systems","CI/CD","Kubernetes","Cloud Deployment","Monitoring & Observability","Git & Version Control","Infrastructure as Code"]}
]
QUESTION_CATEGORY_BY_ID = {x["id"]:x for x in QUESTION_CATEGORIES}
QUESTION_CATEGORY_BY_NAME = {x["name"].lower():x["id"] for x in QUESTION_CATEGORIES}


def _ensure_question_category(value, actor="Admin"):
    name = re.sub(r"\s+", " ", str(value or "").strip())[:80] or "Uncategorized"
    existing = one("SELECT * FROM question_categories WHERE id=? OR lower(name)=lower(?)", (name, name))
    if existing:
        return dict(existing)
    base = re.sub(r"[^A-Z0-9]+", "-", name.upper()).strip("-")[:24] or "CUSTOM"
    category_id = "CAT-" + base
    if one("SELECT id FROM question_categories WHERE id=?", (category_id,)):
        category_id = "CAT-" + base[:16] + "-" + uuid.uuid4().hex[:6].upper()
    run("INSERT INTO question_categories(id,name,description,icon,subcategories,created_by,created_at) VALUES (?,?,?,?,?,?,?)",
        (category_id,name,"Automatically created from imported question metadata","◇","[]",actor,time.time()))
    return dict(one("SELECT * FROM question_categories WHERE id=?", (category_id,)))


def _seed_question_categories():
    for category in QUESTION_CATEGORIES:
        if not one("SELECT id FROM question_categories WHERE id=?", (category["id"],)):
            run("INSERT INTO question_categories(id,name,description,icon,subcategories,created_by,created_at) VALUES (?,?,?,?,?,?,?)",
                (category["id"],category["name"],category.get("description",""),category.get("icon","◇"),
                 json.dumps(category.get("subcategories",[])),"System",time.time()))


_seed_question_categories()


# Curated, MOCK-labelled practice pool. These items exist ONLY for practice:
# status='practice' is never selected by the exam builders (status='active'),
# so a fresh install can serve practice without exposing live exam items.
# Insert-only by fixed id: an admin edit or archive is never overwritten.
PRACTICE_SEED = [
    ("sql", "CAT-01", "SQL", "Which SQL clause filters rows after GROUP BY?", ["WHERE", "HAVING", "ORDER BY", "LIMIT"], "HAVING"),
    ("sql", "CAT-01", "SQL", "Which join returns only rows with matches in both tables?", ["LEFT JOIN", "FULL OUTER JOIN", "INNER JOIN", "CROSS JOIN"], "INNER JOIN"),
    ("python", "CAT-03", "Python", "Which keyword creates a generator function in Python?", ["return", "yield", "async", "lambda"], "yield"),
    ("python", "CAT-03", "Python", "Which built-in type is immutable?", ["list", "dict", "set", "tuple"], "tuple"),
    ("statistics", "CAT-08", "Statistics", "Which measure is least affected by outliers?", ["Mean", "Median", "Range", "Variance"], "Median"),
    ("visualization", "CAT-08", "Data Visualization", "Which chart best shows a trend over time?", ["Pie chart", "Line chart", "Treemap", "Radar chart"], "Line chart"),
    ("excel", "CAT-08", "Excel", "Which Excel function looks up a value in the first column of a range?", ["VLOOKUP", "SUMIF", "COUNTA", "CONCAT"], "VLOOKUP"),
    ("git", "CAT-13", "Git", "Which command creates a new branch and switches to it?", ["git merge -b", "git switch -c", "git push -u", "git stash"], "git switch -c"),
    ("javascript", "CAT-12", "JavaScript & TypeScript", "Which keyword declares a block-scoped, non-reassignable binding?", ["var", "let", "const", "static"], "const"),
    ("java", "CAT-05", "Java", "Which collection does not allow duplicate elements?", ["ArrayList", "LinkedList", "HashSet", "Vector"], "HashSet"),
    ("docker", "CAT-13", "Docker", "Which Dockerfile instruction sets the default command?", ["RUN", "CMD", "COPY", "EXPOSE"], "CMD"),
    ("linux", "CAT-13", "Linux & Bash", "Which command shows the current working directory?", ["ls", "cd", "pwd", "whoami"], "pwd"),
]


def _seed_practice_questions():
    now = time.time()
    for index, (skill, category, subcategory, text, options, answer) in enumerate(PRACTICE_SEED, start=1):
        run("""INSERT INTO question_bank(id,category_id,subcategory,question_type,difficulty_level,question_text,
               options,correct_answer,explanation,reference_answer,grading_rubric,marks,time_allocation,status,
               created_by,created_at,version) VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?) ON CONFLICT(id) DO NOTHING""",
            (f"practice-{skill}-{index:02d}", category, subcategory, "MCQ", "Easy", text, json.dumps(options),
             answer, "", "", "Deterministic answer-key comparison", 1, 60, "practice",
             "MOCK curated practice pool", now, 1))


try:
    _seed_practice_questions()
except Exception:
    log.exception("Could not seed the practice question pool")


def _guess_question_category(question_text):
    text = str(question_text or "").lower()
    rules = [
        ("Scenario-Based", ("scenario", "production issue", "your team", "your application", "suppose you", "what would you do", "how would you handle")),
        ("RAG & AI", ("rag", "retrieval augmented", "embedding", "vector database", "llm", "large language model", "prompt engineering", "ai agent")),
        ("System Design", ("design a system", "system architecture", "scalability", "high availability", "load balancer", "distributed system", "rate limiting")),
        ("SQL", ("sql", "select ", "join ", "database query", "normalization", "foreign key", "indexing")),
        ("Java", ("java", "jvm", "spring boot", "garbage collection")),
        ("DSA", ("data structure", "algorithm", "big-o", "time complexity", "binary tree", "linked list", "graph traversal", "dynamic programming")),
        ("Coding", ("write a program", "write code", "implement ", "function that", "debug the following", "complete the code", "write a function")),
        ("IQ & Aptitude", ("sequence", "next number", "probability", "logical reasoning", "aptitude", "pattern is", "odd one out")),
        ("CS Fundamentals", ("operating system", "process scheduling", "deadlock", "computer network", "tcp/ip", "oop", "compiler", "software engineering")),
    ]
    for category, keywords in rules:
        if any(keyword in text for keyword in keywords):
            return category
    return ""


def _infer_question_type(question_text, options=None, requested=""):
    options = options if isinstance(options,list) else []
    label = str(requested or "").strip().lower()
    if len(options) >= 2:
        return "MCQ"
    # An explicitly supplied canonical type wins over keyword inference, so an
    # author can file a scenario question that happens to mention "function".
    explicit = {"coding": "Coding", "explainable": "Explainable",
                "scenario-based": "Scenario-Based", "scenario": "Scenario-Based"}
    if label in explicit:
        return explicit[label]
    text = str(question_text or "").lower()
    coding_terms = ("write a program","write code","implement ","function that","code to ",
                    "debug the following","complete the code","write a function","sql query to",
                    "predict the output","find the output","what is the output","trace this code",
                    "def ","print(","#include","public static","console.log(")
    scenario_terms = ("scenario","you are given","you are working","in a production","suppose that",
                      "your team","your application","in this situation","what would you do","how would you handle")
    if any(term in text for term in coding_terms) or label in ("coding","code","programming"):
        return "Coding"
    if any(term in text for term in scenario_terms) or label in ("scenario","scenario-based","case study"):
        return "Scenario-Based"
    return "Explainable"


def _seed_question_bank():
    # The MOCK practice pool is seeded separately and must not suppress this seed.
    if one("SELECT id FROM question_bank WHERE status<>'practice' LIMIT 1"):
        return
    from content import QUESTIONS as curated_questions
    legacy_map = {"sql":"CAT-01","python":"CAT-03","statistics":"CAT-08","visualization":"CAT-08","excel":"CAT-08","git":"CAT-08","communication":"CAT-06"}
    now = time.time()
    for q in curated_questions:
        options = q.get("options") or []
        answer = options[q["answer"]] if q.get("type") == "mcq" and isinstance(q.get("answer"), int) and options else q.get("ref", "")
        run("""INSERT INTO question_bank(id,category_id,subcategory,question_type,difficulty_level,question_text,
               options,correct_answer,explanation,reference_answer,grading_rubric,marks,time_allocation,status,
               created_by,created_at,version) VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?) ON CONFLICT(id) DO NOTHING""",
            (q["id"],legacy_map.get(q.get("topic"),"CAT-08"),"Legacy curated", "MCQ" if q.get("type")=="mcq" else "Coding",
             {1:"Easy",2:"Medium",3:"Hard"}.get(q.get("difficulty"),"Medium"),q.get("prompt",""),
             json.dumps(options),str(answer or ""),q.get("explanation",""),q.get("ref",""),
             "Deterministic answer-key comparison for legacy curated content",1,
             {1:60,2:90,3:120}.get(q.get("difficulty"),90),"active","Curated question bank",now,1))

def _question_payload(raw, actor="Admin"):
    raw = dict(raw or {})
    category_hint = str(raw.get("category") or raw.get("topic") or raw.get("skill") or "").strip()
    supplied_id = str(raw.get("category_id") or "").strip()
    category = category_hint or supplied_id
    category_id = category.upper() if category.upper() in QUESTION_CATEGORY_BY_ID else QUESTION_CATEGORY_BY_NAME.get(category.lower())
    if category and not category_id:
        existing_category = one("SELECT id FROM question_categories WHERE id=? OR lower(name)=lower(?)", (category, category))
        category_id = existing_category["id"] if existing_category else None
    qtext = str(raw.get("question_text") or raw.get("question") or raw.get("prompt") or "").strip()
    requested_type = str(raw.get("question_type") or raw.get("type") or "").strip()
    difficulty = str(raw.get("difficulty_level") or raw.get("difficulty") or "Medium").strip().title()
    if difficulty not in ("Easy","Medium","Hard"):
        difficulty = {"1":"Easy","2":"Medium","3":"Hard"}.get(difficulty,"")
    options = raw.get("options") or []
    if isinstance(options,str):
        try: options=json.loads(options)
        except Exception: options=[x.strip() for x in re.split(r"\s*[|;]\s*",options) if x.strip()]
    if not isinstance(options,list): options=[]
    options=[str(x).strip() for x in options if str(x).strip()]
    qtype = _infer_question_type(qtext, options, requested_type)
    category_id = _ensure_question_category(category_id or category or _guess_question_category(qtext) or "Uncategorized", actor)["id"]
    try: marks=float(raw.get("marks") if raw.get("marks") not in (None, "") else 1)
    except (TypeError,ValueError): marks=0
    try:
        if raw.get("time_allocation") not in (None,""):
            seconds=int(float(raw.get("time_allocation")))
        elif raw.get("time_allocation_seconds") not in (None,""):
            seconds=int(float(raw.get("time_allocation_seconds")))
        else:
            seconds=int(float(raw.get("time_allocation_minutes") or raw.get("time_minutes") or 1)*60)
    except (TypeError,ValueError): seconds=0
    status=str(raw.get("status") or "draft").lower()
    errors=[]
    if not category_id: errors.append("Choose a valid category.")
    if not qtext: errors.append("Question text is required.")
    if not qtype: errors.append("Question type is required.")
    if difficulty not in ("Easy","Medium","Hard"): errors.append("Difficulty must be Easy, Medium or Hard.")
    if marks<0.5 or marks>100: errors.append("Marks must be between 0.5 and 100.")
    if seconds<15 or seconds>7200: errors.append("Time allocation must be 15–7200 seconds.")
    if status not in QUESTION_STATUSES: errors.append("Status must be Draft, Active, Practice or Archived.")
    if len(qtext)>10000: errors.append("Question text is too long.")
    if len(options)>10: errors.append("A question can have at most 10 options.")
    if qtype == "MCQ" and len(options)<2: errors.append("MCQ requires at least two options.")
    correct_answer = _canonical_mcq_answer(
        str(raw.get("correct_answer") if raw.get("correct_answer") is not None else raw.get("answer") or "").strip(),
        options if qtype == "MCQ" else [])
    payload = {"id":str(raw.get("id") or uuid.uuid4().hex[:12]),"category_id":category_id or "",
        "subcategory":str(raw.get("subcategory") or "General").strip()[:100],"question_type":qtype[:40],
        "difficulty_level":difficulty,"question_text":qtext,"options":options,
        "correct_answer":correct_answer,
        "explanation":str(raw.get("explanation") or "").strip(),
        "reference_answer":str(raw.get("reference_answer") or raw.get("reference") or "").strip(),
        "grading_rubric":str(raw.get("grading_rubric") or raw.get("rubric") or "").strip(),
        "marks":marks,"time_allocation":seconds,"status":status,"created_by":actor,
        "created_at":time.time(),"version":int(raw.get("version") or 1),"errors":errors}
    payload["content_errors"] = _question_content_errors(payload)
    return payload


# "practice" items form a separate pool: they are never selected for exams
# (exam selectors use status='active') and are the only items the practice
# tools serve to candidates.
QUESTION_STATUSES = ("draft", "active", "archived", "practice")
QUESTION_SERVED_STATUSES = ("active", "practice")


def _canonical_mcq_answer(answer, options):
    """Map an imported MCQ key onto the exact option text when unambiguous:
    case-insensitive option text, or a single option letter (A, B, ...)."""
    if not options or not answer:
        return answer
    for option in options:
        if option == answer:
            return option
    lowered = answer.strip().lower()
    for option in options:
        if option.strip().lower() == lowered:
            return option
    letter = re.fullmatch(r"\(?([A-Ja-j])[\).]?", answer.strip())
    if letter:
        index = ord(letter.group(1).upper()) - ord("A")
        if 0 <= index < len(options):
            return options[index]
    return answer


def _question_content_errors(payload):
    """Answer-key completeness, mirroring agent_questions.validate: an MCQ needs a
    correct answer that is one of its options; any other type needs a stored
    reference answer or grading rubric (scores come only from stored keys)."""
    errors = []
    if str(payload.get("question_type", "")).upper() == "MCQ":
        answer = str(payload.get("correct_answer") or "").strip()
        if not answer:
            errors.append("MCQ requires a correct answer.")
        elif answer not in (payload.get("options") or []):
            errors.append("MCQ correct answer must match one of the options.")
    elif not (str(payload.get("reference_answer") or "").strip() or str(payload.get("grading_rubric") or "").strip()):
        errors.append("A reference answer or grading rubric is required for this question type.")
    return errors


def _import_errors(payload):
    return list(payload["errors"]) + list(payload.get("content_errors") or [])


def _insert_question(conn, payload, actor):
    """Insert a validated question as a new draft with a server-generated id."""
    question_id = uuid.uuid4().hex[:12]
    conn.execute("""INSERT INTO question_bank(id,category_id,subcategory,question_type,difficulty_level,question_text,
        options,correct_answer,explanation,reference_answer,grading_rubric,marks,time_allocation,status,
        created_by,created_at,version) VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)""",
        (question_id,payload["category_id"],payload["subcategory"],payload["question_type"],payload["difficulty_level"],
         payload["question_text"],json.dumps(payload["options"]),payload["correct_answer"],payload["explanation"],
         payload["reference_answer"],payload["grading_rubric"],payload["marks"],payload["time_allocation"],
         "draft",actor,time.time(),1))
    return question_id

def _question_row(row):
    item=dict(row)
    try: item["options"]=json.loads(item.get("options") or "[]")
    except Exception: item["options"]=[]
    item["created_date"]=item.pop("created_at",None)
    return item

@router.get("/api/admin/questions")
def admin_questions(user=Depends(current_user)):
    admin_only(user, "questions")
    _seed_question_bank()
    items=[_question_row(r) for r in allr("SELECT * FROM question_bank ORDER BY created_at DESC")]
    category_rows=allr("SELECT * FROM question_categories ORDER BY lower(name)")
    counts={}
    for q in items: counts[q["category_id"]]=counts.get(q["category_id"],0)+1
    categories=[]
    for row in category_rows:
        c=dict(row)
        try: c["subcategories"]=json.loads(c.get("subcategories") or "[]")
        except Exception: c["subcategories"]=[]
        c["count"]=counts.get(c["id"],0)
        categories.append(c)
    return {"items":items,"categories":categories,
        "summary":{"total":len(items),"active":sum(q["status"]=="active" for q in items),
        "draft":sum(q["status"]=="draft" for q in items),"archived":sum(q["status"]=="archived" for q in items),
        "practice":sum(q["status"]=="practice" for q in items)},
        "governance":"Database-backed question bank with versioned edits, explicit status and audited imports."}

@router.post("/api/admin/questions/categories")
def admin_create_question_category(body: dict, user=Depends(current_user)):
    admin_only(user, "questions")
    name = re.sub(r"\s+", " ", str(body.get("name") or "").strip())[:80]
    if len(name) < 2:
        raise HTTPException(422, "Category name must contain at least 2 characters.")
    if one("SELECT id FROM question_categories WHERE lower(name)=lower(?)", (name,)):
        raise HTTPException(409, "This category already exists.")
    category = _ensure_question_category(name, user.get("name") or "Admin")
    audit(user["id"], "question_category_created", category["id"] + ":" + name)
    category["subcategories"] = []
    category["count"] = 0
    return category


@router.post("/api/admin/questions")
def admin_create_question(body: dict, user=Depends(current_user)):
    """Create a question. New questions are always drafts with a server id;
    activation goes through PUT with full answer-key validation."""
    admin_only(user,"questions")
    payload=_question_payload({**dict(body or {}),"status":"draft"},user.get("name") or "Admin")
    if payload["errors"]: raise HTTPException(422,{"errors":payload["errors"]})
    with _transaction() as conn:
        duplicate=conn.execute("SELECT id FROM question_bank WHERE lower(question_text)=lower(?) AND category_id=?",
                               (payload["question_text"],payload["category_id"])).fetchone()
        if duplicate: raise HTTPException(409,"A question with the same text already exists in this category.")
        question_id=_insert_question(conn,payload,payload["created_by"])
    audit(user["id"],"question_created",question_id)
    item=_question_row(one("SELECT * FROM question_bank WHERE id=?",(question_id,)))
    item["content_errors"]=payload["content_errors"]
    return item

@router.put("/api/admin/questions/{question_id}")
def admin_update_question(question_id: str, body: dict, user=Depends(current_user)):
    admin_only(user,"questions")
    current=one("SELECT * FROM question_bank WHERE id=?",(question_id,))
    if not current: raise HTTPException(404,"Question not found")
    merged=dict(current); merged.update(body or {}); merged["id"]=question_id
    payload=_question_payload(merged,user.get("name") or "Admin")
    if payload["errors"]: raise HTTPException(422,{"errors":payload["errors"]})
    if payload["status"] in QUESTION_SERVED_STATUSES and payload["content_errors"]:
        # Activation (exam or practice) requires a complete stored answer key.
        raise HTTPException(422,{"errors":payload["content_errors"]})
    duplicate=one("SELECT id FROM question_bank WHERE lower(question_text)=lower(?) AND category_id=? AND id<>?",
        (payload["question_text"],payload["category_id"],question_id))
    if duplicate: raise HTTPException(409,"A question with the same text already exists in this category.")
    version=int(current["version"] or 1)+1
    run("""UPDATE question_bank SET category_id=?,subcategory=?,question_type=?,difficulty_level=?,question_text=?,
        options=?,correct_answer=?,explanation=?,reference_answer=?,grading_rubric=?,marks=?,time_allocation=?,
        status=?,version=? WHERE id=?""",
        (payload["category_id"],payload["subcategory"],payload["question_type"],payload["difficulty_level"],
        payload["question_text"],json.dumps(payload["options"]),payload["correct_answer"],payload["explanation"],
        payload["reference_answer"],payload["grading_rubric"],payload["marks"],payload["time_allocation"],
        payload["status"],version,question_id))
    audit(user["id"],"question_updated",question_id+":v"+str(version))
    return _question_row(one("SELECT * FROM question_bank WHERE id=?",(question_id,)))

@router.post("/api/admin/questions/import/preview")
def admin_preview_question_import(file: UploadFile=File(...), category_id: str=Form(""), user=Depends(current_user)):
    # Sync handler (threadpool): bounded read plus CSV/JSON/PDF parsing never
    # block the event loop.
    admin_only(user,"questions")
    name=(file.filename or "").lower(); data=file.file.read(5_000_001)
    if len(data)>5_000_000: raise HTTPException(413,"Upload must be smaller than 5 MB.")
    try:
        if name.endswith(".csv"):
            records=list(csv.DictReader(io.StringIO(data.decode("utf-8-sig"))))
        elif name.endswith(".json"):
            parsed=json.loads(data.decode("utf-8-sig"))
            records=parsed if isinstance(parsed,list) else parsed.get("questions",[])
        elif name.endswith(".pdf"):
            from pypdf import PdfReader
            extracted="\n".join((p.extract_text() or "") for p in PdfReader(io.BytesIO(data)).pages)
            matches=re.findall(r"(?:^|\n)\s*(?:Q(?:uestion)?\s*)?\d{1,4}[\).:\-]\s*(.+?)(?=(?:\n\s*(?:Q(?:uestion)?\s*)?\d{1,4}[\).:\-]\s*)|$)",extracted,re.S|re.I)
            records=[{"category_id":category_id,"subcategory":"PDF import","question_type":"Short Answer",
                "difficulty_level":"Medium","question_text":re.sub(r"\s+"," ",m).strip(),"marks":1,
                "time_allocation_minutes":2,"status":"draft"} for m in matches]
            if not records and extracted.strip():
                records=[{"category_id":category_id,"subcategory":"PDF import","question_type":"Short Answer",
                    "difficulty_level":"Medium","question_text":extracted.strip()[:10000],"marks":1,
                    "time_allocation_minutes":2,"status":"draft"}]
        else: raise HTTPException(415,"Upload a CSV, JSON or PDF file.")
    except HTTPException: raise
    except Exception as exc: raise HTTPException(422,"Could not read this file: "+str(exc)[:180])
    if not isinstance(records,list) or not records: raise HTTPException(422,"No question records were found in the uploaded file.")
    if len(records)>1000: raise HTTPException(413,"A single import can contain at most 1,000 questions.")
    preview=[]
    for raw in records:
        if not isinstance(raw,dict): raw={"question_text":str(raw),"category_id":category_id}
        if not raw.get("category_id") and category_id: raw["category_id"]=category_id
        item=_question_payload({**raw,"status":"draft"},user.get("name") or "Admin")
        item["errors"]=_import_errors(item)
        dup=one("SELECT id FROM question_bank WHERE lower(question_text)=lower(?) AND category_id=?",
            (item["question_text"],item["category_id"])) if item["question_text"] and item["category_id"] else None
        item["duplicate"]=bool(dup)
        if dup: item["errors"].append("Duplicate question already exists.")
        preview.append(item)
    valid=sum(not x["errors"] for x in preview)
    return {"filename":file.filename,"total":len(preview),"valid":valid,"invalid":len(preview)-valid,
        "items":preview,"pdf_note":"PDF extraction is text-based. Review and correct extracted questions before importing." if name.endswith(".pdf") else None}

class QuestionImportCommit(BaseModel):
    questions: List[dict] = Field(default_factory=list,max_length=1000)

@router.post("/api/admin/questions/import/commit")
def admin_commit_question_import(body: QuestionImportCommit,user=Depends(current_user)):
    """Import validated questions as drafts, all-or-nothing in one transaction.

    Client ids and statuses are ignored: every row gets a server id and the
    draft status; activation happens later through PUT (validated)."""
    admin_only(user,"questions")
    actor=user.get("name") or "Admin"
    added=0; skipped=0; rejected=0; rejected_items=[]; imported_ids=[]
    # Category rows may be created while normalising; do that before the write lock.
    payloads=[_question_payload({**(raw if isinstance(raw,dict) else {}),"status":"draft"},actor) for raw in body.questions]
    seen=set()
    with _transaction() as conn:
        for index,payload in enumerate(payloads):
            errors=_import_errors(payload)
            if errors:
                rejected+=1
                if len(rejected_items)<100: rejected_items.append({"index":index,"errors":errors})
                continue
            key=(payload["question_text"].strip().lower(),payload["category_id"])
            duplicate=key in seen or conn.execute(
                "SELECT id FROM question_bank WHERE lower(question_text)=lower(?) AND category_id=?",
                (payload["question_text"],payload["category_id"])).fetchone()
            if duplicate: skipped+=1; continue
            seen.add(key)
            imported_ids.append(_insert_question(conn,payload,actor))
            added+=1
    audit(user["id"],"question_bulk_import",f"added={added};skipped={skipped};rejected={rejected}")
    return {"added":added,"skipped":skipped,"rejected":rejected,"status":"draft",
            "imported_ids":imported_ids,"rejected_items":rejected_items}


# ---------------------------------------------------------------------------
# URL scraping → staging table → selective import.
# Admin supplies a URL; the backend fetches and extracts question/answer pairs,
# normalises them into the question-bank format and stores them in a staging
# table. The admin reviews and selects which staged questions to commit to the
# real question_bank. No question is auto-published; scoring stays answer-key
# based and there is no AI grading anywhere in this flow.
def _staging_row(row):
    item = dict(row)
    try: item["options"] = json.loads(item.get("options") or "[]")
    except Exception: item["options"] = []
    try: item["raw"] = json.loads(item.get("raw") or "{}")
    except Exception: item["raw"] = {}
    payload = _question_payload(item, item.get("created_by") or "Admin")
    item["errors"] = _import_errors(payload)
    dup = one("SELECT id FROM question_bank WHERE lower(question_text)=lower(?) AND category_id=?",
              (payload["question_text"], payload["category_id"])) if payload["question_text"] and payload["category_id"] else None
    item["duplicate"] = bool(dup)
    item["created_date"] = item.pop("created_at", None)
    return item


class QuestionScrapeRequest(BaseModel):
    url: str = Field(default="", max_length=2000)
    html: str = Field(default="", max_length=10_000_000)
    category_id: str = Field(default="", max_length=80)
    subcategory: str = Field(default="", max_length=100)


class StagingCommitRequest(BaseModel):
    question_ids: List[str] = Field(default_factory=list, max_length=1000)


@router.post("/api/admin/questions/scrape")
def admin_scrape_questions(body: QuestionScrapeRequest, user=Depends(current_user)):
    admin_only(user, "questions")
    if body.category_id:
        _ensure_question_category(body.category_id, user.get("name") or "Admin")
    from question_scraper import scrape_url, extract_from_html
    if body.html.strip():
        # Admin provided saved HTML directly (useful for sites that block
        # automated fetching). No outbound request is made for this path.
        source = body.url.strip() or "pasted-html"
        records = extract_from_html(body.html)
    else:
        if not body.url.strip():
            raise HTTPException(422, "Provide a URL, or paste the page's HTML.")
        try:
            source, records = scrape_url(body.url)
        except ValueError as exc:
            raise HTTPException(422, str(exc))
    if not records:
        raise HTTPException(422, "No questions could be extracted. The page may not use a recognised question format (try a JSON-LD Quiz/FAQ page or a numbered MCQ list).")
    actor = user.get("name") or "Admin"
    batch_id = uuid.uuid4().hex
    items = []
    for raw in records:
        raw = dict(raw or {})
        raw.setdefault("category_id", body.category_id)
        raw.setdefault("subcategory", body.subcategory or "General")
        # Scraped content always enters the review queue as a draft; publication is a separate admin decision.
        raw["status"] = "draft"
        payload = _question_payload(raw, actor)
        staging_id = uuid.uuid4().hex[:12]
        run("""INSERT INTO question_import_staging(id,batch_id,source_url,category_id,subcategory,question_type,
            difficulty_level,question_text,options,correct_answer,explanation,reference_answer,grading_rubric,
            marks,time_allocation,status,raw,created_by,created_at) VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)""",
            (staging_id, batch_id, source, payload["category_id"] or "", payload["subcategory"],
             payload["question_type"], payload["difficulty_level"], payload["question_text"],
             json.dumps(payload["options"]), payload["correct_answer"], payload["explanation"],
             payload["reference_answer"], payload["grading_rubric"], payload["marks"], payload["time_allocation"],
             payload["status"], json.dumps(raw), actor, time.time()))
        items.append(_staging_row(one("SELECT * FROM question_import_staging WHERE id=?", (staging_id,))))
    audit(user["id"], "question_scrape_staged", f"{source};count={len(items)};batch={batch_id}")
    return {"batch_id": batch_id, "source_url": source, "total": len(items), "items": items}


@router.get("/api/admin/questions/staging")
def admin_questions_staging(user=Depends(current_user)):
    admin_only(user, "questions")
    rows = allr("SELECT * FROM question_import_staging ORDER BY created_at DESC, id")
    items = [_staging_row(r) for r in rows]
    return {"items": items, "total": len(items)}


@router.post("/api/admin/questions/staging/commit")
def admin_commit_staging(body: StagingCommitRequest, user=Depends(current_user)):
    admin_only(user, "questions")
    actor = user.get("name") or "Admin"
    added = skipped = rejected = missing = 0
    imported_ids = []
    staged = []
    for staging_id in dict.fromkeys(body.question_ids):
        row = one("SELECT * FROM question_import_staging WHERE id=?", (staging_id,))
        if not row:
            missing += 1
            continue
        raw = dict(row)
        try:
            raw["options"] = json.loads(raw.get("options") or "[]")
        except (TypeError, ValueError):
            raw["options"] = []
        staged.append((staging_id, _question_payload({**raw, "status": "draft"}, actor)))
    with _transaction() as conn:
        for staging_id, payload in staged:
            if _import_errors(payload):
                rejected += 1
                continue
            duplicate = conn.execute(
                "SELECT id FROM question_bank WHERE lower(trim(question_text))=lower(trim(?)) AND category_id=?",
                (payload["question_text"], payload["category_id"])
            ).fetchone()
            if duplicate:
                skipped += 1
                continue
            imported_ids.append(_insert_question(conn, payload, actor))
            conn.execute("DELETE FROM question_import_staging WHERE id=?", (staging_id,))
            added += 1
    audit(user["id"], "question_scrape_import",
          f"added={added};skipped={skipped};rejected={rejected};missing={missing}")
    return {"added": added, "skipped": skipped, "rejected": rejected,
            "missing": missing, "imported_ids": imported_ids}


@router.delete("/api/admin/questions/staging/{staging_id}")
def admin_delete_staging_item(staging_id: str, user=Depends(current_user)):
    admin_only(user, "questions")
    run("DELETE FROM question_import_staging WHERE id=?", (staging_id,))
    return {"deleted": True}


@router.delete("/api/admin/questions/staging")
def admin_clear_staging(user=Depends(current_user)):
    admin_only(user, "questions")
    run("DELETE FROM question_import_staging")
    return {"deleted": True}


@router.get("/api/admin/ai-operations")
def admin_ai_operations(user=Depends(current_user)):
    admin_only(user, "ai")
    import ai_providers as AIP
    import ai_routing
    try:
        order = AIP.get_provider_order()
    except Exception:
        order = []
    configured = AIP.any_provider_configured()
    providers = [{"provider": name, "model": AIP.get_provider_model(name), "configured": bool(AIP.get_provider_keys(name))}
                 for name in order]
    primary = next((p for p in providers if p["configured"]), providers[0] if providers else None)
    budget = ai_routing.budget_status()
    return {"provider": primary["provider"] if primary else None,
            "model": primary["model"] if primary else None,
            "providers": providers, "configured": configured,
            "status": ("budget_exhausted" if configured and budget.get("exhausted") else
                       "configured" if configured else "fallback_mode"),
            "fallback": "Rule-based CV extraction",
            "budget": budget, "metrics_available": True,
            "note": ("Every provider call is metered in ai_usage_ledger (provider token counts when reported, "
                     "otherwise an estimate) and checked against the AI budget before it is made. When the budget "
                     "is exhausted or no provider is configured, CV extraction uses the offline parser. "
                     "AI never grades answers.")}


def ensure_billing_schema():
    for statement in [
        """CREATE TABLE IF NOT EXISTS billing_plans (
            id TEXT PRIMARY KEY, name TEXT NOT NULL, description TEXT NOT NULL DEFAULT '',
            amount_minor INTEGER NOT NULL, currency TEXT NOT NULL DEFAULT 'BDT',
            interval TEXT NOT NULL DEFAULT 'one_time', retake_credits INTEGER NOT NULL DEFAULT 0,
            active INTEGER NOT NULL DEFAULT 0, created_by INTEGER NOT NULL,
            created REAL NOT NULL, updated REAL NOT NULL)""",
        """CREATE TABLE IF NOT EXISTS billing_invoices (
            id TEXT PRIMARY KEY, user_id INTEGER NOT NULL, plan_id TEXT NOT NULL,
            amount_minor INTEGER NOT NULL, currency TEXT NOT NULL, status TEXT NOT NULL DEFAULT 'payment_pending',
            provider TEXT NOT NULL DEFAULT 'sslcommerz', provider_reference TEXT NOT NULL DEFAULT '',
            issued_at REAL NOT NULL, paid_at REAL)""",
        """CREATE TABLE IF NOT EXISTS billing_subscriptions (
            id TEXT PRIMARY KEY, user_id INTEGER NOT NULL, plan_id TEXT NOT NULL,
            invoice_id TEXT NOT NULL, status TEXT NOT NULL DEFAULT 'pending_payment',
            started_at REAL, ends_at REAL, created REAL NOT NULL)""",
        """CREATE TABLE IF NOT EXISTS billing_refunds (
            id TEXT PRIMARY KEY, invoice_id TEXT NOT NULL, amount_minor INTEGER NOT NULL,
            currency TEXT NOT NULL, reason TEXT NOT NULL, status TEXT NOT NULL DEFAULT 'requested',
            requested_by INTEGER NOT NULL, reviewed_by INTEGER, review_reason TEXT NOT NULL DEFAULT '',
            requested_at REAL NOT NULL, reviewed_at REAL)""",
        """CREATE TABLE IF NOT EXISTS billing_credit_ledger (
            id TEXT PRIMARY KEY, user_id INTEGER NOT NULL, delta INTEGER NOT NULL,
            entry_type TEXT NOT NULL, source_ref TEXT NOT NULL DEFAULT '',
            reason TEXT NOT NULL, actor_id INTEGER NOT NULL, created REAL NOT NULL)""",
        """CREATE TABLE IF NOT EXISTS billing_payment_events (
            id TEXT PRIMARY KEY, provider TEXT NOT NULL, event_id TEXT NOT NULL,
            invoice_id TEXT NOT NULL DEFAULT '', event_type TEXT NOT NULL,
            payload_hash TEXT NOT NULL, verified INTEGER NOT NULL DEFAULT 0,
            received_at REAL NOT NULL, UNIQUE(provider,event_id))"""
    ]:
        run(statement)


ensure_billing_schema()


class BillingPlanInput(BaseModel):
    name: str = Field(min_length=2, max_length=100)
    description: str = Field(default="", max_length=1000)
    amount_minor: int = Field(gt=0, le=100000000)
    currency: str = Field(default="BDT", pattern="^[A-Z]{3}$")
    interval: str = Field(default="one_time")
    retake_credits: int = Field(default=0, ge=0, le=1000)


class BillingCreditInput(BaseModel):
    user_id: int = Field(gt=0)
    delta: int = Field(ge=-1000, le=1000)
    reason: str = Field(min_length=5, max_length=1000)


class BillingRefundRequest(BaseModel):
    invoice_id: str = Field(min_length=8, max_length=80)
    reason: str = Field(min_length=5, max_length=1000)


class BillingRefundDecision(BaseModel):
    decision: str
    reason: str = Field(min_length=5, max_length=1000)


@router.get("/api/admin/billing")
def admin_billing(user=Depends(current_user)):
    admin_only(user, "billing")
    plans = allr("SELECT * FROM billing_plans ORDER BY created DESC")
    invoices = allr("""SELECT i.*,u.email AS customer_email,p.name AS plan_name
                       FROM billing_invoices i LEFT JOIN users u ON u.id=i.user_id
                       LEFT JOIN billing_plans p ON p.id=i.plan_id
                       ORDER BY i.issued_at DESC LIMIT 100""")
    refunds = allr("""SELECT r.*,i.user_id,u.email AS customer_email
                      FROM billing_refunds r JOIN billing_invoices i ON i.id=r.invoice_id
                      LEFT JOIN users u ON u.id=i.user_id ORDER BY r.requested_at DESC LIMIT 100""")
    ledger = allr("""SELECT l.*,u.email AS customer_email FROM billing_credit_ledger l
                     LEFT JOIN users u ON u.id=l.user_id ORDER BY l.created DESC LIMIT 100""")
    paid = one("SELECT COUNT(*) AS n, COALESCE(SUM(amount_minor),0) AS total FROM billing_invoices WHERE status='paid'")
    pending = one("SELECT COUNT(*) AS n FROM billing_invoices WHERE status='payment_pending'")
    provider_configured = bool(os.getenv("SSLCOMMERZ_STORE_ID") and os.getenv("SSLCOMMERZ_STORE_PASSWORD"))
    live_enabled = provider_configured and os.getenv("BILLING_LIVE_ENABLED","false").lower()=="true"
    return {
        "enabled": True, "provider": "SSLCommerz", "provider_configured": provider_configured,
        "live_enabled": live_enabled, "mode": "live" if live_enabled else "sandbox_or_disabled",
        "summary": {"paid_invoices": paid["n"], "gross_paid_minor": paid["total"],
                    "pending_invoices": pending["n"], "plans": len(plans),
                    "refund_requests": len([r for r in refunds if r["status"]=="requested"])},
        "plans": [dict(x) for x in plans], "invoices": [dict(x) for x in invoices],
        "refunds": [dict(x) for x in refunds], "ledger": [dict(x) for x in ledger],
        "note": "Billing records are database-backed. Live checkout and payment confirmation remain disabled until an approved merchant account, credentials, verified callback integration and production testing are complete. No payment is marked paid by admin action."
    }


@router.post("/api/admin/billing/plans")
def admin_create_billing_plan(body: BillingPlanInput, user=Depends(current_user)):
    admin_only(user, "billing")
    if body.interval not in ("one_time","monthly","yearly"):
        raise HTTPException(422, "Interval must be one_time, monthly or yearly")
    plan_id = uuid.uuid4().hex
    now = time.time()
    run("""INSERT INTO billing_plans(id,name,description,amount_minor,currency,interval,retake_credits,active,created_by,created,updated)
           VALUES (?,?,?,?,?,?,?,?,?,?,?)""",
        (plan_id,body.name.strip(),body.description.strip(),body.amount_minor,body.currency,
         body.interval,body.retake_credits,0,user["id"],now,now))
    audit(user["id"],"billing_plan_created",plan_id)
    return {"id":plan_id,"active":False,"message":"Plan saved as inactive. Review pricing and enable only after payment configuration is approved."}


@router.patch("/api/admin/billing/plans/{plan_id}")
def admin_update_billing_plan(plan_id: str, body: dict, user=Depends(current_user)):
    admin_only(user, "billing")
    row = one("SELECT id FROM billing_plans WHERE id=?", (plan_id,))
    if not row: raise HTTPException(404,"Billing plan not found")
    if set(body.keys()) != {"active"} or not isinstance(body["active"], bool):
        raise HTTPException(422,"Only the active boolean can be changed")
    if body["active"]:
        raise HTTPException(409,"Plans cannot be activated until a verified payment provider is configured")
    run("UPDATE billing_plans SET active=0,updated=? WHERE id=?", (time.time(),plan_id))
    audit(user["id"],"billing_plan_deactivated",plan_id)
    return {"id":plan_id,"active":False}


@router.get("/api/billing/credits")
def billing_my_credits(user=Depends(current_user)):
    balance = one("SELECT COALESCE(SUM(delta),0) AS n FROM billing_credit_ledger WHERE user_id=?", (user["id"],))["n"]
    entries = allr("SELECT id,delta,entry_type,source_ref,reason,created FROM billing_credit_ledger WHERE user_id=? ORDER BY created DESC LIMIT 50",(user["id"],))
    return {"balance":balance,"ledger":[dict(x) for x in entries]}


@router.post("/api/admin/billing/credits")
def admin_adjust_billing_credits(body: BillingCreditInput, user=Depends(current_user)):
    admin_only(user, "billing")
    if body.delta == 0: raise HTTPException(422,"Credit adjustment cannot be zero")
    if not one("SELECT id FROM users WHERE id=?", (body.user_id,)):
        raise HTTPException(404,"User not found")
    current = one("SELECT COALESCE(SUM(delta),0) AS n FROM billing_credit_ledger WHERE user_id=?", (body.user_id,))["n"]
    if current + body.delta < 0:
        raise HTTPException(409,"Credit balance cannot become negative")
    entry_id=uuid.uuid4().hex
    run("""INSERT INTO billing_credit_ledger(id,user_id,delta,entry_type,source_ref,reason,actor_id,created)
           VALUES (?,?,?,?,?,?,?,?)""",
        (entry_id,body.user_id,body.delta,"admin_adjustment","",body.reason.strip(),user["id"],time.time()))
    audit(user["id"],"billing_credit_adjusted",f"{body.user_id}:{body.delta}:{entry_id}")
    return {"id":entry_id,"balance":current+body.delta}


@router.post("/api/billing/refunds")
def billing_request_refund(body: BillingRefundRequest, user=Depends(current_user)):
    invoice=one("SELECT id,amount_minor,currency,status FROM billing_invoices WHERE id=? AND user_id=?",
                (body.invoice_id,user["id"]))
    if not invoice: raise HTTPException(404,"Invoice not found")
    if invoice["status"]!="paid": raise HTTPException(409,"Only a confirmed paid invoice can be considered for refund")
    existing=one("SELECT id FROM billing_refunds WHERE invoice_id=? AND status IN ('requested','approved_pending_provider','processing')",
                 (body.invoice_id,))
    if existing: raise HTTPException(409,"A refund request is already open for this invoice")
    refund_id=uuid.uuid4().hex
    run("""INSERT INTO billing_refunds(id,invoice_id,amount_minor,currency,reason,status,requested_by,requested_at)
           VALUES (?,?,?,?,?,'requested',?,?)""",
        (refund_id,body.invoice_id,invoice["amount_minor"],invoice["currency"],body.reason.strip(),user["id"],time.time()))
    audit(user["id"],"billing_refund_requested",refund_id)
    return {"id":refund_id,"status":"requested"}


@router.post("/api/admin/billing/refunds/{refund_id}/decision")
def admin_decide_billing_refund(refund_id: str, body: BillingRefundDecision, user=Depends(current_user)):
    admin_only(user, "billing")
    if body.decision not in ("approve","reject"):
        raise HTTPException(422,"Decision must be approve or reject")
    row=one("SELECT status FROM billing_refunds WHERE id=?",(refund_id,))
    if not row: raise HTTPException(404,"Refund request not found")
    if row["status"]!="requested": raise HTTPException(409,"Refund request has already been reviewed")
    status="approved_pending_provider" if body.decision=="approve" else "rejected"
    run("UPDATE billing_refunds SET status=?,reviewed_by=?,review_reason=?,reviewed_at=? WHERE id=?",
        (status,user["id"],body.reason.strip(),time.time(),refund_id))
    audit(user["id"],"billing_refund_reviewed",refund_id+":"+status)
    requester=one("SELECT requested_by FROM billing_refunds WHERE id=?",(refund_id,))
    if requester:
        _notify(requester["requested_by"],"refund_decision",
                "Refund request approved" if body.decision=="approve" else "Refund request not approved",
                ("Approved; the payment provider still has to process the refund." if body.decision=="approve"
                 else body.reason.strip()[:500]),"profile",dedupe_key="refund_decision:"+refund_id)
    return {"id":refund_id,"status":status,"note":"Approval is not a completed refund; provider processing and settlement confirmation are still required."}


@router.post("/api/billing/checkout")
def billing_checkout(user=Depends(current_user)):
    raise HTTPException(503,"Online checkout is not enabled. TalentForge must complete merchant onboarding and verified SSLCommerz integration before collecting payments.")


@router.get("/api/admin/privacy")
def admin_privacy(user=Depends(current_user)):
    admin_only(user, "privacy")
    return {"consented_users":one("SELECT COUNT(DISTINCT user_id) AS n FROM consents")["n"],
            "consent_records":one("SELECT COUNT(*) AS n FROM consents")["n"],
            "export_capability":True,"self_service_deletion":True,
            "retention_jobs_configured":False,
            "note":"Consent history, candidate self-service export and deletion endpoints exist. Admin-managed requests, regional retention schedules and scheduled deletion workers are not configured."}


@router.get("/api/admin/quality")
def admin_quality(user=Depends(current_user)):
    admin_only(user, "quality")
    attempts=one("SELECT COUNT(*) AS n FROM attempts WHERE status='done'")["n"]
    appeals=one("SELECT COUNT(*) AS n FROM attempts WHERE appeal IS NOT NULL AND appeal!=''")["n"]
    reviewed=one("SELECT COUNT(*) AS n FROM admin_attempt_reviews")["n"]
    overturns=one("SELECT COUNT(*) AS n FROM admin_appeal_decisions WHERE decision='overturned'")["n"]
    return {"completed_attempts":attempts,"appeals":appeals,"reviewed_attempts":reviewed,
            "appeal_overturns":overturns,"appeal_overturn_rate":(round(overturns/appeals,4) if appeals else None),
            "demographic_analysis":"not_collected",
            "note":"No demographic or protected-group inference is performed. Metrics are descriptive and limited by the current prototype data."}

@router.get("/api/admin/console/staff")
def admin_console_staff(user=Depends(current_user)):
    admin_only(user, "staff")
    rows=allr("""SELECT u.id,u.name,u.email,s.admin_role,s.updated_at FROM user_roles r
                 JOIN users u ON u.id=r.user_id LEFT JOIN admin_staff_roles s ON s.user_id=u.id
                 WHERE r.role='admin' ORDER BY u.created""")
    # admin_role is null for an admin account with no assigned staff role (no scopes).
    return {"items":[{**dict(r),"admin_role":r["admin_role"]} for r in rows]}

class AdminStaffRoleInput(BaseModel):
    admin_role: str

class AdminStaffCreateInput(BaseModel):
    name: str = Field(min_length=2, max_length=80)
    email: str = Field(min_length=5, max_length=120)
    password: str = Field(min_length=14, max_length=128)
    admin_role: str = "support_agent"


@router.post("/api/admin/console/staff")
def admin_console_create_staff(body: AdminStaffCreateInput, user=Depends(current_user)):
    admin_only(user, "staff")
    email = body.email.strip().lower()
    name = body.name.strip()
    if len(name) < 2:
        raise HTTPException(422, "A valid admin name is required")
    if not re.match(r"^[^@\s]+@[^@\s]+\.[^@\s]+$", email):
        raise HTTPException(422, "A valid email address is required")
    allowed = {"super_admin", "trust_safety_reviewer", "question_content_admin",
               "company_verification_admin", "support_agent", "finance_admin", "compliance_officer"}
    if body.admin_role not in allowed:
        raise HTTPException(422, "Unsupported admin staff role")
    if one("SELECT id FROM users WHERE email=?", (email,)):
        raise HTTPException(409, "An account with this email already exists")
    from main import hash_pw
    salt = secrets.token_hex(16)
    user_id = run("INSERT INTO users(email,name,salt,pw_hash,created) VALUES (?,?,?,?,?)",
                  (email, name, salt, hash_pw(body.password, salt), time.time()))
    run("INSERT INTO user_roles(user_id,role) VALUES (?, 'admin')", (user_id,))
    run("""INSERT INTO admin_staff_roles(user_id,admin_role,updated_by,updated_at)
           VALUES (?,?,?,?)""", (user_id, body.admin_role, user["id"], time.time()))
    audit(user["id"], "admin_staff_created", str(user_id) + ":" + email + ":" + body.admin_role)
    return {"user_id": user_id, "name": name, "email": email, "admin_role": body.admin_role}


@router.put("/api/admin/console/staff/{user_id}")
def admin_console_set_staff_role(user_id: int, body: AdminStaffRoleInput, user=Depends(current_user)):
    admin_only(user, "staff")
    allowed={"super_admin","trust_safety_reviewer","question_content_admin","company_verification_admin","support_agent","finance_admin","compliance_officer"}
    if body.admin_role not in allowed: raise HTTPException(422,"Unsupported admin staff role")
    if user_id==user["id"] and body.admin_role!="super_admin": raise HTTPException(409,"You cannot remove your own Super Admin role")
    target=one("SELECT user_id FROM user_roles WHERE user_id=? AND role='admin'",(user_id,))
    if not target: raise HTTPException(404,"Provisioned admin staff account not found")
    run("""INSERT INTO admin_staff_roles(user_id,admin_role,updated_by,updated_at) VALUES (?,?,?,?)
           ON CONFLICT(user_id) DO UPDATE SET admin_role=excluded.admin_role,updated_by=excluded.updated_by,updated_at=excluded.updated_at""",
        (user_id,body.admin_role,user["id"],time.time()))
    audit(user["id"],"admin_staff_role_changed",str(user_id)+":"+body.admin_role)
    return {"user_id":user_id,"admin_role":body.admin_role}


def _staff_target(user_id):
    return one("""SELECT u.id,u.name,u.email,COALESCE(s.admin_role,'unassigned') AS admin_role
                  FROM users u JOIN user_roles r ON r.user_id=u.id AND r.role='admin'
                  LEFT JOIN admin_staff_roles s ON s.user_id=u.id WHERE u.id=?""", (user_id,))


def _super_admin_ids():
    rows = allr("""SELECT DISTINCT u.id FROM users u
                   JOIN user_roles r ON r.user_id=u.id AND r.role='admin'
                   JOIN admin_staff_roles s ON s.user_id=u.id
                   LEFT JOIN admin_user_status st ON st.user_id=u.id
                   WHERE s.admin_role='super_admin'
                     AND (st.status IS NULL OR st.status!='suspended')""")
    return {row["id"] for row in rows}


def _guard_last_super_admin(target, action):
    if target["admin_role"] == "super_admin" and not (_super_admin_ids() - {target["id"]}):
        raise HTTPException(409, f"At least one active Super Admin must remain; {action} blocked.")


@router.post("/api/admin/console/staff/{user_id}/revoke")
def admin_console_revoke_staff(user_id: int, user=Depends(current_user)):
    """Remove admin access while keeping the person's account and history."""
    admin_only(user, "staff")
    target = _staff_target(user_id)
    if not target:
        raise HTTPException(404, "Provisioned admin staff account not found")
    if user_id == user["id"]:
        raise HTTPException(409, "You cannot revoke your own admin access")
    _guard_last_super_admin(target, "revoking this admin")
    run("DELETE FROM user_roles WHERE user_id=? AND role='admin'", (user_id,))
    run("DELETE FROM admin_staff_roles WHERE user_id=?", (user_id,))
    revoke_all_sessions(user_id)
    audit(user["id"], "admin_staff_revoked", f"{user_id}:{target['email']}:{target['admin_role']}")
    return {"revoked": True, "user_id": user_id}


@router.delete("/api/admin/console/staff/{user_id}")
def admin_console_delete_staff(user_id: int, user=Depends(current_user)):
    """Delete a provisioned admin account and its linked data."""
    admin_only(user, "staff")
    target = _staff_target(user_id)
    if not target:
        raise HTTPException(404, "Provisioned admin staff account not found")
    if user_id == user["id"]:
        raise HTTPException(409, "You cannot delete your own admin account")
    _guard_last_super_admin(target, "deleting this admin")
    import cv_store
    from main import purge_user_data
    try:
        cv_store.delete_user_documents(user_id)
    except Exception:
        log.exception("Could not remove CV files for deleted admin %s", user_id)
    avatar = one("SELECT storage_key FROM candidate_avatars WHERE user_id=?", (user_id,))
    if avatar:
        try:
            from storage import get_storage
            get_storage().delete(avatar["storage_key"])
        except Exception:
            log.exception("Could not remove avatar for deleted admin %s", user_id)
    purge_user_data(user_id)
    run("DELETE FROM users WHERE id=?", (user_id,))
    audit(user["id"], "admin_staff_deleted", f"{user_id}:{target['email']}:{target['admin_role']}")
    return {"deleted": True, "user_id": user_id}

@router.get("/api/admin/console/me")
def admin_console_me(user=Depends(current_user)):
    require_role(user, "admin")
    staff_role=staff_role_of(user["id"])
    return {"user_id":user["id"],"admin_role":staff_role,"scopes":admin_scopes_for(staff_role) if staff_role else []}


# ---------------------------------------------------------------------------
# Learning resource governance, candidate progress and retake entitlements.
# Resources enter the catalogue as pending_review; only a human-reviewed,
# verified resource can appear in a candidate's learning path.
def ensure_learning_schema():
    statements = [
        """CREATE TABLE IF NOT EXISTS learning_resources (
            id TEXT PRIMARY KEY, topic TEXT NOT NULL, title TEXT NOT NULL, provider TEXT NOT NULL,
            url TEXT NOT NULL, language TEXT NOT NULL DEFAULT 'en', level INTEGER NOT NULL DEFAULT 1,
            licence TEXT NOT NULL DEFAULT '', estimated_minutes INTEGER NOT NULL DEFAULT 30,
            verification_status TEXT NOT NULL DEFAULT 'pending_review', last_checked_at REAL,
            reviewed_by INTEGER, reviewed_at REAL, review_note TEXT NOT NULL DEFAULT '',
            created_by INTEGER NOT NULL, created_at REAL NOT NULL, updated_at REAL NOT NULL)""",
        """CREATE TABLE IF NOT EXISTS learning_progress (
            user_id INTEGER NOT NULL, resource_id TEXT NOT NULL, status TEXT NOT NULL DEFAULT 'not_started',
            started_at REAL, completed_at REAL, updated_at REAL NOT NULL,
            PRIMARY KEY(user_id, resource_id))""",
        """CREATE TABLE IF NOT EXISTS learning_feedback (
            id TEXT PRIMARY KEY, user_id INTEGER NOT NULL, resource_id TEXT NOT NULL,
            helpful INTEGER NOT NULL, comment TEXT NOT NULL DEFAULT '', created_at REAL NOT NULL,
            UNIQUE(user_id, resource_id))""",
        """CREATE TABLE IF NOT EXISTS learning_retake_policy (
            id INTEGER PRIMARY KEY, cooldown_hours INTEGER NOT NULL DEFAULT 24,
            max_attempts_90d INTEGER NOT NULL DEFAULT 3, credits_per_attempt INTEGER NOT NULL DEFAULT 1,
            updated_by INTEGER, updated_at REAL NOT NULL)"""
    ]
    for statement in statements:
        run(statement)
    now = time.time()
    run("""INSERT INTO learning_retake_policy(id,cooldown_hours,max_attempts_90d,credits_per_attempt,updated_at)
           VALUES (1,?,?,?,?) ON CONFLICT(id) DO NOTHING""",
        (max(0, int(COOLDOWN_HOURS)), max(1, int(MAX_ATTEMPTS_90D)), 1, now))
    for item in RESOURCES:
        rid = str(item["id"])
        run("""INSERT INTO learning_resources(id,topic,title,provider,url,language,level,licence,estimated_minutes,
               verification_status,last_checked_at,review_note,created_by,created_at,updated_at)
               VALUES (?,?,?,?,?,?,?,?,?,'verified',?,?,0,?,?) ON CONFLICT(id) DO NOTHING""",
            (rid, item["topic"], item["title"], item["source"], item["url"], item.get("lang","en"),
             int(item.get("level",1)), item.get("licence",""), int(item.get("minutes",30)), now,
             "Built-in curated resource approved for the prototype catalogue.", now, now))
    # Built-in resources edited by a human curator remain approved; admin-added
    # resources still enter as pending_review and require an explicit decision.
    run("""UPDATE learning_resources SET verification_status='verified', last_checked_at=?,
           review_note=CASE WHEN review_note='' THEN ? ELSE review_note END, updated_at=?
           WHERE created_by=0 AND verification_status='pending_review'""",
        (now, "Built-in curated resource approved for the prototype catalogue.", now))


ensure_learning_schema()


def _learning_balance(user_id):
    row = one("SELECT COALESCE(SUM(delta),0) AS balance FROM billing_credit_ledger WHERE user_id=?", (user_id,))
    return max(0, int(row["balance"] or 0))


def _retake_policy():
    row = one("SELECT * FROM learning_retake_policy WHERE id=1")
    if not row:
        return {"cooldown_hours": int(COOLDOWN_HOURS), "max_attempts_90d": int(MAX_ATTEMPTS_90D), "credits_per_attempt": 1}
    return dict(row)


def _valid_resource_url(value):
    parsed = urlparse((value or "").strip())
    return parsed.scheme == "https" and bool(parsed.hostname) and not parsed.username and not parsed.password


class LearningResourceInput(BaseModel):
    topic: str = Field(min_length=2, max_length=80)
    title: str = Field(min_length=4, max_length=220)
    provider: str = Field(min_length=2, max_length=120)
    url: str = Field(min_length=12, max_length=1000)
    language: str = Field(default="en", min_length=2, max_length=12)
    level: int = Field(default=1, ge=1, le=5)
    licence: str = Field(default="", max_length=240)
    estimated_minutes: int = Field(default=30, ge=1, le=10000)


@router.get("/api/learning/dashboard")
def candidate_learning_dashboard(user=Depends(current_user)):
    require_role(user, "candidate")
    import assessment_workflow as workflow
    # One current result for the candidate: the latest completed attempt. Its
    # human-review decision is the only thing that changes between provisional
    # and verified. Keeping this single source avoids the Verify / Gap / Learn
    # screens showing different scores.
    latest = one("""SELECT id,kind,result,finished,started
                    FROM attempts WHERE user_id=? AND status='done'
                    ORDER BY finished DESC LIMIT 1""", (user["id"],))
    review = one("""SELECT decision,reason,reviewed_at FROM admin_attempt_reviews
                    WHERE attempt_id=?""", (latest["id"],)) if latest else None
    result = workflow.candidate_summary(latest["id"], json.loads(latest["result"])) if latest and latest["result"] else {}
    approved = bool(result.get("finalized"))
    publication = result.get("publication")
    release = workflow.current_release(latest["id"]) if approved else None
    if approved and not release:
        workflow.sync_release(latest["id"])
        release = workflow.current_release(latest["id"])
    plan = workflow.ensure_learning_plan(release["id"]) if release else None
    topics = result.get("topics", {}) if isinstance(result, dict) else {}
    review_status = (review["decision"] if review else
                     ((result.get("review_status") if isinstance(result, dict) else None) or "pending_review"))

    # Align learning recommendations with the same profile/CV skills used by the
    # skill journey and GraphRAG. The mock job's four topics remain a baseline.
    profile_row = one("SELECT skills FROM candidate_profiles WHERE user_id=?", (user["id"],))
    profile_ids = []
    if profile_row:
        entries = profile_skill_entries({"skills": json.loads(profile_row["skills"] or "[]")})
        profile_ids = [skill_id for entry in entries for skill_id in (entry.get("taxonomy_ids") or [])]
    # Include legacy CV-only confirmations so learning stays aligned with the journey.
    confirmed_row = one("SELECT confirmed FROM profiles WHERE user_id=?", (user["id"],))
    if confirmed_row and confirmed_row["confirmed"]:
        profile_ids.extend(json.loads(confirmed_row["confirmed"]))
    profile_ids = list(dict.fromkeys(profile_ids))
    # When the candidate has profile/CV skills, the learning path is based on
    # those skills and the assessed topics. The mock job baseline is used only for
    # candidates who have not confirmed any profile skills yet.
    baseline_ids = [] if profile_ids else [r["skill"] for r in JOB["required"]]
    candidate_ids = list(dict.fromkeys([
        *profile_ids,
        *baseline_ids,
        *[str(topic) for topic in topics],
    ]))
    # Learning recommendations start after the first completed assessment.
    if not latest:
        candidate_ids = []

    performance = []
    gaps = []
    for skill_id in candidate_ids:
        entry = topics.get(skill_id)
        score = entry.get("score") if isinstance(entry, dict) else None
        label = (TAXONOMY.get(skill_id, {}).get("name")
                 or (entry.get("label") if isinstance(entry, dict) else None)
                 or skill_id.replace("_", " ").title())
        if score is None:
            status = "pending_review" if skill_id in topics else "not_assessed"
            is_gap = False
        elif float(score) < 60:
            status = "below"
            is_gap = True
        else:
            status = "met"
            is_gap = False
        item = {
            "skill": skill_id, "name": label, "score": score,
            "level": entry.get("level") if isinstance(entry, dict) else None,
            "status": status, "is_gap": is_gap,
        }
        performance.append(item)
        if is_gap:
            gaps.append(skill_id)
    gap_details = [item for item in performance if item["is_gap"]]

    resource_ids = [r["id"] for r in plan["resources"]] if plan else []
    resources = allr("""SELECT r.*,p.status AS progress_status,p.started_at,p.completed_at
                         FROM learning_resources r LEFT JOIN learning_progress p
                         ON p.resource_id=r.id AND p.user_id=?
                         WHERE r.verification_status='verified' AND r.id IN (%s)
                         ORDER BY r.topic,r.level,r.title""" % (",".join("?" for _ in resource_ids) if resource_ids else "''"), (user["id"], *resource_ids))
    source_map = {r["id"]: r for r in plan["resources"]} if plan else {}
    resource_items = [{**dict(r), "reason": source_map[r["id"]]["reason"], "citation_id": str(r["id"])} for r in resources]
    attempts = allr("SELECT id,kind,status,started,finished,result FROM attempts WHERE user_id=? ORDER BY started DESC LIMIT 30", (user["id"],))
    policy = _retake_policy()
    recent = [a for a in attempts if a["status"] == "done" and a["finished"] and a["finished"] > time.time()-90*86400]
    last = latest
    awaiting_review = bool(last and not approved and (not review or review["decision"] != "invalidated"))
    cooldown_until = (last["finished"] + int(policy["cooldown_hours"])*3600) if last else None
    balance = _learning_balance(user["id"])
    cost = int(policy["credits_per_attempt"])
    active = one("SELECT id FROM attempts WHERE user_id=? AND status='active'", (user["id"],))
    can_retry = bool(last and not awaiting_review and len(recent) < int(policy["max_attempts_90d"]) and
                     (not cooldown_until or time.time() >= cooldown_until) and balance >= cost and not active)
    progress = allr("SELECT status,COUNT(*) AS count FROM learning_progress WHERE user_id=? GROUP BY status", (user["id"],))
    progress_counts = {r["status"]: r["count"] for r in progress}
    history = []
    for a in attempts:
        attempt_result = workflow.candidate_summary(a["id"], json.loads(a["result"])) if a["result"] else {}
        ledger = one("SELECT delta,created FROM billing_credit_ledger WHERE user_id=? AND source_ref=? AND entry_type='retake_consumption' LIMIT 1", (user["id"], a["id"]))
        history.append({"id":a["id"],"kind":a["kind"],"status":a["status"],"started":a["started"],"finished":a["finished"],
                        "score":attempt_result.get("overall"),"credit_consumed":abs(int(ledger["delta"])) if ledger else 0,
                        "credit_consumed_at":ledger["created"] if ledger else None})
    passport = one("SELECT id,created,revoked FROM passports WHERE user_id=? AND source_attempt=? ORDER BY created DESC LIMIT 1",
                   (user["id"], latest["id"])) if latest else None
    result_summary = None
    if latest:
        result_summary = {
            "attempt_id": latest["id"], "kind": latest["kind"],
            "overall": result.get("overall"), "level": result.get("level"),
            "trust": result.get("trust"), "date": result.get("date"),
            "finished": latest["finished"], "review_status": review_status,
            "approved": approved, "reviewed_at": review["reviewed_at"] if review else None,
            "review_reason": review["reason"] if review else None,
            "section_scores": result.get("section_scores"),
             "scoring_version": result.get("scoring_version"),
            "publication": publication, "honesty": result.get("honesty"),
            "objective_summary": result.get("objective_summary"),
        }
    return {"based_on":latest["id"] if latest else None,"gaps":gaps,
            "gap_labels":{skill_id: TAXONOMY.get(skill_id, {}).get("name", skill_id.replace("_", " ").title()) for skill_id in gaps},
            "gap_details": gap_details,
            "performance": performance,
            "profile_skills":[{"id":skill_id,"name":TAXONOMY.get(skill_id,{}).get("name",skill_id)} for skill_id in dict.fromkeys(profile_ids)],
            "resources": resource_items,
            "publication": publication, "learning_plan": {k: v for k, v in (plan or {}).items() if k != "resources"} if plan else None,
            "release_history": [{"id": row["id"], "attempt_id": row["attempt_id"], "created": row["created"],
                                 "overall": json.loads(row["result_json"]).get("overall"), "honesty_score": json.loads(row["honesty_json"]).get("score")}
                                for row in allr("SELECT id,attempt_id,created,result_json,honesty_json FROM assessment_releases WHERE user_id=? ORDER BY created DESC LIMIT 30", (user["id"],))],
            "result_summary": result_summary,
            "approved": approved,
            "review_status": review_status,
            "reviewed_at": review["reviewed_at"] if review else None,
            "passport": dict(passport) if passport else None,
            "progress":{"started":progress_counts.get("started",0),"completed":progress_counts.get("completed",0)},
            "retake":{"balance":balance,"credit_cost":cost,"cooldown_hours":int(policy["cooldown_hours"]),
                      "max_attempts_90d":int(policy["max_attempts_90d"]),"attempts_used_90d":len(recent),
                      "cooldown_until":cooldown_until,"eligible":can_retry,"active_attempt":bool(active),
                      "has_result":bool(last),"awaiting_review":awaiting_review,
                      "latest_review_status":review_status if last else None},
            "attempt_history":history,
            "note":"Only approved curated resources are shown. Retake credits are consumed when an official retake attempt is created, not when the candidate opens this page."}


class LearningProgressInput(BaseModel):
    status: str
    helpful: Optional[bool] = None
    comment: str = Field(default="", max_length=1000)


@router.post("/api/learning/plan/explain")
def explain_candidate_learning_plan(user=Depends(current_user)):
    require_role(user, "candidate")
    import assessment_workflow as workflow
    import ai_providers as AIP
    latest = one("SELECT id FROM attempts WHERE user_id=? AND status='done' ORDER BY finished DESC LIMIT 1", (user["id"],))
    release = workflow.current_release(latest["id"]) if latest else None
    if not release:
        raise HTTPException(409, "learning_requires_academic_and_honesty_approval")
    plan = workflow.ensure_learning_plan(release["id"])
    if plan.get("ai_advice"):
        return {"status": "available", "advice": plan["ai_advice"], "plan_id": plan["id"]}
    if not AIP.any_provider_configured():
        return {"status": "not_configured", "message": "AI study explanations are not configured. Your reviewed, retrieval-grounded courses are still available."}
    active_ids = {row["id"] for row in allr("SELECT id FROM learning_resources WHERE verification_status='verified'")}
    resources = [{key: resource.get(key) for key in ("id", "topic", "title", "provider", "level")} for resource in plan["resources"] if resource["id"] in active_ids][:9]
    if not resources:
        return {"status": "no_resources", "message": "No approved courses were retrieved for this plan."}
    recent_requests = one("SELECT COUNT(*) AS n FROM audit WHERE actor=? AND action='learning_advice_requested' AND ts>?", (user["id"], time.time() - 1800))
    if recent_requests["n"] >= 3:
        raise HTTPException(429, "Please wait before requesting more AI explanations. The reviewed course recommendations remain available.")
    audit(user["id"], "learning_advice_requested", plan["id"])
    try:
        advice = AIP.explain_learning_resources({"gaps": [{"topic": gap["skill"], "score": gap["score"]} for gap in plan["gaps"]], "resources": resources})
    except AIP.AIExtractionError as exc:
        return {"status": "unavailable", "message": str(exc)}
    # Never attach a late provider response to a changed/withdrawn result.
    current = workflow.current_release(latest["id"])
    if not current or current["id"] != release["id"]:
        raise HTTPException(409, "The result changed while advice was being prepared. Refresh the learning plan.")
    payload = {key: value for key, value in plan.items() if key != "id"}
    payload["ai_advice"] = {**advice, "created": time.time(), "advisory": True}
    run("UPDATE assessment_learning_plans SET payload=? WHERE id=? AND user_id=?", (json.dumps(payload), plan["id"], user["id"]))
    audit(user["id"], "learning_advice_generated", plan["id"])
    return {"status": "available", "advice": payload["ai_advice"], "plan_id": plan["id"]}

class LearningFeedbackInput(BaseModel):
    helpful: bool
    comment: str = Field(default="", max_length=1000)


@router.patch("/api/learning/resources/{resource_id}/progress")
def update_learning_progress(resource_id: str, body: LearningProgressInput, user=Depends(current_user)):
    require_role(user, "candidate")
    if body.status not in ("started","completed"):
        raise HTTPException(422,"Progress status must be started or completed")
    if not one("SELECT id FROM learning_resources WHERE id=? AND verification_status='verified'", (resource_id,)):
        raise HTTPException(404,"Verified learning resource not found")
    now=time.time()
    current=one("SELECT * FROM learning_progress WHERE user_id=? AND resource_id=?", (user["id"],resource_id))
    started=current["started_at"] if current and current["started_at"] else now
    completed=(current["completed_at"] if current else None) or (now if body.status=="completed" else None)
    status="completed" if completed else "started"
    run("""INSERT INTO learning_progress(user_id,resource_id,status,started_at,completed_at,updated_at)
           VALUES (?,?,?,?,?,?) ON CONFLICT(user_id,resource_id) DO UPDATE SET status=excluded.status,
           started_at=excluded.started_at,completed_at=excluded.completed_at,updated_at=excluded.updated_at""",
        (user["id"],resource_id,status,started,completed,now))
    audit(user["id"],"learning_progress_"+status,resource_id)
    return {"resource_id":resource_id,"status":status,"started_at":started,"completed_at":completed}


@router.post("/api/learning/resources/{resource_id}/feedback")
def learning_resource_feedback(resource_id: str, body: LearningFeedbackInput, user=Depends(current_user)):
    require_role(user,"candidate")
    if body.helpful is None: raise HTTPException(422,"Feedback helpful value is required")
    if not one("SELECT id FROM learning_resources WHERE id=? AND verification_status='verified'",(resource_id,)):
        raise HTTPException(404,"Verified learning resource not found")
    run("""INSERT INTO learning_feedback(id,user_id,resource_id,helpful,comment,created_at)
           VALUES (?,?,?,?,?,?) ON CONFLICT(user_id,resource_id) DO UPDATE SET helpful=excluded.helpful,
           comment=excluded.comment,created_at=excluded.created_at""",
        (uuid.uuid4().hex,user["id"],resource_id,1 if body.helpful else 0,body.comment.strip(),time.time()))
    audit(user["id"],"learning_feedback_submitted",resource_id)
    return {"ok":True}


@router.get("/api/retake/status")
def candidate_retake_status(user=Depends(current_user)):
    require_role(user,"candidate")
    # Reuse the complete dashboard eligibility calculation for one source of truth.
    return candidate_learning_dashboard(user)["retake"]


@router.get("/api/admin/learning")
def admin_learning_workspace(user=Depends(current_user)):
    admin_only(user,"learning")
    resources=allr("""SELECT r.*,u.name AS reviewer_name FROM learning_resources r
                      LEFT JOIN users u ON u.id=r.reviewed_by ORDER BY r.updated_at DESC""")
    progress=allr("""SELECT p.user_id,u.name AS candidate_name,u.email AS candidate_email,
                     r.title AS resource_title,r.topic,p.status,p.started_at,p.completed_at,p.updated_at
                     FROM learning_progress p JOIN users u ON u.id=p.user_id
                     JOIN learning_resources r ON r.id=p.resource_id ORDER BY p.updated_at DESC LIMIT 250""")
    ledger=allr("""SELECT l.*,u.name AS candidate_name,u.email AS candidate_email
                   FROM billing_credit_ledger l LEFT JOIN users u ON u.id=l.user_id
                   WHERE l.entry_type IN ('admin_grant','admin_revoke','retake_consumption')
                   ORDER BY l.created DESC LIMIT 250""")
    summary={"resources":len(resources),"verified":sum(1 for r in resources if r["verification_status"]=="verified"),
             "pending":sum(1 for r in resources if r["verification_status"]=="pending_review"),
             "quarantined":sum(1 for r in resources if r["verification_status"]=="quarantined"),
             "learners":one("SELECT COUNT(DISTINCT user_id) AS n FROM learning_progress")["n"],
             "completed":one("SELECT COUNT(*) AS n FROM learning_progress WHERE status='completed'")["n"],
             "retakes_consumed":one("SELECT COUNT(*) AS n FROM billing_credit_ledger WHERE entry_type='retake_consumption'")["n"]}
    return {"summary":summary,"resources":[dict(r) for r in resources],"progress":[dict(r) for r in progress],
            "ledger":[dict(r) for r in ledger],"policy":_retake_policy()}


@router.post("/api/admin/learning/resources")
def admin_create_learning_resource(body: LearningResourceInput,user=Depends(current_user)):
    admin_only(user,"questions")
    if not _valid_resource_url(body.url): raise HTTPException(422,"Resource URL must be a valid HTTPS URL.")
    rid=uuid.uuid4().hex
    now=time.time()
    run("""INSERT INTO learning_resources(id,topic,title,provider,url,language,level,licence,estimated_minutes,
           verification_status,created_by,created_at,updated_at)
           VALUES (?,?,?,?,?,?,?,?,?,'pending_review',?,?,?)""",
        (rid,body.topic.strip().lower(),body.title.strip(),body.provider.strip(),body.url.strip(),body.language.strip().lower(),
         body.level,body.licence.strip(),body.estimated_minutes,user["id"],now,now))
    audit(user["id"],"learning_resource_created",rid)
    return {"id":rid,"verification_status":"pending_review"}


class LearningResourceDecision(BaseModel):
    status: str
    reason: str = Field(min_length=8,max_length=1000)


@router.patch("/api/admin/learning/resources/{resource_id}")
def admin_review_learning_resource(resource_id: str,body: LearningResourceDecision,user=Depends(current_user)):
    admin_only(user,"questions")
    if body.status not in ("verified","quarantined","retired","pending_review"):
        raise HTTPException(422,"Unsupported resource status")
    row=one("SELECT id FROM learning_resources WHERE id=?",(resource_id,))
    if not row: raise HTTPException(404,"Learning resource not found")
    current=one("SELECT url FROM learning_resources WHERE id=?",(resource_id,))
    if body.status=="verified" and not _valid_resource_url(current["url"]):
        raise HTTPException(422,"Only valid HTTPS resource links can be verified.")
    now=time.time()
    run("""UPDATE learning_resources SET verification_status=?,last_checked_at=?,reviewed_by=?,reviewed_at=?,
           review_note=?,updated_at=? WHERE id=?""",
        (body.status,now,user["id"],now,body.reason.strip(),now,resource_id))
    audit(user["id"],"learning_resource_"+body.status,resource_id+":"+body.reason.strip())
    return {"id":resource_id,"verification_status":body.status,"last_checked_at":now}


class LearningRetakePolicyInput(BaseModel):
    cooldown_hours: int = Field(ge=0,le=2160)
    max_attempts_90d: int = Field(ge=1,le=20)
    credits_per_attempt: int = Field(ge=1,le=20)


@router.put("/api/admin/learning/policy")
def admin_update_learning_policy(body: LearningRetakePolicyInput,user=Depends(current_user)):
    admin_only(user,"billing")
    now=time.time()
    run("""UPDATE learning_retake_policy SET cooldown_hours=?,max_attempts_90d=?,credits_per_attempt=?,
           updated_by=?,updated_at=? WHERE id=1""",
        (body.cooldown_hours,body.max_attempts_90d,body.credits_per_attempt,user["id"],now))
    audit(user["id"],"learning_retake_policy_updated",json.dumps(body.model_dump()))
    return {"ok":True,"policy":_retake_policy()}


class LearningCreditGrant(BaseModel):
    user_id: int = Field(gt=0)
    delta: int = Field(gt=0,le=100)
    reason: str = Field(min_length=8,max_length=1000)


@router.post("/api/admin/learning/credits")
def admin_adjust_learning_credits(body: LearningCreditGrant,user=Depends(current_user)):
    admin_only(user,"billing")
    target=one("SELECT u.id,COALESCE(r.role,'candidate') AS role FROM users u LEFT JOIN user_roles r ON r.user_id=u.id WHERE u.id=?",(body.user_id,))
    if not target or target["role"]!="candidate":
        raise HTTPException(404,"Candidate account not found")
    now=time.time()
    run("""INSERT INTO billing_credit_ledger(id,user_id,delta,entry_type,source_ref,reason,actor_id,created)
           VALUES (?,?,?,?,?,?,?,?)""",
        (uuid.uuid4().hex,body.user_id,body.delta,"admin_grant","learning-admin:"+uuid.uuid4().hex,
         body.reason.strip(),user["id"],now))
    audit(user["id"],"retake_credits_granted",str(body.user_id)+":"+str(body.delta)+":"+body.reason.strip())
    return {"user_id":body.user_id,"granted":body.delta,"balance":_learning_balance(body.user_id)}
