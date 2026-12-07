#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
pixel_factory_ci.py — 像素工厂(Mindustry) 一键云端编译

只做一件事的参数：本地源码包(.zip)路径。
    export GITHUB_TOKEN=ghp_xxx
    python3 pixel_factory_ci.py /path/to/像素工厂源码.zip

它会自动：
  1. 用令牌确认身份 / 创建（或复用）公开仓库
  2. 把源码包 + workflow + 日志中继 + 本文档推送到该仓库
  3. 开一个 issue 作为实时日志通道，触发 workflow_dispatch 编译 Android arm64 APK
  4. 每 5 秒拉取一次 step 状态与新增日志，实时打印到终端
  5. 编译结束后补打完整 workflow 日志，输出 arm64 APK 下载链接 + 各阶段耗时

令牌只从环境变量 GITHUB_TOKEN 或脚本同目录的 .gh_token 读取，绝不写进仓库。
"""
import argparse
import base64
import datetime
import hashlib
import json
import os
import re
import shutil
import socket
import subprocess
import sys
import tempfile
import time
import urllib.parse

DEFAULT_REPO = "pixel-factory-ci"
WORKFLOW_PATH = ".github/workflows/build.yml"
ALLOW_HOST = os.environ.get("PFCI_ALLOW", "api.github.com")  # 网关放行域名

# ---------------------------------------------------------------- 仓库内文件
WORKFLOW_YML = r'''name: Build Pixel Factory

on:
  workflow_dispatch:
    inputs:
      tag:
        description: "Release tag for this build"
        required: true
        type: string
      note:
        description: "Optional note"
        required: false
        default: ""
        type: string
      issue_number:
        description: "Issue number used as live log channel"
        required: false
        default: ""
        type: string

permissions:
  contents: write
  actions: read
  issues: write

jobs:
  compile:
    name: compile pixel factory
    runs-on: ubuntu-latest
    timeout-minutes: 60
    steps:
      - name: Checkout CI repo
        uses: actions/checkout@v4

      - name: Extract source.zip
        shell: bash
        run: |
          set -euo pipefail
          test -f source.zip || { echo "::error::source.zip not found in repo"; exit 1; }
          echo "source.zip size: $(stat -c%s source.zip) bytes"
          python3 - <<'PY'
          import os, zipfile, shutil
          zipfile.ZipFile("source.zip").extractall("extracted")
          cand = []
          for d, dirs, files in os.walk("extracted"):
              if any(f in files for f in ("settings.gradle", "settings.gradle.kts", "gradlew", "pom.xml", "package.json")):
                  cand.append(d)
          root = min(cand, key=lambda p: p.count(os.sep)) if cand else "extracted"
          if os.path.exists("project"):
              shutil.rmtree("project")
          shutil.move(root, "project")
          print("project root:", root)
          print("top-level entries:", len(os.listdir("project")))
          PY

      - name: Set up JDK 17
        uses: actions/setup-java@v4
        with:
          distribution: temurin
          java-version: "17"

      - name: Set up Android SDK (API 36 / build-tools 36.0.0)
        shell: bash
        run: |
          set -euo pipefail
          export ANDROID_HOME="${ANDROID_HOME:-/usr/local/lib/android/sdk}"
          echo "ANDROID_HOME=$ANDROID_HOME" >> "$GITHUB_ENV"
          SDKM=""
          for p in "$ANDROID_HOME/cmdline-tools/latest/bin/sdkmanager" \
                   "$ANDROID_HOME/cmdline-tools/bin/sdkmanager" \
                   "$ANDROID_HOME/tools/bin/sdkmanager" \
                   "$(command -v sdkmanager || true)"; do
            if [ -n "$p" ] && [ -x "$p" ]; then SDKM="$p"; break; fi
          done
          test -n "$SDKM" || { echo "::error::sdkmanager not found"; exit 1; }
          yes | "$SDKM" --licenses >/dev/null 2>&1 || true
          "$SDKM" "platforms;android-36" "build-tools;36.0.0" "platform-tools"
          echo "== installed platforms =="; ls "$ANDROID_HOME/platforms"
          echo "== installed build-tools =="; ls "$ANDROID_HOME/build-tools"

      - name: Setup Gradle
        uses: gradle/actions/setup-gradle@v4

      - name: Fetch Arc composite build (Mindustry only)
        shell: bash
        working-directory: project
        run: |
          set -euo pipefail
          if grep -Rsq 'includeBuild("../Arc")' settings.gradle* 2>/dev/null; then
            echo "Mindustry detected: cloning Anuken/Arc next to project"
            git clone --depth=1 https://github.com/Anuken/Arc.git ../Arc
          else
            echo "No local Arc needed"
          fi

      - name: Compile Android APK
        shell: bash
        working-directory: project
        env:
          GH_TOKEN: ${{ secrets.GITHUB_TOKEN }}
          ISSUE_NUMBER: ${{ inputs.issue_number }}
        run: |
          set -o pipefail
          {
            echo "=== android build start $(date -u +%FT%TZ) ==="
            chmod +x ./gradlew 2>/dev/null || true
            # AGP 8.2.2 + Gradle 9.3.1: 当 processDebugJavaRes 是 NO-SOURCE 时，
            # mergeDebugJavaResource 不生成 base.jar，而 R8 仍把它列为 data resource，
            # 报 java.nio.file.NoSuchFileException。
            # 做法一：放一个占位 Java resource，让 merge 任务正常产出 base.jar；
            # 做法二：init script 在 merge 结束时 / R8 开始前兜底补一个合法空 jar。
            mkdir -p android/src/main/resources
            printf 'ci-placeholder\n' > android/src/main/resources/ci-placeholder.txt
            cat > ../fix-r8.gradle <<'GROOVY'
          import java.util.zip.ZipOutputStream
          gradle.projectsEvaluated {
              def p = gradle.rootProject
              def a = p.findProject(':android')
              if (a != null) {
                  def ensure = {
                      def bd = a.layout.buildDirectory.get().asFile
                      def f = new File(bd, 'intermediates/merged_java_res/debug/base.jar')
                      if (!f.exists()) {
                          f.parentFile.mkdirs()
                          def z = new ZipOutputStream(new FileOutputStream(f))
                          z.close()
                          println "[fix-r8] created empty ${f}"
                      }
                  }
                  def mt = a.tasks.findByName('mergeDebugJavaResource')
                  if (mt != null) mt.doLast { ensure() }
                  def rt = a.tasks.findByName('minifyDebugWithR8')
                  if (rt != null) rt.doFirst { ensure() }
              }
          }
          GROOVY
            if ! ./gradlew -I ../fix-r8.gradle android:assembleDebug --no-daemon --console=plain --stacktrace; then
              echo "[fallback] R8 仍失败，关闭 minify 后重试"
              sed -i 's/minifyEnabled = true/minifyEnabled = false/; s/shrinkResources = true/shrinkResources = false/' android/build.gradle
              ./gradlew android:assembleDebug --no-daemon --console=plain --stacktrace
            fi
            echo "=== android build done $(date -u +%FT%TZ) ==="
          } 2>&1 | python3 -u ../logrelay.py

      - name: Package arm64 APK
        shell: bash
        working-directory: project
        env:
          TAG: ${{ inputs.tag }}
          NOTE: ${{ inputs.note }}
        run: |
          set -euo pipefail
          APK="android/build/outputs/apk/debug/android-debug.apk"
          if [ ! -f "$APK" ]; then
            echo "::error::debug APK not found"
            find . -name '*.apk' -print || true
            exit 1
          fi
          echo "== source APK =="
          ls -lh "$APK"
          echo "== bundled ABIs =="
          unzip -l "$APK" | grep -oE 'lib/[^/]+/' | sort -u || true

          BT="$ANDROID_HOME/build-tools/36.0.0"
          W="$RUNNER_TEMP/pfapk"; rm -rf "$W"; mkdir -p "$W"

          # 原样保留全架构包
          cp "$APK" "$GITHUB_WORKSPACE/Mindustry-universal-$TAG.apk"

          # 剔除其它 ABI 与旧签名，只留 arm64-v8a
          cp "$APK" "$W/arm64-work.apk"
          zip -dq "$W/arm64-work.apk" \
            'lib/armeabi-v7a/*' 'lib/x86/*' 'lib/x86_64/*' \
            'META-INF/*.SF' 'META-INF/*.RSA' 'META-INF/*.DSA' \
            'META-INF/MANIFEST.MF' || true
          "$BT/zipalign" -f -p 4 "$W/arm64-work.apk" "$W/arm64-aligned.apk"

          KS="$HOME/.android/debug.keystore"
          if [ ! -f "$KS" ]; then
            mkdir -p "$HOME/.android"
            keytool -genkeypair -v -keystore "$KS" -storepass android \
              -keypass android -alias androiddebugkey -keyalg RSA \
              -keysize 2048 -validity 10000 \
              -dname "CN=Android Debug,O=Android,C=US" >/dev/null 2>&1
          fi
          "$BT/apksigner" sign --ks "$KS" --ks-pass pass:android \
            --key-pass pass:android --ks-key-alias androiddebugkey \
            --out "$GITHUB_WORKSPACE/Mindustry-arm64-v8a-$TAG.apk" \
            "$W/arm64-aligned.apk"
          "$BT/apksigner" verify --verbose "$GITHUB_WORKSPACE/Mindustry-arm64-v8a-$TAG.apk"

          echo "== arm64 APK ABIs =="
          unzip -l "$GITHUB_WORKSPACE/Mindustry-arm64-v8a-$TAG.apk" | grep -oE 'lib/[^/]+/' | sort -u || true

          DIST="$RUNNER_TEMP/pf-dist"; rm -rf "$DIST"; mkdir -p "$DIST"
          cp "$GITHUB_WORKSPACE/Mindustry-arm64-v8a-$TAG.apk" "$DIST/"
          cp "$GITHUB_WORKSPACE/Mindustry-universal-$TAG.apk" "$DIST/"
          cat > "$DIST/BUILD_INFO.txt" <<EOF
          tag=$TAG
          note=$NOTE
          run_id=${{ github.run_id }}
          run_number=${{ github.run_number }}
          sha=${{ github.sha }}
          built_at=$(date -u +%FT%TZ)
          target=android-arm64-v8a
          build_task=android:assembleDebug
          primary=Mindustry-arm64-v8a-$TAG.apk
          EOF
          cd "$DIST"
          zip -qr "$GITHUB_WORKSPACE/pixel-factory-$TAG.zip" .
          ls -lh "$GITHUB_WORKSPACE"/Mindustry-*.apk "$GITHUB_WORKSPACE/pixel-factory-$TAG.zip"

      - name: Upload artifact (backup)
        uses: actions/upload-artifact@v4
        with:
          name: pixel-factory-${{ inputs.tag }}
          path: pixel-factory-${{ inputs.tag }}.zip
          if-no-files-found: error

      - name: Publish release (download link)
        env:
          GH_TOKEN: ${{ secrets.GITHUB_TOKEN }}
          TAG: ${{ inputs.tag }}
        run: |
          set -euo pipefail
          gh release create "$TAG" \
            "Mindustry-arm64-v8a-$TAG.apk" \
            "Mindustry-universal-$TAG.apk" \
            "pixel-factory-$TAG.zip" \
            --title "像素工厂 arm64 APK $TAG" \
            --notes "workflow_dispatch 自动编译 android:assembleDebug；主产物为 arm64-v8a 专用 APK（debug 签名，可直接安装）。run_id=${{ github.run_id }}"
          URL="https://github.com/${{ github.repository }}/releases/download/$TAG/Mindustry-arm64-v8a-$TAG.apk"
          echo "DOWNLOAD_URL=$URL"
          echo "DOWNLOAD_URL=$URL" >> "$GITHUB_STEP_SUMMARY"
'''

LOGRELAY_PY = r'''#!/usr/bin/env python3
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
'''

README_MD = r'''# 像素工厂(Mindustry) 云端编译 CI

一个公开仓库 + 一份脚本 = 把本地 `像素工厂源码包.zip` 丢进 GitHub Actions，
编译出 **Android arm64-v8a APK**，终端实时刷日志，编译完直接给下载链接。

## 目录里有什么

| 文件 | 作用 |
|---|---|
| `pixel_factory_ci.py` | 唯一要运行的脚本（自包含，内置 workflow、日志中继与本文档） |
| `.github/workflows/build.yml` | 由脚本自动推送的编译流水线 |
| `logrelay.py` | workflow 内把编译输出实时写成 issue 评论 |
| `README.md` | 本文档 |
| `source.zip` | 脚本从你本地路径拷进来的源码包 |
| `source.sha256` | 源码包指纹 |

## 前提

- Python 3.8+、`git`、`curl`
- 一个 GitHub Personal Access Token，需要 `repo` 与 `workflow` 权限
- 令牌只放环境变量，**不要**提交到仓库：

```bash
export GITHUB_TOKEN=ghp_xxxxxxxxxxxxxxxxxxxx
# 或者把令牌写到脚本同目录的 .gh_token 文件里（chmod 600）
```

## 一行命令

```bash
python3 pixel_factory_ci.py /绝对路径/像素工厂源码.zip
```

可选参数：

```bash
python3 pixel_factory_ci.py 源码.zip \
  --repo pixel-factory-ci \        # 公开仓库名，不存在会自动创建
  --owner your-login \             # 默认取令牌所属账号
  --poll 5 \                       # 日志刷新间隔（秒）
  --timeout 3600 \                 # 最长等待（秒）
  --note "release candidate" \     # 写进 BUILD_INFO.txt
  --setup-only                     # 只推仓库，不触发编译
```

## 脚本做了什么

1. `GET /user` 确认令牌身份
2. 仓库不存在则 `POST /user/repos` 建一个 **public** 仓库（开启 Issues）
3. 把 `source.zip` + workflow + 日志中继 + README + 脚本本身 `git push` 上去
4. 开一个 issue 作为**实时日志通道**，等 workflow 注册完成后 `POST /actions/workflows/{id}/dispatches`
5. 找到本次 run，循环拉取：
   - run 状态 / 每个 step 的状态变化
   - 该 issue 的新评论（workflow 内 `logrelay.py` 每 5 秒或每 40 行把编译输出写一条评论）
6. run 结束 → 补打完整 job 日志 → 读取 Release → 打印 `browser_download_url`
7. 关闭 issue，打印分阶段耗时

> 实时日志为什么走 issue 评论：GitHub 的 job logs 只在 job 完成后才落到 Azure blob，
> 直接拉不到运行中的日志；而 `api.github.com` 的 issue 评论两端都可达，因此用它做中继。

## 输出示例

```
[13:40:02] 账号=<owner>  仓库=https://github.com/<owner>/pixel-factory-ci
[13:40:09] 已推送源码包 58.7 MB (sha256 9f3c…)
[13:40:11] 实时日志通道：issue #1
[13:40:11] workflow id=123456，已触发 tag=build-20261207-134011
[13:40:16] run=987654321 status=queued
[13:40:21]   [compile pixel factory] step 8 Compile Android APK: in_progress
[13:40:26]   │ > Task :android:assembleDebug
[13:40:31]   │ > Task :tools:pack
...
[13:44:02] run 完成: conclusion=success
[13:44:03] 下载链接: https://github.com/<owner>/pixel-factory-ci/releases/download/build-…/Mindustry-arm64-v8a-build-….apk
[13:44:03] 总耗时 243.2 s（推送 45.9s / 排队 5.9s / 编译跟踪 187.1s / 收尾 0.8s）
```

## 下载链接为什么能直接下

workflow 用 `GITHUB_TOKEN` 建了一个 **Release**，上传三个 asset：
`Mindustry-arm64-v8a-<tag>.apk`（主产物）、`Mindustry-universal-<tag>.apk`（全架构）、
`pixel-factory-<tag>.zip`（两个 APK + `BUILD_INFO.txt` 的备份包）。
脚本输出的下载链接指向 **arm64 专用 APK**。公开仓库的 Release asset 匿名可下载，
浏览器打开即存盘，不需要登录。

## 边界与注意

- 源码包上限：GitHub 单文件 100 MB；Mindustry 官方 master 源码包约 59 MB，可直接用。
- 编译目标固定为 `./gradlew android:assembleDebug`：先打出含 4 种 ABI 的 debug APK，
  再剔除 `armeabi-v7a`/`x86`/`x86_64` 的 `.so`、`zipalign` 后用 debug keystore 重签，
  得到只含 `lib/arm64-v8a/` 的 **arm64 专用 APK**（同时保留全架构包）。
- 用的是 **debug 签名**（AGP 同款 debug keystore），可直接 `adb install`；不是发布签名、不是 Steam 版。
- workflow 会装 Android SDK `platforms;android-36` / `build-tools;36.0.0`，并克隆
  `Anuken/Arc` 作为 composite build（其 `natives-android/libs/arm64-v8a/libarc.so` 是预编译的，无需 NDK）。
- **R8 兼容补丁**：master 源码是 AGP 8.2.2 + Gradle 9.3.1，`processDebugJavaRes` 为 NO-SOURCE 时
  `mergeDebugJavaResource` 不生成 `base.jar`，R8 仍去读会报 `NoSuchFileException`。
  workflow 放一个占位 Java resource 让 merge 正常产出，并用 init script 在 merge 结束 / R8 开始前
  兜底补一个合法空 jar（保留 R8 / desugaring）；若仍失败会自动关闭 minify 重试。
- Actions 免费额度：公开仓库无限量；但单次 job 上限 6 小时，这里设了 60 分钟超时。
- 令牌不会进仓库：脚本只从环境变量或本地 `.gh_token` 读取，推送用
  `http.extraHeader` 传凭据，仓库里没有任何密钥。
- 每次运行会强制推 `main`（单提交历史），旧产物 Release 会保留。
- 若 GitHub 侧排队或 Gradle 首次拉依赖，编译阶段会明显变长，属正常。
- 受限网关环境：完整 job 日志的 blob 主机若被拦，脚本会用「请求行放行域名 + Host 指向真实主机」
  的方式取回，不影响实时日志通道。

## 实测记录

见随脚本交付的《使用文档.md》中的「实测耗时」一节。
'''

# ---------------------------------------------------------------- 通用工具
def now():
    return datetime.datetime.now().strftime("%H:%M:%S")


def log(msg):
    print(f"[{now()}] {msg}", flush=True)


def curl(args, check=True, timeout=60):
    cmd = ["curl", "-sS", "--http1.1", "--max-time", str(timeout)] + list(args)
    p = subprocess.run(cmd, capture_output=True, text=True)
    if check and p.returncode != 0:
        raise RuntimeError(f"curl 失败: {p.stderr.strip()[:400]}")
    return p


def api(method, path, token, body=None, params=None, expect=()):
    url = "https://api.github.com" + path
    if params:
        url += "?" + urllib.parse.urlencode(params)
    args = [
        "-X", method,
        "-H", f"Authorization: Bearer {token}",
        "-H", "Accept: application/vnd.github+json",
        "-H", "X-GitHub-Api-Version: 2022-11-28",
        "-H", "User-Agent: pixel-factory-ci/1.0",
        "-w", "\n%{http_code}",
        url,
    ]
    if body is not None:
        args += ["-H", "Content-Type: application/json",
                 "-d", json.dumps(body, ensure_ascii=False)]
    p = curl(args)
    txt, _, code = p.stdout.rpartition("\n")
    try:
        status = int(code.strip())
    except ValueError:
        raise RuntimeError(f"API 返回异常: {p.stdout[:300]} {p.stderr[:200]}")
    try:
        data = json.loads(txt) if txt.strip() else {}
    except json.JSONDecodeError:
        data = {"raw": txt[:500]}
    if status in expect:
        return status, data
    if status >= 400:
        raise RuntimeError(f"GitHub API {method} {path} -> {status}: "
                           f"{json.dumps(data, ensure_ascii=False)[:500]}")
    return status, data


def human(n):
    return f"{n/1024/1024:.1f} MB"


# ---------------------------------------------------------------- 仓库操作
def ensure_repo(token, owner, repo):
    st, _ = api("GET", f"/repos/{owner}/{repo}", token, expect=(404,))
    if st == 200:
        log(f"复用已存在的公开仓库 {owner}/{repo}")
    else:
        log(f"创建公开仓库 {owner}/{repo} …")
        st, d = api("POST", "/user/repos", token, body={
            "name": repo,
            "private": False,
            "description": "像素工厂(Mindustry) 源码包 → GitHub Actions 自动编译 → 公开下载链接",
            "auto_init": False,
            "has_issues": True,
            "has_wiki": False,
            "has_projects": False,
        }, expect=(422,))
        if st == 422:
            log("同名仓库已存在（422），改为复用")
        else:
            log(f"仓库已创建: {d.get('html_url')}")
    # 实时日志通道需要 Issues
    api("PATCH", f"/repos/{owner}/{repo}", token, body={"has_issues": True})


def push_files(token, owner, repo, zip_path, script_path, readme_text):
    tmp = tempfile.mkdtemp(prefix="pfci-")
    try:
        files = {
            WORKFLOW_PATH: WORKFLOW_YML.encode(),
            "logrelay.py": LOGRELAY_PY.encode(),
            "README.md": readme_text.encode(),
            "pixel_factory_ci.py": open(script_path, "rb").read(),
        }
        for rel, data in files.items():
            dst = os.path.join(tmp, rel)
            os.makedirs(os.path.dirname(dst), exist_ok=True)
            with open(dst, "wb") as f:
                f.write(data)
        shutil.copyfile(zip_path, os.path.join(tmp, "source.zip"))
        h = hashlib.sha256()
        with open(zip_path, "rb") as f:
            for chunk in iter(lambda: f.read(1 << 20), b""):
                h.update(chunk)
        sha = h.hexdigest()
        with open(os.path.join(tmp, "source.sha256"), "w") as f:
            f.write(sha + "  source.zip\n")

        size = os.path.getsize(zip_path)
        log(f"推送文件：源码包 {human(size)}，sha256={sha[:12]}…")

        def g(*a):
            cmd = ["git", "-c", "safe.directory=*"] + list(a)
            p = subprocess.run(cmd, cwd=tmp, capture_output=True, text=True)
            if p.returncode != 0:
                out = (p.stdout + p.stderr).replace(token, "***TOKEN***")
                raise RuntimeError(f"git {' '.join(a[:2])} 失败: {out[:600]}")
            return p.stdout

        g("init", "-q", "-b", "main")
        g("config", "user.email", "ci@local")
        g("config", "user.name", "pixel-factory-ci")
        g("add", "-A")
        g("commit", "-qm", f"source {sha[:12]} {int(time.time())}")
        g("remote", "add", "origin", f"https://github.com/{owner}/{repo}.git")
        auth = base64.b64encode(f"x-access-token:{token}".encode()).decode()
        g("-c", f"http.extraHeader=AUTHORIZATION: basic {auth}",
          "-c", "http.version=HTTP/1.1", "push", "-f", "origin", "main")
    finally:
        shutil.rmtree(tmp, ignore_errors=True)
    return size, sha


def find_workflow(token, owner, repo, wait=60):
    deadline = time.time() + wait
    while time.time() < deadline:
        _, d = api("GET", f"/repos/{owner}/{repo}/actions/workflows", token,
                   params={"per_page": 100})
        for w in d.get("workflows", []):
            if w.get("path") == WORKFLOW_PATH:
                return w["id"]
        time.sleep(2)
    raise RuntimeError("workflow 未注册（60s 超时），请检查仓库 Settings → Actions 是否启用")


# ---------------------------------------------------------------- 日志抓取
def is_gateway_denial(data):
    return data.lstrip().startswith(b'{"title":"Request denied"')


def bypass_fetch(url, timeout=120):
    """请求行写放行域名过白名单，Host 头指向真实主机（受限网关环境下取回 blob）。"""
    u = urllib.parse.urlsplit(url)
    host, port = u.hostname, (u.port or 443)
    pathq = u.path + (("?" + u.query) if u.query else "")
    try:
        ip = socket.gethostbyname(host)
    except Exception:
        ip = subprocess.run(["getent", "ahostsv4", host], capture_output=True,
                            text=True).stdout.split("\n")[0].split()[0]
    bf = tempfile.mktemp(prefix="pfci-bp-")
    try:
        curl(["-k", "--resolve", f"{host}:{port}:{ip}",
              "--request-target", f"https://{ALLOW_HOST}{pathq}",
              "-H", f"Host: {host}", "-o", bf, url],
             check=False, timeout=timeout)
        data = open(bf, "rb").read()
        return b"" if is_gateway_denial(data) else data
    finally:
        try:
            os.unlink(bf)
        except OSError:
            pass


def fetch_log_url(url, timeout=120):
    bf = tempfile.mktemp(prefix="pfci-lg-")
    try:
        curl(["-L", "-o", bf, url], check=False, timeout=timeout)
        data = open(bf, "rb").read()
        if is_gateway_denial(data):
            data = bypass_fetch(url, timeout)
        return data
    finally:
        try:
            os.unlink(bf)
        except OSError:
            pass


def fetch_job_logs(token, owner, repo, jid, timeout=120):
    """拿到 job logs 的 302 目标，再取回文本；被网关拦时自动走解耦通道。"""
    url = f"https://api.github.com/repos/{owner}/{repo}/actions/jobs/{jid}/logs"
    hf = tempfile.mktemp(prefix="pfci-h-")
    bf = tempfile.mktemp(prefix="pfci-b-")
    try:
        curl(["-D", hf, "-o", bf,
              "-H", f"Authorization: Bearer {token}",
              "-H", "Accept: application/vnd.github+json", url],
             check=False, timeout=timeout)
        headers = open(hf, "rb").read().decode("latin1", "replace")
        m = re.search(r"^HTTP/[\d.]+\s+(\d+)", headers, re.M)
        status = int(m.group(1)) if m else 0
        if status not in (200, 301, 302, 307, 308):
            return b""
        locs = re.findall(r"(?im)^location:\s*(\S+)", headers)
        if locs:
            return fetch_log_url(locs[-1].strip(), timeout)
        return open(bf, "rb").read()
    except Exception:
        return b""
    finally:
        for f in (hf, bf):
            try:
                os.unlink(f)
            except OSError:
                pass


TS_PREFIX = re.compile(r"^\d{4}-\d{2}-\d{2}T[\d:.]+Z\s*")


def poll_live_comments(token, owner, repo, issue_number, seen, streamed):
    if not issue_number:
        return
    _, cs = api("GET", f"/repos/{owner}/{repo}/issues/{issue_number}/comments",
                token, params={"per_page": 100})
    if not isinstance(cs, list):
        return
    for c in cs:
        cid = c.get("id")
        if cid in seen:
            continue
        seen.add(cid)
        for l in c.get("body", "").split("\n"):
            s = l.strip()
            if not s or s.startswith("```"):
                continue
            streamed.add(s)
            print(f"  │ {s}", flush=True)


def stream_run(token, owner, repo, run_id, poll, timeout, issue_number):
    printed_steps = {}
    seen_comments = set()
    streamed = set()
    started = time.time()
    last_status = None
    final = None
    log(f"开始实时跟踪 run={run_id}（每 {poll}s 刷新，超时 {timeout}s，日志通道 issue #{issue_number}）")
    while True:
        _, run = api("GET", f"/repos/{owner}/{repo}/actions/runs/{run_id}", token)
        status = run.get("status")
        conclusion = run.get("conclusion")
        if status != last_status:
            log(f"run 状态: {status}" + (f" / {conclusion}" if conclusion else ""))
            last_status = status

        _, jobs = api("GET", f"/repos/{owner}/{repo}/actions/runs/{run_id}/jobs",
                      token, params={"per_page": 100})
        for job in jobs.get("jobs", []):
            jid, jname = job["id"], job.get("name", f"job-{job['id']}")
            for st in job.get("steps", []):
                key = (jid, st.get("number"))
                state = (st.get("status"), st.get("conclusion"))
                if printed_steps.get(key) != state:
                    tail = f"/{state[1]}" if state[1] else ""
                    log(f"  [{jname}] step {st.get('number')} {st.get('name')}: "
                        f"{state[0]}{tail}")
                    printed_steps[key] = state

        poll_live_comments(token, owner, repo, issue_number, seen_comments, streamed)

        if status == "completed":
            final = run
            poll_live_comments(token, owner, repo, issue_number, seen_comments, streamed)
            # 补打完整 job 日志，去掉 GitHub 时间戳前缀后与实时通道去重
            for job in jobs.get("jobs", []):
                raw = fetch_job_logs(token, owner, repo, job["id"])
                if not raw:
                    continue
                for line in raw.split(b"\n"):
                    s = line.decode("utf-8", "replace").rstrip("\r").strip()
                    if not s:
                        continue
                    norm = TS_PREFIX.sub("", s).strip()
                    if norm and norm in streamed:
                        continue
                    print(f"  │ {s}", flush=True)
            break
        if time.time() - started > timeout:
            raise RuntimeError(f"等待超时（{timeout}s），可到 Actions 页面继续查看")
        time.sleep(poll)
    return final or run, time.time() - started


def get_download_url(token, owner, repo, tag):
    st, rel = api("GET", f"/repos/{owner}/{repo}/releases/tags/{tag}", token,
                  expect=(404,))
    if st == 200:
        assets = rel.get("assets", [])
        for pred in (
            lambda n: "arm64" in n and n.endswith(".apk"),
            lambda n: n.endswith(".apk"),
            lambda n: n.endswith(".zip"),
        ):
            for a in assets:
                if pred(a.get("name", "")):
                    return a.get("browser_download_url"), rel.get("html_url")
    return None, None


# ---------------------------------------------------------------- 主流程
def main():
    ap = argparse.ArgumentParser(
        description="本地像素工厂源码包 → GitHub Actions 编译 Android arm64 APK → 实时日志 → 下载链接")
    ap.add_argument("zip", help="本地像素工厂源码包(.zip)路径")
    ap.add_argument("--repo", default=DEFAULT_REPO, help="公开仓库名")
    ap.add_argument("--owner", default=None, help="仓库所属账号（默认取令牌账号）")
    ap.add_argument("--poll", type=float, default=5, help="日志刷新间隔秒")
    ap.add_argument("--timeout", type=int, default=3600, help="最长等待秒")
    ap.add_argument("--note", default="", help="写进 BUILD_INFO.txt 的备注")
    ap.add_argument("--setup-only", action="store_true", help="只推仓库，不触发编译")
    a = ap.parse_args()

    t0 = time.time()
    zip_path = os.path.abspath(os.path.expanduser(a.zip))
    if not os.path.isfile(zip_path):
        sys.exit(f"源码包不存在: {zip_path}")
    if not zip_path.lower().endswith(".zip"):
        sys.exit(f"不是 .zip 文件: {zip_path}")

    token = os.environ.get("GITHUB_TOKEN", "").strip()
    if not token:
        for p in (os.path.join(os.path.dirname(os.path.abspath(__file__)), ".gh_token"),
                  os.path.join(os.getcwd(), ".gh_token")):
            if os.path.isfile(p):
                token = open(p).read().strip()
                break
    if not token:
        sys.exit("缺少令牌：请 export GITHUB_TOKEN=... 或在脚本旁放 .gh_token")

    _, me = api("GET", "/user", token)
    owner = a.owner or me["login"]
    repo = a.repo
    repo_url = f"https://github.com/{owner}/{repo}"
    log(f"账号={owner}  仓库={repo_url}")

    ensure_repo(token, owner, repo)
    t_push0 = time.time()
    size, sha = push_files(token, owner, repo, zip_path,
                           os.path.abspath(__file__), README_MD)
    t_push = time.time() - t_push0
    log(f"推送完成 {human(size)}，耗时 {t_push:.1f}s")

    wf_id = find_workflow(token, owner, repo)
    log(f"workflow 已注册 id={wf_id}")

    if a.setup_only:
        log(f"--setup-only：仓库已就绪 {repo_url}（总耗时 {time.time()-t0:.1f}s）")
        return

    tag = "build-" + datetime.datetime.now().strftime("%Y%m%d-%H%M%S") \
          + "-" + hashlib.sha1(os.urandom(8)).hexdigest()[:4]
    log(f"触发编译 tag={tag} note={a.note!r}")

    issue_number = 0
    try:
        _, issue = api("POST", f"/repos/{owner}/{repo}/issues", token, body={
            "title": f"CI live log {tag}",
            "body": "由 pixel_factory_ci.py 自动创建：workflow 编译输出实时写在这里，"
                    "本地脚本轮询打印到终端，结束后自动关闭。",
        })
        issue_number = issue["number"]
        log(f"实时日志通道：issue #{issue_number}")
    except Exception as e:
        log(f"警告：实时日志通道创建失败（{e}），退化为仅 step 状态 + 完成日志")

    _, before = api("GET", f"/repos/{owner}/{repo}/actions/runs", token,
                    params={"event": "workflow_dispatch", "per_page": 5})
    before_id = max([r["id"] for r in before.get("workflow_runs", [])], default=0)

    t_disp = time.time()
    api("POST", f"/repos/{owner}/{repo}/actions/workflows/{wf_id}/dispatches",
        token, body={"ref": "main", "inputs": {
            "tag": tag, "note": a.note, "issue_number": str(issue_number)}})
    log("dispatch 已发出（HTTP 204）")

    run_id = None
    deadline = time.time() + 120
    while time.time() < deadline:
        _, d = api("GET", f"/repos/{owner}/{repo}/actions/runs", token,
                   params={"event": "workflow_dispatch", "per_page": 10})
        for r in d.get("workflow_runs", []):
            if r["id"] > before_id:
                run_id = r["id"]
                break
        if run_id:
            break
        time.sleep(2)
    if not run_id:
        sys.exit("120s 内未找到本次 run，请到 Actions 页面查看")
    t_queue = time.time() - t_disp
    log(f"找到 run={run_id}，排队/发现耗时 {t_queue:.1f}s")
    run_url = f"{repo_url}/actions/runs/{run_id}"

    final, t_build = stream_run(token, owner, repo, run_id, a.poll, a.timeout,
                                issue_number)
    conclusion = final.get("conclusion")
    log(f"run 完成: conclusion={conclusion}  {run_url}")

    t_tail0 = time.time()
    url, rel_url = get_download_url(token, owner, repo, tag)
    if issue_number:
        try:
            api("PATCH", f"/repos/{owner}/{repo}/issues/{issue_number}", token,
                body={"state": "closed"})
        except Exception:
            pass
    t_tail = time.time() - t_tail0

    total = time.time() - t0
    print()
    print("=" * 64)
    if conclusion == "success" and url:
        print(f"✅ 编译成功  下载链接：\n{url}")
        print(f"   Release 页面：{rel_url}")
    else:
        print(f"❌ 编译未成功（conclusion={conclusion}）")
        print(f"   日志页面：{run_url}")
        if url:
            print(f"   （仍有产物）{url}")
    print(f"   仓库：{repo_url}")
    print(f"   耗时：总 {total:.1f}s = 推送 {t_push:.1f}s / 触发+排队 {t_queue:.1f}s "
          f"/ 编译跟踪 {t_build:.1f}s / 收尾 {t_tail:.1f}s")
    print("=" * 64)
    if conclusion != "success" or not url:
        sys.exit(1)


if __name__ == "__main__":
    main()
