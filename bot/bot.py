import asyncio, logging, os, secrets, time
from contextlib import suppress
from language import styled_button as B
from telegram import InlineKeyboardMarkup as K
from telegram.ext import ApplicationBuilder, CallbackQueryHandler, MessageHandler, filters, ChatMemberHandler
from telegram.error import Conflict, TelegramError, TimedOut
from api_client import KiwiApiClient
from config import BOT_TOKEN, DATA_DIR, TEMP_DIR
from panel import Panel, privileged, owner, activity, clean_label
from delivery import Delivery, button, JobFailure
from storage import Store
from language import LANG, QUALITY, links, platform, tr, interval

TOOLS={"song":"recognize_audio","anime":"identify_anime","transcript":"get_transcript"}
ADMIN=set("dashboard ping stats groups addsudo rmsudo listsudo ban unban setlogger unsetlogger broadcast maintenance errors limit force support updates stopcast".split())
ALIASES={"admin":"dashboard","sudo":"listsudo","sudoers":"listsudo","gc":"groups","delsudo":"rmsudo","audio":"song","tr":"transcript","extract":"audio"}
COMMANDS = ADMIN | set(ALIASES) | set(TOOLS) | {
    "start", "help", "settings", "cancel", "botstatus", "trim", "file"
}


class Kiwi(Panel,Delivery):
    def __init__(self,directory=DATA_DIR):
        self.store=Store(directory)
        self.api=KiwiApiClient()
        self.events=asyncio.Queue(500)
        self.prompts={}
        self.preview={}
        self.tasks={}
        self.sessions={}
        self.rate={}
        self.cast=None
        self.started=time.monotonic()
        self.last_conflict=None
        self.conflict_alert=None
        self.slots=asyncio.Semaphore(3)

    async def start(self,app):
        self.bot=app.bot
        self.health_server=None
        self.last_ok=None
        if os.getenv("BOT_HTTP_ENABLED")=="1":
            port=int(os.getenv("PORT","8080"))
            self.health_server=await asyncio.start_server(
                lambda r,w: self.health(app,r,w), "0.0.0.0", port, limit=8192)
            print(f"Worker health listening on port {port} at /v1/health",flush=True)
        self.worker=asyncio.create_task(self.logger_worker())
        print(f"Kiwi Downloader logger-v2 started @{self.bot.username}",flush=True)
        self.monitor=asyncio.create_task(self.heartbeat(app))

    async def health(self,app,reader,writer):
        try:
            raw=await asyncio.wait_for(reader.readuntil(b"\r\n\r\n"),5)
            method,path,_=raw.split(b"\r\n",1)[0].split()
            if path.partition(b"?")[0] not in (b"/v1/health",b"/health"):
                status,body="404 Not Found",b"{}"
            elif method not in (b"GET",b"HEAD"):
                status,body="405 Method Not Allowed",b"{}"
            elif (app.running and app.updater.running and self.last_ok is not None
                  and time.monotonic()-self.last_ok<90):
                status,body="200 OK",b'{"status":"ok"}'
            else:
                status,body="503 Service Unavailable",b'{"status":"not_ready"}'
            headers=(f"HTTP/1.1 {status}\r\nContent-Type: application/json\r\n"
                     f"Content-Length: {len(body)}\r\nCache-Control: no-store\r\n"
                     "Connection: close\r\n\r\n")
            writer.write(headers.encode()+(b"" if method==b"HEAD" else body))
            await writer.drain()
        except (TimeoutError,ConnectionError,ValueError,asyncio.IncompleteReadError,asyncio.LimitOverrunError):
            pass
        finally:
            writer.close()

    async def heartbeat(self,app):
        while True:
            if app.running and app.updater.running:
                try:
                    await self.bot.get_me()
                    first_ready = self.last_ok is None
                    self.last_ok=time.monotonic()
                    if first_ready:
                        self.log("Bot Alive \U0001f7e2", detail=(
                            f"@{self.bot.username} | Telegram connected\n"
                            f"Polling active | Startup {self.last_ok-self.started:.1f}s"
                        ))
                    (TEMP_DIR / ".bot-ready").touch()
                except (TelegramError,OSError) as e:
                    self.store.error(type(e).__name__)
            await asyncio.sleep(30 if self.last_ok is not None else 2)

    async def search_song(self,query):
        proc=await asyncio.create_subprocess_exec(
            "yt-dlp","--ignore-config","--flat-playlist","--print","id",
            "ytsearch1:"+query[:180],stdout=asyncio.subprocess.PIPE,
            stderr=asyncio.subprocess.DEVNULL)
        try:
            raw,_=await asyncio.wait_for(proc.communicate(),25)
            import re
            vid=raw.decode().strip()
            if not re.fullmatch(r"[A-Za-z0-9_-]{11}",vid):
                raise ValueError()
            return "https://www.youtube.com/watch?v="+vid
        finally:
            if proc.returncode is None:
                proc.kill()
                await proc.wait()

    async def stop(self,app):
        if self.health_server:
            self.health_server.close()
            await self.health_server.wait_closed()
        self.monitor.cancel()
        await asyncio.gather(self.monitor,return_exceptions=True)
        (TEMP_DIR / ".bot-ready").unlink(missing_ok=True)
        pending=list(self.tasks.values())+([self.cast] if self.cast else [])
        for task in pending:
            task.cancel()
        await asyncio.gather(*pending,return_exceptions=True)
        self.log("Bot stopped")
        with suppress(TimeoutError):
            await asyncio.wait_for(self.events.join(),5)
        self.worker.cancel()
        await asyncio.gather(self.worker,return_exceptions=True)
        if self.api._client:
            await self.api._client.aclose()
        self.store.db.close()

    def cancel_user(self,uid,chat=None):
        for key,task in list(self.tasks.items()):
            s=self.sessions[key]
            if s["u"]["id"]==uid and chat in (None,s["chat"]):
                task.cancel()

    async def menu(self,m,u,page="home",edit=False):
        def btn(name,op=None):
            return B(tr(u,name),callback_data=f"menu:{u['id']}:{op or name}")
        def contact(name,setting):
            url=self.store.get(setting,os.getenv(setting.upper()+"_URL",""))
            return B(tr(u,name),url=url) if url.startswith("https://") else btn(name,"missing")
        if page=="settings":
            text=tr(u,"settings")+" · "+tr(u,"quality")
            qs=[B(("✓ " if u["quality"]==q else "")+q,callback_data=f"menu:{u['id']}:q{q}") for q in QUALITY]
            rows=[qs[:4],qs[4:],[B(tr(u,"original")+(" ✓" if u["original"] else " ✕"),style="success" if u["original"] else "primary",callback_data=f"menu:{u['id']}:toggle")],
                  [B(("✓ " if u["lang"]==k else "")+v,callback_data=f"menu:{u['id']}:l{k}") for k,v in LANG.items()],[btn("back","home")]]
        else:
            text="🥝 <b>Kiwi Downloader</b>\n\n"+(tr(u,"guide")+"\n/trim 00:10 00:35 URL\n/extract /song /anime /transcript + URL\n/cancel" if page=="help" else tr(u,"intro")+"\n\nInstagram · YouTube · Pinterest · TikTok\n\n🔗 "+tr(u,"send"))
            rows=[[btn("help"),btn("settings")],[B(tr(u,"add"),style="success",url=f"https://t.me/{self.bot.username}?startgroup=true"),contact("support","support")],[contact("news","updates")]]
            if page=="help":
                rows[0][0]=btn("back","home")
        await (m.edit_text if edit else m.reply_text)(text,parse_mode="HTML",reply_markup=K(rows))

    async def tool(self,s):
        result=await getattr(self.api,TOOLS[s["kind"]])(s["url"])
        if not result or not (result.get("found") or result.get("success")):
            raise ValueError()
        if s["kind"]=="transcript":
            text=result.get("text") or "\n".join(seg.get("text","") for seg in result.get("segments",[]))
            if not text:
                raise ValueError()
            _,filename=await self.labels(s,result,""," - Transcript.txt")
            msg=await self.bot.send_document(s["chat"],text.encode(),filename=filename,caption=(result.get("summary") or "")[:900])
        else:
            fields=("title","artist","shazam_url") if s["kind"]=="song" else ("title","romajiTitle","episode","timestamp","similarity")
            text="\n".join(f"{k.title()} · {result[k]}" for k in fields if result.get(k) is not None)
            msg=await self.bot.send_message(s["chat"],text[:3900])
        s["ids"].append(msg.message_id)
        return "tool"

    async def run(self,s):
        u=s["u"]
        source=platform(s["url"])
        started=time.monotonic()
        def record(event):
            details=[f"{source} · {s['kind']} · {s['mode']}",
                     f"Requested · {s['q']} · {u['lang']} · #{s['key'][:8]}"]
            if s.get("span"):
                details.append("Trim · %ss to %ss" % s["span"])
            if s.get("size"):
                details.append(f"Size · {s['size']/1048576:.2f} MiB")
            if s.get("stage"):
                stage=s["stage"]
                if s.get("attempt"):
                    stage+=f" · attempt {s['attempt']}/3"
                details.append("Stage · "+stage)
            elapsed=time.monotonic()-started
            details.append(f"Elapsed · {elapsed:.1f}s · Sent {len(s['ids'])} · Active/queued {len(self.tasks)}")
            self.log(event,u["id"],s["chat"],"\n".join(details))
        try:
            async with self.slots:
                if s.get("query"):
                    s["url"]=await self.search_song(s["query"])
                record("Started")
                await self.status(s,tr(u,"loading"))
                result=await (self.tool(s) if s["kind"] in TOOLS else self.deliver(s))
                if result not in ("tool","link"):
                    self.store.delivered(source,s["kind"])
                record("Completed · "+result)
                if result not in ("multi","link"):
                    if s.get("msg"):
                        with suppress(TelegramError):
                            await s["msg"].delete()
        except asyncio.CancelledError:
            record("Cancelled")
            if s.get("msg"):
                with suppress(TelegramError):
                    await s["msg"].edit_text(tr(u,"cancelled"))
        except Exception as e:
            reason = str(e) if isinstance(e, JobFailure) else type(e).__name__
            self.store.error(reason)
            if e.__cause__ is not None:
                reason+=" · "+type(e.__cause__).__name__
            record("Failed · "+reason)
            key = e.message_key if isinstance(e, JobFailure) else "failed"
            await self.status(s,tr(u,key),[[button(s,"retry"),button(s,"delete")]])

    async def queue(self,m,u,url,kind="video",mode=None,span=None,q=None,reuse=None,query=None):
        uid=u["id"]
        if len(self.tasks)>=30 or sum(self.sessions[k]["u"]["id"]==uid for k in self.tasks)>=5:
            return await m.reply_text(tr(u,"limit"))
        key=secrets.token_hex(7)
        s=dict(query=query,u=u,chat=m.chat_id,url=url,kind=kind,mode=mode or ("file" if u["original"] else "media"),span=span,q=q or u["quality"],reuse=reuse,key=key,ids=[],expires=time.time()+3600)
        s["thread"]=getattr(m,"message_thread_id",None)
        self.sessions[key]=s
        if not q and s["q"]=="auto" and kind=="video" and platform(url)=="YouTube" and "/shorts/" not in url:
            choices=[B(x,callback_data="pick:"+key+":"+x) for x in ("best",*QUALITY[1:])]
            s["msg"]=await m.reply_text(tr(u,"choose"),reply_markup=K([choices[:4],choices[4:]]))
            return
        if kind=="audio":
            s["q"]="mp3"
        elif s["q"]=="auto":
            s["q"]="best"
        # A lost acknowledgement must not discard an accepted download.
        try:
            s["msg"]=await m.reply_text(tr(u,"queued"),reply_markup=K([[button(s,"cancel")]]),
                                         connect_timeout=15,read_timeout=20,write_timeout=20,pool_timeout=15)
        except TimedOut as exc:
            s["msg"]=None
            reason=type(exc.__cause__ or exc).__name__
            self.log("Queue reply timeout",uid,m.chat_id,f"#{key[:8]} - {reason} - continuing download")
        except TelegramError:
            self.sessions.pop(key,None)
            raise
        task=self.tasks[key]=asyncio.create_task(self.run(s))
        task.add_done_callback(lambda _:self.tasks.pop(key,None))

    async def action(self,m,u,op,key,arg):
        uid=u["id"]
        s=self.sessions.get(key)
        if not s or s["chat"]!=m.chat_id or s["u"]["id"]!=uid:
            return await m.reply_text(tr(u,"expired"))
        if key in self.tasks:
            if op=="cancel":
                self.tasks[key].cancel()
            return
        self.log("Button",uid,m.chat_id,op)
        if op=="delete":
            for mid in s["ids"]+([s["msg"].message_id] if s.get("msg") else []):
                with suppress(TelegramError):
                    await self.bot.delete_message(m.chat_id,mid)
            self.sessions.pop(key,None)
        elif op=="trim":
            self.prompts[uid]=("trim:"+key,time.time()+300,m.chat_id)
            await m.reply_text(tr(u,"trimhelp"))
        elif op in TOOLS or op=="audio":
            await self.queue(m,u,s["url"],op)
        elif op in ("file","split","retry","pick"):
            mode=s["mode"] if op in ("pick","retry") else op
            await self.queue(m,u,s["url"],s["kind"],mode,s["span"],arg if op=="pick" and arg in QUALITY else s["q"],s.get("reuse") if op=="split" else None,query=s.get("query") if op=="retry" else None)

    async def handle(self,update,context):
        actor=update.effective_user
        m=update.effective_message
        if not actor or not m:
            return
        username=clean_label(getattr(actor,"username",None))
        token=activity.set((actor.id,clean_label(getattr(actor,"full_name",None)),
                            "@"+username if username else "",m.chat_id,
                            clean_label(getattr(m.chat,"title",None)) if m.chat_id<0 else "Private"))
        try:
            return await self.route(update,context)
        finally:
            activity.reset(token)

    async def route(self,update,context):
        m=update.effective_message
        actor=update.effective_user
        cb=update.callback_query
        if not m or (not cb and not update.message):
            return
        chat=m.chat_id
        if cb:
            with suppress(TelegramError):
                await cb.answer()
        text=(m.text or m.caption or "").strip() if not cb else ""
        parts=text.split(maxsplit=1)
        first,arg=(parts+["",""])[:2]
        cmd,_,target=first[1:].partition("@") if text.startswith("/") else ("","","")
        cmd=cmd.lower()
        # Ignore unrelated commands before prompts, throttling and URL extraction.
        if text.startswith("/") and cmd not in COMMANDS:
            return
        if cmd=="botstatus" and chat<0:
            return
        if target and target.lower()!=self.bot.username.lower():
            return
        if not cb and m.sender_chat is not None and chat<0 and cmd in ("setlogger","unsetlogger"):
            return await m.reply_text("Send this command from your personal account. Anonymous admins and channels cannot configure logging.")
        if not actor or actor.is_bot:
            return
        uid=actor.id
        if self.last_conflict is not None and time.monotonic()-self.last_conflict>=30:
            self.last_conflict=None
            self.log("Updates received again",detail="Telegram delivered a new update after the polling conflict.")
        if str(chat)==self.logger_id() and cmd not in ("setlogger","unsetlogger"):
            return
        if chat!=uid and not (cmd or cb or links(text) or uid in self.prompts):
            return
        now=time.time()
        for key in list(self.sessions):
            if key not in self.tasks and self.sessions[key]["expires"]<now:
                del self.sessions[key]
        u=self.store.user(uid,chat==uid)
        if u["banned"] and not owner(uid):
            return
        if chat<0:
            self.store.room(chat,m.chat.title or "")
        op,key,value=((cb.data if cb else "")+"::").split(":")[:3]
        if cmd=="cancel":
            self.prompts.pop(uid,None)
            self.preview.pop(uid,None)
            self.cancel_user(uid,chat)
            return await m.reply_text(tr(u,"cancelled"))
        if op in ("cancel","delete"):
            return await self.action(m,u,op,key,value)
        if cmd=="botstatus" and chat==uid:
            import panel
            access="Owner" if owner(uid) else "Not owner" if panel.OWNER_ID>0 else "OWNER_ID missing or invalid"
            status=f"Kiwi Downloader | Your Telegram ID: {uid}\nAccess: {access}"
            if owner(uid):
                status+=f"\nLogger: {self.logger_status()}\nPending logs: {self.events.qsize()}"
                if self.last_conflict is not None:
                    status+=f"\nLast polling conflict: {int(time.monotonic()-self.last_conflict)}s ago"
            return await m.reply_text(status)
        if cmd in ("setlogger","unsetlogger") and owner(uid):
            return await self.panel(m,u,cmd)
        if not privileged(u):
            if self.store.get("maintenance")=="1":
                return await m.reply_text(tr(u,"maintenance"))
            recent=[t for t in self.rate.get(uid,[]) if now-t<60]
            limit=int(self.store.get("limit","10"))
            if len(self.rate)>2000:
                self.rate={i:t for i,t in self.rate.items() if t and now-t[-1]<60}
            if len(recent)>=limit:
                if len(recent)==limit:
                    self.rate[uid]=recent+[now]
                    self.log("Rate limit",uid,chat)
                    await m.reply_text(tr(u,"limit"))
                return
            self.rate[uid]=recent+[now]
            if cmd in ("setlogger","unsetlogger"):
                return await self.panel(m,u,cmd)
            channel=self.store.get("channel")
            if channel:
                joined=False
                with suppress(TelegramError):
                    member=await self.bot.get_chat_member(channel,uid)
                    joined=member.status in ("member","administrator","creator")
                if not joined:
                    return await m.reply_text(tr(u,"join"),reply_markup=K([[B(tr(u,"join"),style="success",url="https://t.me/"+channel[1:]),B(tr(u,"again"),callback_data=f"menu:{uid}:home")]]))
        if op=="admin" and key in ADMIN | {"confirm","logger"}:
            return await self.panel(m,u,key,edit=True)
        if op=="menu":
            if str(uid)!=key:
                return
            if value=="missing":
                return await m.reply_text(tr(u,"missing"))
            if value=="toggle":
                self.store.change(uid,"original",1-u["original"])
            elif value.startswith("q") and value[1:] in QUALITY:
                self.store.change(uid,"quality",value[1:])
            elif value.startswith("l") and value[1:] in LANG:
                self.store.change(uid,"lang",value[1:])
            saved=self.store.user(uid)
            page=value if value in ("help","settings","home") else "Preference"
            self.log("Menu · "+page,uid,chat,f"Language · {saved['lang']} · Quality · {saved['quality']} · File mode · {bool(saved['original'])}")
            return await self.menu(m,self.store.user(uid),value if value in ("home","help") else "settings",True)
        if cb and op not in set(TOOLS) | {"audio","file","split","retry","trim","pick"}:
            return
        if cb:
            return await self.action(m,u,op,key,value)
        cmd=ALIASES.get(cmd,cmd)
        if cmd:
            self.prompts.pop(uid,None)
        if cmd in ADMIN:
            return await self.panel(m,u,cmd,arg.strip())
        prompt=self.prompts.get(uid)
        if prompt and prompt[2]==chat:
            self.prompts.pop(uid)
            if prompt[1]<now:
                return await m.reply_text(tr(u,"expired"))
            action=prompt[0]
            if action.startswith("trim:"):
                s=self.sessions.get(action[5:])
                if s:
                    try:
                        span=interval(text)
                    except ValueError:
                        return await m.reply_text(tr(u,"trimhelp"))
                    return await self.queue(m,u,s["url"],span=span,q=s["q"])
                return await m.reply_text(tr(u,"expired"))
            if action=="broadcast" and owner(uid) and chat==uid:
                copy=await self.bot.copy_message(uid,uid,m.message_id)
                confirm=await m.reply_text("Send this preview to all private users?",reply_markup=K([[B("Confirm",callback_data="admin:confirm"),B("Cancel",callback_data="admin:dashboard",style="danger")]]))
                self.preview[uid]=(copy.message_id,confirm.message_id,now+300)
                return
            return await self.panel(m,u,action,text)
        if cmd in ("start","settings","help"):
            self.log("Command · /"+cmd,uid,chat,f"Language · {u['lang']} · Quality · {u['quality']} · File mode · {bool(u['original'])}")
            return await self.menu(m,u,cmd)
        urls=links(text)
        if not urls and first.split("@")[0].lower()=="/song" and arg.strip() and "://" not in arg:
            return await self.queue(m,u,"https://www.youtube.com/","audio",query=arg.strip())
        if not urls and cmd and m.reply_to_message:
            urls=links(m.reply_to_message.text or m.reply_to_message.caption or "")
        if not urls:
            if chat==uid or cmd:
                await m.reply_text(tr(u,"send"))
            return
        if len(urls)>5:
            return await m.reply_text(tr(u,"guide"))
        span=None
        if cmd=="trim":
            try:
                span=interval(arg.replace(urls[0],""))
            except ValueError:
                return await m.reply_text(tr(u,"trimhelp"))
        kind=cmd if cmd in TOOLS or cmd=="audio" else "video"
        self.log("Request",uid,chat,f"{len(urls)} link(s) · {kind} · "+", ".join(dict.fromkeys(platform(url) for url in urls)))
        for url in urls:
            await self.queue(m,u,url,kind,"file" if cmd=="file" else None,span,u["quality"] if len(urls)>1 else None)

    async def membership(self,update,context):
        chat=update.effective_chat
        if chat.id<0:
            self.store.room(chat.id,chat.title or "")
            self.log("Bot membership",0,chat.id,update.my_chat_member.new_chat_member.status)

    async def error(self,update,context):
        if isinstance(context.error,Conflict):
            now=self.last_conflict=time.monotonic()
            if self.conflict_alert is None or now-self.conflict_alert>=300:
                self.conflict_alert=now
                reason=("Webhook enabled. Check webhook configuration." if "webhook" in str(context.error).lower()
                        else "Another poller may be active. Check for duplicate bot services or a deployment overlap.")
                print("Telegram polling conflict. "+reason,flush=True)
                self.store.error("Telegram polling conflict")
                self.log("Telegram polling conflict",detail=reason)
            return
        name=type(context.error).__name__
        print(f"Telegram update failed: {name}",flush=True)
        self.store.error(name)
        cause=context.error.__cause__
        self.log("Update failed",detail=name+(" - "+type(cause).__name__ if cause else ""))

if __name__=="__main__":
    logging.getLogger("api_client").disabled=True
    logging.getLogger("httpx").setLevel(logging.WARNING)
    if not BOT_TOKEN:
        raise SystemExit("Set BOT_TOKEN")
    kiwi=Kiwi()
    app=ApplicationBuilder().token(BOT_TOKEN).post_init(kiwi.start).post_stop(kiwi.stop).build()
    app.add_handler(CallbackQueryHandler(kiwi.handle))
    app.add_handler(ChatMemberHandler(kiwi.membership))
    app.add_handler(MessageHandler(filters.ALL,kiwi.handle))
    app.add_error_handler(kiwi.error)
    app.run_polling()
