"""Small single-instance bot store. No submitted URLs or message bodies are logged."""
import hashlib
import json
import sqlite3
import time
from datetime import datetime, timezone, timedelta

IST = timezone(timedelta(hours=5, minutes=30))


def day():
    return datetime.now(IST).date().isoformat()


class Store:
    def __init__(self, directory):
        self.db = sqlite3.connect(directory / "kiwi.sqlite3", isolation_level=None)
        self.db.row_factory = sqlite3.Row
        self.db.executescript("""
          PRAGMA journal_mode=WAL;
          CREATE TABLE IF NOT EXISTS users(
            id INTEGER PRIMARY KEY, seen INTEGER DEFAULT 0, private INTEGER DEFAULT 0,
            lang TEXT DEFAULT 'en', quality TEXT DEFAULT 'auto', original INTEGER DEFAULT 0,
            banned INTEGER DEFAULT 0, sudo INTEGER DEFAULT 0);
          CREATE TABLE IF NOT EXISTS rooms(id INTEGER PRIMARY KEY, title TEXT, seen INTEGER);
          CREATE TABLE IF NOT EXISTS config(name TEXT PRIMARY KEY,value TEXT);
          CREATE TABLE IF NOT EXISTS deliveries(day TEXT,platform TEXT,kind TEXT,n INTEGER,
             PRIMARY KEY(day,platform,kind));
          CREATE TABLE IF NOT EXISTS cache(k TEXT PRIMARY KEY,fileid TEXT,media TEXT,expires INTEGER);
          CREATE TABLE IF NOT EXISTS errors(at INTEGER, reason TEXT);
        """)
        if not self.get("migrated"):
            for name in ("sudoers.json","bot_stats.json"):
                path=directory/name
                if not path.exists():
                    continue
                old=json.loads(path.read_text(encoding="utf-8-sig"))
                for uid in old.get("sudo_users",[]):
                    self.change(int(uid),"sudo",1)
                for uid, u in old.get("users",{}).items():
                    self.db.execute("INSERT OR IGNORE INTO users(id,seen) VALUES(?,?)",(int(uid),int(u.get("last_active",0))))
                for cid,g in old.get("groups",{}).items():
                    self.room(int(cid),g.get("title",""),int(g.get("last_active",0)))
                if old.get("total_downloads"):
                    self.db.execute("INSERT OR IGNORE INTO deliveries VALUES('legacy','Legacy','video',?)",(int(old["total_downloads"]),))
            self.set("migrated","1")

    def get(self,key,default=""):
        row=self.db.execute("SELECT value FROM config WHERE name=?",(key,)).fetchone()
        return row[0] if row else default

    def set(self,key,value):
        self.db.execute("INSERT OR REPLACE INTO config VALUES(?,?)",(key,str(value)))

    def change(self,uid,field,value):
        if field not in ("lang","quality","original","banned","sudo","private"):
            raise ValueError("invalid preference")
        self.db.execute("INSERT OR IGNORE INTO users(id) VALUES(?)",(uid,))
        self.db.execute(f"UPDATE users SET {field}=? WHERE id=?",(value,uid))

    def user(self,uid,private=False):
        self.db.execute("""INSERT INTO users(id,seen,private) VALUES(?,?,?)
             ON CONFLICT(id) DO UPDATE SET seen=excluded.seen,private=max(private,excluded.private)""",
             (uid,int(time.time()),int(private)))
        return dict(self.db.execute("SELECT * FROM users WHERE id=?",(uid,)).fetchone())

    def room(self,cid,title,seen=None):
        self.db.execute("INSERT OR REPLACE INTO rooms VALUES(?,?,?)",(cid,title,seen or int(time.time())))

    def delivered(self,platform,kind):
        self.db.execute("""INSERT INTO deliveries VALUES(?,?,?,1)
          ON CONFLICT(day,platform,kind) DO UPDATE SET n=n+1""",(day(),platform,kind))

    def summary(self):
        total,active=self.db.execute("SELECT count(*),count(CASE WHEN seen>? THEN 1 END) FROM users WHERE seen>0",(int(time.time())-86400,)).fetchone()
        alltime,today=self.db.execute("SELECT coalesce(sum(n),0),coalesce(sum(CASE WHEN day=? THEN n END),0) FROM deliveries",(day(),)).fetchone()
        platforms="\n".join(f"{p} · {n}" for p,n in self.db.execute("SELECT platform,sum(n) FROM deliveries GROUP BY platform ORDER BY sum(n) DESC"))
        return (f"Users · {total}   Active (24h) · {active}\nDownloads today (IST) · {today}\nAll deliveries · {alltime}\n\n{platforms}")

    def error(self,reason):
        self.db.execute("INSERT INTO errors VALUES(?,?)",(int(time.time()),reason[:100]))
        self.db.execute("DELETE FROM errors WHERE rowid NOT IN (SELECT rowid FROM errors ORDER BY rowid DESC LIMIT 50)")

    def cached(self,key):
        self.db.execute("DELETE FROM cache WHERE expires<=?",(int(time.time()),))
        return self.db.execute("SELECT fileid,media FROM cache WHERE k=?",(key,)).fetchone()

    def remember(self,key,fileid,kind):
        self.db.execute("INSERT OR REPLACE INTO cache VALUES(?,?,?,?)",(key,fileid,kind,int(time.time())+86400))

    @staticmethod
    def cache_key(bot,url,quality,mode,trim):
        return hashlib.sha256(json.dumps([bot,url,quality,mode,trim]).encode()).hexdigest()
