"""Single-workspace, unattended loopback startup for the existing account tool."""

import os
import re
from collections.abc import MutableMapping
from pathlib import Path

from cryptography.fernet import Fernet

SECRET_FILE = Path("/run/secrets/kellai_vault_key")


def prepare_environment(env: MutableMapping[str, str], secret_file: Path = SECRET_FILE) -> None:
    workspace = env.get("KELLAI_WORKSPACE_ID", "")
    if not re.fullmatch(r"[1-9][0-9]{0,18}", workspace) or int(workspace) > 2**63 - 1:
        raise RuntimeError("Cloud Kellai requires an explicit positive workspace ID")
    if env.get("KELLAI_VAULT_KEY", "").strip():
        raise RuntimeError("Cloud Kellai accepts only the mounted vault key")
    try:
        with secret_file.open("rb") as stream:
            raw = stream.read(257)
        key = raw.strip()
        if len(raw) > 256 or not re.fullmatch(rb"[A-Za-z0-9_-]{43}=", key):
            raise ValueError("invalid key format")
        Fernet(key)
    except (OSError, ValueError):
        raise RuntimeError("Cloud Kellai vault key is missing or invalid") from None
    env["KELLAI_VAULT_KEY"] = key.decode("ascii")


def main() -> None:
    prepare_environment(os.environ)
    import uvicorn

    # The existing local grant protocol must not trust forwarded client IPs.
    uvicorn.run("app.main:app", host="127.0.0.1", port=8793, workers=1, proxy_headers=False)


if __name__ == "__main__":
    main()
