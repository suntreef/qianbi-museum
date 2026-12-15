#!/usr/local/bin/python
"""容器入口：以 root 启动时先把 data/ 属主修正为 app 用户，再降权运行。

老版本容器以 root 写 data/，直接切非 root 会让存量 NAS 数据不可写；
这里每次启动只 chown 属主不对的文件（已修正后基本零开销），
然后 setuid 到 app 用户执行 uvicorn，服务进程本身不持有 root。
"""
import os
import pwd
import sys

APP_USER = "app"
DATA_DIR = os.environ.get("DATA_DIR", "/app/data")


def _fix_ownership(uid: int, gid: int) -> None:
    os.makedirs(DATA_DIR, exist_ok=True)
    for root, dirs, files in os.walk(DATA_DIR):
        for name in [root] + [os.path.join(root, d) for d in dirs] + \
                    [os.path.join(root, f) for f in files]:
            try:
                st = os.lstat(name)
                if st.st_uid != uid or st.st_gid != gid:
                    os.chown(name, uid, gid)
            except OSError:
                pass


def main() -> None:
    if os.getuid() == 0:
        pw = pwd.getpwnam(APP_USER)
        _fix_ownership(pw.pw_uid, pw.pw_gid)
        os.setgroups([])
        os.setgid(pw.pw_gid)
        os.setuid(pw.pw_uid)
        os.environ.setdefault("HOME", "/app")
    os.execvp(sys.argv[1], sys.argv[1:])


if __name__ == "__main__":
    main()
