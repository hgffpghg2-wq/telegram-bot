import unittest
from types import SimpleNamespace as S
from unittest.mock import AsyncMock,patch
import tempfile
from pathlib import Path
import main
from orders import Store

class BotTest(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self.tmp=tempfile.TemporaryDirectory()
        main.store=Store(str(Path(self.tmp.name)/"db.sqlite3"),database_url="")
        main.store.init()
        self.user=S(id=42,full_name="Test User")
        self.chat=S(id=42,type="private")
        self.q=S(data="",answer=AsyncMock(),edit_message_text=AsyncMock(),edit_message_caption=AsyncMock(),message=S(photo=[],reply_text=AsyncMock()))
        self.u=S(callback_query=self.q,effective_user=self.user,effective_chat=self.chat)
        self.ctx=S(user_data={},bot=S(send_message=AsyncMock(),send_photo=AsyncMock()))
    async def asyncTearDown(self): self.tmp.cleanup()
    async def test_nonadmin(self):
        self.q.data="adm:approve:"+"A"*16
        await main.buttons(self.u,self.ctx)
        self.q.answer.assert_awaited_once_with("غير مصرح.",show_alert=True)
        self.ctx.bot.send_message.assert_not_awaited()
    async def test_stale_button(self):
        self.q.data="paycash:"+"A"*16
        await main.buttons(self.u,self.ctx)
        self.assertEqual(self.ctx.user_data,{})
        self.q.answer.assert_awaited_once_with("انتهت صلاحية هذا الزر. ابدأ طلباً جديداً.",show_alert=True)
    async def test_transfer_photo_edit(self):
        self.user.id=main.ADMIN_ID
        oid="A"*16
        main.store.create(oid,42,42,"Test","nat_35",1,"transfer","fake_photo")
        self.q.message.photo=[object()]
        self.q.data="adm:approve:"+oid
        await main.buttons(self.u,self.ctx)
        self.q.edit_message_caption.assert_awaited_once()
        self.q.edit_message_text.assert_not_awaited()
        self.assertEqual(main.store.get(oid)["status"],"approved")
    async def test_health(self):
        with patch.object(main,"application",None):
            self.assertEqual(main.app_web.test_client().get("/health").status_code,503)
        with patch.object(main,"application",S(running=True,updater=S(running=True))):
            self.assertEqual(main.app_web.test_client().get("/health").status_code,200)
    async def test_full_order(self):
        self.q.data="pkg:nat_35"
        await main.buttons(self.u,self.ctx)
        msg=S(text="7",reply_text=AsyncMock(),photo=[],location=None)
        await main.messages(S(message=msg,effective_chat=self.chat,effective_user=self.user),self.ctx)
        oid=self.ctx.user_data["oid"]
        self.q.data="confirm:"+oid
        await main.buttons(self.u,self.ctx)
        self.q.data="paycash:"+oid
        await main.buttons(self.u,self.ctx)
        msg.text="07700000000"
        await main.messages(S(message=msg,effective_chat=self.chat,effective_user=self.user),self.ctx)
        msg.text="test address"
        await main.messages(S(message=msg,effective_chat=self.chat,effective_user=self.user),self.ctx)
        self.assertEqual(main.store.get(oid)["total"],245000)
        self.assertEqual(main.store.get(oid)["phone"],"07700000000")
        self.assertEqual(self.ctx.user_data,{})
    async def test_admin_requires_private_chat(self):
        self.user.id=main.ADMIN_ID; self.chat.type="group"
        self.assertFalse(main.is_admin(self.u))

    async def test_webhook_rejects_invalid_secret(self):
        with patch.object(main,"webhook_secret","test-secret"):
            client=main.app_web.test_client()
            self.assertEqual(client.post("/telegram/webhook",json={"update_id":1}).status_code,403)
            self.assertEqual(client.post("/telegram/webhook",json={"update_id":1},headers={"X-Telegram-Bot-Api-Secret-Token":"wrong"}).status_code,403)

    async def test_webhook_retries_until_ready(self):
        with patch.object(main,"webhook_secret","test-secret"), patch.object(main,"webhook_ready",False):
            result=main.app_web.test_client().post("/telegram/webhook",json={"update_id":1},headers={"X-Telegram-Bot-Api-Secret-Token":"test-secret"})
            self.assertEqual(result.status_code,503)

    async def test_webhook_health_when_ready(self):
        with patch.object(main,"application",S(running=True,updater=S(running=False))), patch.object(main,"webhook_ready",True):
            self.assertEqual(main.app_web.test_client().get("/health").status_code,200)

    async def test_webhook_enqueues_update(self):
        import asyncio
        import threading
        from unittest.mock import Mock
        loop=asyncio.get_running_loop()
        queue=asyncio.Queue()
        fake=S(running=True,bot=Mock(),update_queue=queue)
        def post():
            return main.app_web.test_client().post("/telegram/webhook",json={"update_id":123},headers={"X-Telegram-Bot-Api-Secret-Token":"test-secret"})
        with patch.object(main,"webhook_secret","test-secret"), patch.object(main,"webhook_ready",True), patch.object(main,"webhook_loop",loop), patch.object(main,"application",fake):
            response=await asyncio.to_thread(post)
            self.assertEqual(response.status_code,200)
            self.assertEqual(queue.get_nowait().update_id,123)

    async def test_phone_normalization(self):
        self.assertEqual(main.normalize_phone("+964 770 000 0000"), "07700000000")
        self.assertEqual(main.normalize_phone("٠٧٧٠٠٠٠٠٠٠٠"), "07700000000")
        self.assertIsNone(main.normalize_phone("12345"))
        self.assertIsNone(main.normalize_phone("0770000000x"))

    async def test_cash_phone_required(self):
        self.ctx.user_data.update(step="phone",payment="cash")
        msg=S(text="invalid",reply_text=AsyncMock(),photo=[],location=None)
        await main.messages(S(message=msg,effective_chat=self.chat,effective_user=self.user),self.ctx)
        self.assertEqual(self.ctx.user_data["step"],"phone")
        self.assertNotIn("phone",self.ctx.user_data)

    async def test_transfer_shows_qr(self):
        self.ctx.user_data.update(step="payment",oid="A"*16,quantity=1,package="nat_35")
        self.q.data="paytransfer:"+"A"*16
        self.q.message.reply_photo=AsyncMock()
        with patch.object(main,"payment_photo",return_value=b"test-image"):
            await main.buttons(self.u,self.ctx)
        self.q.message.reply_photo.assert_awaited_once()
        self.assertEqual(self.ctx.user_data["step"],"detail")
