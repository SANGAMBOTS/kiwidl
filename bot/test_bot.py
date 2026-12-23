import asyncio, tempfile, unittest, subprocess, zipfile, shutil
from pathlib import Path
from unittest.mock import AsyncMock, Mock, patch
from types import SimpleNamespace as Obj
import httpx
from bot import Kiwi
from language import links, interval, progress, tr, LANG, WORDS
from delivery import clip, LIMIT

class Tests(unittest.IsolatedAsyncioTestCase):
    async def test_upload_retry(self):
        from telegram.error import TimedOut
        timeout=TimedOut()
        timeout.__cause__=httpx.WriteTimeout("slow")
        sent=Obj(message_id=1,video=Obj(file_id="cached"))
        self.k.bot.send_video.side_effect=[timeout,sent]
        with patch("delivery.asyncio.sleep",new_callable=AsyncMock) as sleep:
            await self.k.deliver(self.s)
            sleep.assert_awaited_once_with(2)
        self.assertEqual(self.s["ids"],[1])
        self.assertEqual(self.k.bot.send_video.await_count,2)
        self.assertEqual(self.k.bot.send_video.await_args.kwargs["write_timeout"],600)
        self.assertEqual(self.s["attempt"],2)

    async def test_upload_limits(self):
        from telegram.error import TimedOut
        for cause,count in [(httpx.ConnectTimeout,3),(httpx.ReadTimeout,1)]:
            timeout=TimedOut()
            timeout.__cause__=cause("timeout")
            method=AsyncMock(side_effect=timeout)
            with patch("delivery.asyncio.sleep",new_callable=AsyncMock):
                with self.assertRaises(TimedOut):
                    await self.k.upload(self.s,method)
            self.assertEqual(method.await_count,count)

    async def test_album_retry_rewinds_stream(self):
        from telegram.error import RetryAfter
        from io import BytesIO
        stream=BytesIO(b"photo")
        reads=[]
        async def send(**kwargs):
            reads.append(stream.read())
            if len(reads)==1:
                raise RetryAfter(3)
        with patch("delivery.asyncio.sleep",new_callable=AsyncMock) as sleep:
            await self.k.upload(self.s,send,streams=[stream])
            sleep.assert_awaited_once_with(4)
        self.assertEqual(reads,[b"photo",b"photo"])

    async def test_queue_timeout_still_runs(self):
        from telegram.error import TimedOut
        self.m.reply_text.side_effect=TimedOut()
        self.k.bot.send_video.return_value=Obj(message_id=2,video=Obj(file_id="saved"))
        await self.k.queue(self.m,self.u,"https://www.instagram.com/reel/example/")
        await asyncio.gather(*self.k.tasks.values())
        self.k.bot.send_video.assert_awaited_once()
        self.k.bot.send_message.assert_awaited_once()
        self.assertEqual(self.k.bot.send_message.await_args.args[1],tr(self.u,"loading"))
        status=self.k.bot.send_message.return_value
        self.assertEqual(status.edit_text.await_args.args[0],tr(self.u,"upload"))
        status.delete.assert_awaited_once()
        self.assertFalse(self.k.tasks)

    async def test_queue_timeout_retains_retry(self):
        from telegram.error import TimedOut
        self.m.reply_text.side_effect=TimedOut()
        self.k.deliver=AsyncMock(side_effect=TimedOut())
        await self.k.queue(self.m,self.u,"https://www.instagram.com/reel/example/")
        await asyncio.gather(*self.k.tasks.values())
        self.k.bot.send_message.assert_awaited_once()
        kb=self.k.bot.send_message.return_value.edit_text.await_args.kwargs["reply_markup"]
        self.assertTrue(kb.inline_keyboard[0][0].callback_data.startswith("retry:"))

    async def test_status_recovery(self):
        from telegram.error import TimedOut,BadRequest
        self.m.edit_text.side_effect=[TimedOut(),BadRequest("Message is not modified")]
        await self.k.status(self.s,"Downloading")
        self.assertEqual(self.m.edit_text.await_count,2)
        self.k.bot.send_message.assert_not_awaited()
        self.m.edit_text.side_effect=BadRequest("Message to edit not found")
        await self.k.status(self.s,"Uploading")
        self.assertIs(self.s["msg"],self.k.bot.send_message.return_value)
        self.k.bot.send_message.assert_awaited_once()

    async def asyncSetUp(self):
        tmp=tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root=Path(tmp.name)
        k=self.k=Kiwi(self.root)
        self.addCleanup(k.store.db.close)
        k.bot=AsyncMock(id=90,username="Kiwi")
        self.u=k.store.user(1,True)
        self.m=AsyncMock(chat_id=1,message_id=40,text="/start")
        self.s=dict(u=self.u,chat=1,url="https://youtu.be/example",key="abc",msg=self.m,ids=[],mode="media",q="720p",kind="video",span=None)
        self.calls=[]
        def request(req):
            self.calls.append(req.url.path)
            if req.url.path.endswith("download"):
                return httpx.Response(200,json=dict(id="xyz",cancel_key="token"))
            if req.url.path.endswith("cancel"):
                assert req.headers["X-Cancel-Key"]=="token"
                return httpx.Response(200)
            if "jobs" in req.url.path:
                return httpx.Response(200,json=dict(status=self.state,extension=getattr(self,"ext",".mp4"),size_bytes=4))
            return httpx.Response(200,content=b"test")
        self.state="done"
        k.api._active_base="https://example.org"
        k.api._client=httpx.AsyncClient(transport=httpx.MockTransport(request))
        self.addAsyncCleanup(k.api._client.aclose)

    async def test_cache(self):
        self.k.bot.send_video.return_value=Obj(message_id=1,video=Obj(file_id="cached"))
        self.assertEqual(await self.k.deliver(self.s),"video")
        n=len(self.calls)
        self.assertEqual(await self.k.deliver(self.s),"cache")
        self.assertEqual(len(self.calls),n)
        self.assertEqual(self.k.bot.send_video.await_args.args[1],"cached")

    async def test_cancel(self):
        self.state="running"
        with patch("delivery.asyncio.sleep",side_effect=asyncio.CancelledError):
            with self.assertRaises(asyncio.CancelledError):
                await self.k.job(self.s)
        self.assertEqual(self.calls[-1],"/v1/jobs/xyz/cancel")

    async def test_logger(self):
        k=self.k
        m=AsyncMock(chat_id=-20)
        m.chat.type="supergroup"
        with patch("panel.OWNER_ID",1):
            await k.panel(m,dict(id=2,sudo=1),"setlogger")
            self.assertFalse(k.store.get("logger"))
            await k.panel(m,self.u,"setlogger")
            self.assertEqual(k.logger_id(),"-20")
            task=asyncio.create_task(k.logger_worker())
            await asyncio.wait_for(k.events.join(),2)
            task.cancel()
            await asyncio.gather(task,return_exceptions=True)
            k.bot.send_message.assert_awaited_once()
            await k.panel(m,self.u,"unsetlogger")
            self.assertFalse(k.logger_id())
            await k.panel(self.m,self.u)
            self.m.reply_text.assert_awaited_once()

    async def test_access(self):
        self.k.sessions["abc"]=self.s
        await self.k.action(self.m,dict(id=2,lang="en"),"delete","abc","")
        self.k.bot.delete_message.assert_not_awaited()
        with patch("panel.OWNER_ID",1):
            await self.k.panel(self.m,self.u,"ban","2")
            self.assertTrue(self.k.store.user(2)["banned"])
            await self.k.panel(self.m,self.u,"unban","2")
            self.assertFalse(self.k.store.user(2)["banned"])

    async def test_large(self):
        self.s["reuse"]=("xyz",dict(size_bytes=LIMIT+1,extension=".mp4"))
        self.assertEqual(await self.k.deliver(self.s),"link")
        self.assertFalse(self.calls)

    async def test_album(self):
        path=self.root/"slides.zip"
        with zipfile.ZipFile(path,"w") as z:
            z.writestr("01.jpg",b"photo")
            z.writestr("02.mp4",b"video")
        from telegram.error import BadRequest
        self.k.bot._post.side_effect=BadRequest("unsupported rich message")
        await self.k.album(self.s,path)
        self.assertEqual([x.type for x in self.k.bot.send_media_group.await_args.args[1]],["photo","video"])

    async def test_slideshow(self):
        path=self.root/"slides.zip"
        with zipfile.ZipFile(path,"w") as z:
            z.writestr("01.jpg",b"photo")
            z.writestr("02.mp4",b"video")
        self.k.bot._post.return_value={"message_id": 92}
        self.assertTrue(await self.k.album(self.s,path,"Summer Days"))
        data=self.k.bot._post.await_args.kwargs["data"]
        self.assertEqual(data["slide0"].filename,"Summer Days - 01.jpg")
        self.assertEqual(data["slide1"].filename,"Summer Days - 02.mp4")
        rich=data["rich_message"]
        self.assertIn("<tg-slideshow>",rich["html"])
        self.assertEqual([x["media"]["type"] for x in rich["media"]],["photo","video"])
        self.assertEqual(self.s["ids"],[92])
        self.k.bot.send_media_group.assert_not_awaited()
        self.assertEqual([b.callback_data for b in data["reply_markup"].inline_keyboard[0]],["file:abc","delete:abc"])

    async def test_instagram_single_photo(self):
        self.ext=".jpg"
        self.s["url"]="https://www.instagram.com/p/DgdKBOcSGla/?evlk=example"
        self.k.bot.send_photo.return_value=Obj(message_id=8,photo=[Obj(file_id="photo")])
        self.assertEqual(await self.k.deliver(self.s),"photo")
        self.k.bot.send_photo.assert_awaited_once()
        self.assertEqual(await self.k.deliver(self.s),"cache")
        for call in self.k.bot.send_photo.await_args_list:
            rows=call.kwargs["reply_markup"].inline_keyboard
            self.assertEqual([b.callback_data for row in rows for b in row],["file:abc","delete:abc"])
        self.k.bot.send_video.assert_not_awaited()

    async def test_restricted_post(self):
        from delivery import JobFailure
        failure = JobFailure({"status":"failed","error":"Instagram restricted access to this post."})
        with patch.object(self.k,"deliver",side_effect=failure):
            await self.k.run(self.s)
        self.assertEqual(self.m.edit_text.await_args.args[0],tr(self.u,"ig_restricted"))

    async def test_empty_reel_message(self):
        from delivery import JobFailure
        failure = JobFailure({"status":"failed","error":"Instagram returned no media after extraction."})
        with patch.object(self.k,"deliver",side_effect=failure):
            await self.k.run(self.s)
        self.assertEqual(self.m.edit_text.await_args.args[0],tr(self.u,"ig_empty"))

    async def test_fail(self):
        self.state="failed"
        await self.k.run(self.s)
        self.assertEqual(self.m.edit_text.await_args.args[0],tr(self.u,"failed"))
        self.assertEqual(self.k.store.db.execute("SELECT count(*) FROM deliveries").fetchone()[0],0)

    async def test_menu(self):
        for lang in LANG:
            u=dict(self.u,lang=lang)
            for word in WORDS:
                self.assertTrue(tr(u,word))
            await self.k.menu(self.m,u)
            await self.k.menu(self.m,u,"settings")
            self.assertIn("80%",progress(u,"Instagram","720p",dict(downloaded_bytes=8,total_bytes=10)))
            self.assertNotIn("%",progress(u,"Instagram","720p",dict(downloaded_bytes=8)))
        self.assertEqual(len(links("https://youtube.com.fake.com https://youtu.be/test https://instagram.com/p/abc")),2)
        self.assertEqual(interval("00:01 00:09"),(1,9))
        with self.assertRaises(ValueError):
            interval("10 1")

    @unittest.skipUnless(shutil.which("ffmpeg"),"needs ffmpeg")
    async def test_clip(self):
        p=self.root/"input.mp4"
        subprocess.run(["ffmpeg","-loglevel","error","-f","lavfi","-i","color=blue:s=160x120:d=3",str(p)],check=True)
        self.assertTrue((await clip(p,1,2)).exists())

    async def test_router(self):
        k=self.k
        m=self.m
        update=Obj(effective_message=m,message=m,effective_user=Obj(id=1,is_bot=False),callback_query=None)
        await k.handle(update,None)
        self.assertIn("Kiwi Downloader",m.reply_text.await_args.args[0])
        update.callback_query=AsyncMock(data="menu:1:lhi")
        await k.handle(update,None)
        self.assertEqual(k.store.user(1)["lang"],"hi")
        update.callback_query.data="menu:2:toggle"
        await k.handle(update,None)
        self.assertEqual(k.store.user(2)["original"],0)
        update.callback_query=None
        m.text="https://youtu.be/test https://instagram.com/p/test"
        k.deliver=AsyncMock(return_value="video")
        await k.handle(update,None)
        await asyncio.gather(*k.tasks.values())
        self.assertEqual(k.deliver.await_count,2)
        self.assertIn("Instagram",k.store.summary())
        with patch("panel.OWNER_ID",1):
            m.text="/broadcast"
            await k.handle(update,None)
            m.text="Test only"
            await k.handle(update,None)
            self.assertIn(1,k.preview)
            self.assertIsNone(k.cast)
            m.text="/cancel"
            await k.handle(update,None)
            self.assertNotIn(1,k.preview)

    async def test_split(self):
        self.s["mode"]="split"
        with patch("delivery.LIMIT",2):
            self.assertEqual(await self.k.deliver(self.s),"multi")
        self.assertEqual([x.args[1] for x in self.k.bot.send_document.await_args_list],[b"te",b"st"])

    async def test_document(self):
        self.s["mode"]="file"
        self.k.bot.send_document.return_value=Obj(message_id=1,document=Obj(file_id="doc"))
        self.assertEqual(await self.k.deliver(self.s),"document")
        self.k.bot.send_video.assert_not_awaited()

    async def test_worker_health(self):
        import time
        app=Obj(running=True,updater=Obj(running=True))
        k=self.k
        k.last_ok=None
        async with await asyncio.start_server(lambda r,w:k.health(app,r,w),"127.0.0.1",0) as server:
            port=server.sockets[0].getsockname()[1]
            async with httpx.AsyncClient(base_url=f"http://127.0.0.1:{port}",trust_env=False) as c:
                self.assertEqual((await c.get("/v1/health")).status_code,503)
                k.last_ok=time.monotonic()
                self.assertEqual((await c.get("/v1/health")).json(),{"status":"ok"})
                self.assertEqual((await c.head("/v1/health")).status_code,200)
                self.assertEqual((await c.get("/other")).status_code,404)
                self.assertEqual((await c.post("/health")).status_code,405)
                app.updater.running=False
                self.assertEqual((await c.get("/health")).status_code,503)
                app.updater.running=True
                k.last_ok-=100
                self.assertEqual((await c.get("/v1/health")).status_code,503)

    async def test_logger_command(self):
        k=self.k
        m=AsyncMock(chat_id=-20,sender_chat=None,text="/setlogger@Kiwi")
        m.chat.type="supergroup"
        m.chat.title="Staff"
        update=Obj(message=m,effective_message=m,effective_user=Obj(id=1,is_bot=False),callback_query=None)
        with patch("panel.OWNER_ID",0):
            await k.handle(update,None)
            self.assertIn("OWNER_ID",m.reply_text.await_args.args[0])
        with patch("panel.OWNER_ID",2):
            await k.handle(update,None)
            self.assertIn("owner only",m.reply_text.await_args.args[0])
        self.assertFalse(k.store.get("logger"))
        with patch("panel.OWNER_ID",1):
            m.sender_chat=Obj(id=-20)
            update.effective_user.is_bot=True
            await k.handle(update,None)
            self.assertIn("personal account",m.reply_text.await_args.args[0])
            self.assertFalse(k.store.get("logger"))
            m.sender_chat=None
            update.effective_user.is_bot=False
            await k.handle(update,None)
            self.assertEqual(k.logger_id(),"-20")
            m.text="/unsetlogger"
            await k.handle(update,None)
            self.assertFalse(k.logger_id())
            m.chat_id=1
            m.text="/botstatus"
            await k.handle(update,None)
            self.assertIn("Access: Owner",m.reply_text.await_args.args[0])

    async def test_native_button_styles(self):
        from delivery import button
        from language import styled_button
        for action,style in (("delete","danger"),("cancel","danger"),("file","success"),("song","primary")):
            payload=button(self.s,action).to_dict()
            self.assertEqual(payload["style"],style)
            self.assertEqual(payload["callback_data"],action+":abc")
        self.assertEqual(styled_button("Ban",callback_data="admin:ban").style,"danger")
        await self.k.menu(self.m,self.u,"settings")
        keyboard=self.m.reply_text.await_args.kwargs["reply_markup"].inline_keyboard
        self.assertEqual(keyboard[0][0].style,"success")
        self.assertEqual(keyboard[0][1].style,"primary")

    async def test_detailed_activity(self):
        k=self.k
        k.store.set("logger","-99")
        async def deliver(s):
            await asyncio.sleep(0)
            s["size"]=2*1048576
            return "cache"
        k.deliver=deliver
        async def send(uid):
            m=AsyncMock(chat_id=uid,text="secret text https://instagram.com/p/private"+str(uid))
            actor=Obj(id=uid,is_bot=False,full_name="User "+str(uid),username="person"+str(uid))
            await k.handle(Obj(effective_message=m,message=m,effective_user=actor,callback_query=None),None)
        await asyncio.gather(send(7),send(8))
        await asyncio.gather(*k.tasks.values())
        logs=[]
        while not k.events.empty():
            _,body=k.events.get_nowait()
            logs.append(body)
            self.assertNotIn("secret text",body)
            self.assertNotIn("instagram.com",body)
            self.assertIn("IST",body)
            self.assertLessEqual(len(body),600)
        for uid in (7,8):
            completed=[x for x in logs if "Completed" in x and f"Private · {uid}" in x]
            self.assertEqual(len(completed),1)
            for label in (f"@person{uid}","2.00 MiB","cache","Elapsed","Instagram"):
                self.assertIn(label,completed[0])

    async def test_alive_once_after_telegram_ready(self):
        from telegram.error import NetworkError
        k=self.k
        k.store.set("logger","-99")
        app=Obj(running=True,updater=Obj(running=True))
        with patch("bot.TEMP_DIR",self.root):
            for _ in range(2):
                k.last_ok=None
                k.bot.get_me.side_effect=[NetworkError("offline"),True,True]
                ticks=[]
                async def tick(delay):
                    ticks.append(k.events.qsize())
                    if len(ticks)==3:
                        raise asyncio.CancelledError()
                with patch("bot.asyncio.sleep",tick):
                    with self.assertRaises(asyncio.CancelledError):
                        await k.heartbeat(app)
                self.assertEqual(ticks,[0,1,1])
                target,text=k.events.get_nowait()
                self.assertEqual(target,"-99")
                self.assertIn("Bot Alive",text)
                self.assertIn("@Kiwi",text)

    async def test_post_filenames(self):
        k=self.k
        k.api.get_media_info=AsyncMock()
        for ext, mode, method in [(".mp4","media","video"),(".jpg","media","photo"),(".png","file","document"),(".zip","file","document")]:
            s=dict(self.s,url="https://instagram.com/p/test"+ext[1:]+"/",mode=mode,
                   reuse=("xyz",dict(extension=ext,size_bytes=4,title="Summer / Travel")))
            sender=getattr(k.bot,"send_"+method)
            obj=Obj(file_id="id")
            sender.return_value=Obj(message_id=9,video=obj,photo=[obj],document=obj)
            await k.deliver(s)
            self.assertEqual(sender.await_args.kwargs["filename"],"Summer - Travel"+ext)
        k.api.get_media_info.assert_not_awaited()

    async def test_missing_title(self):
        self.k.api.get_media_info=AsyncMock(return_value=None)
        self.s["url"]="https://instagram.com/p/ABC123/?token=secret"
        _,name=await self.k.labels(self.s,{},'attachment; filename="kiwi.png"',".png")
        self.assertEqual(name,"Instagram - ABC123.png")

    async def test_audio_title(self):
        k=self.k
        s=self.s
        s.update(kind="audio",q="mp3",reuse=("xyz",dict(extension=".mp3",size_bytes=4)))
        old=k.store.cache_key(k.bot.id,s["url"],"mp3",["media","audio"],None)
        k.store.remember(old,"old-kiwi","audio")
        k.api.get_media_info=AsyncMock(return_value={"title":"Dilnashin | Slowed / Reverb"})
        k.bot.send_audio.return_value=Obj(message_id=1,audio=Obj(file_id="named"))
        self.assertEqual(await k.deliver(s),"audio")
        args=k.bot.send_audio.await_args.kwargs
        self.assertEqual(args["title"],"Dilnashin | Slowed / Reverb")
        self.assertEqual(args["filename"],"Dilnashin - Slowed - Reverb.mp3")
        self.assertEqual(await k.deliver(s),"cache")
        self.assertEqual(k.bot.send_audio.await_args.args[1],"named")
        k.api.get_media_info.assert_awaited_once()
        s["mode"]="file"
        k.bot.send_document.return_value=Obj(message_id=2,document=Obj(file_id="file"))
        await k.deliver(s)
        self.assertEqual(k.bot.send_document.await_args.kwargs["filename"],args["filename"])
        for call in [*k.bot.send_audio.await_args_list,k.bot.send_document.await_args]:
            rows=call.kwargs["reply_markup"].inline_keyboard
            self.assertEqual([[b.callback_data for b in row] for row in rows],
                             [["file:abc","delete:abc"]])
            self.assertEqual([b.style for b in rows[0]],["success","danger"])

    def test_audio_fallback(self):
        from delivery import audio_labels
        self.assertEqual(audio_labels(None,"attachment; filename*=utf-8''My%20Track.mp3",".mp3"),("My Track","My Track.mp3"))
        self.assertEqual(audio_labels(None,"",".mp3"),("Audio","Audio.mp3"))

    async def test_conflict_and_logger_status(self):
        from telegram.error import Conflict
        k=self.k
        with patch.dict("os.environ",{"LOGGER_GROUP_ID":" -100123 "}):
            self.assertEqual(k.logger_id(),"-100123")
            ctx=Obj(error=Conflict("private exception text"))
            await k.error(None,ctx)
            await k.error(None,ctx)
            self.assertEqual(k.events.qsize(),1)
            self.assertNotIn("private exception text",k.events.get_nowait()[1])
            self.m.text="/botstatus"
            update=Obj(message=self.m,effective_message=self.m,effective_user=Obj(id=1,is_bot=False),callback_query=None)
            with patch("panel.OWNER_ID",1):
                await k.handle(update,None)
                self.assertIn("-100123",self.m.reply_text.await_args.args[0])
            with patch("panel.OWNER_ID",2):
                await k.handle(update,None)
                self.assertNotIn("-100123",self.m.reply_text.await_args.args[0])
            k.store.set("logger","")
            self.assertFalse(k.logger_id())

    async def test_group_command_routing(self):
        k=self.k
        m=AsyncMock(chat_id=-77,sender_chat=None,caption=None)
        m.chat.title="Test group"
        m.reply_to_message.text="https://youtu.be/example"
        update=Obj(message=m,effective_message=m,effective_user=Obj(id=42,is_bot=False),callback_query=None)
        k.queue=AsyncMock()
        k.prompts[42]=("trim:test",9999999999,-77)
        for text in ("/play", "/id", "/play https://youtu.be/example", "/song@MusicBot test",
                     "/start@OtherBot", "/ban@GroupHelp 42", "/botstatus", "/unknown@Kiwi"):
            m.text=text
            await k.handle(update,None)
        m.reply_text.assert_not_awaited()
        k.queue.assert_not_awaited()
        self.assertNotIn(42,k.rate)
        self.assertIn(42,k.prompts)
        k.prompts.clear()
        m.text="/help@Kiwi"
        await k.handle(update,None)
        m.reply_text.assert_awaited_once()
        m.text="/extract"
        await k.handle(update,None)
        self.assertEqual(k.queue.await_args.args[3],"audio")
        m.text="https://youtu.be/example"
        await k.handle(update,None)
        self.assertEqual(k.queue.await_count,2)
