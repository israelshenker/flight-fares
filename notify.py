"""Send alerts by Gmail and ntfy push. Credentials come from environment variables only."""
import os
import smtplib
import time
import urllib.request
from email.message import EmailMessage
from email.utils import make_msgid


def send_email(subject, body, to=None, html=None, thread=None, first=False):
    """html: the designed version; `body` is what plain-text mail readers show.
    thread: emails with the same thread id and subject land in one Gmail conversation.
    The first email of a thread carries the thread's Message-ID; later ones reply to it."""
    sender = os.environ.get("GMAIL_ADDRESS")
    password = os.environ.get("GMAIL_APP_PASSWORD")
    if not sender or not password:
        print("  (email skipped: GMAIL_ADDRESS / GMAIL_APP_PASSWORD not set)")
        return
    msg = EmailMessage()
    msg["Subject"] = subject
    msg["From"] = sender
    msg["To"] = to or os.environ.get("ALERT_EMAIL_TO") or sender  # to: a friend on a shared trip (friends.py)
    if thread and first:
        msg["Message-ID"] = f"<{thread}@flight-tracker>"
    elif thread:
        msg["Message-ID"] = make_msgid(domain="flight-tracker")
        msg["In-Reply-To"] = msg["References"] = f"<{thread}@flight-tracker>"
    msg.set_content(body)
    if html:
        msg.add_alternative(html, subtype="html")
    with smtplib.SMTP_SSL("smtp.gmail.com", 465) as smtp:
        smtp.login(sender, password)
        smtp.send_message(msg)


def send_push(title, body, click=None, buttons=None):
    """buttons: [(label, url)] shown on the notification (ntfy allows 3); replaces "Open alert"."""
    topic = os.environ.get("NTFY_TOPIC")
    if not topic:
        print("  (push skipped: NTFY_TOPIC not set)")
        return
    req = urllib.request.Request(
        f"https://ntfy.sh/{topic}",
        # Pushes skip the per-route links; ntfy caps messages at 4 KB. Tapping the notification
        # opens it in the ntfy app; the "Open alert" button in it opens the alert on the page.
        data="\n".join(l for l in body.splitlines() if not l.startswith(("    http", "    Book "))).encode("utf-8")[:4000],
        headers={"Title": title.encode("ascii", "replace").decode(), "Tags": "airplane",
                 # Commas and semicolons separate ntfy's button fields, so none in a label ("Delta, KLM").
                 **({"Actions": "; ".join(f"view, {label.replace(',', ' ').replace(';', ' ')}, {url}" for label, url in buttons[:3])} if buttons
                    else {"Actions": f"view, Open alert, {click}"} if click else {})},
        method="POST",
    )
    urllib.request.urlopen(req, timeout=30).close()
    global _last_push
    _last_push = time.monotonic()


# The push goes out first and the email this many seconds later, so the phone's email sound
# doesn't cut off the push's notification sound (user's request).
EMAIL_AFTER_PUSH_SECONDS = 15
_last_push = None  # when this run's latest push went out


def send(title, body, click=None, html=None, push="same", buttons=None, thread=None, email=True):
    """click: page the push notification's "Open alert" button opens (or give its buttons).
    html: the email's designed version. push: (title, text) when the push reads differently;
    None sends only the email; email=False only the push. thread: (id, subject, first) puts the email in a shared
    conversation; the push keeps `title` and the plain-text email starts with it."""
    if push == "same":
        push = (title, body)
    for channel in (send_push, send_email):
        try:
            if channel is send_push:
                if push:
                    send_push(*push, click, buttons)
                continue
            if not email:
                continue
            if _last_push is not None:
                time.sleep(max(0, EMAIL_AFTER_PUSH_SECONDS - (time.monotonic() - _last_push)))
            if thread:
                send_email(thread[1], f"{title}\n\n{body}", html=html, thread=thread[0], first=thread[2])
            else:
                send_email(title, body, html=html)
        except Exception as e:  # one channel failing shouldn't stop the other
            print(f"  {channel.__name__} failed: {e}")


if __name__ == "__main__":  # run-check.ps1 -Only test
    from tracker import PAGE_URL
    send("Flight tracker test", f"If you can read this, alerts are working.\n\nAll fares: {PAGE_URL}", click=PAGE_URL)
    print("Test alert sent.")
