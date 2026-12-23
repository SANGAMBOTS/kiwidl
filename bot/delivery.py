import httpx
from telegram.error import NetworkError, RetryAfter, TimedOut
import asyncio, tempfile, zipfile, shutil
from pathlib import Path
from email.message import Message
import re
import unicodedata
from contextlib import ExitStack, suppress
from language import styled_button as B
from telegram import InlineKeyboardMarkup as K, InputMediaVideo, InputMediaPhoto, InputFile
from telegram.error import TelegramError, BadRequest
from config import TEMP_DIR
from language import tr, progress, platform

LIMIT=45*1024**2
MAX=1024**3

def usable_title(value):
    value = " ".join(str(value or "").split())
    if value.lower() in {"kiwi","kiwi_media","youtube video","untitled media","source","album","clip","download"}:
        return ""
    if re.fullmatch(r"(?:ig_|reel_|download - ).*|\d{1,3}", value, re.I):
        return ""
    return value


def media_labels(title, disposition, ext, fallback):
    header=Message()
    header["Content-Disposition"]=disposition
    original=Path(header.get_filename() or "").stem
    title=usable_title(title) or usable_title(original) or fallback
    title="".join(c for c in title if c.isprintable())[:128].strip() or fallback
    stem=re.sub(r'[\\/:*?"<>|]+', " - ", title)
    stem=" ".join(stem.split()).encode("utf8")[:180].decode("utf8","ignore").strip(" .-")
    if re.fullmatch(r"CON|PRN|AUX|NUL|COM\d|LPT\d",stem,re.I):
        stem="_"+stem
    return title,(stem or fallback)+ext


def audio_labels(title, disposition, ext):
    return media_labels(title, disposition, ext, "Audio")


def compact_controls(s):
    return K([[button(s, "file"), button(s, "delete")]])


def button(s,name):
    return B(tr(s['u'],name),callback_data=name+':'+s['key'])

async def clip(src,start,end):
    out=src.with_name("clip.mp4")
    proc=await asyncio.create_subprocess_exec("ffmpeg","-nostdin","-loglevel","error","-y","-ss",str(start),"-i",str(src),"-t",str(end-start),"-map","0:v:0","-map","0:a:0?","-c:v","libx264","-preset","veryfast","-crf","18","-threads","2","-c:a","aac","-movflags","+faststart",str(out))
    try:
        if await asyncio.wait_for(proc.wait(),300) or out.stat().st_size<1024:
            raise ValueError()
    finally:
        if proc.returncode is None:
            proc.kill()
            await proc.wait()
    return out

class JobFailure(RuntimeError):
    """Only expose known labels, never raw upstream URLs or credentials."""
    def __init__(self, info):
        error = str(info.get("error") or "").lower()
        reason = "Download job failed"
        self.message_key = "failed"
        if error == "instagram restricted access to this post.":
            reason = "Instagram access restricted"
            self.message_key = "ig_restricted"
        elif error == "instagram returned no media after extraction.":
            reason = "Instagram returned no media"
            self.message_key = "ig_empty"
        elif error == "video download failed.":
            reason = "Video download failed"
        elif info.get("status") == "cancelled":
            reason = "Download cancelled"
        elif "complete video with audio" in error:
            reason = "No verified video with audio"
        elif "no media files" in error:
            reason = "No media found"
        elif "login required" in error or "private account" in error:
            reason = "Source requires access"
        super().__init__(reason)


class Delivery:
    async def upload(self, s, method, *args, streams=(), **kwargs):
        """Retry only the current Telegram request, never previously sent parts."""
        s["stage"]="Telegram upload"
        for attempt in range(1,4):
            s["attempt"]=attempt
            try:
                return await method(*args, write_timeout=600, read_timeout=120,
                                    connect_timeout=30, pool_timeout=30, **kwargs)
            except RetryAfter as exc:
                delay=exc.retry_after
                if hasattr(delay,"total_seconds"):
                    delay=delay.total_seconds()
                if attempt==3 or delay>120:
                    raise
                delay+=1
                reason="RetryAfter"
            except NetworkError as exc:
                # A read timeout may mean Telegram accepted the message already.
                if attempt==3 or not isinstance(exc.__cause__, (
                    httpx.ConnectError, httpx.ConnectTimeout, httpx.PoolTimeout,
                    httpx.WriteTimeout, httpx.WriteError
                )):
                    raise
                reason=type(exc.__cause__).__name__
                delay=2**attempt
            self.log("Retry upload",s["u"]["id"],s["chat"],
                     f"#{s['key'][:8]} · {reason} · attempt {attempt+1}/3 in {delay}s")
            await asyncio.sleep(delay)
            for stream in streams:
                stream.seek(0)

    async def status(self,s,text,rows=None):
        markup=K(rows or [[button(s,"cancel")]])
        msg=s.get("msg")
        try:
            if msg is not None:
                for attempt in range(2):
                    try:
                        await msg.edit_text(text,reply_markup=markup,read_timeout=15,write_timeout=15)
                        return
                    except TimedOut:
                        if attempt:
                            raise
                    except BadRequest as exc:
                        reason=str(exc).lower()
                        if "message is not modified" in reason:
                            return
                        if "message to edit not found" not in reason and "message can't be edited" not in reason:
                            raise
                        s["msg"]=None
                        break
            # Recover the progress UI even when the queued acknowledgement was lost.
            s["msg"]=await self.bot.send_message(s["chat"],text,reply_markup=markup,
                                                 message_thread_id=s.get("thread"),read_timeout=20)
        except TelegramError as exc:
            self.log("Status update failed",s["u"]["id"],s["chat"],
                     f"#{s['key'][:8]} - {type(exc.__cause__ or exc).__name__}")

    async def job(self,s):
        api=self.api
        c=await api.get_client()
        base=await api.get_base_url()
        source=platform(s['url'])
        r=await c.post(base+"/v1/download",headers=api.headers,json=dict(url=s['url'],type=s['kind'],quality=s['q'],album=not s["span"] and source=="Instagram" and "/p/" in s['url']))
        r.raise_for_status()
        data=r.json()
        jid=data['id']
        url=base+"/v1/jobs/"+jid
        try:
            async with asyncio.timeout(600):
                while True:
                    res=await c.get(url,headers=api.headers)
                    res.raise_for_status()
                    info=res.json()
                    if info['status']=="done":
                        return jid,info
                    if info['status'] in ("failed","cancelled","error"):
                        raise JobFailure(info)
                    await self.status(s,progress(s['u'],source,s['q'],info,s['kind']))
                    await asyncio.sleep(2.5)
        except (Exception,asyncio.CancelledError):
            if data.get("cancel_key"):
                with suppress(Exception):
                    await c.post(url+"/cancel",headers={**api.headers,"X-Cancel-Key":data["cancel_key"]},timeout=5)
            raise

    async def labels(self, s, info, disposition, ext):
        title=usable_title(info.get("title"))
        if not title:
            with suppress(TimeoutError, OSError, ValueError):
                metadata=await asyncio.wait_for(self.api.get_media_info(s["url"]), 6)
                title=(metadata or {}).get("title")
        source=platform(s["url"]) or "Media"
        from urllib.parse import urlsplit, parse_qs
        url=urlsplit(s["url"])
        ident=parse_qs(url.query).get("v",[url.path.rstrip("/").split("/")[-1]])[0]
        ident=re.sub("[^a-zA-Z0-9_-]", "", ident)[:36] or s["key"][:8]
        return media_labels(title,disposition,ext,f"{source} - {ident}")

    async def slideshow(self, s, items):
        slides, tags, streams = [], [], []
        payload = {"chat_id": s["chat"], "reply_markup": compact_controls(s)}
        with ExitStack() as stack:
            for n, path in enumerate(items):
                key = f"slide{n}"
                kind = "video" if path.suffix == ".mp4" else "photo"
                tag = "video" if kind == "video" else "img"
                tags.append(f'<{tag} src="tg://{kind}?id={key}"/>')
                slides.append({"id": key, "media": {"type": kind, "media": "attach://" + key}})
                streams.append(stack.enter_context(path.open("rb")))
                payload[key] = InputFile(streams[-1],
                                         filename=path.name, read_file_handle=False)
            payload["rich_message"] = {
                "html": "<tg-slideshow>" + "".join(tags) + "</tg-slideshow>",
                "media": slides,
            }
            # PTB 22.8 has no typed sendRichMessage method.
            result = await self.upload(s,self.bot._post,"sendRichMessage",data=payload,streams=streams)
        s["ids"].append(result["message_id"])

    async def album(self,s,path,stem="Album"):
        with zipfile.ZipFile(path) as z:
            slides=z.infolist()
            if not 1<=len(slides)<=20 or sum(i.file_size for i in slides)>MAX:
                raise ValueError()
            items=[]
            for n,i in enumerate(slides):
                ext=Path(i.filename).suffix.lower()
                if ext not in (".jpg",".jpeg",".png",".mp4",".webp") or i.file_size>LIMIT:
                    raise ValueError()
                dest=path.with_name(f"{stem} - {n+1:02d}{ext}")
                with z.open(i) as src,dest.open("wb") as out:
                    shutil.copyfileobj(src,out)
                items.append(dest)
            if len(items) > 1 and sum(i.file_size for i in slides) <= LIMIT:
                try:
                    await self.slideshow(s, items)
                    return True
                except BadRequest:
                    # Only retry a rejected upload, never an ambiguous timeout.
                    pass
            for n in range(0,len(items),10):
                with ExitStack() as stack:
                    group,streams=[],[]
                    for p in items[n:n+10]:
                        streams.append(stack.enter_context(p.open("rb")))
                        f=InputFile(streams[-1],filename=p.name,read_file_handle=False)
                        group.append((InputMediaVideo if p.suffix==".mp4" else InputMediaPhoto)(f))
                    if len(group)>1:
                        msgs=await self.upload(s,self.bot.send_media_group,s["chat"],group,streams=streams)
                    else:
                        method=self.bot.send_video if isinstance(group[0],InputMediaVideo) else self.bot.send_photo
                        msgs=[await self.upload(s,method,s["chat"],group[0].media,streams=streams)]
                    s["ids"].extend(m.message_id for m in msgs)

    async def deliver(self,s):
        u=s["u"]
        mode=s["mode"]
        variant=[mode,s["kind"],"source-title-v2"]
        key=self.store.cache_key(self.bot.id,s["url"],s["q"],variant,s["span"])
        title=filename=None
        rows = [("file", "delete")]
        if s["kind"] != "audio":
            rows = [("audio", "song"), ("anime", "transcript"), *rows, ("trim",)]
        controls = K([[button(s, action) for action in row] for row in rows])
        async def send(media,file):
            markup = compact_controls(s) if media=="photo" or (media=="document" and platform(s["url"])=="Instagram") else controls
            options={}
            if filename:
                options["filename"]=filename
                if media=="audio":
                    options["title"]=title
            msg=await self.upload(s,getattr(self.bot,"send_"+media),s["chat"],file,reply_markup=markup,**options)
            s["ids"].append(msg.message_id)
            return msg
        cached=self.store.cached(key)
        if cached:
            await self.status(s,tr(u,"upload"))
            try:
                msg=await send(cached[1],cached[0])
                obj=msg.photo[-1] if cached[1]=="photo" else getattr(msg,cached[1])
                s["size"]=getattr(obj,"file_size",None)
                return "cache"
            except BadRequest:
                await self.status(s,tr(u,"loading"))
        s.pop("attempt",None)
        s["stage"]="Download job"
        jid,info=s.get("reuse") or await self.job(s)
        ext=info.get("extension") or (".mp3" if s["kind"]=="audio" else ".mp4")
        if ext not in (".mp4",".webm",".zip",".mp3",".m4a",".png",".jpg",".jpeg",".webp",".mov",".mkv"):
            raise ValueError()
        size=s["size"]=info.get("size_bytes",0)
        if size>MAX or (size>LIMIT and mode!="split" and not s["span"] and not (ext==".zip" and mode=="media")):
            if s["span"]:
                raise ValueError()
            s["reuse"]=(jid,info)
            rows=[[B(tr(u,"direct"),style="success",url=self.api.base_url+"/v1/files/"+jid)]]
            if size<=MAX:
                rows.append([button(s,"split")])
            rows.append([button(s,"delete")])
            await self.status(s,tr(u,"large"),rows)
            return "link"
        with tempfile.TemporaryDirectory(dir=TEMP_DIR) as folder:
            path=Path(folder)/("kiwi"+ext)
            s["stage"]="Fetch file"
            client=await self.api.get_client()
            async with client.stream("GET",(await self.api.get_base_url())+"/v1/files/"+jid,headers=self.api.headers) as r:
                r.raise_for_status()
                disposition=r.headers.get("content-disposition","")
                with path.open("wb") as out:
                    async for chunk in r.aiter_bytes(262144):
                        if out.tell()+len(chunk)>MAX:
                            raise ValueError()
                        out.write(chunk)
            if not path.stat().st_size or (size and path.stat().st_size!=size):
                raise ValueError()
            s["stage"]="Prepare media"
            if s["span"]:
                path=await clip(path,*s["span"])
                ext=".mp4"
            title,filename=await self.labels(s,info,disposition,ext)
            s["size"]=path.stat().st_size
            await self.status(s,tr(u,"upload"))
            if ext==".zip" and mode=="media":
                if await self.album(s,path,Path(filename).stem):
                    return "slideshow"
                controls = compact_controls(s)
            elif path.stat().st_size>LIMIT:
                with path.open("rb") as f:
                    n=1
                    while part:=f.read(LIMIT):
                        msg=await self.upload(s,self.bot.send_document,s["chat"],part,filename=f"{filename or path.name}.{n:03}")
                        s["ids"].append(msg.message_id)
                        n+=1
            else:
                media="document" if mode=="file" else "photo" if ext in (".jpg",".png",".jpeg") else s["kind"] if ext in (".mp4",".mp3",".m4a") else "document"
                try:
                    msg=await send(media,path)
                except BadRequest:
                    media="document"
                    msg=await send(media,path)
                obj=msg.photo[-1] if media=="photo" else getattr(msg,media)
                self.store.remember(key,obj.file_id,media)
                return media
            await self.status(s,tr(u,"ready"),controls.inline_keyboard)
            return "multi"
