#!/usr/bin/env python3
"""Create a DS Access Token from an interactive terminal and save it to macOS Keychain."""

from __future__ import annotations

import argparse
import getpass
import http.cookiejar
import json
import os
import shutil
import subprocess
import sys
import tempfile
import urllib.error
import urllib.parse
import urllib.request
from datetime import datetime, timedelta
from pathlib import Path, PurePosixPath
from urllib.parse import urlsplit

from ds_transport import opener, validate_endpoint

SERVICE = "com.codex.dolphinscheduler-ops"
SCRIPTS = Path(__file__).resolve().parent
KEYCHAIN_HELPER = SCRIPTS / "store_ds_token.swift"
CONFIG_DIR = Path.home() / "Library" / "Application Support" / "dolphinscheduler-ops"
CONFIG_FILE = CONFIG_DIR / "environment.json"


class BootstrapError(Exception):
    pass


def result_data(raw: bytes, operation: str):
    try:
        result = json.loads(raw)
    except (json.JSONDecodeError, UnicodeDecodeError):
        raise BootstrapError(f"{operation} returned a non-JSON response") from None
    if not isinstance(result, dict) or result.get("code") != 0:
        raise BootstrapError(
            f"{operation} failed (DS code {result.get('code') if isinstance(result, dict) else 'unknown'})"
        )
    return result.get("data")


class DSClient:
    def __init__(self, root: str):
        self.root = root
        self.cookies = http.cookiejar.CookieJar()
        self.opener = opener(urllib.request.HTTPCookieProcessor(self.cookies))

    def request(self, method: str, path: str, fields: dict[str, str] | None = None):
        data = (
            urllib.parse.urlencode(fields or {}).encode("utf-8")
            if method == "POST"
            else None
        )
        headers = {"Content-Type": "application/x-www-form-urlencoded"} if data else {}
        request = urllib.request.Request(
            self.root + path, data=data, headers=headers, method=method
        )
        try:
            with self.opener.open(request, timeout=20) as response:
                return result_data(response.read(), f"{method} {path}")
        except BootstrapError:
            raise
        except (urllib.error.URLError, TimeoutError, OSError):
            raise BootstrapError(f"{method} {path} request failed") from None


def check_keychain(swift: str, environment: str) -> bool:
    check = subprocess.run(
        [swift, str(KEYCHAIN_HELPER), "check", SERVICE, environment],
        check=False,
        capture_output=True,
        text=True,
    )
    if check.returncode != 0:
        raise BootstrapError("macOS Keychain check failed")
    return check.stdout.strip() == "present"


def store_keychain(swift: str, environment: str, token: str) -> bool:
    stored = subprocess.run(
        [swift, str(KEYCHAIN_HELPER), "store", SERVICE, environment],
        input=token.encode("utf-8"),
        check=False,
        capture_output=True,
    )
    return stored.returncode == 0 and stored.stdout.strip() == b"stored"


def token_readonly_check(root: str, token: str, expected_user: str) -> bool:
    request = urllib.request.Request(
        root + "/users/get-user-info",
        headers={"token": token},
        method="GET",
    )
    try:
        with opener().open(request, timeout=20) as response:
            data = result_data(response.read(), "Access Token read-only check")
    except BootstrapError:
        return False
    except (urllib.error.URLError, TimeoutError, OSError):
        return False
    return isinstance(data, dict) and data.get("userName") == expected_user


def token_get(root: str, token: str, path: str):
    request = urllib.request.Request(
        root + path,
        headers={"token": token},
        method="GET",
    )
    try:
        with opener().open(request, timeout=20) as response:
            return result_data(response.read(), path)
    except BootstrapError:
        raise
    except (urllib.error.URLError, TimeoutError, OSError):
        raise BootstrapError(f"GET {path} request failed") from None


def validate_resource_dir(value: object) -> str:
    if not isinstance(value, str) or not value.strip():
        raise BootstrapError("DS did not return a default FILE resource directory")
    value = value.rstrip("/")
    parsed = urlsplit(value)
    if parsed.scheme:
        if (
            parsed.scheme not in ("hdfs", "s3a", "file")
            or not parsed.netloc
            or ".." in parsed.path.split("/")
        ):
            raise BootstrapError("DS returned an unsupported resource directory")
    elif not value.startswith("/") or ".." in PurePosixPath(value).parts:
        raise BootstrapError("DS returned an invalid resource directory")
    return value


def resource_upload_dir(root: str, token: str) -> str:
    return validate_resource_dir(
        token_get(root, token, "/resources/base-dir?type=FILE")
    )


def resource_upload_dir_from_session(client: DSClient) -> str:
    return validate_resource_dir(client.request("GET", "/resources/base-dir?type=FILE"))


def save_environment(root: str, upload_dir: str | None, environment: str) -> None:
    CONFIG_DIR.mkdir(parents=True, exist_ok=True, mode=0o700)
    os.chmod(CONFIG_DIR, 0o700)
    config = {
        "DS_URL": root,
        "DS_DEFAULT_UPLOAD_DIR": upload_dir,
        "DS_ENVIRONMENT": environment,
    }
    descriptor = os.open(CONFIG_FILE, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
    try:
        with os.fdopen(descriptor, "w", encoding="utf-8") as output:
            json.dump(config, output, ensure_ascii=False, indent=2)
            output.write("\n")
            output.flush()
            os.fsync(output.fileno())
    except OSError:
        CONFIG_FILE.unlink(missing_ok=True)
        raise


def read_openapi(root: str, required: dict[str, str]) -> None:
    try:
        with opener().open(root + "/v3/api-docs", timeout=20) as response:
            spec = json.load(response)
    except (OSError, ValueError) as exc:
        raise BootstrapError(f"Cannot read /v3/api-docs at {root}: {exc}") from None
    if not isinstance(spec, dict) or spec.get("info", {}).get("version") != "3.2.0":
        raise BootstrapError(
            "This initializer supports only the documented DS 3.2.0 contract"
        )
    paths = spec.get("paths")
    for path, method in required.items():
        item = paths.get(path) if isinstance(paths, dict) else None
        if not isinstance(item, dict) or not isinstance(item.get(method), dict):
            raise BootstrapError(
                f"OpenAPI is missing required operation {method.upper()} {path}"
            )


def read_keychain_token(swift: str, environment: str) -> str:
    read = subprocess.run(
        [swift, str(KEYCHAIN_HELPER), "read", SERVICE, environment],
        check=False,
        capture_output=True,
    )
    if read.returncode != 0 or not read.stdout:
        raise BootstrapError(
            "No existing Keychain Token found; run the first-time interactive initializer"
        )
    token = read.stdout.rstrip(b"\r\n").decode("utf-8")
    if not token:
        raise BootstrapError("The existing Keychain Token is empty")
    return token


def verified_profile(root: str, token: str) -> dict:
    read_openapi(root, {"/users/get-user-info": "get", "/resources/base-dir": "get"})
    profile = token_get(root, token, "/users/get-user-info")
    if not isinstance(profile, dict) or not profile.get("userName"):
        raise BootstrapError("Existing Token did not return a valid DS identity")
    return profile


def reuse_keychain_environment(swift: str, environment: str) -> int:
    root_value = (
        os.environ.get("DS_URL", "").strip() or input("DS service root URL: ").strip()
    )
    root = validate_endpoint(root_value)
    token = read_keychain_token(swift, environment)
    profile = verified_profile(root, token)
    save_environment(root, resource_upload_dir(root, token), environment)
    print(
        f"Verified existing Token for {profile['userName']} and saved local configuration."
    )
    return 0


def refresh_environment(swift: str) -> int:
    original = CONFIG_FILE.read_bytes()
    config = json.loads(original)
    root = validate_endpoint(config["DS_URL"])
    environment = config["DS_ENVIRONMENT"]
    if (
        not isinstance(environment, str)
        or not 1 <= len(environment) <= 64
        or not all(ch.isascii() and (ch.isalnum() or ch in "._-") for ch in environment)
    ):
        raise BootstrapError("Invalid Keychain label in local configuration")
    token = read_keychain_token(swift, environment)
    profile = verified_profile(root, token)
    discovered = resource_upload_dir(root, token)
    if config.get("DS_DEFAULT_UPLOAD_DIR"):
        validate_resource_dir(config["DS_DEFAULT_UPLOAD_DIR"])
        print(
            f"Verified DS identity for {profile['userName']}; preserved the configured upload directory."
        )
        return 0
    config["DS_DEFAULT_UPLOAD_DIR"] = discovered
    descriptor, path = tempfile.mkstemp(dir=CONFIG_DIR, prefix=".environment-")
    pending = Path(path)
    try:
        with os.fdopen(descriptor, "w", encoding="utf-8") as output:
            json.dump(config, output, ensure_ascii=False, indent=2)
            output.write("\n")
            output.flush()
            os.fsync(output.fileno())
        if CONFIG_FILE.read_bytes() != original:
            raise BootstrapError(
                "Local configuration changed during verification; retry after review"
            )
        pending.replace(CONFIG_FILE)
    finally:
        pending.unlink(missing_ok=True)
    print(
        f"Verified DS identity for {profile['userName']} and filled the default upload directory."
    )
    return 0


def logout(client: DSClient) -> None:
    try:
        client.request("POST", "/login/signOut")
    except BootstrapError:
        pass


def _is_macos() -> bool:
    return sys.platform == "darwin"


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument(
        "--days", type=int, default=3650, help="Token lifetime in days (default: 3650)"
    )
    mode = parser.add_mutually_exclusive_group()
    mode.add_argument(
        "--reuse-existing-keychain",
        action="store_true",
        help="Validate and reuse an existing Keychain Token without signing in or creating a Token",
    )
    mode.add_argument(
        "--offline",
        action="store_true",
        help="Save local configuration with an existing Keychain item and make no network requests",
    )
    mode.add_argument(
        "--refresh",
        action="store_true",
        help="Verify the existing configured endpoint and fill a missing upload directory",
    )
    parser.add_argument(
        "--environment",
        default="ds-current",
        help="Keychain label for existing-token initialization",
    )
    args = parser.parse_args()

    if not _is_macos():
        parser.error(
            "This initializer stores the token in macOS Keychain and requires macOS"
        )
    if (
        not sys.stdin.isatty()
        and not args.refresh
        and not (
            (args.reuse_existing_keychain or args.offline) and os.environ.get("DS_URL")
        )
    ):
        parser.error("Run this command directly in an interactive terminal")
    if not 1 <= args.days <= 3650:
        parser.error("--days must be between 1 and 3650")

    try:
        if CONFIG_FILE.exists() and not args.refresh:
            raise BootstrapError(
                "A local DS environment file already exists; refusing to overwrite it"
            )
        if not KEYCHAIN_HELPER.is_file():
            raise BootstrapError(
                "Bundled scripts/store_ds_token.swift is missing; reinstall this Skill"
            )
        swift = shutil.which("swift")
        if not swift:
            raise BootstrapError(
                "Swift is unavailable; install Apple Command Line Tools with xcode-select --install"
            )

        if args.refresh:
            return refresh_environment(swift)

        if args.reuse_existing_keychain or args.offline:
            if not 1 <= len(args.environment) <= 64 or not all(
                c.isascii() and (c.isalnum() or c in "._-") for c in args.environment
            ):
                raise BootstrapError(
                    "Environment label may contain only letters, numbers, dot, underscore, and hyphen"
                )
            if args.offline:
                root = (
                    os.environ.get("DS_URL") or input("DS service root URL: ").strip()
                )
                validate_endpoint(root, offline=True)
                if not check_keychain(swift, args.environment):
                    raise BootstrapError(
                        "No existing Keychain item found for this environment"
                    )
                upload_dir = os.environ.get("DS_DEFAULT_UPLOAD_DIR")
                save_environment(
                    root,
                    validate_resource_dir(upload_dir) if upload_dir else None,
                    args.environment,
                )
                print(
                    "Local DS configuration saved. API and token validation are pending."
                )
                if not upload_dir:
                    print("DS_DEFAULT_UPLOAD_DIR was not supplied.")
                return 0
            return reuse_keychain_environment(swift, args.environment)

        url_input = input("DS service root URL: ").strip()
        root = validate_endpoint(url_input)
        environment = (
            input("Local Keychain environment label [ds-current]: ").strip()
            or "ds-current"
        )
        if len(environment) > 64 or not all(
            c.isalnum() or c in "._-" for c in environment
        ):
            raise BootstrapError(
                "Environment label may contain only letters, numbers, dot, underscore, and hyphen"
            )
        if check_keychain(swift, environment):
            raise BootstrapError(
                "This environment already has a Keychain entry; choose another label"
            )

        read_openapi(
            root,
            {
                "/login": "post",
                "/users/get-user-info": "get",
                "/access-tokens": "post",
                "/resources/base-dir": "get",
            },
        )

        username = input("DS username: ").strip()
        password = getpass.getpass("DS password (hidden): ")
        if not username or not password:
            raise BootstrapError("Username and password are required")

        client = DSClient(root)
        try:
            client.request(
                "POST", "/login", {"userName": username, "userPassword": password}
            )
            password = ""
            profile = client.request("GET", "/users/get-user-info")
            if not isinstance(profile, dict) or profile.get("userName") != username:
                raise BootstrapError(
                    "Authenticated DS user does not match the requested user"
                )
            user_id = profile.get("id")
            if user_id is None:
                raise BootstrapError("DS user response does not contain a user id")
            upload_dir = resource_upload_dir_from_session(client)

            expiry = (datetime.now() + timedelta(days=args.days)).replace(microsecond=0)
            expiry_text = expiry.strftime("%Y-%m-%d %H:%M:%S")
            print(
                f"DS user: {username}\nEnvironment label: {environment}\nExpires: {expiry_text}"
            )
            if (
                input("Create this Access Token and save it to Keychain? Type yes: ")
                .strip()
                .lower()
                != "yes"
            ):
                raise BootstrapError("Cancelled")

            created = client.request(
                "POST",
                "/access-tokens",
                {"userId": str(user_id), "expireTime": expiry_text},
            )
            if not isinstance(created, dict) or not created.get("token"):
                raise BootstrapError(
                    "DS created no readable token; stop and inspect DS state"
                )
            token = created["token"]
            if not token_readonly_check(root, token, username):
                token = ""
                raise BootstrapError(
                    f"New Token failed identity verification. Inspect issued token ID {created.get('id')} before retrying"
                )
            if not store_keychain(swift, environment, token):
                token = ""
                raise BootstrapError(
                    f"Keychain save failed. Inspect issued token ID {created.get('id')} before retrying"
                )
            token = ""
            try:
                save_environment(root, upload_dir, environment)
            except OSError:
                raise BootstrapError(
                    "Token is in Keychain; recover the local file with --reuse-existing-keychain"
                ) from None
            print("Access Token created, verified, and stored in macOS Keychain.")
            print(
                "DS_URL and DS_DEFAULT_UPLOAD_DIR saved to the local environment file outside the Skill repository."
            )
            print("Token value was not displayed.")
            return 0
        finally:
            password = ""
            logout(client)
    except (BootstrapError, OSError, KeyError, TypeError, ValueError) as exc:
        print(str(exc), file=sys.stderr)
        return 2


if __name__ == "__main__":
    raise SystemExit(main())
