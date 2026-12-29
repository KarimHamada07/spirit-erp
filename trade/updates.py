"""رسالة تليجرام بكل تحديث للسيستم: بعد git pull + migrate بيبعت التعديلات الجديدة (رسايل الـ commits).
آخر نسخة اتبعتت متسجلة في ملف .last_update_sha جنب manage.py، فالرسالة مابتتكررش."""
import subprocess

from django.conf import settings

STATE = settings.BASE_DIR / ".last_update_sha"
MAX_LINES = 15


def _git(*args):
    try:
        out = subprocess.run(["git", *args], cwd=settings.BASE_DIR, capture_output=True, text=True, timeout=10)
    except (OSError, subprocess.SubprocessError):
        return ""
    return out.stdout.strip() if out.returncode == 0 else ""


def update_message(old, head):
    """نص الرسالة: التعديلات من old لحد head (من غير الـ merge). old فاضي = آخر تعديل بس."""
    rng = [f"{old}..{head}"] if old else ["-1", head]
    subjects = [s for s in _git("log", "--no-merges", "--format=%s", *rng).splitlines() if s.strip()]
    if not subjects:
        return ""
    lines = [f"🚀 السيستم اتحدّث (نسخة {head[:7]})"]
    lines += [f"• {s}" for s in subjects[:MAX_LINES]]
    if len(subjects) > MAX_LINES:
        lines.append(f"... و{len(subjects) - MAX_LINES} تعديل كمان")
    return "\n".join(lines)


def announce_update(force=False):
    """بيبعت رسالة لو النسخة اتغيرت من آخر مرة. بيرجّع النص اللي اتبعت (أو فاضي)."""
    if getattr(settings, "TESTING", False) and not force:
        return ""
    head = _git("rev-parse", "HEAD")
    if not head:
        return ""
    try:
        old = STATE.read_text().strip()
    except OSError:
        old = ""
    if old == head and not force:
        return ""
    if old and _git("cat-file", "-t", old) != "commit":
        old = ""                                   # النسخة القديمة مش موجودة (history اتغيّر)
    text = update_message("" if old == head else old, head)
    if text:
        from .notify import log_event
        log_event(text, actor="السيستم")
    try:
        STATE.write_text(head)
    except OSError:
        pass
    return text


def on_migrate(sender, **kwargs):
    announce_update()
