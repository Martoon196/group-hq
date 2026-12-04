"""Walkthroughs and practice exercises for signed-in sales staff."""
from fastapi import APIRouter, Depends, HTTPException, Request
from fastapi.responses import FileResponse, HTMLResponse

from .. import config
from ..auth import require_user
from ..models import User
from ..templating import render

router = APIRouter(prefix="/desk/training")

LESSONS = {
    "get-started": {
        "title": "Get into your sales desk",
        "minutes": 10,
        "summary": "Set up your login, find your brand and open your first practice lead.",
    },
    "compliance": {
        "title": "Compliance for calls, deals and donations",
        "minutes": 35,
        "summary": "Check contact permissions, record investor conversations safely, and know when to hand a decision to the right person.",
    },
    "work-a-lead": {
        "title": "Work a lead from start to finish",
        "minutes": 25,
        "summary": "Read the timeline, log a call and take a follow-up from open to done.",
    },
    "practice": {
        "title": "Practise and review your work",
        "minutes": 15,
        "summary": "Work through an investor enquiry and review what the CRM recorded under your name.",
    },
}

SCREENSHOTS = config.APP_DIR / "training_screenshots"
OWNER_SCREENSHOTS = {"17-staff-access.jpg", "18-team-activity.jpg"}


@router.get("", response_class=HTMLResponse)
def training_home(request: Request, user: User = Depends(require_user)):
    return render(request, "training/index.html", {"user": user, "section": "training", "lessons": LESSONS})


@router.get("/screenshots/{filename}")
def screenshot(filename: str, user: User = Depends(require_user)):
    path = SCREENSHOTS / filename
    if path.name != filename or path.suffix != ".jpg" or not path.is_file():
        raise HTTPException(status_code=404)
    if filename in OWNER_SCREENSHOTS and not user.is_admin:
        raise HTTPException(status_code=403)
    return FileResponse(path, media_type="image/jpeg")


@router.get("/{lesson}", response_class=HTMLResponse)
def training_lesson(lesson: str, request: Request, user: User = Depends(require_user)):
    if lesson not in LESSONS:
        raise HTTPException(status_code=404)
    browse_order = list(LESSONS)
    index = browse_order.index(lesson)
    return render(request, "training/lesson.html", {
        "user": user,
        "section": "training",
        "lessons": LESSONS,
        "lesson": lesson,
        "number": index + 1,
        "next_lesson": browse_order[index + 1] if index + 1 < len(browse_order) else None,
    })
