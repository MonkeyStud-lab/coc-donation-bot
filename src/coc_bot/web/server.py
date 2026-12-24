"""Single-worker API. Device operations are serialized by ControlService."""
from contextlib import asynccontextmanager
from pathlib import Path
import asyncio
import json
import secrets
import hashlib
import threading
import time
from fastapi import FastAPI, Request, HTTPException, WebSocket, WebSocketDisconnect
from fastapi.responses import Response, FileResponse
from fastapi.staticfiles import StaticFiles
from pydantic import BaseModel, ConfigDict, Field, StrictBool, StrictInt
from starlette.middleware.trustedhost import TrustedHostMiddleware
from urllib.parse import urlparse
from typing import Literal
from coc_bot.control.service import ControlService, BusyError
from coc_bot.control.settings import settings_snapshot, RevisionConflict
from coc_bot.control.calibration import Captures, checklist
from coc_bot.config import load_config, project_root, profile_root
from coc_bot.web.auth import Authentication


class Payload(BaseModel):
    model_config = ConfigDict(extra="forbid")


class Login(Payload):
    password: str = Field(max_length=256)


class Start(Payload):
    practice: StrictBool = False


class AutomaticDonations(Payload):
    revision: str = Field(min_length=64, max_length=64)
    action: Literal["check", "enable", "manual"] = "check"


class AccountRotation(Payload):
    enabled: StrictBool
    primary_id: str = Field(min_length=32,max_length=32)
    task_driven: StrictBool | None = None
    watch_seconds: StrictInt = 900
    visit_seconds: StrictInt = 180
    interval_seconds: StrictInt = 1800
    attack_target_per_hour: StrictInt | None = None
    finish_after_star: StrictBool | None = None
    daytime_donation_watch: StrictBool | None = None


class UpgradeRequest(Payload):
    kind: Literal['buildings','research','pets']
    token: str | None = Field(default=None,max_length=64)


class Settings(Payload):
    revision: str
    values: dict


class AttackPreview(Payload):
    observation_id: str = Field(max_length=32)
    revision: str = Field(max_length=64)
    plan: dict
    corners: list[list[float]] = Field(min_length=4,max_length=4)
    save_routine: StrictBool = False


class AttackExecution(Payload):
    observation_id: str = Field(max_length=32)
    revision: str = Field(max_length=64)


class Selection(Payload):
    capture: str
    part: str
    selection: list = Field(max_length=500)
    revision: str
    cols: StrictInt = 7
    rows: StrictInt = 1
    jitter: StrictInt = 6


class Rename(Payload):
    name: str = Field(max_length=80)


class AccountAction(Payload):
    action: Literal['register', 'add', 'verify', 'switch']
    nickname: str = Field(default='', max_length=60)
    roles: list[Literal['donating', 'farming', 'upgrading', 'builder_base']] = Field(default_factory=list, max_length=4)
    target: str | None = Field(default=None, max_length=32)


class AccountEdit(Payload):
    nickname: str = Field(min_length=1, max_length=60)
    roles: list[Literal['donating', 'farming', 'upgrading', 'builder_base']] = Field(max_length=4)


class ArmyReview(Payload):
    revision: str = Field(max_length=64)
    corrections: list[dict] = Field(max_length=50)


class PopupLabel(Payload):
    decision: Literal['close', 'unsafe']
    x: StrictInt | None = None
    y: StrictInt | None = None
    revision: StrictInt = Field(ge=0)


def create_app(service=None, auth_path=None, origins=None, secure_cookie=False,
               scope=None, shared_auth=None, enable_simulation=True, password_required=False,
               shared_live_lock=None):
    service = service or ControlService()
    from coc_bot.accounts.service import Accounts
    accounts = service.accounts = Accounts(service, scope or project_root())
    auth = shared_auth or Authentication(auth_path or project_root() / "data/web-auth.json",
                                         password_required=password_required)
    if auth.password_required and not auth.path.is_file():
        raise RuntimeError("Set a browser password first: python -m coc_bot.web --set-password")
    allowed_origins = set(origins or ["http://127.0.0.1:8765", "http://localhost:8765"])
    captures = Captures()
    simulation = None
    simulation_temp = None
    live_lock = shared_live_lock if shared_live_lock is not None else asyncio.Lock()

    @asynccontextmanager
    async def lifespan(app):
        from loguru import logger
        sink = logger.add(lambda message: service.events.append(
            message.record["level"].name, message.record["message"]))
        import os
        if os.environ.get("COC_HOST_SOCKET") and scope is None:
            from coc_bot.control.platform import Platform
            from coc_bot.control.required_updates import RequiredUpdates
            service.platform = Platform()
            service.required_updates = RequiredUpdates(service)
            from coc_bot.adb.capture_coordinator import set_failure_listener
            set_failure_listener(service.capture_recovery.request)
            service.platform.start()
        try:
            yield
        finally:
            if service.platform is not None:
                from coc_bot.adb.capture_coordinator import set_failure_listener
                set_failure_listener(None)
            logger.remove(sink)
            await asyncio.to_thread(service.close)
            simulation_stopped = True
            if simulation is not None:
                simulation_stopped = await asyncio.to_thread(simulation.close)
            if simulation_temp is not None and simulation_stopped:
                import shutil
                shutil.rmtree(simulation_temp)
            elif simulation_temp is not None:
                logger.warning("First-launch test data retained because a tool is still stopping: {}", simulation_temp)

    app = FastAPI(lifespan=lifespan, docs_url=None, redoc_url=None, openapi_url=None)
    app.add_middleware(TrustedHostMiddleware, allowed_hosts=[
        urlparse(origin).hostname for origin in allowed_origins])
    app.state.service, app.state.auth, app.state.captures = service, auth, captures

    @app.middleware("http")
    async def guard(request, call_next):
        api_path = request.url.path.removeprefix(request.scope.get("root_path", ""))
        if api_path.startswith("/api/"):
            if request.headers.get("origin") and request.headers["origin"] not in allowed_origins:
                return Response("Origin rejected", status_code=403)
            bootstrap = not auth.password_required and api_path == "/api/session" and request.method == "GET"
            if api_path != "/api/login" and not bootstrap:
                csrf = auth.session(request.cookies.get("coc_session"))
                if not csrf:
                    return Response("Login required", status_code=401)
                if request.method not in ("GET", "HEAD") and not secrets.compare_digest(
                        request.headers.get("x-csrf-token", ""), csrf):
                    return Response("Request token rejected", status_code=403)
            length = request.headers.get("content-length", "0")
            uploads = {"/api/backups/import": 50*1024*1024, "/api/runtime/import-game": 2*1024*1024*1024}
            max_size = uploads.get(api_path, 100000)
            if not length.isdigit() or int(length) > max_size:
                return Response("Request too large", status_code=413)
            if request.method not in ("GET", "HEAD") and api_path not in uploads:
                chunks, size = [], 0
                async for chunk in request.stream():
                    size += len(chunk)
                    if size > max_size:
                        return Response("Request too large", status_code=413)
                    chunks.append(chunk)
                request._body = b"".join(chunks)
        with accounts.store.scope():
            response = await call_next(request)
        response.headers["X-Content-Type-Options"] = "nosniff"
        response.headers["Referrer-Policy"] = "same-origin"
        response.headers["Content-Security-Policy"] = (
            "default-src 'self'; img-src 'self' blob:; media-src 'self' blob:; connect-src 'self'; "
            "style-src 'self' 'unsafe-inline'; script-src 'self'; "
            "frame-ancestors 'none'; base-uri 'self'; form-action 'self'")
        if api_path.startswith("/api/"):
            response.headers["Cache-Control"] = "no-store"
        return response

    @app.exception_handler(ValueError)
    async def invalid(request, exc):
        return Response(str(exc), status_code=409 if isinstance(exc, RevisionConflict) else 400)

    @app.exception_handler(BusyError)
    async def busy(request, exc):
        return Response(str(exc), status_code=409)

    from coc_bot.runtime.device_lease import DeviceBusy
    @app.exception_handler(DeviceBusy)
    async def device_busy(request, exc):
        return Response("Another app is controlling this device. Stop it first.", status_code=409)

    @app.post("/api/login")
    def login(body: Login, request: Request):
        try:
            token, csrf = auth.login(body.password, request.client.host)
        except ValueError as exc:
            raise HTTPException(status_code=401, detail=str(exc)) from exc
        response = Response(json.dumps({"csrf": csrf}), media_type="application/json")
        response.set_cookie("coc_session", token, httponly=True, samesite="strict",
                            secure=secure_cookie, max_age=auth.lifetime)
        return response

    @app.get('/api/accounts')
    def list_accounts():
        return accounts.snapshot()

    @app.put('/api/accounts/rotation')
    def account_rotation(body: AccountRotation):
        return accounts.configure_rotation(**body.model_dump())

    @app.post('/api/accounts/action')
    def account_action(body: AccountAction):
        accounts.action(body.action, body.nickname, body.roles, body.target)
        return service.snapshot()

    @app.put('/api/accounts/{ident}')
    def account_edit(ident: str, body: AccountEdit):
        return accounts.update(ident, body.nickname, body.roles)

    @app.get("/health/worker")
    def worker_health():
        failed = service.operation == 'bot' and service.controller.snapshot().state == 'failed'
        return Response(status_code=503 if failed else 200)

    @app.get("/api/session")
    def session(request: Request):
        csrf = auth.session(request.cookies.get("coc_session"))
        token = None
        if not csrf and not auth.password_required:
            token, csrf = auth.open_session()
        response = Response(json.dumps({"csrf": csrf, "password_required": auth.password_required}),
                            media_type="application/json")
        if token:
            response.set_cookie("coc_session", token, httponly=True, samesite="strict",
                                secure=secure_cookie, max_age=auth.lifetime)
        return response

    @app.post("/api/logout")
    def logout(request: Request):
        auth.logout(request.cookies.get("coc_session"))
        response = Response("{}" ,media_type="application/json")
        response.delete_cookie("coc_session")
        return response

    @app.get("/api/status")
    def status():
        return service.snapshot()

    @app.get("/api/mode")
    def interface_mode():
        return {"first_launch": scope is not None}

    @app.post("/api/start")
    def start(body: Start):
        service.start(body.practice)
        return service.snapshot()

    @app.post("/api/stop")
    def stop():
        service.stop()
        return service.snapshot()

    @app.post("/api/farm")
    def farm():
        return {"message": service.farm()}

    @app.post('/api/upgrades/preview')
    def preview_upgrades(body: UpgradeRequest):
        service.upgrade(body.kind)
        return service.snapshot()

    @app.post('/api/upgrades/start')
    def start_upgrade(body: UpgradeRequest):
        service.upgrade(body.kind,execute=True,token=body.token)
        return service.snapshot()

    @app.post("/api/runtime/retry")
    def retry_runtime():
        if service.platform is None:
            raise HTTPException(404, "Managed runtime is not enabled")
        with service.lock:
            service.idle()
            service.platform.start()
        return service.snapshot()

    @app.post("/api/runtime/import-game")
    async def import_game(request: Request):
        if service.platform is None:
            raise HTTPException(404, "Managed runtime is not enabled")
        import tempfile
        from coc_bot.control.platform import import_apks, APK_LIMIT
        upload_dir = project_root() / "data"
        upload_dir.mkdir(parents=True, exist_ok=True)
        with tempfile.TemporaryFile(dir=upload_dir) as file:
            size = 0
            async for chunk in request.stream():
                size += len(chunk)
                if size > APK_LIMIT:
                    raise HTTPException(413, "APK archive exceeds 2 GB")
                await asyncio.to_thread(file.write, chunk)
            file.seek(0)
            def publish():
                with service.lock:
                    with service.mutation():
                        import_apks(file, project_root() / "data/game-apks")
                    service.platform.start()
            await asyncio.to_thread(publish)
        return service.snapshot()

    @app.post("/api/runtime/update-game")
    def update_game():
        if service.platform is None:
            raise HTTPException(404, "Managed runtime is not enabled")
        with service.lock:
            service.idle()
            service.platform.start(update_game=True)
        return service.snapshot()

    @app.get("/api/settings")
    def settings():
        with service.lock:
            return settings_snapshot()

    @app.put("/api/settings")
    def update(body: Settings):
        return service.apply_settings(body.values, body.revision)

    @app.get("/api/setup")
    def setup():
        with service.lock:
            return checklist()

    @app.post("/api/setup/automatic-donations")
    def automatic_setup(body: AutomaticDonations):
        from coc_bot.control.automatic_donations import run_setup, use_manual_setup
        if body.action == "manual":
            with service.mutation():
                return use_manual_setup(body.revision)
        service.job("automatic_donations", lambda cancel: run_setup(
            service.session(cancel), cancel, body.revision, body.action == "enable"))
        return service.snapshot()

    @app.get("/api/readiness")
    def readiness():
        from coc_bot.calibration.profiles import check_calibration
        config = load_config()
        return {"issues": check_calibration(config), "farm_ready": config.farm_calibrated}

    @app.get("/api/report")
    def report():
        return {"status": service.snapshot(), "setup": checklist(),
                "events": service.events.since()}

    @app.post("/api/profiles")
    def profile(body: Rename):
        from coc_bot.calibration.profiles import save_interface_profile
        with service.mutation():
            saved = save_interface_profile(body.name, load_config())
            return {"id": saved.stamp}

    def capture(cancel, pan=False):
        from coc_bot.runtime.device_lease import DeviceLease
        session = service.session(cancel)
        with DeviceLease(session.config.adb_device):
            frame = session.prepare_farm_program_deploy()["frame"] if pan else session.capture.screenshot()
            with service.lock:
                return captures.add(frame)

    @app.post("/api/capture")
    def capture_now():
        service.job("capture", lambda cancel: capture(cancel))
        return service.snapshot()

    @app.post("/api/capture/pan")
    def pan_capture():
        service.job("capture", lambda cancel: capture(cancel, True))
        return service.snapshot()

    @app.get("/api/captures/{ident}")
    def image(ident: str):
        with service.lock:
            return Response(captures.get(ident)[1], media_type="image/png")

    @app.get("/api/captures/{ident}/suggestions")
    def suggestions(ident: str):
        with service.lock:
            return captures.suggest(ident)

    @app.post("/api/setup")
    def save_part(body: Selection):
        with service.mutation():
            return captures.save(body.capture, body.part, body.selection, body.revision,
                                 body.cols, body.rows, body.jitter)

    @app.post("/api/diagnostics/{action}")
    def diagnostic(action: str):
        service.diagnostic(action)
        return service.snapshot()

    @app.get('/api/attack-observations/{ident}')
    def attack_observation(ident: str):
        from coc_bot.control.attack_observation import read_report
        with service.lock:
            return read_report(load_config().data_dir,ident)

    @app.get('/api/attack-planner')
    def attack_planner_state():
        from coc_bot.control.attack_planner import template_path
        from coc_bot.control.attack_observation import reports_root
        config=load_config();path=template_path(config)
        report=None
        for file in sorted(reports_root(config.data_dir).glob('*/report.json'),key=lambda p:p.stat().st_mtime,reverse=True):
            try:
                candidate=json.loads(file.read_text(encoding='utf-8'))
                if candidate.get('survey') and candidate.get('device')==config.adb_device:
                    report=candidate;break
            except (OSError,ValueError): continue
        return {'report':report,'routine_saved':path.is_file(),'engine':config.farm_engine}

    @app.get('/api/attack-observations/{ident}/default-plan')
    def attack_default_plan(ident: str):
        from coc_bot.control.attack_observation import read_report
        from coc_bot.control.attack_planner import default_plan
        return default_plan(read_report(load_config().data_dir,ident))

    @app.get('/api/attack-planner/routine')
    def attack_saved_routine():
        from coc_bot.control.attack_planner import load_template
        _,plan=load_template(load_config())
        return plan.to_dict()

    @app.post('/api/attack-planner/preview')
    def attack_preview(body: AttackPreview):
        from coc_bot.control.attack_planner import save_preview
        with service.mutation():
            report=save_preview(load_config(),body.observation_id,body.revision,body.plan,body.corners,
                                save_routine=body.save_routine)
            service.result=report
            return report

    @app.post('/api/attack-planner/execute')
    def attack_execute(body: AttackExecution):
        service.execute_attack_preview(body.observation_id,body.revision)
        return service.snapshot()

    @app.post('/api/attack-planner/automatic')
    def attack_automatic():
        service.automatic_attack()
        return service.snapshot()

    @app.get('/api/attack-observations/{ident}/images/{asset}')
    def attack_observation_image(ident: str, asset: str):
        from coc_bot.control.attack_observation import observation_asset
        return FileResponse(observation_asset(load_config().data_dir,ident,asset),media_type='image/png')

    @app.patch('/api/attack-observations/{ident}')
    def attack_observation_review(ident: str, body: ArmyReview):
        from coc_bot.control.attack_observation import review_army
        with service.mutation():
            reviewed=review_army(load_config().data_dir,ident,body.revision,body.corrections)
            if isinstance(service.result,dict) and service.result.get('observation_id')==ident:
                service.result=reviewed
            return reviewed

    def find_backup(ident):
        from coc_bot.control.backups import list_backups
        found = next((b for b in list_backups() if b.stamp == ident), None)
        if found is None or not found.path.resolve().is_relative_to(
                (project_root() / "data/calibration_backups").resolve()):
            raise HTTPException(404, "Backup not found")
        return found

    @app.get("/api/backups")
    def backups():
        from coc_bot.control.backups import list_backups
        return [{"id": b.stamp, "label": b.label} for b in list_backups()]

    @app.post("/api/backups")
    def backup():
        from coc_bot.control.backups import create_backup
        with service.mutation():
            saved = create_backup()
            return {"id": saved.stamp}

    @app.get("/api/backups/{ident}/export")
    def export(ident: str):
        from coc_bot.control.archive import export_calibration
        with service.lock:
            content = export_calibration(find_backup(ident))
        return Response(content, media_type="application/zip",
                        headers={"Content-Disposition": 'attachment; filename="calibration.zip"'})

    @app.post("/api/backups/import")
    async def import_backup(request: Request, name: str):
        from coc_bot.control.archive import import_calibration, LIMIT
        chunks, size = [], 0
        async for chunk in request.stream():
            size += len(chunk)
            if size > LIMIT:
                raise HTTPException(413, "Calibration archive exceeds 50 MB")
            chunks.append(chunk)
        def publish():
            with service.mutation():
                return {"id": import_calibration(b"".join(chunks), name).stamp}
        return await asyncio.to_thread(publish)

    @app.post("/api/backups/{ident}/restore")
    def restore(ident: str):
        from coc_bot.control.backups import restore_backup
        with service.mutation():
            restore_backup(find_backup(ident))
            return checklist()

    @app.patch("/api/backups/{ident}")
    def rename(ident: str, body: Rename):
        from coc_bot.control.backups import rename_backup
        with service.mutation():
            return {"id": rename_backup(find_backup(ident), body.name).stamp}

    @app.delete("/api/backups/{ident}")
    def delete(ident: str):
        from coc_bot.control.backups import delete_backup
        with service.mutation():
            delete_backup(find_backup(ident))
            return {"deleted": True}

    @app.get("/api/events")
    def events(after: int = 0):
        return service.events.since(max(0, after))

    gallery_lock = threading.Lock()
    gallery_cache = {"root":None,"at": 0, "paths": [], "index": {}}
    def collection_images():
        base = project_root() / "data/collection"
        # Paths never come from the browser. Only enumerated files below the
        # collection root can be served, including when a folder is symlinked.
        with gallery_lock:
            if gallery_cache['root']!=base.resolve() or time.monotonic() - gallery_cache["at"] > 5:
                observed=[]
                for p in base.rglob('*.png'):
                    try:
                        if p.resolve().is_relative_to(base.resolve()) and p.is_file():observed.append((p.stat().st_mtime,p))
                    except OSError:continue  # Collection retention may remove a frame during enumeration.
                paths=[p for _,p in sorted(observed,key=lambda v:v[0],reverse=True)]
                gallery_cache.update(root=base.resolve(),at=time.monotonic(), paths=paths,
                    index={hashlib.sha256(str(p).encode()).hexdigest(): p for p in paths})
            return list(gallery_cache["paths"])

    @app.get("/api/library")
    def library(offset: int = 0, limit: int = 24):
        paths = collection_images()
        page = paths[max(0, offset):max(0, offset)+min(100, max(1, limit))]
        status_path = project_root() / "data/collection/status.json"
        try:
            collection = json.loads(status_path.read_text(encoding="utf-8"))
            if not isinstance(collection,dict):raise ValueError('Invalid collection status')
            json.dumps(collection,allow_nan=False)
        except (OSError, ValueError):
            collection = None
        return {"total": len(paths), "collection": collection, "images": [
            {"id": hashlib.sha256(str(p).encode()).hexdigest(), "label": p.name}
            for p in page]}

    @app.get('/api/workspace')
    def workspace():
        # One request pins one account context. Separate concurrent settings,
        # checklist and library requests could otherwise span a fleet handoff.
        from coc_bot.accounts.store import selected_account
        with service.lock:
            account=selected_account.get()
            return {'account':{k:account[k] for k in ('id','nickname')} if account else None,
                    'settings':settings_snapshot(),'setup':checklist(),'backups':backups(),'library':library()}

    @app.get("/api/library/images/{ident}")
    def library_image(ident: str):
        collection_images()
        with gallery_lock:
            path = gallery_cache["index"].get(ident)
        base = project_root() / "data/collection"
        if path is None or not path.is_file() or not path.resolve().is_relative_to(base.resolve()):
            raise HTTPException(404, "Image not found")
        return FileResponse(path, media_type="image/png")

    def popup_archives():
        # The selected account can change between opening an image and saving
        # its label. Pin the archive to a registered profile without switching.
        store = accounts.store
        for account in store.load()['accounts'] or [None]:
            profile = store.profile(account) if account else store.root
            root = profile / 'data/collection'
            if root.resolve() == root and root.is_dir():
                yield (account['id'] if account else 'local',
                       account['nickname'] if account else 'Local profile', root)

    @app.get('/api/library/popups')
    def popup_queue():
        from coc_bot.vision.popup_review import entries, capacity_warning
        items, warnings = [], []
        for profile, name, root in popup_archives():
            if warning := capacity_warning(root):
                warnings.append({'name': name, 'message': warning})
            items.extend(dict(entry, profile=profile, name=name) for entry in entries(root))
        items.sort(key=lambda item: item['last_seen'], reverse=True)
        return {'items': items, 'warnings': warnings}

    def popup_file(profile, ident, label=None):
        from coc_bot.vision.popup_review import ReviewConflict, image_bytes, save_label
        root = next((path for key, _, path in popup_archives() if key == profile), None)
        if root is None:
            raise HTTPException(404, 'Popup archive unavailable')
        try:
            if label is None:
                return Response(image_bytes(root, ident), media_type='image/png')
            return save_label(root, ident, **label.model_dump())
        except ReviewConflict as exc:
            raise HTTPException(409, str(exc)) from exc
        except (FileNotFoundError, KeyError, TypeError) as exc:
            raise HTTPException(404, 'Popup screenshot unavailable') from exc
        except OSError as exc:
            raise HTTPException(503, 'Popup archive unavailable') from exc

    @app.get('/api/library/popups/{profile}/{ident}/image')
    def popup_image(profile: str, ident: str):
        return popup_file(profile, ident)

    @app.put('/api/library/popups/{profile}/{ident}/label')
    def popup_label(profile: str, ident: str, body: PopupLabel):
        return popup_file(profile, ident, body)

    @app.websocket("/api/events/ws")
    async def live(ws: WebSocket):
        origin = ws.headers.get("origin")
        if origin not in allowed_origins or not auth.session(ws.cookies.get("coc_session")):
            await ws.close(code=1008)
            return
        await ws.accept()
        token = profile_root.set(scope)
        cursor = 0
        try:
            while auth.session(ws.cookies.get("coc_session")):
                history = service.events.since(cursor)
                cursor = history["cursor"]
                with accounts.store.scope():
                    snapshot = await asyncio.to_thread(service.snapshot)
                await ws.send_json({"status": snapshot, "events": history})
                await asyncio.sleep(1)
            await ws.close(code=1008)
        except WebSocketDisconnect:
            pass
        finally:
            profile_root.reset(token)

    @app.websocket("/api/viewer/ws")
    async def viewer(ws: WebSocket):
        from coc_bot.web.viewer import run_viewer
        with accounts.store.scope():
            await run_viewer(ws, service, auth, allowed_origins)

    @app.websocket("/api/live/ws")
    async def live(ws: WebSocket):
        from coc_bot.web.live import run_live
        with accounts.store.scope():
            await run_live(ws, auth, allowed_origins, live_lock, service)

    if enable_simulation:
        import tempfile
        import shutil
        simulation_temp = tempfile.mkdtemp(prefix="coc-first-launch-")
        simulation_root = Path(simulation_temp)
        shutil.copytree(project_root() / "config", simulation_root / "config")
        # This profile deliberately contains no calibration, templates, settings
        # or runtime data. It is discarded when this server exits.
        simulation = ControlService(service.controller.new_controller(), session_factory=service.session_factory)
        simulation.lock = service.lock
        simulation.peers = [service]
        service.peers = [simulation]
        simulation.events = service.events
        @app.post("/api/first-launch/reset")
        def reset_first_launch():
            with service.mutation():
                data = simulation_root / "data"
                if data.exists():
                    shutil.rmtree(data)
                simulation._finished_generation = -1
                return {"reset": True}
        child = create_app(simulation, origins=allowed_origins, secure_cookie=secure_cookie,
            scope=simulation_root, shared_auth=auth, enable_simulation=False, shared_live_lock=live_lock)
        app.mount("/first-launch", child)

    assets = Path(__file__).parent / "static"
    if assets.is_dir():
        app.mount("/", StaticFiles(directory=assets, html=True), name="web")
    return app
