"""README 도구 표와 server.py 실제 도구 비교 (CI용)."""
import re
import sys
from pathlib import Path

root = Path(__file__).resolve().parent.parent
lines = (root / "app/server.py").read_text(encoding="utf-8").splitlines()
tools: set[str] = set()
for i, line in enumerate(lines):
    if line.startswith("@mcp.tool"):
        for nxt in lines[i + 1:i + 4]:
            m = re.match(r"async def (\w+)", nxt)
            if m:
                tools.add(m.group(1))
                break
    m = re.search(r'"fn": (\w+)', line)  # 조건부 등록
    if m:
        tools.add(m.group(1))
    m = re.search(r"mcp\.tool\(.*\)\((\w+)\)\s*$", line)  # 수동 등록
    if m:
        tools.add(m.group(1))

readme = (root / "README.md").read_text(encoding="utf-8")
table = readme.split("## 들어 있는 도구", 1)[-1].split("\n---", 1)[0]
in_table = set(re.findall(r"`([a-z][a-z0-9_]+)`", table))
missing = sorted(tools - in_table)
print(f"도구 {len(tools)}개, README 표 언급 {len(in_table)}개")
if missing:
    print("README 표에 없는 도구:", ", ".join(missing))
sys.exit(1 if missing else 0)
