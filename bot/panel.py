import asyncio, os, time, re
from contextlib import suppress
from datetime import datetime
from contextvars import ContextVar
import unicodedata

activity = ContextVar("activity", default=None)


def clean_label(value):
    if not isinstance(value, str):
        return ""
    safe = "".join(c for c in value if not unicodedata.category(c).startswith("C"))
    safe = re.sub(r"(?i)(?:https?://|www\.|t\.me/)\S+", "[link]", safe)
    return " ".join(safe.split())[:48]

import psutil
from language import styled_button as B
from telegram import InlineKeyboardMarkup as K
from telegram.error import BadRequest, Forbidden, RetryAfter, TelegramError
from config import OWNER_ID
from storage import IST


def owner(uid):
    return uid == OWNER_ID and uid > 0

def privileged(u):
    return owner(u["id"]) or u["sudo"]


class Panel:
    def logger_id(self):
        return self.store.get("logger", os.getenv("LOGGER_GROUP_ID","")).strip().strip(chr(34)+chr(39)).strip()

    def logger_status(self):
        target=self.logger_id()
        if not target:
            return "OFF - send /setlogger in your private staff group"
        if not re.fullmatch(r"-[1-9][0-9]*",target):
            return "Invalid group ID - check LOGGER_GROUP_ID"
        source="SQLite" if self.store.get("logger") else "LOGGER_GROUP_ID"
        return f"{target} ({source})"

    def log(self,event,uid=0,chat=0,detail=""):
        target=self.logger_id()
        if not re.fullmatch(r"-\d+",target):
            return
        ctx=activity.get()
        lines=[f"🥝 {event}",datetime.now(IST).strftime("%d %b %Y · %H:%M:%S IST")]
        if uid:
            label=str(uid)
            if ctx and ctx[0]==uid:
                label=" · ".join(x for x in (ctx[1],ctx[2],label) if x)
            lines.append("User · "+label)
        if chat:
            room="Private" if chat==uid else "Group"
            if ctx and ctx[3]==chat and ctx[4]:
                room=ctx[4]
            lines.append(f"Chat · {room} · {chat}")
        if detail:
            lines.append(str(detail)[:260])
        body="\n".join(lines)[:600]
        if self.events.full():
            self.store.error("Logger queue full")
        else:
            self.events.put_nowait((target,body))

    async def logger_worker(self):
        while True:
            batch=[await self.events.get()]
            while len(batch)<3 and not self.events.empty():
                batch.append(self.events.get_nowait())
            try:
                target=self.logger_id()
                body="\n\n".join(t for dest,t in batch if dest==target)
                if body:
                    try:
                        await self.bot.send_message(int(target),body,disable_notification=True,disable_web_page_preview=True)
                    except RetryAfter as e:
                        await asyncio.sleep(float(e.retry_after)+1)
                        if self.logger_id()==target:
                            await self.bot.send_message(int(target),body,disable_notification=True,disable_web_page_preview=True)
            except Exception as e:
                self.store.error("Logger "+type(e).__name__)
            finally:
                for _ in batch:
                    self.events.task_done()
            await asyncio.sleep(3.2)

    async def broadcast(self,uid,source):
        sent=failed=0
        try:
            for row in list(self.store.db.execute("SELECT id FROM users WHERE private=1 AND banned=0")):
                try:
                    try:
                        await self.bot.copy_message(row[0],uid,source)
                    except RetryAfter as e:
                        await asyncio.sleep(float(e.retry_after)+1)
                        await self.bot.copy_message(row[0],uid,source)
                    sent+=1
                except Forbidden:
                    self.store.change(row[0],"private",0)
                    failed+=1
                except TelegramError:
                    failed+=1
                await asyncio.sleep(.12)
        finally:
            result=f"Delivered {sent} · Failed {failed}"
            self.log("Broadcast ended",uid,uid,result)
            with suppress(TelegramError):
                await self.bot.send_message(uid,result)

    async def panel(self,m,u,op="dashboard",arg="",edit=False):
        uid=u["id"]
        chat=m.chat_id
        if op in ("setlogger","unsetlogger"):
            if OWNER_ID<=0:
                return await m.reply_text("Bot owner is not configured. Set numeric OWNER_ID on the bot service.")
            if not owner(uid):
                return await m.reply_text("Bot owner only. Send /botstatus privately to check your account.")
            if op=="setlogger" and m.chat.type not in ("group","supergroup"):
                return await m.reply_text("Run /setlogger inside your private logger group.")
            await m.reply_text("🥝 Activity logging enabled here." if op=="setlogger" else "Logging disabled.")
            self.store.set("logger",chat if op=="setlogger" else "")
            self.log("Logger configured",uid,chat)
            return
        if not privileged(u):
            return
        if chat!=uid:
            return await m.reply_text("Open /admin in private chat.")
        if op not in ("dashboard","ping","stats","errors","groups","listsudo","ban","unban") and not owner(uid):
            return await m.reply_text("Owner only.")
        self.log("Admin",uid,chat,op)
        db=self.store.db
        def btn(label,action):
            return B(label,callback_data="admin:"+action)
        rows=[[btn("‹ Dashboard","dashboard")]]
        if op=="dashboard":
            self.prompts.pop(uid,None)
            self.preview.pop(uid,None)
            text="🥝 Kiwi admin\n\n"+self.store.summary()+f"\n\nActive & queued · {len(self.tasks)}"
            rows=[[btn("📊 Analytics","stats"),btn("📡 Health","ping")],
                  [btn("🚫 Ban","ban"),btn("✅ Unban","unban")],
                  [btn("👥 Sudo list","listsudo"),btn("📋 Errors","errors")],
                  [btn("Groups","groups"),btn("Refresh","dashboard")]]
            if owner(uid):
                text+="\nMaintenance · "+("ON" if self.store.get("maintenance")=="1" else "OFF")
                text+="\nForce join · "+(self.store.get("channel") or "OFF")
                text+="\nLogger · "+(self.logger_id() or "OFF")
                text+="\nRequests/min · "+self.store.get("limit","10")
                rows.extend([[btn("Add sudo","addsudo"),btn("Remove sudo","rmsudo")],
                    [btn("📢 Broadcast","broadcast"),btn("Stop broadcast","stopcast")],
                    [btn("⚙ Maintenance","maintenance"),btn("Rate limit","limit")],
                    [btn("Force join","force"),btn("Logger","logger")],
                    [btn("Support link","support"),btn("Updates link","updates")]])
        elif op=="ping":
            ms=await self.api.ping()
            text=("KiwiAPI · "+(f"{ms:.0f} ms" if ms>=0 else "offline")+
                  f"\nCPU · {psutil.cpu_percent()}%\nRAM · {psutil.virtual_memory().percent}%\nUptime · {int((time.monotonic()-self.started)/60)} min\nRunning and queued · {len(self.tasks)}")
        elif op=="stats":
            text=self.store.summary()
        elif op=="errors":
            text="Recent errors (IST)\n"+"\n".join(datetime.fromtimestamp(r[0],IST).strftime("%d %b %H:%M")+" · "+r[1] for r in db.execute("SELECT * FROM errors ORDER BY rowid DESC LIMIT 15"))
        elif op=="groups":
            text="Recent groups\n"+"\n".join(f"{r[0]} · {r[1][:60]}" for r in db.execute("SELECT id,title FROM rooms ORDER BY seen DESC LIMIT 30"))
        elif op=="listsudo":
            text="Sudo users\n"+"\n".join(str(r[0]) for r in db.execute("SELECT id FROM users WHERE sudo=1 LIMIT 100"))
        elif op=="logger":
            text="Run /setlogger inside a private group. Use /unsetlogger to stop."
        elif op=="maintenance":
            self.store.set("maintenance",int(self.store.get("maintenance")!="1"))
            return await self.panel(m,u,edit=edit)
        elif op=="stopcast":
            if self.cast and not self.cast.done():
                self.cast.cancel()
            text="No further messages scheduled."
        elif op=="confirm":
            prev=self.preview.pop(uid,None)
            if not prev or prev[1]!=m.message_id or prev[2]<time.time():
                return await m.reply_text("Preview expired. Start again.")
            if self.cast and not self.cast.done():
                return await m.reply_text("A broadcast is already running.")
            self.cast=asyncio.create_task(self.broadcast(uid,prev[0]))
            text="Broadcast started."
        elif op=="broadcast":
            self.preview.pop(uid,None)
            self.prompts[uid]=(op,time.time()+300,chat)
            text="Send a message to preview. Only private bot chats will receive it. /cancel to exit."
        elif op in ("ban","unban","addsudo","rmsudo","force","limit","support","updates"):
            if not arg:
                self.prompts[uid]=(op,time.time()+300,chat)
                text={"force":"Send a public @channel or off. Make the bot a channel admin first.",
                      "limit":"Send a limit per minute (1 to 60).",
                      "support":"Send a public @username or t.me link.",
                      "updates":"Send a public @channel or t.me link."}.get(op,"Send a numeric Telegram user ID.")+" /cancel to exit."
            elif op in ("support","updates","force"):
                handle=arg.removeprefix("https://t.me/").strip("@/")
                if op=="force" and handle.lower()=="off":
                    self.store.set("channel","")
                elif re.fullmatch("[A-Za-z][A-Za-z0-9_]{3,31}",handle):
                    if op=="force":
                        member=await self.bot.get_chat_member("@"+handle,self.bot.id)
                        if member.status not in ("administrator","creator"):
                            return await m.reply_text("Make the bot a channel admin first.")
                        self.store.set("channel","@"+handle)
                    else:
                        self.store.set(op,"https://t.me/"+handle)
                else:
                    return await m.reply_text("Invalid username.")
                text="Setting saved."
            elif op=="limit":
                if not arg.isascii() or not arg.isdigit() or not 1<=int(arg)<=60:
                    return await m.reply_text("Choose 1 to 60.")
                self.store.set("limit",int(arg))
                text="Rate limit updated."
            else:
                if not arg.isascii() or not arg.isdigit() or not 0<int(arg)<2**53:
                    return await m.reply_text("Invalid user ID.")
                target=int(arg)
                row=db.execute("SELECT sudo FROM users WHERE id=?",(target,)).fetchone()
                if owner(target) or (row and row[0] and not owner(uid)):
                    return await m.reply_text("Protected account.")
                self.store.change(target,"sudo" if "sudo" in op else "banned",int(op in ("addsudo","ban")))
                if op=="ban":
                    self.cancel_user(target)
                text=f"{op} · {target} · saved"
                self.log("Access changed",uid,chat,text)
        else:
            return
        if edit:
            with suppress(BadRequest):
                await m.edit_text(text,reply_markup=K(rows))
        else:
            await m.reply_text(text,reply_markup=K(rows))
