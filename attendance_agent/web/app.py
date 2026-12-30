import logging
import os
import sys
from pathlib import Path
from typing import Any, Dict, Optional
from dotenv import load_dotenv

from fastapi import FastAPI, HTTPException, Query, Request
from fastapi.middleware.cors import CORSMiddleware
from fastapi.responses import FileResponse, JSONResponse
from fastapi.staticfiles import StaticFiles
from pydantic import BaseModel, Field

# Ensure src is in python path
current_dir = Path(__file__).resolve().parent
project_root = current_dir.parent
src_dir = project_root / "src"

load_dotenv(project_root / ".env")
load_dotenv()

if str(src_dir) not in sys.path:
    sys.path.insert(0, str(src_dir))

from attendance_agent.agent import AttendanceAgent
from attendance_agent.attendance import AttendanceService
from attendance_agent.config import settings
from attendance_agent.logger import logger

app = FastAPI(
    title="CampusOS Attendance AI Agent",
    description="SaaS Web UI API for Attendance AI Assistant",
    version="1.0.0",
)

# CORS middleware (restricted via ALLOWED_ORIGINS env var)
_allowed_origins = [
    o.strip() for o in os.getenv("ALLOWED_ORIGINS", "").split(",") if o.strip()
]
if _allowed_origins:
    app.add_middleware(
        CORSMiddleware,
        allow_origins=_allowed_origins,
        allow_credentials=True,
        allow_methods=["GET", "POST", "OPTIONS"],
        allow_headers=["Authorization", "Content-Type"],
    )

# In-memory store for active agent instances per session_id (bounded)
_MAX_CACHE_ENTRIES = int(os.getenv("MAX_IN_MEMORY_SESSIONS", "100"))
AGENT_CACHE: Dict[str, Dict[str, Any]] = {}
ATTENDANCE_CACHE: Dict[str, Dict[str, Any]] = {}


def _trim_cache(cache: Dict[str, Dict[str, Any]]) -> None:
    while len(cache) > _MAX_CACHE_ENTRIES:
        cache.pop(next(iter(cache)), None)


class StudentCredentials(BaseModel):
    prn: str = Field(default="", description="Student PRN (primary lookup key)")
    student_name: str = Field(default="", description="Student Name (display only)")
    student_email: str = Field(default="", description="Student Email")
    college_id: int = Field(default=0, description="College ID")
    classroom_id: int = Field(default=0, description="Classroom ID")


class ChatRequest(BaseModel):
    session_id: str = Field(default="web-default-session")
    question: str = Field(..., description="User query about attendance")
    prn: str = Field(default="")
    student_name: str = Field(default="")
    student_email: str = Field(default="")
    college_id: int = Field(default=0)
    classroom_id: int = Field(default=0)


class ResetChatRequest(BaseModel):
    session_id: str = Field(...)


class ForecastRequest(BaseModel):
    present: int = Field(..., ge=0)
    absent: int = Field(..., ge=0)
    target_percentage: float = Field(default=75.0, ge=1.0, le=100.0)


def get_cache_key(college_id: int, classroom_id: int, prn: str, email: str = "") -> str:
    identifier = prn.strip().lower() or email.strip().lower()
    return f"{college_id}:{classroom_id}:{identifier}"


def _resolve_user_from_request(request: Optional[Request]) -> Optional[dict]:
    """Read signed CampusOS JWT user payload from HttpOnly cookie or Bearer header."""
    if request is None:
        return None
    token = request.cookies.get("campusos_token")
    if not token:
        auth_header = request.headers.get("Authorization")
        if auth_header and auth_header.startswith("Bearer "):
            token = auth_header.split(" ", 1)[1].strip()
    if not token:
        return None
    try:
        from auth import decode_access_token
        payload = decode_access_token(token)
        if isinstance(payload, dict):
            return payload
    except Exception:
        pass
    return None


def _fill_student_from_session(
    request: Optional[Request],
    prn: str = "",
    student_name: str = "",
    student_email: str = "",
    college_id: int = 0,
    classroom_id: int = 0,
) -> tuple[str, str, str, int, int]:
    """Fill missing student lookup fields from the authenticated student's JWT cookie."""
    user = _resolve_user_from_request(request)
    if user and (user.get("role") or "").strip().lower() == "student":
        prn = prn.strip() or str(user.get("prn") or "").strip()
        student_name = student_name.strip() or str(user.get("name") or "").strip()
        student_email = student_email.strip() or str(user.get("email") or "").strip()
        if college_id <= 0 and user.get("college_id") is not None:
            try:
                college_id = int(user["college_id"])
            except (TypeError, ValueError):
                pass
        if classroom_id <= 0 and user.get("classroom_id") is not None:
            try:
                classroom_id = int(user["classroom_id"])
            except (TypeError, ValueError):
                pass
    return prn.strip(), student_name.strip(), student_email.strip(), college_id, classroom_id


@app.get("/api/me")
async def get_authenticated_student_context(request: Request):
    """Hydrate student credentials from the signed CampusOS session cookie."""
    user = _resolve_user_from_request(request)
    if not user:
        return {"authenticated": False}
    return {
        "authenticated": True,
        "role": (user.get("role") or "").strip().lower(),
        "name": str(user.get("name") or "").strip(),
        "email": str(user.get("email") or "").strip(),
        "prn": str(user.get("prn") or "").strip(),
        "college_id": int(user["college_id"]) if user.get("college_id") is not None else 0,
        "classroom_id": int(user["classroom_id"]) if user.get("classroom_id") is not None else 0,
    }


@app.get("/api/health")
async def health_check():
    """Health check endpoint."""
    return {
        "status": "healthy",
        "service": "Attendance AI SaaS Web Backend",
        "llm_model": settings.GROQ_MODEL or settings.GEMINI_MODEL,
        "supabase_configured": bool(settings.SUPABASE_URL and settings.SUPABASE_KEY),
    }


@app.get("/api/config")
async def get_default_config():
    """Returns default student profile and configuration metadata."""
    return {
        "default_student": {
            "name": "demo",
            "email": "demo@gmail.com",
            "college_id": 1,
            "classroom_id": 6,
        },
        "llm": {
            "groq_model": settings.GROQ_MODEL,
            "gemini_model": settings.GEMINI_MODEL,
            "active_provider": "Groq" if settings.GROQ_API_KEY else "Gemini",
        },
        "sample_queries": [
            "What is my overall attendance percentage?",
            "How many classes have I attended vs missed?",
            "Was I present or absent on March 20, 2026?",
            "Who was the teacher for the 01:00 - 02:00 slot on March 19?",
            "Show my attendance summary for March 2026",
            "What is my attendance status for this week?",
            "Am I above the 75% mandatory attendance criteria?",
        ],
    }


@app.post("/api/attendance")
async def get_student_attendance(request: Request, creds: StudentCredentials):
    """Fetch complete attendance records for a student strictly by PRN."""
    prn_clean, student_name_clean, student_email_clean, college_id, classroom_id = _fill_student_from_session(
        request,
        prn=creds.prn,
        student_name=creds.student_name,
        student_email=creds.student_email,
        college_id=creds.college_id,
        classroom_id=creds.classroom_id,
    )
    if (not prn_clean and not student_email_clean) or college_id <= 0 or classroom_id <= 0:
        return JSONResponse(
            status_code=400,
            content={
                "success": False,
                "message": "Student PRN, college_id, and classroom_id are required to load individual attendance.",
            },
        )

    cache_key = get_cache_key(
        college_id, classroom_id, prn_clean, student_email_clean
    )

    try:
        service = AttendanceService()
        data = service.get_attendance(
            student_name=student_name_clean,
            student_email=student_email_clean,
            college_id=college_id,
            classroom_id=classroom_id,
            prn=prn_clean,
        )

        if not data.get("success"):
            return JSONResponse(
                status_code=404,
                content={
                    "success": False,
                    "message": data.get("message", "Attendance records not found"),
                },
            )

        ATTENDANCE_CACHE[cache_key] = data
        _trim_cache(ATTENDANCE_CACHE)
        return data

    except Exception as e:
        logger.exception("Error fetching attendance data")
        return JSONResponse(
            status_code=500,
            content={"success": False, "message": f"Server error: {str(e)}"},
        )


@app.post("/api/chat")
async def chat_with_agent(request: Request, req: ChatRequest):
    """Send user query to the LangChain Attendance Agent."""
    prn_clean, student_name_clean, student_email_clean, college_id, classroom_id = _fill_student_from_session(
        request,
        prn=req.prn,
        student_name=req.student_name,
        student_email=req.student_email,
        college_id=req.college_id,
        classroom_id=req.classroom_id,
    )
    if (not prn_clean and not student_email_clean) or college_id <= 0 or classroom_id <= 0:
        return JSONResponse(
            status_code=400,
            content={
                "success": False,
                "answer": "Please select a student (PRN, college_id, and classroom_id required) to query attendance.",
            },
        )

    student_key = get_cache_key(
        college_id, classroom_id, prn_clean, student_email_clean
    )

    attendance_data = ATTENDANCE_CACHE.get(student_key)

    # If attendance is not cached, fetch it now
    if not attendance_data:
        try:
            service = AttendanceService()
            attendance_data = service.get_attendance(
                student_name=student_name_clean,
                student_email=student_email_clean,
                college_id=college_id,
                classroom_id=classroom_id,
                prn=prn_clean,
            )
            if not attendance_data.get("success"):
                return JSONResponse(
                    status_code=400,
                    content={
                        "success": False,
                        "answer": f"Could not load attendance for PRN {prn_clean}. Please verify student credentials.",
                    },
                )
            ATTENDANCE_CACHE[student_key] = attendance_data
            _trim_cache(ATTENDANCE_CACHE)
        except Exception as e:
            return JSONResponse(
                status_code=500,
                content={
                    "success": False,
                    "answer": f"Error connecting to attendance service: {str(e)}",
                },
            )

    # Retrieve or initialize agent for session
    agent_info = AGENT_CACHE.get(req.session_id)
    if not agent_info or agent_info.get("student_key") != student_key:
        try:
            agent_instance = AttendanceAgent(
                attendance_data=attendance_data,
                session_id=req.session_id,
            )
            AGENT_CACHE[req.session_id] = {
                "agent": agent_instance,
                "student_key": student_key,
            }
            _trim_cache(AGENT_CACHE)
        except Exception as e:
            logger.exception("Failed to initialize Attendance Agent")
            return JSONResponse(
                status_code=500,
                content={
                    "success": False,
                    "answer": f"Could not initialize AI agent: {str(e)}",
                },
            )
    else:
        agent_instance = agent_info["agent"]
        # Update attendance data in case it changed
        agent_instance.attendance_data = attendance_data

    # Query the agent
    try:
        answer = agent_instance.ask(req.question)
        return {
            "success": True,
            "answer": answer,
            "session_id": req.session_id,
        }
    except Exception as e:
        logger.exception("Error executing agent query")
        return JSONResponse(
            status_code=500,
            content={
                "success": False,
                "answer": "Sorry, an error occurred while processing your attendance query.",
            },
        )


@app.post("/api/chat/reset")
async def reset_chat_session(req: ResetChatRequest):
    """Reset session chat memory."""
    if req.session_id in AGENT_CACHE:
        del AGENT_CACHE[req.session_id]
    return {"success": True, "message": f"Session {req.session_id} reset successfully"}


@app.post("/api/forecast")
async def calculate_forecast(req: ForecastRequest):
    """Calculate attendance projections, required classes, and safe bunk buffers."""
    present = req.present
    absent = req.absent
    marked = present + absent
    target = req.target_percentage

    current_pct = round((present / marked * 100), 2) if marked > 0 else 0.0

    classes_needed = 0
    if target < 100:
        numerator = (target * marked) - (100 * present)
        denominator = 100 - target
        if numerator > 0:
            import math
            classes_needed = math.ceil(numerator / denominator)
    elif target == 100:
        classes_needed = 0 if absent == 0 else -1

    safe_skips = 0
    if target > 0 and current_pct >= target:
        numerator_skip = (100 * present) - (target * marked)
        import math
        safe_skips = max(0, math.floor(numerator_skip / target))

    milestones = []
    for milestone_target in [75.0, 80.0, 85.0, 90.0, 95.0]:
        m_needed = 0
        if milestone_target < 100:
            num = (milestone_target * marked) - (100 * present)
            den = 100 - milestone_target
            if num > 0:
                import math
                m_needed = math.ceil(num / den)
        
        m_skips = 0
        if current_pct >= milestone_target:
            num_skip = (100 * present) - (milestone_target * marked)
            import math
            m_skips = max(0, math.floor(num_skip / milestone_target))

        milestones.append({
            "target": milestone_target,
            "status": "Achieved" if current_pct >= milestone_target else "Target",
            "classes_needed": m_needed,
            "safe_skips": m_skips,
        })

    return {
        "current_percentage": current_pct,
        "present": present,
        "absent": absent,
        "total_marked": marked,
        "target_percentage": target,
        "classes_needed_to_reach_target": classes_needed,
        "safe_skips_allowed": safe_skips,
        "milestones": milestones,
        "status_grade": (
            "Excellent" if current_pct >= 85 else
            "Good (Above Criteria)" if current_pct >= 75 else
            "Warning (At Risk)" if current_pct >= 65 else
            "Critical (Shortage)"
        ),
    }


@app.get("/api/analytics")
async def get_analytics(
    request: Request,
    prn: str = Query(default=""),
    student_name: str = Query(default=""),
    student_email: str = Query(default=""),
    college_id: int = Query(default=0),
    classroom_id: int = Query(default=0),
):
    """Compute rich statistical analytics for charts and dashboard cards."""
    prn_clean, student_name_clean, student_email_clean, college_id, classroom_id = _fill_student_from_session(
        request,
        prn=prn,
        student_name=student_name,
        student_email=student_email,
        college_id=college_id,
        classroom_id=classroom_id,
    )
    if (not prn_clean and not student_email_clean) or college_id <= 0 or classroom_id <= 0:
        raise HTTPException(
            status_code=400,
            detail="Student PRN, college_id, and classroom_id are required.",
        )

    cache_key = get_cache_key(college_id, classroom_id, prn_clean, student_email_clean)
    data = ATTENDANCE_CACHE.get(cache_key)

    if not data:
        service = AttendanceService()
        data = service.get_attendance(
            student_name=student_name_clean,
            student_email=student_email_clean,
            college_id=college_id,
            classroom_id=classroom_id,
            prn=prn_clean,
        )
        if data.get("success"):
            ATTENDANCE_CACHE[cache_key] = data
            _trim_cache(ATTENDANCE_CACHE)

    if not data or not data.get("success"):
        raise HTTPException(status_code=404, detail="Student attendance data not found")

    attendance = data.get("attendance", {})
    summary = data.get("summary", {})

    teacher_stats: Dict[str, Dict[str, int]] = {}
    day_stats: Dict[str, Dict[str, int]] = {
        "Monday": {"present": 0, "absent": 0},
        "Tuesday": {"present": 0, "absent": 0},
        "Wednesday": {"present": 0, "absent": 0},
        "Thursday": {"present": 0, "absent": 0},
        "Friday": {"present": 0, "absent": 0},
        "Saturday": {"present": 0, "absent": 0},
        "Sunday": {"present": 0, "absent": 0},
    }
    monthly_stats: Dict[str, Dict[str, int]] = {}

    sorted_dates = sorted(attendance.keys())

    from datetime import datetime
    for date_str in sorted_dates:
        day_record = attendance[date_str]
        slots = day_record.get("slots", [])

        try:
            dt = datetime.strptime(date_str, "%Y-%m-%d")
            day_name = dt.strftime("%A")
            month_key = dt.strftime("%b %Y")
        except Exception:
            day_name = "Unknown"
            month_key = "Other"

        if month_key not in monthly_stats:
            monthly_stats[month_key] = {"present": 0, "absent": 0, "total": 0}

        for s in slots:
            status = s.get("status", "").lower()
            teacher = (s.get("teacher") or "Unassigned").strip()
            if not teacher or teacher == "-":
                teacher = "Unassigned"

            if teacher not in teacher_stats:
                teacher_stats[teacher] = {"present": 0, "absent": 0, "total": 0}

            if status == "present":
                teacher_stats[teacher]["present"] += 1
                teacher_stats[teacher]["total"] += 1
                monthly_stats[month_key]["present"] += 1
                monthly_stats[month_key]["total"] += 1
                if day_name in day_stats:
                    day_stats[day_name]["present"] += 1
            elif status == "absent":
                teacher_stats[teacher]["absent"] += 1
                teacher_stats[teacher]["total"] += 1
                monthly_stats[month_key]["absent"] += 1
                monthly_stats[month_key]["total"] += 1
                if day_name in day_stats:
                    day_stats[day_name]["absent"] += 1

    teachers_list = []
    for t_name, t_data in teacher_stats.items():
        total = t_data["total"]
        pct = round((t_data["present"] / total * 100), 1) if total > 0 else 0
        teachers_list.append({
            "teacher": t_name,
            "present": t_data["present"],
            "absent": t_data["absent"],
            "total": total,
            "percentage": pct,
        })
    teachers_list.sort(key=lambda x: x["total"], reverse=True)

    current_streak = 0
    max_present_streak = 0
    temp_streak = 0
    for d in sorted_dates:
        d_slots = attendance[d].get("slots", [])
        day_all_present = len(d_slots) > 0 and all(slot.get("status") == "present" for slot in d_slots)
        if day_all_present:
            temp_streak += 1
            max_present_streak = max(max_present_streak, temp_streak)
        else:
            temp_streak = 0

    for d in reversed(sorted_dates):
        d_slots = attendance[d].get("slots", [])
        if len(d_slots) > 0 and all(slot.get("status") == "present" for slot in d_slots):
            current_streak += 1
        else:
            break

    return {
        "summary": summary,
        "teachers": teachers_list,
        "day_of_week": day_stats,
        "monthly_trend": [
            {
                "month": m,
                "present": val["present"],
                "absent": val["absent"],
                "percentage": round(val["present"] / val["total"] * 100, 1) if val["total"] > 0 else 0,
            }
            for m, val in monthly_stats.items()
        ],
        "streaks": {
            "current_streak_days": current_streak,
            "max_present_streak_days": max_present_streak,
        },
        "total_days_recorded": len(attendance),
    }


# Static files mount
web_dir = Path(__file__).resolve().parent
css_dir = web_dir / "css"
js_dir = web_dir / "js"

css_dir.mkdir(parents=True, exist_ok=True)
js_dir.mkdir(parents=True, exist_ok=True)

app.mount("/css", StaticFiles(directory=str(css_dir)), name="css")
app.mount("/js", StaticFiles(directory=str(js_dir)), name="js")


@app.get("/")
async def serve_index():
    """Serves the single SaaS HTML application page."""
    index_file = web_dir / "index.html"
    if not index_file.exists():
        raise HTTPException(status_code=404, detail="index.html not found in web directory")
    return FileResponse(str(index_file))


if __name__ == "__main__":
    import uvicorn
    port = int(os.getenv("PORT", "8000"))
    reload_enabled = os.getenv("RELOAD", "false").strip().lower() in {"1", "true", "yes"}
    uvicorn.run("app:app", host="0.0.0.0", port=port, reload=reload_enabled, app_dir=str(web_dir))
