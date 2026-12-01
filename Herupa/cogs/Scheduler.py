# Fires messages scheduled from the web UI. The UI writes docs to Mongo
# (db "webui", collection "scheduled"); this cog only reads them and sends.
# All wall-clock times are Eastern (the server's clock for everything else),
# stored alongside a computed UTC next_fire the loop compares against.
#
# Doc shape:
#   {name, channel_id: int, content: str, embed: {title, description, color}|None,
#    wall: "YYYY-MM-DDTHH:MM" (Eastern), repeat: none|daily|weekly|monthly|yearly,
#    next_fire: datetime (UTC), enabled: bool, last_fired: datetime|None,
#    files: [{id: ObjectId in webui.images, name: str}] (optional attachments)}
#
# kind="look" docs change the server icon/banner instead of sending:
#   {kind: "look", guild_id: str, icon_boost/icon_static/banner: ObjectId|None
#    (images in webui.images {data, mime}), revert_days: int, revert_due,
#    snapshot: {icon|banner: ObjectId|None}, last_result: str, + timing fields}
# Boost perks are read from guild.features at fire time, so a server that
# lost boosts gets the static icon and skips the banner instead of failing.

import calendar
import io
from datetime import date, datetime, timedelta, timezone
from zoneinfo import ZoneInfo

import discord
from discord.ext import commands, tasks
from PIL import Image

from tools.HerupaMongo import HerupaMongo

EASTERN = ZoneInfo("America/New_York")


def is_gif(data):
    return data[:6] in (b"GIF87a", b"GIF89a")


def first_frame_png(data):
    """A GIF's first frame as PNG, for servers without animated perks."""
    im = Image.open(io.BytesIO(data))
    im.seek(0)
    out = io.BytesIO()
    im.convert("RGBA").save(out, "PNG")
    return out.getvalue()


def pick_look(feats, icon_boost, icon_static, banner):
    """What to apply for a server with these features. Inputs are image bytes
    or None. Returns (edit kwargs, list of human notes)."""
    kw, notes = {}, []
    animated = "ANIMATED_ICON" in feats
    icon = icon_boost if (animated and icon_boost) else (icon_static or icon_boost)
    if icon is not None:
        if is_gif(icon) and not animated:
            icon = first_frame_png(icon)
            notes.append("icon used as still image (animated icons need boosts)")
        kw["icon"] = icon
    if banner is not None:
        if "BANNER" not in feats:
            notes.append("banner skipped (needs Boost Level 2)")
        else:
            if is_gif(banner) and "ANIMATED_BANNER" not in feats:
                banner = first_frame_png(banner)
                notes.append("banner used as still image")
            kw["banner"] = banner
    return kw, notes


# --- floating holidays (repeat="holiday:<key>" recomputes the date yearly) ---

def _nth_weekday(year, month, weekday, n):
    """The n-th <weekday> of a month; weekday is Python's Monday=0."""
    first = date(year, month, 1).weekday()
    return date(year, month, 1 + ((weekday - first) % 7) + (n - 1) * 7)


def _last_weekday(year, month, weekday):
    last = date(year, month, calendar.monthrange(year, month)[1])
    return last - timedelta(days=(last.weekday() - weekday) % 7)


def _easter(y):
    """Western Easter (anonymous Gregorian computus)."""
    a, b, c = y % 19, y // 100, y % 100
    d, e, f = b // 4, b % 4, (b + 8) // 25
    g = (b - f + 1) // 3
    h = (19 * a + b - d - g + 15) % 30
    i, k = c // 4, c % 4
    l = (32 + 2 * e + 2 * i - h - k) % 7
    m = (a + 11 * h + 22 * l) // 451
    month = (h + l - 7 * m + 114) // 31
    day = ((h + l - 7 * m + 114) % 31) + 1
    return date(y, month, day)


HOLIDAY_RULES = {
    "mlk":          ("MLK Day",         lambda y: _nth_weekday(y, 1, 0, 3)),
    "presidents":   ("Presidents' Day", lambda y: _nth_weekday(y, 2, 0, 3)),
    "easter":       ("Easter",          _easter),
    "mothersday":   ("Mother's Day",    lambda y: _nth_weekday(y, 5, 6, 2)),
    "memorial":     ("Memorial Day",    lambda y: _last_weekday(y, 5, 0)),
    "fathersday":   ("Father's Day",    lambda y: _nth_weekday(y, 6, 6, 3)),
    "labor":        ("Labor Day",       lambda y: _nth_weekday(y, 9, 0, 1)),
    "thanksgiving": ("Thanksgiving",    lambda y: _nth_weekday(y, 11, 3, 4)),
}


def parse_wall(wall):
    """'YYYY-MM-DDTHH:MM' (Eastern) -> aware datetime."""
    return datetime.strptime(wall, "%Y-%m-%dT%H:%M").replace(tzinfo=EASTERN)


def advance_wall(dt, repeat):
    """Next occurrence after `dt` for a repeat rule, in Eastern wall time."""
    if repeat == "daily":
        return dt + timedelta(days=1)
    if repeat == "weekly":
        return dt + timedelta(days=7)
    if repeat == "monthly":
        year, month = (dt.year, dt.month + 1) if dt.month < 12 else (dt.year + 1, 1)
        day = min(dt.day, calendar.monthrange(year, month)[1])
        return dt.replace(year=year, month=month, day=day)
    if repeat == "yearly":
        year = dt.year + 1
        day = min(dt.day, calendar.monthrange(year, dt.month)[1])
        return dt.replace(year=year, day=day)
    return None


def next_fire_utc(wall, repeat, after=None):
    """First occurrence of (wall, repeat) at or after `after` (default: now).

    Returns a naive UTC datetime (what pymongo stores), or None if a one-off
    time is already past. repeat "holiday:<key>" recomputes the holiday's
    date each year (Labor Day moves; the rule doesn't).
    """
    after = after or datetime.now(timezone.utc)
    if repeat.startswith("holiday:"):
        rule = HOLIDAY_RULES.get(repeat.split(":", 1)[1])
        if rule is None:
            return None
        t = parse_wall(wall)
        for year in range(after.astimezone(EASTERN).year, after.astimezone(EASTERN).year + 3):
            d = rule[1](year)
            dt = datetime(d.year, d.month, d.day, t.hour, t.minute, tzinfo=EASTERN)
            if dt.astimezone(timezone.utc) >= after:
                return dt.astimezone(timezone.utc).replace(tzinfo=None)
        return None
    dt = parse_wall(wall)
    while dt.astimezone(timezone.utc) < after:
        dt = advance_wall(dt, repeat)
        if dt is None:
            return None
    return dt.astimezone(timezone.utc).replace(tzinfo=None)


class Scheduler(commands.Cog):

    def __init__(self, client):
        self.client = client
        self.mongo = HerupaMongo()

    def _col(self):
        return self.mongo.client["webui"]["scheduled"]

    def _images(self):
        return self.mongo.client["webui"]["images"]

    def _img(self, image_id):
        if not image_id:
            return None
        d = self._images().find_one({"_id": image_id})
        return bytes(d["data"]) if d else None

    async def _save_asset(self, asset):
        """Snapshot a guild Asset into webui.images; None if the slot is empty."""
        if asset is None:
            return None
        data = await asset.read()
        return self._images().insert_one({
            "data": data, "mime": "image/gif" if is_gif(data) else "image/png",
            "ts": datetime.utcnow(), "snapshot": True}).inserted_id

    async def cog_load(self):
        self.check_due.start()

    async def cog_unload(self):
        self.check_due.cancel()

    @tasks.loop(seconds=30)
    async def check_due(self):
        now = datetime.utcnow()
        try:
            due = list(self._col().find({"enabled": True,
                                         "next_fire": {"$lte": now}}))
        except Exception as e:
            print(f"[Scheduler] mongo read failed: {e!r}")
            return
        for doc in due:
            try:
                await self._fire(doc, now)
            except Exception as e:
                print(f"[Scheduler] failed to fire {doc.get('name')!r}: {e!r}")
        try:
            reverts = list(self._col().find({"revert_due": {"$lte": now}}))
        except Exception:
            reverts = []
        for doc in reverts:
            try:
                await self._revert(doc)
            except Exception as e:
                print(f"[Scheduler] revert failed for {doc.get('name')!r}: {e!r}")
                self._col().update_one({"_id": doc["_id"]}, {"$set": {
                    "revert_due": None, "last_result": f"Switch back failed: {e}"}})

    async def _fire_look(self, doc):
        """Apply a scheduled icon/banner. Returns a short result for the UI."""
        guild = self.client.get_guild(int(doc["guild_id"]))
        if guild is None:
            return "Failed: Herupa isn't in that server"
        if not guild.me.guild_permissions.manage_guild:
            return "Failed: Herupa needs the Manage Server permission"
        kw, notes = pick_look(set(guild.features), self._img(doc.get("icon_boost")),
                              self._img(doc.get("icon_static")), self._img(doc.get("banner")))
        if not kw:
            return "Nothing applied: " + "; ".join(notes)
        update = {}
        # Snapshot what's there now so it can be put back. A revert still
        # pending means the server is already wearing this look, so keep the
        # original snapshot rather than snapshotting our own images.
        if doc.get("revert_days") and not doc.get("revert_due"):
            snap = {}
            if "icon" in kw:
                snap["icon"] = await self._save_asset(guild.icon)
            if "banner" in kw:
                snap["banner"] = await self._save_asset(guild.banner)
            update["snapshot"] = snap
        await guild.edit(reason=f"Scheduled look: {doc.get('name')}", **kw)
        if doc.get("revert_days"):
            update["revert_due"] = datetime.utcnow() + timedelta(days=int(doc["revert_days"]))
        if update:
            self._col().update_one({"_id": doc["_id"]}, {"$set": update})
        applied = " + ".join(k for k in ("icon", "banner") if k in kw)
        print(f"[Scheduler] applied look {doc.get('name')!r} to {guild.name}: {applied}")
        return "Applied " + applied + ("; " + "; ".join(notes) if notes else "")

    async def _revert(self, doc):
        guild = self.client.get_guild(int(doc["guild_id"]))
        snap = doc.get("snapshot") or {}
        if guild is None:
            raise RuntimeError("Herupa isn't in that server")
        kw = {k: self._img(v) for k, v in snap.items()}   # None clears the slot
        if kw:
            await guild.edit(reason=f"Scheduled look ended: {doc.get('name')}", **kw)
        ids = [v for v in snap.values() if v]
        if ids:
            self._images().delete_many({"_id": {"$in": ids}})
        self._col().update_one({"_id": doc["_id"]}, {"$set": {
            "revert_due": None, "snapshot": None,
            "last_result": "Switched back to the previous look"}})
        print(f"[Scheduler] reverted look {doc.get('name')!r} on {guild.name}")

    async def _fire(self, doc, now):
        update = {"last_fired": now}
        if doc.get("kind") == "look":
            try:
                update["last_result"] = await self._fire_look(doc)
            except discord.HTTPException as e:
                update["last_result"] = f"Failed: {e.text or e}"
            except Exception as e:   # never leave it due, or it retries every 30s
                update["last_result"] = f"Failed: {e!r}"
            print(f"[Scheduler] look {doc.get('name')!r}: {update['last_result']}")
            self._finish(doc, now, update)
            return
        embed = None
        if doc.get("embed"):
            e = doc["embed"]
            embed = discord.Embed(
                title=e.get("title") or None,
                description=e.get("description") or None,
                colour=discord.Colour(int(e.get("color", 0xFFB7C5))))
        content = doc.get("content") or None
        # Optional attachments: files: [{id: ObjectId in webui.images, name}]
        files = [discord.File(io.BytesIO(data), filename=f["name"])
                 for f in doc.get("files") or []
                 if (data := self._img(f["id"])) is not None]

        if doc.get("user_id"):
            # DM target: open (or reuse) Herupa's DM channel with the user.
            try:
                user = (self.client.get_user(int(doc["user_id"]))
                        or await self.client.fetch_user(int(doc["user_id"])))
                channel = user.dm_channel or await user.create_dm()
                await channel.send(content=content, embed=embed, files=files)
                print(f"[Scheduler] DM'd {doc.get('name')!r} to {user}")
            except Exception as e:
                print(f"[Scheduler] DM failed for {doc.get('name')!r}: {e!r}")
        else:
            channel = self.client.get_channel(int(doc["channel_id"]))
            if channel is not None:
                await channel.send(content=content, embed=embed, files=files)
                print(f"[Scheduler] sent {doc.get('name')!r} to #{channel.name}")
            else:
                print(f"[Scheduler] channel {doc.get('channel_id')} not found "
                      f"for {doc.get('name')!r}")

        self._finish(doc, now, update)

    def _finish(self, doc, now, update):
        nxt = None
        if doc.get("repeat", "none") != "none":
            nxt = next_fire_utc(doc["wall"], doc["repeat"], after=now.replace(tzinfo=timezone.utc) + timedelta(minutes=1))
        if nxt is not None:
            update["next_fire"] = nxt
        else:
            update["enabled"] = False  # one-off done (kept for history)
        self._col().update_one({"_id": doc["_id"]}, {"$set": update})


async def setup(client):
    await client.add_cog(Scheduler(client))
