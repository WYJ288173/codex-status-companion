import os
import subprocess
import webbrowser

HTML = """<!doctype html><html><head><meta charset="utf-8"><style>
html,body{margin:0;height:100%;background:transparent;overflow:hidden;user-select:none;-webkit-user-select:none}
#wrap{position:relative;width:100px;height:100px}
img{width:80px;height:80px;position:absolute;left:10px;top:10px;border-radius:18px;object-fit:cover;-webkit-user-drag:none}
#dot{width:80px;height:80px;position:absolute;left:10px;top:10px;border-radius:40px;background:#00c16a;display:none}
#toast{position:absolute;left:2px;bottom:0;max-width:96px;background:rgba(22,29,33,.92);
color:#7ee7b0;font:11px -apple-system,'PingFang SC';padding:4px 6px;border-radius:8px;display:none;cursor:pointer}
#badge{position:absolute;right:6px;top:6px;background:#f59e0b;color:#111;border-radius:10px;
padding:1px 6px;font:11px sans-serif;display:none}
#menu{position:absolute;background:#161d21;border:1px solid #22303a;border-radius:8px;display:none;z-index:9}
#menu div{padding:6px 12px;font:12px -apple-system,'PingFang SC';color:#e6edf3;cursor:pointer;white-space:nowrap}
#menu div:hover{background:#22303a}
#menu div.danger{color:#f87171}
</style></head><body><div id="wrap">
<img id="img" class="idle"><div id="dot"></div><div id="badge"></div>
<div id="toast"></div>
<div id="menu"></div>
</div>
<script>
const base='http://127.0.0.1:PORT';
const ASSETS='ASSETS_URL';
const EXT=EXT_MAP;
function srcOf(st){return ASSETS+st+'.'+(EXT[st]||'png')}
let lastToastTs='', lastReport='', paused=false, curStatus='', S=null, prevPending=0;
function el(id){return document.getElementById(id)}
function api(){return window.pywebview&&window.pywebview.api}
function openU(path){fetch(base+'/api/open?path='+encodeURIComponent(path)).catch(()=>{})}
const img=el('img');
// 图片加载自愈（PRD V5 #1）：onerror 永久降级会让小窗永久变状态点（曾表现为蓝圈），
// 现改为失败期间临时降级 + 5s 重试（cache-buster 绕过 WKWebView 失败缓存），onload 恢复
let retryTimer=null;
function setImg(st){img.src=srcOf(st)+'?t='+Date.now()}
img.onload=()=>{img.style.display='';el('dot').style.display='none';
 if(retryTimer){clearTimeout(retryTimer);retryTimer=null}}
img.onerror=()=>{img.style.display='none';el('dot').style.display='block';
 if(retryTimer)clearTimeout(retryTimer);
 retryTimer=setTimeout(()=>setImg(curStatus||'idle'),5000)}
setImg('idle');
function flashToast(text){
 el('toast').style.display='block'; el('toast').textContent=text;
 setTimeout(()=>el('toast').style.display='none', 4000);
}
async function tick(){
 try{
  S=await (await fetch(base+'/api/state')).json();
  const st=S.status||'idle';
  if(st!==curStatus){ curStatus=st; setImg(st);
    el('dot').style.background={idle:'#00c16a',working:'#38bdf8',attention:'#f59e0b',error:'#f87171'}[st]||'#00c16a'; }
  lastReport=S.last_report||''; paused=!!S.paused;
  const n=S.pending.length;
  el('badge').style.display=n?'block':'none'; el('badge').textContent=n;
  if(n>prevPending){ flashToast(`新增 ${n-prevPending} 条待确认异常，点我打开报警中心`); }
  prevPending=n;
  if(S.toast_ts!==lastToastTs && S.toast){ lastToastTs=S.toast_ts; flashToast(S.toast); }
 }catch(e){}
}
function showMenu(x,y){
 const m=el('menu');
 const items=[
  ['打开管理页面',()=>openU('/')],
  ['打开最近报告',()=>openU(lastReport?'/reports/by-path?p='+encodeURIComponent(lastReport):'/')],
  ['打开报警中心',()=>openU('/alerts')],
  [paused?'恢复任务':'暂停任务',async()=>{const a=api(); if(a){await a.pause_toggle(); tick()}}],
  ['隐藏小窗',()=>{const a=api(); if(a) a.hide_pet()}],
  ['退出 LocalAgent',()=>{const a=api(); if(a) a.quit_agent()},'danger'],
 ];
 m.innerHTML='';
 items.forEach(([t,fn,cls])=>{const d=document.createElement('div');d.textContent=t;
   if(cls)d.className=cls;
   d.onclick=e=>{e.stopPropagation();m.style.display='none';fn()};m.appendChild(d)});
 m.style.left=Math.min(x,16)+'px'; m.style.top=Math.min(y,28)+'px'; m.style.display='block';
}
el('toast').addEventListener('click',()=>openU('/alerts'));
img.addEventListener('dblclick',()=>openU('/'));
el('dot').addEventListener('dblclick',()=>openU('/'));
el('wrap').addEventListener('click',e=>{
 if(el('menu').style.display==='block'){el('menu').style.display='none'}
});
document.addEventListener('contextmenu',e=>{e.preventDefault();showMenu(e.clientX,e.clientY)});
document.addEventListener('click',e=>{if(!el('menu').contains(e.target))el('menu').style.display='none'});
setInterval(tick,2000);tick();
</script></body></html>"""


class _Api:
    """JS 桥：pywebview 的 WKWebView 拦截 window.open，打开链接/控制类操作统一走这里。"""

    def __init__(self, db, port):
        self.db = db
        self.port = port
        self.window = None

    def open_url(self, path):
        if isinstance(path, str) and path.startswith("/"):
            webbrowser.open(f"http://127.0.0.1:{self.port}{path}")

    def pause_toggle(self):
        cur = self.db.get_state("tasks_paused") == "1"
        self.db.set_state("tasks_paused", "0" if cur else "1")
        self.db.audit("task", "tasks_pause_toggled", "", f"{not cur} (pet)")
        return not cur

    def hide_pet(self):
        self.db.set_state("pet_hidden", "1")
        self.db.audit("ui", "pet_hidden")
        if self.window:
            self.window.destroy()

    def quit_agent(self):
        self.db.audit("task", "agent_quit_requested", "", "pet menu")
        stop = os.path.join(os.path.dirname(os.path.dirname(os.path.abspath(__file__))),
                            "scripts", "stop.sh")
        try:
            subprocess.run(["bash", stop], capture_output=True, timeout=15)
        except Exception:
            pass
        if self.window:
            self.window.destroy()


class PetUI:
    """pywebview 桌面小角色；无 pywebview 时降级为 no-op（提醒走系统通知）。"""

    def __init__(self, cfg, db):
        self.cfg = cfg
        self.db = db
        self.port = cfg.web.get("port", 8765)

    def toast(self, text):
        self.db.set_state("pet_toast", text)
        self.db.set_state("pet_toast_ts", __import__("localagent.db", fromlist=["now"]).now())

    def modal(self, alerts):
        pass  # pet 通过 /api/state 轮询 pending 自行弹 modal

    def start_gui_process(self):
        """在独立主线程进程运行小窗；隐藏时跳过，并防止并发重复启动。"""
        if self.db.get_state("pet_hidden") == "1":
            return
        from .gui_process import spawn_once
        spawn_once(self.cfg, self.db, "pet")

    @staticmethod
    def _pid_alive(pidfile):
        from .gui_process import pid_alive
        return pid_alive(pidfile)

    def start_foreground(self):
        """在 GUI 子进程主线程内运行小窗（阻塞）。"""
        if self.db.get_state("pet_hidden") == "1":
            return
        try:
            import webview  # noqa
        except ImportError:
            self.db.audit("ui", "pet_skipped", "", "pywebview not installed")
            return
        import json
        ext = {}
        char_dir = os.path.join(self.cfg.workspace, "assets", "character")
        for st in ("idle", "working", "attention", "error"):
            ext[st] = "gif" if os.path.exists(os.path.join(char_dir, st + ".gif")) else "png"
        html = (HTML.replace("PORT", str(self.port))
                .replace("ASSETS_URL", f"http://127.0.0.1:{self.port}/assets/character/")
                .replace("EXT_MAP", json.dumps(ext)))
        x = self.db.get_state("pet_x")
        y = self.db.get_state("pet_y")
        kwargs = dict(title="LocalAgent", html=html, width=100, height=100,
                      frameless=True, easy_drag=True, transparent=True,
                      on_top=True, resizable=False)
        if x and y:
            try:
                kwargs["x"], kwargs["y"] = int(x), int(y)
            except ValueError:
                pass
        import webview
        try:
            from AppKit import NSApplication, NSImage
            icon_path = os.path.join(self.cfg.workspace, "assets", "app_icon.png")
            if os.path.exists(icon_path):
                nsimg = NSImage.alloc().initWithContentsOfFile_(icon_path)
                if nsimg:
                    NSApplication.sharedApplication().setApplicationIconImage_(nsimg)
        except Exception:
            pass
        api = _Api(self.db, self.port)
        w = webview.create_window(js_api=api, **kwargs)
        api.window = w

        # 导航守卫：WKWebView 偶发把点击变成窗内导航（小窗整窗变成管理页），
        # 一旦离开初始页立即重注入原 HTML 恢复状态灯
        nav = {"home": None}

        def _guard():
            try:
                url = w.get_current_url()
                if nav["home"] is None:
                    nav["home"] = url
                elif url != nav["home"]:
                    self.db.audit("ui", "pet_nav_guard_restored", "", str(url)[:120])
                    nav["home"] = None
                    w.load_html(html)
            except Exception:
                pass

        try:
            w.events.loaded += _guard
        except Exception:
            pass

        def _save_pos():
            try:
                self.db.set_state("pet_x", str(w.x))
                self.db.set_state("pet_y", str(w.y))
            except Exception:
                pass

        try:
            w.events.moved += _save_pos
        except Exception:
            pass
        webview.start(lambda: None, debug=False)
        _save_pos()

    def start(self):
        self.start_gui_process()

    def open_admin(self):
        webbrowser.open(f"http://127.0.0.1:{self.port}/")
