"""Read-only startup diagnostics; no database imports or token output."""
import json
from pathlib import Path
import re
import socket


def main():
    root = Path("C:/RF4Remote")
    app = root/"project/rf4-server"
    config = app/"data/admin-control.json"
    wrapper = root/"Start-Backend.ps1"
    print("SERVER_DATA_DIRECTORY_EXISTS", (app/"data").is_dir())
    print("ADMIN_CONFIG_FILE_EXISTS", config.is_file())
    if wrapper.is_file():
        lines = [line for line in wrapper.read_text(encoding="utf-8-sig").splitlines()
                 if re.search(r"\$startInfo\.Arguments\s*=", line, re.I) and "run_server.py" in line]
        print("STARTUP_ARGUMENT_LINES", len(lines))
        print("STARTUP_HAS_ADMIN_18765", len(lines) == 1 and bool(re.search(r"--admin-port\s+18765(?:\s|'|\"|$)", lines[0])))
    for name in ("rf4admin/api.py", "rf4admin/service.py", "rf4state/admincontrol.py"):
        print("MODULE", name, "EXISTS", (app/name).is_file())
    if config.is_file():
        try:
            data = json.loads(config.read_text(encoding="utf-8-sig"))
            print("CONFIG_FORMAT_VALID", data.get("host") == "127.0.0.1" and type(data.get("port")) is int
                  and isinstance(data.get("token"), str) and len(data["token"]) >= 32)
        except (OSError, ValueError):
            print("CONFIG_FORMAT_VALID", False)
    for port in (18443, 19341, 18765):
        try:
            with socket.create_connection(("127.0.0.1", port), timeout=2): pass
            print("LOCAL_PORT", port, "OPEN")
        except OSError:
            print("LOCAL_PORT", port, "CLOSED")
    for name in ("backend-stderr.log", "bootstrap.log"):
        print("LOG_FILE_EXISTS", name, (app / "data/logs" / name).is_file())
    print("READ_ONLY_CHECK_COMPLETE. No files, databases, tasks or settings changed.")


if __name__ == "__main__": main()
