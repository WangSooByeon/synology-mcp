"""컨테이너 시작점: /data 소유권을 앱 사용자로 맞춘 뒤 권한을 낮춰 서버 실행.

예전 버전이 root로 만들어 둔 데이터 파일(users.json 등, 0o600)을
비root(uid 1000) 앱이 읽지 못해 가족 계정 로그인이 500으로 죽는 문제 방지.
루트로 시작하면 소유권만 정리하고 즉시 appuser로 강하한다.
이미 비root로 시작하면 그대로 서버를 실행한다.
"""

from __future__ import annotations

import os
import pwd
import sys


def _fix_ownership(path: str, uid: int, gid: int) -> None:
    for root, dirs, files in os.walk(path):
        for name in [root, *[os.path.join(root, d) for d in dirs],
                     *[os.path.join(root, f) for f in files]]:
            try:
                st = os.lstat(name)
                if st.st_uid != uid or st.st_gid != gid:
                    os.lchown(name, uid, gid)
            except OSError:
                pass


def main() -> None:
    if os.getuid() == 0:
        try:
            pw = pwd.getpwnam("appuser")
            _fix_ownership(os.environ.get("DATA_DIR", "/data"), pw.pw_uid, pw.pw_gid)
            os.setgroups([])
            os.setgid(pw.pw_gid)
            os.setuid(pw.pw_uid)
            os.environ.setdefault("HOME", pw.pw_dir)
        except Exception as e:  # 소유권 정리 실패해도 서버는 띄운다
            print(f"entrypoint: 권한 강하 실패, 계속 진행: {e}", file=sys.stderr)
    os.execvp(sys.executable, [sys.executable, "-m", "app.server"])


if __name__ == "__main__":
    main()
