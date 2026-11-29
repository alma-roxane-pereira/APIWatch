"""Generate the configuration values authentication needs.

Run from the backend directory:

    python -m app.hash_password

It prompts without echoing, prints the two lines to paste into `.env`, and
never writes them to a file itself: a helper that edited `.env` could silently
overwrite a working configuration, and the copy-paste step makes it obvious
what is being stored where.
"""

from __future__ import annotations

import getpass
import secrets
import sys

from .security import MAX_PASSWORD_BYTES, hash_password


def main() -> int:
    print("Generating credentials for the APIWatch operator account.\n")

    username = input("Username [admin]: ").strip() or "admin"

    # getpass rather than input, so the password is not echoed to the terminal
    # and does not land in the shell history or a screen recording.
    password = getpass.getpass("Password: ")
    if not password:
        print("\nNo password entered; nothing generated.", file=sys.stderr)
        return 1

    if len(password.encode("utf-8")) > MAX_PASSWORD_BYTES:
        print(
            f"\nThat password is longer than {MAX_PASSWORD_BYTES} bytes, and "
            "bcrypt would ignore the rest. Please choose a shorter one.",
            file=sys.stderr,
        )
        return 1

    if password != getpass.getpass("Confirm password: "):
        print("\nThe two entries did not match.", file=sys.stderr)
        return 1

    if len(password) < 12:
        # A warning rather than a refusal: it is the operator's instance, and
        # the tool should not decide their policy for them.
        print(
            "\nNote: that password is under 12 characters. Longer is better, "
            "since this is the only thing standing in front of the API.",
            file=sys.stderr,
        )

    print("\nAdd these three lines to your .env file:\n")
    print("AUTH_ENABLED=true")
    print(f"AUTH_USERNAME={username}")
    print(f"AUTH_PASSWORD_HASH={hash_password(password)}")
    print(f"JWT_SECRET={secrets.token_urlsafe(48)}")
    print(
        "\nThe hash cannot be reversed into the password, so keep the password "
        "itself somewhere you can find it.\n"
        "Changing JWT_SECRET invalidates every token that has been issued."
    )
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
