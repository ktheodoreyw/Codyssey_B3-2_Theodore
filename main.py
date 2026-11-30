"""AI 기반 Git 커밋/PR 초안 생성기 실행 파일.

사용 예)
    python main.py commit
    python main.py pr --base main
    python main.py app          # 데스크톱 앱(창)
    python main.py --help
"""

import sys

try:
    from gitgen.cli import main
except ModuleNotFoundError as exc:
    if exc.name not in ("requests", "dotenv"):
        raise
    MESSAGE = f"필요한 패키지({exc.name})가 없습니다. ai-gitgen 폴더에서 설치하세요:\npython -m pip install -r requirements.txt"
    if sys.stderr is not None:
        print(f"[ERROR] {MESSAGE}", file=sys.stderr)
    else:  # 콘솔 없이 실행(바로가기, pythonw): 알림 창으로 보여 준다
        from tkinter import messagebox

        messagebox.showerror("ai-gitgen", MESSAGE)
    sys.exit(1)

if __name__ == "__main__":
    sys.exit(main())
