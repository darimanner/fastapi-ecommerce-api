"""Demo host entry point: migrate, then serve.

The free host has no pre-deploy step, and it runs one instance, so migrations at start
cannot race. Everywhere else they are a separate step.
"""

import os
import subprocess


def main() -> None:
    subprocess.run(["alembic", "upgrade", "head"], check=True)  # noqa: S607
    port = os.environ.get("PORT", "8000")
    serve = f"uvicorn ecommerce.main:app --host 0.0.0.0 --port {port} --no-access-log"
    # exec, so uvicorn is PID 1 and gets the host's SIGTERM.
    os.execvp("uvicorn", serve.split())  # noqa: S606, S607


if __name__ == "__main__":
    main()
