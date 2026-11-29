import io
import time
import json
import uuid
from datetime import date, datetime, timedelta
from pathlib import Path

from fastapi import Depends, FastAPI, Query, Request
from fastapi.responses import FileResponse, HTMLResponse, JSONResponse, RedirectResponse, StreamingResponse
from fastapi.staticfiles import StaticFiles
from fastapi.templating import Jinja2Templates
from sqlalchemy import and_, bindparam, func, inspect, or_, select, text
from sqlalchemy.orm import Session, selectinload
from starlette.middleware.gzip import GZipMiddleware
from starlette.middleware.sessions import SessionMiddleware

from . import services as S
from .auth import (Forbidden, LoginRequired, check_password, current_user, hash_password, require,
                   router as auth_router)
from .config import settings
from .db import Base, engine, get_db, SessionLocal
from .models import (CUSTODY_CATEGORIES, CUSTODY_OLD_NAMES, DIESEL_PURPOSES, ENTITY_TYPES, LINE_STATUS, REQ_STATUS, REQ_TYPES, ROLES,
                     RAW_DESTS, ITEM_CATS, CUSTODY_ITEM_CAT, CrusherProduction, CrusherProductionLine,
                     STAGES, UNIT_KINDS, ApprovalRoute, Attachment, CustodyRecord, Item, LineDecision, MailLog, OpeningBalance,
                     Receipt, ReceiptLine, Request as Req, RequestLine, Site, Supplier, Unit, User,
                     TRANSFER_STATUS, VAT_RATE, Transfer, TransferLine)

APP_DIR = Path(__file__).parent
from contextlib import asynccontextmanager


async def _keep_awake():
    """Render المجاني بينام بعد 15 دقيقة من غير زيارات — البرنامج بيزور نفسه من العنوان الخارجي كل 10 دقايق."""
    import asyncio
    import httpx
    url = settings.BASE_URL + "/healthz"
    while True:
        await asyncio.sleep(600)
        try:
            async with httpx.AsyncClient(timeout=30) as c:
                await c.get(url)
        except Exception:  # noqa: BLE001
            pass


@asynccontextmanager
async def lifespan(_app):
    import asyncio
    init_db()
    task = asyncio.create_task(_keep_awake()) if "onrender.com" in settings.BASE_URL else None
    yield
    if task:
        task.cancel()


app = FastAPI(title=settings.APP_NAME, docs_url=None, redoc_url=None, openapi_url=None, lifespan=lifespan)
@app.middleware("http")
async def _security_headers(request: Request, call_next):
    """هيدرز أمان لكل الصفحات: منع تخمين نوع الملف، ومنع فتح البرنامج جوه موقع تاني، وإجبار HTTPS."""
    resp = await call_next(request)
    h = resp.headers
    h.setdefault("X-Content-Type-Options", "nosniff")
    h.setdefault("X-Frame-Options", "SAMEORIGIN")
    h.setdefault("Referrer-Policy", "same-origin")
    if settings.BASE_URL.startswith("https"):
        h.setdefault("Strict-Transport-Security", "max-age=31536000")
    return resp


app.add_middleware(GZipMiddleware, minimum_size=1000)   # الصفحات الكبيرة (الأرصدة) بتنزل أصغر 5-10 مرات
app.add_middleware(SessionMiddleware, secret_key=settings.SECRET_KEY, max_age=60 * 60 * 12,
                   https_only=settings.BASE_URL.startswith("https"), same_site="lax")
app.mount("/static", StaticFiles(directory=APP_DIR / "static"), name="static")
app.include_router(auth_router)
T = Jinja2Templates(directory=APP_DIR / "templates")
# سعر البيع للعميل في صرف المواد الخام موقوف لحين قرار الإدارة — الصرف يُحسب بسعر المستودع (المتوسط/سعر الكسارة)
SALE_PRICE_ON = False
T.env.globals.update(SALE_PRICE_ON=SALE_PRICE_ON, fmt=S.fmt, ITEM_CATS=ITEM_CATS, RAW_DESTS=RAW_DESTS, MONTHS_AR=S.MONTHS_AR, REQ_STATUS=REQ_STATUS, REQ_TYPES=REQ_TYPES, LINE_STATUS=LINE_STATUS, STAGES=STAGES,
                     UNIT_KINDS=UNIT_KINDS, ROLES=ROLES, APP_NAME=settings.APP_NAME, DEV_AUTH=settings.DEV_AUTH,
                     ENTITY_TYPES=ENTITY_TYPES, DIESEL_PURPOSES=DIESEL_PURPOSES, CUSTODY_CATEGORIES=CUSTODY_CATEGORIES,
                     TRANSFER_STATUS=TRANSFER_STATUS)

_TITLES = {"م/", "م.", "م", "أ/", "أ.", "أ", "د/", "د.", "د", "مهندس", "المهندس", "م.ـ", "أستاذ", "الأستاذ", "دكتور",
           "الدكتور", "eng", "eng.", "mr", "mr.", "dr", "dr."}


def greet_name(name):
    """الاسم في الترحيب: الاسم الأول، ومعاه اللقب لو موجود («م/ حسين» بدل «م/»)."""
    parts = (name or "").split()
    if not parts:
        return ""
    if parts[0].lower() in _TITLES and len(parts) > 1:
        return f"{parts[0]} {parts[1]}"
    return parts[0]


T.env.filters["greet_name"] = greet_name


def _asset_version():
    """رقم نسخة لملفات التصميم والحركة — بيتغير مع أي تعديل، فالمتصفح ياخد النسخة الجديدة بعد كل Deploy."""
    import hashlib
    h = hashlib.md5(usedforsecurity=False)   # رقم نسخة للملفات بس، مش للأمان
    for f in ("static/style.css", "static/anim.js", "static/charts.js", "static/picker.js", "static/rpcharts.js"):
        h.update((APP_DIR / f).read_bytes())
    return h.hexdigest()[:10]


T.env.globals["ASSET_V"] = _asset_version()


def _att_url(a):
    return a if a and a.startswith("http") else f"/files/{a}"


T.env.globals["att_url"] = _att_url

ALLOWED_EXT = {".pdf", ".jpg", ".jpeg", ".png", ".webp", ".xlsx", ".xls", ".docx", ".doc"}
IMAGE_EXT = {".jpg", ".jpeg", ".png", ".webp"}
SAFE_TYPES = {".pdf": "application/pdf", ".jpg": "image/jpeg", ".jpeg": "image/jpeg", ".png": "image/png",
              ".webp": "image/webp", ".xlsx": "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet",
              ".xls": "application/vnd.ms-excel", ".doc": "application/msword",
              ".docx": "application/vnd.openxmlformats-officedocument.wordprocessingml.document"}
DIESEL_CODE = "RM-DSL"


# ---------------- تهيئة ----------------
# أعمدة اتضافت لجداول موجودة — create_all ما بيضيفهاش، فبنضيفها هنا مرة واحدة
NEW_COLUMNS = [("custody_records", "photo", "VARCHAR(300)"), ("requests", "asphalt_tons", "FLOAT"),
               ("items", "crusher", "BOOLEAN DEFAULT FALSE"), ("requests", "raw_dest", "VARCHAR(15)"),
               ("requests", "customer", "VARCHAR(200)"), ("request_lines", "sale_price", "FLOAT"),
               ("custody_records", "item_id", "INTEGER"), ("receipts", "no_vat", "BOOLEAN DEFAULT FALSE"),
               ("opening_balances", "as_of", "DATE"), ("crusher_production", "attachment", "VARCHAR(300)"),
               ("receipts", "po_id", "INTEGER"), ("receipt_lines", "po_line_id", "INTEGER")]
DEFAULT_CRUSHER_PRICES = [("نجران", 12.95), ("مكة", 12.07), ("الكدمي", 12.59)]
CRUSHER_CODES = ("RM-G34", "RM-G38", "RM-G1", "RM-G15", "RM-PWD")   # نواتج الكسارة الافتراضية


def _add_missing_columns():
    insp = inspect(engine)
    with engine.begin() as conn:
        for table, col, ddl in NEW_COLUMNS:
            if table in insp.get_table_names() and col not in {c["name"] for c in insp.get_columns(table)}:
                conn.execute(text(f"ALTER TABLE {table} ADD COLUMN {col} {ddl}"))
                if (table, col) == ("items", "crusher"):   # أول مرة: البحص والبودرة نواتج كسارة
                    conn.execute(text("UPDATE items SET crusher = :t WHERE code IN :codes")
                                 .bindparams(bindparam("codes", expanding=True)), {"t": True, "codes": list(CRUSHER_CODES)})
                if (table, col) == ("opening_balances", "as_of"):   # الأرصدة المستوردة قبل كده = أول السنة
                    conn.execute(text("UPDATE opening_balances SET as_of = '2026-01-01'"))
                if (table, col) == ("requests", "raw_dest"):
                    conn.execute(text("UPDATE requests SET raw_dest = 'asphalt' WHERE type = 'raw'"))


def init_db():
    Base.metadata.create_all(engine)
    _add_missing_columns()
    with engine.begin() as con:  # توحيد صياغة ملاحظة العهد المستوردة قبل كده
        con.execute(text("UPDATE custody_records SET notes = REPLACE(notes, :o, :n) WHERE notes LIKE :l"),
                    {"o": "تاريخ الاستلام مش مسجل في الشيت", "n": "تاريخ الاستلام غير مسجل في الملف",
                     "l": "%تاريخ الاستلام مش مسجل في الشيت%"})
        # علامة استيراد المواد الخام القديمة كانت متخزنة مكان المرفق فبتظهر رابط فاتورة وهمي
        con.execute(text("UPDATE receipts SET attachment = NULL WHERE attachment = :m"), {"m": "استيراد مواد خام"})
    db = SessionLocal()
    try:
        if not db.query(User).first():
            db.add(User(email=settings.BOOTSTRAP_ADMIN_EMAIL.lower(), name=settings.BOOTSTRAP_ADMIN_NAME,
                        roles="admin", all_sites=True,
                        password_hash=hash_password(settings.BOOTSTRAP_ADMIN_PASSWORD)
                        if settings.BOOTSTRAP_ADMIN_PASSWORD else None))
        raw = [("RM-G34", "بحص 3/4"), ("RM-G38", "بحص 3/8"), ("RM-G1", "بحص 1 بوصة"), ("RM-G15", "بحص 1.5 بوصة"),
               ("RM-PWD", "بودرة"), ("RM-BIT", "بيتومين")]
        for code, name in raw:
            if not db.query(Item).filter(Item.code == code).first():
                db.add(Item(code=code, name=name, uom="طن", category="raw", crusher=code in CRUSHER_CODES))
        for old_name, new_name in CUSTODY_OLD_NAMES.items():
            db.query(CustodyRecord).filter(CustodyRecord.category == old_name).update({"category": new_name})
        if not db.query(Item).filter(Item.code == DIESEL_CODE).first():
            db.add(Item(code=DIESEL_CODE, name="ديزل", uom="لتر", category="raw"))
        sync_suppliers(db)
        # أسعار إنتاج الكسارات المبدئية (لو لسه ما اتحددتش) — بعد كده مدير النظام بس اللي يعدّلها
        from .models import AppSetting
        for s in db.query(Site):
            if db.get(AppSetting, f"crusher_price:{s.id}") is None:
                n = s.name.replace("ى", "ي").replace("ه", "ة")
                price = next((p for k, p in DEFAULT_CRUSHER_PRICES if k in n), None)
                if price:
                    S.set_crusher_price(db, s.id, price)
        db.commit()
        from .accounting import seed_chart, mark_dirty
        seed_chart(db)   # شجرة الحسابات القياسية (الناقص بس)
        mark_dirty()
    finally:
        db.close()


def sync_suppliers(db):
    """أي مورد مكتوب في فواتير قديمة ومش في قائمة الموردين بيتضاف لها (مرة لكل مورد — بدون تكرار نفس المورد بصيغ مختلفة)."""
    keys = {S.supplier_parts(n)[0] for (n,) in db.query(Supplier.name)}
    for (name,) in db.query(Receipt.supplier).filter(Receipt.supplier.isnot(None)).distinct().order_by(Receipt.supplier):
        name = " ".join(name.split())
        k = S.supplier_parts(name)[0]
        if not name or name.startswith("تحويل") or not k or k in keys:
            continue
        keys.add(k)
        db.add(Supplier(name=name[:200]))


def supplier_names(db):
    return [n for (n,) in db.query(Supplier.name).order_by(Supplier.name)]


def check_supplier(db, name, current=None):
    """المورد لازم يكون من القائمة (أو نفس المسجَّل على الفاتورة عند التعديل)."""
    name = " ".join((name or "").split())
    if not name:
        raise S.BusinessError("اختر المورد من القائمة أو أضف موردًا جديدًا")
    if current and name == current:
        return name
    if not db.query(Supplier).filter(Supplier.name == name).first():
        raise S.BusinessError(f"المورد «{name}» غير موجود في قائمة الموردين — اختره من القائمة أو أضفه موردًا جديدًا")
    return name


# ---------------- أدوات ----------------
@app.exception_handler(LoginRequired)
def _login_required(request: Request, exc: LoginRequired):
    if request.url.path.startswith("/api/"):
        return JSONResponse({"login": True}, status_code=401)
    return RedirectResponse(f"/login?next={request.url.path}", status_code=303)


@app.exception_handler(Forbidden)
def _forbidden(request: Request, exc: Forbidden):
    return HTMLResponse("<meta name=viewport content='width=device-width, initial-scale=1'>"
                        "<div dir=rtl style='font-family:Tahoma;padding:40px'>ليس لديك صلاحية لهذه الصفحة. "
                        "<a href='/'>الرئيسية</a></div>", status_code=403)


def audit_now(user, action, entity=None, entity_id=None, details=None, request=None):
    """سجل نشاط بجلسة مستقلة (للعمليات اللي ما بتستخدمش جلسة الطلب، زي الاستيراد)."""
    from .accounting import audit
    db = SessionLocal()
    try:
        audit(db, user, action, entity, entity_id, details, request)
        db.commit()
    finally:
        db.close()


def flash(request: Request, msg: str, kind="ok"):
    request.session["flash"] = list(request.session.get("flash", [])) + [[kind, msg]]   # تخصيص جديد عشان الجلسة تتحفظ


def render(request: Request, name: str, user: User | None = None, **ctx):
    fl = request.session.pop("flash", [])
    pending_n = transfer_n = po_pending_n = 0
    is_approver = False   # الاعتمادات تظهر بس للي عليه دور في مسار الاعتماد
    backup_due = None   # لمدير النظام: عدد الأيام من آخر نسخة يدوية لو عدّى أسبوع
    own = getattr(request.state, "db", None)  # نفس اتصال الطلب — من غير ما نفتح اتصال تاني
    db = own or SessionLocal()
    try:
        if user is not None:
            u = db.get(User, user.id)
            pending_n = len(S.pending_for(db, u))
            is_approver = db.query(ApprovalRoute.id).filter(ApprovalRoute.user_id == u.id).first() is not None
            if u.has("storekeeper"):  # تحويلات واردة بانتظار تأكيد الاستلام
                transfer_n = db.query(Transfer).filter(Transfer.status == "in_transit",
                                                       Transfer.to_site_id.in_(u.site_ids(db))).count()
            if u.has("manager", "final"):   # أوامر شراء بانتظار اعتمادي
                from .models import PurchaseOrder as _PO
                po_pending_n = db.query(_PO).filter(_PO.status == "pending", _PO.site_id.in_(u.site_ids(db))).count()
            if u.has("admin"):
                lb = last_backup(db, "manual")
                days = (datetime.now() - lb).days if lb else None
                if days is None or days >= 7:
                    backup_due = days if days is not None else -1
        theme = S.get_theme(db, user.id if user is not None else None)
        bi_links = _bi_links(db) if user is not None and user.has(*BI_ROLES) else []
    finally:
        if own is None:
            db.close()
    return T.TemplateResponse(request, name, {"user": user, "flashes": fl, "backup_due": backup_due, "path": request.url.path,
                                              "pending_n": pending_n, "transfer_n": transfer_n, "po_pending_n": po_pending_n, "theme": theme, "is_approver": is_approver,
                                              "bi_links": bi_links, **ctx})


# ---------------- روابط تقارير Power BI ----------------
BI_ROLES = ("admin", "manager", "final")   # مين يشوف زرار التقارير (فتح التقرير نفسه محتاج صلاحية على Power BI)


def _bi_links(db):
    """[(الاسم، الرابط)] من الإعداد bi_links — سطر لكل تقرير: الاسم | الرابط."""
    from .models import AppSetting
    row = db.get(AppSetting, "bi_links")
    out = []
    for line in (row.value if row else "").splitlines():
        name, _, url = line.partition("|")
        url = url.strip() or name.strip()
        if url.startswith("https://"):
            out.append(((name.strip() if _ else "") or "تقرير Power BI", url))
    return out


def back(url):
    return RedirectResponse(url, status_code=303)


def user_sites(db: Session, user: User):
    ids = user.site_ids(db)
    return db.query(Site).filter(Site.id.in_(ids), Site.active.is_(True)).order_by(Site.name).all()


def pick_site(db, user, site_id):
    sites = user_sites(db, user)
    if not sites:
        raise Forbidden()
    try:
        sid = int(site_id) if site_id else None
    except ValueError:
        sid = None
    return sites, next((s for s in sites if s.id == sid), sites[0])


def save_upload(db, upload, images_only=False):
    if upload is None or not getattr(upload, "filename", ""):
        return None
    ext = Path(upload.filename).suffix.lower()
    if images_only and ext not in IMAGE_EXT:
        raise S.BusinessError("يجب أن تكون الصورة بصيغة JPG أو PNG")
    if ext not in ALLOWED_EXT:
        raise S.BusinessError("نوع المرفق غير مسموح (PDF أو صورة أو Excel أو Word)")
    data = upload.file.read()
    if len(data) > 10 * 1024 * 1024:
        raise S.BusinessError("حجم المرفق أكبر من 10 ميجا")
    name = f"{uuid.uuid4().hex}{ext}"
    db.add(Attachment(key=name, filename=Path(upload.filename).name[:300],
                      content_type=SAFE_TYPES.get(ext, "application/octet-stream"), data=data))
    return name


def parse_month(v):
    """«2026-05» → (أول الشهر، أول الشهر اللي بعده) أو None."""
    try:
        y, m = (int(x) for x in str(v).split("-")[:2])
        start = date(y, m, 1)
    except (TypeError, ValueError):
        return None
    return start, date(y + (m == 12), m % 12 + 1, 1)


def month_label(mon):
    return f"{S.MONTHS_AR[mon[0].month - 1]} {mon[0].year}" if mon else ""


def parse_float(v):
    try:
        return float(str(v).replace(",", "").strip())
    except (TypeError, ValueError):
        return None


def parse_date(v, default=None):
    try:
        return date.fromisoformat(v)
    except (TypeError, ValueError):
        return default


def engineer_routes(db, user):
    """المهندس المعتمد (من غير مدير إنتاج/اعتماد نهائي/إدارة) يشوف طلباته بس: اللي في مساره في المرحلة 1
    (نوع الوحدة + الموقع)، واللي عملها أو اعتمدها. يرجّع None لو مفيش تقييد."""
    if not user.has("engineer") or user.has("manager", "final"):
        return None
    return [(r.site_id, r.unit_kind) for r in
            db.query(ApprovalRoute).filter(ApprovalRoute.user_id == user.id, ApprovalRoute.stage == 1)]


def engineer_filter(db, user):
    """شرط SQLAlchemy لطلبات المهندس، أو None."""
    routes = engineer_routes(db, user)
    if routes is None:
        return None
    conds = [Req.requester_id == user.id, Req.decisions.any(LineDecision.user_id == user.id)]
    for sid, kind in routes:
        c = [Req.site_id == sid] if sid else []
        if kind:
            c.append(Req.unit.has(Unit.kind == kind))
        conds.append(and_(*c) if c else Req.id.isnot(None))
    return or_(*conds)


def can_view_request(db, user, req):
    routes = engineer_routes(db, user)
    if routes is not None:
        kind = req.unit.kind if req.unit else None
        return (req.requester_id == user.id or any(d.user_id == user.id for d in req.decisions)
                or any((not sid or sid == req.site_id) and (not k or k == kind) for sid, k in routes))
    if req.site_id in user.site_ids(db) or (req.requester_id == user.id):
        return True
    return any(d.user_id == user.id for d in req.decisions) or S.can_approve(db, user, req)


# ---------------- فحص التشغيل ----------------
@app.get("/healthz")
def healthz():
    """لـ cron-job.org: بيصحّي Render من غير ما يلمس قاعدة البيانات (عشان Neon يفضل ينام ويوفّر ساعاته)."""
    return JSONResponse({"ok": True})


# ---------------- دخول تجريبي ----------------
@app.get("/dev-login", response_class=HTMLResponse)
def dev_login_page(request: Request, db: Session = Depends(get_db)):
    if not settings.DEV_AUTH:
        return back("/login")
    users = db.query(User).filter(User.active.is_(True)).order_by(User.name).all()
    return render(request, "dev_login.html", users=users)


@app.post("/dev-login")
async def dev_login(request: Request, db: Session = Depends(get_db)):
    if not settings.DEV_AUTH:
        return back("/login")
    form = await request.form()
    u = db.get(User, int(form.get("uid", 0) or 0))
    if not u:
        return back("/dev-login")
    request.session["uid"] = u.id
    request.session["seen"] = int(time.time())
    return back(request.session.pop("next", "/"))


@app.get("/denied", response_class=HTMLResponse)
def denied(request: Request):
    email = request.session.get("denied_email", "")
    return render(request, "denied.html", email=email)


@app.get("/files/{name}")
def get_file(name: str, db: Session = Depends(get_db), user: User = Depends(current_user)):
    from urllib.parse import quote
    from fastapi.responses import Response
    a = db.query(Attachment).filter_by(key=name).first()
    if not a:
        p = settings.UPLOAD_DIR / Path(name).name
        return FileResponse(p) if p.exists() else HTMLResponse("غير موجود", status_code=404)
    # نوع الملف من الامتداد (مش من اللي بعته المتصفح وقت الرفع) — والفتح جوه المتصفح للـ PDF والصور بس
    ext = Path(a.key).suffix.lower()
    ctype = SAFE_TYPES.get(ext, "application/octet-stream")
    disp = "inline" if ext in (".pdf", *IMAGE_EXT) else "attachment"
    return Response(a.data, media_type=ctype,
                    headers={"Content-Disposition": f"{disp}; filename*=UTF-8''{quote(a.filename)}"})


# ---------------- الدخول بكلمة المرور ----------------
_FAILS: dict = {}


@app.get("/signin", response_class=HTMLResponse)
def signin_page(request: Request):
    return render(request, "signin.html")


@app.post("/signin")
async def signin(request: Request, db: Session = Depends(get_db)):
    import time
    form = await request.form()
    email = (form.get("email") or "").strip().lower()
    ip = request.client.host if request.client else ""
    fails = [t for t in _FAILS.get(ip, []) if time.time() - t < 900]
    efails = [t for t in _FAILS.get("e:" + email, []) if time.time() - t < 900]   # لكل حساب كمان (حتى لو الـ IP اتغيّر)
    if len(fails) >= 10 or len(efails) >= 10:
        flash(request, "محاولات كثيرة — حاول بعد 15 دقيقة", "err")
        return back("/signin")
    u = db.query(User).filter(User.email == email, User.active.is_(True)).first()
    if not u or not check_password(form.get("password") or "", u.password_hash):
        AC.audit(db, None, "login_failed", "user", email[:40], None, request)
        db.commit()
        _FAILS[ip] = fails + [time.time()]
        if email:
            _FAILS["e:" + email] = efails + [time.time()]
        flash(request, "الإيميل أو كلمة المرور غير صحيحة", "err")
        return back("/signin")
    _FAILS.pop(ip, None)
    _FAILS.pop("e:" + email, None)
    nxt = request.session.get("next", "/")
    AC.audit(db, u, "login", "user", u.email[:40], None, request)
    db.commit()
    request.session.clear()
    request.session["uid"] = u.id
    request.session["seen"] = int(time.time())
    return back(nxt)


@app.get("/account", response_class=HTMLResponse)
def account(request: Request, db: Session = Depends(get_db), user: User = Depends(current_user)):
    return render(request, "account.html", user, form_theme=S.get_theme(db, user.id),
                  colors=S.THEME_COLORS, bgs=S.THEME_BGS, fonts=S.THEME_FONTS)


@app.post("/account")
async def account_post(request: Request, db: Session = Depends(get_db), user: User = Depends(current_user)):
    form = await request.form()
    u = db.get(User, user.id)
    new = form.get("new") or ""
    if u.password_hash and not check_password(form.get("old") or "", u.password_hash):
        flash(request, "كلمة المرور الحالية غير صحيحة", "err")
    elif len(new) < 8 or new != form.get("new2"):
        flash(request, "كلمة المرور الجديدة يجب ألا تقل عن 8 أحرف وأن تتطابق مع التأكيد", "err")
    else:
        u.password_hash = hash_password(new)
        db.commit()
        flash(request, "تم تغيير كلمة المرور")
    return back("/account#password")


@app.get("/api/notify")
def api_notify(db: Session = Depends(get_db), user: User = Depends(current_user)):
    """عدد الطلبات المنتظرة (اعتمادات + تحويلات واردة) — للتنبيه لو البرنامج مصغّر."""
    n = len(S.pending_for(db, user))
    if user.has("storekeeper"):
        n += db.query(Transfer).filter(Transfer.status == "in_transit", Transfer.to_site_id.in_(user.site_ids(db))).count()
    return JSONResponse({"n": n}, headers={"Cache-Control": "no-store"})


@app.post("/account/appearance")
async def account_appearance(request: Request, db: Session = Depends(get_db), user: User = Depends(current_user)):
    """المظهر الخاص بالمستخدم — ما بيأثرش على حد تاني."""
    form = await request.form()
    if form.get("reset"):
        S.reset_user_theme(db, user.id)
        flash(request, "تمت استعادة المظهر الافتراضي")
        return back("/account")
    try:
        S.save_theme(db, (form.get("primary") or "").strip(), S.pick_bg(form), form.get("font"), user_id=user.id)
    except S.BusinessError as e:
        flash(request, str(e), "err")
        return back("/account")
    flash(request, "تم حفظ المظهر الخاص بك")
    return back("/account")


# ---------------- لوحة المتابعة ----------------
def can_see_full_dashboard(user):
    """اللوحة الكاملة (القيم المالية) للمعتمدين ومدير النظام بس."""
    return user.has("engineer", "manager", "final")


def last_12_months(d_to):
    months, y, m = [], d_to.year, d_to.month
    for _ in range(12):
        months.insert(0, (y, m))
        y, m = (y - 1, 12) if m == 1 else (y, m - 1)
    return months


def month_after(ym):
    y, m = ym
    return date(y + (m == 12), m % 12 + 1, 1)


SUB_COLORS = {"asphalt": 3, "crusher": 4, "concrete": 5, "transport": 6, "other": 7}   # ألوان أنواع الوحدات (غير ألوان الفروع)


def kind_charts(rows, months, sel, pivot_sites, sites, kinds, link=None, pill=False):
    """رسم شهري منفصل لكل نوع وحدة (الكسارات، الخلاطات، ...) — وجوه كل رسم مقارنة الفروع.
    rows: (site_id, date, value, kind). الضغط على عمود بيفتح صرف النوع ده بس (&kind=)."""
    rows = list(rows)
    out = []
    for k, name in kinds.items():
        sub = [(r[0], r[1], r[2]) for r in rows if (r[3] if r[3] in kinds else "other") == k]
        if not any(r[2] for r in sub):
            continue
        klink = (lambda sid, y, m, k=k: link(sid, y, m) + f"&kind={k}") if link else None
        mc = monthly_charts(sub, months, sel, pivot_sites, sites, link=klink, h2=320, pill=pill)
        out.append(dict(key=k, name=name, c=SUB_COLORS.get(k, 7), total=mc["total"], mc=mc))
    return out


def monthly_charts(rows, months, sel, pivot_sites, sites, link=None, subs=None, h2=400, pill=False):
    """rows: (site_id, date, value[, sub]) → قيم شهرية لكل فرع + رسمين: «الإجمالي» (مقسوم بالفرع) و«مقارنة الفروع».
    subs (اختياري، dict مفتاح → اسم، زي أنواع الوحدات): في المقارنة كل عمود فرع بيتقسم بالـ subs، ولفرع واحد
    المقارنة بتبقى عمود لكل sub. لون كل فرع ثابت حسب ترتيبه."""
    monthly = {k: {} for k in months}
    sub_m = {k: {} for k in months}
    for row in rows:
        sid, d, v = row[0], row[1], row[2]
        if d and (d.year, d.month) in monthly:
            cell = monthly[(d.year, d.month)]
            cell[sid] = cell.get(sid, 0) + (v or 0)
            if subs:
                sk = row[3] if row[3] in subs else "other"
                sc_ = sub_m[(d.year, d.month)].setdefault(sid, {})
                sc_[sk] = sc_.get(sk, 0) + (v or 0)
    data = [dict(y=y, m=m, by=monthly[(y, m)], sub=sub_m[(y, m)], total=sum(monthly[(y, m)].values())) for y, m in months]
    names = {s.id: s.name for s in pivot_sites}
    short = {s.id: (s.name.split()[0] if s.name.split() else s.name) for s in pivot_sites}   # «الكدمي جازان» ← «الكدمي»
    for p in data:
        p["by_named"] = [(sid, (names[sid], p["by"][sid])) for sid in sorted(p["by"]) if sid in names and p["by"][sid]]
        if link:   # الشهر كله (لفرع واحد: الفرع ده)
            p["url"] = link(sel.id if sel else (pivot_sites[0].id if len(pivot_sites) == 1 else None), p["y"], p["m"])
    chart_sites = sorted((s for s in pivot_sites if any(p["by"].get(s.id) for p in data)),
                         key=lambda s: s.id) if not sel else []
    site_color = {s.id: i % 8 for i, s in enumerate(sorted(sites, key=lambda s: s.id))}
    sub_keys = [k for k in (subs or {}) if any(sid_v.get(k) for p in data for sid_v in p["sub"].values())]
    sub_legend = [dict(name=subs[k], c=SUB_COLORS.get(k, 7),
                       total=sum(v.get(k, 0) for p in data for v in p["sub"].values())) for k in sub_keys]
    chart2, legend = None, []
    rk = dict(r_max=99) if pill else {}   # pill = أعمدة كبسولة (لوحة المتابعة)
    if len(chart_sites) > 1:
        keys = [s.id for s in chart_sites]
        chart = S.stacked_chart([p["by"] for p in data], keys, bar_max=34, h=260, **rk)
        if sub_keys:
            chart2 = S.grouped_chart([p["sub"] for p in data], keys, subs=sub_keys, h=400, pad_t=100, bar_max=30, **rk)
        else:
            chart2 = S.grouped_chart([p["by"] for p in data], keys, h=h2, pad_t=90, bar_max=30, **rk)
        for b in chart["bars"]:
            for sg in b["segs"]:
                sg["c"] = site_color[chart_sites[sg["k"]].id]
        for b, p in zip(chart2["bars"], data):
            for col in b["segs"]:
                sid = chart_sites[col["k"]].id
                col["c"], col["label"] = site_color[sid], short.get(sid, "")
                col["url"] = link(sid, p["y"], p["m"]) if link else None
                for part in col["parts"]:
                    part["c"] = SUB_COLORS.get(sub_keys[part["s"]], 7)
        legend = [dict(name=s.name, c=site_color[s.id], total=sum(p["by"].get(s.id, 0) for p in data)) for s in chart_sites]
    else:
        chart = S.column_chart([p["total"] for p in data], bar_max=34, h=260, **rk)
        if len(sub_keys) > 1:   # فرع واحد: عمود لكل نوع وحدة
            per = [{k: sum(v.get(k, 0) for v in p["sub"].values()) for k in sub_keys} for p in data]
            chart2 = S.grouped_chart(per, sub_keys, h=300, pad_t=56, bar_max=26, **rk)
            for b, p in zip(chart2["bars"], data):
                for col in b["segs"]:
                    k = sub_keys[col["k"]]
                    col["c"], col["label"] = SUB_COLORS.get(k, 7), subs[k]
                    col["url"] = p.get("url")
    return dict(data=data, chart=chart, chart2=chart2, site_c=site_color, legend=legend, sites=pivot_sites,
                total=sum(p["total"] for p in data), sub_legend=sub_legend if chart2 and sub_keys else [],
                cmp_label="مقارنة الفروع" if len(chart_sites) > 1 else "حسب نوع الوحدة")


@app.get("/", response_class=HTMLResponse)
def dashboard(request: Request, site: str | None = None, date_from: str | None = None, date_to: str | None = None,
              db: Session = Depends(get_db), user: User = Depends(current_user)):
    sites = user_sites(db, user)
    if not can_see_full_dashboard(user):
        mine = (db.query(Req).filter(Req.requester_id == user.id).order_by(Req.created_at.desc()).limit(30).all())
        incoming = []
        if user.has("storekeeper"):
            incoming = (db.query(Transfer).filter(Transfer.status == "in_transit",
                                                  Transfer.to_site_id.in_([s.id for s in sites]))
                        .order_by(Transfer.date).all())
        return render(request, "dashboard_simple.html", user, sel=None, mine=mine, incoming=incoming)

    site_ids = [s.id for s in sites]
    sel = next((s for s in sites if str(s.id) == str(site)), None)
    ids = [sel.id] if sel else site_ids
    today = date.today()
    d_from = parse_date(date_from, today.replace(day=1))
    d_to = parse_date(date_to, today)
    if d_to < d_from:
        d_from, d_to = d_to, d_from
    period = Req.work_date.between(d_from, d_to)

    my_pending = S.pending_for(db, user)
    base = db.query(Req).filter(Req.site_id.in_(ids))
    ef = engineer_filter(db, user)
    if ef is not None:
        base = base.filter(ef)
    pending_by_stage = {s: base.filter(Req.status == "pending", Req.current_stage == s).count() for s in STAGES}
    period_reqs = base.filter(period).count()
    approved = [Req.site_id.in_(ids), Req.status.in_(["approved", "partial"]), RequestLine.status == "approved", period]

    # التحويلات القديمة من شيتات Excel (صرف على وحدة «تحويل...» ووارد من مورد «تحويل...») مش صرف ولا مشتريات
    not_tr_req = or_(Req.unit_id.is_(None), ~Req.unit_id.in_(select(Unit.id).where(Unit.name.like("تحويل%"))))
    not_tr_rec = and_(or_(Receipt.supplier.is_(None), ~Receipt.supplier.like("تحويل%")),
                      or_(Receipt.invoice_no.is_(None), ~Receipt.invoice_no.like("%تحويل%")))
    # صرف قطع الغيار: حسب الوحدة (موقع واحد) أو جدول نوع الوحدة × الفروع (كل المواقع)
    rows = (db.query(Req.site_id, Unit.kind, Unit.name, func.sum(RequestLine.value), func.count(func.distinct(Req.id)))
            .select_from(RequestLine).join(Req).outerjoin(Unit, Unit.id == Req.unit_id)
            .filter(Req.type == "spare", not_tr_req, *approved).group_by(Req.site_id, Unit.kind, Unit.name).all())
    period_spend = sum(r[3] or 0 for r in rows)
    pivot_sites = [s for s in sites if s.id in ids]
    if sel:
        spend = sorted(([u or "-", UNIT_KINDS.get(k, ""), v or 0, c] for _, k, u, v, c in rows), key=lambda x: -x[2])
    else:
        spend = {}
        for sid, k, _, v, _ in rows:
            spend.setdefault(k or "other", {}).setdefault(sid, 0.0)
            spend[k or "other"][sid] += v or 0
        spend = [(UNIT_KINDS.get(k, k), spend[k]) for k in UNIT_KINDS if k in spend]

    # المواد الخام (كميات): حسب المادة، ولو كل المواقع: المادة × الفروع
    raw = (db.query(Req.site_id, Item.name, Item.uom, RequestLine.diesel_purpose, func.sum(RequestLine.qty))
           .select_from(RequestLine).join(Req).join(Item)
           .filter(Req.type == "raw", *approved).group_by(Req.site_id, Item.name, Item.uom, RequestLine.diesel_purpose)
           .order_by(Item.name).all())
    raw_pivot = {}
    for sid, n, uom, purpose, q in raw:
        key = (f"{n} — {purpose}" if purpose else n, uom)
        raw_pivot.setdefault(key, {}).setdefault(sid, 0.0)
        raw_pivot[key][sid] += q or 0
    raw_pivot = sorted(raw_pivot.items())

    # المشتريات (الوارد = الكمية × سعر الوحدة + ضريبة 15%): قيمة الفترة + آخر 12 شهر لحد شهر «إلى تاريخ»
    # التحويلات مستبعدة (not_tr_rec) فالضريبة بتتحسب على فواتير الموردين بس
    line_val = func.sum(ReceiptLine.qty * ReceiptLine.unit_price) * (1 + VAT_RATE)
    period_purchases = (db.query(line_val).select_from(ReceiptLine).join(Receipt)
                        .filter(Receipt.site_id.in_(ids), not_tr_rec, Receipt.date.between(d_from, d_to)).scalar() or 0)
    months = last_12_months(d_to)
    first, last = date(*months[0], 1), month_after(months[-1])
    pill = S.get_theme(db, user.id)["dark"]   # أعمدة كبسولة مع الشكل الغامق بس (خلفية غامقة من الإعدادات)
    purchases = monthly_charts(
        db.query(Receipt.site_id, Receipt.date, line_val).select_from(ReceiptLine).join(Receipt)
        .filter(Receipt.site_id.in_(ids), not_tr_rec, Receipt.date >= first, Receipt.date < last)
        .group_by(Receipt.id, Receipt.site_id, Receipt.date), months, sel, pivot_sites, sites,
        link=lambda sid, y, m: f"/receipts?month={y}-{m:02d}" + (f"&site={sid}" if sid else ""), pill=pill)
    # صرف قطع الغيار المعتمد شهرياً (نفس الشكل والمقارنة)
    issue_rows = (db.query(Req.site_id, Req.work_date, func.sum(RequestLine.value), Unit.kind).select_from(RequestLine).join(Req)
                  .outerjoin(Unit, Unit.id == Req.unit_id)
                  .filter(Req.type == "spare", Req.site_id.in_(ids), Req.status.in_(["approved", "partial"]), not_tr_req,
                          RequestLine.status == "approved", Req.work_date >= first, Req.work_date < last)
                  .group_by(Req.id, Req.site_id, Req.work_date, Unit.kind).all())
    issue_link = lambda sid, y, m: f"/requests?type=spare&ok=1&month={y}-{m:02d}" + (f"&site={sid}" if sid else "")
    issues = monthly_charts([(r[0], r[1], r[2]) for r in issue_rows], months, sel, pivot_sites, sites, link=issue_link, pill=pill)
    issues["kinds"] = kind_charts(issue_rows, months, sel, pivot_sites, sites, UNIT_KINDS, link=issue_link, pill=pill)

    top_items = (db.query(Item.code, Item.name, Item.uom, func.sum(RequestLine.qty), func.sum(RequestLine.value))
                 .select_from(RequestLine).join(Req).join(Item).filter(Req.type == "spare", not_tr_req, *approved)
                 .group_by(Item.code, Item.name, Item.uom).order_by(func.sum(RequestLine.value).desc()).limit(10).all())
    recent = base.order_by(Req.created_at.desc()).limit(8).all()
    return render(request, "dashboard.html", user, sites=sites, sel=sel, d_from=d_from, d_to=d_to,
                  my_pending=my_pending, pending_by_stage=pending_by_stage, period_reqs=period_reqs,
                  period_spend=period_spend, spend=spend, pivot_sites=pivot_sites, raw_pivot=raw_pivot,
                  top_items=top_items,
                  period_purchases=period_purchases, purchases=purchases, issues=issues,
                  recent=recent)


_STAGNANT_CACHE = {}


@app.get("/stagnant", response_class=HTMLResponse)
def stagnant(request: Request, site: str | None = None, days: int = 180, db: Session = Depends(get_db),
             user: User = Depends(current_user)):
    if not (can_see_full_dashboard(user) or user.has("storekeeper")):
        raise Forbidden()
    sites = user_sites(db, user)
    sel = next((s for s in sites if str(s.id) == str(site)), None)
    days = days if days in S.STAGNANT_DAYS else 180
    ids = [sel.id] if sel else [s.id for s in sites]
    # الحساب تقيل (كل حركات المواقع)، فبيتحفظ دقيقة واحدة: لو كذا حد فتح الصفحة في نفس الوقت تتحسب مرة واحدة
    months = last_12_months(date.today())
    key = (tuple(sorted(ids)), days, date.today())
    hit = _STAGNANT_CACHE.get(key)
    if hit and time.monotonic() - hit[0] < 60:
        rows, left = hit[1], hit[2]
    else:
        cache = {}
        rows = S.stagnant_items(db, ids, days, cache=cache)
        # رواكد المشتريات: قيمة اللي لسه ما اتصرفش من وارد كل شهر (آخر 12 شهر)
        left = S.unissued_purchases(db, ids, date(*months[0], 1), cache=cache)
        for k in [k for k, v in _STAGNANT_CACHE.items() if time.monotonic() - v[0] >= 60]:
            del _STAGNANT_CACHE[k]
        _STAGNANT_CACHE[key] = (time.monotonic(), rows, left)
    unissued = monthly_charts(((sid, d, v) for sid, d, v, _ in left), months, sel, sites if not sel else [sel], sites)
    bought = {}
    for sid, d, _, v in left:
        bought[(d.year, d.month)] = bought.get((d.year, d.month), 0) + v
    for p in unissued["data"]:
        p["bought"] = bought.get((p["y"], p["m"]), 0)
    return render(request, "stagnant.html", user, sites=sites, sel=sel, days=days, rows=rows,
                  total=sum(r["value"] for r in rows), day_opts=S.STAGNANT_DAYS, unissued=unissued)


# ---------------- API ----------------
@app.get("/api/stock")
def api_stock(site: int, db: Session = Depends(get_db), user: User = Depends(current_user)):
    if site not in user.site_ids(db):
        raise Forbidden()
    st = S.stock_table(db, site)
    items = db.query(Item).filter(Item.category == "spare", Item.active.is_(True)).order_by(Item.code).all()
    iss = S.issued_summary(db, site, [i.id for i in items], date.today())
    return JSONResponse([{"id": i.id, "code": i.code, "name": i.name, "uom": i.uom,
                          "available": round(st[i.id]["available"], 3) if i.id in st else 0,
                          "cur": round(st[i.id]["cur"], 3) if i.id in st else 0,
                          "m_qty": round(iss[i.id]["m_qty"], 3) if i.id in iss else 0,
                          "m_n": iss[i.id]["m_n"] if i.id in iss else 0,
                          "y_qty": round(iss[i.id]["y_qty"], 3) if i.id in iss else 0,
                          "y_n": iss[i.id]["y_n"] if i.id in iss else 0} for i in items])


# ---------------- الطلبات ----------------
@app.get("/requests", response_class=HTMLResponse)
def requests_list(request: Request, type: str = "", status: str = "", site: str = "", q: str = "",
                  mine: str = "", month: str = "", ok: str = "", kind: str = "", page: int = 1,
                  db: Session = Depends(get_db), user: User = Depends(current_user)):
    sites = user_sites(db, user)
    qry = db.query(Req).filter(or_(Req.site_id.in_([s.id for s in sites]), Req.requester_id == user.id))
    ef = engineer_filter(db, user)
    if ef is not None:   # مهندس الكسارة يشوف طلبات الكسارة بس، ومهندس الخلاطة طلبات الخلاطة بس
        qry = qry.filter(ef)
    if type in REQ_TYPES:
        qry = qry.filter(Req.type == type)
    if status in REQ_STATUS:
        qry = qry.filter(Req.status == status)
    if site.isdigit():
        qry = qry.filter(Req.site_id == int(site))
    if mine:
        qry = qry.filter(Req.requester_id == user.id)
    mon = parse_month(month)
    if mon:
        qry = qry.filter(Req.work_date >= mon[0], Req.work_date < mon[1])
    if ok:   # المعتمد (نهائي أو جزئي) — من رسم الصرف الشهري
        qry = qry.filter(Req.status.in_(["approved", "partial"]))
    if kind in UNIT_KINDS:   # نوع الوحدة (من رسم «حسب الوحدة») — «أخرى» تشمل الطلبات من غير وحدة
        if kind == "other":
            known = [k for k in UNIT_KINDS if k != "other"]
            qry = qry.filter(or_(Req.unit_id.is_(None), Req.unit.has(or_(Unit.kind.is_(None), Unit.kind.notin_(known)))))
        else:
            qry = qry.filter(Req.unit.has(Unit.kind == kind))
    else:
        kind = ""
    if q.strip():
        like = f"%{q.strip()}%"
        qry = qry.filter(or_(Req.req_no.ilike(like), Req.reason.ilike(like), Req.requester_name.ilike(like),
                             Req.lines.any(RequestLine.item.has(or_(Item.name.ilike(like), Item.code.ilike(like))))))
    total = qry.count()
    per = 50
    rows = (qry.options(selectinload(Req.lines).selectinload(RequestLine.item), selectinload(Req.site), selectinload(Req.unit),
                        selectinload(Req.requester))
            .order_by(Req.work_date.desc(), Req.id.desc()).offset((page - 1) * per).limit(per).all())
    return render(request, "requests_list.html", user, rows=rows, total=total, page=page, pages=(total + per - 1) // per,
                  sites=sites, f=dict(type=type, status=status, site=site, q=q, mine=mine, month=month if mon else "", ok=ok, kind=kind),
                  month_label=month_label(mon))


@app.get("/requests/new/spare", response_class=HTMLResponse)
def new_spare(request: Request, site: str | None = None, db: Session = Depends(get_db),
              user: User = Depends(require("requester", "storekeeper"))):
    sites, sel = pick_site(db, user, site)
    units = [u for u in sel.units if u.active]
    return render(request, "request_spare.html", user, sites=sites, sel=sel, units=units, today=date.today())


@app.post("/requests/new/spare")
async def new_spare_post(request: Request, db: Session = Depends(get_db),
                         user: User = Depends(require("requester", "storekeeper"))):
    form = await request.form()
    sites, sel = pick_site(db, user, form.get("site_id"))
    direct = bool(form.get("direct")) and user.has("admin")
    try:
        AC.check_lock(db, parse_date(form.get("work_date"), date.today()), "تسجيل طلب")
        unit = db.get(Unit, int(form.get("unit_id") or 0))
        if unit and unit.site_id != sel.id:
            unit = None
        lines = []
        for iid, qty in zip(form.getlist("item_id"), form.getlist("qty")):
            if not iid and not qty:
                continue
            item = db.get(Item, int(iid)) if str(iid).isdigit() else None
            if not item or item.category != "spare":
                raise S.BusinessError("اختر الصنف من القائمة")
            lines.append(dict(item=item, qty=parse_float(qty)))
        req = S.create_request(db, rtype="spare", site=sel, unit=unit, requester=user,
                               work_date=parse_date(form.get("work_date"), date.today()),
                               reason=form.get("reason"), lines=lines, direct=direct)
    except S.BusinessError as e:
        db.rollback()
        flash(request, str(e), "err")
        return back(f"/requests/new/spare?site={sel.id}")
    if direct:
        AC.audit(db, user, "create", "direct_issue", req.req_no, {"التاريخ": req.work_date, "الموقع": sel.name}, request)
        db.commit()
    flash(request, f"تم تسجيل الصرف المباشر {req.req_no} (معتمد)" if direct else f"تم إرسال الطلب {req.req_no} للاعتماد")
    return back(f"/requests/{req.id}")


@app.get("/requests/new/raw", response_class=HTMLResponse)
def new_raw(request: Request, site: str | None = None, dest: str = "", unit: str = "", db: Session = Depends(get_db),
            user: User = Depends(require("requester", "storekeeper"))):
    sites, sel = pick_site(db, user, site)
    # «الجهة المستلمة» حقل واحد: وحدات الموقع (خلاطة أسفلت / محطة خرسانة) + بيع لعميل + مشروع للشركة
    units = [u for u in sel.units if u.active and u.kind in ("crusher", "asphalt", "concrete")]
    def _ulabel(u):   # «اسفلت» ← «اسفلت — خلاطة أسفلت»؛ «خلاطة اسفلت» تفضل زي ما هي
        n = u.name.replace("أ", "ا").replace("ة", "ه")
        return u.name if ("خلاط" in n or "خرسان" in n or "محطه" in n or "كسار" in n) else f"{u.name} — {RAW_DESTS[u.kind]}"
    # العميل أو المشروع بيتحدد تحت في كل سطر (نوع الجهة)، فالقايمة فوق فيها الوحدات بس
    targets = [(f"u{u.id}", _ulabel(u), u.kind, u) for u in units]
    if not targets:
        return render(request, "request_raw.html", user, sites=sites, sel=sel, targets=[], chosen=("", "", "", None),
                      items=[], today=date.today(), dest="", unit=None)
    chosen = next((t for t in targets if t[0] == f"u{unit}"), None) if unit else None
    if not chosen and dest in ("crusher", "asphalt", "concrete"):
        chosen = next((t for t in targets if t[2] == dest), None)
    chosen = chosen or targets[0]
    items = db.query(Item).filter(Item.category == "raw", Item.code != DIESEL_CODE, Item.active.is_(True)).order_by(Item.id).all()
    return render(request, "request_raw.html", user, sites=sites, sel=sel, targets=targets, chosen=chosen, items=items,
                  today=date.today(), dest=chosen[2], unit=chosen[3])


@app.post("/requests/new/raw")
async def new_raw_post(request: Request, db: Session = Depends(get_db),
                       user: User = Depends(require("requester", "storekeeper"))):
    form = await request.form()
    sites, sel = pick_site(db, user, form.get("site_id"))
    dest = form.get("dest") if form.get("dest") in RAW_DESTS else "asphalt"
    direct = bool(form.get("direct")) and user.has("admin")
    try:
        AC.check_lock(db, parse_date(form.get("work_date"), date.today()), "تسجيل طلب")
        unit, tons, customer = None, None, None
        if dest in ("crusher", "asphalt", "concrete"):
            unit = db.get(Unit, int(form.get("unit_id") or 0))
            if not unit or unit.site_id != sel.id or unit.kind != dest:
                raise S.BusinessError({"asphalt": "اختر خلاطة الاسفلت", "concrete": "اختر محطة الخرسانة"}.get(dest, "اختر الكسارة"))
        party_tons = []
        if dest == "asphalt":
            # أطنان الأسفلت لكل جهة؛ الإجمالي = مجموعها (أو الرقم المكتوب لو مفيش توزيع)
            for et, en, t in zip(form.getlist("pt_type"), form.getlist("pt_name"), form.getlist("pt_tons")):
                v = parse_float(t)
                if (en or "").strip() and v and v > 0:
                    party_tons.append((et if et in ENTITY_TYPES else None, en.strip()[:200], v))
            tons = sum(t for _, _, t in party_tons) if party_tons else parse_float(form.get("asphalt_tons"))
            if not tons or tons <= 0:
                raise S.BusinessError("أدخل الكمية المنتجة من الأسفلت (طن) لكل جهة")
        if dest in ("sale", "project"):
            customer = (form.get("customer") or "").strip()
            if not customer:
                raise S.BusinessError("أدخل اسم العميل" if dest == "sale" else "أدخل اسم المشروع")
        lines = []
        if dest == "project":
            for iid, qty in zip(form.getlist("item_id"), form.getlist("qty")):
                if not qty:
                    continue
                item = db.get(Item, int(iid)) if str(iid).isdigit() else None
                if not item or item.category != "raw" or item.code == DIESEL_CODE:
                    raise S.BusinessError("اختر المادة من القائمة")
                lines.append(dict(item=item, qty=parse_float(qty), entity_type="مشروع", entity_name=customer))
        elif dest == "sale":
            sps = form.getlist("sale_price")
            for n, (iid, qty) in enumerate(zip(form.getlist("item_id"), form.getlist("qty"))):
                price = sps[n] if n < len(sps) else None
                if not qty and not price:
                    continue
                item = db.get(Item, int(iid)) if str(iid).isdigit() else None
                if not item or item.category != "raw" or item.code == DIESEL_CODE:
                    raise S.BusinessError("اختر المادة من القائمة")
                p = parse_float(price) if SALE_PRICE_ON else None
                if SALE_PRICE_ON and (not p or p <= 0):
                    raise S.BusinessError(f"أدخل سعر البيع للمادة «{item.name}»")
                lines.append(dict(item=item, qty=parse_float(qty), sale_price=p, entity_type="عميل", entity_name=customer))
        else:
            prices = form.getlist("sale_price")
            for n, (et, en, iid, qty) in enumerate(zip(form.getlist("entity_type"), form.getlist("entity_name"),
                                                       form.getlist("item_id"), form.getlist("qty"))):
                if not (en or "").strip() and not qty:
                    continue
                sp = parse_float(prices[n]) if SALE_PRICE_ON and n < len(prices) else None   # سعر البيع (اختياري — للعميل)
                item = db.get(Item, int(iid)) if str(iid).isdigit() else None
                if not item or item.category != "raw" or item.code == DIESEL_CODE:
                    raise S.BusinessError("اختر المادة من القائمة")
                if et not in ENTITY_TYPES:
                    raise S.BusinessError("اختر نوع الجهة (مشروع / عميل)")
                if not (en or "").strip():
                    raise S.BusinessError("أدخل اسم الجهة")
                lines.append(dict(item=item, qty=parse_float(qty), entity_type=et, entity_name=en.strip(),
                                  sale_price=sp if sp and sp > 0 else None))
        if dest == "asphalt":
            diesel = db.query(Item).filter(Item.code == DIESEL_CODE).one()
            for purpose in DIESEL_PURPOSES:
                q = parse_float(form.get(f"diesel_{purpose}"))
                if q:
                    lines.append(dict(item=diesel, qty=q, diesel_purpose=purpose))
        req = S.create_request(db, rtype="raw", site=sel, unit=unit, requester=user,
                               work_date=parse_date(form.get("work_date"), date.today()),
                               reason=form.get("reason"), lines=lines, asphalt_tons=tons, raw_dest=dest, customer=customer,
                               party_tons=party_tons, direct=direct)
    except S.BusinessError as e:
        db.rollback()
        flash(request, str(e), "err")
        return back(f"/requests/new/raw?site={sel.id}&dest={dest}" + (f"&unit={unit.id}" if unit else ""))
    if direct:
        AC.audit(db, user, "create", "direct_issue", req.req_no, {"التاريخ": req.work_date, "الموقع": sel.name}, request)
        db.commit()
    flash(request, f"تم تسجيل الصرف المباشر {req.req_no} (معتمد)" if direct else f"تم إرسال الطلب {req.req_no} للاعتماد")
    return back(f"/requests/{req.id}")


# ---------------- إنتاج الكسارات ----------------
@app.get("/production", response_class=HTMLResponse)
def production_list(request: Request, site: str | None = None, date_from: str | None = None, date_to: str | None = None,
                    unit: str | None = None, db: Session = Depends(get_db), user: User = Depends(current_user)):
    sites, sel = pick_site(db, user, site)
    today = date.today()
    d_from, d_to = parse_date(date_from, today.replace(month=1, day=1)), parse_date(date_to, today)
    if d_to < d_from:
        d_from, d_to = d_to, d_from
    units = [u for u in sel.units if u.kind == "crusher"]
    unit_id = int(unit) if unit and unit.isdigit() and any(u.id == int(unit) for u in units) else None
    qry = (db.query(CrusherProduction).options(selectinload(CrusherProduction.lines).selectinload(CrusherProductionLine.item),
                                               selectinload(CrusherProduction.unit), selectinload(CrusherProduction.user))
           .filter(CrusherProduction.site_id == sel.id, CrusherProduction.date.between(d_from, d_to)))
    if unit_id:
        qry = qry.filter(CrusherProduction.unit_id == unit_id)
    rows = qry.order_by(CrusherProduction.date.desc(), CrusherProduction.id.desc()).all()
    # عمود لكل مادة، وإجمالي كل مادة (الكمية والقيمة) في الفترة
    mats = {}
    for p in rows:
        for l in p.lines:
            m = mats.setdefault(l.item_id, dict(item=l.item, qty=0.0, value=0.0))
            m["qty"] += l.qty or 0
            m["value"] += l.value
    mats = sorted(mats.values(), key=lambda m: m["item"].id)
    for p in rows:
        p.by_item = {}
        for l in p.lines:
            p.by_item[l.item_id] = p.by_item.get(l.item_id, 0) + (l.qty or 0)
    return render(request, "production.html", user, sites=sites, sel=sel, rows=rows, mats=mats, units=units,
                  unit_id=unit_id, d_from=d_from, d_to=d_to, price=S.crusher_price(db, sel.id))


@app.get("/production/new", response_class=HTMLResponse)
def production_new(request: Request, site: str | None = None, db: Session = Depends(get_db),
                   user: User = Depends(require("storekeeper"))):
    sites, sel = pick_site(db, user, site)
    units = [u for u in sel.units if u.active and u.kind == "crusher"]
    items = db.query(Item).filter(Item.category == "raw", Item.crusher.is_(True), Item.active.is_(True)).order_by(Item.id).all()
    return render(request, "production_new.html", user, sites=sites, sel=sel, units=units, items=items,
                  price=S.crusher_price(db, sel.id), today=date.today())


@app.post("/production/new")
async def production_new_post(request: Request, db: Session = Depends(get_db), user: User = Depends(require("storekeeper"))):
    form = await request.form()
    sites, sel = pick_site(db, user, form.get("site_id"))
    try:
        unit = db.get(Unit, int(form.get("unit_id") or 0))
        if not unit or unit.site_id != sel.id or unit.kind != "crusher":
            raise S.BusinessError("اختر الكسارة")
        price = S.crusher_price(db, sel.id)
        if price <= 0:
            raise S.BusinessError("لم يُحدَّد سعر إنتاج الكسارة لهذا الموقع — راجع مدير النظام")
        AC.check_lock(db, parse_date(form.get("date"), date.today()), "تسجيل إنتاج")
        rec = CrusherProduction(site_id=sel.id, unit_id=unit.id, date=parse_date(form.get("date"), date.today()),
                                notes=(form.get("notes") or "").strip() or None, created_by=user.id)
        for iid, qty in zip(form.getlist("item_id"), form.getlist("qty")):
            q = parse_float(qty)
            if not q:
                continue
            item = db.get(Item, int(iid)) if str(iid).isdigit() else None
            if not item or item.category != "raw" or not item.crusher:
                raise S.BusinessError("اختر المادة من القائمة")
            if q <= 0:
                raise S.BusinessError(f"الكمية غير صحيحة للمادة «{item.name}»")
            rec.lines.append(CrusherProductionLine(item_id=item.id, qty=q, unit_price=price))
        if not rec.lines:
            raise S.BusinessError("أدخل كمية مادة واحدة على الأقل")
        rec.attachment = save_upload(db, form.get("attachment"))
        db.add(rec)
        db.commit()
    except S.BusinessError as e:
        db.rollback()
        flash(request, str(e), "err")
        return back(f"/production/new?site={sel.id}")
    flash(request, f"تم تسجيل إنتاج {S.fmt(rec.total_qty)} طن")
    return back(f"/production?site={sel.id}")


@app.post("/production/{pid}/attach")
async def production_attach(pid: int, request: Request, db: Session = Depends(get_db), user: User = Depends(require("storekeeper"))):
    """إرفاق تقرير الإنتاج لسجل مسجَّل (أو استبداله)."""
    rec = db.get(CrusherProduction, pid)
    if not rec or rec.site_id not in user.site_ids(db):
        raise Forbidden()
    if rec.attachment and not user.has("admin"):
        flash(request, "استبدال المرفق من صلاحية الإدارة فقط", "err")
        return back(f"/production?site={rec.site_id}")
    form = await request.form()
    try:
        key = save_upload(db, form.get("file"))
    except S.BusinessError as e:
        flash(request, str(e), "err")
        return back(f"/production?site={rec.site_id}")
    if key:
        rec.attachment = key
        db.commit()
        flash(request, "تم رفع المرفق")
    return back(f"/production?site={rec.site_id}")


@app.post("/production/{pid}/delete")
def production_delete(pid: int, request: Request, db: Session = Depends(get_db), user: User = Depends(require("admin"))):
    rec = db.get(CrusherProduction, pid)
    if rec:
        sid = rec.site_id
        try:
            AC.check_lock(db, rec.date, "حذف إنتاج")
        except S.BusinessError as e:
            flash(request, str(e), "err")
            return back(f"/production?site={sid}")
        AC.audit(db, user, "delete", "production", rec.id, {"التاريخ": rec.date, "الموقع": sid, "الكمية": rec.total_qty,
                                                          "القيمة": rec.total_value}, request)
        db.delete(rec)
        db.commit()
        flash(request, "تم حذف سجل الإنتاج")
        return back(f"/production?site={sid}")
    return back("/production")


# ---------------- النسخ الاحتياطي ----------------
@app.get("/admin/backup", response_class=HTMLResponse)
def admin_backup(request: Request, db: Session = Depends(get_db), user: User = Depends(require("admin"))):
    return render(request, "admin_backup.html", user, last_manual=last_backup(db, "manual"), last_auto=last_backup(db, "auto"),
                  auto_on=bool(settings.BACKUP_KEY))


def _mark_backup(kind):
    """آخر نسخة احتياطية (يدوي / تلقائي) — للتذكير الأسبوعي."""
    from .models import AppSetting
    db = SessionLocal()
    try:
        key = f"last_backup_{kind}"
        row = db.get(AppSetting, key) or AppSetting(key=key, value="")
        row.value = datetime.now().isoformat(timespec="minutes")
        db.merge(row)
        db.commit()
    finally:
        db.close()


def last_backup(db, kind="manual"):
    from .models import AppSetting
    row = db.get(AppSetting, f"last_backup_{kind}")
    try:
        return datetime.fromisoformat(row.value) if row and row.value else None
    except ValueError:
        return None


def _backup_response(kind):
    from .backup import make_backup
    f = make_backup()
    _mark_backup(kind)
    name = f"backup_{datetime.now():%Y-%m-%d_%H%M}.zip"

    def chunks():
        try:
            while True:
                b = f.read(1024 * 256)
                if not b:
                    break
                yield b
        finally:
            f.close()
    return StreamingResponse(chunks(), media_type="application/zip",
                             headers={"Content-Disposition": f'attachment; filename="{name}"'})


@app.get("/admin/backup/download")
def admin_backup_download(request: Request, db: Session = Depends(get_db), user: User = Depends(require("admin"))):
    AC.audit(db, user, "backup", "backup", "manual", None, request)
    db.commit()
    return _backup_response("manual")


@app.get("/backup/auto")
def backup_auto(key: str = ""):
    """النسخة التلقائية الأسبوعية (من GitHub Actions) بمفتاح BACKUP_KEY."""
    if not settings.BACKUP_KEY or not _hmac.compare_digest(key, settings.BACKUP_KEY):
        return JSONResponse({"error": "forbidden"}, status_code=403)
    return _backup_response("auto")


@app.post("/admin/backup/restore")
async def admin_backup_restore(request: Request, user: User = Depends(require("admin"))):
    from .backup import restore_backup
    form = await request.form()
    up = form.get("file")
    if (form.get("confirm") or "").strip() != "استرجاع":
        flash(request, "اكتب كلمة «استرجاع» للتأكيد", "err")
        return back("/admin/backup")
    if up is None or not getattr(up, "filename", ""):
        flash(request, "اختر ملف النسخة الاحتياطية", "err")
        return back("/admin/backup")
    import tempfile, shutil
    tmp = tempfile.TemporaryFile()
    shutil.copyfileobj(up.file, tmp)
    tmp.seek(0)
    try:
        n = restore_backup(tmp)
    except Exception as e:   # ملف تالف أو مش نسخة من البرنامج — ما يتمسحش حاجة (العملية كلها في transaction واحدة)
        flash(request, f"تعذّر الاسترجاع: {e}", "err")
        return back("/admin/backup")
    finally:
        tmp.close()
    _STAGNANT_CACHE.clear()
    AC.mark_dirty()
    db2 = SessionLocal()
    try:   # بعد الاسترجاع (جدول السجل نفسه اتبدّل) — نسجّل العملية في السجل الجديد
        AC.audit(db2, user, "restore", "backup", getattr(up, "filename", "")[:40], {"السجلات": n}, request)
        db2.commit()
    finally:
        db2.close()
    flash(request, f"تم استرجاع النسخة الاحتياطية ({n} سجل)")
    return back("/admin/backup")


@app.get("/admin/reports", response_class=HTMLResponse)
def admin_reports(request: Request, db: Session = Depends(get_db), user: User = Depends(require("admin"))):
    from .models import AppSetting
    row = db.get(AppSetting, "bi_links")
    return render(request, "admin_reports.html", user, value=row.value if row else "")


@app.post("/admin/reports")
async def admin_reports_post(request: Request, db: Session = Depends(get_db), user: User = Depends(require("admin"))):
    from .models import AppSetting
    form = await request.form()
    lines = [l.strip() for l in (form.get("links") or "").splitlines() if l.strip()]
    bad = [l for l in lines if not (l.partition("|")[2].strip() or l).startswith("https://")]
    if bad:
        flash(request, "كل سطر يجب أن يحتوي على رابط يبدأ بـ https://", "err")
        return back("/admin/reports")
    row = db.get(AppSetting, "bi_links")
    if row:
        row.value = "\n".join(lines)
    else:
        db.add(AppSetting(key="bi_links", value="\n".join(lines)))
    db.commit()
    flash(request, "تم حفظ روابط التقارير")
    return back("/admin/reports")


@app.get("/admin/crusher-prices", response_class=HTMLResponse)
def admin_crusher_prices(request: Request, db: Session = Depends(get_db), user: User = Depends(require("admin"))):
    sites = db.query(Site).order_by(Site.id).all()
    return render(request, "admin_crusher_prices.html", user, sites=sites,
                  prices={s.id: S.crusher_price(db, s.id) for s in sites})


@app.post("/admin/crusher-prices")
async def admin_crusher_prices_post(request: Request, db: Session = Depends(get_db), user: User = Depends(require("admin"))):
    form = await request.form()
    for s in db.query(Site):
        v = parse_float(form.get(f"price_{s.id}"))
        if v is not None and v >= 0:
            S.set_crusher_price(db, s.id, v)
    db.commit()
    flash(request, "تم حفظ أسعار إنتاج الكسارات")
    return back("/admin/crusher-prices")


@app.get("/requests/{rid}", response_class=HTMLResponse)
def request_detail(rid: int, request: Request, db: Session = Depends(get_db), user: User = Depends(current_user)):
    req = db.get(Req, rid)
    if not req or not can_view_request(db, user, req):
        raise Forbidden()
    approvers = S.approvers_for(db, req, req.current_stage) if req.status == "pending" else []
    st, iss = _spare_ctx(db, req)
    return render(request, "request_detail.html", user, r=req, approvers=approvers, st=st, iss=iss,
                  can_approve=S.can_approve(db, user, req),
                  can_cancel=req.status == "pending" and req.requester_id == user.id and not req.decisions,
                  can_edit=user.has("admin"),
                  units=db.query(Unit).filter_by(site_id=req.site_id).order_by(Unit.active.desc(), Unit.name).all()
                  if user.has("admin") else [])


@app.post("/requests/{rid}/edit")
async def request_edit(rid: int, request: Request, db: Session = Depends(get_db), user: User = Depends(require("admin"))):
    """تعديل بيانات رأس الطلب (الوحدة، التاريخ، طالب الصرف، السبب) — للأدمن فقط، ما بيغيرش الكميات ولا الاعتماد."""
    req = db.get(Req, rid)
    if not req:
        raise Forbidden()
    form = await request.form()
    changes = []
    orig_date = req.work_date
    uid = form.get("unit_id")
    if uid and str(uid).isdigit() and int(uid) != req.unit_id:
        unit = db.get(Unit, int(uid))
        if not unit or unit.site_id != req.site_id:
            flash(request, "يجب أن تكون الوحدة من الموقع نفسه", "err")
            return back(f"/requests/{rid}")
        changes.append(f"الوحدة: {req.unit.name if req.unit else '—'} ← {unit.name}")
        req.unit_id = unit.id
    d = parse_date(form.get("work_date"))
    if d and d != req.work_date:
        changes.append(f"التاريخ: {req.work_date} ← {d}")
        req.work_date = d
    if not req.requester_id:
        name = (form.get("requester_name") or "").strip()
        if name and name != (req.requester_name or ""):
            changes.append("طالب الصرف")
            req.requester_name = name[:150]
    reason = (form.get("reason") or "").strip()
    if reason and reason != (req.reason or ""):
        changes.append("السبب")
        req.reason = reason
    if req.status in ("approved", "partial"):
        for l in req.lines:
            if l.status != "approved":
                continue
            q = parse_float(form.get(f"qty_{l.id}"))
            if q is not None and q > 0 and abs(q - (l.qty or 0)) > 1e-9:
                changes.append(f"كمية {l.item.code}: {S.fmt(l.qty)} ← {S.fmt(q)}")
                l.qty = q
                l.value = round((l.unit_cost or 0) * q, 2)
        if form.get("cancel"):
            changes.append("إلغاء الطلب")
            req.status = "cancelled"
            req.reason = ((req.reason or "") + f" | أُلغي بواسطة {user.name} {date.today()}").strip(" |")
    if not changes:
        flash(request, "لم يتم إجراء أي تعديل")
        return back(f"/requests/{rid}")
    try:
        AC.check_lock(db, orig_date, "تعديل طلب")
        AC.check_lock(db, req.work_date, "تعديل طلب")
    except S.BusinessError as e:
        db.rollback()
        flash(request, str(e), "err")
        return back(f"/requests/{rid}")
    AC.audit(db, user, "edit", "request", req.req_no, changes, request)
    if req.type == "raw":
        db.flush()
        S.revalue_raw(db, req.site_id)
    db.commit()
    flash(request, "تم التعديل: " + "، ".join(changes))
    return back(f"/requests/{rid}")


@app.post("/requests/{rid}/delete")
def request_delete(rid: int, request: Request, db: Session = Depends(get_db), user: User = Depends(require("admin"))):
    """حذف طلب نهائيًا (صرف مسجّل بالخطأ) — للأدمن فقط."""
    req = db.get(Req, rid)
    if not req:
        raise Forbidden()
    no, site_id, raw = req.req_no, req.site_id, req.type == "raw"
    try:
        AC.check_lock(db, req.work_date, "حذف طلب")
    except S.BusinessError as e:
        flash(request, str(e), "err")
        return back(f"/requests/{rid}")
    AC.audit(db, user, "delete", "request", no, {"التاريخ": req.work_date, "الموقع": site_id, "الحالة": req.status,
                                                "القيمة": req.total_value, "الأصناف": [(l.item.code, l.qty, l.status) for l in req.lines]}, request)
    db.delete(req)
    db.flush()
    if raw:
        S.revalue_raw(db, site_id)
    db.commit()
    flash(request, f"تم حذف الطلب {no} نهائيًا")
    return back("/requests")


@app.post("/requests/{rid}/cancel")
def request_cancel(rid: int, request: Request, db: Session = Depends(get_db), user: User = Depends(current_user)):
    req = db.get(Req, rid)
    if req and req.status == "pending" and req.requester_id == user.id and not req.decisions:
        req.status, req.closed_at = "cancelled", datetime.now()
        db.commit()
        flash(request, "تم إلغاء الطلب")
    return back(f"/requests/{rid}")


# ---------------- الاعتماد ----------------
def _spare_ctx(db, req):
    """الرصيد + المنصرف خلال شهر وسنة الطلب لكل صنف (لطلبات قطع الغيار)."""
    if req.type != "spare":
        return {}, {}
    ids = [l.item_id for l in req.lines]
    return (S.stock_table(db, req.site_id, ids),
            S.issued_summary(db, req.site_id, ids, req.work_date or date.today(), exclude_request_id=req.id))


@app.get("/approvals", response_class=HTMLResponse)
def approvals(request: Request, db: Session = Depends(get_db), user: User = Depends(current_user)):
    if not db.query(ApprovalRoute.id).filter(ApprovalRoute.user_id == user.id).first():
        return back("/")   # غير المعتمدين ليس لهم صفحة اعتمادات
    rows = S.pending_for(db, user)
    done = (db.query(Req).join(LineDecision).filter(LineDecision.user_id == user.id)
            .distinct().order_by(Req.id.desc()).limit(30).all())
    return render(request, "approvals.html", user, rows=rows, done=done)


@app.get("/approvals/{rid}", response_class=HTMLResponse)
def approval_page(rid: int, request: Request, db: Session = Depends(get_db), user: User = Depends(current_user)):
    req = db.get(Req, rid)
    if not req:
        raise Forbidden()
    if not S.can_approve(db, user, req):
        if can_view_request(db, user, req):
            flash(request, "هذا الطلب ليس بانتظار اعتمادك الآن (تم البت فيه أو في مرحلة أخرى)", "err")
            return back(f"/requests/{rid}")
        raise Forbidden()
    st, iss = _spare_ctx(db, req)
    return render(request, "approval.html", user, r=req, st=st, iss=iss)


def _apply_decision(request, db, req, user, form):
    """يرجع (True, رسالة) عند النجاح أو (False, رسالة الخطأ)."""
    action = form.get("action")
    ids = set() if action == "reject_all" else {int(x) for x in form.getlist("line") if str(x).isdigit()}
    comment = form.get("comment")
    if action != "reject_all" and not ids:
        return False, "لم تحدد أي صنف للموافقة — لرفض الطلب كاملاً استخدم زر «رفض الكل»"
    has_rejects = any(l.status == "pending" and l.id not in ids for l in req.lines)
    if has_rejects and not (comment or "").strip():
        return False, "أدخل سبب الرفض في الملاحظات"
    try:
        S.decide(db, req, user, ids, comment)
    except S.BusinessError as e:
        db.rollback()
        return False, str(e)
    return True, f"تم تسجيل قرارك على الطلب {req.req_no}"


@app.post("/approvals/{rid}")
async def approval_post(rid: int, request: Request, db: Session = Depends(get_db), user: User = Depends(current_user)):
    req = db.get(Req, rid)
    if not req:
        raise Forbidden()
    ok, msg = _apply_decision(request, db, req, user, await request.form())
    flash(request, msg, "ok" if ok else "err")
    return back("/approvals" if ok else f"/approvals/{rid}")


# ---------------- الاعتماد من رابط الإيميل (بدون تسجيل دخول) ----------------
def _token_ctx(db, token):
    """يرجع (req, approver, رسالة خطأ)."""
    data = S.read_approval_token(token)
    if not data:
        return None, None, "الرابط غير صالح أو انتهت صلاحيته — افتح النظام وادخل من «الاعتمادات»"
    rid, stage, uid = data
    req, approver = db.get(Req, rid), db.get(User, uid)
    if not req or not approver or not approver.active:
        return None, None, "الرابط غير صالح"
    if req.status != "pending" or req.current_stage != stage or not S.can_approve(db, approver, req):
        return req, approver, f"تم البت في الطلب {req.req_no} في هذه المرحلة — الحالة الحالية: {REQ_STATUS[req.status]}"
    return req, approver, None


def _token_page(request, db, req, approver, token, do="", msg=None, kind="ok"):
    if msg:
        return render(request, "approval_done.html", None, r=req, approver=approver, msg=msg, kind=kind)
    st, iss = _spare_ctx(db, req)
    return render(request, "approval.html", None, r=req, st=st, iss=iss, approver=approver, token=token, do=do)


@app.get("/a/{token}", response_class=HTMLResponse)
def approval_link(token: str, request: Request, do: str = "", db: Session = Depends(get_db)):
    # GET لا يغيّر شيئاً (برامج فحص الروابط في Outlook تفتح الروابط تلقائياً) — القرار بزر في الصفحة
    req, approver, err = _token_ctx(db, token)
    if err:
        return _token_page(request, db, req, approver, token, msg=err, kind="err")
    return _token_page(request, db, req, approver, token, do=do)


@app.post("/a/{token}", response_class=HTMLResponse)
async def approval_link_post(token: str, request: Request, db: Session = Depends(get_db)):
    req, approver, err = _token_ctx(db, token)
    if err:
        return _token_page(request, db, req, approver, token, msg=err, kind="err")
    form = await request.form()
    ok, msg = _apply_decision(request, db, req, approver, form)
    if not ok:
        flash(request, msg, "err")
        return _token_page(request, db, req, approver, token, do=form.get("action", ""))
    db.refresh(req)
    nxt = (f" — انتقل إلى مرحلة {STAGES[req.current_stage]}" if req.status == "pending"
           else f" — الحالة: {REQ_STATUS[req.status]}")
    return _token_page(request, db, req, approver, token, msg=msg + nxt)


# ---------------- الأرصدة ----------------
@app.get("/stock", response_class=HTMLResponse)
def stock(request: Request, site: str | None = None, q: str = "", only: str = "", date_from: str = "", date_to: str = "",
          unit: str = "", db: Session = Depends(get_db), user: User = Depends(current_user)):
    from datetime import timedelta
    sites, sel = pick_site(db, user, site)
    d_from, d_to = parse_date(date_from), parse_date(date_to)
    if d_from and d_to and d_to < d_from:
        d_from, d_to = d_to, d_from
    st = S.stock_table(db, sel.id, upto=d_to)
    if d_from:   # حركة الفترة = (لحد آخر الفترة) − (لحد قبل أولها)، والافتتاحي = رصيد أول الفترة
        before = S.stock_table(db, sel.id, upto=d_from - timedelta(days=1))
        for iid, r in st.items():
            b0 = before.get(iid)
            if not b0:
                continue
            r["open_qty"] = b0["cur"]
            for k in ("in_qty", "out_qty", "tr_in_qty", "tr_out_qty"):
                r[k] -= b0[k]
    units = [u for u in sel.units if u.active]
    sel_unit = next((u for u in units if str(u.id) == unit), None)
    unit_out = {}
    if sel_unit:   # الأصناف المصروفة للوحدة دي (المعتمد) في الفترة
        qy = (db.query(RequestLine.item_id, func.sum(RequestLine.qty), func.sum(RequestLine.value)).join(Req)
              .filter(Req.unit_id == sel_unit.id, Req.type == "spare", Req.status.in_(["approved", "partial"]),
                      RequestLine.status == "approved"))
        if d_from:
            qy = qy.filter(Req.work_date >= d_from)
        if d_to:
            qy = qy.filter(Req.work_date <= d_to)
        unit_out = {iid: (qty or 0, val or 0) for iid, qty, val in qy.group_by(RequestLine.item_id)}
    items = {i.id: i for i in db.query(Item).filter(Item.category == "spare").all()}
    rows = []
    for iid, r in st.items():
        it = items.get(iid)
        if not it or it.category != "spare":
            continue
        if sel_unit and iid not in unit_out:
            continue
        if q and q.strip().lower() not in it.name.lower() and q.strip().lower() not in it.code.lower():
            continue
        if only == "zero" and r["cur"] > 0:
            continue
        if only == "has" and r["cur"] <= 0:
            continue
        r["unit_out"] = unit_out.get(iid)
        rows.append((it, r))
    rows.sort(key=lambda x: x[0].code)
    total_value = sum(r["value"] for _, r in rows)
    return render(request, "stock.html", user, sites=sites, sel=sel, rows=rows, q=q, only=only, total_value=total_value,
                  d_from=d_from, d_to=d_to, units=units, sel_unit=sel_unit,
                  unit_total=sum(v for _, v in unit_out.values()))


# مساعدات قالب التقارير (تحويل البيانات لصفوف الرسوم)
T.env.globals.update(
    rp_items=lambda rows: [(it.name, q, "") for it, q in rows],
    rp_cust=lambda rows: [(k, v[0], S.fmt(v[1], 0) + " ريال") for k, v in rows],
    rp_sup=lambda rows: [(k, v[0], S.fmt(v[1], 0) + " ريال") for k, v in rows],
    rp_m=lambda per_m, key: {ym: v[key] for ym, v in per_m.items()},
    rp_ratio=lambda per_m, a, b: {ym: v[a] / v[b] for ym, v in per_m.items() if v[b]},
    rp_units=lambda rows, names, with_site: [((f"{names.get(sid, '')} — " if with_site else "") + u, v, "") for (sid, u), v in rows[:15]],
)


@app.get("/reports", response_class=HTMLResponse)
def reports_page(request: Request, tab: str = "overview", site: str = "", date_from: str = "", date_to: str = "",
                 db: Session = Depends(get_db), user: User = Depends(current_user)):
    """التقارير: لوحة الإدارة والكسارات والأسفلت والديزل وقطع الغيار والمشتريات والمخزون."""
    from . import reports as R
    if not (can_see_full_dashboard(user) or user.has("admin")):
        raise Forbidden()
    tab = tab if tab in dict(R.TABS) else "overview"
    all_sites = user_sites(db, user)
    sel = next((s for s in all_sites if str(s.id) == str(site)), None)
    sites = [sel] if sel else all_sites
    f0, t0 = R.default_period()
    f, t = parse_date(date_from) or f0, parse_date(date_to) or t0
    if t < f:
        f, t = t, f
    data = R.build(db, tab, sites, f, t) if sites else {}
    months = R.months_between(f, t)
    names = {s.id: s.name for s in all_sites}
    return render(request, "reports.html", user, tabs=R.TABS, tab=tab, all_sites=all_sites, sel=sel, sites=sites,
                  site_name=names, d_from=f, d_to=t, d=data, months=months, ITEM_CATS=ITEM_CATS,
                  charts=R.charts(tab, data, months, names), pal=R.PAL)


@app.get("/raw-stock", response_class=HTMLResponse)
def raw_stock(request: Request, site: str | None = None, date_from: str = "", date_to: str = "",
              db: Session = Depends(get_db), user: User = Depends(current_user)):
    from datetime import timedelta
    sites, sel = pick_site(db, user, site)
    d_from, d_to = parse_date(date_from), parse_date(date_to)
    if d_from and d_to and d_to < d_from:
        d_from, d_to = d_to, d_from
    st = S.raw_stock_table(db, sel.id, upto=d_to)
    if d_from:   # حركة الفترة، والافتتاحي = رصيد أول الفترة
        before = S.raw_stock_table(db, sel.id, upto=d_from - timedelta(days=1))
        for iid, r in st.items():
            b0 = before.get(iid)
            if b0:
                r["open_qty"] = b0["cur"]
                for k in ("prod_qty", "in_qty", "tin_qty", "out_qty", "out_crusher", "out_asphalt", "out_concrete", "out_sale", "out_project", "out_transfer"):
                    r[k] -= b0[k]
    items = db.query(Item).filter(Item.category == "raw").order_by(Item.code).all()
    empty = dict(open_qty=0, prod_qty=0, in_qty=0, out_qty=0, pending_qty=0, cur=0, avg=0, value=0,
                 out_crusher=0, out_asphalt=0, out_concrete=0, out_sale=0, out_project=0, out_transfer=0, tin_qty=0)
    # أرصدة كسارات تابعة للموقع (زي العارضة والحقو للكدمى) بتظهر في جدول لوحدها — اسم الصنف «المادة - كسارة X»
    groups = {}
    for it in items:
        sub = it.name.split(" - ", 1)[1].strip() if " - " in it.name and "كسارة" in it.name.split(" - ", 1)[1] else None
        if sub and it.id not in st:
            continue
        if it.id in st:   # الصنف يظهر في الموقع بس لو له رصيد أو حركة فيه
            groups.setdefault(sub, []).append((it, st[it.id]))
    # الترتيب: نواتج الكسارة (البحص من الأكبر للأصغر ثم البودرة والخلطة) ثم البيتومين وباقي المواد ثم الديزل آخرًا
    order = ["G15", "G1", "G34", "G38", "PWD", "PWD3", "MIX", "BIT", "PMB", "MC1", "RC2"]

    def _key(row):
        it = row[0]
        tail = it.code.rsplit("-", 1)[-1]
        rank = order.index(tail) if tail in order else len(order)
        return (it.code == DIESEL_CODE, not it.crusher, rank, it.code)
    for k in groups:
        groups[k].sort(key=_key)
    main_rows = groups.pop(None, [])
    sub_groups = sorted(groups.items())
    return render(request, "raw_stock.html", user, sites=sites, sel=sel, rows=main_rows, sub_groups=sub_groups,
                  d_from=d_from, d_to=d_to)


@app.get("/stock/{item_id}", response_class=HTMLResponse)
def item_card(item_id: int, request: Request, site: str | None = None, date_from: str = "", date_to: str = "",
              db: Session = Depends(get_db), user: User = Depends(current_user)):
    sites, sel = pick_site(db, user, site)
    item = db.get(Item, item_id)
    if not item:
        raise Forbidden()
    moves = []
    ob = db.query(OpeningBalance).filter_by(site_id=sel.id, item_id=item_id).first()
    if ob:
        moves.append(dict(d=None, od=ob.as_of, kind="رصيد افتتاحي", ref="", inq=ob.qty, outq=0,
                          price=(ob.value / ob.qty) if ob.qty else 0, who=""))
    for rl in (db.query(ReceiptLine).join(Receipt).filter(Receipt.site_id == sel.id, ReceiptLine.item_id == item_id)):
        moves.append(dict(d=rl.receipt.date, kind="وارد", ref=rl.receipt.invoice_no or "", inq=rl.qty, outq=0,
                          price=rl.unit_price, who=rl.receipt.supplier or "", link=f"/receipts/{rl.receipt_id}",
                          att=rl.receipt.attachment, value=(rl.qty or 0) * (rl.unit_price or 0)))
    for l in (db.query(RequestLine).join(Req).filter(Req.site_id == sel.id, RequestLine.item_id == item_id,
                                                      RequestLine.status == "approved",
                                                      Req.status.in_(["approved", "partial"]))):
        rq = l.request
        if rq.type == "raw" and rq.raw_dest == "sale":
            who = f"بيع — {rq.customer or ''}"
        elif rq.type == "raw" and rq.raw_dest == "project":
            who = f"مشروع — {rq.customer or ''}"
        else:
            who = (rq.unit.name if rq.unit else "") + (f" — {l.entity_name}" if l.entity_name else "")
        moves.append(dict(d=rq.work_date, kind="صرف", ref=rq.req_no, inq=0, outq=l.qty, price=l.unit_cost,
                          who=who, link=f"/requests/{l.request_id}", value=l.value))
    if item.category == "raw":   # إنتاج الكسارة بيدخل رصيد المادة
        for pl in (db.query(CrusherProductionLine).join(CrusherProduction)
                   .filter(CrusherProduction.site_id == sel.id, CrusherProductionLine.item_id == item_id)):
            pr = pl.production
            moves.append(dict(d=pr.date, kind="إنتاج الكسارة", ref="", inq=pl.qty, outq=0, price=pl.unit_price,
                              who=pr.unit.name if pr.unit else "", value=pl.value))
    for tl in (db.query(TransferLine).join(Transfer).filter(
            TransferLine.item_id == item_id, Transfer.status.in_(["in_transit", "received"]),
            or_(Transfer.from_site_id == sel.id, Transfer.to_site_id == sel.id))):
        t = tl.transfer
        if t.from_site_id == sel.id:
            q = tl.qty if t.status == "in_transit" else (tl.recv_qty or 0)
            moves.append(dict(d=t.date, kind="تحويل صادر", ref=t.tr_no, inq=0, outq=q, price=tl.unit_cost,
                              who=f"إلى {t.to_site.name}" + (" (في الطريق)" if t.status == "in_transit" else ""),
                              link=f"/transfers/{t.id}", value=round(q * (tl.unit_cost or 0), 2)))
        elif t.status == "received":
            q = tl.recv_qty or 0
            moves.append(dict(d=t.date, kind="تحويل وارد", ref=t.tr_no, inq=q, outq=0, price=tl.unit_cost,
                              who=f"من {t.from_site.name}", link=f"/transfers/{t.id}", value=round(q * (tl.unit_cost or 0), 2)))
    moves.sort(key=lambda m: (m["d"] is not None, m["d"] or date.min, m["outq"] > 0))
    bal = 0
    for m in moves:
        bal += m["inq"] - m["outq"]
        m["bal"] = bal
    # فلتر الفترة: رصيد أول الفترة = كل الحركات قبلها، والحركات جوه الفترة بس
    d_from, d_to = parse_date(date_from), parse_date(date_to)
    if d_from and d_to and d_to < d_from:
        d_from, d_to = d_to, d_from
    if d_from or d_to:
        before = [m for m in moves if m["d"] is None or (d_from and m["d"] < d_from)]
        inside = [m for m in moves if m["d"] is not None and (not d_from or m["d"] >= d_from) and (not d_to or m["d"] <= d_to)]
        b0 = before[-1]["bal"] if before else 0
        moves = ([dict(d=d_from, kind="رصيد أول الفترة", ref="", inq=b0 if b0 > 0 else 0, outq=-b0 if b0 < 0 else 0,
                       price=None, who="", bal=b0)] if d_from else [m for m in before if m["d"] is None]) + inside
    if item.category == "raw":
        st = S.raw_stock_table(db, sel.id, upto=d_to).get(item_id)
    else:
        st = S.stock_table(db, sel.id, [item_id], upto=d_to).get(item_id)
    return render(request, "item_card.html", user, sites=sites, sel=sel, item=item, moves=moves, st=st,
                  d_from=d_from, d_to=d_to)


# ---------------- الوارد ----------------
@app.get("/receipts", response_class=HTMLResponse)
def receipts(request: Request, site: str | None = None, q: str = "", month: str = "", date_from: str = "",
             date_to: str = "", cat: str = "", db: Session = Depends(get_db), user: User = Depends(current_user)):
    all_sites = site == "all"
    sites, sel = pick_site(db, user, None if all_sites else site)
    all_sites = all_sites and len(sites) > 1
    qry = db.query(Receipt).filter(Receipt.site_id.in_([s.id for s in sites]) if all_sites else Receipt.site_id == sel.id)
    mon = parse_month(month)
    if mon:
        qry = qry.filter(Receipt.date >= mon[0], Receipt.date < mon[1])
    d_from, d_to = parse_date(date_from), parse_date(date_to)
    if d_from and d_to and d_to < d_from:
        d_from, d_to = d_to, d_from
    if d_from:
        qry = qry.filter(Receipt.date >= d_from)
    if d_to:
        qry = qry.filter(Receipt.date <= d_to)
    cat = cat if cat in ITEM_CATS else ""
    if cat:   # نوع الوارد: مواد خام / قطع غيار / أصول / أدوات سلامة
        qry = qry.filter(Receipt.lines.any(ReceiptLine.item.has(Item.category == cat)))
    if q.strip():
        like = f"%{q.strip()}%"
        qry = qry.filter(or_(Receipt.invoice_no.ilike(like), Receipt.supplier.ilike(like),
                             Receipt.lines.any(ReceiptLine.item.has(or_(Item.name.ilike(like), Item.code.ilike(like))))))
    limited = not (d_from or d_to or mon or cat or q.strip())
    qry = qry.options(selectinload(Receipt.lines).selectinload(ReceiptLine.item)).order_by(Receipt.date.desc(), Receipt.id.desc())
    if all_sites:
        qry = qry.options(selectinload(Receipt.site))
    rows = qry.limit(500).all() if limited else qry.all()
    return render(request, "receipts.html", user, sites=sites, sel=sel, rows=rows, q=q, d_from=d_from, d_to=d_to, cat=cat,
                  all_sites=all_sites, site_q="all" if all_sites else sel.id,
                  month=month if mon else "", month_label=month_label(mon))


@app.post("/receipts/{rid}/attach")
async def receipt_attach(rid: int, request: Request, db: Session = Depends(get_db),
                         user: User = Depends(require("storekeeper"))):
    rec = db.get(Receipt, rid)
    if not rec or rec.site_id not in user.site_ids(db):
        raise Forbidden()
    if rec.attachment and not user.has("admin"):
        flash(request, "استبدال مرفق الفاتورة من صلاحية الإدارة فقط", "err")
        return back(f"/receipts/{rid}")
    form = await request.form()
    try:
        key = save_upload(db, form.get("file"))
    except S.BusinessError as e:
        flash(request, str(e), "err")
        return back(f"/receipts/{rid}")
    if not key:
        flash(request, "اختر ملف الفاتورة", "err")
        return back(f"/receipts/{rid}")
    rec.attachment = key
    db.commit()
    flash(request, "تم رفع الفاتورة")
    return back(f"/receipts/{rid}")


@app.post("/receipts/{rid}/edit")
async def receipt_edit(rid: int, request: Request, db: Session = Depends(get_db), user: User = Depends(require("admin"))):
    """تعديل فاتورة وارد مسجّلة (التاريخ، الرقم، المورد، الكميات والأسعار) — للأدمن فقط."""
    rec = db.get(Receipt, rid)
    if not rec:
        raise Forbidden()
    form = await request.form()
    changes = []
    orig_date = rec.date
    d = parse_date(form.get("date"))
    if d and d != rec.date:
        changes.append(f"التاريخ: {rec.date} ← {d}")
        rec.date = d
    sv = " ".join((form.get("supplier") or "").split())
    if sv != " ".join((rec.supplier or "").split()):
        try:
            check_supplier(db, sv)
        except S.BusinessError as e:
            db.rollback()
            flash(request, str(e), "err")
            return back(f"/receipts/{rid}")
    for f, label in (("invoice_no", "رقم الفاتورة"), ("supplier", "المورد")):
        v = (form.get(f) or "").strip() or None
        if v != getattr(rec, f):
            changes.append(label)
            setattr(rec, f, v)
    nv = bool(form.get("no_vat"))
    if nv != bool(rec.no_vat):
        changes.append("بدون ضريبة" if nv else "خاضعة للضريبة")
        rec.no_vat = nv
    for l in list(rec.lines):
        q, p = parse_float(form.get(f"qty_{l.id}")), parse_float(form.get(f"price_{l.id}"))
        if q is not None and q <= 0:
            changes.append(f"حذف {l.item.code}")
            rec.lines.remove(l)
            continue
        if q is not None and abs(q - (l.qty or 0)) > 1e-9:
            changes.append(f"كمية {l.item.code}: {S.fmt(l.qty)} ← {S.fmt(q)}")
            l.qty = q
        if p is not None and p >= 0 and abs(p - (l.unit_price or 0)) > 1e-9:
            changes.append(f"سعر {l.item.code}: {S.fmt(l.unit_price)} ← {S.fmt(p)}")
            l.unit_price = p
    if not changes:
        flash(request, "لم يتم إجراء أي تعديل")
        return back(f"/receipts/{rid}")
    if not rec.lines:
        flash(request, "لا يمكن ترك الفاتورة بدون أصناف؛ استخدم حذف الفاتورة", "err")
        db.rollback()
        return back(f"/receipts/{rid}")
    try:
        AC.check_lock(db, orig_date, "تعديل فاتورة")
        AC.check_lock(db, rec.date, "تعديل فاتورة")
    except S.BusinessError as e:
        db.rollback()
        flash(request, str(e), "err")
        return back(f"/receipts/{rid}")
    AC.audit(db, user, "edit", "receipt", rec.invoice_no or rec.id, changes, request)
    db.flush()
    S.revalue_raw(db, rec.site_id)
    db.commit()
    flash(request, "تم التعديل: " + "، ".join(changes))
    return back(f"/receipts/{rid}")


@app.post("/receipts/{rid}/delete")
def receipt_delete(rid: int, request: Request, db: Session = Depends(get_db), user: User = Depends(require("admin"))):
    rec = db.get(Receipt, rid)
    if not rec:
        raise Forbidden()
    site_id, label = rec.site_id, rec.invoice_no or rec.date
    try:
        AC.check_lock(db, rec.date, "حذف فاتورة")
    except S.BusinessError as e:
        db.rollback()
        flash(request, str(e), "err")
        return back(f"/receipts/{rid}")
    AC.audit(db, user, "delete", "receipt", label, {"التاريخ": rec.date, "المورد": rec.supplier, "الموقع": rec.site_id,
                                                    "بدون ضريبة": rec.net, "الأصناف": [(l.item.code, l.qty, l.unit_price) for l in rec.lines]}, request)
    db.delete(rec)
    db.flush()
    S.revalue_raw(db, site_id)
    db.commit()
    flash(request, f"تم حذف الفاتورة {label} نهائيًا")
    return back(f"/receipts?site={site_id}")


@app.get("/receipts/new", response_class=HTMLResponse)
def receipt_new(request: Request, site: str | None = None, kind: str = "spare", po: int | None = None,
                db: Session = Depends(get_db), user: User = Depends(require("storekeeper"))):
    order, prefill = None, []
    if po:   # استلام أمر شراء: المورد والموقع والنوع من الأمر، والأصناف بالكميات المتبقية
        order = _po_for(db, user, po)
        if order.state not in ("approved", "partial"):
            flash(request, "أمر الشراء غير معتمد أو مستلم بالكامل", "err")
            return back(f"/purchases/{po}")
        site, kind = str(order.site_id), order.category
        prefill = [dict(label=f"{l.item.code} — {l.item.name}", id=l.item_id, uom=l.item.uom, qty=round(l.remaining, 4),
                        price=l.unit_price, pol=l.id) for l in order.lines if l.remaining > 1e-9]
    sites, sel = pick_site(db, user, site)
    kind = kind if kind in ITEM_CATS else "spare"   # نوع الفاتورة: قطع غيار / مواد خام / أصول / أدوات سلامة
    items = db.query(Item).filter(Item.category == kind, Item.active.is_(True)).order_by(Item.code).all()
    return render(request, "receipt_new.html", user, sites=sites, sel=sel, items=items, today=date.today(), kind=kind,
                  supplier_list=supplier_names(db), po=order, prefill=prefill)


@app.post("/receipts/new")
async def receipt_new_post(request: Request, db: Session = Depends(get_db), user: User = Depends(require("storekeeper"))):
    form = await request.form()
    sites, sel = pick_site(db, user, form.get("site_id"))
    try:
        AC.check_lock(db, parse_date(form.get("date"), date.today()), "تسجيل فاتورة")
        order = _po_for(db, user, int(form.get("po_id"))) if str(form.get("po_id") or "").isdigit() else None
        if order is not None and (order.state not in ("approved", "partial") or order.site_id != sel.id):
            raise S.BusinessError("أمر الشراء غير معتمد أو مستلم بالكامل أو من موقع آخر")
        rec = Receipt(site_id=sel.id, date=parse_date(form.get("date"), date.today()),
                      invoice_no=(form.get("invoice_no") or "").strip() or None,
                      supplier=order.supplier if order is not None else check_supplier(db, form.get("supplier")),
                      created_by_id=user.id, no_vat=bool(form.get("no_vat")), po_id=order.id if order is not None else None)
        po_lines = {l.id: l for l in order.lines} if order is not None else {}
        pols = form.getlist("po_line") or [""] * len(form.getlist("item_id"))
        for iid, qty, price, pol in zip(form.getlist("item_id"), form.getlist("qty"), form.getlist("unit_price"), pols):
            if not iid and not qty:
                continue
            item = db.get(Item, int(iid)) if str(iid).isdigit() else None
            q, p = parse_float(qty), parse_float(price)
            if not item:
                raise S.BusinessError("اختر الصنف من القائمة")
            if not q or q <= 0 or p is None or p < 0:
                raise S.BusinessError(f"الكمية/السعر غير صحيح للصنف «{item.name}»")
            pl = po_lines.get(int(pol)) if str(pol).isdigit() else None
            if pl is not None:
                if pl.item_id != item.id:
                    raise S.BusinessError("الصنف لا يطابق سطر أمر الشراء")
                if q > pl.remaining + 1e-9:
                    raise S.BusinessError(f"الكمية المستلمة من «{item.name}» ({S.fmt(q)}) أكبر من المتبقي في أمر الشراء ({S.fmt(pl.remaining)})")
            rec.lines.append(ReceiptLine(item_id=item.id, qty=q, unit_price=p, po_line_id=pl.id if pl is not None else None))
        if not rec.lines:
            raise S.BusinessError("أضف صنفاً واحداً على الأقل")
        rec.attachment = save_upload(db, form.get("attachment"))
        db.add(rec)
        db.flush()
        if any(l.item.category == "raw" for l in rec.lines):
            S.revalue_raw(db, sel.id)
        db.commit()
    except S.BusinessError as e:
        db.rollback()
        flash(request, str(e), "err")
        if str(form.get("po_id") or "").isdigit():
            return back(f"/receipts/new?po={form.get('po_id')}")
        return back(f"/receipts/new?site={sel.id}&kind={form.get('kind') or 'spare'}")
    flash(request, "تم تسجيل الوارد" + (f" على أمر الشراء {order.po_no}" if order is not None else ""))
    return back(f"/receipts/{rec.id}")


@app.get("/receipts/{rid}", response_class=HTMLResponse)
def receipt_detail(rid: int, request: Request, db: Session = Depends(get_db), user: User = Depends(current_user)):
    rec = db.get(Receipt, rid)
    if not rec or rec.site_id not in user.site_ids(db):
        raise Forbidden()
    return render(request, "receipt_detail.html", user, r=rec, supplier_list=supplier_names(db) if user.has("admin") else [])


# ---------------- التحويل بين المواقع ----------------
@app.get("/transfers", response_class=HTMLResponse)
def transfers(request: Request, site: str | None = None, db: Session = Depends(get_db),
              user: User = Depends(require("storekeeper", "transfer"))):
    sites, sel = pick_site(db, user, site)
    rows = (db.query(Transfer).filter(or_(Transfer.from_site_id == sel.id, Transfer.to_site_id == sel.id))
            .order_by((Transfer.status == "in_transit").desc(), Transfer.date.desc(), Transfer.id.desc()).limit(500).all())
    # التحويلات اللي جت من شيتات Excel قبل البرنامج: وارد مورده «تحويل...» + صرف على وحدة «تحويل...»
    old_in = (db.query(Receipt).filter(Receipt.site_id == sel.id, Receipt.created_by_id.is_(None),
                                       or_(Receipt.supplier.like("تحويل%"), Receipt.invoice_no.like("%تحويل%")))
              .order_by(Receipt.date.desc()).all())
    old_out = (db.query(Req).join(Unit, Unit.id == Req.unit_id)
               .filter(Req.site_id == sel.id, Req.imported.is_(True), Req.status.in_(("approved", "partial")),
                       Unit.name.like("تحويل%")).order_by(Req.work_date.desc()).all())
    history = sorted([("in", r.date, r.supplier or r.invoice_no, r.invoice_no if r.supplier else "", [(l.item, l.qty, l.total) for l in r.lines]) for r in old_in] +
                     [("out", q.work_date, q.reason or q.unit.name, q.req_no,
                       [(l.item, l.qty, l.value or 0) for l in q.lines if l.status == "approved"]) for q in old_out],
                     key=lambda x: x[1], reverse=True)
    return render(request, "transfers.html", user, sites=sites, sel=sel, rows=rows, history=history)


# إنشاء التحويل: صلاحية «تحويل بين الفروع» + الربط بالموقع المرسِل فقط (مش لازم الربط بالموقع المستلِم).
# تأكيد الاستلام: أمين مستودع مربوط بالموقع المستلِم.
@app.get("/transfers/new", response_class=HTMLResponse)
def transfer_new(request: Request, site: str | None = None, db: Session = Depends(get_db),
                 user: User = Depends(require("transfer"))):
    sites, sel = pick_site(db, user, site)
    targets = db.query(Site).filter(Site.active.is_(True), Site.id != sel.id).order_by(Site.name).all()
    return render(request, "transfer_new.html", user, sites=sites, sel=sel, targets=targets, today=date.today())


@app.post("/transfers/new")
async def transfer_new_post(request: Request, db: Session = Depends(get_db), user: User = Depends(require("transfer"))):
    form = await request.form()
    sites, sel = pick_site(db, user, form.get("from_site_id"))
    try:
        to_site = db.get(Site, int(form.get("to_site_id") or 0))
        if to_site and not to_site.active:
            to_site = None
        lines = []
        for iid, qty in zip(form.getlist("item_id"), form.getlist("qty")):
            if not iid and not qty:
                continue
            item = db.get(Item, int(iid)) if str(iid).isdigit() else None
            if not item or item.category != "spare":
                raise S.BusinessError("اختر الصنف من القائمة")
            lines.append(dict(item=item, qty=parse_float(qty)))
        tr = S.create_transfer(db, from_site=sel, to_site=to_site, user=user,
                               tr_date=parse_date(form.get("date"), date.today()), note=form.get("note"), lines=lines)
    except S.BusinessError as e:
        db.rollback()
        flash(request, str(e), "err")
        return back(f"/transfers/new?site={sel.id}")
    flash(request, f"تم إرسال التحويل {tr.tr_no} — بانتظار تأكيد الاستلام من {tr.to_site.name}")
    return back(f"/transfers/{tr.id}")


def _transfer_for(db, user, tid):
    tr = db.get(Transfer, tid)
    ids = user.site_ids(db)
    if not tr or (tr.from_site_id not in ids and tr.to_site_id not in ids):
        raise Forbidden()
    return tr, ids


@app.get("/transfers/{tid}", response_class=HTMLResponse)
def transfer_detail(tid: int, request: Request, db: Session = Depends(get_db), user: User = Depends(require("storekeeper", "transfer"))):
    tr, ids = _transfer_for(db, user, tid)
    return render(request, "transfer_detail.html", user, t=tr,
                  can_receive=tr.status == "in_transit" and tr.to_site_id in ids and user.has("storekeeper"),
                  can_cancel=tr.status == "in_transit" and tr.from_site_id in ids and user.has("transfer"))


@app.post("/transfers/{tid}/receive")
async def transfer_receive(tid: int, request: Request, db: Session = Depends(get_db),
                           user: User = Depends(require("storekeeper"))):
    tr, ids = _transfer_for(db, user, tid)
    if tr.to_site_id not in ids:
        raise Forbidden()
    form = await request.form()
    try:
        S.receive_transfer(db, tr, user, {l.id: parse_float(form.get(f"recv_{l.id}")) for l in tr.lines}, form.get("note"))
    except S.BusinessError as e:
        db.rollback()
        flash(request, str(e), "err")
        return back(f"/transfers/{tid}")
    flash(request, f"تم تأكيد استلام التحويل {tr.tr_no} وإضافته لرصيد {tr.to_site.name}")
    return back(f"/transfers/{tid}")


@app.post("/transfers/{tid}/cancel")
def transfer_cancel(tid: int, request: Request, db: Session = Depends(get_db), user: User = Depends(require("transfer"))):
    tr, ids = _transfer_for(db, user, tid)
    if tr.from_site_id not in ids:
        raise Forbidden()
    try:
        S.cancel_transfer(db, tr)
    except S.BusinessError as e:
        flash(request, str(e), "err")
        return back(f"/transfers/{tid}")
    flash(request, f"تم إلغاء التحويل {tr.tr_no} وأُعيدت الكميات إلى رصيد {tr.from_site.name}")
    return back(f"/transfers/{tid}")


# ---------------- كشف حساب الوحدة ----------------
@app.get("/unit-statement", response_class=HTMLResponse)
def unit_statement(request: Request, site: str | None = None, unit: str = "",
                   d_from: str | None = Query(None, alias="from"), d_to: str | None = Query(None, alias="to"),
                   db: Session = Depends(get_db), user: User = Depends(current_user)):
    from collections import defaultdict
    sites, sel = pick_site(db, user, site)
    units = [u for u in sel.units if u.active]
    u = next((x for x in units if str(x.id) == str(unit)), units[0] if units else None)
    f, t = parse_date(d_from), parse_date(d_to)
    ctx = dict(sites=sites, sel=sel, units=units, u=u, d_from=f, d_to=t)
    if not u:
        return render(request, "unit_statement.html", user, **ctx)

    def in_period(col):
        return [*( [col >= f] if f else []), *([col <= t] if t else [])]

    ok = [Req.status.in_(["approved", "partial"]), RequestLine.status == "approved"]
    # قطع الغيار المصروفة للوحدة (كل الوحدات)
    spare = (db.query(RequestLine).join(Req).filter(Req.type == "spare", Req.unit_id == u.id, *ok, *in_period(Req.work_date))
             .order_by(Req.work_date).all())
    sp_items = defaultdict(lambda: [None, 0.0, 0.0])
    for l in spare:
        r = sp_items[l.item_id]; r[0] = l.item; r[1] += l.qty or 0; r[2] += l.value or 0
    ctx.update(spare=spare, sp_items=sorted(sp_items.values(), key=lambda r: -r[2]), sp_total=sum(l.value or 0 for l in spare))

    if u.kind == "crusher":
        prod = (db.query(CrusherProductionLine).join(CrusherProduction)
                .filter(CrusherProduction.site_id == sel.id, or_(CrusherProduction.unit_id == u.id, CrusherProduction.unit_id.is_(None)),
                        *in_period(CrusherProduction.date)).all())
        items = {}
        def row(it):
            return items.setdefault(it.id, dict(item=it, prod=0.0, prod_val=0.0, crusher=0.0, asphalt=0.0, concrete=0.0, sale=0.0, project=0.0, transfer=0.0, out_val=0.0))
        for l in prod:
            r = row(l.item); r["prod"] += l.qty or 0; r["prod_val"] += l.value
        crusher_ids = [i for (i,) in db.query(Item.id).filter(Item.category == "raw", Item.crusher.is_(True))]
        outs = (db.query(RequestLine).join(Req).filter(Req.type == "raw", Req.site_id == sel.id, RequestLine.item_id.in_(crusher_ids),
                                                       *ok, *in_period(Req.work_date)).order_by(Req.work_date).all())
        parties = defaultdict(lambda: [0.0, 0.0])
        for l in outs:
            d = l.request.raw_dest or "asphalt"
            col = ("sale" if (l.entity_type == "عميل" or l.sale_price) else "project") if d == "crusher" else (d if d in RAW_DESTS else "asphalt")
            r = row(l.item); r[col] += l.qty or 0; r["out_val"] += l.value or 0
            who = (f"بيع — {l.request.customer}" if d == "sale" else f"مشروع — {l.request.customer}" if d == "project"
                   else f"{l.entity_type or ''} {l.entity_name or '—'}".strip() if d == "crusher"
                   else (l.request.unit.name if l.request.unit else RAW_DESTS.get(d, "")))
            parties[who][0] += l.qty or 0; parties[who][1] += l.value or 0
        from datetime import timedelta
        st_end = S.raw_stock_table(db, sel.id, upto=t)
        st_beg = S.raw_stock_table(db, sel.id, upto=f - timedelta(days=1)) if f else None
        for iid, r in items.items():
            e = st_end.get(iid)
            r["close"] = e["cur"] if e else 0.0
            r["open"] = ((st_beg[iid]["cur"] if iid in st_beg else 0.0) if st_beg is not None else (e["open_qty"] if e else 0.0))
        order = ["G15", "G1", "G34", "G38", "PWD", "PWD3", "MIX"]
        c_sorted = sorted(items.values(), key=lambda r: (order.index(r["item"].code.rsplit("-", 1)[-1])
                                                          if r["item"].code.rsplit("-", 1)[-1] in order else 99, r["item"].code))
        ctx.update(kind="crusher", c_items=c_sorted, outs=outs,
                   parties=sorted(parties.items(), key=lambda x: -x[1][0]),
                   prod_total=sum(r["prod"] for r in items.values()), prod_val=sum(r["prod_val"] for r in items.values()),
                   out_total=sum(l.qty or 0 for l in outs), out_val=sum(l.value or 0 for l in outs))
    elif u.kind in ("asphalt", "concrete"):
        reqs = (db.query(Req).filter(Req.type == "raw", Req.unit_id == u.id, Req.status.in_(["approved", "partial"]),
                                     *in_period(Req.work_date)).order_by(Req.work_date).all())
        mats = defaultdict(lambda: [None, 0.0, 0.0])
        diesel = defaultdict(float); diesel_val = 0.0
        parties = defaultdict(lambda: dict(qty=0.0, val=0.0, tons=0.0, diesel=0.0))
        tons_total = 0.0
        for r in reqs:
            tons_total += r.asphalt_tons or 0
            app_lines = [l for l in r.lines if l.status == "approved"]
            d_val = sum(l.value or 0 for l in app_lines if l.diesel_purpose)
            for l in app_lines:
                if l.diesel_purpose:
                    diesel[l.diesel_purpose] += l.qty or 0; diesel_val += l.value or 0
                    continue
                m = mats[l.item_id]; m[0] = l.item; m[1] += l.qty or 0; m[2] += l.value or 0
                key = f"{l.entity_type or ''} {l.entity_name or '—'}".strip()
                parties[key]["qty"] += l.qty or 0; parties[key]["val"] += l.value or 0
            for p in r.party_tons:
                parties[f"{p.entity_type or ''} {p.entity_name}".strip()]["tons"] += p.tons or 0
            # الديزل بيتوزع على الجهات بنسبة أطنان الأسفلت (أو كمية المواد لو الأطنان مش متسجلة لكل جهة)
            if d_val:
                if r.party_tons:
                    base = {f"{p.entity_type or ''} {p.entity_name}".strip(): p.tons or 0 for p in r.party_tons}
                else:
                    base = defaultdict(float)
                    for l in app_lines:
                        if not l.diesel_purpose:
                            base[f"{l.entity_type or ''} {l.entity_name or '—'}".strip()] += l.qty or 0
                tot = sum(base.values())
                for k, v in base.items():
                    if tot:
                        parties[k]["diesel"] += d_val * v / tot
        mat_val = sum(m[2] for m in mats.values())
        prows = []
        for k, v in parties.items():
            cost = v["val"] + v["diesel"]
            prows.append(dict(name=k, qty=v["qty"], val=v["val"], diesel=v["diesel"], cost=cost, tons=v["tons"],
                              per_ton=(cost / v["tons"]) if v["tons"] else None))
        total_cost = mat_val + diesel_val
        ctx.update(kind=u.kind, reqs=reqs, mats=sorted(mats.values(), key=lambda m: -m[2]), mat_val=mat_val,
                   diesel=dict(diesel), diesel_val=diesel_val, diesel_l=sum(diesel.values()), tons_total=tons_total,
                   prows=sorted(prows, key=lambda r: -r["cost"]), total_cost=total_cost,
                   per_ton=(total_cost / tons_total) if tons_total else None,
                   l_per_ton=(sum(diesel.values()) / tons_total) if tons_total else None)
    else:
        ctx.update(kind="other")
    return render(request, "unit_statement.html", user, **ctx)


# ---------------- مبيعات الكسارة (عملاء ومشاريع) ----------------
CRUSHER_ORDER = ["G15", "G1", "G34", "G38", "PWD", "PWD3", "MIX"]


def _crusher_sales(db, user, site, d_from, d_to, ptype, q):
    """صرف نواتج الكسارة المعتمد للعملاء ومشاريع الشركة (بدون خلاطة الأسفلت والخرسانة والتحويلات)."""
    all_sites = site == "all"
    sites, sel = pick_site(db, user, None if all_sites else site)
    all_sites = all_sites and len(sites) > 1
    f, t = parse_date(d_from), parse_date(d_to)
    if f and t and t < f:
        f, t = t, f
    crusher_ids = [i for (i,) in db.query(Item.id).filter(Item.category == "raw", Item.crusher.is_(True))]
    qy = (db.query(RequestLine).join(Req)
          .filter(Req.type == "raw", Req.status.in_(["approved", "partial"]), RequestLine.status == "approved",
                  RequestLine.item_id.in_(crusher_ids), Req.raw_dest.in_(["sale", "project", "crusher"]),
                  Req.site_id.in_([x.id for x in sites]) if all_sites else Req.site_id == sel.id))
    if f:
        qy = qy.filter(Req.work_date >= f)
    if t:
        qy = qy.filter(Req.work_date <= t)
    qy = qy.options(selectinload(RequestLine.item), selectinload(RequestLine.request).selectinload(Req.site))
    out, needle = [], (q or "").strip()
    for l in qy.order_by(Req.work_date, Req.id).all():
        r = l.request
        if r.raw_dest == "sale":
            pt = "عميل"
        elif r.raw_dest == "project":
            pt = "مشروع"
        else:
            pt = "عميل" if (l.entity_type == "عميل" or l.sale_price) else "مشروع"
        name = (l.entity_name or r.customer or "—").strip() if r.raw_dest == "crusher" else (r.customer or l.entity_name or "—").strip()
        if ptype in ENTITY_TYPES and pt != ptype:
            continue
        if needle and needle not in name:
            continue
        out.append(dict(line=l, req=r, date=r.work_date, site=r.site.name, ptype=pt, party=name, item=l.item, qty=l.qty or 0,
                        value=l.value or 0, sale=round((l.qty or 0) * l.sale_price, 2) if l.sale_price else 0))
    return sites, sel, all_sites, f, t, out


def _item_key(it):
    k = it.code.rsplit("-", 1)[-1]
    return (CRUSHER_ORDER.index(k) if k in CRUSHER_ORDER else 99, it.code)


@app.get("/crusher-sales", response_class=HTMLResponse)
def crusher_sales(request: Request, site: str | None = None, d_from: str | None = Query(None, alias="from"),
                  d_to: str | None = Query(None, alias="to"), ptype: str = "", q: str = "",
                  db: Session = Depends(get_db), user: User = Depends(current_user)):
    from collections import defaultdict
    sites, sel, all_sites, f, t, rows = _crusher_sales(db, user, site, d_from, d_to, ptype, q)
    items = sorted({r["item"].id: r["item"] for r in rows}.values(), key=_item_key)
    parties = {}
    for r in rows:
        key = (r["ptype"], r["party"], r["site"] if all_sites else "")
        p = parties.setdefault(key, dict(ptype=r["ptype"], party=r["party"], site=r["site"], by_item=defaultdict(float),
                                         qty=0.0, value=0.0, sale=0.0, n=0, last=None))
        p["by_item"][r["item"].id] += r["qty"]; p["qty"] += r["qty"]; p["value"] += r["value"]; p["sale"] += r["sale"]
        p["n"] += 1; p["last"] = r["date"]
    groups = []
    for pt, label in (("عميل", "العملاء"), ("مشروع", "مشاريع الشركة")):
        ps = sorted((p for p in parties.values() if p["ptype"] == pt), key=lambda p: -p["qty"])
        if ps:
            tot = defaultdict(float)
            for p in ps:
                for k, v in p["by_item"].items():
                    tot[k] += v
            groups.append(dict(ptype=pt, label=label, parties=ps, by_item=tot, qty=sum(p["qty"] for p in ps),
                               value=sum(p["value"] for p in ps), sale=sum(p["sale"] for p in ps)))
    months = {}
    for r in rows:
        m = months.setdefault((r["date"].year, r["date"].month), dict(c_qty=0.0, p_qty=0.0, c_val=0.0, p_val=0.0, c_n=set(), p_n=set()))
        k = "c" if r["ptype"] == "عميل" else "p"
        m[f"{k}_qty"] += r["qty"]; m[f"{k}_val"] += r["value"]; m[f"{k}_n"].add(r["party"])
    by_item = defaultdict(float)
    for r in rows:
        by_item[r["item"].id] += r["qty"]
    tot = dict(qty=sum(r["qty"] for r in rows), value=sum(r["value"] for r in rows), sale=sum(r["sale"] for r in rows),
               c_qty=sum(g["qty"] for g in groups if g["ptype"] == "عميل"), p_qty=sum(g["qty"] for g in groups if g["ptype"] == "مشروع"),
               c_val=sum(g["value"] for g in groups if g["ptype"] == "عميل"), p_val=sum(g["value"] for g in groups if g["ptype"] == "مشروع"),
               c_n=sum(len(g["parties"]) for g in groups if g["ptype"] == "عميل"), p_n=sum(len(g["parties"]) for g in groups if g["ptype"] == "مشروع"))
    return render(request, "crusher_sales.html", user, sites=sites, sel=sel, all_sites=all_sites, site_q="all" if all_sites else sel.id,
                  d_from=f, d_to=t, ptype=ptype, q=q, items=items, groups=groups, by_item=by_item, tot=tot,
                  months=sorted(months.items()), rows=rows)


@app.get("/export/crusher-sales.xlsx")
def export_crusher_sales(site: str | None = None, d_from: str | None = Query(None, alias="from"),
                         d_to: str | None = Query(None, alias="to"), ptype: str = "", q: str = "",
                         db: Session = Depends(get_db), user: User = Depends(current_user)):
    from collections import defaultdict
    from openpyxl.styles import Font
    sites, sel, all_sites, f, t, rows = _crusher_sales(db, user, site, d_from, d_to, ptype, q)
    items = sorted({r["item"].id: r["item"] for r in rows}.values(), key=_item_key)
    # الشيت الأول: ملخص لكل جهة بالأصناف
    agg = {}
    for r in rows:
        k = (r["ptype"], r["party"], r["site"])
        a = agg.setdefault(k, dict(by=defaultdict(float), qty=0.0, value=0.0))
        a["by"][r["item"].id] += r["qty"]; a["qty"] += r["qty"]; a["value"] += r["value"]
    head = ["النوع", "الجهة", "الموقع", *[i.name for i in items], "إجمالي الكمية (طن)", "القيمة بسعر المستودع"]
    srows = [[k[0], k[1], k[2], *[round(a["by"].get(i.id, 0), 3) for i in items], round(a["qty"], 3), round(a["value"], 2)]
             for k, a in sorted(agg.items(), key=lambda x: (x[0][0] != "عميل", -x[1]["qty"]))]
    if srows:
        srows.append(["الإجمالي", "", "", *[round(sum(r["qty"] for r in rows if r["item"].id == i.id), 3) for i in items],
                      round(sum(r["qty"] for r in rows), 3), round(sum(r["value"] for r in rows), 2)])
    buf = _xlsx(head, srows, "ملخص العملاء والمشاريع")
    from openpyxl import load_workbook
    wb = load_workbook(buf)
    if srows:
        for c in wb.active[wb.active.max_row]:
            c.font = Font(bold=True)
    # الشيت الثاني: الحركات
    ws = wb.create_sheet("الحركات")
    ws.sheet_view.rightToLeft = True
    ws.append(["التاريخ", "الشهر", "رقم الطلب", "الموقع", "النوع", "الجهة", "الكود", "الصنف", "الكمية (طن)", "سعر المستودع",
               "القيمة", "سعر البيع", "قيمة البيع"])
    for c in ws[1]:
        c.font = Font(bold=True)
    for r in rows:
        l = r["line"]
        ws.append([r["date"], f"{r['date']:%Y-%m}", r["req"].req_no, r["site"], r["ptype"], r["party"], r["item"].code, r["item"].name,
                   r["qty"], l.unit_cost, r["value"], l.sale_price, r["sale"] or None])
    for col, w in zip("ABCDEFGHIJKLM", (12, 9, 22, 14, 8, 30, 12, 22, 12, 12, 14, 10, 12)):
        ws.column_dimensions[col].width = w
    out = io.BytesIO(); wb.save(out); out.seek(0)
    name = "كل_الفروع" if all_sites else sel.name.replace(" ", "_")
    return _send_xlsx(out, f"مبيعات_الكسارة_{name}.xlsx")


# ---------------- الموردين ----------------
def _supplier_receipts(db, user, site, d_from, d_to):
    sites = user_sites(db, user)
    ids = [x.id for x in sites]
    sel = next((x for x in sites if str(x.id) == str(site)), None)
    q = (db.query(Receipt).filter(Receipt.site_id.in_([sel.id] if sel else ids),
                                  or_(Receipt.supplier.is_(None), ~Receipt.supplier.like("تحويل%")),
                                  or_(Receipt.invoice_no.is_(None), ~Receipt.invoice_no.like("%تحويل%"))))
    if d_from:
        q = q.filter(Receipt.date >= d_from)
    if d_to:
        q = q.filter(Receipt.date <= d_to)
    return sites, sel, q.order_by(Receipt.date, Receipt.id).all()


def _sup_key(name):
    key, region, clean_name = S.supplier_parts(name)
    return ("" if key in ("المورد", "-", "—") else key), region, clean_name


@app.post("/suppliers/add")
async def supplier_add(request: Request, db: Session = Depends(get_db), user: User = Depends(require("admin"))):
    """إضافة مورد جديد للقائمة (من شاشة الوارد أو صفحة الموردين). لو نفس المورد موجود بصيغة تانية بيرجّع الموجود."""
    form = await request.form()
    name = " ".join((form.get("name") or "").split())[:200]
    wants_json = "json" in (request.headers.get("accept") or "")
    if len(name) < 2:
        if wants_json:
            return JSONResponse({"error": "اكتب اسم المورد"}, status_code=400)
        flash(request, "اكتب اسم المورد", "err")
        return back("/suppliers")
    k = S.supplier_parts(name)[0]
    existing = next((n for n in supplier_names(db) if S.supplier_parts(n)[0] == k), None)
    if not existing:
        db.add(Supplier(name=name, created_by_id=user.id))
        db.commit()
    if wants_json:
        return JSONResponse({"name": existing or name, "existed": bool(existing)})
    flash(request, f"المورد «{existing}» موجود بالفعل" if existing else f"تمت إضافة المورد «{name}»", "warn" if existing else "ok")
    return back("/suppliers")


@app.post("/suppliers/rename")
async def supplier_rename(request: Request, db: Session = Depends(get_db), user: User = Depends(require("admin"))):
    """توحيد اسم المورد: كل صيغه (بالفروع/المناطق) في القائمة والفواتير تتغيّر للاسم الجديد. للإدارة فقط."""
    form = await request.form()
    key = (form.get("k") or "").strip()
    new = " ".join((form.get("name") or "").split())[:200]
    if not key or len(new) < 2:
        flash(request, "اكتب اسم المورد الجديد", "err")
        return back("/suppliers")
    same = lambda n: _sup_key(n)[0] == key
    n_rec = 0
    for r in db.query(Receipt).filter(Receipt.supplier.isnot(None)):
        if same(r.supplier) and r.supplier != new:
            r.supplier = new
            n_rec += 1
    sups = [s for s in db.query(Supplier) if same(s.name)]
    keep = next((s for s in sups if s.name == new), None) or (sups[0] if sups else None)
    for s in sups:
        if s is not keep:
            db.delete(s)
    db.flush()
    if keep:
        keep.name = new
    elif not db.query(Supplier).filter(Supplier.name == new).first():
        db.add(Supplier(name=new, created_by_id=user.id))
    db.commit()
    flash(request, f"تم توحيد اسم المورد إلى «{new}» ({n_rec} فاتورة)")
    return back("/suppliers")


@app.get("/suppliers", response_class=HTMLResponse)
def suppliers(request: Request, site: str | None = None, d_from: str | None = Query(None, alias="from"),
              d_to: str | None = Query(None, alias="to"), db: Session = Depends(get_db),
              user: User = Depends(require("storekeeper", "engineer", "manager", "final", "admin"))):
    f, t = parse_date(d_from), parse_date(d_to)
    sites, sel, recs = _supplier_receipts(db, user, site, f, t)
    groups = {}
    for r in recs:
        key, region, nm = _sup_key(r.supplier)
        g = groups.setdefault(key, {"key": key, "names": {}, "regions": set(), "sites": set(), "n": 0,
                                    "net": 0.0, "vat": 0.0, "gross": 0.0, "last": None, "no_att": 0})
        g["names"][nm] = g["names"].get(nm, 0) + 1
        if region:
            g["regions"].add(region)
        g["sites"].add(r.site.name)
        g["n"] += 1
        g["net"] += r.net
        g["vat"] += r.vat
        g["gross"] += r.gross
        g["last"] = max(g["last"], r.date) if g["last"] else r.date
        g["no_att"] += 0 if r.attachment else 1
    rows = sorted(groups.values(), key=lambda g: (g["key"] == "", -g["gross"]))
    for g in rows:
        g["name"] = max(g["names"].items(), key=lambda x: (x[1], len(x[0])))[0] if g["key"] else "مورد غير محدد"
    if not (sel or f or t):   # الموردين المضافين للقائمة ولسه مالهمش فواتير
        have = {g["key"] for g in rows}
        for n in supplier_names(db):
            k = _sup_key(n)[0]
            if k and k not in have:
                have.add(k)
                rows.append({"key": k, "name": n, "names": {n: 1}, "regions": set(), "sites": set(), "n": 0,
                             "net": 0.0, "vat": 0.0, "gross": 0.0, "last": None, "no_att": 0})
    return render(request, "suppliers.html", user, sites=sites, sel=sel, rows=rows, d_from=f, d_to=t, n_master=db.query(Supplier).count(),
                  total={k: sum(g[k] for g in rows) for k in ("n", "net", "vat", "gross")})


@app.get("/suppliers/statement", response_class=HTMLResponse)
def supplier_statement(request: Request, k: str = "", site: str | None = None,
                       d_from: str | None = Query(None, alias="from"), d_to: str | None = Query(None, alias="to"),
                       db: Session = Depends(get_db),
                       user: User = Depends(require("storekeeper", "engineer", "manager", "final", "admin"))):
    f, t = parse_date(d_from), parse_date(d_to)
    sites, sel, recs = _supplier_receipts(db, user, site, f, t)
    rows, names = [], {}
    for r in recs:
        key, region, nm = _sup_key(r.supplier)
        if key != k:
            continue
        names[nm] = names.get(nm, 0) + 1
        rows.append((r, region))
    name = (max(names.items(), key=lambda x: (x[1], len(x[0])))[0] if names else k) if k else "مورد غير محدد"
    total = {"net": sum(r.net for r, _ in rows), "vat": sum(r.vat for r, _ in rows), "gross": sum(r.gross for r, _ in rows)}
    return render(request, "supplier_statement.html", user, sites=sites, sel=sel, k=k, sup_name=name, rows=rows,
                  variants=sorted(names), total=total, d_from=f, d_to=t)


# ---------------- العهد ----------------
@app.get("/custody", response_class=HTMLResponse)
def custody(request: Request, site: str | None = None, q: str = "", state: str = "open", cat: str = "",
            db: Session = Depends(get_db), user: User = Depends(current_user)):
    sites, sel = pick_site(db, user, site)
    qry = db.query(CustodyRecord).filter(CustodyRecord.site_id == sel.id)
    if cat not in CUSTODY_CATEGORIES:
        cat = ""
    counts = dict(db.query(CustodyRecord.category, func.count()).filter(
        CustodyRecord.site_id == sel.id, CustodyRecord.returned_at.is_(None)).group_by(CustodyRecord.category).all())
    if cat:
        qry = qry.filter(CustodyRecord.category == cat)
    if state == "open":
        qry = qry.filter(CustodyRecord.returned_at.is_(None))
    elif state == "returned":
        qry = qry.filter(CustodyRecord.returned_at.is_not(None))
    if q.strip():
        like = f"%{q.strip()}%"
        qry = qry.filter(or_(CustodyRecord.employee_no.like(like), CustodyRecord.employee_name.like(like),
                             CustodyRecord.item_name.like(like), CustodyRecord.serial_no.like(like)))
    rows = qry.order_by(CustodyRecord.issued_at.desc(), CustodyRecord.id.desc()).limit(500).all()
    st = S.custody_stock(db, sel.id)   # قيمة كل عهدة = الكمية × متوسط سعر الصنف من فواتير الأصول
    vals = {c.id: (c.qty or 0) * st[c.item_id]["avg"] for c in rows if c.item_id and c.item_id in st}
    tot = dict(purchases=sum(x["in_val"] for x in st.values()), held=sum(x["held_val"] for x in st.values()),
               avail=sum(x["value"] for x in st.values()))
    link_items = (db.query(Item).filter(Item.category.in_(list(CUSTODY_ITEM_CAT.values())), Item.active.is_(True))
                  .order_by(Item.code).all() if user.has("admin") else [])
    return render(request, "custody.html", user, sites=sites, sel=sel, rows=rows, q=q, state=state, cat=cat,
                  counts=counts, vals=vals, tot=tot, link_items=link_items)


@app.post("/custody/{cid}/link")
async def custody_link(cid: int, request: Request, db: Session = Depends(get_db), user: User = Depends(require("admin"))):
    """ربط عهدة مسجّلة بصنف الأصول (من فاتورته) — عشان تظهر قيمتها وتتخصم من رصيد المخزن. للإدارة فقط."""
    rec = db.get(CustodyRecord, cid)
    if not rec:
        raise Forbidden()
    form = await request.form()
    iid = form.get("item_id")
    item = db.get(Item, int(iid)) if str(iid or "").isdigit() else None
    if iid and (not item or item.category not in CUSTODY_ITEM_CAT.values()):
        flash(request, "اختر صنفًا من الأصول أو أدوات السلامة", "err")
    else:
        rec.item_id = item.id if item else None
        db.commit()
        flash(request, f"تم ربط «{rec.item_name}» بالصنف {item.code}" if item else f"تم إلغاء ربط «{rec.item_name}»")
    return back(request.headers.get("referer") or f"/custody?site={rec.site_id}")


@app.get("/custody/new", response_class=HTMLResponse)
def custody_new(request: Request, site: str | None = None, emp: str = "", cat: str = "", db: Session = Depends(get_db),
                user: User = Depends(require("storekeeper"))):
    sites, sel = pick_site(db, user, site)
    name = ""
    if emp:
        last = db.query(CustodyRecord).filter_by(employee_no=emp).order_by(CustodyRecord.id.desc()).first()
        name = last.employee_name if last else ""
    stock = S.custody_stock(db, sel.id)
    picks = {c: [(it, stock.get(it.id, {}).get("avail", 0)) for it in db.query(Item).filter(Item.category == k, Item.active.is_(True))
                 .order_by(Item.code)] for c, k in CUSTODY_ITEM_CAT.items()}
    return render(request, "custody_new.html", user, sites=sites, sel=sel, today=date.today(), emp=emp, emp_name=name,
                  cat=cat, picks=picks)


@app.post("/custody/new")
async def custody_new_post(request: Request, db: Session = Depends(get_db), user: User = Depends(require("storekeeper"))):
    form = await request.form()
    sites, sel = pick_site(db, user, form.get("site_id"))
    try:
        emp_no = (form.get("employee_no") or "").strip()
        emp_name = (form.get("employee_name") or "").strip()
        cat = form.get("category")
        if not emp_no or not emp_name:
            raise S.BusinessError("الرقم الوظيفي واسم الموظف إجباريان")
        if cat not in CUSTODY_CATEGORIES:
            raise S.BusinessError("اختر النوع (الأصول / أدوات السلامة)")
        att = save_upload(db, form.get("attachment"))
        # الأصناف المتسجلة في المخزن لنوع العهدة ده: التسليم منها بيتخصم من الرصيد
        stock_items = {f"{i.code} — {i.name}": i for i in db.query(Item).filter(Item.category == CUSTODY_ITEM_CAT[cat])}
        avail = {iid: v["avail"] for iid, v in S.custody_stock(db, sel.id).items()}
        n = 0
        for k in form.getlist("row"):  # كل سطر ليه رقم، وصورته اسمها photo_<رقم>
            name = (form.get(f"item_name_{k}") or "").strip()
            if not name:
                continue
            q = parse_float(form.get(f"qty_{k}")) or 1
            it = stock_items.get(name)
            if stock_items and not it:
                raise S.BusinessError(f"اختر «{name}» من أصناف المخزن (أو سجّله في الوارد أولاً)")
            if it:
                if q > avail.get(it.id, 0) + 1e-9:
                    raise S.BusinessError(f"الكمية المطلوبة من «{it.name}» ({S.fmt(q)}) أكبر من الرصيد المتاح ({S.fmt(avail.get(it.id, 0))})")
                avail[it.id] = avail.get(it.id, 0) - q
                name = it.name
            photo = save_upload(db, form.get(f"photo_{k}"), images_only=True)
            db.add(CustodyRecord(site_id=sel.id, employee_no=emp_no, employee_name=emp_name, category=cat,
                                 item_name=name, item_id=it.id if it else None, qty=q,
                                 serial_no=(form.get(f"serial_no_{k}") or "").strip() or None,
                                 issued_at=parse_date(form.get("issued_at"), date.today()), issued_by_id=user.id,
                                 attachment=att, photo=photo, notes=(form.get("notes") or "").strip() or None))
            n += 1
        if not n:
            raise S.BusinessError("أضف بنداً واحداً على الأقل")
        db.commit()
    except S.BusinessError as e:
        db.rollback()
        flash(request, str(e), "err")
        return back(f"/custody/new?site={sel.id}")
    flash(request, f"تم تسجيل {n} بند")
    return back(f"/custody/employee/{emp_no}?site={sel.id}")


@app.get("/custody/stock", response_class=HTMLResponse)
def custody_stock_page(request: Request, site: str | None = None, db: Session = Depends(get_db),
                       user: User = Depends(current_user)):
    sites, sel = pick_site(db, user, site)
    st = S.custody_stock(db, sel.id)
    groups = []
    for c, k in CUSTODY_ITEM_CAT.items():
        rows = [(it, st.get(it.id, dict(in_qty=0, in_val=0, out_qty=0, back_qty=0, lost_qty=0, held=0, held_val=0, avail=0, avg=0, value=0)))
                for it in db.query(Item).filter(Item.category == k).order_by(Item.code) if it.active or it.id in st]
        groups.append((c, k, rows))
    return render(request, "custody_stock.html", user, sites=sites, sel=sel, groups=groups)


@app.get("/custody/employee/{emp_no}", response_class=HTMLResponse)
def custody_employee(emp_no: str, request: Request, site: str | None = None, db: Session = Depends(get_db),
                     user: User = Depends(current_user)):
    sites, sel = pick_site(db, user, site)
    rows = (db.query(CustodyRecord).filter(CustodyRecord.employee_no == emp_no,
                                           CustodyRecord.site_id.in_([s.id for s in sites]))
            .order_by(CustodyRecord.returned_at.is_not(None), CustodyRecord.issued_at.desc()).all())
    return render(request, "custody_employee.html", user, sites=sites, sel=sel, rows=rows, emp_no=emp_no,
                  emp_name=rows[0].employee_name if rows else "", today=date.today())


@app.post("/custody/{cid}/photo")
async def custody_photo(cid: int, request: Request, db: Session = Depends(get_db),
                        user: User = Depends(require("storekeeper"))):
    rec = db.get(CustodyRecord, cid)
    if not rec or rec.site_id not in user.site_ids(db):
        raise Forbidden()
    if rec.photo and not user.has("admin"):
        flash(request, "استبدال الصورة من صلاحية الإدارة فقط", "err")
        return back(f"/custody/employee/{rec.employee_no}?site={rec.site_id}")
    form = await request.form()
    try:
        key = save_upload(db, form.get("photo"), images_only=True)
    except S.BusinessError as e:
        flash(request, str(e), "err")
        return back(f"/custody/employee/{rec.employee_no}?site={rec.site_id}")
    if key:
        rec.photo = key
        db.commit()
        flash(request, f"تم رفع صورة «{rec.item_name}»")
    return back(f"/custody/employee/{rec.employee_no}?site={rec.site_id}")


@app.post("/custody/{cid}/return")
async def custody_return(cid: int, request: Request, db: Session = Depends(get_db),
                         user: User = Depends(require("storekeeper"))):
    rec = db.get(CustodyRecord, cid)
    if not rec or rec.site_id not in user.site_ids(db):
        raise Forbidden()
    form = await request.form()
    if rec.returned_at is None:
        rec.returned_at = parse_date(form.get("returned_at"), date.today())
        rec.return_condition = (form.get("return_condition") or "").strip() or None
        rec.return_notes = (form.get("return_notes") or "").strip() or None
        db.commit()
        flash(request, f"تم تسجيل إرجاع «{rec.item_name}»")
    return back(f"/custody/employee/{rec.employee_no}?site={rec.site_id}")


# ---------------- الإدارة ----------------
@app.get("/admin/users", response_class=HTMLResponse)
def admin_users(request: Request, edit: int | None = None, db: Session = Depends(get_db), user: User = Depends(require("admin"))):
    users = db.query(User).order_by(User.active.desc(), User.name).all()
    return render(request, "admin_users.html", user, users=users, sites=db.query(Site).filter(Site.active.is_(True)).order_by(Site.name).all(),
                  e=db.get(User, edit) if edit else None)


@app.post("/admin/users")
async def admin_users_post(request: Request, db: Session = Depends(get_db), user: User = Depends(require("admin"))):
    form = await request.form()
    uid = form.get("id")
    u = db.get(User, int(uid)) if uid else User()
    email = (form.get("email") or "").strip().lower()
    if not email or not (form.get("name") or "").strip():
        flash(request, "الإيميل والاسم إجباريان", "err")
        return back("/admin/users")
    dup = db.query(User).filter(User.email == email, User.id != (u.id or 0)).first()
    if dup:
        flash(request, "الإيميل مسجل لمستخدم آخر", "err")
        return back("/admin/users")
    u.email, u.name = email, form.get("name").strip()
    u.employee_no = (form.get("employee_no") or "").strip() or None
    u.roles = ",".join(r for r in form.getlist("roles") if r in ROLES) or "requester"
    u.all_sites = bool(form.get("all_sites"))
    u.active = bool(form.get("active"))
    u.sites = db.query(Site).filter(Site.id.in_([int(x) for x in form.getlist("sites") if x.isdigit()])).all()
    pw = form.get("password") or ""
    if pw:
        if len(pw) < 8:
            flash(request, "كلمة المرور يجب ألا تقل عن 8 أحرف", "err")
            return back("/admin/users")
        u.password_hash = hash_password(pw)
    db.add(u)
    db.flush()
    AC.audit(db, user, "users", "user", u.email, {"الاسم": u.name, "الصلاحيات": u.roles, "كل المواقع": u.all_sites,
                                               "فعّال": u.active, "المواقع": [x.id for x in u.sites],
                                               "تغيير كلمة المرور": bool(pw)}, request)
    db.commit()
    flash(request, "تم الحفظ")
    return back("/admin/users")


@app.get("/admin/sites", response_class=HTMLResponse)
def admin_sites(request: Request, db: Session = Depends(get_db), user: User = Depends(require("admin"))):
    sites = db.query(Site).order_by(Site.name).all()
    return render(request, "admin_sites.html", user, sites=sites, empty_ids={s.id for s in sites if not site_data_count(db, s.id)})


SITE_LINK_TABLES = ("units", "user_sites", "approval_routes")   # روابط إعداد بتتحذف مع الموقع الفاضي


def site_data_count(db, sid):
    """عدد الحركات المسجلة على الموقع في كل الجداول (طلبات، وارد، أرصدة، إنتاج، عهد، تحويلات...)."""
    insp, n = inspect(engine), 0
    for t in insp.get_table_names():
        if t in SITE_LINK_TABLES or t == "sites":
            continue
        for col in ("site_id", "from_site_id", "to_site_id"):
            if col in {c["name"] for c in insp.get_columns(t)}:
                n += db.execute(text(f"SELECT COUNT(*) FROM {t} WHERE {col} = :s"), {"s": sid}).scalar() or 0
    return n


@app.post("/admin/sites")
async def admin_sites_post(request: Request, db: Session = Depends(get_db), user: User = Depends(require("admin"))):
    form = await request.form()
    act = form.get("act")
    if act == "site":
        code, name = (form.get("code") or "").strip().upper(), (form.get("name") or "").strip()
        if code and name and not db.query(Site).filter_by(code=code).first():
            db.add(Site(code=code, name=name))
        else:
            flash(request, "الكود والاسم إجباريان والكود لا يتكرر", "err")
    elif act == "unit":
        sid, name, kind = form.get("site_id"), (form.get("name") or "").strip(), form.get("kind")
        if sid and name and kind in UNIT_KINDS and not db.query(Unit).filter_by(site_id=int(sid), name=name).first():
            db.add(Unit(site_id=int(sid), name=name, kind=kind))
        else:
            flash(request, "بيانات الوحدة غير مكتملة أو مكررة", "err")
    elif act == "unit_kind":   # تغيير نوع الوحدة (بيأثر على تقسيم الصرف ومسار الاعتماد)
        u = db.get(Unit, int(form.get("id")))
        if u and form.get("kind") in UNIT_KINDS:
            u.kind = form.get("kind")
    elif act == "toggle_unit":
        u = db.get(Unit, int(form.get("id")))
        if u:
            u.active = not u.active
    elif act == "toggle_site":
        s = db.get(Site, int(form.get("id")))
        if s:
            s.active = not s.active
    elif act == "delete_site":   # حذف موقع مكرر/فاضي بس — لو عليه أي حركة الحذف مرفوض
        s = db.get(Site, int(form.get("id")))
        if s:
            n = site_data_count(db, s.id)
            if n:
                flash(request, f"لا يمكن حذف «{s.name}» لأن عليه {n} حركة مسجلة — يمكن إيقافه فقط", "err")
            else:
                for t in SITE_LINK_TABLES:
                    db.execute(text(f"DELETE FROM {t} WHERE site_id = :s"), {"s": s.id})
                db.execute(text("DELETE FROM app_settings WHERE key = :k"), {"k": f"crusher_price:{s.id}"})
                name = f"{s.name} ({s.code})"
                db.delete(s)
                flash(request, f"تم حذف الموقع {name}")
    db.commit()
    return back("/admin/sites")


@app.get("/admin/routes", response_class=HTMLResponse)
def admin_routes(request: Request, db: Session = Depends(get_db), user: User = Depends(require("admin"))):
    routes = db.query(ApprovalRoute).order_by(ApprovalRoute.stage, ApprovalRoute.unit_kind).all()
    users = db.query(User).filter(User.active.is_(True)).order_by(User.name).all()
    return render(request, "admin_routes.html", user, routes=routes, users=users,
                  sites=db.query(Site).order_by(Site.name).all())


@app.post("/admin/routes")
async def admin_routes_post(request: Request, db: Session = Depends(get_db), user: User = Depends(require("admin"))):
    form = await request.form()
    if form.get("act") == "delete":
        r = db.get(ApprovalRoute, int(form.get("id")))
        if r:
            db.delete(r)
    else:
        stage = int(form.get("stage") or 0)
        uid = int(form.get("user_id") or 0)
        kind = form.get("unit_kind") or None
        sid = int(form.get("site_id")) if (form.get("site_id") or "").isdigit() else None
        if stage not in STAGES or not db.get(User, uid) or (kind and kind not in UNIT_KINDS):
            flash(request, "بيانات غير مكتملة", "err")
            return back("/admin/routes")
        db.add(ApprovalRoute(stage=stage, user_id=uid, unit_kind=kind if stage == 1 else None, site_id=sid))
    db.commit()
    flash(request, "تم الحفظ")
    return back("/admin/routes")


@app.get("/admin/items", response_class=HTMLResponse)
def admin_items(request: Request, q: str = "", edit: int | None = None, db: Session = Depends(get_db),
                user: User = Depends(require("admin"))):
    qry = db.query(Item)
    if q:
        qry = qry.filter(or_(Item.code.like(f"%{q}%"), Item.name.like(f"%{q}%")))
    return render(request, "admin_items.html", user, items=qry.order_by(Item.category.desc(), Item.code).limit(500).all(),
                  q=q, e=db.get(Item, edit) if edit else None)


@app.post("/admin/items")
async def admin_items_post(request: Request, db: Session = Depends(get_db),
                           user: User = Depends(require("admin"))):
    form = await request.form()
    iid = form.get("id")
    it = db.get(Item, int(iid)) if iid else Item()
    code, name = (form.get("code") or "").strip(), (form.get("name") or "").strip()
    if not code or not name:
        flash(request, "الكود والاسم إجباريان", "err")
        return back("/admin/items")
    if db.query(Item).filter(Item.code == code, Item.id != (it.id or 0)).first():
        flash(request, "الكود موجود مسبقاً", "err")
        return back("/admin/items")
    if it.id and it.code == DIESEL_CODE:
        code = DIESEL_CODE
    it.code, it.name = code, name
    it.uom = (form.get("uom") or "قطعة").strip()
    it.category = form.get("category") if form.get("category") in ITEM_CATS else "spare"
    it.active = bool(form.get("active"))
    it.crusher = bool(form.get("crusher")) and it.category == "raw"
    db.add(it)
    db.commit()
    flash(request, "تم الحفظ")
    return back("/admin/items")


@app.get("/admin/opening", response_class=HTMLResponse)
def admin_opening(request: Request, site: str | None = None, db: Session = Depends(get_db),
                  user: User = Depends(require("admin"))):
    sites, sel = pick_site(db, user, site)
    rows = (db.query(OpeningBalance).join(Item).filter(OpeningBalance.site_id == sel.id).order_by(Item.code).all())
    items = db.query(Item).filter(Item.category == "spare").order_by(Item.code).all()
    return render(request, "admin_opening.html", user, sites=sites, sel=sel, rows=rows, items=items)


@app.post("/admin/opening")
async def admin_opening_post(request: Request, db: Session = Depends(get_db), user: User = Depends(require("admin"))):
    form = await request.form()
    sites, sel = pick_site(db, user, form.get("site_id"))
    iid = int(form.get("item_id") or 0)
    qty, val = parse_float(form.get("qty")), parse_float(form.get("value"))
    if not db.get(Item, iid) or qty is None or val is None:
        flash(request, "بيانات غير مكتملة", "err")
        return back(f"/admin/opening?site={sel.id}")
    ob = db.query(OpeningBalance).filter_by(site_id=sel.id, item_id=iid).first() or OpeningBalance(site_id=sel.id, item_id=iid)
    ob.qty, ob.value = qty, val
    ob.location = (form.get("location") or "").strip() or ob.location
    db.add(ob)
    AC.audit(db, user, "edit", "opening", sel.id, dict(form), request)
    db.commit()
    flash(request, "تم الحفظ")
    return back(f"/admin/opening?site={sel.id}")


@app.get("/admin/import", response_class=HTMLResponse)
def admin_import(request: Request, user: User = Depends(require("admin"))):
    return render(request, "admin_import.html", user)


@app.post("/admin/import")
async def admin_import_post(request: Request, user: User = Depends(require("admin"))):
    from scripts.import_excel import run as run_import
    form = await request.form()
    f = form.get("file")
    code, name = (form.get("site_code") or "").strip().upper(), (form.get("site_name") or "").strip()
    if not f or not getattr(f, "filename", "") or not code or not name:
        flash(request, "اختر الملف وأدخل كود الموقع واسمه", "err")
        return back("/admin/import")
    try:
        msg = run_import(io.BytesIO(f.file.read()), code, name, replace=form.get("replace") == "1")
    except Exception as e:  # noqa: BLE001
        flash(request, f"فشل الاستيراد: {e}", "err")
        return back("/admin/import")
    audit_now(user, "import", "excel", code, {"الملف": f.filename, "استبدال": form.get("replace") == "1", "النتيجة": msg}, request)
    flash(request, msg)
    return back("/admin/import")


@app.post("/admin/import/raw")
async def admin_import_raw(request: Request, user: User = Depends(require("admin"))):
    from scripts.import_raw import run as run_raw
    form = await request.form()
    f, code = form.get("file"), (form.get("site_code") or "").strip().upper()
    if not f or not getattr(f, "filename", "") or not code:
        flash(request, "اختر الملف وأدخل كود الموقع", "err")
        return back("/admin/import")
    try:
        msg = run_raw(io.BytesIO(f.file.read()), code)
        audit_now(user, "import", "raw", code, {"الملف": f.filename, "النتيجة": msg}, request)
        flash(request, msg)
    except Exception as e:  # noqa: BLE001
        flash(request, f"تعذّر الاستيراد: {e}", "err")
    return back("/admin/import")


@app.post("/admin/import/custody")
async def admin_import_custody(request: Request, user: User = Depends(require("admin"))):
    from scripts.import_custody import run as run_custody
    form = await request.form()
    files = [f for f in form.getlist("files") if getattr(f, "filename", "")]
    if not files:
        flash(request, "اختر ملف العهد", "err")
        return back("/admin/import")
    msgs = []
    for f in files:
        try:
            msgs.append(f"{f.filename}: " + run_custody(io.BytesIO(f.file.read()), user.id))
        except Exception as e:  # noqa: BLE001
            msgs.append(f"{f.filename}: تعذّر الاستيراد — {e}")
    audit_now(user, "import", "custody", None, msgs, request)
    flash(request, " | ".join(msgs))
    return back("/admin/import")


# ---------------- رفع الفواتير بالجملة ----------------
def _inv_norm(x):
    import re as _re
    return _re.sub(r"[^0-9a-z\u0600-\u06ff]", "", str(x or "").lower()).lstrip("0")


def _inv_tokens(name):
    import re as _re
    stem = Path(name).stem
    return {_inv_norm(t) for t in _re.split(r"[\s_\-–—]+", stem) if _inv_norm(t)} | {_inv_norm(stem)}


@app.get("/admin/invoices", response_class=HTMLResponse)
def admin_invoices(request: Request, db: Session = Depends(get_db), user: User = Depends(require("storekeeper"))):
    sites = user_sites(db, user)
    stats = []
    for s in sites:
        total = db.query(Receipt).filter(Receipt.site_id == s.id).count()
        inside = db.query(Receipt).filter(Receipt.site_id == s.id, Receipt.attachment.isnot(None),
                                          ~Receipt.attachment.like("http%")).count()
        stats.append((s, total, inside))
    return render(request, "admin_invoices.html", user, sites=sites, stats=stats, result=None)


@app.post("/admin/invoices", response_class=HTMLResponse)
async def admin_invoices_post(request: Request, db: Session = Depends(get_db),
                              user: User = Depends(require("storekeeper"))):
    form = await request.form()
    sites = user_sites(db, user)
    try:
        sid = int(form.get("site") or 0)
    except ValueError:
        sid = 0
    site = next((s for s in sites if s.id == sid), None)
    if not site:
        raise Forbidden()
    # غير الإدارة: إرفاق للفواتير اللي من غير مرفق بس (الاستبدال للإدارة)
    recs = [r for r in db.query(Receipt).filter(Receipt.site_id == site.id).all()
            if r.invoice_no and (user.has("admin") or not r.attachment)]
    by_inv = {}
    for r in recs:
        by_inv.setdefault(_inv_norm(r.invoice_no), []).append(r)
    matched, unmatched, errors = [], [], []
    for f in form.getlist("files"):
        if not getattr(f, "filename", ""):
            continue
        toks = _inv_tokens(f.filename)
        hits = [k for k in by_inv if k and k in toks]
        if not hits:  # أرقام طويلة موجودة جوه اسم الملف
            flat = _inv_norm(Path(f.filename).stem)
            hits = [k for k in by_inv if len(k) >= 6 and k in flat]
        if not hits:
            unmatched.append(f.filename)
            continue
        key = max(hits, key=len)
        try:
            att = save_upload(db, f)
        except S.BusinessError as e:
            errors.append(f"{f.filename}: {e}")
            continue
        for r in by_inv[key]:
            r.attachment = att
        matched.append((f.filename, by_inv[key][0].invoice_no, len(by_inv[key])))
    db.commit()
    stats = []
    for s in sites:
        total = db.query(Receipt).filter(Receipt.site_id == s.id).count()
        inside = db.query(Receipt).filter(Receipt.site_id == s.id, Receipt.attachment.isnot(None),
                                          ~Receipt.attachment.like("http%")).count()
        stats.append((s, total, inside))
    return render(request, "admin_invoices.html", user, sites=sites, stats=stats,
                  result=dict(site=site, matched=matched, unmatched=unmatched, errors=errors))


# ---------------- المظهر ----------------
@app.get("/admin/appearance", response_class=HTMLResponse)
def admin_appearance(request: Request, db: Session = Depends(get_db), user: User = Depends(require("admin"))):
    return render(request, "admin_appearance.html", user, form_theme=S.get_theme(db),
                  colors=S.THEME_COLORS, bgs=S.THEME_BGS, fonts=S.THEME_FONTS)


@app.post("/admin/appearance")
async def admin_appearance_post(request: Request, db: Session = Depends(get_db), user: User = Depends(require("admin"))):
    form = await request.form()
    if form.get("reset"):
        d = S.THEME_DEFAULT
        S.save_theme(db, d["primary"], d["bg"], d["font"])
        flash(request, "تمت استعادة المظهر الافتراضي")
        return back("/admin/appearance")
    try:
        S.save_theme(db, (form.get("primary") or "").strip(), S.pick_bg(form), form.get("font"))
    except S.BusinessError as e:
        flash(request, str(e), "err")
        return back("/admin/appearance")
    flash(request, "تم حفظ المظهر وتطبيقه على البرنامج بالكامل")
    return back("/admin/appearance")


@app.get("/admin/mail", response_class=HTMLResponse)
def admin_mail(request: Request, show: int | None = None, db: Session = Depends(get_db),
               user: User = Depends(require("admin"))):
    rows = db.query(MailLog).order_by(MailLog.id.desc()).limit(100).all()
    return render(request, "admin_mail.html", user, rows=rows, cur=db.get(MailLog, show) if show else None)


# ---------------- تصدير Excel ----------------
def _xlsx(headers, rows, title):
    from openpyxl import Workbook
    from openpyxl.styles import Alignment, Font, PatternFill
    wb = Workbook()
    ws = wb.active
    ws.title = title[:30]
    ws.sheet_view.rightToLeft = True
    ws.append(headers)
    for c in ws[1]:
        c.font = Font(bold=True, color="FFFFFF")
        c.fill = PatternFill("solid", fgColor="0B2A5B")
        c.alignment = Alignment(horizontal="center")
    for r in rows:
        ws.append(list(r))
    for i, h in enumerate(headers, 1):
        ws.column_dimensions[ws.cell(1, i).column_letter].width = max(12, len(str(h)) + 6)
    ws.freeze_panes = "A2"
    buf = io.BytesIO()
    wb.save(buf)
    buf.seek(0)
    return buf


def _send_xlsx(buf, fname):
    from urllib.parse import quote
    return StreamingResponse(buf, media_type="application/vnd.openxmlformats-officedocument.spreadsheetml.sheet",
                             headers={"Content-Disposition": f"attachment; filename*=UTF-8''{quote(fname)}"})


@app.get("/export/requests.xlsx")
def export_requests(type: str = "spare", site: str = "", frm: str = "", to: str = "", status: str = "approved",
                    db: Session = Depends(get_db), user: User = Depends(current_user)):
    """التصدير الافتراضي = الصرف المعتمد بس (زي التقارير وكشف الحساب)؛ status=all لكل الحالات (قيد الاعتماد/مرفوض/ملغي)."""
    ids = [s.id for s in user_sites(db, user)]   # المواقع النشطة بس — زي التقارير وكشف الحساب (الموقع الموقوف ممكن يكون فيه نسخة قديمة مكررة)
    qry = (db.query(RequestLine).join(Req).filter(Req.site_id.in_(ids), Req.type == (type if type in REQ_TYPES else "spare")))
    ef = engineer_filter(db, user)
    if ef is not None:
        qry = qry.filter(ef)
    if site.isdigit():
        qry = qry.filter(Req.site_id == int(site))
    if status != "all":
        qry = qry.filter(Req.status.in_(["approved", "partial"]), RequestLine.status == "approved")
    if parse_date(frm):
        qry = qry.filter(Req.work_date >= parse_date(frm))
    if parse_date(to):
        qry = qry.filter(Req.work_date <= parse_date(to))
    rows = []
    for l in qry.order_by(Req.work_date, Req.id, RequestLine.id):
        r = l.request
        base = [r.req_no, r.work_date, r.site.name, r.unit.name if r.unit else "", l.item.code, l.item.name, l.qty, l.item.uom]
        if r.type == "raw":
            base += [l.entity_type or "", l.entity_name or "", l.diesel_purpose or "", r.asphalt_tons or "",
                     round(r.liters_per_ton, 2) if r.liters_per_ton else "", l.unit_cost, l.value]
        else:
            base += [l.unit_cost, l.value]
        base += [r.requester_display, r.reason or "", REQ_STATUS[r.status], LINE_STATUS[l.status],
                 STAGES.get(l.rejected_stage, "") if l.rejected_stage else ""]
        rows.append(base)
    h = ["رقم الطلب", "التاريخ", "الموقع", "الوحدة", "كود الصنف", "اسم الصنف", "الكمية", "الوحدة"]
    h += (["نوع الجهة", "اسم الجهة", "غرض الديزل", "الأسفلت المنتج (طن)", "ديزل لكل طن (لتر)"] if type == "raw" else []) + ["سعر الوحدة", "القيمة"]
    h += ["طالب الصرف", "السبب", "حالة الطلب", "حالة الصنف", "رُفض في مرحلة"]
    return _send_xlsx(_xlsx(h, rows, "الصرف"), f"صرف_{REQ_TYPES.get(type, '')}.xlsx")


@app.get("/export/stock.xlsx")
def export_stock(site: str | None = None, db: Session = Depends(get_db), user: User = Depends(current_user)):
    sites, sel = pick_site(db, user, site)
    st = S.stock_table(db, sel.id)
    items = {i.id: i for i in db.query(Item).filter(Item.category == "spare")}
    rows = [[it.code, it.name, it.uom, r["location"] or "", r["open_qty"], r["in_qty"], r["out_qty"], r["cur"],
             round(r["avg"], 4), round(r["value"], 2), r["pending_qty"], r["tr_in_qty"], r["tr_out_qty"]]
            for iid, r in sorted(st.items(), key=lambda x: items[x[0]].code if x[0] in items else "")
            if (it := items.get(iid))]
    h = ["كود الصنف", "اسم الصنف", "الوحدة", "الموقع", "الرصيد الافتتاحي", "إجمالي الوارد", "المنصرف المعتمد",
         "الرصيد الحالي", "متوسط السعر", "قيمة الرصيد", "قيد الاعتماد", "تحويل وارد", "تحويل صادر"]
    return _send_xlsx(_xlsx(h, rows, "الرصيد"), f"رصيد_{sel.name}.xlsx")


@app.get("/export/custody.xlsx")
def export_custody(site: str | None = None, db: Session = Depends(get_db), user: User = Depends(current_user)):
    sites, sel = pick_site(db, user, site)
    rows = [[c.employee_no, c.employee_name, c.category, c.item_name, c.qty, c.serial_no or "", c.issued_at,
             c.issued_by.name if c.issued_by else "", c.returned_at or "", c.return_condition or "", c.notes or ""]
            for c in db.query(CustodyRecord).filter_by(site_id=sel.id).order_by(CustodyRecord.employee_no, CustodyRecord.issued_at)]
    h = ["الرقم الوظيفي", "اسم الموظف", "النوع", "البند", "الكمية", "الرقم التسلسلي", "تاريخ التسليم", "سلّمها",
         "تاريخ الإرجاع", "الحالة عند الإرجاع", "ملاحظات"]
    return _send_xlsx(_xlsx(h, rows, "الأصول"), f"أصول_{sel.name}.xlsx")


# ---------------- روابط Power BI (CSV) ----------------
import csv as _csv
import hmac as _hmac


def _csv_response(head, rows, name):
    buf = io.StringIO()
    buf.write("\ufeff")
    w = _csv.writer(buf)
    w.writerow(head)
    w.writerows(rows)
    return StreamingResponse(iter([buf.getvalue()]), media_type="text/csv; charset=utf-8",
                             headers={"Content-Disposition": f'inline; filename="{name}.csv"'})


@app.get("/export/{table}.csv")
def export_csv(table: str, key: str = "", db: Session = Depends(get_db)):
    if not settings.EXPORT_KEY or not _hmac.compare_digest(key, settings.EXPORT_KEY):
        return JSONResponse({"error": "forbidden"}, status_code=403)
    st_req = {"pending": "قيد الاعتماد", "approved": "معتمد نهائي", "partial": "معتمد جزئياً",
              "rejected": "مرفوض", "cancelled": "ملغي"}
    st_line = {"pending": "قيد الاعتماد", "approved": "معتمد نهائي", "rejected": "مرفوض"}
    if table == "issues":
        q = (db.query(RequestLine, Req).join(Req, RequestLine.request_id == Req.id)
             .order_by(Req.work_date, Req.id, RequestLine.id))
        rows = []
        for l, r in q:
            rows.append([r.site.name, r.req_no, "قطع غيار" if r.type == "spare" else "مواد خام",
                         r.work_date.isoformat() if r.work_date else "", r.unit.name if r.unit else "",
                         l.item.code, l.item.name, l.item.uom or "", l.qty, l.entity_type or "", l.entity_name or "",
                         l.diesel_purpose or "", r.requester_display, r.reason or "",
                         st_line.get(l.status, l.status), st_req.get(r.status, r.status), r.current_stage,
                         l.unit_cost if l.unit_cost is not None else "", l.value if l.value is not None else ""])
        head = ["المستودع", "رقم الطلب", "نوع الطلب", "التاريخ", "الوحدة", "كود الصنف", "اسم الصنف", "وحدة القياس",
                "الكمية", "نوع الجهة", "الجهة", "بند الديزل", "طالب الصرف", "السبب", "حالة الصنف", "حالة الطلب",
                "المرحلة", "سعر الوحدة", "القيمة"]
        return _csv_response(head, rows, "issues")
    if table == "stock":
        rows = []
        items = {i.id: i for i in db.query(Item)}
        for site in db.query(Site).order_by(Site.id):
            last = dict(db.query(RequestLine.item_id, func.max(Req.work_date)).join(Req)
                        .filter(Req.site_id == site.id, RequestLine.status == "approved", Req.type == "spare")
                        .group_by(RequestLine.item_id).all())
            for iid, t in S.stock_table(db, site.id).items():
                it = items.get(iid)
                if not it:
                    continue
                rows.append([site.name, it.code, it.name, it.uom or "", round(t["open_qty"], 4), round(t["in_qty"], 4),
                             round(t["out_qty"], 4), round(t["pending_qty"], 4), round(t["cur"], 4),
                             round(t["avg"], 4), round(t["value"], 2),
                             last[iid].isoformat() if last.get(iid) else ""])
        head = ["المستودع", "كود الصنف", "اسم الصنف", "وحدة القياس", "الرصيد الافتتاحي", "إجمالي الوارد",
                "المنصرف المعتمد", "تحت الاعتماد", "الرصيد الحالي", "متوسط السعر", "قيمة الرصيد", "آخر تاريخ صرف"]
        return _csv_response(head, rows, "stock")
    if table == "receipts":
        q = db.query(ReceiptLine, Receipt).join(Receipt).order_by(Receipt.date, Receipt.id)
        rows = [[r.site.name, r.date.isoformat() if r.date else "", r.invoice_no or "", r.supplier or "",
                 l.item.code, l.item.name, l.qty, l.unit_price, round((l.qty or 0) * (l.unit_price or 0), 2),
                 0 if r.is_transfer else round((l.qty or 0) * (l.unit_price or 0) * VAT_RATE, 2),
                 round((l.qty or 0) * (l.unit_price or 0) * (1 if r.is_transfer else 1 + VAT_RATE), 2)]
                for l, r in q]
        head = ["المستودع", "التاريخ", "رقم الفاتورة", "المورد", "كود الصنف", "اسم الصنف", "الكمية", "سعر الوحدة",
                "الإجمالي بدون ضريبة", "الضريبة 15%", "الإجمالي شامل الضريبة"]
        return _csv_response(head, rows, "receipts")
    return JSONResponse({"error": "unknown table"}, status_code=404)


# ---------------- المبيعات (مستخلصات العملاء الشهرية) ----------------
SALES_ROLES = ("manager", "final")   # + مدير النظام


@app.get("/sales", response_class=HTMLResponse)
def sales_page(request: Request, frm: str = "", to: str = "", kind: str = "", unit: str = "", q: str = "",
               db: Session = Depends(get_db), user: User = Depends(require(*SALES_ROLES))):
    """لوحة المبيعات: مستخلصات العملاء المعتمدة شهريًا — مستقلة عن أرصدة المخزون."""
    from . import sales as SL
    from .models import SALES_KINDS, SalesLine
    last = db.query(func.max(SalesLine.period)).scalar() or date.today().replace(day=1)
    first = db.query(func.min(SalesLine.period)).scalar() or last
    try:
        t = SL._period(to) if to else last
        y12, m12 = (t.year, t.month - 11) if t.month == 12 else (t.year - 1, t.month + 1)   # آخر 12 شهر
        f = SL._period(frm) if frm else max(first, date(y12, m12, 1))
    except ValueError:
        f, t = first, last
    if t < f:
        f, t = t, f
    qy = db.query(SalesLine).filter(SalesLine.period >= f, SalesLine.period <= t)
    if kind in SALES_KINDS:
        qy = qy.filter(SalesLine.kind == kind)
    if unit:
        qy = qy.filter(SalesLine.unit == unit)
    if q.strip():
        qy = qy.filter(SalesLine.customer.like(f"%{q.strip()}%"))
    lines = qy.order_by(SalesLine.period.desc(), SalesLine.unit, SalesLine.amount.desc()).all()
    d = SL.build(lines, f, t)
    unit_names = [u for (u,) in db.query(SalesLine.unit).distinct().order_by(SalesLine.unit)]
    return render(request, "sales.html", user, d=d, lines=lines, frm=f"{f:%Y-%m}", to=f"{t:%Y-%m}", kind=kind, unit=unit, q=q,
                  unit_names=unit_names, SALES_KINDS=SALES_KINDS, pal=SL.PAL, n_all=db.query(SalesLine).count())


@app.post("/sales/import")
async def sales_import(request: Request, db: Session = Depends(get_db), user: User = Depends(require("admin"))):
    from . import sales as SL
    form = await request.form()
    up = form.get("file")
    if not up or not getattr(up, "filename", ""):
        flash(request, "اختر ملف Excel", "err")
        return back("/sales")
    try:
        n, k = SL.import_xlsx(db, await up.read(), source_default=up.filename)
        AC.audit(db, user, "import", "sales", up.filename[:40], {"السطور": n, "المستخلصات": k}, request)
        db.commit()
        flash(request, f"تم استيراد {n} سطر مبيعات ({k} مستخلص شهري لوحدة)")
    except Exception as e:  # noqa: BLE001
        db.rollback()
        flash(request, f"تعذر الاستيراد: {e}", "err")
    return back("/sales")


@app.get("/sales/template.xlsx")
def sales_template(user: User = Depends(require(*SALES_ROLES))):
    from . import sales as SL
    buf = _xlsx(SL.HEAD, [["2026-09", "كسارات", "كسارة الكدمي", "اسم العميل", "3/4", "طن", 100, 15, 1500, 225, 1725, "ضريبي", "إيميل المستخلص"]],
                "المبيعات")
    return _send_xlsx(buf, "نموذج_المبيعات.xlsx")


@app.get("/export/sales.xlsx")
def export_sales(frm: str = "", to: str = "", db: Session = Depends(get_db), user: User = Depends(require(*SALES_ROLES))):
    from . import sales as SL
    from .models import SALES_KINDS, SalesLine
    qy = db.query(SalesLine)
    try:
        if frm:
            qy = qy.filter(SalesLine.period >= SL._period(frm))
        if to:
            qy = qy.filter(SalesLine.period <= SL._period(to))
    except ValueError:
        pass
    rows = [[f"{x.period:%Y-%m}", SALES_KINDS.get(x.kind, x.kind), x.unit, x.customer, x.product or "", x.uom or "", x.qty,
             x.price, x.amount, x.vat, x.total, x.notes or "", x.source or ""]
            for x in qy.order_by(SalesLine.period, SalesLine.unit, SalesLine.customer)]
    return _send_xlsx(_xlsx(SL.HEAD, rows, "المبيعات"), "المبيعات.xlsx")


# ================= الحسابات العامة =================
from urllib.parse import quote_plus  # noqa: E402

from . import accounting as AC  # noqa: E402
from .models import ACCOUNT_TYPES, JOURNAL_SOURCES, Account, AuditLog, JournalEntry, JournalLine  # noqa: E402

T.env.globals.update(ACCOUNT_TYPES=ACCOUNT_TYPES, JOURNAL_SOURCES=JOURNAL_SOURCES, AUDIT_ACTIONS=AC.AUDIT_ACTIONS)


def _acc_ctx(request, db, d_from, d_to, site):
    """الفلاتر المشتركة لصفحات الحسابات (بعد مزامنة القيود التلقائية)."""
    AC.sync(db)
    today = date.today()
    f = parse_date(d_from, AC.start_date(db))
    t = parse_date(d_to, today)
    if t < f:
        f, t = t, f
    sites = db.query(Site).order_by(Site.id).all()
    sel = next((s for s in sites if str(s.id) == str(site)), None)
    return f, t, sites, sel


def _postable(db):
    return db.query(Account).filter(Account.is_group.is_(False), Account.active.is_(True)).order_by(Account.code).all()


@app.get("/accounts", response_class=HTMLResponse)
def accounts_page(request: Request, date_to: str | None = None, site: str | None = None, db: Session = Depends(get_db),
                  user: User = Depends(require(*AC.ACC_VIEW))):
    f, t, sites, sel = _acc_ctx(request, db, None, date_to, site)
    rows, _ = AC.tree(db)
    s = AC.sums(db, None, t, sel.id if sel else None)
    bal = {aid: (d - c) for aid, (d, c) in s.items()}
    tot = AC.rollup(db, bal)
    return render(request, "acc_accounts.html", user, rows=rows, tot=tot, d_to=t, sites=sites, sel=sel,
                  can_edit=user.has(*AC.ACC_EDIT), groups=[a for a, _ in rows if a.is_group])


@app.post("/accounts")
async def accounts_post(request: Request, db: Session = Depends(get_db), user: User = Depends(require(*AC.ACC_EDIT))):
    form = await request.form()
    aid = form.get("id")
    code, name = (form.get("code") or "").strip(), (form.get("name") or "").strip()
    try:
        if not name:
            raise AC.AccountingError("أدخل اسم الحساب")
        if aid:   # تعديل الاسم / الإيقاف
            a = db.get(Account, int(aid))
            if not a:
                raise AC.AccountingError("الحساب غير موجود")
            old = (a.name, a.active)
            a.name, a.active = name, form.get("active") == "1"
            AC.audit(db, user, "edit", "account", a.code, {"قبل": old, "بعد": (a.name, a.active)}, request)
        else:
            parent = db.get(Account, int(form.get("parent_id") or 0))
            if not parent or not parent.is_group:
                raise AC.AccountingError("اختر الحساب الرئيسي")
            if not code or db.query(Account).filter(Account.code == code).first():
                raise AC.AccountingError("كود الحساب فارغ أو مستخدم")
            a = Account(code=code, name=name, type=parent.type, parent_id=parent.id, is_group=form.get("is_group") == "1")
            db.add(a)
            AC.audit(db, user, "create", "account", code, name, request)
        db.commit()
        flash(request, "تم حفظ الحساب")
    except (AC.AccountingError, ValueError) as e:
        db.rollback()
        flash(request, str(e), "err")
    return back("/accounts")


@app.get("/journal", response_class=HTMLResponse)
def journal_page(request: Request, date_from: str | None = None, date_to: str | None = None, site: str | None = None,
                 source: str = "", q: str = "", page: int = 1, db: Session = Depends(get_db),
                 user: User = Depends(require(*AC.ACC_VIEW))):
    f, t, sites, sel = _acc_ctx(request, db, date_from, date_to, site)
    qry = db.query(JournalEntry).filter(JournalEntry.date.between(f, t))
    if sel:
        qry = qry.filter(JournalEntry.site_id == sel.id)
    if source in JOURNAL_SOURCES:
        qry = qry.filter(JournalEntry.source == source)
    if q.strip():
        like = f"%{q.strip()}%"
        qry = qry.filter(or_(JournalEntry.memo.ilike(like), JournalEntry.ref.ilike(like),
                             JournalEntry.lines.any(JournalLine.party.ilike(like))))
    total = qry.count()
    per = 50
    rows = (qry.options(selectinload(JournalEntry.lines).selectinload(JournalLine.account), selectinload(JournalEntry.site))
            .order_by(JournalEntry.date.desc(), JournalEntry.id.desc()).offset((max(page, 1) - 1) * per).limit(per).all())
    return render(request, "acc_journal.html", user, rows=rows, total=total, page=page, pages=(total + per - 1) // per,
                  d_from=f, d_to=t, sites=sites, sel=sel, source=source, q=q, doc_link=AC.doc_link,
                  can_edit=user.has(*AC.ACC_EDIT), lock=AC.lock_date(db))


@app.get("/journal/new", response_class=HTMLResponse)
def journal_new(request: Request, eid: int | None = None, db: Session = Depends(get_db), user: User = Depends(require(*AC.ACC_EDIT))):
    e = db.get(JournalEntry, eid) if eid else None
    if e is not None and e.source != "manual":
        raise Forbidden()
    init_rows = [dict(acc=l.account_id, dr=l.debit or "", cr=l.credit or "", site=l.site_id or "", party=l.party or "",
                      note=l.note or "") for l in e.lines] if e else []
    return render(request, "acc_entry_form.html", user, e=e, accounts=_postable(db), sites=db.query(Site).order_by(Site.id).all(),
                  today=date.today(), lock=AC.lock_date(db), init_rows=init_rows)


@app.post("/journal/new")
async def journal_new_post(request: Request, db: Session = Depends(get_db), user: User = Depends(require(*AC.ACC_EDIT))):
    form = await request.form()
    eid = form.get("eid")
    e = db.get(JournalEntry, int(eid)) if eid else None
    if e is not None and e.source != "manual":
        raise Forbidden()
    rows = []
    for acc, dr, cr, site, party, note in zip(form.getlist("acc"), form.getlist("dr"), form.getlist("cr"), form.getlist("site"),
                                              form.getlist("party"), form.getlist("note")):
        if not str(acc).isdigit():
            if parse_float(dr) or parse_float(cr):
                flash(request, "اختر الحساب في كل سطر فيه مبلغ", "err")
                return back(f"/journal/new{'?eid=' + eid if eid else ''}")
            continue
        rows.append((int(acc), parse_float(dr) or 0, parse_float(cr) or 0, int(site) if str(site).isdigit() else None,
                     party.strip(), note.strip()))
    d = parse_date(form.get("date"), date.today())
    try:
        old = None if e is None else [(l.account.code, l.debit, l.credit) for l in e.lines]
        e = AC.save_manual(db, user, d, (form.get("memo") or "").strip() or None, rows, e)
        AC.audit(db, user, "edit" if old else "create", "journal", e.source_id,
                 {"قبل": old, "بعد": [(r[0], r[1], r[2]) for r in rows], "التاريخ": d} if old else {"التاريخ": d, "السطور": len(rows)},
                 request)
        db.commit()
    except AC.AccountingError as ex:
        db.rollback()
        flash(request, str(ex), "err")
        return back(f"/journal/new{'?eid=' + eid if eid else ''}")
    flash(request, f"تم حفظ القيد {e.source_id}")
    return back(f"/journal/{e.id}")


@app.get("/journal/{eid}", response_class=HTMLResponse)
def journal_entry(eid: int, request: Request, db: Session = Depends(get_db), user: User = Depends(require(*AC.ACC_VIEW))):
    AC.sync(db)
    e = db.get(JournalEntry, eid)
    if not e:
        return back("/journal")
    return render(request, "acc_entry.html", user, e=e, doc=AC.doc_link(e), can_edit=user.has(*AC.ACC_EDIT) and e.source == "manual",
                  lock=AC.lock_date(db))


@app.post("/journal/{eid}/delete")
def journal_delete(eid: int, request: Request, db: Session = Depends(get_db), user: User = Depends(require(*AC.ACC_EDIT))):
    e = db.get(JournalEntry, eid)
    if not e or e.source != "manual":
        raise Forbidden()
    try:
        AC.check_lock(db, e.date, "حذف قيد")
    except AC.AccountingError as ex:
        flash(request, str(ex), "err")
        return back(f"/journal/{eid}")
    AC.audit(db, user, "delete", "journal", e.source_id,
             {"التاريخ": e.date, "البيان": e.memo, "السطور": [(l.account.code, l.debit, l.credit) for l in e.lines]}, request)
    db.delete(e)
    db.commit()
    flash(request, "تم حذف القيد")
    return back("/journal?source=manual")


@app.get("/ledger", response_class=HTMLResponse)
def ledger_page(request: Request, account: int | None = None, date_from: str | None = None, date_to: str | None = None,
                site: str | None = None, db: Session = Depends(get_db), user: User = Depends(require(*AC.ACC_VIEW))):
    f, t, sites, sel = _acc_ctx(request, db, date_from, date_to, site)
    accs = _postable(db)
    acc, ob, rows = (AC.ledger(db, account, f, t, sel.id if sel else None) if account else (None, 0, []))
    return render(request, "acc_ledger.html", user, accounts=accs, acc=acc, ob=ob, rows=rows, d_from=f, d_to=t,
                  sites=sites, sel=sel, doc_link=AC.doc_link)


@app.get("/trial-balance", response_class=HTMLResponse)
def trial_balance_page(request: Request, date_from: str | None = None, date_to: str | None = None, site: str | None = None,
                       db: Session = Depends(get_db), user: User = Depends(require(*AC.ACC_VIEW))):
    f, t, sites, sel = _acc_ctx(request, db, date_from, date_to, site)
    vals, tot = AC.trial_balance(db, f, t, sel.id if sel else None)
    rows, _ = AC.tree(db)
    leaf = [v for aid, v in vals.items()]
    grand = tuple(round(sum(v[i] for v in leaf), 2) for i in range(6)) if leaf else (0,) * 6
    return render(request, "acc_trial.html", user, rows=[(a, d) for a, d in rows if tot[a.id] is not None], tot=tot,
                  grand=grand, d_from=f, d_to=t, sites=sites, sel=sel)


@app.get("/statements", response_class=HTMLResponse)
def statements_page(request: Request, date_from: str | None = None, date_to: str | None = None, site: str | None = None,
                    db: Session = Depends(get_db), user: User = Depends(require(*AC.ACC_VIEW))):
    f, t, sites, sel = _acc_ctx(request, db, date_from, date_to, site)
    sid = sel.id if sel else None
    _, itot, rev, exp = AC.income_statement(db, f, t, sid)
    _, btot, sides, profit = AC.balance_sheet(db, t, sid)
    rows, _ = AC.tree(db)
    return render(request, "acc_statements.html", user, rows=rows, itot=itot, rev=rev, exp=exp, btot=btot, sides=sides,
                  profit=profit, d_from=f, d_to=t, sites=sites, sel=sel)


@app.post("/accounts/lock")
async def accounts_lock(request: Request, db: Session = Depends(get_db), user: User = Depends(require("admin"))):
    form = await request.form()
    d = parse_date(form.get("lock_date"))
    old = AC.lock_date(db)
    AC.set_lock_date(db, d)
    AC.audit(db, user, "lock", "settings", "lock_date", {"قبل": old, "بعد": d}, request)
    db.commit()
    flash(request, f"تم قفل الفترات حتى {d}" if d else "تم إلغاء قفل الفترات")
    return back("/journal")


@app.get("/admin/audit", response_class=HTMLResponse)
def admin_audit(request: Request, action: str = "", q: str = "", page: int = 1, db: Session = Depends(get_db),
                user: User = Depends(require("admin"))):
    qry = db.query(AuditLog)
    if action in AC.AUDIT_ACTIONS:
        qry = qry.filter(AuditLog.action == action)
    if q.strip():
        like = f"%{q.strip()}%"
        qry = qry.filter(or_(AuditLog.user_name.ilike(like), AuditLog.details.ilike(like), AuditLog.entity_id.ilike(like)))
    total = qry.count()
    per = 100
    rows = qry.order_by(AuditLog.id.desc()).offset((max(page, 1) - 1) * per).limit(per).all()
    return render(request, "admin_audit.html", user, rows=rows, total=total, page=page, pages=(total + per - 1) // per,
                  action=action, q=q)


# ================= المشتريات: أوامر الشراء وسداد الموردين =================
from .models import PAY_METHODS, PO_STATUS, PurchaseOrder, PurchaseOrderLine, SupplierPayment  # noqa: E402

T.env.globals.update(PO_STATUS=PO_STATUS, PAY_METHODS=PAY_METHODS)
PO_CREATE = ("storekeeper", "accountant")
PO_APPROVE = ("manager", "final")
PO_VIEW = PO_CREATE + PO_APPROVE


def next_po_no(db, site, year):
    prefix = f"PO-{site.code}-{year}-"
    last = db.scalar(select(func.max(PurchaseOrder.po_no)).where(PurchaseOrder.po_no.like(prefix + "%")))
    return f"{prefix}{(int(last.rsplit('-', 1)[1]) + 1) if last else 1:04d}"


def _po_for(db, user, pid):
    po = db.get(PurchaseOrder, pid)
    if not po or po.site_id not in [s.id for s in user_sites(db, user)]:
        raise Forbidden()
    return po


@app.get("/purchases", response_class=HTMLResponse)
def purchases(request: Request, site: str | None = None, status: str = "", q: str = "", db: Session = Depends(get_db),
              user: User = Depends(require(*PO_VIEW))):
    sites = user_sites(db, user)
    sel = next((s for s in sites if str(s.id) == str(site)), None)
    qry = (db.query(PurchaseOrder).options(selectinload(PurchaseOrder.lines).selectinload(PurchaseOrderLine.receipt_lines),
                                           selectinload(PurchaseOrder.site))
           .filter(PurchaseOrder.site_id.in_([sel.id] if sel else [s.id for s in sites])))
    if q.strip():
        like = f"%{q.strip()}%"
        qry = qry.filter(or_(PurchaseOrder.po_no.ilike(like), PurchaseOrder.supplier.ilike(like)))
    rows = qry.order_by(PurchaseOrder.date.desc(), PurchaseOrder.id.desc()).limit(500).all()
    if status in PO_STATUS:
        rows = [p for p in rows if p.state == status]
    return render(request, "po_list.html", user, rows=rows, sites=sites, sel=sel, status=status, q=q,
                  can_create=user.has(*PO_CREATE))


@app.get("/purchases/new", response_class=HTMLResponse)
def po_new(request: Request, site: str | None = None, kind: str = "spare", db: Session = Depends(get_db),
           user: User = Depends(require(*PO_CREATE))):
    sites, sel = pick_site(db, user, site)
    kind = kind if kind in ITEM_CATS else "spare"
    items = db.query(Item).filter(Item.category == kind, Item.active.is_(True)).order_by(Item.code).all()
    return render(request, "po_new.html", user, sites=sites, sel=sel, items=items, kind=kind, today=date.today(),
                  supplier_list=supplier_names(db))


@app.post("/purchases/new")
async def po_new_post(request: Request, db: Session = Depends(get_db), user: User = Depends(require(*PO_CREATE))):
    form = await request.form()
    sites, sel = pick_site(db, user, form.get("site_id"))
    kind = form.get("kind") if form.get("kind") in ITEM_CATS else "spare"
    try:
        d = parse_date(form.get("date"), date.today())
        po = PurchaseOrder(po_no=next_po_no(db, sel, d.year), site_id=sel.id, supplier=check_supplier(db, form.get("supplier")),
                           category=kind, date=d, expected_date=parse_date(form.get("expected_date")),
                           no_vat=bool(form.get("no_vat")), notes=(form.get("notes") or "").strip() or None, created_by_id=user.id)
        for iid, qty, price in zip(form.getlist("item_id"), form.getlist("qty"), form.getlist("unit_price")):
            if not iid and not qty:
                continue
            item = db.get(Item, int(iid)) if str(iid).isdigit() else None
            q, p = parse_float(qty), parse_float(price)
            if not item:
                raise S.BusinessError("اختر الصنف من القائمة")
            if not q or q <= 0 or p is None or p < 0:
                raise S.BusinessError(f"الكمية/السعر غير صحيح للصنف «{item.name}»")
            po.lines.append(PurchaseOrderLine(item_id=item.id, qty=q, unit_price=p))
        if not po.lines:
            raise S.BusinessError("أضف صنفاً واحداً على الأقل")
        db.add(po)
        db.flush()
        AC.audit(db, user, "create", "purchase_order", po.po_no, {"المورد": po.supplier, "الإجمالي": po.gross}, request)
        db.commit()
    except S.BusinessError as e:
        db.rollback()
        flash(request, str(e), "err")
        return back(f"/purchases/new?site={sel.id}&kind={kind}")
    flash(request, f"تم تسجيل أمر الشراء {po.po_no} وإرساله للاعتماد")
    return back(f"/purchases/{po.id}")


@app.get("/purchases/{pid}", response_class=HTMLResponse)
def po_detail(pid: int, request: Request, db: Session = Depends(get_db), user: User = Depends(require(*PO_VIEW))):
    po = _po_for(db, user, pid)
    st = po.state
    return render(request, "po_detail.html", user, po=po, st=st,
                  can_approve=po.status == "pending" and user.has(*PO_APPROVE),
                  can_receive=st in ("approved", "partial") and user.has("storekeeper"),
                  can_cancel=po.status in ("pending", "approved") and not po.receipts
                  and (user.has("admin") or po.created_by_id == user.id),
                  can_close=st == "partial" and user.has(*PO_APPROVE, "accountant"))


@app.post("/purchases/{pid}/decide")
async def po_decide(pid: int, request: Request, db: Session = Depends(get_db), user: User = Depends(require(*PO_APPROVE))):
    po = _po_for(db, user, pid)
    form = await request.form()
    action, note = form.get("action"), (form.get("note") or "").strip() or None
    if po.status != "pending" or action not in ("approve", "reject"):
        flash(request, "تم البت في أمر الشراء من قبل", "err")
        return back(f"/purchases/{pid}")
    if action == "reject" and not note:
        flash(request, "أدخل سبب الرفض", "err")
        return back(f"/purchases/{pid}")
    po.status = "approved" if action == "approve" else "rejected"
    po.decision_note, po.approved_by_id, po.approved_at = note, user.id, datetime.now()
    AC.audit(db, user, "edit", "purchase_order", po.po_no, {"القرار": PO_STATUS[po.status], "ملاحظة": note}, request)
    db.commit()
    flash(request, f"تم {'اعتماد' if action == 'approve' else 'رفض'} أمر الشراء {po.po_no}")
    return back(f"/purchases/{pid}")


@app.post("/purchases/{pid}/status")
async def po_status(pid: int, request: Request, db: Session = Depends(get_db), user: User = Depends(require(*PO_VIEW))):
    """إلغاء أمر لم يُستلم منه شيء (صاحبه أو الأدمن)، أو إقفال أمر مستلم جزئياً (الباقي مش هييجي)."""
    po = _po_for(db, user, pid)
    form = await request.form()
    action = form.get("action")
    if action == "cancel" and po.status in ("pending", "approved") and not po.receipts \
            and (user.has("admin") or po.created_by_id == user.id):
        po.status = "cancelled"
    elif action == "close" and po.state == "partial" and user.has(*PO_APPROVE, "accountant"):
        po.status = "closed"
    else:
        flash(request, "لا يمكن تنفيذ هذا الإجراء على أمر الشراء", "err")
        return back(f"/purchases/{pid}")
    AC.audit(db, user, "edit", "purchase_order", po.po_no, PO_STATUS[po.status], request)
    db.commit()
    flash(request, f"أمر الشراء {po.po_no}: {PO_STATUS[po.status]}")
    return back(f"/purchases/{pid}")


PAY_VIEW = ("accountant", "manager", "final")


def next_pay_no(db, year):
    prefix = f"PAY-{year}-"
    last = db.scalar(select(func.max(SupplierPayment.pay_no)).where(SupplierPayment.pay_no.like(prefix + "%")))
    return f"{prefix}{(int(last.rsplit('-', 1)[1]) + 1) if last else 1:04d}"


@app.get("/payables", response_class=HTMLResponse)
def payables(request: Request, date_to: str | None = None, q: str = "", only: str = "due", db: Session = Depends(get_db),
             user: User = Depends(require(*PAY_VIEW))):
    """أرصدة الموردين من حساب الموردين (فواتير − سداد ± قيود يدوية) + تسجيل سداد."""
    AC.sync(db)
    t = parse_date(date_to, date.today())
    bals = AC.supplier_balances(db, t)
    rows = sorted(bals.items(), key=lambda x: -x[1][2])
    if only == "due":
        rows = [r for r in rows if abs(r[1][2]) >= 0.01]
    if q.strip():
        rows = [r for r in rows if q.strip() in r[0]]
    pays = (db.query(SupplierPayment).options(selectinload(SupplierPayment.created_by))
            .order_by(SupplierPayment.date.desc(), SupplierPayment.id.desc()).limit(30).all())
    return render(request, "payables.html", user, rows=rows, d_to=t, q=q, only=only, pays=pays, today=date.today(),
                  total=sum(r[1][2] for r in rows), supplier_list=supplier_names(db),
                  sites=user_sites(db, user), can_pay=user.has("accountant"), lock=AC.lock_date(db))


@app.post("/payments/new")
async def payment_new(request: Request, db: Session = Depends(get_db), user: User = Depends(require("accountant"))):
    form = await request.form()
    try:
        d = parse_date(form.get("date"), date.today())
        AC.check_lock(db, d, "تسجيل سداد")
        amt = parse_float(form.get("amount"))
        if not amt or amt <= 0:
            raise S.BusinessError("أدخل مبلغ السداد")
        method = form.get("method") if form.get("method") in PAY_METHODS else "bank"
        sid = int(form.get("site_id")) if str(form.get("site_id") or "").isdigit() else None
        pmt = SupplierPayment(pay_no=next_pay_no(db, d.year), date=d, supplier=check_supplier(db, form.get("supplier")),
                              amount=round(amt, 2), method=method, ref=(form.get("ref") or "").strip() or None,
                              site_id=sid, notes=(form.get("notes") or "").strip() or None, created_by_id=user.id)
        db.add(pmt)
        db.flush()
        AC.audit(db, user, "create", "payment", pmt.pay_no, {"المورد": pmt.supplier, "المبلغ": pmt.amount,
                                                           "الطريقة": PAY_METHODS[method]}, request)
        db.commit()
    except S.BusinessError as e:
        db.rollback()
        flash(request, str(e), "err")
        return back("/payables")
    flash(request, f"تم تسجيل السداد {pmt.pay_no} للمورد {pmt.supplier} بمبلغ {S.fmt(pmt.amount)}")
    return back(f"/payables/statement?party={quote_plus(pmt.supplier)}")


@app.post("/payments/{pid}/delete")
def payment_delete(pid: int, request: Request, db: Session = Depends(get_db), user: User = Depends(require("accountant"))):
    pmt = db.get(SupplierPayment, pid)
    if not pmt:
        return back("/payables")
    try:
        AC.check_lock(db, pmt.date, "حذف سداد")
    except S.BusinessError as e:
        flash(request, str(e), "err")
        return back("/payables")
    AC.audit(db, user, "delete", "payment", pmt.pay_no, {"المورد": pmt.supplier, "المبلغ": pmt.amount, "التاريخ": pmt.date}, request)
    db.delete(pmt)
    db.commit()
    flash(request, f"تم حذف السداد {pmt.pay_no}")
    return back("/payables")


@app.get("/payables/statement", response_class=HTMLResponse)
def payables_statement(request: Request, party: str = "", date_from: str | None = None, date_to: str | None = None,
                       db: Session = Depends(get_db), user: User = Depends(require(*PAY_VIEW))):
    AC.sync(db)
    f, t = parse_date(date_from), parse_date(date_to, date.today())
    ob, rows = AC.supplier_statement(db, party, f, t)
    pos = (db.query(PurchaseOrder).filter(PurchaseOrder.supplier == party, PurchaseOrder.status == "approved")
           .order_by(PurchaseOrder.date.desc()).all())
    return render(request, "payables_statement.html", user, party=party, ob=ob, rows=rows, d_from=f, d_to=t,
                  open_pos=[p for p in pos if p.state in ("approved", "partial")], doc_link=AC.doc_link,
                  can_pay=user.has("accountant"), today=date.today(), sites=user_sites(db, user))


# ================= المبيعات والعملاء: العملاء، فواتير البيع، التحصيل =================
from .models import SINV_STATUS, SALES_KINDS, Customer, CustomerReceipt, SalesInvoice, SalesInvoiceLine  # noqa: E402

T.env.globals.update(SINV_STATUS=SINV_STATUS, SALES_KINDS_ALL=SALES_KINDS)
SINV_EDIT = ("accountant",)
SINV_VIEW = ("accountant", "manager", "final")
COMPANY_KEYS = [("company_name", "اسم الشركة"), ("company_vat", "الرقم الضريبي"), ("company_cr", "السجل التجاري"),
                ("company_address", "العنوان"), ("company_phone", "الهاتف")]


def company_info(db):
    from .models import AppSetting
    return {k: (db.get(AppSetting, k).value if db.get(AppSetting, k) else "") for k, _ in COMPANY_KEYS}


def _next_no(db, model, col, prefix):
    last = db.scalar(select(func.max(col)).where(col.like(prefix + "%")))
    return f"{prefix}{(int(last.rsplit('-', 1)[1]) + 1) if last else 1:04d}"


def _sinv_start(db):
    from .models import AppSetting
    row = db.get(AppSetting, "sinv_start")
    return date.fromisoformat(row.value) if row and row.value else None


@app.get("/admin/company", response_class=HTMLResponse)
def admin_company(request: Request, db: Session = Depends(get_db), user: User = Depends(require("admin"))):
    return render(request, "admin_company.html", user, info=company_info(db), keys=COMPANY_KEYS)


@app.post("/admin/company")
async def admin_company_post(request: Request, db: Session = Depends(get_db), user: User = Depends(require("admin"))):
    from .models import AppSetting
    form = await request.form()
    for k, _ in COMPANY_KEYS:
        v = (form.get(k) or "").strip()[:300]
        row = db.get(AppSetting, k)
        if row:
            row.value = v
        else:
            db.add(AppSetting(key=k, value=v))
    AC.audit(db, user, "edit", "settings", "company", {k: form.get(k) for k, _ in COMPANY_KEYS}, request)
    db.commit()
    flash(request, "تم حفظ بيانات الشركة")
    return back("/admin/company")


@app.get("/customers", response_class=HTMLResponse)
def customers(request: Request, q: str = "", db: Session = Depends(get_db), user: User = Depends(require(*SINV_VIEW))):
    AC.sync(db)
    bals = AC.party_balances(db, "ar")
    rows = db.query(Customer).order_by(Customer.active.desc(), Customer.name).all()
    if q.strip():
        rows = [c for c in rows if q.strip() in c.name]
    return render(request, "customers.html", user, rows=rows, bals=bals, q=q, can_edit=user.has(*SINV_EDIT))


@app.post("/customers")
async def customers_post(request: Request, db: Session = Depends(get_db), user: User = Depends(require(*SINV_EDIT))):
    form = await request.form()
    name = " ".join((form.get("name") or "").split())[:200]
    cid = form.get("id")
    c = db.get(Customer, int(cid)) if str(cid or "").isdigit() else Customer()
    if len(name) < 2:
        flash(request, "أدخل اسم العميل", "err")
        return back("/customers")
    dup = db.query(Customer).filter(Customer.name == name, Customer.id != (c.id or 0)).first()
    if dup:
        flash(request, "يوجد عميل بنفس الاسم", "err")
        return back("/customers")
    old = c.name
    c.name = name
    c.vat_no = (form.get("vat_no") or "").strip() or None
    c.cr_no = (form.get("cr_no") or "").strip() or None
    c.phone = (form.get("phone") or "").strip() or None
    c.address = (form.get("address") or "").strip() or None
    c.credit_limit = parse_float(form.get("credit_limit"))
    c.active = form.get("active") == "1" if cid else True
    db.add(c)
    db.flush()
    AC.audit(db, user, "edit" if cid else "create", "customer", c.id, {"الاسم": name, "الاسم السابق": old} if cid else name, request)
    db.commit()
    flash(request, "تم حفظ العميل")
    return back("/customers")


@app.get("/sales-invoices", response_class=HTMLResponse)
def sales_invoices(request: Request, date_from: str | None = None, date_to: str | None = None, q: str = "", status: str = "",
                   db: Session = Depends(get_db), user: User = Depends(require(*SINV_VIEW))):
    f = parse_date(date_from, date.today().replace(day=1))
    t = parse_date(date_to, date.today())
    qry = (db.query(SalesInvoice).options(selectinload(SalesInvoice.lines), selectinload(SalesInvoice.customer),
                                          selectinload(SalesInvoice.site))
           .filter(SalesInvoice.date.between(f, t)))
    if status in SINV_STATUS:
        qry = qry.filter(SalesInvoice.status == status)
    if q.strip():
        like = f"%{q.strip()}%"
        qry = qry.filter(or_(SalesInvoice.inv_no.ilike(like), SalesInvoice.project.ilike(like),
                             SalesInvoice.customer.has(Customer.name.ilike(like))))
    rows = qry.order_by(SalesInvoice.date.desc(), SalesInvoice.id.desc()).limit(500).all()
    return render(request, "sinv_list.html", user, rows=rows, d_from=f, d_to=t, q=q, status=status,
                  can_edit=user.has(*SINV_EDIT))


@app.get("/sales-invoices/new", response_class=HTMLResponse)
def sinv_new(request: Request, customer: int | None = None, db: Session = Depends(get_db), user: User = Depends(require(*SINV_EDIT))):
    custs = db.query(Customer).filter(Customer.active.is_(True)).order_by(Customer.name).all()
    if not custs:
        flash(request, "أضف العميل أولاً من صفحة العملاء", "err")
        return back("/customers")
    return render(request, "sinv_new.html", user, customers=custs, sel_c=customer, sites=user_sites(db, user),
                  today=date.today(), start=_sinv_start(db))


@app.post("/sales-invoices/new")
async def sinv_new_post(request: Request, db: Session = Depends(get_db), user: User = Depends(require(*SINV_EDIT))):
    from .models import AppSetting, SalesLine
    form = await request.form()
    try:
        d = parse_date(form.get("date"), date.today())
        AC.check_lock(db, d, "تسجيل فاتورة بيع")
        cust = db.get(Customer, int(form.get("customer_id") or 0)) if str(form.get("customer_id") or "").isdigit() else None
        if not cust or not cust.active:
            raise S.BusinessError("اختر العميل")
        sites, sel = pick_site(db, user, form.get("site_id"))
        month = d.replace(day=1)
        start = _sinv_start(db)
        if start is None:   # أول فاتورة: ما ينفعش يكون فيه مستخلصات مستوردة لنفس الشهر أو بعده (منعاً للتكرار)
            last = db.query(func.max(SalesLine.period)).scalar()
            if last and last >= month:
                raise S.BusinessError(f"توجد مستخلصات مبيعات مستوردة حتى شهر {last:%Y-%m} — ابدأ فواتير البيع من الشهر التالي له حتى لا تتكرر المبيعات")
            db.add(AppSetting(key="sinv_start", value=month.isoformat()))
        elif month < start:
            raise S.BusinessError(f"فواتير البيع تبدأ من {start:%Y-%m} (ما قبله مسجّل من المستخلصات)")
        kind = form.get("kind") if form.get("kind") in SALES_KINDS else "other"
        inv = SalesInvoice(inv_no=_next_no(db, SalesInvoice, SalesInvoice.inv_no, f"SI-{sel.code}-{d.year}-"), site_id=sel.id,
                           customer_id=cust.id, kind=kind, date=d, due_date=parse_date(form.get("due_date")),
                           project=(form.get("project") or "").strip() or None, no_vat=bool(form.get("no_vat")),
                           notes=(form.get("notes") or "").strip() or None, created_by_id=user.id)
        for desc, uom, qty, price in zip(form.getlist("desc"), form.getlist("uom"), form.getlist("qty"), form.getlist("price")):
            desc = (desc or "").strip()
            if not desc and not qty:
                continue
            q, p = parse_float(qty), parse_float(price)
            if not desc or not q or q <= 0 or p is None or p < 0:
                raise S.BusinessError(f"بيانات السطر غير مكتملة: «{desc or '—'}»")
            inv.lines.append(SalesInvoiceLine(description=desc[:250], uom=(uom or "").strip()[:20] or None, qty=q, unit_price=p))
        if not inv.lines:
            raise S.BusinessError("أضف سطراً واحداً على الأقل")
        db.add(inv)
        db.flush()
        AC.audit(db, user, "create", "sales_invoice", inv.inv_no, {"العميل": cust.name, "الإجمالي": inv.gross}, request)
        db.commit()
    except S.BusinessError as e:
        db.rollback()
        flash(request, str(e), "err")
        return back("/sales-invoices/new")
    flash(request, f"تم تسجيل فاتورة البيع {inv.inv_no}")
    return back(f"/sales-invoices/{inv.id}")


@app.get("/sales-invoices/{iid}", response_class=HTMLResponse)
def sinv_detail(iid: int, request: Request, db: Session = Depends(get_db), user: User = Depends(require(*SINV_VIEW))):
    inv = db.get(SalesInvoice, iid)
    if not inv:
        return back("/sales-invoices")
    return render(request, "sinv_detail.html", user, inv=inv, co=company_info(db),
                  can_cancel=inv.status == "posted" and user.has(*SINV_EDIT))


@app.post("/sales-invoices/{iid}/cancel")
async def sinv_cancel(iid: int, request: Request, db: Session = Depends(get_db), user: User = Depends(require(*SINV_EDIT))):
    inv = db.get(SalesInvoice, iid)
    form = await request.form()
    reason = (form.get("reason") or "").strip()
    try:
        if not inv or inv.status != "posted":
            raise S.BusinessError("الفاتورة ملغاة من قبل")
        if not reason:
            raise S.BusinessError("أدخل سبب الإلغاء")
        AC.check_lock(db, inv.date, "إلغاء فاتورة")
    except S.BusinessError as e:
        flash(request, str(e), "err")
        return back(f"/sales-invoices/{iid}")
    inv.status, inv.cancel_reason = "cancelled", reason
    AC.audit(db, user, "delete", "sales_invoice", inv.inv_no, {"السبب": reason, "الإجمالي": inv.gross}, request)
    db.commit()
    flash(request, f"تم إلغاء الفاتورة {inv.inv_no} وعكس قيدها")
    return back(f"/sales-invoices/{iid}")


@app.get("/receivables", response_class=HTMLResponse)
def receivables(request: Request, date_to: str | None = None, q: str = "", db: Session = Depends(get_db),
                user: User = Depends(require(*SINV_VIEW))):
    AC.sync(db)
    t = parse_date(date_to, date.today())
    ag = AC.aging(db, "ar", t)
    bals = AC.party_balances(db, "ar", t)
    rows = sorted(((p, bals.get(p, (0, 0, 0)), ag.get(p)) for p in set(bals) | set(ag)
                   if abs(bals.get(p, (0, 0, 0))[2]) >= 0.01), key=lambda x: -x[1][2])
    if q.strip():
        rows = [r for r in rows if q.strip() in r[0]]
    limits = {c.name: c.credit_limit for c in db.query(Customer) if c.credit_limit}
    recs = (db.query(CustomerReceipt).options(selectinload(CustomerReceipt.customer), selectinload(CustomerReceipt.created_by))
            .order_by(CustomerReceipt.date.desc(), CustomerReceipt.id.desc()).limit(30).all())
    totals = [round(sum((r[2][0][i] if r[2] else 0) for r in rows), 2) for i in range(len(AC.AGING))]
    return render(request, "receivables.html", user, rows=rows, d_to=t, q=q, recs=recs, aging_heads=[h for _, h in AC.AGING],
                  totals=totals, total=sum(r[1][2] for r in rows), limits=limits, today=date.today(),
                  customers=db.query(Customer).filter(Customer.active.is_(True)).order_by(Customer.name).all(),
                  sites=user_sites(db, user), can_collect=user.has("accountant"))


@app.post("/collections/new")
async def collection_new(request: Request, db: Session = Depends(get_db), user: User = Depends(require("accountant"))):
    form = await request.form()
    try:
        d = parse_date(form.get("date"), date.today())
        AC.check_lock(db, d, "تسجيل تحصيل")
        cust = db.get(Customer, int(form.get("customer_id") or 0)) if str(form.get("customer_id") or "").isdigit() else None
        if not cust:
            raise S.BusinessError("اختر العميل")
        amt = parse_float(form.get("amount"))
        if not amt or amt <= 0:
            raise S.BusinessError("أدخل مبلغ التحصيل")
        method = form.get("method") if form.get("method") in PAY_METHODS else "bank"
        rc = CustomerReceipt(rc_no=_next_no(db, CustomerReceipt, CustomerReceipt.rc_no, f"RC-{d.year}-"), date=d, customer_id=cust.id,
                             amount=round(amt, 2), method=method, ref=(form.get("ref") or "").strip() or None,
                             site_id=int(form.get("site_id")) if str(form.get("site_id") or "").isdigit() else None,
                             notes=(form.get("notes") or "").strip() or None, created_by_id=user.id)
        db.add(rc)
        db.flush()
        AC.audit(db, user, "create", "collection", rc.rc_no, {"العميل": cust.name, "المبلغ": rc.amount}, request)
        db.commit()
    except S.BusinessError as e:
        db.rollback()
        flash(request, str(e), "err")
        return back("/receivables")
    flash(request, f"تم تسجيل التحصيل {rc.rc_no} من {cust.name} بمبلغ {S.fmt(rc.amount)}")
    return back(f"/receivables/statement?party={quote_plus(cust.name)}")


@app.post("/collections/{rid}/delete")
def collection_delete(rid: int, request: Request, db: Session = Depends(get_db), user: User = Depends(require("accountant"))):
    rc = db.get(CustomerReceipt, rid)
    if not rc:
        return back("/receivables")
    try:
        AC.check_lock(db, rc.date, "حذف تحصيل")
    except S.BusinessError as e:
        flash(request, str(e), "err")
        return back("/receivables")
    AC.audit(db, user, "delete", "collection", rc.rc_no, {"العميل": rc.customer.name, "المبلغ": rc.amount, "التاريخ": rc.date}, request)
    db.delete(rc)
    db.commit()
    flash(request, f"تم حذف التحصيل {rc.rc_no}")
    return back("/receivables")


@app.get("/receivables/statement", response_class=HTMLResponse)
def receivables_statement(request: Request, party: str = "", date_from: str | None = None, date_to: str | None = None,
                          db: Session = Depends(get_db), user: User = Depends(require(*SINV_VIEW))):
    AC.sync(db)
    f, t = parse_date(date_from), parse_date(date_to, date.today())
    ob, rows = AC.party_statement(db, "ar", party, f, t)
    cust = db.query(Customer).filter(Customer.name == party).first()
    return render(request, "receivables_statement.html", user, party=party, cust=cust, ob=ob, rows=rows, d_from=f, d_to=t,
                  doc_link=AC.doc_link, can_collect=user.has("accountant") and cust is not None, today=date.today(),
                  sites=user_sites(db, user), co=company_info(db))


# ================= الموارد البشرية: الموظفين، الحضور، السلف، مسير الرواتب =================
from calendar import monthrange  # noqa: E402

from .models import PAYROLL_STATUS, Attendance, CustodyRecord as _Custody, Employee, EmployeeAdvance, PayrollLine, PayrollRun  # noqa: E402

T.env.globals.update(PAYROLL_STATUS=PAYROLL_STATUS)
HR_EDIT = ("hr", "accountant")
HR_VIEW = ("hr", "accountant", "manager", "final")
EMP_FIELDS = ["emp_no", "name", "job_title", "id_no", "nationality", "phone", "iban", "notes"]
EMP_MONEY = ["basic", "housing", "transport", "other_allow"]


def _period(v, default=None):
    """«2026-10» أو تاريخ ← أول يوم في الشهر."""
    try:
        y, m = str(v or "")[:7].split("-")
        return date(int(y), int(m), 1)
    except (ValueError, TypeError):
        return default or date.today().replace(day=1)


def _month_end(p):
    return p.replace(day=monthrange(p.year, p.month)[1])


def advance_balances(db, upto_run=None):
    """{رقم الموظف: (إجمالي السلف، المخصوم في المسيرات المرحّلة، المتبقي)}."""
    adv = dict(db.query(EmployeeAdvance.employee_id, func.sum(EmployeeAdvance.amount)).group_by(EmployeeAdvance.employee_id).all())
    q = (db.query(PayrollLine.employee_id, func.sum(PayrollLine.advance_ded)).join(PayrollRun)
         .filter(PayrollRun.status.in_(("posted", "paid"))))
    if upto_run is not None:
        q = q.filter(PayrollRun.id != upto_run)
    ded = dict(q.group_by(PayrollLine.employee_id).all())
    return {e: (adv.get(e) or 0, ded.get(e) or 0, round((adv.get(e) or 0) - (ded.get(e) or 0), 2)) for e in set(adv) | set(ded)}


def build_payroll(db, run):
    """يجهّز سطور المسير من بيانات الموظفين والحضور وأقساط السلف (للمسودة بس). الشهر = 30 يوم."""
    start, end = run.period, _month_end(run.period)
    att = {a.employee_id: a for a in db.query(Attendance).filter(Attendance.period == start)}
    keep = {l.employee_id: l for l in run.lines}
    bals = advance_balances(db, upto_run=run.id)
    inst = dict(db.query(EmployeeAdvance.employee_id, func.sum(EmployeeAdvance.installment)).group_by(EmployeeAdvance.employee_id).all())
    run.lines.clear()
    db.flush()
    emps = (db.query(Employee).filter(or_(Employee.hire_date.is_(None), Employee.hire_date <= end),
                                      or_(Employee.end_date.is_(None), Employee.end_date >= start))
            .order_by(Employee.emp_no).all())
    for e in emps:
        if not e.active and not e.end_date:
            continue
        f, t = max(start, e.hire_date or start), min(end, e.end_date or end)
        days = 30 if (f == start and t == end) else min(30, (t - f).days + 1)
        ratio = days / 30
        a = att.get(e.id)
        absent = min(a.absent_days or 0, days) if a else 0
        ot = (a.overtime_hours or 0) if a else 0
        rem = bals.get(e.id, (0, 0, 0))[2]
        old = keep.get(e.id)
        adv = old.advance_ded if old and old.advance_ded <= rem + 0.004 else min(rem, inst.get(e.id) or 0) if rem > 0 else 0
        run.lines.append(PayrollLine(
            employee_id=e.id, site_id=e.site_id, basic=round((e.basic or 0) * ratio, 2), allowances=round(e.allowances * ratio, 2),
            overtime=round((e.basic or 0) / 30 / 8 * 1.5 * ot, 2), absence_ded=round(e.gross / 30 * absent, 2),
            advance_ded=round(max(adv, 0), 2), other_ded=old.other_ded if old else 0,
            notes=old.notes if old else (("أيام العمل " + S.fmt(days)) if days < 30 else None)))


@app.get("/employees", response_class=HTMLResponse)
def employees(request: Request, q: str = "", site: str = "", state: str = "active", db: Session = Depends(get_db),
              user: User = Depends(require(*HR_VIEW))):
    qry = db.query(Employee).options(selectinload(Employee.site))
    if state == "active":
        qry = qry.filter(Employee.active.is_(True))
    elif state == "ended":
        qry = qry.filter(Employee.active.is_(False))
    if site.isdigit():
        qry = qry.filter(Employee.site_id == int(site))
    if q.strip():
        like = f"%{q.strip()}%"
        qry = qry.filter(or_(Employee.name.ilike(like), Employee.emp_no.ilike(like), Employee.job_title.ilike(like)))
    rows = qry.order_by(Employee.emp_no).all()
    return render(request, "hr_employees.html", user, rows=rows, q=q, site=site, state=state,
                  sites=db.query(Site).filter(Site.active.is_(True)).order_by(Site.name).all(), can_edit=user.has(*HR_EDIT))


@app.post("/employees")
async def employees_post(request: Request, db: Session = Depends(get_db), user: User = Depends(require(*HR_EDIT))):
    form = await request.form()
    eid = form.get("id")
    e = db.get(Employee, int(eid)) if str(eid or "").isdigit() else Employee()
    vals = {k: " ".join((form.get(k) or "").split())[:150] or None for k in EMP_FIELDS if k != "notes"}
    if not vals["emp_no"] or not vals["name"]:
        flash(request, "الرقم الوظيفي والاسم مطلوبين", "err")
        return back("/employees")
    if db.query(Employee).filter(Employee.emp_no == vals["emp_no"], Employee.id != (e.id or 0)).first():
        flash(request, "يوجد موظف بنفس الرقم الوظيفي", "err")
        return back("/employees")
    old = {k: getattr(e, k) for k in EMP_MONEY} if eid else None
    for k, v in vals.items():
        setattr(e, k, v)
    e.notes = (form.get("notes") or "").strip() or None
    for k in EMP_MONEY:
        v = parse_float(form.get(k))
        setattr(e, k, round(v, 2) if v and v > 0 else 0.0)
    e.site_id = int(form.get("site_id")) if str(form.get("site_id") or "").isdigit() else None
    e.hire_date = parse_date(form.get("hire_date"))
    e.end_date = parse_date(form.get("end_date"))
    e.active = e.end_date is None or e.end_date >= date.today()
    db.add(e)
    db.flush()
    AC.audit(db, user, "edit" if eid else "create", "employee", e.emp_no,
             {"الاسم": e.name, "الراتب": e.gross, **({"الراتب السابق": sum(v or 0 for v in old.values())} if old else {})}, request)
    db.commit()
    flash(request, f"تم حفظ بيانات الموظف {e.name}")
    return back(f"/employees/{e.id}")


@app.get("/employees/{eid}", response_class=HTMLResponse)
def employee_detail(eid: int, request: Request, db: Session = Depends(get_db), user: User = Depends(require(*HR_VIEW))):
    e = db.get(Employee, eid)
    if not e:
        return back("/employees")
    custody = (db.query(_Custody).filter(_Custody.employee_no == e.emp_no).order_by(_Custody.returned_at.isnot(None), _Custody.issued_at.desc()).all())
    advs = db.query(EmployeeAdvance).filter_by(employee_id=e.id).order_by(EmployeeAdvance.date.desc()).all()
    pays = (db.query(PayrollLine).join(PayrollRun).options(selectinload(PayrollLine.run)).filter(PayrollLine.employee_id == e.id)
            .order_by(PayrollRun.period.desc()).limit(24).all())
    return render(request, "hr_employee.html", user, e=e, custody=custody, advs=advs, pays=pays,
                  bal=advance_balances(db).get(e.id, (0, 0, 0)), can_edit=user.has(*HR_EDIT),
                  sites=db.query(Site).filter(Site.active.is_(True)).order_by(Site.name).all())


@app.get("/attendance", response_class=HTMLResponse)
def attendance(request: Request, period: str = "", site: str = "", db: Session = Depends(get_db), user: User = Depends(require(*HR_VIEW))):
    p = _period(period)
    end = _month_end(p)
    qry = db.query(Employee).filter(or_(Employee.hire_date.is_(None), Employee.hire_date <= end),
                                    or_(Employee.end_date.is_(None), Employee.end_date >= p))
    if site.isdigit():
        qry = qry.filter(Employee.site_id == int(site))
    emps = [e for e in qry.order_by(Employee.emp_no) if e.active or e.end_date]
    att = {a.employee_id: a for a in db.query(Attendance).filter(Attendance.period == p)}
    run = db.query(PayrollRun).filter_by(period=p).first()
    return render(request, "hr_attendance.html", user, emps=emps, att=att, period=p, site=site, run=run,
                  sites=db.query(Site).filter(Site.active.is_(True)).order_by(Site.name).all(),
                  can_edit=user.has(*HR_EDIT) and (not run or run.status == "draft"))


@app.post("/attendance")
async def attendance_post(request: Request, db: Session = Depends(get_db), user: User = Depends(require(*HR_EDIT))):
    form = await request.form()
    p = _period(form.get("period"))
    run = db.query(PayrollRun).filter_by(period=p).first()
    if run and run.status != "draft":
        flash(request, "مسير هذا الشهر مرحّل — ألغِ الترحيل أولاً لتعديل الحضور", "err")
        return back(f"/attendance?period={p:%Y-%m}")
    att = {a.employee_id: a for a in db.query(Attendance).filter(Attendance.period == p)}
    n = 0
    for eid, ab, ot, nt in zip(form.getlist("emp_id"), form.getlist("absent"), form.getlist("ot"), form.getlist("note")):
        if not str(eid).isdigit():
            continue
        ab, ot, nt = max(parse_float(ab) or 0, 0), max(parse_float(ot) or 0, 0), (nt or "").strip()[:300] or None
        a = att.get(int(eid))
        if not a and not (ab or ot or nt):
            continue
        if not a:
            a = Attendance(employee_id=int(eid), period=p)
            db.add(a)
        if (a.absent_days, a.overtime_hours, a.notes) != (ab, ot, nt):
            n += 1
        a.absent_days, a.overtime_hours, a.notes = min(ab, 30), ot, nt
    if n:
        AC.audit(db, user, "edit", "attendance", f"{p:%Y-%m}", {"عدد الموظفين": n}, request)
    db.commit()
    flash(request, f"تم حفظ حضور شهر {p:%Y-%m}")
    return back(f"/attendance?period={p:%Y-%m}" + (f"&site={form.get('site')}" if form.get("site") else ""))


@app.get("/advances", response_class=HTMLResponse)
def advances(request: Request, db: Session = Depends(get_db), user: User = Depends(require(*HR_VIEW))):
    rows = (db.query(EmployeeAdvance).options(selectinload(EmployeeAdvance.employee), selectinload(EmployeeAdvance.created_by))
            .order_by(EmployeeAdvance.date.desc(), EmployeeAdvance.id.desc()).limit(300).all())
    bals = advance_balances(db)
    emps = {e.id: e for e in db.query(Employee)}
    open_ = sorted(((emps[k], v) for k, v in bals.items() if v[2] > 0.004 and k in emps), key=lambda x: -x[1][2])
    return render(request, "hr_advances.html", user, rows=rows, open_=open_, today=date.today(),
                  emps=[e for e in emps.values() if e.active], can_edit=user.has("accountant"))


@app.post("/advances/new")
async def advance_new(request: Request, db: Session = Depends(get_db), user: User = Depends(require("accountant"))):
    form = await request.form()
    try:
        d = parse_date(form.get("date"), date.today())
        AC.check_lock(db, d, "تسجيل سلفة")
        e = db.get(Employee, int(form.get("employee_id") or 0)) if str(form.get("employee_id") or "").isdigit() else None
        if not e or not e.active:
            raise S.BusinessError("اختر الموظف")
        amt = parse_float(form.get("amount"))
        if not amt or amt <= 0:
            raise S.BusinessError("أدخل مبلغ السلفة")
        inst = parse_float(form.get("installment")) or 0
        if inst < 0 or inst > amt:
            raise S.BusinessError("القسط الشهري يجب أن يكون بين صفر ومبلغ السلفة")
        a = EmployeeAdvance(adv_no=_next_no(db, EmployeeAdvance, EmployeeAdvance.adv_no, f"ADV-{d.year}-"), employee_id=e.id, date=d,
                            amount=round(amt, 2), installment=round(inst or amt, 2),
                            method=form.get("method") if form.get("method") in PAY_METHODS else "bank",
                            notes=(form.get("notes") or "").strip() or None, created_by_id=user.id)
        db.add(a)
        db.flush()
        AC.audit(db, user, "create", "advance", a.adv_no, {"الموظف": e.name, "المبلغ": a.amount}, request)
        db.commit()
    except S.BusinessError as ex:
        db.rollback()
        flash(request, str(ex), "err")
        return back("/advances")
    flash(request, f"تم تسجيل السلفة {a.adv_no} للموظف {e.name}")
    return back("/advances")


@app.post("/advances/{aid}/delete")
def advance_delete(aid: int, request: Request, db: Session = Depends(get_db), user: User = Depends(require("accountant"))):
    a = db.get(EmployeeAdvance, aid)
    if not a:
        return back("/advances")
    try:
        AC.check_lock(db, a.date, "حذف سلفة")
        if advance_balances(db).get(a.employee_id, (0, 0, 0))[2] < a.amount - 0.004:
            raise S.BusinessError("لا يمكن حذف السلفة — خُصم منها أقساط في مسير مرحّل")
    except S.BusinessError as ex:
        flash(request, str(ex), "err")
        return back("/advances")
    AC.audit(db, user, "delete", "advance", a.adv_no, {"الموظف": a.employee.name, "المبلغ": a.amount}, request)
    db.delete(a)
    db.commit()
    flash(request, f"تم حذف السلفة {a.adv_no}")
    return back("/advances")


@app.get("/payroll", response_class=HTMLResponse)
def payroll(request: Request, db: Session = Depends(get_db), user: User = Depends(require(*HR_VIEW))):
    runs = db.query(PayrollRun).options(selectinload(PayrollRun.lines)).order_by(PayrollRun.period.desc()).all()
    nxt = (runs[0].period.replace(day=28) + timedelta(days=4)).replace(day=1) if runs else date.today().replace(day=1)
    return render(request, "hr_payroll.html", user, runs=runs, nxt=nxt, can_edit=user.has("accountant"))


@app.post("/payroll/new")
async def payroll_new(request: Request, db: Session = Depends(get_db), user: User = Depends(require("accountant"))):
    form = await request.form()
    p = _period(form.get("period"))
    old = db.query(PayrollRun).filter_by(period=p).first()
    if old:
        return back(f"/payroll/{old.id}")
    run = PayrollRun(period=p, created_by_id=user.id)
    db.add(run)
    db.flush()
    build_payroll(db, run)
    if not run.lines:
        db.rollback()
        flash(request, "لا يوجد موظفين نشطين في هذا الشهر", "err")
        return back("/payroll")
    AC.audit(db, user, "create", "payroll", f"{p:%Y-%m}", {"الموظفين": len(run.lines)}, request)
    db.commit()
    flash(request, f"تم تجهيز مسير شهر {p:%Y-%m} (مسودة) — راجعه ثم رحّله")
    return back(f"/payroll/{run.id}")


def _run(db, rid):
    return (db.query(PayrollRun).options(selectinload(PayrollRun.lines).selectinload(PayrollLine.employee)).filter_by(id=rid).first())


@app.get("/payroll/{rid}", response_class=HTMLResponse)
def payroll_detail(rid: int, request: Request, db: Session = Depends(get_db), user: User = Depends(require(*HR_VIEW))):
    run = _run(db, rid)
    if not run:
        return back("/payroll")
    lines = sorted(run.lines, key=lambda l: ((l.employee.site.name if l.employee.site else ""), l.employee.emp_no))
    return render(request, "hr_payroll_run.html", user, run=run, lines=lines, today=date.today(), month_end=_month_end(run.period),
                  bals=advance_balances(db, upto_run=run.id), can_edit=user.has("accountant"))


@app.post("/payroll/{rid}/{action}")
async def payroll_action(rid: int, action: str, request: Request, db: Session = Depends(get_db), user: User = Depends(require("accountant"))):
    run = _run(db, rid)
    if not run:
        return back("/payroll")
    form = await request.form()
    label = f"{run.period:%Y-%m}"
    try:
        if action in ("save", "rebuild", "delete", "post") and run.status != "draft":
            raise S.BusinessError("المسير مرحّل — ألغِ الترحيل أولاً")
        if action == "save" or action == "post":
            bals = advance_balances(db, upto_run=run.id)
            by_id = {l.id: l for l in run.lines}
            for lid, adv, oth, nt in zip(form.getlist("line_id"), form.getlist("adv"), form.getlist("other"), form.getlist("note")):
                l = by_id.get(int(lid)) if str(lid).isdigit() else None
                if not l:
                    continue
                adv, oth = max(parse_float(adv) or 0, 0), max(parse_float(oth) or 0, 0)
                rem = bals.get(l.employee_id, (0, 0, 0))[2]
                if adv > rem + 0.004:
                    raise S.BusinessError(f"قسط السلفة للموظف {l.employee.name} أكبر من المتبقي عليه ({S.fmt(rem)})")
                l.advance_ded, l.other_ded, l.notes = round(adv, 2), round(oth, 2), (nt or "").strip()[:300] or None
                if l.net < -0.004:
                    raise S.BusinessError(f"صافي راتب {l.employee.name} بالسالب — راجع الخصومات")
        if action == "rebuild":
            build_payroll(db, run)
            msg = "تم إعادة احتساب المسير من بيانات الموظفين والحضور"
        elif action == "save":
            msg = "تم حفظ المسير"
        elif action == "post":
            run.post_date = parse_date(form.get("post_date"), _month_end(run.period))
            AC.check_lock(db, run.post_date, "ترحيل مسير الرواتب")
            run.status = "posted"
            msg = f"تم ترحيل مسير {label} — الرواتب أصبحت مستحقة"
        elif action == "unpost":
            if run.status != "posted":
                raise S.BusinessError("ألغِ تسجيل الصرف أولاً" if run.status == "paid" else "المسير غير مرحّل")
            AC.check_lock(db, run.post_date or run.period, "إلغاء ترحيل المسير")
            run.status, run.post_date = "draft", None
            msg = f"تم إلغاء ترحيل مسير {label}"
        elif action == "pay":
            if run.status != "posted":
                raise S.BusinessError("رحّل المسير أولاً")
            d = parse_date(form.get("paid_date"), date.today())
            if d < (run.post_date or run.period):
                raise S.BusinessError("تاريخ الصرف قبل تاريخ الاستحقاق")
            AC.check_lock(db, d, "صرف الرواتب")
            run.status, run.paid_date = "paid", d
            run.paid_method = form.get("method") if form.get("method") in PAY_METHODS else "bank"
            run.paid_ref = (form.get("ref") or "").strip()[:100] or None
            msg = f"تم تسجيل صرف رواتب {label}"
        elif action == "unpay":
            if run.status != "paid":
                raise S.BusinessError("المسير غير مصروف")
            AC.check_lock(db, run.paid_date, "إلغاء صرف الرواتب")
            run.status, run.paid_date, run.paid_method, run.paid_ref = "posted", None, None, None
            msg = f"تم إلغاء تسجيل صرف رواتب {label}"
        elif action == "delete":
            AC.audit(db, user, "delete", "payroll", label, {"الصافي": run.total("net")}, request)
            db.delete(run)
            db.commit()
            flash(request, f"تم حذف مسودة مسير {label}")
            return back("/payroll")
        else:
            return back(f"/payroll/{rid}")
        if action != "save":
            AC.audit(db, user, "edit", "payroll", label, {"الإجراء": msg, "الصافي": run.total("net")}, request)
        db.commit()
    except S.BusinessError as ex:
        db.rollback()
        flash(request, str(ex), "err")
        return back(f"/payroll/{rid}")
    flash(request, msg)
    return back(f"/payroll/{rid}")


@app.get("/payroll/{rid}/slip/{lid}", response_class=HTMLResponse)
def payroll_slip(rid: int, lid: int, request: Request, db: Session = Depends(get_db), user: User = Depends(require(*HR_VIEW))):
    l = db.get(PayrollLine, lid)
    if not l or l.run_id != rid:
        return back(f"/payroll/{rid}")
    att = db.query(Attendance).filter_by(employee_id=l.employee_id, period=l.run.period).first()
    return render(request, "hr_slip.html", user, l=l, run=l.run, att=att, co=company_info(db))


# ================= خانة «اسأل البرنامج» =================
# المستخدم يكتب جملة («كشف حساب مورد كذا شهر 10»، «رصيد بحص 3/4 نجران») والبرنامج يفهمها بقواعد ثابتة (app/ask.py)
# ويعرض الرقم نفسه أو يفتح الصفحة المطلوبة. كل نتيجة بنفس صلاحيات صفحتها الأصلية ومواقع المستخدم — ومفيش أي خدمة خارجية.
from urllib.parse import urlencode  # noqa: E402

from . import ask as ASK  # noqa: E402

SUP_VIEW = ("storekeeper", "engineer", "manager", "final", "admin")   # نفس صلاحية صفحة الموردين
ASK_KIND = {"supplier": "مورد", "customer": "عميل", "item": "صنف", "unit": "وحدة", "page": "صفحة", "action": "إجراء"}


def _ask_url(path, **params):
    p = {k: v for k, v in params.items() if v not in (None, "")}
    return path + ("?" + urlencode(p) if p else "")


def _ask_can_page(db, user, roles):
    if roles is None:
        return True
    if roles == "approver":
        return db.query(ApprovalRoute.id).filter(ApprovalRoute.user_id == user.id).first() is not None
    return user.has(*roles)


def _ask_suppliers(db, user):
    """الموردين اللي المستخدم يقدر يشوفهم: {المفتاح الموحّد: (الاسم، نص المطابقة)} — القائمة + موردي فواتير مواقعه."""
    ids = [s.id for s in user_sites(db, user)]
    names = dict.fromkeys(supplier_names(db), 0)
    for nm, n in (db.query(Receipt.supplier, func.count(Receipt.id))
                  .filter(Receipt.site_id.in_(ids), Receipt.supplier.isnot(None), ~Receipt.supplier.like("تحويل%"))
                  .group_by(Receipt.supplier)):
        names[nm] = names.get(nm, 0) + n
    groups = {}
    for nm, n in names.items():
        key, region, clean = _sup_key(nm)
        if key:
            g = groups.setdefault(key, {"names": {}, "regions": set()})
            g["names"][clean] = g["names"].get(clean, 0) + n + 1
            if region:
                g["regions"].add(region)
    return {k: (max(g["names"].items(), key=lambda x: (x[1], len(x[0])))[0],
                " ".join([*g["names"], *g["regions"]])) for k, g in groups.items()}


def _ask_supplier_card(db, user, key, name, a, site):
    """الرقم نفسه للمورد: فواتيره في الفترة (من الوارد) + الرصيد المستحق (من الحسابات) — كلٌّ حسب صلاحيته."""
    f, t = a.d_from, a.d_to
    kpis, head, rows, links, note = [], [], [], [], ""
    if user.has(*SUP_VIEW):
        _, _, recs = _supplier_receipts(db, user, site.id if site else None, f, t)
        mine = [r for r in recs if _sup_key(r.supplier)[0] == key]
        if mine:   # سطور الفواتير في استعلام واحد بدل استعلام لكل فاتورة
            db.query(Receipt).options(selectinload(Receipt.lines)).filter(Receipt.id.in_([r.id for r in mine])).all()
        kpis += [(str(len(mine)), "عدد الفواتير"), (S.fmt(sum(r.net for r in mine)), "قبل الضريبة"),
                 (S.fmt(sum(r.vat for r in mine)), "الضريبة 15%"), (S.fmt(sum(r.gross for r in mine)), "الإجمالي شامل الضريبة")]
        head = [("التاريخ", False), ("رقم الفاتورة", False), ("الموقع", False), ("شامل الضريبة", True)]
        rows = [[str(r.date), (r.invoice_no or "—", f"/receipts/{r.id}"), r.site.name, S.fmt(r.gross)] for r in reversed(mine[-8:])]
        if len(mine) > 8:
            note = f"آخر 8 فواتير من {len(mine)}"
        links.append(("كشف فواتير المورد كامل", _ask_url("/suppliers/statement", k=key, site=site.id if site else None, **{"from": f, "to": t})))
    if user.has(*PAY_VIEW):
        AC.sync(db)
        upto = t or date.today()
        parties = [p for p in AC.supplier_balances(db, upto) if _sup_key(p)[0] == key]
        lines = []
        ob = 0.0
        for p in parties:
            o, rs = AC.supplier_statement(db, p, f, upto)
            ob += o
            lines += [l for l, _ in rs]
        paid, billed = sum(l.debit or 0 for l in lines), sum(l.credit or 0 for l in lines)
        if not user.has(*SUP_VIEW):
            kpis += [(S.fmt(billed), "فواتير الفترة")]
            head = [("التاريخ", False), ("البيان", False), ("فواتير", True), ("سداد", True)]
            lines.sort(key=lambda l: (l.entry.date, l.entry.id))
            rows = [[str(l.entry.date), l.entry.memo or "", S.fmt(l.credit) if l.credit else "", S.fmt(l.debit) if l.debit else ""]
                    for l in reversed(lines[-8:])]
        kpis += [(S.fmt(paid), "المسدَّد في الفترة"), (S.fmt(ob + billed - paid), f"الرصيد المستحق حتى {upto}")]
        for p in parties[:3]:
            links.append((f"كشف الحساب (فواتير وسداد){' — ' + p if len(parties) > 1 else ''}",
                          _ask_url("/payables/statement", party=p, date_from=f, date_to=t)))
    return dict(title=f"المورد: {name}", kpis=kpis, head=head, rows=rows, links=links, note=note)


def _ask_customer_card(db, user, name, a):
    f, upto = a.d_from, a.d_to or date.today()
    AC.sync(db)
    ob, rs = AC.party_statement(db, "ar", name, f, upto)
    inv, got = sum(l.debit or 0 for l, _ in rs), sum(l.credit or 0 for l, _ in rs)
    kpis = [(S.fmt(inv), "فواتير الفترة"), (S.fmt(got), "تحصيل الفترة"), (S.fmt(rs[-1][1] if rs else ob), f"المستحق على العميل حتى {upto}")]
    rows = [[str(l.entry.date), l.entry.memo or "", S.fmt(l.debit) if l.debit else "", S.fmt(l.credit) if l.credit else "", S.fmt(bal)]
            for l, bal in reversed(rs[-8:])]
    return dict(title=f"العميل: {name}", kpis=kpis, rows=rows, note=f"آخر 8 حركات من {len(rs)}" if len(rs) > 8 else "",
                head=[("التاريخ", False), ("البيان", False), ("فواتير", True), ("تحصيل", True), ("الرصيد", True)],
                links=[("كشف حساب العميل كامل", _ask_url("/receivables/statement", party=name, date_from=f, date_to=a.d_to))])


def _ask_item_card(db, user, item, a, site):
    """رصيد الصنف في مواقع المستخدم (أو الموقع المكتوب) — نفس أرقام كرت الصنف. حركة الفترة تظهر لما يكون موقع واحد."""
    f, t = a.d_from, a.d_to
    sites = [site] if site else user_sites(db, user)

    def table(sid, upto):
        if item.category == "raw":
            return S.raw_stock_table(db, sid, upto=upto).get(item.id)
        return S.stock_table(db, sid, [item.id], upto=upto).get(item.id)

    kpis, rows, links = [], [], []
    if item.category in ("raw", "spare"):
        per = [(s, st) for s in sites for st in [table(s.id, t)] if st]
        total = sum(st["cur"] for _, st in per)
        kpis = [(f"{S.fmt(total)} {item.uom}", f"الرصيد في {t}" if t else "الرصيد الحالي")]
        if len(per) == 1:
            s, st = per[0]
            kpis += [(S.fmt(st["avg"]), "متوسط السعر"), (S.fmt(st["value"]), "قيمة الرصيد"), (S.fmt(st["pending_qty"]), "قيد الاعتماد")]
            if f:   # حركة الفترة = (لحد آخرها) − (لحد قبل أولها)
                b0 = table(s.id, f - timedelta(days=1)) or {}
                inq = sum(st.get(k, 0) - b0.get(k, 0) for k in ("in_qty", "tr_in_qty", "prod_qty"))
                outq = sum(st.get(k, 0) - b0.get(k, 0) for k in ("out_qty", "tr_out_qty"))
                kpis += [(S.fmt(inq), "وارد الفترة"), (S.fmt(outq), "منصرف الفترة")]
        else:
            kpis.append((S.fmt(sum(st["value"] for _, st in per)), "قيمة الرصيد"))
        rows = [[(s.name, _ask_url(f"/stock/{item.id}", site=s.id, date_from=f, date_to=t)), S.fmt(st["cur"]),
                 S.fmt(st["pending_qty"]), S.fmt(st["avg"]), S.fmt(st["value"])] for s, st in per]
        head = [("الموقع", False), ("الرصيد", True), ("قيد الاعتماد", True), ("متوسط السعر", True), ("القيمة", True)]
        one = per[0][0] if len(per) == 1 else (site or (sites[0] if sites else None))
        if one:
            links.append(("كرت الصنف (كل الحركات)", _ask_url(f"/stock/{item.id}", site=one.id, date_from=f, date_to=t)))
            if user.has("requester", "storekeeper") and item.active:
                links.append(("طلب صرف جديد", _ask_url(f"/requests/new/{'raw' if item.category == 'raw' else 'spare'}", site=one.id)))
        note = "" if per else "لا يوجد رصيد ولا حركة للصنف في المواقع المتاحة لك"
    else:   # الأصول وأدوات السلامة ليها مخزن العهد
        head, note = [], "الصنف ده من الأصول / أدوات السلامة — رصيده في مخزن العهد"
        links.append(("مخزن الأصول وأدوات السلامة", _ask_url("/custody/stock", site=site.id if site else None)))
    return dict(title=f"الصنف: {item.code} — {item.name}", kpis=kpis, head=head, rows=rows, links=links, note=note)


def _ask_examples(db, user):
    """أمثلة حقيقية من بيانات المستخدم نفسه (موقعه ومورد وصنف عنده)."""
    sites = user_sites(db, user)
    site = sites[0].name if sites else ""
    ex = []
    sup = _ask_suppliers(db, user) if (user.has(*SUP_VIEW) or user.has(*PAY_VIEW)) else {}
    if sup:
        ex.append(f"كشف حساب مورد {next(iter(sup.values()))[0]} الشهر اللي فات")
    it = db.query(Item).filter(Item.active.is_(True), Item.category == "raw").order_by(Item.code).first()
    if it:
        ex.append(f"رصيد {it.name} {site}".strip())
    sp = db.query(Item).filter(Item.active.is_(True), Item.category == "spare").order_by(Item.code).first()
    if sp:
        ex.append(f"حركة صنف {sp.name} من 1/1 إلى 31/3")
    u = next((u for s in sites for u in s.units if u.active), None)
    if u:
        ex.append(f"كشف حساب {u.name} {site} شهر {date.today().month}")
    if user.has("storekeeper"):
        ex.append(f"استلام مواد خام {site}".strip())
    if user.has("requester", "storekeeper"):
        ex.append("صرف قطع غيار")
    ex += ["الوارد الشهر ده", "الأصناف الراكدة"] if user.has("engineer", "manager", "final", "storekeeper") else ["الوارد الشهر ده"]
    return ex


@app.get("/ask", response_class=HTMLResponse)
def ask_page(request: Request, q: str = "", pick: str = "", db: Session = Depends(get_db), user: User = Depends(current_user)):
    q = " ".join((q or "").split())[:200]
    if not q:
        return render(request, "ask.html", user, q="", examples=_ask_examples(db, user))
    a = ASK.parse(q, date.today())
    sites = user_sites(db, user)
    site, toks = ASK.find_site(a.tokens, [(s, [s.name, s.code]) for s in sites])
    notes = []   # توضيحات للمستخدم: موقع مش من مواقعه، صفحة مالوش صلاحية عليها، اسم مش موجود
    if not site:   # موقع مكتوب بس مش من مواقع المستخدم: نقولّه ونكمّل على مواقعه
        other, rest_toks = ASK.find_site(a.tokens, [(s, [s.name, s.code]) for s in db.query(Site).filter(Site.active.is_(True))])
        if other:
            toks = rest_toks
            notes.append(f"الموقع «{other.name}» غير متاح لك — النتيجة من مواقعك فقط")
    ASK.classify(a, toks)
    f, t = a.d_from, a.d_to
    where = " — ".join(x for x in [site.name if site else "", a.period] if x)

    def page(**ctx):
        return render(request, "ask.html", user, q=q, notes=notes, **ctx)

    def go(label, url):   # فتح الصفحة مباشرة مع سطر يوضح اللي اتفهم
        flash(request, "🔎 " + " — ".join(x for x in [label, where] if x))
        for n in notes:
            flash(request, n, "warn")
        return back(url)

    def answer(kind, obj):
        if kind == "supplier" and (user.has(*SUP_VIEW) or user.has(*PAY_VIEW)):
            sup = _ask_suppliers(db, user)
            if obj in sup:
                return _ask_supplier_card(db, user, obj, sup[obj][0], a, site)
        elif kind == "customer" and user.has(*SINV_VIEW):
            c = db.query(Customer).filter(Customer.name == obj).first()
            if c:
                return _ask_customer_card(db, user, c.name, a)
        elif kind == "item":
            it = db.get(Item, int(obj)) if str(obj).isdigit() else None
            if it:
                return _ask_item_card(db, user, it, a, site)
        return None

    def unit_url(u):
        return _ask_url("/unit-statement", site=u.site_id, unit=u.id, **{"from": f, "to": t})

    # اختيار من قائمة «هل تقصد»
    if pick:
        kind, _, val = pick.partition(":")
        if kind == "unit":
            u = next((u for s in sites for u in s.units if str(u.id) == val), None)
            if u:
                return go(f"كشف حساب الوحدة — {u.name}" + ("" if site else f" — {u.site.name}"), unit_url(u))
        card = answer(kind, val)
        if card:
            return page(card=card, where=where or "كل المواقع — كل الفترات")

    hits = []   # (الدرجة، النوع، العنوان، الوصف، الرابط أو None، pick)
    name_q = a.rest
    matched = ASK.match_pages(toks)
    pages = [(n, pg, [x for x in left if x in name_q]) for n, pg, left in matched if _ask_can_page(db, user, pg[4])]
    blocked = [f"ليس لديك صلاحية على «{pg[1]}»" for _, pg, _ in matched if not _ask_can_page(db, user, pg[4])]
    # 1) الإجراءات: استلام جديد / طلب صرف جديد
    new_receipt = "receive" in a.verbs or ("new" in a.verbs and any(pg[0] == "receipts" for _, pg, _ in pages))
    if new_receipt and user.has("storekeeper"):
        kind = a.raw_kind or "spare"
        hits.append((0.97, "action", f"استلام جديد (فاتورة وارد) — {ITEM_CATS[kind]}", site.name if site else "",
                     _ask_url("/receipts/new", site=site.id if site else None, kind=kind), ""))
    elif new_receipt:   # تسجيل الوارد لأمين المستودع — لغيره «استلام مواد خام مكة» = فواتير الوارد
        hits.append((0.95, "page", "الوارد" + (f" — {ITEM_CATS[a.raw_kind]}" if a.raw_kind else ""), where,
                     _ask_url("/receipts", site=site.id if site else None, cat=a.raw_kind, date_from=f, date_to=t), ""))
    can_issue = user.has("requester", "storekeeper")
    if "issue" in a.verbs and not name_q and not a.period and can_issue:
        for k in ([a.raw_kind] if a.raw_kind else ["spare", "raw"]):
            hits.append((0.95, "action", f"طلب صرف جديد — {REQ_TYPES[k].replace('صرف ', '')}", site.name if site else "",
                         _ask_url(f"/requests/new/{k}", site=site.id if site else None), ""))
    elif "issue" in a.verbs and not name_q:   # «صرف قطع غيار شهر 10» = طلبات الصرف في الفترة
        month = f"{f.year}-{f.month:02d}" if f and f.day == 1 and t == ASK._month_end(f.year, f.month) else None
        hits.append((0.9, "page", "طلبات الصرف" + (f" — {REQ_TYPES[a.raw_kind]}" if a.raw_kind else ""), where,
                     _ask_url("/requests", type=a.raw_kind, site=site.id if site else None, month=month), ""))
    acted = bool(hits)

    # 2) الأسماء: مورد / عميل / صنف / وحدة — إلا لو الجملة كلها اسم صفحة («الوارد شهر 10») ومفيش نوع مكتوب
    full_page = bool(pages) and not pages[0][2] and not a.types
    # «كشف حساب خلاطة اسفلت نجران» = وحدة بنوعها، مش صنف ولا مورد (إلا لو السؤال عن رصيد/حركة صنف)
    only_unit = all(x in ASK.UNIT_WORDS for x in name_q) and not a.verbs & {"balance", "moves"}
    want = a.types or ({"unit"} if only_unit else {"supplier", "customer", "item", "unit"})
    typed = 0.05 if a.types else 0.0

    def names(cov):
        """الأسماء القريبة من المكتوب. cov = أقل نسبة من كلمات الجملة لازم تتطابق مع الاسم."""
        out = []
        if "supplier" in want and (user.has(*SUP_VIEW) or user.has(*PAY_VIEW)):
            sup = _ask_suppliers(db, user)
            b = typed + 0.03 * bool(a.verbs & {"statement", "invoices"})
            for sc, key in ASK.rank(name_q, [(k, v[1]) for k, v in sup.items()], min_cov=cov):
                out.append((sc + b, "supplier", sup[key][0], "", None, f"supplier:{key}"))
        if "customer" in want and user.has(*SINV_VIEW):
            for sc, nm in ASK.rank(name_q, [(nm, nm) for (nm,) in db.query(Customer.name)], min_cov=cov):
                out.append((sc + typed, "customer", nm, "", None, f"customer:{nm}"))
        if "unit" in want:
            b = typed + 0.03 * bool(a.verbs & {"statement", "issue"})
            units = [u for s in ([site] if site else sites) for u in s.units if u.active]
            found = ASK.rank(name_q, [(u, f"{u.name} {ASK.UNIT_KIND_TEXT.get(u.kind, '')}") for u in units], min_cov=cov)
            # لو أكتر من وحدة قريبة (اسمين متشابهين في نفس الموقع) عدد طلبات كل واحدة بيوضّح أنهي المستخدمة
            n_req = dict(db.query(Req.unit_id, func.count(Req.id)).filter(Req.unit_id.in_([u.id for _, u in found]))
                         .group_by(Req.unit_id)) if len(found) > 1 else {}
            for sc, u in found:
                sub = u.site.name + (f" — {n_req.get(u.id, 0)} طلب صرف" if n_req else "")
                out.append((sc + b, "unit", u.name, sub, unit_url(u), f"unit:{u.id}"))
        if "item" in want:
            # «كشف حساب» غالبًا مورد/عميل/وحدة مش صنف، و«حركة/رصيد» غالبًا صنف
            b = typed + 0.03 * bool(a.verbs & {"moves", "balance"}) - 0.1 * (bool(a.verbs & {"statement"}) and not a.verbs & {"moves", "balance"})
            qy = db.query(Item.id, Item.code, Item.name, Item.category)
            info = {i: (c, n, cat) for i, c, n, cat in (qy.filter(Item.category == a.raw_kind) if a.raw_kind else qy)}
            best = {}   # بالاسم أو بالكود — الأعلى للصنف
            for sc, iid in (ASK.rank(name_q, [(i, n) for i, (_, n, _) in info.items()], min_cov=cov)
                            + ASK.rank(name_q, [(i, c) for i, (c, _, _) in info.items()], min_cov=0.99)):
                best[iid] = max(sc, best.get(iid, 0))
            for iid, sc in best.items():
                c, n, cat = info[iid]
                out.append((sc + b, "item", f"{c} — {n}", ITEM_CATS.get(cat, ""), None, f"item:{iid}"))
        return out

    loose = False   # نتايج تقريبية (جزء من الكلام بس اتطابق): تتعرض كاختيارات ومفيش فتح مباشر
    if name_q and not acted and not full_page:
        hits += names(0.6)
        if "customer" in a.types and not user.has(*SINV_VIEW):
            blocked.append("ليس لديك صلاحية على حسابات العملاء")
        if not hits and len(name_q) > 1:   # مفيش اسم مطابق: نعرض الأقرب بدل «مافهمتش»
            hits += [(sc * 0.7, *rest) for sc, *rest in names(0.34)]
            loose = bool(hits)
        if not hits and a.types and not blocked:
            notes.append(f"لا يوجد {' / '.join(ASK_KIND[k] for k in sorted(a.types))} بهذا الاسم في المتاح لك — جرّب جزءًا من الاسم")

    # 3) الصفحات («الأصناف الراكدة»، «الوارد شهر 10»، «ميزان المراجعة»…)
    if not acted:
        named = bool(a.types) and any(h[0] >= 0.75 for h in hits)   # «كشف حساب مورد الإنتاج» = مورد اسمه كده، مش صفحة الإنتاج
        for n, pg, left in pages[:4]:
            key, label, url, _, _, site_p, date_p = pg
            params = {site_p: site.id} if (site_p and site) else {}
            if date_p and f:
                params.update({date_p[0]: f, date_p[1]: t})
            hits.append((0.9 if not (left or named) else 0.5, "page", label, where, _ask_url(url, **params), ""))
        if not name_q and not pages:   # «رصيد الموردين»، «كشف حساب عميل» من غير اسم = صفحة القائمة
            sid = site.id if site else None
            if "supplier" in a.types and "balance" in a.verbs and user.has(*PAY_VIEW):
                hits.append((0.9, "page", "أرصدة الموردين", where, _ask_url("/payables", date_to=t), ""))
            elif "supplier" in a.types and user.has(*SUP_VIEW):
                hits.append((0.9, "page", "الموردين", where, _ask_url("/suppliers", site=sid, **{"from": f, "to": t}), ""))
            elif "customer" in a.types and user.has(*SINV_VIEW):
                hits.append((0.9, "page", "أرصدة العملاء", where, _ask_url("/receivables", date_to=t), ""))
            elif "unit" in a.types:
                hits.append((0.9, "page", "كشف حساب الوحدة", where, _ask_url("/unit-statement", site=sid, **{"from": f, "to": t}), ""))
            elif "item" in a.types or "balance" in a.verbs:
                raw = a.raw_kind == "raw"
                hits.append((0.9, "page", "أرصدة المواد الخام" if raw else "أرصدة قطع الغيار", where,
                             _ask_url("/raw-stock" if raw else "/stock", site=sid, date_from=f, date_to=t), ""))

    hits.sort(key=lambda h: -h[0])
    if not hits:   # سبب عدم وجود نتيجة (صلاحية / اسم غير موجود) يظهر هنا بس — مش فوق إجابة صحيحة
        notes += blocked
        return page(miss=not notes, examples=_ask_examples(db, user))
    top, nxt = hits[0], (hits[1][0] if len(hits) > 1 else 0.0)
    # متأكد = نتيجة واضحة ومفيش منافس قريب؛ غير كده نعرض «هل تقصد» بدل ما نخمّن
    sure = not loose and ((top[0] >= 0.75 and (len(hits) == 1 or top[0] - nxt >= 0.1 or (top[0] >= 0.99 > nxt)))
                          or (len(hits) == 1 and top[1] == "page"))
    if sure:
        if top[4]:
            label = f"كشف حساب الوحدة — {top[2]}" + ("" if site else f" — {top[3].split(' — ')[0]}") if top[1] == "unit" else top[2]
            return go(label, top[4])
        card = answer(*top[5].split(":", 1))
        if card:
            return page(card=card, where=where or "كل المواقع — كل الفترات")
    options = [dict(kind=ASK_KIND[h[1]], label=h[2], sub=h[3], url=h[4] or _ask_url("/ask", q=q, pick=h[5])) for h in hits[:6]]
    if loose:
        notes.append("مش متأكد من قصدك — دي أقرب النتايج للي كتبته")
    return page(options=options, where=where)
