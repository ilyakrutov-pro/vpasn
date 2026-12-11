#!/usr/bin/env python3
"""Telegram subscription manager for recent MHSanaei/3x-ui API."""
import asyncio
import json
import logging
import os
import re
import secrets
import sqlite3
import time
from contextlib import contextmanager
from pathlib import Path
from urllib.parse import quote

import httpx
from telegram import Update, InlineKeyboardButton, InlineKeyboardMarkup
from telegram.ext import Application, CallbackQueryHandler, CommandHandler, ContextTypes

LOG = logging.getLogger("vless-manager")
TOKEN = os.environ["BOT_TOKEN"]
ADMINS = {int(x.strip()) for x in os.environ["ADMIN_IDS"].split(",") if x.strip()}
PUBLIC = os.environ["PUBLIC_BASE_URL"].rstrip("/")
API = os.environ["PANEL_API_BASE"].rstrip("/")
PANEL_USER = os.environ["PANEL_USERNAME"]
PANEL_PASSWORD = os.environ["PANEL_PASSWORD"]
INBOUND_ID = int(os.environ["INBOUND_ID"])
DB_PATH = Path(os.environ.get("DATABASE_PATH", "/var/lib/vless-manager/state.sqlite3"))
DEFAULT_QUOTA_GB = float(os.environ.get("DEFAULT_QUOTA_GB", "20"))
DEFAULT_DAYS = int(os.environ.get("DEFAULT_DAYS", "30"))
TLS_VERIFY = os.environ.get("PANEL_TLS_VERIFY", "true").lower() == "true"
UUID_RE = re.compile(r"^[0-9a-fA-F]{8}-[0-9a-fA-F]{4}-[1-8][0-9a-fA-F]{3}-[89abAB][0-9a-fA-F]{3}-[0-9a-fA-F]{12}$")
EMAIL_RE = re.compile(r"^[A-Za-z0-9_.@+-]{1,80}$")
GB = 1024 ** 3


@contextmanager
def db():
    DB_PATH.parent.mkdir(parents=True, exist_ok=True)
    conn = sqlite3.connect(DB_PATH, timeout=15)
    conn.row_factory = sqlite3.Row
    conn.execute("PRAGMA journal_mode=WAL")
    conn.execute("PRAGMA foreign_keys=ON")
    try:
        yield conn
        conn.commit()
    except Exception:
        conn.rollback()
        raise
    finally:
        conn.close()


def init_db():
    with db() as c:
        c.executescript("""
        CREATE TABLE IF NOT EXISTS requests (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            telegram_id INTEGER NOT NULL,
            username TEXT,
            display_name TEXT NOT NULL,
            status TEXT NOT NULL DEFAULT 'pending' CHECK(status IN ('pending','approved','rejected')),
            created_at INTEGER NOT NULL,
            decided_at INTEGER,
            decided_by INTEGER,
            email TEXT UNIQUE,
            uuid TEXT UNIQUE,
            sub_id TEXT UNIQUE
        );
        CREATE INDEX IF NOT EXISTS idx_requests_tg ON requests(telegram_id,status);
        CREATE INDEX IF NOT EXISTS idx_requests_pending ON requests(status,created_at);
        CREATE TABLE IF NOT EXISTS quota_audit (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            actor_id INTEGER NOT NULL,
            target TEXT NOT NULL,
            delta_bytes INTEGER NOT NULL,
            old_total_bytes INTEGER NOT NULL,
            new_total_bytes INTEGER NOT NULL,
            created_at INTEGER NOT NULL
        );
        """)


class Panel:
    def __init__(self):
        self.client = httpx.AsyncClient(base_url=API, timeout=httpx.Timeout(20), verify=TLS_VERIFY)
        self.lock = asyncio.Lock()
        self.logged_in = False

    async def close(self):
        await self.client.aclose()

    async def request(self, method, path, **kwargs):
        async with self.lock:
            for attempt in range(2):
                if not self.logged_in:
                    r = await self.client.post("/login", data={"username": PANEL_USER, "password": PANEL_PASSWORD})
                    r.raise_for_status()
                    payload = r.json()
                    if not payload.get("success"):
                        raise RuntimeError("Не удалось войти в панель 3x-ui: " + str(payload.get("msg", "ошибка API")))
                    self.logged_in = True
                r = await self.client.request(method, path, **kwargs)
                if r.status_code not in (401, 403):
                    break
                self.logged_in = False
            else:
                r.raise_for_status()
            r.raise_for_status()
            payload = r.json()
            if not payload.get("success"):
                raise RuntimeError(str(payload.get("msg") or "3x-ui API вернул success=false"))
            return payload.get("obj")

    async def add_client(self, email, tg_id, quota_bytes, expiry_ms, sub_id):
        # Official API request body wraps the create request in `data`.
        await self.request("POST", "/panel/api/clients/add", json={"data": json.dumps({
            "inboundIds": [INBOUND_ID],
            "client": {"email": email, "tgId": str(tg_id), "totalGB": quota_bytes,
                       "expiryTime": expiry_ms, "limitIp": 0, "flow": "xtls-rprx-vision",
                       "subId": sub_id, "enable": True}
        })})
        # New API may return client directly or an operation envelope. Read canonical record back.
        record = await self.request("GET", "/panel/api/clients/get/" + quote(email, safe=""))
        return record

    async def client_by_email(self, email):
        return await self.request("GET", "/panel/api/clients/get/" + quote(email, safe=""))

    async def clients_by_telegram(self, tg_id):
        return await self.request("GET", f"/panel/api/clients/get/tgId/{int(tg_id)}") or []

    async def clients_by_subid(self, subid):
        return await self.request("GET", "/panel/api/clients/get/subId/" + quote(subid, safe="")) or []

    async def clients(self):
        return await self.request("GET", "/panel/api/clients/list") or []

    async def traffic_by_email(self, email):
        return await self.request("GET", "/panel/api/clients/traffic/" + quote(email, safe=""))

    async def links(self, email):
        return await self.request("GET", "/panel/api/clients/subLinks/" + quote(email, safe="")) or []

    async def quota_update(self, email, new_total):
        return await self.request("POST", "/panel/api/clients/update/" + quote(email, safe=""),
                                  json={"totalGB": int(new_total)})


panel = Panel()


def admin(update):
    return bool(update.effective_user and update.effective_user.id in ADMINS)


async def require_admin(update):
    if not admin(update):
        await update.effective_message.reply_text("Команда доступна только администратору.")
        return False
    return True


def stat_values(record):
    traffic = record.get("traffic") or {}
    used = int(traffic.get("up", 0) or 0) + int(traffic.get("down", 0) or 0)
    client = record.get("client") or record
    return client, used, int(client.get("totalGB", 0) or 0)


def subscription_url(subid):
    # 3x-ui subPath is set in SUB_PATH; the same path must be proxied by nginx.
    path = os.environ.get("SUB_PATH", "sub").strip("/")
    return f"{PUBLIC}/{path}/{quote(subid, safe='')}"


async def start(update: Update, context: ContextTypes.DEFAULT_TYPE):
    if admin(update):
        await update.message.reply_text(
            "Админ-команды:\n/requests — заявки\n/approve <ID> [ГБ] [дней]\n/reject <ID>\n"
            "/quota <UUID|email> <+/-ГБ>\n/traffic <UUID|email>\n/total — общий использованный трафик\n"
            "/users — клиенты\n/help — помощь")
    else:
        await update.message.reply_text("Запросить доступ: /request [имя]\nПосмотреть расход: /mytraffic")


async def request_subscription(update: Update, context: ContextTypes.DEFAULT_TYPE):
    u = update.effective_user
    display = " ".join(context.args).strip()[:48] or u.full_name[:48]
    with db() as c:
        active = c.execute("SELECT 1 FROM requests WHERE telegram_id=? AND status='approved'", (u.id,)).fetchone()
        pending = c.execute("SELECT id FROM requests WHERE telegram_id=? AND status='pending'", (u.id,)).fetchone()
        if active:
            await update.message.reply_text("У вас уже есть одобренная подписка. Используйте /mytraffic."); return
        if pending:
            await update.message.reply_text(f"Заявка уже ожидает решения (№{pending['id']})."); return
        cur = c.execute("INSERT INTO requests(telegram_id,username,display_name,created_at) VALUES(?,?,?,?)",
                        (u.id, u.username, display, int(time.time())))
        req_id = cur.lastrowid
    keyboard = InlineKeyboardMarkup([[
        InlineKeyboardButton("✅ Одобрить", callback_data=f"approve:{req_id}"),
        InlineKeyboardButton("❌ Отклонить", callback_data=f"reject:{req_id}")]])
    for aid in ADMINS:
        try:
            await context.bot.send_message(aid, f"Заявка №{req_id}\n{display}\nTelegram ID: {u.id}\n@{u.username or 'нет username'}", reply_markup=keyboard)
        except Exception:
            LOG.exception("Failed to notify admin %s", aid)
    await update.message.reply_text("Заявка отправлена администратору. Решение придет сюда в Telegram.")


async def create_approved(req_id, actor_id, quota_gb, days):
    with db() as c:
        row = c.execute("SELECT * FROM requests WHERE id=?", (req_id,)).fetchone()
        if not row or row["status"] != "pending":
            raise ValueError("Заявка не найдена или уже обработана.")
    email = f"tg_{row['telegram_id']}"
    subid = secrets.token_urlsafe(32)
    expiry = int((time.time() + days * 86400) * 1000)
    rec = await panel.add_client(email, row["telegram_id"], int(quota_gb * GB), expiry, subid)
    client, _, _ = stat_values(rec)
    uuid = client.get("id")
    if not uuid:
        raise RuntimeError("3x-ui создал запись без UUID; проверьте inbound VLESS.")
    with db() as c:
        updated = c.execute("UPDATE requests SET status='approved',decided_at=?,decided_by=?,email=?,uuid=?,sub_id=? WHERE id=? AND status='pending'",
                            (int(time.time()), actor_id, email, uuid, client.get("subId", subid), req_id)).rowcount
        if not updated:
            raise RuntimeError("Заявку одновременно обработали; проверьте клиента в панели.")
    return row, client, rec


async def send_approved(context, row, client, rec):
    links = await panel.links(row["email"])
    sub = subscription_url(client.get("subId") or row["sub_id"])
    text = (f"Подписка одобрена!\nUUID: {client.get('id')}\n"
            f"Подписка для Happ: {sub}\n"
            f"Клиент: {client.get('email')}\nЛимит: {int(client.get('totalGB',0))/GB:.2f} ГБ")
    if links:
        text += "\nПрямые ссылки: " + "\n".join(str(x) for x in links[:5])
    await context.bot.send_message(row["telegram_id"], text)


async def approve_request(req_id, actor_id, context, quota_gb=DEFAULT_QUOTA_GB, days=DEFAULT_DAYS):
    if quota_gb < 0 or days < 1 or days > 3650 or quota_gb > 100000:
        raise ValueError("Квота/срок вне допустимого диапазона.")
    row, client, rec = await create_approved(req_id, actor_id, quota_gb, days)
    await send_approved(context, row, client, rec)
    return row


async def decide_callback(update: Update, context: ContextTypes.DEFAULT_TYPE):
    q = update.callback_query
    if not admin(update):
        await q.answer("Нет доступа", show_alert=True); return
    action, raw_id = q.data.split(":", 1); req_id = int(raw_id)
    if action == "reject":
        with db() as c:
            row = c.execute("SELECT * FROM requests WHERE id=? AND status='pending'", (req_id,)).fetchone()
            if not row: await q.answer("Заявка уже обработана", show_alert=True); return
            c.execute("UPDATE requests SET status='rejected',decided_at=?,decided_by=? WHERE id=?", (int(time.time()), update.effective_user.id, req_id))
        await context.bot.send_message(row["telegram_id"], "Заявка отклонена администратором.")
        await q.edit_message_text(f"Заявка №{req_id}: отклонена."); await q.answer(); return
    try:
        row = await approve_request(req_id, update.effective_user.id, context)
        await q.edit_message_text(f"Заявка №{req_id}: одобрена, клиент {row['email']}.")
        await q.answer("Клиент создан")
    except Exception as e:
        LOG.exception("Approval failed for request %s", req_id)
        await q.answer("Ошибка создания, заявка сохранена как ожидающая", show_alert=True)
        await context.bot.send_message(update.effective_user.id, f"Не удалось создать клиента по заявке №{req_id}: {str(e)[:800]}")


async def requests_cmd(update, context):
    if not await require_admin(update): return
    with db() as c: rows = c.execute("SELECT * FROM requests WHERE status='pending' ORDER BY created_at LIMIT 50").fetchall()
    if not rows: await update.message.reply_text("Ожидающих заявок нет."); return
    await update.message.reply_text("\n".join(f"№{r['id']} | {r['display_name']} | ID {r['telegram_id']} | /approve {r['id']} или /reject {r['id']}" for r in rows))


async def approve_cmd(update, context):
    if not await require_admin(update): return
    if not 1 <= len(context.args) <= 3: await update.message.reply_text("/approve <номер заявки> [лимит_ГБ] [дней]"); return
    try:
        rid=int(context.args[0]); quota=float(context.args[1]) if len(context.args)>1 else DEFAULT_QUOTA_GB; days=int(context.args[2]) if len(context.args)>2 else DEFAULT_DAYS
        row=await approve_request(rid, update.effective_user.id, context, quota, days)
        await update.message.reply_text(f"Одобрено: {row['display_name']} (Telegram ID {row['telegram_id']}).")
    except Exception as e:
        LOG.exception("Manual approval failed"); await update.message.reply_text("Ошибка: "+str(e)[:800])


async def reject_cmd(update, context):
    if not await require_admin(update): return
    if len(context.args)!=1: await update.message.reply_text("/reject <номер заявки>"); return
    with db() as c:
        row=c.execute("SELECT * FROM requests WHERE id=? AND status='pending'",(int(context.args[0]),)).fetchone()
        if not row: await update.message.reply_text("Ожидающая заявка не найдена."); return
        c.execute("UPDATE requests SET status='rejected',decided_at=?,decided_by=? WHERE id=?",(int(time.time()),update.effective_user.id,row['id']))
    await context.bot.send_message(row['telegram_id'],"Заявка отклонена администратором.")
    await update.message.reply_text(f"Заявка №{row['id']} отклонена.")


async def get_owned(update, context):
    with db() as c:
        rows=c.execute("SELECT * FROM requests WHERE telegram_id=? AND status='approved'",(update.effective_user.id,)).fetchall()
    if not rows: return []
    result=[]
    for row in rows:
        try:
            record=await panel.client_by_email(row['email'])
            if record: result.append((row,record))
        except Exception:
            LOG.exception("Could not load client stats for %s",row['email'])
    return result


async def mytraffic(update, context):
    owned=await get_owned(update,context)
    if not owned: await update.message.reply_text("Активная подписка не найдена. Подать заявку: /request"); return
    lines=[]
    for row,rec in owned:
        client,used,total=stat_values(rec)
        cap=f"{total/GB:.2f} ГБ" if total else "безлимит"
        lines.append(f"UUID: {client.get('id')}\nИспользовано: {used/GB:.2f} ГБ / {cap}\nСсылка: {subscription_url(client.get('subId') or row['sub_id'])}")
    await update.message.reply_text("\n\n".join(lines))


async def find_client(target):
    if UUID_RE.fullmatch(target):
        candidates=await panel.clients()
        for item in candidates:
            cli=item.get("client") or item
            if cli.get("id")==target:
                email=cli.get("email")
                if email:
                    record=await panel.client_by_email(email)
                    traffic=await panel.traffic_by_email(email)
                    if record:
                        record["traffic"]=traffic or record.get("traffic") or {}
                        return record
    if not EMAIL_RE.fullmatch(target): raise ValueError("Ожидался UUID клиента или email.")
    record=await panel.client_by_email(target)
    if record:
        traffic=await panel.traffic_by_email(target)
        record["traffic"]=traffic or record.get("traffic") or {}
        return record
    for item in await panel.clients():
        cli=item.get("client") or item
        if cli.get("email")==target:
            item["traffic"]=await panel.traffic_by_email(target) or item.get("traffic") or {}
            return item
    raise ValueError("Клиент не найден.")


async def traffic_cmd(update, context):
    if not await require_admin(update): return
    if len(context.args)!=1: await update.message.reply_text("/traffic <UUID или email>"); return
    try:
        rec=await find_client(context.args[0]); client,used,total=stat_values(rec)
        await update.message.reply_text(f"{client.get('email')}\nUUID: {client.get('id')}\nИспользовано: {used/GB:.3f} ГБ (up {int((rec.get('traffic') or {}).get('up',0))/GB:.3f} / down {int((rec.get('traffic') or {}).get('down',0))/GB:.3f})\nЛимит: {total/GB:.3f} ГБ" if total else f"{client.get('email')}\nUUID: {client.get('id')}\nИспользовано: {used/GB:.3f} ГБ\nЛимит: безлимит")
    except Exception as e: await update.message.reply_text("Ошибка: "+str(e)[:700])


async def total_cmd(update, context):
    if not await require_admin(update): return
    records=await panel.clients(); seen=set(); used_total=0; client_count=0
    for item in records:
        client=item.get("client") or item; traffic=item.get("traffic") or {}
        key=client.get("id") or client.get("email")
        if key in seen: continue
        seen.add(key); used_total+=int(traffic.get("up",0))+int(traffic.get("down",0)); client_count+=1
    await update.message.reply_text(f"Общий расход: {used_total/GB:.3f} ГБ\nКлиентов с учетом статистики: {client_count}")


async def quota_cmd(update, context):
    if not await require_admin(update): return
    if len(context.args)!=2: await update.message.reply_text("/quota <UUID или email> <+/-ГБ>; пример /quota tg_123 +5"); return
    target, change_text=context.args
    if not re.fullmatch(r"[+-](?:\d+(?:\.\d+)?|\.\d+)",change_text): await update.message.reply_text("Изменение укажите со знаком + или -."); return
    try:
        rec=await find_client(target); client,_,old=stat_values(rec)
        if old==0 and change_text.startswith("-"): raise ValueError("У безлимитного клиента сначала задайте лимит в панели.")
        delta=int(float(change_text)*GB); new=max(0,old+delta)
        await panel.quota_update(client['email'],new)
        with db() as c:
            c.execute("INSERT INTO quota_audit(actor_id,target,delta_bytes,old_total_bytes,new_total_bytes,created_at) VALUES(?,?,?,?,?,?)",
                      (update.effective_user.id,client.get('id') or client['email'],delta,old,new,int(time.time())))
        await update.message.reply_text(f"Квота {client['email']}: {old/GB:.2f} → {new/GB:.2f} ГБ. Уже использованный трафик не сброшен.")
    except Exception as e: await update.message.reply_text("Ошибка: "+str(e)[:700])


async def users_cmd(update, context):
    if not await require_admin(update): return
    records=await panel.clients(); lines=[]
    for item in records[:60]:
        c,used,total=stat_values(item); lines.append(f"{c.get('email')} | UUID {c.get('id')} | {used/GB:.2f}/{total/GB:.2f} ГБ" if total else f"{c.get('email')} | UUID {c.get('id')} | {used/GB:.2f} ГБ, безлимит")
    await update.message.reply_text("\n".join(lines) or "Клиентов нет.")


async def health_job(context):
    try:
        await panel.request("GET", "/panel/api/inbounds/get/" + str(INBOUND_ID))
    except Exception:
        LOG.exception("3x-ui health check failed")


async def on_error(update, context):
    LOG.exception("Unhandled Telegram bot error", exc_info=context.error)
    if update and update.effective_message:
        await update.effective_message.reply_text("Внутренняя ошибка. Администратор уведомлен.")
    for aid in ADMINS:
        try: await context.bot.send_message(aid, "VLESS manager: произошла внутренняя ошибка; подробности в systemd journal.")
        except Exception: pass


async def post_init(app: Application):
    init_db()
    app.job_queue.run_repeating(health_job, interval=300, first=20, name="3x-ui-health")
    LOG.info("VLESS manager started; admins=%d, inbound=%d",len(ADMINS),INBOUND_ID)


async def post_shutdown(app: Application):
    await panel.close()


def main():
    logging.basicConfig(level=os.environ.get("LOG_LEVEL","INFO"), format="%(asctime)s %(levelname)s %(name)s %(message)s")
    app=(Application.builder().token(TOKEN).post_init(post_init).post_shutdown(post_shutdown).build())
    app.add_handler(CommandHandler("start",start)); app.add_handler(CommandHandler("help",start))
    app.add_handler(CommandHandler("request",request_subscription)); app.add_handler(CommandHandler("mytraffic",mytraffic))
    app.add_handler(CommandHandler("requests",requests_cmd)); app.add_handler(CommandHandler("approve",approve_cmd)); app.add_handler(CommandHandler("reject",reject_cmd))
    app.add_handler(CommandHandler("traffic",traffic_cmd)); app.add_handler(CommandHandler("total",total_cmd)); app.add_handler(CommandHandler("quota",quota_cmd)); app.add_handler(CommandHandler("users",users_cmd))
    app.add_handler(CallbackQueryHandler(decide_callback, pattern=r"^(approve|reject):\d+$"))
    app.add_error_handler(on_error)
    app.run_polling(drop_pending_updates=False, allowed_updates=Update.ALL_TYPES)


if __name__ == "__main__": main()
