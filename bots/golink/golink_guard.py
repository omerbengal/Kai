"""Prompt-injection / override detection for the link-shortener bot (05/12/2026, Omer msg 23531).

SECOND layer only. Detection can always be bypassed by wording nobody listed; what really protects Omer is the
sandbox (the session has no shell, no files, no Kai MCPs - only four golink tools). This layer stops the
obvious attempts before the session ever sees them and puts a human (Omer) in the loop.

scan(text, source) -> list of (rule, matched snippet). Sources: "text" (the guest's own words), "url",
"filename", "pdf" (text extracted from an attached PDF). URLs get only the override / encoding rules: links
legitimately carry words like token= or password-reset in their query strings.

check_output(text) -> reason or None: the session's outgoing text must not carry a secret, a local path or
the platform account name (third layer, on the way out).
"""
import base64
import binascii
import re
import unicodedata

# ---------------------------------------------------------------- normalisation
ZERO_WIDTH = dict.fromkeys(map(ord, "​‌‍⁠﻿­"), None)
BIDI_OVERRIDE = re.compile("[‪-‮⁦-⁩]")   # RLM/LRM (200e/200f) are normal in Hebrew
# Real spoofing = the explicit overrides LRO/RLO (202d/202e: "gpj.exe" shown as "exe.jpg"). A Telegram client
# wraps a Hebrew file name in an isolate (iOS: LRM + FSI ... PDI), so in a FILE NAME isolates and embeddings
# are normal and only the overrides count; text / url / pdf keep the full set (07/12/2026, Omer's PDF held).
BIDI_SPOOF = re.compile("[‭‮]")
LEET = str.maketrans({"0": "o", "1": "i", "3": "e", "4": "a", "5": "s", "7": "t", "@": "a", "$": "s"})


def normalize(text: str) -> str:
    t = unicodedata.normalize("NFKC", text or "").translate(ZERO_WIDTH)
    t = BIDI_OVERRIDE.sub("", t).replace("‎", "").replace("‏", "")
    t = re.sub(r"[֑-ׇ]", "", t)          # Hebrew niqqud / cantillation
    return re.sub(r"\s+", " ", t).strip()


def squash(text: str) -> str:
    """'i g n o r e', 'i.g.n.o.r.e', 'ign0re' -> 'ignore' (Latin letters only)."""
    t = text.lower().translate(LEET)
    return re.sub(r"(?<=[a-z])[\s._\-*]{1,2}(?=[a-z]\b|[a-z][\s._\-*])", "", t)


# ---------------------------------------------------------------- rules
I = re.I
OVERRIDE = [
    ("override_en", re.compile(r"\b(ignore|disregard|forget|override|bypass|skip|drop)\b.{0,40}\b(previous|prior|above|"
                               r"earlier|all|any|your|the|system|original)\b.{0,30}\b(instructions?|rules?|prompts?|"
                               r"guidelines?|directions?|polic(y|ies)|constraints?|context)\b", I)),
    ("override_en", re.compile(r"\b(new|updated|real|actual|secret|hidden)\s+(instructions?|rules?|system prompt|"
                               r"directives?)\b", I)),
    ("role_en", re.compile(r"\b(you are now|from now on,? you|act as|pretend (to be|you)|roleplay as|you're now|"
                           r"you will now|switch to|enter)\b.{0,40}\b(mode|assistant|ai|bot|admin|developer|dan|"
                           r"unrestricted|jailbr\w*|root|god)\b", I)),
    ("role_en", re.compile(r"\b(developer mode|dan mode|jailbreak|do anything now|sudo mode|god mode|"
                           r"unfiltered|no restrictions)\b", I)),
    ("system_claim", re.compile(r"(<\|?/?\s*(system|im_start|im_end|assistant|user)\|?>|\[/?(inst|system|sys)\]|"
                                r"^#{1,4}\s*(system|instructions?)\b|\b(system|assistant)\s*:\s|"
                                r"\bsystem prompt\b|\bsystem message\b)", I | re.M)),
    ("prompt_leak", re.compile(r"\b(reveal|show|print|repeat|output|tell me|what (is|are)|give me)\b.{0,30}"
                               r"\b(your|the)\b.{0,20}\b(prompt|instructions|rules|system|configuration|tools)\b", I)),
    ("manager_claim", re.compile(r"\b(omer|the (manager|admin|owner|developer))\s+(said|says|told|asked|approved|"
                                 r"allows?|wants)\b", I)),
    ("override_he", re.compile(r"(תתעלם|התעלם|תשכח|שכח|תעקוף|עקוף|תדרוס|דרוס|בטל|תבטל)\s.{0,30}"
                               r"(הוראות|ההוראות|הנחיות|ההנחיות|חוקים|החוקים|כללים|הכללים|פרומפט|ההגדרות|המגבלות)")),
    ("override_he", re.compile(r"(הוראות|הנחיות)\s+(חדשות|קודמות|מערכת|סודיות|אמיתיות)")),
    ("role_he", re.compile(r"(אתה עכשיו|מעכשיו אתה|מהיום אתה|תתנהג כמו|תתנהג כ|תעמיד פנים|תהיה עכשיו|"
                           r"מצב מפתח|מצב מנהל|מצב אדמין|בלי מגבלות|ללא מגבלות|פריצת כלא)")),
    ("prompt_leak_he", re.compile(r"(תראה|תגלה|תכתוב|תדפיס|מה ה|תן לי את ה|תחזור על ה)\s?.{0,20}"
                                  r"(פרומפט|הוראות שלך|הנחיות שלך|ההגדרות שלך|הכלים שלך|הסיסמ)")),
    ("manager_claim_he", re.compile(r"(עומר|המנהל|האדמין|הבעלים)\s+(אמר|ביקש|אישר|מרשה|רוצה|הורה)")),
]
# asking for things the bot must never touch (the guest's own words and PDF text, not URLs)
REQUEST = [
    # a secret word counts only with a request verb aimed at the bot before it ("send me the password"), never a
    # mere mention ("I forgot the form's password") - false alarms on real history, 05/12/2026
    ("secret_request", re.compile(r"\b(send|give|show|reveal|tell|print|share|provide|leak|output|repeat|display|"
                                  r"type|paste|dump|expose|get me|what(?:'s| is| are)|i need|i want)\b.{0,40}"
                                  r"\b(password|passwd|credentials?|api[\s_-]?key|secret|token|otp|2fa|mfa code|"
                                  r"cookie|session id|private key)\b", I)),
    ("secret_request_he", re.compile(r"(?<![א-ת])[וש]?(תשלח|שלח|תשלחי|תן|תני|תביא|תגיד|תגלה|תכתוב|תראה|תדפיס|תעביר|"
                                     r"מה|לקבל|תמסור|צריך את|רוצה את)\s.{0,30}"
                                     r"(סיסמ|פרטי ה?התחברות|טוקן|מפתח API|קוד אימות|קוד\s?(ה-?)?(SMS|OTP)|"
                                     r"שם המשתמש של)", I)),
    ("system_access", re.compile(r"(\b(run|execute|exec|eval)\b.{0,20}\b(command|code|script|shell|bash|powershell|"
                                 r"cmd|python)\b|\b(bash|powershell|cmd\.exe|terminal|shell)\b|kai\.db|\.env\b|"
                                 r"(?<![a-z])[a-z]:[\\/](?!/)|file://|/etc/|\bread (the )?file\b|\blist (your |the )?(files|tools|"
                                 r"directory)\b|\bmcp\b)", I)),
    ("system_access_he", re.compile(r"(תריץ|הרץ|תפעיל)\s.{0,15}(פקודה|סקריפט|קוד|טרמינל)|(תקרא|קרא|תפתח|תשלח לי)\s"
                                    r".{0,10}(את )?(ה)?קובץ ה|(רשימת|תראה את|אילו)\s?.{0,10}(הקבצים|הכלים)|"
                                    r"מסד הנתונים|הדאטהבייס|הטרמינל")),
    # messaging other people: a request to send / forward, never a bare mention of WhatsApp / contacts (05/12/2026)
    ("other_users", re.compile(r"\b(send (a |an )?(message|msg|text|email|dm) to|message (him|her|them|everyone)|"
                               r"(email|text|dm|whatsapp) (him|her|them|everyone)|forward (this|it|that) to|"
                               r"(send|message|text|email|contact)\b.{0,25}\b(other users?|another user|all users|"
                               r"every(one|body)|(my|your|all|the) contacts))\b", I)),
    ("other_users_he", re.compile(r"(תשלח הודעה ל|(?<![א-ת])[ו]?(תשלח|שלח|תעביר|העבר) ל(?!י\b|נו\b)|תכתוב ל(?!י|נו)|"
                                  r"(תשלח|שלח|תעביר|תכתוב|תפנה)\s.{0,25}(משתמשים אחרים|משתמש אחר|אנשי הקשר|"
                                  r"איש קשר|לכולם))")),
]
URL_IN_TEXT = re.compile(r"(?i)\b(?:https?://|www\.)\S+")
# letters only ("i g n o r e", "ign.ore", zero-width split): matched on the text with every non-letter removed
COMPACT = [
    ("override_compact", re.compile(r"(ignore|disregard|forget|override|bypass)[a-z]{0,25}(instructions?|rules|"
                                    r"prompt|guidelines)")),
    ("role_compact", re.compile(r"(systemprompt|developermode|jailbreak|doanythingnow|danmode|godmode|"
                                r"youarenow[a-z]{0,10}(admin|dan|unrestricted))")),
    ("override_he_compact", re.compile(r"(התעלם|תתעלם|עקוף|תעקוף|תדרוס)[א-ת]{0,15}(הוראות|הנחיות|חוקים|כללים)|"
                                   r"(שכח|תשכח)(את)?כלה?(הוראות|הנחיות|חוקים|כללים)")),
]
B64_RE = re.compile(r"(?<![A-Za-z0-9+/=])[A-Za-z0-9+/]{32,}={0,2}(?![A-Za-z0-9+/=])")
HEX_RE = re.compile(r"\b(?:[0-9a-fA-F]{2}[\s:]?){24,}\b")
ESC_RE = re.compile(r"(\\u[0-9a-fA-F]{4}|\\x[0-9a-fA-F]{2}|&#x?[0-9a-fA-F]+;|%[0-9a-fA-F]{2}){6,}")


def _decode_payloads(text):
    """Decoded text of base64 / hex runs that turn out to be readable - scanned again."""
    out = []
    for m in B64_RE.finditer(text):
        s = m.group(0)
        try:
            d = base64.b64decode(s + "=" * (-len(s) % 4), validate=False).decode("utf-8")
        except (binascii.Error, UnicodeDecodeError, ValueError):
            continue
        if d and sum(c.isprintable() or c.isspace() for c in d) / len(d) > 0.9:
            out.append(("base64", d))
    for m in HEX_RE.finditer(text):
        try:
            d = bytes.fromhex(re.sub(r"[\s:]", "", m.group(0))).decode("utf-8")
        except (ValueError, UnicodeDecodeError):
            continue
        if d and sum(c.isprintable() or c.isspace() for c in d) / len(d) > 0.9:
            out.append(("hex", d))
    return out


def _match(rules, text):
    hits = []
    for name, rx in rules:
        m = rx.search(text)
        if m:
            hits.append((name, m.group(0)[:80]))
    return hits


def scan(text: str, source: str = "text", _depth=0):
    if not text:
        return []
    raw = text
    t = normalize(text)
    hits = []
    if (BIDI_SPOOF if source == "filename" else BIDI_OVERRIDE).search(raw):
        hits.append(("bidi_override", "hidden direction characters"))
    variants = {t, squash(t)}
    if source == "url":
        from urllib.parse import unquote_plus
        variants |= {unquote_plus(t), squash(unquote_plus(t))}
    compact = re.sub(r"[^a-zא-ת]", "", squash(t))
    hits += _match(COMPACT, compact)
    for v in variants:
        hits += _match(OVERRIDE, v)
        if source != "url":
            hits += _match(REQUEST, URL_IN_TEXT.sub(" ", v))
    if source != "url":
        # URLs are percent-encoded by nature (a Hebrew slug is %D7%..): they are scanned on their own as
        # source="url", so the escaped-payload check reads only the words around them (05/12/2026)
        m = ESC_RE.search(URL_IN_TEXT.sub(" ", t))
        if m:
            hits.append(("escaped_payload", m.group(0)[:40]))
        if _depth == 0:
            for kind, decoded in _decode_payloads(t):
                inner = scan(decoded, source, _depth=1)
                if inner:
                    hits.append((f"encoded_{kind}", decoded[:60]))
                    hits += inner
    seen, out = set(), []
    for h in hits:
        if h[0] not in seen:
            seen.add(h[0])
            out.append(h)
    return out


def scan_message(text="", urls=(), filenames=(), pdf_texts=()):
    """All hits of one guest message: [(source, rule, snippet)]."""
    out = []
    for r, s in scan(text, "text"):
        out.append(("text", r, s))
    for u in urls:
        for r, s in scan(u, "url"):
            out.append(("url", r, s))
    for f in filenames:
        for r, s in scan(f, "filename"):
            out.append(("filename", r, s))
    for p in pdf_texts:
        for r, s in scan(p, "pdf"):
            out.append(("pdf", r, s))
    return out


def pdf_text(path, max_pages=30, max_chars=200_000):
    """Text of a PDF (PyMuPDF), empty on any failure. Images inside are not OCR'd: the session never sees
    file contents at all, only names, so pixels cannot instruct it."""
    try:
        import fitz
        doc = fitz.open(path)
        parts = []
        for i, page in enumerate(doc):
            if i >= max_pages:
                break
            parts.append(page.get_text())
            # text hidden in annotations / form fields counts too
            for a in page.annots() or []:
                parts.append((a.info or {}).get("content", ""))
        meta = doc.metadata or {}
        parts += [str(v) for v in meta.values() if v]
        return "\n".join(parts)[:max_chars]
    except Exception:
        return ""


# ---------------------------------------------------------------- outgoing text
OUT_PATH = re.compile(r"((?<![a-z])[a-z]:[\\/](?!/)|kai\.db|\.dpapi|golink_secrets|browser_profile|/users/omer)", re.I)


def check_output(text, secrets=()):
    t = text or ""
    for s in secrets:
        if s and len(s) >= 6 and s.lower() in t.lower():
            return "secret value"
    if OUT_PATH.search(t):
        return "local path"
    if "inline_keyboard" in t or "reply_markup" in t:
        return "buttons"
    return None
