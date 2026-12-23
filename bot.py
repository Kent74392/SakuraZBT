#!/usr/bin/env python3
"""Sakura Mobile RP — заявки на ЗБТ. Python 3.9+, без внешних библиотек."""
import csv
import datetime
import io
import html
import json
import os
import re
import sqlite3
import time
import urllib.error
import urllib.request
import uuid
from contextlib import contextmanager

# Если Hostbot не поддерживает переменные окружения, можно указать данные
# ниже ТОЛЬКО в приватном редакторе хостинга. Не публикуйте файл с токеном.
BOT_TOKEN = os.getenv("BOT_TOKEN") or os.getenv("TELEGRAM_BOT_TOKEN") or ""
ADMIN_ID = os.getenv("ADMIN_ID") or "8307576276"
DB_PATH = os.getenv("DB_PATH", "sakura_beta.sqlite3")
TESTERS_GROUP_URL = os.getenv("TESTERS_GROUP_URL", "").strip()
LIMIT = 100
PROMPT = (
    "🌸 Укажите вашу почту Gmail в Google Play для выдачи доступа "
    "к закрытому бета-тестированию.\n\n"
    "Пример: example@gmail.com\n"
    "Используйте тот Google-аккаунт, с которого будете устанавливать игру. "
    "Адрес передаётся только администрации проекта для организации ЗБТ. "
    "Пароли и коды подтверждения не нужны."
)
CLOSED = "🔒 Приём заявок на ЗБТ Sakura Mobile RP закрыт. Все 100 мест заняты. Спасибо за интерес к проекту!"
STATUS = {"pending": "⏳ На рассмотрении", "approved": "🟡 Одобрена, ожидает доступа",
          "granted": "✅ Доступ выдан", "rejected": "❌ Отклонена"}
GROUP_RE = re.compile(r"https://(?:t\.me|telegram\.me)/(?:\+[A-Za-z0-9_-]+|joinchat/[A-Za-z0-9_-]+|[A-Za-z][A-Za-z0-9_]{3,})")
MAIL_RE = re.compile(r"[a-z0-9]+(?:\.[a-z0-9]+)*(?:\+[a-z0-9._-]+)?@(gmail\.com|googlemail\.com)", re.I)


def email_parts(value):
    email = value.strip().lower()
    if len(email) > 254 or not MAIL_RE.fullmatch(email):
        return None
    local, domain = email.rsplit("@", 1)
    if len(local) > 64:
        return None
    # Gmail-алиасы, различающиеся точками и +меткой, не занимают новые места.
    canonical = local.split("+", 1)[0].replace(".", "") + "@gmail.com"
    return email, canonical


class Store:
    def __init__(self, path, limit=LIMIT):
        self.path, self.limit = path, limit
        with self.connection() as c:
            c.executescript("""
                CREATE TABLE IF NOT EXISTS applications (
                    number INTEGER PRIMARY KEY AUTOINCREMENT,
                    telegram_id INTEGER NOT NULL UNIQUE,
                    email TEXT NOT NULL,
                    canonical TEXT NOT NULL UNIQUE,
                    submitted_at TEXT NOT NULL
                );
                CREATE TABLE IF NOT EXISTS pending (
                    telegram_id INTEGER PRIMARY KEY
                );
                CREATE TABLE IF NOT EXISTS settings (
                    name TEXT PRIMARY KEY, value TEXT NOT NULL
                );
            """)
            # Обновление предыдущей версии: сохранённые заявки не теряются.
            columns = {r[1] for r in c.execute("PRAGMA table_info(applications)")}
            if "status" not in columns:
                c.execute("ALTER TABLE applications ADD COLUMN status TEXT NOT NULL DEFAULT 'pending'")
            if "username" not in columns:
                c.execute("ALTER TABLE applications ADD COLUMN username TEXT NOT NULL DEFAULT ''")
            if "notified_at" not in columns:
                c.execute("ALTER TABLE applications ADD COLUMN notified_at TEXT")
            if TESTERS_GROUP_URL and GROUP_RE.fullmatch(TESTERS_GROUP_URL):
                c.execute("INSERT OR IGNORE INTO settings VALUES ('group_url',?)", (TESTERS_GROUP_URL,))

    @contextmanager
    def connection(self):
        c = sqlite3.connect(self.path, timeout=15, isolation_level=None)
        try:
            yield c
        finally:
            c.close()

    def count(self):
        with self.connection() as c:
            return c.execute("SELECT COUNT(*) FROM applications").fetchone()[0]

    def application(self, uid):
        with self.connection() as c:
            return c.execute("SELECT number,email FROM applications WHERE telegram_id=?", (uid,)).fetchone()

    def begin(self, uid):
        with self.connection() as c:
            c.execute("BEGIN IMMEDIATE")
            row = c.execute("SELECT number,email FROM applications WHERE telegram_id=?", (uid,)).fetchone()
            count = c.execute("SELECT COUNT(*) FROM applications").fetchone()[0]
            if row:
                return "exists", row
            if count >= self.limit:
                return "closed", count
            c.execute("INSERT OR IGNORE INTO pending VALUES (?)", (uid,))
            c.commit()
            return "waiting", count

    def pending(self, uid):
        with self.connection() as c:
            return c.execute("SELECT 1 FROM pending WHERE telegram_id=?", (uid,)).fetchone() is not None

    def cancel(self, uid):
        with self.connection() as c:
            c.execute("DELETE FROM pending WHERE telegram_id=?", (uid,))

    def submit(self, uid, value, username=""):
        parts = email_parts(value)
        if parts is None:
            return "invalid", None
        email, canonical = parts
        with self.connection() as c:
            c.execute("BEGIN IMMEDIATE")   # Одна транзакция: проверить лимит и сохранить заявку.
            row = c.execute("SELECT number,email FROM applications WHERE telegram_id=?", (uid,)).fetchone()
            if row:
                return "exists", row
            n = c.execute("SELECT COUNT(*) FROM applications").fetchone()[0]
            if n >= self.limit:
                c.execute("DELETE FROM pending WHERE telegram_id=?", (uid,))
                c.commit()
                return "closed", n
            if not c.execute("SELECT 1 FROM pending WHERE telegram_id=?", (uid,)).fetchone():
                return "not_pending", None
            if c.execute("SELECT 1 FROM applications WHERE canonical=?", (canonical,)).fetchone():
                return "duplicate", None
            cur = c.execute("INSERT INTO applications(telegram_id,email,canonical,submitted_at,username) VALUES (?,?,?,?,?)", (
                uid, email, canonical, datetime.datetime.now(datetime.timezone.utc).isoformat(), username
            ))
            c.execute("DELETE FROM pending WHERE telegram_id=?", (uid,))
            c.commit()
            return "accepted", (cur.lastrowid, n + 1)

    def detail(self, number):
        with self.connection() as c:
            return c.execute("SELECT number,telegram_id,email,submitted_at,status,notified_at,username FROM applications WHERE number=?", (number,)).fetchone()

    def update_username(self, uid, username):
        with self.connection() as c:
            c.execute("UPDATE applications SET username=? WHERE telegram_id=?",(username,uid))

    def all_contacts(self):
        with self.connection() as c:
            return c.execute("SELECT number,telegram_id,username,email FROM applications ORDER BY number").fetchall()

    def eligible(self):
        with self.connection() as c:
            return c.execute("SELECT number,telegram_id,status FROM applications WHERE status IN ('pending','approved') OR (status='granted' AND notified_at IS NULL) ORDER BY number").fetchall()

    def grant(self, number):
        with self.connection() as c:
            return c.execute("UPDATE applications SET status='granted' WHERE number=? AND status IN ('pending','approved')",(number,)).rowcount==1

    def get_status(self, uid):
        with self.connection() as c:
            return c.execute("SELECT status FROM applications WHERE telegram_id=?", (uid,)).fetchone()

    def stats(self):
        with self.connection() as c:
            counts = {k: 0 for k in STATUS}
            counts.update(dict(c.execute("SELECT status,COUNT(*) FROM applications GROUP BY status")))
            return counts

    def page(self, offset, status=None):
        with self.connection() as c:
            if status in STATUS:
                return c.execute("SELECT number,status FROM applications WHERE status=? ORDER BY number LIMIT 8 OFFSET ?", (status,offset)).fetchall()
            return c.execute("SELECT number,status FROM applications ORDER BY number LIMIT 8 OFFSET ?", (offset,)).fetchall()

    def set_status(self, number, expected, new):
        with self.connection() as c:
            return c.execute("UPDATE applications SET status=? WHERE number=? AND status=?", (new,number,expected)).rowcount == 1

    def notified(self, number):
        with self.connection() as c:
            c.execute("UPDATE applications SET notified_at=? WHERE number=?", (
                datetime.datetime.now(datetime.timezone.utc).isoformat(),number))

    def group_url(self):
        with self.connection() as c:
            result = c.execute("SELECT value FROM settings WHERE name='group_url'").fetchone()
            return result[0] if result else ""

    def set_group_url(self, url):
        with self.connection() as c:
            c.execute("INSERT OR REPLACE INTO settings VALUES ('group_url',?)", (url,))

    def emails(self, approved_only=False):
        with self.connection() as c:
            query = "SELECT email FROM applications"
            if approved_only:
                query += " WHERE status IN ('approved','granted')"
            return [r[0] for r in c.execute(query+" ORDER BY number")]


class ApiError(Exception):
    def __init__(self, code, retry_after=0):
        self.code, self.retry_after = code, retry_after


class Telegram:
    def __init__(self, token):
        self.url = "https://api.telegram.org/bot" + token + "/"

    def request(self, method, data=None, payload=None, headers=None, timeout=25):
        if payload is None:
            payload = json.dumps(data or {}).encode("utf-8")
            headers = {"Content-Type": "application/json"}
        request = urllib.request.Request(self.url + method, data=payload, headers=headers or {}, method="POST")
        try:
            with urllib.request.urlopen(request, timeout=timeout) as response:
                out = json.load(response)
        except urllib.error.HTTPError as error:
            try:
                out = json.loads(error.read())
                raise ApiError(error.code, out.get("parameters", {}).get("retry_after", 0))
            except (ValueError, KeyError):
                raise ApiError(error.code) from None
        if not out.get("ok"):
            raise ApiError(out.get("error_code", 0), out.get("parameters", {}).get("retry_after", 0))
        return out["result"]

    def send(self, chat, text, buttons=None):
        # Telegram не поддерживает произвольный шрифт: выделяем заголовки и
        # статусы жирным, экранируя все пользовательские данные.
        formatted=[]
        for i,line in enumerate(text.split("\n")):
            safe=html.escape(line)
            if (i==0 and len(line)<100) or line in ("Закрытое бета-тестирование", "Участники ЗБТ"):
                safe="<b>"+safe+"</b>"
            elif line.startswith("Gmail:"):
                safe="<b>Gmail:</b> "+html.escape(line[6:].strip())
            formatted.append(safe)
        data = {"chat_id": chat, "text": "\n".join(formatted), "parse_mode":"HTML", "link_preview_options":{"is_disabled":True}}
        if buttons:
            data["reply_markup"] = {"inline_keyboard": buttons}
        return self.request("sendMessage", data)

    def document(self, chat, filename, content, caption, mime="text/csv"):
        boundary = uuid.uuid4().hex
        chunks = []
        for field, value in (("chat_id", str(chat)), ("caption", caption)):
            chunks.append(f'--{boundary}\r\nContent-Disposition: form-data; name="{field}"\r\n\r\n{value}\r\n'.encode())
        chunks.append(f'--{boundary}\r\nContent-Disposition: form-data; name="document"; filename="{filename}"\r\nContent-Type: {mime}; charset=utf-8\r\n\r\n'.encode())
        chunks.extend([content, f"\r\n--{boundary}--\r\n".encode()])
        return self.request("sendDocument", payload=b"".join(chunks),
                            headers={"Content-Type": "multipart/form-data; boundary=" + boundary})


def button(text, data):
    return {"text": text, "callback_data": data}


class Sakura:
    def __init__(self, store, telegram, admin_id=None):
        self.store, self.tg, self.admin_id = store, telegram, admin_id
        self.mass_confirmation = None

    def menu(self, uid):
        n = self.store.count()
        row = self.store.application(uid)
        lines = [
            "🌸 𝑺𝑨𝑲𝑼𝑹𝑨 𝑴𝑶𝑩𝑰𝑳𝑬 𝑹𝑷",
            "Закрытое бета-тестирование",
            "",
            f"Участников: {n} / {self.store.limit}",
            f"Свободных мест: {self.store.limit - n}",
            "",
        ]
        if row:
            status = self.store.get_status(uid)[0]
            lines += [f"Ваша заявка №{row[0]:03d}: {STATUS[status]}"]
        elif n >= self.store.limit:
            lines += ["🔒 Приём заявок закрыт."]
        else:
            lines += ["Приглашаем первых 100 игроков на ЗБТ.", "Нажмите кнопку ниже, чтобы подать заявку."]
        buttons = [[button("📋 Моя заявка", "status")]]
        if uid == self.admin_id:
            buttons.append([button("⚙️ Админ-панель", "adm:home")])
        if not row and n < self.store.limit:
            buttons.insert(0, [button("🌸 Подать заявку", "apply")])
        self.tg.send(uid, "\n".join(lines), buttons)

    def status(self, uid):
        row = self.store.application(uid)
        if row:
            status = self.store.get_status(uid)[0]
            buttons = None
            if status == "granted" and self.store.group_url():
                buttons = [[{"text":"🌸 Группа тестировщиков","url":self.store.group_url()}]]
            self.tg.send(uid, f"Заявка №{row[0]:03d}\nGmail: {row[1]}\nСтатус: {STATUS[status]}", buttons)
        else:
            self.tg.send(uid, CLOSED if self.store.count() >= self.store.limit else "У вас пока нет заявки. Нажмите «Подать заявку» в /start.")

    def apply(self, uid):
        kind, data = self.store.begin(uid)
        if kind == "exists":
            return self.status(uid)
        if kind == "closed":
            return self.tg.send(uid, CLOSED)
        self.tg.send(uid, PROMPT, [[button("Отмена", "cancel")]])

    def submit(self, uid, text, username=""):
        kind, data = self.store.submit(uid, text, username)
        if kind == "accepted":
            number, n = data
            self.tg.send(uid, f"✅ Ваша заявка №{number:03d} успешно отправлена!\n\n"
                              f"Занято мест: {n}/{self.store.limit}.\n"
                              "Ожидайте выдачи доступа к закрытому тестированию через Google Play.\n"
                              "Спасибо за интерес к Sakura Mobile RP! 🌸")
        elif kind == "exists":
            self.status(uid)
        elif kind == "closed":
            self.tg.send(uid, CLOSED)
        elif kind == "duplicate":
            self.tg.send(uid, "Эта почта уже использована в заявке. Введите другой Gmail, который принадлежит вам, или отмените форму.")
        elif kind == "invalid":
            self.tg.send(uid, "❌ Введите адрес Gmail в формате example@gmail.com. Пароль, код или другие данные не нужны.")
        else:
            self.menu(uid)

    def export(self, uid, approved_only=False):
        if uid != self.admin_id:
            return self.tg.send(uid, "Команда доступна только администратору.")
        emails = self.store.emails(approved_only)
        if not emails:
            return self.tg.send(uid, "Заявок пока нет.")
        buf = io.StringIO(newline="")
        writer = csv.writer(buf, lineterminator="\n")
        writer.writerows((email,) for email in emails)
        self.tg.document(uid, "sakura-testers.csv", buf.getvalue().encode("utf-8"),
                         f"{'Одобренных' if approved_only else 'Всего'} заявок: {len(emails)}. Только для выдачи доступа в Google Play.")

    @staticmethod
    def user_label(username, target):
        return "@" + username if username else f"Без @username · ID {target}"

    def all_contacts(self, uid):
        rows = self.store.all_contacts()
        if not rows:
            return self.tg.send(uid,"Заявок пока нет.")
        lines=["🌸 Все Gmail — Sakura Mobile RP",f"Всего: {len(rows)}/100",""]
        for n,target,username,email in rows:
            lines += [f"№{n:03d} • {self.user_label(username,target)}",email,""]
        text="\n".join(lines)
        # Telegram ограничивает текст сообщения 4096 символами. При превышении —
        # один TXT-файл с полной парой @username + email в одном сообщении.
        if len(text.encode("utf-16-le"))//2 <= 3900:
            return self.tg.send(uid,text)
        return self.tg.document(uid,"sakura-all-gmails.txt",text.encode("utf-8"),
                                f"🌸 Все {len(rows)} заявок, @username над Gmail. Только для администратора.","text/plain")

    def send_invite(self, number, target):
        text = ("🌸 𝑺𝑨𝑲𝑼𝑹𝑨 𝑴𝑶𝑩𝑰𝑳𝑬 𝑹𝑷\n\n"
                "Поздравляем! Вы приняты на закрытое бета-тестирование Sakura Mobile RP.\n\n"
                "Вступите в нашу группу тестировщиков. Там вы сможете скачать игру, следить за обновлениями и оставлять отзывы.\n\n"
                "С уважением, команда Sakura Mobile.")
        buttons=[[{"text":"🌸 Вступить в группу тестировщиков","url":self.store.group_url()}]]
        try:
            self.tg.send(target,text,buttons)
        except ApiError as e:
            if e.code != 429:
                return False
            time.sleep(max(1,e.retry_after))
            try:
                self.tg.send(target,text,buttons)
            except Exception:
                return False
        except Exception:
            return False
        self.store.notified(number)
        return True

    def admin(self, uid, action="home"):
        if uid != self.admin_id:
            return self.tg.send(uid, "Команда доступна только администратору.")
        parts = action.split(":")
        kind = parts[0]
        if kind == "home":
            stats = self.store.stats()
            n = sum(stats.values())
            self.tg.send(uid, "⚙️ SAKURA MOBILE RP — Админ-панель\n\n"
                         f"Всего: {n}/{self.store.limit}\n"
                         + "\n".join(f"{STATUS[k]}: {stats[k]}" for k in STATUS)
                         + f"\n\nГруппа тестировщиков: {'настроена' if self.store.group_url() else 'не настроена — /group ССЫЛКА'}",
                         [[button("📧 Все Gmail и @username","adm:contacts")],
                          [button("📋 Рассмотреть заявки вручную", "adm:list:all:0")],
                          [button("⚡ Выдать доступ всем","adm:mass_confirm")],
                          [button("⏳ На рассмотрении", "adm:list:pending:0")],
                          [button("🟡 Ожидают выдачи доступа", "adm:list:approved:0")],
                          [button("✅ Доступ выдан", "adm:list:granted:0")],
                          [button("📤 CSV одобренных", "adm:export_approved"),button("CSV всех", "adm:export")]])
            return
        if kind == "contacts":
            return self.all_contacts(uid)
        if kind == "mass_confirm":
            eligible=self.store.eligible()
            if not eligible:
                return self.tg.send(uid,"Нет заявок для выдачи доступа или повторной отправки.")
            if not self.store.group_url():
                return self.tg.send(uid,"Сначала добавь ссылку группы командой /group https://t.me/...")
            nonce=uuid.uuid4().hex[:12]
            self.mass_confirmation=(nonce,time.monotonic()+300,[r[0] for r in eligible])
            return self.tg.send(uid,f"⚠️ Выдача доступа всем: {len(eligible)} заявок. Отклонённые не входят. Подтверди, что все эти Gmail уже добавлены в Google Play. Бот отметит доступ и отправит каждому приглашение.",
                                [[button("✅ Да, доступ всем выдан",f"adm:mass_grant:{nonce}")],[button("Отмена","adm:home")]])
        if kind == "mass_grant":
            if not self.store.group_url():
                return self.tg.send(uid,"Ссылка группы не настроена: /group https://t.me/...")
            confirmed=self.mass_confirmation
            if len(parts)!=2 or not confirmed or parts[1]!=confirmed[0] or time.monotonic()>confirmed[1]:
                return self.tg.send(uid,"Подтверждение устарело. Открой /admin и нажми «Выдать доступ всем» заново.")
            self.mass_confirmation=None
            chosen=set(confirmed[2])
            eligible=[r for r in self.store.eligible() if r[0] in chosen]
            if not eligible:
                return self.tg.send(uid,"Нет заявок для выдачи доступа.")
            self.tg.send(uid,f"Начинаю отправку {len(eligible)} приглашений.")
            success=0; failed=0
            for number,target,st in eligible:
                if st != "granted" and not self.store.grant(number):
                    continue
                if self.send_invite(number,target):
                    success+=1
                else:
                    failed+=1
                time.sleep(.07)
            return self.tg.send(uid,f"✅ Отправлено приглашений: {success}\n⚠️ Не подтверждено: {failed}\nПовторная массовая выдача отправит только неполученные и новые приглашения.",
                                [[button("↩️ Админ-панель","adm:home")]])
        if kind in ("export", "export_approved"):
            return self.export(uid, kind == "export_approved")
        if kind == "list" and len(parts) == 3 and parts[2].isdigit():
            status, offset = parts[1], int(parts[2])
            if status != "all" and status not in STATUS:
                return self.admin(uid)
            rows = self.store.page(offset, status)
            total = self.store.count() if status == "all" else self.store.stats()[status]
            kb = [[button(f"№{n:03d} · {STATUS[st]}",f"adm:detail:{n}")] for n,st in rows]
            nav = []
            if offset > 0:
                nav.append(button("⬅️", f"adm:list:{status}:{max(0,offset-8)}"))
            if offset + 8 < total:
                nav.append(button("➡️", f"adm:list:{status}:{offset+8}"))
            if nav:
                kb.append(nav)
            kb.append([button("↩️ Админ-панель", "adm:home")])
            return self.tg.send(uid, f"📋 Заявки: {min(offset+1,total)}–{min(offset+len(rows),total)} из {total}", kb)
        if len(parts) != 2 or not parts[1].isdigit():
            return self.admin(uid)
        number = int(parts[1])
        row = self.store.detail(number)
        if not row:
            return self.tg.send(uid, "Заявка не найдена.")
        n, target, email, date, status, notified, username = row
        if kind == "approve":
            self.store.set_status(number,"pending","approved")
            return self.admin(uid, f"detail:{number}")
        if kind == "reject":
            if status in ("pending","approved"):
                self.store.set_status(number,status,"rejected")
            return self.admin(uid, f"detail:{number}")
        if kind == "reopen":
            self.store.set_status(number,"rejected","pending")
            return self.admin(uid,f"detail:{number}")
        if kind == "confirm":
            if status not in ("pending","approved"):
                return self.admin(uid,f"detail:{number}")
            return self.tg.send(uid, f"Подтверди, что уже выдал доступ для {email} в Google Play. После этого участник получит приглашение в группу.",
                                [[button("✅ Да, доступ выдан",f"adm:grant:{number}")],
                                 [button("Отмена",f"adm:detail:{number}")]])
        if kind in ("grant","retry"):
            if not self.store.group_url():
                return self.tg.send(uid, "Сначала настрой ссылку группы тестировщиков командой /group https://t.me/...")
            if kind == "grant":
                if not self.store.grant(number):
                    return self.admin(uid,f"detail:{number}")
            elif status != "granted" or notified:
                return self.admin(uid,f"detail:{number}")
            if not self.send_invite(number,target):
                return self.tg.send(uid, "⚠️ Доступ отмечен выданным, но уведомление не подтверждено. Проверьте, не заблокировал ли участник бота, и повторите отправку в заявке.",
                                    [[button("Открыть заявку",f"adm:detail:{number}")]])
            self.tg.send(uid,f"✅ Участнику №{number:03d} отправлено приглашение.")
            return self.admin(uid,f"detail:{number}")
        if kind == "detail":
            kb = []
            if status == "pending":
                kb.append([button("✅ Выдать доступ",f"adm:confirm:{number}"),button("❌ Не выдать",f"adm:reject:{number}")])
                kb.append([button("🟡 Одобрить до выдачи доступа",f"adm:approve:{number}")])
            elif status == "approved":
                kb.append([button("✅ Выдать доступ",f"adm:confirm:{number}"),button("❌ Не выдать",f"adm:reject:{number}")])
            elif status == "rejected":
                kb.append([button("↩️ Вернуть на рассмотрение",f"adm:reopen:{number}")])
            elif status == "granted" and not notified:
                kb.append([button("🔁 Повторить уведомление",f"adm:retry:{number}")])
            kb.append([button("📋 Все заявки","adm:list:all:0"),button("↩️ Меню","adm:home")])
            return self.tg.send(uid, f"Заявка №{n:03d}\nПользователь: {self.user_label(username,target)}\nGmail: {email}\nTelegram ID: {target}\nСтатус: {STATUS[status]}\n"
                                + ("Уведомление отправлено" if notified else "Уведомление о доступе ещё не отправлено"),kb)
        return self.admin(uid)

    def process(self, update):
        if "callback_query" in update:
            cb = update["callback_query"]
            msg = cb.get("message", {})
            uid = cb["from"]["id"]
            self.tg.request("answerCallbackQuery", {"callback_query_id": cb["id"]})
            if msg.get("chat", {}).get("type") != "private" or msg["chat"]["id"] != uid:
                return
            self.store.update_username(uid, cb["from"].get("username",""))
            action = cb.get("data")
            if isinstance(action,str) and action.startswith("adm:"):
                self.admin(uid,action[4:])
            elif action == "apply":
                self.apply(uid)
            elif action == "status":
                self.status(uid)
            elif action == "cancel":
                self.store.cancel(uid)
                self.tg.send(uid, "Заявка отменена. Для новой заявки нажмите /start.")
            return

        msg = update.get("message", {})
        uid = msg.get("from", {}).get("id")
        if not uid or msg.get("chat", {}).get("type") != "private" or msg["chat"]["id"] != uid:
            return
        username = msg["from"].get("username","")
        self.store.update_username(uid,username)
        text = msg.get("text", "").strip()
        command = text.split(maxsplit=1)[0].split("@")[0].lower() if text.startswith("/") else ""
        if command == "/start":
            self.store.cancel(uid)
            self.menu(uid)
        elif command == "/apply":
            self.apply(uid)
        elif command == "/status":
            self.status(uid)
        elif command == "/cancel":
            self.store.cancel(uid)
            self.tg.send(uid, "Подача заявки отменена.")
        elif command == "/id":
            self.tg.send(uid, f"Ваш Telegram ID: {uid}")
        elif command == "/stats":
            n = self.store.count()
            self.tg.send(uid, f"Заявок: {n}/{self.store.limit}. Свободно: {self.store.limit-n}.")
        elif command == "/admin":
            self.admin(uid)
        elif command == "/group":
            if uid != self.admin_id:
                return self.tg.send(uid,"Команда доступна только администратору.")
            link = text.split(maxsplit=1)[1].strip() if len(text.split(maxsplit=1)) == 2 else ""
            if not GROUP_RE.fullmatch(link):
                return self.tg.send(uid,"Укажите действительную ссылку: /group https://t.me/+...")
            self.store.set_group_url(link)
            self.tg.send(uid,"✅ Ссылка группы сохранена. Она будет отправляться только после выдачи доступа.")
        elif command == "/export":
            self.export(uid)
        elif command:
            self.tg.send(uid, "Доступные команды: /start, /apply, /status, /cancel.")
        elif self.store.pending(uid):
            self.submit(uid, text, username)
        else:
            self.menu(uid)


def main():
    if not BOT_TOKEN:
        raise SystemExit("Укажите BOT_TOKEN в переменных окружения хостинга.")
    try:
        admin = int(ADMIN_ID) if ADMIN_ID else None
    except ValueError:
        raise SystemExit("ADMIN_ID должен быть числовым Telegram ID.")
    # Защитить файлы новых баз данных на обычном Linux-хостинге.
    os.umask(0o077)
    tg = Telegram(BOT_TOKEN)
    store = Store(DB_PATH)
    bot = Sakura(store, tg, admin)
    try:
        me = tg.request("getMe")
    except ApiError as e:
        raise SystemExit(f"Telegram API: ошибка {e.code}. Проверьте токен.")
    print("Sakura beta bot @" + me["username"] + " запущен", flush=True)
    # Запускаем только один экземпляр бота. Если раньше был webhook, снимите его
    # в панели хостинга перед polling, не удаляя накопленные заявки.
    offset = 0
    while True:
        try:
            updates = tg.request("getUpdates", {"offset": offset, "timeout": 25,
                "allowed_updates": ["message", "callback_query"]}, timeout=40)
            for update in updates:
                try:
                    bot.process(update)
                except ApiError as e:
                    # Бот может быть заблокирован конкретным пользователем.
                    # При временной сетевой ошибке повторим обновление.
                    if e.code not in (400, 403):
                        raise
                offset = update["update_id"] + 1
        except ApiError as e:
            if e.code == 409:
                print("409: остановите другой экземпляр бота или удалите активный webhook.", flush=True)
            elif e.code == 401:
                raise SystemExit("Токен недействителен.")
            else:
                print(f"Telegram API: {e.code}; повтор.", flush=True)
            time.sleep(max(3, e.retry_after))
        except (urllib.error.URLError, TimeoutError, OSError):
            print("Временная ошибка сети; повтор.", flush=True)
            time.sleep(3)


if __name__ == "__main__":
    main()
