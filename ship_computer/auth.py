"""Linking the app to a Claude account.

Two ways to link, in order of preference:

1. Browser sign-in with the Anthropic CLI: `ant auth login`. This signs in to a
   Claude Console account (platform.claude.com) and stores a profile that the
   Anthropic SDK picks up automatically. No API key to copy around.
2. An API key from https://platform.claude.com/settings/keys, stored in the
   operating system's keychain (never in a plain file).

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

KEYRING_SERVICE = "ship-computer"
KEYRING_USER = "anthropic-api-key"


def stored_api_key() -> str | None:
    try:
        return keyring.get_password(KEYRING_SERVICE, KEYRING_USER)
    except keyring.errors.KeyringError:
        return None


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


def link_with_api_key() -> int:
    print("Create a key at https://platform.claude.com/settings/keys")
    key = getpass.getpass("Paste your Anthropic API key (input hidden): ").strip()
    if not key:
        print("No key entered; nothing changed.")
        return 1
    try:
        keyring.set_password(KEYRING_SERVICE, KEYRING_USER, key)
    except keyring.errors.KeyringError as e:
        print(f"Could not save to the system keychain: {e}")
        print("Set ANTHROPIC_API_KEY in your environment instead.")
        return 1
    print("Key saved to the system keychain.")
    return check_link()


def unlink() -> int:
    try:
        keyring.delete_password(KEYRING_SERVICE, KEYRING_USER)
        print("Removed the stored API key from the system keychain.")
    except keyring.errors.PasswordDeleteError:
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
    source = (
        "ANTHROPIC_API_KEY environment variable"
        if os.environ.get("ANTHROPIC_API_KEY")
        else "API key in system keychain"
        if stored_api_key()
        else "Claude sign-in profile (ant auth login)"
    )
    print(f"Linked to Claude via {source}.")
    return 0
