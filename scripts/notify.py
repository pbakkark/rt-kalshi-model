#!/usr/bin/env python3
"""
Send an email (used by the scheduled jobs for the Monday watchlist).

    python3 scripts/notify.py --subject "RT watchlist" --body-file watchlist.txt

Settings come from environment variables (GitHub passes them from the repo's
secrets). If they're missing, it prints a note and exits without failing.
    SMTP_USER       the sending account, e.g. you@gmail.com
    SMTP_PASSWORD   an app password (Gmail: Google Account > Security >
                    2-Step Verification > App passwords), not your normal password
    ALERT_TO        where to send (default: SMTP_USER)
    SMTP_HOST / SMTP_PORT   default smtp.gmail.com / 465
Uses only the Python standard library.
"""

import argparse
import os
import smtplib
import ssl
import sys
from email.message import EmailMessage


def main():
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--subject", required=True)
    ap.add_argument("--body-file", help="file with the message (default: read stdin)")
    args = ap.parse_args()
    user, password = os.environ.get("SMTP_USER"), os.environ.get("SMTP_PASSWORD")
    body = open(args.body_file, encoding="utf-8").read() if args.body_file else sys.stdin.read()
    if not user or not password:
        print("Email isn't set up (SMTP_USER / SMTP_PASSWORD missing); message not sent:\n")
        print(body)
        return
    msg = EmailMessage()
    msg["Subject"], msg["From"], msg["To"] = args.subject, user, os.environ.get("ALERT_TO") or user
    msg.set_content(body)
    msg.add_alternative("<pre style='font-family:Menlo,Consolas,monospace;font-size:12px'>"
                        + body.replace("&", "&amp;").replace("<", "&lt;") + "</pre>", subtype="html")
    host, port = os.environ.get("SMTP_HOST", "smtp.gmail.com"), int(os.environ.get("SMTP_PORT", "465"))
    with smtplib.SMTP_SSL(host, port, context=ssl.create_default_context(), timeout=30) as s:
        s.login(user, password)
        s.send_message(msg)
    print(f"Emailed '{args.subject}' to {msg['To']}")


if __name__ == "__main__":
    main()
