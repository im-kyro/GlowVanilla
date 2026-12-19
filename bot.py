"""GlowVanilla Discord bot + website API.

One process = Discord bot (discord.py, Components v2 only) + aiohttp web API.
Deploy as a single Render *Web Service* (`python bot.py`).
"""
import asyncio
import hmac
import logging
import os
import random
import re
import secrets
import time
from collections import defaultdict, deque
from datetime import timedelta
from typing import Optional

import aiosqlite
import discord
from aiohttp import web
from discord import app_commands
from discord.ext import tasks

logging.basicConfig(level=logging.INFO)
log = logging.getLogger("glowvanilla")

# ───────────────────────── config ─────────────────────────
TOKEN = os.environ.get("DISCORD_TOKEN", "")
GUILD_ID = int(os.environ.get("GUILD_ID", "0"))
API_KEY = os.environ.get("API_KEY", "")
PORT = int(os.getenv("PORT", "8080"))
DB_PATH = os.getenv("DB_PATH", "glowvanilla.db")
LOG_CHANNEL_ID = int(os.getenv("LOG_CHANNEL_ID", "0"))  # anti-raid / honeypot alerts (optional)

HONEYPOT_CHANNEL = 1573806151403835605
STATUS_CHANNEL = 1583568331187949578
RACE_CHANNEL = 1583570136605007893
SUPPORT_CHANNEL = 1563679622430724336
WELCOME_CHANNEL = 1563677773514539108
CASHOUT_CHANNEL = 1583924531154653265
SUPPORT_CATEGORY = 1563684117890076722
AUTO_ROLE = 1566139769946247168
STAFF_ROLE = 1563668719996244038
ADMIN_ROLE = 1583570812542132244

INVITE_REWARD = 25_000_000
REFERRAL_REWARD = 50_000_000
MIN_ACCOUNT_AGE_DAYS = 7          # invited accounts younger than this don't count (anti-alt)
MIN_WITHDRAW = int(os.getenv("MIN_WITHDRAW", "1000000"))
COINFLIP_MAX = int(os.getenv("COINFLIP_MAX", "100000000"))

RAID_JOINS, RAID_WINDOW = 8, 10   # 8 joins in 10s = raid
NUKE_LIMIT, NUKE_WINDOW = 4, 10   # 4 deletes/bans/kicks by one person in 10s = nuke

BRAND, RED, GREEN = 0xFFE9A8, 0xED4245, 0x57F287
NO_PING = discord.AllowedMentions.none()

# ───────────────────────── helpers ─────────────────────────
def now() -> int:
    return int(time.time())


def fmt(n: int) -> str:
    n = int(n)
    sign = "-" if n < 0 else ""
    n = abs(n)
    for div, suf in ((1_000_000_000, "b"), (1_000_000, "m"), (1_000, "k")):
        if n >= div:
            return (f"{sign}{n / div:.2f}").rstrip("0").rstrip(".") + suf
    return f"{sign}{n}"


def parse_amount(s: str) -> Optional[int]:
    m = re.fullmatch(r"(\d+(?:\.\d+)?)\s*([kmb]?)", s.strip().lower().replace(",", ""))
    if not m:
        return None
    mult = {"": 1, "k": 1_000, "m": 1_000_000, "b": 1_000_000_000}[m.group(2)]
    v = int(float(m.group(1)) * mult)
    return v if v > 0 else None


def parse_duration(s: str) -> Optional[int]:
    s = s.strip().lower()
    if not re.fullmatch(r"(?:\d+\s*[smhdw]\s*)+", s):
        return None
    units = {"s": 1, "m": 60, "h": 3600, "d": 86400, "w": 604800}
    total = sum(int(n) * units[u] for n, u in re.findall(r"(\d+)\s*([smhdw])", s))
    return total or None


# ── Components v2 builders ──
def T(s: str) -> discord.ui.TextDisplay:
    return discord.ui.TextDisplay(s)


def SEP() -> discord.ui.Separator:
    return discord.ui.Separator()


def card(*items, colour: int = BRAND, timeout: Optional[float] = None) -> discord.ui.LayoutView:
    view = discord.ui.LayoutView(timeout=timeout)
    kids = [T(i) if isinstance(i, str) else i for i in items]
    view.add_item(discord.ui.Container(*kids, accent_colour=colour))
    return view


def info(title: str, body: str, colour: int = BRAND) -> discord.ui.LayoutView:
    return card(f"**{title}**\n{body}", colour=colour)


def ok(body: str) -> discord.ui.LayoutView:
    return card(f"✅ {body}", colour=GREEN)


def err(body: str) -> discord.ui.LayoutView:
    return card(f"❌ {body}", colour=RED)


def dead_button(label: Optional[str] = None, emoji: Optional[str] = None,
                style: discord.ButtonStyle = discord.ButtonStyle.secondary) -> discord.ui.Button:
    return discord.ui.Button(label=label, emoji=emoji, style=style, disabled=True)


async def respond(i: discord.Interaction, view, ephemeral: bool = False):
    if i.response.is_done():
        await i.followup.send(view=view, ephemeral=ephemeral, allowed_mentions=NO_PING)
    else:
        await i.response.send_message(view=view, ephemeral=ephemeral, allowed_mentions=NO_PING)


# ───────────────────────── bot ─────────────────────────
intents = discord.Intents.default()
intents.members = True  # enable "Server Members Intent" in the dev portal


class GlowBot(discord.Client):
    def __init__(self):
        super().__init__(intents=intents)
        self.tree = app_commands.CommandTree(self)
        self.db: aiosqlite.Connection = None  # type: ignore
        self.invite_cache: dict[str, int] = {}
        self.invite_owner: dict[str, int] = {}
        self.join_times: deque = deque()
        self.nuke_log: dict[int, deque] = defaultdict(deque)
        self.act_cache: dict[int, int] = {}
        self.money_lock = asyncio.Lock()
        self.ready_once = False
        self.minute_n = 0
        self.runner: Optional[web.AppRunner] = None

    async def setup_hook(self):
        folder = os.path.dirname(DB_PATH)
        if folder:
            os.makedirs(folder, exist_ok=True)
        self.db = await aiosqlite.connect(DB_PATH)
        self.db.row_factory = aiosqlite.Row
        await self.db.executescript(SCHEMA)
        await self.db.commit()

        # persistent component handlers (all use static custom_ids)
        self.add_view(support_panel_view())
        v = discord.ui.LayoutView(timeout=None)
        v.add_item(discord.ui.Container(ticket_actions()))
        self.add_view(v)
        v = discord.ui.LayoutView(timeout=None)
        v.add_item(discord.ui.Container(cashout_actions()))
        self.add_view(v)
        v = discord.ui.LayoutView(timeout=None)
        v.add_item(discord.ui.Container(discord.ui.ActionRow(GwEnterBtn())))
        self.add_view(v)

        await start_web()
        g = discord.Object(GUILD_ID)
        self.tree.copy_global_to(guild=g)
        await self.tree.sync(guild=g)


bot = GlowBot()

SCHEMA = """
CREATE TABLE IF NOT EXISTS links(discord_id INTEGER PRIMARY KEY, uuid TEXT UNIQUE NOT NULL, name TEXT NOT NULL, linked_at INTEGER);
CREATE TABLE IF NOT EXISTS codes(code TEXT PRIMARY KEY, discord_id INTEGER UNIQUE, expires INTEGER);
CREATE TABLE IF NOT EXISTS ledger(id INTEGER PRIMARY KEY AUTOINCREMENT, user_id INTEGER, kind TEXT, amount INTEGER, note TEXT, ts INTEGER);
CREATE INDEX IF NOT EXISTS ledger_user ON ledger(user_id);
CREATE TABLE IF NOT EXISTS invites(invitee_id INTEGER PRIMARY KEY, inviter_id INTEGER, code TEXT, ts INTEGER, valid INTEGER DEFAULT 1, left INTEGER DEFAULT 0);
CREATE TABLE IF NOT EXISTS referrals(referee_id INTEGER PRIMARY KEY, referrer_id INTEGER, ts INTEGER);
CREATE TABLE IF NOT EXISTS withdrawals(id INTEGER PRIMARY KEY AUTOINCREMENT, user_id INTEGER, amount INTEGER, status TEXT, message_id INTEGER, ts INTEGER, handled_by INTEGER);
CREATE TABLE IF NOT EXISTS kv(key TEXT PRIMARY KEY, value TEXT);
CREATE TABLE IF NOT EXISTS events(id INTEGER PRIMARY KEY AUTOINCREMENT, kind TEXT, message_id INTEGER, start_ts INTEGER, end_ts INTEGER, prize INTEGER, status TEXT);
CREATE TABLE IF NOT EXISTS giveaways(id INTEGER PRIMARY KEY AUTOINCREMENT, channel_id INTEGER, message_id INTEGER, prize TEXT, winners INTEGER, end_ts INTEGER, req_role INTEGER, req_invites INTEGER, req_linked INTEGER, host_id INTEGER, status TEXT, winner_ids TEXT DEFAULT '');
CREATE TABLE IF NOT EXISTS gw_entries(gw_id INTEGER, user_id INTEGER, PRIMARY KEY(gw_id, user_id));
CREATE TABLE IF NOT EXISTS tickets(channel_id INTEGER PRIMARY KEY, user_id INTEGER, category TEXT, ts INTEGER, status TEXT);
CREATE TABLE IF NOT EXISTS activity(user_id INTEGER PRIMARY KEY, last_msg INTEGER);
CREATE TABLE IF NOT EXISTS q_roles(role_id INTEGER PRIMARY KEY, perms INTEGER);
CREATE TABLE IF NOT EXISTS q_members(user_id INTEGER, role_id INTEGER, PRIMARY KEY(user_id, role_id));
"""


# ── db helpers ──
async def db_one(sql: str, *a):
    cur = await bot.db.execute(sql, a)
    row = await cur.fetchone()
    await cur.close()
    return row


async def db_all(sql: str, *a):
    cur = await bot.db.execute(sql, a)
    rows = await cur.fetchall()
    await cur.close()
    return rows


async def db_run(sql: str, *a):
    cur = await bot.db.execute(sql, a)
    await bot.db.commit()
    rc, lid = cur.rowcount, cur.lastrowid
    await cur.close()
    return rc, lid


async def kv_get(key: str) -> Optional[str]:
    row = await db_one("SELECT value FROM kv WHERE key=?", key)
    return row["value"] if row else None


async def kv_set(key: str, value: str):
    await db_run("INSERT INTO kv(key,value) VALUES(?,?) ON CONFLICT(key) DO UPDATE SET value=excluded.value", key, value)


async def add_ledger(uid: int, kind: str, amount: int, note: str = ""):
    await db_run("INSERT INTO ledger(user_id,kind,amount,note,ts) VALUES(?,?,?,?,?)", uid, kind, amount, note, now())


async def get_balance(uid: int) -> int:
    row = await db_one("SELECT COALESCE(SUM(amount),0) s FROM ledger WHERE user_id=?", uid)
    return row["s"]


async def earnings(uid: int) -> dict:
    rows = await db_all(
        "SELECT kind, SUM(amount) s, COUNT(*) c FROM ledger WHERE user_id=? AND kind IN ('invite','referral','staff','event') GROUP BY kind", uid)
    return {r["kind"]: (r["s"], r["c"]) for r in rows}


async def invite_count(uid: int) -> int:
    row = await db_one("SELECT COUNT(*) c FROM invites WHERE inviter_id=? AND valid=1 AND left=0", uid)
    return row["c"]


def valid_name(name: str) -> bool:
    return bool(name) and name.strip().lower() not in ("<none>", "none", "null", "")


async def link_by_discord(did: int):
    return await db_one("SELECT * FROM links WHERE discord_id=?", did)


async def link_by_uuid(uuid: str):
    return await db_one("SELECT * FROM links WHERE uuid=?", uuid.lower())


async def link_by_name(name: str):
    return await db_one("SELECT * FROM links WHERE lower(name)=lower(?)", name)


# ── misc helpers ──
def guild() -> discord.Guild:
    return bot.get_guild(GUILD_ID)  # type: ignore


async def chan(cid: int):
    return bot.get_channel(cid) or await bot.fetch_channel(cid)


def is_staff(m: discord.Member) -> bool:
    return m.guild_permissions.administrator or any(r.id in (STAFF_ROLE, ADMIN_ROLE) for r in m.roles)


def is_admin(m: discord.Member) -> bool:
    return m.guild_permissions.administrator or any(r.id == ADMIN_ROLE for r in m.roles)


def staff_only():
    async def pred(i: discord.Interaction):
        if isinstance(i.user, discord.Member) and is_staff(i.user):
            return True
        await respond(i, err("Staff only."), ephemeral=True)
        return False
    return app_commands.check(pred)


def admin_only():
    async def pred(i: discord.Interaction):
        if isinstance(i.user, discord.Member) and is_admin(i.user):
            return True
        await respond(i, err("Admins only."), ephemeral=True)
        return False
    return app_commands.check(pred)


async def dm(uid: int, view):
    try:
        user = bot.get_user(uid) or await bot.fetch_user(uid)
        await user.send(view=view, allowed_mentions=NO_PING)
    except discord.HTTPException:
        pass


async def alert(view):
    sent = False
    if LOG_CHANNEL_ID:
        try:
            ch = await chan(LOG_CHANNEL_ID)
            await ch.send(view=view, allowed_mentions=NO_PING)  # type: ignore
            sent = True
        except discord.HTTPException:
            pass
    return sent


async def upsert_message(key: str, channel_id: int, view) -> Optional[discord.Message]:
    ch = await chan(channel_id)
    mid = await kv_get(key)
    if mid:
        try:
            msg = await ch.fetch_message(int(mid))  # type: ignore
            await msg.edit(view=view, allowed_mentions=NO_PING)
            return msg
        except discord.NotFound:
            pass
        except discord.HTTPException:
            log.exception("could not edit %s", key)
            return None
    msg = await ch.send(view=view, allowed_mentions=NO_PING)  # type: ignore
    await kv_set(key, str(msg.id))
    return msg


# ───────────────────── honeypot ─────────────────────
def honeypot_view(count: int) -> discord.ui.LayoutView:
    return card(
        T("**Anti-spam**\n**Honeypot**"),
        discord.ui.Section(
            T("> Do not send a message in this channel under any circumstances, you will be banned from **GlowVanilla** "
              "and you might not be able to join back later."),
            accessory=dead_button(label=f"{count:,}", emoji="👥"),
        ),
        colour=RED,
    )


# ───────────────────── server status ─────────────────────
def status_view(online: bool, players: str, maxp: str) -> discord.ui.LayoutView:
    return card(
        T("**Server Status**"),
        discord.ui.Section(T("**In-game Players:**"),
                           accessory=dead_button(label=f"{players}/{maxp}" if online else "0", emoji="👥")),
        discord.ui.Section(T("**Server Status:**"),
                           accessory=dead_button(emoji="🟢" if online else "🔴",
                                                 style=discord.ButtonStyle.success if online else discord.ButtonStyle.danger)),
        SEP(),
        T(f"Last updated: <t:{now()}:R> - GlowVanilla.net"),
        colour=GREEN if online else RED,
    )


async def update_status():
    hb = int(await kv_get("hb_ts") or 0)
    online = now() - hb <= 120
    players = await kv_get("hb_players") or "0"
    maxp = await kv_get("hb_max") or "0"
    await upsert_message("status_msg", STATUS_CHANNEL, status_view(online, players, maxp))


# ───────────────────── support / tickets ─────────────────────
SUPPORT_TYPES = {
    "general": ("General Support", "💬", "Tell us what you need help with and a staff member will be with you shortly."),
    "media": ("Media Team Support", "🎬", "Tell us about your media team question or application and include any links."),
    "report": ("Reporting", "🚨", "Tell us who you're reporting and what happened. Include the username, time and any evidence (screenshots/clips)."),
}


class SupportSelect(discord.ui.Select):
    def __init__(self):
        super().__init__(
            custom_id="support:select",
            placeholder="Choose a support category…",
            options=[discord.SelectOption(label=v[0], value=k, emoji=v[1]) for k, v in SUPPORT_TYPES.items()],
        )

    async def callback(self, i: discord.Interaction):
        await open_ticket(i, self.values[0])


class CloseBtn(discord.ui.Button):
    def __init__(self):
        super().__init__(label="Close Ticket", style=discord.ButtonStyle.danger, emoji="🔒", custom_id="ticket:close")

    async def callback(self, i: discord.Interaction):
        t = await db_one("SELECT * FROM tickets WHERE channel_id=? AND status='open'", i.channel_id)
        if not t:
            return await respond(i, err("This ticket is already closed."), ephemeral=True)
        if i.user.id != t["user_id"] and not is_staff(i.user):  # type: ignore
            return await respond(i, err("Only the ticket owner or staff can close this."), ephemeral=True)
        await db_run("UPDATE tickets SET status='closed' WHERE channel_id=?", i.channel_id)
        await respond(i, card("🔒 Closing this ticket in 5 seconds…", colour=RED))
        await asyncio.sleep(5)
        try:
            await i.channel.delete(reason=f"Ticket closed by {i.user}")  # type: ignore
        except discord.HTTPException:
            pass


def ticket_actions():
    return discord.ui.ActionRow(CloseBtn())


def support_panel_view() -> discord.ui.LayoutView:
    return card(
        T("**GlowVanilla Support**\nNeed a hand? Pick a category below and a private ticket will be opened for you.\n\n"
          "💬 **General Support**\n🎬 **Media Team Support**\n🚨 **Reporting**"),
        SEP(),
        discord.ui.ActionRow(SupportSelect()),
        timeout=None,
    )


async def open_ticket(i: discord.Interaction, kind: str):
    await i.response.defer(ephemeral=True)
    g, user = i.guild, i.user
    label, emoji, hint = SUPPORT_TYPES[kind]
    try:
        existing = await db_one("SELECT channel_id FROM tickets WHERE user_id=? AND status='open'", user.id)
        if existing and g.get_channel(existing["channel_id"]):  # type: ignore
            await i.followup.send(view=err(f"You already have an open ticket: <#{existing['channel_id']}>"), ephemeral=True)
            return
        if existing:
            await db_run("UPDATE tickets SET status='closed' WHERE channel_id=?", existing["channel_id"])
        view_perms = dict(view_channel=True, send_messages=True, read_message_history=True, attach_files=True, embed_links=True)
        overwrites = {
            g.default_role: discord.PermissionOverwrite(view_channel=False),  # type: ignore
            user: discord.PermissionOverwrite(**view_perms),
            g.me: discord.PermissionOverwrite(view_channel=True, send_messages=True, manage_channels=True),  # type: ignore
        }
        for rid in (STAFF_ROLE, ADMIN_ROLE):
            role = g.get_role(rid)  # type: ignore
            if role:
                overwrites[role] = discord.PermissionOverwrite(**view_perms, manage_messages=True)
        ch = await g.create_text_channel(  # type: ignore
            f"{kind}-{user.name}"[:90], category=g.get_channel(SUPPORT_CATEGORY), overwrites=overwrites,  # type: ignore
            topic=f"{label} | {user} ({user.id})", reason="Support ticket")
        await db_run("INSERT INTO tickets(channel_id,user_id,category,ts,status) VALUES(?,?,?,?,'open')", ch.id, user.id, kind, now())
        await ch.send(view=card(f"**{emoji} {label}**\n{user.mention}, thanks for contacting **GlowVanilla** support!\n{hint}\n\n<@&{STAFF_ROLE}>",
                                SEP(), ticket_actions()))
        await i.followup.send(view=ok(f"Ticket created: {ch.mention}"), ephemeral=True)
    except discord.HTTPException:
        log.exception("ticket failed")
        await i.followup.send(view=err("Couldn't create your ticket. Please tell a staff member."), ephemeral=True)
    # reset the dropdown so the same option can be picked again
    try:
        await i.message.edit(view=support_panel_view())  # type: ignore
    except discord.HTTPException:
        pass


# ───────────────────── linking ─────────────────────
CODE_CHARS = "ABCDEFGHJKLMNPQRSTUVWXYZ23456789"


async def make_code(did: int):
    await db_run("DELETE FROM codes WHERE discord_id=?", did)
    exp = now() + 300
    for _ in range(25):
        code = "".join(secrets.choice(CODE_CHARS) for _ in range(6))
        try:
            await db_run("INSERT INTO codes(code,discord_id,expires) VALUES(?,?,?)", code, did, exp)
            return code, exp
        except aiosqlite.IntegrityError:
            continue
    raise RuntimeError("could not generate code")


async def complete_link(code: str, uuid: str, name: str):
    code = code.strip().upper()
    if not re.fullmatch(r"[A-Z0-9]{6}", code) or not uuid or not name:
        return False, "Invalid code."
    if not valid_name(name):
        return False, "Couldn't read your username. Please try again."
    row = await db_one("SELECT * FROM codes WHERE code=?", code)
    if not row or row["expires"] < now():
        return False, "That code is invalid or has expired. Run /link on Discord again."
    if await link_by_uuid(uuid):
        return False, "This in-game account is already linked to a Discord account."
    if await link_by_discord(row["discord_id"]):
        await db_run("DELETE FROM codes WHERE code=?", code)
        return False, "That Discord account is already linked to an in-game account."
    try:
        await db_run("INSERT INTO links(discord_id,uuid,name,linked_at) VALUES(?,?,?,?)", row["discord_id"], uuid.lower(), name, now())
    except aiosqlite.IntegrityError:
        return False, "This account is already linked."
    await db_run("DELETE FROM codes WHERE code=?", code)
    try:
        user = bot.get_user(row["discord_id"]) or await bot.fetch_user(row["discord_id"])
        who = str(user)
    except discord.HTTPException:
        who = "your Discord account"
    msg_ = f"Linked to {who}!" if who == "your Discord account" else f"Linked to Discord account {who}!"
    asyncio.create_task(dm(row["discord_id"], ok(f"Your account is now linked to **{name}**.")))
    return True, msg_


async def process_referral(referee_did: int, target_name: str):
    me = await link_by_discord(referee_did)
    if not me:
        return False, "You must link your account first. Run /link on Discord."
    target = await link_by_name(target_name.strip())
    if not target:
        return False, f"{target_name} hasn't linked their account, so they can't be referred."
    if target["discord_id"] == me["discord_id"] or target["uuid"] == me["uuid"]:
        return False, "You can't refer yourself."
    if await db_one("SELECT 1 FROM referrals WHERE referee_id=?", me["discord_id"]):
        return False, "You've already used a referral."
    if await db_one("SELECT 1 FROM referrals WHERE referee_id=? AND referrer_id=?", target["discord_id"], me["discord_id"]):
        return False, "That player was referred by you, so you can't refer them back."
    try:
        await db_run("INSERT INTO referrals(referee_id,referrer_id,ts) VALUES(?,?,?)", me["discord_id"], target["discord_id"], now())
    except aiosqlite.IntegrityError:
        return False, "You've already used a referral."
    await add_ledger(target["discord_id"], "referral", REFERRAL_REWARD, f"referred {me['name']}")
    asyncio.create_task(dm(target["discord_id"], ok(f"**{me['name']}** used your referral! **{fmt(REFERRAL_REWARD)}** was added to your balance.")))
    return True, f"Referral recorded! {target['name']} earned {fmt(REFERRAL_REWARD)}."


# ───────────────────── cashouts ─────────────────────
class ApproveBtn(discord.ui.Button):
    def __init__(self):
        super().__init__(label="Approve", style=discord.ButtonStyle.success, emoji="✅", custom_id="cashout:approve")

    async def callback(self, i: discord.Interaction):
        await handle_cashout(i, True)


class DenyBtn(discord.ui.Button):
    def __init__(self):
        super().__init__(label="Deny", style=discord.ButtonStyle.danger, emoji="✖️", custom_id="cashout:deny")

    async def callback(self, i: discord.Interaction):
        await handle_cashout(i, False)


def cashout_actions():
    return discord.ui.ActionRow(ApproveBtn(), DenyBtn())


async def build_cashout_view(wid: int) -> discord.ui.LayoutView:
    w = await db_one("SELECT * FROM withdrawals WHERE id=?", wid)
    uid = w["user_id"]
    link = await link_by_discord(uid)
    e = await earnings(uid)

    def amt(kind):
        return e.get(kind, (0, 0))

    lines = [f"- invites: **{fmt(amt('invite')[0])}** ({amt('invite')[1]} invites)",
             f"- referrals: **{fmt(amt('referral')[0])}** ({amt('referral')[1]} referrals)",
             f"- added by staff: **{fmt(amt('staff')[0])}**"]
    if amt("event")[0]:
        lines.append(f"- events: **{fmt(amt('event')[0])}**")
    body = (f"**GlowVanilla Cashout Request #{wid}**\n\n"
            f"Username: {link['name'] if link else 'unknown'}\n"
            f"Discord: <@{uid}>\n"
            f"Discord ID: {uid}\n"
            f"Amount: **{fmt(w['amount'])}**\n\n"
            "How they earned it:\n" + "\n".join(lines))
    st = w["status"]
    if st == "pending":
        return card(body, SEP(), cashout_actions(), colour=BRAND)
    tail = {"approved": f"✅ **Approved** by <@{w['handled_by']}>",
            "denied": f"❌ **Denied** by <@{w['handled_by']}> (funds refunded)",
            "cancelled": "🚫 **Cancelled** by the user (funds refunded)"}[st]
    colour = {"approved": GREEN, "denied": RED, "cancelled": RED}[st]
    return card(body, SEP(), tail, colour=colour)


async def handle_cashout(i: discord.Interaction, approve: bool):
    if not is_staff(i.user):  # type: ignore
        return await respond(i, err("Staff only."), ephemeral=True)
    w = await db_one("SELECT * FROM withdrawals WHERE message_id=?", i.message.id)  # type: ignore
    if not w:
        return await respond(i, err("Couldn't find that cashout request."), ephemeral=True)
    status = "approved" if approve else "denied"
    async with bot.money_lock:
        rc, _ = await db_run("UPDATE withdrawals SET status=?, handled_by=? WHERE id=? AND status='pending'", status, i.user.id, w["id"])
        if rc != 1:
            return await respond(i, err("That request was already handled."), ephemeral=True)
        if not approve:
            await add_ledger(w["user_id"], "refund", w["amount"], f"withdrawal #{w['id']} denied")
    await i.response.edit_message(view=await build_cashout_view(w["id"]), allowed_mentions=NO_PING)
    if approve:
        await dm(w["user_id"], ok(f"Your cashout request **#{w['id']}** for **{fmt(w['amount'])}** was **approved**. A staff member will send it to you."))
    else:
        await dm(w["user_id"], err(f"Your cashout request **#{w['id']}** was **denied** and **{fmt(w['amount'])}** was returned to your balance."))


# ───────────────────── giveaways ─────────────────────
class GwEnterBtn(discord.ui.Button):
    def __init__(self):
        super().__init__(label="Enter", style=discord.ButtonStyle.primary, emoji="🎉", custom_id="gw:enter")

    async def callback(self, i: discord.Interaction):
        g = await db_one("SELECT * FROM giveaways WHERE message_id=?", i.message.id)  # type: ignore
        if not g or g["status"] != "active" or g["end_ts"] <= now():
            return await respond(i, err("This giveaway has ended."), ephemeral=True)
        good, why = await meets_reqs(i.user, g)  # type: ignore
        if not good:
            return await respond(i, err(why), ephemeral=True)
        if await db_one("SELECT 1 FROM gw_entries WHERE gw_id=? AND user_id=?", g["id"], i.user.id):
            await db_run("DELETE FROM gw_entries WHERE gw_id=? AND user_id=?", g["id"], i.user.id)
            await respond(i, info("Giveaway", "You left the giveaway."), ephemeral=True)
        else:
            await db_run("INSERT OR IGNORE INTO gw_entries(gw_id,user_id) VALUES(?,?)", g["id"], i.user.id)
            await respond(i, ok("You're in! Good luck 🍀"), ephemeral=True)
        try:
            await i.message.edit(view=await gw_view(g["id"]), allowed_mentions=NO_PING)  # type: ignore
        except discord.HTTPException:
            pass


async def meets_reqs(member: discord.Member, g) -> tuple[bool, str]:
    if g["req_role"] and not any(r.id == g["req_role"] for r in member.roles):
        return False, f"You need the <@&{g['req_role']}> role to enter."
    if g["req_invites"] and await invite_count(member.id) < g["req_invites"]:
        return False, f"You need at least **{g['req_invites']}** invites to enter."
    if g["req_linked"] and not await link_by_discord(member.id):
        return False, "You need a linked in-game account to enter. Use /link."
    return True, ""


async def gw_view(gid: int) -> discord.ui.LayoutView:
    g = await db_one("SELECT * FROM giveaways WHERE id=?", gid)
    n = (await db_one("SELECT COUNT(*) c FROM gw_entries WHERE gw_id=?", gid))["c"]
    reqs = []
    if g["req_role"]:
        reqs.append(f"Must have <@&{g['req_role']}>")
    if g["req_invites"]:
        reqs.append(f"At least **{g['req_invites']}** invites")
    if g["req_linked"]:
        reqs.append("Linked in-game account")
    req_txt = "\n".join(f"- {r}" for r in reqs) or "- None"
    head = f"🎉 **Giveaway #{gid}: {g['prize']}**\n\nHosted by: <@{g['host_id']}>\nWinners: **{g['winners']}**\nEntries: **{n}**\n\n**Requirements:**\n{req_txt}\n\n"
    if g["status"] == "active":
        return card(head + f"Ends <t:{g['end_ts']}:R>", SEP(), discord.ui.ActionRow(GwEnterBtn()))
    ids = [x for x in g["winner_ids"].split(",") if x]
    win = ", ".join(f"<@{x}>" for x in ids) or "No valid entries"
    return card(head + f"**Ended** <t:{g['end_ts']}:R>\n🏆 Winner(s): {win}", colour=RED)


async def pick_winners(g, count: int, exclude: set[int]) -> list[int]:
    rows = await db_all("SELECT user_id FROM gw_entries WHERE gw_id=?", g["id"])
    pool = []
    for r in rows:
        if r["user_id"] in exclude:
            continue
        m = guild().get_member(r["user_id"])
        if m and (await meets_reqs(m, g))[0]:
            pool.append(r["user_id"])
    random.shuffle(pool)
    return pool[:count]


async def end_giveaway(gid: int):
    rc, _ = await db_run("UPDATE giveaways SET status='ended' WHERE id=? AND status='active'", gid)
    if rc != 1:
        return False
    g = await db_one("SELECT * FROM giveaways WHERE id=?", gid)
    winners = await pick_winners(g, g["winners"], set())
    await db_run("UPDATE giveaways SET winner_ids=? WHERE id=?", ",".join(map(str, winners)), gid)
    ch = await chan(g["channel_id"])
    try:
        msg = await ch.fetch_message(g["message_id"])  # type: ignore
        await msg.edit(view=await gw_view(gid), allowed_mentions=NO_PING)
    except discord.HTTPException:
        pass
    text = (f"🎉 Congratulations {', '.join(f'<@{w}>' for w in winners)}! You won **{g['prize']}**!" if winners
            else f"😢 No valid entries for **{g['prize']}**.")
    await ch.send(view=card(text, colour=GREEN if winners else RED))  # type: ignore
    return True


# ───────────────────── invite race ─────────────────────
async def race_top(ev):
    return await db_all(
        "SELECT inviter_id, COUNT(*) c FROM invites WHERE ts>=? AND ts<=? AND valid=1 AND left=0 "
        "GROUP BY inviter_id ORDER BY c DESC, MIN(ts) ASC LIMIT 10", ev["start_ts"], ev["end_ts"])


def race_view(ev, rows, finished: bool) -> discord.ui.LayoutView:
    medals = ["🥇", "🥈", "🥉"]
    lines = []
    for n in range(10):
        who = f"<@{rows[n]['inviter_id']}> — **{rows[n]['c']}** invites" if n < len(rows) else "—"
        lines.append(f"{medals[n]}  {n + 1}. {who}" if n < 3 else f"{n + 1}th. {who}")
    if finished:
        top = f"The invite race has **ended**! {'<@%d> won **%s**!' % (rows[0]['inviter_id'], fmt(ev['prize'])) if rows else 'Nobody entered.'}"
        foot = f"Ended <t:{ev['end_ts']}:R>"
    else:
        top = f"An invite race has started! The winner will receive **{fmt(ev['prize'])}** instantly. Top invites that are legit win!"
        foot = f"Ends <t:{ev['end_ts']}:R>"
    return card(f"**Invite Race**\n\n{top}\n\n" + "\n".join(lines), SEP(),
                f"{foot}\nUpdated: <t:{now()}:R> - Refreshes every minute", colour=RED if finished else BRAND)


async def update_races():
    for ev in await db_all("SELECT * FROM events WHERE status='active'"):
        finished = ev["end_ts"] <= now()
        rows = await race_top(ev)
        winner = rows[0]["inviter_id"] if rows else None
        if finished:
            await db_run("UPDATE events SET status='ended' WHERE id=?", ev["id"])
            if winner:
                await add_ledger(winner, "event", ev["prize"], f"invite race #{ev['id']}")
                await dm(winner, ok(f"You won the invite race! **{fmt(ev['prize'])}** was added to your balance."))
        ch = await chan(RACE_CHANNEL)
        try:
            msg = await ch.fetch_message(ev["message_id"])  # type: ignore
            await msg.edit(view=race_view(ev, rows, finished), allowed_mentions=NO_PING)
        except discord.HTTPException:
            log.exception("race update failed")
        if finished and winner:
            await ch.send(view=card(f"🏆 <@{winner}> won the invite race and received **{fmt(ev['prize'])}**!", colour=GREEN))  # type: ignore


# ───────────────────── anti-raid ─────────────────────
async def quarantine(reason: str, executor: Optional[discord.Member] = None):
    g = guild()
    if await kv_get("quarantined") == "1":
        return
    await kv_set("quarantined", "1")
    me = g.me
    stripped, removed = [], []
    if executor:
        for role in executor.roles:
            if role.is_default() or not role.permissions.administrator or role >= me.top_role:
                continue
            try:
                await db_run("INSERT OR IGNORE INTO q_members(user_id,role_id) VALUES(?,?)", executor.id, role.id)
                await executor.remove_roles(role, reason=f"Anti-raid: {reason}")
                removed.append(role.name)
            except discord.HTTPException:
                pass
    for role in g.roles:
        if not role.permissions.administrator or role in me.roles or role >= me.top_role:
            continue
        try:
            await db_run("INSERT OR REPLACE INTO q_roles(role_id,perms) VALUES(?,?)", role.id, role.permissions.value)
            perms = discord.Permissions(role.permissions.value)
            perms.administrator = False
            await role.edit(permissions=perms, reason=f"Anti-raid quarantine: {reason}")
            stripped.append(role.name)
        except discord.HTTPException:
            pass
    view = card("🚨 **Anti-Raid: Server Quarantined**\n"
                f"**Reason:** {reason}\n"
                f"**Admin removed from roles:** {', '.join(stripped) or 'none'}\n"
                f"**Roles removed from member:** {', '.join(removed) or 'none'}\n\n"
                "An admin can run `/unquarantine` once it's safe.", colour=RED)
    await alert(view)
    await dm(g.owner_id, view)  # type: ignore


async def lift_quarantine() -> tuple[int, int]:
    g = guild()
    roles = members = 0
    for r in await db_all("SELECT * FROM q_roles"):
        role = g.get_role(r["role_id"])
        if role:
            try:
                await role.edit(permissions=discord.Permissions(r["perms"]), reason="Quarantine lifted")
                roles += 1
            except discord.HTTPException:
                pass
    for r in await db_all("SELECT * FROM q_members"):
        m, role = g.get_member(r["user_id"]), g.get_role(r["role_id"])
        if m and role:
            try:
                await m.add_roles(role, reason="Quarantine lifted")
                members += 1
            except discord.HTTPException:
                pass
    await db_run("DELETE FROM q_roles")
    await db_run("DELETE FROM q_members")
    await kv_set("quarantined", "0")
    return roles, members


WATCHED = {discord.AuditLogAction.channel_delete, discord.AuditLogAction.role_delete,
           discord.AuditLogAction.ban, discord.AuditLogAction.kick}


@bot.event
async def on_audit_log_entry_create(entry: discord.AuditLogEntry):
    if entry.guild.id != GUILD_ID or entry.action not in WATCHED or not entry.user:
        return
    if entry.user.id in (bot.user.id, entry.guild.owner_id):  # type: ignore
        return
    dq = bot.nuke_log[entry.user.id]
    t = time.monotonic()
    dq.append(t)
    while dq and t - dq[0] > NUKE_WINDOW:
        dq.popleft()
    if len(dq) >= NUKE_LIMIT:
        dq.clear()
        member = entry.guild.get_member(entry.user.id)
        await quarantine(f"{entry.user} did {NUKE_LIMIT}+ destructive actions in {NUKE_WINDOW}s", member)


# ───────────────────── events ─────────────────────
async def cache_invites():
    try:
        invs = await guild().invites()
    except discord.HTTPException:
        return
    bot.invite_cache = {i.code: (i.uses or 0) for i in invs}
    bot.invite_owner = {i.code: i.inviter.id for i in invs if i.inviter}


@bot.event
async def on_ready():
    if bot.ready_once:
        return
    bot.ready_once = True
    await cache_invites()
    for name, coro in (("honeypot", refresh_honeypot()), ("support", upsert_message("support_msg", SUPPORT_CHANNEL, support_panel_view())),
                       ("status", update_status())):
        try:
            await coro
        except Exception:
            log.exception("startup %s failed", name)
    tick15.start()
    minute.start()
    log.info("GlowVanilla ready as %s", bot.user)


async def refresh_honeypot():
    await upsert_message("honeypot_msg", HONEYPOT_CHANNEL, honeypot_view(guild().member_count or 0))


@bot.event
async def on_invite_create(invite: discord.Invite):
    if invite.guild and invite.guild.id == GUILD_ID:
        bot.invite_cache[invite.code] = invite.uses or 0
        if invite.inviter:
            bot.invite_owner[invite.code] = invite.inviter.id


@bot.event
async def on_invite_delete(invite: discord.Invite):
    pass  # keep the entry so a just-consumed single-use invite can still be attributed in on_member_join


@bot.event
async def on_member_join(member: discord.Member):
    g = member.guild
    if g.id != GUILD_ID:
        return
    # anti-raid
    t = time.monotonic()
    bot.join_times.append(t)
    while bot.join_times and t - bot.join_times[0] > RAID_WINDOW:
        bot.join_times.popleft()
    if len(bot.join_times) >= RAID_JOINS:
        bot.join_times.clear()
        asyncio.create_task(quarantine(f"Join flood: {RAID_JOINS}+ members in {RAID_WINDOW}s"))
    if member.bot:
        return
    # auto role
    role = g.get_role(AUTO_ROLE)
    if role:
        try:
            await member.add_roles(role, reason="Auto role")
        except discord.HTTPException:
            pass
    # invite tracking
    inviter_id, code = None, None
    try:
        invs = await g.invites()
    except discord.HTTPException:
        invs = []
    new = {i.code: (i.uses or 0) for i in invs}
    for i in invs:
        if (i.uses or 0) > bot.invite_cache.get(i.code, 0) and i.inviter:
            inviter_id, code = i.inviter.id, i.code
        if i.inviter:
            bot.invite_owner[i.code] = i.inviter.id
    if inviter_id is None:  # a single-use invite disappears once used
        gone = [c for c in bot.invite_cache if c not in new]
        if len(gone) == 1 and gone[0] in bot.invite_owner:
            inviter_id, code = bot.invite_owner[gone[0]], gone[0]
    bot.invite_cache = new
    if inviter_id:
        age = (discord.utils.utcnow() - member.created_at).days
        valid = int(age >= MIN_ACCOUNT_AGE_DAYS and inviter_id != member.id)
        rc, _ = await db_run("INSERT OR IGNORE INTO invites(invitee_id,inviter_id,code,ts,valid,left) VALUES(?,?,?,?,?,0)",
                             member.id, inviter_id, code, now(), valid)
        if rc == 0:
            await db_run("UPDATE invites SET left=0 WHERE invitee_id=?", member.id)
        elif valid:
            await add_ledger(inviter_id, "invite", INVITE_REWARD, f"invited {member}")
    # welcome
    try:
        ch = await chan(WELCOME_CHANNEL)
        await ch.send(view=card(f"Welcome to **GlowVanilla** {member.mention} ` - ` We are now at **{g.member_count:,}** members"),  # type: ignore
                      allowed_mentions=NO_PING)
    except discord.HTTPException:
        pass


@bot.event
async def on_member_remove(member: discord.Member):
    if member.guild.id == GUILD_ID:
        await db_run("UPDATE invites SET left=1 WHERE invitee_id=?", member.id)


@bot.event
async def on_message(m: discord.Message):
    if m.guild is None or m.guild.id != GUILD_ID or m.author.bot:
        return
    if m.channel.id == HONEYPOT_CHANNEL:
        if isinstance(m.author, discord.Member) and is_staff(m.author):
            return
        try:
            await m.guild.ban(m.author, reason="Honeypot channel", delete_message_seconds=3600)
            result = "banned"
        except discord.HTTPException:
            result = "could NOT be banned (check my permissions/role position)"
            try:
                await m.delete()
            except discord.HTTPException:
                pass
        await alert(info("🍯 Honeypot triggered", f"{m.author} (`{m.author.id}`) {result}."))
        return
    last = bot.act_cache.get(m.author.id, 0)
    if now() - last > 300:
        bot.act_cache[m.author.id] = now()
        await db_run("INSERT INTO activity(user_id,last_msg) VALUES(?,?) ON CONFLICT(user_id) DO UPDATE SET last_msg=excluded.last_msg",
                     m.author.id, now())


@tasks.loop(seconds=15)
async def tick15():
    try:
        await db_run("DELETE FROM codes WHERE expires<?", now())
        for r in await db_all("SELECT id FROM giveaways WHERE status='active' AND end_ts<=?", now()):
            await end_giveaway(r["id"])
    except Exception:
        log.exception("tick15")


@tasks.loop(minutes=1)
async def minute():
    for name, fn in (("status", update_status), ("races", update_races)):
        try:
            await fn()
        except Exception:
            log.exception("minute:%s", name)
    bot.minute_n += 1
    if bot.minute_n % 10 == 0:
        try:
            await refresh_honeypot()
        except Exception:
            log.exception("minute:honeypot")


# ───────────────────── slash commands ─────────────────────
def can_act(i: discord.Interaction, target: discord.Member) -> Optional[str]:
    me, user = i.guild.me, i.user  # type: ignore
    if target.id == user.id:
        return "You can't do that to yourself."
    if target.id == i.guild.owner_id or target.bot and target.id == bot.user.id:  # type: ignore
        return "You can't do that to this member."
    if target.top_role >= me.top_role:
        return "That member's top role is above mine."
    if user.id != i.guild.owner_id and target.top_role >= user.top_role:  # type: ignore
        return "That member's top role is equal to or above yours."
    return None


# ── linking ──
@bot.tree.command(name="link", description="Link your Discord account to your in-game account")
async def link_cmd(i: discord.Interaction):
    row = await link_by_discord(i.user.id)
    if row:
        return await respond(i, info("Already linked", f"You're linked to **{row['name']}**. Ask staff if you need to change it."), ephemeral=True)
    code, exp = await make_code(i.user.id)
    await respond(i, card("**Link your account**",
                          f"Your code: `{code}`\n\nJoin **GlowVanilla.net** and run:\n`/link {code}`\n\nExpires <t:{exp}:R>."), ephemeral=True)


@bot.tree.command(name="unlink", description="Unlink a member's in-game account")
@app_commands.describe(member="The Discord member to unlink")
@staff_only()
async def unlink_cmd(i: discord.Interaction, member: discord.User):
    rc, _ = await db_run("DELETE FROM links WHERE discord_id=?", member.id)
    await respond(i, ok(f"Unlinked {member.mention}.") if rc else err("That member isn't linked."), ephemeral=True)


# ── referral / invites / balance ──
@bot.tree.command(name="referral", description="Say who referred you (they must be linked too)")
@app_commands.describe(username="The in-game username of the player who referred you")
async def referral_cmd(i: discord.Interaction, username: str):
    good, msg = await process_referral(i.user.id, username)
    await respond(i, ok(msg) if good else err(msg), ephemeral=True)


@bot.tree.command(name="invites", description="See invite stats")
async def invites_cmd(i: discord.Interaction, member: Optional[discord.Member] = None):
    m = member or i.user
    total = (await db_one("SELECT COUNT(*) c FROM invites WHERE inviter_id=?", m.id))["c"]
    valid = await invite_count(m.id)
    await respond(i, info(f"Invites for {m.display_name}", f"Legit & still here: **{valid}**\nTotal tracked: **{total}**\nReward per invite: **{fmt(INVITE_REWARD)}**"), ephemeral=True)


balance_group = app_commands.Group(name="balance", description="Discord balance")
bot.tree.add_command(balance_group)


@balance_group.command(name="check", description="Check a balance")
async def bal_check(i: discord.Interaction, member: Optional[discord.Member] = None):
    if member and member.id != i.user.id and not is_staff(i.user):  # type: ignore
        return await respond(i, err("Only staff can view other people's balances."), ephemeral=True)
    m = member or i.user
    bal, e = await get_balance(m.id), await earnings(m.id)
    await respond(i, info(f"{m.display_name}'s balance",
                          f"Balance: **{fmt(bal)}**\n- invites: {fmt(e.get('invite', (0, 0))[0])}\n- referrals: {fmt(e.get('referral', (0, 0))[0])}\n"
                          f"- added by staff: {fmt(e.get('staff', (0, 0))[0])}"), ephemeral=True)


@balance_group.command(name="add", description="Add to a member's balance")
@app_commands.describe(amount="e.g. 25m, 500k")
@admin_only()
async def bal_add(i: discord.Interaction, member: discord.User, amount: str, note: str = "staff"):
    v = parse_amount(amount)
    if not v:
        return await respond(i, err("Invalid amount. Try `25m`."), ephemeral=True)
    await add_ledger(member.id, "staff", v, f"{note} (by {i.user.id})")
    await respond(i, ok(f"Added **{fmt(v)}** to {member.mention}. New balance: **{fmt(await get_balance(member.id))}**"))


@balance_group.command(name="remove", description="Remove from a member's balance")
@admin_only()
async def bal_remove(i: discord.Interaction, member: discord.User, amount: str, note: str = "staff"):
    v = parse_amount(amount)
    if not v:
        return await respond(i, err("Invalid amount. Try `25m`."), ephemeral=True)
    await add_ledger(member.id, "staff", -v, f"{note} (by {i.user.id})")
    await respond(i, ok(f"Removed **{fmt(v)}** from {member.mention}. New balance: **{fmt(await get_balance(member.id))}**"))


# ── withdraw ──
withdraw_group = app_commands.Group(name="withdraw", description="Cash out your balance")
bot.tree.add_command(withdraw_group)


@withdraw_group.command(name="request", description="Request a cashout")
@app_commands.describe(amount="e.g. 100m")
async def wd_request(i: discord.Interaction, amount: str):
    v = parse_amount(amount)
    if not v or v < MIN_WITHDRAW:
        return await respond(i, err(f"Enter a valid amount (minimum **{fmt(MIN_WITHDRAW)}**), like `100m`."), ephemeral=True)
    if not await link_by_discord(i.user.id):
        return await respond(i, err("Link your in-game account first with `/link`."), ephemeral=True)
    await i.response.defer(ephemeral=True)
    async with bot.money_lock:
        if await db_one("SELECT 1 FROM withdrawals WHERE user_id=? AND status='pending'", i.user.id):
            return await respond(i, err("You already have a pending request. Use `/withdraw status` or `/withdraw cancel`."), ephemeral=True)
        bal = await get_balance(i.user.id)
        if v > bal:
            return await respond(i, err(f"You only have **{fmt(bal)}**."), ephemeral=True)
        _, wid = await db_run("INSERT INTO withdrawals(user_id,amount,status,ts) VALUES(?,?,'pending',?)", i.user.id, v, now())
        await add_ledger(i.user.id, "withdraw", -v, f"withdrawal #{wid}")
    ch = await chan(CASHOUT_CHANNEL)
    msg = await ch.send(view=await build_cashout_view(wid), allowed_mentions=NO_PING)  # type: ignore
    await db_run("UPDATE withdrawals SET message_id=? WHERE id=?", msg.id, wid)
    await respond(i, ok(f"Cashout request **#{wid}** for **{fmt(v)}** submitted. Staff will review it soon."), ephemeral=True)


@withdraw_group.command(name="cancel", description="Cancel your pending cashout")
async def wd_cancel(i: discord.Interaction):
    async with bot.money_lock:
        w = await db_one("SELECT * FROM withdrawals WHERE user_id=? AND status='pending' ORDER BY id DESC LIMIT 1", i.user.id)
        if not w:
            return await respond(i, err("You have no pending cashout."), ephemeral=True)
        rc, _ = await db_run("UPDATE withdrawals SET status='cancelled' WHERE id=? AND status='pending'", w["id"])
        if rc != 1:
            return await respond(i, err("That request was just handled by staff."), ephemeral=True)
        await add_ledger(i.user.id, "refund", w["amount"], f"withdrawal #{w['id']} cancelled")
    await respond(i, ok(f"Cashout **#{w['id']}** cancelled. **{fmt(w['amount'])}** was returned to your balance."), ephemeral=True)
    if w["message_id"]:
        try:
            ch = await chan(CASHOUT_CHANNEL)
            msg = await ch.fetch_message(w["message_id"])  # type: ignore
            await msg.edit(view=await build_cashout_view(w["id"]), allowed_mentions=NO_PING)
        except discord.HTTPException:
            pass


@withdraw_group.command(name="status", description="Check your cashout requests")
async def wd_status(i: discord.Interaction):
    rows = await db_all("SELECT * FROM withdrawals WHERE user_id=? ORDER BY id DESC LIMIT 5", i.user.id)
    if not rows:
        return await respond(i, info("Cashouts", "You haven't requested any cashouts yet."), ephemeral=True)
    icon = {"pending": "⏳ Pending", "approved": "✅ Approved", "denied": "❌ Denied", "cancelled": "🚫 Cancelled"}
    lines = [f"**#{r['id']}** — {fmt(r['amount'])} — {icon[r['status']]} (<t:{r['ts']}:R>)" for r in rows]
    await respond(i, info("Your cashouts", "\n".join(lines) + f"\n\nBalance: **{fmt(await get_balance(i.user.id))}**"), ephemeral=True)


# ── coinflip ──
@bot.tree.command(name="coinflip", description="Flip a coin, optionally betting your balance")
@app_commands.describe(side="Heads or tails", bet=f"Optional bet from your balance, e.g. 5m")
@app_commands.choices(side=[app_commands.Choice(name="Heads", value="heads"), app_commands.Choice(name="Tails", value="tails")])
@app_commands.checks.cooldown(1, 5.0)
async def coinflip(i: discord.Interaction, side: app_commands.Choice[str], bet: Optional[str] = None):
    result = secrets.choice(["heads", "tails"])
    won = result == side.value
    if not bet:
        return await respond(i, card(f"🪙 The coin landed on **{result}**!\nYou picked **{side.value}** — {'you win! 🎉' if won else 'better luck next time.'}",
                                     colour=GREEN if won else RED))
    v = parse_amount(bet)
    if not v or v > COINFLIP_MAX:
        return await respond(i, err(f"Enter a valid bet (max **{fmt(COINFLIP_MAX)}**)."), ephemeral=True)
    async with bot.money_lock:
        bal = await get_balance(i.user.id)
        if v > bal:
            return await respond(i, err(f"You only have **{fmt(bal)}**."), ephemeral=True)
        await add_ledger(i.user.id, "coinflip", v if won else -v, f"coinflip {side.value}")
        bal = await get_balance(i.user.id)
    await respond(i, card(f"🪙 The coin landed on **{result}**!\nYou bet **{fmt(v)}** on **{side.value}** — "
                          f"{'**you won ' + fmt(v) + '!** 🎉' if won else '**you lost ' + fmt(v) + '.**'}\nBalance: **{fmt(bal)}**",
                          colour=GREEN if won else RED))


# ── events (invite race) ──
event_group = app_commands.Group(name="event", description="Server events")
event_create = app_commands.Group(name="create", description="Create an event", parent=event_group)
bot.tree.add_command(event_group)


@event_create.command(name="invite-race", description="Start an invite race")
@app_commands.describe(duration="e.g. 1d, 12h, 90m", prize="Paid to the winner's balance, e.g. 100m")
@admin_only()
async def invite_race(i: discord.Interaction, duration: str, prize: str):
    secs, amt = parse_duration(duration), parse_amount(prize)
    if not secs or not amt:
        return await respond(i, err("Use a duration like `1d` or `12h` and a prize like `100m`."), ephemeral=True)
    await i.response.defer(ephemeral=True)
    start, end = now(), now() + secs
    ev = {"start_ts": start, "end_ts": end, "prize": amt}
    ch = await chan(RACE_CHANNEL)
    msg = await ch.send(view=race_view(ev, [], False), allowed_mentions=NO_PING)  # type: ignore
    await db_run("INSERT INTO events(kind,message_id,start_ts,end_ts,prize,status) VALUES('invite_race',?,?,?,?,'active')", msg.id, start, end, amt)
    await respond(i, ok(f"Invite race started in {ch.mention}. Ends <t:{end}:R>."), ephemeral=True)  # type: ignore


@event_group.command(name="end", description="End the active invite race now")
@admin_only()
async def event_end(i: discord.Interaction):
    rc, _ = await db_run("UPDATE events SET end_ts=? WHERE status='active'", now())
    if not rc:
        return await respond(i, err("No active event."), ephemeral=True)
    await i.response.defer(ephemeral=True)
    await update_races()
    await respond(i, ok("Event ended and the winner was paid."), ephemeral=True)


# ── giveaways ──
gw_group = app_commands.Group(name="gw", description="Giveaways (staff)")
bot.tree.add_command(gw_group)


@gw_group.command(name="start", description="Start a giveaway")
@app_commands.describe(prize="What's being given away", duration="e.g. 1h, 2d", winners="Number of winners",
                       required_role="Role required to enter", min_invites="Minimum legit invites to enter",
                       must_be_linked="Require a linked in-game account", channel="Channel (default: here)")
@staff_only()
async def gw_start(i: discord.Interaction, prize: str, duration: str, winners: app_commands.Range[int, 1, 20] = 1,
                   required_role: Optional[discord.Role] = None, min_invites: app_commands.Range[int, 0, 1000] = 0,
                   must_be_linked: bool = False, channel: Optional[discord.TextChannel] = None):
    secs = parse_duration(duration)
    if not secs:
        return await respond(i, err("Use a duration like `30m`, `2h` or `1d`."), ephemeral=True)
    await i.response.defer(ephemeral=True)
    ch = channel or i.channel
    end = now() + secs
    _, gid = await db_run("INSERT INTO giveaways(channel_id,prize,winners,end_ts,req_role,req_invites,req_linked,host_id,status) VALUES(?,?,?,?,?,?,?,?,'active')",
                          ch.id, prize, winners, end, required_role.id if required_role else 0, min_invites, int(must_be_linked), i.user.id)
    msg = await ch.send(view=await gw_view(gid), allowed_mentions=NO_PING)  # type: ignore
    await db_run("UPDATE giveaways SET message_id=? WHERE id=?", msg.id, gid)
    await respond(i, ok(f"Giveaway **#{gid}** started in {ch.mention}."), ephemeral=True)  # type: ignore


@gw_group.command(name="end", description="End a giveaway early")
@staff_only()
async def gw_end(i: discord.Interaction, giveaway_id: int):
    await i.response.defer(ephemeral=True)
    done = await end_giveaway(giveaway_id)
    await respond(i, ok(f"Giveaway **#{giveaway_id}** ended.") if done else err("No active giveaway with that ID."), ephemeral=True)


@gw_group.command(name="reroll", description="Reroll winners of an ended giveaway")
@staff_only()
async def gw_reroll(i: discord.Interaction, giveaway_id: int, winners: app_commands.Range[int, 1, 20] = 1):
    g = await db_one("SELECT * FROM giveaways WHERE id=? AND status='ended'", giveaway_id)
    if not g:
        return await respond(i, err("No ended giveaway with that ID."), ephemeral=True)
    old = {int(x) for x in g["winner_ids"].split(",") if x}
    new = await pick_winners(g, winners, old)
    if not new:
        return await respond(i, err("No other valid entrants to reroll."), ephemeral=True)
    await db_run("UPDATE giveaways SET winner_ids=? WHERE id=?", ",".join(map(str, list(old) + new)), giveaway_id)
    ch = await chan(g["channel_id"])
    await ch.send(view=card(f"🎉 Reroll! Congratulations {', '.join(f'<@{w}>' for w in new)}, you won **{g['prize']}**!", colour=GREEN))  # type: ignore
    await respond(i, ok("Rerolled."), ephemeral=True)


# ── massdm (server owner only) ──
DEFAULT_RELEASE_MSG = "🎉 **GlowVanilla has officially released!** Come join us at **GlowVanilla.net** — we'd love to see you back!"


@bot.tree.command(name="massdm", description="DM all inactive members (server owner only)")
@app_commands.describe(message="Message to send (default: release announcement)", inactive_days="Inactive for at least this many days")
async def massdm(i: discord.Interaction, message: Optional[str] = None, inactive_days: app_commands.Range[int, 1, 365] = 14):
    if i.user.id != i.guild.owner_id:  # type: ignore
        return await respond(i, err("Only the server owner can use this."), ephemeral=True)
    text = message or DEFAULT_RELEASE_MSG
    cutoff = now() - inactive_days * 86400
    last = {r["user_id"]: r["last_msg"] for r in await db_all("SELECT * FROM activity")}
    targets = [m for m in i.guild.members  # type: ignore
               if not m.bot and m.joined_at and m.joined_at.timestamp() < cutoff and last.get(m.id, 0) < cutoff]
    if not targets:
        return await respond(i, err("No inactive members found."), ephemeral=True)

    view = discord.ui.LayoutView(timeout=120)
    go = discord.ui.Button(label=f"Send to {len(targets)} members", style=discord.ButtonStyle.danger)
    cancel = discord.ui.Button(label="Cancel", style=discord.ButtonStyle.secondary)

    async def go_cb(inter: discord.Interaction):
        if inter.user.id != i.user.id:
            return
        await inter.response.edit_message(view=card(f"📨 Sending to **{len(targets)}** members… I'll DM you when it's done (about {len(targets) * 3 // 60 + 1} min)."))
        asyncio.create_task(run_massdm(i.user.id, targets, text))

    async def cancel_cb(inter: discord.Interaction):
        if inter.user.id == i.user.id:
            await inter.response.edit_message(view=card("Cancelled."))

    go.callback, cancel.callback = go_cb, cancel_cb
    view.add_item(discord.ui.Container(
        T(f"**Mass DM preview**\nRecipients: **{len(targets)}** members inactive for **{inactive_days}+ days**\n\n{text}"),
        SEP(), discord.ui.ActionRow(go, cancel), accent_colour=RED))
    await i.response.send_message(view=view, ephemeral=True)


async def run_massdm(owner_id: int, targets: list[discord.Member], text: str):
    sent = failed = 0
    for m in targets:
        try:
            await m.send(view=card("**GlowVanilla**", text, SEP(), "-# You're receiving this because you're a member of GlowVanilla."), allowed_mentions=NO_PING)
            sent += 1
        except discord.HTTPException:
            failed += 1
        await asyncio.sleep(3)
    await dm(owner_id, card(f"📨 **Mass DM finished**\nSent: **{sent}**\nFailed (DMs closed): **{failed}**"))


# ── moderation ──
@bot.tree.command(name="mute", description="Timeout a member")
@app_commands.describe(duration="e.g. 10m, 2h, 1d (max 28d)")
@staff_only()
async def mute(i: discord.Interaction, member: discord.Member, duration: str, reason: str = "No reason provided"):
    secs = parse_duration(duration)
    if not secs or secs > 28 * 86400:
        return await respond(i, err("Use a duration like `10m`, `2h` or `1d` (max 28d)."), ephemeral=True)
    if (why := can_act(i, member)):
        return await respond(i, err(why), ephemeral=True)
    try:
        await member.timeout(timedelta(seconds=secs), reason=f"{reason} | by {i.user}")
    except discord.HTTPException:
        return await respond(i, err("I couldn't mute that member."), ephemeral=True)
    await respond(i, ok(f"Muted {member.mention} until <t:{now() + secs}:f>.\n**Reason:** {reason}"))


@bot.tree.command(name="unmute", description="Remove a member's timeout")
@staff_only()
async def unmute(i: discord.Interaction, member: discord.Member):
    try:
        await member.timeout(None, reason=f"Unmuted by {i.user}")
    except discord.HTTPException:
        return await respond(i, err("I couldn't unmute that member."), ephemeral=True)
    await respond(i, ok(f"Unmuted {member.mention}."))


@bot.tree.command(name="kick", description="Kick a member")
@staff_only()
async def kick(i: discord.Interaction, member: discord.Member, reason: str = "No reason provided"):
    if (why := can_act(i, member)):
        return await respond(i, err(why), ephemeral=True)
    try:
        await member.kick(reason=f"{reason} | by {i.user}")
    except discord.HTTPException:
        return await respond(i, err("I couldn't kick that member."), ephemeral=True)
    await respond(i, ok(f"Kicked **{member}**.\n**Reason:** {reason}"))


@bot.tree.command(name="ban", description="Ban a user")
@app_commands.describe(delete_days="Days of messages to delete (0-7)")
@staff_only()
async def ban(i: discord.Interaction, user: discord.User, reason: str = "No reason provided", delete_days: app_commands.Range[int, 0, 7] = 0):
    member = i.guild.get_member(user.id)  # type: ignore
    if member and (why := can_act(i, member)):
        return await respond(i, err(why), ephemeral=True)
    try:
        await i.guild.ban(user, reason=f"{reason} | by {i.user}", delete_message_seconds=delete_days * 86400)  # type: ignore
    except discord.HTTPException:
        return await respond(i, err("I couldn't ban that user."), ephemeral=True)
    await respond(i, ok(f"Banned **{user}**.\n**Reason:** {reason}"))


@bot.tree.command(name="unban", description="Unban a user by ID")
@staff_only()
async def unban(i: discord.Interaction, user_id: str):
    try:
        await i.guild.unban(discord.Object(int(user_id)), reason=f"Unbanned by {i.user}")  # type: ignore
    except (ValueError, discord.HTTPException):
        return await respond(i, err("Couldn't unban that ID (is it correct and banned?)."), ephemeral=True)
    await respond(i, ok(f"Unbanned `{user_id}`."))


# ── anti-raid commands ──
@bot.tree.command(name="quarantine", description="Manually quarantine the server (removes Administrator from all roles)")
@admin_only()
async def quarantine_cmd(i: discord.Interaction, reason: str = "Manual quarantine"):
    await i.response.defer(ephemeral=True)
    await quarantine(f"{reason} (by {i.user})")
    await respond(i, ok("Quarantine triggered."), ephemeral=True)


@bot.tree.command(name="unquarantine", description="Restore roles after a quarantine")
@admin_only()
async def unquarantine_cmd(i: discord.Interaction):
    await i.response.defer(ephemeral=True)
    r, m = await lift_quarantine()
    await respond(i, ok(f"Quarantine lifted. Restored **{r}** roles and **{m}** member role assignments."), ephemeral=True)


@bot.tree.error
async def on_app_error(i: discord.Interaction, error: app_commands.AppCommandError):
    if isinstance(error, app_commands.CommandOnCooldown):
        return await respond(i, err(f"Slow down! Try again in {error.retry_after:.0f}s."), ephemeral=True)
    if isinstance(error, app_commands.CheckFailure):
        return  # the check already replied
    log.exception("command error", exc_info=error)
    try:
        await respond(i, err("Something went wrong. Please try again."), ephemeral=True)
    except discord.HTTPException:
        pass


# ───────────────────── web API ─────────────────────
# The Skript on the Minecraft server talks to /api/mc/* (plain text replies: "OK|message" or "ERR|message").
def authed(request: web.Request) -> bool:
    return bool(API_KEY) and hmac.compare_digest(request.headers.get("X-API-Key", ""), API_KEY)


def txt(good: bool, msg: str) -> web.Response:
    return web.Response(text=f"{'OK' if good else 'ERR'}|{msg.replace('|', '/').replace('**', '')}", content_type="text/plain")


async def mc_link(request: web.Request):
    if not authed(request):
        return web.Response(status=401, text="ERR|unauthorized")
    d = await request.post()
    good, msg = await complete_link(str(d.get("code", "")), str(d.get("uuid", "")).strip(), str(d.get("name", "")).strip())
    return txt(good, msg)


async def mc_referral(request: web.Request):
    if not authed(request):
        return web.Response(status=401, text="ERR|unauthorized")
    d = await request.post()
    me = await link_by_uuid(str(d.get("uuid", "")))
    if not me:
        return txt(False, "You must link your account first. Run /link on Discord.")
    if valid_name(str(d.get("name", ""))) and d.get("name") != me["name"]:
        await db_run("UPDATE links SET name=? WHERE uuid=?", str(d["name"]), me["uuid"])
    good, msg = await process_referral(me["discord_id"], str(d.get("target", "")))
    return txt(good, msg)


async def mc_heartbeat(request: web.Request):
    if not authed(request):
        return web.Response(status=401, text="ERR|unauthorized")
    d = await request.post()
    await kv_set("hb_ts", str(now()))
    await kv_set("hb_players", str(int(float(d.get("online", 0) or 0))))
    await kv_set("hb_max", str(int(float(d.get("max", 0) or 0))))
    # players=uuid,name;uuid,name;  -> keep linked usernames correct
    for entry in str(d.get("players", "")).split(";"):
        uuid, _, name = entry.partition(",")
        uuid, name = uuid.strip().lower(), name.strip()
        if uuid and valid_name(name):
            await db_run("UPDATE links SET name=? WHERE uuid=? AND name<>?", name, uuid, name)
    return txt(True, "ok")


async def mc_linked(request: web.Request):
    if not authed(request):
        return web.Response(status=401, text="ERR|unauthorized")
    row = await link_by_uuid(request.match_info["uuid"])
    return txt(True, str(row["discord_id"])) if row else txt(False, "not linked")


async def api_status(request: web.Request):
    hb = int(await kv_get("hb_ts") or 0)
    return web.json_response({"online": now() - hb <= 120, "players": int(await kv_get("hb_players") or 0),
                              "max_players": int(await kv_get("hb_max") or 0), "updated": hb,
                              "members": guild().member_count if bot.ready_once and guild() else None},
                             headers={"Access-Control-Allow-Origin": "*"})


async def index(request: web.Request):
    return web.Response(content_type="text/html", text=(
        "<!doctype html><meta name=viewport content='width=device-width,initial-scale=1'><title>GlowVanilla</title>"
        "<body style='font-family:system-ui;background:#111;color:#ffe9a8;display:grid;place-items:center;height:100vh;margin:0'>"
        "<div style='text-align:center'><h1>GlowVanilla</h1><p>API online · <a style='color:#ffe9a8' href='/api/status'>/api/status</a></p></div>"))


async def start_web():
    app = web.Application()
    app.add_routes([
        web.get("/", index), web.get("/health", lambda r: web.Response(text="ok")),
        web.get("/api/status", api_status),
        web.post("/api/mc/link", mc_link), web.post("/api/mc/referral", mc_referral),
        web.post("/api/mc/heartbeat", mc_heartbeat), web.get("/api/mc/linked/{uuid}", mc_linked),
    ])
    bot.runner = web.AppRunner(app)
    await bot.runner.setup()
    await web.TCPSite(bot.runner, "0.0.0.0", PORT).start()
    log.info("API listening on :%s", PORT)


if __name__ == "__main__":
    if not (TOKEN and GUILD_ID and API_KEY):
        raise SystemExit("Set DISCORD_TOKEN, GUILD_ID and API_KEY environment variables.")
    bot.run(TOKEN)
