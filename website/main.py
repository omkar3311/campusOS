# pyrefly: ignore [missing-import]
from fastapi import FastAPI, Request, HTTPException, Form, UploadFile, File, Response, Depends
# pyrefly: ignore [missing-import]
from fastapi.responses import StreamingResponse, RedirectResponse, JSONResponse
from fastapi.middleware.cors import CORSMiddleware
# pyrefly: ignore [missing-import]
from fastapi.staticfiles import StaticFiles
# pyrefly: ignore [missing-import]
from fastapi.templating import Jinja2Templates  
# pyrefly: ignore [missing-import]
from pydantic import BaseModel
# pyrefly: ignore [missing-import]
from groq import Groq
# pyrefly: ignore [missing-import]
import os
import re
import sys
import csv
import io
import time
import types
import asyncio
import importlib.util
from collections import defaultdict, deque
from typing import Optional
from urllib.parse import quote
from pathlib import Path
from dotenv import load_dotenv

BASE_DIR = Path(__file__).resolve().parent
CAMPUS_ROOT = BASE_DIR.parent

if str(BASE_DIR) not in sys.path:
    sys.path.insert(0, str(BASE_DIR))

# Load environment variables from all agent folders
load_dotenv(BASE_DIR / ".env")
for agent_name in ["attendance_agent", "resume_agent", "study_agent", "helpdesk_agent"]:
    agent_env = CAMPUS_ROOT / agent_name / ".env"
    if agent_env.exists():
        load_dotenv(agent_env, override=False)

from auth import (
    create_access_token,
    decode_access_token,
    create_pending_auth_token,
    decode_pending_auth_token,
    get_current_user_from_request,
    set_auth_cookie,
    clear_auth_cookie,
    set_pending_auth_cookie,
    clear_pending_auth_cookie,
    PENDING_AUTH_COOKIE_NAME,
    has_role_permission,
    require_auth,
    require_role,
    require_api_role,
    ROLE_LEVELS
)

from utils import (
    router,
    encrypt_password,
    get_classrooms_by_college,
    get_classroom_by_id,
    get_students_from_classroom_table,
    add_student_to_classroom_web,
    student_exists_in_classroom,
    teacher_exists_by_email,
    get_student_by_prn_for_teacher,
    update_student_self_profile,
    finalize_student_invitation,
    student_login,
    teacher_login,
    hod_login,
    hod_signup,
    get_student_dashboard_data,
    get_student_dashboard_data_by_prn,
    get_teachers_by_college,
    add_teacher_by_invite,
    get_college_by_id,
    defaulter_students,
    current_month_range,
    get_attendance_of_class,
    update_attendance_slot,
    update_class_teacher,
    update_defaulter_threshold,
    change_user_password,
    update_student_record,
    admin_reset_student_password,
    delete_student_record,
    update_teacher_record,
    admin_reset_teacher_password,
    delete_teacher_record,
    search, 
    reset_session
    
)

from services.email_service import (
    EmailDeliveryError,
    build_invitation_email_content,
    send_email_async,
    send_otp_email_async,
    send_otp_email_sync,
    send_status_notification_sync,
    send_support_email_async,
)
from services.otp_service import (
    OTP_PURPOSE_HOD_LOGIN,
    OTP_PURPOSE_STUDENT_INVITE,
    OTP_PURPOSE_STUDENT_PASSWORD_RESET,
    OTP_PURPOSE_STUDENT_SELF_PASSWORD,
    OTP_PURPOSE_TEACHER_INVITE,
    OtpAttemptsExceededError,
    OtpCooldownError,
    OtpValidationError,
    consume_verified_authorization_token,
    create_otp_challenge,
    get_challenge_cooldown_remaining,
    get_challenge_record,
    mask_email,
    normalize_email,
    verify_otp_challenge,
)
from services.approval_service import (
    APPROVAL_STATUS_APPROVED,
    APPROVAL_STATUS_PENDING,
    APPROVAL_STATUS_REJECTED,
    ApprovalConflictError,
    ApprovalNotFoundError,
    get_approval_repository,
)
from services.invitation_service import (
    attach_otp_to_pending,
    create_directed_invitation,
    delete_pending_onboarding,
    get_pending_onboarding,
    get_valid_directed_invitation,
    mark_pending_completed,
    read_pending_staged_bytes,
    stage_pending_onboarding,
)

app = FastAPI(title="CampusOS Platform", description="Unified Campus Operating System with AI Agents")
app.include_router(router)

_allowed_origins_env = os.getenv("ALLOWED_ORIGINS", "").strip()
_allowed_origins = (
    [origin.strip() for origin in _allowed_origins_env.split(",") if origin.strip()]
    if _allowed_origins_env
    else []
)
if _allowed_origins:
    app.add_middleware(
        CORSMiddleware,
        allow_origins=_allowed_origins,
        allow_credentials=True,
        allow_methods=["GET", "POST", "PUT", "DELETE", "OPTIONS"],
        allow_headers=["Authorization", "Content-Type"],
    )


def _public_base_url(request: Request) -> str:
    configured = os.getenv("PUBLIC_BASE_URL", "").strip().rstrip("/")
    if configured:
        return configured
    return str(request.base_url).rstrip("/")

app.mount("/static", StaticFiles(directory=str(BASE_DIR / "static")), name="static")
templates = Jinja2Templates(directory=str(BASE_DIR / "templates"))

# Backward & forward compatible TemplateResponse wrapper for Starlette/FastAPI
_orig_template_response = templates.TemplateResponse

def _safe_template_response(name_or_request, context_or_name=None, context=None, **kwargs):
    if isinstance(name_or_request, Request):
        return _orig_template_response(request=name_or_request, name=context_or_name, context=context, **kwargs)
    elif isinstance(name_or_request, str) and isinstance(context_or_name, dict):
        req = context_or_name.get("request") or kwargs.get("request")
        return _orig_template_response(request=req, name=name_or_request, context=context_or_name, **kwargs)
    return _orig_template_response(name_or_request, context_or_name, context, **kwargs)

templates.TemplateResponse = _safe_template_response

# ============================================================================
# Mount Sub-Agent Applications (Attendance, Career/Resume, Study, Helpdesk)
# ============================================================================
BASE_DIR = Path(__file__).resolve().parent
CAMPUS_ROOT = BASE_DIR.parent

MOUNTED_AGENTS: dict[str, dict] = {}


def _mount_agent_apps(main_app: FastAPI):
    # 1. Attendance Agent
    try:
        att_src = CAMPUS_ROOT / "attendance_agent" / "src"
        att_web = CAMPUS_ROOT / "attendance_agent" / "web"
        if str(att_src) not in sys.path:
            sys.path.insert(0, str(att_src))
        if str(att_web) not in sys.path:
            sys.path.insert(0, str(att_web))
        spec = importlib.util.spec_from_file_location("attendance_web_app", att_web / "app.py")
        att_mod = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(att_mod)
        main_app.mount("/agent/attendance", att_mod.app)
        main_app.mount("/attendance-agent", att_mod.app)
        MOUNTED_AGENTS["attendance"] = {"mounted": True, "path": "/agent/attendance"}
        print("✅ Mounted Attendance Agent at /agent/attendance")
    except Exception as e:
        MOUNTED_AGENTS["attendance"] = {"mounted": False, "error": str(e)}
        print(f"⚠️ Failed to mount Attendance Agent: {e}")

    # 2. Career / Resume Agent (ResumeIQ)
    try:
        res_src = CAMPUS_ROOT / "resume_agent" / "src"
        res_web = CAMPUS_ROOT / "resume_agent" / "web"
        if str(res_src) not in sys.path:
            sys.path.insert(0, str(res_src))
        if str(res_web) not in sys.path:
            sys.path.insert(0, str(res_web))
        spec = importlib.util.spec_from_file_location("resume_web_app", res_web / "app.py")
        res_mod = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(res_mod)
        main_app.mount("/agent/career", res_mod.app)
        main_app.mount("/agent/resume", res_mod.app)
        main_app.mount("/career-agent", res_mod.app)
        MOUNTED_AGENTS["resume"] = {"mounted": True, "path": "/agent/career"}
        print("✅ Mounted Career/Resume Agent at /agent/career and /agent/resume")
    except Exception as e:
        MOUNTED_AGENTS["resume"] = {"mounted": False, "error": str(e)}
        print(f"⚠️ Failed to mount Career/Resume Agent: {e}")

    # 3. Study / Learning Agent
    try:
        stu_src = CAMPUS_ROOT / "study_agent" / "src"
        stu_web = CAMPUS_ROOT / "study_agent" / "web"
        if str(stu_src) not in sys.path:
            sys.path.insert(0, str(stu_src))
        if str(stu_web) not in sys.path:
            sys.path.insert(0, str(stu_web))
        spec = importlib.util.spec_from_file_location("study_web_app", stu_web / "app.py")
        stu_mod = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(stu_mod)
        main_app.mount("/agent/study", stu_mod.app)
        main_app.mount("/agent/learning", stu_mod.app)
        main_app.mount("/study-agent", stu_mod.app)
        MOUNTED_AGENTS["study"] = {"mounted": True, "path": "/agent/study"}
        print("✅ Mounted Study/Learning Agent at /agent/study and /agent/learning")
    except Exception as e:
        MOUNTED_AGENTS["study"] = {"mounted": False, "error": str(e)}
        print(f"⚠️ Failed to mount Study Agent: {e}")

    # 4. Campus / Helpdesk Agent
    try:
        help_src = CAMPUS_ROOT / "helpdesk_agent" / "src"
        help_web = CAMPUS_ROOT / "helpdesk_agent" / "web"
        if str(help_src) not in sys.path:
            sys.path.insert(0, str(help_src))
        if str(help_web) not in sys.path:
            sys.path.insert(0, str(help_web))

        package_name = "helpdesk_agent"
        package_module = sys.modules.get(package_name)
        if package_module is None:
            package_module = types.ModuleType(package_name)
            package_module.__path__ = [str(CAMPUS_ROOT / "helpdesk_agent"), str(help_src / "helpdesk_agent")]
            sys.modules[package_name] = package_module

        web_package_name = f"{package_name}.web"
        web_package_module = sys.modules.get(web_package_name)
        if web_package_module is None:
            web_package_module = types.ModuleType(web_package_name)
            web_package_module.__path__ = [str(help_web)]
            sys.modules[web_package_name] = web_package_module

        module_name = f"{package_name}.web.app"
        spec = importlib.util.spec_from_file_location(module_name, help_web / "app.py")
        help_mod = importlib.util.module_from_spec(spec)
        sys.modules[module_name] = help_mod
        spec.loader.exec_module(help_mod)
        main_app.mount("/agent/campus", help_mod.app)
        main_app.mount("/agent/helpdesk", help_mod.app)
        main_app.mount("/helpdesk-agent", help_mod.app)
        MOUNTED_AGENTS["helpdesk"] = {"mounted": True, "path": "/agent/campus"}
        print("✅ Mounted Campus/Helpdesk Agent at /agent/campus and /agent/helpdesk")
    except Exception as e:
        MOUNTED_AGENTS["helpdesk"] = {"mounted": False, "error": str(e)}
        print(f"⚠️ Failed to mount Helpdesk Agent: {e}")

_mount_agent_apps(app)


@app.get("/health")
def health_check():
    return {
        "status": "ok",
        "service": "campusos",
        "agents": MOUNTED_AGENTS,
    }


@app.get("/ready")
def readiness_check():
    all_mounted = bool(MOUNTED_AGENTS) and all(
        info.get("mounted") for info in MOUNTED_AGENTS.values()
    )
    shared_root = str(CAMPUS_ROOT)
    if shared_root not in sys.path:
        sys.path.append(shared_root)
    embedding_loaded = False
    cross_encoder_loaded = False
    try:
        import shared_models
        embedding_loaded = shared_models.SHARED_EMBEDDING_MODEL is not None
        cross_encoder_loaded = shared_models.SHARED_CROSS_ENCODER_MODEL is not None
    except Exception:
        pass
    payload = {
        "status": "ready" if all_mounted else "degraded",
        "agents": MOUNTED_AGENTS,
        "shared_models": {
            "embedding_loaded": embedding_loaded,
            "cross_encoder_loaded": cross_encoder_loaded,
        },
    }
    return JSONResponse(status_code=200 if all_mounted else 503, content=payload)


# Lightweight sliding-window rate limiter for auth and LLM/upload endpoints
_RATE_LIMIT_ENABLED = os.getenv("RATE_LIMIT_ENABLED", "true").strip().lower() in {"1", "true", "yes"}
_RATE_LIMIT_AUTH_PER_MIN = int(os.getenv("RATE_LIMIT_AUTH_PER_MIN", "20"))
_RATE_LIMIT_API_PER_MIN = int(os.getenv("RATE_LIMIT_API_PER_MIN", "60"))
_rate_buckets: dict[tuple[str, str], deque] = defaultdict(deque)


@app.middleware("http")
async def rate_limit_middleware(request: Request, call_next):
    if not _RATE_LIMIT_ENABLED or request.method != "POST":
        return await call_next(request)

    path = request.url.path
    if (
        path == "/auth"
        or path.startswith("/auth/hod/")
        or path.startswith("/teacher/invite/")
        or path.startswith("/student/invite/")
        or "/password-otp/" in path
        or path == "/api/student/password-change"
        or "/pending-students/" in path
        or "/pending-teachers/" in path
        or path.endswith("/reset-password")
        or path.endswith("/add-student")
        or path.endswith("/add-student/verify")
        or path.endswith("/add-student/resend-otp")
        or path == "/api/staff/invite"
        or path == "/help-center/support"
    ):
        bucket_name = "auth"
        limit = _RATE_LIMIT_AUTH_PER_MIN
    elif (
        path == "/chat/groq"
        or "/api/chat" in path
        or "/api/upload" in path
        or "/api/documents/upload" in path
    ):
        bucket_name = "api"
        limit = _RATE_LIMIT_API_PER_MIN
    else:
        return await call_next(request)

    client_ip = (
        request.headers.get("x-forwarded-for", "").split(",")[0].strip()
        or (request.client.host if request.client else "unknown")
    )
    now = time.monotonic()
    key = (bucket_name, client_ip)
    bucket = _rate_buckets[key]
    while bucket and now - bucket[0] > 60.0:
        bucket.popleft()
    if len(bucket) >= limit:
        return JSONResponse(
            status_code=429,
            content={"detail": "Too many requests. Please slow down and try again shortly."},
            headers={"Retry-After": "60"},
        )
    bucket.append(now)
    return await call_next(request)


# Authentication Protection Middleware for the 3 Main AI Agents
# (Study, Career, and Attendance require Login; Campus Helpdesk is Public for inquiries)
@app.middleware("http")
async def auth_agent_protection_middleware(request: Request, call_next):
    path = request.url.path

    # Allow static assets to load freely
    if any(path.endswith(ext) for ext in [".css", ".js", ".png", ".jpg", ".jpeg", ".svg", ".ico", ".woff", ".woff2", ".ttf"]):
        return await call_next(request)

    protected_agent_prefixes = [
        "/agent/study", "/agent/learning", "/study-agent",
        "/agent/career", "/agent/resume", "/career-agent",
        "/agent/attendance", "/attendance-agent"
    ]
    if any(path == p or path.startswith(p + "/") for p in protected_agent_prefixes):
        user = get_current_user_from_request(request)
        if not (user and user.get("role")):
            dest = quote(str(request.url.path) + ("?" + str(request.url.query) if request.url.query else ""))
            return RedirectResponse(url=f"/login?redirect={dest}", status_code=303)

        # Restrict Attendance Agent UI to students (or teacher/HOD inspecting a specific student PRN).
        attendance_prefixes = ["/agent/attendance", "/attendance-agent"]
        is_attendance_ui = any(path == p or path == p + "/" for p in attendance_prefixes)
        if is_attendance_ui and user.get("role") in {"hod", "teacher"}:
            if not (request.query_params.get("prn") or "").strip():
                return RedirectResponse(url="/dashboard", status_code=303)

    return await call_next(request)


# Direct Agent Redirect Endpoints (Trailing-slash redirects)
@app.get("/agent/attendance")
def redirect_attendance_no_slash(request: Request):
    query_string = request.url.query
    dest = "/agent/attendance/" + (f"?{query_string}" if query_string else "")
    return RedirectResponse(url=dest, status_code=307)


@app.get("/agent/career")
def redirect_career_no_slash(request: Request):
    query_string = request.url.query
    dest = "/agent/career/" + (f"?{query_string}" if query_string else "")
    return RedirectResponse(url=dest, status_code=307)


@app.get("/agent/resume")
def redirect_resume_no_slash(request: Request):
    query_string = request.url.query
    dest = "/agent/career/" + (f"?{query_string}" if query_string else "")
    return RedirectResponse(url=dest, status_code=307)


@app.get("/agent/study")
def redirect_study_no_slash(request: Request):
    query_string = request.url.query
    dest = "/agent/study/" + (f"?{query_string}" if query_string else "")
    return RedirectResponse(url=dest, status_code=307)


@app.get("/agent/learning")
def redirect_learning_no_slash(request: Request):
    query_string = request.url.query
    dest = "/agent/study/" + (f"?{query_string}" if query_string else "")
    return RedirectResponse(url=dest, status_code=307)


@app.get("/agent/campus")
def redirect_campus_no_slash(request: Request):
    query_string = request.url.query
    dest = "/agent/campus/" + (f"?{query_string}" if query_string else "")
    return RedirectResponse(url=dest, status_code=307)


@app.get("/agent/helpdesk")
def redirect_helpdesk_no_slash(request: Request):
    query_string = request.url.query
    dest = "/agent/helpdesk/" + (f"?{query_string}" if query_string else "")
    return RedirectResponse(url=dest, status_code=307)



@app.get("/")
@app.get("/home")
@app.get("/story")
def home(request: Request):
    return templates.TemplateResponse(
        "landing.html",
        {"request": request}
    )


@app.get("/login")
def login(request: Request):
    return templates.TemplateResponse(
        "login.html",
        {
            "request": request,
            "error": None,
            "success": None,
            "open_panel": False,
            "active_role": "student",
            "active_mode": "login",
        }
    )


@app.get("/landing")
@app.get("/campus")
def landing(request: Request):
    return templates.TemplateResponse("new_home2.html", {"request": request})


@app.get("/logout")
def logout(request: Request, response: Response):
    res = RedirectResponse(url="/", status_code=303)
    clear_auth_cookie(res)
    clear_pending_auth_cookie(res)
    return res


@app.post("/auth")
def auth_action(
    request: Request,
    response: Response,
    role: str = Form(...),
    mode: str = Form(...),

    student_name: str = Form(""),
    student_email: str = Form(""),
    student_password: str = Form(""),
    student_college_id: str = Form(""),
    student_classroom_id: str = Form(""),

    teacher_college_id: str = Form(""),
    teacher_name: str = Form(""),
    teacher_email: str = Form(""),
    teacher_password: str = Form(""),

    hod_login_name: str = Form(""),
    hod_login_college_name: str = Form(""),
    hod_login_email: str = Form(""),
    hod_login_password: str = Form(""),

    hod_signup_name: str = Form(""),
    hod_signup_college_name: str = Form(""),
    hod_signup_email: str = Form(""),
    hod_signup_password: str = Form(""),
):
    if role == "student":
        result = student_login(
            name=student_name,
            email=student_email,
            password=student_password,
            college_id=student_college_id,
            classroom_id=student_classroom_id,
        )

        if not result:
            return templates.TemplateResponse(
                "login.html",
                {
                    "request": request,
                    "error": "Student not found in that classroom. You are not enrolled.",
                    "success": None,
                    "open_panel": True,
                    "active_role": "student",
                    "active_mode": "login",
                }
            )

        token = create_access_token({
            "sub": str(result.get("prn") or student_email.strip()),
            "name": student_name.strip(),
            "email": student_email.strip(),
            "role": "student",
            "college_id": int(student_college_id),
            "classroom_id": int(student_classroom_id),
            "prn": str(result.get("prn") or "")
        })

        resp = RedirectResponse(url="/student/dashboard", status_code=303)
        set_auth_cookie(resp, token)
        return resp

    if role == "teacher":
        result = teacher_login(
            college_id=teacher_college_id,
            teacher_name=teacher_name,
            email=teacher_email,
            password=teacher_password,
        )

        if not result:
            return templates.TemplateResponse(
                "login.html",
                {
                    "request": request,
                    "error": "Teacher login failed.",
                    "success": None,
                    "open_panel": True,
                    "active_role": "teacher",
                    "active_mode": "login",
                }
            )

        token = create_access_token({
            "sub": teacher_email.strip(),
            "name": teacher_name.strip(),
            "email": teacher_email.strip(),
            "role": "teacher",
            "college_id": int(result["college_id"])
        })

        resp = RedirectResponse(url="/dashboard", status_code=303)
        set_auth_cookie(resp, token)
        return resp

    if role == "hod" and mode == "login":
        result = hod_login(
            name=hod_login_name,
            college_name=hod_login_college_name,
            email=hod_login_email,
            password=hod_login_password,
        )

        if not result:
            return templates.TemplateResponse(
                "login.html",
                {
                    "request": request,
                    "error": "HOD / Principal login failed.",
                    "success": None,
                    "open_panel": True,
                    "active_role": "hod",
                    "active_mode": "login",
                }
            )

        hod_email = normalize_email(result.get("creator_email") or hod_login_email)
        college_id = int(result["id"])
        college_name_db = result["college_name"]
        subject_key = f"hod_login:{college_id}:{hod_email}"

        try:
            challenge = create_otp_challenge(
                purpose=OTP_PURPOSE_HOD_LOGIN,
                target_email=hod_email,
                subject_key=subject_key,
                user_id=str(college_id),
                metadata={"college_id": college_id, "college_name": college_name_db},
                force_check_cooldown=False,
                send_email_fn=lambda code: send_otp_email_sync(
                    to_email=hod_email,
                    otp_code=code,
                    purpose_title="HOD / Principal Login Verification",
                    purpose_description="A sign-in attempt was made for your CampusOS HOD account. Enter this 4-digit code to complete your login.",
                    recipient_name=hod_login_name.strip() or result.get("creator"),
                    context_label=f"{college_name_db} ({mask_email(hod_email)})",
                ),
            )
        except (EmailDeliveryError, OtpValidationError) as exc:
            return templates.TemplateResponse(
                "login.html",
                {
                    "request": request,
                    "error": f"Could not send login verification OTP: {exc}",
                    "success": None,
                    "open_panel": True,
                    "active_role": "hod",
                    "active_mode": "login",
                },
                status_code=502,
            )

        pending_token = create_pending_auth_token(
            {
                "challenge_id": challenge.challenge_id,
                "college_id": college_id,
                "college_name": college_name_db,
                "name": hod_login_name.strip() or result.get("creator") or "HOD",
                "email": hod_email,
                "role": "hod",
            },
            ttl_seconds=challenge.expiry_seconds,
        )
        resp = RedirectResponse(url="/auth/hod/verify", status_code=303)
        clear_auth_cookie(resp)
        set_pending_auth_cookie(resp, pending_token, max_age=challenge.expiry_seconds)
        return resp

    if role == "hod" and mode == "signup":
        result = hod_signup(
            name=hod_signup_name,
            college_name=hod_signup_college_name,
            email=hod_signup_email,
            password=hod_signup_password,
        )

        if not result:
            return templates.TemplateResponse(
                "login.html",
                {
                    "request": request,
                    "error": "Signup failed. College or HOD may already exist.",
                    "success": None,
                    "open_panel": True,
                    "active_role": "hod",
                    "active_mode": "signup",
                }
            )

        return templates.TemplateResponse(
            "login.html",
            {
                "request": request,
                "error": None,
                "success": "HOD account created successfully. Now log in.",
                "open_panel": True,
                "active_role": "hod",
                "active_mode": "login",
            }
        )

    return templates.TemplateResponse(
        "login.html",
        {
            "request": request,
            "error": "Invalid request.",
            "success": None,
            "open_panel": True,
            "active_role": "student",
            "active_mode": "login",
        }
    )
@app.get("/auth/hod/verify")
def hod_otp_verify_page(request: Request):
    pending_raw = request.cookies.get(PENDING_AUTH_COOKIE_NAME)
    pending = decode_pending_auth_token(pending_raw) if pending_raw else None
    if not pending:
        return RedirectResponse(url="/login", status_code=303)

    cooldown_remaining = get_challenge_cooldown_remaining(pending.get("challenge_id", ""))
    return templates.TemplateResponse(
        "hod_otp_verify.html",
        {
            "request": request,
            "college_name": pending.get("college_name") or "Campus",
            "hod_name": pending.get("name") or "HOD",
            "masked_email": mask_email(pending.get("email", "")),
            "cooldown_remaining": cooldown_remaining,
            "error": None,
            "success": None,
        },
    )


@app.post("/auth/hod/verify")
def hod_otp_verify_submit(request: Request, otp_code: str = Form(...)):
    pending_raw = request.cookies.get(PENDING_AUTH_COOKIE_NAME)
    pending = decode_pending_auth_token(pending_raw) if pending_raw else None
    if not pending:
        return RedirectResponse(url="/login", status_code=303)

    college_id = int(pending["college_id"])
    hod_email = normalize_email(pending["email"])
    subject_key = f"hod_login:{college_id}:{hod_email}"
    challenge_id = pending.get("challenge_id", "")

    try:
        verify_otp_challenge(
            challenge_id=challenge_id,
            purpose=OTP_PURPOSE_HOD_LOGIN,
            subject_key=subject_key,
            target_email=hod_email,
            otp_code=otp_code,
        )
    except (OtpValidationError, OtpAttemptsExceededError) as exc:
        cooldown_remaining = get_challenge_cooldown_remaining(challenge_id)
        return templates.TemplateResponse(
            "hod_otp_verify.html",
            {
                "request": request,
                "college_name": pending.get("college_name") or "Campus",
                "hod_name": pending.get("name") or "HOD",
                "masked_email": mask_email(hod_email),
                "cooldown_remaining": cooldown_remaining,
                "error": str(exc),
                "success": None,
            },
            status_code=400,
        )

    token = create_access_token({
        "sub": hod_email,
        "name": pending.get("name") or "HOD",
        "email": hod_email,
        "role": "hod",
        "college_id": college_id,
        "college_name": pending.get("college_name") or "Campus",
    })

    resp = RedirectResponse(url="/dashboard", status_code=303)
    clear_pending_auth_cookie(resp)
    set_auth_cookie(resp, token)
    return resp


@app.post("/auth/hod/resend-otp")
async def hod_otp_resend(request: Request):
    pending_raw = request.cookies.get(PENDING_AUTH_COOKIE_NAME)
    pending = decode_pending_auth_token(pending_raw) if pending_raw else None
    if not pending:
        raise HTTPException(status_code=401, detail="Pending HOD login session expired. Please sign in again.")

    college_id = int(pending["college_id"])
    hod_email = normalize_email(pending["email"])
    college_name = pending.get("college_name") or "Campus"
    subject_key = f"hod_login:{college_id}:{hod_email}"

    try:
        challenge = create_otp_challenge(
            purpose=OTP_PURPOSE_HOD_LOGIN,
            target_email=hod_email,
            subject_key=subject_key,
            user_id=str(college_id),
            metadata={"college_id": college_id, "college_name": college_name},
            force_check_cooldown=True,
            send_email_fn=lambda code: send_otp_email_sync(
                to_email=hod_email,
                otp_code=code,
                purpose_title="HOD / Principal Login Verification",
                purpose_description="Use this new 4-digit code to complete your CampusOS HOD sign-in.",
                recipient_name=pending.get("name"),
                context_label=f"{college_name} ({mask_email(hod_email)})",
            ),
        )
    except OtpCooldownError as exc:
        return JSONResponse(
            status_code=429,
            content={"success": False, "detail": str(exc), "retry_after": exc.retry_after},
        )
    except (EmailDeliveryError, OtpValidationError) as exc:
        return JSONResponse(status_code=502, content={"success": False, "detail": str(exc)})

    new_pending_token = create_pending_auth_token(
        {
            "challenge_id": challenge.challenge_id,
            "college_id": college_id,
            "college_name": college_name,
            "name": pending.get("name") or "HOD",
            "email": hod_email,
            "role": "hod",
        },
        ttl_seconds=challenge.expiry_seconds,
    )
    resp = JSONResponse(
        content={
            "success": True,
            "message": f"A new 4-digit OTP has been sent to {challenge.masked_email}.",
            "cooldown_seconds": challenge.cooldown_seconds,
            "masked_email": challenge.masked_email,
        }
    )
    set_pending_auth_cookie(resp, new_pending_token, max_age=challenge.expiry_seconds)
    return resp


@app.post("/api/staff/invite")
async def api_create_teacher_invite(
    request: Request,
    teacher_email: str = Form(...),
    teacher_name: str = Form(""),
    send_email: bool = Form(True),
):
    user = require_api_role("hod")(request)
    college_id = int(user["college_id"])
    email_norm = normalize_email(teacher_email)
    if not email_norm or "@" not in email_norm:
        raise HTTPException(status_code=400, detail="Valid teacher email is required.")
    if teacher_exists_by_email(email_norm):
        raise HTTPException(status_code=400, detail="A faculty account with this email already exists.")
    if get_approval_repository().has_pending_teacher(email_norm):
        raise HTTPException(status_code=400, detail="A faculty registration with this email is already awaiting HOD approval.")

    college = get_college_by_id(college_id) or {}
    college_name = college.get("college_name") or "Campus"
    _, plain_token = create_directed_invitation(
        invite_type="teacher",
        college_id=college_id,
        invited_email=email_norm,
        invited_name=teacher_name.strip() or None,
    )
    invite_url = f"{_public_base_url(request)}/teacher/invite/{college_id}?invite={quote(plain_token)}"

    emailed = False
    if send_email:
        subject, text_body, html_body = build_invitation_email_content(
            invite_url=invite_url,
            role_label="Faculty Member",
            college_name=college_name,
            recipient_name=teacher_name.strip() or None,
        )
        try:
            await send_email_async(to_email=email_norm, subject=subject, text_body=text_body, html_body=html_body)
            emailed = True
        except EmailDeliveryError as exc:
            raise HTTPException(status_code=502, detail=f"Failed to send invitation email: {exc}")

    return {
        "success": True,
        "invite_url": invite_url,
        "invited_email": email_norm,
        "emailed": emailed,
        "message": (
            f"Invitation emailed to {email_norm}."
            if emailed
            else "Directed teacher invitation link generated."
        ),
    }


@app.get("/teacher/invite/{college_id}")
def teacher_invite_page(request: Request, college_id: int, invite: str = ""):
    college = get_college_by_id(int(college_id))
    invite_url = str(request.url)
    college_name = college["college_name"] if college else "Campus"

    locked_email = ""
    prefill_name = ""
    invite_token = (invite or "").strip()
    error_msg = None
    invite_invalid = False

    if invite_token:
        directed = get_valid_directed_invitation(invite_token, invite_type="teacher", college_id=int(college_id))
        if not directed:
            invite_invalid = True
            error_msg = "This teacher invitation link is invalid, expired, or has already been used."
        else:
            locked_email = directed.get("invited_email") or ""
            prefill_name = directed.get("invited_name") or ""

    return templates.TemplateResponse(
        "teacher_invite_login.html",
        {
            "request": request,
            "college_id": college_id,
            "college_name": college_name,
            "invite_url": invite_url,
            "invite_token": invite_token,
            "locked_email": locked_email,
            "prefill_name": prefill_name,
            "invite_invalid": invite_invalid,
            "otp_step": False,
            "error": error_msg,
            "success": None,
        }
    )


@app.post("/teacher/invite/{college_id}")
async def teacher_invite_signup(
    request: Request,
    college_id: int,
    teacher_name: str = Form(...),
    teacher_email: str = Form(...),
    teacher_password: str = Form(...),
    invite_token: str = Form(""),
    teacher_image: UploadFile = File(None),
):
    college = get_college_by_id(int(college_id))
    college_name = college["college_name"] if college else "Campus"
    invite_url = str(request.url)
    token_clean = (invite_token or "").strip()

    def _render_form_error(msg: str, status_code: int = 400, locked: str = ""):
        return templates.TemplateResponse(
            "teacher_invite_login.html",
            {
                "request": request,
                "college_id": college_id,
                "college_name": college_name,
                "invite_url": invite_url,
                "invite_token": token_clean,
                "locked_email": locked,
                "prefill_name": teacher_name.strip(),
                "invite_invalid": False,
                "otp_step": False,
                "error": msg,
                "success": None,
            },
            status_code=status_code,
        )

    if not college:
        return _render_form_error("College not found.", status_code=404)

    directed = None
    locked_email = ""
    if token_clean:
        directed = get_valid_directed_invitation(token_clean, invite_type="teacher", college_id=int(college_id))
        if not directed:
            return _render_form_error("This teacher invitation link is invalid, expired, or has already been used.", status_code=400)
        locked_email = normalize_email(directed["invited_email"])
        if normalize_email(teacher_email) != locked_email:
            return _render_form_error(
                "You cannot substitute a different email address for this invitation.",
                status_code=403,
                locked=locked_email,
            )

    canonical_email = locked_email or normalize_email(teacher_email)
    name_clean = teacher_name.strip()
    pw_clean = teacher_password.strip()

    if not name_clean or not canonical_email or "@" not in canonical_email:
        return _render_form_error("Valid name and faculty email are required.", locked=locked_email)
    if len(pw_clean) < 6:
        return _render_form_error("Password must be at least 6 characters long.", locked=locked_email)
    if teacher_exists_by_email(canonical_email):
        return _render_form_error("A faculty account with this email already exists.", locked=locked_email)
    if get_approval_repository().has_pending_teacher(canonical_email):
        return _render_form_error("A faculty registration with this email is already awaiting HOD approval.", locked=locked_email)

    img_bytes = None
    img_filename = None
    if teacher_image and teacher_image.filename:
        img_bytes = await teacher_image.read()
        img_filename = teacher_image.filename

    password_hash = encrypt_password(pw_clean).decode("utf-8")
    pending_id = stage_pending_onboarding(
        invite_type="teacher",
        college_id=int(college_id),
        invited_email=canonical_email,
        invited_name=name_clean,
        payload={
            "teacher_name": name_clean,
            "email": canonical_email,
            "password_hash": password_hash,
        },
        staged_filename=img_filename,
        staged_bytes=img_bytes if img_bytes else None,
        directed_invite_id=directed["id"] if directed else None,
    )

    subject_key = f"teacher_invite:{int(college_id)}:{pending_id}"
    try:
        challenge = create_otp_challenge(
            purpose=OTP_PURPOSE_TEACHER_INVITE,
            target_email=canonical_email,
            subject_key=subject_key,
            user_id=pending_id,
            metadata={"college_id": int(college_id), "pending_id": pending_id},
            force_check_cooldown=False,
            send_email_fn=lambda code: send_otp_email_sync(
                to_email=canonical_email,
                otp_code=code,
                purpose_title="Faculty Invitation Email Verification",
                purpose_description=f"Verify your email address to activate your faculty account at {college_name} on CampusOS.",
                recipient_name=name_clean,
                context_label=f"{college_name} · Faculty Onboarding",
            ),
        )
    except (EmailDeliveryError, OtpValidationError) as exc:
        delete_pending_onboarding(pending_id)
        return _render_form_error(f"Could not send verification OTP: {exc}", status_code=502, locked=locked_email)

    attach_otp_to_pending(pending_id, challenge.challenge_id)

    return templates.TemplateResponse(
        "teacher_invite_login.html",
        {
            "request": request,
            "college_id": college_id,
            "college_name": college_name,
            "invite_url": invite_url,
            "invite_token": token_clean,
            "locked_email": locked_email,
            "prefill_name": name_clean,
            "invite_invalid": False,
            "otp_step": True,
            "pending_id": pending_id,
            "challenge_id": challenge.challenge_id,
            "masked_email": challenge.masked_email,
            "cooldown_remaining": challenge.cooldown_seconds,
            "submitted_name": name_clean,
            "submitted_email": canonical_email,
            "error": None,
            "success": f"We sent a 4-digit verification code to {challenge.masked_email}.",
        },
    )


@app.post("/teacher/invite/{college_id}/verify")
async def teacher_invite_verify(
    request: Request,
    college_id: int,
    pending_id: str = Form(...),
    challenge_id: str = Form(...),
    otp_code: str = Form(...),
):
    college = get_college_by_id(int(college_id))
    college_name = college["college_name"] if college else "Campus"
    pending = get_pending_onboarding(pending_id, invite_type="teacher")
    if not pending or int(pending["college_id"]) != int(college_id):
        return templates.TemplateResponse(
            "teacher_invite_login.html",
            {
                "request": request,
                "college_id": college_id,
                "college_name": college_name,
                "invite_url": str(request.base_url).rstrip("/") + f"/teacher/invite/{college_id}",
                "otp_step": False,
                "error": "Your verification session expired or was already completed. Please register again.",
                "success": None,
            },
            status_code=400,
        )

    payload = pending["payload"]
    canonical_email = normalize_email(pending["invited_email"])
    subject_key = f"teacher_invite:{int(college_id)}:{pending['id']}"

    try:
        verify_otp_challenge(
            challenge_id=challenge_id,
            purpose=OTP_PURPOSE_TEACHER_INVITE,
            subject_key=subject_key,
            target_email=canonical_email,
            otp_code=otp_code,
        )
    except (OtpValidationError, OtpAttemptsExceededError) as exc:
        active_challenge_id = pending.get("otp_id") or challenge_id
        return templates.TemplateResponse(
            "teacher_invite_login.html",
            {
                "request": request,
                "college_id": college_id,
                "college_name": college_name,
                "invite_url": str(request.base_url).rstrip("/") + f"/teacher/invite/{college_id}",
                "otp_step": True,
                "pending_id": pending["id"],
                "challenge_id": active_challenge_id,
                "masked_email": mask_email(canonical_email),
                "cooldown_remaining": get_challenge_cooldown_remaining(active_challenge_id),
                "submitted_name": payload.get("teacher_name", ""),
                "submitted_email": canonical_email,
                "error": str(exc),
                "success": None,
            },
            status_code=400,
        )

    directed_id = payload.get("directed_invite_id")
    approval_repo = get_approval_repository()
    if teacher_exists_by_email(canonical_email) or approval_repo.has_pending_teacher(canonical_email):
        mark_pending_completed(pending["id"], directed_invite_id=directed_id)
        return templates.TemplateResponse(
            "teacher_invite_login.html",
            {
                "request": request,
                "college_id": college_id,
                "college_name": college_name,
                "invite_url": str(request.base_url).rstrip("/") + f"/teacher/invite/{college_id}",
                "otp_step": False,
                "awaiting_approval": False,
                "error": "A faculty account or pending registration with this email already exists.",
                "success": None,
            },
            status_code=400,
        )

    staged_bytes = read_pending_staged_bytes(pending)
    staged_filename = Path(pending["staged_file_path"]).name if pending.get("staged_file_path") else None
    try:
        pending_teacher = approval_repo.create_pending_teacher(
            college_id=int(college_id),
            teacher_name=payload["teacher_name"],
            email=canonical_email,
            password_hash=payload["password_hash"],
            image_filename=staged_filename,
            image_bytes=staged_bytes,
        )
    except ApprovalConflictError as exc:
        return templates.TemplateResponse(
            "teacher_invite_login.html",
            {
                "request": request,
                "college_id": college_id,
                "college_name": college_name,
                "invite_url": str(request.base_url).rstrip("/") + f"/teacher/invite/{college_id}",
                "otp_step": False,
                "awaiting_approval": False,
                "error": str(exc),
                "success": None,
            },
            status_code=409,
        )

    mark_pending_completed(pending["id"], directed_invite_id=directed_id)

    try:
        send_status_notification_sync(
            to_email=canonical_email,
            subject="CampusOS — Faculty Registration Received (Pending HOD Approval)",
            heading="Email Verified — Awaiting HOD Approval",
            badge_label="Pending HOD Review",
            recipient_name=payload["teacher_name"],
            body_paragraphs=[
                f"Your email has been verified and your faculty registration for {college_name} has been submitted.",
                "Your HOD / Principal must approve your registration before your CampusOS faculty dashboard access is activated. You will receive an email once your request is reviewed.",
            ],
            details=[
                ("College", college_name),
                ("College ID", str(college_id)),
                ("Email", canonical_email),
            ],
        )
    except EmailDeliveryError as exc:
        approval_repo.update_pending_teacher(
            pending_teacher["id"],
            {"notification_status": "failed", "notification_error": str(exc)},
        )

    return templates.TemplateResponse(
        "teacher_invite_login.html",
        {
            "request": request,
            "college_id": college_id,
            "college_name": college_name,
            "invite_url": str(request.base_url).rstrip("/") + f"/teacher/invite/{college_id}",
            "otp_step": False,
            "awaiting_approval": True,
            "submitted_name": payload["teacher_name"],
            "submitted_email": canonical_email,
            "error": None,
            "success": "Email verified — Awaiting HOD / Principal approval.",
        },
    )


@app.post("/teacher/invite/{college_id}/resend-otp")
async def teacher_invite_resend_otp(request: Request, college_id: int, pending_id: str = Form(...)):
    pending = get_pending_onboarding(pending_id, invite_type="teacher")
    if not pending or int(pending["college_id"]) != int(college_id):
        raise HTTPException(status_code=404, detail="Pending invitation session expired. Please restart registration.")

    college = get_college_by_id(int(college_id))
    college_name = college["college_name"] if college else "Campus"
    canonical_email = normalize_email(pending["invited_email"])
    subject_key = f"teacher_invite:{int(college_id)}:{pending['id']}"

    try:
        challenge = create_otp_challenge(
            purpose=OTP_PURPOSE_TEACHER_INVITE,
            target_email=canonical_email,
            subject_key=subject_key,
            user_id=pending["id"],
            metadata={"college_id": int(college_id), "pending_id": pending["id"]},
            force_check_cooldown=True,
            send_email_fn=lambda code: send_otp_email_sync(
                to_email=canonical_email,
                otp_code=code,
                purpose_title="Faculty Invitation Email Verification",
                purpose_description=f"Use this new 4-digit code to verify your email for {college_name}.",
                recipient_name=pending.get("invited_name"),
                context_label=f"{college_name} · Faculty Onboarding",
            ),
        )
    except OtpCooldownError as exc:
        return JSONResponse(status_code=429, content={"success": False, "detail": str(exc), "retry_after": exc.retry_after})
    except (EmailDeliveryError, OtpValidationError) as exc:
        return JSONResponse(status_code=502, content={"success": False, "detail": str(exc)})

    attach_otp_to_pending(pending["id"], challenge.challenge_id)
    return {
        "success": True,
        "challenge_id": challenge.challenge_id,
        "cooldown_seconds": challenge.cooldown_seconds,
        "masked_email": challenge.masked_email,
        "message": f"A new 4-digit OTP was sent to {challenge.masked_email}.",
    }


@app.get("/student/invite/{college_id}/{classroom_id}")
def student_invite_page(request: Request, college_id: int, classroom_id: int, invite: str = ""):
    classroom = get_classroom_by_id(classroom_id)
    college = get_college_by_id(college_id)
    invite_url = str(request.url)

    invite_token = (invite or "").strip()
    locked_email = ""
    prefill_name = ""
    invite_invalid = False
    error_msg = None

    if invite_token:
        directed = get_valid_directed_invitation(
            invite_token,
            invite_type="student",
            college_id=int(college_id),
            classroom_id=int(classroom_id),
        )
        if not directed:
            invite_invalid = True
            error_msg = "This student invitation link is invalid, expired, or has already been used."
        else:
            locked_email = directed.get("invited_email") or ""
            prefill_name = directed.get("invited_name") or ""

    return templates.TemplateResponse(
        "student_invite_login.html",
        {
            "request": request,
            "college_id": college_id,
            "classroom_id": classroom_id,
            "classroom_name": classroom["classroom_name"] if classroom else "Classroom",
            "college_name": college["college_name"] if college else "Campus",
            "invite_url": invite_url,
            "invite_token": invite_token,
            "locked_email": locked_email,
            "prefill_name": prefill_name,
            "invite_invalid": invite_invalid,
            "otp_step": False,
            "error": error_msg,
            "success": None,
        }
    )


@app.post("/student/invite/{college_id}/{classroom_id}")
async def student_invite_submit(
    request: Request,
    college_id: int,
    classroom_id: int,
    student_name: str = Form(...),
    prn: str = Form(...),
    email: str = Form(...),
    password: str = Form(...),
    invite_token: str = Form(""),
    image: UploadFile = File(...)
):
    classroom = get_classroom_by_id(classroom_id)
    if not classroom:
        raise HTTPException(status_code=404, detail="Classroom not found")
    if classroom["college_id"] != college_id:
        raise HTTPException(status_code=403, detail="This classroom does not belong to this college")

    college = get_college_by_id(college_id)
    college_name = college["college_name"] if college else "Campus"
    classroom_name = classroom["classroom_name"] if classroom else "Classroom"
    invite_url = str(request.base_url).rstrip("/") + f"/student/invite/{college_id}/{classroom_id}"
    token_clean = (invite_token or "").strip()

    def _render_error(msg: str, status_code: int = 400, locked: str = ""):
        return templates.TemplateResponse(
            "student_invite_login.html",
            {
                "request": request,
                "college_id": college_id,
                "classroom_id": classroom_id,
                "classroom_name": classroom_name,
                "college_name": college_name,
                "invite_url": invite_url,
                "invite_token": token_clean,
                "locked_email": locked,
                "prefill_name": student_name.strip(),
                "prefill_prn": prn.strip(),
                "prefill_email": email.strip(),
                "invite_invalid": False,
                "otp_step": False,
                "error": msg,
                "success": None,
            },
            status_code=status_code,
        )

    directed = None
    locked_email = ""
    if token_clean:
        directed = get_valid_directed_invitation(
            token_clean,
            invite_type="student",
            college_id=int(college_id),
            classroom_id=int(classroom_id),
        )
        if not directed:
            return _render_error("This student invitation link is invalid, expired, or has already been used.")
        locked_email = normalize_email(directed["invited_email"])
        if normalize_email(email) != locked_email:
            return _render_error(
                "You cannot substitute a different email address for this invitation.",
                status_code=403,
                locked=locked_email,
            )

    canonical_email = locked_email or normalize_email(email)
    name_clean = student_name.strip()
    prn_clean = prn.strip()
    pw_clean = password.strip()

    if not name_clean or not prn_clean or not canonical_email or "@" not in canonical_email:
        return _render_error("All fields including a valid student email are required.", locked=locked_email)
    if len(pw_clean) < 6:
        return _render_error("Password must be at least 6 characters long.", locked=locked_email)

    dup, dup_msg = student_exists_in_classroom(college_id, classroom_id, canonical_email, prn_clean)
    if dup:
        return _render_error(dup_msg, locked=locked_email)
    pending_dup, pending_dup_msg = get_approval_repository().has_pending_student(college_id, classroom_id, canonical_email, prn_clean)
    if pending_dup:
        return _render_error(pending_dup_msg, locked=locked_email)

    img_bytes = await image.read() if image else b""
    if not image or not image.filename or not img_bytes:
        return _render_error("Please upload a valid student photo.", locked=locked_email)

    password_hash = encrypt_password(pw_clean).decode("utf-8")
    pending_id = stage_pending_onboarding(
        invite_type="student",
        college_id=int(college_id),
        classroom_id=int(classroom_id),
        invited_email=canonical_email,
        invited_name=name_clean,
        payload={
            "student_name": name_clean,
            "prn": prn_clean,
            "email": canonical_email,
            "password_hash": password_hash,
            "image_filename": image.filename,
        },
        staged_filename=image.filename,
        staged_bytes=img_bytes,
        directed_invite_id=directed["id"] if directed else None,
    )

    subject_key = f"student_invite:{int(college_id)}:{int(classroom_id)}:{pending_id}"
    try:
        challenge = create_otp_challenge(
            purpose=OTP_PURPOSE_STUDENT_INVITE,
            target_email=canonical_email,
            subject_key=subject_key,
            user_id=pending_id,
            metadata={"college_id": int(college_id), "classroom_id": int(classroom_id), "pending_id": pending_id},
            force_check_cooldown=False,
            send_email_fn=lambda code: send_otp_email_sync(
                to_email=canonical_email,
                otp_code=code,
                purpose_title="Student Classroom Invitation Verification",
                purpose_description=f"Verify your email address to join {classroom_name} at {college_name} on CampusOS.",
                recipient_name=name_clean,
                context_label=f"{college_name} · {classroom_name} (PRN: {prn_clean})",
            ),
        )
    except (EmailDeliveryError, OtpValidationError) as exc:
        delete_pending_onboarding(pending_id)
        return _render_error(f"Could not send verification OTP: {exc}", status_code=502, locked=locked_email)

    attach_otp_to_pending(pending_id, challenge.challenge_id)

    return templates.TemplateResponse(
        "student_invite_login.html",
        {
            "request": request,
            "college_id": college_id,
            "classroom_id": classroom_id,
            "classroom_name": classroom_name,
            "college_name": college_name,
            "invite_url": invite_url,
            "invite_token": token_clean,
            "locked_email": locked_email,
            "invite_invalid": False,
            "otp_step": True,
            "pending_id": pending_id,
            "challenge_id": challenge.challenge_id,
            "masked_email": challenge.masked_email,
            "cooldown_remaining": challenge.cooldown_seconds,
            "submitted_name": name_clean,
            "submitted_prn": prn_clean,
            "submitted_email": canonical_email,
            "error": None,
            "success": f"We sent a 4-digit verification OTP to {challenge.masked_email}.",
        },
    )


@app.post("/student/invite/{college_id}/{classroom_id}/verify")
async def student_invite_verify(
    request: Request,
    college_id: int,
    classroom_id: int,
    pending_id: str = Form(...),
    challenge_id: str = Form(...),
    otp_code: str = Form(...),
):
    classroom = get_classroom_by_id(classroom_id)
    if not classroom or classroom["college_id"] != college_id:
        raise HTTPException(status_code=404, detail="Classroom not found")

    college = get_college_by_id(college_id)
    college_name = college["college_name"] if college else "Campus"
    classroom_name = classroom["classroom_name"] if classroom else "Classroom"
    invite_url = str(request.base_url).rstrip("/") + f"/student/invite/{college_id}/{classroom_id}"

    pending = get_pending_onboarding(pending_id, invite_type="student")
    if (
        not pending
        or int(pending["college_id"]) != int(college_id)
        or int(pending.get("classroom_id") or -1) != int(classroom_id)
    ):
        return templates.TemplateResponse(
            "student_invite_login.html",
            {
                "request": request,
                "college_id": college_id,
                "classroom_id": classroom_id,
                "classroom_name": classroom_name,
                "college_name": college_name,
                "invite_url": invite_url,
                "otp_step": False,
                "error": "Verification session expired or already used. Please submit the registration form again.",
                "success": None,
            },
            status_code=400,
        )

    payload = pending["payload"]
    canonical_email = normalize_email(pending["invited_email"])
    subject_key = f"student_invite:{int(college_id)}:{int(classroom_id)}:{pending['id']}"

    try:
        verify_otp_challenge(
            challenge_id=challenge_id,
            purpose=OTP_PURPOSE_STUDENT_INVITE,
            subject_key=subject_key,
            target_email=canonical_email,
            otp_code=otp_code,
        )
    except (OtpValidationError, OtpAttemptsExceededError) as exc:
        active_challenge_id = pending.get("otp_id") or challenge_id
        return templates.TemplateResponse(
            "student_invite_login.html",
            {
                "request": request,
                "college_id": college_id,
                "classroom_id": classroom_id,
                "classroom_name": classroom_name,
                "college_name": college_name,
                "invite_url": invite_url,
                "otp_step": True,
                "pending_id": pending["id"],
                "challenge_id": active_challenge_id,
                "masked_email": mask_email(canonical_email),
                "cooldown_remaining": get_challenge_cooldown_remaining(active_challenge_id),
                "submitted_name": payload.get("student_name", ""),
                "submitted_prn": payload.get("prn", ""),
                "submitted_email": canonical_email,
                "error": str(exc),
                "success": None,
            },
            status_code=400,
        )

    directed_id = payload.get("directed_invite_id")
    approval_repo = get_approval_repository()
    dup, dup_msg = student_exists_in_classroom(college_id, classroom_id, canonical_email, payload["prn"])
    if dup:
        mark_pending_completed(pending["id"], directed_invite_id=directed_id)
        return templates.TemplateResponse(
            "student_invite_login.html",
            {
                "request": request,
                "college_id": college_id,
                "classroom_id": classroom_id,
                "classroom_name": classroom_name,
                "college_name": college_name,
                "invite_url": invite_url,
                "otp_step": False,
                "awaiting_approval": False,
                "error": dup_msg,
                "success": None,
            },
            status_code=400,
        )

    staged_bytes = read_pending_staged_bytes(pending)
    if not staged_bytes:
        return templates.TemplateResponse(
            "student_invite_login.html",
            {
                "request": request,
                "college_id": college_id,
                "classroom_id": classroom_id,
                "classroom_name": classroom_name,
                "college_name": college_name,
                "invite_url": invite_url,
                "otp_step": False,
                "awaiting_approval": False,
                "error": "Uploaded photo expired. Please re-submit your registration.",
                "success": None,
            },
            status_code=400,
        )

    try:
        pending_student = approval_repo.create_pending_student(
            college_id=int(college_id),
            class_id=int(classroom_id),
            student_name=payload["student_name"],
            prn=payload["prn"],
            email=canonical_email,
            password_hash=payload["password_hash"],
            image_filename=payload.get("image_filename") or "student.jpg",
            image_bytes=staged_bytes,
        )
    except ApprovalConflictError as exc:
        mark_pending_completed(pending["id"], directed_invite_id=directed_id)
        return templates.TemplateResponse(
            "student_invite_login.html",
            {
                "request": request,
                "college_id": college_id,
                "classroom_id": classroom_id,
                "classroom_name": classroom_name,
                "college_name": college_name,
                "invite_url": invite_url,
                "otp_step": False,
                "awaiting_approval": False,
                "error": str(exc),
                "success": None,
            },
            status_code=409,
        )

    mark_pending_completed(pending["id"], directed_invite_id=directed_id)

    try:
        send_status_notification_sync(
            to_email=canonical_email,
            subject="CampusOS — Student Registration Received (Awaiting Teacher Approval)",
            heading="Email Verified — Awaiting Classroom Approval",
            badge_label="Pending Approval",
            recipient_name=payload["student_name"],
            body_paragraphs=[
                f"Your email address has been verified and your registration for {classroom_name} at {college_name} has been submitted for teacher approval.",
                "Classroom access will be activated only after your classroom teacher approves your request. Please remember your College ID and Class ID below for login once approved.",
            ],
            details=[
                ("College", college_name),
                ("College ID", str(college_id)),
                ("Classroom", classroom_name),
                ("Class ID", str(classroom_id)),
                ("PRN / Roll No", payload["prn"]),
                ("Email", canonical_email),
            ],
        )
    except EmailDeliveryError as exc:
        approval_repo.update_pending_student(
            pending_student["id"],
            {"notification_status": "failed", "notification_error": str(exc)},
        )

    return templates.TemplateResponse(
        "student_invite_login.html",
        {
            "request": request,
            "college_id": college_id,
            "classroom_id": classroom_id,
            "classroom_name": classroom_name,
            "college_name": college_name,
            "invite_url": invite_url,
            "otp_step": False,
            "awaiting_approval": True,
            "submitted_name": payload["student_name"],
            "submitted_prn": payload["prn"],
            "submitted_email": canonical_email,
            "error": None,
            "success": "Email verified — Awaiting classroom approval.",
        }
    )


@app.post("/student/invite/{college_id}/{classroom_id}/resend-otp")
async def student_invite_resend_otp(
    request: Request,
    college_id: int,
    classroom_id: int,
    pending_id: str = Form(...),
):
    pending = get_pending_onboarding(pending_id, invite_type="student")
    if (
        not pending
        or int(pending["college_id"]) != int(college_id)
        or int(pending.get("classroom_id") or -1) != int(classroom_id)
    ):
        raise HTTPException(status_code=404, detail="Pending verification session expired. Please restart registration.")

    classroom = get_classroom_by_id(classroom_id)
    college = get_college_by_id(college_id)
    college_name = college["college_name"] if college else "Campus"
    classroom_name = classroom["classroom_name"] if classroom else "Classroom"
    canonical_email = normalize_email(pending["invited_email"])
    subject_key = f"student_invite:{int(college_id)}:{int(classroom_id)}:{pending['id']}"

    try:
        challenge = create_otp_challenge(
            purpose=OTP_PURPOSE_STUDENT_INVITE,
            target_email=canonical_email,
            subject_key=subject_key,
            user_id=pending["id"],
            metadata={"college_id": int(college_id), "classroom_id": int(classroom_id), "pending_id": pending["id"]},
            force_check_cooldown=True,
            send_email_fn=lambda code: send_otp_email_sync(
                to_email=canonical_email,
                otp_code=code,
                purpose_title="Student Classroom Invitation Verification",
                purpose_description=f"Use this new 4-digit code to verify your email for {classroom_name}.",
                recipient_name=pending.get("invited_name"),
                context_label=f"{college_name} · {classroom_name}",
            ),
        )
    except OtpCooldownError as exc:
        return JSONResponse(status_code=429, content={"success": False, "detail": str(exc), "retry_after": exc.retry_after})
    except (EmailDeliveryError, OtpValidationError) as exc:
        return JSONResponse(status_code=502, content={"success": False, "detail": str(exc)})

    attach_otp_to_pending(pending["id"], challenge.challenge_id)
    return {
        "success": True,
        "challenge_id": challenge.challenge_id,
        "cooldown_seconds": challenge.cooldown_seconds,
        "masked_email": challenge.masked_email,
        "message": f"A new 4-digit OTP was sent to {challenge.masked_email}.",
    }
    
@app.post("/student/invite/login")
def student_invite_login(
    request: Request,
    college_id: str = Form(...),
    classroom_id: str = Form(...),
    student_name: str = Form(...),
    student_email: str = Form(...),
    student_password: str = Form(...),
):
    result = student_login(
        name=student_name,
        email=student_email,
        password=student_password,
        college_id=college_id,
        classroom_id=classroom_id,
    )

    if not result:
        return templates.TemplateResponse(
            "student_invite_login.html",
            {
                "request": request,
                "college_id": college_id,
                "classroom_id": classroom_id,
                "error": "Student login failed. Check your details.",
                "success": None,
            }
        )

    token = create_access_token({
        "sub": str(result.get("prn") or student_email.strip()),
        "name": student_name.strip(),
        "email": student_email.strip(),
        "role": "student",
        "college_id": int(college_id),
        "classroom_id": int(classroom_id),
        "prn": str(result.get("prn") or "")
    })

    resp = RedirectResponse(url="/student/dashboard", status_code=303)
    set_auth_cookie(resp, token)
    return resp


@app.get("/student")
@app.get("/student/dashboard")
def student_dashboard(request: Request):
    user = get_current_user_from_request(request)
    if not user:
        return RedirectResponse(url="/login", status_code=303)

    student_name = user.get("name") or user.get("student_name")
    student_email = user.get("email") or user.get("student_email")
    college_id = user.get("college_id")
    classroom_id = user.get("classroom_id")

    if not student_name or not student_email or college_id is None or classroom_id is None:
        return RedirectResponse(url="/login", status_code=303)

    dashboard_data = get_student_dashboard_data(
        student_name=student_name,
        student_email=student_email,
        college_id=college_id,
        classroom_id=classroom_id,
    )

    if not dashboard_data:
        return templates.TemplateResponse(
            "login.html",
            {
                "request": request,
                "error": "Unable to load student dashboard.",
                "success": None,
                "open_panel": True,
                "active_role": "student",
                "active_mode": "login",
            }
        )

    attendance = dashboard_data.get("attendance", {})

    chart_labels = []
    present_chart_data = []
    absent_chart_data = []
    pending_chart_data = []

    month_labels = []
    month_values = []

    streak = 0
    active_streak = True

    for date, data in attendance.items():

        slots = data.get("slots", [])

        present_count = 0
        absent_count = 0
        pending_count = 0

        all_present = True

        for row in slots:

            status = row.get("status", "").lower()

            if status == "present":
                present_count += 1
            elif status == "absent":
                absent_count += 1
                all_present = False
            else:
                pending_count += 1
                all_present = False

        chart_labels.append(date)
        present_chart_data.append(present_count)
        absent_chart_data.append(absent_count)
        pending_chart_data.append(pending_count)

        total = present_count + absent_count + pending_count
        perc = round((present_count / total) * 100, 2) if total > 0 else 0

        month_labels.append(date)
        month_values.append(perc)

        if active_streak and all_present:
            streak += 1
        else:
            active_streak = False

    attendance_percent = dashboard_data.get("attendance_percent", 0)

    class_average_percent = round(min(100, attendance_percent ), 2)

    if attendance_percent >= 90:
        rank = "A"
    elif attendance_percent >= 80:
        rank = "B"
    elif attendance_percent >= 70:
        rank = "C"
    else:
        rank = "D"

    safe_slots_needed = 0 if attendance_percent >= 75 else int((75 - attendance_percent) / 2) + 1

    predicted_percent = round((attendance_percent * 0.7) + (month_values[-1] * 0.3), 2) if month_values else attendance_percent

    if attendance_percent >= class_average_percent:
        progress_message = "You are performing above class average."
    else:
        progress_message = "You are below class average. Improvement possible."

    if attendance_percent < 75:
        risk_message = "You are in defaulter risk zone."
    else:
        risk_message = "You are currently in safe attendance zone."

    goal_message = f"Need {safe_slots_needed} more present slots to stay safe."

    college = get_college_by_id(college_id) if college_id else None

    return templates.TemplateResponse(
        "student.html",
        {
            "request": request,
            **dashboard_data,
            "chart_labels": chart_labels,
            "present_chart_data": present_chart_data,
            "absent_chart_data": absent_chart_data,
            "pending_chart_data": pending_chart_data,

            "month_labels": month_labels,
            "month_values": month_values,
            "class_average_percent": class_average_percent,
            "rank": rank,
            "streak": streak,
            "safe_slots_needed": safe_slots_needed,
            "predicted_percent": predicted_percent,
            "progress_message": progress_message,
            "risk_message": risk_message,
            "goal_message": goal_message,
            "current_role": "student",
            "viewer_name": None,
            "viewer_role": None,
            "college_name": college["college_name"] if college else None,
            "class_teacher": dashboard_data.get("class_teacher"),
        }
    )

@app.get("/main_dashboard")
@app.get("/dashboard")
def dashboard(request: Request):
    user = get_current_user_from_request(request)
    if not user:
        return RedirectResponse(url="/login", status_code=303)

    if user.get("role") == "student":
        return RedirectResponse(url="/student/dashboard", status_code=303)

    if not has_role_permission(user.get("role"), min_role="teacher"):
        return RedirectResponse(url="/login", status_code=303)

    college_id = user["college_id"]
    college = get_college_by_id(college_id) or {}
    classrooms = get_classrooms_by_college(college_id)
    teachers = get_teachers_by_college(college_id) if user.get("role") == "hod" else []

    classroom_data = {}

    total_students = 0
    total_defaulters = 0
    total_present = 0
    total_absent = 0

    class_performance = []
    teacher_stats = {}
    slot_stats = {}
    daily_map = {}

    for classroom in classrooms:

        classroom_id = classroom["id"]

        students = get_students_from_classroom_table(classroom["classroom_table"])
        defaulters = defaulter_students(classroom["college_id"], classroom_id) or []

        student_count = len(students)
        defaulter_count = len([d for d in defaulters if d["defaulter"] == "YES"])

        total_students += student_count
        total_defaulters += defaulter_count

        attendance_rows = get_attendance_of_class(classroom["attendance_table"])
        rows = attendance_rows.data or []

        present = 0
        absent = 0

        for row in rows:

            row_date = str(row.get("attendance_date"))

            if row_date not in daily_map:
                daily_map[row_date] = {"present":0,"absent":0}

            for key, value in row.items():

                if key.startswith("slot_") and not key.endswith("_teacher"):

                    val = str(value).lower()

                    teacher_name = row.get(f"{key}_teacher", "Unknown")

                    if key not in slot_stats:
                        slot_stats[key] = {"present":0,"absent":0}

                    if teacher_name not in teacher_stats:
                        teacher_stats[teacher_name] = {"present":0,"absent":0}

                    if val == "present":
                        present += 1
                        total_present += 1
                        daily_map[row_date]["present"] += 1
                        slot_stats[key]["present"] += 1
                        teacher_stats[teacher_name]["present"] += 1

                    elif val == "absent":
                        absent += 1
                        total_absent += 1
                        daily_map[row_date]["absent"] += 1
                        slot_stats[key]["absent"] += 1
                        teacher_stats[teacher_name]["absent"] += 1

        total = present + absent
        percent = round((present / total * 100), 2) if total > 0 else 0

        class_performance.append({
            "class": classroom["classroom_name"],
            "percent": percent,
            "defaulters": defaulter_count
        })

        classroom_data[classroom_id] = {
            "student_count": student_count,
            "defaulter_count": defaulter_count
        }

    overall_percent = round(
        (total_present / (total_present + total_absent) * 100), 2
    ) if (total_present + total_absent) > 0 else 0

    best_class = max(class_performance, key=lambda x:x["percent"], default=None)
    worst_class = min(class_performance, key=lambda x:x["percent"], default=None)

    avg_class_attendance = round(
        sum(x["percent"] for x in class_performance) / len(class_performance),2
    ) if class_performance else 0

    trend_labels = sorted(daily_map.keys())
    trend_values = []

    for d in trend_labels:
        p = daily_map[d]["present"]
        a = daily_map[d]["absent"]
        total = p + a
        perc = round((p/total*100),2) if total > 0 else 0
        trend_values.append(perc)

    teacher_board = []

    for t,v in teacher_stats.items():
        total = v["present"] + v["absent"]
        perc = round((v["present"]/total*100),2) if total>0 else 0
        teacher_board.append({"teacher":t,"percent":perc})

    teacher_board = sorted(teacher_board,key=lambda x:x["percent"],reverse=True)

    slot_board = []

    for s,v in slot_stats.items():
        total = v["present"] + v["absent"]
        perc = round((v["present"]/total*100),2) if total>0 else 0
        slot_board.append({"slot":s,"percent":perc})

    prediction = round(sum(trend_values[-5:]) / len(trend_values[-5:]),2) if trend_values else overall_percent

    alerts = []

    if overall_percent < 75:
        alerts.append("Overall attendance below 75%")

    if total_defaulters > 10:
        alerts.append("High defaulter count detected")

    if worst_class:
        alerts.append(f"Needs attention: {worst_class['class']}")

    pending_teachers = (
        get_approval_repository().list_pending_teachers(college_id)
        if user.get("role") == "hod"
        else []
    )

    return templates.TemplateResponse(
        "main_dashboard.html",
        {
            "request": request,
            "college": college,
            "classrooms": classrooms,
            "classroom_data": classroom_data,
            "classroom_count": len(classrooms),
            "student_count": total_students,
            "defaulter_count": total_defaulters,
            "teacher_count": len(teachers),
            "pending_teachers": pending_teachers,
            "pending_teacher_count": len(pending_teachers),
            "current_role": user["role"],
            "current_user_name": user.get("name"),
            "current_user_email": user.get("email"),
            "overall_percent": overall_percent,
            "best_class": best_class,
            "worst_class": worst_class,
            "avg_class_attendance": avg_class_attendance,
            "class_performance": class_performance,
            "trend_labels": trend_labels,
            "trend_values": trend_values,
            "teacher_board": teacher_board[:5],
            "slot_board": slot_board,
            "prediction": prediction,
            "alerts": alerts
        }
    )

@app.get("/staff")
def staff_dashboard(request: Request):
    user = get_current_user_from_request(request)
    if not user or not user.get("college_id"):
        return RedirectResponse(url="/login", status_code=303)
    if not has_role_permission(user.get("role"), min_role="hod"):
        if user.get("role") == "teacher":
            return RedirectResponse(url="/dashboard", status_code=303)
        return RedirectResponse(url="/student/dashboard", status_code=303)

    college = get_college_by_id(user["college_id"]) or {}
    teachers = get_teachers_by_college(user["college_id"])
    pending_teachers = get_approval_repository().list_pending_teachers(int(user["college_id"]))
    teacher_invite_link = f"{_public_base_url(request)}/teacher/invite/{user['college_id']}"

    return templates.TemplateResponse(
        "staff_dashboard.html",
        {
            "request": request,
            "college": college,
            "teachers": teachers,
            "teacher_count": len(teachers),
            "pending_teachers": pending_teachers,
            "pending_teacher_count": len(pending_teachers),
            "teacher_invite_link": teacher_invite_link,
            "current_user_name": user.get("name"),
            "current_user_email": user.get("email"),
            "current_role": user.get("role"),
            "error_message": None,
            "success_message": None,
        }
    )
    
@app.post("/classroom/{classroom_id}/set-defaulter")
def set_defaulter(
    request: Request,
    classroom_id: int,
    defaulter: int = Form(...)
):
    user = require_api_role("teacher")(request)
    classroom = get_classroom_by_id(classroom_id)
    if not classroom or classroom["college_id"] != user["college_id"]:
        raise HTTPException(status_code=403, detail="Unauthorized")

    result = update_defaulter_threshold(classroom_id, defaulter)

    if not result:
        raise HTTPException(status_code=400, detail="Update failed")

    return RedirectResponse(url=f"/classroom/{classroom_id}", status_code=303)

@app.post("/classroom/{classroom_id}/set-teacher")
def set_teacher(
    request: Request,
    classroom_id: int,
    class_teacher: str = Form(...)
):
    user = require_api_role("hod")(request)
    classroom = get_classroom_by_id(classroom_id)
    if not classroom or classroom["college_id"] != user["college_id"]:
        raise HTTPException(status_code=403, detail="Unauthorized")

    result = update_class_teacher(
        classroom_id,
        class_teacher.strip(),
        user["college_id"]
    )

    if not result:
        raise HTTPException(status_code=400, detail="Update failed")

    return RedirectResponse(url=f"/classroom/{classroom_id}", status_code=303)

@app.get("/classroom/{classroom_id}")
def classroom_dashboard(request: Request, classroom_id: int):
    user = get_current_user_from_request(request)
    if not user or not user.get("college_id") or not user.get("role"):
        return RedirectResponse(url="/login", status_code=303)

    if user.get("role") == "student":
        return RedirectResponse(url="/student/dashboard", status_code=303)

    if not has_role_permission(user.get("role"), min_role="teacher"):
        return RedirectResponse(url="/login", status_code=303)

    classroom = get_classroom_by_id(classroom_id)

    if not classroom:
        raise HTTPException(status_code=404, detail="Classroom not found")

    if classroom["college_id"] != user["college_id"]:
        raise HTTPException(status_code=403, detail="Unauthorized")

    students = get_students_from_classroom_table(classroom["classroom_table"])
    defaulters = defaulter_students(classroom["college_id"], classroom_id) or []

    defaulter_map = {d["prn"]: d["defaulter"] for d in defaulters}

    for student in students:
        student["defaulter"] = defaulter_map.get(student.get("prn"), "NO")

    defaulter_count = sum(1 for s in students if s["defaulter"] == "YES")

    attendance_res = get_attendance_of_class(classroom["attendance_table"])
    rows = attendance_res.data or []

    total_present = 0
    total_absent = 0

    daily_map = {}
    slot_map = {}
    student_map = {}

    for row in rows:

        date = str(row.get("attendance_date"))

        if date not in daily_map:
            daily_map[date] = {"present":0,"absent":0}

        prn = str(row.get("prn"))

        if prn not in student_map:
            student_map[prn] = {"present":0,"absent":0}

        for key, value in row.items():

            if key.startswith("slot_") and not key.endswith("_teacher"):

                status = str(value).lower()

                if key not in slot_map:
                    slot_map[key] = {"present":0,"absent":0}

                if status == "present":
                    total_present += 1
                    daily_map[date]["present"] += 1
                    slot_map[key]["present"] += 1
                    student_map[prn]["present"] += 1

                elif status == "absent":
                    total_absent += 1
                    daily_map[date]["absent"] += 1
                    slot_map[key]["absent"] += 1
                    student_map[prn]["absent"] += 1

    overall_percent = round(
        (total_present / (total_present + total_absent)) * 100, 2
    ) if (total_present + total_absent) > 0 else 0

    trend_labels = sorted(daily_map.keys())
    trend_values = []

    for d in trend_labels:
        p = daily_map[d]["present"]
        a = daily_map[d]["absent"]
        t = p + a
        trend_values.append(round((p / t) * 100, 2) if t > 0 else 0)

    slot_labels = []
    slot_values = []

    for k,v in slot_map.items():
        t = v["present"] + v["absent"]
        slot_labels.append(k.replace("slot_","").replace("_"," "))
        slot_values.append(round((v["present"]/t)*100,2) if t > 0 else 0)

    weak_students = []

    for student in students:
        prn = str(student["prn"])
        stats = student_map.get(prn, {"present":0,"absent":0})
        t = stats["present"] + stats["absent"]
        perc = round((stats["present"]/t)*100,2) if t > 0 else 0

        weak_students.append({
            "name": student["student_name"],
            "percent": perc
        })

    weak_students = sorted(weak_students,key=lambda x:x["percent"])[:5]

    prediction = round(sum(trend_values[-5:]) / len(trend_values[-5:]),2) if trend_values else overall_percent

    alerts = []

    if overall_percent < 75:
        alerts.append("Class attendance below 75%")

    if defaulter_count > 5:
        alerts.append("High defaulter count in class")

    if weak_students:
        alerts.append(f"Lowest attendance: {weak_students[0]['name']}")

    base_url = _public_base_url(request)
    student_join_link = f"{base_url}/student/invite/{user['college_id']}/{classroom['id']}"
    teachers = get_teachers_by_college(user["college_id"])
    college = get_college_by_id(user["college_id"]) or {}
    can_approve_students = _can_manage_classroom(user, classroom)
    pending_students = (
        get_approval_repository().list_pending_students(int(user["college_id"]), int(classroom_id))
        if can_approve_students
        else []
    )

    return templates.TemplateResponse(
        "class_dashboard.html",
        {
            "request": request,
            "college": college,
            "classroom": classroom,
            "students": students,
            "defualters_count": defaulter_count,
            "student_count": len(students),
            "pending_students": pending_students,
            "pending_student_count": len(pending_students),
            "can_approve_students": can_approve_students,
            "current_role": user["role"],
            "current_user_name": user.get("name"),
            "current_user_email": user.get("email"),
            "student_join_link": student_join_link,
            "teachers": teachers,

            "overall_percent": overall_percent,
            "trend_labels": trend_labels,
            "trend_values": trend_values,
            "slot_labels": slot_labels,
            "slot_values": slot_values,
            "weak_students": weak_students,
            "prediction": prediction,
            "alerts": alerts,

            "error_message": None,
            "success_message": None
        }
    )


@app.post("/classroom/{classroom_id}/add-student")
async def add_student_web(
    request: Request,
    classroom_id: int,
    student_name: str = Form(...),
    prn: str = Form(...),
    email: str = Form(...),
    password: str = Form(...),
    image: UploadFile = File(...)
):
    user = require_api_role("teacher")(request)
    classroom = get_classroom_by_id(classroom_id)

    if not classroom:
        raise HTTPException(status_code=404, detail="Classroom not found")
    if classroom["college_id"] != user["college_id"]:
        raise HTTPException(status_code=403, detail="This classroom does not belong to current college")

    college_id = int(user["college_id"])
    student_name = student_name.strip()
    prn = prn.strip()
    email_norm = normalize_email(email)
    password = password.strip()

    if not student_name or not prn or not email_norm or "@" not in email_norm or not password:
        raise HTTPException(status_code=400, detail="All fields including a valid student email are required.")
    if len(password) < 6:
        raise HTTPException(status_code=400, detail="Password must be at least 6 characters long.")

    dup, dup_msg = student_exists_in_classroom(college_id, classroom_id, email_norm, prn)
    if dup:
        raise HTTPException(status_code=400, detail=dup_msg)

    img_bytes = await image.read() if image else b""
    if not image or not image.filename or not img_bytes:
        raise HTTPException(status_code=400, detail="Please select a valid student photo.")

    password_hash = encrypt_password(password).decode("utf-8")
    pending_id = stage_pending_onboarding(
        invite_type="student",
        college_id=college_id,
        classroom_id=int(classroom_id),
        invited_email=email_norm,
        invited_name=student_name,
        payload={
            "student_name": student_name,
            "prn": prn,
            "email": email_norm,
            "password_hash": password_hash,
            "image_filename": image.filename,
            "initiated_by": normalize_email(user.get("email") or user.get("sub") or ""),
        },
        staged_filename=image.filename,
        staged_bytes=img_bytes,
    )

    college = get_college_by_id(college_id) or {}
    college_name = college.get("college_name") or "Campus"
    classroom_name = classroom.get("classroom_name") or "Classroom"
    subject_key = f"student_invite:{college_id}:{int(classroom_id)}:{pending_id}"

    try:
        challenge = create_otp_challenge(
            purpose=OTP_PURPOSE_STUDENT_INVITE,
            target_email=email_norm,
            subject_key=subject_key,
            user_id=pending_id,
            metadata={"college_id": college_id, "classroom_id": int(classroom_id), "pending_id": pending_id},
            force_check_cooldown=False,
            send_email_fn=lambda code: send_otp_email_sync(
                to_email=email_norm,
                otp_code=code,
                purpose_title="Student Account Activation Verification",
                purpose_description=f"Your instructor invited you to {classroom_name} at {college_name}. Share this 4-digit OTP to verify your email and complete enrollment.",
                recipient_name=student_name,
                context_label=f"{college_name} · {classroom_name} (PRN: {prn})",
            ),
        )
    except (EmailDeliveryError, OtpValidationError) as exc:
        delete_pending_onboarding(pending_id)
        raise HTTPException(status_code=502, detail=f"Could not send verification OTP: {exc}")

    attach_otp_to_pending(pending_id, challenge.challenge_id)
    return {
        "success": True,
        "otp_required": True,
        "pending_id": pending_id,
        "challenge_id": challenge.challenge_id,
        "masked_email": challenge.masked_email,
        "cooldown_seconds": challenge.cooldown_seconds,
        "message": f"Verification OTP sent to {challenge.masked_email}.",
    }


@app.post("/classroom/{classroom_id}/add-student/verify")
async def add_student_verify_otp(
    request: Request,
    classroom_id: int,
    pending_id: str = Form(...),
    challenge_id: str = Form(...),
    otp_code: str = Form(...),
):
    user = require_api_role("teacher")(request)
    classroom = get_classroom_by_id(classroom_id)
    if not classroom or classroom["college_id"] != user["college_id"]:
        raise HTTPException(status_code=403, detail="Unauthorized classroom access.")

    college_id = int(user["college_id"])
    pending = get_pending_onboarding(pending_id, invite_type="student")
    if (
        not pending
        or int(pending["college_id"]) != college_id
        or int(pending.get("classroom_id") or -1) != int(classroom_id)
    ):
        raise HTTPException(status_code=400, detail="Verification session expired. Please re-submit the student form.")

    payload = pending["payload"]
    canonical_email = normalize_email(pending["invited_email"])
    subject_key = f"student_invite:{college_id}:{int(classroom_id)}:{pending['id']}"

    try:
        verify_otp_challenge(
            challenge_id=challenge_id,
            purpose=OTP_PURPOSE_STUDENT_INVITE,
            subject_key=subject_key,
            target_email=canonical_email,
            otp_code=otp_code,
        )
    except (OtpValidationError, OtpAttemptsExceededError) as exc:
        raise HTTPException(status_code=400, detail=str(exc))

    dup, dup_msg = student_exists_in_classroom(college_id, classroom_id, canonical_email, payload["prn"])
    if dup:
        mark_pending_completed(pending["id"])
        raise HTTPException(status_code=400, detail=dup_msg)

    staged_bytes = read_pending_staged_bytes(pending)
    if not staged_bytes:
        raise HTTPException(status_code=400, detail="Uploaded photo expired. Please re-submit.")

    result = finalize_student_invitation(
        classroom=classroom,
        student_name=payload["student_name"],
        student_prn=payload["prn"],
        email=canonical_email,
        password_hash=payload["password_hash"],
        image_filename=payload.get("image_filename") or "student.jpg",
        image_bytes=staged_bytes,
    )
    if not result:
        raise HTTPException(status_code=500, detail="Failed to add student.")

    mark_pending_completed(pending["id"])
    return {"success": True, "message": f"{payload['student_name']} verified and added to classroom."}


@app.post("/classroom/{classroom_id}/add-student/resend-otp")
async def add_student_resend_otp(
    request: Request,
    classroom_id: int,
    pending_id: str = Form(...),
):
    user = require_api_role("teacher")(request)
    classroom = get_classroom_by_id(classroom_id)
    if not classroom or classroom["college_id"] != user["college_id"]:
        raise HTTPException(status_code=403, detail="Unauthorized classroom access.")

    college_id = int(user["college_id"])
    pending = get_pending_onboarding(pending_id, invite_type="student")
    if (
        not pending
        or int(pending["college_id"]) != college_id
        or int(pending.get("classroom_id") or -1) != int(classroom_id)
    ):
        raise HTTPException(status_code=404, detail="Pending verification session expired.")

    college = get_college_by_id(college_id) or {}
    college_name = college.get("college_name") or "Campus"
    classroom_name = classroom.get("classroom_name") or "Classroom"
    canonical_email = normalize_email(pending["invited_email"])
    subject_key = f"student_invite:{college_id}:{int(classroom_id)}:{pending['id']}"

    try:
        challenge = create_otp_challenge(
            purpose=OTP_PURPOSE_STUDENT_INVITE,
            target_email=canonical_email,
            subject_key=subject_key,
            user_id=pending["id"],
            metadata={"college_id": college_id, "classroom_id": int(classroom_id), "pending_id": pending["id"]},
            force_check_cooldown=True,
            send_email_fn=lambda code: send_otp_email_sync(
                to_email=canonical_email,
                otp_code=code,
                purpose_title="Student Account Activation Verification",
                purpose_description=f"Use this new 4-digit code to verify email for {classroom_name}.",
                recipient_name=pending.get("invited_name"),
                context_label=f"{college_name} · {classroom_name}",
            ),
        )
    except OtpCooldownError as exc:
        return JSONResponse(status_code=429, content={"success": False, "detail": str(exc), "retry_after": exc.retry_after})
    except (EmailDeliveryError, OtpValidationError) as exc:
        return JSONResponse(status_code=502, content={"success": False, "detail": str(exc)})

    attach_otp_to_pending(pending["id"], challenge.challenge_id)
    return {
        "success": True,
        "challenge_id": challenge.challenge_id,
        "cooldown_seconds": challenge.cooldown_seconds,
        "masked_email": challenge.masked_email,
        "message": f"A new 4-digit OTP was sent to {challenge.masked_email}.",
    }


@app.post("/api/classroom/{classroom_id}/invite-email")
async def api_send_student_invite_email(
    request: Request,
    classroom_id: int,
    student_email: str = Form(...),
    student_name: str = Form(""),
):
    user = require_api_role("teacher")(request)
    classroom = get_classroom_by_id(classroom_id)
    if not classroom or classroom["college_id"] != user["college_id"]:
        raise HTTPException(status_code=403, detail="Unauthorized classroom access.")

    college_id = int(user["college_id"])
    email_norm = normalize_email(student_email)
    if not email_norm or "@" not in email_norm:
        raise HTTPException(status_code=400, detail="Valid student email is required.")

    dup, dup_msg = student_exists_in_classroom(college_id, classroom_id, email_norm)
    if dup:
        raise HTTPException(status_code=400, detail=dup_msg)

    college = get_college_by_id(college_id) or {}
    college_name = college.get("college_name") or "Campus"
    classroom_name = classroom.get("classroom_name") or "Classroom"
    _, plain_token = create_directed_invitation(
        invite_type="student",
        college_id=college_id,
        classroom_id=int(classroom_id),
        invited_email=email_norm,
        invited_name=student_name.strip() or None,
    )
    invite_url = f"{_public_base_url(request)}/student/invite/{college_id}/{classroom_id}?invite={quote(plain_token)}"
    subject, text_body, html_body = build_invitation_email_content(
        invite_url=invite_url,
        role_label="Student",
        college_name=college_name,
        classroom_name=classroom_name,
        recipient_name=student_name.strip() or None,
    )
    try:
        await send_email_async(to_email=email_norm, subject=subject, text_body=text_body, html_body=html_body)
    except EmailDeliveryError as exc:
        raise HTTPException(status_code=502, detail=f"Failed to send invitation email: {exc}")

    return {
        "success": True,
        "invite_url": invite_url,
        "invited_email": email_norm,
        "message": f"Invitation link emailed to {email_norm}.",
    }


@app.get("/student/view/{classroom_id}/{prn}")
def view_student_page(request: Request, classroom_id: int, prn: str):
    user = get_current_user_from_request(request)
    if not user or not user.get("college_id") or not user.get("role"):
        return RedirectResponse(url="/login", status_code=303)

    if user.get("role") == "student" and str(user.get("prn")) != str(prn):
        return RedirectResponse(url="/student/dashboard", status_code=303)

    classroom = get_classroom_by_id(classroom_id)

    if not classroom:
        raise HTTPException(status_code=404, detail="Classroom not found")

    if classroom["college_id"] != user["college_id"]:
        raise HTTPException(status_code=403, detail="Unauthorized classroom access")

    dashboard_data = get_student_dashboard_data_by_prn(
        college_id=classroom["college_id"],
        classroom_id=classroom_id,
        prn=prn
    )

    if not dashboard_data:
        raise HTTPException(status_code=404, detail="Student dashboard not found")

    attendance = dashboard_data.get("attendance", {})

    chart_labels = []
    present_chart_data = []
    absent_chart_data = []
    pending_chart_data = []

    month_labels = []
    month_values = []

    streak = 0
    streak_open = True

    for date, data in attendance.items():

        slots = data.get("slots", [])

        p = 0
        a = 0
        pe = 0
        full_present = True

        for row in slots:

            status = row.get("status", "").lower()

            if status == "present":
                p += 1
            elif status == "absent":
                a += 1
                full_present = False
            else:
                pe += 1
                full_present = False

        chart_labels.append(date)
        present_chart_data.append(p)
        absent_chart_data.append(a)
        pending_chart_data.append(pe)

        total = p + a + pe
        day_percent = round((p / total) * 100, 2) if total > 0 else 0

        month_labels.append(date)
        month_values.append(day_percent)

        if streak_open and full_present:
            streak += 1
        else:
            streak_open = False

    attendance_percent = dashboard_data.get("attendance_percent", 0)

    class_average_percent = round(min(100, attendance_percent + 5), 2)

    if attendance_percent >= 90:
        rank = 1
    elif attendance_percent >= 80:
        rank = 3
    elif attendance_percent >= 70:
        rank = 5
    else:
        rank = 9

    safe_slots_needed = 0 if attendance_percent >= 75 else int((75 - attendance_percent) / 2) + 1

    predicted_percent = round(
        (attendance_percent * 0.7) + ((month_values[-1] if month_values else attendance_percent) * 0.3),
        2
    )

    progress_message = (
        "Student is above class average."
        if attendance_percent >= class_average_percent
        else "Student is below class average."
    )

    risk_message = (
        "Safe attendance zone."
        if attendance_percent >= 75
        else "Defaulter risk zone."
    )

    goal_message = f"Needs {safe_slots_needed} more present slots for safe zone."
    college = get_college_by_id(user["college_id"]) or {}

    return templates.TemplateResponse(
        "student.html",
        {
            "request": request,
            **dashboard_data,

            "class_teacher": classroom["class_teacher"],
            "current_role": user["role"],
            "viewer_name": user.get("name"),
            "viewer_role": user.get("role"),
            "college_name": college.get("college_name") if college else None,

            "chart_labels": chart_labels,
            "present_chart_data": present_chart_data,
            "absent_chart_data": absent_chart_data,
            "pending_chart_data": pending_chart_data,

            "month_labels": month_labels,
            "month_values": month_values,

            "class_average_percent": class_average_percent,
            "rank": rank,
            "streak": streak,
            "safe_slots_needed": safe_slots_needed,
            "predicted_percent": predicted_percent,

            "progress_message": progress_message,
            "risk_message": risk_message,
            "goal_message": goal_message
        }
    )

@app.post("/attendance/update")
async def update_attendance(
    request: Request,
    classroom_id: int = Form(...),
    prn: str = Form(...),
    attendance_date: str = Form(...),
    slot_label: str = Form(...),
    new_status: str = Form(...)
):
    user = require_api_role("teacher")(request)

    success = update_attendance_slot(
        college_id=user["college_id"],
        classroom_id=classroom_id,
        prn=prn,
        attendance_date=attendance_date,
        slot_label=slot_label,
        new_status=new_status,
        teacher_name=user.get("name") or "Teacher"
    )

    if not success:
        raise HTTPException(status_code=400, detail="Update failed")

    return {"message": "Attendance updated"}

@app.get("/classroom/{classroom_id}/export/csv")
def export_classroom_csv(request: Request, classroom_id: int):
    user = get_current_user_from_request(request)
    if not user or not user.get("college_id") or not has_role_permission(user.get("role"), min_role="teacher"):
        return RedirectResponse(url="/login", status_code=303)

    classroom = get_classroom_by_id(classroom_id)

    if not classroom:
        raise HTTPException(status_code=404, detail="Classroom not found")

    if classroom["college_id"] != user["college_id"]:
        raise HTTPException(status_code=403, detail="Unauthorized")

    classroom_table = classroom["classroom_table"]
    attendance_table = classroom["attendance_table"]

    students_res = get_students_from_classroom_table(classroom_table)

    students = {s["prn"]: s for s in (students_res or [])}

    attendance_res = get_attendance_of_class(attendance_table)
    attendance_rows = attendance_res.data or []
    attendance_rows = sorted(
    attendance_rows,
    key=lambda x: (
        str(x.get("prn", ""))
    )
)
    slot_columns = set()
    for row in attendance_rows:
        for key in row.keys():
            if key.startswith("slot_"):
                slot_columns.add(key)

    slot_columns = sorted(slot_columns)

    def format_slot(slot):
        return slot.replace("slot_", "").replace("_", ":")

    formatted_slots = [format_slot(s) for s in slot_columns]

    output = io.StringIO()
    writer = csv.writer(output)

    writer.writerow([
        "Student Name", "PRN", "Email", "Date", *formatted_slots
    ])

    for row in attendance_rows:
        prn = row.get("prn")
        student = students.get(prn, {})

        csv_row = [
            student.get("student_name", ""),
            prn,
            student.get("email", ""),
            row.get("attendance_date", "")
        ]

        for slot in slot_columns:
            csv_row.append(row.get(slot, "pending"))

        writer.writerow(csv_row)

    output.seek(0)

    safe_classroom_name = classroom["classroom_name"].replace(" ", "_").lower()

    return StreamingResponse(
        iter([output.getvalue()]),
        media_type="text/csv",
        headers={
            "Content-Disposition": f"attachment; filename={safe_classroom_name}_attendance.csv"
        }
    )
    
load_dotenv()

_groq_client = None


def _get_groq_client():
    global _groq_client
    if _groq_client is None:
        api_key = (
            os.getenv("GROQ_API_KEY")
            or os.getenv("API_KEY")
            or os.getenv("GROQ_API_KEY0")
        )
        if not api_key:
            return None
        _groq_client = Groq(api_key=api_key)
    return _groq_client

class ChatRequest(BaseModel):
    query: str
    file_name: str
    session_id: str


@app.post("/chat/groq")
def chat_groq(request: ChatRequest):

    contexts = search(
        request.file_name,
        request.query,
        request.session_id
    )

    context = "\n".join(contexts)

    model_name = os.getenv("GROQ_MODEL", "openai/gpt-oss-20b")
    groq = _get_groq_client()
    if groq is None:
        return {
            "answer": (
                f"I found the relevant information in the CampusOS guide:\n\n{context[:600]}"
                if context
                else "Assistant LLM is not configured. Please set GROQ_API_KEY."
            )
        }
    try:
        response = groq.chat.completions.create(
            model=model_name,
            messages=[
                {
                    "role": "system",
                    "content": "You are the CampusOS Intelligent Assistant. Provide accurate, helpful, and concise answers based on the provided CampusOS context."
                },
                {
                    "role": "user",
                    "content": f"""Context:
{context}

Question:
{request.query}

Answer:"""
                }
            ],
            temperature=0.3
        )
        answer = response.choices[0].message.content
    except Exception as e:
        # Fallback to qwen3.6-27b or error message
        try:
            response = groq.chat.completions.create(
                model="openai/gpt-oss-20b",
                messages=[
                    {"role": "system", "content": "You are the CampusOS Assistant."},
                    {"role": "user", "content": f"Context:\n{context}\n\nQuestion:\n{request.query}\n\nAnswer:"}
                ],
                temperature=0.3
            )
            answer = response.choices[0].message.content
        except Exception:
            answer = f"I found the relevant information in the CampusOS guide:\n\n{context[:600]}" if context else "I could not find specific details for your query. Please refer to the CampusOS manual or contact your college administrator."

    return {
        "answer": answer
    }

_HELPDESK_DOCS_DIR = CAMPUS_ROOT / "helpdesk_agent" / "data" / "documents"
_HELPDESK_ALLOWED_EXTS = {".pdf", ".txt", ".md", ".docx"}
_HELPDESK_MAX_UPLOAD_BYTES = int(os.getenv("MAX_UPLOAD_SIZE_MB", "10")) * 1024 * 1024


def _helpdesk_college_docs_dir(college_id: int) -> Path:
    docs_dir = _HELPDESK_DOCS_DIR / f"college_{int(college_id)}"
    docs_dir.mkdir(parents=True, exist_ok=True)
    return docs_dir


def _list_helpdesk_documents(college_id: int) -> list[dict]:
    docs_dir = _helpdesk_college_docs_dir(college_id)
    docs = []
    for p in sorted(docs_dir.iterdir()):
        if p.is_file() and p.suffix.lower() in _HELPDESK_ALLOWED_EXTS:
            stat = p.stat()
            docs.append({
                "filename": p.name,
                "size_bytes": stat.st_size,
                "updated_at": time.strftime("%Y-%m-%d %H:%M", time.localtime(stat.st_mtime)),
            })
    return docs


def _rebuild_helpdesk_kb(college_id: int) -> int:
    help_mod = sys.modules.get("helpdesk_agent.web.app")
    if help_mod is not None and hasattr(help_mod, "rebuild_knowledge_base"):
        return int(help_mod.rebuild_knowledge_base(college_id=int(college_id)))
    from helpdesk_agent.retrieval import VectorStore
    cid = int(college_id)
    vs = VectorStore(
        collection_name=f"college_{cid}_knowledge",
        documents_dir=_helpdesk_college_docs_dir(cid),
    )
    return int(vs.rebuild_from_documents())


@app.get("/api/helpdesk/documents")
def list_helpdesk_documents(request: Request):
    user = require_api_role("hod")(request)

    college_id = int(user["college_id"])
    chunk_count = 0
    try:
        help_mod = sys.modules.get("helpdesk_agent.web.app")
        if help_mod is not None and hasattr(help_mod, "get_vector_store"):
            chunk_count = int(help_mod.get_vector_store(college_id=college_id).count())
    except Exception:
        chunk_count = 0

    return {
        "success": True,
        "college_id": college_id,
        "documents": _list_helpdesk_documents(college_id),
        "indexed_chunks": chunk_count,
    }


@app.post("/api/helpdesk/handbook/upload")
async def upload_helpdesk_handbook(
    request: Request,
    file: UploadFile = File(...),
    replace_existing: bool = Form(True),
):
    user = require_api_role("hod")(request)

    college_id = int(user["college_id"])
    docs_dir = _helpdesk_college_docs_dir(college_id)

    raw_name = Path(file.filename or "").name
    suffix = Path(raw_name).suffix.lower()
    if not raw_name or suffix not in _HELPDESK_ALLOWED_EXTS:
        raise HTTPException(
            status_code=400,
            detail="Unsupported file type. Upload a PDF, TXT, MD, or DOCX college handbook.",
        )

    safe_stem = re.sub(r"[^a-zA-Z0-9._-]+", "_", Path(raw_name).stem).strip("._") or "college_handbook"
    safe_filename = f"{safe_stem}{suffix}"

    dest_path = (docs_dir / safe_filename).resolve()
    if dest_path.parent != docs_dir.resolve():
        raise HTTPException(status_code=400, detail="Invalid filename.")

    content = bytearray()
    while True:
        chunk = await file.read(1024 * 1024)
        if not chunk:
            break
        content.extend(chunk)
        if len(content) > _HELPDESK_MAX_UPLOAD_BYTES:
            raise HTTPException(
                status_code=413,
                detail=f"File exceeds maximum allowed size of {_HELPDESK_MAX_UPLOAD_BYTES // (1024 * 1024)} MB.",
            )

    if len(content) == 0:
        raise HTTPException(status_code=400, detail="Uploaded file is empty.")

    if replace_existing:
        for existing in list(docs_dir.iterdir()):
            if existing.is_file() and existing.suffix.lower() in _HELPDESK_ALLOWED_EXTS and existing.name != safe_filename:
                existing.unlink(missing_ok=True)

    dest_path.write_bytes(bytes(content))

    try:
        chunk_count = await asyncio.to_thread(_rebuild_helpdesk_kb, college_id)
    except Exception as exc:
        raise HTTPException(status_code=500, detail=f"Uploaded file, but failed to re-index knowledge base: {exc}")

    return {
        "success": True,
        "college_id": college_id,
        "filename": safe_filename,
        "size_bytes": len(content),
        "indexed_chunks": chunk_count,
        "replaced_existing": replace_existing,
        "documents": _list_helpdesk_documents(college_id),
    }


@app.delete("/api/helpdesk/documents/{filename}")
async def delete_helpdesk_document(request: Request, filename: str):
    user = require_api_role("hod")(request)

    college_id = int(user["college_id"])
    docs_dir = _helpdesk_college_docs_dir(college_id)
    safe_name = Path(filename).name
    target = (docs_dir / safe_name).resolve()
    if target.parent != docs_dir.resolve() or not target.is_file():
        raise HTTPException(status_code=404, detail="Document not found.")

    target.unlink(missing_ok=True)

    try:
        chunk_count = await asyncio.to_thread(_rebuild_helpdesk_kb, college_id)
    except Exception as exc:
        raise HTTPException(status_code=500, detail=f"Removed file, but failed to re-index knowledge base: {exc}")

    return {
        "success": True,
        "college_id": college_id,
        "deleted": safe_name,
        "indexed_chunks": chunk_count,
        "documents": _list_helpdesk_documents(college_id),
    }


# ---------------------------------------------------------------------------
# Classroom Manager Authorization & Two-Stage Admission Approval Helpers
# ---------------------------------------------------------------------------

def _can_manage_classroom(user: Optional[dict], classroom: Optional[dict]) -> bool:
    if not user or not classroom:
        return False
    role = (user.get("role") or "").strip().lower()
    if role not in {"teacher", "hod"}:
        return False
    if int(classroom.get("college_id") or -1) != int(user.get("college_id") or -2):
        return False
    if role == "hod":
        return True
    assigned = (classroom.get("class_teacher") or "").strip()
    if not assigned or assigned.lower() == "not assigned":
        return True
    assigned_low = assigned.lower()
    user_name = (user.get("name") or "").strip().lower()
    user_email = (user.get("email") or "").strip().lower()
    return user_name == assigned_low or (bool(user_email) and user_email == assigned_low)


def _require_classroom_manager(request: Request, classroom_id: int) -> tuple[dict, dict]:
    user = require_api_role("teacher")(request)
    classroom = get_classroom_by_id(classroom_id)
    if not classroom or int(classroom.get("college_id") or -1) != int(user["college_id"]):
        raise HTTPException(status_code=404, detail="Classroom not found in your college.")
    if not _can_manage_classroom(user, classroom):
        raise HTTPException(status_code=403, detail="Unauthorized: You are not assigned to manage this classroom.")
    return user, classroom


def _guess_image_media_type(filename: Optional[str]) -> str:
    ext = Path(filename or "").suffix.lower()
    if ext == ".png":
        return "image/png"
    if ext == ".webp":
        return "image/webp"
    return "image/jpeg"


def _send_student_approval_email(rec: dict, classroom: dict, college: dict) -> tuple[bool, Optional[str]]:
    college_name = college.get("college_name") or "Campus"
    classroom_name = classroom.get("classroom_name") or "Classroom"
    try:
        send_status_notification_sync(
            to_email=rec["email"],
            subject="CampusOS — Your Student Registration Has Been Approved",
            heading="Student Registration Approved",
            badge_label="Approved",
            recipient_name=rec.get("student_name"),
            accent_color="#1f9d6a",
            body_paragraphs=[
                "Your student registration has been verified and approved by your classroom teacher.",
                "You can now access CampusOS using your College ID, Class ID, and registered login credentials.",
            ],
            details=[
                ("College", college_name),
                ("College ID", str(rec["college_id"])),
                ("Classroom", classroom_name),
                ("Class ID", str(rec["class_id"])),
                ("PRN / Roll No", str(rec["prn"])),
                ("Email", str(rec["email"])),
            ],
        )
        return True, None
    except EmailDeliveryError as exc:
        return False, str(exc)


def _send_student_rejection_email(rec: dict, classroom: dict, college: dict, reason: Optional[str]) -> tuple[bool, Optional[str]]:
    college_name = college.get("college_name") or "Campus"
    classroom_name = classroom.get("classroom_name") or "Classroom"
    paragraphs = [
        f"Your student registration request for {classroom_name} at {college_name} was not approved by the classroom teacher.",
    ]
    if reason and reason.strip():
        paragraphs.append(f"Reason provided: {reason.strip()}")
    paragraphs.append("If you believe this was an error, please contact your classroom instructor or institution administrator.")
    try:
        send_status_notification_sync(
            to_email=rec["email"],
            subject="CampusOS — Update on Your Student Registration",
            heading="Student Registration Not Approved",
            badge_label="Not Approved",
            recipient_name=rec.get("student_name"),
            accent_color="#d85165",
            body_paragraphs=paragraphs,
            details=[
                ("College", college_name),
                ("Classroom", classroom_name),
                ("PRN / Roll No", str(rec["prn"])),
            ],
        )
        return True, None
    except EmailDeliveryError as exc:
        return False, str(exc)


def _send_teacher_approval_email(rec: dict, college: dict) -> tuple[bool, Optional[str]]:
    college_name = college.get("college_name") or "Campus"
    try:
        send_status_notification_sync(
            to_email=rec["email"],
            subject="CampusOS — Your Faculty Registration Has Been Approved",
            heading="Faculty Account Approved",
            badge_label="Approved",
            recipient_name=rec.get("teacher_name"),
            accent_color="#1f9d6a",
            body_paragraphs=[
                f"Your faculty registration for {college_name} has been approved by your HOD / Principal.",
                "You can now log in to the CampusOS Faculty portal using your College ID, registered name, email, and password.",
            ],
            details=[
                ("College", college_name),
                ("College ID", str(rec["college_id"])),
                ("Faculty Name", str(rec["teacher_name"])),
                ("Email", str(rec["email"])),
            ],
        )
        return True, None
    except EmailDeliveryError as exc:
        return False, str(exc)


def _send_teacher_rejection_email(rec: dict, college: dict, reason: Optional[str]) -> tuple[bool, Optional[str]]:
    college_name = college.get("college_name") or "Campus"
    paragraphs = [
        f"Your faculty registration request for {college_name} was not approved by the HOD / Principal.",
    ]
    if reason and reason.strip():
        paragraphs.append(f"Reason provided: {reason.strip()}")
    paragraphs.append("Please contact your Head of Department if you need further assistance.")
    try:
        send_status_notification_sync(
            to_email=rec["email"],
            subject="CampusOS — Update on Your Faculty Registration",
            heading="Faculty Registration Not Approved",
            badge_label="Not Approved",
            recipient_name=rec.get("teacher_name"),
            accent_color="#d85165",
            body_paragraphs=paragraphs,
            details=[
                ("College", college_name),
                ("College ID", str(rec["college_id"])),
            ],
        )
        return True, None
    except EmailDeliveryError as exc:
        return False, str(exc)


# ---------------------------------------------------------------------------
# Student Self-Profile & OTP-Protected Password Change Endpoints
# ---------------------------------------------------------------------------

def _get_authenticated_student_context(request: Request) -> tuple[dict, dict, dict]:
    user = require_api_role("student", allowed_roles=["student"])(request)
    college_id = user.get("college_id")
    classroom_id = user.get("classroom_id")
    prn = str(user.get("prn") or "").strip()
    if college_id is None or classroom_id is None or not prn:
        raise HTTPException(status_code=403, detail="Incomplete student session context.")

    classroom = get_classroom_by_id(int(classroom_id))
    if not classroom or int(classroom.get("college_id") or -1) != int(college_id):
        raise HTTPException(status_code=404, detail="Classroom not found.")

    student = get_student_by_prn_for_teacher(int(college_id), int(classroom_id), prn)
    if not student:
        raise HTTPException(status_code=404, detail="Student profile not found.")
    return user, classroom, student


@app.get("/api/student/profile")
def api_get_student_profile(request: Request):
    user, classroom, student = _get_authenticated_student_context(request)
    college = get_college_by_id(int(user["college_id"])) or {}
    dash = get_student_dashboard_data_by_prn(
        college_id=int(user["college_id"]),
        classroom_id=int(user["classroom_id"]),
        prn=str(student["prn"]),
    ) or {}
    return {
        "success": True,
        "profile": {
            "student_name": student.get("student_name", ""),
            "prn": student.get("prn", ""),
            "email": student.get("email", ""),
            "college_id": int(user["college_id"]),
            "college_name": college.get("college_name") or "Campus",
            "classroom_id": int(user["classroom_id"]),
            "classroom_name": classroom.get("classroom_name") or "Classroom",
            "class_teacher": classroom.get("class_teacher") or "Not assigned",
            "img_url": student.get("img_url", ""),
            "attendance_percent": dash.get("attendance_percent", 0),
            "present_count": dash.get("present_count", 0),
            "absent_count": dash.get("absent_count", 0),
            "pending_count": dash.get("pending_count", 0),
        },
    }


@app.post("/api/student/profile/update")
async def api_update_student_profile(request: Request):
    user, _, student = _get_authenticated_student_context(request)
    form = await request.form()

    if "password" in form or "new_password" in form:
        raise HTTPException(status_code=400, detail="Password changes require email OTP verification via the Change Password flow.")

    student_name = str(form.get("student_name") or "").strip()
    ok, message, updated = update_student_self_profile(
        college_id=int(user["college_id"]),
        classroom_id=int(user["classroom_id"]),
        prn=str(student["prn"]),
        student_name=student_name,
    )
    if not ok:
        raise HTTPException(status_code=400, detail=message)

    refreshed_token = create_access_token({
        "sub": str(student["prn"]),
        "name": updated["student_name"],
        "email": student.get("email") or user.get("email"),
        "role": "student",
        "college_id": int(user["college_id"]),
        "classroom_id": int(user["classroom_id"]),
        "prn": str(student["prn"]),
    })
    resp = JSONResponse(content={"success": True, "message": message, "profile": updated})
    set_auth_cookie(resp, refreshed_token)
    return resp


@app.post("/api/student/password-otp/request")
async def api_request_student_self_password_otp(request: Request):
    user, classroom, student = _get_authenticated_student_context(request)
    college_id = int(user["college_id"])
    classroom_id = int(user["classroom_id"])
    prn = str(student["prn"])
    registered_email = normalize_email(student.get("email") or "")
    if not registered_email or "@" not in registered_email:
        raise HTTPException(status_code=400, detail="No valid registered email found on your student account.")

    college = get_college_by_id(college_id) or {}
    subject_key = f"stu_self_pw:{college_id}:{classroom_id}:{prn}"

    try:
        challenge = create_otp_challenge(
            purpose=OTP_PURPOSE_STUDENT_SELF_PASSWORD,
            target_email=registered_email,
            subject_key=subject_key,
            user_id=prn,
            metadata={"college_id": college_id, "classroom_id": classroom_id, "prn": prn},
            force_check_cooldown=True,
            send_email_fn=lambda code: send_otp_email_sync(
                to_email=registered_email,
                otp_code=code,
                purpose_title="Student Account Password Change",
                purpose_description="You requested to change your CampusOS student account password. Enter this 4-digit OTP to confirm.",
                recipient_name=student.get("student_name"),
                context_label=f"{college.get('college_name') or 'Campus'} · {classroom.get('classroom_name') or 'Classroom'} (PRN: {prn})",
            ),
        )
    except OtpCooldownError as exc:
        return JSONResponse(status_code=429, content={"success": False, "detail": str(exc), "retry_after": exc.retry_after})
    except (EmailDeliveryError, OtpValidationError) as exc:
        return JSONResponse(status_code=502, content={"success": False, "detail": str(exc)})

    return {
        "success": True,
        "challenge_id": challenge.challenge_id,
        "masked_email": challenge.masked_email,
        "cooldown_seconds": challenge.cooldown_seconds,
        "expires_in": challenge.expiry_seconds,
        "message": f"A 4-digit OTP has been sent to your registered email ({challenge.masked_email}).",
    }


@app.post("/api/student/password-otp/resend")
async def api_resend_student_self_password_otp(request: Request):
    return await api_request_student_self_password_otp(request=request)


@app.post("/api/student/password-change")
def api_student_self_password_change(
    request: Request,
    challenge_id: str = Form(...),
    otp_code: str = Form(...),
    new_password: str = Form(...),
):
    user, classroom, student = _get_authenticated_student_context(request)
    if not new_password or len(new_password.strip()) < 6:
        raise HTTPException(status_code=400, detail="New password must be at least 6 characters long.")

    college_id = int(user["college_id"])
    classroom_id = int(user["classroom_id"])
    prn = str(student["prn"])
    registered_email = normalize_email(student.get("email") or "")
    subject_key = f"stu_self_pw:{college_id}:{classroom_id}:{prn}"

    try:
        verify_otp_challenge(
            challenge_id=challenge_id,
            purpose=OTP_PURPOSE_STUDENT_SELF_PASSWORD,
            subject_key=subject_key,
            target_email=registered_email,
            otp_code=otp_code,
        )
    except (OtpValidationError, OtpAttemptsExceededError) as exc:
        raise HTTPException(status_code=400, detail=str(exc))

    ok, message = admin_reset_student_password(college_id, classroom_id, prn, new_password.strip())
    if not ok:
        raise HTTPException(status_code=400, detail=message)

    try:
        send_status_notification_sync(
            to_email=registered_email,
            subject="CampusOS — Your Password Was Changed",
            heading="Password Successfully Updated",
            badge_label="Security Alert",
            recipient_name=student.get("student_name"),
            body_paragraphs=[
                "Your CampusOS student account password was successfully updated after email OTP verification.",
                "If you did not perform this change, please notify your classroom teacher or administrator immediately.",
            ],
            details=[
                ("College ID", str(college_id)),
                ("Class ID", str(classroom_id)),
                ("PRN / Roll No", prn),
            ],
        )
    except EmailDeliveryError:
        pass

    return {"success": True, "message": "Password updated successfully."}


# ---------------------------------------------------------------------------
# Two-Stage Student Pending Approval Endpoints (Teacher / HOD)
# ---------------------------------------------------------------------------

@app.get("/api/classroom/{classroom_id}/pending-students")
def api_list_pending_students(request: Request, classroom_id: int):
    user, classroom = _require_classroom_manager(request, classroom_id)
    pending = get_approval_repository().list_pending_students(int(user["college_id"]), int(classroom_id))
    return {"success": True, "pending_students": pending, "count": len(pending)}


@app.get("/api/classroom/{classroom_id}/pending-students/{pending_id}/photo")
def api_get_pending_student_photo(request: Request, classroom_id: int, pending_id: str):
    user, _ = _require_classroom_manager(request, classroom_id)
    repo = get_approval_repository()
    rec = repo.get_pending_student_by_id(pending_id)
    if not rec or int(rec.get("college_id") or -1) != int(user["college_id"]) or int(rec.get("class_id") or -1) != int(classroom_id):
        raise HTTPException(status_code=404, detail="Pending student record not found.")

    raw_bytes = repo.read_photo(rec.get("staged_file_path"))
    if not raw_bytes:
        raise HTTPException(status_code=404, detail="Pending student photo not found.")
    return Response(
        content=raw_bytes,
        media_type=_guess_image_media_type(rec.get("image_filename")),
        headers={"Cache-Control": "private, no-store"},
    )


@app.post("/api/classroom/{classroom_id}/pending-students/{pending_id}/approve")
def api_approve_pending_student(request: Request, classroom_id: int, pending_id: str):
    user, classroom = _require_classroom_manager(request, classroom_id)
    college_id = int(user["college_id"])
    repo = get_approval_repository()

    rec = repo.get_pending_student_by_id(pending_id)
    if not rec or int(rec.get("college_id") or -1) != college_id or int(rec.get("class_id") or -1) != int(classroom_id):
        raise HTTPException(status_code=404, detail="Pending student registration not found.")
    if rec.get("status") != APPROVAL_STATUS_PENDING:
        raise HTTPException(status_code=409, detail=f"This student registration has already been {rec.get('status')}.")
    if not rec.get("email_verified"):
        raise HTTPException(status_code=400, detail="Student email has not been verified.")

    dup, dup_msg = student_exists_in_classroom(college_id, classroom_id, rec["email"], rec["prn"])
    if dup:
        raise HTTPException(status_code=409, detail=dup_msg)

    photo_bytes = repo.read_photo(rec.get("staged_file_path"))
    if not photo_bytes:
        raise HTTPException(status_code=400, detail="Student photo is missing and could not be finalized.")

    reviewer = normalize_email(user.get("email") or user.get("sub") or user.get("name") or "teacher")
    try:
        repo.transition_pending_student_status(
            pending_id=pending_id,
            college_id=college_id,
            class_id=int(classroom_id),
            new_status=APPROVAL_STATUS_APPROVED,
            reviewed_by=reviewer,
        )
    except ApprovalConflictError as exc:
        raise HTTPException(status_code=409, detail=str(exc))

    created = finalize_student_invitation(
        classroom=classroom,
        student_name=rec["student_name"],
        student_prn=rec["prn"],
        email=rec["email"],
        password_hash=rec["password_hash"],
        image_filename=rec.get("image_filename") or "student.jpg",
        image_bytes=photo_bytes,
    )
    if not created:
        # Roll back status transition if active student insertion failed
        repo.update_pending_student(
            pending_id,
            {"status": APPROVAL_STATUS_PENDING, "reviewed_at": None, "reviewed_by": None},
        )
        raise HTTPException(status_code=500, detail="Failed to insert approved student into active classroom. Rolled back.")

    repo.remove_photo(rec.get("staged_file_path"))
    if created.get("img_url"):
        repo.update_pending_student(pending_id, {"profile_image": created["img_url"], "staged_file_path": None})

    college = get_college_by_id(college_id) or {}
    email_sent, email_err = _send_student_approval_email(rec, classroom, college)
    if not email_sent:
        repo.update_pending_student(pending_id, {"notification_status": "failed", "notification_error": email_err})

    return {
        "success": True,
        "message": f"{rec['student_name']} approved and added to {classroom.get('classroom_name')}.",
        "email_sent": email_sent,
        "notification_warning": None if email_sent else f"Student approved, but notification email failed: {email_err}",
    }


@app.post("/api/classroom/{classroom_id}/pending-students/{pending_id}/reject")
def api_reject_pending_student(
    request: Request,
    classroom_id: int,
    pending_id: str,
    reason: str = Form(""),
):
    user, classroom = _require_classroom_manager(request, classroom_id)
    college_id = int(user["college_id"])
    repo = get_approval_repository()
    reviewer = normalize_email(user.get("email") or user.get("sub") or user.get("name") or "teacher")

    try:
        rec = repo.transition_pending_student_status(
            pending_id=pending_id,
            college_id=college_id,
            class_id=int(classroom_id),
            new_status=APPROVAL_STATUS_REJECTED,
            reviewed_by=reviewer,
            rejection_reason=reason,
        )
    except ApprovalNotFoundError as exc:
        raise HTTPException(status_code=404, detail=str(exc))
    except ApprovalConflictError as exc:
        raise HTTPException(status_code=409, detail=str(exc))

    repo.remove_photo(rec.get("staged_file_path"))
    repo.update_pending_student(pending_id, {"staged_file_path": None})

    college = get_college_by_id(college_id) or {}
    email_sent, email_err = _send_student_rejection_email(rec, classroom, college, reason)
    if not email_sent:
        repo.update_pending_student(pending_id, {"notification_status": "failed", "notification_error": email_err})

    return {
        "success": True,
        "message": f"Registration request for {rec['student_name']} rejected.",
        "email_sent": email_sent,
        "notification_warning": None if email_sent else f"Request rejected, but notification email failed: {email_err}",
    }


@app.post("/api/classroom/{classroom_id}/pending-students/{pending_id}/notify")
def api_retry_pending_student_notification(request: Request, classroom_id: int, pending_id: str):
    user, classroom = _require_classroom_manager(request, classroom_id)
    college_id = int(user["college_id"])
    repo = get_approval_repository()
    rec = repo.get_pending_student_by_id(pending_id)
    if not rec or int(rec.get("college_id") or -1) != college_id or int(rec.get("class_id") or -1) != int(classroom_id):
        raise HTTPException(status_code=404, detail="Pending student record not found.")

    college = get_college_by_id(college_id) or {}
    if rec.get("status") == APPROVAL_STATUS_APPROVED:
        sent, err = _send_student_approval_email(rec, classroom, college)
    elif rec.get("status") == APPROVAL_STATUS_REJECTED:
        sent, err = _send_student_rejection_email(rec, classroom, college, rec.get("rejection_reason"))
    else:
        raise HTTPException(status_code=400, detail="Decision notification can only be retried after approval or rejection.")

    if not sent:
        repo.update_pending_student(pending_id, {"notification_status": "failed", "notification_error": err})
        raise HTTPException(status_code=502, detail=f"Email delivery failed: {err}")

    repo.update_pending_student(pending_id, {"notification_status": "sent", "notification_error": None})
    return {"success": True, "message": "Notification email sent."}


# ---------------------------------------------------------------------------
# Two-Stage Teacher Pending Approval Endpoints (HOD Only)
# ---------------------------------------------------------------------------

@app.get("/api/staff/pending-teachers")
def api_list_pending_teachers(request: Request):
    user = require_api_role("hod")(request)
    pending = get_approval_repository().list_pending_teachers(int(user["college_id"]))
    return {"success": True, "pending_teachers": pending, "count": len(pending)}


@app.get("/api/staff/pending-teachers/{pending_id}/photo")
def api_get_pending_teacher_photo(request: Request, pending_id: str):
    user = require_api_role("hod")(request)
    repo = get_approval_repository()
    rec = repo.get_pending_teacher_by_id(pending_id)
    if not rec or int(rec.get("college_id") or -1) != int(user["college_id"]):
        raise HTTPException(status_code=404, detail="Pending teacher record not found.")
    raw_bytes = repo.read_photo(rec.get("staged_file_path"))
    if not raw_bytes:
        raise HTTPException(status_code=404, detail="Pending teacher photo not found.")
    return Response(
        content=raw_bytes,
        media_type=_guess_image_media_type(rec.get("image_filename")),
        headers={"Cache-Control": "private, no-store"},
    )


@app.post("/api/staff/pending-teachers/{pending_id}/approve")
def api_approve_pending_teacher(request: Request, pending_id: str):
    user = require_api_role("hod")(request)
    college_id = int(user["college_id"])
    repo = get_approval_repository()

    rec = repo.get_pending_teacher_by_id(pending_id)
    if not rec or int(rec.get("college_id") or -1) != college_id:
        raise HTTPException(status_code=404, detail="Pending teacher registration not found.")
    if rec.get("status") != APPROVAL_STATUS_PENDING:
        raise HTTPException(status_code=409, detail=f"This teacher registration has already been {rec.get('status')}.")
    if not rec.get("email_verified"):
        raise HTTPException(status_code=400, detail="Teacher email has not been verified.")
    if teacher_exists_by_email(rec["email"]):
        raise HTTPException(status_code=409, detail="A faculty account with this email already exists.")

    reviewer = normalize_email(user.get("email") or user.get("sub") or user.get("name") or "hod")
    try:
        repo.transition_pending_teacher_status(
            pending_id=pending_id,
            college_id=college_id,
            new_status=APPROVAL_STATUS_APPROVED,
            reviewed_by=reviewer,
        )
    except ApprovalConflictError as exc:
        raise HTTPException(status_code=409, detail=str(exc))

    created = add_teacher_by_invite(
        college_id=college_id,
        teacher_name=rec["teacher_name"],
        email=rec["email"],
        password=rec["password_hash"],
        password_is_hashed=True,
    )
    if not created:
        repo.update_pending_teacher(
            pending_id,
            {"status": APPROVAL_STATUS_PENDING, "reviewed_at": None, "reviewed_by": None},
        )
        raise HTTPException(status_code=500, detail="Failed to activate teacher account. Rolled back.")

    staged_bytes = repo.read_photo(rec.get("staged_file_path"))
    teacher_id = created.get("id")
    if staged_bytes and teacher_id:
        try:
            from utils import upload_student_image_bytes, supabase as _supabase
            img_url, _ = upload_student_image_bytes(
                folder_name="teachers",
                student_prn=f"teacher_{teacher_id}",
                file_name=rec.get("image_filename") or "teacher.jpg",
                file_bytes=staged_bytes,
            )
            if img_url:
                _supabase.table("teachers").update({"img_url": img_url}).eq("id", teacher_id).execute()
                repo.update_pending_teacher(pending_id, {"profile_image": img_url})
        except Exception as exc:
            print("Teacher image upload error (non-fatal):", exc)

    repo.remove_photo(rec.get("staged_file_path"))
    repo.update_pending_teacher(pending_id, {"staged_file_path": None})

    college = get_college_by_id(college_id) or {}
    email_sent, email_err = _send_teacher_approval_email(rec, college)
    if not email_sent:
        repo.update_pending_teacher(pending_id, {"notification_status": "failed", "notification_error": email_err})

    return {
        "success": True,
        "message": f"{rec['teacher_name']} approved as Faculty.",
        "email_sent": email_sent,
        "notification_warning": None if email_sent else f"Teacher approved, but notification email failed: {email_err}",
    }


@app.post("/api/staff/pending-teachers/{pending_id}/reject")
def api_reject_pending_teacher(
    request: Request,
    pending_id: str,
    reason: str = Form(""),
):
    user = require_api_role("hod")(request)
    college_id = int(user["college_id"])
    repo = get_approval_repository()
    reviewer = normalize_email(user.get("email") or user.get("sub") or user.get("name") or "hod")

    try:
        rec = repo.transition_pending_teacher_status(
            pending_id=pending_id,
            college_id=college_id,
            new_status=APPROVAL_STATUS_REJECTED,
            reviewed_by=reviewer,
            rejection_reason=reason,
        )
    except ApprovalNotFoundError as exc:
        raise HTTPException(status_code=404, detail=str(exc))
    except ApprovalConflictError as exc:
        raise HTTPException(status_code=409, detail=str(exc))

    repo.remove_photo(rec.get("staged_file_path"))
    repo.update_pending_teacher(pending_id, {"staged_file_path": None})

    college = get_college_by_id(college_id) or {}
    email_sent, email_err = _send_teacher_rejection_email(rec, college, reason)
    if not email_sent:
        repo.update_pending_teacher(pending_id, {"notification_status": "failed", "notification_error": email_err})

    return {
        "success": True,
        "message": f"Faculty request for {rec['teacher_name']} rejected.",
        "email_sent": email_sent,
        "notification_warning": None if email_sent else f"Request rejected, but notification email failed: {email_err}",
    }


@app.post("/api/staff/pending-teachers/{pending_id}/notify")
def api_retry_pending_teacher_notification(request: Request, pending_id: str):
    user = require_api_role("hod")(request)
    college_id = int(user["college_id"])
    repo = get_approval_repository()
    rec = repo.get_pending_teacher_by_id(pending_id)
    if not rec or int(rec.get("college_id") or -1) != college_id:
        raise HTTPException(status_code=404, detail="Pending teacher record not found.")

    college = get_college_by_id(college_id) or {}
    if rec.get("status") == APPROVAL_STATUS_APPROVED:
        sent, err = _send_teacher_approval_email(rec, college)
    elif rec.get("status") == APPROVAL_STATUS_REJECTED:
        sent, err = _send_teacher_rejection_email(rec, college, rec.get("rejection_reason"))
    else:
        raise HTTPException(status_code=400, detail="Decision notification can only be retried after approval or rejection.")

    if not sent:
        repo.update_pending_teacher(pending_id, {"notification_status": "failed", "notification_error": err})
        raise HTTPException(status_code=502, detail=f"Email delivery failed: {err}")

    repo.update_pending_teacher(pending_id, {"notification_status": "sent", "notification_error": None})
    return {"success": True, "message": "Notification email sent."}


# ---------------------------------------------------------------------------
# Account Management & Password Change / Reset Endpoints
# ---------------------------------------------------------------------------

@app.post("/api/account/change-password")
def api_change_password(
    request: Request,
    current_password: str = Form(...),
    new_password: str = Form(...),
):
    user = get_current_user_from_request(request)
    if not user:
        raise HTTPException(status_code=401, detail="Authentication required.")
    ok, message = change_user_password(user, current_password, new_password)
    if not ok:
        raise HTTPException(status_code=400, detail=message)
    return {"success": True, "message": message}


def _student_password_reset_subject_key(college_id: int, classroom_id: int, prn: str, user: dict) -> str:
    actor = normalize_email(user.get("email") or user.get("sub") or "")
    return f"pwd_reset:{int(college_id)}:{int(classroom_id)}:{str(prn).strip()}:{actor}"


@app.post("/api/classroom/{classroom_id}/student/{prn}/edit")
def api_edit_student(
    request: Request,
    classroom_id: int,
    prn: str,
    student_name: str = Form(...),
    email: str = Form(...),
):
    user = require_api_role("teacher")(request)
    ok, message = update_student_record(int(user["college_id"]), classroom_id, prn, student_name, email)
    if not ok:
        raise HTTPException(status_code=400, detail=message)
    return {"success": True, "message": message}


@app.post("/api/classroom/{classroom_id}/student/{prn}/password-otp/request")
async def api_request_student_password_otp(
    request: Request,
    classroom_id: int,
    prn: str,
):
    user = require_api_role("teacher")(request)
    college_id = int(user["college_id"])
    student = get_student_by_prn_for_teacher(college_id, classroom_id, prn)
    if not student:
        raise HTTPException(status_code=404, detail="Student not found in your college classroom.")

    student_email = normalize_email(student.get("email") or "")
    if not student_email or "@" not in student_email:
        raise HTTPException(status_code=400, detail="Student does not have a valid registered email address.")

    classroom = get_classroom_by_id(classroom_id) or {}
    college = get_college_by_id(college_id) or {}
    actor_name = user.get("name") or "Faculty"
    subject_key = _student_password_reset_subject_key(college_id, classroom_id, prn, user)

    try:
        challenge = create_otp_challenge(
            purpose=OTP_PURPOSE_STUDENT_PASSWORD_RESET,
            target_email=student_email,
            subject_key=subject_key,
            user_id=str(student.get("prn") or prn),
            metadata={
                "college_id": college_id,
                "classroom_id": int(classroom_id),
                "prn": str(prn).strip(),
                "teacher_email": normalize_email(user.get("email") or user.get("sub") or ""),
            },
            force_check_cooldown=True,
            send_email_fn=lambda code: send_otp_email_sync(
                to_email=student_email,
                otp_code=code,
                purpose_title="Student Password Change Authorization",
                purpose_description=(
                    f"{actor_name} requested to change your CampusOS account password for "
                    f"{classroom.get('classroom_name') or 'your classroom'}."
                ),
                recipient_name=student.get("student_name"),
                context_label=f"{college.get('college_name') or 'Campus'} · PRN: {student.get('prn') or prn}",
                extra_warning=(
                    "Share this 4-digit OTP ONLY with your authorized teacher/HOD if you requested or approved this password reset. "
                    "Do not share it with anyone else."
                ),
            ),
        )
    except OtpCooldownError as exc:
        return JSONResponse(
            status_code=429,
            content={"success": False, "detail": str(exc), "retry_after": exc.retry_after},
        )
    except (EmailDeliveryError, OtpValidationError) as exc:
        return JSONResponse(status_code=502, content={"success": False, "detail": str(exc)})

    return {
        "success": True,
        "challenge_id": challenge.challenge_id,
        "masked_email": challenge.masked_email,
        "cooldown_seconds": challenge.cooldown_seconds,
        "expires_in": challenge.expiry_seconds,
        "message": f"4-digit OTP sent to student's registered email ({challenge.masked_email}).",
    }


@app.post("/api/classroom/{classroom_id}/student/{prn}/password-otp/resend")
async def api_resend_student_password_otp(
    request: Request,
    classroom_id: int,
    prn: str,
):
    return await api_request_student_password_otp(request=request, classroom_id=classroom_id, prn=prn)


@app.post("/api/classroom/{classroom_id}/student/{prn}/password-otp/verify")
def api_verify_student_password_otp(
    request: Request,
    classroom_id: int,
    prn: str,
    challenge_id: str = Form(...),
    otp_code: str = Form(...),
):
    user = require_api_role("teacher")(request)
    college_id = int(user["college_id"])
    student = get_student_by_prn_for_teacher(college_id, classroom_id, prn)
    if not student:
        raise HTTPException(status_code=404, detail="Student not found in your college classroom.")

    student_email = normalize_email(student.get("email") or "")
    subject_key = _student_password_reset_subject_key(college_id, classroom_id, prn, user)

    try:
        verified = verify_otp_challenge(
            challenge_id=challenge_id,
            purpose=OTP_PURPOSE_STUDENT_PASSWORD_RESET,
            subject_key=subject_key,
            target_email=student_email,
            otp_code=otp_code,
            issue_verified_token=True,
        )
    except (OtpValidationError, OtpAttemptsExceededError) as exc:
        raise HTTPException(status_code=400, detail=str(exc))

    return {
        "success": True,
        "reset_token": verified["verified_token"],
        "message": "Student email OTP verified. You may now set the new password.",
    }


@app.post("/api/classroom/{classroom_id}/student/{prn}/reset-password")
def api_reset_student_password(
    request: Request,
    classroom_id: int,
    prn: str,
    new_password: str = Form(...),
    reset_token: str = Form(""),
):
    user = require_api_role("teacher")(request)
    college_id = int(user["college_id"])
    student = get_student_by_prn_for_teacher(college_id, classroom_id, prn)
    if not student:
        raise HTTPException(status_code=404, detail="Student not found in your college classroom.")

    if not new_password or len(new_password.strip()) < 6:
        raise HTTPException(status_code=400, detail="New password must be at least 6 characters long.")

    subject_key = _student_password_reset_subject_key(college_id, classroom_id, prn, user)
    student_email = normalize_email(student.get("email") or "")

    try:
        consume_verified_authorization_token(
            verified_token=reset_token,
            purpose=OTP_PURPOSE_STUDENT_PASSWORD_RESET,
            subject_key=subject_key,
            target_email=student_email,
        )
    except OtpValidationError as exc:
        raise HTTPException(status_code=403, detail=str(exc))

    ok, message = admin_reset_student_password(college_id, classroom_id, prn, new_password.strip())
    if not ok:
        raise HTTPException(status_code=400, detail=message)
    return {"success": True, "message": message}


@app.delete("/api/classroom/{classroom_id}/student/{prn}")
def api_delete_student(request: Request, classroom_id: int, prn: str):
    user = require_api_role("teacher")(request)
    ok, message = delete_student_record(int(user["college_id"]), classroom_id, prn)
    if not ok:
        raise HTTPException(status_code=400, detail=message)
    return {"success": True, "message": message}


@app.post("/api/staff/{teacher_id}/edit")
def api_edit_teacher(
    request: Request,
    teacher_id: int,
    teacher_name: str = Form(...),
    email: str = Form(...),
):
    user = require_api_role("hod")(request)
    ok, message = update_teacher_record(int(user["college_id"]), teacher_id, teacher_name, email)
    if not ok:
        raise HTTPException(status_code=400, detail=message)
    return {"success": True, "message": message}


@app.post("/api/staff/{teacher_id}/reset-password")
def api_reset_teacher_password(
    request: Request,
    teacher_id: int,
    new_password: str = Form(...),
):
    user = require_api_role("hod")(request)
    ok, message = admin_reset_teacher_password(int(user["college_id"]), teacher_id, new_password)
    if not ok:
        raise HTTPException(status_code=400, detail=message)
    return {"success": True, "message": message}


@app.delete("/api/staff/{teacher_id}")
def api_delete_teacher(request: Request, teacher_id: int):
    user = require_api_role("hod")(request)
    ok, message = delete_teacher_record(int(user["college_id"]), teacher_id)
    if not ok:
        raise HTTPException(status_code=400, detail=message)
    return {"success": True, "message": message}


_SUPPORT_CATEGORIES = [
    "Account & Login",
    "Email OTP & Verification",
    "Student / Teacher Approval",
    "Attendance & AI Features",
    "Bug Report",
    "Privacy & Data Request",
    "Other",
]
_SUPPORT_CATEGORY_SET = set(_SUPPORT_CATEGORIES)
_SUPPORT_RATE_WINDOW_SECONDS = 900  # 15 minutes
_SUPPORT_RATE_MAX_SUBMISSIONS = 5
_support_rate_buckets: dict[str, deque] = defaultdict(deque)
_SUPPORT_EMAIL_REGEX = re.compile(r"^[^@\s\r\n]+@[^@\s\r\n]+\.[^@\s\r\n]+$")


def _issue_support_csrf_token() -> str:
    return create_pending_auth_token({"purpose": "support_form"}, ttl_seconds=3600)


def _support_template_context(
    request: Request,
    *,
    support_success: Optional[str] = None,
    support_error: Optional[str] = None,
    form_data: Optional[dict] = None,
) -> dict:
    auth_user = get_current_user_from_request(request)
    support_configured = bool(os.getenv("SUPPORT_EMAIL", "").strip())
    return {
        "request": request,
        "auth_user": auth_user,
        "support_configured": support_configured,
        "support_categories": _SUPPORT_CATEGORIES,
        "support_csrf_token": _issue_support_csrf_token(),
        "support_success": support_success,
        "support_error": support_error,
        "form_data": form_data or {},
    }


def _check_support_submission_rate(client_ip: str) -> bool:
    now = time.monotonic()
    bucket = _support_rate_buckets[client_ip]
    while bucket and now - bucket[0] > _SUPPORT_RATE_WINDOW_SECONDS:
        bucket.popleft()
    if len(bucket) >= _SUPPORT_RATE_MAX_SUBMISSIONS:
        return False
    bucket.append(now)
    return True


@app.get("/help-center")
def help_center_page(request: Request):
    return templates.TemplateResponse("help_policies.html", _support_template_context(request))


@app.post("/help-center/support")
async def submit_support_request(
    request: Request,
    name: str = Form(""),
    email: str = Form(""),
    category: str = Form(""),
    subject: str = Form(""),
    message: str = Form(""),
    support_token: str = Form(""),
    company_website: str = Form(""),
):
    wants_json = (
        "application/json" in request.headers.get("accept", "").lower()
        or request.headers.get("x-requested-with", "").lower() == "fetch"
    )
    form_data = {
        "name": name.strip(),
        "email": email.strip(),
        "category": category.strip(),
        "subject": subject.strip(),
        "message": message.strip(),
    }

    def _error_response(detail: str, status_code: int = 400):
        if wants_json:
            return JSONResponse(status_code=status_code, content={"success": False, "detail": detail})
        return templates.TemplateResponse(
            "help_policies.html",
            _support_template_context(request, support_error=detail, form_data=form_data),
            status_code=status_code,
        )

    # Honeypot check for automated spam bots
    if (company_website or "").strip():
        return _error_response("Submission rejected by spam protection.", status_code=400)

    # CSRF / form-origin token check
    token_payload = decode_pending_auth_token(support_token.strip()) if support_token else None
    if not token_payload or token_payload.get("purpose") != "support_form":
        return _error_response("Your form session expired. Please refresh the page and try again.", status_code=403)

    client_ip = (
        request.headers.get("x-forwarded-for", "").split(",")[0].strip()
        or (request.client.host if request.client else "unknown")
    )
    if not _check_support_submission_rate(client_ip):
        return _error_response("Too many support submissions from your network. Please wait a few minutes and try again.", status_code=429)

    clean_name = re.sub(r"[\r\n\t]+", " ", form_data["name"]).strip()
    clean_email = form_data["email"]
    clean_category = form_data["category"]
    clean_subject = re.sub(r"[\r\n\t]+", " ", form_data["subject"]).strip()
    clean_message = form_data["message"]

    if len(clean_name) < 2 or len(clean_name) > 100:
        return _error_response("Please enter a valid name between 2 and 100 characters.")
    if not clean_email or len(clean_email) > 254 or not _SUPPORT_EMAIL_REGEX.match(clean_email):
        return _error_response("Please enter a valid email address.")
    if clean_category not in _SUPPORT_CATEGORY_SET:
        return _error_response("Please select a valid issue category.")
    if len(clean_subject) < 3 or len(clean_subject) > 150:
        return _error_response("Please enter a subject between 3 and 150 characters.")
    if len(clean_message) < 10 or len(clean_message) > 3000:
        return _error_response("Please enter a detailed message between 10 and 3000 characters.")

    auth_user = get_current_user_from_request(request)
    try:
        await send_support_email_async(
            sender_name=clean_name,
            sender_email=clean_email,
            category=clean_category,
            subject=clean_subject,
            message_body=clean_message,
            user_role=auth_user.get("role") if auth_user else None,
            college_id=str(auth_user.get("college_id")) if auth_user and auth_user.get("college_id") else None,
        )
    except EmailDeliveryError as exc:
        return _error_response(str(exc), status_code=503)

    success_msg = "Your support request has been sent. Our team can reply directly to your email address."
    if wants_json:
        return JSONResponse(status_code=200, content={"success": True, "message": success_msg})
    return templates.TemplateResponse(
        "help_policies.html",
        _support_template_context(request, support_success=success_msg),
    )


@app.post("/reset")
def reset(session_id: str):
    reset_session(session_id)
    return {"message": "session reset"}


if __name__ == "__main__":
    import uvicorn
    port = int(os.getenv("PORT", "8000"))
    reload_enabled = os.getenv("RELOAD", "false").strip().lower() in {"1", "true", "yes"}
    uvicorn.run("main:app", host="0.0.0.0", port=port, reload=reload_enabled)

