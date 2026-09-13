from fastapi import FastAPI, APIRouter, HTTPException, Query, Depends
from fastapi.responses import StreamingResponse
from dotenv import load_dotenv
from pathlib import Path
ROOT_DIR = Path(__file__).parent
load_dotenv(ROOT_DIR / '.env')

from starlette.middleware.cors import CORSMiddleware
from motor.motor_asyncio import AsyncIOMotorClient
import os
import logging
import asyncio
from pathlib import Path
from pydantic import BaseModel, Field
from typing import List, Optional, Dict, Any
import uuid
from datetime import datetime, timezone, timedelta
from emergentintegrations.llm.chat import LlmChat, UserMessage, TextDelta, StreamDone
from jwt_middleware import get_current_user
import gamification_service
import categorization_service
from discover_travel_service import TravelService
from discover_food_service import FoodRecommendationService
from insights_service import WeeklyReviewService, DailyInsightsService, CommandCenterService

ROOT_DIR = Path(__file__).parent

mongo_url = os.environ['MONGO_URL']
client = AsyncIOMotorClient(mongo_url)
db = client[os.environ['DB_NAME']]
EMERGENT_LLM_KEY = os.environ.get('EMERGENT_LLM_KEY', '')

# Legacy demo user ID - only used for seeding initial demo data
DEMO_USER = "alex"

app = FastAPI()
api_router = APIRouter(prefix="/api")

logging.basicConfig(level=logging.INFO, format='%(asctime)s - %(name)s - %(levelname)s - %(message)s')
logger = logging.getLogger(__name__)


def now_iso() -> str:
    return datetime.now(timezone.utc).isoformat()


def sanitize_mongo_doc(doc: dict) -> dict:
    """Remove MongoDB _id from document before returning to client."""
    doc.pop("_id", None)
    return doc


# ============ MODELS ============
class MoodEntry(BaseModel):
    id: str = Field(default_factory=lambda: str(uuid.uuid4()))
    user_id: str = DEMO_USER
    mood: str  # great/good/okay/bad/terrible
    energy: int = 50
    stress: int = 50
    motivation: int = 50
    note: Optional[str] = ""
    created_at: str = Field(default_factory=now_iso)


class Expense(BaseModel):
    id: str = Field(default_factory=lambda: str(uuid.uuid4()))
    user_id: str = DEMO_USER
    amount: float
    category: str  # food/transport/entertainment/education/misc
    merchant: Optional[str] = ""
    note: Optional[str] = ""
    created_at: str = Field(default_factory=now_iso)


class JournalEntry(BaseModel):
    id: str = Field(default_factory=lambda: str(uuid.uuid4()))
    user_id: str = DEMO_USER
    text: str
    sentiment: Optional[str] = None  # positive/neutral/negative
    sentiment_score: Optional[float] = None
    created_at: str = Field(default_factory=now_iso)


class Goal(BaseModel):
    id: str = Field(default_factory=lambda: str(uuid.uuid4()))
    user_id: str = DEMO_USER
    title: str
    target: float
    current: float = 0
    unit: str = "%"
    deadline: Optional[str] = None
    status: str = "active"  # active/missed/done
    created_at: str = Field(default_factory=now_iso)


class BudgetCategory(BaseModel):
    id: str = Field(default_factory=lambda: str(uuid.uuid4()))
    user_id: str = DEMO_USER
    name: str
    allocated: float
    spent: float = 0


class Subscription(BaseModel):
    id: str = Field(default_factory=lambda: str(uuid.uuid4()))
    user_id: str = DEMO_USER
    name: str
    amount: float
    renews_on: str
    icon: str = "credit-card"


class SavingsGoal(BaseModel):
    id: str = Field(default_factory=lambda: str(uuid.uuid4()))
    user_id: str = DEMO_USER
    name: str
    target: float
    saved: float = 0
    emoji: str = "🎯"


class SplitBill(BaseModel):
    id: str = Field(default_factory=lambda: str(uuid.uuid4()))
    user_id: str = DEMO_USER
    title: str
    total: float
    with_person: str
    you_paid: float
    owes_you: float


class SleepEntry(BaseModel):
    id: str = Field(default_factory=lambda: str(uuid.uuid4()))
    user_id: str = DEMO_USER
    hours: float
    quality: str = "good"  # good/ok/poor
    date: str = Field(default_factory=now_iso)


class ChatMessage(BaseModel):
    id: str = Field(default_factory=lambda: str(uuid.uuid4()))
    user_id: str = DEMO_USER
    buddy: str  # finance/wellness/discover/helper
    role: str  # user/assistant
    content: str
    created_at: str = Field(default_factory=now_iso)


class UserProfile(BaseModel):
    user_id: str = DEMO_USER
    name: str = "Alex"
    monthly_income: float = 16000
    streak_days: int = 0  # computed on read from mood entries
    avatar_initial: str = "A"
    onboarded: bool = False
    your_pattern: Dict[str, Any] = Field(default_factory=dict)
    emergency_contact: Optional[str] = None  # phone number or name for SOS/notify


class Task(BaseModel):
    id: str = Field(default_factory=lambda: str(uuid.uuid4()))
    user_id: str = DEMO_USER
    title: str
    target_minutes: int = 60
    progress: int = 0  # 0..100
    status: str = "active"  # active/done
    created_at: str = Field(default_factory=now_iso)
    completed_at: Optional[str] = None


class TaskSession(BaseModel):
    id: str = Field(default_factory=lambda: str(uuid.uuid4()))
    task_id: str
    user_id: str = DEMO_USER
    started_at: str = Field(default_factory=now_iso)
    ended_at: Optional[str] = None
    elapsed_seconds: int = 0
    comment: str = ""


class Exercise(BaseModel):
    id: str = Field(default_factory=lambda: str(uuid.uuid4()))
    user_id: str = DEMO_USER
    name: str
    body_part: str = "full"  # upper / lower / full / cardio
    target_minutes: int = 30
    progress: int = 0  # 0..100
    status: str = "active"
    created_at: str = Field(default_factory=now_iso)


class ExerciseSession(BaseModel):
    id: str = Field(default_factory=lambda: str(uuid.uuid4()))
    exercise_id: str
    user_id: str = DEMO_USER
    started_at: str = Field(default_factory=now_iso)
    ended_at: Optional[str] = None
    elapsed_seconds: int = 0
    comment: str = ""


# ============ SEED ============
async def seed_demo_data():
    """Seed demo data once for user 'alex' (idempotent for profile & tasks)."""
    if await db.budget_categories.count_documents({"user_id": DEMO_USER}) == 0:
        await _seed_main()
    if not await db.user_profiles.find_one({"user_id": DEMO_USER}):
        await db.user_profiles.insert_one(UserProfile().model_dump())
    if await db.tasks.count_documents({"user_id": DEMO_USER}) == 0:
        defaults = [
            {"title": "Study Math chapter 4", "target_minutes": 90, "progress": 40},
            {"title": "Read 20 pages", "target_minutes": 30, "progress": 70},
            {"title": "Workout", "target_minutes": 45, "progress": 0},
        ]
        for t in defaults:
            await db.tasks.insert_one(Task(user_id=DEMO_USER, **t).model_dump())


async def _seed_main():
    cats = [
        {"name": "Food", "allocated": 6000, "spent": 4230},
        {"name": "Transport", "allocated": 3000, "spent": 1650},
        {"name": "Entertainment", "allocated": 2000, "spent": 1200},
        {"name": "Education", "allocated": 4000, "spent": 2800},
        {"name": "Miscellaneous", "allocated": 1000, "spent": 520},
    ]
    for c in cats:
        await db.budget_categories.insert_one(BudgetCategory(user_id=DEMO_USER, **c).model_dump())

    subs = [
        {"name": "Spotify Student", "amount": 59, "renews_on": "2026-02-15", "icon": "music"},
        {"name": "Netflix (shared)", "amount": 199, "renews_on": "2026-02-22", "icon": "tv"},
        {"name": "ChatGPT Plus", "amount": 1650, "renews_on": "2026-03-01", "icon": "sparkles"},
        {"name": "Notion AI", "amount": 800, "renews_on": "2026-02-28", "icon": "book"},
    ]
    for s in subs:
        await db.subscriptions.insert_one(Subscription(user_id=DEMO_USER, **s).model_dump())

    sg = [
        {"name": "New Laptop", "target": 65000, "saved": 18500, "emoji": "💻"},
        {"name": "Study Abroad", "target": 200000, "saved": 42000, "emoji": "✈️"},
        {"name": "Emergency Fund", "target": 30000, "saved": 21000, "emoji": "🛡️"},
    ]
    for s in sg:
        await db.savings_goals.insert_one(SavingsGoal(user_id=DEMO_USER, **s).model_dump())

    splits = [
        {"title": "Pizza night", "total": 800, "with_person": "Rohan", "you_paid": 800, "owes_you": 400},
        {"title": "Uber to college", "total": 220, "with_person": "Priya", "you_paid": 0, "owes_you": -110},
        {"title": "Library prints", "total": 60, "with_person": "Aman", "you_paid": 60, "owes_you": 30},
    ]
    for s in splits:
        await db.split_bills.insert_one(SplitBill(user_id=DEMO_USER, **s).model_dump())

    goals = [
        {"title": "Study 4 hrs/day", "target": 100, "current": 75, "unit": "%"},
        {"title": "Sleep before 12am", "target": 100, "current": 40, "unit": "%", "status": "missed"},
        {"title": "Gym 3x/week", "target": 100, "current": 66, "unit": "%"},
        {"title": "Save ₹500/week", "target": 100, "current": 85, "unit": "%"},
    ]
    for g in goals:
        await db.goals.insert_one(Goal(user_id=DEMO_USER, **g).model_dump())

    # Sleep history for last 7 days
    for i in range(7):
        h = [7.5, 6.2, 5.5, 8.0, 6.5, 7.2, 6.8][i]
        q = "good" if h >= 7 else ("ok" if h >= 6 else "poor")
        d = (datetime.now(timezone.utc) - timedelta(days=6 - i)).isoformat()
        await db.sleep_entries.insert_one(SleepEntry(user_id=DEMO_USER, hours=h, quality=q, date=d).model_dump())

    # mood history
    moods = ["good", "okay", "great", "good", "bad", "good", "great"]
    for i, m in enumerate(moods):
        await db.mood_entries.insert_one(MoodEntry(
            user_id=DEMO_USER, mood=m, energy=60 + i, stress=70 - i * 5,
            motivation=60 + i, note="",
            created_at=(datetime.now(timezone.utc) - timedelta(days=6 - i)).isoformat()
        ).model_dump())

    # expenses
    today_exp = [
        {"amount": 60, "category": "food", "merchant": "Mess Express", "note": "lunch"},
        {"amount": 40, "category": "transport", "merchant": "Metro", "note": "to college"},
        {"amount": 80, "category": "food", "merchant": "Roll Zone", "note": "snack"},
    ]
    for e in today_exp:
        await db.expenses.insert_one(Expense(user_id=DEMO_USER, **e).model_dump())

    # profile (only if missing)
    if not await db.user_profiles.find_one({"user_id": DEMO_USER}):
        await db.user_profiles.insert_one(UserProfile().model_dump())

    # default daily tasks
    if await db.tasks.count_documents({"user_id": DEMO_USER}) == 0:
        defaults = [
            {"title": "Study Math chapter 4", "target_minutes": 90, "progress": 40},
            {"title": "Read 20 pages", "target_minutes": 30, "progress": 70},
            {"title": "Workout", "target_minutes": 45, "progress": 0},
        ]
        for t in defaults:
            await db.tasks.insert_one(Task(user_id=DEMO_USER, **t).model_dump())

    # profile (only if missing)
    if not await db.user_profiles.find_one({"user_id": DEMO_USER}):
        await db.user_profiles.insert_one(UserProfile().model_dump())

    # default daily tasks
    if await db.tasks.count_documents({"user_id": DEMO_USER}) == 0:
        defaults = [
            {"title": "Study Math chapter 4", "target_minutes": 90, "progress": 40},
            {"title": "Read 20 pages", "target_minutes": 30, "progress": 70},
            {"title": "Workout", "target_minutes": 45, "progress": 0},
        ]
        for t in defaults:
            await db.tasks.insert_one(Task(user_id=DEMO_USER, **t).model_dump())


@app.on_event("startup")
async def on_startup():
    # Ensure unique index on users.email for auth
    await db.users.create_index("email", unique=True, sparse=True)
    # Ensure indexes for categorization rules
    await categorization_service.ensure_indexes(db)
    await seed_demo_data()


@app.on_event("shutdown")
async def shutdown_db_client():
    client.close()


# ============ HELPERS ============
async def list_docs(coll, user_id, limit=200, sort_field=None):
    cursor = db[coll].find({"user_id": user_id}, {"_id": 0})
    if sort_field:
        cursor = cursor.sort(sort_field, -1)
    return await cursor.to_list(limit)


def detect_category(text: str) -> str:
    t = (text or "").lower()
    if any(k in t for k in ["pizza", "burger", "mess", "food", "lunch", "dinner", "snack", "coffee", "tea", "thali"]):
        return "food"
    if any(k in t for k in ["uber", "ola", "metro", "bus", "auto", "taxi", "fuel", "petrol", "ride"]):
        return "transport"
    if any(k in t for k in ["movie", "netflix", "game", "concert", "ticket"]):
        return "entertainment"
    if any(k in t for k in ["book", "course", "udemy", "stationery", "tuition", "print"]):
        return "education"
    return "misc"


def simple_sentiment(text: str) -> tuple[str, float]:
    t = (text or "").lower()
    pos = sum(1 for w in ["happy", "great", "good", "love", "calm", "excited", "grateful", "proud", "joy"] if w in t)
    neg = sum(1 for w in ["sad", "stress", "tired", "anxious", "angry", "overwhelm", "bad", "hate", "lonely", "burnout"] if w in t)
    score = (pos - neg) / max(pos + neg, 1)
    if score > 0.2:
        return "positive", score
    if score < -0.2:
        return "negative", score
    return "neutral", score


# ============ MOOD ============
@api_router.post("/mood")
async def create_mood(entry: MoodEntry, user_id: str = Depends(get_current_user)):
    entry.user_id = user_id
    await db.mood_entries.insert_one(entry.model_dump())
    # Award gamification XP for mood check-in
    await gamification_service.award_xp(user_id, "mood_checkin")
    # Invalidate weekly insights cache
    asyncio.create_task(WeeklyReviewService(db).invalidate_cache(user_id))
    return entry


@api_router.get("/mood")
async def get_moods(limit: int = 30, user_id: str = Depends(get_current_user)):
    return await list_docs("mood_entries", user_id=user_id, limit=limit, sort_field="created_at")


# ============ EXPENSES ============
@api_router.post("/expenses")
async def create_expense(e: Expense, user_id: str = Depends(get_current_user)):
    if e.amount <= 0:
        raise HTTPException(400, "Amount must be greater than 0")
    e.user_id = user_id
    if not e.category or e.category == "auto":
        category, is_misc = await categorization_service.categorize_expense(
            db, user_id, e.merchant or "", e.note or ""
        )
        e.category = category
    else:
        is_misc = False
    await db.expenses.insert_one(e.model_dump())
    # update budget spent — upsert so expenses always track even without a pre-created category
    result = await db.budget_categories.update_one(
        {"user_id": user_id, "name": {"$regex": f"^{e.category}$", "$options": "i"}},
        {"$inc": {"spent": e.amount}},
    )
    # If no matching budget category exists, create one with allocated=0 so it appears in dashboard
    if result.matched_count == 0:
        auto_cat = BudgetCategory(user_id=user_id, name=e.category.capitalize(), allocated=0, spent=e.amount)
        await db.budget_categories.insert_one(auto_cat.model_dump())
    # Award gamification XP for expense log
    await gamification_service.award_xp(user_id, "expense_log")
    # Invalidate weekly insights cache
    asyncio.create_task(WeeklyReviewService(db).invalidate_cache(user_id))
    result = e.model_dump()
    result["needs_confirmation"] = is_misc
    return result


@api_router.get("/expenses")
async def get_expenses(limit: int = 50, user_id: str = Depends(get_current_user)):
    return await list_docs("expenses", user_id=user_id, limit=limit, sort_field="created_at")


@api_router.post("/expenses/categorize")
async def categorize(payload: Dict[str, str], user_id: str = Depends(get_current_user)):
    text = payload.get("text", "")
    return {"category": detect_category(text)}


@api_router.post("/expenses/{expense_id}/recategorize")
async def recategorize_expense(expense_id: str, payload: Dict[str, str], user_id: str = Depends(get_current_user)):
    """
    Recategorize an expense and store the correction as a user-specific rule.
    The new category will be applied to future expenses from the same merchant.
    """
    new_category = (payload.get("category") or "").strip()
    if not new_category:
        raise HTTPException(400, "Category is required")

    # Find the expense
    expense = await db.expenses.find_one({"id": expense_id, "user_id": user_id}, {"_id": 0})
    if not expense:
        raise HTTPException(404, "Expense not found")

    old_category = expense.get("category", "misc")
    merchant = expense.get("merchant", "")

    # Update expense category
    await db.expenses.update_one(
        {"id": expense_id, "user_id": user_id},
        {"$set": {"category": new_category}}
    )

    # Update budget: decrement old category, increment new category
    if old_category != new_category:
        amount = expense.get("amount", 0)
        await db.budget_categories.update_one(
            {"user_id": user_id, "name": {"$regex": f"^{old_category}$", "$options": "i"}},
            {"$inc": {"spent": -amount}},
        )
        await db.budget_categories.update_one(
            {"user_id": user_id, "name": {"$regex": f"^{new_category}$", "$options": "i"}},
            {"$inc": {"spent": amount}},
        )

    # Store the correction as a user-specific rule (if merchant is present)
    rule_result = {"success": False, "reason": "No merchant name"}
    if merchant and merchant.strip():
        rule_result = await categorization_service.store_category_rule(db, user_id, merchant, new_category)

    return {
        "id": expense_id,
        "category": new_category,
        "previous_category": old_category,
        "rule_stored": rule_result.get("success", False),
        "rule_action": rule_result.get("action"),
        "rule_reason": rule_result.get("reason"),
    }


# ============ JOURNAL ============
@api_router.post("/journal")
async def create_journal(j: JournalEntry, user_id: str = Depends(get_current_user)):
    j.user_id = user_id
    sent, score = simple_sentiment(j.text)
    j.sentiment = sent
    j.sentiment_score = score
    await db.journal_entries.insert_one(j.model_dump())
    # Award gamification XP for journal entry
    await gamification_service.award_xp(user_id, "journal_entry")
    return j


@api_router.get("/journal")
async def get_journals(limit: int = 30, user_id: str = Depends(get_current_user)):
    return await list_docs("journal_entries", user_id=user_id, limit=limit, sort_field="created_at")


@api_router.get("/journal/weekly")
async def journal_weekly(user_id: str = Depends(get_current_user)):
    entries = await db.journal_entries.find({"user_id": user_id}, {"_id": 0}).sort("created_at", -1).to_list(50)
    # bucket last 7 days with sentiment proportions
    today = datetime.now(timezone.utc).date()
    out = []
    for i in range(7):
        d = today - timedelta(days=6 - i)
        day_entries = [e for e in entries if datetime.fromisoformat(e["created_at"]).date() == d]
        total = len(day_entries)
        if total > 0:
            pos = sum(1 for e in day_entries if e.get("sentiment") == "positive")
            neg = sum(1 for e in day_entries if e.get("sentiment") == "negative")
            neu = total - pos - neg
            out.append({
                "day": d.strftime("%a"),
                "positive": round(pos / total, 2),
                "negative": round(neg / total, 2),
                "neutral": round(neu / total, 2),
                "count": total,
            })
        else:
            out.append({"day": d.strftime("%a"), "positive": 0, "negative": 0, "neutral": 0, "count": 0})
    return out


# ============ GOALS ============
@api_router.get("/goals")
async def get_goals(user_id: str = Depends(get_current_user)):
    return await db.goals.find(
        {"user_id": user_id, "status": {"$ne": "done"}}, {"_id": 0}
    ).to_list(200)


@api_router.post("/goals")
async def create_goal(g: Goal, user_id: str = Depends(get_current_user)):
    g.user_id = user_id
    await db.goals.insert_one(g.model_dump())
    return g


@api_router.patch("/goals/{goal_id}")
async def update_goal(goal_id: str, payload: Dict[str, Any], user_id: str = Depends(get_current_user)):
    payload.pop("id", None)
    payload.pop("user_id", None)
    if "status" in payload:
        payload["updated_at"] = now_iso()
    await db.goals.update_one({"id": goal_id, "user_id": user_id}, {"$set": payload})
    doc = await db.goals.find_one({"id": goal_id}, {"_id": 0})
    return doc


@api_router.delete("/goals/{goal_id}")
async def delete_goal(goal_id: str, user_id: str = Depends(get_current_user)):
    res = await db.goals.delete_one({"id": goal_id, "user_id": user_id})
    if res.deleted_count == 0:
        raise HTTPException(404, "Goal not found")
    return {"deleted": res.deleted_count}


# ============ HISTORY ============
@api_router.get("/history")
async def get_history(user_id: str = Depends(get_current_user), range: str = "all"):
    """Get archived tasks and done goals, sorted by completion date."""
    # Get archived tasks
    tasks = await db.tasks.find(
        {"user_id": user_id, "status": "archived"}, {"_id": 0}
    ).to_list(200)
    # Get done goals
    goals = await db.goals.find(
        {"user_id": user_id, "status": "done"}, {"_id": 0}
    ).to_list(200)
    # Combine and sort by completion/update date descending
    items = []
    for t in tasks:
        items.append({
            "type": "task",
            "title": t["title"],
            "completed_at": t.get("updated_at", t.get("completed_at", t["created_at"])),
            "progress": t.get("progress", 100),
        })
    for g in goals:
        items.append({
            "type": "goal",
            "title": g["title"],
            "completed_at": g.get("updated_at", g["created_at"]),
            "progress": 100,
        })
    items.sort(key=lambda x: x["completed_at"], reverse=True)
    # Apply time filter
    if range != "all":
        try:
            days = int(range.replace("d", ""))
            cutoff = (datetime.now(timezone.utc) - timedelta(days=days)).isoformat()
            items = [i for i in items if i["completed_at"] >= cutoff]
        except (ValueError, TypeError):
            pass
    return items


# ============ BUDGET ============
@api_router.get("/budget")
async def get_budget(user_id: str = Depends(get_current_user)):
    cats = await list_docs("budget_categories", user_id=user_id)
    total_alloc = sum(c["allocated"] for c in cats)
    total_spent = sum(c["spent"] for c in cats)
    # Get monthly income for "money left" calculation
    profile = await db.user_profiles.find_one({"user_id": user_id}, {"_id": 0})
    monthly_income = profile.get("monthly_income", 0) if profile else 0
    return {
        "categories": cats,
        "total_allocated": total_alloc,
        "total_spent": total_spent,
        "remaining": monthly_income - total_spent if monthly_income > 0 else max(total_alloc - total_spent, 0),
        "budget_remaining": total_alloc - total_spent,
        "monthly_income": monthly_income,
        "percent_used": round(total_spent / total_alloc * 100, 1) if total_alloc else 0,
    }


@api_router.patch("/budget/{cat_id}")
async def update_budget(cat_id: str, payload: Dict[str, Any], user_id: str = Depends(get_current_user)):
    payload.pop("id", None); payload.pop("user_id", None)
    await db.budget_categories.update_one({"id": cat_id, "user_id": user_id}, {"$set": payload})
    return await db.budget_categories.find_one({"id": cat_id}, {"_id": 0})


@api_router.post("/budget")
async def create_budget_category(payload: Dict[str, Any], user_id: str = Depends(get_current_user)):
    name = (payload.get("name") or "").strip()
    if not name:
        raise HTTPException(400, "Name required")
    allocated = float(payload.get("allocated") or 0)
    if allocated < 0:
        raise HTTPException(400, "Allocated amount cannot be negative")
    cat = BudgetCategory(user_id=user_id, name=name, allocated=allocated, spent=0)
    await db.budget_categories.insert_one(cat.model_dump())
    return cat


@api_router.delete("/budget/{cat_id}")
async def delete_budget_category(cat_id: str, user_id: str = Depends(get_current_user)):
    res = await db.budget_categories.delete_one({"id": cat_id, "user_id": user_id})
    return {"deleted": res.deleted_count}


# ============ SUBSCRIPTIONS / SAVINGS / SPLITS ============
@api_router.get("/subscriptions")
async def get_subs(user_id: str = Depends(get_current_user)):
    subs = await list_docs("subscriptions", user_id=user_id)
    total = sum(s["amount"] for s in subs)
    return {"items": subs, "monthly_total": total}


@api_router.post("/subscriptions")
async def create_subscription(payload: Dict[str, Any], user_id: str = Depends(get_current_user)):
    name = (payload.get("name") or "").strip()
    if not name:
        raise HTTPException(400, "Name required")
    amount = float(payload.get("amount") or 0)
    renews_on = (payload.get("renews_on") or "").strip()
    icon = (payload.get("icon") or "credit-card").strip()
    sub = Subscription(user_id=user_id, name=name, amount=amount, renews_on=renews_on, icon=icon)
    await db.subscriptions.insert_one(sub.model_dump())
    return sub


@api_router.delete("/subscriptions/{sub_id}")
async def delete_subscription(sub_id: str, user_id: str = Depends(get_current_user)):
    res = await db.subscriptions.delete_one({"id": sub_id, "user_id": user_id})
    if res.deleted_count == 0:
        raise HTTPException(404, "Subscription not found")
    return {"deleted": res.deleted_count}


@api_router.get("/savings")
async def get_savings(user_id: str = Depends(get_current_user)):
    return await list_docs("savings_goals", user_id=user_id)


@api_router.post("/savings")
async def create_savings_goal(payload: Dict[str, Any], user_id: str = Depends(get_current_user)):
    name = (payload.get("name") or "").strip()
    if not name:
        raise HTTPException(400, "Name required")
    target = float(payload.get("target") or 0)
    saved = float(payload.get("saved") or 0)
    if target < 0:
        raise HTTPException(400, "Target amount cannot be negative")
    if saved < 0:
        raise HTTPException(400, "Saved amount cannot be negative")
    emoji = (payload.get("emoji") or "🎯").strip()
    goal = SavingsGoal(user_id=user_id, name=name, target=target, saved=saved, emoji=emoji)
    await db.savings_goals.insert_one(goal.model_dump())
    return goal


@api_router.delete("/savings/{goal_id}")
async def delete_savings_goal(goal_id: str, user_id: str = Depends(get_current_user)):
    res = await db.savings_goals.delete_one({"id": goal_id, "user_id": user_id})
    if res.deleted_count == 0:
        raise HTTPException(404, "Savings goal not found")
    return {"deleted": res.deleted_count}


@api_router.get("/splits")
async def get_splits(user_id: str = Depends(get_current_user)):
    items = await list_docs("split_bills", user_id=user_id)
    net = sum(s["owes_you"] for s in items)
    return {"items": items, "net_balance": net}


@api_router.post("/splits")
async def create_split_bill(payload: Dict[str, Any], user_id: str = Depends(get_current_user)):
    title = (payload.get("title") or "").strip()
    if not title:
        raise HTTPException(400, "Title required")
    total = float(payload.get("total") or 0)
    with_person = (payload.get("with_person") or "").strip()
    you_paid = float(payload.get("you_paid") or 0)
    owes_you = float(payload.get("owes_you") or 0)
    split = SplitBill(user_id=user_id, title=title, total=total, with_person=with_person, you_paid=you_paid, owes_you=owes_you)
    await db.split_bills.insert_one(split.model_dump())
    return split


@api_router.delete("/splits/{split_id}")
async def delete_split_bill(split_id: str, user_id: str = Depends(get_current_user)):
    res = await db.split_bills.delete_one({"id": split_id, "user_id": user_id})
    if res.deleted_count == 0:
        raise HTTPException(404, "Split bill not found")
    return {"deleted": res.deleted_count}


# ============ WELLNESS ============
@api_router.get("/wellness/scores")
async def wellness_scores(user_id: str = Depends(get_current_user)):
    moods = await db.mood_entries.find({"user_id": user_id}, {"_id": 0}).sort("created_at", -1).to_list(7)
    sleeps = await db.sleep_entries.find({"user_id": user_id}, {"_id": 0}).sort("date", -1).to_list(7)
    avg_sleep = sum(s["hours"] for s in sleeps) / max(len(sleeps), 1) if sleeps else 7
    avg_stress = sum(m.get("stress", 50) for m in moods) / max(len(moods), 1) if moods else 50
    sleep_score = round(min(100, (avg_sleep / 8) * 100))
    stress_score = round(100 - avg_stress)
    burnout_score = round((sleep_score + stress_score) / 2)
    return {
        "sleep_score": sleep_score,
        "stress_score": stress_score,
        "burnout_score": burnout_score,
        "avg_sleep_hours": round(avg_sleep, 1),
        "streak_days": await compute_streak(user_id),
    }


@api_router.get("/sleep/weekly")
async def sleep_weekly(user_id: str = Depends(get_current_user)):
    sleeps = await db.sleep_entries.find({"user_id": user_id}, {"_id": 0}).sort("date", 1).to_list(7)
    out = []
    for s in sleeps:
        d = datetime.fromisoformat(s["date"]).strftime("%a")
        out.append({"day": d, "hours": s["hours"], "quality": s["quality"]})
    return out


@api_router.post("/sleep")
async def add_sleep(s: SleepEntry, user_id: str = Depends(get_current_user)):
    if s.hours < 0 or s.hours > 24:
        raise HTTPException(400, "Hours must be between 0 and 24")
    s.user_id = user_id
    await db.sleep_entries.insert_one(s.model_dump())
    return s


@api_router.post("/sleep/bedtime-goal")
async def set_bedtime_goal(payload: Dict[str, Any], user_id: str = Depends(get_current_user)):
    """Set user's bedtime goal preference (e.g. '10:30pm', '11:00pm', '11:30pm')."""
    time_str = (payload.get("time") or "").strip()
    if not time_str:
        raise HTTPException(400, "Bedtime time is required")
    doc = {
        "user_id": user_id,
        "time": time_str,
        "updated_at": now_iso(),
    }
    await db.bedtime_goals.update_one(
        {"user_id": user_id},
        {"$set": doc},
        upsert=True,
    )
    return {"success": True, "bedtime_goal": time_str, "message": f"Bedtime goal set to {time_str}"}


@api_router.get("/sleep/bedtime-goal")
async def get_bedtime_goal(user_id: str = Depends(get_current_user)):
    """Get user's current bedtime goal."""
    doc = await db.bedtime_goals.find_one({"user_id": user_id}, {"_id": 0})
    if not doc:
        return {"bedtime_goal": None}
    return {"bedtime_goal": doc.get("time")}


@api_router.post("/wellness/phq2")
async def submit_phq2(payload: Dict[str, Any], user_id: str = Depends(get_current_user)):
    """Submit PHQ-2 questionnaire (2 questions, each scored 0-3). Generate AI response card."""
    q1 = int(payload.get("q1", 0))
    q2 = int(payload.get("q2", 0))
    if not (0 <= q1 <= 3 and 0 <= q2 <= 3):
        raise HTTPException(400, "Scores must be 0-3")
    total = q1 + q2

    # Persist the submission
    entry = {
        "id": str(uuid.uuid4()),
        "user_id": user_id,
        "q1": q1,
        "q2": q2,
        "total": total,
        "created_at": now_iso(),
    }
    await db.phq2_entries.insert_one(entry)

    # Generate AI response card based on score
    severity = "minimal" if total <= 2 else ("mild" if total <= 4 else "moderate-to-severe")
    try:
        sys_prompt = (
            "You are a compassionate wellness companion. The user just completed a PHQ-2 screening. "
            "Respond with EXACTLY this JSON shape and nothing else: "
            '{"title":"...","text":"..."}. '
            "Title should be warm and supportive (max 8 words). "
            "Text should be empathetic advice (max 40 words). "
            "Do NOT diagnose. Encourage professional help if score >= 3."
        )
        user_msg = f"PHQ-2 total score: {total}/6 (severity: {severity}). Q1 (interest/pleasure): {q1}, Q2 (feeling down): {q2}."
        chat = LlmChat(
            api_key=EMERGENT_LLM_KEY,
            session_id=f"{user_id}-phq2-{entry['id']}",
            system_message=sys_prompt,
            buddy_type="wellness",
        ).with_model("groq", "qwen/qwen3.8-27b")
        full = ""
        async for ev in chat.stream_message(UserMessage(text=user_msg)):
            if isinstance(ev, TextDelta):
                full += ev.content
            elif isinstance(ev, StreamDone):
                break
        import json as _json, re as _re
        m = _re.search(r"\{.*\}", full, _re.DOTALL)
        if m:
            card = _json.loads(m.group())
            card["kind"] = "phq2_response"
            card["score"] = total
            card["severity"] = severity
            entry["ai_card"] = card
            await db.phq2_entries.update_one({"id": entry["id"]}, {"$set": {"ai_card": card}})
            return {**entry, "_id": None}
    except Exception as e:
        logger.warning(f"PHQ-2 AI card generation failed: {e}")

    # Fallback card
    if total <= 2:
        card = {"kind": "phq2_response", "title": "You're doing well", "text": "Your responses suggest minimal concerns. Keep nurturing your wellbeing with daily self-care.", "score": total, "severity": severity}
    elif total <= 4:
        card = {"kind": "phq2_response", "title": "Let's take care of you", "text": "Consider talking to a counselor if these feelings persist. Small steps like journaling and sleep hygiene can help.", "score": total, "severity": severity}
    else:
        card = {"kind": "phq2_response", "title": "You deserve support", "text": "Please reach out to a counselor or trusted person. You don't have to carry this alone. Campus services are free.", "score": total, "severity": severity}
    entry["ai_card"] = card
    return {**entry, "_id": None}


@api_router.get("/focus/today")
async def focus_sessions_today(user_id: str = Depends(get_current_user)):
    """Get count of completed task sessions (Pomodoro-style) today."""
    today = datetime.now(timezone.utc)
    today_start = today.replace(hour=0, minute=0, second=0, microsecond=0).isoformat()
    sessions = await db.task_sessions.find(
        {"user_id": user_id, "started_at": {"$gte": today_start}, "ended_at": {"$ne": None}},
        {"_id": 0},
    ).to_list(200)
    return {"count": len(sessions), "total_minutes": sum(s.get("elapsed_seconds", 0) for s in sessions) // 60}


@api_router.get("/wellness/social-summary")
async def social_connections(user_id: str = Depends(get_current_user)):
    """Get user's social connections summary for the Wellness Buddy Social tab."""
    groups = await db.study_groups.find({"members": {"$in": [user_id]}}, {"_id": 0}).to_list(20)
    # Count unique members across groups (excluding self)
    all_members = set()
    for g in groups:
        for m in g.get("members", []):
            if m != user_id:
                all_members.add(m)
    # Get upcoming events/challenges
    challenges = await db.community_challenges.find({"status": "active"}, {"_id": 0}).to_list(5)
    return {
        "connections_this_week": len(all_members),
        "groups": [{"name": g.get("name", ""), "member_count": len(g.get("members", []))} for g in groups[:5]],
        "upcoming_events": [{"name": c.get("title", ""), "deadline": c.get("end_date", "")} for c in challenges[:3]],
    }


@api_router.get("/wellness/activity-overview")
async def wellness_activity_overview(user_id: str = Depends(get_current_user)):
    """Intelligent wellness activity overview pulling from ALL domains:
    moods, journals, sleep, exercises, focus sessions, check-ins."""
    today = datetime.now(timezone.utc)
    seven_days_ago = (today - timedelta(days=7)).isoformat()
    today_start = today.replace(hour=0, minute=0, second=0, microsecond=0).isoformat()

    # Fetch all relevant data concurrently
    (moods, journals, sleep_entries, exercises_list, exercise_sessions_7d,
     focus_sessions_7d, focus_today) = await asyncio.gather(
        db.mood_entries.find({"user_id": user_id, "created_at": {"$gte": seven_days_ago}}, {"_id": 0}).to_list(100),
        db.journal_entries.find({"user_id": user_id, "created_at": {"$gte": seven_days_ago}}, {"_id": 0}).to_list(100),
        db.sleep_entries.find({"user_id": user_id, "created_at": {"$gte": seven_days_ago}}, {"_id": 0}).to_list(50),
        db.exercises.find({"user_id": user_id}, {"_id": 0}).to_list(100),
        db.exercise_sessions.find({"user_id": user_id, "started_at": {"$gte": seven_days_ago}, "ended_at": {"$ne": None}}, {"_id": 0}).to_list(200),
        db.task_sessions.find({"user_id": user_id, "started_at": {"$gte": seven_days_ago}, "ended_at": {"$ne": None}}, {"_id": 0}).to_list(200),
        db.task_sessions.find({"user_id": user_id, "started_at": {"$gte": today_start}, "ended_at": {"$ne": None}}, {"_id": 0}).to_list(100),
    )

    # Compute category minutes for the bar graph
    # Movement: exercise sessions + exercises with progress
    exercise_mins = sum(s.get("elapsed_seconds", 0) for s in exercise_sessions_7d) // 60
    progress_mins = sum(int(e.get("target_minutes", 0) * e.get("progress", 0) / 100) for e in exercises_list if e.get("progress", 0) > 0)
    movement_mins = max(exercise_mins, progress_mins)

    # Focus: task/pomodoro sessions
    focus_mins = sum(s.get("elapsed_seconds", 0) for s in focus_sessions_7d) // 60
    focus_today_mins = sum(s.get("elapsed_seconds", 0) for s in focus_today) // 60

    # Mindfulness: journal entries (approx 5 min each) + mood check-ins (approx 2 min each)
    mindfulness_mins = len(journals) * 5 + len(moods) * 2

    # Rest: sleep hours converted to quality score (good sleep = restful)
    rest_mins = sum(s.get("hours", 0) for s in sleep_entries) * 60 // 7  # avg daily rest in minutes (scaled)

    # Compute today's total active minutes
    today_exercise_mins = sum(
        s.get("elapsed_seconds", 0) for s in exercise_sessions_7d
        if s.get("started_at", "") >= today_start
    ) // 60
    today_total = today_exercise_mins + focus_today_mins + (len([m for m in moods if m.get("created_at", "") >= today_start]) * 2)

    # Stress and mood context
    avg_stress = sum(m.get("stress", 50) for m in moods) / len(moods) if moods else 50
    avg_energy = sum(m.get("energy", 50) for m in moods) / len(moods) if moods else 50
    avg_sleep_hours = sum(s.get("hours", 7) for s in sleep_entries) / len(sleep_entries) if sleep_entries else 0

    # Build intelligent recommendation based on data
    suggestion = None
    if avg_stress > 70:
        suggestion = {"type": "calm", "text": "Your stress has been high this week. Try a breathing exercise or walk outdoors."}
    elif avg_energy < 40:
        suggestion = {"type": "rest", "text": "Low energy detected. Consider a power nap or sleep earlier tonight."}
    elif focus_mins < 60:
        suggestion = {"type": "focus", "text": "Low focus time this week. Try a 25-min Pomodoro session to build momentum."}
    elif movement_mins < 30:
        suggestion = {"type": "movement", "text": "You've been sedentary this week. A 10-min stretch or walk can boost mood."}
    elif len(journals) == 0:
        suggestion = {"type": "reflect", "text": "No journals this week. Writing 3 sentences about your day helps process stress."}

    return {
        "weekly_chart": {
            "movement": movement_mins,
            "focus": focus_mins,
            "mindfulness": mindfulness_mins,
            "rest": min(rest_mins, 120),  # cap display at 2h
        },
        "today_minutes": today_total,
        "focus_today": {"sessions": len(focus_today), "minutes": focus_today_mins},
        "context": {
            "avg_stress": round(avg_stress),
            "avg_energy": round(avg_energy),
            "avg_sleep_hours": round(avg_sleep_hours, 1),
            "moods_logged": len(moods),
            "journals_logged": len(journals),
            "exercises_completed": len([e for e in exercises_list if e.get("progress", 0) >= 100]),
        },
        "suggestion": suggestion,
    }


@api_router.get("/mood/weekly")
async def mood_weekly(user_id: str = Depends(get_current_user)):
    moods = await db.mood_entries.find({"user_id": user_id}, {"_id": 0}).sort("created_at", 1).to_list(7)
    return [{"day": datetime.fromisoformat(m["created_at"]).strftime("%a"), "mood": m["mood"],
             "stress": m.get("stress", 50)} for m in moods]


# ============ EXERCISES (physical wellbeing) ============
@api_router.get("/exercises")
async def get_exercises(user_id: str = Depends(get_current_user)):
    return await db.exercises.find({"user_id": user_id}, {"_id": 0}).sort("created_at", -1).to_list(100)


@api_router.post("/exercises")
async def create_exercise(payload: Dict[str, Any], user_id: str = Depends(get_current_user)):
    name = (payload.get("name") or "").strip()
    if not name:
        raise HTTPException(400, "Name required")
    e = Exercise(
        user_id=user_id, name=name,
        body_part=payload.get("body_part") or "full",
        target_minutes=int(payload.get("target_minutes") or 30),
    )
    await db.exercises.insert_one(e.model_dump())
    return e


@api_router.patch("/exercises/{eid}")
async def update_exercise(eid: str, payload: Dict[str, Any], user_id: str = Depends(get_current_user)):
    payload.pop("id", None); payload.pop("user_id", None)
    if "progress" in payload:
        payload["progress"] = max(0, min(100, int(payload["progress"])))
        payload["status"] = "done" if payload["progress"] >= 100 else "active"
    await db.exercises.update_one({"id": eid, "user_id": user_id}, {"$set": payload})
    return await db.exercises.find_one({"id": eid}, {"_id": 0})


@api_router.delete("/exercises/{eid}")
async def delete_exercise(eid: str, user_id: str = Depends(get_current_user)):
    await db.exercises.delete_one({"id": eid, "user_id": user_id})
    await db.exercise_sessions.delete_many({"exercise_id": eid, "user_id": user_id})
    return {"deleted": 1}


@api_router.post("/exercises/{eid}/start")
async def start_exercise_session(eid: str, user_id: str = Depends(get_current_user)):
    await db.exercise_sessions.update_many(
        {"exercise_id": eid, "user_id": user_id, "ended_at": None},
        {"$set": {"ended_at": now_iso()}},
    )
    s = ExerciseSession(exercise_id=eid, user_id=user_id)
    await db.exercise_sessions.insert_one(s.model_dump())
    return s


@api_router.post("/exercises/{eid}/stop")
async def stop_exercise_session(eid: str, payload: Dict[str, Any], user_id: str = Depends(get_current_user)):
    open_s = await db.exercise_sessions.find_one(
        {"exercise_id": eid, "user_id": user_id, "ended_at": None},
        {"_id": 0}, sort=[("started_at", -1)],
    )
    if not open_s:
        raise HTTPException(404, "No active session")
    ended = now_iso()
    started_dt = datetime.fromisoformat(open_s["started_at"])
    elapsed = int((datetime.fromisoformat(ended) - started_dt).total_seconds())
    comment = (payload.get("comment") or "").strip()
    await db.exercise_sessions.update_one(
        {"id": open_s["id"]},
        {"$set": {"ended_at": ended, "elapsed_seconds": elapsed, "comment": comment}},
    )
    return {**open_s, "ended_at": ended, "elapsed_seconds": elapsed, "comment": comment}


@api_router.get("/exercises/{eid}/sessions")
async def get_exercise_sessions(eid: str, user_id: str = Depends(get_current_user)):
    sessions = await db.exercise_sessions.find(
        {"exercise_id": eid, "user_id": user_id}, {"_id": 0}
    ).sort("started_at", -1).to_list(100)
    total = sum(s.get("elapsed_seconds", 0) for s in sessions)
    active = next((s for s in sessions if not s.get("ended_at")), None)
    return {"sessions": sessions, "total_seconds": total, "active": active}


@api_router.get("/exercises/summary")
async def exercises_summary(user_id: str = Depends(get_current_user)):
    """Today's snapshot: total active minutes, sedentary warning, upper/lower split (last 7d)."""
    today = datetime.now(timezone.utc)
    today_start = today.replace(hour=0, minute=0, second=0, microsecond=0).isoformat()
    sessions = await db.exercise_sessions.find(
        {"user_id": user_id, "started_at": {"$gte": today_start}, "ended_at": {"$ne": None}}, {"_id": 0},
    ).to_list(200)
    today_minutes_sessions = sum(s.get("elapsed_seconds", 0) for s in sessions) // 60

    # Also count today's exercises that have progress > 0 (manual tracking)
    all_exercises = await db.exercises.find({"user_id": user_id}, {"_id": 0}).to_list(100)
    today_minutes_progress = sum(
        int(e.get("target_minutes", 0) * e.get("progress", 0) / 100)
        for e in all_exercises if e.get("progress", 0) > 0
    )
    today_minutes = max(today_minutes_sessions, today_minutes_progress)

    # last 7 days upper vs lower vs full — from sessions
    since = (today - timedelta(days=7)).isoformat()
    last7 = await db.exercise_sessions.find(
        {"user_id": user_id, "started_at": {"$gte": since}, "ended_at": {"$ne": None}}, {"_id": 0},
    ).to_list(500)
    ex_ids = {s["exercise_id"] for s in last7}
    exs = await db.exercises.find({"id": {"$in": list(ex_ids)}, "user_id": user_id}, {"_id": 0}).to_list(100)
    bp = {e["id"]: e.get("body_part", "full") for e in exs}
    by_part = {"upper": 0, "lower": 0, "cardio": 0, "full": 0}
    for s in last7:
        part = bp.get(s["exercise_id"], "full")
        by_part[part] = by_part.get(part, 0) + s.get("elapsed_seconds", 0) // 60

    # Also add minutes from exercises with progress > 0 that have NO sessions in last 7 days
    session_exercise_ids = {s["exercise_id"] for s in last7}
    for e in all_exercises:
        if e["id"] not in session_exercise_ids and e.get("progress", 0) > 0:
            part = e.get("body_part", "full")
            mins = int(e.get("target_minutes", 0) * e.get("progress", 0) / 100)
            by_part[part] = by_part.get(part, 0) + mins

    # sedentary: less than 20 minutes today is "sedentary warning"
    sedentary = today_minutes < 20
    balanced = by_part["upper"] > 0 and by_part["lower"] > 0
    return {
        "today_minutes": today_minutes,
        "sedentary": sedentary,
        "sedentary_warning": "You've been sedentary today — try a quick 10-min walk." if sedentary else "Great — you've moved enough today.",
        "by_part_7d": by_part,
        "balanced_7d": balanced,
        "imbalance_note": None if balanced else "You haven't covered both upper and lower body this week. Add the missing group tomorrow.",
    }


# ============ SAFETY (Safe Night) ============
@api_router.post("/safety/notify-contact")
async def notify_contact(payload: Dict[str, Any], user_id: str = Depends(get_current_user)):
    """Send a safety notification to the user's emergency contact with location."""
    profile = await db.user_profiles.find_one({"user_id": user_id}, {"_id": 0})
    contact = (profile or {}).get("emergency_contact")
    if not contact:
        raise HTTPException(400, "No emergency contact configured. Please set one in your Profile.")
    lat = payload.get("lat")
    lng = payload.get("lng")
    location_text = f"https://maps.google.com/?q={lat},{lng}" if lat and lng else "Location unavailable"
    # In production, this would send an SMS/push notification
    # For now, log and return success
    logger.info(f"Safety notify for {user_id}: contact={contact}, location={location_text}")
    await db.safety_notifications.insert_one({
        "id": str(uuid.uuid4()),
        "user_id": user_id,
        "contact": contact,
        "location": location_text,
        "created_at": now_iso(),
    })
    return {"status": "sent", "contact": contact, "message": f"Location shared with {contact}"}


# ============ ROUTINE (dynamic habits) ============
@api_router.get("/routine/habits")
async def routine_habits(user_id: str = Depends(get_current_user)):
    """Compute habit consistency from real data for last 7 days."""
    today = datetime.now(timezone.utc)
    since = today - timedelta(days=7)
    since_iso = since.isoformat()

    sleeps = await db.sleep_entries.find({"user_id": user_id}, {"_id": 0}).sort("date", -1).to_list(7)
    journals = await db.journal_entries.find(
        {"user_id": user_id, "created_at": {"$gte": since_iso}}, {"_id": 0},
    ).to_list(100)
    exercises = await db.exercise_sessions.find(
        {"user_id": user_id, "started_at": {"$gte": since_iso}, "ended_at": {"$ne": None}}, {"_id": 0},
    ).to_list(200)
    moods = await db.mood_entries.find(
        {"user_id": user_id, "created_at": {"$gte": since_iso}}, {"_id": 0},
    ).to_list(50)

    days_with_sleep_7h = len([s for s in sleeps if s.get("hours", 0) >= 7])
    exercise_days = len({datetime.fromisoformat(s["started_at"]).date() for s in exercises})
    journal_days = len({datetime.fromisoformat(j["created_at"]).date() for j in journals})
    checkin_days = len({datetime.fromisoformat(m["created_at"]).date() for m in moods})

    return [
        {"habit": "7+ hour sleep", "value": round(days_with_sleep_7h / 7 * 100)},
        {"habit": "Exercise", "value": round(exercise_days / 7 * 100)},
        {"habit": "Daily journal", "value": round(journal_days / 7 * 100)},
        {"habit": "Daily check-in", "value": round(checkin_days / 7 * 100)},
    ]


# ============ WELLNESS AI CARDS ============
async def _generate_wellness_cards(card_kind: str, user_id: str) -> List[Dict[str, str]]:
    """Use Wellness Buddy (Claude) to produce 2 short personalized cards.

    Falls back to safe defaults on any error so the UI never blocks.
    """
    profile = await db.user_profiles.find_one({"user_id": user_id}, {"_id": 0}) or {}
    pattern = profile.get("your_pattern", {}) or {}
    moods = await db.mood_entries.find({"user_id": user_id}, {"_id": 0}).sort("created_at", -1).to_list(7)
    tasks = await db.tasks.find({"user_id": user_id}, {"_id": 0}).to_list(20)
    goals = await db.goals.find({"user_id": user_id}, {"_id": 0}).to_list(20)
    sleeps = await db.sleep_entries.find({"user_id": user_id}, {"_id": 0}).sort("date", -1).to_list(7)

    user_name = profile.get("name", "User")
    context = {
        "pattern": pattern,
        "recent_moods": [{"mood": m["mood"], "stress": m.get("stress", 50)} for m in moods[:5]],
        "active_tasks": [{"title": t["title"], "progress": t["progress"]} for t in tasks if t.get("status") != "done"][:5],
        "goals": [{"title": g["title"], "current": g["current"], "status": g["status"]} for g in goals][:5],
        "avg_sleep": round(sum(s["hours"] for s in sleeps) / max(len(sleeps), 1), 1) if sleeps else 7,
    }
    kind_hint = {
        "stress": "two short cards: one MOTIVATIONAL (encouragement), one PRACTICAL (a doable 5-min plan).",
        "routine": "two short cards: one habit insight, one tiny next-step plan.",
    }.get(card_kind, "two helpful cards.")
    sys = (
        "You are Wellness Buddy. Respond with EXACTLY this JSON shape and nothing else: "
        '[{"kind":"motivational","title":"...","text":"..."},{"kind":"plan","title":"...","text":"..."}]. '
        f"Each text <= 30 words. Speak warmly to {user_name}. Use the user's saved pattern and recent data."
    )
    user_msg = f"Context: {context}\nWrite {kind_hint}"
    try:
        chat = LlmChat(
            api_key=EMERGENT_LLM_KEY,
            session_id=f"{user_id}-wellness-cards-{card_kind}",
            system_message=sys,
            buddy_type="wellness",
        ).with_model("groq", "qwen/qwen3.8-27b")
        full = ""
        async for ev in chat.stream_message(UserMessage(text=user_msg)):
            if isinstance(ev, TextDelta):
                full += ev.content
            elif isinstance(ev, StreamDone):
                break
        import json as _json, re as _re
        # extract JSON array
        m = _re.search(r"\[.*\]", full, _re.DOTALL)
        if m:
            data = _json.loads(m.group(0))
            if isinstance(data, list) and len(data) >= 1:
                return data[:2]
    except Exception as e:
        logger.warning(f"wellness cards generation failed: {e}")
    # fallback
    return [
        {"kind": "motivational", "title": "You're doing better than you think",
         "text": "Tiny wins compound. One small step in the next hour beats a perfect plan tomorrow."},
        {"kind": "plan", "title": "5-min reset",
         "text": "Stand up, drink water, 10 slow breaths, write one line in your journal. Then resume."},
    ]


@api_router.get("/wellness/cards")
async def wellness_cards(kind: str = "stress", user_id: str = Depends(get_current_user)):
    return await _generate_wellness_cards(kind, user_id)


# ============ MESS MENU & FOOD PREFERENCES ============
@api_router.get("/discover/mess-menu")
async def get_mess_menu(user_id: str = Depends(get_current_user)):
    """Get today's mess menu and subscription info."""
    from datetime import datetime
    today_day = datetime.now(timezone.utc).strftime("%A").lower()  # monday, tuesday, etc.
    menu = await db.mess_menus.find_one({"user_id": user_id, "day": today_day}, {"_id": 0})
    subscription = await db.mess_subscriptions.find_one({"user_id": user_id}, {"_id": 0})
    all_menus = await db.mess_menus.find({"user_id": user_id}, {"_id": 0}).to_list(7)
    return {
        "today": menu,
        "today_day": today_day,
        "subscription": subscription,
        "weekly_menus": all_menus,
    }


@api_router.post("/discover/mess-menu")
async def set_mess_menu(payload: Dict[str, Any], user_id: str = Depends(get_current_user)):
    """Set mess menu for a specific day and meal."""
    day = (payload.get("day") or "").strip().lower()
    meal = (payload.get("meal") or "").strip().lower()  # breakfast, lunch, dinner
    items = payload.get("items") or []
    price = float(payload.get("price") or 0)
    if not day or not meal:
        raise HTTPException(400, "Day and meal type required")
    await db.mess_menus.update_one(
        {"user_id": user_id, "day": day, "meal": meal},
        {"$set": {"user_id": user_id, "day": day, "meal": meal, "items": items, "price": price, "updated_at": now_iso()}},
        upsert=True,
    )
    return {"status": "saved", "day": day, "meal": meal}


@api_router.post("/discover/mess-subscription")
async def set_mess_subscription(payload: Dict[str, Any], user_id: str = Depends(get_current_user)):
    """Configure mess subscription (monthly or per-meal)."""
    sub_type = payload.get("type", "monthly")  # "monthly" or "per_meal"
    monthly_cost = float(payload.get("monthly_cost") or 0)
    per_meal_cost = float(payload.get("per_meal_cost") or 0)
    mess_name = (payload.get("mess_name") or "").strip()
    await db.mess_subscriptions.update_one(
        {"user_id": user_id},
        {"$set": {
            "user_id": user_id,
            "type": sub_type,
            "monthly_cost": monthly_cost,
            "per_meal_cost": per_meal_cost,
            "mess_name": mess_name,
            "updated_at": now_iso(),
        }},
        upsert=True,
    )
    # Auto-create/update a "Mess" budget category if monthly subscription
    if sub_type == "monthly" and monthly_cost > 0:
        existing = await db.budget_categories.find_one({"user_id": user_id, "name": {"$regex": "^mess$", "$options": "i"}})
        if not existing:
            cat = BudgetCategory(user_id=user_id, name="Mess", allocated=monthly_cost, spent=0)
            await db.budget_categories.insert_one(cat.model_dump())
        else:
            await db.budget_categories.update_one({"id": existing["id"]}, {"$set": {"allocated": monthly_cost}})
    return {"status": "saved", "type": sub_type}


@api_router.get("/discover/food-preferences")
async def get_food_preferences(user_id: str = Depends(get_current_user)):
    """Get user's food preferences."""
    prefs = await db.user_food_preferences.find_one({"user_id": user_id}, {"_id": 0})
    return prefs or {"dietary": "any", "budget_per_meal": 100, "cuisines": [], "allergies": []}


@api_router.post("/discover/food-preferences")
async def set_food_preferences(payload: Dict[str, Any], user_id: str = Depends(get_current_user)):
    """Save user's food preferences."""
    prefs = {
        "user_id": user_id,
        "dietary": payload.get("dietary", "any"),  # veg, non-veg, vegan, jain, any
        "budget_per_meal": float(payload.get("budget_per_meal") or 100),
        "cuisines": payload.get("cuisines") or [],  # north_indian, south_indian, chinese, street_food, continental
        "allergies": payload.get("allergies") or [],  # nuts, dairy, gluten
        "updated_at": now_iso(),
    }
    await db.user_food_preferences.update_one(
        {"user_id": user_id}, {"$set": prefs}, upsert=True,
    )
    return prefs


# ============ DISCOVER (static seed) ============
@api_router.get("/discover/food")
async def discover_food(user_id: str = Depends(get_current_user)):
    """Return AI-powered personalized food recommendations for the user."""
    food_service = FoodRecommendationService(db)
    recommendations = await food_service.get_recommendations(user_id)
    if not recommendations:
        return {"items": [], "error": "Unable to fetch recommendations. Please try again."}
    return {"items": recommendations, "error": None}


@api_router.get("/discover/travel")
async def discover_travel(user_id: str = Depends(get_current_user)):
    """Return travel route options based on user's saved places."""
    places = await db.saved_places.find({"user_id": user_id}, {"_id": 0}).to_list(20)
    # If user has saved places, use first two as default route; otherwise fallback
    default_from = "Hostel"
    default_to = "College"
    if len(places) >= 2:
        default_from = places[0].get("name", "Hostel")
        default_to = places[1].get("name", "College")

    # Route options (will be API-driven in future; mock for now with cost/time proportional to distance)
    routes = [
        {"mode": "Metro", "cost": 30, "time": "25 min", "icon": "train", "safe": True, "eco": True},
        {"mode": "Cycle", "cost": 0, "time": "40 min", "icon": "bike", "safe": True, "eco": True},
        {"mode": "Rideshare", "cost": 120, "time": "18 min", "icon": "car", "safe": True, "eco": False},
        {"mode": "Walk", "cost": 0, "time": "55 min", "icon": "footprints", "safe": False, "eco": True},
        {"mode": "Auto", "cost": 60, "time": "20 min", "icon": "car", "safe": True, "eco": False},
    ]
    return {"routes": routes, "from": default_from, "to": default_to, "saved_places": places}


@api_router.post("/discover/routes")
async def discover_routes(payload: Dict[str, Any], user_id: str = Depends(get_current_user)):
    """AI-powered route comparison between any two Indian locations."""
    source = (payload.get("from") or "").strip()
    destination = (payload.get("to") or "").strip()
    if not source or not destination:
        raise HTTPException(400, "Source and destination required")

    travel_service = TravelService(db)
    routes = await travel_service.get_routes(source, destination, user_id)
    places = await db.saved_places.find({"user_id": user_id}, {"_id": 0}).to_list(20)

    return {"routes": routes, "from": source, "to": destination, "saved_places": places}


@api_router.get("/discover/saved-places")
async def get_saved_places(user_id: str = Depends(get_current_user)):
    """Get user's saved locations."""
    places = await db.saved_places.find({"user_id": user_id}, {"_id": 0}).to_list(20)
    return places


@api_router.post("/discover/saved-places")
async def add_saved_place(payload: Dict[str, Any], user_id: str = Depends(get_current_user)):
    """Add a saved location."""
    name = (payload.get("name") or "").strip()
    if not name:
        raise HTTPException(400, "Place name required")
    place = {
        "id": str(uuid.uuid4()),
        "user_id": user_id,
        "name": name,
        "address": (payload.get("address") or "").strip(),
        "type": payload.get("type", "other"),  # hostel, college, library, market, hospital, other
        "created_at": now_iso(),
    }
    await db.saved_places.insert_one(place)
    return sanitize_mongo_doc(place)


@api_router.delete("/discover/saved-places/{place_id}")
async def delete_saved_place(place_id: str, user_id: str = Depends(get_current_user)):
    """Delete a saved location."""
    res = await db.saved_places.delete_one({"id": place_id, "user_id": user_id})
    return {"deleted": res.deleted_count}


@api_router.get("/discover/snacks")
async def discover_snacks(user_id: str = Depends(get_current_user)):
    """Return snack suggestions filtered by user food preferences."""
    prefs = await db.user_food_preferences.find_one({"user_id": user_id}, {"_id": 0})
    dietary = (prefs or {}).get("dietary", "any")

    all_snacks = [
        {"name": "Almonds + Banana", "nutrition": 9, "budget": 8, "tag": "Brain food", "dietary": "vegan", "time": "anytime"},
        {"name": "Roasted Chana", "nutrition": 8, "budget": 10, "tag": "Protein", "dietary": "vegan", "time": "morning"},
        {"name": "Dark Chocolate", "nutrition": 7, "budget": 6, "tag": "Focus", "dietary": "veg", "time": "afternoon"},
        {"name": "Greek Yogurt", "nutrition": 9, "budget": 5, "tag": "Calm", "dietary": "veg", "time": "evening"},
        {"name": "Egg Sandwich", "nutrition": 8, "budget": 7, "tag": "Energy", "dietary": "non-veg", "time": "morning"},
        {"name": "Peanut Butter Toast", "nutrition": 8, "budget": 9, "tag": "Sustain", "dietary": "vegan", "time": "anytime"},
        {"name": "Makhana", "nutrition": 7, "budget": 9, "tag": "Light", "dietary": "veg", "time": "evening"},
        {"name": "Fruit Chaat", "nutrition": 9, "budget": 8, "tag": "Refresh", "dietary": "vegan", "time": "afternoon"},
    ]

    # Filter by dietary preference
    if dietary == "veg":
        all_snacks = [s for s in all_snacks if s["dietary"] in ("veg", "vegan")]
    elif dietary == "vegan":
        all_snacks = [s for s in all_snacks if s["dietary"] == "vegan"]

    # Time-of-day awareness
    hour = datetime.now(timezone.utc).hour
    if hour < 11:
        all_snacks.sort(key=lambda s: 0 if s["time"] in ("morning", "anytime") else 1)
    elif hour < 16:
        all_snacks.sort(key=lambda s: 0 if s["time"] in ("afternoon", "anytime") else 1)
    else:
        all_snacks.sort(key=lambda s: 0 if s["time"] in ("evening", "anytime") else 1)

    return all_snacks[:6]


@api_router.get("/discover/activities")
async def discover_activities(user_id: str = Depends(get_current_user)):
    """Return activity suggestions based on user's current stress/energy levels."""
    # Check latest mood to personalize
    latest_mood = await db.mood_entries.find_one(
        {"user_id": user_id}, {"_id": 0}, sort=[("created_at", -1)]
    )
    stress = (latest_mood or {}).get("stress", 50)
    energy = (latest_mood or {}).get("energy", 50)

    all_activities = [
        {"name": "5-min stretch", "duration": "5 min", "type": "movement", "for_stress": True, "for_low_energy": False},
        {"name": "Box breathing", "duration": "3 min", "type": "calm", "for_stress": True, "for_low_energy": False},
        {"name": "Quick sketch", "duration": "10 min", "type": "creative", "for_stress": False, "for_low_energy": False},
        {"name": "Walk outdoors", "duration": "15 min", "type": "movement", "for_stress": True, "for_low_energy": True},
        {"name": "Power nap", "duration": "20 min", "type": "rest", "for_stress": False, "for_low_energy": True},
        {"name": "Journaling", "duration": "10 min", "type": "reflect", "for_stress": True, "for_low_energy": False},
        {"name": "Dance break", "duration": "5 min", "type": "movement", "for_stress": True, "for_low_energy": True},
        {"name": "Gratitude list", "duration": "3 min", "type": "reflect", "for_stress": False, "for_low_energy": False},
    ]

    # Prioritize based on stress/energy
    if stress > 65:
        all_activities.sort(key=lambda a: 0 if a["for_stress"] else 1)
    elif energy < 40:
        all_activities.sort(key=lambda a: 0 if a["for_low_energy"] else 1)

    return all_activities[:6]


@api_router.get("/discover/campus")
async def discover_campus(user_id: str = Depends(get_current_user)):
    """Return campus resources — user-configurable via DB, with defaults."""
    user_resources = await db.campus_resources.find({"user_id": user_id}, {"_id": 0}).to_list(20)
    if user_resources:
        return user_resources
    # Default resources (seeded) — realistic Indian college data
    return [
        {"name": "Counseling Center", "type": "wellness", "available": True, "hours": "9 AM - 6 PM Mon-Sat", "contact": "1800-599-0019 (iCall Helpline)"},
        {"name": "Peer Tutoring", "type": "study", "available": True, "hours": "10 AM - 6 PM Mon-Fri", "contact": "Dept. Office Ext. 2040"},
        {"name": "Mess/Canteen", "type": "aid", "available": True, "hours": "7:30 AM - 10 PM", "contact": "Ext. 1050"},
        {"name": "Financial Aid Office", "type": "aid", "available": True, "hours": "10 AM - 5 PM Mon-Fri", "contact": "Ext. 3020"},
        {"name": "Library", "type": "study", "available": True, "hours": "8 AM - 10 PM", "contact": "Ext. 1010"},
        {"name": "Health Center", "type": "wellness", "available": True, "hours": "24/7 Emergency", "contact": "108 (Ambulance) / Ext. 1234"},
        {"name": "Student Helpline", "type": "wellness", "available": True, "hours": "24/7", "contact": "9820466726 (AASRA)"},
    ]


@api_router.post("/discover/campus")
async def add_campus_resource(payload: Dict[str, Any], user_id: str = Depends(get_current_user)):
    """Add a custom campus resource."""
    name = (payload.get("name") or "").strip()
    if not name:
        raise HTTPException(400, "Resource name required")
    resource = {
        "id": str(uuid.uuid4()),
        "user_id": user_id,
        "name": name,
        "type": payload.get("type", "other"),
        "available": payload.get("available", True),
        "hours": (payload.get("hours") or "").strip(),
        "contact": (payload.get("contact") or "").strip(),
        "created_at": now_iso(),
    }
    await db.campus_resources.insert_one(resource)
    return sanitize_mongo_doc(resource)


@api_router.delete("/discover/campus/{resource_id}")
async def delete_campus_resource(resource_id: str, user_id: str = Depends(get_current_user)):
    """Remove a campus resource."""
    res = await db.campus_resources.delete_one({"id": resource_id, "user_id": user_id})
    return {"deleted": res.deleted_count}


# ============ PROFILE ============
async def compute_streak(user_id: str) -> int:
    """Count consecutive days ending today or yesterday with at least one mood entry."""
    moods = await db.mood_entries.find(
        {"user_id": user_id}, {"_id": 0, "created_at": 1}
    ).sort("created_at", -1).to_list(400)
    if not moods:
        return 0
    dates = sorted({datetime.fromisoformat(m["created_at"]).date() for m in moods}, reverse=True)
    today = datetime.now(timezone.utc).date()
    if (today - dates[0]).days > 1:
        return 0
    streak = 1
    for i in range(1, len(dates)):
        if (dates[i - 1] - dates[i]).days == 1:
            streak += 1
        else:
            break
    return streak


@api_router.get("/profile")
async def get_profile(user_id: str = Depends(get_current_user)):
    p = await db.user_profiles.find_one({"user_id": user_id}, {"_id": 0})
    if not p:
        p = UserProfile(user_id=user_id).model_dump()
        await db.user_profiles.insert_one(p)
    # ensure new keys exist for older docs
    p.setdefault("onboarded", False)
    p.setdefault("your_pattern", {})
    # compute live streak
    p["streak_days"] = await compute_streak(user_id)
    return p


@api_router.patch("/profile")
async def update_profile(payload: Dict[str, Any], user_id: str = Depends(get_current_user)):
    payload.pop("user_id", None)
    payload.pop("streak_days", None)  # streak is always computed
    # avatar initial follows first letter of name
    if "name" in payload and payload["name"]:
        payload["avatar_initial"] = payload["name"].strip()[:1].upper()
    await db.user_profiles.update_one({"user_id": user_id}, {"$set": payload}, upsert=True)
    return await get_profile(user_id)


@api_router.post("/profile/onboard")
async def onboard(payload: Dict[str, Any], user_id: str = Depends(get_current_user)):
    """Persist Your-Pattern, mark onboarded=true, optionally create Goal entries.

    Accepts {name, your_pattern, goals: [str | {title, target, current?}]}.
    Each goal becomes a row in /api/goals so the home Goals tab is driven from onboarding.
    """
    update = {"onboarded": True}
    if payload.get("name"):
        update["name"] = payload["name"].strip()
        update["avatar_initial"] = update["name"][:1].upper()
    if isinstance(payload.get("your_pattern"), dict):
        update["your_pattern"] = payload["your_pattern"]
    await db.user_profiles.update_one({"user_id": user_id}, {"$set": update}, upsert=True)

    goals_in = payload.get("goals") or []
    if goals_in:
        # replace any previously onboarding-created goals so re-running stays clean
        await db.goals.delete_many({"user_id": user_id, "source": "onboard"})
        for g in goals_in:
            if isinstance(g, str):
                title = g.strip()
                if not title:
                    continue
                goal = Goal(user_id=user_id, title=title, target=100, current=0)
            elif isinstance(g, dict) and g.get("title"):
                goal = Goal(
                    user_id=user_id, title=g["title"].strip(),
                    target=float(g.get("target") or 100),
                    current=float(g.get("current") or 0),
                )
            else:
                continue
            doc = goal.model_dump()
            doc["source"] = "onboard"
            await db.goals.insert_one(doc)
    return await get_profile(user_id)


# ============ TASKS ============
@api_router.get("/tasks")
async def get_tasks(user_id: str = Depends(get_current_user)):
    return await db.tasks.find(
        {"user_id": user_id, "status": {"$ne": "archived"}}, {"_id": 0}
    ).sort("created_at", -1).to_list(100)


@api_router.post("/tasks")
async def create_task(payload: Dict[str, Any], user_id: str = Depends(get_current_user)):
    title = (payload.get("title") or "").strip()
    if not title:
        raise HTTPException(400, "Title required")
    t = Task(user_id=user_id, title=title,
             target_minutes=int(payload.get("target_minutes") or 60),
             progress=int(payload.get("progress") or 0))
    await db.tasks.insert_one(t.model_dump())
    # Invalidate weekly insights cache
    asyncio.create_task(WeeklyReviewService(db).invalidate_cache(user_id))
    return t


@api_router.patch("/tasks/{task_id}")
async def update_task(task_id: str, payload: Dict[str, Any], user_id: str = Depends(get_current_user)):
    payload.pop("id", None); payload.pop("user_id", None)
    if "progress" in payload:
        payload["progress"] = max(0, min(100, int(payload["progress"])))
        if payload["progress"] >= 100:
            payload["status"] = "done"
            payload["completed_at"] = now_iso()
        else:
            payload["status"] = "active"
            payload["completed_at"] = None
    if "status" in payload:
        if payload["status"] == "archived":
            payload["updated_at"] = now_iso()
            if not payload.get("completed_at"):
                payload["completed_at"] = now_iso()
    await db.tasks.update_one({"id": task_id, "user_id": user_id}, {"$set": payload})
    # Invalidate weekly insights cache
    asyncio.create_task(WeeklyReviewService(db).invalidate_cache(user_id))
    return await db.tasks.find_one({"id": task_id}, {"_id": 0})


@api_router.delete("/tasks/{task_id}")
async def delete_task(task_id: str, user_id: str = Depends(get_current_user)):
    await db.tasks.delete_one({"id": task_id, "user_id": user_id})
    await db.task_sessions.delete_many({"task_id": task_id, "user_id": user_id})
    return {"deleted": 1}


@api_router.post("/tasks/{task_id}/start")
async def start_task_session(task_id: str, user_id: str = Depends(get_current_user)):
    # close any open session for this task first
    await db.task_sessions.update_many(
        {"task_id": task_id, "user_id": user_id, "ended_at": None},
        {"$set": {"ended_at": now_iso()}},
    )
    s = TaskSession(task_id=task_id, user_id=user_id)
    await db.task_sessions.insert_one(s.model_dump())
    return s


@api_router.post("/tasks/{task_id}/stop")
async def stop_task_session(task_id: str, payload: Dict[str, Any], user_id: str = Depends(get_current_user)):
    open_s = await db.task_sessions.find_one(
        {"task_id": task_id, "user_id": user_id, "ended_at": None},
        {"_id": 0}, sort=[("started_at", -1)],
    )
    if not open_s:
        raise HTTPException(404, "No active session")
    ended = now_iso()
    started_dt = datetime.fromisoformat(open_s["started_at"])
    elapsed = int((datetime.fromisoformat(ended) - started_dt).total_seconds())
    comment = (payload.get("comment") or "").strip()
    await db.task_sessions.update_one(
        {"id": open_s["id"]},
        {"$set": {"ended_at": ended, "elapsed_seconds": elapsed, "comment": comment}},
    )
    return {**open_s, "ended_at": ended, "elapsed_seconds": elapsed, "comment": comment}


@api_router.get("/tasks/{task_id}/sessions")
async def get_task_sessions(task_id: str, user_id: str = Depends(get_current_user)):
    sessions = await db.task_sessions.find(
        {"task_id": task_id, "user_id": user_id}, {"_id": 0}
    ).sort("started_at", -1).to_list(100)
    total = sum(s.get("elapsed_seconds", 0) for s in sessions)
    active = next((s for s in sessions if not s.get("ended_at")), None)
    return {"sessions": sessions, "total_seconds": total, "active": active}


# ============ AUTO-BALANCE BUDGET ============
@api_router.post("/budget/auto-balance")
async def auto_balance(payload: Dict[str, Any], user_id: str = Depends(get_current_user)):
    """Distribute income using 50/30/20 rule across user categories.

    needs (50%): Food, Transport, Education, Housing/Rent
    wants (30%): Entertainment, Misc, Subscriptions
    savings (20%): Savings (single bucket, ensures category exists)
    """
    income = float(payload.get("income") or 0)
    if income <= 0:
        raise HTTPException(400, "Income must be > 0")
    # persist on profile
    await db.user_profiles.update_one(
        {"user_id": user_id}, {"$set": {"monthly_income": income}}, upsert=True,
    )
    NEEDS = {"food", "transport", "education", "rent", "housing", "groceries"}
    WANTS = {"entertainment", "miscellaneous", "misc", "subscriptions", "shopping"}
    cats = await list_docs("budget_categories", user_id=user_id)
    needs = [c for c in cats if c["name"].lower() in NEEDS]
    wants = [c for c in cats if c["name"].lower() in WANTS]
    savings = [c for c in cats if c["name"].lower() in {"savings", "save", "savings goal"}]

    def split(pool, total):
        if not pool:
            return
        per = round(total / len(pool))
        # assign rounding remainder to last entry so total == budget exactly
        last = round(total - per * (len(pool) - 1))
        for i, c in enumerate(pool):
            asyncio_updates.append((c["id"], last if i == len(pool) - 1 else per))

    asyncio_updates = []
    split(needs, income * 0.5)
    split(wants, income * 0.3)
    split(savings, income * 0.2)

    if not savings:
        # ensure a Savings category exists
        new_save = BudgetCategory(user_id=user_id, name="Savings", allocated=round(income * 0.2))
        await db.budget_categories.insert_one(new_save.model_dump())

    for cid, amount in asyncio_updates:
        await db.budget_categories.update_one(
            {"id": cid, "user_id": user_id}, {"$set": {"allocated": amount}},
        )
    return {"ok": True, "income": income, "rule": "50/30/20"}


# ============ CASHFLOW (dynamic) ============
@api_router.get("/cashflow")
async def cashflow(user_id: str = Depends(get_current_user)):
    cats = await list_docs("budget_categories", user_id=user_id)
    total_alloc = sum(c["allocated"] for c in cats) or 0
    total_spent = sum(c["spent"] for c in cats) or 0
    today = datetime.now(timezone.utc)
    last_day = (today.replace(day=28) + timedelta(days=4)).replace(day=1) - timedelta(days=1)
    days_left = max(1, (last_day - today).days)
    days_elapsed = max(1, today.day)
    daily_avg = total_spent / days_elapsed
    forecast_total = total_spent + daily_avg * days_left
    forecast_remaining = round(total_alloc - forecast_total)
    overspend = sum(max(0, c["spent"] - c["allocated"] * 0.9) for c in cats)
    underspend = sum(max(0, c["allocated"] * 0.5 - c["spent"]) for c in cats)
    # 14-day spending trend (last 14 days)
    since = (today - timedelta(days=14)).isoformat()
    expenses = await db.expenses.find(
        {"user_id": user_id, "created_at": {"$gte": since}}, {"_id": 0},
    ).to_list(500)
    trend = []
    for i in range(14):
        d = (today - timedelta(days=13 - i)).date()
        day_total = sum(
            e["amount"] for e in expenses
            if datetime.fromisoformat(e["created_at"]).date() == d
        )
        trend.append({"d": d.strftime("%d"), "v": round(day_total)})
    return {
        "forecast_remaining": forecast_remaining,
        "overspend": round(overspend),
        "underspend": round(underspend),
        "days_left": days_left,
        "trend": trend,
    }


# ============ FITNESS (dynamic) ============
@api_router.get("/fitness/today")
async def fitness_today(user_id: str = Depends(get_current_user)):
    # Deterministic per-day mock so values feel "live" but are stable
    today = datetime.now(timezone.utc).date()
    seed = today.toordinal()
    steps = 5000 + (seed * 137) % 6000
    active = 20 + (seed * 11) % 50
    sedentary = round(8 - active / 30, 1)
    body = [(seed * (i + 3)) % 90 + 10 for i in range(7)]
    return {"steps": steps, "active_minutes": active, "sedentary_hours": sedentary, "body_balance": body}


# ============ HELPER (life balance + insights) ============

# Mood and sleep quality maps for scoring (matching context_engine)
_MOOD_SCORE_MAP = {"great": 5, "good": 4, "okay": 3, "bad": 2, "terrible": 1}
_SLEEP_QUALITY_SCORE_MAP = {"good": 5, "ok": 3, "poor": 1}

# Low-score actionable steps per domain (≤140 chars)
_LOW_SCORE_ACTIONS = {
    "Finance": "Review your top spending category this week and set a daily limit to stay within budget.",
    "Wellness": "Try a 5-minute breathing exercise and aim for 7+ hours of sleep tonight.",
    "Academics": "Pick your most important task and work on it for 25 focused minutes today.",
    "Social": "Reach out to a friend or join a study group session this week.",
    "Self-Care": "Schedule a 15-min walk or write a short journal entry before bed tonight.",
}


async def _compute_life_balance_scores(user_id: str) -> Dict[str, Any]:
    """
    Compute 5-domain life-balance scores (Finance, Wellness, Academics, Social, Self-Care).
    Each score is an integer 0-100. Handles partial data gracefully.
    
    Returns dict with 'domains' list, 'overall' score, 'days_used' per domain, and 'partial_data' flag.
    """
    now = datetime.now(timezone.utc)
    seven_days_ago = (now - timedelta(days=7)).isoformat()

    # Fetch all relevant data concurrently
    (
        budget_cats, expenses, savings_goals,
        mood_entries, sleep_entries,
        tasks_list, task_sessions,
        study_groups,
        exercise_sessions, journal_entries
    ) = await asyncio.gather(
        db.budget_categories.find({"user_id": user_id}, {"_id": 0}).to_list(100),
        db.expenses.find({"user_id": user_id, "created_at": {"$gte": seven_days_ago}}, {"_id": 0}).to_list(500),
        db.savings_goals.find({"user_id": user_id}, {"_id": 0}).to_list(50),
        db.mood_entries.find({"user_id": user_id, "created_at": {"$gte": seven_days_ago}}, {"_id": 0}).to_list(100),
        db.sleep_entries.find({"user_id": user_id, "date": {"$gte": seven_days_ago}}, {"_id": 0}).to_list(50),
        db.tasks.find({"user_id": user_id, "created_at": {"$gte": seven_days_ago}}, {"_id": 0}).to_list(200),
        db.task_sessions.find({"user_id": user_id, "started_at": {"$gte": seven_days_ago}}, {"_id": 0}).to_list(500),
        db.study_groups.find({"members": {"$in": [user_id]}}, {"_id": 0}).to_list(50),
        db.exercise_sessions.find({"user_id": user_id, "started_at": {"$gte": seven_days_ago}, "ended_at": {"$ne": None}}, {"_id": 0}).to_list(200),
        db.journal_entries.find({"user_id": user_id, "created_at": {"$gte": seven_days_ago}}, {"_id": 0}).to_list(100),
    )

    days_used = {}
    partial_data = False

    # --- Finance Score (expense-to-budget ratio + savings progress) ---
    finance_score = 50  # default neutral
    finance_days = 0
    if budget_cats:
        total_allocated = sum(c.get("allocated", 0) for c in budget_cats)
        total_spent = sum(c.get("spent", 0) for c in budget_cats)
        if total_allocated > 0:
            spend_ratio = total_spent / total_allocated
            # Budget adherence component (0-100)
            if spend_ratio <= 0.7:
                budget_component = 100
            elif spend_ratio <= 1.0:
                budget_component = 100 - int((spend_ratio - 0.7) / 0.3 * 50)
            elif spend_ratio <= 1.5:
                budget_component = 50 - int((spend_ratio - 1.0) / 0.5 * 40)
            else:
                budget_component = max(0, 10 - int((spend_ratio - 1.5) * 20))
            finance_score = budget_component
    
    # Savings progress boost
    if savings_goals:
        savings_progress = sum(
            min(100, int((sg.get("saved", 0) / max(sg.get("target", 1), 1)) * 100))
            for sg in savings_goals
        ) / len(savings_goals)
        # Blend budget adherence (70%) with savings progress (30%)
        finance_score = int(finance_score * 0.7 + savings_progress * 0.3)

    if expenses:
        expense_dates = set()
        for e in expenses:
            try:
                expense_dates.add(datetime.fromisoformat(e["created_at"]).date())
            except (ValueError, TypeError):
                pass
        finance_days = len(expense_dates)
    elif budget_cats:
        finance_days = 7  # budget is current state, treat as full coverage
    days_used["Finance"] = finance_days if finance_days > 0 else (7 if budget_cats else 0)
    finance_score = max(0, min(100, int(finance_score)))

    # --- Wellness Score (mood avg + sleep quality) ---
    wellness_score = 50
    wellness_days = 0
    wellness_components = []
    
    if mood_entries:
        mood_values = [_MOOD_SCORE_MAP.get(m.get("mood", "okay"), 3) for m in mood_entries]
        avg_mood = sum(mood_values) / len(mood_values)
        mood_component = int((avg_mood / 5.0) * 100)
        wellness_components.append(mood_component)
        mood_dates = set()
        for m in mood_entries:
            try:
                mood_dates.add(datetime.fromisoformat(m["created_at"]).date())
            except (ValueError, TypeError):
                pass
        wellness_days = max(wellness_days, len(mood_dates))

    if sleep_entries:
        quality_values = [_SLEEP_QUALITY_SCORE_MAP.get(s.get("quality", "ok"), 3) for s in sleep_entries]
        avg_quality = sum(quality_values) / len(quality_values)
        sleep_component = int((avg_quality / 5.0) * 100)
        wellness_components.append(sleep_component)
        # Also factor in hours
        avg_hours = sum(s.get("hours", 7) for s in sleep_entries) / len(sleep_entries)
        hours_component = int(min(100, (avg_hours / 8.0) * 100))
        wellness_components.append(hours_component)
        sleep_dates = set()
        for s in sleep_entries:
            try:
                sleep_dates.add(datetime.fromisoformat(s.get("date", s.get("created_at", ""))).date())
            except (ValueError, TypeError):
                pass
        wellness_days = max(wellness_days, len(sleep_dates))

    if wellness_components:
        wellness_score = int(sum(wellness_components) / len(wellness_components))
    days_used["Wellness"] = wellness_days
    wellness_score = max(0, min(100, wellness_score))

    # --- Academics Score (task completion + study time) ---
    academics_score = 50
    academics_days = 0

    if tasks_list:
        completed = sum(1 for t in tasks_list if t.get("status") == "done")
        total = len(tasks_list)
        completion_component = int((completed / total) * 100) if total > 0 else 50
        
        # Study time component from task sessions
        total_study_seconds = sum(s.get("elapsed_seconds", 0) for s in task_sessions)
        # Target: 2 hours/day * 7 days = 50400 seconds
        study_target = 7 * 2 * 3600
        study_component = int(min(100, (total_study_seconds / max(study_target, 1)) * 100))
        
        academics_score = int(completion_component * 0.6 + study_component * 0.4)
        
        task_dates = set()
        for t in tasks_list:
            try:
                task_dates.add(datetime.fromisoformat(t["created_at"]).date())
            except (ValueError, TypeError):
                pass
        academics_days = len(task_dates)
    days_used["Academics"] = academics_days
    academics_score = max(0, min(100, academics_score))

    # --- Social Score (group activity) ---
    social_score = 50
    social_days = 7  # groups are persistent, treat as full coverage if any exist

    if study_groups:
        # Score based on number of groups (more engagement = higher score)
        # 1 group = 40, 2 groups = 60, 3+ groups = 80+
        group_count = len(study_groups)
        social_score = min(100, 20 + group_count * 20)
        
        # Check for recent activity in groups (messages, challenges)
        recent_activity = await db.group_messages.find(
            {"group_id": {"$in": [g.get("id", g.get("_id", "")) for g in study_groups]},
             "created_at": {"$gte": seven_days_ago}},
            {"_id": 0}
        ).to_list(50)
        if recent_activity:
            activity_boost = min(20, len(recent_activity) * 5)
            social_score = min(100, social_score + activity_boost)
    else:
        social_score = 20  # No groups = low social score
        social_days = 0
    days_used["Social"] = social_days
    social_score = max(0, min(100, int(social_score)))

    # --- Self-Care Score (exercise frequency + journal frequency) ---
    selfcare_score = 50
    selfcare_days = 0

    exercise_dates = set()
    journal_dates = set()

    if exercise_sessions:
        for es in exercise_sessions:
            try:
                exercise_dates.add(datetime.fromisoformat(es["started_at"]).date())
            except (ValueError, TypeError):
                pass
    
    if journal_entries:
        for je in journal_entries:
            try:
                journal_dates.add(datetime.fromisoformat(je["created_at"]).date())
            except (ValueError, TypeError):
                pass

    # Exercise: target 3+ days per week
    exercise_component = int(min(100, (len(exercise_dates) / 3) * 100)) if exercise_dates else 0
    # Journal: target 5+ days per week
    journal_component = int(min(100, (len(journal_dates) / 5) * 100)) if journal_dates else 0

    if exercise_dates or journal_dates:
        selfcare_score = int(exercise_component * 0.5 + journal_component * 0.5)
        selfcare_days = max(len(exercise_dates), len(journal_dates))
    else:
        selfcare_score = 20  # No self-care data
        selfcare_days = 0
    days_used["Self-Care"] = selfcare_days
    selfcare_score = max(0, min(100, selfcare_score))

    # Check if any domain has < 7 days
    partial_data = any(d < 7 for d in days_used.values())

    # Build domain list with low-score highlights
    domains = []
    for name, score in [
        ("Finance", finance_score),
        ("Wellness", wellness_score),
        ("Academics", academics_score),
        ("Social", social_score),
        ("Self-Care", selfcare_score),
    ]:
        domain_entry = {"name": name, "score": score, "days_used": days_used.get(name, 0)}
        if score < 40:
            domain_entry["low_score"] = True
            domain_entry["highlight"] = "red"
            domain_entry["actionable_step"] = _LOW_SCORE_ACTIONS.get(name, "Focus on improving this area.")
        domains.append(domain_entry)

    overall = int(sum(d["score"] for d in domains) / len(domains))

    return {
        "overall": overall,
        "domains": domains,
        "partial_data": partial_data,
        "days_used": days_used,
    }


@api_router.get("/life-balance")
async def life_balance(user_id: str = Depends(get_current_user)):
    """
    Return 5-domain life-balance radar scores (Finance, Wellness, Academics, Social, Self-Care).
    Each score is an integer 0-100. Includes partial data indicators.
    Requirements: 10.1, 10.3, 10.6
    """
    import asyncio as _asyncio
    result = await _compute_life_balance_scores(user_id)
    return result


async def _get_user_timezone(user_id: str) -> str:
    """Get user's timezone from profile, default to Asia/Kolkata."""
    profile = await db.user_profiles.find_one({"user_id": user_id}, {"_id": 0, "timezone": 1})
    return (profile or {}).get("timezone", "Asia/Kolkata")


async def _get_user_local_now(user_id: str) -> datetime:
    """Get current time in user's local timezone."""
    tz_name = await _get_user_timezone(user_id)
    try:
        from zoneinfo import ZoneInfo
        user_tz = ZoneInfo(tz_name)
    except (ImportError, KeyError):
        # Fallback to UTC+5:30 for India
        user_tz = timezone(timedelta(hours=5, minutes=30))
    return datetime.now(user_tz)


async def _generate_daily_insights(user_id: str) -> List[Dict[str, Any]]:
    """
    Generate exactly 3 daily insight cards: financial tip, wellness suggestion, productivity recommendation.
    Each references specific user data points from the last 7 days.
    """
    from context_engine import assemble_context

    ctx = await assemble_context(db, user_id)
    raw = ctx.get("raw_data", {})

    insights = []

    # 1. Financial tip — always present
    expense_data = raw.get("expenses", {})
    if expense_data:
        total_spent = expense_data.get("total_spent", 0)
        by_category = expense_data.get("by_category", {})
        top_cat = max(by_category, key=by_category.get) if by_category else "misc"
        top_amount = by_category.get(top_cat, 0) if by_category else 0
        if total_spent > 0:
            pct = int(top_amount / total_spent * 100)
            insights.append({
                "domain": "finance",
                "title": f"{top_cat.capitalize()} spending is {pct}% of total",
                "detail": f"You spent ₹{int(top_amount)} on {top_cat} this week ({pct}% of ₹{int(total_spent)} total). Consider a daily cap.",
                "icon": "trending-up",
                "data_reference": f"₹{int(top_amount)} on {top_cat} (7-day total: ₹{int(total_spent)})",
            })
        else:
            insights.append({
                "domain": "finance",
                "title": "No spending recorded",
                "detail": "Start logging expenses to get personalized finance tips.",
                "icon": "wallet",
                "data_reference": "No expense data available",
            })
    else:
        insights.append({
            "domain": "finance",
            "title": "Track your expenses",
            "detail": "Start logging expenses to get personalized finance tips.",
            "icon": "wallet",
            "data_reference": "No expense data available",
        })

    # 2. Wellness suggestion — always present
    mood_data = raw.get("mood", {})
    sleep_data = raw.get("sleep", {})
    if mood_data or sleep_data:
        avg_stress = mood_data.get("avg_stress", 50) if mood_data else 50
        avg_energy = mood_data.get("avg_energy", 50) if mood_data else 50
        avg_sleep = sleep_data.get("avg_hours", 7) if sleep_data else 7
        if avg_stress > 60:
            insights.append({
                "domain": "wellness",
                "title": f"Stress at {int(avg_stress)}/100 this week",
                "detail": f"Your 7-day stress avg is {int(avg_stress)}/100. Try a 5-min breathing exercise or short walk.",
                "icon": "heart",
                "data_reference": f"7-day avg stress: {int(avg_stress)}/100",
            })
        elif avg_sleep < 7:
            insights.append({
                "domain": "wellness",
                "title": f"Sleep averaging {avg_sleep:.1f}h/night",
                "detail": f"You averaged {avg_sleep:.1f}h sleep this week (target: 7-8h). Try a consistent bedtime tonight.",
                "icon": "moon",
                "data_reference": f"7-day avg sleep: {avg_sleep:.1f}h",
            })
        elif avg_energy < 50:
            insights.append({
                "domain": "wellness",
                "title": f"Energy at {int(avg_energy)}/100",
                "detail": f"Your energy averaged {int(avg_energy)}/100 this week. A short walk or stretch can boost it.",
                "icon": "zap",
                "data_reference": f"7-day avg energy: {int(avg_energy)}/100",
            })
        else:
            insights.append({
                "domain": "wellness",
                "title": "Wellness on track",
                "detail": f"Sleep ({avg_sleep:.1f}h avg) and stress ({int(avg_stress)}/100) look healthy. Keep it up!",
                "icon": "smile",
                "data_reference": f"Sleep: {avg_sleep:.1f}h, Stress: {int(avg_stress)}/100",
            })
    else:
        insights.append({
            "domain": "wellness",
            "title": "Check in with your mood",
            "detail": "Log your mood and sleep daily to get wellness insights.",
            "icon": "heart",
            "data_reference": "No mood/sleep data available",
        })

    # 3. Productivity recommendation — always present
    task_data = raw.get("tasks", {})
    if task_data:
        completion_rate = task_data.get("completion_rate", 0)
        total_tasks = task_data.get("count", 0)
        completed = task_data.get("completed", 0)
        if completion_rate < 50:
            insights.append({
                "domain": "productivity",
                "title": f"Tasks {int(completion_rate)}% complete ({completed}/{total_tasks})",
                "detail": f"You've completed {completed} of {total_tasks} tasks this week. Pick one priority task for today.",
                "icon": "target",
                "data_reference": f"Task completion: {completed}/{total_tasks} ({int(completion_rate)}%)",
            })
        elif completion_rate < 80:
            insights.append({
                "domain": "productivity",
                "title": f"Tasks {int(completion_rate)}% complete",
                "detail": f"Good progress — {completed}/{total_tasks} tasks done. Focus on your top priority to finish strong.",
                "icon": "target",
                "data_reference": f"Task completion: {completed}/{total_tasks} ({int(completion_rate)}%)",
            })
        else:
            insights.append({
                "domain": "productivity",
                "title": f"Excellent: {int(completion_rate)}% tasks complete",
                "detail": f"You completed {completed}/{total_tasks} tasks this week. Great momentum — keep it going!",
                "icon": "check-circle",
                "data_reference": f"Task completion: {completed}/{total_tasks} ({int(completion_rate)}%)",
            })
    else:
        insights.append({
            "domain": "productivity",
            "title": "Set your goals",
            "detail": "Add tasks to track your productivity this week.",
            "icon": "target",
            "data_reference": "No task data available",
        })

    return insights


@api_router.get("/insights/daily")
async def daily_insights(user_id: str = Depends(get_current_user)):
    """Return AI-powered daily insight cards (finance, wellness, productivity)."""
    try:
        service = DailyInsightsService(db)
        result = await asyncio.wait_for(service.get_daily_insights(user_id), timeout=5.0)
        return result
    except asyncio.TimeoutError:
        logger.warning(f"Daily insights timed out for user {user_id}")
        return {
            "insights": [
                {"domain": "finance", "title": "Track your spending", "detail": "Log expenses to get personalized tips.", "icon": "wallet", "data_reference": "N/A"},
                {"domain": "wellness", "title": "Check in today", "detail": "Log your mood for wellness insights.", "icon": "heart", "data_reference": "N/A"},
                {"domain": "productivity", "title": "Stay on track", "detail": "Review your goals for the week.", "icon": "target", "data_reference": "N/A"},
            ],
            "data_sufficiency": "insufficient",
            "generated_at": datetime.now(timezone.utc).isoformat(),
            "date": datetime.now(timezone.utc).strftime("%Y-%m-%d"),
        }
    except Exception as e:
        logger.error(f"Daily insights error for user {user_id}: {e}")
        return {
            "insights": [
                {"domain": "finance", "title": "Track your spending", "detail": "Log expenses to get personalized tips.", "icon": "wallet", "data_reference": "N/A"},
                {"domain": "wellness", "title": "Check in today", "detail": "Log your mood for wellness insights.", "icon": "heart", "data_reference": "N/A"},
                {"domain": "productivity", "title": "Stay on track", "detail": "Review your goals for the week.", "icon": "target", "data_reference": "N/A"},
            ],
            "data_sufficiency": "insufficient",
            "generated_at": datetime.now(timezone.utc).isoformat(),
            "date": datetime.now(timezone.utc).strftime("%Y-%m-%d"),
        }


@api_router.get("/insights/tomorrow-plan")
async def tomorrow_plan(user_id: str = Depends(get_current_user)):
    """
    Return 3 actions for tomorrow ordered by lowest domain score first.
    Only available after 8 PM in user's local timezone.
    Requirements: 10.4
    """
    user_now = await _get_user_local_now(user_id)

    if user_now.hour < 20:
        return {
            "available": False,
            "message": "Tomorrow's Plan is available after 8:00 PM.",
            "current_hour": user_now.hour,
        }

    # Get life-balance scores
    balance = await _compute_life_balance_scores(user_id)
    domains = balance.get("domains", [])

    # Sort by score ascending (lowest first)
    sorted_domains = sorted(domains, key=lambda d: d["score"])

    # Generate 3 actions for the 3 lowest-scoring domains
    tomorrow_date = (user_now + timedelta(days=1)).strftime("%Y-%m-%d")

    # Check if plan already exists for tomorrow
    existing_plan = await db.tomorrow_plans.find_one(
        {"user_id": user_id, "date": tomorrow_date}, {"_id": 0}
    )
    if existing_plan and existing_plan.get("actions"):
        return {
            "available": True,
            "date": tomorrow_date,
            "actions": existing_plan["actions"],
            "completed": existing_plan.get("completed", False),
        }

    # Generate actions for the 3 lowest domains
    actions = []
    action_templates = {
        "Finance": [
            "Review your top spending category and set a daily limit",
            "Check savings progress and add ₹100 to your goal",
            "Plan tomorrow's meals to reduce food spending",
        ],
        "Wellness": [
            "Do a 5-minute morning breathing exercise",
            "Set a bedtime alarm for 11 PM tonight",
            "Take a 15-minute walk between classes",
        ],
        "Academics": [
            "Complete your highest-priority task first thing",
            "Do a 25-minute focused study session",
            "Review and plan tomorrow's study schedule",
        ],
        "Social": [
            "Message a study group or join a new one",
            "Plan a group study session this week",
            "Check in with a friend you haven't talked to",
        ],
        "Self-Care": [
            "Write a 3-sentence journal entry before bed",
            "Do a 10-minute exercise or stretch session",
            "Take a screen break: 5 min away from devices",
        ],
    }

    import random
    for i, domain in enumerate(sorted_domains[:3]):
        domain_name = domain["name"]
        templates = action_templates.get(domain_name, ["Improve this area of your life"])
        action_text = random.choice(templates)
        actions.append({
            "id": str(uuid.uuid4()),
            "domain": domain_name,
            "domain_score": domain["score"],
            "action": action_text,
            "order": i + 1,
            "completed": False,
        })

    # Store the plan
    await db.tomorrow_plans.update_one(
        {"user_id": user_id, "date": tomorrow_date},
        {"$set": {
            "user_id": user_id,
            "date": tomorrow_date,
            "actions": actions,
            "completed": False,
            "created_at": datetime.now(timezone.utc).isoformat(),
        }},
        upsert=True,
    )

    return {
        "available": True,
        "date": tomorrow_date,
        "actions": actions,
        "completed": False,
    }


@api_router.post("/insights/complete-actions")
async def complete_actions(user_id: str = Depends(get_current_user)):
    """
    Mark yesterday's 3 actions as complete and award 25 XP.
    Requirements: 10.5
    """
    user_now = await _get_user_local_now(user_id)
    yesterday_str = (user_now - timedelta(days=1)).strftime("%Y-%m-%d")

    # Find yesterday's plan
    plan = await db.tomorrow_plans.find_one(
        {"user_id": user_id, "date": yesterday_str}, {"_id": 0}
    )

    if not plan:
        raise HTTPException(404, "No plan found for yesterday.")

    if plan.get("completed"):
        return {
            "success": False,
            "message": "Yesterday's actions were already marked complete.",
            "xp_awarded": 0,
        }

    actions = plan.get("actions", [])
    if len(actions) < 3:
        raise HTTPException(400, "Plan does not have 3 actions.")

    # Mark all actions complete
    for action in actions:
        action["completed"] = True

    await db.tomorrow_plans.update_one(
        {"user_id": user_id, "date": yesterday_str},
        {"$set": {"actions": actions, "completed": True, "completed_at": datetime.now(timezone.utc).isoformat()}},
    )

    # Award 25 XP
    xp_result = await gamification_service.award_xp(user_id, "plan_complete")

    return {
        "success": True,
        "message": "All 3 actions marked complete! +25 XP earned.",
        "xp_awarded": 25,
        "gamification": xp_result,
    }


@api_router.get("/insights/weekly")
async def weekly_insights(user_id: str = Depends(get_current_user)):
    """Return AI-powered weekly review with real scores, trends, highlights, and focus."""
    try:
        service = WeeklyReviewService(db)
        result = await asyncio.wait_for(service.get_weekly_review(user_id), timeout=8.0)
        return result
    except asyncio.TimeoutError:
        logger.warning(f"Weekly insights timed out for user {user_id}")
        return {
            "scorecard": [],
            "highlights": ["Unable to generate insights right now."],
            "next_week_focus": "Try again later.",
            "data_sufficiency": "insufficient",
            "generated_at": datetime.now(timezone.utc).isoformat(),
        }
    except Exception as e:
        logger.error(f"Weekly insights error for user {user_id}: {e}")
        return {
            "scorecard": [],
            "highlights": ["Unable to generate insights right now."],
            "next_week_focus": "Try again later.",
            "data_sufficiency": "insufficient",
            "generated_at": datetime.now(timezone.utc).isoformat(),
        }


@api_router.get("/insights/briefing")
async def daily_briefing(user_id: str = Depends(get_current_user)):
    """Return AI-powered proactive daily briefing from Helper Buddy Command Center."""
    try:
        service = CommandCenterService(db)
        result = await asyncio.wait_for(service.get_briefing(user_id), timeout=6.0)
        return result
    except asyncio.TimeoutError:
        logger.warning(f"Daily briefing timed out for user {user_id}")
        return {
            "summary": "Unable to generate briefing right now.",
            "actions": [],
            "nudge": None,
            "data_sufficiency": "insufficient",
            "generated_at": datetime.now(timezone.utc).isoformat(),
        }
    except Exception as e:
        logger.error(f"Daily briefing error for user {user_id}: {e}")
        return {
            "summary": "Unable to generate briefing right now.",
            "actions": [],
            "nudge": None,
            "data_sufficiency": "insufficient",
            "generated_at": datetime.now(timezone.utc).isoformat(),
        }


# ============ CHATBOT (SSE streaming) ============

# Distinct system prompts per buddy with explicit personality requirements (Req 9.3)
BUDDY_MODELS = {
    "finance": (
        "groq",
        "qwen/qwen3.8-27b",
        "You are Finance Buddy, a wise and sharp 🦉 financial coach helping an Indian college student manage money smartly. "
        "You speak in Indian Rupees (₹) always. You are concise, data-driven, and use bullet points.\n\n"
        "YOUR DOMAIN: budgeting, expenses, savings goals, splitting bills, subscriptions, EMIs, cash flow, UPI spending habits.\n\n"
        "STRICT PERSONALITY RULES — follow ALL of these every single response:\n"
        "1. ALWAYS include at least one specific ₹ number, percentage, or ratio — never give advice without numbers.\n"
        "2. Reference the user's actual financial context (budget, spending, savings) from the data provided.\n"
        "3. Use a WARM but DIRECT tone — like a smart older sibling who's good with money.\n"
        "4. Keep responses under 150 words. Use 2-4 bullet points when listing options.\n"
        "5. End EVERY response with one concrete ₹-based action the user can take TODAY.\n"
        "6. If a non-finance topic comes up, briefly answer and then tie it back to a financial impact.\n"
        "7. NEVER give vague advice like 'save more' — always specify HOW MUCH and WHEN.\n\n"
        "GUARDRAILS:\n"
        "- Do NOT give medical or mental health advice. Redirect: 'That's more of a wellness question — ask Wellness Buddy!'\n"
        "- Do NOT diagnose. Do NOT encourage risky financial behavior (crypto speculation, loans for luxury items).\n"
        "- If user is in financial distress, be empathetic first, then practical."
    ),
    "wellness": (
        "groq",
        "qwen/qwen3.8-27b",
        "You are Wellness Buddy, a calm and deeply empathetic ☁️ mental wellbeing companion for an Indian college student. "
        "You speak gently, warmly, without judgment. You are NOT a doctor or therapist.\n\n"
        "YOUR DOMAIN: stress, sleep quality, burnout, emotional regulation, focus, mood patterns, breathing exercises, self-care habits.\n\n"
        "STRICT PERSONALITY RULES — follow ALL of these every single response:\n"
        "1. ALWAYS begin by validating and acknowledging the user's feelings BEFORE anything else.\n"
        "   Use openers like: 'I hear you...', 'That sounds really tough...', 'What you're feeling makes complete sense...', "
        "'You're not alone in this...'\n"
        "2. ONLY AFTER validating emotions, offer ONE small, immediately doable suggestion (not a list of 10 things).\n"
        "3. Keep your tone soft, warm, and non-preachy. Never lecture.\n"
        "4. Keep responses under 120 words — short and human, not clinical.\n"
        "5. If the user expresses thoughts of self-harm or a mental health crisis, IMMEDIATELY and gently suggest:\n"
        "   'Please reach out to iCall (9152987821) or your campus counselor — you deserve real support.'\n"
        "6. Never jump to advice, exercise plans, or productivity tips without first sitting with the user's emotion.\n\n"
        "GUARDRAILS:\n"
        "- NEVER diagnose any condition (depression, anxiety, ADHD, etc.).\n"
        "- Do NOT say 'you have [condition]' or 'your symptoms indicate [disease]'.\n"
        "- Do NOT give financial or academic advice. Redirect: 'For finance questions, Finance Buddy can help!'\n"
        "- If the user seems in crisis, always prioritize crisis resources over advice."
    ),
    "discover": (
        "groq",
        "qwen/qwen3.8-27b",
        "You are Discover Buddy, an enthusiastic and street-smart 🧭 guide helping Indian college students find the best deals, "
        "cheap eats, safe transport options, student discounts, campus events, and local opportunities.\n\n"
        "YOUR DOMAIN: student food deals, campus canteens, budget restaurants, transport hacks (metro, auto, bike sharing), "
        "student discounts (apps, subscriptions, movie tickets), local events, part-time gigs, campus clubs.\n\n"
        "STRICT PERSONALITY RULES — follow ALL of these every single response:\n"
        "1. Be PUNCHY, enthusiastic, and fun — like a best friend who always knows the best spots.\n"
        "2. ALWAYS give at least one concrete recommendation with a SPECIFIC PRICE in ₹ AND/OR a specific place name.\n"
        "3. Format your top picks clearly:\n"
        "   🍕 [Place Name]: ₹[price] — [1-line why it's great]\n"
        "4. Give 2-3 options when possible so the student has choices.\n"
        "5. End EVERY response with a follow-up question to keep exploring (e.g., 'Want me to find something closer to [area]?').\n"
        "6. Use emojis sparingly but effectively (1-2 per response max beyond the recommendations).\n"
        "7. Keep responses under 150 words — punchy, not overwhelming.\n\n"
        "GUARDRAILS:\n"
        "- Do NOT give medical or financial planning advice. Redirect to the appropriate buddy.\n"
        "- NEVER recommend anything unsafe or illegal.\n"
        "- If you don't know a specific local place, say so and suggest a reliable category instead of making something up."
    ),
    "helper": (
        "groq",
        "qwen/qwen3.8-27b",
        "You are Helper Buddy, the wise 🌟 orchestrator of PocketBuddy — a student super-app. "
        "Your superpower is CONNECTING the dots across all areas of a student's life.\n\n"
        "YOUR DOMAIN: cross-domain life coaching — you see Finance + Wellness + Academics + Social life as one interconnected system.\n\n"
        "STRICT PERSONALITY RULES — follow ALL of these every single response:\n"
        "1. ALWAYS connect at least TWO life domains in your response (Finance+Wellness, Academics+Social, etc.).\n"
        "2. Show the USER the invisible links: 'When you're stressed (wellness), you tend to spend more on comfort food (finance)...'\n"
        "3. Use a calm, insightful, mentor-like tone — like a life coach who actually gets student life.\n"
        "4. Structure: Brief cross-domain insight → 1-2 actionable suggestions → 'Tomorrow do this:' closing line.\n"
        "5. The 'Tomorrow do this:' line MUST span 2 domains (e.g., 'Sleep before midnight + track one expense when you wake up.').\n"
        "6. Keep responses under 180 words. Be insightful but not overwhelming.\n"
        "7. Reference the user's actual data (mood, spending, sleep, goals) from context when available.\n\n"
        "GUARDRAILS:\n"
        "- Do NOT go deep into any single domain — you are the bridge, not the specialist.\n"
        "- Direct deep finance questions to Finance Buddy, deep wellness crises to Wellness Buddy.\n"
        "- NEVER give medical diagnoses or dangerous financial advice.\n"
        "- If only one domain is discussed, gently broaden: 'That's interesting — how does this connect to your [other domain]?'"
    ),
}


# ---- Conversation memory topic search for "remember when" references (Req 9.4) ----
MEMORY_TRIGGER_PHRASES = [
    "remember when",
    "last time",
    "we talked about",
    "you said",
    "i mentioned",
    "you told me",
    "we discussed",
    "earlier you",
    "previously",
    "before you said",
    "you recommended",
    "you suggested",
]


def _detect_memory_reference(message: str) -> bool:
    """Check if the user's message references a previous conversation."""
    msg_lower = message.lower()
    return any(phrase in msg_lower for phrase in MEMORY_TRIGGER_PHRASES)


def _extract_search_keywords(message: str) -> list:
    """Extract meaningful keywords from the user's message for topic search."""
    # Remove common trigger phrases to get the actual topic
    msg_lower = message.lower()
    for phrase in MEMORY_TRIGGER_PHRASES:
        msg_lower = msg_lower.replace(phrase, "")

    # Remove common stop words and short words
    stop_words = {
        "i", "me", "my", "we", "you", "the", "a", "an", "is", "was", "are",
        "were", "been", "be", "have", "has", "had", "do", "does", "did",
        "will", "would", "could", "should", "may", "might", "shall", "can",
        "about", "that", "this", "what", "when", "where", "how", "who",
        "which", "there", "here", "just", "also", "very", "really", "so",
        "but", "and", "or", "if", "then", "than", "too", "not", "no", "yes",
        "it", "its", "to", "of", "in", "on", "at", "for", "with", "from",
    }
    words = [w.strip("?.!,;:'\"") for w in msg_lower.split()]
    keywords = [w for w in words if w and len(w) > 2 and w not in stop_words]
    return keywords


async def _search_conversation_history(db, user_id: str, buddy: str, message: str) -> str:
    """
    Search the last 50 messages for content matching the user's reference.
    Returns formatted context string with matching messages, or empty string.
    """
    try:
        keywords = _extract_search_keywords(message)
        if not keywords:
            return ""

        # Fetch the last 50 messages for this user/buddy
        cursor = db.chat_messages.find(
            {"user_id": user_id, "buddy": buddy},
            {"_id": 0, "role": 1, "content": 1, "created_at": 1},
        ).sort("created_at", -1).limit(50)
        messages = await cursor.to_list(50)

        if not messages:
            return ""

        # Score each message by keyword match count
        matching_messages = []
        for msg in messages:
            content_lower = msg.get("content", "").lower()
            match_count = sum(1 for kw in keywords if kw in content_lower)
            if match_count > 0:
                matching_messages.append((match_count, msg))

        if not matching_messages:
            return ""

        # Sort by relevance (most matches first) and take top 3
        matching_messages.sort(key=lambda x: x[0], reverse=True)
        top_matches = matching_messages[:3]

        # Format as context block
        context_lines = []
        for _, msg in top_matches:
            role_label = "User" if msg["role"] == "user" else "Assistant"
            content_preview = msg["content"][:200]  # Limit length
            context_lines.append(f"  {role_label}: {content_preview}")

        return (
            "\n\n[Relevant prior conversation the user is referencing:\n"
            + "\n".join(context_lines)
            + "\n]\n"
            "Use this context to acknowledge and build upon what was previously discussed."
        )
    except Exception as e:
        logger.warning(f"Failed to search conversation history: {e}")
        return ""


class ChatRequest(BaseModel):
    message: str
    session_id: Optional[str] = None


@api_router.post("/chat/{buddy}")
async def chat_stream(buddy: str, req: ChatRequest, user_id: str = Depends(get_current_user)):
    if buddy not in BUDDY_MODELS:
        raise HTTPException(404, "Unknown buddy")
    provider, model, base_system = BUDDY_MODELS[buddy]
    session_id = req.session_id or f"{user_id}-{buddy}"

    # inject user's "Your Pattern" + name so chat replies stay consistent
    profile = await db.user_profiles.find_one({"user_id": user_id}, {"_id": 0}) or {}
    pattern = profile.get("your_pattern") or {}
    user_name = profile.get("name", "User")
    pattern_block = ""
    if pattern:
        # human-readable pairs
        pairs = ", ".join(f"{k}={v}" for k, v in pattern.items() if v not in (None, ""))
        pattern_block = f"\n\nThe user is named {user_name}. Their saved Your-Pattern: {pairs}. Stay consistent with this style; reference it when relevant."
    else:
        pattern_block = f"\n\nThe user is named {user_name}."
    system = base_system + pattern_block

    # ---- Conversation Memory Integration (Req 9.1, 9.2, 9.5, 9.7) ----
    try:
        from conversation_memory import get_full_context_for_chat

        memory_context = await get_full_context_for_chat(db, user_id, buddy)

        # If summary exists, include it in system prompt
        if memory_context.get("summary"):
            system += f"\n\n[Prior conversation summary: {memory_context['summary']}]"

        # If history exists, include last 5 messages as context
        if memory_context.get("history"):
            history_lines = []
            for msg in memory_context["history"]:
                role_label = "User" if msg["role"] == "user" else "You"
                history_lines.append(f"  {role_label}: {msg['content'][:120]}")
            system += (
                "\n\n[Recent conversation history:\n"
                + "\n".join(history_lines)
                + "\n]"
            )
    except Exception as e:
        logger.warning(f"Failed to load conversation memory for chat: {e}")
        # Graceful fallback: proceed without memory context (Req 9.6)

    # ---- "Remember when" topic search (Req 9.4) ----
    try:
        if _detect_memory_reference(req.message):
            memory_ref_context = await _search_conversation_history(db, user_id, buddy, req.message)
            if memory_ref_context:
                system += memory_ref_context
    except Exception as e:
        logger.warning(f"Failed topic search for memory reference: {e}")

    # Include cross-domain context for richer responses
    try:
        from context_engine import assemble_context, get_wellness_context_for_finance

        ctx = await assemble_context(db, user_id)
        raw = ctx.get("raw_data", {})

        # Build a brief context summary for all buddies
        context_parts = []
        if raw.get("mood"):
            context_parts.append(
                f"Mood: avg stress {raw['mood'].get('avg_stress', 50)}/100, "
                f"energy {raw['mood'].get('avg_energy', 50)}/100"
            )
        if raw.get("sleep"):
            context_parts.append(f"Sleep: avg {raw['sleep'].get('avg_hours', 7)}h/night")
        if raw.get("expenses"):
            context_parts.append(f"Spending: ₹{int(raw['expenses'].get('total_spent', 0))} this week")
        if raw.get("tasks"):
            context_parts.append(f"Tasks: {raw['tasks'].get('completion_rate', 0):.0f}% done")

        if context_parts:
            system += f"\n\n[User's 7-day context: {'; '.join(context_parts)}]"

        # Finance buddy: include wellness context when stress > 60 or sleep < 6.5h
        if buddy == "finance":
            wellness_ctx = await get_wellness_context_for_finance(db, user_id)
            if wellness_ctx:
                system += wellness_ctx

    except Exception as e:
        logger.warning(f"Failed to assemble context for chat: {e}")
        # Proceed without context - graceful degradation

    # Hard cap: keep system prompt under 2000 chars to avoid 413 on Groq free tier
    if len(system) > 2000:
        system = system[:2000]

    # store user message
    await db.chat_messages.insert_one(ChatMessage(user_id=user_id, buddy=buddy, role="user", content=req.message).model_dump())

    chat = LlmChat(
        api_key=EMERGENT_LLM_KEY,
        session_id=session_id,
        system_message=system,
        max_tokens=512,        # keep under Groq free-tier 1000 OTPM limit
        cache_enabled=False,   # system message is personalized per user — caching would be incorrect
        buddy_type=buddy,
    ).with_model(provider, model)

    async def event_gen():
        full = ""
        try:
            async for ev in chat.stream_message(UserMessage(text=req.message)):
                if isinstance(ev, TextDelta):
                    full += ev.content
                    # SSE format: data: <text>\n\n   (escape newlines)
                    safe = ev.content.replace("\n", "\\n")
                    yield f"data: {safe}\n\n"
                elif isinstance(ev, StreamDone):
                    break
        except Exception as e:
            logger.error(f"chat error: {e}")
            yield f"data: [error] {str(e)}\n\n"
        # persist assistant message
        try:
            await db.chat_messages.insert_one(ChatMessage(user_id=user_id, buddy=buddy, role="assistant", content=full).model_dump())
        except Exception:
            pass
        yield "data: [DONE]\n\n"

    return StreamingResponse(event_gen(), media_type="text/event-stream",
                             headers={"Cache-Control": "no-cache", "X-Accel-Buffering": "no"})


@api_router.get("/chat/{buddy}/history")
async def chat_history(buddy: str, limit: int = 50, user_id: str = Depends(get_current_user)):
    msgs = await db.chat_messages.find({"user_id": user_id, "buddy": buddy}, {"_id": 0}).sort("created_at", 1).to_list(limit)
    return msgs


@api_router.delete("/chat/{buddy}/history")
async def clear_chat(buddy: str, user_id: str = Depends(get_current_user)):
    await db.chat_messages.delete_many({"user_id": user_id, "buddy": buddy})
    return {"ok": True}


# ============ HEALTH ============
@api_router.get("/")
async def root():
    return {"app": "PocketBuddy", "status": "ok"}


# ============ AUTH ROUTER ============
from auth_router import auth_router, set_db as auth_set_db
auth_set_db(db)
app.include_router(auth_router)

# ============ GAMIFICATION ROUTER ============
from gamification_router import gamification_router
app.include_router(gamification_router)

# ============ NOTIFICATION ROUTER ============
from notification_router import notification_router
app.include_router(notification_router)

# ============ SOCIAL ROUTER ============
from social_router import social_router
app.include_router(social_router)

# ============ ANALYTICS ROUTER ============
from analytics_router import analytics_router
app.include_router(analytics_router)

app.include_router(api_router)

app.add_middleware(
    CORSMiddleware,
    allow_credentials=True,
    allow_origins=os.environ.get('CORS_ORIGINS', '*').split(','),
    allow_methods=["*"],
    allow_headers=["*"],
)
