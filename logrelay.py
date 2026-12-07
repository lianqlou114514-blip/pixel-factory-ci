#!/usr/bin/env python3
"""把 stdin 的编译日志按批写成 GitHub issue 评论，供本地脚本实时拉取。
仅用 api.github.com，不依赖任何被网关拦截的日志 blob 主机。"""
import json, os, sys, time, urllib.request

REPO = os.environ.get("GITHUB_REPOSITORY", "")
ISSUE = os.environ.get("ISSUE_NUMBER", "")
TOKEN = os.environ.get("GH_TOKEN", "")

if not ISSUE or not REPO or not TOKEN:
    for line in sys.stdin:
        sys.stdout.write(line)
    sys.exit(0)

URL = "https://api.github.com/repos/%s/issues/%s/comments" % (REPO, ISSUE)

def post(lines):
    if not lines:
        return
    body = "```text\n" + "\n".join(lines)[-60000:] + "\n```"
    req = urllib.request.Request(
        URL,
        data=json.dumps({"body": body}).encode(),
        method="POST",
        headers={
            "Authorization": "Bearer " + TOKEN,
            "Accept": "application/vnd.github+json",
            "Content-Type": "application/json",
            "User-Agent": "pixel-factory-ci-logrelay",
        },
    )
    try:
        with urllib.request.urlopen(req, timeout=20) as r:
            r.read()
    except Exception as e:
        print("[logrelay] 评论发送失败: %s" % e, file=sys.stderr)

buf, last = [], time.time()
for line in sys.stdin:
    sys.stdout.write(line)
    sys.stdout.flush()
    buf.append(line.rstrip("\r\n"))
    if len(buf) >= 40 or time.time() - last >= 5:
        post(buf)
        buf.clear()
        last = time.time()
post(buf)
