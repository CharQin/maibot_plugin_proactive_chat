"""插件自带的轻量中文管理端（aiohttp）。"""

from __future__ import annotations

import base64
import hmac
import ipaddress
from collections.abc import Mapping
from typing import Any

from aiohttp import web

from maibot_sdk.context import PluginContext


OPS_HEADER_NAME = "X-Requested-With"
OPS_HEADER_VALUE = "MaiBotProactiveChat"


UI_HTML = """<!doctype html>
<html lang="zh-CN">
<head>
<meta charset="utf-8"><meta name="viewport" content="width=device-width,initial-scale=1">
<title>主动消息管理端</title>
<style>
:root{color-scheme:light dark;--bg:#f5f7fb;--panel:#fff;--text:#1d2433;--muted:#667085;--line:#dfe5ef;--primary:#3568d4;--danger:#c83b4a;--ok:#17875b;--warn:#a56300}
@media(prefers-color-scheme:dark){:root{--bg:#111723;--panel:#192130;--text:#ecf1fa;--muted:#9aa8bf;--line:#2c384c;--primary:#7da6ff;--danger:#ff8793;--ok:#62d3a3;--warn:#f4c56b}}
 *{box-sizing:border-box}body{margin:0;background:var(--bg);color:var(--text);font:14px/1.55 "Microsoft YaHei","PingFang SC",sans-serif}header{padding:22px 28px 16px;border-bottom:1px solid var(--line);background:var(--panel)}h1{margin:0 0 4px;font-size:22px}h2{font-size:17px;margin:0 0 14px}h3{font-size:15px;margin:20px 0 10px}.muted{color:var(--muted)}main{max-width:1240px;margin:auto;padding:22px}.tabs{display:flex;gap:8px;margin-bottom:18px;flex-wrap:wrap}.tab{border:1px solid var(--line);background:var(--panel);color:var(--text);padding:8px 15px;border-radius:999px;cursor:pointer}.tab.active{background:var(--primary);border-color:var(--primary);color:#fff}.page{display:none}.page.active{display:block}.cards{display:grid;grid-template-columns:repeat(auto-fit,minmax(175px,1fr));gap:12px}.card,.panel{background:var(--panel);border:1px solid var(--line);border-radius:14px;padding:16px;box-shadow:0 7px 24px rgba(20,35,60,.05)}.stat strong{display:block;font-size:25px;margin-top:6px}.panel{margin-bottom:16px}.toolbar{display:flex;gap:8px;flex-wrap:wrap;margin-bottom:12px}.btn{border:1px solid var(--line);border-radius:9px;padding:7px 11px;background:var(--panel);color:var(--text);cursor:pointer}.btn.primary{background:var(--primary);border-color:var(--primary);color:#fff}.btn.danger{color:var(--danger);border-color:var(--danger)}.btn:disabled{opacity:.45;cursor:not-allowed}table{width:100%;border-collapse:collapse}th,td{padding:9px 8px;border-bottom:1px solid var(--line);text-align:left;vertical-align:top;word-break:break-all}th{color:var(--muted);font-weight:600}.badge{display:inline-block;padding:2px 8px;border-radius:999px;border:1px solid var(--line);font-size:12px}.badge.ok{color:var(--ok);border-color:var(--ok)}.badge.off{color:var(--danger);border-color:var(--danger)}.notice{border:1px solid var(--line);border-left:4px solid var(--primary);padding:13px 14px;border-radius:10px;margin:10px 0;background:var(--panel)}.notice.unread{border-left-color:var(--warn)}pre{white-space:pre-wrap;word-break:break-word;margin:8px 0;font-family:inherit}#toast{position:fixed;right:22px;bottom:22px;padding:10px 15px;border-radius:10px;background:#111;color:#fff;opacity:0;transition:.2s;pointer-events:none;max-width:460px}#toast.show{opacity:.94}.empty{padding:22px;text-align:center;color:var(--muted)}input,select,textarea{background:var(--panel);color:var(--text);border:1px solid var(--line);border-radius:8px;padding:7px 9px}textarea{width:100%;min-height:210px;font-family:Consolas,monospace;resize:vertical}.editor{display:grid;grid-template-columns:minmax(220px,1fr) minmax(320px,2fr);gap:16px}.hidden{display:none}.jsonbox{max-height:310px;overflow:auto;border:1px solid var(--line);border-radius:8px;padding:10px;background:var(--bg)}@media(max-width:720px){main{padding:12px}header{padding:18px}.editor{grid-template-columns:1fr}th:nth-child(3),td:nth-child(3){display:none}}
</style>
</head>
<body>
<header><h1>主动消息管理端</h1><div class="muted">MaiBot 原生配置页负责修改配置；这里管理运行状态、任务与通知。</div></header>
<main>
<div class="tabs"><button class="tab active" data-page="overview">运行概览</button><button class="tab" data-page="sessions">会话与任务</button><button class="tab" data-page="notifications">通知中心</button></div>
<section id="overview" class="page active"><div id="overviewCards" class="cards"></div><div class="panel"><div class="toolbar"><button id="globalToggleBtn" class="btn primary" onclick="toggleGlobal()">切换全局开关</button><button class="btn" onclick="reloadPlugin()">重载插件</button><span class="muted">仅重载主动消息插件，不会重启 MaiBot 进程。</span></div><h2>最近任务</h2><div id="overviewJobs"></div></div></section>
<section id="sessions" class="page"><div class="panel"><div class="toolbar"><button class="btn" onclick="loadSessions()">刷新</button><span class="muted">此页可触发消息、开关会话、重新排期，以及编辑会话级配置覆写。</span></div><div id="sessionsTable"></div></div><div id="sessionEditor" class="panel hidden"><h2 id="editorTitle">会话配置覆写</h2><div class="editor"><div><p class="muted">请在右侧编辑 JSON 覆写。空对象会恢复为全局配置；字段值会覆盖全局值，不需要填写全部字段。</p><div class="toolbar"><button class="btn primary" onclick="saveSessionEditor()">保存覆写</button><button class="btn" onclick="resetSessionEditor()">恢复全局</button><button class="btn danger" onclick="cancelSessionEditor()">取消任务</button><button class="btn" onclick="closeSessionEditor()">关闭</button></div><div id="editorStatus" class="muted"></div><details><summary>查看基础配置</summary><pre id="baseConfig" class="jsonbox"></pre></details><details><summary>查看生效配置</summary><pre id="effectiveConfig" class="jsonbox"></pre></details></div><div><label class="muted" for="overrideEditor">会话覆写 JSON</label><textarea id="overrideEditor" spellcheck="false"></textarea></div></div></div></section>
<section id="notifications" class="page"><div class="panel"><div class="toolbar"><button class="btn" onclick="refreshNotifications()">立即同步</button><button class="btn" onclick="markAllRead()">全部已读</button><span id="notificationMeta" class="muted"></span></div><div id="notificationsList"></div></div></section>
</main><div id="toast"></div>
<script>
const OPS_HEADER={'X-Requested-With':'MaiBotProactiveChat'};
const esc=v=>String(v??'').replace(/[&<>"']/g,c=>({'&':'&amp;','<':'&lt;','>':'&gt;','"':'&quot;',"'":'&#39;'}[c]));
const ts=v=>{if(!v)return '—';const n=Number(v);if(Number.isFinite(n)&&n>1000000000)return new Date(n*1000).toLocaleString();const d=new Date(v);return isNaN(d)?String(v):d.toLocaleString()};
let sessions=[];let activeSession='';let toastTimer=0;let globalEnabled=true;
function toast(text){const el=document.getElementById('toast');el.textContent=text;el.classList.add('show');clearTimeout(toastTimer);toastTimer=setTimeout(()=>el.classList.remove('show'),3200)}
async function api(path,opts={}){const response=await fetch(path,{...opts,headers:{'Content-Type':'application/json',...(opts.method&&opts.method!=='GET'?OPS_HEADER:{}),...(opts.headers||{})}});let data={};try{data=await response.json()}catch(_){}if(!response.ok)throw new Error(data.error||('HTTP '+response.status));return data}
document.querySelectorAll('.tab').forEach(btn=>btn.onclick=()=>{document.querySelectorAll('.tab,.page').forEach(x=>x.classList.remove('active'));btn.classList.add('active');document.getElementById(btn.dataset.page).classList.add('active');if(btn.dataset.page==='sessions')loadSessions();if(btn.dataset.page==='notifications')loadNotifications()});
function stat(label,value){return `<div class="card stat"><span class="muted">${esc(label)}</span><strong>${esc(value)}</strong></div>`}
async function loadOverview(){try{const d=await api('/api/overview');const o=d.overview||{};globalEnabled=o.global_enabled!==false;const gbtn=document.getElementById('globalToggleBtn');if(gbtn){gbtn.textContent=globalEnabled?'关闭全局主动消息':'开启全局主动消息';gbtn.className=globalEnabled?'btn danger':'btn primary'}document.getElementById('overviewCards').innerHTML=[stat('运行状态',o.running?'运行中':'已停止'),stat('全局开关',globalEnabled?'已开启':'已关闭'),stat('活跃会话',o.session_count??0),stat('等待任务',o.job_count??0),stat('未读通知',o.unread_notifications??0),stat('独立管理端',o.admin_endpoint||'未启用')].join('');const jobs=d.jobs||[];document.getElementById('overviewJobs').innerHTML=renderJobs(jobs.slice(0,12))}catch(e){toast(e.message)}}
async function toggleGlobal(){try{const next=!globalEnabled;await api('/api/toggle',{method:'POST',body:JSON.stringify({stream_id:'__global__',enabled:next})});toast(next?'全局主动消息已开启':'全局主动消息已关闭');await loadOverview();await loadSessions()}catch(e){toast(e.message)}}
async function reloadPlugin(){if(!confirm('确认重载主动消息插件？不会重启 MaiBot 进程。'))return;try{const d=await api('/api/reload',{method:'POST',body:'{}'});toast(d.message||'主动消息插件正在重载')}catch(e){toast(e.message)}}
function renderJobs(jobs){if(!jobs.length)return '<div class="empty">当前没有等待中的任务。</div>';return `<table><thead><tr><th>会话</th><th>任务</th><th>计划时间</th></tr></thead><tbody>${jobs.map(j=>`<tr><td>${esc(j.session_name||j.stream_id)}</td><td>${esc(j.kind_label||jobName(j.kind))}</td><td>${esc(j.due_at_text||ts(j.due_at))}</td></tr>`).join('')}</tbody></table>`}
function jobName(kind){return ({proactive:'随机主动消息',group:'群聊沉默',auto:'自动触发'})[kind]||kind}
async function loadSessions(){try{const d=await api('/api/sessions');sessions=d.sessions||[];const box=document.getElementById('sessionsTable');if(!sessions.length){box.innerHTML='<div class="empty">没有命中配置的会话。请先在 MaiBot 配置页填写聊天流。</div>';return}box.innerHTML=`<table><thead><tr><th>会话</th><th>类型</th><th>状态</th><th>覆写</th><th>未回复</th><th>下次任务</th><th>操作</th></tr></thead><tbody>${sessions.map(s=>`<tr><td><div>${esc(s.name)}</div><span class="muted">${esc(s.stream_id)}</span></td><td>${s.session_type==='group'?'群聊':'私聊'}</td><td><span class="badge ${s.runtime_enabled?'ok':'off'}">${s.runtime_enabled?'开启':'关闭'}</span></td><td>${s.has_override?'<span class="badge warn">已覆写</span>':'<span class="muted">全局</span>'}</td><td>${esc(s.unanswered_count)}</td><td>${esc(s.next_due_text||ts(s.next_due))}</td><td><div class="toolbar"><button class="btn primary" onclick="triggerSession('${escAttr(s.stream_id)}')">立即发送</button><button class="btn" onclick="toggleSession('${escAttr(s.stream_id)}',${!s.runtime_enabled})">${s.runtime_enabled?'关闭':'开启'}</button><button class="btn" onclick="editSession('${escAttr(s.stream_id)}')">编辑覆写</button><button class="btn" onclick="rescheduleSession('${escAttr(s.stream_id)}')">重新排期</button><button class="btn danger" onclick="cancelSession('${escAttr(s.stream_id)}')">取消任务</button></div></td></tr>`).join('')}</tbody></table>`;if(activeSession){const still=sessions.some(s=>s.stream_id===activeSession);if(!still)closeSessionEditor()}}catch(e){toast(e.message)}}
function escAttr(v){return String(v).replace(/\\/g,'\\\\').replace(/'/g,"\\'").replace(/"/g,'&quot;').replace(/</g,'&lt;')}
async function triggerSession(id){try{const d=await api('/api/trigger',{method:'POST',body:JSON.stringify({stream_id:id})});toast(d.message||(d.ok?'主动消息已发送':'主动消息发送失败'));setTimeout(()=>{loadSessions();loadOverview()},500)}catch(e){toast(e.message)}}
async function toggleSession(id,enabled){try{await api('/api/toggle',{method:'POST',body:JSON.stringify({stream_id:id,enabled})});toast(enabled?'会话已开启':'会话已关闭');loadSessions()}catch(e){toast(e.message)}}
async function cancelSession(id){try{await api('/api/cancel',{method:'POST',body:JSON.stringify({stream_id:id})});toast('已取消该会话的等待任务');loadSessions()}catch(e){toast(e.message)}}
async function editSession(id){try{const d=await api('/api/session-config?stream_id='+encodeURIComponent(id));activeSession=d.session||id;document.getElementById('editorTitle').textContent='会话配置覆写：'+(d.session_name||activeSession);document.getElementById('overrideEditor').value=JSON.stringify(d.override||{},null,2);document.getElementById('baseConfig').textContent=JSON.stringify(d.base||{},null,2);document.getElementById('effectiveConfig').textContent=JSON.stringify(d.effective||{},null,2);document.getElementById('editorStatus').textContent=`运行状态：${d.runtime_enabled?'开启':'关闭'}；未回复次数：${d.unanswered_count??0}`;document.getElementById('sessionEditor').classList.remove('hidden');document.getElementById('sessionEditor').scrollIntoView({behavior:'smooth'})}catch(e){toast(e.message)}}
async function saveSessionEditor(){try{if(!activeSession)throw new Error('请先选择会话');let payload;try{payload=JSON.parse(document.getElementById('overrideEditor').value||'{}')}catch(e){throw new Error('覆写内容不是合法 JSON：'+e.message)}if(!payload||Array.isArray(payload)||typeof payload!=='object')throw new Error('覆写内容必须是 JSON 对象');await api('/api/session-config',{method:'POST',body:JSON.stringify({stream_id:activeSession,override:payload})});toast(Object.keys(payload).length?'会话覆写已保存':'已恢复为全局配置');await loadSessions();await editSession(activeSession)}catch(e){toast(e.message)}}
async function resetSessionEditor(){if(!activeSession)return toast('请先选择会话');if(!confirm('确认删除该会话的全部覆写并恢复全局配置？'))return;try{await api('/api/session-config/reset',{method:'POST',body:JSON.stringify({stream_id:activeSession})});toast('已恢复全局配置');await loadSessions();await editSession(activeSession)}catch(e){toast(e.message)}}
async function cancelSessionEditor(){if(!activeSession)return toast('请先选择会话');try{await api('/api/cancel',{method:'POST',body:JSON.stringify({stream_id:activeSession})});toast('已取消等待任务');await loadSessions();}catch(e){toast(e.message)}}
async function rescheduleSession(id){try{await api('/api/reschedule',{method:'POST',body:JSON.stringify({stream_id:id})});toast('已按当前配置重新排期');loadSessions()}catch(e){toast(e.message)}}
function closeSessionEditor(){activeSession='';document.getElementById('sessionEditor').classList.add('hidden')}
async function loadNotifications(){try{const d=await api('/api/notifications');const meta=d.meta||{};document.getElementById('notificationMeta').textContent=`共 ${meta.total??0} 条，未读 ${meta.unread??0} 条${meta.last_sync_at?'，上次同步 '+ts(meta.last_sync_at):''}${meta.last_error?'，最近同步失败':''}`;const items=d.items||[];document.getElementById('notificationsList').innerHTML=items.length?items.map(n=>`<article class="notice ${n._read?'':'unread'}"><div><span class="badge">${esc(n.type)}</span> <strong>${esc(n.title)}</strong> <span class="muted">${esc(ts(n.created_at))}</span></div><pre>${esc(n.content)}</pre><div class="muted">${esc(n.content_format==='markdown'?'Markdown 内容（管理端按安全纯文本显示）':'纯文本')}</div>${n._read?'':'<button class="btn" onclick="markRead('+Number(n.id)+')">标为已读</button>'}</article>`).join(''):'<div class="empty">暂无通知。</div>'}catch(e){toast(e.message)}}
async function refreshNotifications(){try{const d=await api('/api/notifications/refresh',{method:'POST',body:'{}'});toast(d.message||'通知已同步');loadNotifications()}catch(e){toast(e.message)}}
async function markRead(id){try{await api('/api/notifications/read',{method:'POST',body:JSON.stringify({id})});loadNotifications()}catch(e){toast(e.message)}}
async function markAllRead(){try{await api('/api/notifications/read-all',{method:'POST',body:'{}'});toast('全部通知已标为已读');loadNotifications()}catch(e){toast(e.message)}}
loadOverview();loadSessions();loadNotifications();setInterval(loadOverview,20000);setInterval(()=>{if(document.getElementById('notifications').classList.contains('active'))loadNotifications()},30000);
</script></body></html>"""


class WebAdminServer:
    """独立管理端；写接口要求自定义请求头，避免跨站表单调用。"""

    def __init__(
        self,
        ctx: PluginContext,
        runtime: Any,
        settings: Mapping[str, Any],
    ) -> None:
        self.ctx = ctx
        self.runtime = runtime
        self.settings = dict(settings)
        self._app: web.Application | None = None
        self._runner: web.AppRunner | None = None
        self._site: web.TCPSite | None = None
        self._started = False
        self._port = 0

    @property
    def is_running(self) -> bool:
        return bool(self._started and self._site is not None)

    @property
    def port(self) -> int:
        return self._port

    def _password(self) -> str:
        return str(self.settings.get("password") or "")

    @web.middleware
    async def _guard(self, request: web.Request, handler: Any) -> web.StreamResponse:
        password = self._password()
        if password:
            auth = request.headers.get("Authorization", "")
            valid = False
            if auth.startswith("Basic "):
                try:
                    decoded = base64.b64decode(auth[6:], validate=True).decode("utf-8")
                    _, supplied = decoded.split(":", 1)
                    valid = hmac.compare_digest(supplied, password)
                except Exception:
                    valid = False
            if not valid:
                return web.Response(
                    status=401,
                    text="需要登录",
                    headers={"WWW-Authenticate": 'Basic realm="主动消息管理端", charset="UTF-8"'},
                )
        if request.method not in {"GET", "HEAD", "OPTIONS"}:
            if request.headers.get(OPS_HEADER_NAME) != OPS_HEADER_VALUE:
                return web.json_response({"error": "缺少管理端操作请求头"}, status=403)
        try:
            response = await handler(request)
        except web.HTTPException:
            raise
        except ValueError as exc:
            return web.json_response({"error": str(exc)}, status=400)
        except Exception as exc:
            self.ctx.logger.error("独立管理端处理请求失败: %s", exc)
            return web.json_response({"error": "管理端处理请求失败，请查看 MaiBot 日志"}, status=500)
        response.headers["Cache-Control"] = "no-store"
        response.headers["X-Content-Type-Options"] = "nosniff"
        response.headers["X-Frame-Options"] = "DENY"
        response.headers["Referrer-Policy"] = "no-referrer"
        return response

    @staticmethod
    def _is_loopback(host: str) -> bool:
        value = str(host or "").strip().lower()
        if value in {"localhost", "::1"}:
            return True
        try:
            return ipaddress.ip_address(value).is_loopback
        except ValueError:
            return False

    def _build_app(self) -> web.Application:
        app = web.Application(middlewares=[self._guard], client_max_size=1024 * 1024)
        app.router.add_get("/", self._index)
        app.router.add_get("/api/overview", self._overview)
        app.router.add_get("/api/sessions", self._sessions)
        app.router.add_get("/api/session-config", self._session_config)
        app.router.add_get("/api/jobs", self._jobs)
        app.router.add_get("/api/notifications", self._notifications)
        app.router.add_post("/api/reload", self._reload)
        app.router.add_post("/api/session-config", self._save_session_config)
        app.router.add_post("/api/session-config/reset", self._reset_session_config)
        app.router.add_post("/api/trigger", self._trigger)
        app.router.add_post("/api/toggle", self._toggle)
        app.router.add_post("/api/cancel", self._cancel)
        app.router.add_post("/api/reschedule", self._reschedule)
        app.router.add_post("/api/notifications/refresh", self._refresh_notifications)
        app.router.add_post("/api/notifications/read", self._mark_read)
        app.router.add_post("/api/notifications/read-all", self._mark_all_read)
        return app

    async def start(self) -> bool:
        if self._started:
            return True
        if not bool(self.settings.get("enabled", True)):
            return False
        host = str(self.settings.get("host") or "127.0.0.1")
        try:
            port = int(self.settings.get("port", 4100))
        except (TypeError, ValueError):
            port = 4100
        if not self._is_loopback(host) and not self._password():
            self.ctx.logger.warning(
                "独立管理端监听了非回环地址但未设置密码，请尽快在配置中设置访问密码。"
            )
        self._app = self._build_app()
        self._runner = web.AppRunner(self._app, access_log=None)
        try:
            await self._runner.setup()
            self._site = web.TCPSite(self._runner, host=host, port=port)
            await self._site.start()
        except Exception as exc:
            self.ctx.logger.warning(f"独立管理端启动失败，已跳过（{exc}）")
            await self._cleanup()
            return False
        self._started = True
        self._port = port
        self.ctx.logger.info(f"独立管理端已启动: http://{host}:{port}")
        return True

    async def _cleanup(self) -> None:
        site, runner, app = self._site, self._runner, self._app
        self._site = None
        self._runner = None
        self._app = None
        self._started = False
        self._port = 0
        if site is not None:
            try:
                await site.stop()
            except Exception:
                pass
        if runner is not None:
            try:
                await runner.cleanup()
            except Exception:
                pass
        del app

    async def stop(self) -> None:
        await self._cleanup()

    async def _index(self, request: web.Request) -> web.Response:
        del request
        return web.Response(text=UI_HTML, content_type="text/html", charset="utf-8")

    async def _overview(self, request: web.Request) -> web.Response:
        del request
        return web.json_response(
            {
                "overview": await self.runtime.overview(),
                "jobs": await self.runtime.enriched_job_snapshot(),
            }
        )

    async def _sessions(self, request: web.Request) -> web.Response:
        del request
        return web.json_response({"sessions": await self.runtime.session_summaries()})

    async def _session_config(self, request: web.Request) -> web.Response:
        stream_id = str(request.query.get("stream_id") or "").strip()
        if not stream_id:
            raise web.HTTPBadRequest(text="缺少聊天流 ID")
        return web.json_response(await self.runtime.session_config_detail(stream_id))

    async def _save_session_config(self, request: web.Request) -> web.Response:
        payload = await self._json(request)
        stream_id = str(payload.get("stream_id") or "").strip()
        override = payload.get("override")
        if not stream_id:
            raise web.HTTPBadRequest(text="缺少聊天流 ID")
        if not isinstance(override, dict):
            raise web.HTTPBadRequest(text="override 必须是 JSON 对象")
        detail = await self.runtime.save_session_config(stream_id, override)
        return web.json_response(
            {
                "ok": True,
                "session": detail["session"],
                "detail": detail,
                "message": "会话覆写已保存",
            }
        )

    async def _reset_session_config(self, request: web.Request) -> web.Response:
        payload = await self._json(request)
        stream_id = str(payload.get("stream_id") or "").strip()
        if not stream_id:
            raise web.HTTPBadRequest(text="缺少聊天流 ID")
        detail = await self.runtime.reset_session_config(stream_id)
        return web.json_response(
            {
                "ok": True,
                "session": detail["session"],
                "detail": detail,
                "message": "会话覆写已删除",
            }
        )

    async def _jobs(self, request: web.Request) -> web.Response:
        del request
        return web.json_response({"jobs": await self.runtime.enriched_job_snapshot()})

    async def _notifications(self, request: web.Request) -> web.Response:
        del request
        payload = await self.runtime.notifications.get_payload()
        return web.json_response(
            {"items": payload["items"], "meta": payload["meta"]}
        )

    async def _reload(self, request: web.Request) -> web.Response:
        del request
        requested = self.runtime.request_reload()
        return web.json_response(
            {
                "ok": requested,
                "message": "主动消息插件正在重载" if requested else "主动消息插件已在重载中",
            }
        )

    @staticmethod
    async def _json(request: web.Request) -> dict[str, Any]:
        try:
            payload = await request.json()
        except Exception as exc:
            raise web.HTTPBadRequest(text="请求体必须是 JSON") from exc
        if not isinstance(payload, dict):
            raise web.HTTPBadRequest(text="请求体必须是 JSON 对象")
        return payload

    async def _trigger(self, request: web.Request) -> web.Response:
        payload = await self._json(request)
        stream_id = str(payload.get("stream_id") or "").strip()
        if not stream_id:
            raise web.HTTPBadRequest(text="缺少聊天流 ID")
        ok, message = await self.runtime.engine.manual_trigger_detail(stream_id)
        return web.json_response({"ok": ok, "message": message})

    async def _toggle(self, request: web.Request) -> web.Response:
        payload = await self._json(request)
        enabled = payload.get("enabled")
        if not isinstance(enabled, bool):
            raise web.HTTPBadRequest(text="enabled 必须是布尔值")
        stream_id = str(payload.get("stream_id") or "").strip()
        if stream_id == "__global__":
            await self.runtime.set_global_switch(enabled)
        elif stream_id:
            await self.runtime.set_session_switch(stream_id, enabled)
        else:
            raise web.HTTPBadRequest(text="缺少聊天流 ID")
        return web.json_response({"ok": True})

    async def _cancel(self, request: web.Request) -> web.Response:
        payload = await self._json(request)
        stream_id = str(payload.get("stream_id") or "").strip()
        if not stream_id:
            raise web.HTTPBadRequest(text="缺少聊天流 ID")
        return web.json_response(await self.runtime.cancel_session_job(stream_id))

    async def _reschedule(self, request: web.Request) -> web.Response:
        payload = await self._json(request)
        stream_id = str(payload.get("stream_id") or "").strip()
        if not stream_id:
            raise web.HTTPBadRequest(text="缺少聊天流 ID")
        return web.json_response(await self.runtime.reschedule_session(stream_id))

    async def _refresh_notifications(self, request: web.Request) -> web.Response:
        del request
        changed = await self.runtime.notifications.refresh()
        return web.json_response(
            {
                "ok": True,
                "changed": changed,
                "message": "通知已更新" if changed else "通知已同步（没有变化或暂时无法连接）",
            }
        )

    async def _mark_read(self, request: web.Request) -> web.Response:
        payload = await self._json(request)
        try:
            notification_id = int(payload.get("id"))
        except (TypeError, ValueError) as exc:
            raise web.HTTPBadRequest(text="通知 ID 不合法") from exc
        return web.json_response(
            await self.runtime.notifications.mark_as_read(notification_id)
        )

    async def _mark_all_read(self, request: web.Request) -> web.Response:
        del request
        return web.json_response(await self.runtime.notifications.mark_all_as_read())


__all__ = ["OPS_HEADER_NAME", "OPS_HEADER_VALUE", "WebAdminServer"]
