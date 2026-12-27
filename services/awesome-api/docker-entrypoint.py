"""Initialize the mounted runtime, then replace PID 1 with an unprivileged API."""

import os
import pwd
import sys
from pathlib import Path


def owned_by(path: Path, uid: int, gid: int) -> bool:
    info = path.lstat()
    return (info.st_uid, info.st_gid) == (uid, gid)


def hand_over(folder: Path, uid: int, gid: int, levels: int | None = None):
    """Give everything in `folder` that has another owner to the app, inside out.

    With `levels`, folders the app owns are entered only that deep; a folder with another
    owner is always done completely.
    """
    for path in folder.iterdir():
        try:
            owned = owned_by(path, uid, gid)
            if path.is_dir() and not path.is_symlink():
                if levels is None or not owned:
                    hand_over(path, uid, gid)
                elif levels > 1:
                    hand_over(path, uid, gid, levels - 1)
            if not owned:
                os.chown(path, uid, gid, follow_symlinks=False)
        except FileNotFoundError:
            continue  # the running API replaced it


def prepare_runtime(runtime: Path, uid: int, gid: int):
    """Hand the volume to the app: what it needs to start now, the rest beside it.

    Railway mounts fresh volumes as root; restored captures may also be root-owned. The lake
    holds hundreds of thousands of files, and looking at every one before the start took
    longer than the 120 s health check. So the top of the tree is done first, and a child
    process that still is root looks at the rest while the API runs.
    """
    runtime.mkdir(parents=True, exist_ok=True)
    if os.geteuid() != 0:
        return
    os.chown(runtime, uid, gid)
    hand_over(runtime, uid, gid, levels=2)
    if os.fork() == 0:
        status = 1
        try:
            hand_over(runtime, uid, gid)
            status = 0
        except OSError as error:
            print(f"entrypoint: ownership repair stopped: {error}", file=sys.stderr)
        finally:
            os._exit(status)


def main():
    try:
        port = int(os.environ.get("PORT") or "3510")
    except ValueError:
        raise SystemExit("PORT ต้องเป็นเลขพอร์ต") from None
    if not 1 <= port <= 65535:
        raise SystemExit("PORT ต้องอยู่ระหว่าง 1 และ 65535")

    runtime = Path(os.environ.get("AWESOME_API_RUNTIME_DIR") or "/data").resolve()
    if not any(
        runtime == base or runtime.is_relative_to(base)
        for base in (Path("/data"), Path("/app/.runtime"))
    ):
        raise SystemExit("Docker runtime ต้องอยู่ใต้ /data หรือ /app/.runtime")
    os.environ["AWESOME_API_RUNTIME_DIR"] = str(runtime)
    app = pwd.getpwnam("app")
    if os.geteuid() not in {0, app.pw_uid}:
        raise SystemExit("entrypoint ต้องเริ่มด้วย root หรือ app")
    prepare_runtime(runtime, app.pw_uid, app.pw_gid)
    if os.geteuid() == 0:
        os.setgroups([])
        os.setgid(app.pw_gid)
        os.setuid(app.pw_uid)

    # exec preserves PID 1 and delivers SIGTERM directly to Uvicorn's lifespan shutdown.
    os.execv(
        sys.executable,
        [
            sys.executable,
            "-m",
            "uvicorn",
            "awesome_api.app:app",
            "--host",
            "0.0.0.0",
            "--port",
            str(port),
            "--workers",
            "1",
            "--timeout-graceful-shutdown",
            "30",
        ],
    )


if __name__ == "__main__":
    main()
