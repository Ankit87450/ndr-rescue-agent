import logging
import re

PHONE = re.compile(r"(?<!\d)(?:\+?91[\s-]?)?[6-9]\d{4}[\s-]?\d{5}(?!\d)")
EMAIL = re.compile(r"[\w.+-]+@[\w-]+\.[\w.-]+")
PIN = re.compile(r"(?<!\d)[1-9]\d{5}(?!\d)")
LONGNUM = re.compile(r"(?<!\d)\d{9,}(?!\d)")   # card/account/awb-like long digit runs


def mask(text, names=()):
    """Strip things that identify a person before text goes to an LLM or a log."""
    if not text:
        return text
    t = EMAIL.sub("[EMAIL]", text)
    t = PHONE.sub("[PHONE]", t)
    t = PIN.sub("[PIN]", t)
    t = LONGNUM.sub("[NUM]", t)
    for n in names:
        for part in str(n or "").split():
            if len(part) > 2:
                t = re.sub(re.escape(part), "[NAME]", t, flags=re.I)
    return t


def mask_phone(p):
    p = str(p or "")
    return "xxxxxx" + p[-4:] if len(p) >= 4 else "xxxx"


class MaskingFilter(logging.Filter):
    """Mask the message template and any string arguments, leaving the arg shape alone
    (uvicorn's access formatter unpacks record.args)."""

    def filter(self, record):
        try:
            if isinstance(record.msg, str):
                record.msg = mask(record.msg)
            if isinstance(record.args, tuple):
                record.args = tuple(mask(a) if isinstance(a, str) else a for a in record.args)
            elif isinstance(record.args, dict):
                record.args = {k: mask(v) if isinstance(v, str) else v for k, v in record.args.items()}
        except Exception:
            pass
        return True


def install_log_masking():
    f = MaskingFilter()
    root = logging.getLogger()
    for h in root.handlers:
        h.addFilter(f)
    for name in ("uvicorn", "uvicorn.access", "uvicorn.error", "app", "app.agent", "app.tms", "app.llm"):
        logging.getLogger(name).addFilter(f)
    logging.getLogger("httpx").setLevel(logging.WARNING)
