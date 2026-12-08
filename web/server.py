import json
import subprocess
from pathlib import Path
from fastapi import FastAPI, HTTPException, Request
from fastapi.responses import HTMLResponse, JSONResponse, StreamingResponse
from fastapi.staticfiles import StaticFiles
from starlette.concurrency import run_in_threadpool
from starlette.exceptions import HTTPException as StarletteHTTPException
from pydantic import BaseModel
from typing import Any, Dict, Optional
import httpx
import sys

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))
from core import security
from core import proxy
from core import auth as auth_core
from core import personas
from core import router as model_router
from core.db import get_db
from core.engine import (
    GenioEngine,
    AGENTS_REGISTRY,
    HISTORY_PATH,
    BASE_DIR,
    reset_workspace,
    workspace_override,
)
from web.routers import auth as auth_api
from web.routers import persona as persona_api
from web.routers import i18n as i18n_api
from web.routers import orgs as orgs_api
from web.routers import rag as rag_api
from web.routers import skillpacks as skillpacks_api
from web.routers import studio as studio_api
from web.routers import tools as tools_api

app = FastAPI(title="Genio OS v5.0 Singularity — Self-Evolving AI Studio")
engine = GenioEngine()
# متاح لـ core/proxy.py باش يعرف واش الـ peer موثوق (trusted_networks + CF headers)
app.state.engine = engine
def _log_trust_posture(target):
    """إقلاع: CIDR مكسور + وضع الثقة في السجل — مرّة وحدة لكل إعداد.

    دالة مسمّاة (ماشي سطرين في الـ import) باش تستدعيها الاختبارات بـ caplog
    و تثبّت نفس المسار اللي يمشي وقت الإقلاع الحقيقي. ترجّع ملخّص وضع الثقة
    (`header_only_networks` / `audience_unchecked` / `config_errors`).
    """
    # غلطة CIDR في config.json تولّي 403 صامت: نكتبوها في السجل وقت الإقلاع
    security.warn_invalid_networks(target)
    # header_only ولا إعداد تحقّق ناقص: لازم يبان في السجل، ماشي يعدّي بالسكات
    return security.warn_trust_mode(target)


_log_trust_posture(engine)

# Rattrapage au démarrage : les comptes déjà en base dont l'adresse figure dans
# GENIO_OWNER_EMAILS passent owner + admin, même s'ils ne se sont pas encore
# reconnectés. La liste vient de l'environnement (voir
# deployment/genio.env.template), pas d'une liste figée en SQL.
with get_db() as _conn:
    auth_core.backfill_platform_owners(_conn)

# أصول الواجهة (CSS/JS) — بلا أسرار، ماشي تحت /api
app.mount(
    "/static",
    StaticFiles(directory=str(Path(__file__).resolve().parent / "static")),
    name="static",
)

# المرحلة 1: auth / me / profile / admin
app.include_router(auth_api.router)
# المرحلة 2: onboarding / personas / mode
app.include_router(persona_api.router)
# المرحلة 3: tools / approvals / audit
app.include_router(tools_api.router)
# المرحلة 4: RAG + model router
app.include_router(rag_api.router)
# المرحلة 5: i18n / RTL
app.include_router(i18n_api.router)
# المرحلة 6: orgs / rapports / audit export
app.include_router(orgs_api.router)
# Sprint 1 (v2): Vibe Studio
app.include_router(studio_api.router)
# Sprint 2 (v2): skill packs + eval gate
app.include_router(skillpacks_api.router)


@app.exception_handler(StarletteHTTPException)
async def http_error_handler(request: Request, exc: StarletteHTTPException):
    """عقد واحد للأخطاء: {"ok": false, "error": ...} — الواجهة تعتمد عليه."""
    return JSONResponse(
        {"ok": False, "error": str(exc.detail)},
        status_code=exc.status_code,
        headers=getattr(exc, "headers", None),
    )


def _feature_gate(enabled: bool, feature: str, setting: str, env_var: str):
    """403 response when a dangerous capability was not explicitly enabled."""
    if enabled:
        return None
    return JSONResponse(
        {
            "ok": False,
            "error": f"{feature} is disabled. Set {setting} in config.json or {env_var}=1 to enable it.",
        },
        status_code=403,
    )


def _authorize(request: Request):
    """البوّابة + الجلسة في خيط عمل، ماشي في الـ event loop.

    `check_api_access` تنجّم تكلّم JWKS متاع Cloudflare (شبكة، 4 ثواني)، و
    `current_user`/`enforce` يقراو SQLite. كل هذا كان يوقّف الطلبات الأخرى.
    """
    security.check_api_access(request, engine)
    user = auth_api.current_user(request)
    auth_api.enforce(request, user)
    return user


@app.middleware("http")
async def api_security_guard(request: Request, call_next):
    """المرحلة 0 + 1: [محلي/token] ثم [جلسة + CSRF] ثم [workspace معزول]."""
    if not request.url.path.startswith("/api"):
        return await call_next(request)
    # التشخيص لازم يوصل حتى ل peer مبلوكّي، وإلا ما نجمّوش نعرفو علاش تبلوكّا
    if request.url.path == "/api/diag":
        return await call_next(request)
    try:
        user = await run_in_threadpool(_authorize, request)
    except HTTPException as exc:
        return JSONResponse(
            {"ok": False, "error": exc.detail}, status_code=exc.status_code
        )

    token = None
    if user:
        workspace = auth_core.user_workspace(engine.base_workspace, user)
        workspace.mkdir(parents=True, exist_ok=True)
        token = workspace_override(workspace)
    try:
        return await call_next(request)
    finally:
        if token is not None:
            reset_workspace(token)


@app.get("/api/diag")
def diag(request: Request):
    """علاش الـ peer متاعك عدّى ولا تبلوكّا — بلا ما تقرا الـ logs.

    النتيجة: `peer` (عنوان الـ TCP peer)، `rule` (loopback /
    trusted_proxies / trusted_networks+cloudflare / blocked)، `client_ip`
    اللي تتشدّ من الهيدرات، `is_https`، `cf_jwt` (valid / expired /
    bad_signature / missing / header_only …)، و `gate` (trust / token / blocked)
    = الحكم الفعلي متاع البوّابة: trust و token يعدّيو، blocked يتمنّع.
    و `trust_mode` (jwt / config_invalid / header_only / inert) و
    `audience_unchecked` / `header_only_networks` / `config_errors` /
    `trust_warnings` = وضع الثقة (نفس حساب `security.warn_trust_mode`) باش
    المنقوص يبان بلا ما تقرا الـ journal.
    مستثنى من بوّابة `/api` عن قصد: طلب مبلوكّي لازم يشوف السبب. قائمة الشبكات
    ما تتعرضش إلا ل peer موثوق. الدالة sync: FastAPI يشغّلها في خيط عمل، فالتحقّق
    من الـ JWT ما يعلّقش الـ event loop.
    """
    rule = security.trust_reason(request, engine)
    trusted = rule != "blocked"
    gate = security.access_gate(request, engine)
    cf_access = security.cloudflare_access(engine)
    cf_verdict = security.cloudflare_verdict(request, engine)
    trust_mode = security.trust_mode_summary(engine)
    body = {
        "ok": True,
        "trusted": trusted,
        # نفس حكم البوّابة: "blocked" = /api يرجّع 401/403، غير هكّا يعدّي
        "gate": gate,
        "allowed": gate != "blocked",
        "rule": rule,
        "peer": security.peer_host(request),
        "client_ip": proxy.client_ip(request),
        "is_https": proxy.is_https(request),
        # valid / header_only / missing / expired / bad_signature / bad_audience / ...
        "cf_jwt": cf_verdict,
        "cf_access_configured": bool(cf_access["team_domain"]),
        # الوضع المنظّم: jwt / config_invalid / header_only / inert
        "trust_mode": trust_mode["mode"],
        # توقيع يتفحّص أما aud فارغة: أي تطبيق على نفس الـ team يعدّي
        "audience_unchecked": trust_mode["audience_unchecked"],
        # أسباب رفض إعداد التحقّق (team_domain/audience/jwks_url): في الـ diag
        # باش peer مبلوكّي يعرف علاش و كيفاش يصلّح — نفس النصّ متاع السجل و 403
        "config_errors": trust_mode["config_errors"],
        "cloudflare_evidence": cf_verdict == ("valid" if cf_access["team_domain"] else "header_only"),
        "cf_connecting_ip": request.headers.get("cf-connecting-ip") or None,
        "x_forwarded_for": request.headers.get("x-forwarded-for") or None,
    }
    if trusted:
        body["trusted_proxies"] = security.trusted_proxies(engine)
        body["trusted_networks"] = security.trusted_networks(engine)
        # مدخلات غالطة في الكونفيغ ({} = نظيف)، باش CIDR مكسور ما يبقاش 403 بلا سبب
        body["invalid_networks"] = security.invalid_networks(engine)
        # قائمة CIDR: نفس الحساسية متاع trusted_networks ⇒ غير لـ peer موثوق
        body["header_only_networks"] = trust_mode["header_only_networks"]
        # نفس التحذيرات اللي في السجل وقت الإقلاع ({code, level, message, networks})
        body["trust_warnings"] = trust_mode["warnings"]
        body["cf_access"] = {
            "team_domain": cf_access["team_domain"] or None,
            "audience": cf_access["audience"],
            "jwks_url": cf_access["jwks_url"] or None,
        }
    return body


class TaskRequest(BaseModel):
    agent_id: str = "Genio-Rayes"
    prompt: str
    model: Optional[str] = None


class PlaybookAddRequest(BaseModel):
    title: str
    pattern: str
    agent: str = "Azmi (Manual Rule)"


class ErrorResolutionAddRequest(BaseModel):
    error_signature: str
    target: str
    resolution: str


class ConfigUpdateRequest(BaseModel):
    ollama_host: str
    primary_model: str
    temperature: float = 0.2
    num_ctx: int = 8192


class FileReadRequest(BaseModel):
    path: str


class FileWriteRequest(BaseModel):
    path: str
    content: str


class FileDeleteRequest(BaseModel):
    path: str


class ShellCmdRequest(BaseModel):
    cmd: str


class RagDocRequest(BaseModel):
    filename: str
    content: str


class ModelPullRequest(BaseModel):
    model_name: str


@app.get("/api/status")
async def get_status():
    telemetry = engine.get_system_telemetry()
    ollama = await engine.check_ollama_status()
    files = engine.list_workspace_files()
    rag_docs = engine.list_rag_docs()
    return {
        "telemetry": telemetry,
        "ollama": ollama,
        "agents": AGENTS_REGISTRY,
        "files": files,
        "rag_docs": rag_docs
    }


# Mode → router task kind (المرحلة 4)
PERSONA_TASKS = {"dev": "code", "chat": "chat", "enterprise": "chat"}
# حالات الـ router اللي فيها ما نقدروش نولوّدو — نرجعو رسالة واضحة بدل خطأ اتصال
PLAN_BLOCKED = {"offline", "no_models", "unavailable"}


def _shell_policy(persona: Optional[Dict[str, Any]]) -> bool:
    """الـ <run_cmd> في جواب الموديل يتبع نفس سياسة الشخصية، ماشي enable_shell برك."""
    if not persona:
        return True  # bootstrap / سلوك v8 القديم
    return str((persona.get("safety") or {}).get("shell")) == "allow_workspace"


async def _persona_context(request: Request):
    """الأدمغة الزوز في مسار واحد: الشخصية تختار الموديل والنبرة والصلاحيات."""
    user = auth_api.current_user(request)
    if user is None:
        return {}, {}
    with get_db() as conn:
        profile = auth_core.default_profile(conn, int(user["id"]))
    if not int(profile.get("onboarding_done") or 0):
        return {}, {}
    persona = personas.resolve(profile)
    status = await engine.check_ollama_status()
    plan = model_router.plan(
        profile,
        PERSONA_TASKS.get(str(persona.get("mode")), "chat"),
        available=status.get("models") or [],
        ollama_online=bool(status.get("online")),
    )
    return persona, plan


# SSE عبر Cloudflare/nginx: بلا buffering و بلا cache، وإلا الـ streaming يبان واقف
SSE_HEADERS = {
    "Cache-Control": "no-cache, no-transform",
    "X-Accel-Buffering": "no",
    "Connection": "keep-alive",
}


@app.post("/api/task/stream")
async def stream_task(req: TaskRequest, request: Request):
    persona, plan = await _persona_context(request)
    if plan.get("status") in PLAN_BLOCKED and not req.model:
        message = plan.get("message") or "الموديل ماشي متاح توّا."

        async def _blocked():
            yield "data: " + json.dumps(
                {"event": "error", "agent": req.agent_id, "error": message}, ensure_ascii=False
            ) + "\n\n"

        return StreamingResponse(_blocked(), media_type="text/event-stream", headers=SSE_HEADERS)
    return StreamingResponse(
        engine.stream_task_events(
            req.agent_id,
            req.prompt,
            req.model,
            persona=persona,
            model_plan=plan,
            allow_shell=_shell_policy(persona),
        ),
        media_type="text/event-stream",
        headers=SSE_HEADERS,
    )


@app.post("/api/task")
async def run_task(req: TaskRequest, request: Request):
    persona, plan = await _persona_context(request)
    if plan.get("status") in PLAN_BLOCKED and not req.model:
        return {"ok": False, "agent": req.agent_id, "error": plan.get("message") or "الموديل ماشي متاح توّا."}
    return await engine.dispatch_task(
        req.agent_id,
        req.prompt,
        req.model,
        persona=persona,
        model_plan=plan,
        allow_shell=_shell_policy(persona),
    )


@app.get("/api/memory")
async def get_memory():
    return {
        "stats": engine.get_memory_stats(),
        "playbooks": engine.load_playbooks(),
        "error_resolutions": engine.load_error_resolutions(),
        "ledger": engine.get_recent_ledger(50)
    }


@app.post("/api/memory/playbook")
async def add_playbook(req: PlaybookAddRequest):
    pb = engine.add_playbook(req.title, req.pattern, req.agent)
    return {"ok": True, "playbook": pb}


@app.post("/api/memory/resolution")
async def add_resolution(req: ErrorResolutionAddRequest):
    engine.record_error_resolution(req.error_signature, req.target, req.resolution, fixed_by="Azmi (Human Expert)")
    engine.add_playbook(f"Fix: {req.target}", f"When encountering `{req.error_signature}`, apply: {req.resolution}", agent="Azmi (Human Expert)")
    return {"ok": True}


@app.post("/api/file/read")
async def read_file(req: FileReadRequest):
    target = (engine.workspace / req.path).resolve()
    if not str(target).startswith(str(engine.workspace.resolve())) or not target.is_file():
        return JSONResponse({"ok": False, "error": "File not found"}, status_code=404)
    return {"ok": True, "path": req.path, "content": target.read_text(encoding="utf-8", errors="replace")}


@app.post("/api/file/save")
async def save_file(req: FileWriteRequest):
    rel = req.path.strip().lstrip("/")
    target = (engine.workspace / rel).resolve()
    if not str(target).startswith(str(engine.workspace.resolve())):
        return JSONResponse({"ok": False, "error": "Invalid path"}, status_code=400)
    target.parent.mkdir(parents=True, exist_ok=True)
    target.write_text(req.content, encoding="utf-8")
    # Record human edit in experience ledger so agents learn from user edits
    engine.log_experience_jsonl({
        "agent": "Azmi (Human Edit)",
        "action": "manual_file_save",
        "path": rel,
        "bytes": len(req.content),
        "status": "success"
    })
    return {"ok": True, "path": rel, "bytes": len(req.content)}


@app.post("/api/file/delete")
async def delete_file(req: FileDeleteRequest):
    rel = req.path.strip().lstrip("/")
    target = (engine.workspace / rel).resolve()
    if str(target).startswith(str(engine.workspace.resolve())) and target.is_file():
        target.unlink()
        return {"ok": True}
    return JSONResponse({"ok": False, "error": "Cannot delete"}, status_code=400)


@app.post("/api/shell")
async def run_shell(req: ShellCmdRequest, request: Request):
    # RCE: مقفول افتراضيًا (env/config)، و كي يتفتح يبقى للمالك/المدير برك
    gate = _feature_gate(
        security.shell_enabled(engine), "shell", "security.enable_shell", "GENIO_ENABLE_SHELL"
    )
    if gate:
        return gate
    user = auth_api.current_user(request)
    if not auth_core.has_role(user, "admin"):
        return JSONResponse(
            {
                "ok": False,
                "error": (
                    "shell is admin only: sign in with an owner/admin account "
                    "(bootstrap the first account if none exists)."
                ),
            },
            status_code=403,
        )
    res = engine.run_workspace_command(req.cmd, timeout=90)
    engine.log_experience_jsonl({
        "agent": "Web-Terminal",
        "cmd": req.cmd,
        "returncode": res["returncode"],
        "status": res["status"]
    })
    return {"ok": True, **res}


@app.post("/api/rag/add")
async def add_rag_doc(req: RagDocRequest):
    safe_name = Path(req.filename.strip()).name
    if not safe_name:
        return JSONResponse({"ok": False, "error": "Invalid filename"}, status_code=400)
    target = engine.rag_dir / safe_name
    target.write_text(req.content, encoding="utf-8")
    return {"ok": True, "name": safe_name}


@app.post("/api/config")
async def update_config(req: ConfigUpdateRequest):
    engine.save_config({
        "ollama_host": req.ollama_host.strip(),
        "primary_model": req.primary_model.strip(),
        "temperature": req.temperature,
        "num_ctx": req.num_ctx
    })
    return {"ok": True, "config": engine.config}


@app.post("/api/models/pull")
async def pull_model(req: ModelPullRequest):
    url = f"{engine.config['ollama_host'].rstrip('/')}/api/pull"
    try:
        async with httpx.AsyncClient(timeout=600.0) as client:
            r = await client.post(url, json={"name": req.model_name.strip(), "stream": False})
            return {"ok": r.status_code == 200, "response": r.text[:500]}
    except Exception as e:
        return {"ok": False, "error": str(e)}


@app.get("/api/update/check")
async def check_update():
    return engine.check_git_updates()


@app.post("/api/update/apply")
async def apply_update():
    gate = _feature_gate(
        security.update_enabled(engine), "update/apply", "security.enable_update", "GENIO_ENABLE_UPDATE"
    )
    if gate:
        return gate
    try:
        out = subprocess.check_output(["git", "pull", "origin", "main"], cwd=str(BASE_DIR), text=True, stderr=subprocess.STDOUT)
        return {"ok": True, "output": out}
    except Exception as e:
        return {"ok": False, "error": str(e)}


@app.get("/", response_class=HTMLResponse)
async def index():
    html_path = Path(__file__).resolve().parent / "static" / "index.html"
    return html_path.read_text(encoding="utf-8")


import io
import zipfile
import mimetypes
from fastapi.responses import StreamingResponse, FileResponse

@app.get("/api/file/raw")
async def get_raw_file(path: str, download: bool = False):
    target = (engine.workspace / path).resolve()
    if not str(target).startswith(str(engine.workspace.resolve())) or not target.is_file():
        return JSONResponse({"ok": False, "error": "File not found"}, status_code=404)
    mime, _ = mimetypes.guess_type(str(target))
    headers = {}
    if download:
        headers["Content-Disposition"] = f'attachment; filename="{target.name}"'
    return FileResponse(str(target), media_type=mime or "application/octet-stream", headers=headers)

@app.get("/api/workspace/zip")
async def export_workspace_zip(folder: str = ""):
    target_dir = (engine.workspace / folder).resolve()
    if not str(target_dir).startswith(str(engine.workspace.resolve())) or not target_dir.exists():
        target_dir = engine.workspace.resolve()
    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w", zipfile.ZIP_DEFLATED) as zf:
        if target_dir.is_file():
            zf.write(target_dir, target_dir.name)
        else:
            for p in target_dir.rglob("*"):
                if p.is_file():
                    zf.write(p, p.relative_to(target_dir))
    buf.seek(0)
    zip_name = f"{target_dir.name or 'workspace'}_project.zip"
    return StreamingResponse(
        buf,
        media_type="application/zip",
        headers={"Content-Disposition": f'attachment; filename="{zip_name}"'}
    )


if __name__ == "__main__":
    import uvicorn

    uvicorn.run(app, host=security.bind_host(engine), port=int(engine.config.get("port", 8099)))
