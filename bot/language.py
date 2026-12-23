"""Localized student controls and status messages."""
from urllib.parse import urlsplit
import re
from telegram import InlineKeyboardButton


def styled_button(text, *, url=None, callback_data=None, style=None):
    action = (callback_data or "").split(":")
    name = action[1] if action[0]=="admin" else action[0]
    if style is None:
        if name in {"cancel","delete","ban","rmsudo","stopcast"}:
            style = "danger"
        elif name in {"file","retry","split","confirm","addsudo","unban"} or text.startswith("\u2713"):
            style = "success"
        else:
            style = "primary"
    return InlineKeyboardButton(text, url=url, callback_data=callback_data, style=style)


QUALITY = ("auto","360p","480p","720p","1080p","2K","4K")
LANG = {"en":"English","hi":"हिन्दी","mix":"Hinglish"}
WORDS = {
"intro": ("Download videos, music and photos in the best available quality.","उपलब्ध सबसे अच्छी क्वालिटी में वीडियो, संगीत और फ़ोटो डाउनलोड करें।","Videos, music aur photos best available quality mein download karo."),
"send": ("Send a link to get started.","शुरू करने के लिए लिंक भेजें।","Shuru karne ke liye link bhejo."),
"help": ("How to Use","कैसे इस्तेमाल करें","Kaise use karein"),
"settings": ("Settings","सेटिंग्स","Settings"),
"add": ("Add to Group","ग्रुप में जोड़ें","Group mein jodo"),
"support": ("Support","सहायता","Madad"),
"news": ("Updates Channel","अपडेट चैनल","Updates Channel"),
"quality": ("Quality","क्वालिटी","Quality"),
"file": ("Send as File","फ़ाइल भेजें","File bhejo"),
"original": ("Original file mode","ओरिजिनल फ़ाइल मोड","Original file mode"),
"language": ("Language","भाषा","Bhasha"),
"choose": ("Select quality","क्वालिटी चुनें","Quality chuno"),
"cancel": ("Cancel Download","डाउनलोड रोकें","Download roko"),
"cancelled": ("Cancelled","रद्द कर दिया","Cancel ho gaya"),
"queued": ("Queued","कतार में","Queue mein"),
"loading": ("Downloading","डाउनलोड जारी है","Download ho raha hai"),
"upload": ("Sending to Telegram","टेलीग्राम पर भेज रहे हैं","Telegram par bhej rahe hain"),
"retry": ("Retry","फिर कोशिश करें","Phir try karo"),
"ig_empty": ("Instagram returned no media. Check if the Reel opens while signed out, or retry later.","Instagram से मीडिया नहीं मिला। लॉग आउट करके रील जाँचें या बाद में कोशिश करें।","Instagram se media nahi mila. Logout karke Reel check karo ya baad mein retry karo."),
"ig_restricted": ("Instagram restricted access to this post. Please send a publicly available link.","Instagram ने इस पोस्ट का ऐक्सेस सीमित किया है। कोई सार्वजनिक लिंक भेजें।","Instagram ne is post ka access restrict kiya hai. Public link bhejo."),
"failed": ("Could not complete this request. Check the link or try again.","अनुरोध पूरा नहीं हुआ। लिंक जाँचकर फिर कोशिश करें।","Request fail hui. Link check karke phir try karo."),
"audio": ("Extract Audio","ऑडियो निकालें","Audio nikalo"),
"song": ("Identify Song","गाना पहचानें","Gaana pehchano"),
"anime": ("Find Anime","एनीमे खोजें","Anime dhundo"),
"transcript": ("Transcript","ट्रांसक्रिप्ट","Transcript"),
"delete": ("Delete","हटाएँ","Delete"),
"trim": ("Trim video","वीडियो काटें","Video trim karo"),
"trimhelp": ("Send start and end times, e.g. 00:10 00:35. Use /cancel to exit.","शुरू और अंत का समय भेजें, जैसे 00:10 00:35। रोकने के लिए /cancel भेजें।","Start aur end bhejo, jaise 00:10 00:35. Exit ke liye /cancel."),
"split": ("Split into files","भागों में भेजें","Parts mein bhejo"),
"direct": ("Direct download","सीधा डाउनलोड","Direct download"),
"large": ("Large file. Download soon or split into binary parts. Join in order before opening.","बड़ी फ़ाइल है। डाउनलोड करें या भागों में लें। खोलने से पहले क्रम से जोड़ें।","Badi file hai. Direct download karo ya parts lo. Kholne se pehle order mein jodo."),
"limit": ("Please wait before sending more requests.","अगले अनुरोध से पहले थोड़ा रुकें।","Thoda wait karo, phir try karo."),
"maintenance": ("Maintenance in progress. Please try later.","रखरखाव जारी है। बाद में कोशिश करें।","Maintenance chal raha hai. Baad mein try karo."),
"join": ("Join channel","चैनल से जुड़ें","Channel join karo"),
"again": ("Check membership","सदस्यता जाँचें","Membership check karo"),
"expired": ("This button expired or belongs to another user. Send the link again.","बटन पुराना है या किसी और का है। लिंक फिर भेजें।","Button expire ho gaya ya kisi aur ka hai. Link dobara bhejo."),
"back": ("Home","होम","Home"),
"guide": ("Send up to five links in one message. Auto asks for quality on long YouTube videos. Enable file mode for document delivery.","एक संदेश में पाँच लिंक तक भेजें। लंबे YouTube वीडियो के लिए Auto में क्वालिटी चुनें। मूल फ़ाइल पाने के लिए फ़ाइल मोड चालू करें।","Ek message mein 5 links tak bhejo. Auto mein long YouTube videos ki quality chuno. Document ke liye file mode on karo."),
"missing": ("Contact not configured yet.","संपर्क अभी उपलब्ध नहीं है।","Contact abhi set nahi hai."),
"empty": ("No match found.","कोई परिणाम नहीं मिला।","Koi match nahi mila."),
"size": ("Size","आकार","Size"),
"platform": ("Platform","प्लैटफ़ॉर्म","Platform"),
"video": ("Video","वीडियो","Video"),
"ready": ("Ready","तैयार","Ready"),
}
def tr(user,key):
    return WORDS[key][list(LANG).index(user["lang"])]

def platform(url):
    try:
        u=urlsplit(url)
        if u.scheme not in ("http","https") or not u.hostname or u.username or u.password or u.port not in (None,443,80):
            return None
    except ValueError:
        return None
    for domain,name in [("youtube.com","YouTube"),("youtu.be","YouTube"),("instagram.com","Instagram"),("instagr.am","Instagram"),("tiktok.com","TikTok"),("pin.it","Pinterest"),("pinterest.com","Pinterest"),("pinterest.in","Pinterest"),("x.com","X"),("twitter.com","X")]:
        if u.hostname==domain or u.hostname.endswith("."+domain):
            return name

def links(text):
    return list(dict.fromkeys(x for x in (m.rstrip(".,!?)>]") for m in re.findall(r"https?://[^\s<>]+",text,re.I)) if platform(x)))

def timestamp(value):
    if not re.fullmatch(r"\d{1,5}(?::[0-5]\d){0,2}",value):
        raise ValueError()
    seconds=0
    for v in value.split(":"):
        seconds=seconds*60+int(v)
    return seconds

def interval(text):
    a,b=map(timestamp,text.split())
    if not 0<=a<b<=86400:
        raise ValueError()
    return a,b

def progress(user,source,quality,info,kind="video"):
    n=info.get("downloaded_bytes") or 0
    total=info.get("total_bytes") or 0
    stage=info.get("stage") or info.get("status","queued")
    parts=[f"⬇️ {tr(user,'loading')} · {tr(user,kind)}",f"{tr(user,'platform')} · {source}",f"{tr(user,'quality')} · {quality}"]
    if total:
        pct=min(100,100*n//total)
        parts.extend([f"{tr(user,'size')} · {n/1048576:.1f} / {total/1048576:.1f} MB", "█"*(pct//10)+"░"*(10-pct//10)+f" {pct}%"])
    elif n:
        parts.append(f"{n/1048576:.1f} MB")
    parts.append(stage)
    return "\n".join(parts)
