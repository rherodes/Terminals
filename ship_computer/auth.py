"""Linking the app to a Claude account.

Two ways to link, in order of preference:

1. Browser sign-in with the Anthropic CLI: `ant auth login`. This signs in to a
   Claude Console account (platform.claude.com) and stores a profile that the
   Anthropic SDK picks up automatically. No API key to copy around.
2. An API key from https://platform.claude.com/settings/keys, stored in the
   operating system's keychain. Where there is no keychain (common on Raspberry
   Pi OS and servers), or with `--file`, it is stored in a file only your user
   can read, so a background service can use it too.

An ANTHROPIC_API_KEY environment variable, if set, is also honoured.
"""

from __future__ import annotations

import getpass
import os
import shutil
import subprocess

import anthropic
import keyring
import keyring.errors

from .config import CONFIG_DIR

KEYRING_SERVICE = "ship-computer"
KEYRING_USER = "anthropic-api-key"
KEY_FILE = CONFIG_DIR / "api-key"


def _keyring_key() -> str | None:
    """The API key from the OS keychain, or None if there is none or no keychain."""
    try:
        return keyring.get_password(KEYRING_SERVICE, KEYRING_USER)
    except Exception:  # no backend, locked keychain, no D-Bus session...
        return None


def _file_key() -> str | None:
    """The API key from the private key file, or None."""
    try:
        return KEY_FILE.read_text().strip() or None
    except OSError:
        return None


def stored_api_key() -> str | None:
    """A saved API key: the keychain first, then the key file."""
    return _keyring_key() or _file_key()


def _save_key_file(key: str) -> None:
    """Write the key to KEY_FILE, readable and writable only by this user (0600)."""
    CONFIG_DIR.mkdir(parents=True, exist_ok=True)
    # Create with 0600 from the start, so the key is never briefly world-readable.
    fd = os.open(KEY_FILE, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
    with os.fdopen(fd, "w") as f:
        f.write(key + "\n")
    os.chmod(KEY_FILE, 0o600)  # also tighten a file that already existed


def make_client() -> anthropic.Anthropic:
    """Build a client from the linked account.

    An exported ANTHROPIC_API_KEY wins; then a key saved with `computer link --api-key`;
    then the zero-argument client, which reads an `ant auth login` profile.
    """
    if not os.environ.get("ANTHROPIC_API_KEY"):
        key = stored_api_key()
        if key:
            return anthropic.Anthropic(api_key=key)
    return anthropic.Anthropic()


def link_with_browser() -> int:
    """`computer link`: sign in through the browser with the Anthropic CLI."""
    ant = shutil.which("ant")
    if not ant:
        print(
            "The Anthropic CLI ('ant') is not installed.\n"
            "  macOS:      brew install anthropics/tap/ant\n"
            "  With Go:    go install github.com/anthropics/anthropic-cli/v2/cmd/ant@latest\n"
            "  Linux:      see https://platform.claude.com/docs/en/cli-sdks-libraries/cli/quickstart\n"
            "Or link with an API key instead:  computer link --api-key"
        )
        return 1
    print("Opening the Claude sign-in page in your browser...")
    return subprocess.call([ant, "auth", "login"])


def link_with_api_key(use_file: bool = False) -> int:
    """`computer link --api-key [--file]`: save a pasted API key.

    The key goes to the OS keychain, or to a private file with --file or when
    no keychain is available. Returns 0 if the saved key works.
    """
    print("Create a key at https://platform.claude.com/settings/keys")
    key = getpass.getpass("Paste your Anthropic API key (input hidden): ").strip()
    if not key:
        print("No key entered; nothing changed.")
        return 1
    if not use_file:
        try:
            keyring.set_password(KEYRING_SERVICE, KEYRING_USER, key)
            print("Key saved to the system keychain.")
            return check_link()
        except Exception as e:
            print(f"No usable system keychain ({type(e).__name__}).")
    _save_key_file(key)
    print(f"Key saved to {KEY_FILE} (readable only by you).")
    return check_link()


def unlink() -> int:
    """`computer unlink`: remove any saved API key from the keychain and the key file."""
    removed = False
    try:
        keyring.delete_password(KEYRING_SERVICE, KEYRING_USER)
        print("Removed the stored API key from the system keychain.")
        removed = True
    except Exception:
        pass
    if KEY_FILE.exists():
        KEY_FILE.unlink()
        print(f"Removed {KEY_FILE}.")
        removed = True
    if not removed:
        print("No stored API key to remove.")
    if shutil.which("ant"):
        print("To sign out of a browser sign-in as well, run:  ant auth logout")
    return 0


def check_link() -> int:
    """Confirm the credential is accepted (listing models is free)."""
    try:
        client = make_client()
        models = client.models.list(limit=1)
        _ = list(models.data)
    except anthropic.AuthenticationError:
        print("Not linked: the credential was rejected. Run  computer link")
        return 1
    except anthropic.APIConnectionError:
        print("Could not reach the Claude API. Check your network connection.")
        return 1
    except Exception as e:  # e.g. no credentials found at all
        print(f"Not linked: {e}\nRun  computer link")
        return 1
    # Report where the working credential came from, in make_client()'s order.
    source = (
        "ANTHROPIC_API_KEY environment variable"
        if os.environ.get("ANTHROPIC_API_KEY")
        else "API key in system keychain"
        if _keyring_key()
        else f"API key in {KEY_FILE}"
        if _file_key()
        else "Claude sign-in profile (ant auth login)"
    )
    print(f"Linked to Claude via {source}.")
    return 0
